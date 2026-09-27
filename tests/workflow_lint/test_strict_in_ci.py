# SPDX-License-Identifier: Apache-2.0
"""A CI run must fail, not skip, when the lint tests cannot import PyYAML."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TARGET = Path(__file__).resolve().parent / "test_workflow_lint.py"


def _run_without_pyyaml(tmp_path: Path, ci: bool) -> subprocess.CompletedProcess[str]:
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "yaml.py").write_text(
        'raise ModuleNotFoundError("No module named \'yaml\'", name="yaml")\n'
    )
    env = {k: v for k, v in os.environ.items() if k != "CI"}
    env["PYTHONPATH"] = str(stub)
    if ci:
        env["CI"] = "true"
    return subprocess.run(
        [sys.executable, "-m", "pytest", str(TARGET), "-q", "-p", "no:cacheprovider"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_without_pyyaml_the_lint_tests_skip_outside_ci(tmp_path: Path) -> None:
    result = _run_without_pyyaml(tmp_path, ci=False)
    assert result.returncode in (0, 5), result.stdout
    assert re.search(r"\d+ skipped", result.stdout), result.stdout


def test_without_pyyaml_the_lint_tests_fail_in_ci(tmp_path: Path) -> None:
    result = _run_without_pyyaml(tmp_path, ci=True)
    assert result.returncode not in (0, 5), result.stdout
    assert not re.search(r"\d+ skipped", result.stdout), result.stdout
