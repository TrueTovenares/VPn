"""Карточка «Журнал и проблемы»: сбойные юниты и хвосты логов служб."""

from __future__ import annotations

import os
import re
import threading
import time
from typing import Any

from awgweb.core.config import get_config
from awgweb.core.logging import get_logger
from awgweb.services.util import run_cmd

logger = get_logger("logs")

_logs_cache: dict[str, Any] = {"ts": 0.0, "data": None}
_logs_lock = threading.Lock()


def looks_like_error(line: str) -> bool:
    """Похожа ли строка на настоящую ошибку, а не на «failed 0»."""
    if re.search(r"\bfailed\s+0\b", line, re.I):
        return False
    return bool(
        re.search(
            r"\bERROR\b|\bCRITICAL\b|Traceback|\bfailed\b|\bfailure\b|ошибк|не удалось",
            line,
            re.I,
        )
    )


def tail_lines(path: str, count: int = 4) -> list[str]:
    """Вернуть последние ``count`` непустых строк файла (читая только хвост)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 16384))
            data = fh.read().decode("utf-8", errors="replace")
        lines = [ln.rstrip() for ln in data.splitlines() if ln.strip()]
        return lines[-count:]
    except OSError as exc:
        logger.debug("cannot read log %s: %s", path, exc)
        return []


def failed_units() -> list[str]:
    """Список упавших systemd-юнитов (``systemctl --failed``)."""
    result = run_cmd(
        ["systemctl", "--failed", "--plain", "--no-legend", "--no-pager"]
    )
    if not result or result.returncode != 0:
        return []
    units = []
    for line in (result.stdout or b"").decode(errors="ignore").splitlines():
        parts = line.split()
        if parts and re.match(
            r"^[\w@:.-]+\.(service|timer|socket|mount|path|slice)$", parts[0]
        ):
            units.append(parts[0])
    return units


def logs_view_uncached() -> dict[str, Any]:
    """Собрать свежие данные для карточки журнала (без кэша)."""
    cfg = get_config()
    failed = failed_units()
    tails = []
    tail_err = False
    for label, path in cfg.log_tail_files:
        lines = tail_lines(path)
        if any(looks_like_error(line) for line in lines):
            tail_err = True
        tails.append({"label": label, "text": "\n".join(lines) if lines else "—"})
    if failed:
        badge_cls, badge_text = "err", "есть сбои"
    elif tail_err:
        badge_cls, badge_text = "warn", "есть ошибки"
    else:
        badge_cls, badge_text = "ok", "чисто"
    return {
        "failed": failed,
        "failed_text": ", ".join(failed) if failed else "нет",
        "tails": tails,
        "badge_cls": badge_cls,
        "badge_text": badge_text,
    }


def logs_view(max_age: float | None = None) -> dict[str, Any]:
    """Вернуть данные журнала с коротким кэшем (по умолчанию из конфига)."""
    cfg = get_config()
    ttl = cfg.logs_cache_age if max_age is None else max_age
    with _logs_lock:
        cached = _logs_cache["data"]
        if cached is not None and time.time() - _logs_cache["ts"] < ttl:
            return cached
    data = logs_view_uncached()
    with _logs_lock:
        _logs_cache.update({"ts": time.time(), "data": data})
    return data
