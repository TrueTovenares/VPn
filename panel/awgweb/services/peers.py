"""Операции с пирами: список, карточка, создание, удаление, переименование."""

from __future__ import annotations

import os
import re
import secrets
import sqlite3
import subprocess
import time
from typing import Any

from awgweb.core.config import get_config
from awgweb.core.logging import get_logger
from awgweb.services import stats, system, wgconf
from awgweb.services.util import atomic_write, human_bytes

logger = get_logger("peers")

NAME_RE = re.compile(r"^[\w-]{1,32}$")


def valid_name(name: str) -> bool:
    """Проверить допустимость имени пира."""
    return bool(NAME_RE.match(name))


def list_peers_for_index() -> list[dict[str, Any]]:
    """Список пиров с живыми данными для таблицы на главной."""
    cfg = get_config()
    peers = wgconf.parse_peers()
    live_stats = system.peer_stats("awg0")
    now = time.time()
    for peer in peers:
        peer["ip"] = (
            (peer.get("allowed_ips") or "").split(",")[0].strip() or "—"
        )
        peer["display"] = peer.get("name") or (
            f"({(peer.get('public_key') or '')[:12]}…)"
        )
        peer["has_client"] = bool(
            peer.get("name")
            and os.path.exists(
                os.path.join(cfg.clients_dir, f"{peer['name']}.conf")
            )
        )
        peer.update(system.peer_view(live_stats, peer.get("public_key"), now))
    return peers


def peer_detail(name: str, period: str = "24h") -> dict[str, Any] | None:
    """Подробная статистика пира за период для страницы ``/peer/<name>``."""
    cfg = get_config()
    peer = next(
        (item for item in wgconf.parse_peers() if item.get("name") == name), None
    )
    if not peer:
        return None
    if period not in stats.PERIOD_KEYS:
        period = "24h"
    live_stats = system.peer_stats("awg0")
    public_key = peer.get("public_key") or ""
    sample = live_stats.get(public_key)
    view = system.peer_view(live_stats, public_key)
    files = []
    for suffix, label, kind in (
        ("", "внешний", "external"),
        ("-local", "локальный", "local"),
    ):
        path = os.path.join(cfg.clients_dir, f"{name}{suffix}.conf")
        try:
            file_stat = os.stat(path)
        except OSError:
            continue
        files.append(
            {
                "label": label,
                "kind": kind,
                "name": os.path.basename(path),
                "size": file_stat.st_size,
                "mtime": time.strftime(
                    "%d.%m.%Y %H:%M", time.localtime(file_stat.st_mtime)
                ),
            }
        )
    raw = [line.strip() for line in peer.get("raw") or []]
    allowed = [
        item.strip() for item in (peer.get("allowed_ips") or "—").split(",")
    ]
    now = int(time.time())

    rows: list[dict[str, Any]] = []
    samples = 0
    first_seen = "—"
    graph = None
    period_label = next(
        label for key, label, _ in stats.PERIODS if key == period
    )
    avg_rx, avg_tx = "—", "—"
    rate_rx = rate_tx = "—"
    try:
        db_size = (
            human_bytes(os.path.getsize(cfg.peer_db))
            if os.path.exists(cfg.peer_db)
            else "—"
        )
    except OSError:
        db_size = "—"
    try:
        conn = stats.db_connect()
    except sqlite3.Error as exc:
        logger.warning("cannot open peer DB for peer page: %s", exc)
        conn = None
    if conn:
        try:
            row = conn.execute(
                "SELECT id, first_seen FROM peers WHERE public_key=?",
                (public_key,),
            ).fetchone()
            if row:
                peer_id = row["id"]
                with conn:
                    conn.execute(
                        "UPDATE peers SET name=? WHERE id=? AND (name IS NULL OR name<>?)",
                        (name, peer_id, name),
                    )
                samples = conn.execute(
                    "SELECT COUNT(*) FROM peer_samples WHERE peer_id=?",
                    (peer_id,),
                ).fetchone()[0]
                first_seen = time.strftime(
                    "%d.%m.%Y %H:%M", time.localtime(row["first_seen"])
                )
                for key, label, seconds in stats.PERIODS:
                    start = 0 if seconds is None else now - seconds
                    totals = stats.peer_totals(conn, peer_id, start)
                    rows.append(
                        stats.period_row(key, label, totals, key == period)
                    )
                    if key == period:
                        period_label = label
                        span = (
                            (totals["t1"] - totals["t0"])
                            if totals["n"] and totals["t1"] > totals["t0"]
                            else 0
                        )
                        if span:
                            avg_rx = human_bytes(totals["rx"] / span) + "/с"
                            avg_tx = human_bytes(totals["tx"] / span) + "/с"
                graph = stats.history_graph(
                    stats.bucket(stats.period_rates(conn, peer_id, period))
                )
                live = stats.live_rate(conn, peer_id, sample, now)
                if live:
                    rate_rx = human_bytes(live[0]) + "/с"
                    rate_tx = human_bytes(live[1]) + "/с"
        finally:
            conn.close()
    if not rows:
        empty = {"n": 0, "t0": None, "t1": None, "rx": 0, "tx": 0}
        rows = [
            stats.period_row(key, label, empty, key == period)
            for key, label, _ in stats.PERIODS
        ]
    return {
        "name": name,
        "ip": allowed[0] if allowed else "—",
        "public_key": public_key,
        "endpoint": view["endpoint"],
        "mac": view["mac"],
        "handshake": view["handshake"],
        "hs_cls": view["hs_cls"],
        "dot_cls": view["dot_cls"],
        "rx": view["rx"],
        "tx": view["tx"],
        "rate_rx": rate_rx,
        "rate_tx": rate_tx,
        "periods": rows,
        "period": period,
        "period_label": period_label,
        "avg_rx": avg_rx,
        "avg_tx": avg_tx,
        "graph": graph,
        "samples": samples,
        "first_seen": first_seen,
        "db_size": db_size,
        "files": files,
        "allowed": ", ".join(allowed),
        "psk": "есть" if any(line.startswith("PresharedKey") for line in raw) else "нет",
        "keepalive": next(
            (
                line.split("=", 1)[1].strip()
                for line in raw
                if line.startswith("PersistentKeepalive")
            ),
            "—",
        ),
    }


