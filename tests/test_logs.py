"""Тесты карточки «Журнал и проблемы»."""

from __future__ import annotations

from pathlib import Path

import pytest
from awgweb.services import logs


@pytest.mark.parametrize(
    "line",
    [
        "2026-12-16 20:47:57: Added 0 RU routes, removed 0, unchanged 8664, failed 0 (total 8664)",
        "2026-12-16 20:21:43 awg1: ICMP через туннель не проходит, но handshake 28s — не рестартим",
    ],
)
def test_not_errors(line: str) -> None:
    assert not logs.looks_like_error(line)


@pytest.mark.parametrize(
    "line",
    [
        "2026-12-16 20:21:43 awg1: ERROR handshake timeout",
        "Traceback (most recent call last):",
        "не удалось обновить маршруты",
    ],
)
def test_errors(line: str) -> None:
    assert logs.looks_like_error(line)


def test_logs_view_clean(cfg, monkeypatch) -> None:
    monkeypatch.setattr(logs, "failed_units", lambda: [])
    health = Path(cfg.log_tail_files[0][1])
    health.write_text(
        "2026-12-16 20:47:57: Added 0 RU routes, failed 0\n", encoding="utf-8"
    )
    data = logs.logs_view_uncached()
    assert data["badge_cls"] == "ok"
    assert data["failed"] == []
    assert data["failed_text"] == "нет"
    assert "failed 0" in data["tails"][0]["text"]


def test_logs_view_warn(cfg, monkeypatch) -> None:
    monkeypatch.setattr(logs, "failed_units", lambda: [])
    Path(cfg.log_tail_files[0][1]).write_text(
        "2026-12-16 20:47:57: ERROR ping failed\n", encoding="utf-8"
    )
    data = logs.logs_view_uncached()
    assert data["badge_cls"] == "warn"
    assert data["badge_text"] == "есть ошибки"


def test_logs_view_err(cfg, monkeypatch) -> None:
    monkeypatch.setattr(logs, "failed_units", lambda: ["awg-web.service"])
    data = logs.logs_view_uncached()
    assert data["badge_cls"] == "err"
    assert data["failed"] == ["awg-web.service"]
    assert data["failed_text"] == "awg-web.service"
    assert "journal" not in data


def test_logs_cache(cfg, monkeypatch) -> None:
    calls = {"n": 0}

    def fake() -> dict:
        calls["n"] += 1
        return {"badge_cls": "ok", "tails": []}

    monkeypatch.setattr(logs, "logs_view_uncached", fake)
    logs._logs_cache.update({"ts": 0.0, "data": None})
    assert logs.logs_view(max_age=60)["badge_cls"] == "ok"
    assert logs.logs_view(max_age=60)["badge_cls"] == "ok"
    assert calls["n"] == 1
