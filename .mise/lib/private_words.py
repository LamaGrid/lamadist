# SPDX-License-Identifier: Apache-2.0
"""Reject text that holds a word from a private, untracked list.

The repository is public.  This check looks at what a change adds to it:
the added lines, the new file names, the commit messages, and the text
of a pull request.  Text that already stands in the repository is not
checked.

The word list holds one entry on each line.  Blank lines and lines that
start with ``#`` are skipped.  A plain entry matches as a whole word, and
an entry that starts with ``re:`` is a Python regular expression.  Both
match in any letter case, and within one line.

Exit codes: 0 is clean, 1 is at least one match, and 2 is wrong use, a
Git error, a range without a commit, a bad expression, or no usable list
with ``--require-words``.

People paste this output, so it never holds an entry or a matched text.
An error repeats no argument, no Git message, and no expression, and a
file name that matches an entry is withheld.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import warnings
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Final, NamedTuple, NoReturn

WORDS_VARIABLE: Final = "LAMADIST_PRIVATE_WORDS"
DEFAULT_WORDS: Final = Path(".local/share/lamadist/private-words.txt")
# In an edited message, Git drops this line and everything below it.
SCISSORS: Final = "# ------------------------ >8 ------------------------"
DIFF_OPTIONS: Final = ("-r", "-M", "--no-ext-diff", "--no-textconv", "--no-relative")
# --text also covers files that an attribute or a NUL byte makes binary.
PATCH_OPTIONS: Final = (
    *("-p", "-U0", "--text", "--no-color", "--submodule=short"),
    *("--src-prefix=a/", "--dst-prefix=b/"),
)
HUNK: Final = re.compile(rb"@@ -[\d,]+ \+(\d+)(?:,\d+)? @@")
QUOTED: Final = re.compile(rb"\\([0-7]{3}|.)")
ESCAPES: Final = dict(zip(b"abtnvfr", b"\a\b\t\n\v\f\r"))


class CheckError(Exception):
    """The check cannot run.  The message is safe to paste."""


class Entry(NamedTuple):
    """One entry of the word list, known in output only by its line."""

    line: int
    pattern: re.Pattern[str]


class Added(NamedTuple):
    """One line that a change adds to a file."""

    path: str
    line: int
    text: str


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        """Leave out the message, which can quote an argument."""
        del message
        self.print_usage(sys.stderr)
        self.exit(2, "private-words: wrong use; see --help\n")


def _text(data: bytes) -> str:
    return data.decode("utf-8", "replace")


def _git(repo: Path, *args: str) -> bytes:
    # GIT_DIFF_OPTS overrides -U0, and a push sends no replacement object.
    env = {k: v for k, v in os.environ.items() if k != "GIT_DIFF_OPTS"}
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )
    except (OSError, ValueError) as err:
        raise CheckError("cannot run git") from err
    if result.returncode != 0:
        raise CheckError(
            f"git {args[0]} failed; --repo must name a Git checkout (a jj"
            " workspace is none, so name the main checkout), and a range must"
            " name commits in it"
        )
    return result.stdout


def _compile(line: int, entry: str) -> Entry:
    if entry.startswith("re:"):
        source = entry[len("re:") :].strip()
    else:
        source = rf"(?<!\w){re.escape(entry)}(?!\w)"
    try:
        with warnings.catch_warnings():
            # Python 3.10 warns, quoting the entry, where 3.11 fails.
            warnings.simplefilter("ignore")
            pattern = re.compile(source, re.IGNORECASE)
    except (re.error, OverflowError, RecursionError):
        # The cause can quote the expression.
        raise CheckError(f"bad expression on line {line} of the list") from None
    if pattern.search(""):
        raise CheckError(f"the entry on line {line} of the list matches empty text")
    return Entry(line, pattern)


def _words_path(repo: Path, option: Path | None) -> Path:
    if option is not None:
        return option
    if variable := os.environ.get(WORDS_VARIABLE):
        return Path(variable)
    common = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(os.fsdecode(common.removesuffix(b"\n"))).parent / DEFAULT_WORDS


def load_words(path: Path) -> list[Entry]:
    """Return the entries of the list, or none when there is no list."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as err:
        raise CheckError("cannot read the word list") from err
    return [
        _compile(number, line.strip())
        for number, line in enumerate(text.split("\n"), 1)
        if line.strip() and not line.strip().startswith("#")
    ]


