# SPDX-License-Identifier: Apache-2.0
"""Tests for the workflow trigger lint (workflow_lint.py).

The lint keeps secrets away from code an outside contributor controls:
only push (main and tags), pull_request, schedule, and
workflow_dispatch may trigger a workflow, a job that names the
publishing environment must stay out of pull_request runs, and no job
in a scheduled workflow may name an environment.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

try:
    import yaml
except ModuleNotFoundError:
    yaml = None

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).resolve().parent / "fixtures"

if yaml is None:
    if os.environ.get("CI"):
        # A CI run that cannot lint must fail, not skip.
        raise ModuleNotFoundError("needs PyYAML (tests/validate/requirements.txt)")
    pytest.skip(
        "needs PyYAML (tests/validate/requirements.txt)", allow_module_level=True
    )

sys.path.insert(0, str(ROOT / ".mise" / "lib"))

import workflow_lint


@pytest.mark.parametrize(
    "fixture",
    [
        "good.yml",
        "good-tags-only.yml",
        "good-environment-canonical.yml",
        "good-schedule.yml",
    ],
)
def test_a_workflow_with_only_allowed_triggers_passes(fixture: str) -> None:
    assert workflow_lint.lint_file(FIXTURES / fixture) == []


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        ("bad-workflow-run.yml", "workflow_run"),
        ("bad-pull-request-target.yml", "pull_request_target"),
        ("bad-push-branch.yml", "release/**"),
        ("bad-publish-on-pr.yml", "names 'yocto-publish' outright"),
        ("bad-publish-expression.yml", "other than the canonical"),
        ("bad-publish-case.yml", "names 'yocto-publish' outright"),
        ("bad-publish-loose-guard.yml", "other than the canonical"),
        ("bad-push-no-branches.yml", "branch filter"),
        ("bad-no-on.yml", "no 'on'"),
        ("bad-push-empty-branches.yml", "no branches"),
        ("bad-environment-other-expression.yml", "other than the canonical"),
        ("bad-duplicate-on.yml", "duplicate key"),
        ("bad-quoted-and-bare-on.yml", "both a quoted 'on' and a bare on"),
        ("bad-duplicate-job-key.yml", "duplicate key"),
        ("bad-second-document.yml", "found another document"),
        ("bad-scanner-error.yml", "unexpected end of stream"),
        ("bad-reusable-workflow-on-pr.yml", "calls a reusable workflow"),
        ("bad-line-break-u0085.yml", "holds U+0085"),
        ("bad-line-break-u2028.yml", "holds U+2028"),
        ("bad-line-break-u2029.yml", "holds U+2029"),
        ("bad-push-branches-not-a-list.yml", "branches is not a name or a list"),
        ("bad-jobs-not-a-mapping.yml", "jobs is not a mapping"),
        ("bad-byte-order-mark-mid-file.yml", "holds U+FEFF after the start"),
        ("bad-merge-key.yml", "found a merge key"),
        ("bad-schedule-environment.yml", "names an environment"),
        (
            "bad-schedule-uses.yml",
            "job 'build' calls a reusable workflow and the workflow runs on schedule",
        ),
    ],
)
def test_each_negative_fixture_fails_for_its_own_reason(
    fixture: str, expected: str
) -> None:
    problems = workflow_lint.lint_file(FIXTURES / fixture)
    assert problems, fixture
    assert any(expected in p for p in problems), problems


@pytest.mark.parametrize(
    "environment",
    [
        "staging",
        "{name: staging}",
        "${{ 'staging' }}",
        workflow_lint.CANONICAL_ENVIRONMENT,
    ],
    ids=["name", "mapping", "expression", "canonical"],
)
def test_a_scheduled_job_that_names_an_environment_is_one_problem_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], environment: str
) -> None:
    path = tmp_path / "scheduled.yml"
    path.write_text(
        "on:\n  schedule:\n    - cron: '17 3 * * 6'\n"
        f"jobs:\n  build:\n    environment: {environment}\n"
    )
    err = _one_problem_line(path, capsys)
    expected = "job 'build' names an environment and the workflow runs on schedule"
    assert expected in err, err


@pytest.mark.parametrize(
    "workflow",
    sorted(
        [
            *(ROOT / ".github" / "workflows").glob("*.yml"),
            *(ROOT / ".github" / "workflows").glob("*.yaml"),
        ]
    ),
    ids=lambda p: p.name,
)
def test_the_repository_workflows_pass(workflow: Path) -> None:
    assert workflow_lint.lint_file(workflow) == []


def test_the_command_line_exits_nonzero_on_a_bad_workflow(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = workflow_lint.main(
        [str(FIXTURES / "good.yml"), str(FIXTURES / "bad-workflow-run.yml")]
    )
    assert rc == 1
    assert "bad-workflow-run.yml" in capsys.readouterr().err


@pytest.mark.parametrize(
    "fixture",
    ["bad-second-document.yml", "bad-scanner-error.yml", "bad-duplicate-on.yml"],
)
def test_a_file_that_is_not_one_yaml_document_is_one_problem_line(
    capsys: pytest.CaptureFixture[str], fixture: str
) -> None:
    rc = workflow_lint.main([str(FIXTURES / fixture)])
    err = capsys.readouterr().err
    assert rc == 1
    assert len(err.splitlines()) == 1, err
    assert err.startswith(f"{FIXTURES / fixture}: does not load as one workflow"), err


def _one_problem_line(path: Path, capsys: pytest.CaptureFixture[str]) -> str:
    """The lint's whole error output for one file, which must be one line."""
    rc = workflow_lint.main([str(path)])
    err = capsys.readouterr().err
    assert rc == 1
    assert len(err.splitlines()) == 1, err
    assert err.startswith(f"{path}: "), err
    return err


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        ("bad-line-break-u0085.yml", "holds U+0085"),
        ("bad-line-break-u2028.yml", "holds U+2028"),
        ("bad-line-break-u2029.yml", "holds U+2029"),
        ("bad-push-branches-not-a-list.yml", "branches is not a name or a list"),
        ("bad-jobs-not-a-mapping.yml", "jobs is not a mapping"),
        ("bad-byte-order-mark-mid-file.yml", "holds U+FEFF after the start"),
        ("bad-merge-key.yml", "found a merge key"),
    ],
)
def test_a_line_break_or_a_malformed_branch_filter_is_one_problem_line(
    capsys: pytest.CaptureFixture[str], fixture: str, expected: str
) -> None:
    assert expected in _one_problem_line(FIXTURES / fixture, capsys)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("on: " + "[" * 5000 + "]" * 5000 + "\n", "nested too deeply"),
        ("on: " + "{a: " * 3000 + "b" + "}" * 3000 + "\n", "nested too deeply"),
    ],
    ids=["sequences", "mappings"],
)
def test_deep_nesting_is_one_problem_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str, expected: str
) -> None:
    path = tmp_path / "deep.yml"
    path.write_text(text)
    assert expected in _one_problem_line(path, capsys)


