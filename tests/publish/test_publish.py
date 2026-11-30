# SPDX-License-Identifier: Apache-2.0
"""Tests for the CI mirror publish step (container/publish/publish.py).

Unit tests cover the selection rules and the per-mirror decisions.  The
integration test runs the whole step against two real rclone mirrors
(a read port and a write port each, named in the mirror list) on loopback addresses.
"""

from __future__ import annotations

import ast
import base64
import dataclasses
import datetime as dt
import email.message
import errno
import functools
import hashlib
import http.client
import http.server
import io
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

import pytest

if TYPE_CHECKING:
    from typing import Self

try:
    import yaml
except ModuleNotFoundError:
    yaml = None

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "container" / "publish"))

import publish

NOW = dt.datetime(2026, 9, 27, 7, 0, 0, tzinfo=dt.timezone.utc)
GIB = 1 << 30
# ASCII digits to Arabic-Indic digits, which a bare \d would accept.
ARABIC_INDIC = {ord(str(d)): 0x0660 + d for d in range(10)}


def _touch(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# --- selection ---------------------------------------------------------


@pytest.mark.parametrize(
    ("rel", "wanted"),
    [
        ("ab/cd/sstate:zlib:x:1:r0:x:14:aa_populate_sysroot.tar.zst", True),
        ("ab/cd/sstate:zlib:x:1:r0:x:14:aa_populate_sysroot.tar.zst.siginfo", True),
        ("ab/cd/sstate:zlib:x:1:r0:x:14:aa_populate_sysroot.tar.zst.sig", True),
        ("universal/ab/sstate:x:::::aa_deploy.tar.zst", True),
        ("ab/cd/sstate:zlib:x:1:r0:x:14:aa_populate_sysroot.tar.zst.1234", False),
        ("ab/cd/sstate:zlib.tar.zst.lock", False),
    ],
)
def test_sstate_selection_uses_exact_suffixes(rel: str, wanted: bool) -> None:
    assert publish.is_sstate_object(rel) is wanted


@pytest.mark.parametrize(
    ("rel", "wanted"),
    [
        ("zlib-1.3.2.tar.xz", True),
        ("git2_github.com.madler.zlib.git.tar.gz", True),
        ("gitshallow_github.com.madler.zlib.git_1-2_main.tar.gz", True),
        ("uninative/abc/x86_64-nativesdk-libc.tar.xz", True),
        ("git2/github.com.madler.zlib.git/HEAD", False),
        ("git2_github.com.CVEProject.cvelistV5.git.tar.gz", False),
        ("gitshallow_github.com.fkie-cad.nvd-json-data-feeds.git_x.tar.gz", False),
        ("CVE_CHECK/nvdcve_2-2.db", False),
        ("somedir/file.tar.gz", False),
    ],
)
def test_download_selection_skips_clones_markers_and_cve_feeds(
    rel: str, wanted: bool
) -> None:
    assert publish.is_download_object(rel) is wanted


def test_listing_names_objects_by_their_mirror_path(tmp_path: Path) -> None:
    sstate, dl = tmp_path / "sstate", tmp_path / "dl"
    _touch(sstate / "ab/cd/sstate:a.tar.zst")
    _touch(sstate / "ab/cd/sstate:a.tar.zst.siginfo")
    _touch(sstate / "ab/cd/sstate:a.tar.zst.tmp")
    _touch(dl / "a-1.tar.gz")
    _touch(dl / "a-1.tar.gz.done")
    _touch(dl / "git2/x.git/HEAD")
    assert publish.list_objects(sstate, dl) == [
        "downloads/a-1.tar.gz",
        "sstate/ab/cd/sstate:a.tar.zst",
        "sstate/ab/cd/sstate:a.tar.zst.siginfo",
    ]


def test_a_download_is_listed_only_once_its_done_stamp_exists(tmp_path: Path) -> None:
    sstate, dl = tmp_path / "sstate", tmp_path / "dl"
    sstate.mkdir()
    _touch(dl / "partial-1.tar.gz")
    _touch(dl / "whole-1.tar.gz")
    _touch(dl / "whole-1.tar.gz.done")
    _touch(dl / "uninative/abc/loader.tar.xz")
    _touch(dl / "uninative/abc/whole.tar.xz")
    _touch(dl / "uninative/abc/whole.tar.xz.done")
    assert publish.list_objects(sstate, dl) == [
        "downloads/uninative/abc/whole.tar.xz",
        "downloads/whole-1.tar.gz",
    ]


def test_a_fifo_in_a_cache_is_not_listed_or_hashed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sstate, dl = tmp_path / "sstate", tmp_path / "dl"
    sstate.mkdir()
    _touch(dl / "whole-1.tar.gz")
    _touch(dl / "whole-1.tar.gz.done")
    os.mkfifo(dl / "fifo-1.tar.gz")
    _touch(dl / "fifo-1.tar.gz.done")

    def blocked(_signum: int, _frame: object) -> None:
        # Not an OSError, which manifest_lines would catch.
        pytest.fail("the listing or the hash blocked on the FIFO")

    previous = signal.signal(signal.SIGALRM, blocked)
    signal.alarm(5)
    try:
        names = publish.list_objects(sstate, dl)
        lines = publish.manifest_lines(names, sstate, dl)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    assert names == ["downloads/whole-1.tar.gz"]
    assert [ln.split()[1] for ln in lines] == names
    assert "::warning::a cache entry that is a FIFO" in capsys.readouterr().out


def _touch_bytes(directory: Path, name: bytes) -> None:
    """Create a file whose name is raw bytes, which need not be UTF-8."""
    directory.mkdir(parents=True, exist_ok=True)
    with open(os.fsencode(directory) + b"/" + name, "wb") as f:
        f.write(b"x")


def test_a_name_with_a_control_character_or_no_utf8_form_is_not_listed(
    tmp_path: Path,
) -> None:
    """Such a name could split a --files-from-raw list or fail to quote."""
    sstate, dl = tmp_path / "sstate", tmp_path / "dl"
    _touch(sstate / "ab/sstate:good.tar.zst")
    _touch(sstate / "ab/sstate:new\nline.tar.zst")
    _touch(sstate / "ab/sstate:tab\there.tar.zst")
    _touch(sstate / "a\x1bb/sstate:in-a-bad-dir.tar.zst")
    _touch_bytes(sstate / "ab", b"sstate:\xff.tar.zst")
    _touch(dl / "new\nline-1.tar.gz")
    _touch(dl / "new\nline-1.tar.gz.done")
    _touch_bytes(dl, b"\xff-1.tar.gz")
    _touch_bytes(dl, b"\xff-1.tar.gz.done")
    names = publish.list_objects(sstate, dl)
    assert names == ["sstate/ab/sstate:good.tar.zst"]
    "\n".join(names).encode()


def test_a_buildstats_file_with_an_unsafe_name_is_not_listed(tmp_path: Path) -> None:
    bs = tmp_path / "bs"
    _touch(bs / "run1/zlib/do_compile")
    _touch(bs / "run1/zlib/do_\ncompile")
    _touch_bytes(bs / "run1/zlib", b"do_\xff")
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"], buildname="run1")
    assert publish._buildstats_files(cfg, []) == ["run1/zlib/do_compile"]


def test_a_build_name_with_a_control_character_is_not_used(tmp_path: Path) -> None:
    path = tmp_path / "gitversion.env"
    path.write_text("export BUILDNAME='2026\x1b-0.1.0'\n")
    assert publish.read_buildname(path) == ""


def test_publish_survives_unsafe_names_in_the_caches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_rclone: type[_FakeRclone],
) -> None:
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    monkeypatch.setattr(publish, "fetch_text", lambda _u: _df_live(100 * GIB).decode())
    monkeypatch.setattr(publish, "url_exists", lambda _url: False)
    state = tmp_path / "state.json"
    publish.snapshot(cfg, state)
    _touch(cfg.sstate_dir / "ab/sstate:n.tar.zst", b"n")
    _touch(cfg.sstate_dir / "ab/sstate:a\nb.tar.zst", b"n")
    _touch_bytes(cfg.sstate_dir / "ab", b"sstate:\xff.tar.zst")
    assert publish.publish(cfg, state) == "ok"
    assert fake_rclone.copied == [["ab/sstate:n.tar.zst"]]


def test_only_objects_absent_at_job_start_are_new() -> None:
    start = ["sstate/a.tar.zst", "downloads/x.tar.gz"]
    end = [
        "sstate/a.tar.zst",
        "sstate/b.tar.zst",
        "downloads/x.tar.gz",
        "downloads/y.tar.gz",
    ]
    assert publish.new_objects(start, end) == ["downloads/y.tar.gz", "sstate/b.tar.zst"]


def test_moves_put_sidecars_before_their_archives() -> None:
    names = [
        "sstate/a.tar.zst",
        "sstate/a.tar.zst.siginfo",
        "downloads/x.tar.gz",
        "sstate/a.tar.zst.sig",
    ]
    batches = publish.move_batches(names)
    flat = [n for batch in batches for n in batch]
    assert flat.index("sstate/a.tar.zst.siginfo") < flat.index("sstate/a.tar.zst")
    assert flat.index("sstate/a.tar.zst.sig") < flat.index("sstate/a.tar.zst")
    assert sorted(flat) == sorted(names)


def test_only_sstate_names_move_as_archives_or_sidecars() -> None:
    names = ["downloads/x.tar.zst", "downloads/x.tar.zst.sig", "sstate/a.tar.zst"]
    assert publish.move_batches(names) == [
        ["sstate/a.tar.zst"],
        ["downloads/x.tar.zst", "downloads/x.tar.zst.sig"],
    ]


# --- per-mirror decisions ----------------------------------------------


