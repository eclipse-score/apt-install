# *******************************************************************************
# Copyright (c) 2026 Contributors to the Eclipse Foundation
#
# See the NOTICE file(s) distributed with this work for additional
# information regarding copyright ownership.
#
# This program and the accompanying materials are made available under the
# terms of the Apache License Version 2.0 which is available at
# https://www.apache.org/licenses/LICENSE-2.0
#
# SPDX-License-Identifier: Apache-2.0
# *******************************************************************************

"""Measure the real action on hosted runners and retain independently usable data."""

import argparse
import csv
import json
import math
import os
from pathlib import Path
import re
import statistics
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone

SCHEMA = 2
WINDOW_DAYS = 14
METHODS = {
    "plain": "Plain `apt-get install` (baseline)",
    "action-no-cache": "Action, cache off",
    "cache-miss": "Action, cache miss (fills cache)",
    "cache-hit": "Action, cache hit (restores cache)",
}
UPDATES = {"false": "Without `apt-get update`", "true": "With `apt-get update`"}


def command(*args):
    return subprocess.check_output(args, text=True).strip()


def packages():
    return os.environ["PACKAGES"].split()


def prepare():
    """Instrument a disposable copy, keeping the published action unchanged."""
    source = Path("action.yml").read_text()
    anchor = "    - name: Install packages with cache\n"
    packages = "        packages: ${{ inputs.packages }}\n"
    if source.count(anchor) != 1 or source.count(packages) != 1:
        raise RuntimeError("Update benchmark instrumentation for the current action")
    # Retried warm jobs reuse the successful seed even if its attempt was earlier.
    attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    if os.environ["METHOD"] == "cache-hit":
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run([
                "gh", "run", "download", os.environ["GITHUB_RUN_ID"],
                "--repo", os.environ["GITHUB_REPOSITORY"], "--pattern",
                f"benchmark-raw-cache-miss-{os.environ['APT_UPDATE']}-*", "--dir", directory,
            ], check=True)
            seeds = [json.loads(p.read_text()) for p in Path(directory).rglob("benchmark-result.json")]
            attempt = max(seeds, key=lambda seed: int(seed["attempt"]))["attempt"]
    version = "benchmark-v1-{}-{}-{}".format(
        os.environ["GITHUB_RUN_ID"], attempt, os.environ["APT_UPDATE"],
    )
    # Executing this composite prepares remote dependencies, but skips every
    # installation step. Its downloads complete before the measurement starts.
    Path(".benchmark-dependencies").mkdir(exist_ok=True)
    Path(".benchmark-dependencies/action.yml").write_text(re.sub(
        r"^      if: .*$", "      if: ${{ false }}", source, flags=re.MULTILINE,
    ))
    source = source.replace(anchor, anchor + "      id: benchmark-cache\n")
    source = source.replace(packages, packages + f'        version: "{version}"\n')
    source = source.replace(
        "runs:\n", "outputs:\n  cache-hit:\n    description: Observed upstream cache result\n"
        "    value: ${{ steps.benchmark-cache.outputs.cache-hit }}\n"
        "  package-versions:\n    description: Cached package versions\n"
        "    value: ${{ steps.benchmark-cache.outputs.all-package-version-list }}\nruns:\n", 1,
    )
    Path(".benchmark-action").mkdir(exist_ok=True)
    Path(".benchmark-action/action.yml").write_text(source)


def start():
    # A preinstalled package would turn a measurement into a misleading no-op.
    for package in packages():
        installed = subprocess.run(
            ["dpkg-query", "-W", "-f=${Status}", package],
            capture_output=True, text=True,
        )
        if "install ok installed" in installed.stdout:
            raise RuntimeError(f"{package} is already installed on this runner image")
    Path("benchmark-start.json").write_text(json.dumps({
        "started_at": datetime.now(timezone.utc).isoformat(),
        "monotonic_ns": time.monotonic_ns(),
    }))


def check(purpose, *args, **kwargs):
    """Run one verification step and report failures by purpose, not command line."""
    try:
        return subprocess.run(
            args, capture_output=True, text=True, check=True, timeout=60, **kwargs,
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"{purpose} failed: {exc.stderr.strip() or exc}") from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"{purpose} failed: {exc}") from exc


