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

"""The benchmark operations as the workflows call them.

GitHub, apt and QEMU are replaced by stubs, so the tests check what the
operations record and report, not the measured numbers.
"""

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import benchmark

ACTION = Path(__file__).resolve().parents[1] / "action.yml"
PACKAGES = "qemu-system qemu-utils"
BASELINE = "| Plain `apt-get update` and `install` (baseline) |"


def observation(duration: float = 10, outcome: str = "success", **extra: object) -> dict:
    """A row of benchmark-result.json, as `record` writes it."""
    return {
        "schema": benchmark.SCHEMA,
        "run_id": "123",
        "attempt": "1",
        "packages": PACKAGES,
        "method": "plain",
        "recorded_at": datetime.now(UTC).isoformat(),
        "duration_seconds": duration,
        "outcome": outcome,
        "errors": [] if outcome == "success" else ["installation step did not succeed"],
        **extra,
    }


def write_results(directory: Path, rows: list[dict]) -> None:
    """Lay out rows as the downloaded raw artifacts of a run."""
    for index, row in enumerate(rows):
        path = directory / str(index)
        path.mkdir(parents=True)
        (path / "benchmark-result.json").write_text(json.dumps(row))


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The checkout in which the workflow steps run."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def recording(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A started cache-hit measurement that `record` can finish."""
    for name, value in {
        "METHOD": "cache-hit",
        "INSTALL_OUTCOME": "success",
        "GITHUB_RUN_ID": "124",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_SHA": "abc",
        "PACKAGES": PACKAGES,
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(benchmark, "apt_policy", lambda: "Installed: (none)")
    start = {"started_at": "2026-01-01T00:00:00+00:00", "monotonic_ns": 0}
    (workdir / "benchmark-start.json").write_text(json.dumps(start))
    return workdir


@pytest.fixture
def self_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """A self test job after a cache hit that installed the QEMU set."""
    monkeypatch.setenv("PACKAGES", PACKAGES)
    monkeypatch.setenv("EXPECTED_CACHE_RESULT", "hit")
    monkeypatch.setenv("CACHE_RESULT", "hit")
    monkeypatch.setenv(
        "PACKAGE_VERSIONS", "qemu-system=1:8.2.2,qemu-utils=1:8.2.2,seabios=1.16.3,libc6:i386=2.39"
    )
    monkeypatch.setattr(benchmark, "verify_qemu", lambda: "QEMU emulator version 8.2.2")


def dpkg_status(statuses: dict[str, str | None]):
    """Stub dpkg on amd64; packages not in `statuses` are installed, None is unknown to dpkg."""

    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[0] == "dpkg":
            return subprocess.CompletedProcess(args, 0, "amd64\n", "")
        assert args[0] == "dpkg-query"
        found = {package: statuses.get(package, "installed") for package in args[3:]}
        lines = [
            f"{package.partition(':')[0]} {package.partition(':')[2] or 'amd64'} {status}\n"
            for package, status in found.items()
            if status
        ]
        return subprocess.CompletedProcess(args, int(None in found.values()), "".join(lines), "")

    return run


def test_warm_retry_uses_latest_successful_seed_and_prepares_without_installing(
    workdir, monkeypatch
):
    """A retried cache-hit job restores the entry of the latest seed that filled it.

    `prepare` also downloads the actions apt-install uses, without running them,
    so the measurement does not include those downloads.
    """
    for name, value in {
        "METHOD": "cache-hit",
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "4",
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_OUTPUT": str(workdir / "output"),
    }.items():
        monkeypatch.setenv(name, value)

    def download(args, **kwargs):
        for attempt, outcome in ((1, "success"), (2, "success"), (3, "failure")):
            seed = Path(args[-1], str(attempt))
            seed.mkdir()
            row = {"attempt": str(attempt), "outcome": outcome}
            (seed / "benchmark-result.json").write_text(json.dumps(row))

    monkeypatch.setattr(benchmark.subprocess, "run", download)
    (workdir / "action.yml").write_text(ACTION.read_text())

    benchmark.prepare()

    assert (workdir / "output").read_text() == "cache-version=benchmark-123-2\n"
    dependencies = (workdir / ".benchmark-dependencies/action.yml").read_text().splitlines()
    uses = [line.strip() for line in dependencies if "uses:" in line]
    assert uses
    assert all("actions/cache/" in line for line in uses), uses
    conditions = [line.strip() for line in dependencies if "if:" in line]
    assert conditions == ["- if: ${{ false }}"] * len(uses)
    assert not (workdir / "benchmark-start.json").exists()


def test_newest_history_of_the_branch_is_restored_from_any_api_page(monkeypatch):
    """The newest history counts, found on any API page; artifact IDs do not follow time."""

    def artifact(id: int, branch: str, run_id: int, created_at: str) -> dict:
        run = {"head_branch": branch, "id": run_id}
        return {"id": id, "expired": False, "workflow_run": run, "created_at": created_at}

    unrelated = artifact(300, "other", 1, "2026-12-07T09:00:00Z")
    latest = artifact(1, "main", 123, "2026-12-07T08:39:14Z")
    older = artifact(2, "main", 122, "2026-12-07T08:37:08Z")
    pages = [{"artifacts": [unrelated] * 100}, {"artifacts": [latest, older]}]
    api_calls = []

    def api(*args):
        api_calls.append(args)
        return json.dumps(pages)

    def download(args, **kwargs):
        history = [observation(run_id=args[3])]
        Path(args[-1], "benchmark-history.json").write_text(json.dumps(history))

    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    monkeypatch.setattr(benchmark, "command", api)
    monkeypatch.setattr(benchmark.subprocess, "run", download)

    history = benchmark.restore_history()

    assert [row["run_id"] for row in history] == ["123"]
    [args] = api_calls
    assert "--paginate" in args
    assert "--slurp" in args


def test_hit_without_a_filled_seed_is_not_measured_but_reported(recording, monkeypatch):
    """A failed seed leaves no entry; the hit job records that instead of a failed hit."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GITHUB_OUTPUT", str(recording / "output"))

    def download(args, **kwargs):
        seed = Path(args[-1], "1")
        seed.mkdir()
        (seed / "benchmark-result.json").write_text('{"attempt": "1", "outcome": "failure"}')

    monkeypatch.setattr(benchmark.subprocess, "run", download)
    benchmark.prepare()
    monkeypatch.setenv("BLOCKED", "true")
    monkeypatch.setenv("INSTALL_OUTCOME", "skipped")
    benchmark.record()

    assert (recording / "output").read_text() == "blocked=true\n"
    hit = json.loads((recording / "benchmark-result.json").read_text())
    hit["recorded_at"] = datetime.now(UTC).isoformat()
    report = benchmark.summary([observation(5, method="cache-hit"), hit], [hit])
    assert "| Action, cache hit | ⏭️ no seed | 5.0 | – | 5.0 | 5.0 | 1/1 | 0 % |" in report
    assert "> ⏭️ Action, cache hit: 1 not measured, because the seed failed." in report
    assert "## Failures" not in report


def test_median_excludes_failures_but_worst_case_counts_them():
    """A failed install is the worst case for the job that needed the packages."""
    with_failure = [observation(d) for d in (1, 2, 60, 100)] + [observation(999, "failure")]
    successful = [observation(d) for d in range(1, 21)]

    reports = benchmark.summary(with_failure), benchmark.summary(successful)

    assert (
        f"{BASELINE} – | 31.0 | baseline | ∞ (failed) | ∞ (failed) | ⚠️ 4/5 | 40 % |" in reports[0]
    )
    assert f"{BASELINE} – | 10.5 | baseline | 19.0 | 20.0 | 20/20 | 0 % |" in reports[1]


def test_summary_limits_window_without_erasing_retained_history():
    """The report covers the last 14 days; older rows stay in the history."""
    old = observation(999, recorded_at=(datetime.now(UTC) - timedelta(days=15)).isoformat())

    report = benchmark.summary([old, observation(5)])

    assert f"{BASELINE} – | 5.0 | baseline | 5.0 | 5.0 | 1/1 | 0 % |" in report


def test_unexpected_cache_result_is_persisted_as_failure(recording, monkeypatch):
    """A cache-hit job that fell back is a failed measurement, not a slow hit."""
    monkeypatch.setenv("CACHE_RESULT", "fallback")
    version = subprocess.CompletedProcess([], 0, stdout="QEMU emulator version 8.2.2", stderr="")
    monkeypatch.setattr(benchmark.subprocess, "run", lambda *args, **kwargs: version)

    with pytest.raises(RuntimeError, match="unexpected cache result"):
        benchmark.record()

    row = json.loads((recording / "benchmark-result.json").read_text())
    assert row["outcome"] == "failure"
    assert row["cache_result"] == "fallback"


def test_summary_retry_deduplicates_and_preserves_history(workdir, monkeypatch):
    """A retried summary counts each observation once and drops other package sets."""
    row = observation()
    older = observation(20, run_id="122")
    graphviz = observation(run_id="121", packages="graphviz")
    monkeypatch.setattr(benchmark, "restore_history", lambda: [graphviz, older, row])
    write_results(workdir / "raw", [row])

    benchmark.summarize("raw", True)

    history = json.loads((workdir / "benchmark-history.json").read_text())
    assert {r["run_id"] for r in history} == {"122", "123"}
    assert "This run has no measurement for: plain-no-update, action-no-cache" in (
        (workdir / "benchmark-summary.md").read_text()
    )


def test_retry_keeps_both_attempts_without_flagging_complete_variants_as_missing(workdir):
    """Rerun jobs add observations; all methods present means nothing is missing."""
    rows = [observation(method=method) for method in benchmark.METHODS]
    rows += [{**row, "attempt": "2"} for row in rows[-2:]]
    write_results(workdir / "raw", rows)

    benchmark.summarize("raw", False)

    assert len(json.loads((workdir / "benchmark-history.json").read_text())) == 7
    assert "no measurement" not in (workdir / "benchmark-summary.md").read_text()


def test_incomplete_install_fails_verification_and_is_explained_in_summary(recording, monkeypatch):
    """An install that misses firmware fails, and the report shows the QEMU error."""
    monkeypatch.setenv("CACHE_RESULT", "hit")

    def qemu(args, **kwargs):
        if "-machine" in args:
            raise subprocess.CalledProcessError(
                1, args, stderr="qemu: could not load PC BIOS 'bios-256k.bin'"
            )
        return subprocess.CompletedProcess(args, 0, stdout="QEMU emulator version 8.2.2\n")

    monkeypatch.setattr(benchmark.subprocess, "run", qemu)

    with pytest.raises(RuntimeError, match="could not load PC BIOS"):
        benchmark.record()

    failed = json.loads((recording / "benchmark-result.json").read_text())
    failed["recorded_at"] = datetime.now(UTC).isoformat()
    rows = [observation(10), observation(20, method="cache-miss"), failed]
    report = benchmark.summary(rows, [failed])
    assert "| Action, cache miss (fills cache) | – | 20.0 | 🔴 +10.0 s (+100 %) |" in report
    assert (
        "| Action, cache hit | ❌ failed | – | – | ∞ (failed) | ∞ (failed) | ⚠️ 0/1 | 100 % |"
        in report
    )
    assert (
        "| Action, cache hit | 1 | "
        "Machine start failed: qemu: could not load PC BIOS 'bios-256k.bin' |" in report
    )


def test_verify_accepts_configured_packages(self_test, monkeypatch, capsys):
    """The self test passes when the outputs match and dpkg configured every package."""
    monkeypatch.setattr(benchmark.subprocess, "run", dpkg_status({}))

    benchmark.verify()

    assert "QEMU emulator version" in capsys.readouterr().out


def test_verify_reports_every_problem(self_test, monkeypatch):
    """The self test names all problems at once, not just the first."""
    monkeypatch.setenv("CACHE_RESULT", "fallback")
    monkeypatch.setenv("PACKAGE_VERSIONS", "qemu-system=1:8.2.2,seabios=1.16.3,ghost=1")
    statuses = {"seabios": "half-configured", "ghost": None}
    monkeypatch.setattr(benchmark.subprocess, "run", dpkg_status(statuses))

    with pytest.raises(RuntimeError) as error:
        benchmark.verify()

    assert str(error.value) == (
        "cache result 'fallback', expected 'hit'; "
        "not reported as installed: qemu-utils; "
        "not configured by dpkg: seabios half-configured, ghost unknown"
    )
