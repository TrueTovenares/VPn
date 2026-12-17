"""Единая настройка логирования панели."""

from __future__ import annotations

import logging
import sys


def setup_logging(level: int = logging.INFO) -> logging.Logger:
    """Инициализировать корневой логгер и вернуть логгер приложения.

    Повторный вызов безопасен: обработчики добавляются только один раз.
    """
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=level,
            format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
            stream=sys.stdout,
        )
    return logging.getLogger("awgweb")


def get_logger(name: str) -> logging.Logger:
    """Вернуть дочерний логгер ``awgweb.<name>``."""
    return logging.getLogger(f"awgweb.{name}")
