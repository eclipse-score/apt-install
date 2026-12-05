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

"""The mirror list that downloads use.

The self test cannot observe which mirror apt tries first, so the order is
checked on the list itself: apt tries lower `priority:` values first.
"""

from pathlib import Path

import pytest

import apt_install
from apt_install import FALLBACK_MIRRORS, Inputs, download_mirrors, expand_mirrors


def inputs(*mirrors: str) -> Inputs:
    return Inputs(
        packages=("jq",),
        restore=True,
        save=False,
        recommends=False,
        mandb=False,
        cache_version="",
        mirrors=mirrors,
    )


@pytest.fixture
def amd64(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(apt_install, "dpkg_architecture", lambda: "amd64")


# As on GitHub-hosted runners, but with priorities out of file order.
RUNNER_MIRRORS = """\
http://azure.archive.ubuntu.com/ubuntu/\tpriority:2
# comment

http://archive.ubuntu.com/ubuntu/\tpriority:1\tarch:amd64
"""


def test_entries_replace_the_runner_mirrors_in_input_order():
    """Without `default`, apt only sees the given mirrors, tried in the given order."""
    mirror_list = expand_mirrors(("https://b.example/", "https://a.example/"), RUNNER_MIRRORS)

    assert mirror_list == "https://b.example/\tpriority:1\nhttps://a.example/\tpriority:2\n"


def test_runner_mirrors_of_equal_priority_stay_equal():
    """apt shuffles mirrors of equal priority, which spreads the load across them."""
    runner_list = "http://a.example/\tpriority:1\nhttp://b.example/\tpriority:1\n"

    mirror_list = expand_mirrors(("default", "https://c.example/"), runner_list)

    assert mirror_list == (
        "http://a.example/\tpriority:1\nhttp://b.example/\tpriority:1\n"
        "https://c.example/\tpriority:2\n"
    )


def test_mirror_urls_get_a_trailing_slash():
    """apt appends archive paths to the URL as it is, so the slash must be there."""
    assert (
        expand_mirrors(("https://m.example/ubuntu",), "")
        == "https://m.example/ubuntu/\tpriority:1\n"
    )


def test_default_inserts_the_runner_mirrors_at_its_position():
    """`default` keeps the runner's order and metadata but ranks after earlier entries."""
    mirror_list = expand_mirrors(("https://fast.example/", "default"), RUNNER_MIRRORS)

    assert mirror_list == (
        "https://fast.example/\tpriority:1\n"
        "http://archive.ubuntu.com/ubuntu/\tarch:amd64\tpriority:2\n"
        "http://azure.archive.ubuntu.com/ubuntu/\tpriority:3\n"
    )


def test_hosted_amd64_runners_try_the_fallback_mirrors_after_their_own(hosted_runner_apt, amd64):
    """Without `mirrors`, independent mirrors follow the runner's own, as last resort."""
    runner_list = (hosted_runner_apt / "apt-mirrors.txt").read_text()

    mirror_list = expand_mirrors(download_mirrors(inputs()), runner_list)

    assert mirror_list == (
        "http://azure.archive.ubuntu.com/ubuntu/\tpriority:1\n"
        f"{FALLBACK_MIRRORS[0]}\tpriority:2\n"
        f"{FALLBACK_MIRRORS[1]}\tpriority:3\n"
    )


def test_explicit_mirrors_leave_out_the_fallback_mirrors(hosted_runner_apt, amd64):
    """`mirrors: default` keeps exactly the runner's mirrors."""
    assert download_mirrors(inputs("default")) == ("default",)


def test_other_architectures_keep_the_runner_list(hosted_runner_apt, monkeypatch):
    """The fallback mirrors carry the amd64 archive only, not ports.ubuntu.com."""
    monkeypatch.setattr(apt_install, "dpkg_architecture", lambda: "arm64")

    assert download_mirrors(inputs()) == ()


def test_runners_without_a_mirror_list_keep_their_sources(tmp_path: Path, monkeypatch, amd64):
    """Self-hosted runners with plain apt sources get no fallback mirrors."""
    monkeypatch.setattr(apt_install, "APT_SOURCES", tmp_path)
    monkeypatch.setattr(apt_install, "MIRROR_LIST", tmp_path / "apt-mirrors.txt")

    assert download_mirrors(inputs()) == ()
