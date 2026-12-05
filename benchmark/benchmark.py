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

"""Measure the action on GitHub-hosted runners and keep the data reusable.

.github/workflows/benchmark.yml calls one operation per step:

- `prepare` selects the cache entry and downloads the actions apt-install uses.
- `start` begins the measurement.
- `record` ends it, verifies QEMU and writes `benchmark-result.json`.
- `summarize` merges the results into the history and writes the report.

.github/workflows/test.yml installs the same packages and calls `verify`, so the
self test checks the action with the workload the benchmark measures.
"""

import argparse
import csv
import json
import math
import os
import re
import statistics
import subprocess
import tempfile
import time
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# Bump when the recorded fields change; a new schema starts a new history.
SCHEMA = 3
WINDOW_DAYS = 14
METHODS = {
    "plain": "Plain `apt-get update` and `install` (baseline)",
    "plain-no-update": "Plain `apt-get install` with the image's package lists",
    "action-no-cache": "Action, `cache-restore: false`",
    "cache-miss": "Action, cache miss (fills cache)",
    "cache-hit": "Action, cache hit",
}
NO_SEED = "Not measured: no cache-miss seed of this run filled the cache."
EXPECTED_CACHE_RESULTS = {"action-no-cache": "disabled", "cache-miss": "miss", "cache-hit": "hit"}


Row = dict[str, Any]


def command(*args: str) -> str:
    return subprocess.check_output(args, text=True).strip()


def packages() -> list[str]:
    return os.environ["PACKAGES"].split()


def step_output(line: str) -> None:
    with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
        stream.write(line + "\n")


def prepare() -> None:
    """Choose the cache entry and download the action's dependencies untimed."""
    # A retried cache-hit job must restore the entry of an earlier seed attempt.
    attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    if os.environ["METHOD"] == "cache-hit":
        with tempfile.TemporaryDirectory() as directory:
            # gh fails if no seed uploaded a result; the check below explains that.
            subprocess.run(
                [
                    "gh",
                    "run",
                    "download",
                    os.environ["GITHUB_RUN_ID"],
                    "--repo",
                    os.environ["GITHUB_REPOSITORY"],
                    "--pattern",
                    "benchmark-raw-cache-miss-*",
                    "--dir",
                    directory,
                ],
                check=False,
            )
            seeds = [
                json.loads(p.read_text()) for p in Path(directory).rglob("benchmark-result.json")
            ]
            filled = [seed for seed in seeds if seed.get("outcome") == "success"]
            if not filled:
                # Without an entry there is no hit to measure; the seed's
                # measurement already counts the failure.
                print(f"::warning::{NO_SEED}")
                step_output("blocked=true")
                return
            # Prefer the latest seed that filled the cache.
            attempt = max(filled, key=lambda seed: int(seed["attempt"]))["attempt"]
    step_output(f"cache-version=benchmark-{os.environ['GITHUB_RUN_ID']}-{attempt}")
    # Running a composite with only skipped steps downloads the actions they
    # use, so the measured run of the action does not include those downloads.
    uses = re.findall(r"^\s+uses: (\S+)", Path("action.yml").read_text(), flags=re.MULTILINE)
    Path(".benchmark-dependencies").mkdir(exist_ok=True)
    Path(".benchmark-dependencies/action.yml").write_text(
        "name: Benchmark dependencies\ndescription: Downloads the actions apt-install uses\n"
        "runs:\n  using: composite\n  steps:\n"
        + "".join(f"    - if: ${{{{ false }}}}\n      uses: {action}\n" for action in uses)
    )


def start() -> None:
    """Record the start time on a runner without the packages."""
    # A preinstalled package would turn a measurement into a misleading no-op.
    for package in packages():
        installed = subprocess.run(
            ["dpkg-query", "-W", "-f=${Status}", package],
            capture_output=True,
            text=True,
        )
        if "install ok installed" in installed.stdout:
            raise RuntimeError(f"{package} is already installed on this runner image")
    Path("benchmark-start.json").write_text(
        json.dumps(
            {
                "started_at": datetime.now(UTC).isoformat(),
                "monotonic_ns": time.monotonic_ns(),
            }
        )
    )