def verify():
    """Exercise QEMU as its users do; dpkg status is unreliable after cache restores."""
    version = check("QEMU version query", "qemu-system-x86_64", "--version").splitlines()[0]
    with tempfile.TemporaryDirectory() as directory:
        image = str(Path(directory, "probe.qcow2"))
        check("Disk image creation", "qemu-img", "create", "-q", "-f", "qcow2", image, "16M")
        check("Disk image check", "qemu-img", "check", "-q", image)
    # Starting a machine loads the TCG accelerator module and the SeaBIOS
    # firmware, which live in separate packages from the emulator binary.
    check(
        "Machine start", "qemu-system-x86_64", "-machine", "q35", "-accel", "tcg",
        "-display", "none", "-nodefaults", "-monitor", "stdio", input="quit\n",
    )
    return version


def record():
    # End timing before verification; include cache save and action overhead.
    end = time.monotonic_ns()
    start_path = Path("benchmark-start.json")
    started = json.loads(start_path.read_text()) if start_path.exists() else {}
    method = os.environ["METHOD"]
    hit = os.environ.get("CACHE_HIT", "")
    errors = []
    if not started:
        errors.append("measurement did not start")
    if os.environ.get("INSTALL_OUTCOME") != "success":
        errors.append("installation step did not succeed")
    if method in ("cache-hit", "cache-miss"):
        if hit != ("true" if method == "cache-hit" else "false"):
            errors.append(f"unexpected cache result: {hit!r}")
    version = ""
    try:
        version = verify()
    except RuntimeError as exc:
        errors.append(str(exc))
    row = {
        "schema": SCHEMA,
        **{key: os.environ[env] for key, env in (
            ("run_id", "GITHUB_RUN_ID"), ("attempt", "GITHUB_RUN_ATTEMPT"), ("sha", "GITHUB_SHA"),
        )},
        "started_at": started.get("started_at"),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "packages": " ".join(packages()),
        "method": method,
        "apt_update": os.environ["APT_UPDATE"],
        "runner_image": os.environ.get("ImageOS", ""),
        "runner_image_version": os.environ.get("ImageVersion", ""),
        "duration_seconds": ((end - started["monotonic_ns"]) / 1e9) if started else None,
        "cache_hit": hit,
        "outcome": "failure" if errors else "success",
        "errors": errors,
        "tool_version": version,
        # Shows whether dpkg registered the packages; file-only cache restores do not.
        "apt_policy": command("apt-cache", "policy", *packages()),
        "cached_package_versions": os.environ.get("PACKAGE_VERSIONS", ""),
    }
    Path("benchmark-result.json").write_text(json.dumps(row, indent=2) + "\n")
    if errors:
        raise RuntimeError("; ".join(errors))


def restore_history():
    """Read the latest history artifact; API errors must be visible."""
    repository = os.environ["GITHUB_REPOSITORY"]
    pages = json.loads(command(
        "gh", "api", "--paginate", "--slurp",
        f"repos/{repository}/actions/artifacts?name=benchmark-history&per_page=100",
    ))
    artifacts = [
        a for page in pages for a in page["artifacts"] if not a["expired"]
        and a["workflow_run"]["head_branch"] == os.environ["GITHUB_REF_NAME"]
    ]
    if not artifacts:
        return []
    latest = max(artifacts, key=lambda a: a["id"])
    with tempfile.TemporaryDirectory() as directory:
        subprocess.run([
            "gh", "run", "download", str(latest["workflow_run"]["id"]),
            "--repo", repository, "--name", "benchmark-history", "--dir", directory,
        ], check=True)
        return json.loads(Path(directory, "benchmark-history.json").read_text())


def newest(rows):
    return max(rows, key=lambda r: r["recorded_at"])


def cell(text, limit=200):
    """Keep free-form error text from breaking the Markdown table."""
    text = " ".join(str(text).split()).replace("|", "\\|")
    return text if len(text) <= limit else text[:limit - 1] + "…"


def difference(median, baseline):
    if median is None or baseline is None:
        return "–"
    delta = median - baseline
    percent = 100 * delta / baseline
    marker = "🟢" if percent <= -5 else "🔴" if percent >= 5 else "⚪"
    return f"{marker} {delta:+.1f} s ({percent:+.0f} %)"