def _df(free: int, age_s: int, now: dt.datetime = NOW) -> str:
    stamp = (now - dt.timedelta(seconds=age_s)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return json.dumps({"free_bytes": free, "time": stamp})


def _df_live(free: int) -> bytes:
    """A status file as a live mirror writes it: stamped with the real clock."""
    return _df(free, 0, dt.datetime.now(dt.timezone.utc)).encode()


def test_room_needs_the_upload_plus_five_gib() -> None:
    assert publish.has_room(_df(6 * GIB, 30), GIB, NOW)
    assert not publish.has_room(_df(6 * GIB - 1, 30), GIB, NOW)


@pytest.mark.parametrize(
    "text",
    [
        None,
        "not json",
        json.dumps({"time": "2026-09-27T07:00:00Z"}),
        json.dumps({"free_bytes": 100 * GIB}),
        json.dumps({"free_bytes": 100 * GIB, "time": "yesterday"}),
        '{"free_bytes": Infinity, "time": "2026-09-27T07:00:00Z"}',
        '{"free_bytes": -Infinity, "time": "2026-09-27T07:00:00Z"}',
        '{"free_bytes": NaN, "time": "2026-09-27T07:00:00Z"}',
        '{"free_bytes": 1e999, "time": "2026-09-27T07:00:00Z"}',
        '{"free_bytes": ' + "9" * 5000 + ', "time": "2026-09-27T07:00:00Z"}',
        '{"free_bytes": [], "time": "2026-09-27T07:00:00Z"}',
    ],
)
def test_a_missing_or_malformed_status_file_means_no_room(text: str | None) -> None:
    assert not publish.has_room(text, 0, NOW)


def test_a_status_file_older_than_five_minutes_means_no_room() -> None:
    assert publish.has_room(_df(100 * GIB, 299), 0, NOW)
    assert not publish.has_room(_df(100 * GIB, 301), 0, NOW)


def test_a_future_dated_status_file_means_no_room() -> None:
    assert publish.has_room(_df(100 * GIB, -30), 0, NOW)
    assert not publish.has_room(_df(100 * GIB, -3600), 0, NOW)


@pytest.mark.parametrize(
    "stamp",
    ["2026-09-27T06:59:30Z", "2026-09-27T06:59:30.5Z", "2026-09-27T06:59:30.123456Z"],
)
def test_the_status_time_is_utc_with_z_and_up_to_six_fraction_digits(
    stamp: str,
) -> None:
    text = json.dumps({"free_bytes": 100 * GIB, "time": stamp})
    assert publish.has_room(text, 0, NOW)


@pytest.mark.parametrize(
    "stamp",
    [
        "20260927T065930Z",  # ISO 8601 basic format
        "2026-09-27T06:59:30+00:00",  # an offset instead of Z
        "2026-09-27T06:59:30",  # no zone
        "2026-09-27T06:59:30.1234567Z",  # seven fraction digits
        "2026-09-27 06:59:30Z",  # a space instead of T
        "2026-09-27T06:59:30Z".translate(ARABIC_INDIC),  # other digits
        "2026-09-27T06:59:30." + "5".translate(ARABIC_INDIC) + "Z",
    ],
)
def test_a_status_time_in_any_other_format_means_no_room(stamp: str) -> None:
    text = json.dumps({"free_bytes": 100 * GIB, "time": stamp})
    assert not publish.has_room(text, 0, NOW)


def test_the_status_time_form_takes_ascii_digits_only() -> None:
    """The form itself rejects other digits, whatever strptime accepts."""
    assert publish.STATUS_TIME.fullmatch("2026-09-27T06:59:30.5Z")
    for stamp in ("2026-09-27T06:59:30Z", "2026-09-27T06:59:30.5Z"):
        assert publish.STATUS_TIME.fullmatch(stamp.translate(ARABIC_INDIC)) is None


@pytest.mark.parametrize(
    ("reached", "total", "status"),
    [
        (3, 3, "ok"),
        (1, 1, "ok"),
        (2, 3, "degraded"),
        (1, 2, "degraded"),
        (0, 2, "failed"),
    ],
)
def test_status_compares_the_mirrors_reached_to_the_mirrors_configured(
    reached: int, total: int, status: str
) -> None:
    assert publish.status(reached, total) == status


def test_run_names_carry_the_start_time_run_attempt_and_job() -> None:
    assert (
        publish.run_name(NOW, "123", "2", "build-x86-64")
        == "20260927T070000Z-123-2-build-x86-64"
    )


def test_usage_lists_used_archives_found_on_any_mirror() -> None:
    used = [
        "sstate/b.tar.zst",
        "sstate/a.tar.zst",
        "sstate/a.tar.zst.siginfo",
        "sstate/c.tar.zst",
    ]
    present = {"m0": {"sstate/a.tar.zst"}, "m1": {"sstate/b.tar.zst"}}
    assert publish.usage_lines(used, present) == [
        "sstate/a.tar.zst",
        "sstate/b.tar.zst",
    ]


def test_usage_lists_no_download_that_ends_like_an_archive() -> None:
    used = ["downloads/x.tar.zst", "sstate/a.tar.zst"]
    present = {"m0": {"downloads/x.tar.zst", "sstate/a.tar.zst"}}
    assert publish.usage_lines(used, present) == ["sstate/a.tar.zst"]


def test_manifest_lines_are_sha256sum_format(tmp_path: Path) -> None:
    dl = tmp_path / "dl"
    _touch(dl / "a.tar.gz", b"abc")
    lines = publish.manifest_lines(["downloads/a.tar.gz"], tmp_path / "sstate", dl)
    assert lines == [
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad  downloads/a.tar.gz"
    ]


# --- inputs ----------------------------------------------------------------


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for key in (*publish.REQUIRED_INPUTS, "GITHUB_STEP_SUMMARY", "GITHUB_EVENT_NAME"):
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


@pytest.mark.parametrize("action", ["snapshot", "publish"])
def test_without_a_mirror_list_the_step_does_nothing(
    action: str, tmp_path: Path, clean_env: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state.json"
    assert publish.main([action, "--state", str(state)]) == 0
    assert not state.exists()


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
def test_publish_warns_when_a_non_pull_request_event_has_no_mirror_list(
    event: str,
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clean_env.setenv("GITHUB_EVENT_NAME", event)
    assert publish.main(["publish", "--state", str(tmp_path / "s.json")]) == 0
    assert "::warning::" in capsys.readouterr().out


@pytest.mark.parametrize("event", [None, "pull_request"])
def test_publish_stays_quiet_without_a_list_on_a_pull_request_or_locally(
    event: str | None,
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if event:
        clean_env.setenv("GITHUB_EVENT_NAME", event)
    assert publish.main(["publish", "--state", str(tmp_path / "s.json")]) == 0
    assert "::warning::" not in capsys.readouterr().out


def test_snapshot_without_a_mirror_list_stays_quiet_on_a_push(
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clean_env.setenv("GITHUB_EVENT_NAME", "push")
    assert publish.main(["snapshot", "--state", str(tmp_path / "s.json")]) == 0
    assert "::warning::" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "absent",
    ["LAMADIST_PUBLISH_USER", "LAMADIST_PUBLISH_PASSWORD"],
)
def test_publish_requires_every_input_and_names_the_missing_one(
    absent: str,
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for key in publish.REQUIRED_INPUTS:
        if key != absent:
            clean_env.setenv(key, "1")
    assert publish.main(["publish", "--state", str(tmp_path / "s.json")]) == 2
    assert absent in capsys.readouterr().err


def _stdin(monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    monkeypatch.setattr(publish.sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))


def _records(**values: str) -> bytes:
    return b"".join(f"{k}={v}".encode() + b"\0" for k, v in values.items())


def test_the_secrets_are_read_from_standard_input(
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With the flag, the inputs come from stdin; none is in the environment."""
    _stdin(
        clean_env,
        _records(
            LAMADIST_PUBLISH_MIRRORS="m1.example.invalid:1:2",
            LAMADIST_PUBLISH_USER="tester",
            LAMADIST_PUBLISH_PASSWORD="p=q",
        ),
    )
    for key in ("SSTATE_DIR", "DL_DIR", "BUILDSTATS_BASE"):
        clean_env.setenv(key, str(tmp_path / key))
    state = tmp_path / "s.json"
    assert publish.main(["publish", "--state", str(state), "--secrets-stdin"]) == 0
    assert "no snapshot to compare against" in capsys.readouterr().out


def test_the_inputs_from_standard_input_parse_as_records() -> None:
    data = _records(
        LAMADIST_PUBLISH_MIRRORS="a:1:2 b:3:4", LAMADIST_PUBLISH_USER="tester"
    )
    assert publish.read_inputs(io.BytesIO(data)) == {
        "LAMADIST_PUBLISH_MIRRORS": "a:1:2 b:3:4",
        "LAMADIST_PUBLISH_USER": "tester",
    }


def test_with_the_flag_the_environment_values_are_ignored(
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for key in publish.REQUIRED_INPUTS:
        clean_env.setenv(key, "1")
    _stdin(clean_env, _records(LAMADIST_PUBLISH_MIRRORS="m1.example.invalid:1:2"))
    state = tmp_path / "s.json"
    assert publish.main(["publish", "--state", str(state), "--secrets-stdin"]) == 2
    err = capsys.readouterr().err
    assert "LAMADIST_PUBLISH_USER" in err
    assert "LAMADIST_PUBLISH_PASSWORD" in err


@pytest.mark.parametrize(
    "data",
    [
        b"LAMADIST_PUBLISH_MIRRORS=s3cret",
        b"OTHER=s3cret\0",
        b"LAMADIST_PUBLISH_USER=s3cret\0LAMADIST_PUBLISH_USER=s3cret\0",
        b"s3cret\0",
        b"LAMADIST_PUBLISH_USER=\xffs3cret\0",
    ],
    ids=["unterminated", "unknown_name", "repeated", "no_name", "not_utf8"],
)
def test_malformed_standard_input_exits_2_without_its_values(
    data: bytes,
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _stdin(clean_env, data)
    state = tmp_path / "s.json"
    assert publish.main(["snapshot", "--state", str(state), "--secrets-stdin"]) == 2
    out = capsys.readouterr()
    assert "standard input" in out.err
    assert "s3cret" not in out.out + out.err


def test_the_mirror_list_and_the_credential_are_the_only_inputs() -> None:
    assert publish.REQUIRED_INPUTS == (
        "LAMADIST_PUBLISH_MIRRORS",
        "LAMADIST_PUBLISH_USER",
        "LAMADIST_PUBLISH_PASSWORD",
    )


def test_a_mirror_entry_carries_a_read_port_and_a_write_port() -> None:
    (addr,) = publish.parse_mirrors("cache.example.invalid:18080:18081")
    assert addr == publish.MirrorAddr("cache.example.invalid", 18080, 18081)
    assert (
        addr.read_url("sstate/ab/x") == "http://cache.example.invalid:18080/sstate/ab/x"
    )
    assert addr.write_url == "http://cache.example.invalid:18081"


def test_a_bracketed_ipv6_literal_is_allowed() -> None:
    first, second = publish.parse_mirrors("[2001:db8::1]:18080:18081 192.0.2.9:1:65535")
    assert first == publish.MirrorAddr("[2001:db8::1]", 18080, 18081)
    assert (
        first.read_url(".status/df.json")
        == "http://[2001:db8::1]:18080/.status/df.json"
    )
    assert first.write_url == "http://[2001:db8::1]:18081"
    assert second == publish.MirrorAddr("192.0.2.9", 1, 65535)


@pytest.mark.parametrize(
    "entry",
    [
        "cache.example.invalid",  # no ports
        "cache.example.invalid:18080",  # a single port
        "cache.example.invalid::18081",  # missing read port
        "cache.example.invalid:18080:",  # missing write port
        "cache.example.invalid:0:18081",
        "cache.example.invalid:18080:0",
        "cache.example.invalid:65536:18081",
        "cache.example.invalid:18080:65536",
        "cache.example.invalid:http:18081",
        "cache.example.invalid:18080:dav",
        "cache.example.invalid:80x:18081",
        "cache.example.invalid:+80:18081",
        "cache.example.invalid:18080:18081:18082",
        ":18080:18081",
        "2001:db8::1:18080:18081",  # IPv6 without brackets
        "[2001:db8::1:18080:18081",
        "http://cache.example.invalid:18080:18081",
        "user@cache.example.invalid:18080:18081",
        "cache.example.invalid/path:18080:18081",
        "cache.example.invalid:18080:18081/path",
        "cache.example.invalid:18080:18081?q",
        "under_score.example.invalid:18080:18081",
        "cache,example.invalid:18080:18081",
        "caf\u00e9.example.invalid:18080:18081",
        "cache.example.invalid%00:18080:18081",
    ],
)
def test_a_malformed_mirror_entry_is_rejected_by_position(entry: str) -> None:
    with pytest.raises(publish.PublishError) as err:
        publish.parse_mirrors(f"good.example.invalid:1:2 {entry}")
    assert "mirror 2" in str(err.value)
    assert entry not in str(err.value)
    assert "good.example.invalid" not in str(err.value)


@pytest.mark.parametrize("action", ["snapshot", "publish"])
@pytest.mark.parametrize(
    "entry",
    [
        "secret.example.invalid",
        "secret.example.invalid:18080",
        "secret.example.invalid:18080:notaport",
    ],
)
def test_a_malformed_entry_exits_2_without_naming_the_mirror(
    action: str,
    entry: str,
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clean_env.setenv("LAMADIST_PUBLISH_MIRRORS", f"good.example.invalid:1:2 {entry}")
    clean_env.setenv("LAMADIST_PUBLISH_USER", "tester")
    clean_env.setenv("LAMADIST_PUBLISH_PASSWORD", "p")
    for name in ("SSTATE_DIR", "DL_DIR", "BUILDSTATS_BASE"):
        clean_env.setenv(name, str(tmp_path / name))
    assert publish.main([action, "--state", str(tmp_path / "s.json")]) == 2
    err = capsys.readouterr().err
    assert "mirror 2" in err
    assert "secret.example.invalid" not in err
    assert "notaport" not in err
    assert "good.example.invalid" not in err


def test_snapshot_needs_only_the_mirror_list_and_the_cache_dirs(
    tmp_path: Path, clean_env: pytest.MonkeyPatch
) -> None:
    for name in ("SSTATE_DIR", "DL_DIR", "BUILDSTATS_BASE"):
        clean_env.setenv(name, str(tmp_path / name))
    clean_env.setenv("LAMADIST_PUBLISH_MIRRORS", "m0:1:2")
    state = tmp_path / "state.json"
    assert publish.main(["snapshot", "--state", str(state)]) == 0
    assert json.loads(state.read_text())["objects"] == []


def _publish_inputs(env: pytest.MonkeyPatch, tmp_path: Path, mirrors: str) -> None:
    for name in ("SSTATE_DIR", "DL_DIR", "BUILDSTATS_BASE"):
        env.setenv(name, str(tmp_path / name))
    env.setenv("LAMADIST_PUBLISH_MIRRORS", mirrors)
    env.setenv("LAMADIST_PUBLISH_USER", "tester")
    env.setenv("LAMADIST_PUBLISH_PASSWORD", "p")


def test_a_missing_snapshot_with_mirrors_set_warns_and_exits_0(
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _publish_inputs(clean_env, tmp_path, "m1.example.invalid:1:2")
    assert publish.main(["publish", "--state", str(tmp_path / "none.json")]) == 0
    out = capsys.readouterr().out
    assert "::warning::" in out
    assert "skipped" in out


@pytest.mark.parametrize(
    "data", [b'{"start": 1.0, "objects": ["sst', b"\xff\xfe", b"", b"[]", b'{"a": 1}']
)
def test_a_truncated_or_undecodable_snapshot_warns_and_exits_0(
    data: bytes,
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _publish_inputs(clean_env, tmp_path, "m1.example.invalid:1:2")
    state = tmp_path / "state.json"
    state.write_bytes(data)
    assert publish.main(["publish", "--state", str(state)]) == 0
    out = capsys.readouterr().out
    assert "::warning::mirror publish skipped" in out
    assert "unreadable" in out


def test_snapshot_writes_the_state_file_by_an_atomic_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    state = tmp_path / "snap" / "state.json"
    state.parent.mkdir(mode=0o700)
    renames: list[tuple[Path, Path]] = []
    real = os.replace

    def recording(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        renames.append((Path(src), Path(dst)))
        real(src, dst)

    monkeypatch.setattr(publish.os, "replace", recording)
    publish.snapshot(cfg, state)
    assert len(renames) == 1
    src, dst = renames[0]
    assert (src.parent, dst) == (state.parent, state)
    assert sorted(p.name for p in state.parent.iterdir()) == ["state.json"]
    assert json.loads(state.read_text())["objects"] == []


def test_a_snapshot_that_fails_before_its_rename_leaves_no_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    state = tmp_path / "snap" / "state.json"
    state.parent.mkdir(mode=0o700)

    def fail(_src: object, _dst: object) -> None:
        raise OSError("no space left")

    monkeypatch.setattr(publish.os, "replace", fail)
    with pytest.raises(
        publish.PublishError, match=r"cannot take the snapshot \(OSError"
    ):
        publish.snapshot(cfg, state)
    assert list(state.parent.iterdir()) == []


def test_snapshot_creates_a_private_state_directory(tmp_path: Path) -> None:
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    state = tmp_path / "lamadist-publish" / "state.json"
    publish.snapshot(cfg, state)
    assert state.is_file()
    assert state.parent.stat().st_mode & 0o777 == 0o700


def test_snapshot_refuses_a_state_directory_open_to_others(tmp_path: Path) -> None:
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    directory = tmp_path / "lamadist-publish"
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    with pytest.raises(publish.PublishError, match="snapshot directory"):
        publish.snapshot(cfg, directory / "state.json")
    assert not (directory / "state.json").exists()


def _a_regular_file(path: Path) -> None:
    path.write_text("x")


def _a_dangling_symlink(path: Path) -> None:
    path.symlink_to(path.with_name("missing"))


@pytest.mark.parametrize(
    "make", [_a_regular_file, _a_dangling_symlink], ids=lambda f: f.__name__
)
def test_snapshot_exits_2_with_one_line_when_its_directory_is_not_one(
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    make: Callable[[Path], None],
) -> None:
    for name in ("SSTATE_DIR", "DL_DIR", "BUILDSTATS_BASE"):
        clean_env.setenv(name, str(tmp_path / name))
    clean_env.setenv("LAMADIST_PUBLISH_MIRRORS", "m0:1:2")
    directory = tmp_path / "lamadist-publish"
    make(directory)
    assert publish.main(["snapshot", "--state", str(directory / "state.json")]) == 2
    err = capsys.readouterr().err
    assert err.startswith("publish: snapshot directory"), err
    assert len(err.splitlines()) == 1, err


def _open_to_others(directory: Path, _env: pytest.MonkeyPatch) -> Path:
    directory.chmod(0o750)
    return directory


def _owned_by_another_user(directory: Path, env: pytest.MonkeyPatch) -> Path:
    uid = os.getuid() + 1
    env.setattr(publish.os, "getuid", lambda: uid)
    return directory


def _a_symlink(directory: Path, _env: pytest.MonkeyPatch) -> Path:
    link = directory.with_name("link")
    link.symlink_to(directory)
    return link


@pytest.mark.parametrize(
    "make",
    [_open_to_others, _owned_by_another_user, _a_symlink],
    ids=lambda f: f.__name__,
)
def test_publish_skips_a_snapshot_whose_directory_is_not_private(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
    make: Callable[[Path, pytest.MonkeyPatch], Path],
) -> None:
    """The build runs as the same user, so this is a check, not a barrier."""
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    heads: list[str] = []
    monkeypatch.setattr(publish, "fetch_text", lambda _u: _df_live(100 * GIB).decode())
    monkeypatch.setattr(publish, "url_exists", lambda url: heads.append(url) or False)
    state = tmp_path / "lamadist-publish" / "state.json"
    publish.snapshot(cfg, state)
    _touch(cfg.sstate_dir / "ab/sstate:n.tar.zst", b"n")
    directory = make(state.parent, monkeypatch)
    assert publish.publish(cfg, directory / "state.json") == "skipped"
    out = capsys.readouterr().out
    assert "::warning::" in out
    assert "snapshot directory" in out
    assert heads == []
    assert fake_rclone.calls == []


@pytest.mark.parametrize(
    "make", [_open_to_others, _owned_by_another_user], ids=lambda f: f.__name__
)
def test_publish_checks_the_snapshot_directory_before_it_probes_the_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
    make: Callable[[Path, pytest.MonkeyPatch], Path],
) -> None:
    """A directory owned by another user or open to others, with a stat of
    the state file that fails: the directory's own lstat names it first."""
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    state = tmp_path / "lamadist-publish" / "state.json"
    publish.snapshot(cfg, state)
    directory = make(state.parent, monkeypatch)
    _pathlib_as_on_3_10(monkeypatch)
    _stat_fails(monkeypatch, directory / "state.json", errno.EACCES)
    assert publish.publish(cfg, directory / "state.json") == "skipped"
    out = capsys.readouterr().out
    assert "::warning::mirror publish skipped: the snapshot directory is" in out
    assert fake_rclone.calls == []


@pytest.mark.parametrize("job", ["build x86", "../up", "a/b", "x" * 101, ""])
def test_a_job_id_that_cannot_name_a_remote_path_exits_2(
    job: str, tmp_path: Path, clean_env: pytest.MonkeyPatch
) -> None:
    _publish_inputs(clean_env, tmp_path, "m1.example.invalid:1:2")
    clean_env.setenv("GITHUB_JOB", job)
    assert publish.main(["publish", "--state", str(tmp_path / "s.json")]) == 2


@pytest.mark.parametrize("action", ["snapshot", "publish"])
@pytest.mark.parametrize("name", ["GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"])
@pytest.mark.parametrize(
    "value", ["", "1a", "../up", "1/2", "-1", " 7", "\u0661", "1" * 21]
)
def test_a_run_id_or_attempt_that_is_not_digits_exits_2(
    action: str, name: str, value: str, tmp_path: Path, clean_env: pytest.MonkeyPatch
) -> None:
    """Both name this job's remote files, as GITHUB_JOB does."""
    _publish_inputs(clean_env, tmp_path, "m1.example.invalid:1:2")
    clean_env.setenv(name, value)
    assert publish.main([action, "--state", str(tmp_path / "s.json")]) == 2


def test_a_run_id_and_attempt_of_digits_pass() -> None:
    env = {k: "x" for k in ("SSTATE_DIR", "DL_DIR", "BUILDSTATS_BASE")}
    cfg = publish.Config.from_env(
        {**env, "GITHUB_RUN_ID": "12345678901", "GITHUB_RUN_ATTEMPT": "2"}
    )
    assert (cfg.run_id, cfg.attempt) == ("12345678901", "2")


def test_the_job_id_comes_from_github_job() -> None:
    env = {k: "x" for k in ("SSTATE_DIR", "DL_DIR", "BUILDSTATS_BASE")}
    cfg = publish.Config.from_env({**env, "GITHUB_JOB": "build-qemuarm64"})
    assert cfg.job == "build-qemuarm64"


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("export BUILDNAME='2026-09-27T070000Z-0.1.0'\n", "2026-09-27T070000Z-0.1.0"),
        (
            (
                "export BUILDNAME='2026-09-27T070000Z-0.1.0+Branch.feat/x.Sha.ab'\n"
                "export DISTRO_VERSION='0.1.0'\n"
            ),
            "2026-09-27T070000Z-0.1.0+Branch.feat/x.Sha.ab",
        ),
        ("export BUILDNAME=''\n", ""),
        ("export BUILDNAME='../outside'\n", ""),
        ("export BUILDNAME='/abs'\n", ""),
        ("export BUILDNAME='a/../b'\n", ""),
        ("BUILDNAME=unquoted\n", ""),
    ],
)
def test_the_build_name_is_read_from_the_info_task_file(
    tmp_path: Path, text: str, name: str
) -> None:
    path = tmp_path / "gitversion.env"
    path.write_text(text)
    assert publish.read_buildname(path) == name


def test_a_missing_info_task_file_means_no_build_name(tmp_path: Path) -> None:
    assert publish.read_buildname(tmp_path / "absent.env") == ""


def test_ci_declares_no_publish_port_secret() -> None:
    """Each mirror list entry carries its own port; no input does."""
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "LAMADIST_PUBLISH_MIRRORS" in text
    assert not re.search(r"LAMADIST_PUBLISH_\w*PORT", text)


# --- rclone is found by one constant, never through PATH -----------------


def _recording_run(
    monkeypatch: pytest.MonkeyPatch,
) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="obscured\n")

    monkeypatch.setattr(publish.subprocess, "run", fake)
    return calls


def _addr() -> publish.MirrorAddr:
    return publish.MirrorAddr("cache.example.invalid", 18080, 18081)


def test_rclone_is_one_absolute_module_constant() -> None:
    assert Path(publish.RCLONE).is_absolute()
    assert publish.RCLONE == "/usr/local/bin/rclone"


def test_the_constant_is_what_every_rclone_call_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _recording_run(monkeypatch)
    rc = publish.Rclone(
        _config(tmp_path, ["m1.example.invalid:1:2"]), _addr(), time.monotonic() + 60
    )
    rc.run("lsd", "m:")
    rc.cleanup("m:.inflight-x")
    assert [c[0] for c in calls] == [publish.RCLONE] * 3


def test_a_function_argument_overrides_the_constant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _recording_run(monkeypatch)
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    rc = publish.Rclone(cfg, _addr(), time.monotonic() + 60, rclone="/opt/tools/rclone")
    rc.run("lsd", "m:")
    assert [c[0] for c in calls] == ["/opt/tools/rclone"] * 2


def test_a_rclone_on_path_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "ran"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake = fake_bin / "rclone"
    fake.write_text(f"#!/bin/sh\ntouch {marker}\necho x\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    missing = str(tmp_path / "no-such-dir" / "rclone")
    with pytest.raises(publish.PublishError):
        publish.Rclone(cfg, _addr(), time.monotonic() + 60, rclone=missing)
    assert not marker.exists()


def test_a_hung_rclone_obscure_ends_within_the_deadline(tmp_path: Path) -> None:
    hung = tmp_path / "hung-rclone"
    hung.write_text("#!/bin/sh\nexec /bin/sleep 30\n")
    hung.chmod(0o755)
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    began = time.monotonic()
    with pytest.raises(publish.PublishError, match="obscure"):
        publish.Rclone(cfg, _addr(), began + 1, rclone=str(hung))
    assert time.monotonic() - began < 10


def test_rclone_obscure_does_not_start_past_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _recording_run(monkeypatch)
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    with pytest.raises(publish.PublishError, match="deadline"):
        publish.Rclone(cfg, _addr(), time.monotonic() - 1)
    assert calls == []


def test_publish_parses_under_the_builder_images_python_3_10() -> None:
    """The image runs Python 3.10; a newer construct would fail there.

    ``ast.parse`` with ``feature_version`` is best effort: it rejects some
    newer syntax, not all (a nested-quote f-string from 3.12 passes).
    ruff's 3.10 target for this file and the image's smoke step show that
    it parses at the image's language level and starts.
    """
    source = Path(publish.__file__).read_text()
    ast.parse(source, filename=publish.__file__, feature_version=(3, 10))


# --- symlinks are never published ------------------------------------------


def test_symlinked_files_are_not_listed(tmp_path: Path) -> None:
    sstate, dl = tmp_path / "sstate", tmp_path / "dl"
    outside = _touch(tmp_path / "outside" / "x.tar.zst")
    _touch(sstate / "ab/sstate:real.tar.zst")
    (sstate / "ab/sstate:link.tar.zst").symlink_to(outside)
    (sstate / "ab/linkdir").symlink_to(tmp_path / "outside", target_is_directory=True)
    _touch(dl / "real-1.tar.gz")
    _touch(dl / "real-1.tar.gz.done")
    (dl / "link-1.tar.gz").symlink_to(outside)
    _touch(dl / "link-1.tar.gz.done")
    assert publish.list_objects(sstate, dl) == [
        "downloads/real-1.tar.gz",
        "sstate/ab/sstate:real.tar.zst",
    ]


def test_symlinked_buildstats_files_are_not_listed(tmp_path: Path) -> None:
    bs = tmp_path / "bs"
    outside = _touch(tmp_path / "outside" / "x")
    _touch(bs / "run1/zlib/do_compile")
    (bs / "run1/zlib/link").symlink_to(outside)
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"], buildname="run1")
    assert publish._buildstats_files(cfg, []) == ["run1/zlib/do_compile"]


def test_only_this_builds_own_buildstats_directory_is_uploaded(
    tmp_path: Path,
) -> None:
    """Another job on a shared BUILDSTATS_BASE writes its own new run too."""
    bs = tmp_path / "bs"
    _touch(bs / "ours/zlib/do_compile")
    _touch(bs / "other-job/zlib/do_compile")
    _touch(bs / "nested/name/zlib/do_compile")
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"], buildname="ours")
    assert publish._buildstats_files(cfg, []) == ["ours/zlib/do_compile"]
    nested = _config(tmp_path, ["m1.example.invalid:1:2"], buildname="nested/name")
    assert publish._buildstats_files(nested, []) == ["nested/name/zlib/do_compile"]


def test_without_a_build_name_no_buildstats_are_uploaded(tmp_path: Path) -> None:
    _touch(tmp_path / "bs" / "run1/zlib/do_compile")
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"], buildname="")
    assert publish._buildstats_files(cfg, []) == []


def test_a_build_directory_already_in_the_snapshot_is_not_uploaded(
    tmp_path: Path,
) -> None:
    _touch(tmp_path / "bs" / "run1/zlib/do_compile")
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"], buildname="run1")
    assert publish._buildstats_files(cfg, ["run1"]) == []


def test_a_symlinked_build_directory_is_not_uploaded(tmp_path: Path) -> None:
    _touch(tmp_path / "elsewhere" / "zlib/do_compile")
    (tmp_path / "bs").mkdir()
    (tmp_path / "bs" / "run1").symlink_to(
        tmp_path / "elsewhere", target_is_directory=True
    )
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"], buildname="run1")
    assert publish._buildstats_files(cfg, []) == []


# --- hostile or broken mirrors -------------------------------------------


class _Body:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.status = 200

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self, n: int = -1) -> bytes:
        return self.data if n < 0 else self.data[:n]


def _serve(monkeypatch: pytest.MonkeyPatch, result: object) -> None:
    def fake(*_args: object, **_kw: object) -> object:
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(publish, "_urlopen", fake)


def test_a_status_body_is_read_up_to_a_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, _Body(b"{}"))
    assert publish.fetch_text("http://h.example.invalid/x") == "{}"
    _serve(monkeypatch, _Body(b"x" * (publish.MAX_STATUS_BYTES + 1)))
    assert publish.fetch_text("http://h.example.invalid/x") is None


class _ClosingHTTPError(urllib.error.HTTPError):
    """An HTTP error answer that records whether its response was closed."""

    was_closed = False

    def close(self) -> None:
        self.was_closed = True


def test_an_http_error_answer_to_a_status_read_is_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    err = _ClosingHTTPError(
        "http://h.example.invalid/x",
        503,
        "busy",
        email.message.Message(),
        io.BytesIO(b""),
    )
    _serve(monkeypatch, err)
    assert publish.fetch_text("http://h.example.invalid/x") is None
    assert err.was_closed


class _NoFileHTTPError(urllib.error.HTTPError):
    """An HTTP error answer with fp None, whose close() raises."""

    def __init__(self) -> None:
        super().__init__("u", 404, "no", email.message.Message(), None)
        self.__dict__["fp"] = None

    def close(self) -> None:
        raise KeyError("file")


def test_an_http_error_answer_with_no_fp_is_not_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(monkeypatch, _NoFileHTTPError())
    assert publish.fetch_text("http://h.example.invalid/x") is None
    assert publish.url_exists("http://h.example.invalid/x") is False


@pytest.mark.parametrize(
    "failure",
    [
        urllib.error.URLError("refused"),
        ConnectionResetError(),
        http.client.IncompleteRead(b"x"),
        http.client.BadStatusLine("junk"),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"),
        ValueError("bad"),
    ],
)
def test_network_and_decode_errors_mean_no_answer_not_a_crash(
    failure: BaseException, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, failure)
    assert publish.fetch_text("http://h.example.invalid/x") is None
    # No answer to a HEAD is unknown, not absent.
    assert publish.url_exists("http://h.example.invalid/x") is None


def test_an_undecodable_status_body_means_no_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(monkeypatch, _Body(b"\xff\xfe"))
    assert publish.fetch_text("http://h.example.invalid/x") is None


@pytest.mark.parametrize("status", [203, 206])
def test_a_status_body_with_an_answer_other_than_200_means_no_answer(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    body = _Body(b"{}")
    body.status = status
    _serve(monkeypatch, body)
    assert publish.fetch_text("http://h.example.invalid/x") is None


def test_rclone_gets_only_a_minimal_environment() -> None:
    addr = publish.MirrorAddr("cache.example.invalid", 18080, 18081)
    environ = {
        "PATH": "/usr/bin",
        "TMPDIR": "/var/tmp",
        "HOME": "/home/tester",
        "XDG_CONFIG_HOME": "/home/tester/.config",
        "RCLONE_CONFIG": "/home/tester/planted.conf",
        "RCLONE_CONFIG_PASS": "p",
        "GITHUB_TOKEN": "t0ken",
        "AWS_SECRET_ACCESS_KEY": "aws",
        "LAMADIST_PUBLISH_PASSWORD": "plain",
    }
    env = publish.rclone_env(addr, "tester", "obscured", environ)
    assert env["PATH"] == "/usr/bin"
    assert env["TMPDIR"] == "/var/tmp"
    assert env["RCLONE_CONFIG"] == "/dev/null"
    assert env["RCLONE_CONFIG_M_URL"] == "http://cache.example.invalid:18081"
    assert env["RCLONE_CONFIG_M_USER"] == "tester"
    assert env["RCLONE_CONFIG_M_PASS"] == "obscured"
    assert set(env) == {"PATH", "TMPDIR", "RCLONE_CONFIG"} | {
        k for k in env if k.startswith("RCLONE_CONFIG_M_")
    }
    assert "plain" not in env.values()
    assert "t0ken" not in env.values()


def test_a_planted_config_in_the_home_directory_has_no_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rclone = _rclone_binary()
    home = tmp_path / "home"
    (home / ".config" / "rclone").mkdir(parents=True)
    (home / ".config" / "rclone" / "rclone.conf").write_text(
        "[planted]\ntype = local\n"
    )
    (tmp_path / "planted.conf").write_text("[planted2]\ntype = local\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("RCLONE_CONFIG", str(tmp_path / "planted.conf"))
    addr = publish.MirrorAddr("cache.example.invalid", 18080, 18081)
    env = publish.rclone_env(addr, "tester", "obscured", dict(os.environ))
    assert "HOME" not in env
    out = subprocess.run(
        [rclone, "listremotes"], env=env, capture_output=True, text=True, check=True
    ).stdout.split()
    assert "m:" in out
    assert "planted:" not in out
    assert "planted2:" not in out


def _rclone_binary() -> str:
    """The image's rclone, else one on PATH; a CI run fails rather than skips."""
    rclone = (
        publish.RCLONE if Path(publish.RCLONE).is_file() else shutil.which("rclone")
    )
    if rclone is None:
        if os.environ.get("CI"):
            pytest.fail("rclone not on PATH; a CI run must not skip the e2e tests")
        pytest.skip("rclone not on PATH (mise install rclone)")
    return rclone


def _env_recording_rclone(tmp_path: Path) -> tuple[Path, Path]:
    """A fake rclone that writes its environment to ``<verb>.env`` and exits 0."""
    out = tmp_path / "recorded"
    out.mkdir()
    fake = tmp_path / "fake-rclone"
    fake.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        '  case "$a" in obscure|copy|move|purge) verb=$a ;; esac\n'
        "done\n"
        f'/usr/bin/env > "{out}/$verb.env"\n'
        '[ "$verb" = obscure ] && echo obscured\n'
        "exit 0\n"
    )
    fake.chmod(0o755)
    return fake, out


def _recorded(out: Path, verb: str) -> dict[str, str]:
    noise = {"PWD", "OLDPWD", "SHLVL", "_"}  # added by the shell itself
    pairs = (
        line.partition("=") for line in (out / f"{verb}.env").read_text().splitlines()
    )
    return {k: v for k, _, v in pairs if k not in noise}


def test_every_rclone_call_runs_in_the_minimal_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, out = _env_recording_rclone(tmp_path)
    hostile = {
        "HOME": "/home/tester",
        "XDG_CONFIG_HOME": "/home/tester/.config",
        "GITHUB_TOKEN": "t0ken",
        "AWS_SECRET_ACCESS_KEY": "aws",
        "LAMADIST_PUBLISH_PASSWORD": "plain",
        "RCLONE_CONFIG": "/home/tester/planted.conf",
        "RCLONE_CONFIG_PASS": "p",
        "RCLONE_CONFIG_M_PASS": "planted",
        "RCLONE_CONFIG_M_EXTRA": "planted",
        "RCLONE_CONFIG_OTHER_TYPE": "local",
        "PATH": "/usr/bin:/bin",
        "TMPDIR": str(tmp_path),
    }
    for k, v in hostile.items():
        monkeypatch.setenv(k, v)
    cfg = _config(tmp_path, ["m1.example.invalid:18080:18081"])
    rc = publish.Rclone(cfg, cfg.mirrors[0], time.monotonic() + 30, str(fake))
    rc.run("copy", "src", "m:dst")
    rc.cleanup("m:dst")

    base = {"PATH", "TMPDIR", "RCLONE_CONFIG"}
    remote = {f"RCLONE_CONFIG_M_{k}" for k in ("TYPE", "URL", "VENDOR", "USER", "PASS")}
    seen = {
        "obscure": _recorded(out, "obscure"),
        "copy": _recorded(out, "copy"),
        "purge": _recorded(out, "purge"),
    }
    assert set(seen["obscure"]) == base
    assert set(seen["copy"]) == base | remote
    assert set(seen["purge"]) == base | remote
    for verb, env in seen.items():
        assert env["RCLONE_CONFIG"] == "/dev/null", verb
        assert env["PATH"] == "/usr/bin:/bin", verb
        for value in ("t0ken", "aws", "plain", "planted", "/home/tester"):
            assert value not in env.values(), (verb, value)
    assert seen["copy"]["RCLONE_CONFIG_M_PASS"] == "obscured"


class _FakeRclone:
    """Records calls; fails, or raises, on the first ``copy`` when told to."""

    calls: ClassVar[list[tuple[str, tuple[str, ...]]]] = []
    copied: ClassVar[list[list[str]]] = []
    # The text of each file copied whole (copyto), by its remote name.
    extras: ClassVar[dict[str, str]] = {}
    fail_copy = False
    purge_ok = True
    on_copy: ClassVar[list[Callable[[], None]]] = []

    def __init__(
        self, cfg: object, addr: object, deadline: float, rclone: str = ""
    ) -> None:
        pass

    def run(self, *args: str) -> None:
        self.calls.append(("run", args))
        if args[0] == "copyto":
            self.extras[args[2]] = Path(args[1]).read_text()
        if args[0] != "copy":
            return
        listed = Path(args[args.index("--files-from-raw") + 1]).read_text()
        self.copied.append(listed.splitlines())
        for hook in _FakeRclone.on_copy:
            hook()
        if self.fail_copy:
            raise publish.PublishError("rclone copy exited 1")

    def cleanup(self, remote: str) -> bool:
        self.calls.append(("cleanup", (remote,)))
        return self.purge_ok


@pytest.fixture
def fake_rclone(monkeypatch: pytest.MonkeyPatch) -> type[_FakeRclone]:
    _FakeRclone.calls = []
    _FakeRclone.copied = []
    _FakeRclone.extras = {}
    _FakeRclone.fail_copy = False
    _FakeRclone.purge_ok = True
    _FakeRclone.on_copy = []
    monkeypatch.setattr(publish, "Rclone", _FakeRclone)
    return _FakeRclone


STAGING = re.compile(r"m:\.inflight-9-1-(?P<job>[\w-]+)-[0-9a-f]{8}")


def _staging_of(calls: list[tuple[str, tuple[str, ...]]]) -> str:
    """The staging root a run of ``_publish_to`` copied into."""
    dest = next(args[-1] for kind, args in calls if kind == "run" and args[0] == "copy")
    return dest.rsplit("/", 1)[0]


def test_a_failed_publish_purges_its_staging_tree(
    tmp_path: Path, fake_rclone: type[_FakeRclone]
) -> None:
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    fake_rclone.fail_copy = True
    mirror = publish.Mirror(cfg.mirrors[0])
    upload = {"sstate": ["ab/x.tar.zst"], "downloads": [], "buildstats": []}
    with pytest.raises(publish.PublishError):
        publish._publish_to(cfg, 1, mirror, upload, {}, tmp_path, 1e18)
    kind, args = fake_rclone.calls[-1]
    assert kind == "cleanup"
    assert args == (_staging_of(fake_rclone.calls),)
    assert STAGING.fullmatch(args[0])


@pytest.mark.parametrize("raised", [KeyboardInterrupt, SystemExit])
def test_an_interrupted_publish_purges_its_staging_tree(
    tmp_path: Path, fake_rclone: type[_FakeRclone], raised: type[BaseException]
) -> None:
    def interrupt() -> None:
        raise raised

    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    fake_rclone.on_copy = [interrupt]
    mirror = publish.Mirror(cfg.mirrors[0])
    upload = {"sstate": ["ab/x.tar.zst"], "downloads": [], "buildstats": []}
    with pytest.raises(raised):
        publish._publish_to(cfg, 1, mirror, upload, {}, tmp_path, 1e18)
    assert fake_rclone.calls[-1] == ("cleanup", (_staging_of(fake_rclone.calls),))


def test_a_sigterm_during_publish_purges_the_staging_tree_and_exits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_rclone: type[_FakeRclone],
) -> None:
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    _publish_inputs(monkeypatch, tmp_path, "m1.example.invalid:1:2")
    monkeypatch.setenv("SSTATE_DIR", str(cfg.sstate_dir))
    monkeypatch.setenv("DL_DIR", str(cfg.dl_dir))
    monkeypatch.setenv("BUILDSTATS_BASE", str(cfg.buildstats_base))
    monkeypatch.setattr(publish, "fetch_text", lambda _u: _df_live(100 * GIB).decode())
    monkeypatch.setattr(publish, "url_exists", lambda _url: False)
    state = tmp_path / "state.json"
    publish.snapshot(cfg, state)
    _touch(cfg.sstate_dir / "ab/sstate:n.tar.zst", b"n")
    fake_rclone.on_copy = [lambda: os.kill(os.getpid(), signal.SIGTERM)]
    before = signal.getsignal(signal.SIGTERM)
    try:
        with pytest.raises(SystemExit) as err:
            publish.main(["publish", "--state", str(state)])
    finally:
        signal.signal(signal.SIGTERM, before)
    assert err.value.code == 128 + signal.SIGTERM
    assert fake_rclone.calls[-1] == ("cleanup", (_staging_of(fake_rclone.calls),))


def test_two_jobs_of_one_run_stage_apart_and_name_their_files_apart(
    tmp_path: Path, fake_rclone: type[_FakeRclone]
) -> None:
    """Both build jobs of a run share its id and attempt; one's purge spares the other."""
    upload = {"sstate": ["ab/x.tar.zst"], "downloads": [], "buildstats": ["b/f"]}
    seen: dict[str, tuple[str, str]] = {}
    for job in ("build-x86-64", "build-qemuarm64"):
        cfg = _config(tmp_path, ["m1.example.invalid:1:2"], job=job, buildname="b")
        fake_rclone.calls = []
        fake_rclone.fail_copy = job == "build-x86-64"
        mirror = publish.Mirror(cfg.mirrors[0])
        try:
            publish._publish_to(cfg, 1, mirror, upload, {}, tmp_path, 1e18)
        except publish.PublishError:
            pass
        copies = [a for k, a in fake_rclone.calls if k == "run" and a[0] == "copy"]
        seen[job] = (_staging_of(fake_rclone.calls), copies[-1][-1])
    (purged, _), (other, other_stats) = seen["build-x86-64"], seen["build-qemuarm64"]
    match = STAGING.fullmatch(purged)
    assert match
    assert match["job"] == "build-x86-64"
    assert other != purged
    assert not other.startswith(purged + "/")
    assert other_stats == f"{other}/buildstats/9-1-build-qemuarm64"
    names = {publish.run_name(NOW, "9", "1", job) for job in seen}
    assert len(names) == 2


def test_each_publish_stages_under_a_fresh_name(
    tmp_path: Path, fake_rclone: type[_FakeRclone]
) -> None:
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    upload = {"sstate": ["ab/x.tar.zst"], "downloads": [], "buildstats": []}
    roots = set()
    for _ in range(2):
        fake_rclone.calls = []
        publish._publish_to(
            cfg, 1, publish.Mirror(cfg.mirrors[0]), upload, {}, tmp_path, 1e18
        )
        roots.add(_staging_of(fake_rclone.calls))
    assert len(roots) == 2


def _config(tmp_path: Path, mirrors: list[str], **extra: Any) -> publish.Config:
    for d in ("sstate", "dl", "bs"):
        (tmp_path / d).mkdir(exist_ok=True)
    return publish.Config(
        sstate_dir=tmp_path / "sstate",
        dl_dir=tmp_path / "dl",
        buildstats_base=tmp_path / "bs",
        run_id="9",
        attempt="1",
        mirrors=publish.parse_mirrors(" ".join(mirrors)),
        user="tester",
        password="p",
        deadline_s=60,
        summary=tmp_path / "summary.md",
        **extra,
    )


def test_a_mirror_that_breaks_is_reported_by_position_and_never_by_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Broken:
        def __init__(self, *_a: object, **_kw: object) -> None:
            raise publish.PublishError("rclone obscure failed")

    monkeypatch.setattr(publish, "Rclone", Broken)
    monkeypatch.setattr(
        publish, "fetch_text", lambda _url: _df_live(100 * GIB).decode()
    )
    monkeypatch.setattr(publish, "url_exists", lambda _url: False)
    cfg = _config(tmp_path, ["m1.example.invalid:1:2", "m2.example.invalid:3:4"])
    state = tmp_path / "state.json"
    publish.snapshot(cfg, state)
    _touch(cfg.sstate_dir / "ab/sstate:n.tar.zst", b"n")
    assert publish.publish(cfg, state) == "failed"
    out = capsys.readouterr().out + (tmp_path / "summary.md").read_text()
    assert "mirror 1: failed" in out
    assert "mirror 2: failed" in out
    assert "example.invalid" not in out


def test_a_temporary_directory_that_cannot_be_made_fails_the_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def no_room(*_a: object, **_kw: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(publish, "fetch_text", lambda _u: _df_live(100 * GIB).decode())
    monkeypatch.setattr(publish, "url_exists", lambda _url: False)
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    state = tmp_path / "state.json"
    publish.snapshot(cfg, state)
    _touch(cfg.sstate_dir / "ab/sstate:n.tar.zst", b"n")
    monkeypatch.setattr(publish.tempfile, "TemporaryDirectory", no_room)
    assert publish.publish(cfg, state) == "failed"
    out = capsys.readouterr().out
    assert "no temporary directory (OSError), so nothing was published" in out, out


def test_a_hostile_status_file_cannot_abort_the_other_mirrors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
) -> None:
    live = _df_live(100 * GIB).decode()
    hostile = '{"free_bytes": Infinity, "time": "' + live.split('"')[-2] + '"}'
    texts = {"m1.example.invalid": hostile, "m2.example.invalid": live}
    monkeypatch.setattr(
        publish, "fetch_text", lambda url: texts[url.split("//")[1].split(":")[0]]
    )
    monkeypatch.setattr(publish, "url_exists", lambda _url: False)
    cfg = _config(tmp_path, ["m1.example.invalid:1:2", "m2.example.invalid:3:4"])
    state = tmp_path / "state.json"
    publish.snapshot(cfg, state)
    _touch(cfg.sstate_dir / "ab/sstate:n.tar.zst", b"n")
    assert publish.publish(cfg, state) == "degraded"
    out = capsys.readouterr().out
    assert "mirror 1: skipped" in out
    assert "mirror 2: 1 objects" in out
    assert "example.invalid" not in out


def test_an_archive_a_mirror_missed_is_not_uploaded_when_a_later_build_uses_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
) -> None:
    """An earlier run reached mirror 1 only; this run finds the archive in its snapshot.

    Only objects new since the snapshot are offered, so the archive stays
    missing on mirror 2.  It is still HEADed, for the usage list.
    """
    cfg = _config(tmp_path, ["m1.example.invalid:1:2", "m2.example.invalid:3:4"])
    archive = _touch(cfg.sstate_dir / "ab/sstate:x.tar.zst", b"x")
    _touch(cfg.sstate_dir / "ab/sstate:x.tar.zst.siginfo", b"s")
    heads: list[str] = []

    def head(url: str) -> bool:
        heads.append(url)
        return "m1.example.invalid" in url

    monkeypatch.setattr(publish, "fetch_text", lambda _u: _df_live(100 * GIB).decode())
    monkeypatch.setattr(publish, "url_exists", head)
    state = tmp_path / "state.json"
    publish.snapshot(cfg, state)
    time.sleep(0.01)
    os.utime(archive)  # the build restores the archive from the local cache
    assert publish.publish(cfg, state) == "ok"
    out = capsys.readouterr().out
    assert "mirror 1: 0 objects" in out
    assert "mirror 2: 0 objects" in out
    assert fake_rclone.copied == []
    assert any(u.endswith("/sstate/ab/sstate%3Ax.tar.zst") for u in heads), heads


def test_the_status_file_is_read_again_and_timed_at_each_upload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
) -> None:
    """A status file refreshed after the start is fresh, not future-dated."""
    clock = [dt.datetime.now(dt.timezone.utc)]

    def status(_url: str) -> str:
        clock[0] += dt.timedelta(minutes=3)
        return _df(100 * GIB, 0, clock[0])

    monkeypatch.setattr(publish, "fetch_text", status)
    monkeypatch.setattr(publish, "_now", lambda: clock[0], raising=False)
    monkeypatch.setattr(publish, "url_exists", lambda _url: False)
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    state = tmp_path / "state.json"
    publish.snapshot(cfg, state)
    _touch(cfg.sstate_dir / "ab/sstate:n.tar.zst", b"n")
    assert publish.publish(cfg, state) == "ok", capsys.readouterr().out


