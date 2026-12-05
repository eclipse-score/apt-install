<!-- ----------------------------------------------------------------------------
  Copyright (c) 2026 Contributors to the Eclipse Foundation

  See the NOTICE file(s) distributed with this work for additional
  information regarding copyright ownership.

  This program and the accompanying materials are made available under the
  terms of the Apache License Version 2.0 which is available at
  https://www.apache.org/licenses/LICENSE-2.0

  SPDX-License-Identifier: Apache-2.0
----------------------------------------------------------------------------- -->

# How it works

This page explains what the action does in each case. [The README](../README.md)
covers how to use it.

```mermaid
flowchart TD
    plan[Check inputs, derive cache key] --> restore[Restore cache entry]
    restore -->|exact key| hit[Install cached files]
    hit -->|ok| H([hit])
    hit -->|fails| download
    restore -->|older entry or none| download[Update package lists, download]
    download -->|ok| install[Install; save entry if cache-save and the key is new]
    install --> M([miss])
    download -->|fails| older{Older entry restored?}
    older -->|yes| fallback[Install older entry]
    fallback -->|ok| F([fallback])
    fallback -->|fails| again[Download again with the one-hour limit]
    again -->|ok| install
    again -->|fails| E
    older -->|no| E([error])
```

## Cache key

A download only fetches what the system lacks, so an entry fits only systems
that start out like the one that filled it. The key therefore combines:

- the packages, `recommends`, `cache-version` and `mirrors`,
- the runner OS and architecture,
- the runner image version (`ImageVersion`). Without it, as on self-hosted
  runners, the calendar week and a fingerprint of all installed packages take
  its place,
- the current state of the packages that earlier calls of the action in the
  same job installed, upgraded or removed: their versions, or that they are
  gone.

The restore step also accepts the newest entry that differs only in the image
version, in `mirrors` or in what earlier calls installed, which also changes
with the image.
That entry serves only as [fallback](#fallback).

## Cache hit

The action passes the cached `.deb` files to `apt-get install
--no-download`, so apt resolves dependencies, runs maintainer scripts and
registers the packages with dpkg. Files older than what the runner already has
are left out. The runner's package lists may not know the cached versions,
which is why apt gets the files instead of package names. Afterwards the
action:

- marks dependencies as automatically installed, as a normal install does,
- checks that every requested package is installed,
- checks `=version` pins against dpkg, and `/release` requests against the
  version that the download that filled the entry installed. A `/release`
  request for a virtual package cannot be checked, so it never hits.

A hit removes only the packages that apt removed for the download that
filled the entry, for example `libcurl4-openssl-dev` when installing
`libcurl4-gnutls-dev`. A simulation checks this first; if the cached files
would remove anything else, the hit fails. In every failure case the action
continues as on a miss but saves nothing, because GitHub cache entries cannot
be overwritten. Every run on that image downloads again, until
`cache-version` changes or a new image arrives.

## Cache miss

1. `apt-get update` refreshes the package lists, because the runner image's
   lists may name versions the mirrors have already removed. A failure here is
   only a warning, since it may concern a source the packages do not come from.
   Only an update that exceeds its [time limit](#fallback) fails the download.
2. `apt-get install --download-only` downloads what the system lacks.
3. `apt-get install` installs the requested packages from the downloaded
   files, resolved against the fresh lists exactly as a plain
   `apt-get install` would.
4. With `cache-save`, the files are saved as a new cache entry. A failed save
   only costs the next run a download. GitHub limits an entry saved in a pull
   request to that pull request, so by default only the default branch saves:
   its entries serve every branch and pull request, and they stay in use, so
   GitHub's least-recently-used eviction keeps them.

## Fallback

If no entry exists for the current image, the newest entry for the same
packages from an older image is restored but not used yet: new package
versions should reach CI whenever the mirrors work. Only when the download
fails does the action install the older entry, like a cache hit. Any download
failure counts, not only an unreachable mirror; the warning names the cause.
A failed install of the downloaded packages is final: it leaves new versions
unpacked, and apt does not downgrade them to the older entry.

While such an entry is available, the update and the download get time
limits, so a stalled mirror hands over to the fallback quickly: 120 s for the
update, and for the download 300 s plus one second per MB of the older entry.
A mirror that delivers at least 1 MB/s therefore finishes unless the new
download is much larger than the older entry. The update refreshes every apt
source of the runner, so a stalled third-party repository also hands over to
the fallback. If the older entry does not install either, the action downloads
once more with the general limit.

Without a fallback, every apt call only has a limit of one hour, so the
update, download and install together can take several hours: a slow mirror
that still delivers is better than a failure, but a hung apt should not hold
the runner until the job timeout, six hours by default. `timeout-minutes` on
the step sets a tighter overall limit.

## Mirrors

GitHub-hosted runners read their Ubuntu mirrors from
`/etc/apt/apt-mirrors.txt`. For its downloads, the action replaces that list
and restores it afterwards, also when the step is cancelled:

- With `mirrors` set, the list holds exactly those entries. `default` inserts
  the runner's own entries at its position.
- With `mirrors` empty, the runner's entries come first, followed by
  `https://mirror.leaseweb.net/ubuntu/` and `https://mirror.arizona.edu/ubuntu/`.
  The runner's archive hosts share Canonical's DNS; these mirrors do not, so
  they help when all of the runner's mirrors fail outright. They carry the
  amd64 archive only, so other architectures keep the runner's list. Runners
  without `apt-mirrors.txt` keep their sources unchanged.

apt tries lower `priority:` values first and shuffles equal ones, so the
action numbers the entries in the given order. apt retries a failed request
three times without waiting, then moves on to the next mirror. Waiting
between retries would delay that switch by minutes.

The package lists that the update fetched stay in place afterwards. They come
from the mirrors the action used, so after a dated snapshot mirror, later
`apt-get install` steps need their own `apt-get update`.

Mirrors only help when a mirror fails. apt does not switch away from a slow
mirror, and no mirror serves versions that Ubuntu has removed.

## Other details

- An error of the cache service counts as a miss.
- With `mandb: false`, the action sets man-db's `auto-update` debconf
  setting to false and removes `/var/lib/man-db/auto-update`, so no later
  install in the job rebuilds the man page index either. A later call with
  `mandb: true` does not switch it back on, and any call with `mandb: false`
  switches it off. On a persistent self-hosted runner, the setting outlasts
  the job.
- When the step times out or is cancelled, the action stops apt with SIGTERM
  and kills it after 4 s, so apt releases the dpkg lock before later steps
  run. The runner kills the step 10 s after it signals it.
- `package-versions` lists every package whose installed version changed
  during the step, wherever apt took it from.
- After installing, the action deletes its copies of the `.deb` files from
  `RUNNER_TEMP`; the cache keeps them.
