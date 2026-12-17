"""Тесты загрузки и валидации конфигурации."""

from __future__ import annotations

from pathlib import Path

import pytest
from awgweb.core.config import ConfigError, PanelConfig, load_config


def test_load_config_defaults() -> None:
    cfg = load_config({"WEB_PASSWORD": "pw"})
    assert cfg.web_user == "admin"
    assert cfg.web_port == 51821
    assert cfg.awg_conf == "/etc/amnezia/amneziawg/awg0.conf"
    assert cfg.awg1_conf == "/etc/amnezia/amneziawg/awg1.conf"
    assert cfg.clients_dir == "/etc/amnezia/amneziawg/clients"


def test_load_config_env_overrides(tmp_path: Path) -> None:
    cert = tmp_path / "server.crt"
    key = tmp_path / "server.key"
    cert.write_text("crt")
    key.write_text("key")
    cfg = load_config(
        {
            "WEB_USER": "u",
            "WEB_PASSWORD": "pw",
            "WEB_PORT": "51899",
            "WEB_BIND": "127.0.0.1",
            "WEB_TLS_CERT": str(cert),
            "WEB_TLS_KEY": str(key),
            "AWG_LISTEN_PORT": "5555",
            "EXTERNAL_ENDPOINT": "203.0.113.1",
            "INTERNAL_ENDPOINT": "192.168.1.2",
        }
    )
    assert cfg.web_user == "u"
    assert cfg.web_port == 51899
    assert cfg.web_bind == "127.0.0.1"
    assert cfg.tls_cert == str(cert)
    assert cfg.listen_port == "5555"
    assert cfg.external_endpoint == "203.0.113.1"
    assert cfg.internal_endpoint == "192.168.1.2"


def test_password_file(tmp_path: Path) -> None:
    password_file = tmp_path / "web.pass"
    password_file.write_text(" from-file \n")
    cfg = load_config({"WEB_PASSWORD_FILE": str(password_file)})
    assert cfg.web_password == "from-file"


def test_missing_password_raises() -> None:
    with pytest.raises(ConfigError, match="WEB_PASSWORD"):
        load_config({})


def test_bad_port_raises() -> None:
    with pytest.raises(ConfigError, match="WEB_PORT"):
        load_config({"WEB_PASSWORD": "pw", "WEB_PORT": "abc"})


def test_incomplete_tls_raises(tmp_path: Path) -> None:
    cert = tmp_path / "server.crt"
    cert.write_text("crt")
    with pytest.raises(ConfigError, match="TLS"):
        load_config({"WEB_PASSWORD": "pw", "WEB_TLS_CERT": str(cert)})


def test_custom_paths_preserved(tmp_path: Path) -> None:
    cfg = PanelConfig(
        awg_conf=str(tmp_path / "custom.conf"),
        clients_dir=str(tmp_path / "clients"),
        config_dir=str(tmp_path),
    )
    assert cfg.awg_conf == str(tmp_path / "custom.conf")
    assert cfg.clients_dir == str(tmp_path / "clients")
    assert cfg.awg1_conf == str(tmp_path / "awg1.conf")