def test_a_status_file_that_fills_up_after_the_survey_skips_the_mirror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
) -> None:
    reads = iter([100 * GIB, 0])
    monkeypatch.setattr(
        publish, "fetch_text", lambda _u: _df_live(next(reads)).decode()
    )
    monkeypatch.setattr(publish, "url_exists", lambda _url: False)
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    state = tmp_path / "state.json"
    publish.snapshot(cfg, state)
    _touch(cfg.sstate_dir / "ab/sstate:n.tar.zst", b"n")
    assert publish.publish(cfg, state) == "failed"
    assert "mirror 1: skipped, no room" in capsys.readouterr().out
    assert fake_rclone.calls == []


def test_every_move_skips_existing_names_and_moves_staging_into_place(
    tmp_path: Path, fake_rclone: type[_FakeRclone]
) -> None:
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    upload = {
        "sstate": ["ab/x.tar.zst", "ab/x.tar.zst.siginfo"],
        "downloads": [],
        "buildstats": [],
    }
    mirror = publish.Mirror(cfg.mirrors[0])
    publish._publish_to(cfg, 1, mirror, upload, {}, tmp_path, 1e18)
    staging = _staging_of(fake_rclone.calls)
    moves = [a for k, a in fake_rclone.calls if k == "run" and a[0] == "move"]
    assert len(moves) == 2
    for args in moves:
        assert "--ignore-existing" in args
        listed = args.index("--files-from-raw") + 1
        assert Path(args[listed]).name.startswith("1-move")
        assert args[-2:] == (staging, "m:")


