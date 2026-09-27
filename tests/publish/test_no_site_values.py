# SPDX-License-Identifier: Apache-2.0
"""Test data must hold only neutral values.

Every mirror host in these tests is under example.invalid or is a
documentation address, every port comes from one small fixed set, and the
user is "tester".  Loopback addresses appear only where a real local
server has to listen.  The scan reads the other test files in this
directory as text.
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SCANNED = sorted(p for p in HERE.glob("*.py") if p != Path(__file__).resolve())
DOC_NETS = [
    ipaddress.ip_network(n)
    for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")
]
LOOPBACK = {"127.0.0.1", "127.0.0.2"}
# The ports test data may name: the fixed pair and the range's two edges.
PORTS = {"18080", "18081", "18082", "65535", "65536"}
TLDS = r"(?:com|net|org|io|dev|lan|local|internal|home|corp|cluster|svc|example)"
INVALID = re.compile(r"[a-z0-9.-]+\.invalid\b", re.IGNORECASE)
HOSTNAME = re.compile(rf"\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.{TLDS}\b", re.IGNORECASE)
IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
BRACKETED = re.compile(r"\[([0-9A-Fa-f]*:[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*)\]")
URL_HOST = re.compile(r"https?://([^/:\s\"'\[{]+)")
HOME_PATH = re.compile(r"/home/(\w+)")
PORT = re.compile(r":(\d{4,5})\b")
USER = re.compile(
    r"(?:PUBLISH_USER[\"']?\s*[:,=]\s*|--user[\"']?,\s*|rclone_env\([^,]+,\s*)\"([^\"]+)\""
)


def _doc_address(text: str) -> bool:
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return False
    return any(addr in net for net in DOC_NETS)


def _addresses(text: str) -> list[str]:
    """Addresses and URL hosts that are neither loopback nor documentation."""
    found = [
        f"address {t}"
        for t in IPV4.findall(text)
        if t not in LOOPBACK and not _doc_address(t)
    ]
    found += [
        f"address [{t}]"
        for t in BRACKETED.findall(text)
        if ":" in t and not _doc_address(t)
    ]
    found += [
        f"url host {h}"
        for h in URL_HOST.findall(text)
        if h != "host.invalid" and h not in LOOPBACK and not _doc_address(h)
    ]
    return found


def _names(text: str) -> list[str]:
    """Host names, ports, users, and home directories outside the neutral set."""
    found = [f"host {t}" for t in HOSTNAME.findall(text) if t != "github.com"]
    found += [f"port {p}" for p in PORT.findall(text) if p not in PORTS]
    found += [
        f"user {u}"
        for u in USER.findall(text)
        if u != "tester" and not u.startswith("LAMADIST_")
    ]
    found += [f"home path {n}" for n in HOME_PATH.findall(text) if n != "tester"]
    return found


def _scan(text: str) -> list[str]:
    text = INVALID.sub("host.invalid", text)
    return _addresses(text) + _names(text)


def test_the_scan_rejects_what_it_exists_to_reject() -> None:
    assert _scan("http://cache.example.com:8080/x") != []
    # Built from parts so this file holds no real-looking address itself.
    private_v4 = str(ipaddress.IPv4Address(0x0A010203))
    private_v6 = f"[{ipaddress.IPv6Address((0xFD << 120) | 1)}]"
    assert _scan(f'"{private_v4}:18080:18081"') != []
    assert _scan(f'"{private_v6}:18080:18081"') != []
    assert _scan('"cache.example:18080:18081"') != []
    assert _scan('"cache.example.invalid:8080:8081"') != []
    assert _scan('"LAMADIST_PUBLISH_USER": "publish"') != []
    assert _scan('HOME": "/home/runner"') != []
    assert _scan('HOME": "/home/tester"') == []
    assert _scan('"cache.example.invalid:18080:18081"') == []
    assert _scan('"192.0.2.9:18080:18081" "[2001:db8::1]:18080:18081"') == []
    assert _scan('"LAMADIST_PUBLISH_USER": "tester"') == []


@pytest.mark.parametrize("path", SCANNED, ids=lambda p: p.name)
def test_test_data_holds_only_neutral_values(path: Path) -> None:
    assert _scan(path.read_text()) == []
