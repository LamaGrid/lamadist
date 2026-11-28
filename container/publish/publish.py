# SPDX-License-Identifier: Apache-2.0
"""Publish a CI build's cache objects to the cache mirrors.

A build copies the sstate archives and downloads that appeared during
it, and its own buildstats, to the mirrors, so later builds can find
them.

Mirror contract.  LAMADIST_PUBLISH_MIRRORS lists the mirrors, separated
by whitespace.  An entry is ``HOST:READ_PORT:WRITE_PORT`` (a bracketed
IPv6 literal is allowed for HOST); both ports are required and neither
has a default.  Each mirror serves one tree (``sstate/``, ``downloads/``,
``buildstats/<run>-<attempt>-<job>/``, ``.usage/``, ``.manifest/``) two
ways:

- reads, with no credential, on the read port;
- writes, including server-side moves, on the write port, with the
  publish credential (LAMADIST_PUBLISH_USER and LAMADIST_PUBLISH_PASSWORD).

A mirror must refuse anonymous writes.  The transport between a build
and a mirror must be protected by the site.  A mirror must also expire
stale ``.inflight-*`` staging trees, after an age of its choosing: a
publish that is killed outright (SIGKILL), or whose purge fails, or
whose mirror is unreachable, leaves its tree behind.  Only a 200
answer to a HEAD counts as present, so a mirror that answers 200 to
every HEAD gets no cache objects (it still gets this build's
buildstats, the usage list, and the manifest), and publish reports it
ok with 0 objects.

A mirror also publishes ``/.status/df.json``, a JSON object with
``free_bytes`` (a JSON integer: a string, a float, or a bool makes the
file bad) and ``time``, refreshed at least every 2 minutes.
``time`` is UTC in exactly the form ``YYYY-MM-DDTHH:MM:SSZ``, optionally
with a fraction of one to six digits before the ``Z``
(``2026-09-27T07:00:00.5Z``); a status file with any other form counts
as stale.

``snapshot`` runs before the build and records what exists; ``publish``
runs after it.  It offers each mirror only the objects that appeared
since the snapshot.  Per mirror, publish:

1. HEADs the offered objects, and, for the usage list, the sstate
   archives with an mtime at or after the snapshot (one this build
   wrote, another job touched, or the setscene check found).  A 200 is
   present and a 404 absent.  Any other answer (a 3xx, whose redirect
   is not followed, a 429, a 5xx, or another 4xx) and no answer (a
   timeout or a network error) leave the name unknown.  An offered name
   left unknown is uploaded.  When three names in a row (in the order
   their HEADs end) stay unknown, the mirror fails and its queued HEADs
   are dropped; any 200 or 404 starts that count again;
2. reads ``/.status/df.json`` again (a redirect is not followed, so a
   3xx is no status file) and skips the mirror unless, at the time of
   that read, it is fresh and shows the upload size plus 5 GiB free;
3. copies the names not known to be present into
   ``/.inflight-<run>-<attempt>-<job>-<nonce>/`` on the write port, then
   renames them into place with server-side moves: sidecars before
   archives, because an archive's presence is what builds check for.
   The moves skip a name the mirror already has (``--ignore-existing``).
   That is a check on the client side, made just before each move, so
   two writers that race on one name are kept apart only by a mirror
   that refuses overwrites itself;
4. uploads the usage list and the downloads manifest (sha256) last, the
   same way, then tries to purge the staging tree (one purge, 60
   seconds).  A failed purge is a warning line, not a failed mirror.
   The usage list names the archives with an mtime at or after the
   snapshot that a mirror's HEAD found or left unknown.

The report counts an offered object or a buildstats file only when its
file is still there after the upload: rclone skips a listed file that
is gone, with no error.

The deadline (LAMADIST_PUBLISH_DEADLINE) starts before the walk of the
caches.  Mirrors are served in list order, and the deadline is shared
out as they go: each mirror's survey gets the time left divided by the
surveys and uploads still to run, and each mirror's upload gets the
time left divided by the mirrors still to upload, so a mirror that
finishes early passes its time on.  When a mirror's share runs out before
its moves are done, publish tries to purge what it staged there, as it
does on an error, an interrupt, or a SIGTERM.  A SIGKILL cannot be
caught, so its tree stays on the mirror until the mirror expires it.
The shares bound a mirror only in part: each socket operation of a
status read or a HEAD is bounded by HTTP_TIMEOUT_S, not the whole
exchange or a host name lookup, so a mirror that sends a byte every few
seconds can run past its share; the hashing for the manifest and the
sum of the upload size run without a deadline check; and each purge
has up to 60 seconds outside the deadline.

Only downloads with a ``.done`` stamp are published.  A ``.done`` or
``.lock`` file whose name without that suffix names a file beside it is
the fetcher's marker for that file, and is never published; a download
whose own name ends so (``Cargo.lock``) is published like any other.
Of the buildstats, only this build's own directory goes: the BUILDNAME
that the build's info task records in ``.cache/gitversion.env``.  A
directory another job writes to a shared BUILDSTATS_BASE stays out, and
with no usable BUILDNAME no buildstats go.  A host is letters, digits,
dots, and hyphens, or a bracketed IPv6 literal.

The step reports ``ok`` (every mirror took the upload), ``degraded``
(some did), ``failed`` (none did, a cache directory could not be
walked, or no temporary directory could be made; exit 1), or
``skipped`` (no snapshot to compare against, one that cannot be
probed, an unreadable one, or one in a directory that is not private:
a warning line, exit 0).  A cache directory that cannot be
listed stops the walk, so it never reads as empty (one that does not
exist holds nothing): ``snapshot`` then exits 2 with one line, as it
does on any other OS error, and ``publish`` reports ``failed`` and
publishes nothing.  A tree deeper than the recursion limit stops the
walk the same way, and in ``publish`` so does an OS error other than
absence on a probe of this build's buildstats directory.  ``snapshot``
writes its file through a temporary file and an atomic rename.  With no
LAMADIST_PUBLISH_MIRRORS neither step publishes, and ``publish`` prints
a warning line when GITHUB_EVENT_NAME names an event other than
``pull_request``; with it unset, as in a run by hand, ``publish`` prints
no warning line.

Mirror addresses and ports are site values: the log and the step
summary name mirrors by position, and rclone output is not printed.  A
malformed list entry exits 2 and is reported by position only.

rclone runs from ``RCLONE``, never looked up through PATH.  Symlinks
are never published, nor is a name with a control character or with
no UTF-8 form.  The builder image carries this script, root-owned, at
/usr/local/lib/lamadist/publish.py, and CI runs it from there under
``env -i``, never from the checkout.

The snapshot goes in a directory of its own (the directory of
``--state``).  ``snapshot`` creates it with mode 0700, and both actions
refuse it unless it is a real directory, owned by this user, and closed
to everyone else.  ``publish`` checks the directory, by an lstat of it
alone, before it probes the state file, and reads a missing directory
as no snapshot.  The build runs as the same user and cannot be kept
from writing it, so this is a check, not a barrier.

Environment, read only once LAMADIST_PUBLISH_MIRRORS lists a mirror
(with no list, both actions print the no-mirror line and exit 0 first):
SSTATE_DIR, DL_DIR, and BUILDSTATS_BASE (required: a missing one exits
2); GITHUB_RUN_ID, GITHUB_RUN_ATTEMPT, and GITHUB_JOB
(``local``, ``1``, and ``local`` when unset; a GITHUB_JOB that is not a
job id, or a run id or attempt that is not ASCII digits, exits 2); and,
for ``publish``, LAMADIST_PUBLISH_USER and LAMADIST_PUBLISH_PASSWORD
(required, no defaults; a user or password with a control character
exits 2, without its value).  Optional: LAMADIST_PUBLISH_DEADLINE
(whole seconds of at most 7 digits, 1800; anything else exits 2)
and GITHUB_STEP_SUMMARY (a warning line when it cannot be written).
The CI steps pass no LAMADIST_PUBLISH_DEADLINE through ``env -i``, so
CI runs with 1800 seconds.

With ``--secrets-stdin``, the three LAMADIST_PUBLISH_* inputs come only
from standard input, as NUL-terminated ``NAME=VALUE`` records, and their
environment values are ignored; malformed input exits 2.  CI passes
them that way, so no command line that the step itself runs carries a
secret.  Without the flag, as in a run by hand or a test, they come
from the environment.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import hashlib
import http.client
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import IO, BinaryIO, Final, NoReturn

# The only place publish runs rclone from; a function argument overrides
# it (tests do, never the environment).
RCLONE: Final = "/usr/local/bin/rclone"
SSTATE_SUFFIXES: Final = (".tar.zst", ".tar.zst.siginfo", ".tar.zst.sig")
SIDECAR_SUFFIXES: Final = (".tar.zst.siginfo", ".tar.zst.sig")
# The fetcher's stamp and lock for a download, named after it.
DOWNLOAD_MARKER_SUFFIXES: Final = (".done", ".lock")
# The CVE feeds (~8 GiB of git mirrors) stay out of the mirrors.
CVE_FEEDS: Final = (
    "github.com.CVEProject.cvelistV5",
    "github.com.fkie-cad.nvd-json-data-feeds",
)
FLOOR_BYTES: Final = 5 << 30
STATUS_MAX_AGE: Final = dt.timedelta(minutes=5)
HEAD_WORKERS: Final = 32
# This many names in a row left unknown end that mirror's survey.
SURVEY_ERRORS_MAX: Final = 3
HTTP_TIMEOUT_S: Final = 10
# LAMADIST_PUBLISH_DEADLINE: whole seconds, ASCII digits only.
DEADLINE_SECONDS: Final = re.compile(r"[0-9]{1,7}")
CACHE_DIRS: Final = ("SSTATE_DIR", "DL_DIR", "BUILDSTATS_BASE")
CREDENTIAL_INPUTS: Final = ("LAMADIST_PUBLISH_USER", "LAMADIST_PUBLISH_PASSWORD")
MAX_STATUS_BYTES: Final = 64 << 10
# A mirror's clock may run slightly ahead of ours; more than this is a lie.
STATUS_MAX_SKEW: Final = dt.timedelta(minutes=1)
CLEANUP_TIMEOUT_S: Final = 60
# The only variables rclone inherits; the rest of the job's environment,
# secrets and HOME included, stays out of it.  rclone reads an empty
# configuration.
RCLONE_PASSTHROUGH: Final = ("PATH", "TMPDIR")
RCLONE_NO_CONFIG: Final = "/dev/null"
# One mirror list entry: HOST:READ_PORT:WRITE_PORT, nothing else.
MIRROR_ENTRY: Final = re.compile(
    r"(?P<host>[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])"
    r":(?P<read>[0-9]{1,5}):(?P<write>[0-9]{1,5})"
)
REQUIRED_INPUTS: Final = (
    "LAMADIST_PUBLISH_MIRRORS",
    "LAMADIST_PUBLISH_USER",
    "LAMADIST_PUBLISH_PASSWORD",
)
# GITHUB_JOB, GITHUB_RUN_ID, and GITHUB_RUN_ATTEMPT name this job's remote
# files: a job id is letters, digits, "_", and "-"; a run id and an
# attempt are ASCII digits.
JOB_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,100}")
RUN_NUMBER: Final = re.compile(r"[0-9]{1,20}")
# How long ``rclone obscure`` may take, inside the deadline.
OBSCURE_TIMEOUT_S: Final = 30
# The build's info task records the build name here, in the workspace.
BUILDNAME_FILE: Final = Path(".cache/gitversion.env")
BUILDNAME_LINE: Final = re.compile(r"export BUILDNAME='(?P<name>[^'\n]*)'")
# The status time: UTC, with Z, and up to six fraction digits, all ASCII.
STATUS_TIME: Final = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?P<frac>\.[0-9]{1,6})?Z"
)
STATUS_TIME_FORMATS: Final = ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ")
NONCE_BYTES: Final = 4
# The publish inputs on standard input: a few short secrets.
MAX_INPUT_BYTES: Final = 64 << 10
# What private_dir_problem says of a directory it cannot lstat.
DIRECTORY_MISSING: Final = "missing"


class PublishError(Exception):
    """A mirror could not take this job's objects."""