def _unescape(match: re.Match[bytes]) -> bytes:
    code = match[1]
    if len(code) == 3:
        return bytes([int(code, 8) & 0xFF])
    return bytes([ESCAPES.get(code[0], code[0])])


def _header_path(field: bytes) -> str:
    """Return the path of a diff header, which Git can quote as in C."""
    field = field.removesuffix(b"\t")
    if field.startswith(b'"'):
        field = QUOTED.sub(_unescape, field[1:-1])
    return _text(field.removeprefix(b"b/"))


def added_lines(patch: bytes) -> Iterator[Added]:
    """Yield the lines that a patch without context lines adds."""
    path, number, in_hunk = "", 0, False
    for line in patch.split(b"\n"):
        if line.startswith(b"diff "):
            in_hunk = False
        elif hunk := HUNK.match(line):
            in_hunk = True
            number = int(hunk[1])
        elif in_hunk and line.startswith(b"+"):
            yield Added(path, number, _text(line[1:]))
            number += 1
        elif not in_hunk and line.startswith(b"+++ "):
            path = _header_path(line[len(b"+++ ") :])


def changed_names(status: bytes) -> list[tuple[str, bool]]:
    """Return each changed path, and whether the change makes the name."""
    fields = iter(_text(status).split("\0"))
    names = []
    for kind in fields:
        if not kind:
            continue
        path = next(fields)
        if kind[0] in "RC":
            path = next(fields)
        names.append((path, kind[0] in "ARC"))
    return names


def _matches(place: str, line: int, text: str, words: Sequence[Entry]) -> list[str]:
    return [
        f"{place}: line {line}: matches entry on line {entry.line} of the list"
        for entry in words
        if entry.pattern.search(text)
    ]


def check_lines(place: str, lines: Iterable[str], words: Sequence[Entry]) -> list[str]:
    """Return the matches in a text."""
    return [
        match
        for number, line in enumerate(lines, 1)
        for match in _matches(place, number, line, words)
    ]


def _place(number: int, path: str, words: Sequence[Entry]) -> str:
    """Return a name for a file that is safe to print."""
    if any(entry.pattern.search(path) for entry in words):
        return f"(name withheld, file {number} of the change)"
    return "".join(char if char.isprintable() else "?" for char in path)


def _hits(
    path: str, place: str, line: int, text: str, words: Sequence[Entry]
) -> list[tuple[tuple[str, str], str]]:
    """Return each match with a key that does not hold the file's number."""
    keys = _matches("", line, text, words)
    shown = _matches(place, line, text, words)
    return [((path, key), message) for key, message in zip(keys, shown)]


def _diff_hits(
    repo: Path, command: Sequence[str], words: Sequence[Entry]
) -> list[tuple[tuple[str, str], str]]:
    diff, *rest = command
    options = (diff, *DIFF_OPTIONS)
    status = _git(repo, *options, "--name-status", "-z", *rest)
    names = changed_names(status)
    places = {
        path: _place(number, path, words) for number, (path, _) in enumerate(names, 1)
    }
    found = [
        hit
        for path, is_new in names
        if is_new
        for hit in _hits(path + "\0name", f"{places[path]} name", 1, path, words)
    ]
    patch = _git(repo, *options, *PATCH_OPTIONS, *rest)
    for added in added_lines(patch):
        place = places.get(added.path, "(unknown file)")
        found += _hits(added.path, place, added.line, added.text, words)
    return found


def _check_diffs(
    repo: Path, commands: Iterable[Sequence[str]], words: Sequence[Entry]
) -> list[str]:
    """Return the matches that every diff has.

    A merge has one diff for each parent, and adds only what is new to all
    of them.  Git's combined diff would not do: it leaves out the content
    of a file that Git calls binary.
    """
    first, *others = (_diff_hits(repo, command, words) for command in commands)
    shared = [{key for key, _ in hits} for hits in others]
    return [shown for key, shown in first if all(key in keys for keys in shared)]


def _merge_heads(repo: Path) -> list[str]:
    """Return the commits that an unfinished merge brings in."""
    try:
        args = ("rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD")
        found = _git(repo, *args)
        data = Path(os.fsdecode(found.removesuffix(b"\n"))).read_bytes()
    except (CheckError, OSError):
        return []
    return _text(data).split()