def test_a_new_download_is_hashed_once_for_two_mirrors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_rclone: type[_FakeRclone],
) -> None:
    cfg = _config(tmp_path, ["m1.example.invalid:1:2", "m2.example.invalid:3:4"])
    monkeypatch.setattr(publish, "fetch_text", lambda _u: _df_live(100 * GIB).decode())
    monkeypatch.setattr(publish, "url_exists", lambda _url: False)
    state = tmp_path / "state.json"
    publish.snapshot(cfg, state)
    _touch(cfg.dl_dir / "a.tar.gz", b"abc")
    _touch(cfg.dl_dir / "a.tar.gz.done", b"")
    hashed: list[bytes] = []
    real = hashlib.sha256

    def counting(*data: bytes) -> Any:
        hashed.append(b"".join(data))
        return real(*data)

    monkeypatch.setattr(publish.hashlib, "sha256", counting)
    assert publish.publish(cfg, state) == "ok"
    assert len(hashed) == 1
    copied = [a for k, a in fake_rclone.calls if k == "run" and a[0] == "copy"]
    assert [a[-1].rsplit("/", 1)[-1] for a in copied] == ["downloads", "downloads"]


@pytest.mark.parametrize(
    ("signum", "handler", "raised"),
    [
        (signal.SIGTERM, publish._terminate, SystemExit),
        (signal.SIGINT, signal.default_int_handler, KeyboardInterrupt),
    ],
    ids=["sigterm", "interrupt"],
)
def test_an_interrupt_during_the_survey_does_not_wait_for_the_queued_heads(
    monkeypatch: pytest.MonkeyPatch,
    signum: signal.Signals,
    handler: Callable[[int, Any], Any],
    raised: type[BaseException],
) -> None:
    """A signal arrives while the main thread waits on a stalled HEAD.

    The survey returns without waiting for that HEAD, and the queued HEADs
    never start.
    """
    workers, names = 2, [f"sstate/ab/{i}.tar.zst" for i in range(40)]
    monkeypatch.setattr(publish, "HEAD_WORKERS", workers)
    monkeypatch.setattr(publish, "fetch_text", lambda _u: _df_live(100 * GIB).decode())
    calls: list[str] = []
    lock = threading.Lock()
    main = threading.main_thread().ident
    assert main is not None

    def head(url: str) -> bool:
        with lock:
            calls.append(url)
            first = len(calls) == 1
        time.sleep(3.0 if first else 0.5)
        return False

    monkeypatch.setattr(publish, "url_exists", head)
    previous = signal.signal(signum, handler)
    timer = threading.Timer(0.3, signal.pthread_kill, (main, signum))
    begun = time.monotonic()
    timer.start()
    try:
        with pytest.raises(raised):
            publish._survey(_addr(), names, time.monotonic() + 60)
        elapsed = time.monotonic() - begun
    finally:
        timer.cancel()
        signal.signal(signum, previous)
    time.sleep(0.6)  # a queued HEAD would have started by now
    assert len(calls) <= 2 * workers, len(calls)
    assert elapsed < 1.5, elapsed


