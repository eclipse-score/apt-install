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

"""Version and release pins after a cache hit; the self test installs no pinned packages."""

import pytest

from apt_install import selected_versions, unmet_pins

INSTALLED = {
    ("jq", "amd64"): "1.7.1-3",
    ("libc6", "amd64"): "2.39-0",
    ("libc6", "i386"): "2.38-1",
    ("seabios", "all"): "1.16.3-2",
}


@pytest.mark.parametrize(
    "request_",
    [
        "jq",
        "jq=1.7.1-3",
        "libc6:i386=2.38-1",
        "seabios:amd64=1.16.3-2",
        "jq:native=1.7.1-3",
        "libc6:any=2.38-1",
    ],
)
def test_installed_pins_are_met(request_):
    """Qualifiers match as in apt: `any` matches all, none or `native` the runner's own."""
    assert unmet_pins((request_,), INSTALLED, "amd64", {}) == []


@pytest.mark.parametrize(
    "request_",
    ["jq=1.6-2", "libc6=2.38-1", "libc6:amd64=2.38-1", "libc6:native=2.38-1", "curl=8.5.0-2"],
)
def test_other_or_missing_versions_are_unmet(request_):
    """apt-get --no-upgrade accepts a newer installed version; the pin check does not."""
    assert unmet_pins((request_,), INSTALLED, "amd64", {}) == [request_]


def test_release_pins_are_checked_against_the_version_the_download_selected():
    """A cache hit must not accept a version from another release that the runner already has."""
    filled = selected_versions(("jq/noble", "libc6:i386/noble", "jq"), INSTALLED, "amd64")
    newer = {**INSTALLED, ("jq", "amd64"): "1.8.0-1"}

    assert filled == {"jq/noble": "1.7.1-3", "libc6:i386/noble": "2.38-1"}
    assert unmet_pins(("jq/noble", "libc6:i386/noble"), INSTALLED, "amd64", filled) == []
    assert unmet_pins(("jq/noble", "libc6:i386/noble"), newer, "amd64", filled) == ["jq/noble"]


def test_release_pins_without_a_selected_version_are_unmet():
    """A release pin on a virtual package cannot be checked, so the cache entry does not serve."""
    assert unmet_pins(("man/noble",), INSTALLED, "amd64", {}) == ["man/noble"]