# --- selection ---------------------------------------------------------


def is_sstate_object(rel: str) -> bool:
    """Whether an SSTATE_DIR-relative path is a publishable sstate file."""
    return rel.endswith(SSTATE_SUFFIXES)


def is_sstate_archive(name: str) -> bool:
    """Whether a mirror path names an sstate archive (not a sidecar)."""
    return name.startswith("sstate/") and name.endswith(".tar.zst")


def is_download_object(rel: str) -> bool:
    """Whether a DL_DIR-relative path is a publishable download."""
    if rel.startswith("CVE_CHECK/") or any(feed in rel for feed in CVE_FEEDS):
        return False
    return rel.startswith("uninative/") or "/" not in rel


def is_download_marker(dl_dir: Path, rel: str) -> bool:
    """Whether a download path is the fetcher's stamp or lock for a file.

    It is when it ends in ``.done`` or ``.lock`` and its name without that
    suffix names a file beside it, or cannot be probed.  A download whose
    own name ends so (``Cargo.lock``, with no ``Cargo`` beside it) is not a
    marker.
    """
    stem, suffix = os.path.splitext(rel)
    if suffix not in DOWNLOAD_MARKER_SUFFIXES:
        return False
    try:
        return _stat(dl_dir / stem) is not None
    except OSError:
        # A stem that cannot be probed may be the file it marks.
        return True


