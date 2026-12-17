"""Тесты операций с пирами и карточки пира."""

from __future__ import annotations

import subprocess
from pathlib import Path

from awgweb.services import peers, stats, wgconf


def test_peer_detail(cfg, peer_samples: int, fake_system: None) -> None:
    detail = peers.peer_detail("peer_abc", "all")
    assert detail is not None
    assert detail["name"] == "peer_abc"
    assert detail["samples"] == 4
    assert len(detail["periods"]) == len(stats.PERIODS)
    assert detail["graph"] is not None
    assert detail["allowed"] == "10.8.0.2/32"
    assert detail["psk"] == "нет"
    assert detail["keepalive"] == "25"
    assert len(detail["files"]) == 2
    assert peers.peer_detail("missing") is None


def test_rename_peer(cfg) -> None:
    ok, message = peers.rename_peer("peer_abc", "new_name")
    assert ok is True
    assert "new_name" in message
    assert wgconf.parse_peers()[0]["name"] == "new_name"
    assert Path(cfg.clients_dir, "new_name.conf").exists()
    assert Path(cfg.clients_dir, "new_name-local.conf").exists()
    assert not Path(cfg.clients_dir, "peer_abc.conf").exists()


def test_rename_peer_errors(cfg) -> None:
    ok, message = peers.rename_peer("missing", "x")
    assert ok is False and "не найден" in message
    ok, message = peers.rename_peer("peer_abc", "peer_abc")
    assert ok is True and "не изменилось" in message


def test_delete_peer(cfg, peer_samples: int, fake_system, monkeypatch) -> None:
    monkeypatch.setattr(
        peers.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, b"", b""),
    )
    ok, message = peers.delete_peer("peer_abc")
    assert ok is True
    assert message == ""
    assert wgconf.parse_peers() == []
    conn = stats.db_connect()
    assert conn.execute("SELECT COUNT(*) FROM peers").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM peer_samples").fetchone()[0] == 0
    conn.close()
    assert not Path(cfg.clients_dir, "peer_abc.conf").exists()
    ok, message = peers.delete_peer("peer_abc")
    assert ok is False and "не найден" in message


def test_create_peer(cfg, fake_system, monkeypatch) -> None:
    monkeypatch.setattr(wgconf, "gen_keypair", lambda: ("PRIV2", "PUB2"))
    monkeypatch.setattr(wgconf, "get_server_public", lambda: "SRV")
    monkeypatch.setattr(
        peers.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, b"", b""),
    )
    ok, message, status = peers.create_peer()
    assert ok is True
    assert message == ""
    assert status == 200
    parsed = wgconf.parse_peers()
    assert len(parsed) == 2
    new_peer = parsed[1]
    assert new_peer["name"].startswith("peer_")
    assert new_peer["public_key"] == "PUB2"
    assert new_peer["allowed_ips"] == "10.8.0.3/32"
    assert Path(cfg.clients_dir, f"{new_peer['name']}.conf").exists()
    assert Path(cfg.clients_dir, f"{new_peer['name']}-local.conf").exists()
