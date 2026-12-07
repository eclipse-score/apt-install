<!-- ----------------------------------------------------------------------------
  Copyright (c) 2026 Contributors to the Eclipse Foundation

  See the NOTICE file(s) distributed with this work for additional
  information regarding copyright ownership.

  This program and the accompanying materials are made available under the
  terms of the Apache License Version 2.0 which is available at
  https://www.apache.org/licenses/LICENSE-2.0

  SPDX-License-Identifier: Apache-2.0
----------------------------------------------------------------------------- -->

# apt-install

Install APT packages on GitHub-hosted Ubuntu runners without depending on the
Ubuntu mirrors.

A plain `apt-get install` in CI fails when the runner's package lists are
outdated (`404 Not Found`) or when a mirror stalls until the job times out.
This action keeps the downloaded `.deb` files in the GitHub Actions cache and
installs them from there:

- ✅ **Cache hit:** installs without any network access, in seconds.
- 🔄 **Cache miss:** refreshes the package lists, downloads, installs and fills
  the cache.
- 🛟 **Mirrors down:** installs from the newest older cache entry for the same
  packages.

Packages are installed through apt, as with `apt-get install`: dependencies
are resolved, maintainer scripts run and dpkg knows every package.

## Quick start

```yaml
jobs:
  build:
    runs-on: ubuntu-24.04
    steps:
      - uses: eclipse-score/apt-install@v2.0.0
        with:
          packages: |
            doxygen
            graphviz
```

You need no `apt-get update` before the action and no extra permissions.

## Inputs