def _stat(path: Path) -> os.stat_result | None:
    """The stat of ``path``, following symlinks, or None when nothing is there.

    Any other OSError propagates.  A pathlib predicate is not used:
    Python 3.10's return False on ENOENT, ENOTDIR, EBADF, and ELOOP
    alike.
    """
    try:
        return os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _is_done(dl_dir: Path, rel: str) -> bool:
    """Whether a download has its ``.done`` stamp; a failed probe is not done."""
    try:
        done = _stat(dl_dir / f"{rel}.done")
    except OSError:
        return False
    return done is not None and stat.S_ISREG(done.st_mode)


def _is_there(path: Path) -> bool:
    """Whether ``path`` is still there; a failed probe counts it as gone."""
    try:
        return _stat(path) is not None
    except OSError:
        return False


def has_control_character(text: str) -> bool:
    """Whether ``text`` holds a C0 or C1 control character, or DEL."""
    return any(ord(c) < 0x20 or 0x7F <= ord(c) < 0xA0 for c in text)


def is_safe_name(name: str) -> bool:
    """Whether a name has a UTF-8 form and no control character.

    A newline would split a ``--files-from-raw`` list, and a name with no
    UTF-8 form (a lone surrogate from an undecodable file name) cannot be
    quoted into a URL.
    """
    try:
        name.encode()
    except UnicodeEncodeError:
        return False
    return not has_control_character(name)


def _listing_error(err: OSError) -> PublishError:
    return PublishError(f"cannot list a cache directory ({type(err).__name__})")


# The file types a cache walk skips with a warning line, by stat.S_IFMT.
SKIPPED_TYPES: Final = {
    stat.S_IFIFO: "a FIFO",
    stat.S_IFSOCK: "a socket",
    stat.S_IFBLK: "a block device",
    stat.S_IFCHR: "a character device",
}


def _entries(directory: Path) -> list[tuple[str, bool]]:
    """One directory's subdirectories and regular files, each with whether it
    is a directory.  A directory that does not exist holds none, and an
    entry found gone when its type is read is left out.  A FIFO, a socket,
    or a device is left out with a warning line that names its type.

    Any other failure to list the directory or to read an entry's type is a
    PublishError, so the walk never reads an unreadable directory as empty.
    The type comes from the listing where the file system reports it, so a
    symlink is skipped without an ``lstat`` of its own.
    """
    found = []
    try:
        with os.scandir(directory) as it:
            entries = list(it)
    except FileNotFoundError:
        return []
    except OSError as err:
        raise _listing_error(err) from err
    for entry in entries:
        try:
            if entry.is_symlink():
                continue
            is_dir = entry.is_dir(follow_symlinks=False)
            if is_dir or entry.is_file(follow_symlinks=False):
                found.append((entry.name, is_dir))
                continue
            kind = stat.S_IFMT(entry.stat(follow_symlinks=False).st_mode)
            name = SKIPPED_TYPES.get(kind, "not a regular file")
            print(f"::warning::a cache entry that is {name} is skipped")
        except FileNotFoundError:
            continue
        except OSError as err:
            raise _listing_error(err) from err
    return found


def _walk(base: Path, keep_dir: bool, rel_dir: str = "") -> Iterator[str]:
    """Files under ``base``, relative to it; symlinks and unsafe names are skipped.

    With ``keep_dir`` False, only ``uninative`` among the subdirectories of
    ``base`` itself is walked.
    """
    subdirs = []
    for name, is_dir in _entries(base / rel_dir):
        rel = f"{rel_dir}/{name}" if rel_dir else name
        if not is_safe_name(name):
            continue
        if not is_dir:
            yield rel
        elif keep_dir or rel_dir or name == "uninative":
            subdirs.append(rel)
    for rel in subdirs:
        yield from _walk(base, keep_dir, rel)


def _files(base: Path, keep_dir: bool) -> list[str]:
    """``_walk`` of ``base`` as a list; a tree too deep to walk is a PublishError."""
    try:
        return list(_walk(base, keep_dir))
    except RecursionError as err:
        raise PublishError("a cache directory is nested too deeply to walk") from err


def list_objects(sstate_dir: Path, dl_dir: Path) -> list[str]:
    """Publishable objects, named by their mirror path, sorted.

    A download counts only once the fetcher has written its ``.done`` stamp,
    and the fetcher's own markers never count; a download whose stamp or
    stem cannot be probed does not count.  A name that fails
    ``is_safe_name`` is never listed.
    """
    names = [f"sstate/{r}" for r in _files(sstate_dir, True) if is_sstate_object(r)]
    names += [
        f"downloads/{r}"
        for r in _files(dl_dir, False)
        if is_download_object(r)
        and not is_download_marker(dl_dir, r)
        and _is_done(dl_dir, r)
    ]
    return sorted(names)


def new_objects(start: Iterable[str], end: Iterable[str]) -> list[str]:
    """Objects present at the end but not at the start."""
    return sorted(set(end) - set(start))


def move_batches(names: Iterable[str]) -> list[list[str]]:
    """Group names into MOVE passes: sidecars, then archives, then the rest.

    Only names under ``sstate/`` are sidecars or archives; a download with
    the same suffix is one of the rest.
    """
    names = sorted(names)
    sstate = [n for n in names if n.startswith("sstate/")]
    sidecars = [n for n in sstate if n.endswith(SIDECAR_SUFFIXES)]
    archives = [n for n in sstate if is_sstate_archive(n)]
    placed = {*sidecars, *archives}
    rest = [n for n in names if n not in placed]
    return [b for b in (sidecars, archives, rest) if b]