def check_staged(repo: Path, words: Sequence[Entry]) -> list[str]:
    """Return the matches in what the index adds to HEAD.

    While a merge is unfinished, only what is new to every parent counts.
    """
    try:
        base = _git(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    except CheckError:
        # The first commit has no HEAD, so compare with the empty tree.
        base = _git(repo, "hash-object", "-t", "tree", "--stdin")
    parents = [_text(base).strip(), *_merge_heads(repo)]
    commands = [("diff-index", "--cached", parent) for parent in parents]
    return _check_diffs(repo, commands, words)


def check_message(text: str, words: Sequence[Entry], *, edited: bool) -> list[str]:
    """Return the matches in a message file.

    An edited message still holds Git's own comments, which can quote the
    branch, the file names, and the whole diff.  Git strips them after the
    hook, so they do not count.  Any other message is stored as it stands.
    """
    lines = text.split("\n")
    if edited:
        if SCISSORS in lines:
            lines = lines[: lines.index(SCISSORS)]
        lines = ["" if line.startswith("#") else line for line in lines]
    return check_lines("message", lines, words)


def _commit_id(repo: Path, name: str) -> str:
    revision = f"{name}^{{commit}}"
    found = _git(repo, "rev-parse", "--verify", "--end-of-options", revision)
    return _text(found).strip()


def check_range(repo: Path, span: str, words: Sequence[Entry]) -> list[str]:
    """Return the matches in each commit of BASE..TIP, oldest first."""
    base, _, tip = span.partition("..")
    if not base or not tip or tip.startswith("."):
        raise CheckError("the range must have the form BASE..TIP")
    ends = (_commit_id(repo, tip), "^" + _commit_id(repo, base))
    listing = _text(_git(repo, "rev-list", "--reverse", "--parents", *ends))
    commits = [line.split() for line in listing.splitlines()]
    if not commits:
        raise CheckError("the range holds no commit; is it reversed?")
    print(f"private-words: checking {len(commits)} commits", file=sys.stderr)
    found = []
    for commit, *parents in commits:
        # The stored message, so that no log setting can change it.
        message = _git(repo, "cat-file", "commit", commit).partition(b"\n\n")[2]
        matches = check_lines("message", _text(message).split("\n"), words)
        commands = [("diff-tree", parent, commit) for parent in parents]
        root = ("diff-tree", "--root", "--no-commit-id", commit)
        matches += _check_diffs(repo, commands or [root], words)
        found += [f"{commit[:12]} {match}" for match in matches]
    return found


def _read(file: str) -> str:
    try:
        data = sys.stdin.buffer.read() if file == "-" else Path(file).read_bytes()
    except (OSError, ValueError) as err:
        raise CheckError("cannot read the text to check") from err
    return _text(data)


def _parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = _Parser(
        prog="private-words",
        description="Reject text that holds a word from a private list.",
        allow_abbrev=False,
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--staged", action="store_true", help="check what the Git index adds"
    )
    mode.add_argument("--message", metavar="FILE", help="check a commit message file")
    mode.add_argument(
        "--range", metavar="BASE..TIP", help="check each commit in the range"
    )
    mode.add_argument(
        "--text",
        metavar="FILE",
        help="check a pull request title or body; - reads standard input",
    )
    parser.add_argument(
        "--repo", metavar="DIR", type=Path, default=Path(), help="the Git checkout"
    )
    parser.add_argument("--words", metavar="FILE", type=Path, help="the word list")
    parser.add_argument(
        "--require-words", action="store_true", help="fail when there is no word list"
    )
    return parser.parse_args(argv)


def _run(args: argparse.Namespace) -> list[str]:
    words = load_words(_words_path(args.repo, args.words))
    if not words:
        if args.require_words:
            raise CheckError("the word list is missing or empty")
        print(
            "private-words: check skipped: the word list is missing or empty",
            file=sys.stderr,
        )
        return []
    if args.staged:
        return check_staged(args.repo, words)
    if args.range is not None:
        return check_range(args.repo, args.range, words)
    if args.message is not None:
        # Git sets this editor for its hooks when it opens none.
        edited = os.environ.get("GIT_EDITOR") != ":"
        return check_message(_read(args.message), words, edited=edited)
    return check_lines("text", _read(args.text).split("\n"), words)


def main(argv: Sequence[str]) -> int:
    """Run one mode, print its matches, and return the exit code."""
    args = _parse(argv)
    try:
        found = _run(args)
    except CheckError as err:
        print(f"private-words: {err}", file=sys.stderr)
        return 2
    for match in found:
        # A file name need not fit the encoding of the terminal.
        print(match.encode("ascii", "backslashreplace").decode("ascii"))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
