# SPDX-License-Identifier: Apache-2.0
"""Lint the weekly security auto-patch workflow skeleton."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Final

import pytest
import yaml

ROOT: Final = Path(__file__).resolve().parents[2]
WORKFLOW: Final = ROOT / ".github" / "workflows" / "security-autopatch.yml"

SHA_REF: Final = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
IPV4: Final = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
LOCAL_HOST: Final = re.compile(r"\b[\w-]+\.local\b")
FORBIDDEN_TRIGGERS: Final = ("pull_request_target", "workflow_run")


@pytest.fixture(scope="module")
def text() -> str:
    return WORKFLOW.read_text()


@pytest.fixture(scope="module")
def wf(text: str) -> dict[str, Any]:
    loaded = yaml.safe_load(text)
    assert isinstance(loaded, dict)
    return loaded


def triggers(wf: dict[Any, Any]) -> dict[str, Any]:
    # PyYAML (YAML 1.1) parses the bare key `on` as the boolean True.
    on = wf["on"] if "on" in wf else wf[True]
    assert isinstance(on, dict)
    return on


def jobs(wf: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return wf["jobs"]


def test_exactly_one_schedule_entry(wf: dict[str, Any]) -> None:
    assert len(triggers(wf)["schedule"]) == 1


def test_schedule_is_saturday_0317_new_york(wf: dict[str, Any]) -> None:
    entry = triggers(wf)["schedule"][0]
    assert entry["timezone"] == "America/New_York"
    minute, hour, dom, month, dow = str(entry["cron"]).split()
    assert (minute, hour, dom, month, dow) == ("17", "3", "*", "*", "6")
    assert minute != "0"


def test_manual_dispatch_is_available(wf: dict[str, Any]) -> None:
    assert "workflow_dispatch" in triggers(wf)


@pytest.mark.parametrize("name", FORBIDDEN_TRIGGERS)
def test_no_privileged_contributor_triggers(text: str, name: str) -> None:
    assert name not in text


def test_workflow_permissions_are_read_only_contents(wf: dict[str, Any]) -> None:
    assert wf["permissions"] == {"contents": "read"}


def test_one_run_at_a_time(wf: dict[str, Any]) -> None:
    assert wf["concurrency"]["group"]


def test_every_action_is_pinned_by_sha(wf: dict[str, Any]) -> None:
    refs = [
        step["uses"]
        for job in jobs(wf).values()
        for step in job.get("steps", [])
        if "uses" in step
    ]
    for ref in refs:
        assert SHA_REF.match(ref), ref


def test_no_workflow_level_secret(text: str, wf: dict[str, Any]) -> None:
    assert "secrets." not in text
    assert "env" not in wf or "secrets" not in str(wf["env"])


def test_no_self_hosted_runner(wf: dict[str, Any]) -> None:
    for job in jobs(wf).values():
        assert job["runs-on"] == "ubuntu-latest"


def test_no_site_term(text: str) -> None:
    assert not IPV4.search(text)
    assert not LOCAL_HOST.search(text)


def test_skew_job_has_no_write_permission(wf: dict[str, Any]) -> None:
    skew = jobs(wf)["skew"]
    assert "write" not in str(skew.get("permissions", {}))


def test_skew_width_is_set_in_one_place(text: str) -> None:
    assert len(re.findall(r"SKEW_MINUTES", text)) >= 1
    assert len(re.findall(r"SKEW_MINUTES:\s*['\"]?\d+", text)) == 1
