<!-- ----------------------------------------------------------------------------
  Copyright (c) 2026 Contributors to the Eclipse Foundation

  See the NOTICE file(s) distributed with this work for additional
  information regarding copyright ownership.

  This program and the accompanying materials are made available under the
  terms of the Apache License Version 2.0 which is available at
  https://www.apache.org/licenses/LICENSE-2.0

  SPDX-License-Identifier: Apache-2.0
----------------------------------------------------------------------------- -->

# Alternatives

This page records which existing actions, scripts and workarounds we evaluated
before deciding how this action should cache packages. It reflects the state of
December 2026.

## Requirements

Speed matters less than the worst case and availability:

1. **Bounded worst case.** Installation time must not depend on the state of an
   Ubuntu mirror.
2. **No mirror on a cache hit.** A hit must neither download packages nor
   refresh package lists.
3. **Proper installation.** Packages are installed from `.deb` files through
   apt/dpkg, so maintainer scripts run, dpkg knows the packages, and missing
   dependencies fail visibly instead of leaving broken files behind.
4. **Fresh package lists on a miss.** A miss must not resolve against the
   runner image's outdated lists.

## Observed failure modes

The [benchmark](../.github/workflows/benchmark.yml) installs `qemu-system qemu-utils`
hourly. Between 2026-12-03 and 2026-12-05 it ran into three different mirror
problems:

| Failure | Cause | Affected |
|---|---|---|
| `404 Not Found` on every mirror | The runner image lists a version Ubuntu has removed after publishing an update | Every install without `apt-get update` |
| Job timeout after 15 minutes | `azure.archive.ubuntu.com` served below 30 KB/s | Every install that downloads |
| Slow tail | Same mirror, less extreme | Successful runs took up to 840 s |

A real cache hit was affected by none of these. Its slowest run took 29 s.

These are not one-off events. Recent actions/runner-images issues report the same
symptoms:
- [#14594](https://github.com/actions/runner-images/issues/14594):
  `apt update` stalls for 20+ minutes.
- [#14823](https://github.com/actions/runner-images/issues/14823): apt stays on
  a slow azure node.
- [#15040](https://github.com/actions/runner-images/issues/15040): 15+ silent
  minutes after a mirror failover.
- [#15142](https://github.com/actions/runner-images/issues/15142): downloads
  crawl at 0.3 MB/s.
- [#15297](https://github.com/actions/runner-images/issues/15297): DNS outage for
  the mirror hosts.

A different mirror only helps when the mirror fails outright. apt does not fail
over on slowness, and every mirror removes superseded versions.

## Ready-made actions

| Action | Cached content | Hit without mirror | Key | Fits |
|---|---|---|---|---|
| [awalsh128/cache-apt-pkgs-action](https://github.com/awalsh128/cache-apt-pkgs-action) v1 | Installed files | ✅ | Package names and versions from the current lists | ❌ |
| awalsh128/cache-apt-pkgs-action v2 | Installed files | ✅ | Package names and a `version` input | ❌ |
| [gerlero/apt-install](https://github.com/gerlero/apt-install) | `.deb` files | ⚠️ only with `update: false` and an exact hit | Package names and versions from a dry run | ❌ |
| [daaku/gh-action-apt-install](https://github.com/daaku/gh-action-apt-install) | Installed files | ✅ | Package names and a `version` input | ❌ |
| [Eeems-Org/apt-cache-action](https://github.com/Eeems-Org/apt-cache-action) and its forks | `.deb` files | ❌ always runs `apt-get update` | Candidate versions after an update | ❌ |

Notes:

- **awalsh128 v1 and v2.** Both archive installed files and bypass dpkg on
  restore: dpkg does not know the restored packages, and maintainer scripts only
  run on request. If a newer runner image lacks a dependency that was
  preinstalled when the cache was filled, the restore succeeds and leaves broken
  files. There is no way to switch off recommended packages, and no fallback to
  an older entry.
  - v1 always runs `apt-get update` on a miss and derives the key from the stale
    lists.
  - v2 (released 2026-12-04) keys on package names only and documents the
    stalled-mirror problem.
- **gerlero/apt-install.** It installs `.deb` files with `dpkg`, which matches
  requirement 3.
  - With the default `update: true`, every run, including a hit, refreshes the
    lists from the mirror.
  - With `update: false`, a miss downloads against stale lists and runs into the
    404 described above.
  - Its install loop `while ! dpkg --install …; do :; done` retries a permanent
    failure until the job times out.

## Patterns in other repositories

Several projects solved the problem with a few lines in their own workflows:

- **[archivey-dev/archivey#1507](https://github.com/archivey-dev/archivey/pull/1507)**
  is the closest match.
  - The cache key contains `ImageOS`, `ImageVersion`, the architecture and a hash
    of the package list and the action itself.
  - A hit runs `apt-get install --no-download -o Dir::Cache::archives=<cache>
    <cache>/*.deb`, which never goes online. If that fails, the miss path takes
    over.
  - A miss refreshes the lists, downloads with `--download-only` into the cache
    directory, installs from there and saves the entry. Each network call is
    wrapped in `timeout 120`.
  - A cache service error counts as a miss.
- **[WhlteAdmln/bot-obormot#175](https://github.com/WhlteAdmln/bot-obormot/pull/175)**
  fills a `.deb` cache in a nightly workflow under a dated key. Jobs restore the
  newest entry by prefix, then run `apt-get update` and download only what is
  missing. This reduces downloads but still needs the mirror.
- **[forsbergplustwo/github-actions#11](https://github.com/forsbergplustwo/github-actions/pull/11)**
  caches `/var/cache/apt/archives/*.deb` with `restore-keys`. It still needs the
  mirror.

Details these projects ran into:
- apt downloads as the `_apt` user, so it needs write access to the `partial/`
  directory.
- The `partial/` directory and the `lock` file must be removed before saving the
  cache.
- `actions/cache` cannot restore into the root-owned `/var/cache/apt/archives`
  unless its ownership is changed first.

## Mirror workarounds

These only help on a cache miss:

- **[vegardit/fast-apt-mirror.sh](https://github.com/vegardit/fast-apt-mirror.sh)**
  health-checks and speed-tests mirrors, switches to the fastest one, and sets
  `Acquire::Retries`.
- **Switching to `archive.ubuntu.com`.** The awalsh128 v2 caveats suggest this
  for stalled downloads.
- **Adding entries to `/etc/apt/apt-mirrors.txt`.** apt then tries further
  mirrors when one fails. This does not help with slow mirrors or removed
  versions.
- **A `timeout` around every apt call.** It turns an endless stall into a fast
  failure.

## Conclusion

No ready-made action meets all four requirements:
- awalsh128 bypasses dpkg.
- gerlero/apt-install either always contacts the mirror or misses with stale
  lists.
- The remaining actions always run `apt-get update`.

The archivey pattern meets them with little code. This action follows that
pattern and adds three things:
- **A fallback** to the newest entry for the same package set. It is used only
  when downloading fails, so new package versions still arrive whenever the
  mirrors work.
- **A hardened download** with retries, and with time limits of minutes
  while an older entry can take over. Without one, a stalled mirror can still
  hold the job for up to an hour.
- **Independent fallback mirrors** after the runner's own, and a `mirrors`
  input that replaces the runner's mirror list for the action's downloads.
