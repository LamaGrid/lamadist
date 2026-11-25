# SPDX-License-Identifier: Apache-2.0
"""Lint GitHub workflow triggers and the publishing environment.

The repository is public and pull requests run workflows.  A credential
that only ``main`` may use must not be reachable from code an outside
contributor controls.  This lint requires of every workflow:

- Only ``push`` (``main`` and tags), ``pull_request``, ``schedule``, and
  ``workflow_dispatch`` may trigger a workflow.  ``pull_request_target``,
  ``workflow_run``, ``issue_comment`` and the like run with secrets, and
  a workflow they trigger that checks out a contributor's code hands
  those secrets to that code.
- A push trigger must filter by branch (only ``main``) or by tags alone.
- In a workflow triggered by ``schedule``, no job may name an
  environment or call a reusable workflow.
- A workflow must declare its triggers.
- No mapping may repeat a key, or hold both a quoted ``'on'`` and a
  bare ``on``: either form hides a value from this lint.
- A workflow file must load as one YAML document: a second document or
  a syntax error is reported as one problem line.  So are a file that
  is not UTF-8, nesting too deep to load, a value PyYAML cannot build
  (a date out of range, a decimal integer past Python's digit limit, or
  an explicit ``!!int``, ``!!float``, ``!!timestamp``, or ``!!bool`` tag
  on text that does not fit it, empty text included), and a push branch
  filter that is neither a name nor a list.
- A workflow's ``jobs`` must be a mapping.
- An ``on`` value or a job's ``environment`` that holds more than
  ``MAX_EXPANDED_NODES`` nodes, with each alias counted at every place
  it is used, or more than ``MAX_DEPTH`` levels, is refused without
  being expanded.  A merge key (``<<``) is one problem line, refused
  before PyYAML expands it.
- A workflow file must not hold U+0085, U+2028, or U+2029.  PyYAML
  reads each as a line break, and a YAML 1.2 reader reads it as text,
  so the two could disagree on where a line ends.  (PyYAML's other line
  breaks, CR and LF, are line breaks to every YAML reader.)
- A workflow file must not hold U+FEFF after its first character.
  PyYAML skips it only at the start of the stream and elsewhere reads
  it as text, so ``jobs`` written after one is not ``jobs``.
- In a workflow reachable from ``pull_request``, no job may call a
  reusable workflow (a job-level ``uses``): this lint reads only this
  file, so it cannot see the environment the called jobs name.
- In a workflow reachable from ``pull_request``, a job's environment is
  either a plain name that does not hold ``yocto-publish`` in any ASCII
  letter case, or the canonical expression with whitespace collapsed,
  which is empty unless the event is a ``push`` to ``main``.  Any other
  expression is rejected.

The lint does not govern the repository secrets a step names.  The CI
mirror publish steps hold repository secrets and, in the workflow as
written, run only on a push to ``main``; ``tests/ci`` checks that.  The
lint and ``tests/ci`` hold these rules only when they run: hk runs the
lint as a local hook, the tests run by hand, and no CI job runs either
yet.

Usage: workflow_lint.py WORKFLOW.yml...  (exit 1 on any problem)
"""

from __future__ import annotations

import sys
from collections.abc import Hashable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final

import yaml

ALLOWED_TRIGGERS: Final = frozenset(
    {"push", "pull_request", "schedule", "workflow_dispatch"}
)
PUBLISH_ENVIRONMENT: Final = "yocto-publish"
# The one accepted way to select the publishing environment from a workflow
# that pull requests can trigger, compared after whitespace is collapsed.
CANONICAL_ENVIRONMENT: Final = (
    "${{ github.event_name == 'push' && github.ref == 'refs/heads/main'"
    " && 'yocto-publish' || '' }}"
)
# Line breaks to PyYAML (YAML 1.1) that a YAML 1.2 reader takes as text.
YAML11_ONLY_BREAKS: Final = ("\x85", "\u2028", "\u2029")
# The largest `on` value or job environment the lint turns into text,
# counted with each alias expanded where it is used.
MAX_EXPANDED_NODES: Final = 1000
# The deepest such value the lint turns into text, so that no repr of it
# can pass the recursion limit of Python 3.10.
MAX_DEPTH: Final = 100
BOUND: Final = f"{MAX_EXPANDED_NODES} nodes or {MAX_DEPTH} levels"