def test_a_file_that_is_not_utf8_is_one_problem_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "latin1.yml"
    path.write_bytes(b"name: caf\xe9\non:\n  push:\n    branches: [main]\n")
    assert "is not UTF-8" in _one_problem_line(path, capsys)


# A scalar that PyYAML resolves to a type and then cannot build, with the
# exception its loader raises: each must be one problem line naming it.
UNBUILDABLE = {
    "date_out_of_range": ("since: 2001-13-45\n", "ValueError"),
    "integer_past_the_digit_limit": (f"count: {'1' * 4301}\n", "ValueError"),
    "int_tag_on_text": ("count: !!int x\n", "ValueError"),
    "timestamp_tag_on_text": ("since: !!timestamp foo\n", "AttributeError"),
    "bool_tag_on_text": ("flag: !!bool maybe\n", "KeyError"),
    # PyYAML's int and float builders read the first character of the text.
    "int_tag_on_empty_text": ('count: !!int ""\n', "IndexError"),
    "int_tag_with_no_value": ("count: !!int\n", "IndexError"),
    "int_tag_on_a_sign": ("count: !!int +\n", "IndexError"),
    "int_tag_on_an_underscore": ("count: !!int _\n", "IndexError"),
    "float_tag_on_empty_text": ('ratio: !!float ""\n', "IndexError"),
    "float_tag_on_a_sign": ("ratio: !!float +\n", "ValueError"),
    "float_tag_on_an_underscore": ("ratio: !!float _\n", "IndexError"),
    "int_tag_on_empty_text_as_a_key": ('? !!int ""\n: 1\n', "IndexError"),
    "int_tag_with_no_value_as_a_key": ("? !!int\n: 1\n", "IndexError"),
    "int_tag_on_a_sign_as_a_key": ("? !!int +\n: 1\n", "IndexError"),
    "int_tag_on_an_underscore_as_a_key": ("? !!int _\n: 1\n", "IndexError"),
    "float_tag_on_empty_text_as_a_key": ('? !!float ""\n: 1\n', "IndexError"),
    "float_tag_on_a_sign_as_a_key": ("? !!float +\n: 1\n", "ValueError"),
    "float_tag_on_an_underscore_as_a_key": ("? !!float _\n: 1\n", "IndexError"),
}


