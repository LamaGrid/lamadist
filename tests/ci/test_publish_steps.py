# SPDX-License-Identifier: Apache-2.0
"""Static checks on the CI steps that run the mirror publish script.

The publish step holds the mirror credential and list, and the snapshot
step holds the list.  They must run only tools baked into the builder
image, by absolute path: no mise, no PATH lookup, and no script from the
workspace.  The scan holds:

- each of these steps to an exact shell, an exact command, an exact set
  of keys with exact values (in the text and decoded), and an env of
  exactly its own secrets;
- each of these steps to run the publish.py baked into the image under
  env -i, with an explicit environment whose cache paths are literals
  equal to the workflow's env, and no step to run a publish.py from
  anywhere else;
- each of these steps to hand its secrets to publish.py on standard
  input, from bash's builtin printf, and no part of its run but that
  printf to name a secret, so no command line that the step itself runs
  (env's or python's) carries one; the runner's own hook wrapper is out
  of its reach;
- every other place to no publish secret, in any letter case, except a
  presence test, and every expression of every workflow (each ``${{ }}``,
  each if value, and the whole of any key or value that holds ``${{``,
  so a ``}}`` in a string literal cannot end the scan early) to reach
  secrets only as ``secrets.NAME``, with no ``secrets: inherit``, in the
  workflow text and in its YAML-decoded keys and values, so an escape in
  a quoted scalar cannot hide a name;
- each workflow's decoded job names to be the ones its line reader
  finds, so no job hides from the text checks on a quoted or commented
  key line;
- each of these steps to run only on a push to main, so a pull request
  or dispatch run of the workflow as written skips them, and they never
  receive the publish secrets there;
- each job that publishes to a task isolation check before its publish
  step, run unless the job was cancelled, with its whole key set pinned
  (name, id, if, and run, and nothing else, in the text and decoded),
  and each publish step to run only when that check succeeded;
- each job that publishes to the step order snapshot, Build, isolation
  check, publish, to the builder image, and to no defaults, at job or
  workflow level;
- each job that publishes to exactly the builder image, with no
  container options;
- each job that publishes to compile locally on every run outside a
  pull request, a push to main included: its step named Build pins
  LAMADIST_ICECC_LOCAL_ONLY in its env, and its decoded run is main's
  build command (only the BSP, the CI flags, and ``--icecc`` vary); in
  its other steps, no run text names build and either mise or the task
  directory, a decoded run line names mise or the task directory only
  to start ovmf-vars or test by name, a run line that starts the build
  task with ``--icecc``, ``--icecc=VALUE``, ``-I``, or a usage_icecc
  value in the env needs the pin too, and no run names
  LAMADIST_ICECC_LOCAL_ONLY or usage_icecc, in the text or decoded.

The scan checks the workflow as written and does not prove that a
hostile edit cannot slip past it; the lint and review carry the rest.

env -i, the literal cache paths, and GitHub's own GITHUB_* values keep
any variable but the step's own secrets that an earlier step appends to
GITHUB_ENV out of publish.py and rclone, if a GITHUB_ENV line cannot
overwrite those values: GitHub documents its default variables as not
overwritable, and whether that covers a GITHUB_ENV line here was not
checked.  The step's own bash and env start with that environment.
The allowlist reads the workflow text; the decoded scan needs PyYAML,
from the hashed test requirements, and fails rather than skips in CI
without it.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, TypeGuard

import pytest

try:
    import yaml
except ModuleNotFoundError:
    yaml = None

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
CI_NAME = "ci.yml"
# Any step that names the publish script is a publish step.
SCRIPT = "publish.py"
# Where the builder image installs it, root-owned and read-only to the build.
BAKED = "/usr/local/lib/lamadist/publish.py"
SOURCE = ROOT / "container" / "publish" / "publish.py"
SHELL = "/usr/bin/bash --noprofile --norc -p -eo pipefail {0}"
# The four publish steps set it, and the shell mutations change only those
# steps, so a change to another job's shell line leaves them as they are.
PUBLISH_STEPS = 4
SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
STATE = '"${RUNNER_TEMP}/publish/state.json"'
# The cache paths go to python as literals, equal to the workflow's env, so
# no variable that build code can change (a GITHUB_ENV line) sets them.
CACHE_PATHS = {
    "SSTATE_DIR": "/__w/_sstate",
    "DL_DIR": "/__w/_downloads",
    "BUILDSTATS_BASE": "/__w/_buildstats",
}
# GitHub's own variables, expanded by the step's bash.  GitHub documents its
# default variables as not overwritable; whether that covers a GITHUB_ENV
# line here was not checked.
GITHUB_VARS = {
    "snapshot": ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB"),
    "publish": (
        "GITHUB_RUN_ID",
        "GITHUB_RUN_ATTEMPT",
        "GITHUB_JOB",
        "GITHUB_EVENT_NAME",
        "GITHUB_STEP_SUMMARY",
    ),
}
# The step's secrets, as NUL-terminated NAME=VALUE records on python's
# standard input.  printf is bash's builtin, so no process that the step
# starts carries them in its command line.
PRINTF = "builtin printf '%s\\0'"
STDIN_FLAG = "--secrets-stdin"


def command(action: str) -> list[str]:
    """The lines of a step's folded run block."""
    return [
        PRINTF,
        *(f'"{key}=${{{key}}}"' for key in SECRETS[action]),
        f"| /usr/bin/env -i PATH={SYSTEM_PATH}",
        *(f'{key}="${{{key}}}"' for key in GITHUB_VARS[action]),
        *(f"{key}={value}" for key, value in CACHE_PATHS.items()),
        f"/usr/bin/python3 -I {BAKED} {action} {STDIN_FLAG}",
        f"--state {STATE}",
    ]


# Any mention of the publish secrets (the secret name, an env name).  Outside
# the four publish steps, the scan still lets a presence test
# (``secrets.NAME != ''``) mention one, but no step of the workflows has one:
# the build compiles locally by main's expression, with no presence test.
# Secret names are case-insensitive in expressions, so every scan is too.
CREDENTIAL = re.compile(r"LAMADIST_PUBLISH", re.IGNORECASE)
PRESENCE = re.compile(
    r"secrets\.LAMADIST_PUBLISH\w*\s*[!=]=\s*''(?=[^'])", re.IGNORECASE
)
# An allowlist for reaching secrets: in every expression (each ``${{ }}``,
# and each if value whole), every ``secrets`` token must be ``secrets.NAME``.
# The context itself, in any wrapping (``toJSON((secrets))``, ``(secrets)[x]``,
# ``secrets.*``, ``true && secrets``), fails.  Handing every secret to a
# called workflow (``secrets: inherit``) is a key, read apart.
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
OPENER = "${{"
IF_VALUE = re.compile(r"^\s*(?:- )?if:\s*(.+?)\s*$")
SECRETS_TOKEN = re.compile(r"(?<![\w.-])secrets(?![\w-])", re.IGNORECASE)
SECRET_BY_NAME = re.compile(r"\.[A-Za-z_][A-Za-z0-9_]*")
INHERIT = re.compile(r"^\s*secrets:\s*inherit\b", re.IGNORECASE)
MISE_CALL = re.compile(r"(^|[\s;&|(`$])mise(\s|$)")
STEP_NAMES = {"Publish snapshot": "snapshot", "Publish to mirrors": "publish"}
MIRRORS = "LAMADIST_PUBLISH_MIRRORS"
SECRETS = {
    "snapshot": (MIRRORS,),
    "publish": (MIRRORS, "LAMADIST_PUBLISH_USER", "LAMADIST_PUBLISH_PASSWORD"),
}
ISOLATION_STEP = "Check task network isolation"
ISOLATION_ID = "isolation"
# The check runs after a failed build too, so its outcome is 'skipped' only
# when the job was cancelled, and a skipped check never lets publish run.
ISOLATION_IF = "${{ !cancelled() }}"
ISOLATION_RUN = "python3 .mise/lib/check-task-isolation.py ext/bitbake/lib"
# The isolation check's whole step: any other key (a shell, a working
# directory, an env, continue-on-error) could let it succeed unrun.
ISOLATION = {
    "name": ISOLATION_STEP,
    "id": ISOLATION_ID,
    "if": ISOLATION_IF,
    "run": ISOLATION_RUN,
}
# Only a push to main publishes: a pull request or dispatch run of this
# workflow skips both steps, so they never receive the publish secrets there.
MAIN_PUSH = "github.event_name == 'push' && github.ref == 'refs/heads/main'"
SNAPSHOT_IF = f"${{{{ {MAIN_PUSH} }}}}"
# The publish step runs on success and on a build failure, never after a
# cancellation, and only when the job's task isolation check succeeded.
PUBLISH_IF = (
    f"${{{{ !cancelled() && steps.{ISOLATION_ID}.outcome == 'success'"
    f" && {MAIN_PUSH} }}}}"
)
# The publish if without its isolation term.
SHORT_IF = f"${{{{ !cancelled() && {MAIN_PUSH} }}}}"
# Every key of each step, with its exact value; env and run are checked apart.
FIELDS = {
    "snapshot": {
        "name": "Publish snapshot",
        "if": SNAPSHOT_IF,
        "continue-on-error": "true",
        "timeout-minutes": "15",
    },
    "publish": {
        "name": "Publish to mirrors",
        "continue-on-error": "true",
        "timeout-minutes": "35",
    },
}
COMMON_KEYS = {"shell", "run", "env"}
# A publishing job's steps, in the order they must run: the snapshot before
# the build, the isolation check after it, and publish last.
STEP_ORDER = ("Publish snapshot", "Build", ISOLATION_STEP, "Publish to mirrors")
# The image of each publishing job: the steps trust the tools baked in it.
IMAGE = "registry.local/lamagrid/lamadist-builder:latest"
# How a run line starts the build task, and the task's icecc option, long or
# short (.mise/tasks/build), alone or in a cluster of short options.
BUILD_TASK = re.compile(r"\bmise\s+run\s+build\b|\.mise/tasks/build\b")
# A run names the build task when it names build and either mise or the
# task directory: only the step named Build may.
NAMES_MISE = re.compile(r"(?<![\w-])mise(?![\w-])|\.mise/tasks\b", re.IGNORECASE)
NAMES_BUILD = re.compile(r"build", re.IGNORECASE)
ICECC_OPTION = re.compile(r"--icecc(=.*)?|-[A-Za-z]*I[A-Za-z]*")
# A build that can publish (a push to main) compiles locally: every build
# outside a pull request does.
LOCAL_ONLY = "${{ github.event_name != 'pull_request' && '1' || '' }}"