def create_peer() -> tuple[bool, str, int]:
    """Создать нового пира, применить в ядро и записать конфиги.

    Возвращает:
        ``(успех, сообщение, HTTP-статус)``; 400 — закончились адреса.
    """
    cfg = get_config()
    os.makedirs(cfg.clients_dir, exist_ok=True)
    if system.detect_external() == "0.0.0.0":
        return False, "Не удалось определить внешний IP — клиент не создан", 200
    if system.service_state("awg0") != "active":
        # Иначе пир попадёт в конфиг, но не в работающий интерфейс.
        return (
            False,
            "awg0 не запущен — сначала поднимите интерфейс",
            200,
        )
    with wgconf.config_lock():
        peers = wgconf.parse_peers()
        ip_last = wgconf.next_ip(peers)
        if ip_last is None:
            return False, "Все IP в подсети 10.8.0.0/24 заняты", 400
        try:
            private_key, public_key = wgconf.gen_keypair()
        except Exception as exc:
            logger.exception("key generation failed")
            return False, f"Не удалось сгенерировать ключи: {exc}", 200
        existing = {peer.get("name") for peer in peers}
        while True:
            name = "peer_" + secrets.token_hex(3)
            if name not in existing:
                break
        ip32 = f"{cfg.subnet_prefix}{ip_last}/32"
        with open(cfg.awg_conf, "a", encoding="utf-8") as fh:
            fh.write(
                f"\n# Name = {name}\n[Peer]\nPublicKey = {public_key}\n"
                f"AllowedIPs = {ip32}\n"
            )
        os.chmod(cfg.awg_conf, 0o600)
        result = subprocess.run(
            ["awg", "set", "awg0", "peer", public_key, "allowed-ips", ip32],
            capture_output=True,
            timeout=10,
        )
        if result.returncode != 0:
            wgconf.rewrite_peers(peers)
            error = (result.stderr or b"").decode(errors="ignore").strip()
            return (
                False,
                f"awg set не применил пира: {error[:200] or result.returncode}",
                200,
            )
        try:
            wgconf.write_client_confs(name, private_key, ip32)
        except Exception as exc:
            logger.exception("client config write failed")
            # откат: пир не должен остаться без конфигов
            wgconf.rewrite_peers(peers)
            subprocess.run(
                ["awg", "set", "awg0", "peer", public_key, "remove"],
                check=False,
                timeout=10,
            )
            return False, f"Не удалось записать конфиги клиента: {exc}", 200
    return True, "", 200