@pytest.mark.parametrize("case", sorted(UNBUILDABLE))
def test_a_value_pyyaml_cannot_build_is_one_problem_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    line, error = UNBUILDABLE[case]
    path = tmp_path / f"{case}.yml"
    path.write_text(f"on:\n  push:\n    branches: [main]\n{line}")
    err = _one_problem_line(path, capsys)
    assert f"holds a value PyYAML cannot build ({error})" in err, err


# PyYAML builds this hexadecimal integer, and turning it into text passes
# Python's digit limit.
HEX = "0x" + "F" * 3600


@pytest.mark.parametrize(
    "text",
    [
        f"on: [push, {HEX}]\njobs: {{}}\n",
        f"on:\n  ? {HEX}\njobs: {{}}\n",
        f"on:\n  push:\n    branches: [{HEX}]\njobs: {{}}\n",
        (
            "on:\n  push:\n    branches: [main]\n"
            f"jobs:\n  build:\n    environment: {HEX}\n"
        ),
        (
            "on:\n  push:\n    branches: [main]\n"
            f"jobs:\n  build:\n    environment:\n      name: {HEX}\n"
        ),
        (
            f"on:\n  pull_request:\njobs:\n  ? {HEX}\n"
            "  : uses: o/r/.github/workflows/w.yml@v1\n"
        ),
    ],
    ids=[
        "trigger",
        "trigger-key",
        "push-branch",
        "environment",
        "environment-name",
        "job-id",
    ],
)
def test_an_integer_too_long_for_text_is_one_problem_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    path = tmp_path / "hex.yml"
    path.write_text(text)
    err = _one_problem_line(path, capsys)
    assert "holds a value the lint cannot turn into text (ValueError)" in err, err


FUZZ_TAGS = (
    "!!int",
    "!!float",
    "!!bool",
    "!!timestamp",
    "!!binary",
    "!!set",
    "!!omap",
    "!!pairs",
    "!!merge",
    "!!null",
)
FUZZ_VALUES = (
    '""',
    "",
    "+",
    "-",
    "_",
    ".",
    ":",
    "0x",
    "0b",
    "1:",
    "1e",
    "x",
    "=",
    "~",
    "<<",
    "[]",
    "{}",
    "[a]",
    "[[a, b]]",
    "[{a: 1, b: 2}]",
    "{a: 1}",
    "2001-13-45",
    "2001-02-30",
    "Zm9",
    "1.5e999",
)