# --- per-mirror decisions ----------------------------------------------


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_status_time(text: str) -> dt.datetime | None:
    """The status file's UTC time, or None unless it has the contract's form.

    The form is ``YYYY-MM-DDTHH:MM:SSZ``, optionally with a fraction of one
    to six digits before the ``Z``.  An explicit format, not
    ``fromisoformat``, whose accepted forms changed in Python 3.11.
    """
    match = STATUS_TIME.fullmatch(text)
    if match is None:
        return None
    fmt = STATUS_TIME_FORMATS[1 if match["frac"] else 0]
    try:
        return dt.datetime.strptime(text, fmt).replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def has_room(df_json: str | None, need_bytes: int, now: dt.datetime) -> bool:
    """Whether a mirror's status file is fresh and shows enough free space.

    ``now`` is the time the status file was read.
    """
    if df_json is None:
        return False
    try:
        status = json.loads(df_json)
        free = status["free_bytes"]
        stamp = parse_status_time(str(status["time"]))
    except (ValueError, OverflowError, KeyError, TypeError, RecursionError):
        # RecursionError: deep nesting, which json raises on some Pythons.
        return False
    # A JSON integer only: a string, a float, or a bool is a bad status file.
    if isinstance(free, bool) or not isinstance(free, int):
        return False
    if stamp is None or now - stamp > STATUS_MAX_AGE:
        return False
    if stamp - now > STATUS_MAX_SKEW:
        return False
    return free >= need_bytes + FLOOR_BYTES


def status(reached: int, total: int) -> str:
    """The step's verdict from how many of the mirrors took the upload."""
    return "ok" if reached >= total else "degraded" if reached else "failed"


def partial_warning(reached: int, total: int) -> str:
    """The annotation for a publish that reached some mirrors but not all."""
    return f"::warning::mirror publish reached {reached} of {total} mirrors"


def run_name(now: dt.datetime, run_id: str, attempt: str, job: str) -> str:
    """The shared name of this job's usage list and manifest."""
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{run_id}-{attempt}-{job}"