class _UniqueKeyLoader(yaml.SafeLoader):
    """A safe loader that rejects a key a mapping would otherwise hide.

    PyYAML keeps the last of two equal keys, and reads a bare ``on`` as
    True but a quoted ``'on'`` as text, so either form hides one value
    from a lint that reads the other.  It also refuses a merge key,
    which PyYAML would expand here, before any bound the lint sets.
    """

    def flatten_mapping(self, node: yaml.MappingNode) -> None:
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                raise yaml.constructor.ConstructorError(
                    None, None, "found a merge key", key_node.start_mark
                )
        super().flatten_mapping(node)

    def construct_mapping(
        self, node: yaml.MappingNode, deep: bool = False
    ) -> dict[Hashable, Any]:
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise yaml.constructor.ConstructorError(
                None, None, "found a duplicate key", node.start_mark
            )
        if "on" in mapping and True in mapping:
            raise yaml.constructor.ConstructorError(
                None,
                None,
                "found both a quoted 'on' and a bare on (or true) key",
                node.start_mark,
            )
        return mapping


def _triggers(doc: Mapping[object, object]) -> Mapping[str, object]:
    # YAML 1.1 reads a bare `on` key as the boolean True.
    raw = doc.get("on", doc.get(True))
    if isinstance(raw, str):
        return {raw: None}
    if isinstance(raw, list):
        return {str(t): None for t in raw}
    if isinstance(raw, Mapping):
        return {str(k): v for k, v in raw.items()}
    return {}


def _check_push_branches(branches: object) -> list[str]:
    if isinstance(branches, str):
        branches = [branches]
    if not isinstance(branches, list):
        return ["push branches is not a name or a list of names"]
    return [
        f"push runs on branch '{b}'; only main may push-trigger"
        for b in branches
        if b != "main"
    ]


def _check_triggers(triggers: Mapping[str, object]) -> list[str]:
    problems = [
        f"trigger '{name}' is not allowed (only {', '.join(sorted(ALLOWED_TRIGGERS))})"
        for name in triggers
        if name not in ALLOWED_TRIGGERS
    ]
    push = triggers.get("push")
    if isinstance(push, Mapping):
        problems += _check_push_branches(push.get("branches") or [])
        if "branches-ignore" in push:
            problems.append("push uses branches-ignore; list main explicitly")
        if "branches" not in push and "tags" not in push:
            problems.append("push has no branch filter; list main explicitly")
        for key in ("branches", "tags"):
            if key in push and not push[key]:
                problems.append(f"push lists no {key}; an empty list filters nothing")
    elif "push" in triggers:
        problems.append("push has no branch filter; list main explicitly")
    return problems


def _expands_past(value: object, limit: int) -> bool:
    """Whether value holds more than limit nodes with its aliases expanded,
    or more than ``MAX_DEPTH`` levels.

    PyYAML builds an alias as a second reference to one object, so a few
    lines can stand for a structure too large to turn into text.  The
    walk stops at the limit, which also ends it on a recursive alias.
    """
    stack = [(value, 1)]
    seen = 0
    while stack:
        seen += 1
        item, depth = stack.pop()
        if seen > limit or depth > MAX_DEPTH:
            return True
        if isinstance(item, Mapping):
            stack += [(x, depth + 1) for x in (*item.keys(), *item.values())]
        elif isinstance(item, (list, tuple, set)):
            stack += [(x, depth + 1) for x in item]
    return False


def _oversized(doc: Mapping[object, object], jobs: Mapping[object, object]) -> str:
    """The problem line for a value too large to read, or empty."""
    if _expands_past(doc.get("on", doc.get(True)), MAX_EXPANDED_NODES):
        return f"the 'on' value expands past {BOUND}"
    for job_id, job in jobs.items():
        if isinstance(job, Mapping) and _expands_past(
            job.get("environment"), MAX_EXPANDED_NODES
        ):
            return f"job '{job_id}' environment expands past {BOUND}"
    return ""


def _environment_name(job: Mapping[str, object]) -> str:
    env = job.get("environment")
    if isinstance(env, Mapping):
        env = env.get("name")
    return str(env) if env is not None else ""