def check(purpose: str, *args: str, **kwargs: Any) -> str:
    """Run one verification step and report failures by purpose, not command line."""
    try:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
            **kwargs,
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"{purpose} failed: {exc.stderr.strip() or exc}") from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"{purpose} failed: {exc}") from exc


def verify_qemu() -> str:
    """Exercise QEMU as its users do; an installed package can still miss files."""
    version = check("QEMU version query", "qemu-system-x86_64", "--version").splitlines()[0]
    with tempfile.TemporaryDirectory() as directory:
        image = str(Path(directory, "probe.qcow2"))
        check("Disk image creation", "qemu-img", "create", "-q", "-f", "qcow2", image, "16M")
        check("Disk image check", "qemu-img", "check", "-q", image)
    # Starting a machine loads the TCG accelerator module and the SeaBIOS
    # firmware, which live in separate packages from the emulator binary.
    check(
        "Machine start",
        "qemu-system-x86_64",
        "-machine",
        "q35",
        "-accel",
        "tcg",
        "-display",
        "none",
        "-nodefaults",
        "-monitor",
        "stdio",
        input="quit\n",
    )
    return version


def verify() -> None:
    """Check the action's outputs and that QEMU works, for the self test."""
    errors = []
    expected = os.environ.get("EXPECTED_CACHE_RESULT", "")
    result = os.environ.get("CACHE_RESULT", "")
    if expected and result != expected:
        errors.append(f"cache result {result!r}, expected {expected!r}")
    entries = os.environ.get("PACKAGE_VERSIONS", "")
    installed = [entry.split("=", 1)[0] for entry in entries.split(",") if entry]
    # The runner images lack these packages, so each must come from a .deb.
    missing = [package for package in packages() if package not in installed]
    if missing:
        errors.append(f"not reported as installed: {' '.join(missing)}")
    if installed:
        # dpkg marks a package `installed` only after its postinst succeeded.
        # dpkg-query fails for unknown names but still lists the known ones.
        query = ["dpkg-query", "-W", "-f=${Package} ${Architecture} ${db:Status-Status}\n"]
        listing = subprocess.run(
            [*query, *installed], capture_output=True, text=True, check=False
        ).stdout
        native = subprocess.run(
            ["dpkg", "--print-architecture"], capture_output=True, text=True, check=True
        ).stdout.strip()
        # The action names packages of foreign architectures with `:arch`.
        statuses = {
            name if arch in (native, "all") else f"{name}:{arch}": status
            for name, arch, status in (line.split(" ", 2) for line in listing.splitlines())
        }
        unconfigured = [
            f"{package} {statuses.get(package, 'unknown')}"
            for package in installed
            if statuses.get(package) != "installed"
        ]
        if unconfigured:
            errors.append(f"not configured by dpkg: {', '.join(unconfigured)}")
    try:
        print(verify_qemu())
    except RuntimeError as exc:
        errors.append(str(exc))
    if errors:
        raise RuntimeError("; ".join(errors))


def apt_policy() -> str:
    """Return `apt-cache policy` for the packages, or its error; a failure must not lose the row."""
    result = subprocess.run(
        ["apt-cache", "policy", *packages()], capture_output=True, text=True, check=False
    )
    return (result.stdout or result.stderr).strip()


