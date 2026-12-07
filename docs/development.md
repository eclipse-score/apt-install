<!-- ----------------------------------------------------------------------------
  Copyright (c) 2026 Contributors to the Eclipse Foundation

  See the NOTICE file(s) distributed with this work for additional
  information regarding copyright ownership.

  This program and the accompanying materials are made available under the
  terms of the Apache License Version 2.0 which is available at
  https://www.apache.org/licenses/LICENSE-2.0

  SPDX-License-Identifier: Apache-2.0
----------------------------------------------------------------------------- -->

# Development

The action runs `src/apt_install.py` with the Python standard library only.
[uv](https://docs.astral.sh/uv/) manages the development tools:

```sh
uv run pytest                   # unit tests
uvx pre-commit run --all-files  # ruff, pyrefly, actionlint, yamlfmt, copyright headers
```

## Tests

- The [self test](../.github/workflows/test.yml) runs the action on real
  runners for every pull request: cache miss, hit and fallback,
  `cache-restore: false`, `mirrors`, the remaining inputs and input
  validation. It installs the benchmark's QEMU set and checks it with
  `benchmark.py verify`: the outputs, dpkg's state of every installed
  package, and a QEMU machine start.
- The pytest suite covers what needs no root: the `plan` step (input
  validation and cache key), the mirror list for downloads, the version pin
  check, and the benchmark operations.

## Benchmark

The [benchmark workflow](../.github/workflows/benchmark.yml) runs hourly at
minute 17 on Ubuntu 24.04, with a manual trigger for trials. It installs
`qemu-system qemu-utils`, the QEMU set of SCORE's shared Bazel workflow.

Fresh runners compare five methods:

- plain `apt-get update` and `install` (the baseline),
- plain `apt-get install` with the image's package lists,
- the action with `cache-restore: false`,
- a cache miss, which fills the entry,
- a cache hit of that entry in a later job.

Each measurement starts just before installation and includes cache restore and
save. A run fails if installation fails, the action reports an unexpected cache
result, or QEMU does not work: `qemu-img` must create an image and
`qemu-system-x86_64` must start a machine. Installation steps time out after
12 minutes, so a stalled mirror counts as a failed run. If the cache miss
fails to fill the entry, the cache hit is not measured; the report lists it
separately, since the failed miss already counts.

The job summary covers the last 14 days. For each method it shows:

- the median of successful runs,
- the p95 and the worst case, both counting failed runs as infinitely slow,
- the success rate and the share of runs above 60 seconds,
- the latest error.

Raw and cumulative JSON/CSV artifacts are kept for 90 days. To download them,
run `gh run download RUN_ID --repo eclipse-score/apt-install --name
benchmark-history`. To rebuild a report from raw artifacts, run `python3
benchmark/benchmark.py summarize PATH`.
