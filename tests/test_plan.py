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

"""The `plan` step: input validation and cache key, as action.yml runs it.

The install step needs sudo, apt and a runner image; the self test in
.github/workflows/test.yml covers it on real runners.
"""

import sys
from collections.abc import Callable
from pathlib import Path

import pytest

import apt_install

Plan = Callable[..., dict[str, str]]


class Failed(Exception):
    """The step failed; the message is its output."""


@pytest.fixture
def plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> Plan:
    """Run `apt_install.py plan` with the action's defaults and return its outputs.

    Keyword arguments override inputs for this run (`cache_version="x"`) or
    set other variables for the rest of the test (`ImageVersion="x"`). A
    failing step raises `Failed` with the error annotation.
    """
    defaults = {
        "packages": "jq",
        "cache_restore": "true",
        "cache_save": "false",
        "recommends": "false",
        "mandb": "false",
        "cache_version": "",
        "mirrors": "",
    }
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("RUNNER_ARCH", "X64")
    monkeypatch.setenv("ImageOS", "ubuntu24")
    monkeypatch.setenv("ImageVersion", "20261129.29")
    monkeypatch.setattr(sys, "argv", ["apt_install.py", "plan"])
    monkeypatch.setattr(apt_install, "installed_versions", dict)

    def run(**overrides: str) -> dict[str, str]:
        for name, value in overrides.items():
            if name not in defaults:
                monkeypatch.setenv(name, value)
        for name, value in defaults.items():
            monkeypatch.setenv(f"INPUT_{name.upper()}", overrides.get(name, value))
        output = tmp_path / "output"
        output.write_text("")
        monkeypatch.setenv("GITHUB_OUTPUT", str(output))
        try:
            apt_install.main()
        except SystemExit:
            raise Failed(capsys.readouterr().out) from None
        return dict(line.split("=", 1) for line in output.read_text().splitlines())

    return run


def test_outputs_key_restore_prefix_and_download_directory(plan, tmp_path):
    """The key names architecture, OS and image; the prefix leaves out the image."""
    outputs = plan()

    assert outputs["restore"] == "true"
    assert outputs["key"] == outputs["restore-prefix"] + "20261129.29"
    assert outputs["restore-prefix"].startswith("apt-install-X64-ubuntu24-")
    assert outputs["directory"].startswith(f"{tmp_path}/apt-install-")


@pytest.mark.parametrize(
    "restore, save, lookup",
    [("true", "false", "true"), ("false", "true", "true"), ("false", "false", "false")],
    ids=["restore only", "save only", "neither"],
)
def test_restore_step_runs_to_restore_or_to_avoid_saving_an_existing_key(
    plan, restore, save, lookup
):
    """With only `cache-save`, the restore step looks up the key without restoring it."""
    outputs = plan(cache_restore=restore, cache_save=save)

    assert (outputs["restore"], outputs["lookup"]) == (restore, lookup)


def test_newer_image_gets_its_own_entry_with_the_same_fallback_prefix(plan):
    """A new runner image misses its exact key but can restore the older entry."""
    old = plan()

    new = plan(ImageVersion="20261206.1")

    assert new["key"] != old["key"]
    assert new["restore-prefix"] == old["restore-prefix"]


@pytest.mark.parametrize(
    "change",
    [{"packages": "jq curl"}, {"recommends": "true"}, {"cache_version": "2"}],
    ids=["packages", "recommends", "cache-version"],
)
def test_inputs_that_change_the_content_get_separate_entries(plan, change):
    """Entries for different content must not serve each other, not even as fallback."""
    default = plan()

    changed = plan(**change)

    assert changed["restore-prefix"] != default["restore-prefix"]
    assert changed["directory"] != default["directory"]


def test_earlier_installs_in_the_job_get_separate_entries_with_the_same_fallback(
    plan, tmp_path, monkeypatch
):
    """An entry fits only the state earlier calls left; that changes with the image."""
    (tmp_path / apt_install.JOB_INSTALLS).write_text("libcurl4-gnutls-dev:amd64\n")
    removed = plan()
    states = [{("libcurl4-gnutls-dev", "amd64"): version} for version in ("8.5.0-2", "8.5.0-3")]
    monkeypatch.setattr(apt_install, "installed_versions", lambda: states[0])
    installed = plan()
    monkeypatch.setattr(apt_install, "installed_versions", lambda: states[1])
    upgraded = plan()
    (tmp_path / apt_install.JOB_INSTALLS).unlink()

    alone = plan()

    entries = [alone, removed, installed, upgraded]
    assert len({entry["key"] for entry in entries}) == 4
    assert len({entry["restore-prefix"] for entry in entries}) == 1


def test_other_mirrors_get_a_separate_entry_with_the_same_fallback(plan, hosted_runner_apt):
    """Snapshot mirrors serve other versions; while switching mirrors, old entries still serve."""
    default = plan()

    snapshot = plan(mirrors="https://snapshot.example/ubuntu/20261201T000000Z/")

    assert snapshot["key"] != default["key"]
    assert snapshot["restore-prefix"] == default["restore-prefix"]