def _check_scheduled_jobs(jobs: Mapping[str, object]) -> list[str]:
    problems: list[str] = []
    for job_id, job in jobs.items():
        if not isinstance(job, Mapping):
            continue
        if _environment_name(job).strip():
            problems.append(
                f"job '{job_id}' names an environment and the workflow runs on schedule"
            )
        if "uses" in job:
            problems.append(
                f"job '{job_id}' calls a reusable workflow and the workflow"
                " runs on schedule"
            )
    return problems


def _check_jobs(jobs: Mapping[str, object], reachable_from_pr: bool) -> list[str]:
    problems: list[str] = []
    for job_id, job in jobs.items():
        if not isinstance(job, Mapping):
            continue
        name = " ".join(_environment_name(job).split())
        if not reachable_from_pr:
            continue
        if "uses" in job:
            problems.append(
                f"job '{job_id}' calls a reusable workflow and the workflow"
                " runs on pull_request"
            )
        if "${{" in name and name != CANONICAL_ENVIRONMENT:
            problems.append(
                f"job '{job_id}' selects its environment with an expression"
                f" other than the canonical {CANONICAL_ENVIRONMENT}"
            )
            continue
        if PUBLISH_ENVIRONMENT not in name.lower():
            continue
        if "${{" not in name:
            problems.append(
                f"job '{job_id}' names '{PUBLISH_ENVIRONMENT}' outright and the workflow"
                " runs on pull_request"
            )
    return problems


def _yaml_problem(err: yaml.YAMLError) -> str:
    """One line for a file that does not load as one workflow document."""
    mark = getattr(err, "problem_mark", None)
    where = f" at line {mark.line + 1}" if mark is not None else ""
    problem = getattr(err, "problem", None) or type(err).__name__
    return f"does not load as one workflow document{where}: {problem}"


def _load(path: Path) -> tuple[object, str]:
    """The file's one YAML document, or the one problem line that stops it."""
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return None, "is not UTF-8"
    except OSError as err:
        return None, f"cannot be read ({type(err).__name__})"
    breaks = [f"U+{ord(c):04X}" for c in YAML11_ONLY_BREAKS if c in text]
    if breaks:
        return None, (
            f"holds {', '.join(breaks)}, which PyYAML reads as a line break"
            " and a YAML 1.2 reader as text"
        )
    if "\ufeff" in text[1:]:
        return None, "holds U+FEFF after the start, which PyYAML reads as text"
    try:
        return yaml.load(text, Loader=_UniqueKeyLoader), ""
    except yaml.YAMLError as err:
        return None, _yaml_problem(err)
    except RecursionError:
        return None, "does not load as one workflow document: nested too deeply"
    except (ValueError, AttributeError, LookupError, TypeError, OverflowError) as err:
        # A scalar that PyYAML resolves to a type it then cannot build: a
        # date out of range, a decimal integer past the digit limit, or a
        # tag on text that does not fit it (an empty text is an IndexError,
        # a LookupError like KeyError).  The message can quote the file.
        return None, (
            "does not load as one workflow document: holds a value PyYAML"
            f" cannot build ({type(err).__name__})"
        )


def lint_file(path: Path) -> list[str]:
    """Return the problems in one workflow file (empty when it passes)."""
    doc, problem = _load(path)
    if problem:
        return [f"{path}: {problem}"]
    if not isinstance(doc, Mapping):
        return [f"{path}: not a workflow mapping"]
    jobs = doc.get("jobs")
    if not isinstance(jobs, Mapping):
        return [f"{path}: jobs is not a mapping"]
    try:
        oversized = _oversized(doc, jobs)
        if oversized:
            return [f"{path}: {oversized}"]
        triggers = _triggers(doc)
        problems = _check_triggers(triggers)
        if not triggers:
            problems.append("workflow declares no 'on' triggers")
        problems += _check_jobs(jobs, "pull_request" in triggers)
        if "schedule" in triggers:
            problems += _check_scheduled_jobs(jobs)
    except ValueError as err:
        # Turning an integer past Python's digit limit into text raises it.
        kind = type(err).__name__
        return [f"{path}: holds a value the lint cannot turn into text ({kind})"]
    return [f"{path}: {p}" for p in problems]


def main(argv: Sequence[str]) -> int:
    problems = [p for arg in argv for p in lint_file(Path(arg))]
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