def read_buildname(path: Path) -> str:
    """The build name the info task recorded, or "" when there is no usable one.

    A usable name is a relative path under BUILDSTATS_BASE: not absolute,
    with no empty, ``.``, or ``..`` part, and safe by ``is_safe_name``.
    """
    try:
        match = BUILDNAME_LINE.search(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return ""
    name = match["name"] if match else ""
    parts = name.split("/")
    if not name or not is_safe_name(name) or any(p in ("", ".", "..") for p in parts):
        return ""
    return name


def usage_lines(used: Iterable[str], present: Mapping[str, set[str]]) -> list[str]:
    """Archives in ``used`` that a mirror's HEAD found or left unknown.

    ``present`` holds, per mirror, the names its HEADs found or left unknown.
    """
    return sorted(
        {
            u
            for u in used
            if is_sstate_archive(u) and any(u in p for p in present.values())
        }
    )


def _local_path(name: str, sstate_dir: Path, dl_dir: Path) -> Path:
    cls, _, rel = name.partition("/")
    return (sstate_dir if cls == "sstate" else dl_dir) / rel


def manifest_lines(
    names: Iterable[str],
    sstate_dir: Path,
    dl_dir: Path,
    known: dict[str, str] | None = None,
) -> list[str]:
    """``sha256sum`` lines for the downloads among the published names.

    ``known`` holds the lines already computed in this run, by name; a name
    in it is not read again, and each new line is added to it.  A download
    that cannot be read is left out with a warning line, as ``_size``
    leaves it out of the upload size.
    """
    known = {} if known is None else known
    for name in sorted(n for n in names if n.startswith("downloads/")):
        if name in known:
            continue
        digest = hashlib.sha256()
        try:
            with _local_path(name, sstate_dir, dl_dir).open("rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    digest.update(chunk)
        except OSError as err:
            print(
                f"::warning::a download could not be hashed ({type(err).__name__});"
                " the manifest skips it"
            )
            continue
        known[name] = f"{digest.hexdigest()}  {name}"
    return [
        known[n] for n in sorted(names) if n.startswith("downloads/") and n in known
    ]


@dataclass(frozen=True, slots=True)
class MirrorAddr:
    """Where one mirror listens: a host (brackets kept for IPv6) and two ports."""

    host: str
    read_port: int
    write_port: int

    def read_url(self, name: str) -> str:
        """The HTTP URL of ``name`` on the read port."""
        quoted = urllib.parse.quote(name, safe="/")
        return f"http://{self.host}:{self.read_port}/{quoted}"

    @property
    def write_url(self) -> str:
        """The root of the write port."""
        return f"http://{self.host}:{self.write_port}"


def parse_mirrors(raw: str) -> tuple[MirrorAddr, ...]:
    """Parse a whitespace-separated list of ``HOST:READ_PORT:WRITE_PORT``.

    Errors name the entry by position only, never by its content.
    """
    addrs = []
    for pos, entry in enumerate(raw.split(), 1):
        match = MIRROR_ENTRY.fullmatch(entry)
        ports = (int(match["read"]), int(match["write"])) if match else (0, 0)
        if match is None or not all(0 < p < 65536 for p in ports):
            raise PublishError(
                f"mirror {pos}: not HOST:READ_PORT:WRITE_PORT"
                " with ports from 1 to 65535"
            )
        addrs.append(MirrorAddr(match["host"], *ports))
    return tuple(addrs)


# --- I/O -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Config:
    """The step's settings."""

    sstate_dir: Path
    dl_dir: Path
    buildstats_base: Path
    run_id: str
    attempt: str
    mirrors: tuple[MirrorAddr, ...]
    user: str
    password: str
    deadline_s: int
    summary: Path | None
    # GITHUB_JOB: the two build jobs of one run share its id and attempt.
    job: str = "local"
    # This build's own directory under BUILDSTATS_BASE; "" uploads none.
    buildname: str = ""

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Config:
        summary = env.get("GITHUB_STEP_SUMMARY")
        job = env.get("GITHUB_JOB", "local")
        if JOB_ID.fullmatch(job) is None:
            raise PublishError("GITHUB_JOB is not a job id")
        for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"):
            if key in env and RUN_NUMBER.fullmatch(env[key]) is None:
                raise PublishError(f"{key} is not a number")
        for key in CACHE_DIRS:
            if not env.get(key):
                raise PublishError(f"{key} is not set")
        for key in CREDENTIAL_INPUTS:
            # rclone obscure reads one line, so a newline would cut the password.
            if has_control_character(env.get(key, "")):
                raise PublishError(f"{key} holds a control character")
        deadline = env.get("LAMADIST_PUBLISH_DEADLINE", "1800")
        if DEADLINE_SECONDS.fullmatch(deadline) is None:
            raise PublishError(
                "LAMADIST_PUBLISH_DEADLINE is not a whole number of seconds"
                " of at most 7 digits"
            )
        return cls(
            sstate_dir=Path(env["SSTATE_DIR"]),
            dl_dir=Path(env["DL_DIR"]),
            buildstats_base=Path(env["BUILDSTATS_BASE"]),
            run_id=env.get("GITHUB_RUN_ID", "local"),
            attempt=env.get("GITHUB_RUN_ATTEMPT", "1"),
            mirrors=parse_mirrors(env.get("LAMADIST_PUBLISH_MIRRORS", "")),
            user=env.get("LAMADIST_PUBLISH_USER", ""),
            password=env.get("LAMADIST_PUBLISH_PASSWORD", ""),
            deadline_s=int(deadline),
            summary=Path(summary) if summary else None,
            job=job,
            buildname=read_buildname(BUILDNAME_FILE),
        )


@dataclass(slots=True)
class Mirror:
    """One mirror's view of this job's objects."""

    addr: MirrorAddr
    df_json: str | None = None
    present: set[str] = field(default_factory=set)
    # Names whose HEAD got no answer, or one other than 200 or 404:
    # neither present nor absent.
    unknown: set[str] = field(default_factory=set)
    error: str = ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follow no redirect: a 3xx comes back as an HTTPError, as a 4xx does."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


def _urlopen(
    url: str | urllib.request.Request, timeout: float
) -> http.client.HTTPResponse:
    """Open ``url`` on the read port without following a redirect."""
    return urllib.request.build_opener(_NoRedirect).open(url, timeout=timeout)


def fetch_text(url: str) -> str | None:
    """The first ``MAX_STATUS_BYTES`` of a small text file, or None.

    None stands for a network error, a broken HTTP exchange, an answer
    other than 200 (a redirect included, which is not followed), an
    oversized body, or one that is not UTF-8.
    """
    try:
        with _urlopen(url, timeout=HTTP_TIMEOUT_S) as resp:
            if resp.status != 200:
                return None
            body = resp.read(MAX_STATUS_BYTES + 1)
        if len(body) > MAX_STATUS_BYTES:
            return None
        return body.decode()
    except urllib.error.HTTPError as err:
        if err.fp is not None:
            err.close()
        return None
    except (OSError, http.client.HTTPException, ValueError):
        return None


def url_exists(url: str) -> bool | None:
    """Whether a HEAD request for ``url`` answers 200; None when it is unknown.

    A 404 is False.  Any other answer (a 3xx, whose redirect is not
    followed, a 429, a 5xx, or another 4xx) says nothing about the name, so
    it is None, as is no answer (a timeout, a network error, a broken HTTP
    exchange).
    """
    req = urllib.request.Request(url, method="HEAD")
    try:
        with _urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            code = resp.status
    except urllib.error.HTTPError as err:
        if err.fp is not None:
            err.close()
        code = err.code
    except (OSError, http.client.HTTPException, ValueError):
        return None
    if code == 200:
        return True
    return False if code == 404 else None


def _status_url(addr: MirrorAddr) -> str:
    return addr.read_url(".status/df.json")


def _share(deadline: float, steps: int) -> float:
    """When the next of ``steps`` equal shares of the time left ends."""
    now = time.monotonic()
    return now + max(0.0, deadline - now) / steps


def _survey(addr: MirrorAddr, names: Sequence[str], deadline: float) -> Mirror:
    """Read one mirror's status file and HEAD ``names``, within ``deadline``.

    A HEAD that leaves its name unknown (no answer, or an answer other than
    200 or 404) may be sent once more.  When SURVEY_ERRORS_MAX names in a
    row, in the order their HEADs end, stay unknown, the mirror gets an
    error and the queued HEADs are dropped; any 200 or 404 starts the
    count again.  So a mirror that stalls on HEADs
    costs a few timeouts, not one per name, and a few lost HEADs among many
    do not fail it.
    """
    mirror = Mirror(addr)
    if time.monotonic() >= deadline:
        mirror.error = "its share of the publish deadline ran out before the survey"
        return mirror
    mirror.df_json = fetch_text(_status_url(addr))
    if mirror.df_json is None:
        mirror.error = "no status file (unreachable or not ready)"
        return mirror
    unknown_in_a_row = [0]
    lock = threading.Lock()
    stop = threading.Event()

    def head(url: str) -> bool | None:
        # A dropped HEAD is not sent, and its name reads as absent.  Stop and
        # the deadline both give the mirror an error, so publish skips it.
        if stop.is_set() or time.monotonic() >= deadline:
            return False
        found = url_exists(url)
        if found is None and not stop.is_set() and time.monotonic() < deadline:
            found = url_exists(url)
        with lock:
            unknown_in_a_row[0] = unknown_in_a_row[0] + 1 if found is None else 0
            if unknown_in_a_row[0] >= SURVEY_ERRORS_MAX:
                stop.set()
        return found

    pool = cf.ThreadPoolExecutor(HEAD_WORKERS)
    try:
        urls = [addr.read_url(n) for n in names]
        found = dict(zip(names, pool.map(head, urls)))
    except BaseException:
        # An interrupt or a SIGTERM: drop the queued HEADs and return without
        # waiting for the running ones; one that has not begun its retry
        # sends none.  The interpreter still joins those at exit; each socket
        # operation of a HEAD is bounded by HTTP_TIMEOUT_S.
        stop.set()
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    pool.shutdown()
    mirror.present = {n for n, f in found.items() if f}
    mirror.unknown = {n for n, f in found.items() if f is None}
    if stop.is_set():
        mirror.error = (
            f"{SURVEY_ERRORS_MAX} HEADs in a row got no answer"
            " on the network or an answer other than 200 or 404"
        )
    elif time.monotonic() >= deadline:
        mirror.error = "its share of the publish deadline ran out during the survey"
    return mirror


def _inherited(environ: Mapping[str, str]) -> dict[str, str]:
    env = {k: environ[k] for k in RCLONE_PASSTHROUGH if k in environ}
    env["RCLONE_CONFIG"] = RCLONE_NO_CONFIG
    return env


def rclone_env(
    addr: MirrorAddr, user: str, obscured: str, environ: Mapping[str, str]
) -> dict[str, str]:
    """rclone's whole environment: PATH, TMPDIR, an empty config, and the remote."""
    return {
        **_inherited(environ),
        "RCLONE_CONFIG_M_TYPE": "webdav",
        "RCLONE_CONFIG_M_URL": addr.write_url,
        "RCLONE_CONFIG_M_VENDOR": "other",
        "RCLONE_CONFIG_M_USER": user,
        "RCLONE_CONFIG_M_PASS": obscured,
    }


class Rclone:
    """rclone against one mirror's write port, as remote ``m:``."""

    def __init__(
        self, cfg: Config, addr: MirrorAddr, deadline: float, rclone: str = RCLONE
    ) -> None:
        self.deadline = deadline
        self.rclone = rclone
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PublishError(
                "its share of the publish deadline ran out before rclone obscure"
            )
        try:
            obscured = subprocess.run(
                [rclone, "obscure", "-"],
                input=cfg.password,
                capture_output=True,
                text=True,
                check=True,
                env=_inherited(os.environ),
                timeout=min(OBSCURE_TIMEOUT_S, remaining),
            ).stdout.strip()
        except subprocess.TimeoutExpired as err:
            raise PublishError("rclone obscure timed out") from err
        except (OSError, subprocess.SubprocessError) as err:
            raise PublishError("rclone obscure failed") from err
        self.env = rclone_env(addr, cfg.user, obscured, os.environ)

    def cleanup(self, remote: str) -> bool:
        """Try one ``purge`` of ``remote``, on its own short budget.

        Return whether it succeeded.  It runs outside the deadline, so a
        share that ran out still gets its purge.
        """
        try:
            done = subprocess.run(
                [self.rclone, "purge", remote],
                env=self.env,
                check=False,
                capture_output=True,
                timeout=CLEANUP_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return done.returncode == 0

    def run(self, *args: str) -> None:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise PublishError("its share of the publish deadline ran out")
        try:
            # rclone's output can name the mirror, so it stays out of the log.
            subprocess.run(
                [self.rclone, "--retries", "3", "--low-level-retries", "10", *args],
                env=self.env,
                check=True,
                capture_output=True,
                timeout=remaining,
            )
        except subprocess.CalledProcessError as err:
            raise PublishError(f"rclone {args[0]} exited {err.returncode}") from err
        except subprocess.TimeoutExpired as err:
            raise PublishError(f"rclone {args[0]} timed out") from err


def _write_list(directory: Path, name: str, lines: Iterable[str]) -> Path:
    path = directory / name
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def _publish_to(
    cfg: Config,
    pos: int,
    mirror: Mirror,
    upload: Mapping[str, list[str]],
    extras: Mapping[str, Path],
    work: Path,
    deadline: float,
    rclone: str = RCLONE,
) -> bool:
    """Stage and MOVE one mirror's missing objects, then the extras.

    ``pos`` is the mirror's 1-based list position; it names the work files.
    Publish then tries to purge the staging tree, after the moves and on
    an error, an interrupt, or a SIGTERM (see ``main``).  The purge is
    best effort: return whether the one after the moves succeeded.  A
    SIGKILL, a failed purge, or an unreachable mirror leaves the tree for
    the mirror to expire.
    """
    inflight = staging_name(cfg, secrets.token_hex(NONCE_BYTES))
    rc = Rclone(cfg, mirror.addr, deadline, rclone)
    try:
        _stage_and_move(cfg, pos, rc, inflight, upload, extras, work)
    except BaseException:
        rc.cleanup(f"m:{inflight}")
        raise
    return rc.cleanup(f"m:{inflight}")


def staging_name(cfg: Config, nonce: str) -> str:
    """This publish's staging tree: run, attempt, job, and a fresh nonce."""
    return f".inflight-{cfg.run_id}-{cfg.attempt}-{cfg.job}-{nonce}"


def buildstats_prefix(cfg: Config) -> str:
    """Where this job's buildstats go on a mirror."""
    return f"buildstats/{cfg.run_id}-{cfg.attempt}-{cfg.job}"


def _stage_and_move(
    cfg: Config,
    pos: int,
    rc: Rclone,
    inflight: str,
    upload: Mapping[str, list[str]],
    extras: Mapping[str, Path],
    work: Path,
) -> None:
    roots = {
        "sstate": cfg.sstate_dir,
        "downloads": cfg.dl_dir,
        "buildstats": cfg.buildstats_base,
    }
    moved: list[str] = []
    for cls, rels in upload.items():
        if not rels:
            continue
        files = _write_list(work, f"{pos}-{cls}.lst", rels)
        prefix = buildstats_prefix(cfg) if cls == "buildstats" else cls
        dest = f"m:{inflight}/{prefix}"
        rc.run(
            "copy",
            "--no-traverse",
            "--transfers",
            "16",
            "--files-from-raw",
            str(files),
            str(roots[cls]),
            dest,
        )
        moved += [f"{prefix}/{r}" for r in rels]
    for rel, local in extras.items():
        rc.run("copyto", str(local), f"m:{inflight}/{rel}")
    for i, batch in enumerate([*move_batches(moved), *[[r] for r in extras]]):
        files = _write_list(work, f"{pos}-move{i}.lst", batch)
        rc.run(
            "move",
            "--no-traverse",
            "--ignore-existing",
            "--files-from-raw",
            str(files),
            f"m:{inflight}",
            "m:",
        )


def private_dir_problem(directory: Path) -> str:
    """Why ``directory`` is not this user's private directory; "" when it is."""
    try:
        info = directory.lstat()
    except OSError:
        return DIRECTORY_MISSING
    if not stat.S_ISDIR(info.st_mode):
        return "not a directory"
    if info.st_uid != os.getuid():
        return "owned by another user"
    if info.st_mode & 0o077:
        return "open to other users"
    return ""


def snapshot(cfg: Config, state: Path) -> None:
    """Record the objects and buildstats runs that exist before the build.

    The state file goes in a private directory, created here with mode 0700.
    A cache directory that cannot be listed, or an OS error (an unreadable
    BUILDSTATS_BASE, a full disk), is a PublishError: no snapshot is better
    than one that reads an unreadable cache as empty.
    """
    try:
        state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as err:
        # A regular file or a dangling symlink at the path, for one.
        problem = private_dir_problem(state.parent) or "not creatable"
        raise PublishError(f"snapshot directory is {problem}") from err
    problem = private_dir_problem(state.parent)
    if problem:
        raise PublishError(f"snapshot directory is {problem}")
    try:
        _write_snapshot(cfg, state)
    except OSError as err:
        raise PublishError(f"cannot take the snapshot ({type(err).__name__})") from err


def _runs(base: Path) -> list[str]:
    """The directories in BUILDSTATS_BASE.

    A BUILDSTATS_BASE that does not exist, or is not a directory, holds
    none; any other OSError propagates.
    """
    try:
        with os.scandir(base) as it:
            return sorted(entry.name for entry in it if entry.is_dir())
    except (FileNotFoundError, NotADirectoryError):
        return []


def _write_snapshot(cfg: Config, state: Path) -> None:
    text = json.dumps(
        {
            "start": time.time(),
            "objects": list_objects(cfg.sstate_dir, cfg.dl_dir),
            "buildstats": _runs(cfg.buildstats_base),
        }
    )
    # A temporary file in the same directory and an atomic rename, so a step
    # that dies mid-write leaves no torn state file.
    fd, tmp = tempfile.mkstemp(dir=state.parent, prefix=f".{state.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, state)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@dataclass(frozen=True, slots=True)
class Snapshot:
    """What ``snapshot`` recorded before the build."""

    start: float
    objects: list[str]
    buildstats: list[str]


def _strings(value: object) -> list[str] | None:
    if isinstance(value, list) and all(isinstance(s, str) for s in value):
        return value
    return None


def read_state(state: Path) -> Snapshot | None:
    """The snapshot's record, or None when it is unreadable or malformed."""
    try:
        record = json.loads(state.read_bytes())
    except (OSError, ValueError, RecursionError):
        # RecursionError: deep nesting, which json raises on some Pythons.
        return None
    if not isinstance(record, dict):
        return None
    start = record.get("start")
    objects, runs = _strings(record.get("objects")), _strings(record.get("buildstats"))
    if isinstance(start, bool) or not isinstance(start, (int, float)):
        return None
    if objects is None or runs is None:
        return None
    try:
        return Snapshot(float(start), objects, runs)
    except OverflowError:
        # An integer start too large for a float.
        return None


def _buildstats_files(cfg: Config, before: Iterable[str]) -> list[str]:
    """This build's own buildstats files, named relative to BUILDSTATS_BASE.

    Only the directory named by ``cfg.buildname``, and only when it is new
    since the snapshot and no part of its path is a symlink: other jobs
    that share BUILDSTATS_BASE write their own directories there too.  An
    OSError other than absence while a part is probed propagates.
    """
    if not cfg.buildname or cfg.buildname.split("/")[0] in set(before):
        return []
    own = cfg.buildstats_base
    for part in cfg.buildname.split("/"):
        own = own / part
        try:
            info = os.lstat(own)
        except (FileNotFoundError, NotADirectoryError):
            return []
        if not stat.S_ISDIR(info.st_mode):
            return []
    return [f"{cfg.buildname}/{rel}" for rel in _files(own, True)]


def _used_archives(cfg: Config, end: Iterable[str], start: float) -> list[str]:
    used = []
    for name in end:
        if is_sstate_archive(name):
            try:
                if (
                    _local_path(name, cfg.sstate_dir, cfg.dl_dir).stat().st_mtime
                    >= start
                ):
                    used.append(name)
            except OSError:
                continue
    return used


def _size(paths: Iterable[Path]) -> int:
    total = 0
    for path in paths:
        try:
            total += path.stat().st_size
        except OSError:
            continue
    return total


@dataclass(frozen=True, slots=True)
class _Plan:
    """What every mirror is offered."""

    offer: list[str]
    stats: list[str]
    usage: list[str]
    name: str
    # The manifest lines computed so far, by name.
    manifest: dict[str, str] = field(default_factory=dict)


def _upload_classes(missing: Iterable[str], stats: list[str]) -> dict[str, list[str]]:
    missing = list(missing)
    return {
        "sstate": [
            n.removeprefix("sstate/") for n in missing if n.startswith("sstate/")
        ],
        "downloads": [
            n.removeprefix("downloads/") for n in missing if n.startswith("downloads/")
        ],
        "buildstats": stats,
    }


def _publish_mirror(
    cfg: Config,
    pos: int,
    mirror: Mirror,
    plan: _Plan,
    work: Path,
    rclone: str,
    deadline: float,
) -> tuple[bool, str]:
    """Publish to one mirror within ``deadline``, its share of the time.

    Return whether it took the upload, and its line.  No input from the
    mirror (its status file included) can end the step with a traceback.
    """
    label = f"mirror {pos}"
    if mirror.error:
        return False, f"- {label}: skipped, {mirror.error}"
    if time.monotonic() >= deadline:
        return False, f"- {label}: failed, its share of the publish deadline ran out"
    # An offered name left unknown is uploaded: the moves skip a name the
    # mirror has (--ignore-existing), and a complete mirror is the goal.
    missing = [n for n in plan.offer if n not in mirror.present]
    local = [_local_path(n, cfg.sstate_dir, cfg.dl_dir) for n in missing]
    local += [cfg.buildstats_base / s for s in plan.stats]
    try:
        # Read the status again just before this mirror's upload, and judge
        # it by the time of that read: the survey's copy may be minutes old.
        df_json = fetch_text(_status_url(mirror.addr))
        read_at = _now()
        if not has_room(df_json, _size(local), read_at):
            return False, f"- {label}: skipped, no room or stale status file"
        extras = {
            f".usage/{plan.name}.txt": _write_list(
                work, f"{pos}-usage.txt", plan.usage
            ),
            f".manifest/{plan.name}.sha256": _write_list(
                work,
                f"{pos}-manifest.sha256",
                manifest_lines(missing, cfg.sstate_dir, cfg.dl_dir, plan.manifest),
            ),
        }
        upload = _upload_classes(missing, plan.stats)
        purged = _publish_to(cfg, pos, mirror, upload, extras, work, deadline, rclone)
    except PublishError as err:
        return False, f"- {label}: failed, {err}"
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError) as err:
        # The message of these can name a path or an address.
        return False, f"- {label}: failed, {type(err).__name__}"
    if not purged:
        print(
            f"::warning::{label}: the staging tree was not purged;"
            " the mirror expires stale staging trees"
        )
    # rclone skips a listed file that is gone, with no error, so the line
    # counts only the files still there after the upload.
    there = [_is_there(path) for path in local]
    objects, stats = sum(there[: len(missing)]), sum(there[len(missing) :])
    return True, f"- {label}: {objects} objects, {stats} buildstats files"


def _append_summary(summary: Path | None, lines: list[str]) -> None:
    """Append the report to the step summary; a failed write is a warning."""
    if summary is None:
        return
    try:
        with summary.open("a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError:
        print("::warning::could not write the step summary")


def _state_problem(state: Path) -> str:
    """Why there is no snapshot file to read; "" when there is one."""
    try:
        info = _stat(state)
    except OSError:
        return "the snapshot cannot be probed"
    if info is None or not stat.S_ISREG(info.st_mode):
        return "no snapshot to compare against"
    return ""


def publish(cfg: Config, state: Path, rclone: str = RCLONE) -> str:
    """Publish this job's objects; return the step's verdict.

    The deadline starts here, so the walk and the survey count against it.
    """
    deadline = time.monotonic() + cfg.deadline_s
    # The directory first: its lstat needs no search of it, so when the
    # lstat succeeds, a directory owned by another user or open to others
    # is named as such, not as a failed probe of the state file.  With no
    # directory, no snapshot was taken, and the state probe says so.
    problem = private_dir_problem(state.parent)
    if problem and problem != DIRECTORY_MISSING:
        print(
            f"::warning::mirror publish skipped: the snapshot directory is {problem},"
            " so nothing was published"
        )
        return "skipped"
    problem = _state_problem(state)
    if problem:
        print(f"::warning::mirror publish skipped: {problem}, so nothing was published")
        return "skipped"
    before = read_state(state)
    if before is None:
        print(
            "::warning::mirror publish skipped: the snapshot is unreadable"
            " (truncated or not a snapshot record), so nothing was published"
        )
        return "skipped"
    start = _now()
    try:
        end = list_objects(cfg.sstate_dir, cfg.dl_dir)
        stats = _buildstats_files(cfg, before.buildstats)
    except PublishError as err:
        # An unreadable cache directory: its objects would not be offered.
        return _report(cfg, "failed", 0, [f"- {err}, so nothing was published"])
    except (OSError, RecursionError) as err:
        # The message of an OSError can name a path.
        line = (
            f"- the cache walk failed ({type(err).__name__}), so nothing was published"
        )
        return _report(cfg, "failed", 0, [line])
    used = _used_archives(cfg, end, before.start)
    # Only objects new since the snapshot are offered.  The archives with
    # an mtime at or after the snapshot (one this build wrote, another job
    # touched, or the setscene check found) are HEADed too, for the usage
    # list; one that is not new is never uploaded.
    offer = new_objects(before.objects, end)
    probe = sorted(set(offer) | set(used))
    count = len(cfg.mirrors)
    # Each survey gets the time left divided by the surveys and uploads
    # still to run, so the surveys leave the uploads time.
    mirrors = [
        _survey(addr, probe, _share(deadline, 2 * count - k))
        for k, addr in enumerate(cfg.mirrors)
    ]
    plan = _Plan(
        offer=offer,
        stats=stats,
        usage=usage_lines(
            used, {str(i): m.present | m.unknown for i, m in enumerate(mirrors, 1)}
        ),
        name=run_name(start, cfg.run_id, cfg.attempt, cfg.job),
    )
    reached = 0
    report = []
    try:
        tmp_dir = tempfile.TemporaryDirectory()
    except OSError as err:
        line = (
            f"- no temporary directory ({type(err).__name__}), so nothing was published"
        )
        return _report(cfg, "failed", 0, [line])
    with tmp_dir as tmp:
        for pos, mirror in enumerate(mirrors, 1):
            # The time left divided by the mirrors left: one that ends
            # early passes its time on.
            share = _share(deadline, count - pos + 1)
            took, line = _publish_mirror(
                cfg, pos, mirror, plan, Path(tmp), rclone, share
            )
            reached += took
            report.append(line)
    return _report(cfg, status(reached, len(mirrors)), reached, report)


def _report(cfg: Config, verdict: str, reached: int, report: list[str]) -> str:
    """Print the step's report and add it to the step summary; return the verdict."""
    lines = [
        f"### Mirror publish: {verdict} ({reached} of {len(cfg.mirrors)} mirrors)",
        "",
        *report,
    ]
    print("\n".join(lines))
    _append_summary(cfg.summary, lines)
    if verdict == "degraded":
        print(partial_warning(reached, len(cfg.mirrors)))
    return verdict


def _terminate(signum: int, _frame: FrameType | None) -> NoReturn:
    """Turn a SIGTERM into SystemExit."""
    raise SystemExit(128 + signum)


def main(argv: Sequence[str], rclone: str = RCLONE) -> int:
    previous = signal.signal(signal.SIGTERM, _terminate)
    try:
        return _main(argv, rclone)
    finally:
        signal.signal(signal.SIGTERM, previous)


def read_inputs(stream: BinaryIO) -> dict[str, str]:
    """The publish inputs, from NUL-terminated ``NAME=VALUE`` records.

    Only the names in REQUIRED_INPUTS are accepted, each at most once.
    An error that concerns one record names it by position, never by its
    content.
    """
    data = stream.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        raise PublishError("standard input is larger than the inputs can be")
    if data and not data.endswith(b"\0"):
        raise PublishError("standard input does not end with a NUL")
    inputs: dict[str, str] = {}
    for pos, record in enumerate(data.split(b"\0")[:-1], 1):
        name, sep, value = record.partition(b"=")
        key = name.decode("ascii", "replace")
        if not sep or key not in REQUIRED_INPUTS or key in inputs:
            raise PublishError(f"standard input record {pos} is not a new input")
        try:
            inputs[key] = value.decode()
        except UnicodeDecodeError as err:
            raise PublishError(f"standard input record {pos} is not UTF-8") from err
    return inputs


def environment(environ: Mapping[str, str], stdin: BinaryIO | None) -> dict[str, str]:
    """The step's inputs: the environment, or with ``stdin`` the inputs from it.

    With ``stdin``, the publish inputs come only from it, and their values in
    the environment are ignored.
    """
    env = dict(environ)
    if stdin is not None:
        env = {k: v for k, v in env.items() if k not in REQUIRED_INPUTS}
        env.update(read_inputs(stdin))
    return env


def _main(argv: Sequence[str], rclone: str) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "publish").splitlines()[0])
    parser.add_argument("action", choices=("snapshot", "publish"))
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument(
        "--secrets-stdin",
        action="store_true",
        help="read the publish inputs from standard input, not the environment",
    )
    args = parser.parse_args(argv)
    try:
        env = environment(os.environ, sys.stdin.buffer if args.secrets_stdin else None)
    except PublishError as err:
        print(f"publish: {err}", file=sys.stderr)
        return 2
    if not env.get("LAMADIST_PUBLISH_MIRRORS", "").strip():
        print("publish: no mirrors configured, nothing to do")
        event = env.get("GITHUB_EVENT_NAME", "")
        if args.action == "publish" and event not in ("", "pull_request"):
            print("::warning::no mirror list configured; nothing was published")
        return 0
    if args.action == "publish":
        missing = [k for k in REQUIRED_INPUTS if not env.get(k)]
        if missing:
            print(f"publish: missing inputs: {', '.join(missing)}", file=sys.stderr)
            return 2
    try:
        cfg = Config.from_env(env)
    except PublishError as err:
        print(f"publish: {err}", file=sys.stderr)
        return 2
    if args.action == "snapshot":
        try:
            snapshot(cfg, args.state)
        except PublishError as err:
            print(f"publish: {err}", file=sys.stderr)
            return 2
        return 0
    return 1 if publish(cfg, args.state, rclone) == "failed" else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
