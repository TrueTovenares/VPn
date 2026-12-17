"""Работа с awg0.conf: чтение/перезапись пиров, ключи, клиентские конфиги."""

from __future__ import annotations

import fcntl
import os
import re
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from awgweb.core.config import get_config
from awgweb.core.logging import get_logger
from awgweb.services import system
from awgweb.services.util import atomic_write, valid_ipv4

logger = get_logger("wgconf")


@contextmanager
def config_lock() -> Iterator[None]:
    """Эксклюзивная блокировка операций над awg0.conf."""
    cfg = get_config()
    with open(cfg.awg_conf + ".lock", "w", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def parse_peers() -> list[dict[str, Any]]:
    """Пиры из awg0.conf.

    Блок каждого пира сохраняется целиком (``raw``), поэтому delete/rename/
    откат не теряют PresharedKey, PersistentKeepalive, комментарии и прочие
    директивы.
    """
    cfg = get_config()
    if not os.path.exists(cfg.awg_conf):
        return []
    with open(cfg.awg_conf, encoding="utf-8") as fh:
        lines = fh.readlines()

    starts: list[int] = []
    index, total = 0, len(lines)
    while index < total:
        stripped = lines[index].strip()
        if stripped.startswith("# Name = "):
            next_index = index + 1
            while next_index < total and lines[next_index].strip() == "":
                next_index += 1
            if next_index < total and lines[next_index].strip() == "[Peer]":
                starts.append(index)
                index = next_index + 1
                continue
        elif stripped == "[Peer]":
            starts.append(index)
        index += 1

    peers: list[dict[str, Any]] = []
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else total
        block = lines[start:end]
        while block and block[-1].strip() == "":
            block.pop()
        peer: dict[str, Any] = {
            "name": None,
            "public_key": None,
            "allowed_ips": None,
            "raw": block,
        }
        for line in block:
            stripped = line.strip()
            if stripped.startswith("# Name = "):
                peer["name"] = stripped[len("# Name = ") :]
            elif stripped.startswith("PublicKey = "):
                peer["public_key"] = stripped[len("PublicKey = ") :]
            elif stripped.startswith("AllowedIPs = "):
                peer["allowed_ips"] = stripped[len("AllowedIPs = ") :]
        if peer["public_key"]:
            peers.append(peer)
    return peers


def rewrite_peers(peers: list[dict[str, Any]]) -> None:
    """Перезаписать секции ``[Peer]`` в awg0.conf, сохранив интерфейс."""
    cfg = get_config()
    with open(cfg.awg_conf, encoding="utf-8") as fh:
        content = fh.read()
    match = re.search(r"(?:^|\n)(?:# Name = \S+\n)?\[Peer\]", content)
    interface = content[: match.start()].rstrip() if match else content.rstrip()
    if not interface.strip():
        interface = "[Interface]"
    out = [interface]
    for peer in peers:
        out.append("")
        raw = list(peer.get("raw") or [])
        if not raw:
            if peer.get("name"):
                out.append(f"# Name = {peer['name']}")
            out.append("[Peer]")
            out.append(f"PublicKey = {peer['public_key']}")
            out.append(f"AllowedIPs = {peer['allowed_ips']}")
            continue
        body = [line.rstrip("\n") for line in raw]
        if peer.get("name"):
            if body and body[0].startswith("# Name = "):
                body[0] = f"# Name = {peer['name']}"
            else:
                body.insert(0, f"# Name = {peer['name']}")
        out.extend(body)
    atomic_write(cfg.awg_conf, "\n".join(out) + "\n")


def get_server_public() -> str | None:
    """Публичный ключ сервера из ``[Interface]`` awg0.conf."""
    cfg = get_config()
    try:
        with open(cfg.awg_conf, encoding="utf-8") as fh:
            content = fh.read()
        match = re.search(
            r"\[Interface\][^\[]*?PrivateKey\s*=\s*(\S+)", content, re.DOTALL
        )
        if not match:
            return None
        result = subprocess.run(
            ["awg", "pubkey"],
            input=match.group(1).encode(),
            capture_output=True,
            timeout=10,
        )
        return result.stdout.decode().strip() if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("cannot read server public key: %s", exc)
        return None


def gen_keypair() -> tuple[str, str]:
    """Сгенерировать пару приватного и публичного ключей через ``awg``."""
    try:
        private = subprocess.check_output(["awg", "genkey"], timeout=10).decode().strip()
        result = subprocess.run(
            ["awg", "pubkey"],
            input=private.encode(),
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"awg не смог сгенерировать ключи: {exc}") from exc
    if result.returncode != 0:
        raise RuntimeError("awg pubkey завершился с ошибкой")
    return private, result.stdout.decode().strip()


def next_ip(peers: list[dict[str, Any]]) -> int | None:
    """Найти свободный последний октет в подсети 10.8.0.0/24."""
    cfg = get_config()
    pattern = re.compile(rf"{re.escape(cfg.subnet_prefix)}(\d+)/32")
    used: set[int] = set()
    for peer in peers:
        allowed = peer.get("allowed_ips")
        if not allowed:
            continue
        for item in allowed.split(","):
            match = pattern.match(item.strip())
            if match:
                used.add(int(match.group(1)))
    for octet in range(2, 255):
        if octet not in used:
            return octet
    return None


def write_client_confs(name: str, private_key: str, ip32: str) -> None:
    """Записать внешний и локальный клиентские конфиги с правами 0600."""
    cfg = get_config()
    server_pub = get_server_public()
    if not server_pub:
        raise RuntimeError("не удалось получить публичный ключ сервера")
    port = system.get_listen_port()
    external = system.detect_external()
    internal = system.detect_internal()
    if not valid_ipv4(external) or external == "0.0.0.0":
        raise RuntimeError("не удалось определить внешний IP")
    base = (
        "[Interface]\n"
        f"Address = {ip32}\n"
        f"PrivateKey = {private_key}\n"
        f"DNS = {cfg.dns}\n"
        f"MTU = {cfg.mtu}\n\n"
        "[Peer]\n"
        f"PublicKey = {server_pub}\n"
        f"AllowedIPs = {cfg.client_allowed_ips}\n"
        f"PersistentKeepalive = {cfg.persistent_keepalive}\n"
    )
    os.makedirs(cfg.clients_dir, exist_ok=True)
    os.chmod(cfg.clients_dir, 0o700)
    for suffix, endpoint in (("", external), ("-local", internal)):
        path = os.path.join(cfg.clients_dir, f"{name}{suffix}.conf")
        atomic_write(path, base + f"Endpoint = {endpoint}:{port}\n")