def test_the_deadline_counts_the_survey(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
) -> None:
    heads: list[str] = []
    monkeypatch.setattr(publish, "fetch_text", lambda _u: _df_live(100 * GIB).decode())
    monkeypatch.setattr(publish, "url_exists", lambda url: heads.append(url) or False)
    cfg = dataclasses.replace(
        _config(tmp_path, ["m1.example.invalid:1:2"]), deadline_s=0
    )
    state = tmp_path / "state.json"
    publish.snapshot(cfg, state)
    _touch(cfg.sstate_dir / "ab/sstate:n.tar.zst", b"n")
    assert publish.publish(cfg, state) == "failed"
    assert heads == []
    assert fake_rclone.calls == []
    assert "deadline" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("reached", "total", "text"),
    [(1, 2, "1 of 2"), (2, 3, "2 of 3"), (1, 3, "1 of 3")],
)
def test_the_partial_result_warning_states_the_real_count(
    reached: int, total: int, text: str
) -> None:
    line = publish.partial_warning(reached, total)
    assert line.startswith("::warning::")
    assert text in line
    assert "only one" not in line


# --- mirror input, time shares, and exits ----------------------------------

# Three forms of nesting, each under the status cap.  CPython 3.12 and 3.13
# raise RecursionError on them; 3.14 parses them.
DEEP_JSON = {
    "lists": "[" * 30000 + "]" * 30000,
    "objects": '{"a":' * 10000 + "1" + "}" * 10000,
    "mixed": '[{"a":' * 8000 + "1" + "}]" * 8000,
}


def _recursion_on(monkeypatch: pytest.MonkeyPatch, text: str | bytes) -> None:
    """Make ``json.loads`` raise RecursionError on ``text``, as older Pythons do."""
    real = json.loads

    def loads(s: str | bytes, *args: Any, **kw: Any) -> Any:
        if s == text:
            raise RecursionError("maximum recursion depth exceeded")
        return real(s, *args, **kw)

    monkeypatch.setattr(publish.json, "loads", loads)


@pytest.mark.parametrize("form", sorted(DEEP_JSON))
def test_a_deeply_nested_status_file_means_no_room(
    form: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = DEEP_JSON[form]
    assert len(text) <= publish.MAX_STATUS_BYTES
    assert not publish.has_room(text, 0, NOW)
    _recursion_on(monkeypatch, text)
    assert not publish.has_room(text, 0, NOW)


@pytest.mark.parametrize("form", sorted(DEEP_JSON))
def test_a_deeply_nested_snapshot_is_unreadable(
    form: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state.json"
    state.write_text(DEEP_JSON[form], encoding="utf-8")
    assert publish.read_state(state) is None
    _recursion_on(monkeypatch, DEEP_JSON[form].encode())
    assert publish.read_state(state) is None


def test_a_status_file_that_cannot_be_decoded_cannot_end_the_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
) -> None:
    """Mirror 1's status file raises RecursionError; mirror 2 is still served."""
    hostile = DEEP_JSON["lists"]
    live = _df_live(100 * GIB).decode()
    texts = {"m1.example.invalid": hostile, "m2.example.invalid": live}
    monkeypatch.setattr(
        publish, "fetch_text", lambda url: texts[url.split("//")[1].split(":")[0]]
    )
    monkeypatch.setattr(publish, "url_exists", lambda _url: False)
    _recursion_on(monkeypatch, hostile)
    cfg = _config(tmp_path, ["m1.example.invalid:1:2", "m2.example.invalid:3:4"])
    state = tmp_path / "state.json"
    publish.snapshot(cfg, state)
    _touch(cfg.sstate_dir / "ab/sstate:n.tar.zst", b"n")
    assert publish.publish(cfg, state) == "degraded"
    out = capsys.readouterr().out
    assert "mirror 1: skipped, no room or stale status file" in out
    assert "mirror 2: 1 objects" in out
    assert "mirror 2: 1 objects" in (tmp_path / "summary.md").read_text()


class _Stall:
    """A fake urlopen: each host answers its status file, and HEADs its own way."""

    def __init__(self, heads: dict[str, Callable[[str], object]]) -> None:
        self.heads = heads
        self.count: dict[str, int] = {}

    def __call__(self, req: object, timeout: float = 0) -> object:
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        host = url.split("//")[1].split(":")[0]
        if url.endswith("/.status/df.json"):
            return _Body(_df_live(100 * GIB))
        self.count[host] = self.count.get(host, 0) + 1
        return self.heads[host](url)


def _stalls(_url: str) -> object:
    time.sleep(0.3)
    raise TimeoutError("timed out")


def _not_found(url: str) -> object:
    raise urllib.error.HTTPError(url, 404, "Not Found", email.message.Message(), None)


def test_a_mirror_that_stalls_on_heads_leaves_the_next_its_share(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
) -> None:
    """Mirror 1 answers its status file and times out on every HEAD.

    After a few names in a row stay unknown, its survey stops and drops
    the queued HEADs, so mirror 2 is surveyed and served within the
    deadline.
    """
    monkeypatch.setattr(publish, "HEAD_WORKERS", 2)
    fake = _Stall({"m1.example.invalid": _stalls, "m2.example.invalid": _not_found})
    monkeypatch.setattr(publish, "_urlopen", fake)
    cfg = dataclasses.replace(
        _config(tmp_path, ["m1.example.invalid:1:2", "m2.example.invalid:3:4"]),
        deadline_s=4,
    )
    state = tmp_path / "state.json"
    publish.snapshot(cfg, state)
    for i in range(40):
        _touch(cfg.sstate_dir / f"ab/sstate:{i}.tar.zst", b"n")
    begun = time.monotonic()
    assert publish.publish(cfg, state) == "degraded"
    assert time.monotonic() - begun < 4
    out = capsys.readouterr().out
    assert "mirror 1: skipped, 3 HEADs in a row got no answer on the network" in out
    assert "mirror 2: 40 objects" in out
    assert fake.count["m1.example.invalid"] < 10, fake.count


def test_a_head_answers_present_absent_or_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a 200 is present and a 404 absent; no answer is unknown."""
    _serve(monkeypatch, _Body(b""))
    assert publish.url_exists("http://h.example.invalid/x") is True
    _serve(
        monkeypatch,
        urllib.error.HTTPError("u", 404, "no", email.message.Message(), None),
    )
    assert publish.url_exists("http://h.example.invalid/x") is False
    _serve(monkeypatch, TimeoutError("timed out"))
    assert publish.url_exists("http://h.example.invalid/x") is None


def test_a_name_whose_head_got_no_answer_is_uploaded_and_kept_in_the_usage_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
) -> None:
    """Two names left unknown are below the limit of three in a row, so
    each counts as unknown."""
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    used = _touch(cfg.sstate_dir / "ab/sstate:used.tar.zst", b"u")
    monkeypatch.setattr(publish, "fetch_text", lambda _u: _df_live(100 * GIB).decode())

    def head(url: str) -> bool | None:
        return None if "sstate%3A" in url else False

    monkeypatch.setattr(publish, "url_exists", head)
    state = tmp_path / "state.json"
    publish.snapshot(cfg, state)
    time.sleep(0.01)
    os.utime(used)
    _touch(cfg.sstate_dir / "ab/sstate:new.tar.zst", b"n")
    assert publish.publish(cfg, state) == "ok", capsys.readouterr().out
    assert fake_rclone.copied == [["ab/sstate:new.tar.zst"]]
    (usage,) = [t for r, t in fake_rclone.extras.items() if "/.usage/" in r]
    # Both are archives with an mtime after the snapshot, and both unknown.
    assert usage == "sstate/ab/sstate:new.tar.zst\nsstate/ab/sstate:used.tar.zst\n"


def test_a_mirror_that_stalls_on_upload_leaves_the_next_its_share(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Each upload gets the time left divided by the mirrors left."""
    deadlines: list[float] = []

    class Slow(_FakeRclone):
        def __init__(
            self, cfg: object, addr: Any, deadline: float, rclone: str = ""
        ) -> None:
            self.addr, self.deadline = addr, deadline
            deadlines.append(deadline - time.monotonic())

        def run(self, *args: str) -> None:
            if self.addr.host == "m1.example.invalid":
                time.sleep(max(0.0, self.deadline - time.monotonic()))
                raise publish.PublishError(f"rclone {args[0]} timed out")

        def cleanup(self, remote: str) -> bool:
            return True

    monkeypatch.setattr(publish, "Rclone", Slow)
    monkeypatch.setattr(publish, "fetch_text", lambda _u: _df_live(100 * GIB).decode())
    monkeypatch.setattr(publish, "url_exists", lambda _url: False)
    cfg = dataclasses.replace(
        _config(tmp_path, ["m1.example.invalid:1:2", "m2.example.invalid:3:4"]),
        deadline_s=4,
    )
    state = tmp_path / "state.json"
    publish.snapshot(cfg, state)
    _touch(cfg.sstate_dir / "ab/sstate:n.tar.zst", b"n")
    assert publish.publish(cfg, state) == "degraded"
    out = capsys.readouterr().out
    assert "mirror 1: failed, rclone copy timed out" in out
    assert "mirror 2: 1 objects" in out
    assert len(deadlines) == 2
    assert deadlines[0] < 2.5, deadlines


def test_the_set_of_placed_names_is_built_once(tmp_path: Path) -> None:
    names = [f"sstate/ab/{i}.tar.zst" for i in range(10000)]
    names += [f"sstate/ab/{i}.tar.zst.siginfo" for i in range(10000)]
    names += [f"downloads/{i}.tar.gz" for i in range(10000)]
    begun = time.monotonic()
    batches = publish.move_batches(names)
    assert time.monotonic() - begun < 3.0
    assert [len(b) for b in batches] == [10000, 10000, 10000]


def test_a_failed_final_purge_is_a_warning_not_a_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
) -> None:
    """Every move is done; the purge of the staging tree then fails."""

    def run(self: _FakeRclone, *args: str) -> None:
        self.calls.append(("run", args))
        if args[0] == "purge":
            raise publish.PublishError("rclone purge exited 1")

    monkeypatch.setattr(_FakeRclone, "run", run)
    fake_rclone.purge_ok = False
    monkeypatch.setattr(publish, "fetch_text", lambda _u: _df_live(100 * GIB).decode())
    monkeypatch.setattr(publish, "url_exists", lambda _url: False)
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    state = tmp_path / "state.json"
    publish.snapshot(cfg, state)
    _touch(cfg.sstate_dir / "ab/sstate:n.tar.zst", b"n")
    assert publish.publish(cfg, state) == "ok"
    out = capsys.readouterr().out
    assert "mirror 1: 1 objects" in out
    assert "::warning::mirror 1: the staging tree was not purged" in out