| Input | Default | Description |
|---|---|---|
| `packages` | *required* | Packages to install, one per line. Each entry is a package name with optional `:arch`, followed by an optional `=version` or `/release`. |
| `recommends` | `false` | Also install recommended packages, as `apt-get install` does by default. |
| `cache-restore` | `true` | Install from the Actions cache when it has the packages. `false` downloads on every run. |
| `cache-save` | `true` on the default branch | Save downloaded packages as a new cache entry. The default saves only on the default branch, because its entries serve all branches and pull requests, while an entry saved in a pull request serves only that pull request. |
| `cache-version` | `""` | Any text that becomes part of the cache key. Change it to start over with fresh packages, or to keep apart the entries of jobs that set up apt differently (see [Limitations](#limitations)). |
| `mirrors` | `""` | Ubuntu mirrors to download from, one URL per line, tried in order. `default` stands for the runner's own mirrors. Empty means the runner's mirrors, on amd64 runners that read them from `/etc/apt/apt-mirrors.txt` (as GitHub-hosted runners do) followed by two [fallback mirrors](docs/how-it-works.md#mirrors). |
| `mandb` | `false` | Update the man page index after installing. It is slow and rarely needed in CI, so any call with `false` switches it off for the rest of the job. |

The action checks its inputs before it does anything else and fails with a
message that names the wrong input.

## Outputs

| Output | Description |
|---|---|
| `cache-result` | `hit`, `miss` (downloaded, also after a cached entry did not install), `fallback` (the download failed, an older entry was used) or `disabled` (`cache-restore: false`). |
| `package-versions` | The packages this step installed or upgraded, as `package=version` pairs separated by commas; packages of other architectures than the runner's carry `:arch`. Packages whose version did not change are not listed. |

## Examples

Pin a version:

```yaml
        packages: |
          qemu-system
          qemu-utils=1:8.2.2+ds-0ubuntu1.20
```

Try your own mirror first:

```yaml
        packages: qemu-system
        mirrors: |
          https://mirror.example.org/ubuntu/
          default
```

Also save on release branches:

```yaml
        packages: qemu-system
        cache-save: ${{ github.ref_name == 'main' || startsWith(github.ref_name, 'release/') }}
```

React to the cache result:

```yaml
      - id: apt
        uses: eclipse-score/apt-install@v2.0.0
        with:
          packages: qemu-system
      - if: steps.apt.outputs.cache-result == 'fallback'
        run: echo "::warning::Download failed; installed cached packages of an older image."
```

## What to expect

- **First run** for a package set on a runner image: the step downloads the
  packages. It takes about as long as `apt-get update` plus `apt-get install`,
  and the log starts with `Cache miss: downloading the packages.` On the
  default branch, the step saves the packages for later runs.
- **Pull requests** use the entries of the default branch. Until the default
  branch has run on a new runner image, they download, with the default
  branch's entry of the previous image as fallback. A workflow that never
  runs on the default branch needs `cache-save: true` to get a cache.
- **Later runs** on the same image: the step installs from the cache without
  network access.
- **New runner image** (GitHub ships one about weekly): the first run
  downloads again, so updated Ubuntu packages arrive. If the mirrors fail on
  that run, the step installs the packages of the previous image instead and
  logs a warning.
- **Several calls in one job** work, but each one gets its own cache entry.
  One call with all packages is faster and uses less cache space.
- **Stalled mirrors:** while an older entry exists, downloads get time limits
  of a few minutes and the older entry takes over. Without one, for example on
  the first run of a package set, only a limit of one hour per apt call stops
  a slow update or download. Set `timeout-minutes` on the step to fail sooner.

The log names the cache result and the source of the packages in a few lines.
The groups below them hold the full apt output, the mirrors used and the
installed versions.

Each entry takes about the size of the downloaded packages in the
repository's Actions cache. GitHub deletes entries that stay unused for 7 days,
or earlier when the repository exceeds its cache limit.

## Troubleshooting

| You see | Meaning and what to do |
|---|---|
| Warning `The cached packages did not install: …` | The cache entry for this image no longer installs, for example because an earlier step changed the system. The warning names apt's reason. Every run on this image downloads again. Change `cache-version` if it persists. |
| Warning `… Installed the packages of the older cache entry … instead` | The download failed and an older entry served. The warning names the cause, usually a mirror that failed or stalled. Nothing to do; the next run with a working download fetches current packages. |
| Error `Downloading the packages failed: …` | The download failed, and no older entry exists or it did not install either. The message quotes apt's error, for example `404 Not Found` or a connection failure; the "Download packages" group has the full output. For mirror errors, rerun the job or set `mirrors` to a mirror that works. |
| Error `The downloaded packages did not install: …` | The current packages are broken, for example a maintainer script failed. The message quotes apt's or dpkg's error; the "Install packages" group has the full output. An older entry cannot help: apt does not downgrade the packages that were already unpacked. |
| Error `Python 3.12 or newer is required` | The runner is older than Ubuntu 24.04. See [Requirements](#requirements). |
| Packages are older than with `apt-get install` | A cache hit installs the versions of the run that filled the entry. Change `cache-version` for current packages right away. |

## Limitations

- The cache key covers the packages, `recommends`, `cache-version`,
  `mirrors`, the runner image, and what earlier calls of this action in the
  same job installed. It
  does not cover other changes to the system before the step, such as an
  `apt-get install` step, an added PPA or apt pinning. If jobs install the same
  packages after different setup steps, give them different `cache-version`
  values.
- A `=version` pin below the installed version fails, because apt does not
  downgrade unless asked to.
- On self-hosted runners, entries are shared only between runners with the
  same `RUNNER_TEMP` path, because the Actions cache ties entries to their path.

## Requirements

- Ubuntu with apt and passwordless `sudo`.
- Python 3.12 or newer as `/usr/bin/python3`. The action uses the system
  Python, so `actions/setup-python` and virtual environments do not affect it.

GitHub-hosted Ubuntu 24.04 runners and newer meet both. The fallback mirrors
apply to amd64 runners only.

## Migrating from v1

```diff
-      - uses: eclipse-score/apt-install@v1
+      - uses: eclipse-score/apt-install@v2.0.0
         with:
           packages: doxygen graphviz
-          apt_update: true
-          cache: false
```

Workflows that still pass `apt_update` or `cache` keep running: GitHub only
warns about unexpected inputs. `cache: false` then no longer switches the
cache off.

- Remove `apt_update`. A download always refreshes the package lists first,
  and a cache hit needs none. After a hit the lists stay as the runner image
  has them, so later steps that run `apt-get install` themselves need their
  own `apt-get update`.
- Remove `cache: false`. v2 installs cached packages through apt, so the
  cache is safe to use. To keep it off, set both `cache-restore: false` and
  `cache-save: false`.
- Only the default branch saves new cache entries, unless `cache-save` says
  otherwise.
- Remove workflow steps that add fallback mirrors to
  `/etc/apt/apt-mirrors.txt`; the action has them built in.
- The action now needs Python 3.12, so Ubuntu 22.04 runners no longer work.
- The cache format changed, so the first run downloads once.
- Space-separated `packages` keep working.
- `packages` takes only plain entries: no apt options, no removals (`pkg-`)
  and no wildcards such as `pkg=1.2.*`.

## More

- [How it works](docs/how-it-works.md): cache key, fallback, time limits and
  mirrors.
- [Alternatives](docs/alternatives.md): why existing actions and workarounds
  did not fit.
- [Development](docs/development.md): tests, the self test and the benchmark.
