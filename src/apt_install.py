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

"""Install APT packages from .deb files kept in the GitHub Actions cache.

action.yml calls this script twice, around `actions/cache/restore`:

- `plan` validates the inputs and derives the cache key.
- `install` installs from an exact cache hit without contacting any mirror.
  Otherwise it downloads the packages with fresh package lists. If the mirrors
  fail, it falls back to the newest cache entry for the same package set.

docs/how-it-works.md describes the behavior; docs/alternatives.md explains why.
"""

import hashlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import NamedTuple

# Bump when the content of a cache entry or the way it is filled changes.
SCHEMA = 1
# Time limits while a fallback entry can serve. A working mirror needs
# seconds for the update and delivers at least 1 MB/s; a stalled one would
# otherwise hold the job until it times out.
UPDATE_TIMEOUT = 120
DOWNLOAD_TIMEOUT = 300
SECONDS_PER_MB = 1
# Applies to every other apt call. A slow mirror that still delivers is better
# than a failure, but a hung apt would hold the runner until the job timeout,
# six hours by default.
MAX_TIMEOUT = 60 * 60
# Exit codes when `timeout` stopped apt-get: 124 after SIGTERM, and -9 when
# it had to kill its process group, which sudo passes on as its own death.
TIMED_OUT = (124, -signal.SIGKILL)
# Lines of apt's and dpkg's error output that explain a failure.
PROBLEM = re.compile(r"E: |W: Failed to fetch |dpkg: error")
# apt's report of a failed request: the URL, then the cause.
FAILED_FETCH = re.compile(r"Failed to fetch (\S+)\s+(.+)")
# Seconds apt gets to stop after SIGTERM before `timeout` kills it.
KILL_AFTER = 4
# Marks a complete cache entry, even one without .deb files because the image
# already ships every package.
MANIFEST = "apt-install.json"
# Lists the `package:arch` that earlier calls in the job installed, upgraded
# or removed, in RUNNER_TEMP.
JOB_INSTALLS = "apt-install-installed.txt"
MIRROR_LIST = Path("/etc/apt/apt-mirrors.txt")
APT_SOURCES = Path("/etc/apt")
# Tried after the runner's own mirrors when `mirrors` is empty. They do not
# share the Canonical DNS of the runner's archive hosts, so they help when
# those fail outright. They mirror the amd64 archive only.
FALLBACK_MIRRORS = ("https://mirror.leaseweb.net/ubuntu/", "https://mirror.arizona.edu/ubuntu/")
# man-db's dpkg trigger rebuilds its index only while this file exists.
MAN_DB_AUTO_UPDATE = Path("/var/lib/man-db/auto-update")

# A package name with optional `:arch`, followed by an optional `=version` or
# `/release`, as `apt-get install` accepts them. apt-get would read an entry
# starting with `-` as an option and any entry ending in `-` as a removal.
PACKAGE = re.compile(
    r"[a-z0-9][a-z0-9+.-]*[a-z0-9+.](:[a-z0-9-]+)?(=[A-Za-z0-9.+~:_-]+|/[A-Za-z0-9.+_-]+)?(?<!-)"
)
# apt uses .deb files of file: repositories in place instead of downloading
# them into the cache directory, so only network mirrors work.
MIRROR = re.compile(r"https?://\S+|default")
# The values @actions/core's getBooleanInput accepts.
BOOLEANS = {
    "true": True,
    "True": True,
    "TRUE": True,
    "false": False,
    "False": False,
    "FALSE": False,
}


class Failure(RuntimeError):
    """An error the user has to act on."""


class DownloadError(Failure):
    """The mirrors did not deliver the packages; a fallback entry can serve."""


class Unusable(Exception):
    """A cache entry did not install; the message says why."""


@dataclass(frozen=True)
class Inputs:
    """The action inputs, which action.yml passes as INPUT_* variables."""

    packages: tuple[str, ...]
    restore: bool
    save: bool
    recommends: bool
    mandb: bool
    cache_version: str
    mirrors: tuple[str, ...]

    @classmethod
    def from_env(cls) -> "Inputs":
        # Lists are documented as one entry per line. No entry can contain
        # whitespace, so spaces separate entries as well, as in v1.
        packages = tuple(sorted(set(os.environ.get("INPUT_PACKAGES", "").split())))
        if not packages:
            raise Failure("`packages` is empty.")
        invalid = [package for package in packages if not PACKAGE.fullmatch(package)]
        if invalid:
            raise Failure(f"`packages` has invalid entries: {' '.join(invalid)}")
        mirrors = tuple(os.environ.get("INPUT_MIRRORS", "").split())
        invalid = [mirror for mirror in mirrors if not MIRROR.fullmatch(mirror)]
        if invalid:
            raise Failure(
                f"`mirrors` has invalid entries: {' '.join(invalid)}. "
                "Use http:// or https:// URLs, or `default`."
            )
        return cls(
            packages=packages,
            restore=boolean("cache-restore"),
            save=boolean("cache-save"),
            recommends=boolean("recommends"),
            mandb=boolean("mandb"),
            cache_version=os.environ.get("INPUT_CACHE_VERSION", ""),
            mirrors=mirrors,
        )

    def install_options(self) -> list[str]:
        return [] if self.recommends else ["--no-install-recommends"]