@pytest.mark.parametrize("absent", ["SSTATE_DIR", "DL_DIR", "BUILDSTATS_BASE"])
@pytest.mark.parametrize("action", ["snapshot", "publish"])
def test_a_missing_cache_variable_exits_2_with_one_line(
    absent: str,
    action: str,
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _publish_inputs(clean_env, tmp_path, "m1.example.invalid:1:2")
    clean_env.delenv(absent)
    assert publish.main([action, "--state", str(tmp_path / "s" / "state.json")]) == 2
    err = capsys.readouterr().err
    assert err == f"publish: {absent} is not set\n"


@pytest.mark.parametrize("value", ["", "abc", "-5", "1.5", "1e3", " 60", "12345678"])
def test_a_bad_deadline_exits_2_with_one_line(
    value: str,
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _publish_inputs(clean_env, tmp_path, "m1.example.invalid:1:2")
    clean_env.setenv("LAMADIST_PUBLISH_DEADLINE", value)
    assert publish.main(["publish", "--state", str(tmp_path / "state.json")]) == 2
    err = capsys.readouterr().err
    assert err == (
        "publish: LAMADIST_PUBLISH_DEADLINE is not a whole number of seconds"
        " of at most 7 digits\n"
    )


def test_an_unwritable_step_summary_is_a_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
) -> None:
    monkeypatch.setattr(publish, "fetch_text", lambda _u: _df_live(100 * GIB).decode())
    monkeypatch.setattr(publish, "url_exists", lambda _url: False)
    cfg = dataclasses.replace(
        _config(tmp_path, ["m1.example.invalid:1:2"]),
        summary=tmp_path / "no-such-dir" / "summary.md",
    )
    state = tmp_path / "state.json"
    publish.snapshot(cfg, state)
    _touch(cfg.sstate_dir / "ab/sstate:n.tar.zst", b"n")
    assert publish.publish(cfg, state) == "ok"
    out = capsys.readouterr().out
    assert "mirror 1: 1 objects" in out
    assert "::warning::could not write the step summary" in out


def test_a_download_that_vanished_before_its_hash_is_skipped_with_a_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dl = tmp_path / "dl"
    _touch(dl / "a.tar.gz", b"abc")
    names = ["downloads/a.tar.gz", "downloads/gone.tar.gz"]
    lines = publish.manifest_lines(names, tmp_path / "sstate", dl)
    assert lines == [
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad  downloads/a.tar.gz"
    ]
    assert "::warning::" in capsys.readouterr().out


def test_a_download_that_cannot_be_read_is_named_by_its_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def denied(*_args: object, **_kw: object) -> None:
        raise PermissionError(errno.EACCES, "Permission denied")

    dl = tmp_path / "dl"
    _touch(dl / "a.tar.gz", b"abc")
    monkeypatch.setattr(Path, "open", denied)
    assert publish.manifest_lines(["downloads/a.tar.gz"], tmp_path / "sstate", dl) == []
    out = capsys.readouterr().out
    assert "::warning::a download could not be hashed (PermissionError)" in out, out


def test_the_status_time_is_taken_right_after_the_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
) -> None:
    """A slow walk of the upload's sizes does not age the status file."""
    clock = [dt.datetime.now(dt.timezone.utc)]
    real_size = publish._size

    def slow_size(paths: Any) -> int:
        clock[0] += dt.timedelta(minutes=6)
        return real_size(paths)

    monkeypatch.setattr(publish, "_now", lambda: clock[0])
    monkeypatch.setattr(publish, "_size", slow_size)
    monkeypatch.setattr(publish, "fetch_text", lambda _u: _df(100 * GIB, 0, clock[0]))
    monkeypatch.setattr(publish, "url_exists", lambda _url: False)
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    state = tmp_path / "state.json"
    publish.snapshot(cfg, state)
    _touch(cfg.sstate_dir / "ab/sstate:n.tar.zst", b"n")
    assert publish.publish(cfg, state) == "ok", capsys.readouterr().out


def test_a_real_download_named_like_a_marker_is_listed(tmp_path: Path) -> None:
    """A .lock or .done name is a marker only beside the download it marks."""
    sstate, dl = tmp_path / "sstate", tmp_path / "dl"
    sstate.mkdir()
    _touch(dl / "Cargo.lock")
    _touch(dl / "Cargo.lock.done")
    _touch(dl / "zlib-1.3.2.tar.xz")
    _touch(dl / "zlib-1.3.2.tar.xz.done")
    _touch(dl / "zlib-1.3.2.tar.xz.lock")
    assert publish.list_objects(sstate, dl) == [
        "downloads/Cargo.lock",
        "downloads/zlib-1.3.2.tar.xz",
    ]


@pytest.mark.parametrize("key", ["LAMADIST_PUBLISH_USER", "LAMADIST_PUBLISH_PASSWORD"])
@pytest.mark.parametrize("bad", ["\n", "\r", "\t", "\x1b", "\x7f", "\x85"])
def test_a_control_character_in_the_credential_exits_2_without_its_value(
    key: str,
    bad: str,
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``rclone obscure -`` reads one line, so a newline would cut the password."""
    _publish_inputs(clean_env, tmp_path, "m1.example.invalid:1:2")
    clean_env.setenv(key, f"s3cret{bad}x")
    assert publish.main(["publish", "--state", str(tmp_path / "state.json")]) == 2
    captured = capsys.readouterr()
    assert captured.err == f"publish: {key} holds a control character\n"
    assert "s3cret" not in captured.out + captured.err


# --- a cache walk, a survey, or a snapshot that fails ----------------------


def _scandir_fails_for(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    """Make listing ``target`` fail, as an unreadable directory does."""
    real = os.scandir

    def scandir(path: Any = ".") -> Any:
        if Path(path) == target:
            raise PermissionError(13, "Permission denied")
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)


def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(publish, "fetch_text", lambda _u: _df_live(100 * GIB).decode())
    monkeypatch.setattr(publish, "url_exists", lambda _url: False)


@pytest.mark.parametrize("where", ["top", "subdirectory"])
def test_a_cache_directory_that_cannot_be_listed_fails_the_walk(
    where: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sstate = tmp_path / "sstate"
    _touch(sstate / "ab/sstate:a.tar.zst")
    _scandir_fails_for(monkeypatch, sstate if where == "top" else sstate / "ab")
    with pytest.raises(publish.PublishError, match="cannot list a cache directory"):
        publish.list_objects(sstate, tmp_path / "dl")


def test_a_missing_cache_directory_holds_nothing(tmp_path: Path) -> None:
    assert publish.list_objects(tmp_path / "sstate", tmp_path / "dl") == []


@pytest.mark.parametrize("where", ["top", "subdirectory"])
def test_snapshot_exits_2_when_a_cache_directory_cannot_be_listed(
    where: str,
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _publish_inputs(clean_env, tmp_path, "m1.example.invalid:1:2")
    sstate = tmp_path / "SSTATE_DIR"
    _touch(sstate / "ab/sstate:a.tar.zst")
    _scandir_fails_for(clean_env, sstate if where == "top" else sstate / "ab")
    state = tmp_path / "s" / "state.json"
    state.parent.mkdir(mode=0o700)
    assert publish.main(["snapshot", "--state", str(state)]) == 2
    assert capsys.readouterr().err == (
        "publish: cannot list a cache directory (PermissionError)\n"
    )
    assert not state.exists()


@pytest.mark.parametrize("where", ["top", "subdirectory"])
def test_publish_fails_when_a_cache_directory_cannot_be_listed(
    where: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
) -> None:
    _no_network(monkeypatch)
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    state = tmp_path / "s" / "state.json"
    state.parent.mkdir(mode=0o700)
    publish.snapshot(cfg, state)
    _touch(cfg.sstate_dir / "ab/sstate:n.tar.zst", b"n")
    _scandir_fails_for(
        monkeypatch, cfg.sstate_dir if where == "top" else cfg.sstate_dir / "ab"
    )
    assert publish.publish(cfg, state) == "failed"
    out = capsys.readouterr().out
    assert "cannot list a cache directory (PermissionError)" in out
    assert "nothing was published" in out
    assert fake_rclone.calls == []


@pytest.mark.parametrize("fails", ["the state file", "BUILDSTATS_BASE"])
def test_an_os_error_in_snapshot_exits_2_with_one_line(
    fails: str,
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _publish_inputs(clean_env, tmp_path, "m1.example.invalid:1:2")
    (tmp_path / "BUILDSTATS_BASE").mkdir()
    if fails == "the state file":

        def full(*_args: object, **_kw: object) -> tuple[int, str]:
            raise OSError(28, "No space left on device")

        clean_env.setattr(publish.tempfile, "mkstemp", full)
        expected = "OSError"
    else:
        _scandir_fails_for(clean_env, tmp_path / "BUILDSTATS_BASE")
        expected = "PermissionError"
    state = tmp_path / "s" / "state.json"
    state.parent.mkdir(mode=0o700)
    assert publish.main(["snapshot", "--state", str(state)]) == 2
    err = capsys.readouterr().err
    assert err == f"publish: cannot take the snapshot ({expected})\n"


def test_a_snapshot_whose_start_overflows_a_float_is_unreadable(
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state = tmp_path / "s" / "state.json"
    state.parent.mkdir(mode=0o700)
    state.write_text(f'{{"start": 1{"0" * 400}, "objects": [], "buildstats": []}}')
    assert publish.read_state(state) is None
    _publish_inputs(clean_env, tmp_path, "m1.example.invalid:1:2")
    assert publish.main(["publish", "--state", str(state)]) == 0
    assert "::warning::mirror publish skipped" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("code", "found"),
    [(404, False), (401, None), (403, None), (429, None), (500, None), (503, None)],
)
def test_only_a_404_answer_is_absent(
    code: int, found: bool | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 429, a 5xx, or a 4xx other than 404 says nothing about the name."""
    _serve(
        monkeypatch,
        urllib.error.HTTPError("u", code, "x", email.message.Message(), None),
    )
    assert publish.url_exists("http://h.example.invalid/x") is found


class _Flaky:
    """A fake urlopen: the status file answers, and the nth HEAD by a rule.

    A HEAD that ``fails(n)`` gets no answer; every other HEAD gets a 404.
    """

    def __init__(self, fails: Callable[[int], bool]) -> None:
        self.fails = fails
        self.heads = 0
        self.lock = threading.Lock()

    def __call__(self, req: object, timeout: float = 0) -> object:
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        if url.endswith("/.status/df.json"):
            return _Body(_df_live(100 * GIB))
        with self.lock:
            self.heads += 1
            n = self.heads
        if self.fails(n):
            raise TimeoutError("timed out")
        return _not_found(url)


@pytest.mark.parametrize("rule", ["the first five HEADs", "every third HEAD"])
def test_a_head_with_no_answer_is_retried_and_only_a_run_of_them_fails_the_mirror(
    rule: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
) -> None:
    """A HEAD with no answer is sent once more, and an answer resets the
    count, so neither rule makes three names in a row unknown."""
    fails: dict[str, Callable[[int], bool]] = {
        "the first five HEADs": lambda n: n <= 5,
        "every third HEAD": lambda n: n % 3 == 0,
    }
    monkeypatch.setattr(publish, "HEAD_WORKERS", 1)
    monkeypatch.setattr(publish, "_urlopen", _Flaky(fails[rule]))
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    state = tmp_path / "s" / "state.json"
    state.parent.mkdir(mode=0o700)
    publish.snapshot(cfg, state)
    for i in range(40):
        _touch(cfg.sstate_dir / f"ab/sstate:{i:02}.tar.zst", b"n")
    verdict = publish.publish(cfg, state)
    out = capsys.readouterr().out
    assert verdict == "ok", out
    assert "mirror 1: 40 objects" in out


def test_an_object_that_vanished_before_the_copy_is_not_counted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
) -> None:
    """rclone skips a listed file that is gone, with no error, so the report
    counts only the objects still there after the copy."""
    _no_network(monkeypatch)
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    state = tmp_path / "s" / "state.json"
    state.parent.mkdir(mode=0o700)
    publish.snapshot(cfg, state)
    _touch(cfg.sstate_dir / "ab/sstate:kept.tar.zst", b"k")
    gone = _touch(cfg.sstate_dir / "ab/sstate:gone.tar.zst", b"g")
    fake_rclone.on_copy.append(lambda: gone.unlink(missing_ok=True))
    assert publish.publish(cfg, state) == "ok"
    assert "mirror 1: 1 objects, 0 buildstats files" in capsys.readouterr().out


# --- stat errors, deep trees, interrupts, redirects ----------------------

# The errors Python 3.10's pathlib predicates ignore; every other OSError
# propagates out of them.
PATHLIB_310_IGNORED = (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP)
STAT_ERRORS = [errno.ENAMETOOLONG, errno.EACCES, errno.ESTALE, errno.EIO]