def test_package_order_and_duplicates_do_not_change_the_key(plan):
    """The same package set always maps to the same entry."""
    assert plan(packages="qemu-utils jq")["key"] == plan(packages="jq\n qemu-utils jq")["key"]


def test_without_runner_image_variables_week_and_installed_packages_stand_in(plan, monkeypatch):
    """Self-hosted runners lack ImageOS and ImageVersion; OS, week and package state stand in."""
    monkeypatch.delenv("ImageOS")
    monkeypatch.delenv("ImageVersion")
    monkeypatch.setattr(apt_install, "os_release", lambda: "ubuntu24.04")
    fresh = plan()
    monkeypatch.setattr(apt_install, "installed_versions", lambda: {("jq", "amd64"): "1.7.1-3"})

    used = plan()

    assert fresh["key"].startswith("apt-install-X64-ubuntu24.04-")
    assert "-week-" in fresh["key"]
    assert used["key"] != fresh["key"]
    assert used["restore-prefix"] == fresh["restore-prefix"]


def test_boolean_inputs_are_normalized(plan):
    """action.yml compares the normalized `restore` output, not the raw input."""
    assert plan(cache_restore="TRUE")["restore"] == "true"
    assert plan(cache_restore="true\n")["restore"] == "true"
    assert plan(cache_restore="False")["restore"] == "false"


@pytest.mark.parametrize(
    "inputs, error",
    [
        ({"cache_restore": "yes"}, "`cache-restore` must be `true` or `false`, not 'yes'."),
        ({"recommends": ""}, "`recommends` must be `true` or `false`, not ''."),
        ({"packages": " \n"}, "`packages` is empty."),
        ({"packages": "jq -o Debug::X=1"}, "`packages` has invalid entries: -o"),
        ({"packages": "Jq"}, "`packages` has invalid entries: Jq"),
        ({"packages": "git-"}, "`packages` has invalid entries: git-"),
        ({"packages": "libc6:i386-"}, "`packages` has invalid entries: libc6:i386-"),
        ({"packages": "git/noble-"}, "`packages` has invalid entries: git/noble-"),
        ({"packages": "jq%0Aecho"}, "`packages` has invalid entries: jq%250Aecho"),
        ({"mirrors": "mirror.example"}, "`mirrors` has invalid entries: mirror.example."),
        ({"mirrors": "file:/srv/ubuntu/"}, "`mirrors` has invalid entries: file:/srv/ubuntu/."),
    ],
    ids=[
        "boolean",
        "empty boolean",
        "no packages",
        "apt option",
        "uppercase",
        "removal",
        "removal with architecture",
        "removal with release",
        "workflow command escape",
        "mirror without scheme",
        "local mirror",
    ],
)
def test_invalid_inputs_fail_with_an_error_annotation(plan, inputs, error):
    """Invalid inputs stop the action before it restores or installs anything."""
    with pytest.raises(Failed) as failure:
        plan(**inputs)

    assert f"::error title=apt-install::{error}" in str(failure.value)


def test_accepted_package_forms(plan):
    """Architecture qualifiers, version and release pins, and names ending in `+` are valid."""
    assert plan(packages="libc6:i386 jq=1.7.1-3build1 qemu-utils=1:8.2.2+ds-0ubuntu1 git/noble g++")


@pytest.mark.parametrize(
    "file, content",
    [
        ("ubuntu.sources", "URIs: http://x/ubuntu/\n"),
        ("ubuntu.sources", "# URIs: mirror+file:{list}\nURIs: http://x/ubuntu/\n"),
        ("ubuntu.sources.save", "URIs: mirror+file:{list}\n"),
        (
            "ubuntu.sources",
            "Types: deb\nURIs: mirror+file:{list}\nEnabled: false\n\nTypes: deb\nURIs: http://x/\n",
        ),
    ],
    ids=["other source", "commented out", "backup file", "disabled"],
)
def test_mirrors_need_the_hosted_runner_mirror_list(plan, hosted_runner_apt, file, content):
    """Without active `mirror+file:` sources, `mirrors` could not take effect, so it fails."""
    sources = hosted_runner_apt / "sources.list.d"
    (sources / "ubuntu.sources").unlink()
    (sources / file).write_text(content.format(list=apt_install.MIRROR_LIST))

    with pytest.raises(Failed, match="`mirrors` needs apt sources that use mirror\\+file:"):
        assert plan(mirrors="https://mirror.example/ubuntu/\ndefault\n")


def test_mirrors_are_accepted_on_hosted_runners(plan, hosted_runner_apt):
    """With the hosted runner setup, mirror URLs and `default` pass validation."""
    assert plan(mirrors="https://mirror.example/ubuntu/\ndefault\n")