def _strip(text: str) -> list[str]:
    """Return the workflow lines without whole-line comments."""
    return [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]


def _jobs(lines: list[str]) -> dict[str, list[str]]:
    jobs: dict[str, list[str]] = {}
    current: list[str] | None = None
    in_jobs = False
    for line in lines:
        if re.match(r"^jobs:\s*$", line):
            in_jobs = True
        elif in_jobs and (m := re.match(r"^  ([\w-]+):\s*$", line)):
            current = jobs.setdefault(m.group(1), [])
        elif in_jobs and re.match(r"^\S", line):
            in_jobs = False
            current = None
        if in_jobs and current is not None:
            current.append(line)
    return jobs


def _steps(job: list[str]) -> list[list[str]]:
    steps: list[list[str]] = []
    for line in job:
        if re.match(r"^      - ", line):
            steps.append([])
        if steps:
            steps[-1].append(line)
    return steps


def _run_lines(lines: list[str]) -> list[str]:
    """Return the shell text of every run: key, inline or block."""
    out: list[str] = []
    for i, line in enumerate(lines):
        m = re.match(r"^\s*(?:- )?run:\s*(.*)$", line)
        if not m:
            continue
        if m.group(1) and m.group(1) not in ("|", ">", "|-", ">-"):
            out.append(m.group(1).strip())
            continue
        indent = len(line) - len(line.lstrip())
        for body in lines[i + 1 :]:
            if body.strip() and len(body) - len(body.lstrip()) <= indent:
                break
            if body.strip():
                out.append(body.strip())
    return out


def _values(lines: list[str], key: str) -> list[str]:
    pattern = re.compile(rf"^\s*(?:- )?{key}:\s*(.*?)\s*(?:\s#.*)?$")
    return [m.group(1) for ln in lines if (m := pattern.match(ln))]


def _step_spans(lines: list[str]) -> list[range]:
    """Return the line indexes of every step of every job."""
    spans: list[range] = []
    start: int | None = None
    for i, line in enumerate(lines):
        if start is not None and (
            re.match(r"^      - ", line)
            or (line.strip() and re.match(r"^ {0,5}\S", line))
        ):
            spans.append(range(start, i))
            start = None
        if start is None and re.match(r"^      - ", line):
            start = i
    if start is not None:
        spans.append(range(start, len(lines)))
    return spans


def _sweeps_secrets(expression: str) -> bool:
    """Whether an expression reaches the secrets other than as ``secrets.NAME``."""
    return any(
        SECRET_BY_NAME.match(expression, token.end()) is None
        for token in SECRETS_TOKEN.finditer(expression)
    )


def _text_expressions(lines: list[str]) -> Iterator[tuple[int, str]]:
    """Every expression in the text, every if value, and every line that holds
    an expression opener, whole, with its line number.

    A ``}}`` inside a string literal (``'}}'``) does not end an expression,
    so the whole line is swept as well as each match.
    """
    text = "\n".join(lines)
    for match in EXPRESSION.finditer(text):
        yield text.count("\n", 0, match.start()) + 1, match.group(1)
    for i, line in enumerate(lines):
        if match := IF_VALUE.match(line):
            yield i + 1, match.group(1)
        if OPENER in line:
            yield i + 1, line


def _secret_violations(lines: list[str]) -> list[str]:
    """Find secrets mentioned or swept up outside the publish steps."""
    found = [
        f"line {n}: every secret reachable: {expression.strip()}"
        for n, expression in _text_expressions(lines)
        if _sweeps_secrets(expression)
    ]
    spans = _step_spans(lines)
    allowed: set[int] = set()
    for span in spans:
        if SCRIPT in "\n".join(lines[i] for i in span):
            allowed.update(span)
    in_step = {i for span in spans for i in span}
    for i, line in enumerate(lines):
        if INHERIT.search(line):
            found.append(f"line {i + 1}: every secret reachable: {line.strip()}")
        if i in allowed:
            continue
        rest = PRESENCE.sub("", line) if i in in_step else line
        if CREDENTIAL.search(rest):
            found.append(f"line {i + 1}: a publish secret outside a publish step")
    return found


def _yaml() -> Any:
    if yaml is None:
        if os.environ.get("CI"):
            pytest.fail("needs PyYAML: a CI run that cannot decode the workflow fails")
        pytest.skip("needs PyYAML")
    return yaml


def _decoded(node: object) -> Iterator[str]:
    """Every key and string value of a decoded YAML node, escapes resolved."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield str(key)
            yield from _decoded(value)
    elif isinstance(node, list):
        for item in node:
            yield from _decoded(item)
    elif isinstance(node, str):
        yield node


def _decoded_run(action: str) -> str:
    """A publish step's run, as YAML decodes it: the folded lines, joined."""
    return " ".join(command(action))


def _as_text(value: object) -> str:
    """A decoded scalar as the workflow text spells it (``true``, ``15``)."""
    return str(value).lower() if isinstance(value, bool) else str(value)


def _is_publish_step(step: object) -> TypeGuard[dict[Any, Any]]:
    """Whether a decoded step is exactly a publish step: its whole key set,
    and its name, if, shell, continue-on-error, timeout-minutes, run, and
    env.

    The step is compared decoded, so a quoted key that the text scan cannot
    read (``"working-directory"``) makes the step an ordinary one, as does
    any other value in a step of a job that the line reader cannot see.
    """
    if not isinstance(step, dict):
        return False
    action = STEP_NAMES.get(str(step.get("name")))
    if action is None:
        return False
    keys = (
        set(FIELDS[action]) | COMMON_KEYS | ({"if"} if action == "publish" else set())
    )
    values = {**FIELDS[action], "shell": SHELL}
    if action == "publish":
        values["if"] = PUBLISH_IF
    env = {k: f"${{{{ secrets.{k} }}}}" for k in SECRETS[action]}
    return (
        set(step) == keys
        and all(_as_text(step.get(k)) == v for k, v in values.items())
        and step.get("run") == _decoded_run(action)
        and step.get("env") == env
    )


def _decoded_expressions(node: object, key: object = None) -> Iterator[str]:
    """Every expression in a decoded node's keys and values, every if value,
    and every key or value that holds an expression opener, whole."""
    if isinstance(node, dict):
        for k, value in node.items():
            yield from EXPRESSION.findall(str(k))
            if OPENER in str(k):
                yield str(k)
            yield from _decoded_expressions(value, k)
    elif isinstance(node, list):
        for item in node:
            yield from _decoded_expressions(item)
    elif isinstance(node, str):
        yield from EXPRESSION.findall(node)
        if key == "if" or OPENER in node:
            yield node


def _decoded_hits(node: object, where: str, presence_ok: bool) -> list[str]:
    found = []
    if any(_sweeps_secrets(e) for e in _decoded_expressions(node)):
        found.append(f"{where}: every secret reachable (decoded)")
    for text in _decoded(node):
        if CREDENTIAL.search(PRESENCE.sub("", text) if presence_ok else text):
            found.append(f"{where}: a publish secret outside a publish step (decoded)")
    return found


def _decoded_violations(doc: object) -> list[str]:
    """The secret scan over the decoded workflow: keys and values, escapes resolved.

    Only a step whose decoded key set, name, run, and env are exactly a
    publish step's may name the secrets in its run and env; a presence
    test is allowed in any step.
    """
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    if not isinstance(doc, dict) or not isinstance(jobs, dict):
        return _decoded_hits(doc, "workflow", False)
    found = _decoded_hits(
        {k: v for k, v in doc.items() if k != "jobs"}, "workflow", False
    )
    for name, job in jobs.items():
        found += _decoded_job_violations(f"job {name}", job)
    return found + _defaults_violations(doc, jobs)


def _defaults_violations(doc: dict[Any, Any], jobs: dict[Any, Any]) -> list[str]:
    """Reject defaults over a job that publishes, at job or workflow level.

    A default working directory would move the publish steps off the
    workspace, where publish.py reads the build name, so this job's
    buildstats would silently go unpublished.
    """
    publishing = [
        name
        for name, job in jobs.items()
        if isinstance(job, dict) and any(SCRIPT in text for text in _decoded(job))
    ]
    found = [
        f"job {name}: defaults in a publishing job"
        for name in publishing
        if "defaults" in jobs[name]
    ]
    if publishing and "defaults" in doc:
        found.append("workflow: defaults in a workflow with a publishing job")
    return found


def _decoded_job_violations(where: str, job: object) -> list[str]:
    if not isinstance(job, dict) or not isinstance(job.get("steps", []), list):
        return _decoded_hits(job, where, False)
    found = []
    if str(job.get("secrets", "")).lower() == "inherit":
        found.append(f"{where}: every secret reachable (decoded)")
    found += _decoded_hits({k: v for k, v in job.items() if k != "steps"}, where, False)
    for step in job.get("steps", []):
        scanned = (
            {k: v for k, v in step.items() if k not in ("run", "env")}
            if _is_publish_step(step)
            else step
        )
        found += _decoded_hits(scanned, f"{where} step", True)
    return found


def _publish_steps(job: list[str]) -> list[list[str]]:
    return [s for s in _steps(job) if SCRIPT in "\n".join(s)]


def _workspace_script_violations(lines: list[str]) -> list[str]:
    """Find a run that names a publish.py other than the baked one."""
    return [
        f"runs a publish.py other than {BAKED}: {word}"
        for run in _run_lines(lines)
        for word in run.split()
        if SCRIPT in word and word.strip("'\"") != BAKED
    ]


def _fields(step: list[str]) -> dict[str, str]:
    """The step's own keys and their inline values (a block value reads as is)."""
    pattern = re.compile(r"^      (?:- |  )([\w-]+):\s*(.*?)\s*$")
    return {m.group(1): m.group(2) for ln in step if (m := pattern.match(ln))}