def boolean(name: str) -> bool:
    value = os.environ.get(f"INPUT_{name.upper().replace('-', '_')}", "").strip()
    if value not in BOOLEANS:
        raise Failure(f"`{name}` must be `true` or `false`, not {value!r}.")
    return BOOLEANS[value]


def output(name: str, value: object) -> None:
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
        stream.write(f"{name}={value}\n")


def log(message: str, command: str | None = None) -> None:
    """Print a line, optionally as a workflow command such as `warning`."""
    if command:
        # The runner decodes these in command data; messages quote user input.
        for character, escaped in (("%", "%25"), ("\r", "%0D"), ("\n", "%0A")):
            message = message.replace(character, escaped)
        message = f"::{command} title=apt-install::{message}"
    print(message, flush=True)


@contextmanager
def group(title: str) -> Generator[None]:
    """Fold the output of the block in the job log."""
    log(f"::group::{title}")
    try:
        yield
    finally:
        log("::endgroup::")


# --- Cache key ------------------------------------------------------------------------------------


class CacheKey(NamedTuple):
    key: str
    # Shared by the entries of all runner images, for the fallback.
    prefix: str
    # Identifies the package set; names the download directory.
    digest: str


def cache_key(inputs: Inputs, earlier: list[str], system: str, image: str, arch: str) -> CacheKey:
    """Derive the key from everything that decides which .deb files an entry holds.

    A download only fetches what the system lacks, so besides the inputs and
    the runner image, what earlier calls in the job installed belongs to the
    identity of an entry. The mirrors do as well, since mirrors such as dated
    snapshots serve other versions. Like the image, both go only into the
    exact key: an entry from before a change of either can still serve as
    fallback, for example while a job switches mirrors during an outage. A
    fallback that lacks a dependency fails to install instead of installing
    something wrong.
    """
    identity = json.dumps(
        {
            "schema": SCHEMA,
            "packages": inputs.packages,
            "recommends": inputs.recommends,
            "version": inputs.cache_version,
        },
        sort_keys=True,
    )
    digest = hashlib.sha256(identity.encode()).hexdigest()[:16]
    prefix = f"apt-install-{arch}-{system}-{digest}-"
    key = prefix + image
    if earlier or inputs.mirrors:
        variant = json.dumps({"earlier": earlier, "mirrors": inputs.mirrors})
        key += "-" + hashlib.sha256(variant.encode()).hexdigest()[:8]
    return CacheKey(key, prefix, digest)


def job_installs() -> list[str]:
    """Return the current state of the packages that earlier calls in this job changed.

    The state, not the history, decides what a download lacks: versions differ
    after a fallback, and conflicting packages replace each other.
    """
    path = Path(os.environ["RUNNER_TEMP"], JOB_INSTALLS)
    if not path.is_file():
        return []
    installed = installed_versions()
    state = []
    for name in sorted(set(path.read_text().split())):
        package, _, arch = name.partition(":")
        state.append(f"{name}={installed.get((package, arch), '-')}")
    return state


def system_state() -> str:
    """Return a fingerprint of all installed packages and their versions."""
    state = sorted(
        f"{package}:{arch}={version}" for (package, arch), version in installed_versions().items()
    )
    return hashlib.sha256("\n".join(state).encode()).hexdigest()[:8]


def os_release() -> str:
    """Return e.g. `ubuntu24.04`, for runners that do not set ImageOS."""
    lines = Path("/etc/os-release").read_text().splitlines()
    fields = dict(line.split("=", 1) for line in lines if "=" in line)
    return "".join(fields.get(key, "").strip('"') for key in ("ID", "VERSION_ID"))


def plan() -> None:
    inputs = Inputs.from_env()
    if inputs.mirrors and not uses_mirror_list():
        raise Failure(
            f"`mirrors` needs apt sources that use mirror+file:{MIRROR_LIST}, "
            "as on GitHub-hosted Ubuntu runners."
        )
    # The runner image decides which dependencies are preinstalled and therefore
    # missing from an entry, so each image gets its own entry. Self-hosted
    # runners have no image version; there, the installed packages stand in
    # for it, and the calendar week rotates entries at a similar pace.
    image = os.environ.get("ImageVersion") or f"week-{date.today():%G-%V}-{system_state()}"
    earlier = job_installs()
    key = cache_key(
        inputs,
        earlier,
        os.environ.get("ImageOS") or os_release(),
        image,
        os.environ.get("RUNNER_ARCH", "unknown"),
    )
    log(f"Packages: {' '.join(inputs.packages)}")
    cached = inputs.restore or inputs.save
    log(f"Cache key: {key.key}" if cached else "Cache: disabled")
    if cached and earlier:
        with group("The key covers what earlier calls in this job changed"):
            log("\n".join(earlier))
    output("restore", str(inputs.restore).lower())
    output("lookup", str(cached).lower())
    output("key", key.key)
    output("restore-prefix", key.prefix)
    directory = Path(os.environ["RUNNER_TEMP"], f"apt-install-{key.digest}")
    # Only the restore step may fill the directory, not an earlier call in the job.
    if directory.exists():
        run("sudo", "rm", "-rf", str(directory))
    output("directory", directory)


