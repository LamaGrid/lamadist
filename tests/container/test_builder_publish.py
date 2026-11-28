# SPDX-License-Identifier: Apache-2.0
"""Text checks that the builder image bakes in the mirror publish script.

The CI publish steps run publish.py from the image, never from the
checkout, so code the build runs cannot rewrite it.  The final stage must
copy it from the build context to one fixed path, root-owned and mode
0644, before the image switches to the builder user.  Nothing here builds
the image.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = (ROOT / "container" / "Dockerfile").read_text()
BAKED = "/usr/local/lib/lamadist/publish.py"
COPY = f"COPY --chmod=0644 publish/publish.py {BAKED}"


def _final() -> str:
    return re.split(r"(?m)^FROM ubuntu:22\.04$", DOCKERFILE)[-1]


def test_the_build_context_holds_the_script() -> None:
    assert (ROOT / "container" / "publish" / "publish.py").is_file()


def test_the_final_image_copies_the_script_to_one_fixed_path() -> None:
    copies = [
        ln for ln in _final().splitlines() if ln.startswith("COPY") and "publish" in ln
    ]
    assert copies == [COPY]


def test_the_script_is_copied_as_root_before_the_builder_user() -> None:
    final = _final()
    assert final.index(COPY) < final.index("USER builder")
    assert "USER " not in final[: final.index(COPY)]


def test_the_image_runs_the_baked_script_once_as_builder() -> None:
    """The smoke step is the first run of publish.py in the image, under
    the image's Python 3.10, as the user the jobs run: ``--help`` exits 0
    before the script reads its inputs or opens a connection."""
    final = _final()
    after = re.sub(r"\\\n\s*", " ", final.split("\nUSER builder\n", 1)[1])
    runs = [ln for ln in after.splitlines() if ln.startswith("RUN ") and BAKED in ln]
    assert len(runs) == 1, runs
    commands = re.split(r"\s*&&\s*", runs[0].removeprefix("RUN ").strip())
    assert f"/usr/bin/python3 -I {BAKED} --help >/dev/null" in commands
    assert "/usr/local/bin/rclone version >/dev/null" in commands
    assert not re.search(r"\|\||;", runs[0])