def summary(rows, current=()):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=WINDOW_DAYS)).isoformat()
    rows = [r for r in rows if r["recorded_at"] >= cutoff]
    package_sets = sorted({r["packages"] for r in rows})
    lines = [
        f"# APT install benchmark: `{' / '.join(package_sets)}`", "",
        f"Install time on fresh GitHub-hosted Ubuntu runners over the last {WINDOW_DAYS} days "
        f"({len({r['run_id'] for r in rows})} workflow runs). Lower is better.", "",
    ]
    if current:
        missing = [
            f"{method} / update={update}" for update in UPDATES for method in METHODS
            if not any(r["method"] == method and r["apt_update"] == update for r in current)
        ]
        if missing:
            lines += [f"> ⚠️ This run has no measurement for: {', '.join(missing)}.", ""]
    failures = []
    for update, heading in UPDATES.items():
        lines += [
            f"## {heading}", "",
            "| Method | This run (s) | Median (s) | vs. plain apt | p95 (s) | Successful | >60 s |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
        baseline = None
        for method, label in METHODS.items():
            group = [r for r in rows if r["apt_update"] == update and r["method"] == method]
            values = sorted(r["duration_seconds"] for r in group if r["outcome"] == "success")
            median = statistics.median(values) if values else None
            if method == "plain":
                baseline = median
            this_run = [r for r in current if r["apt_update"] == update and r["method"] == method]
            now = "–"
            if this_run:
                row = newest(this_run)
                now = f"{row['duration_seconds']:.1f}" if row["outcome"] == "success" else "❌ failed"
            metrics = "– | – | –"
            if values:
                metrics = (
                    f"{median:.1f} | {'baseline' if method == 'plain' else difference(median, baseline)} | "
                    f"{values[math.ceil(.95 * len(values)) - 1]:.1f}"
                )
            share = f"{100 * sum(v > 60 for v in values) / len(values):.0f} %" if values else "–"
            ok = f"{len(values)}/{len(group)}" if group else "–"
            if len(values) < len(group):
                ok = f"⚠️ {ok}"
                failed = [r for r in group if r["outcome"] != "success"]
                failures.append((label, update, len(failed), "; ".join(newest(failed)["errors"])))
            lines.append(f"| {label} | {now} | {metrics} | {ok} | {share} |")
        lines.append("")
    if failures:
        lines += [
            "## Failures", "",
            "| Method | `apt-get update` | Failed | Latest error |",
            "|---|---|---:|---|",
        ]
        lines += [
            f"| {label} | {'yes' if update == 'true' else 'no'} | {count} | {cell(error or 'unknown')} |"
            for label, update, count, error in failures
        ]
        lines.append("")
    lines += [
        "<details><summary>How to read this</summary>", "",
        "- **Time** runs from just before installation until it finishes, including cache"
        " restore and save. Checkout, action download, verification and runner provisioning"
        " are excluded.",
        "- **Median**: typical duration. **p95**: 95 % of successful runs were at least this"
        " fast (nearest rank). **>60 s**: share of successful runs slower than a minute.",
        "- **vs. plain apt** compares medians. 🟢 at least 5 % faster, 🔴 at least 5 % slower,"
        " ⚪ in between.",
        "- Only successful runs count towards durations. A run fails if installation fails,"
        " the cache reports an unexpected hit or miss, or the installed QEMU does not work:"
        " `qemu-img` must create an image and `qemu-system-x86_64` must start a machine.",
        "- Plain apt keeps the runner's man-db settings; the action uses its default"
        " `mandb: false`. The cache backend installs recommended packages despite"
        " `recommends: false`, so cache rows may install more packages.",
        "- Raw observations, runner images and package versions are in the `benchmark-history`"
        " artifact (JSON/CSV).",
        "", "</details>",
    ]
    return "\n".join(lines) + "\n"


def summarize(directory, restore):
    history = restore_history() if restore else []
    current = [json.loads(p.read_text()) for p in Path(directory).rglob("benchmark-result.json")]
    if not current:
        raise RuntimeError("No measurements found")
    package_sets = {r["packages"] for r in current}
    if len(package_sets) != 1:
        raise RuntimeError(f"Measurements mix package sets: {sorted(package_sets)}")
    # A retried summary must not count the same observations twice. Changing the
    # schema or the package set starts a new history.
    by_key = {
        (r["run_id"], r["attempt"], r["method"], r["apt_update"]): r
        for r in history + current
        if r["schema"] == SCHEMA and r["packages"] in package_sets
    }
    rows = sorted(by_key.values(), key=lambda r: r["recorded_at"])
    Path("benchmark-history.json").write_text(json.dumps(rows, indent=2) + "\n")
    # The verbose apt policy stays in JSON; the CSV is convenient for plotting.
    fields = [k for k in rows[0] if k != "apt_policy"]
    with Path("benchmark-history.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    report = summary(rows, current)
    Path("benchmark-summary.md").write_text(report)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as stream:
            stream.write(report)
    print(report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("prepare", "start", "record", "summarize"))
    parser.add_argument("directory", nargs="?", default="measurements")
    parser.add_argument("--restore-history", action="store_true")
    args = parser.parse_args()
    if args.operation == "summarize":
        summarize(args.directory, args.restore_history)
    else:
        globals()[args.operation]()