def _env(step: list[str]) -> dict[str, str]:
    """The step's env, each value with its continuation lines joined."""
    env: dict[str, str] = {}
    key = None
    inside = False
    for line in step:
        if re.match(r"^      (?:- |  )env:\s*$", line):
            inside = True
            continue
        if not inside:
            continue
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        if indent <= 8:
            break
        if indent == 10 and (m := re.match(r"^\s*([\w-]+):\s*(.*?)\s*$", line)):
            key = m.group(1)
            env[key] = m.group(2)
        elif key is not None:
            env[key] = f"{env[key]} {line.strip()}".strip()
    return {k: " ".join(v.removeprefix(">-").split()) for k, v in env.items()}


# A secret in a run: its name, or a secrets expression.
SECRET_TEXT = re.compile(r"LAMADIST_PUBLISH|\$\{\{\s*secrets\b", re.IGNORECASE)


def _argv_violations(run: list[str]) -> list[str]:
    """Find a secret on a command line: anywhere in a run but bash's printf.

    The folded run is one command line.  Each part of its pipeline but the
    builtin printf starts a process (env, then python), so a secret named or
    expanded there would be in that process's argv.
    """
    parts = re.split(r"(?<!\|)\|(?!\|)", " ".join(run))
    return [
        f"puts a secret on a command line: {part.split()[0]}"
        for part in parts
        if part.split()
        and not part.strip().startswith("builtin printf ")
        and SECRET_TEXT.search(part)
    ]


def _step_violations(name: str, step: list[str]) -> list[str]:
    found: list[str] = []
    text = "\n".join(step)
    action = next((a for n, a in STEP_NAMES.items() if f"name: {n}" in text), None)
    if action is None:
        return [f"{name}: a publish step has an unexpected name"]
    if _values(step, "shell") != [SHELL]:
        found.append(f"{name}: {action} step shell is not the pinned shell")
    if _values(step, "run") != [">-"] or _run_lines(step) != command(action):
        found.append(f"{name}: {action} step run is not the pinned command")
    if [r for r in _run_lines(step) if MISE_CALL.search(r)]:
        found.append(f"{name}: {action} step runs mise")
    found += [f"{name}: {action} step {v}" for v in _argv_violations(_run_lines(step))]
    fields = _fields(step)
    wanted = FIELDS[action]
    allowed = set(wanted) | COMMON_KEYS | ({"if"} if action == "publish" else set())
    if set(fields) - allowed:
        found.append(f"{name}: {action} step has keys {sorted(set(fields) - allowed)}")
    found += [
        f"{name}: {action} step {key} is not {value}"
        for key, value in wanted.items()
        if fields.get(key) != value
    ]
    env = {k: f"${{{{ secrets.{k} }}}}" for k in SECRETS[action]}
    if _env(step) != env:
        found.append(f"{name}: {action} step env is not exactly its secrets")
    return found


def _named(steps: list[list[str]], step_name: str) -> int | None:
    return next(
        (i for i, s in enumerate(steps) if f"name: {step_name}" in "\n".join(s)), None
    )


def _isolation_violations(name: str, steps: list[list[str]], publish: int) -> list[str]:
    """The job's isolation check: present, pinned, and before its publish step."""
    isolation = _named(steps, ISOLATION_STEP)
    if isolation is None:
        return [f"{name}: a publishing job has no {ISOLATION_STEP} step"]
    fields = _fields(steps[isolation])
    found = [
        f"{name}: the isolation check's {key} is not {value}"
        for key, value in ISOLATION.items()
        if key != "name" and fields.get(key) != value
    ]
    if set(fields) != set(ISOLATION):
        found.append(f"{name}: the isolation check's keys are not {sorted(ISOLATION)}")
    if isolation > publish:
        found.append(f"{name}: the isolation check must run before the publish step")
    return found


def _order_violations(name: str, steps: list[list[str]]) -> list[str]:
    """Each of STEP_ORDER present once, by exact name, and in that order."""
    found: list[str] = []
    at: list[int] = []
    for step_name in STEP_ORDER:
        hits = [i for i, s in enumerate(steps) if _fields(s).get("name") == step_name]
        if len(hits) != 1:
            found.append(f"{name}: a publishing job needs one {step_name} step")
            return found
        at += hits
    for k in range(len(STEP_ORDER) - 1):
        if at[k] > at[k + 1]:
            found.append(
                f"{name}: the {STEP_ORDER[k]} step must run before"
                f" the {STEP_ORDER[k + 1]} step"
            )
    return found


def _job_image(job: list[str]) -> str | None:
    """The job's container image: ``container: X`` or ``container:`` with ``image:``."""
    inside = False
    for line in job:
        if m := re.match(r"^    container:\s*(.*?)\s*$", line):
            if m.group(1):
                return m.group(1)
            inside = True
        elif inside and (m := re.match(r"^      image:\s*(.*?)\s*$", line)):
            return m.group(1)
        elif inside and re.match(r"^ {0,4}\S", line):
            inside = False
    return None


# mise hands a task its flags as usage_* variables, so a step env that sets
# this one may enable icecc with no option on the command line.  Any value
# but these counts as true.
USAGE_ICECC = "usage_icecc"
NOT_TRUE = frozenset({"", "0", "false", "no", "off"})


# A run in a publishing job may not name these: it could unset or reassign
# the local-only switch, or set the usage variable, out of the env's sight.
ICECC_VARIABLES = re.compile(r"LAMADIST_ICECC_LOCAL_ONLY|usage_icecc", re.IGNORECASE)
# The decoded run of a publishing job's Build step: main's build line, with
# only the BSP, the CI flags, and --icecc varying, alone or in main's release
# test.  Any other line (env -i, unset, export, a prefix assignment) fails.
BUILD_LINE = re.compile(
    r"mise run build --bsp [\w-]+ --ci(?: --release| --qa(?: --include-scans)?)?"
    r"(?: --icecc)?"
)
# A Build step's decoded keys: a shell, a uses, or any other key could run
# the build some other way.
BUILD_STEP_KEYS = frozenset({"name", "run", "env"})
BUILD_CONTROL = frozenset(
    {'if [ "${{ inputs.release }}" = "true" ]; then', "else", "fi"}
)
# The tasks of main's workflow that a publishing job's other steps start,
# each by its literal name.
OTHER_TASKS = ("ovmf-vars", "test")
OTHER_TASK_LINE = re.compile(rf"mise run (?:{'|'.join(OTHER_TASKS)})(?: [\w.=-]+)*")


def _enables_icecc(step: list[str], inherited: dict[str, str]) -> bool:
    """Whether the step starts the build task with icecc.

    By the option on a run line (``--icecc``, ``--icecc=VALUE``, or ``-I``),
    or by the usage variable that mise derives from it, set in the step's
    env, or in ``inherited`` (the job's and the workflow's env), in any
    letter case, to any value but an empty or false one.
    """
    builds = [r for r in _run_lines(step) if BUILD_TASK.search(r)]
    by_option = any(ICECC_OPTION.fullmatch(t) for r in builds for t in r.split())
    by_env = any(
        key.lower() == USAGE_ICECC and value.strip("'\"").lower() not in NOT_TRUE
        for key, value in [*_env(step).items(), *inherited.items()]
    )
    return bool(builds) and (by_option or by_env)


def _inherited_env(doc: object, name: str) -> dict[str, str]:
    """The workflow's env and one job's env, decoded, as text."""
    env: dict[str, str] = {}
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    job = jobs.get(name) if isinstance(jobs, dict) else None
    for level in (
        doc.get("env") if isinstance(doc, dict) else None,
        job.get("env") if isinstance(job, dict) else None,
    ):
        if isinstance(level, dict):
            env.update({str(k): str(v) for k, v in level.items()})
    return env


def _decoded_isolation_violations(name: str, doc: object) -> list[str]:
    """Each decoded isolation check of one job must be exactly the pinned step.

    The text scan cannot read a quoted key (``"shell":``); the decoded step
    shows it.
    """
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    job = jobs.get(name) if isinstance(jobs, dict) else None
    steps = job.get("steps") if isinstance(job, dict) else None
    if not isinstance(steps, list):
        return []
    if any(
        isinstance(s, dict) and s.get("name") == ISOLATION_STEP and s != ISOLATION
        for s in steps
    ):
        return [f"{name}: the decoded isolation check is not exactly {ISOLATION}"]
    return []


def _container(doc: object, name: str) -> object:
    """One job's decoded container: an image name, or a mapping."""
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    job = jobs.get(name) if isinstance(jobs, dict) else None
    return job.get("container") if isinstance(job, dict) else None


def _job_violations(name: str, job: list[str], doc: object) -> list[str]:
    """Order and gating of a publishing job's steps, its image, and compile mode."""
    found: list[str] = []
    steps = _steps(job)
    publish = _named(steps, "Publish to mirrors")
    if publish is None:
        return found
    if _fields(steps[publish]).get("if") != PUBLISH_IF:
        found.append(f"{name}: the publish step's if is not {PUBLISH_IF}")
    found += _isolation_violations(name, steps, publish)
    found += _decoded_isolation_violations(name, doc)
    found += _order_violations(name, steps)
    if _job_image(job) != IMAGE:
        found.append(f"{name}: a publishing job's image is not {IMAGE}")
    # The image alone: options (a volume, a user) would change what the
    # steps run on.
    if _container(doc, name) not in (IMAGE, {"image": IMAGE}):
        found.append(
            f"{name}: a publishing job's container is not exactly the builder image"
        )
    return found + _compile_mode_violations(name, steps, doc)


def _compile_mode_violations(
    name: str, steps: list[list[str]], doc: object
) -> list[str]:
    """Local compiles in a publishing job.

    The step named Build pins the local-only switch whether or not the
    scan sees icecc enabled, since a run can start the build task in forms
    the scan does not read (``mise r build``, an option on a continuation
    line).  No other step's run text may name build and either mise or the
    task directory.  A run line that starts the task with icecc needs the
    switch too.
    """
    found: list[str] = []
    if any(
        _env(s).get("LAMADIST_ICECC_LOCAL_ONLY") != LOCAL_ONLY
        for s in steps
        if _fields(s).get("name") == "Build"
    ):
        found.append(
            f"{name}: a publishing job's Build step does not pin"
            f" LAMADIST_ICECC_LOCAL_ONLY to {LOCAL_ONLY}"
        )
    inherited = _inherited_env(doc, name)
    for step in steps:
        run = "\n".join(_run_lines(step))
        if (
            _fields(step).get("name") != "Build"
            and NAMES_BUILD.search(run)
            and NAMES_MISE.search(run)
        ):
            found.append(f"{name}: a step other than Build names the build task")
        icecc = _enables_icecc(step, inherited)
        if icecc and _env(step).get("LAMADIST_ICECC_LOCAL_ONLY") != LOCAL_ONLY:
            found.append(f"{name}: a publishing build enables icecc without local-only")
        if any(ICECC_VARIABLES.search(r) for r in _run_lines(step)):
            found.append(f"{name}: a run in a publishing job names an icecc variable")
    return found + _decoded_compile_violations(name, doc)


