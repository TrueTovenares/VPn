"""Тесты работы с awg0.conf."""

from __future__ import annotations

import subprocess
from pathlib import Path

from awgweb.services import system, wgconf


def test_parse_peers(cfg) -> None:
    peers = wgconf.parse_peers()
    assert len(peers) == 1
    peer = peers[0]
    assert peer["name"] == "peer_abc"
    assert peer["public_key"] == "PUB1"
    assert peer["allowed_ips"] == "10.8.0.2/32"
    assert any("PersistentKeepalive" in line for line in peer["raw"])


def test_parse_peers_missing_file(cfg, tmp_path: Path) -> None:
    cfg.awg_conf = str(tmp_path / "missing.conf")
    assert wgconf.parse_peers() == []


def test_rewrite_peers_preserves_raw(cfg) -> None:
    peers = wgconf.parse_peers()
    peers[0]["name"] = "renamed"
    peers.append(
        {
            "name": "new_one",
            "public_key": "PUB2",
            "allowed_ips": "10.8.0.3/32",
            "raw": [],
        }
    )
    wgconf.rewrite_peers(peers)
    content = Path(cfg.awg_conf).read_text(encoding="utf-8")
    assert "[Interface]" in content
    assert "PersistentKeepalive = 25" in content
    assert "# Name = renamed" in content
    assert "# Name = new_one" in content
    assert "PublicKey = PUB2" in content


def test_next_ip(cfg) -> None:
    assert wgconf.next_ip([]) == 2
    peers = [
        {"allowed_ips": "10.8.0.2/32"},
        {"allowed_ips": "10.8.0.3/32, 10.8.0.7/32"},
    ]
    assert wgconf.next_ip(peers) == 4


def test_get_server_public(cfg, monkeypatch) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, b"PUBLIC\n", b""
        ),
    )
    assert wgconf.get_server_public() == "PUBLIC"


def test_write_client_confs(cfg, monkeypatch) -> None:
    monkeypatch.setattr(wgconf, "get_server_public", lambda: "SRV")
    monkeypatch.setattr(system, "get_listen_port", lambda: "51820")
    monkeypatch.setattr(system, "detect_external", lambda: "203.0.113.5")
    monkeypatch.setattr(system, "detect_internal", lambda: "192.168.1.5")
    wgconf.write_client_confs("phone", "PRIV", "10.8.0.2/32")
    external = Path(cfg.clients_dir, "phone.conf").read_text(encoding="utf-8")
    local = Path(cfg.clients_dir, "phone-local.conf").read_text(encoding="utf-8")
    assert "PrivateKey = PRIV" in external
    assert "DNS = 1.1.1.1" in external
    assert "MTU = 1280" in external
    assert "Endpoint = 203.0.113.5:51820" in external
    assert "Endpoint = 192.168.1.5:51820" in local
