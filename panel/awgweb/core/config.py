"""Конфигурация панели AWG Router.

Все параметры окружения читаются и валидируются в одном месте.
Сервисы получают типизированный объект :class:`PanelConfig` через
:func:`get_config`.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field


class ConfigError(RuntimeError):
    """Ошибка конфигурации, обнаруженная при запуске."""


@dataclass
class PanelConfig:
    """Настройки веб-панели и путей на роутере."""

    # HTTP/HTTPS и авторизация
    web_user: str = "admin"
    web_password: str = ""
    web_password_file: str = ""
    web_port: int = 51821
    web_bind: str = "0.0.0.0"
    tls_cert: str = ""
    tls_key: str = ""
    max_content_length: int = 64 * 1024

    # AmneziaWG
    config_dir: str = "/etc/amnezia/amneziawg"
    clients_dir: str = ""
    awg_conf: str = ""
    awg1_conf: str = ""
    listen_port: str = ""
    external_endpoint: str = ""
    internal_endpoint: str = ""
    dns: str = "1.1.1.1"
    mtu: int = 1280
    subnet_prefix: str = "10.8.0."
    client_allowed_ips: str = "0.0.0.0/0"
    persistent_keepalive: int = 25

    # Состояние и история
    peer_db: str = "/var/lib/awg-web/peers.db"
    peer_info_file: str = "/var/lib/awg-web/peer-info.json"
    ext_ip_cache_file: str = "/var/lib/awg-web/last-external-ip"
    history_step: int = 120
    peer_mac_ttl: int = 120
    ext_ip_ttl: int = 600
    ext_ip_retry: int = 120
    ext_ip_providers: tuple[str, ...] = (
        "https://api.ipify.org",
        "https://icanhazip.com",
        "https://ifconfig.me",
    )
    hs_ok_age: int = 180
    hs_err_age: int = 86400

    # Логи
    log_tail_files: tuple[tuple[str, str], ...] = (
        ("awg-health", "/var/log/awg-health.log"),
        ("ru-routes", "/var/log/ru-routes-update.log"),
    )
    logs_cache_age: int = 15
    logs_api_cache_age: int = 5

    # RU-маршруты
    ru_script: str = "/usr/local/bin/update-ru-routes.sh"
    ru_lock: str = "/run/update-ru-routes.lock"
    ru_table: str = "100"
    ru_gateway: str = "192.168.89.1"
    ru_list_file: str = "/var/lib/ru-routes/ru-aggregated.zone"
    ru_log: str = "/var/log/ru-routes-update.log"

    # systemd
    iface_services: dict[str, str] = field(
        default_factory=lambda: {
            "awg0": "awg-quick@awg0",
            "awg1": "awg-quick@awg1",
        }
    )
    rules_service: str = "awg-rules.service"
    upstream_service: str = "awg-quick@awg1"

    # Защита от перебора пароля
    fail_window: int = 600
    fail_max: int = 10

    def __post_init__(self) -> None:
        """Дописать производные пути, если они не заданы явно."""
        if not self.awg_conf:
            self.awg_conf = os.path.join(self.config_dir, "awg0.conf")
        if not self.awg1_conf:
            self.awg1_conf = os.path.join(self.config_dir, "awg1.conf")
        if not self.clients_dir:
            self.clients_dir = os.path.join(self.config_dir, "clients")


def load_config(env: Mapping[str, str] | None = None) -> PanelConfig:
    """Собрать и провалидировать конфигурацию из переменных окружения.

    Параметры:
        env: словарь переменных окружения; по умолчанию ``os.environ``.

    Возвращает:
        Готовый :class:`PanelConfig`.

    Исключения:
        ConfigError: нет пароля, некорректный порт или неполная TLS-пара.
    """
    source = os.environ if env is None else env
    password_file = source.get("WEB_PASSWORD_FILE", "")
    password = source.get("WEB_PASSWORD", "")
    if not password and password_file and os.path.exists(password_file):
        with open(password_file, encoding="utf-8") as fh:
            password = fh.read().strip()
    if not password:
        raise ConfigError("WEB_PASSWORD or WEB_PASSWORD_FILE is required")

    raw_port = source.get("WEB_PORT", "51821")
    try:
        web_port = int(raw_port)
    except ValueError as exc:
        raise ConfigError(f"WEB_PORT must be an integer, got {raw_port!r}") from exc

    tls_cert = source.get("WEB_TLS_CERT", "")
    tls_key = source.get("WEB_TLS_KEY", "")
    if (tls_cert or tls_key) and not (
        tls_cert
        and tls_key
        and os.path.exists(tls_cert)
        and os.path.exists(tls_key)
    ):
        raise ConfigError(
            "WEB_TLS_CERT/WEB_TLS_KEY set but certificate files are missing"
        )

    return PanelConfig(
        web_user=source.get("WEB_USER", "admin"),
        web_password=password,
        web_password_file=password_file,
        web_port=web_port,
        web_bind=source.get("WEB_BIND", "0.0.0.0"),
        tls_cert=tls_cert,
        tls_key=tls_key,
        listen_port=source.get("AWG_LISTEN_PORT", ""),
        external_endpoint=source.get("EXTERNAL_ENDPOINT", ""),
        internal_endpoint=source.get("INTERNAL_ENDPOINT", ""),
    )


_config: PanelConfig | None = None


def get_config() -> PanelConfig:
    """Вернуть текущую конфигурацию (лениво загружая её при первом вызове)."""
    global _config
    if _config is None:
        _config = load_config()
    return _config


def set_config(cfg: PanelConfig | None) -> None:
    """Подменить конфигурацию (используется фабрикой приложения и тестами)."""
    global _config
    _config = cfg