def _run_text_lines(run: object) -> list[str]:
    """A decoded run's lines as bash splits them, without their indent."""
    return [ln.strip(" \t") for ln in str(run).split("\n") if ln.strip(" \t")]


def _decoded_compile_violations(name: str, doc: object) -> list[str]:
    """The compile rule over each decoded run of one publishing job.

    A block line that starts with ``#`` is run text, though the text scan
    drops it.  The Build step's decoded run must be main's build command,
    and in every other step but the pinned ones, a line that names mise or
    the task directory must start an allowed task by its literal name.
    """
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    job = jobs.get(name) if isinstance(jobs, dict) else None
    steps = job.get("steps") if isinstance(job, dict) else None
    found: list[str] = []
    for step in steps if isinstance(steps, list) else []:
        if not isinstance(step, dict) or _is_publish_step(step) or step == ISOLATION:
            continue
        lines = _run_text_lines(step.get("run", ""))
        if step.get("name") == "Build":
            if set(step) != BUILD_STEP_KEYS:
                found.append(
                    f"{name}: the decoded Build step's keys are not exactly"
                    f" {', '.join(sorted(BUILD_STEP_KEYS))}"
                )
            if not any(BUILD_LINE.fullmatch(ln) for ln in lines) or not all(
                BUILD_LINE.fullmatch(ln) or ln in BUILD_CONTROL for ln in lines
            ):
                found.append(
                    f"{name}: the decoded Build run is not main's build command"
                )
            continue
        if any(
            NAMES_MISE.search(ln) and not OTHER_TASK_LINE.fullmatch(ln) for ln in lines
        ):
            found.append(
                f"{name}: a step other than Build names mise or the task directory"
                f" other than to run {', '.join(OTHER_TASKS)}"
            )
        if any(ICECC_VARIABLES.search(ln) for ln in lines):
            found.append(f"{name}: a run in a publishing job names an icecc variable")
    return found


def _job_name_violations(doc: object, lines: list[str]) -> list[str]:
    """The decoded job names must be the ones the line reader finds.

    The line reader reads a job only from an unquoted key line with no
    comment, so a job on any other key line would escape every text check.
    """
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    decoded = {str(k) for k in jobs} if isinstance(jobs, dict) else set()
    unread = sorted(decoded ^ set(_jobs(lines)))
    return [f"job names the line reader does not read: {unread}"] if unread else []


def violations(workflows: Path) -> list[str]:
    """Scan every workflow file in a directory."""
    found: list[str] = []
    count = 0
    files = [*workflows.glob("*.yml"), *workflows.glob("*.yaml")]
    yaml = _yaml()
    for path in sorted(files):
        lines = _strip(path.read_text())
        found += [f"{path.name} {v}" for v in _secret_violations(lines)]
        doc = yaml.safe_load(path.read_text())
        found += [f"{path.name} {v}" for v in _decoded_violations(doc)]
        found += [f"{path.name} {v}" for v in _job_name_violations(doc, lines)]
        found += [f"{path.name} {v}" for v in _workspace_script_violations(lines)]
        for name, job in _jobs(lines).items():
            publish = _publish_steps(job)
            count += len(publish)
            for step in publish:
                found += _step_violations(name, step)
            found += _job_violations(name, job, doc)
    if count != 4:
        found.append(f"expected four publish steps, found {count}")
    return found


def _replace(old: str, new: str, count: int = 1) -> Callable[[str], str]:
    def mutate(text: str) -> str:
        assert text.count(old) == count, old
        return text.replace(old, new)

    return mutate