def _pathlib_as_on_3_10(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give Path the predicates of Python 3.10, the builder image's Python.

    There, ``exists``, ``is_file``, ``is_dir``, and ``is_symlink`` raise
    every OSError but four.
    """

    def predicate(follow: bool, test: Callable[[int], bool]) -> Callable[[Path], bool]:
        def method(self: Path) -> bool:
            try:
                info = os.stat(self) if follow else os.lstat(self)
            except OSError as err:
                if err.errno not in PATHLIB_310_IGNORED:
                    raise
                return False
            return test(info.st_mode)

        return method

    monkeypatch.setattr(Path, "exists", predicate(True, lambda _m: True))
    monkeypatch.setattr(Path, "is_file", predicate(True, stat.S_ISREG))
    monkeypatch.setattr(Path, "is_dir", predicate(True, stat.S_ISDIR))
    monkeypatch.setattr(Path, "is_symlink", predicate(False, stat.S_ISLNK))


def _stat_fails(
    monkeypatch: pytest.MonkeyPatch, target: Path, code: int, call: str = "stat"
) -> None:
    """Make ``os.stat`` (or ``os.lstat``) of ``target`` raise ``code``."""
    real = getattr(os, call)

    def fake(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if Path(path) == target:
            raise OSError(code, os.strerror(code))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, call, fake)


def _error_name(code: int) -> str:
    return type(OSError(code, os.strerror(code))).__name__


@pytest.mark.parametrize("code", STAT_ERRORS, ids=errno.errorcode.get)
def test_a_done_stamp_whose_stat_fails_reads_as_not_done(
    code: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sstate, dl = tmp_path / "sstate", tmp_path / "dl"
    sstate.mkdir()
    for name in ("a-1.tar.gz", "a-1.tar.gz.done", "b-1.tar.gz", "b-1.tar.gz.done"):
        _touch(dl / name)
    _pathlib_as_on_3_10(monkeypatch)
    _stat_fails(monkeypatch, dl / "a-1.tar.gz.done", code)
    assert publish.list_objects(sstate, dl) == ["downloads/b-1.tar.gz"]


@pytest.mark.parametrize("code", STAT_ERRORS, ids=errno.errorcode.get)
def test_a_marker_whose_probe_fails_is_not_listed(
    code: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A .lock whose stem cannot be probed may be the fetcher's lock."""
    sstate, dl = tmp_path / "sstate", tmp_path / "dl"
    sstate.mkdir()
    for name in ("x-1.tar.gz", "x-1.tar.gz.lock", "x-1.tar.gz.lock.done"):
        _touch(dl / name)
    _touch(dl / "y-1.tar.gz")
    _touch(dl / "y-1.tar.gz.done")
    _pathlib_as_on_3_10(monkeypatch)
    _stat_fails(monkeypatch, dl / "x-1.tar.gz", code)
    assert publish.list_objects(sstate, dl) == ["downloads/y-1.tar.gz"]


@pytest.mark.parametrize("code", STAT_ERRORS, ids=errno.errorcode.get)
def test_publish_fails_when_its_build_directory_cannot_be_probed(
    code: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
) -> None:
    _no_network(monkeypatch)
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"], buildname="run1")
    state = tmp_path / "s" / "state.json"
    state.parent.mkdir(mode=0o700)
    publish.snapshot(cfg, state)
    _touch(cfg.buildstats_base / "run1/zlib/do_compile")
    _touch(cfg.sstate_dir / "ab/sstate:n.tar.zst", b"n")
    _pathlib_as_on_3_10(monkeypatch)
    _stat_fails(monkeypatch, cfg.buildstats_base / "run1", code, "lstat")
    assert publish.publish(cfg, state) == "failed"
    out = capsys.readouterr().out
    assert f"the cache walk failed ({_error_name(code)})" in out
    assert "nothing was published" in out
    assert fake_rclone.calls == []


@pytest.mark.parametrize("code", STAT_ERRORS, ids=errno.errorcode.get)
def test_a_stat_error_after_the_upload_counts_the_file_as_gone(
    code: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
) -> None:
    """Every mirror still gets its line when a file cannot be probed."""
    _no_network(monkeypatch)
    cfg = _config(tmp_path, ["m1.example.invalid:1:2", "m2.example.invalid:3:4"])
    state = tmp_path / "s" / "state.json"
    state.parent.mkdir(mode=0o700)
    publish.snapshot(cfg, state)
    _touch(cfg.sstate_dir / "ab/sstate:kept.tar.zst", b"k")
    odd = _touch(cfg.sstate_dir / "ab/sstate:odd.tar.zst", b"o")
    _pathlib_as_on_3_10(monkeypatch)
    fake_rclone.on_copy.append(lambda: _stat_fails(monkeypatch, odd, code))
    assert publish.publish(cfg, state) == "ok"
    out = capsys.readouterr().out
    assert "mirror 1: 1 objects, 0 buildstats files" in out
    assert "mirror 2: 1 objects, 0 buildstats files" in out


@pytest.mark.parametrize("code", STAT_ERRORS, ids=errno.errorcode.get)
def test_a_snapshot_whose_stat_fails_is_skipped_with_a_warning(
    code: int,
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _publish_inputs(clean_env, tmp_path, "m1.example.invalid:1:2")
    state = tmp_path / "s" / "state.json"
    state.parent.mkdir(mode=0o700)
    state.write_text('{"start": 1.0, "objects": [], "buildstats": []}')
    _pathlib_as_on_3_10(clean_env)
    _stat_fails(clean_env, state, code)
    assert publish.main(["publish", "--state", str(state)]) == 0
    out = capsys.readouterr().out
    assert "::warning::mirror publish skipped" in out
    assert "nothing was published" in out


@pytest.mark.parametrize("code", STAT_ERRORS, ids=errno.errorcode.get)
def test_snapshot_reads_the_buildstats_runs_from_the_listing(
    code: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run directory is a run by the listing, with no stat of its own."""
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    (cfg.buildstats_base / "run0").mkdir()
    state = tmp_path / "s" / "state.json"
    state.parent.mkdir(mode=0o700)
    _pathlib_as_on_3_10(monkeypatch)
    _stat_fails(monkeypatch, cfg.buildstats_base / "run0", code)
    publish.snapshot(cfg, state)
    record = publish.read_state(state)
    assert record is not None
    assert record.buildstats == ["run0"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches any directory")
@pytest.mark.parametrize("uninative", [False, True])
def test_a_downloads_directory_that_lists_but_cannot_be_searched(
    uninative: bool, tmp_path: Path
) -> None:
    """Its downloads read as not done; a directory below it stops the walk."""
    sstate, dl = tmp_path / "sstate", tmp_path / "dl"
    sstate.mkdir()
    _touch(dl / "a-1.tar.gz")
    _touch(dl / "a-1.tar.gz.done")
    if uninative:
        _touch(dl / "uninative/abc/loader.tar.xz")
    dl.chmod(0o644)
    try:
        if uninative:
            with pytest.raises(publish.PublishError, match="cannot list"):
                publish.list_objects(sstate, dl)
        else:
            assert publish.list_objects(sstate, dl) == []
    finally:
        dl.chmod(0o755)


class _Entry:
    """A directory entry for ``_endless_tree``: one more directory."""

    name = "d"

    def is_symlink(self) -> bool:
        return False

    def is_dir(self, follow_symlinks: bool = True) -> bool:
        return True


class _Listing:
    def __enter__(self) -> Iterator[_Entry]:
        return iter([_Entry()])

    def __exit__(self, *exc: object) -> None:
        return None


def _endless_tree(monkeypatch: pytest.MonkeyPatch, top: Path) -> None:
    """Make ``top`` a tree of one directory in each, deeper than any limit."""
    real = os.scandir

    def scandir(path: Any = ".") -> Any:
        if Path(path).is_relative_to(top):
            return _Listing()
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)


def test_snapshot_exits_2_on_a_tree_deeper_than_the_recursion_limit(
    tmp_path: Path,
    clean_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _publish_inputs(clean_env, tmp_path, "m1.example.invalid:1:2")
    _endless_tree(clean_env, tmp_path / "SSTATE_DIR")
    state = tmp_path / "s" / "state.json"
    state.parent.mkdir(mode=0o700)
    assert publish.main(["snapshot", "--state", str(state)]) == 2
    assert capsys.readouterr().err == (
        "publish: a cache directory is nested too deeply to walk\n"
    )
    assert not state.exists()


@pytest.mark.parametrize("tree", ["sstate", "bs"])
def test_publish_fails_on_a_tree_deeper_than_the_recursion_limit(
    tree: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_rclone: type[_FakeRclone],
) -> None:
    _no_network(monkeypatch)
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"], buildname="run1")
    state = tmp_path / "s" / "state.json"
    state.parent.mkdir(mode=0o700)
    publish.snapshot(cfg, state)
    (cfg.buildstats_base / "run1").mkdir()
    _endless_tree(monkeypatch, tmp_path / tree / ("run1" if tree == "bs" else ""))
    assert publish.publish(cfg, state) == "failed"
    out = capsys.readouterr().out
    assert "a cache directory is nested too deeply to walk" in out
    assert "nothing was published" in out
    assert fake_rclone.calls == []


class _SecondPassInterrupts(list[str]):
    """Names whose second iteration, the survey's wait, is interrupted."""

    def __init__(self, names: list[str], started: threading.Event) -> None:
        super().__init__(names)
        self.started = started
        self.passes = 0

    def __iter__(self) -> Iterator[str]:
        self.passes += 1
        if self.passes == 2:
            self.started.wait(5)
            raise KeyboardInterrupt
        return super().__iter__()


def test_an_interrupt_during_the_survey_stops_the_retry_of_a_running_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(publish, "HEAD_WORKERS", 1)
    monkeypatch.setattr(publish, "fetch_text", lambda _u: _df_live(100 * GIB).decode())
    started, release = threading.Event(), threading.Event()
    calls: list[str] = []

    def head(url: str) -> bool | None:
        calls.append(url)
        if len(calls) == 1:
            started.set()
            release.wait(5)
        return None

    monkeypatch.setattr(publish, "url_exists", head)
    names = _SecondPassInterrupts(["sstate/ab/a.tar.zst"], started)
    with pytest.raises(KeyboardInterrupt):
        publish._survey(_addr(), names, time.monotonic() + 60)
    release.set()
    for thread in threading.enumerate():
        if thread.name.startswith("ThreadPoolExecutor"):
            thread.join(5)
    assert len(calls) == 1, calls


class _Redirects(http.server.BaseHTTPRequestHandler):
    """/moved answers 301 to /target, which answers 200 with a status body."""

    def _answer(self, body: bool) -> None:
        if self.path == "/moved":
            self.send_response(301)
            self.send_header("Location", "/target")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data = _df_live(100 * GIB)
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if body:
            self.wfile.write(data)

    def do_GET(self) -> None:
        self._answer(True)

    def do_HEAD(self) -> None:
        self._answer(False)

    def log_message(self, format: str, *args: Any) -> None:
        return None


@pytest.fixture
def redirecting_server() -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Redirects)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_a_redirect_is_never_followed(redirecting_server: str) -> None:
    """A 3xx is unknown for a HEAD and no answer for the status file."""
    assert publish.url_exists(f"{redirecting_server}/target") is True
    assert publish.fetch_text(f"{redirecting_server}/target") is not None
    assert publish.url_exists(f"{redirecting_server}/moved") is None
    assert publish.fetch_text(f"{redirecting_server}/moved") is None


@pytest.mark.parametrize(
    "free",
    ['"1099511627776"', "1099511627776.0", "1e30", "true", '"\u0661\u0662"'],
    ids=["string", "float", "exponent", "bool", "non-ascii-digits"],
)
def test_free_bytes_must_be_an_integer(free: str) -> None:
    text = f'{{"free_bytes": {free}, "time": "2026-09-27T07:00:00Z"}}'
    assert not publish.has_room(text, 0, NOW)
    assert publish.has_room(
        '{"free_bytes": 1099511627776, "time": "2026-09-27T07:00:00Z"}', 0, NOW
    )


def test_every_ci_step_that_runs_publish_continues_on_error() -> None:
    yaml = _yaml()
    doc = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())
    steps = [
        step
        for job in doc["jobs"].values()
        for step in job.get("steps", [])
        if "publish.py" in str(step.get("run", ""))
    ]
    assert steps
    assert all(step.get("continue-on-error") is True for step in steps)


def _yaml() -> Any:
    if yaml is None:
        if os.environ.get("CI"):
            pytest.fail("needs PyYAML: a CI run that cannot parse the workflow fails")
        pytest.skip("needs PyYAML")
    return yaml


# --- integration: two real rclone mirrors ---------------------------------


# A hang in a real-rclone test must fail the test, not stall the run.
E2E_BOUND_S = 60
SERVER_START_BOUND_S = 30


BIND_ATTEMPTS = 3
USER, PASSWORD = "tester", "secret"


class _BindLost(Exception):
    """A server lost its port to another process between choice and bind."""


def _free_ports(count: int) -> list[int]:
    """``count`` distinct free ports, all held open while they are chosen."""
    socks = [socket.socket() for _ in range(count)]
    try:
        for s in socks:
            s.bind(("127.0.0.1", 0))
        return [int(s.getsockname()[1]) for s in socks]
    finally:
        for s in socks:
            s.close()


def _get(url: str, auth: bool = False) -> tuple[int, bytes]:
    """The status and body of a GET, or (0, b"") when nothing answers."""
    req = urllib.request.Request(url)
    if auth:
        token = base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
        req.add_header("Authorization", f"Basic {token}")
    try:
        with urllib.request.urlopen(req, timeout=2) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, b""
    except (OSError, http.client.HTTPException):
        return 0, b""


def _serves_status(url: str, expected: bytes, auth: bool = False) -> bool:
    """Whether the server at ``url`` serves this mirror's own status file."""
    return _get(f"{url}/.status/df.json", auth) == (200, expected)


def _is_writer(url: str, expected: bytes) -> bool:
    """Whether ``url`` refuses an anonymous request and serves the mirror's root."""
    return _get(f"{url}/")[0] == 401 and _serves_status(url, expected, auth=True)


def _wait_ready(
    ready: Callable[[], bool], what: str, proc: subprocess.Popen[bytes], log: Path
) -> None:
    """Wait until ``ready()`` holds: the test's own server answered as itself.

    An answer from anything else, a proxy's refusal included, does not
    count.  Raises ``_BindLost`` when the server exits because its port
    was taken, and fails with the server's own output when it exits for
    another reason or never answers.
    """
    end = time.monotonic() + SERVER_START_BOUND_S
    while time.monotonic() < end:
        if proc.poll() is not None:
            output = log.read_text()
            if "address already in use" in output:
                raise _BindLost(what)
            pytest.fail(
                f"server start: {what} exited {proc.returncode} before it"
                f" answered; its output:\n{output}"
            )
        if ready():
            return
        time.sleep(0.05)
    pytest.fail(
        f"server start: {what} did not answer as itself within"
        f" {SERVER_START_BOUND_S} s; its output:\n{log.read_text()}"
    )


def _publish_bounded(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], rclone: str
) -> int:
    """Run ``publish.main`` with a hard deadline and a diagnosable failure.

    The publish deadline is ``E2E_BOUND_S``, so a hung rclone call ends
    as a timeout.  Any rclone call that fails or times out fails the test,
    naming the call and printing rclone's captured output.
    """
    monkeypatch.setenv("LAMADIST_PUBLISH_DEADLINE", str(E2E_BOUND_S))
    # The purge after a failed upload has its own budget; keep it short too.
    monkeypatch.setattr(publish, "CLEANUP_TIMEOUT_S", 10)
    failures: list[str] = []
    real_run = subprocess.run

    def recording_run(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        try:
            return real_run(cmd, *args, **kwargs)
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as err:
            verb = next((a for a in cmd[1:] if a.isalpha()), "?")
            how = (
                "timed out" if isinstance(err, subprocess.TimeoutExpired) else "failed"
            )
            out = "".join(
                s if isinstance(s, str) else s.decode(errors="replace")
                for s in (err.stdout, err.stderr)
                if s
            )
            failures.append(f"rclone {verb} {how}; captured output:\n{out}")
            raise

    monkeypatch.setattr(publish.subprocess, "run", recording_run)
    rc = publish.main(argv, rclone=rclone)
    monkeypatch.setattr(publish.subprocess, "run", real_run)
    if failures:
        pytest.fail("publish stage failed: " + "\n".join(failures))
    return rc


@pytest.mark.parametrize(
    ("stdout", "stderr"),
    [("", "NOTICE: no config\n"), (b"", b"NOTICE: no config\n")],
    ids=["text", "bytes"],
)
def test_a_failed_rclone_call_is_reported_with_its_output(
    monkeypatch: pytest.MonkeyPatch, stdout: str | bytes, stderr: str | bytes
) -> None:
    """A failed call's output reaches the failure, as text or as bytes.

    ``rclone obscure`` runs in text mode, so its captured output is a
    ``str``, and the helper must not hide rclone's error behind a
    ``TypeError``.
    """

    def failing_run(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        raise subprocess.CalledProcessError(1, cmd, output=stdout, stderr=stderr)

    def main(argv: list[str], rclone: str) -> int:
        try:
            publish.subprocess.run([rclone, "obscure", "x"], check=True)
        except subprocess.CalledProcessError:
            return 1
        return 0

    monkeypatch.setattr(publish.subprocess, "run", failing_run)
    monkeypatch.setattr(publish, "main", main)
    with pytest.raises(pytest.fail.Exception, match="rclone obscure failed") as info:
        _publish_bounded(monkeypatch, ["publish"], "rclone")
    assert "NOTICE: no config" in str(info.value)


MIRROR_HOSTS = ("127.0.0.1", "127.0.0.2")


@pytest.fixture
def mirrors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[list[Path], list[str], str]]:
    """Two mirrors, each on a read port and a write port; yields roots and entries.

    The read port serves reads only and the write port serves writes
    behind the publish credential.  A mirror must refuse anonymous
    writes.  The mirrors' hosts join NO_PROXY, so the test's own reads
    and publish's reach them directly even where a proxy is set.
    """
    for key in ("NO_PROXY", "no_proxy"):
        kept = [h for h in os.environ.get(key, "").split(",") if h]
        monkeypatch.setenv(key, ",".join([*kept, *MIRROR_HOSTS]))
    rclone = _rclone_binary()
    roots, entries, procs = [], [], []
    # The read side lists files the test writes behind its back, so it keeps
    # no directory cache.  The write side must keep one: with none, rclone
    # serve webdav spins on its CPU while it works, and a loaded host starves
    # the publish into its deadline.
    reads = ["--dir-cache-time", "0s", "--vfs-cache-mode", "off"]
    writes = ["--dir-cache-time", "1m", "--vfs-cache-mode", "off"]
    serve = [rclone, "serve"]

    def start(args: list[str], name: str) -> tuple[subprocess.Popen[bytes], Path]:
        log = tmp_path / f"{name}.log"
        with log.open("wb") as out:
            proc = subprocess.Popen(
                [*serve, *args], stdout=out, stderr=subprocess.STDOUT
            )
        procs.append(proc)
        return proc, log

    def start_pair(i: int, host: str, root: Path) -> str:
        """Start mirror ``i``'s two servers; retry when a port was taken."""
        status = (root / ".status" / "df.json").read_bytes()
        for _ in range(BIND_ATTEMPTS):
            read_port, write_port = _free_ports(2)
            pair = [
                start(
                    ["http", str(root), "--read-only", "--addr", f"{host}:{read_port}"]
                    + reads,
                    f"read{i}",
                ),
                start(
                    ["webdav", str(root), "--addr", f"{host}:{write_port}"]
                    + ["--user", USER, "--pass", PASSWORD, *writes],
                    f"write{i}",
                ),
            ]
            read_url, write_url = (
                f"http://{host}:{read_port}",
                f"http://{host}:{write_port}",
            )
            try:
                _wait_ready(
                    functools.partial(_serves_status, read_url, status),
                    f"read{i}",
                    *pair[0],
                )
                _wait_ready(
                    functools.partial(_is_writer, write_url, status),
                    f"write{i}",
                    *pair[1],
                )
            except _BindLost:
                for proc, _log in pair:
                    proc.terminate()
                    proc.wait(timeout=10)
                continue
            return f"{host}:{read_port}:{write_port}"
        pytest.fail(f"server start: mirror {i} lost its ports {BIND_ATTEMPTS} times")

    try:
        for i, host in enumerate(MIRROR_HOSTS):
            root = tmp_path / f"mirror{i}"
            _touch(root / ".status" / "df.json", _df_live(100 * GIB))
            roots.append(root)
            entries.append(start_pair(i, host, root))
        yield roots, entries, rclone
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(timeout=10)


def _exits_with(tmp_path: Path, message: str) -> tuple[subprocess.Popen[bytes], Path]:
    log = tmp_path / "server.log"
    with log.open("wb") as out:
        proc = subprocess.Popen(
            ["/bin/sh", "-c", f"echo {message} >&2; exit 3"],
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    return proc, log


def test_a_server_that_exits_at_start_fails_the_test_with_its_output(
    tmp_path: Path,
) -> None:
    with pytest.raises(pytest.fail.Exception) as err:
        _wait_ready(lambda: False, "read0", *_exits_with(tmp_path, "bad flag"))
    assert "server start" in str(err.value)
    assert "bad flag" in str(err.value)


def test_a_server_that_lost_its_port_is_reported_for_a_retry(tmp_path: Path) -> None:
    proc, log = _exits_with(tmp_path, "listen tcp: bind: address already in use")
    with pytest.raises(_BindLost):
        _wait_ready(lambda: False, "read0", proc, log)


def test_the_chosen_ports_differ() -> None:
    first, second = _free_ports(2)
    assert first != second


class _Answer:
    def __init__(self, status: int, body: bytes) -> None:
        self.status, self.body = status, body

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self) -> bytes:
        return self.body


def _answers(monkeypatch: pytest.MonkeyPatch, by_auth: dict[bool, object]) -> None:
    """Fake every GET: the answer depends only on whether it carries a login."""

    def fake(req: urllib.request.Request, **_kw: object) -> _Answer:
        answer = by_auth[req.has_header("Authorization")]
        if isinstance(answer, int):
            raise urllib.error.HTTPError(
                req.full_url, answer, "x", email.message.Message(), None
            )
        assert isinstance(answer, _Answer)
        return answer

    monkeypatch.setattr(urllib.request, "urlopen", fake)


@pytest.mark.parametrize(
    ("answer", "ready"),
    [
        (403, False),  # a proxy's refusal is not the mirror
        (_Answer(200, b"someone else"), False),
        (_Answer(200, b"status"), True),
    ],
)
def test_the_reader_counts_as_ready_only_when_it_serves_its_own_status(
    monkeypatch: pytest.MonkeyPatch, answer: object, ready: bool
) -> None:
    _answers(monkeypatch, {False: answer, True: answer})
    assert _serves_status("http://127.0.0.1:18080", b"status") is ready


@pytest.mark.parametrize(
    ("anonymous", "ready"),
    [(401, True), (403, False), (_Answer(200, b"status"), False)],
)
def test_the_writer_counts_as_ready_only_when_it_demands_a_login(
    monkeypatch: pytest.MonkeyPatch, anonymous: object, ready: bool
) -> None:
    _answers(monkeypatch, {False: anonymous, True: _Answer(200, b"status")})
    assert _is_writer("http://127.0.0.1:18081", b"status") is ready


def test_a_hung_rclone_call_fails_the_test_in_bounded_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = tmp_path / "rclone"
    fake.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        '  [ "$a" = obscure ] && { echo obscured; exit 0; }\n'
        '  [ "$a" = move ] && { echo stuck in move >&2; exec sleep 30; }\n'
        "done\n"
        "exit 0\n"
    )
    fake.chmod(0o755)
    monkeypatch.setattr(sys.modules[__name__], "E2E_BOUND_S", 2)
    monkeypatch.setattr(
        publish, "fetch_text", lambda _url: _df_live(100 * GIB).decode()
    )
    monkeypatch.setattr(publish, "url_exists", lambda _url: False)
    cfg = _config(tmp_path, ["m1.example.invalid:1:2"])
    for k, v in {
        "SSTATE_DIR": str(cfg.sstate_dir),
        "DL_DIR": str(cfg.dl_dir),
        "BUILDSTATS_BASE": str(cfg.buildstats_base),
        "GITHUB_RUN_ID": "9",
        "GITHUB_RUN_ATTEMPT": "1",
        "LAMADIST_PUBLISH_MIRRORS": "m1.example.invalid:1:2",
        "LAMADIST_PUBLISH_USER": "tester",
        "LAMADIST_PUBLISH_PASSWORD": "secret",
    }.items():
        monkeypatch.setenv(k, v)
    state = tmp_path / "state.json"
    assert publish.main(["snapshot", "--state", str(state)]) == 0
    _touch(cfg.sstate_dir / "ab/sstate:n.tar.zst", b"n")
    start = time.monotonic()
    with pytest.raises(pytest.fail.Exception) as err:
        _publish_bounded(monkeypatch, ["publish", "--state", str(state)], str(fake))
    assert time.monotonic() - start < 20
    assert "rclone move timed out" in str(err.value)
    assert "stuck in move" in str(err.value)


