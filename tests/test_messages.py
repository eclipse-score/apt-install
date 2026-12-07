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

"""The one-line explanations of apt failures in warnings and errors.

Users read these in the run summary, often without opening the log, so they
must name the cause from apt's own output.
"""

from apt_install import AptResult

MIRRORS = "mirror+file:/etc/apt/apt-mirrors.txt"


def test_unreachable_mirror_is_named_once():
    """Requests that fail for the same reason collapse into one cause with the first URL."""
    result = AptResult(
        code=100,
        timeout=3600,
        timed_out=False,
        problems=[
            f"W: Failed to fetch {MIRRORS}/dists/noble/InRelease  "
            "Temporary failure resolving 'azure.archive.ubuntu.com'",
            f"W: Failed to fetch {MIRRORS}/dists/noble-updates/InRelease  "
            "Temporary failure resolving 'azure.archive.ubuntu.com'",
            "E: Unable to locate package qemu-system",
        ],
    )

    assert result.reason() == (
        "Temporary failure resolving 'azure.archive.ubuntu.com' "
        f"({MIRRORS}/dists/noble/InRelease and 1 more); "
        "Unable to locate package qemu-system"
    )


def test_removed_package_version_names_the_file():
    """A 404 after Ubuntu removed a version shows which file the mirror lacked."""
    url = "http://azure.archive.ubuntu.com/ubuntu/pool/main/q/qemu/qemu-utils_8.2.2+ds-0ubuntu1.18_amd64.deb"
    result = AptResult(
        code=100,
        timeout=3600,
        timed_out=False,
        problems=[
            f"E: Failed to fetch {url}  404  Not Found [IP: 20.1.2.3 80]",
            "E: Unable to fetch some archives, maybe run apt-get update or try with --fix-missing?",
        ],
    )

    assert result.reason().startswith(f"404  Not Found [IP: 20.1.2.3 80] ({url});")


def test_timeout_says_how_long_apt_had():
    """A stopped apt gives no error of its own, so the limit explains the failure."""
    result = AptResult(code=124, timeout=300, timed_out=True, problems=[])

    assert result.reason() == "apt-get did not finish within 5 min"
