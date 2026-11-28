# SPDX-License-Identifier: Apache-2.0
"""Text checks that the builder image bakes in a pinned, verified rclone.

The mirror publish step runs rclone by absolute path, so the image must
carry it at that path.  The Dockerfile must pin a release, check each
downloaded asset against a pinned SHA-256 digest, install the binary to
the path publish.py runs, and never take rclone from a package manager.
The pin must equal the workstation pin in .mise.toml, and the digests
must equal the ones in mise.lock.  Nothing here builds the image.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "container" / "publish"))

import publish

DOCKERFILE = (ROOT / "container" / "Dockerfile").read_text()
SEMVER = r"[0-9]+\.[0-9]+\.[0-9]+"
ARCHES = {"AMD64": "linux-x64", "ARM64": "linux-arm64"}


def _stage(name: str) -> str:
    parts = re.split(r"(?m)^(?=FROM )", DOCKERFILE)
    return next(p for p in parts if re.match(rf"FROM \S+ AS {name}\b", p))


def _joined(text: str) -> str:
    """Dockerfile text with line continuations folded away."""
    return re.sub(r"\\\n\s*", " ", text)


def _arg(name: str) -> str:
    match = re.search(rf"(?m)^ARG {name}=(\S+)$", _stage("rclone"))
    assert match, f"ARG {name} missing from the rclone stage"
    return match.group(1)


def test_the_rclone_stage_pins_a_release_version() -> None:
    assert re.fullmatch(SEMVER, _arg("RCLONE_VERSION"))


@pytest.mark.parametrize("arch", sorted(ARCHES))
def test_the_rclone_stage_pins_a_sha256_digest_per_architecture(arch: str) -> None:
    assert re.fullmatch(r"[0-9a-f]{64}", _arg(f"RCLONE_SHA256_{arch}"))


def test_the_download_is_by_pinned_version_and_checked_before_use() -> None:
    stage = _joined(_stage("rclone"))
    assert "releases/download/v${RCLONE_VERSION}/" in stage
    assert "latest" not in stage
    assert stage.index("sha256sum -c") < stage.index("unzip -q")
    assert "sha256sum -c -" in stage
    # The check must stop the build: nothing may swallow its status.
    assert re.search(r"sha256sum -c - &&\s*unzip -q rclone\.zip &&", stage)
    assert not re.search(r"\|\||;\s*true\b|\btrue\s*;", stage)


def test_an_unpinned_architecture_fails_the_build() -> None:
    stage = _joined(_stage("rclone"))
    assert re.search(r"\*\)\s*echo [^;]*>&2;\s*exit 1", stage)


def test_the_final_image_gets_rclone_at_the_path_publish_runs() -> None:
    final = DOCKERFILE.split("FROM ubuntu:22.04\n")[-1]
    copies = [ln for ln in final.splitlines() if "--from=rclone" in ln]
    assert len(copies) == 1
    assert copies[0].split()[-1] == publish.RCLONE == "/usr/local/bin/rclone"


def test_rclone_never_comes_from_a_package_manager() -> None:
    for command in re.split(r"&&|;|\n", _joined(DOCKERFILE)):
        if re.search(r"\b(apt-get|apt|dpkg|pip|uv)\b.*\binstall\b", command):
            assert "rclone" not in command
    assert "rclone" not in (ROOT / "container" / "packages.lock").read_text()
    assert "rclone" not in (ROOT / "container" / "packages.txt").read_text()


def test_the_image_pin_equals_the_workstation_pin() -> None:
    mise = tomllib.loads((ROOT / ".mise.toml").read_text())
    assert mise["tools"]["rclone"] == _arg("RCLONE_VERSION")


@pytest.mark.parametrize("arch", sorted(ARCHES))
def test_the_digests_equal_the_ones_in_the_lock(arch: str) -> None:
    lock = tomllib.loads((ROOT / "mise.lock").read_text())
    (entry,) = lock["tools"]["rclone"]
    version = _arg("RCLONE_VERSION")
    assert entry["version"] == version
    platform = entry[f"platforms.{ARCHES[arch]}"]
    assert platform["checksum"] == f"sha256:{_arg(f'RCLONE_SHA256_{arch}')}"
    assert f"/v{version}/rclone-v{version}-" in platform["url"]


def _smoke_runs() -> list[str]:
    """The RUN lines of the final image after it switches to builder."""
    final = DOCKERFILE.split("FROM ubuntu:22.04\n")[-1]
    after = _joined(final.split("\nUSER builder\n", 1)[1])
    return [ln for ln in after.splitlines() if ln.startswith("RUN ")]


def test_the_image_runs_rclone_once_as_builder() -> None:
    """The smoke step is the first run of rclone in the image: it fails the
    image build, as the user the jobs run, if the binary cannot start."""
    runs = [r for r in _smoke_runs() if publish.RCLONE in r]
    assert len(runs) == 1, runs
    commands = re.split(r"\s*&&\s*", runs[0].removeprefix("RUN ").strip())
    assert f"{publish.RCLONE} version >/dev/null" in commands
    assert not re.search(r"\|\||;", runs[0])
