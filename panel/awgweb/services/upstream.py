"""Проверка и безопасное сохранение upstream-конфига awg1.conf."""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import tempfile
import time

from awgweb.core.config import get_config
from awgweb.core.logging import get_logger
from awgweb.services.util import atomic_write

logger = get_logger("upstream")


def validate_upstream(text: str) -> tuple[bool, str]:
    """Проверить, что конфиг содержит обязательные секции и поля."""
    stripped = text.strip()
    if not stripped:
        return False, "пустой конфиг"
    for marker in ("[Interface]", "[Peer]", "PrivateKey", "PublicKey", "Endpoint"):
        if marker not in stripped:
            return False, f"в конфиге нет {marker}"
    return True, ""


def test_upstream(text: str) -> tuple[bool, str]:
    """Проверить синтаксис конфига через ``awg-quick strip``."""
    fd, tmp = tempfile.mkstemp(prefix="awg1-test-", suffix=".conf")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        result = subprocess.run(
            ["awg-quick", "strip", tmp], capture_output=True, timeout=10
        )
        return result.returncode == 0, (result.stderr or result.stdout).decode(
            errors="ignore"
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def wait_handshake(max_sec: int = 25) -> bool:
    """Подождать появления handshake на awg1 (после перезапуска сервиса)."""
    deadline = time.time() + max_sec
    while time.time() < deadline:
        try:
            out = subprocess.check_output(
                ["awg", "show", "awg1"], timeout=5, stderr=subprocess.DEVNULL
            ).decode()
            if any(
                "latest handshake" in line and "ago" in line
                for line in out.splitlines()
            ):
                return True
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("handshake poll failed: %s", exc)
        time.sleep(2)
    return False


def save_upstream(text: str) -> tuple[bool, str, str | None]:
    """Провалидировать, сохранить awg1.conf и перезапустить awg1 с откатом.

    Возвращает:
        Кортеж ``(успех, сообщение, путь_бэкапа)``.
    """
    cfg = get_config()
    message, ok, backup_path = None, True, None
    if "Table = off" not in text:
        text = text.replace("[Interface]", "[Interface]\nTable = off")

    valid, error = validate_upstream(text)
    if not valid:
        return False, f"Не сохранено: {error}", None
    syntax_ok, syntax_error = test_upstream(text)
    if not syntax_ok:
        return False, (
            f"Не сохранено: awg-quick strip ругается — {syntax_error[:300]}"
        ), None

    timestamp = time.strftime("%Y%m%d-%H%M%S")
    backup_path = f"{cfg.awg1_conf}.bak.{timestamp}"
    try:
        if os.path.exists(cfg.awg1_conf):
            shutil.copy2(cfg.awg1_conf, backup_path)
        atomic_write(cfg.awg1_conf, text + "\n")
        subprocess.run(
            ["systemctl", "restart", cfg.upstream_service], check=True, timeout=30
        )
        subprocess.run(
            ["systemctl", "restart", cfg.rules_service], timeout=30
        )
        time.sleep(2)
        if wait_handshake(25):
            message = "Конфиг сохранён, awg1 перезапущен, handshake есть."
        else:
            raise RuntimeError("handshake не появился за 25 сек")
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        logger.warning("upstream save failed: %s", exc)
        ok = False
        if os.path.exists(backup_path):
            try:
                shutil.copy2(backup_path, cfg.awg1_conf)
                os.chmod(cfg.awg1_conf, 0o600)
                subprocess.run(
                    ["systemctl", "restart", cfg.upstream_service], timeout=30
                )
                subprocess.run(
                    ["systemctl", "restart", cfg.rules_service], timeout=30
                )
                message = f"Не сохранено ({exc}) — конфиг откачен к бэкапу."
            except (OSError, subprocess.SubprocessError) as rollback_exc:
                message = f"Ошибка ({exc}); откат не удался: {rollback_exc}"
        else:
            message = f"Ошибка при сохранении: {exc}"
    return ok, message or "", backup_path


def read_upstream() -> str:
    """Прочитать текущий awg1.conf (для формы редактирования)."""
    cfg = get_config()
    try:
        with open(cfg.awg1_conf, encoding="utf-8") as fh:
            return fh.read()
    except OSError as exc:
        return f"# не удалось прочитать {cfg.awg1_conf}: {exc}"