def test_publish_end_to_end(
    tmp_path: Path,
    mirrors: tuple[list[Path], list[str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    roots, entries, rclone = mirrors
    sstate, dl, bs = tmp_path / "sstate", tmp_path / "dl", tmp_path / "buildstats"
    old = _touch(sstate / "ab/sstate:old.tar.zst")
    _touch(dl / "old.tar.gz")
    _touch(dl / "old.tar.gz.done")
    _touch(bs / "20260926000000" / "zlib" / "do_compile")
    # The old archive is already on mirror 0, so the job's use of it is listed.
    _touch(roots[0] / "sstate/ab/sstate:old.tar.zst")
    for root in roots:
        _touch(root / "downloads/old.tar.gz")
    state = tmp_path / "state.json"
    env = {
        "SSTATE_DIR": str(sstate),
        "DL_DIR": str(dl),
        "BUILDSTATS_BASE": str(bs),
        "GITHUB_RUN_ID": "77",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_JOB": "e2e",
        "LAMADIST_PUBLISH_MIRRORS": " ".join(entries),
        "LAMADIST_PUBLISH_USER": "tester",
        "LAMADIST_PUBLISH_PASSWORD": "secret",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    # The build's info task records the build name in the workspace.
    monkeypatch.chdir(tmp_path)
    _touch(tmp_path / ".cache/gitversion.env", b"export BUILDNAME='20260927070000'\n")

    assert publish.main(["snapshot", "--state", str(state)]) == 0
    # The build: produce a new archive with sidecars, a new download, a new
    # buildstats run, and use (touch) the old archive.
    _touch(sstate / "ab/sstate:new.tar.zst", b"new")
    _touch(sstate / "ab/sstate:new.tar.zst.siginfo", b"sig")
    _touch(dl / "new-1.0.tar.gz", b"abc")
    _touch(dl / "new-1.0.tar.gz.done")
    _touch(dl / "partial-2.0.tar.gz", b"half")
    _touch(dl / "git2_github.com.CVEProject.cvelistV5.git.tar.gz", b"cve")
    _touch(bs / "20260927070000" / "zlib" / "do_compile", b"stats")
    os.utime(old)
    # Symlinks are never published, and they must not fail the copy.
    outside = _touch(tmp_path / "outside" / "secret.tar.zst", b"secret")
    (sstate / "ab/sstate:link.tar.zst").symlink_to(outside)
    (dl / "link-1.0.tar.gz").symlink_to(outside)
    _touch(dl / "link-1.0.tar.gz.done")
    (bs / "20260927070000" / "zlib" / "link").symlink_to(outside)

    assert (
        _publish_bounded(monkeypatch, ["publish", "--state", str(state)], rclone) == 0
    )

    for root in roots:
        assert (root / "sstate/ab/sstate:new.tar.zst").read_bytes() == b"new"
        assert (root / "sstate/ab/sstate:new.tar.zst.siginfo").read_bytes() == b"sig"
        assert (root / "downloads/new-1.0.tar.gz").read_bytes() == b"abc"
        assert not (
            root / "downloads/git2_github.com.CVEProject.cvelistV5.git.tar.gz"
        ).exists()
        assert not (root / "downloads/partial-2.0.tar.gz").exists()
        assert not (root / "sstate/ab/sstate:link.tar.zst").exists()
        assert not (root / "downloads/link-1.0.tar.gz").exists()
        assert not (root / "buildstats/77-1-e2e/20260927070000/zlib/link").exists()
        runs = list((root / "buildstats").iterdir())
        assert [r.name for r in runs] == ["77-1-e2e"]
        assert (runs[0] / "20260927070000/zlib/do_compile").read_bytes() == b"stats"
        assert not (runs[0] / "20260926000000").exists()
        assert not list(root.glob(".inflight-*"))
        (usage,) = list((root / ".usage").iterdir())
        assert usage.name.endswith("-77-1-e2e.txt")
        assert usage.read_text() == "sstate/ab/sstate:old.tar.zst\n"
        (manifest,) = list((root / ".manifest").iterdir())
        assert manifest.name == usage.name.removesuffix(".txt") + ".sha256"
        assert "  downloads/new-1.0.tar.gz\n" in manifest.read_text()
    # Mirror 1 lacked the old archive the build used.  Only objects new
    # since the snapshot are offered, so it stays missing there.
    assert not (roots[1] / "sstate/ab/sstate:old.tar.zst").exists()
    # The old download was already on both mirrors: not re-uploaded.
    assert "old.tar.gz" not in (roots[0] / ".manifest").iterdir().__next__().read_text()


def test_a_mirror_without_room_is_skipped_and_reported_degraded(
    tmp_path: Path,
    mirrors: tuple[list[Path], list[str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    roots, entries, rclone = mirrors
    _touch(roots[1] / ".status" / "df.json", _df_live(0))
    sstate, dl, bs = tmp_path / "sstate", tmp_path / "dl", tmp_path / "bs"
    for d in (sstate, dl, bs):
        d.mkdir()
    state = tmp_path / "state.json"
    summary = tmp_path / "summary.md"
    for k, v in {
        "SSTATE_DIR": str(sstate),
        "DL_DIR": str(dl),
        "BUILDSTATS_BASE": str(bs),
        "GITHUB_RUN_ID": "78",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_STEP_SUMMARY": str(summary),
        "LAMADIST_PUBLISH_MIRRORS": " ".join(entries),
        "LAMADIST_PUBLISH_USER": "tester",
        "LAMADIST_PUBLISH_PASSWORD": "secret",
    }.items():
        monkeypatch.setenv(k, v)
    assert publish.main(["snapshot", "--state", str(state)]) == 0
    _touch(sstate / "ab/sstate:n.tar.zst", b"n")
    assert (
        _publish_bounded(monkeypatch, ["publish", "--state", str(state)], rclone) == 0
    )
    assert (roots[0] / "sstate/ab/sstate:n.tar.zst").exists()
    assert not (roots[1] / "sstate/ab/sstate:n.tar.zst").exists()
    text = summary.read_text()
    assert "degraded" in text
    # Skipped for room, not because its status file could not be read.
    assert "mirror 2: skipped, no room" in text
    assert "127.0.0" not in text