RUN_PYTHON = f"          /usr/bin/python3 -I {BAKED}"
PASSWORD_ENV = (
    "          LAMADIST_PUBLISH_PASSWORD: ${{ secrets.LAMADIST_PUBLISH_PASSWORD }}"
)
# The x86_64 job's pull request build line.
X86_64_BUILD = (
    "            mise run build --bsp x86_64 --ci --qa --include-scans --icecc\n"
)
MUTATIONS: dict[str, Callable[[str], str]] = {
    "mise_exec_publish": _replace(
        f"{RUN_PYTHON} publish", f"          mise exec -- python3 -I {BAKED} publish", 2
    ),
    "python_relative": _replace(
        f"{RUN_PYTHON} snapshot", f"          python3 -I {BAKED} snapshot", 2
    ),
    "python_without_isolation": _replace(
        f"{RUN_PYTHON} publish", f"          /usr/bin/python3 {BAKED} publish", 2
    ),
    # The script from the checkout, or the environment not cleared.
    "script_from_checkout": _replace(BAKED, "container/publish/publish.py", 4),
    "script_from_workspace_path": _replace(
        BAKED, "${GITHUB_WORKSPACE}/container/publish/publish.py", 4
    ),
    "script_from_old_path": _replace(BAKED, ".mise/lib/publish.py", 4),
    "env_not_cleared": _replace("/usr/bin/env -i PATH=", "/usr/bin/env PATH=", 4),
    "env_relative": _replace("/usr/bin/env -i PATH=", "env -i PATH=", 4),
    "path_inherited": _replace(f"PATH={SYSTEM_PATH}", 'PATH="${PATH}"', 4),
    "extra_variable_passed": _replace(
        '          GITHUB_JOB="${GITHUB_JOB}"\n',
        '          GITHUB_JOB="${GITHUB_JOB}"\n          LD_PRELOAD="${LD_PRELOAD}"\n',
        4,
    ),
    # The cache paths from a variable that GITHUB_ENV can set.
    "cache_path_from_a_variable": _replace(
        "          SSTATE_DIR=/__w/_sstate\n",
        '          SSTATE_DIR="${SSTATE_DIR}"\n',
        4,
    ),
    "home_passed": _replace(
        f"          | /usr/bin/env -i PATH={SYSTEM_PATH}\n",
        f'          | /usr/bin/env -i PATH={SYSTEM_PATH}\n          HOME="${{HOME}}"\n',
        4,
    ),
    # A secret on a command line, or not on standard input.
    "password_on_env_argv": _replace(
        f"          | /usr/bin/env -i PATH={SYSTEM_PATH}\n          GITHUB_RUN_ID",
        f"          | /usr/bin/env -i PATH={SYSTEM_PATH}\n"
        '          LAMADIST_PUBLISH_PASSWORD="${LAMADIST_PUBLISH_PASSWORD}"\n'
        "          GITHUB_RUN_ID",
        4,
    ),
    "secret_expression_on_python_argv": _replace(
        f" {STDIN_FLAG}\n",
        f" {STDIN_FLAG} ${{{{ secrets.LAMADIST_PUBLISH_USER }}}}\n",
        4,
    ),
    "printf_not_the_builtin": _replace(PRINTF, "/usr/bin/printf '%s\\0'", 4),
    "stdin_flag_dropped": _replace(f" {STDIN_FLAG}\n", "\n", 4),
    "state_outside_its_directory": _replace(
        "/publish/state.json", "/publish-state.json", 4
    ),
    "run_not_folded": _replace(
        f"        run: >-\n          {PRINTF}",
        f"        run: |\n          {PRINTF}",
        4,
    ),
    "shell_dropped": lambda text: _in_publish_steps(
        text, f"        shell: {SHELL}\n", ""
    ),
    "shell_relative": lambda text: _in_publish_steps(
        text, SHELL, "bash -eo pipefail {0}"
    ),
    "shell_without_p": lambda text: _in_publish_steps(text, " -p -eo", " -eo"),
    "other_script": _replace(
        f"--state {STATE}\n", f"--state {STATE} && /bin/true\n", 4
    ),
    # A publishing build that compiles remotely.  The qemuarm64 mutations
    # that enable icecc also delete that job's local-only switch.
    "local_only_reverted": _replace(
        LOCAL_ONLY, "${{ github.event_name == 'workflow_dispatch' && '1' || '' }}", 2
    ),
    "icecc_on_qemuarm64": lambda text: _replace(
        "run: mise run build --bsp qemuarm64 --ci --qa\n",
        "run: mise run build --bsp qemuarm64 --ci --qa --icecc\n",
    )(_drop_local_only(text, "build-qemuarm64")),
    # Keys and env of the publish steps.
    "extra_env": _replace(
        f"{PASSWORD_ENV}\n", f"{PASSWORD_ENV}\n          EXTRA: x\n", 2
    ),
    "secret_swapped": _replace(
        "LAMADIST_PUBLISH_USER: ${{ secrets.LAMADIST_PUBLISH_USER }}",
        "LAMADIST_PUBLISH_USER: ${{ secrets.LAMADIST_REGISTRY_USER }}",
        2,
    ),
    "working_directory": _replace(
        "        timeout-minutes: 35\n",
        "        timeout-minutes: 35\n        working-directory: /tmp\n",
        2,
    ),
    # A quoted key that the text scan's key pattern does not read.
    "working_directory_quoted": _replace(
        "        timeout-minutes: 35\n",
        '        timeout-minutes: 35\n        "working-directory": /tmp\n',
        2,
    ),
    # Defaults that would change a publish step's working directory.
    "job_defaults": lambda text: _in_job(
        text,
        "build-qemuarm64",
        "    timeout-minutes: 600\n",
        "    timeout-minutes: 600\n    defaults:\n      run:\n"
        "        working-directory: /tmp\n",
    ),
    "workflow_defaults": _replace(
        "\njobs:\n", "\ndefaults:\n  run:\n    working-directory: /tmp\n\njobs:\n"
    ),
    "timeout_changed": _replace("timeout-minutes: 35", "timeout-minutes: 600", 2),
    "snapshot_no_continue": _replace(
        "        continue-on-error: true\n        timeout-minutes: 15\n",
        "        timeout-minutes: 15\n",
        2,
    ),
    "snapshot_timeout_dropped": _replace("        timeout-minutes: 15\n", "", 2),
    # When the publish step runs.
    "publish_if_always": lambda text: re.sub(
        r"(- name: Publish to mirrors\n(?:.*\n)*?        if: ).*", r"\1always()", text
    ),
    # The isolation check: deleted, skipped after a failed build, or not
    # required to succeed.
    "isolation_gate_dropped": _replace(f"if: {PUBLISH_IF}", f"if: {SHORT_IF}", 2),
    "isolation_outcome_weakened": _replace(
        "outcome == 'success'", "outcome != 'failure'", 2
    ),
    "isolation_if_dropped": _replace(
        f"        id: {ISOLATION_ID}\n        if: {ISOLATION_IF}\n",
        f"        id: {ISOLATION_ID}\n",
        2,
    ),
    "isolation_id_dropped": _replace(f"        id: {ISOLATION_ID}\n", "", 2),
    "isolation_deleted_x86_64": lambda text: _delete_isolation(text, "build-x86-64"),
    "isolation_deleted_qemuarm64": lambda text: _delete_isolation(
        text, "build-qemuarm64"
    ),
    "isolation_deleted_and_if_shortened_x86_64": lambda text: _delete_isolation(
        text, "build-x86-64", shorten=True
    ),
    "isolation_deleted_and_if_shortened_qemuarm64": lambda text: _delete_isolation(
        text, "build-qemuarm64", shorten=True
    ),
    # Publishing outside a push to main.
    "publish_main_gate_dropped": _replace(f" && {MAIN_PUSH} }}}}", " }}", 2),
    "publish_on_any_main_event": _replace(
        f"&& {MAIN_PUSH} }}}}", "&& github.ref == 'refs/heads/main' }}", 2
    ),
    "snapshot_main_gate_dropped": _replace(f"        if: {SNAPSHOT_IF}\n", "", 2),
    "snapshot_on_pull_request": _replace(
        f"if: {SNAPSHOT_IF}", "if: ${{ github.event_name != 'workflow_dispatch' }}", 2
    ),
    "isolation_after_publish": lambda text: _move_isolation_after_publish(text),
    # The order snapshot, Build, isolation check, publish: any other order
    # publishes nothing, or publishes before the build.
    "snapshot_after_build": lambda text: _move_steps(
        text, "build-x86-64", ["Publish snapshot"], "Build", after=True
    ),
    "snapshot_after_publish": lambda text: _move_steps(
        text, "build-qemuarm64", ["Publish snapshot"], "Publish to mirrors", after=True
    ),
    "publish_and_isolation_before_build": lambda text: _move_steps(
        text,
        "build-x86-64",
        [ISOLATION_STEP, "Publish to mirrors"],
        "Build",
        after=False,
    ),
    # A publishing build that enables icecc by the build task's short option.
    "icecc_short_option_on_qemuarm64": lambda text: _replace(
        "run: mise run build --bsp qemuarm64 --ci --qa\n",
        "run: mise run build --bsp qemuarm64 --ci --qa -I\n",
    )(_drop_local_only(text, "build-qemuarm64")),
    # A publishing build that enables icecc by the task's usage variable.
    "usage_icecc_on_qemuarm64": lambda text: _replace(
        "run: mise run build --bsp qemuarm64 --ci --qa\n        env:\n",
        "run: mise run build --bsp qemuarm64 --ci --qa\n        env:\n"
        "          USAGE_ICECC: 'true'\n",
    )(_drop_local_only(text, "build-qemuarm64")),
    # A publishing job that runs another image than the builder.
    "other_image_x86_64": lambda text: _in_job(
        text, "build-x86-64", f"image: {IMAGE}\n", "image: example.invalid/other:1\n"
    ),
    "other_image_qemuarm64": lambda text: _in_job(
        text, "build-qemuarm64", f"image: {IMAGE}\n", "image: example.invalid/other:1\n"
    ),
    # Container options beside the builder image: a volume, for one.
    "container_options_x86_64": lambda text: _in_job(
        text,
        "build-x86-64",
        f"image: {IMAGE}\n",
        f"image: {IMAGE}\n      options: --volume /:/host\n",
    ),
    "container_options_qemuarm64": lambda text: _in_job(
        text,
        "build-qemuarm64",
        f"image: {IMAGE}\n",
        f"image: {IMAGE}\n      options: --volume /:/host\n",
    ),
    # icecc by the long option with a value, or by the usage variable in the
    # job's or the workflow's env.
    "icecc_option_with_value_on_qemuarm64": lambda text: _replace(
        "run: mise run build --bsp qemuarm64 --ci --qa\n",
        "run: mise run build --bsp qemuarm64 --ci --qa --icecc=true\n",
    )(_drop_local_only(text, "build-qemuarm64")),
    "usage_icecc_in_job_env_qemuarm64": lambda text: _in_job(
        _drop_local_only(text, "build-qemuarm64"),
        "build-qemuarm64",
        "\n    env:\n",
        "\n    env:\n      usage_icecc: 'true'\n",
    ),
    "usage_icecc_in_workflow_env": lambda text: _replace(
        "\nenv:\n", "\nenv:\n  usage_icecc: 'true'\n"
    )(_drop_local_only(text, "build-qemuarm64")),
    # A run that unsets or reassigns the local-only switch, or sets the usage
    # variable, which the step env cannot show.
    "local_only_unset_in_a_run": _replace(
        X86_64_BUILD, f"            unset LAMADIST_ICECC_LOCAL_ONLY\n{X86_64_BUILD}"
    ),
    "local_only_reassigned_in_a_run": _replace(
        X86_64_BUILD, f"            export LAMADIST_ICECC_LOCAL_ONLY=\n{X86_64_BUILD}"
    ),
    "usage_icecc_set_in_a_run": _replace(
        "run: mise run build --bsp qemuarm64 --ci --qa\n",
        "run: usage_icecc=1 mise run build --bsp qemuarm64 --ci --qa\n",
    ),
}
# Each mutation fails for its own reason, named by a part of the violation
# text that reason produces.
RUN = "run is not the pinned command"
PUBLISH_IF_TEXT = "the publish step's if is not"
NO_ISOLATION = "has no Check task network isolation step"
NO_LOCAL_ONLY = "enables icecc without local-only"
NAMES_ICECC = "a run in a publishing job names an icecc variable"
NOT_THE_IMAGE = "container is not exactly the builder image"
MUTATION_REASONS = {
    "mise_exec_publish": "publish step runs mise",
    "python_relative": f"snapshot step {RUN}",
    "python_without_isolation": f"publish step {RUN}",
    "shell_dropped": "step shell is not the pinned shell",
    "shell_relative": "step shell is not the pinned shell",
    "shell_without_p": "step shell is not the pinned shell",
    "other_script": RUN,
    "local_only_reverted": NO_LOCAL_ONLY,
    "icecc_on_qemuarm64": NO_LOCAL_ONLY,
    "extra_env": "env is not exactly its secrets",
    "secret_swapped": "env is not exactly its secrets",
    "working_directory": "has keys ['working-directory']",
    # The quoted key hides from the text scan, so the decoded scan reads
    # the step as an ordinary one that names the secrets.
    "working_directory_quoted": "a publish secret outside a publish step (decoded)",
    "job_defaults": "defaults in a publishing job",
    "workflow_defaults": "defaults in a workflow with a publishing job",
    "timeout_changed": "publish step timeout-minutes is not 35",
    "snapshot_no_continue": "snapshot step continue-on-error is not true",
    "snapshot_timeout_dropped": "snapshot step timeout-minutes is not 15",
    "publish_if_always": PUBLISH_IF_TEXT,
    "isolation_gate_dropped": PUBLISH_IF_TEXT,
    "isolation_outcome_weakened": PUBLISH_IF_TEXT,
    "isolation_if_dropped": "the isolation check's if is not",
    "isolation_id_dropped": "the isolation check's id is not isolation",
    "isolation_deleted_x86_64": NO_ISOLATION,
    "isolation_deleted_qemuarm64": NO_ISOLATION,
    "isolation_deleted_and_if_shortened_x86_64": NO_ISOLATION,
    "isolation_deleted_and_if_shortened_qemuarm64": NO_ISOLATION,
    "isolation_after_publish": "the isolation check must run before the publish",
    "snapshot_after_build": "Publish snapshot step must run before the Build",
    "snapshot_after_publish": "Publish snapshot step must run before the Build",
    "publish_and_isolation_before_build": "the Build step must run before",
    "icecc_short_option_on_qemuarm64": NO_LOCAL_ONLY,
    "usage_icecc_on_qemuarm64": NO_LOCAL_ONLY,
    "other_image_x86_64": "image is not",
    "other_image_qemuarm64": "image is not",
    "container_options_x86_64": NOT_THE_IMAGE,
    "container_options_qemuarm64": NOT_THE_IMAGE,
    "icecc_option_with_value_on_qemuarm64": NO_LOCAL_ONLY,
    "usage_icecc_in_job_env_qemuarm64": NO_LOCAL_ONLY,
    "usage_icecc_in_workflow_env": NO_LOCAL_ONLY,
    "local_only_unset_in_a_run": NAMES_ICECC,
    "local_only_reassigned_in_a_run": NAMES_ICECC,
    "usage_icecc_set_in_a_run": NAMES_ICECC,
}
# The push-to-main gate's mutations.
MUTATION_REASONS.update(
    {
        "publish_main_gate_dropped": PUBLISH_IF_TEXT,
        "publish_on_any_main_event": PUBLISH_IF_TEXT,
        "snapshot_main_gate_dropped": "snapshot step if is not",
        "snapshot_on_pull_request": "snapshot step if is not",
    }
)


def _job_span(text: str, job: str) -> tuple[int, int]:
    """Where one job's text starts and stops in the workflow."""
    start = text.index(f"\n  {job}:\n")
    end = re.compile(r"\n  [\w-]+:\n").search(text, start + 1)
    return start, end.start() if end else len(text)


def _in_job(text: str, job: str, old: str, new: str) -> str:
    """Replace the one ``old`` in one job's text."""
    start, stop = _job_span(text, job)
    part = text[start:stop]
    assert part.count(old) == 1, old
    return text[:start] + part.replace(old, new) + text[stop:]


# One publish step's text: its name line and every deeper-indented line.
PUBLISH_STEP_TEXT = re.compile(
    r"      - name: (?:Publish snapshot|Publish to mirrors)\n(?:        .*\n)+"
)