# --- apt and dpkg ---------------------------------------------------------------------------------


class Deb(NamedTuple):
    path: Path
    package: str
    version: str
    arch: str


def run(
    *args: str,
    check: bool = True,
    stdin: str | None = None,
    quiet: bool = False,
    problems: list[str] | None = None,
) -> int:
    """Run a command with its output in the job log and return its exit code.

    With `check`, a non-zero exit code fails the step. `problems` collects the
    lines of the error output that explain a failure.
    """
    log("+ " + " ".join(args))
    # sudo ignores signals from its parent's process group, expecting the
    # command to receive them directly, so it gets its own group.
    with subprocess.Popen(
        args,
        text=True,
        errors="replace",
        stdin=None if stdin is None else subprocess.PIPE,
        stdout=subprocess.DEVNULL if quiet else None,
        stderr=None if problems is None else subprocess.PIPE,
        process_group=0,
    ) as process:
        try:
            if process.stderr:
                for line in process.stderr:
                    print(line, end="", file=sys.stderr, flush=True)
                    if problems is not None and PROBLEM.match(line):
                        problems.append(line.strip())
                process.wait()
            else:
                process.communicate(stdin)
        except BaseException:
            # On a timeout or cancellation, stop the command before the job
            # goes on, so that apt releases the dpkg lock and the download
            # directory. sudo passes SIGTERM on to the command, but not the
            # SIGKILL that subprocess.run would send; apt() kills what does
            # not stop. The runner kills the step 10 s after its first
            # signal, so the wait leaves time to restore the mirror list.
            process.terminate()
            try:
                process.wait(timeout=KILL_AFTER + 1)
            except subprocess.TimeoutExpired:
                process.kill()
            raise
    if check and process.returncode:
        raise Failure(f"`{' '.join(args)}` failed with exit code {process.returncode}.")
    return process.returncode


@dataclass(frozen=True)
class AptResult:
    code: int
    timeout: int
    timed_out: bool
    # The lines of apt's error output that explain a failure.
    problems: list[str]

    @property
    def ok(self) -> bool:
        return self.code == 0

    def reason(self) -> str:
        """Explain a failure in one line, for warnings and errors.

        Failed requests are grouped by their cause, such as one unreachable
        host, and name the first URL.
        """
        if self.timed_out:
            return f"apt-get did not finish within {duration(self.timeout)}"
        causes: dict[str, list[str]] = {}
        for problem in self.problems:
            text = re.sub(r"^[EW]: ", "", problem)
            if fetch := FAILED_FETCH.fullmatch(text):
                causes.setdefault(fetch[2], []).append(fetch[1])
            else:
                causes.setdefault(text, [])
        details = []
        for cause, urls in list(causes.items())[:3]:
            more = f" and {len(urls) - 1} more" if len(urls) > 1 else ""
            details.append(f"{cause} ({urls[0]}{more})" if urls else cause)
        return "; ".join(details) or f"apt-get exit code {self.code}"


def duration(seconds: float) -> str:
    return f"{seconds:.0f} s" if seconds < 120 else f"{seconds / 60:.0f} min"


def apt(*args: str, timeout: int = MAX_TIMEOUT) -> AptResult:
    # `timeout` passes signals on to apt and its dpkg and maintainer scripts,
    # and kills them if they are still running after KILL_AFTER seconds.
    command = ["sudo", "env", "DEBIAN_FRONTEND=noninteractive"]
    command += ["timeout", f"--kill-after={KILL_AFTER}", str(timeout)]
    command += ["apt-get", "-q", "-y", "-o", "DPkg::Lock::Timeout=120"]
    # Keep changed configuration files instead of asking, which fails without a terminal.
    command += ["-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold"]
    # Retry at once: the default delay between retries on the same mirror
    # holds back the switch to the next mirror in the list by minutes.
    command += ["-o", "Acquire::Retries=3", "-o", "Acquire::Retries::Delay=false"]
    problems: list[str] = []
    started = time.monotonic()
    code = run(*command, *args, check=False, problems=problems)
    # Tell a timeout from other kills, such as by the OOM killer.
    timed_out = code in TIMED_OUT and time.monotonic() - started >= timeout
    return AptResult(code, timeout, timed_out, problems)


def archives(directory: Path) -> list[str]:
    """Make apt use the directory instead of /var/cache/apt/archives."""
    return ["-o", f"Dir::Cache::archives={directory}/"]


