# SPDX-License-Identifier: Apache-2.0
"""A CI run must fail, not skip, when rclone is missing for the e2e tests."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "container" / "publish"))

import publish

# The e2e fixture prefers the rclone baked into the image, so these checks
# only make sense where that path is absent.
needs_no_baked_rclone = pytest.mark.skipif(
    Path(publish.RCLONE).exists(), reason="rclone is installed at its fixed path"
)
TARGET = Path(__file__).resolve().parent / "test_publish.py"


def _run_without_rclone(tmp_path: Path, ci: bool) -> subprocess.CompletedProcess[str]:
    empty = tmp_path / "empty-path"
    empty.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "CI"}
    env["PATH"] = str(empty)
    if ci:
        env["CI"] = "true"
    return subprocess.run(
        [sys.executable, "-m", "pytest", str(TARGET), "-q", "-p", "no:cacheprovider"]
        + ["-k", "end_to_end or degraded"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@needs_no_baked_rclone
def test_without_rclone_the_e2e_tests_skip_outside_ci(tmp_path: Path) -> None:
    result = _run_without_rclone(tmp_path, ci=False)
    assert result.returncode == 0, result.stdout
    assert re.search(r"\d+ skipped", result.stdout), result.stdout


@needs_no_baked_rclone
def test_without_rclone_the_e2e_tests_fail_in_ci(tmp_path: Path) -> None:
    result = _run_without_rclone(tmp_path, ci=True)
    assert result.returncode != 0, result.stdout
    assert not re.search(r"\d+ skipped", result.stdout), result.stdout