def _in_publish_steps(text: str, old: str, new: str) -> str:
    """Replace ``old`` once in each of the four publish steps, and nowhere else."""
    counts: list[int] = []

    def one(match: re.Match[str]) -> str:
        counts.append(match.group(0).count(old))
        return match.group(0).replace(old, new)

    mutated = PUBLISH_STEP_TEXT.sub(one, text)
    assert counts == [1] * PUBLISH_STEPS, (old, counts)
    return mutated


def _step_block(part: str, step_name: str) -> str:
    """One step's text, with the comment lines just above it."""
    step = re.search(
        rf"(?:      #.*\n)*      - name: {re.escape(step_name)}\n(?:        .*\n)+",
        part,
    )
    assert step, f"no step {step_name}"
    return step.group(0)


def _move_steps(
    text: str, job: str, names: list[str], anchor: str, *, after: bool
) -> str:
    """Move steps of one job, in order, to just after or before another step."""
    start, stop = _job_span(text, job)
    part = text[start:stop]
    blocks = [_step_block(part, n) for n in names]
    for block in blocks:
        part = part.replace(block, "", 1)
    target = _step_block(part, anchor)
    moved = "\n".join(blocks)
    placed = f"{target}\n{moved}" if after else f"{moved}\n{target}"
    return text[:start] + part.replace(target, placed, 1) + text[stop:]


def _delete_isolation(text: str, job: str, shorten: bool = False) -> str:
    """Delete one job's isolation check, and drop its publish step's gate on it."""
    start = text.index(f"\n  {job}:\n")
    end = re.compile(r"\n  [\w-]+:\n").search(text, start + 1)
    stop = end.start() if end else len(text)
    part = text[start:stop]
    step = re.search(
        rf"(?:      #.*\n)*      - name: {ISOLATION_STEP}\n(?:        .*\n)+", part
    )
    assert step, "no isolation step"
    part = part.replace(step.group(0), "", 1)
    if shorten:
        assert part.count(f"if: {PUBLISH_IF}") == 1
        part = part.replace(f"if: {PUBLISH_IF}", f"if: {SHORT_IF}")
    return text[:start] + part + text[stop:]


def _move_isolation_after_publish(text: str) -> str:
    """Move the x86_64 job's isolation check back after its publish step."""
    step = re.search(
        rf"(?:      #.*\n)*      - name: {ISOLATION_STEP}\n(?:        .*\n)+", text
    )
    assert step, "no isolation step"
    text = text.replace(step.group(0), "", 1)
    publish = re.search(r"      - name: Publish to mirrors\n(?:        .*\n)+", text)
    assert publish
    return text.replace(publish.group(0), publish.group(0) + step.group(0), 1)


# One step env's local-only switch, with the lines of a folded value.
LOCAL_ONLY_ENTRY = re.compile(
    r"          LAMADIST_ICECC_LOCAL_ONLY:.*\n(?:            .*\n)*"
)


def _drop_local_only(text: str, job: str) -> str:
    """Delete the one LAMADIST_ICECC_LOCAL_ONLY env entry of one job."""
    start, stop = _job_span(text, job)
    part, count = LOCAL_ONLY_ENTRY.subn("", text[start:stop])
    assert count == 1, job
    return text[:start] + part + text[stop:]


def _x86_64_task(form: str) -> Callable[[str], str]:
    """Start the x86_64 build task by another form, with no local-only switch."""
    old = "            mise run build --bsp x86_64"
    return lambda text: _replace(old, f"            {form} --bsp x86_64", 2)(
        _drop_local_only(text, "build-x86-64")
    )


def _hidden_publish_job(key_line: str) -> Callable[[str], str]:
    """Add a job first under ``jobs:``, on a key line the line reader skips,
    that holds a copy of a publish step that runs on every event."""

    def mutate(text: str) -> str:
        start, stop = _job_span(text, "build-x86-64")
        step = _step_block(text[start:stop], "Publish to mirrors")
        step = re.sub(r"\n        if: .*", "\n        if: ${{ always() }}", step)
        job = f"{key_line}\n    runs-on: x\n    steps:\n{step}"
        return _replace("\njobs:\n", f"\njobs:\n{job}")(text)

    return mutate


# A Build step that starts the build task in a form the icecc scan does not
# read, with the local-only switch deleted: the pin on the step named Build
# still holds it.  A job the line reader cannot see is caught by its name.
NO_PIN = "Build step does not pin LAMADIST_ICECC_LOCAL_ONLY"
HIDDEN_JOB = "job names the line reader does not read"
MUTATIONS.update(
    {
        "build_task_short_form": _x86_64_task("mise build"),
        "build_task_alias": _x86_64_task("mise r build"),
        "build_task_quiet_flag": _x86_64_task("mise run -q build"),
        "build_task_by_tasks_run": _x86_64_task("mise tasks run build"),
        "icecc_on_a_continuation_line": lambda text: _replace(
            " --icecc\n", " \\\n              --icecc\n", 2
        )(_drop_local_only(text, "build-x86-64")),
        "local_only_deleted_qemuarm64": lambda text: _drop_local_only(
            text, "build-qemuarm64"
        ),
        "hidden_job_quoted_key": _hidden_publish_job('  "hidden":'),
        "hidden_job_key_with_a_comment": _hidden_publish_job("  hidden:  # a note"),
    }
)
MUTATION_REASONS.update(
    {
        "build_task_short_form": NO_PIN,
        "build_task_alias": NO_PIN,
        "build_task_quiet_flag": NO_PIN,
        "build_task_by_tasks_run": NO_PIN,
        "icecc_on_a_continuation_line": NO_PIN,
        "local_only_deleted_qemuarm64": NO_PIN,
        "hidden_job_quoted_key": HIDDEN_JOB,
        "hidden_job_key_with_a_comment": HIDDEN_JOB,
    }
)


def _x86_64_extra_step(run: str) -> Callable[[str], str]:
    """Add a step named Compile, with ``run``, to the x86_64 job after Build."""
    isolation = f"      - name: {ISOLATION_STEP}\n"
    step = f"      - name: Compile\n        run: {run}\n\n"
    return lambda text: _in_job(text, "build-x86-64", isolation, step + isolation)


def _isolation_key(line: str) -> Callable[[str], str]:
    """Add ``line`` to both isolation checks, after their run."""
    run = f"        run: {ISOLATION_RUN}\n"
    return _replace(run, f"{run}        {line}\n", 2)


# A step other than Build that starts the build task, in a form the icecc
# scan does not read: only the step named Build may name the task.
OTHER_BUILD = "a step other than Build names the build task"
ISOLATION_KEYS_TEXT = "the isolation check's keys are not"
MUTATIONS.update(
    {
        "compile_step_alias": _x86_64_extra_step("mise r build --bsp x86_64 --icecc"),
        "compile_step_short_form": _x86_64_extra_step(
            "mise build --bsp x86_64 --icecc"
        ),
        "compile_step_quiet_flag": _x86_64_extra_step(
            "mise run -q build --bsp x86_64 -I"
        ),
        "compile_step_by_tasks_run": _x86_64_extra_step(
            "mise tasks run build --bsp x86_64 --icecc"
        ),
        "compile_step_continuation_line": _x86_64_extra_step(
            "|\n          mise run build --bsp x86_64 \\\n            --icecc"
        ),
        "compile_step_task_in_a_variable": _x86_64_extra_step(
            '|\n          task=build\n          mise run "$task" --bsp x86_64 --icecc'
        ),
        "compile_step_build_as_a_later_word": _x86_64_extra_step(
            "|\n          mise run clean ::: build --bsp x86_64 --icecc"
        ),
        "compile_step_from_the_task_directory": _x86_64_extra_step(
            "env -C .mise/tasks ./build --bsp x86_64 --icecc"
        ),
        # Keys that would let the isolation check succeed without running it.
        "isolation_shell_added": _isolation_key("shell: /bin/true {0}"),
        "isolation_working_directory_added": _isolation_key("working-directory: /tmp"),
        "isolation_env_added": _isolation_key("env:\n          PYTHONPATH: /tmp"),
        "isolation_continue_on_error_added": _isolation_key("continue-on-error: true"),
        "isolation_quoted_shell_added": _isolation_key('"shell": /bin/true {0}'),
    }
)
MUTATION_REASONS.update(
    {
        "compile_step_alias": OTHER_BUILD,
        "compile_step_short_form": OTHER_BUILD,
        "compile_step_quiet_flag": OTHER_BUILD,
        "compile_step_by_tasks_run": OTHER_BUILD,
        "compile_step_continuation_line": OTHER_BUILD,
        "compile_step_task_in_a_variable": OTHER_BUILD,
        "compile_step_build_as_a_later_word": OTHER_BUILD,
        "compile_step_from_the_task_directory": OTHER_BUILD,
        "isolation_shell_added": ISOLATION_KEYS_TEXT,
        "isolation_working_directory_added": ISOLATION_KEYS_TEXT,
        "isolation_env_added": ISOLATION_KEYS_TEXT,
        "isolation_continue_on_error_added": ISOLATION_KEYS_TEXT,
        "isolation_quoted_shell_added": "the decoded isolation check is not exactly",
    }
)


def _x86_64_step(step: str) -> Callable[[str], str]:
    """Add ``step`` to the x86_64 job just before its isolation check."""
    isolation = f"      - name: {ISOLATION_STEP}\n"
    return lambda text: _in_job(text, "build-x86-64", isolation, step + isolation)


