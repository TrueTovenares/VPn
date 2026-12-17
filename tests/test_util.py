"""Тесты общих утилит."""

from __future__ import annotations

import os
from pathlib import Path

from awgweb.services.util import (
    atomic_write,
    human_bytes,
    is_lan_ip,
    parse_ago,
    ru_duration,
    to_bytes,
    valid_ipv4,
)


def test_valid_ipv4() -> None:
    assert valid_ipv4("192.168.1.1")
    assert not valid_ipv4("256.1.1.1")
    assert not valid_ipv4("")
    assert not valid_ipv4(None)


def test_is_lan_ip() -> None:
    assert is_lan_ip("192.168.89.175")
    assert is_lan_ip("10.8.0.2")
    assert not is_lan_ip("8.8.8.8")
    assert not is_lan_ip("bad")


def test_human_bytes() -> None:
    assert human_bytes(0) == "0 B"
    assert human_bytes(1023) == "1023 B"
    assert human_bytes(1024) == "1.0 KiB"
    assert human_bytes(1024**2) == "1.0 MiB"


def test_ru_duration() -> None:
    assert ru_duration(0) == "0 сек"
    assert ru_duration(45) == "45 сек"
    assert ru_duration(90) == "1 мин 30 сек"
    assert ru_duration(3600) == "1 ч"
    assert ru_duration(86400 + 3600) == "1 дн 1 ч"


def test_parse_ago() -> None:
    assert parse_ago("1 minute, 2 seconds") == 62
    assert parse_ago("2 hours") == 7200
    assert parse_ago("no time") is None


def test_to_bytes() -> None:
    assert to_bytes(1, "B") == 1
    assert to_bytes(1.5, "KiB") == 1536
    assert to_bytes(1, "MiB") == 1024**2
    assert to_bytes(1, "KB") == 1000


def test_atomic_write(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "file.conf"
    atomic_write(str(target), "first", mode=0o600)
    assert target.read_text() == "first"
    assert os.stat(target).st_mode & 0o777 == 0o600
    atomic_write(str(target), "second")
    assert target.read_text() == "second"
    assert not [p for p in target.parent.iterdir() if p.name.startswith(".tmp-")]
