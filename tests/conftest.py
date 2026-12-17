"""Общие фикстуры тестов: временная конфигурация и Flask-клиент."""

from __future__ import annotations

import base64
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PANEL_DIR = ROOT / "panel"
if str(PANEL_DIR) not in sys.path:
    sys.path.insert(0, str(PANEL_DIR))

from awgweb.core.config import PanelConfig, set_config  # noqa: E402
from awgweb.services import logs, stats, system  # noqa: E402
from awgweb.web.app import clear_rate_limits, create_app  # noqa: E402

AWG0_CONF = """[Interface]
PrivateKey = xxx
ListenPort = 51820

# Name = peer_abc
[Peer]
PublicKey = PUB1
AllowedIPs = 10.8.0.2/32
PersistentKeepalive = 25
"""


@pytest.fixture
def cfg(tmp_path: Path) -> PanelConfig:
    """Изолированная конфигурация с временными путями и одним пиром."""
    config_dir = tmp_path / "etc"
    config_dir.mkdir()
    clients_dir = config_dir / "clients"
    clients_dir.mkdir()
    (config_dir / "awg0.conf").write_text(AWG0_CONF, encoding="utf-8")
    (config_dir / "awg1.conf").write_text(
        "[Interface]\nPrivateKey = x\n\n[Peer]\nPublicKey = y\nEndpoint = 1.2.3.4:51820\n",
        encoding="utf-8",
    )
    for filename in ("peer_abc.conf", "peer_abc-local.conf"):
        (clients_dir / filename).write_text(
            "[Interface]\nAddress = 10.8.0.2/32\n", encoding="utf-8"
        )

    config = PanelConfig(
        web_user="tester",
        web_password="secret",
        config_dir=str(config_dir),
        peer_db=str(tmp_path / "peers.db"),
        peer_info_file=str(tmp_path / "peer-info.json"),
        ext_ip_cache_file=str(tmp_path / "last-external-ip"),
        log_tail_files=(("awg-health", str(tmp_path / "health.log")),),
        ru_script=str(tmp_path / "update-ru.sh"),
        ru_lock=str(tmp_path / "ru.lock"),
        ru_list_file=str(tmp_path / "ru.zone"),
        ru_log=str(tmp_path / "ru.log"),
        external_endpoint="80.12.34.56",
        internal_endpoint="192.168.89.245",
        listen_port="51820",
    )
    set_config(config)
    logs._logs_cache.update({"ts": 0.0, "data": None})
    stats.reset_state()
    system.reset_state()
    clear_rate_limits()
    yield config
    set_config(None)


@pytest.fixture
def peer_samples(cfg: PanelConfig) -> int:
    """Заполнить базу статистикой одного пира за последние 2 часа."""
    now = int(time.time())
    conn = stats.db_connect()
    conn.execute(
        "INSERT INTO peers(public_key, name, first_seen, last_seen) VALUES(?,?,?,?)",
        ("PUB1", "peer_abc", now - 7200, now),
    )
    peer_id = conn.execute(
        "SELECT id FROM peers WHERE public_key='PUB1'"
    ).fetchone()["id"]
    conn.executemany(
        "INSERT INTO peer_samples(peer_id, ts, rx_bytes, tx_bytes) VALUES(?,?,?,?)",
        [
            (peer_id, now - 7200, 1000, 500),
            (peer_id, now - 3600, 2_000_000, 900_000),
            (peer_id, now - 1800, 5_000_000, 2_000_000),
            (peer_id, now, 9_000_000, 3_500_000),
        ],
    )
    conn.commit()
    conn.close()
    return peer_id


@pytest.fixture
def fake_system(monkeypatch: pytest.MonkeyPatch) -> None:
    """Подменить системные вызовы, чтобы HTTP-тесты не трогали роутер."""
    now = int(time.time())
    monkeypatch.setattr(system, "ensure_peer_info_thread", lambda: None)
    monkeypatch.setattr(
        system,
        "peer_stats",
        lambda iface: {
            "PUB1": {
                "endpoint": "192.168.89.175:51820",
                "handshake_ts": now - 30,
                "rx": 9_500_000,
                "tx": 3_700_000,
            }
        },
    )
    monkeypatch.setattr(
        system,
        "parse_iface",
        lambda iface: {
            "port": "51820",
            "pubkey": "SRV",
            "peers": [{"handshake": 10, "rx": 1000, "tx": 500}],
        },
    )
    monkeypatch.setattr(system, "service_state", lambda iface: "active")
    monkeypatch.setattr(system, "service_uptime", lambda iface: 1000.0)
    monkeypatch.setattr(logs, "failed_units", lambda: [])


@pytest.fixture
def client(cfg: PanelConfig, fake_system: None):
    """Flask test client с Basic Auth-заголовком."""
    app = create_app(cfg)
    app.config["TESTING"] = True
    test_client = app.test_client()
    token = base64.b64encode(b"tester:secret").decode()
    test_client.environ_base["HTTP_AUTHORIZATION"] = f"Basic {token}"
    yield test_client