def record() -> None:
    """Record duration, cache result and QEMU check as benchmark-result.json."""
    # End timing before verification; include cache save and action overhead.
    end = time.monotonic_ns()
    start_path = Path("benchmark-start.json")
    started = json.loads(start_path.read_text()) if start_path.exists() else {}
    method = os.environ["METHOD"]
    result = os.environ.get("CACHE_RESULT", "")
    blocked = os.environ.get("BLOCKED") == "true"
    errors = []
    version = ""
    if blocked:
        errors.append(NO_SEED)
    else:
        if not started:
            errors.append("measurement did not start")
        if os.environ.get("INSTALL_OUTCOME") != "success":
            errors.append("installation step did not succeed")
        if method in EXPECTED_CACHE_RESULTS and result != EXPECTED_CACHE_RESULTS[method]:
            errors.append(f"unexpected cache result: {result!r}")
        try:
            version = verify_qemu()
        except RuntimeError as exc:
            errors.append(str(exc))
    row = {
        "schema": SCHEMA,
        **{
            key: os.environ[env]
            for key, env in (
                ("run_id", "GITHUB_RUN_ID"),
                ("attempt", "GITHUB_RUN_ATTEMPT"),
                ("sha", "GITHUB_SHA"),
            )
        },
        "started_at": started.get("started_at"),
        "recorded_at": datetime.now(UTC).isoformat(),
        "packages": " ".join(packages()),
        "method": method,
        "runner_image": os.environ.get("ImageOS", ""),
        "runner_image_version": os.environ.get("ImageVersion", ""),
        "duration_seconds": (
            (end - started["monotonic_ns"]) / 1e9 if started and not blocked else None
        ),
        "cache_result": result,
        "outcome": "blocked" if blocked else "failure" if errors else "success",
        "errors": errors,
        "tool_version": version,
        "apt_policy": apt_policy(),
        "package_versions": os.environ.get("PACKAGE_VERSIONS", ""),
    }
    Path("benchmark-result.json").write_text(json.dumps(row, indent=2) + "\n")
    if errors and not blocked:
        raise RuntimeError("; ".join(errors))


def restore_history() -> list[Row]:
    """Read the latest history artifact; API errors must be visible."""
    repository = os.environ["GITHUB_REPOSITORY"]
    pages = json.loads(
        command(
            "gh",
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repository}/actions/artifacts?name=benchmark-history&per_page=100",
        )
    )
    artifacts = [
        a
        for page in pages
        for a in page["artifacts"]
        if not a["expired"] and a["workflow_run"]["head_branch"] == os.environ["GITHUB_REF_NAME"]
    ]
    if not artifacts:
        return []
    # Artifact IDs do not grow with time; the newest artifact is the latest history.
    latest = max(artifacts, key=lambda a: a["created_at"])
    with tempfile.TemporaryDirectory() as directory:
        subprocess.run(
            [
                "gh",
                "run",
                "download",
                str(latest["workflow_run"]["id"]),
                "--repo",
                repository,
                "--name",
                "benchmark-history",
                "--dir",
                directory,
            ],
            check=True,
        )
        return json.loads(Path(directory, "benchmark-history.json").read_text())


def newest(rows: Iterable[Row]) -> Row:
    return max(rows, key=lambda r: r["recorded_at"])


def cell(text: object, limit: int = 200) -> str:
    """Keep free-form error text from breaking the Markdown table."""
    text = " ".join(str(text).split()).replace("|", "\\|")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def difference(median: float | None, baseline: float | None) -> str:
    if median is None or baseline is None:
        return "–"
    delta = median - baseline
    percent = 100 * delta / baseline
    marker = "🟢" if percent <= -5 else "🔴" if percent >= 5 else "⚪"
    return f"{marker} {delta:+.1f} s ({percent:+.0f} %)"


def percentile(values: list[float], share: float) -> float:
    return values[math.ceil(share * len(values)) - 1]


def seconds(value: float) -> str:
    return "∞ (failed)" if value == math.inf else f"{value:.1f}"