def delete_peer(name: str) -> tuple[bool, str]:
    """Удалить пира из ядра, конфига, базы и файлов клиента."""
    cfg = get_config()
    with wgconf.config_lock():
        peers = wgconf.parse_peers()
        target = next(
            (peer for peer in peers if peer.get("name") == name), None
        )
        if not target or not target.get("public_key"):
            return False, f"Пир «{name}» не найден в конфиге"
        public_key = target["public_key"]
        endpoint = (
            system.peer_stats("awg0").get(public_key) or {}
        ).get("endpoint")
        ip = system.endpoint_ip(endpoint)
        # Удаляем из ядра раньше конфига: если не получилось — конфиг
        # не трогаем, иначе пир останется живым до перезагрузки.
        result = subprocess.run(
            ["awg", "set", "awg0", "peer", public_key, "remove"],
            capture_output=True,
            timeout=10,
        )
        if result.returncode != 0 and system.service_state("awg0") == "active":
            error = (result.stderr or b"").decode(errors="ignore").strip()
            return (
                False,
                f"awg не удалил пира: {error[:200] or result.returncode}",
            )
        if ip:
            system.forget_peer_ip(ip)
        stats.drop_history(public_key)
        peers = [peer for peer in peers if peer.get("name") != name]
        wgconf.rewrite_peers(peers)
        for suffix in ("", "-local"):
            path = os.path.join(cfg.clients_dir, f"{name}{suffix}.conf")
            if os.path.exists(path):
                os.remove(path)
    return True, ""


def rename_peer(old: str, new: str) -> tuple[bool, str]:
    """Переименовать пира в awg0.conf и файлах конфигов."""
    cfg = get_config()
    if new == old:
        return True, "Имя не изменилось"
    with wgconf.config_lock():
        peers = wgconf.parse_peers()
        if not any(peer.get("name") == old for peer in peers):
            return False, f"Пир {old} не найден"
        if any(peer.get("name") == new for peer in peers):
            return False, f"Имя «{new}» уже занято"
        with open(cfg.awg_conf, encoding="utf-8") as fh:
            lines = fh.readlines()
        marker = f"# Name = {old}"
        index = next(
            (i for i, line in enumerate(lines) if line.strip() == marker), None
        )
        if index is None:
            return False, "Не нашёл имя в конфиге"
        lines[index] = f"# Name = {new}\n"
        atomic_write(cfg.awg_conf, "".join(lines))
        for suffix in ("", "-local"):
            source = os.path.join(cfg.clients_dir, f"{old}{suffix}.conf")
            destination = os.path.join(cfg.clients_dir, f"{new}{suffix}.conf")
            if os.path.exists(source):
                os.replace(source, destination)
                os.chmod(destination, 0o600)
    return True, f"Пир «{old}» переименован в «{new}»"


def client_conf_path(name: str, kind: str) -> str:
    """Путь к клиентскому конфигу по имени и виду (external/local)."""
    cfg = get_config()
    suffix = "-local" if kind == "local" else ""
    return os.path.join(cfg.clients_dir, f"{name}{suffix}.conf")


def qr_png(path: str) -> bytes | None:
    """Сгенерировать PNG QR-код из конфига через ``qrencode``."""
    try:
        with open(path, encoding="utf-8") as fh:
            content = fh.read()
        return subprocess.check_output(
            ["qrencode", "-t", "PNG", "-o", "-", "-s", "6", content], timeout=15
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("qrencode failed for %s: %s", path, exc)
        return None


def client_zip_files(name: str) -> list[str]:
    """Список существующих файлов конфигов клиента для архива."""
    cfg = get_config()
    files = [
        os.path.join(cfg.clients_dir, f"{name}{suffix}")
        for suffix in (".conf", "-local.conf")
    ]
    return [path for path in files if os.path.exists(path)]
