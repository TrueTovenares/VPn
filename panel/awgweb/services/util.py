"""Общие утилиты: форматирование, проверки IP, атомарная запись, команды."""

from __future__ import annotations

import contextlib
import ipaddress
import os
import re
import subprocess
import tempfile
from typing import Any

from awgweb.core.logging import get_logger

logger = get_logger("util")


def valid_ipv4(value: str | None) -> bool:
    """Проверить, что строка — корректный IPv4-адрес."""
    try:
        ipaddress.IPv4Address(value or "")
        return True
    except (ipaddress.AddressValueError, ValueError, TypeError):
        return False


def is_lan_ip(ip: str) -> bool:
    """Проверить, относится ли IPv4-адрес к частным (локальным) сетям."""
    try:
        return ipaddress.IPv4Address(ip).is_private
    except (ipaddress.AddressValueError, ValueError, TypeError):
        return False


def atomic_write(path: str, text: str, mode: int = 0o600) -> None:
    """Атомарно записать файл: временный файл рядом + ``os.replace``."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=directory, prefix=".tmp-", suffix="-" + os.path.basename(path)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def human_bytes(n: float) -> str:
    """Отформатировать количество байт в человекочитаемом виде."""
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def ru_duration(sec: float) -> str:
    """Отформатировать длительность по-русски (дни/часы/минуты/секунды)."""
    total = int(sec)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days} дн")
    if hours:
        parts.append(f"{hours} ч")
    if minutes and not days:
        parts.append(f"{minutes} мин")
    if seconds and not days and not hours:
        parts.append(f"{seconds} сек")
    return " ".join(parts) or "0 сек"


def run_cmd(cmd: list[str], timeout: int = 6) -> subprocess.CompletedProcess[Any] | None:
    """Запустить команду без исключений; вернуть результат или ``None``."""
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("command failed: %s: %s", cmd, exc)
        return None


def parse_ago(text: str) -> int | None:
    """Перевести строку ``awg show`` вида «1 minute, 2 seconds» в секунды."""
    mult = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800}
    total, found = 0, False
    for num, unit in re.findall(r"(\d+)\s+(second|minute|hour|day|week)s?", text):
        total += int(num) * mult[unit]
        found = True
    return total if found else None


def to_bytes(value: float, unit: str) -> int:
    """Перевести значение с единицей измерения из вывода ``awg`` в байты."""
    mult = {
        "B": 1,
        "KIB": 1024,
        "MIB": 1024**2,
        "GIB": 1024**3,
        "TIB": 1024**4,
        "KB": 1000,
        "MB": 1000**2,
        "GB": 1000**3,
        "TB": 1000**4,
    }
    return int(value * mult.get(unit.upper(), 1))