def summary(rows: list[Row], current: Sequence[Row] = ()) -> str:
    """Render the Markdown report for the rows of the last WINDOW_DAYS days."""
    cutoff = (datetime.now(UTC) - timedelta(days=WINDOW_DAYS)).isoformat()
    rows = [r for r in rows if r["recorded_at"] >= cutoff]
    package_sets = sorted({r["packages"] for r in rows})
    lines = [
        f"# APT install benchmark: `{' / '.join(package_sets)}`",
        "",
        f"Install time on fresh GitHub-hosted Ubuntu runners over the last {WINDOW_DAYS} days "
        f"({len({r['run_id'] for r in rows})} workflow runs). Lower is better.",
        "",
    ]
    if current:
        missing = [method for method in METHODS if not any(r["method"] == method for r in current)]
        if missing:
            lines += [f"> ⚠️ This run has no measurement for: {', '.join(missing)}.", ""]
    lines += [
        "| Method | This run (s) | Median (s) | vs. baseline | p95 (s) | Worst (s) "
        "| Successful | >60 s |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    failures = []
    blocked = []
    baseline = None
    for method, label in METHODS.items():
        # A hit without a filled entry measures nothing; the seed's failure counts.
        group = [r for r in rows if r["method"] == method and r["outcome"] != "blocked"]
        if skipped := len([r for r in rows if r["method"] == method]) - len(group):
            blocked.append(f"{label}: {skipped} not measured, because the seed failed.")
        succeeded = sorted(r["duration_seconds"] for r in group if r["outcome"] == "success")
        # A failed install is the worst case for the job that needed the packages.
        observed = sorted(succeeded + [math.inf] * (len(group) - len(succeeded)))
        median = statistics.median(succeeded) if succeeded else None
        if method == "plain":
            baseline = median
        this_run = [r for r in current if r["method"] == method]
        now = "–"
        if this_run:
            row = newest(this_run)
            if row["outcome"] == "success":
                now = f"{row['duration_seconds']:.1f}"
            else:
                now = "⏭️ no seed" if row["outcome"] == "blocked" else "❌ failed"
        metrics = "– | – | – | –"
        if observed:
            metrics = " | ".join(
                (
                    f"{median:.1f}" if succeeded else "–",
                    "baseline" if method == "plain" else difference(median, baseline),
                    seconds(percentile(observed, 0.95)),
                    seconds(observed[-1]),
                )
            )
        share = f"{100 * sum(v > 60 for v in observed) / len(observed):.0f} %" if observed else "–"
        ok = f"{len(succeeded)}/{len(group)}" if group else "–"
        if len(succeeded) < len(group):
            ok = f"⚠️ {ok}"
            failed = [r for r in group if r["outcome"] != "success"]
            failures.append((label, len(failed), "; ".join(newest(failed)["errors"])))
        lines.append(f"| {label} | {now} | {metrics} | {ok} | {share} |")
    lines.append("")
    lines += [f"> ⏭️ {note}" for note in blocked] + ([""] if blocked else [])
    if failures:
        lines += ["## Failures", "", "| Method | Failed | Latest error |", "|---|---:|---|"]
        lines += [
            f"| {label} | {count} | {cell(error or 'unknown')} |"
            for label, count, error in failures
        ]
        lines.append("")
    lines += [
        "<details><summary>How to read this</summary>",
        "",
        "- **Time** runs from just before installation until it finishes, including cache"
        " restore and save. Checkout, action download, verification and runner provisioning"
        " are excluded.",
        "- **Median**: typical duration of successful runs. **p95** and **Worst** count failed"
        " runs as infinitely slow, because the job that needed the packages failed."
        " **>60 s**: share of runs slower than a minute or failed.",
        "- **vs. baseline** compares medians with plain `apt-get update` and `install`."
        " 🟢 at least 5 % faster, 🔴 at least 5 % slower, ⚪ in between.",
        "- A run fails if installation fails, the action reports an unexpected cache result,"
        " or the installed QEMU does not work: `qemu-img` must create an image and"
        " `qemu-system-x86_64` must start a machine.",
        "- Plain apt keeps the runner's man-db settings; the action uses its default"
        " `mandb: false`.",
        "- Raw observations, runner images and package versions are in the `benchmark-history`"
        " artifact (JSON/CSV).",
        "",
        "</details>",
    ]
    return "\n".join(lines) + "\n"


def summarize(directory: str, restore: bool) -> None:
    """Merge new results into the history and write the report."""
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
        (r["run_id"], r["attempt"], r["method"]): r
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


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    operations = parser.add_subparsers(dest="operation", required=True)
    steps = {function.__name__: function for function in (prepare, start, record, verify)}
    for name, function in steps.items():
        operations.add_parser(name, help=function.__doc__)
    report = operations.add_parser("summarize", help=summarize.__doc__)
    report.add_argument("directory", help="directory searched for benchmark-result.json files")
    report.add_argument(
        "--restore-history", action="store_true", help="merge the latest history artifact"
    )
    args = parser.parse_args()
    if args.operation == "summarize":
        summarize(args.directory, args.restore_history)
    else:
        steps[args.operation]()


if __name__ == "__main__":
    main()
