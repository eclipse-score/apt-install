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

"""Fixtures shared by the test modules."""

from pathlib import Path

import pytest

import apt_install


@pytest.fixture
def hosted_runner_apt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """apt sources that read the mirrors from a list, as on GitHub-hosted runners."""
    sources = tmp_path / "apt"
    (sources / "sources.list.d").mkdir(parents=True)
    mirror_list = sources / "apt-mirrors.txt"
    mirror_list.write_text("http://azure.archive.ubuntu.com/ubuntu/\tpriority:1\n")
    (sources / "sources.list.d/ubuntu.sources").write_text(f"URIs: mirror+file:{mirror_list}\n")
    monkeypatch.setattr(apt_install, "APT_SOURCES", sources)
    monkeypatch.setattr(apt_install, "MIRROR_LIST", mirror_list)
    return sources
