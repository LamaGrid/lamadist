# SPDX-License-Identifier: Apache-2.0
"""Tests for the private word check (private_words.py).

Every word here is invented.  Each scenario builds a scratch Git
repository and runs the tool as its callers do, as a separate process.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

import pytest

ROOT: Final = Path(__file__).resolve().parents[2]
TOOL: Final = ROOT / ".mise" / "lib" / "private_words.py"
TASK: Final = ROOT / ".mise" / "tasks" / "agent" / "private-words"
WORD: Final = "examplehost"
# The entries stand on lines 3 and 5, after a comment and a blank line.
WORDS: Final = f"# invented words\n\n{WORD}\n\nre:zork-\\d+\n"
WITHHELD: Final = "(name withheld, file 2 of the change)"
SCISSORS: Final = "# ------------------------ >8 ------------------------"
# What Git sets for a hook when no editor runs, and an editor that does run.
NO_EDITOR: Final = {"GIT_EDITOR": ":"}
EDITOR: Final = {"GIT_EDITOR": "vi"}
DEFAULT_LIST: Final = Path(".local/share/lamadist/private-words.txt")

# No configuration of the machine, and no repository of a calling Git hook,
# may reach the scratch repositories.
ENV: Final = {
    **{
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_") and k != "LAMADIST_PRIVATE_WORDS"
    },
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "A Tester",
    "GIT_AUTHOR_EMAIL": "tester@example.invalid",
    "GIT_COMMITTER_NAME": "A Tester",
    "GIT_COMMITTER_EMAIL": "tester@example.invalid",
}


class Repo:
    """A scratch Git repository, with its word list outside the work tree."""

    def __init__(self, base: Path) -> None:
        self.path = base / "repo"
        self.words = base / "words.txt"
        self.path.mkdir()
        self.words.write_text(WORDS)
        self.git("init", "-q", "-b", "main")
        for key in ("core.excludesFile", "core.attributesFile"):
            self.git("config", key, os.devnull)

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.path), *args],
            env=ENV,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def write(self, name: str, content: str | bytes) -> None:
        path = self.path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode() if isinstance(content, str) else content
        path.write_bytes(data)
        self.git("add", "--", name)

    def commit(self, message: str = "a clean message") -> str:
        self.git("commit", "-q", "--allow-empty", "--cleanup=verbatim", "-m", message)
        return self.git("rev-parse", "HEAD")

    def check(
        self, *args: str, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        common = ("--repo", str(self.path), "--words", str(self.words))
        return run_tool(*common, *args, env=env)


def run_tool(
    *args: str,
    stdin: str = "",
    env: dict[str, str] | None = None,
    command: Sequence[str] = (sys.executable, str(TOOL)),
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [*command, *args],
        env={**ENV, **(env or {})},
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )
    # Holds for every run in this file: people paste this output.
    output = (result.stdout + result.stderr).lower()
    assert WORD not in output
    assert "zork" not in output
    assert "traceback" not in output
    return result


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def test_a_staged_word_is_reported_by_place_line_and_entry(repo: Repo) -> None:
    repo.write("notes.md", "one\n")
    repo.commit()
    repo.write("notes.md", f"one\ntwo\nsee {WORD} here\n")

    result = repo.check("--staged")

    assert result.returncode == 1
    assert result.stdout.splitlines() == [
        "notes.md: line 3: matches entry on line 3 of the list"
    ]


def test_clean_staged_text_passes(repo: Repo) -> None:
    repo.write("notes.md", "nothing private\n")

    result = repo.check("--staged")

    assert (result.returncode, result.stdout) == (0, "")


def test_the_first_commit_of_a_repository_is_checked(repo: Repo) -> None:
    repo.write("notes.md", f"{WORD}\n")

    assert repo.check("--staged").returncode == 1


def test_an_unstaged_word_is_no_match(repo: Repo) -> None:
    repo.write("notes.md", "clean\n")
    (repo.path / "notes.md").write_text(f"{WORD}\n")

    assert repo.check("--staged").returncode == 0


def test_a_removed_or_unchanged_word_is_no_match(repo: Repo) -> None:
    repo.write("notes.md", f"{WORD} stays\nmiddle\n{WORD} goes\n")
    base = repo.commit()
    repo.write("notes.md", f"{WORD} stays\nchanged\n")

    assert repo.check("--staged").returncode == 0
    tip = repo.commit()
    assert repo.check("--range", f"{base}..{tip}").returncode == 0


def test_moving_a_file_with_an_old_word_is_no_match(repo: Repo) -> None:
    repo.write("old.md", f"{WORD}\nmore text\n")
    repo.commit()
    repo.git("mv", "old.md", "new.md")

    assert repo.check("--staged").returncode == 0


@pytest.mark.parametrize("content", ["", "text\n"])
def test_a_new_file_name_is_checked_and_withheld(repo: Repo, content: str) -> None:
    repo.write("a.md", "clean\n")
    repo.write(f"docs/{WORD}.md", content)

    result = repo.check("--staged")

    assert result.returncode == 1
    assert result.stdout.splitlines() == [
        f"{WITHHELD} name: line 1: matches entry on line 3 of the list"
    ]


def test_a_new_name_given_by_a_rename_is_checked(repo: Repo) -> None:
    repo.write("old.md", "some text\n")
    repo.commit()
    repo.git("mv", "old.md", f"{WORD}.md")

    assert repo.check("--staged").returncode == 1


def test_a_change_to_a_file_with_an_old_name_is_no_match(repo: Repo) -> None:
    repo.write(f"{WORD}.md", "one\n")
    repo.commit()
    repo.write(f"{WORD}.md", "one\ntwo\n")

    assert repo.check("--staged").returncode == 0


@pytest.mark.parametrize("name", ["with space.md", 'quo"te.md', "tab\there.md", "é.md"])
def test_an_unusual_file_name_does_not_hide_a_word(repo: Repo, name: str) -> None:
    repo.write(name, f"{WORD}\n")

    result = repo.check("--staged")

    assert result.returncode == 1
    assert len(result.stdout.splitlines()) == 1


def test_a_binary_file_does_not_stop_the_check(repo: Repo) -> None:
    repo.write("a.bin", bytes(range(256)) * 20)
    repo.write("b.md", f"{WORD}\n")

    result = repo.check("--staged")

    assert result.returncode == 1
    assert result.stdout.startswith("b.md: line 1:")


def test_an_attribute_that_hides_a_diff_does_not_hide_a_word(repo: Repo) -> None:
    repo.write(".gitattributes", "*.lock -diff\n")
    repo.write("a.lock", f"{WORD}\n")

    assert repo.check("--staged").returncode == 1


def test_an_added_line_that_looks_like_a_diff_header_is_checked(repo: Repo) -> None:
    repo.write("notes.md", f"++ b/{WORD}\n@@ -1 +1 @@\nzork-7\n")

    result = repo.check("--staged")

    assert [line.split(":")[1] for line in result.stdout.splitlines()] == [
        " line 1",
        " line 3",
    ]


def test_diff_settings_of_the_user_do_not_hide_a_word(repo: Repo) -> None:
    for key, value in {
        "diff.external": "true",
        "diff.noprefix": "true",
        "diff.relative": "true",
        "color.ui": "always",
    }.items():
        repo.git("config", key, value)
    repo.write("notes.md", f"{WORD}\n")

    result = repo.check("--staged")

    assert result.stdout.startswith("notes.md: line 1:")


@pytest.mark.parametrize(
    ("text", "code"),
    [
        (WORD.upper(), 1),
        (f"http://{WORD}:80/", 1),
        (f"{WORD}-01.example", 1),
        (f"my{WORD}", 0),
        (f"{WORD}s", 0),
        ("ZORK-12", 1),
        ("zork-", 0),
    ],
)
def test_entries_match_whole_words_or_expressions_in_any_case(
    repo: Repo, text: str, code: int
) -> None:
    file = repo.path / "body.txt"
    file.write_text(f"{text}\n")

    assert repo.check("--text", str(file)).returncode == code


def test_a_plain_entry_is_not_read_as_an_expression(repo: Repo) -> None:
    repo.words.write_text("a.b\n")
    file = repo.path / "body.txt"
    file.write_text("axb\n")
    assert repo.check("--text", str(file)).returncode == 0

    file.write_text("a.b\n")
    assert repo.check("--text", str(file)).returncode == 1


@pytest.mark.parametrize(
    ("text", "line"),
    [
        (f"docs: clean\n\n# On branch {WORD}\n", 3),
        (f"docs: clean\n{SCISSORS}\n-{WORD}\n", 3),
    ],
)
def test_a_message_without_an_editor_is_checked_in_full(
    repo: Repo, text: str, line: int
) -> None:
    message = repo.path / "MSG"
    message.write_text(text)

    result = repo.check("--message", str(message), env=NO_EDITOR)

    assert result.returncode == 1
    assert result.stdout.startswith(f"message: line {line}:")
    assert repo.check("--message", str(message), env=EDITOR).returncode == 0


def test_an_edited_message_is_checked_outside_its_comments(repo: Repo) -> None:
    message = repo.path / "MSG"
    message.write_text(f"docs: clean\n\n# a comment\nsee {WORD}\n")

    result = repo.check("--message", str(message), env=EDITOR)

    assert result.returncode == 1
    assert result.stdout.startswith("message: line 4:")


@pytest.mark.parametrize(
    ("typed", "options", "code"),
    [
        (None, ("-m", f"docs: clean\n\n# {WORD}"), 1),
        (None, ("-m", f"docs: clean\n\n{SCISSORS}\n{WORD}"), 1),
        (None, ("-m", "docs: clean"), 0),
        ("docs: clean", (), 0),
        ("docs: clean", ("--verbose",), 0),
        (f"docs: see {WORD}", ("--verbose",), 1),
    ],
)
def test_git_blocks_a_commit_only_for_text_that_it_stores(
    repo: Repo, tmp_path: Path, typed: str | None, options: tuple[str, ...], code: int
) -> None:
    # Git's own comments hold the branch name and, if asked, the diff.
    repo.git("switch", "-q", "-c", WORD)
    repo.write("notes.md", f"{WORD}\n")
    repo.commit()
    repo.write("notes.md", "clean\n")
    command = [sys.executable, str(TOOL), "--words", str(repo.words), "--message"]
    hook = repo.path / ".git" / "hooks" / "commit-msg"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f'#!/bin/sh\nexec {shlex.join(command)} "$1"\n')
    hook.chmod(0o755)
    editor = tmp_path / "editor"
    editor.write_text(
        f'#!/bin/sh\n{{ echo "{typed}"; cat "$1"; }} > "$1.new"\nmv "$1.new" "$1"\n'
    )
    editor.chmod(0o755)

    result = subprocess.run(
        ["git", "-C", str(repo.path), "commit", "-q", *options],
        env={**ENV, "GIT_EDITOR": str(editor)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == code, result.stderr
    stored = repo.git("log", "-1", "--format=%s")
    assert (stored == "docs: clean") == (code == 0)


def test_text_is_read_from_standard_input(repo: Repo) -> None:
    result = run_tool(
        "--words", str(repo.words), "--text", "-", stdin=f"title\n# {WORD}\n"
    )

    assert result.returncode == 1
    assert result.stdout.startswith("text: line 2:")


def test_a_range_checks_every_commit_message_line_and_name(repo: Repo) -> None:
    before = repo.commit(f"old {WORD}")
    in_message = repo.commit(f"clean\n\n# {WORD}")
    repo.write("a.md", f"x\n{WORD}\n")
    in_line = repo.commit()
    repo.write("a.md", "x\n")
    repo.write(f"{WORD}.md", "x\n")
    in_name = repo.commit()

    result = repo.check("--range", f"{before}..{in_name}")

    assert result.returncode == 1
    suffix = "matches entry on line 3 of the list"
    assert result.stdout.splitlines() == [
        f"{in_message[:12]} message: line 3: {suffix}",
        f"{in_line[:12]} a.md: line 2: {suffix}",
        f"{in_name[:12]} {WITHHELD} name: line 1: {suffix}",
    ]


def test_a_merge_is_checked_only_for_what_it_adds_itself(repo: Repo) -> None:
    repo.write("a.md", "base\n")
    repo.commit()
    repo.git("switch", "-q", "-c", "topic")
    repo.write("b.md", "topic\n")
    topic = repo.commit()
    repo.git("switch", "-q", "main")
    repo.write("a.md", f"base\n{WORD}\n")
    main = repo.commit()
    repo.git("switch", "-q", "topic")
    repo.git("merge", "-q", "--no-commit", "main")
    clean = repo.commit("merge")
    assert repo.check("--range", f"{main}..{clean}").returncode == 0

    repo.git("reset", "-q", "--hard", topic)
    repo.git("merge", "-q", "--no-commit", "main")
    repo.write("a.md", f"base\n{WORD}\nzork-9\n")
    repo.write("zork-1.md", "new\n")
    dirty = repo.commit("merge")
    result = repo.check("--range", f"{main}..{dirty}")
    assert [line.split(" ", 1)[1] for line in result.stdout.splitlines()] == [
        f"{WITHHELD} name: line 1: matches entry on line 5 of the list",
        "a.md: line 3: matches entry on line 5 of the list",
    ]


@pytest.mark.parametrize("attribute", ["", "*.lock -diff\n"])
def test_a_word_that_a_merge_adds_to_a_binary_file_is_found(
    repo: Repo, attribute: str
) -> None:
    ending = "\n" if attribute else "\n\0"
    repo.write(".gitattributes", attribute)
    repo.write("a.lock", f"1\n2\n3\n4\n5{ending}")
    repo.commit()
    repo.git("switch", "-q", "-c", "topic")
    repo.write("a.lock", f"one\n2\n3\n4\n5{ending}")
    repo.commit()
    repo.git("switch", "-q", "main")
    repo.write("a.lock", f"1\n2\n3\n4\nfive{ending}")
    main = repo.commit()
    repo.git("switch", "-q", "topic")
    repo.git("merge", "-q", "--no-commit", "-s", "ours", "main")
    repo.write("a.lock", f"one\n2\n{WORD}\n4\nfive{ending}")
    merge = repo.commit("merge")

    result = repo.check("--range", f"{main}..{merge}")

    assert result.returncode == 1
    assert result.stdout.splitlines() == [
        f"{merge[:12]} a.lock: line 3: matches entry on line 3 of the list"
    ]


def test_a_merge_in_progress_is_staged_only_for_what_is_new_to_both_parents(
    repo: Repo,
) -> None:
    repo.write("a.md", "base\n")
    repo.commit()
    repo.git("switch", "-q", "-c", "topic")
    repo.write("b.md", "topic\n")
    repo.commit()
    repo.git("switch", "-q", "main")
    repo.write("a.md", f"base\n{WORD}\n")
    repo.commit()
    repo.git("switch", "-q", "topic")
    repo.git("merge", "-q", "--no-commit", "main")

    assert repo.check("--staged").returncode == 0

    repo.write("c.md", f"{WORD}\n")
    result = repo.check("--staged")
    assert result.returncode == 1
    assert result.stdout.splitlines() == [
        "c.md: line 1: matches entry on line 3 of the list"
    ]


@pytest.mark.parametrize(
    "span", ["main", "main..", "..main", "main...main", f"{WORD}..main", "--all..main"]
)
def test_a_bad_range_is_an_error(repo: Repo, span: str) -> None:
    repo.commit()

    assert repo.check(f"--range={span}").returncode == 2


@pytest.mark.parametrize("span", ["main..main", "main..main~1"])
def test_a_range_without_a_commit_is_an_error(repo: Repo, span: str) -> None:
    repo.commit()
    repo.commit()

    result = repo.check("--range", span)

    assert result.returncode == 2
    assert "holds no commit" in result.stderr


def test_a_replaced_commit_is_checked_as_it_is_pushed(repo: Repo) -> None:
    base = repo.commit()
    bad = repo.commit(f"see {WORD}")
    repo.git("reset", "-q", "--hard", base)
    good = repo.commit("clean")
    repo.git("replace", bad, good)

    assert repo.check("--range", f"{base}..{bad}").returncode == 1


def test_diff_options_in_the_environment_do_not_hide_a_word_of_a_merge(
    repo: Repo,
) -> None:
    lines = [f"{n}\n" for n in range(1, 13)]
    repo.write("a.md", "".join(lines))
    repo.commit()
    repo.git("switch", "-q", "-c", "topic")
    repo.write("a.md", "".join(["one\n", *lines[1:]]))
    repo.commit()
    repo.git("switch", "-q", "main")
    repo.write("a.md", "".join([*lines[:7], "eight\n", *lines[8:]]))
    main = repo.commit()
    repo.git("switch", "-q", "topic")
    repo.git("merge", "-q", "--no-commit", "main")
    merged = ["one\n", *lines[1:5], f"{WORD}\n", lines[6], "eight\n", *lines[8:]]
    repo.write("a.md", "".join(merged))
    env = {"GIT_DIFF_OPTS": "-u3"}
    place = "a.md: line 6: matches entry on line 3 of the list"

    staged = repo.check("--staged", env=env)
    merge = repo.commit("merge")
    ranged = repo.check("--range", f"{main}..{merge}", env=env)

    assert staged.stdout.splitlines() == [place]
    assert ranged.stdout.splitlines() == [f"{merge[:12]} {place}"]


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("--staged", "--text", "-"),
        ("--staged", WORD),
        (f"--{WORD}",),
        ("--text", f"/nonexistent/{WORD}"),
    ],
)
def test_wrong_use_is_an_error_that_repeats_no_argument(
    repo: Repo, args: tuple[str, ...]
) -> None:
    assert repo.check(*args).returncode == 2


def test_a_directory_that_is_no_repository_is_an_error(tmp_path: Path) -> None:
    words = tmp_path / "words.txt"
    words.write_text(WORDS)

    result = run_tool("--repo", str(tmp_path), "--words", str(words), "--staged")

    assert result.returncode == 2
    assert "--repo" in result.stderr


@pytest.mark.parametrize(
    "entry", ["re:zork(", "re:(?P<zork>a)(?P<zork>b)", "re:", "re:z*"]
)
def test_a_bad_expression_is_an_error_that_names_its_line(
    repo: Repo, entry: str
) -> None:
    repo.words.write_text(f"# list\n{entry}\n")

    result = repo.check("--staged")

    assert result.returncode == 2
    assert "line 2" in result.stderr


@pytest.mark.parametrize("content", [None, "", "# only a comment\n\n"])
def test_no_usable_list_skips_unless_words_are_required(
    repo: Repo, content: str | None
) -> None:
    if content is None:
        repo.words.unlink()
    else:
        repo.words.write_text(content)

    skipped = repo.check("--staged")
    assert skipped.returncode == 0
    assert "skipped" in skipped.stderr
    assert repo.check("--staged", "--require-words").returncode == 2


def test_the_list_is_found_by_option_then_variable_then_main_checkout(
    repo: Repo, tmp_path: Path
) -> None:
    linked = tmp_path / "linked"
    repo.commit()
    repo.git("worktree", "add", "-q", str(linked))
    default = repo.path / DEFAULT_LIST
    default.parent.mkdir(parents=True)
    default.write_text("alphaword\n")
    by_variable = tmp_path / "variable.txt"
    by_variable.write_text("betaword\n")
    env = {"LAMADIST_PRIVATE_WORDS": str(by_variable)}
    args = ("--repo", str(linked), "--text", "-")

    assert run_tool(*args, stdin="alphaword").returncode == 1
    assert run_tool(*args, stdin="alphaword", env=env).returncode == 0
    assert run_tool(*args, stdin="betaword", env=env).returncode == 1
    option = ("--words", str(repo.words))
    assert run_tool(*args, *option, stdin="betaword", env=env).returncode == 0
    assert run_tool(*args, *option, stdin=WORD, env=env).returncode == 1


def test_the_task_reads_a_relative_file_from_the_folder_of_the_caller(
    repo: Repo,
) -> None:
    (repo.path / "body.txt").write_text(WORD)
    env = {"MISE_CONFIG_ROOT": str(ROOT), "MISE_ORIGINAL_CWD": str(repo.path)}
    args = ("--words", str(repo.words), "--text", "body.txt")

    assert run_tool(*args, env=env, command=(str(TASK),)).returncode == 1


def test_the_task_passes_its_arguments_to_the_tool(repo: Repo) -> None:
    result = run_tool(
        "--words",
        str(repo.words),
        "--text",
        "-",
        stdin=WORD,
        env={"MISE_CONFIG_ROOT": str(ROOT)},
        command=(str(TASK),),
    )

    assert result.returncode == 1


def test_only_the_commit_hooks_run_the_check() -> None:
    config = (ROOT / ".config" / "hk.pkl").read_text()
    shared, hooks = config.split("\nhooks {", 1)

    assert "private_words.py" not in shared
    assert hooks.count("private_words.py --staged") == 1
    assert hooks.count("private_words.py --message") == 1
    for name in ("fix", "check"):
        body = hooks.split(f'["{name}"] {{', 1)[1].split("\n  }", 1)[0]
        assert "private" not in body