# A build line the text scan cannot see (a block line that looks like a
# comment, a task name in the step env), and a Build run that wraps or
# unsets the pinned switch: the decoded run shows each.  A Build step with
# a key other than name, run, and env (a shell template that unsets the
# switch before bash runs) fails on its decoded key set.
OTHER_TASK = "names mise or the task directory other than to run"
BUILD_RUN = "the decoded Build run is not main's build command"
BUILD_KEYS = "the decoded Build step's keys are not exactly"
MUTATIONS.update(
    {
        "build_step_with_a_custom_shell": lambda text: _in_job(
            text,
            "build-x86-64",
            "      - name: Build\n        run: |\n",
            "      - name: Build\n"
            "        shell: env -u LAMADIST_ICECC_LOCAL_ONLY bash -e {0}\n"
            "        run: |\n",
        ),
        "compile_step_behind_a_comment_like_line": _x86_64_extra_step(
            '|\n          : "\n          #"; mise run build --bsp x86_64 --ci --icecc'
        ),
        "compile_step_task_in_the_step_env": _x86_64_step(
            "      - name: Compile\n"
            '        run: mise run "$TASK" --bsp x86_64 --ci --icecc\n'
            "        env:\n          TASK: build\n"
            "          LAMADIST_ICECC_SCHEDULER: ${{ secrets.LAMADIST_ICECC_SCHEDULER }}\n"
            "\n"
        ),
        "build_line_under_env_i": _replace(
            X86_64_BUILD,
            '            env -i PATH="$PATH" HOME="$HOME"'
            ' LAMADIST_ICECC_SCHEDULER="$LAMADIST_ICECC_SCHEDULER"'
            f" {X86_64_BUILD.lstrip()}",
        ),
        "local_only_unset_behind_a_comment_like_line": _replace(
            X86_64_BUILD,
            f'            : "\n            #"; unset LAMADIST_ICECC_LOCAL_ONLY\n'
            f"{X86_64_BUILD}",
        ),
    }
)
MUTATION_REASONS.update(
    {
        "compile_step_behind_a_comment_like_line": OTHER_TASK,
        "compile_step_task_in_the_step_env": OTHER_TASK,
        "build_line_under_env_i": BUILD_RUN,
        "local_only_unset_behind_a_comment_like_line": BUILD_RUN,
        "build_step_with_a_custom_shell": BUILD_KEYS,
    }
)


PASSWORD = "${{ secrets.LAMADIST_PUBLISH_PASSWORD }}"
STEP = "      - run: /usr/bin/true\n"
EXTRA_STEPS = {
    "credential_in_another_step": (
        "jobs:\n  other:\n    runs-on: x\n    steps:\n" + STEP + "        env:\n"
        f"          X: {PASSWORD}\n"
    ),
    "credential_in_job_env": (
        "jobs:\n  other:\n    runs-on: x\n    env:\n"
        f"      X: {PASSWORD}\n    steps:\n" + STEP
    ),
    "credential_in_workflow_env": (
        f"env:\n  X: {PASSWORD}\njobs:\n  other:\n    runs-on: x\n    steps:\n" + STEP
    ),
    "credential_by_bracket_in_a_step": (
        "jobs:\n  other:\n    runs-on: x\n    steps:\n" + STEP + "        env:\n"
        "          X: ${{ secrets['LAMADIST_PUBLISH_PASSWORD'] }}\n"
    ),
    "credential_by_bracket_in_job_env": (
        "jobs:\n  other:\n    runs-on: x\n    env:\n"
        '      X: ${{ secrets["LAMADIST_PUBLISH_USER"] }}\n    steps:\n' + STEP
    ),
    "every_secret_as_json_in_a_step": (
        "jobs:\n  other:\n    runs-on: x\n    steps:\n" + STEP + "        env:\n"
        "          X: ${{ toJSON(secrets) }}\n"
    ),
    "every_secret_as_json_in_job_env": (
        "jobs:\n  other:\n    runs-on: x\n    env:\n"
        "      X: ${{ toJson(secrets) }}\n    steps:\n" + STEP
    ),
    "every_secret_inherited": (
        "jobs:\n  other:\n    uses: ./.github/workflows/other.yml\n"
        "    secrets: inherit\n"
    ),
    "credential_in_lower_case": (
        "jobs:\n  other:\n    runs-on: x\n    steps:\n" + STEP + "        env:\n"
        "          X: ${{ secrets.lamadist_publish_password }}\n"
    ),
    "every_secret_by_upper_case_bracket": (
        "jobs:\n  other:\n    runs-on: x\n    steps:\n" + STEP + "        env:\n"
        "          X: ${{ SECRETS[inputs.name] }}\n"
    ),
    "name_and_value_in_one_expression": (
        "jobs:\n  other:\n    runs-on: x\n    steps:\n" + STEP + "        env:\n"
        "          X: ${{ secrets.LAMADIST_PUBLISH_MIRRORS != '' && "
        "secrets.LAMADIST_PUBLISH_MIRRORS }}\n"
    ),
    # A YAML escape in a double-quoted scalar spells the P: the raw text does
    # not hold the name, the decoded value does.
    "credential_by_yaml_escape": (
        "jobs:\n  other:\n    runs-on: x\n    steps:\n" + STEP + "        env:\n"
        '          X: "${{ secrets.LAMADIST_\\x50UBLISH_PASSWORD }}"\n'
    ),
    "credential_name_as_an_escaped_key": (
        "jobs:\n  other:\n    runs-on: x\n    steps:\n" + STEP + "        env:\n"
        '          "LAMADIST_\\x50UBLISH_PASSWORD": x\n'
    ),
    # The object filter secrets.* names no secret and yields every value.
    "every_secret_by_object_filter_in_a_step": (
        "jobs:\n  other:\n    runs-on: x\n    steps:\n" + STEP + "        env:\n"
        "          X: ${{ join(secrets.*, ',') }}\n"
    ),
    "every_secret_by_object_filter_spaced_and_cased": (
        "jobs:\n  other:\n    runs-on: x\n    env:\n"
        "      X: ${{ JOIN( Secrets . * , ',' ) }}\n    steps:\n" + STEP
    ),
    "every_secret_by_object_filter_as_json": (
        "jobs:\n  other:\n    runs-on: x\n    steps:\n" + STEP + "        env:\n"
        "          X: ${{ toJSON(secrets.*) }}\n"
    ),
    "every_secret_by_object_filter_alone": (
        "env:\n  X: ${{ secrets.* }}\njobs:\n  other:\n    runs-on: x\n    steps:\n"
        + STEP
    ),
    # The escape spells the dot: only the decoded value holds secrets.*.
    "every_secret_by_object_filter_by_yaml_escape": (
        "jobs:\n  other:\n    runs-on: x\n    steps:\n" + STEP + "        env:\n"
        "          X: \"${{ join(secrets\\x2e*, ',') }}\"\n"
    ),
    # The context itself in other wrappings: only secrets.NAME may pass.
    "every_secret_as_json_in_parentheses": (
        "jobs:\n  other:\n    runs-on: x\n    steps:\n" + STEP + "        env:\n"
        "          X: ${{ toJSON((secrets)) }}\n"
    ),
    "every_secret_after_and": (
        "jobs:\n  other:\n    runs-on: x\n    steps:\n" + STEP + "        env:\n"
        "          X: ${{ toJSON(true && secrets) }}\n"
    ),
    "every_secret_after_or": (
        "jobs:\n  other:\n    runs-on: x\n    env:\n"
        "      X: ${{ toJSON('' || secrets) }}\n    steps:\n" + STEP
    ),
    "every_secret_by_index_on_parentheses": (
        "jobs:\n  other:\n    runs-on: x\n    steps:\n" + STEP + "        env:\n"
        "          X: ${{ (secrets)[format('LAMADIST_{0}_PASSWORD', 'PUBLISH')] }}\n"
    ),
    "every_secret_in_upper_case_and_parentheses": (
        "env:\n  X: ${{ toJSON(( SECRETS )) }}\njobs:\n  other:\n    runs-on: x\n"
        "    steps:\n" + STEP
    ),
    "every_secret_in_a_bare_if": (
        "jobs:\n  other:\n    runs-on: x\n    steps:\n"
        "      - if: (secrets) != null\n        run: /usr/bin/true\n"
    ),
    # The escape spells a parenthesis: only the decoded value holds the context.
    "every_secret_by_yaml_escaped_parenthesis": (
        "jobs:\n  other:\n    runs-on: x\n    steps:\n" + STEP + "        env:\n"
        '          X: "${{ toJSON(\\x28secrets)) }}"\n'
    ),
}
# Each extra workflow fails for its own reason, named by a part of the
# message only that reason produces.
SWEEP = "every secret reachable"
NAMED = "a publish secret outside a publish step"
EXTRA_REASONS = {
    "credential_in_another_step": NAMED,
    "credential_in_job_env": NAMED,
    "credential_in_workflow_env": NAMED,
    "credential_by_bracket_in_a_step": SWEEP,
    "credential_by_bracket_in_job_env": SWEEP,
    "every_secret_as_json_in_a_step": SWEEP,
    "every_secret_as_json_in_job_env": SWEEP,
    "every_secret_inherited": SWEEP,
    "credential_in_lower_case": NAMED,
    "every_secret_by_upper_case_bracket": SWEEP,
    "name_and_value_in_one_expression": NAMED,
    "credential_by_yaml_escape": NAMED,
    "credential_name_as_an_escaped_key": NAMED,
    "every_secret_by_object_filter_in_a_step": SWEEP,
    "every_secret_by_object_filter_spaced_and_cased": SWEEP,
    "every_secret_by_object_filter_as_json": SWEEP,
    "every_secret_by_object_filter_alone": SWEEP,
    "every_secret_by_object_filter_by_yaml_escape": SWEEP,
    "every_secret_as_json_in_parentheses": SWEEP,
    "every_secret_after_and": SWEEP,
    "every_secret_after_or": SWEEP,
    "every_secret_by_index_on_parentheses": SWEEP,
    "every_secret_in_upper_case_and_parentheses": SWEEP,
    "every_secret_in_a_bare_if": SWEEP,
    "every_secret_by_yaml_escaped_parenthesis": SWEEP,
}
# A ``}}`` in a string literal does not end the expression, so the sweep
# reads the whole value of any key that holds ``${{``: in the text, and
# decoded, where a folded value is one string.
QUOTED_CLOSER = "${{ '}}' && toJSON(secrets) }}"
EXTRA_STEPS.update(
    {
        "every_secret_after_a_quoted_closer_in_env": (
            "jobs:\n  other:\n    runs-on: x\n    steps:\n" + STEP + "        env:\n"
            f"          X: {QUOTED_CLOSER}\n"
        ),
        "every_secret_after_a_quoted_closer_in_with": (
            "jobs:\n  other:\n    runs-on: x\n    steps:\n"
            "      - uses: actions/checkout@v4\n        with:\n"
            f"          X: {QUOTED_CLOSER}\n"
        ),
        "every_secret_after_a_quoted_closer_in_run": (
            "jobs:\n  other:\n    runs-on: x\n    steps:\n"
            f"      - run: echo {QUOTED_CLOSER}\n"
        ),
        "every_secret_after_a_quoted_closer_folded": (
            "jobs:\n  other:\n    runs-on: x\n    steps:\n" + STEP + "        env:\n"
            "          X: >-\n            ${{ '}}'\n"
            "            && toJSON(secrets) }}\n"
        ),
    }
)
EXTRA_REASONS.update(
    {
        "every_secret_after_a_quoted_closer_in_env": SWEEP,
        "every_secret_after_a_quoted_closer_in_with": SWEEP,
        "every_secret_after_a_quoted_closer_in_run": SWEEP,
        "every_secret_after_a_quoted_closer_folded": SWEEP,
    }
)
# A presence test passes only when a character other than a quote follows
# its empty string, so a longer literal that starts with one is a name.
EXTRA_STEPS["presence_test_on_a_longer_literal"] = (
    "jobs:\n  other:\n    runs-on: x\n    steps:\n"
    "      - if: ${{ secrets.LAMADIST_PUBLISH_PASSWORD == '''guess' }}\n"
    "        run: /usr/bin/true\n"
)
EXTRA_REASONS["presence_test_on_a_longer_literal"] = NAMED