def debs(directory: Path) -> list[Deb]:
    """Return the .deb files of a directory with the package they hold, as dpkg names it.

    File names do not tell reliably: on Ubuntu 26.04, the files of amd64v3
    variants end in `_amd64v3.deb`, but dpkg installs them as amd64.
    """
    result = []
    for path in sorted(directory.glob("*.deb")):
        fields = "--showformat=${Package}\t${Version}\t${Architecture}"
        package, version, arch = command_output("dpkg-deb", "--show", fields, str(path)).split("\t")
        result.append(Deb(path, package, version, arch))
    return result


Installed = dict[tuple[str, str], str]


def dpkg_state() -> str:
    """Return name, architecture, version and status of every package dpkg knows."""
    return subprocess.run(
        ["dpkg-query", "-W", "-f=${Package}\t${Architecture}\t${Version}\t${db:Status-Status}\n"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def installed_versions() -> Installed:
    """Return the version of every installed package by name and architecture."""
    rows = (line.split("\t") for line in dpkg_state().splitlines())
    return {
        (package, arch): version for package, arch, version, status in rows if status == "installed"
    }


def apt_name(package: str, arch: str, native: str) -> str:
    """Name a package as apt does: with `:arch` only for foreign architectures."""
    return package if arch in (native, "all") else f"{package}:{arch}"


def at_least(installed: str, version: str) -> bool:
    command = ["dpkg", "--compare-versions", installed, "ge", version]
    return subprocess.run(command, check=False).returncode == 0


def by_apt_name(installed: Installed, native: str) -> dict[str, str]:
    """Key the installed versions by apt's names, which a switch to or from `all` keeps."""
    return {
        apt_name(package, arch, native): version for (package, arch), version in installed.items()
    }


def missing(directory: Path, installed: dict[str, str], native: str) -> list[Deb]:
    """Return the .deb files of the directory that are newer than what is installed."""
    # An entry from an older image may hold versions the image now ships newer.
    return [
        deb
        for deb in debs(directory)
        if (name := apt_name(deb.package, deb.arch, native)) not in installed
        or not at_least(installed[name], deb.version)
    ]


def install_downloaded(directory: Path, inputs: Inputs) -> None:
    """Install the requests from freshly downloaded files, as a normal install does.

    The package lists are fresh, so apt resolves the requests just as the
    download did, including replacements of conflicting packages and the
    automatic marks of dependencies. Without --no-download, apt can also use
    packages of local `file:` sources, which it does not copy into the
    directory.
    """
    options = [*archives(directory), *inputs.install_options()]
    with group("Install packages"):
        result = apt("install", *options, *inputs.packages)
        tidy(directory)
    if not result.ok:
        # A failed install leaves new versions unpacked, which apt does not
        # downgrade to a fallback entry, so this failure is final.
        raise Failure(
            f"The downloaded packages did not install: {result.reason()}. "
            'The "Install packages" group above has apt\'s full output.'
        )


def install_cached(directory: Path, inputs: Inputs) -> None:
    """Install the requests from a cache entry, without package lists that match it.

    The runner's package lists may not know the cached versions, so apt gets
    the files themselves. Raise Unusable unless the requests are installed
    afterwards.
    """
    try:
        native = dpkg_architecture()
        installed = by_apt_name(installed_versions(), native)
        automatic = set(command_output("apt-mark", "showauto").split())
        files = missing(directory, installed, native)
        manifest = json.loads((directory / MANIFEST).read_text())
        recorded = set(manifest.get("removes", []))
        selected = dict(manifest.get("selected", {}))
    except (subprocess.CalledProcessError, OSError, ValueError, AttributeError, TypeError) as error:
        # A damaged entry is treated like one that does not install.
        raise Unusable(f"reading the entry failed: {describe(error)}") from None
    # apt treats every file on its command line as requested, so a cached
    # dependency could replace a conflicting alternative the job already has.
    # A hit may only remove what the download that filled the entry removed;
    # anything else fails the install, and a download then resolves the
    # dependencies as a normal install does.
    options = ["--no-download", *archives(directory), *inputs.install_options()]
    paths = [str(deb.path) for deb in files]
    with group("Install cached packages"):
        if files:
            if not recorded:
                options_first = [*options, "--no-remove"]
            elif (planned := planned_removals(*options, *paths)) <= recorded:
                options_first = options
            else:
                extra = ", ".join(sorted(planned - recorded))
                raise Unusable(f"installing them would also remove {extra}")
            if not (result := apt("install", *options_first, *paths)).ok:
                raise Unusable(result.reason())
        # apt marked every file as manually installed. A normal install marks
        # new packages automatic unless requested and keeps the marks of
        # upgraded ones, so mark these automatic first...
        unmarked = [
            f"{deb.package}:{deb.arch}"
            for deb in files
            if (name := apt_name(deb.package, deb.arch, native)) not in installed
            or name in automatic
        ]
        if unmarked and run("sudo", "apt-mark", "auto", *unmarked, check=False, quiet=True):
            raise Unusable("marking the dependencies as automatically installed failed")
        # ...and let apt mark what it selects for the requests as manual, as it
        # does for every package named on the command line. This also fails if
        # a request is not installed. Without pins, the requests do not depend
        # on the runner's package lists; --no-upgrade keeps newer versions.
        requests = sorted({name_and_arch(package) for package in inputs.packages})
        if not (result := apt("install", "--no-upgrade", "--no-remove", *options, *requests)).ok:
            raise Unusable(result.reason())
    try:
        mismatches = unmet_pins(inputs.packages, installed_versions(), native, selected)
    except subprocess.CalledProcessError as error:
        raise Unusable(f"checking the installed versions failed: {describe(error)}") from None
    if mismatches:
        raise Unusable(f"the installed versions do not match {', '.join(mismatches)}")


def describe(error: Exception) -> str:
    """Return the message of an error, with the error output of a failed command."""
    stderr = getattr(error, "stderr", None)
    return f"{error} {stderr.strip()}" if stderr else str(error)


def command_output(*args: str) -> str:
    return subprocess.run(args, capture_output=True, text=True, check=True).stdout


def planned_removals(*args: str) -> set[str]:
    """Return the packages `apt-get install` would remove; raise Unusable if it would fail."""
    result = subprocess.run(
        ["apt-get", "-s", "-q", "install", *args], capture_output=True, text=True, check=False
    )
    if result.returncode:
        log(result.stderr.strip())
        errors = [
            line.removeprefix("E: ") for line in result.stderr.splitlines() if PROBLEM.match(line)
        ]
        raise Unusable("; ".join(errors[:3]) or "apt cannot install them")
    # With APT::Get::Purge, apt purges instead of removing.
    lines = result.stdout.splitlines()
    return {line.split()[1] for line in lines if line.startswith(("Remv ", "Purg "))}


def name_and_arch(package: str) -> str:
    """Strip a `=version` or `/release` pin from a request."""
    return re.split("[=/]", package, maxsplit=1)[0]


def arch_matches(requested: str, installed: str, native: str) -> bool:
    """Match a `:arch` qualifier as apt does, including `any`, `native` and `all` packages."""
    requested = native if requested in ("", "native") else requested
    return requested in ("any", installed) or installed == "all"


def installed_matches(request: str, installed: Installed, native: str) -> list[str]:
    """Return the installed versions of the package a request names."""
    name, _, arch = name_and_arch(request).partition(":")
    return [
        version
        for (package, package_arch), version in installed.items()
        if package == name and arch_matches(arch, package_arch, native)
    ]


def selected_versions(
    packages: tuple[str, ...], installed: Installed, native: str
) -> dict[str, str]:
    """Return the version apt installed for each `/release` request, to check cache hits against."""
    selected = {}
    for package in packages:
        if "/" in package and len(versions := installed_matches(package, installed, native)) == 1:
            selected[package] = versions[0]
    return selected


def unmet_pins(
    packages: tuple[str, ...], installed: Installed, native: str, selected: dict[str, str]
) -> list[str]:
    """Return the requests whose pinned or selected version is not installed.

    `=version` requests name their version. For `/release` requests, `selected`
    holds the version the download that filled the entry installed; without
    one, as for virtual packages, the request cannot be checked and is unmet.
    """
    unmet = []
    for package in packages:
        if "=" in package:
            version = package.partition("=")[2]
        elif "/" in package:
            version = selected.get(package)
        else:
            continue
        if version not in installed_matches(package, installed, native):
            unmet.append(package)
    return unmet


def disable_man_db_updates() -> None:
    """Skip man-db's index rebuild, which costs seconds per install, for the rest of the job."""
    # man-db's postinst creates the file on installs and upgrades unless
    # debconf says false, so this also covers a man-db installed later.
    selection = "man-db man-db/auto-update boolean false\n"
    if run("sudo", "debconf-set-selections", stdin=selection, check=False):
        log("Switching off man-db's index updates failed.", "warning")
    if MAN_DB_AUTO_UPDATE.exists():
        run("sudo", "rm", "-f", str(MAN_DB_AUTO_UPDATE))


# --- Download -------------------------------------------------------------------------------------


def uses_mirror_list() -> bool:
    """Tell whether apt reads its mirrors from MIRROR_LIST, as on GitHub-hosted Ubuntu runners."""
    reference = f"mirror+file:{MIRROR_LIST}"
    # apt ignores other files in sources.list.d, such as backups, and deb822
    # stanzas that apt reads as disabled.
    parts = APT_SOURCES / "sources.list.d"
    sources = [APT_SOURCES / "sources.list", *parts.glob("*.list"), *parts.glob("*.sources")]
    entries = [
        entry
        for path in sources
        if path.is_file()
        for entry in re.split(r"\n\s*\n", path.read_text(errors="replace"))
        if not re.search(
            r"^Enabled:\s*(no|false|off|without|disable|0)\s*$", entry, re.IGNORECASE | re.MULTILINE
        )
    ]
    return MIRROR_LIST.is_file() and any(
        reference in line.split() and not line.lstrip().startswith("#")
        for entry in entries
        for line in entry.splitlines()
    )


def dpkg_architecture() -> str:
    command = ["dpkg", "--print-architecture"]
    return subprocess.run(command, capture_output=True, text=True, check=True).stdout.strip()


def download_mirrors(inputs: Inputs) -> tuple[str, ...]:
    """Return the mirror list entries for downloads; empty keeps the runner's list as it is."""
    if inputs.mirrors:
        return inputs.mirrors
    if dpkg_architecture() == "amd64" and uses_mirror_list():
        return ("default", *FALLBACK_MIRRORS)
    return ()


def expand_mirrors(entries: tuple[str, ...], original: str) -> str:
    """Return the mirror list that makes apt try the entries in their order.

    apt tries lower `priority:` values first and shuffles equal ones, so each
    entry gets the priority of its position. `default` stands for the original
    entries, in the order of their own priorities, with their other metadata;
    entries of equal priority stay equal, so apt still spreads the load.
    """
    rows = [line.split() for line in original.splitlines()]
    rows = [fields for fields in rows if fields and not fields[0].startswith("#")]
    rows.sort(key=rank)
    lines = []
    position = 0
    for entry in entries:
        if entry != "default":
            position += 1
            # apt appends the path within the archive to the URL as it is.
            lines.append([entry.rstrip("/") + "/", f"priority:{position}"])
            continue
        previous = None
        for fields in rows:
            if rank(fields) != previous:
                position += 1
                previous = rank(fields)
            kept = [field for field in fields if priority(field) is None]
            lines.append([*kept, f"priority:{position}"])
    return "".join("\t".join(fields) + "\n" for fields in lines)


def rank(fields: list[str]) -> float:
    """Return the priority of a mirror list line; lines without one come last."""
    values = [value for field in fields if (value := priority(field)) is not None]
    return min(values, default=math.inf)


def priority(field: str) -> int | None:
    """Return the value of a `priority:N` metadata field, or None for other fields."""
    name, _, value = field.partition(":")
    return int(value) if name == "priority" and value.isdigit() else None


# The runner's mirror list while mirrors() replaces it, for terminate().
replaced_mirror_list: str | None = None


@contextmanager
def mirrors(entries: tuple[str, ...]) -> Generator[None]:
    """Download from the given mirrors within the block, then restore the runner's list."""
    global replaced_mirror_list
    if not entries:
        yield
        return
    original = replaced_mirror_list = MIRROR_LIST.read_text()
    try:
        mirror_list = expand_mirrors(entries, original)
        run("sudo", "tee", str(MIRROR_LIST), stdin=mirror_list, quiet=True)
        log(f"Mirrors, in the order apt tries them:\n{mirror_list.rstrip()}")
        yield
    finally:
        # A signal must not stop tee between truncating and writing the list;
        # it takes effect once the list is back.
        blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
        try:
            restore_mirror_list(original)
            replaced_mirror_list = None
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, blocked)


def restore_mirror_list(original: str) -> None:
    if run("sudo", "tee", str(MIRROR_LIST), stdin=original, quiet=True, check=False):
        log(f"Restoring {MIRROR_LIST} failed.", "warning")


def update(timeout: int) -> str | None:
    """Refresh the package lists; only a timeout is fatal.

    apt-get update also fails for sources the packages do not come from, such
    as a third-party repository with a broken Release file. The download
    decides whether the lists apt has are good enough. Return what failed, to
    explain a failed download.
    """
    started = time.monotonic()
    result = apt("update", timeout=timeout)
    if result.timed_out:
        raise DownloadError(f"Updating the package lists failed: {result.reason()}")
    # apt-get update succeeds even if some sources failed.
    if not result.ok:
        log(
            f"Updating the package lists failed: {result.reason()}. "
            "Downloading with the lists apt has.",
            "warning",
        )
    elif result.problems:
        log(f"Updating the package lists failed for some sources: {result.reason()}.")
    else:
        log(f"Updated the package lists in {duration(time.monotonic() - started)}.")
    return result.reason() if result.problems or not result.ok else None


def download(
    directory: Path, inputs: Inputs, *, fallback: Path | None, resume: bool = False
) -> None:
    """Fill an empty directory with every .deb the system lacks for the packages.

    With a fallback entry, a stalled mirror fails the download within minutes
    so that the fallback can serve. The limit grows with the entry's size, so
    a large package set still refreshes its cache on a new image. Without a
    fallback, a slow mirror that still delivers is better than a failure, so
    only MAX_TIMEOUT applies. With `resume`, apt keeps what an earlier
    attempt already downloaded into the directory.
    """
    update_limit = download_limit = MAX_TIMEOUT
    if fallback:
        megabytes = sum(path.stat().st_size for path in fallback.glob("*.deb")) // 1_000_000
        update_limit, download_limit = UPDATE_TIMEOUT, DOWNLOAD_TIMEOUT + megabytes * SECONDS_PER_MB
    with group("Download packages"):
        if fallback:
            log(
                "Time limits while the older entry can take over: "
                f"{duration(update_limit)} for the update, {duration(download_limit)} "
                "for the download."
            )
        if not resume:
            run("sudo", "rm", "-rf", str(directory))
        directory.mkdir(parents=True, exist_ok=True)
        # apt downloads as _apt into partial/ and moves finished files as root.
        run("sudo", "install", "-d", "-o", "_apt", "-m", "0700", str(directory / "partial"))
        try:
            with mirrors(download_mirrors(inputs)):
                # The runner image's package lists may name versions the
                # mirrors already removed, so a download refreshes them first.
                # Where that fails, the download fails on removed versions and
                # the fallback takes over.
                update_failure = update(update_limit)
                started = time.monotonic()
                # With `resume`, the directory already holds earlier files.
                kept = set(directory.glob("*.deb"))
                options = [*archives(directory), *inputs.install_options()]
                result = apt(
                    "install", "--download-only", *options, *inputs.packages, timeout=download_limit
                )
        finally:
            tidy(directory)
        if not result.ok:
            message = f"Downloading the packages failed: {result.reason()}"
            if update_failure:
                message += f". Before, updating the package lists failed: {update_failure}"
            raise DownloadError(message)
        files = set(directory.glob("*.deb")) - kept
        megabytes = sum(path.stat().st_size for path in files) / 1_000_000
        elapsed = duration(time.monotonic() - started)
        log(f"Downloaded {len(files)} .deb files ({megabytes:.1f} MB) in {elapsed}.")


def tidy(directory: Path) -> None:
    """Leave only files the runner user can save.

    Every apt call with the directory as its archive recreates `lock` and
    `partial/` as root, so this runs after the download and after installing.
    """
    # Errors only cost the cache save, so they must not hide a download error.
    if run("sudo", "rm", "-rf", str(directory / "partial"), str(directory / "lock"), check=False):
        log("Removing apt's temporary files failed.", "warning")
    if run("sudo", "chown", "-R", f"{os.getuid()}:{os.getgid()}", str(directory), check=False):
        log("Handing the downloaded files to the runner user failed.", "warning")


# --- Install --------------------------------------------------------------------------------------


def record_changes(before: Installed) -> None:
    """Note the packages this step installed, upgraded or removed, for later calls in the job."""
    after = installed_versions()
    touched = {package for package, version in after.items() if before.get(package) != version}
    touched |= {package for package in before if package not in after}
    with Path(os.environ["RUNNER_TEMP"], JOB_INSTALLS).open("a") as stream:
        stream.writelines(f"{package}:{arch}\n" for package, arch in sorted(touched))


# How the summary line names each cache result.
SOURCES = {
    "hit": "from the cache",
    "fallback": "from an older cache entry",
    "miss": "from the mirrors",
    "disabled": "from the mirrors",
}


def finish(result: str, before: Installed, started: float, *, save: bool) -> None:
    """Report the packages installed or upgraded since `before`, by any source."""
    native = dpkg_architecture()
    changed = sorted(
        (package, arch, version)
        for (package, arch), version in installed_versions().items()
        if before.get((package, arch)) != version
    )
    output("cache-result", result)
    versions = [
        f"{apt_name(package, arch, native)}={version}" for package, arch, version in changed
    ]
    output("package-versions", ",".join(versions))
    output("save", str(save).lower())
    elapsed = duration(time.monotonic() - started)
    if not changed:
        log(f"Done in {elapsed}: all packages were already installed.")
        return
    with group(f"Done in {elapsed}: installed {len(changed)} packages {SOURCES[result]}"):
        log("\n".join(versions))


def install() -> None:
    started = time.monotonic()
    inputs = Inputs.from_env()
    if not inputs.mandb:
        with group("Switch off man-db's index updates (mandb: false)"):
            disable_man_db_updates()
    # What this step installs is measured against the state before it, even
    # if a failed attempt installed part of the packages. Later calls in the
    # job need to know about changes even if this one fails.
    before = installed_versions()
    try:
        install_packages(inputs, before, started)
    finally:
        # An error here must not hide the one that failed the install.
        try:
            record_changes(before)
        except (OSError, subprocess.CalledProcessError) as error:
            log(f"Recording the installed packages failed: {describe(error)}", "warning")


def install_packages(inputs: Inputs, before: Installed, started: float) -> None:
    directory = Path(os.environ["CACHE_DIRECTORY"])
    restored = inputs.restore and (directory / MANIFEST).is_file()
    exact = restored and os.environ.get("CACHE_HIT") == "true"
    matched = os.environ.get("CACHE_MATCHED_KEY", "")

    if exact:
        log("Cache hit: installing the cached packages.")
        try:
            install_cached(directory, inputs)
        except Unusable as error:
            # The entry stays as it is: GitHub cache entries cannot be overwritten.
            log(
                f"The cached packages did not install: {error}. Downloading them instead. "
                "Until `cache-version` or the runner image changes, every run does so.",
                "warning",
            )
        else:
            finish("hit", before, started, save=False)
            return

    # An entry of an older image only serves when the download fails, so
    # fresh versions reach CI whenever the mirrors deliver them.
    fallback = None
    complete = True
    if restored and not exact:
        fallback = directory.with_name(directory.name + "-fallback")
        if fallback.exists():
            run("sudo", "rm", "-rf", str(fallback))
        directory.rename(fallback)
        log(
            "Cache miss: no exact entry, downloading the packages. "
            f"If that fails, the restored entry {matched} takes over."
        )
    elif not exact:
        log(
            "Cache miss: downloading the packages."
            if inputs.restore
            else "Downloading the packages."
        )

    try:
        download(directory, inputs, fallback=fallback)
    except DownloadError as error:
        if not fallback:
            raise
        state = dpkg_state()
        try:
            install_cached(fallback, inputs)
        except Unusable as unusable:
            # The time limits only served to hand over to the fallback quickly.
            log(
                f"{error}, and the older cache entry {matched} did not install: {unusable}. "
                f"Downloading again with a limit of {duration(MAX_TIMEOUT)}.",
                "warning",
            )
        else:
            log(
                f"{error}. Installed the packages of the older cache entry {matched} instead; "
                "they may lack recent Ubuntu updates.",
                "warning",
            )
            finish("fallback", before, started, save=False)
            return
        # The download only fetches what the system lacks. If the failed
        # attempt installed or unpacked part of the packages, the entry would
        # lack them.
        complete = dpkg_state() == state
        download(directory, inputs, fallback=None, resume=True)

    install_downloaded(directory, inputs)
    # A cache hit may remove what apt removed here to resolve conflicts.
    # Compare by apt's names, so that a package that changed its architecture
    # to or from `all` does not count as removed.
    native = dpkg_architecture()
    after = installed_versions()
    present = {apt_name(*package, native) for package in after}
    removes = sorted({apt_name(*package, native) for package in before} - present)
    # A hit passes every cached file to apt, so the entry keeps only what was
    # installed; an earlier attempt may have downloaded other versions.
    versions = by_apt_name(after, native)
    cached = set()
    for deb in debs(directory):
        name = apt_name(deb.package, deb.arch, native)
        if versions.get(name) == deb.version:
            cached.add((name, deb.version))
        else:
            deb.path.unlink()
    # apt installs packages of local `file:` sources in place, without a copy
    # in the directory, so an entry could lack them.
    changed = {
        (apt_name(*package, native), version)
        for package, version in after.items()
        if before.get(package) != version
    }
    uncached = sorted(name for name, _ in changed - cached)
    selected = selected_versions(inputs.packages, after, native)
    manifest = {
        "schema": SCHEMA,
        "packages": inputs.packages,
        "removes": removes,
        "selected": selected,
    }
    (directory / MANIFEST).write_text(json.dumps(manifest) + "\n")
    # A `/release` request without a selected version, as for a virtual
    # package, fails every cache hit, so its entry would never serve.
    unchecked = [p for p in inputs.packages if "/" in p and p not in selected]
    unsaved = None
    if not inputs.save:
        unsaved = "`cache-save` is false; by default, only the default branch saves"
    # A key that was restored exactly already exists, even if its entry is damaged.
    elif os.environ.get("CACHE_HIT") == "true":
        unsaved = "an entry with this key exists, and GitHub cache entries cannot be replaced"
    elif not complete:
        unsaved = "installing the older entry changed packages, so a new entry could lack some"
    elif uncached:
        unsaved = f"there is no .deb file for {', '.join(uncached)}, from a local source"
    elif unchecked:
        unsaved = f"a cache hit cannot check the version selected for {', '.join(unchecked)}"
    save = unsaved is None
    if save:
        megabytes = sum(path.stat().st_size for path in directory.glob("*.deb")) / 1_000_000
        log(f"The next step saves {len(cached)} .deb files ({megabytes:.1f} MB) in the cache.")
    elif inputs.restore or inputs.save:
        log(f"Not saving a cache entry: {unsaved}.")
    finish("miss" if inputs.restore else "disabled", before, started, save=save)


def terminate(signum: int, frame: object) -> None:
    # The runner follows up SIGINT with SIGTERM; it must not interrupt the
    # cleanup that the first signal starts.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    # A signal just before mirrors() blocks signals for its restore would skip it.
    if replaced_mirror_list is not None:
        restore_mirror_list(replaced_mirror_list)
    raise Failure(f"Stopped by {signal.Signals(signum).name}: the step timed out or was cancelled.")


def main() -> None:
    # The runner signals the step on timeouts and cancellations. As an
    # exception, the signal lets the `finally` blocks restore the runner's
    # mirror list.
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    try:
        {"plan": plan, "install": install}[sys.argv[1]]()
    except Failure as error:
        log(str(error), "error")
        sys.exit(1)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        log(
            f"Unexpected error: {describe(error)}. Please report it at "
            "https://github.com/eclipse-score/apt-install/issues with this log.",
            "error",
        )
        raise


if __name__ == "__main__":
    main()