@pytest.mark.parametrize("where", ["value", "key"])
@pytest.mark.parametrize("tag", FUZZ_TAGS)
def test_a_tagged_value_is_never_a_traceback(
    tmp_path: Path, tag: str, where: str
) -> None:
    for i, value in enumerate(FUZZ_VALUES):
        line = f"x: {tag} {value}\n" if where == "value" else f"? {tag} {value}\n: 1\n"
        path = tmp_path / f"fuzz-{i}.yml"
        path.write_text(f"on:\n  push:\n    branches: [main]\n{line}jobs: {{}}\n")
        problems = workflow_lint.lint_file(path)
        assert len(problems) <= 1, (line, problems)


def test_a_byte_order_mark_at_the_start_passes(tmp_path: Path) -> None:
    path = tmp_path / "bom.yml"
    path.write_bytes(b"\xef\xbb\xbf" + (FIXTURES / "good.yml").read_bytes())
    assert workflow_lint.lint_file(path) == []


def _laughs(depth: int) -> str:
    """Anchors whose aliases expand to ten to the power of depth names."""
    lines = ["l0: &l0 [x, x, x, x, x, x, x, x, x, x]"]
    lines += [
        f"l{n}: &l{n} [{', '.join([f'*l{n - 1}'] * 10)}]" for n in range(1, depth + 1)
    ]
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize(
    "tail",
    [
        "  pull_request:\njobs:\n  build:\n    environment: *l6\n",
        "  pull_request:\njobs:\n  build:\n    environment:\n      name: *l6\n",
        "jobs: {}\n",
    ],
    ids=["environment", "environment-name", "branches"],
)
def test_an_alias_bomb_is_one_problem_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], tail: str
) -> None:
    branches = "[main]" if "pull_request" in tail else "*l6"
    path = tmp_path / "laughs.yml"
    path.write_text(f"{_laughs(6)}on:\n  push:\n    branches: {branches}\n{tail}")
    assert "expands past" in _one_problem_line(path, capsys)


def test_an_alias_chain_past_the_depth_bound_is_one_problem_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Each anchor nests the one before: 101 levels in a few hundred nodes.
    lines = ["c0: &c0 [x]", *(f"c{n}: &c{n} [*c{n - 1}]" for n in range(1, 101))]
    path = tmp_path / "chain.yml"
    path.write_text(
        "\n".join(lines) + "\non:\n  pull_request:\n"
        "jobs:\n  build:\n    environment: *c100\n"
    )
    assert "expands past 1000 nodes or 100 levels" in _one_problem_line(path, capsys)


def test_a_nested_merge_key_is_refused_before_it_expands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each level merges the one below eight times, so a loader that
    # expands merge keys builds 8**4 pairs for this one line.
    def level(n: int) -> str:
        if n == 0:
            return "&l0 {x: 1}"
        return f"&l{n} {{<<: [{level(n - 1)}{f', *l{n - 1}' * 7}]}}"

    path = tmp_path / "merges.yml"
    path.write_text(
        "on:\n  push:\n    branches: [main]\n"
        f"jobs:\n  build:\n    environment: {{<<: [{level(4)}]}}\n"
    )
    pairs = 0
    flatten = workflow_lint._UniqueKeyLoader.flatten_mapping

    def counted(self: workflow_lint._UniqueKeyLoader, node: Any) -> None:
        nonlocal pairs
        flatten(self, node)
        pairs += len(node.value)

    monkeypatch.setattr(workflow_lint._UniqueKeyLoader, "flatten_mapping", counted)
    assert "found a merge key" in _one_problem_line(path, capsys)
    assert pairs < 100, pairs


@pytest.mark.parametrize("kind", ["missing", "directory"])
def test_a_path_that_cannot_be_read_is_one_problem_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    path = tmp_path / "ci.yml"
    if kind == "directory":
        path.mkdir()
    assert "cannot be read" in _one_problem_line(path, capsys)