def _copy_workflows(tmp_path: Path) -> Path:
    target = tmp_path / "workflows"
    shutil.copytree(WORKFLOWS, target)
    return target


def test_the_real_workflows_pass_the_scan() -> None:
    assert violations(WORKFLOWS) == []


# The baked script's mutations.
OTHER_SCRIPT = "runs a publish.py other than"
ON_ENV_ARGV = "puts a secret on a command line: /usr/bin/env"
MUTATION_REASONS.update(
    {
        "script_from_checkout": OTHER_SCRIPT,
        "script_from_workspace_path": OTHER_SCRIPT,
        "script_from_old_path": OTHER_SCRIPT,
        "env_not_cleared": f"publish step {RUN}",
        "env_relative": f"publish step {RUN}",
        "path_inherited": f"publish step {RUN}",
        "extra_variable_passed": f"publish step {RUN}",
        "cache_path_from_a_variable": f"publish step {RUN}",
        "home_passed": f"publish step {RUN}",
        "password_on_env_argv": ON_ENV_ARGV,
        "secret_expression_on_python_argv": ON_ENV_ARGV,
        "printf_not_the_builtin": "puts a secret on a command line: /usr/bin/printf",
        "stdin_flag_dropped": f"publish step {RUN}",
        "state_outside_its_directory": f"publish step {RUN}",
        "run_not_folded": f"publish step {RUN}",
    }
)


@pytest.mark.parametrize("name", sorted(MUTATIONS))
def test_a_mutated_ci_workflow_is_rejected(tmp_path: Path, name: str) -> None:
    target = _copy_workflows(tmp_path)
    ci = target / CI_NAME
    ci.write_text(MUTATIONS[name](ci.read_text()))
    found = violations(target)
    assert any(MUTATION_REASONS[name] in v for v in found), found


def test_every_mutation_names_its_reason() -> None:
    assert set(MUTATION_REASONS) == set(MUTATIONS)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("snapshot_after_build", "Publish snapshot step must run before the Build"),
        ("snapshot_after_publish", "Publish snapshot step must run before the Build"),
        ("publish_and_isolation_before_build", "Build step must run before the"),
        ("icecc_short_option_on_qemuarm64", "enables icecc without local-only"),
        ("usage_icecc_on_qemuarm64", "enables icecc without local-only"),
        ("other_image_x86_64", "image is not"),
        ("other_image_qemuarm64", "image is not"),
        ("container_options_x86_64", "container is not exactly the builder image"),
        ("container_options_qemuarm64", "container is not exactly the builder image"),
        ("icecc_option_with_value_on_qemuarm64", "enables icecc without local-only"),
        ("usage_icecc_in_job_env_qemuarm64", "enables icecc without local-only"),
        ("usage_icecc_in_workflow_env", "enables icecc without local-only"),
        ("local_only_unset_in_a_run", "a run in a publishing job names"),
        ("local_only_reassigned_in_a_run", "a run in a publishing job names"),
        ("usage_icecc_set_in_a_run", "a run in a publishing job names"),
    ],
)
def test_an_order_image_or_icecc_mutation_fails_for_its_own_reason(
    tmp_path: Path, name: str, expected: str
) -> None:
    target = _copy_workflows(tmp_path)
    ci = target / CI_NAME
    ci.write_text(MUTATIONS[name](ci.read_text()))
    _yaml().safe_load(ci.read_text())
    found = violations(target)
    assert any(expected in v for v in found), found


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("job_defaults", "job build-qemuarm64: defaults"),
        ("workflow_defaults", "workflow: defaults"),
        ("working_directory_quoted", "a publish secret outside a publish step"),
    ],
)
def test_a_defaults_or_quoted_key_mutation_fails_for_its_own_reason(
    tmp_path: Path, name: str, expected: str
) -> None:
    target = _copy_workflows(tmp_path)
    ci = target / CI_NAME
    ci.write_text(MUTATIONS[name](ci.read_text()))
    found = violations(target)
    assert any(expected in v for v in found), found


@pytest.mark.parametrize("name", ["shell_dropped", "shell_relative", "shell_without_p"])
def test_a_shell_mutation_changes_only_the_publish_steps(name: str) -> None:
    text = (WORKFLOWS / CI_NAME).read_text()
    mutated = MUTATIONS[name](text)
    start, stop = _job_span(text, "build-container")
    m_start, m_stop = _job_span(mutated, "build-container")
    assert mutated[m_start:m_stop] == text[start:stop]


@pytest.mark.parametrize("name", sorted(EXTRA_STEPS))
def test_a_credential_outside_a_publish_step_is_rejected(
    tmp_path: Path, name: str
) -> None:
    target = _copy_workflows(tmp_path)
    (target / "extra.yaml").write_text(EXTRA_STEPS[name])
    found = violations(target)
    assert any(EXTRA_REASONS[name] in v for v in found), found


def test_every_extra_workflow_names_its_reason() -> None:
    assert set(EXTRA_REASONS) == set(EXTRA_STEPS)


def test_a_comment_does_not_trip_the_scan(tmp_path: Path) -> None:
    target = _copy_workflows(tmp_path)
    ci = target / CI_NAME
    marker = "      - name: Publish to mirrors\n"
    text = ci.read_text()
    assert marker in text
    ci.write_text(text.replace(marker, f"      # mise exec -- python3\n{marker}"))
    assert violations(target) == []


@pytest.mark.parametrize(
    ("action", "key", "value"),
    [
        ("publish", "if", "${{ always() }}"),
        ("publish", "shell", "bash {0}"),
        ("publish", "continue-on-error", False),
        ("publish", "timeout-minutes", 600),
        ("snapshot", "shell", "bash {0}"),
        ("snapshot", "continue-on-error", False),
        ("snapshot", "timeout-minutes", 600),
        ("snapshot", "if", "${{ always() }}"),
    ],
)
def test_a_decoded_publish_step_must_hold_every_pinned_value(
    action: str, key: str, value: object
) -> None:
    """A step the line reader cannot see is judged by its decoded values."""
    doc = _yaml().safe_load((WORKFLOWS / CI_NAME).read_text())
    step = next(
        s
        for s in doc["jobs"]["build-x86-64"]["steps"]
        if STEP_NAMES.get(str(s.get("name"))) == action
    )
    assert _is_publish_step(step)
    assert not _is_publish_step({**step, key: value})


def _step_named(job: list[str], action: str) -> list[str]:
    name = next(n for n, a in STEP_NAMES.items() if a == action)
    return next(s for s in _publish_steps(job) if f"name: {name}" in "\n".join(s))


@pytest.mark.parametrize("action", ["snapshot", "publish"])
def test_the_pinned_shell_ignores_bash_env(tmp_path: Path, action: str) -> None:
    """Run each step through the workflow's own shell line, without a mirror list."""
    ci = _jobs(_strip((WORKFLOWS / CI_NAME).read_text()))["build-x86-64"]
    step = _step_named(ci, action)
    shell = _values(step, "shell")[0]
    hook = tmp_path / "hook"
    hook.write_text(f'echo "$X" >> "{tmp_path}/marker"\n')
    script = tmp_path / "step.sh"
    # The folded block is one command line; the image's script is the source.
    line = " ".join(_run_lines(step)).replace(BAKED, str(SOURCE))
    script.write_text(line.replace("${RUNNER_TEMP}", str(tmp_path)) + "\n")
    done = subprocess.run(
        [a.replace("{0}", str(script)) for a in shlex.split(shell)],
        cwd=ROOT,
        env={"PATH": "/usr/bin", "BASH_ENV": str(hook), "X": "s3cret"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert not (tmp_path / "marker").exists()


def test_the_cache_paths_are_the_workflows_own_values() -> None:
    doc = _yaml().safe_load((WORKFLOWS / CI_NAME).read_text())
    assert {key: doc["env"][key] for key in CACHE_PATHS} == CACHE_PATHS


@pytest.mark.parametrize("action", ["snapshot", "publish"])
def test_the_step_hands_its_secrets_to_publish_on_standard_input(
    tmp_path: Path, action: str
) -> None:
    """Run each step with its secrets set: env -i clears them, stdin carries them."""
    ci = _jobs(_strip((WORKFLOWS / CI_NAME).read_text()))["build-x86-64"]
    step = _step_named(ci, action)
    shell = _values(step, "shell")[0]
    script = tmp_path / "step.sh"
    line = " ".join(_run_lines(step)).replace(BAKED, str(SOURCE))
    script.write_text(line.replace("${RUNNER_TEMP}", str(tmp_path)) + "\n")
    secrets = dict.fromkeys(SECRETS[action], "1")
    secrets[MIRRORS] = "m1.example.invalid:1:2"
    done = subprocess.run(
        [a.replace("{0}", str(script)) for a in shlex.split(shell)],
        cwd=tmp_path,
        env={
            "PATH": "/usr/bin",
            "GITHUB_RUN_ID": "9",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_JOB": "build-x86-64",
            **secrets,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    if action == "snapshot":
        assert (tmp_path / "publish" / "state.json").is_file()
    else:
        assert "no snapshot to compare against" in done.stdout
