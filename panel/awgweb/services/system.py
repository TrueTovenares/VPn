"""Системный слой: интерфейсы, endpoint'ы, MAC пиров, RU-маршруты."""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import threading
import time
from typing import Any

from awgweb.core.config import get_config
from awgweb.core.logging import get_logger
from awgweb.services.util import (
    atomic_write,
    human_bytes,
    is_lan_ip,
    parse_ago,
    ru_duration,
    run_cmd,
    to_bytes,
    valid_ipv4,
)

logger = get_logger("system")

# ================== ENDPOINT'Ы И ПОРТ ==================

_listen_port: str | None = None


def get_listen_port() -> str:
    """Порт awg0: из конфигурации, из awg0.conf или 51820 по умолчанию."""
    global _listen_port
    cfg = get_config()
    if cfg.listen_port:
        return cfg.listen_port
    if _listen_port:
        return _listen_port
    if os.path.exists(cfg.awg_conf):
        with open(cfg.awg_conf, encoding="utf-8") as fh:
            for line in fh:
                match = re.match(r"ListenPort\s*=\s*(\d+)", line.strip())
                if match:
                    _listen_port = match.group(1)
                    return _listen_port
    return "51820"


def _tunnel_addrs() -> set[str]:
    """IPv4-адреса туннельных интерфейсов — их нельзя выдавать как LAN-endpoint."""
    addrs: set[str] = set()
    for iface in ("awg0", "awg1"):
        try:
            out = subprocess.check_output(
                ["ip", "-4", "-o", "addr", "show", iface], timeout=3
            ).decode()
            addrs.update(re.findall(r"inet\s+(\d+\.\d+\.\d+\.\d+)", out))
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("cannot inspect %s addresses: %s", iface, exc)
    return addrs


def detect_internal() -> str:
    """Определить LAN-адрес роутера для локальных клиентских конфигов."""
    cfg = get_config()
    if cfg.internal_endpoint:
        return cfg.internal_endpoint
    # Адреса туннелей (awg0/awg1) не годятся: клиент до них не достучится,
    # пока не поднят VPN. При policy-routing `ip route get 1.1.1.1` может
    # вернуть src из awg1 — такой ответ нужно отбросить.
    skip = _tunnel_addrs()
    try:
        out = subprocess.check_output(
            ["ip", "-4", "route", "get", "1.1.1.1"], timeout=3
        ).decode()
        match = re.search(r"\bsrc\s+(\d+\.\d+\.\d+\.\d+)", out)
        if (
            match
            and not match.group(1).startswith("127.")
            and match.group(1) not in skip
        ):
            return match.group(1)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("route get failed: %s", exc)
    try:
        route = subprocess.check_output(
            ["ip", "route", "show", "default"], timeout=3
        ).decode()
        match = re.search(r"dev\s+(\S+)", route)
        if match and match.group(1) not in ("awg0", "awg1"):
            out = subprocess.check_output(
                ["ip", "-4", "addr", "show", match.group(1)], timeout=3
            ).decode()
            addr = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", out)
            if addr and not addr.group(1).startswith("127."):
                return addr.group(1)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("default route lookup failed: %s", exc)
    try:
        out = subprocess.check_output(
            ["ip", "-4", "-o", "addr", "show", "scope", "global"], timeout=3
        ).decode()
        for line in out.splitlines():
            match = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/", line)
            if match:
                ip = match.group(1)
                if ip not in skip and not ip.startswith("127."):
                    return ip
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("global address lookup failed: %s", exc)
    return "127.0.0.1"


_ext_cache: dict[str, Any] = {"value": None, "ts": 0.0}
_ext_lock = threading.Lock()
_ext_fetch_lock = threading.Lock()
_ext_thread: threading.Thread | None = None
_ext_thread_lock = threading.Lock()


def _remember_ext(ip: str) -> None:
    cfg = get_config()
    with _ext_lock:
        _ext_cache.update({"value": ip, "ts": time.time()})
    try:
        os.makedirs(os.path.dirname(cfg.ext_ip_cache_file), mode=0o700, exist_ok=True)
        with open(cfg.ext_ip_cache_file, "w", encoding="utf-8") as fh:
            fh.write(ip)
    except OSError as exc:
        logger.debug("cannot persist external IP: %s", exc)


def _ext_fetch() -> str | None:
    """Опросить провайдеров по очереди, вернуть валидный IPv4 или None."""
    cfg = get_config()
    for url in cfg.ext_ip_providers:
        try:
            out = subprocess.check_output(
                ["curl", "-4", "-s", "--max-time", "3", url], timeout=5
            ).decode().strip()
        except (OSError, subprocess.SubprocessError):
            continue
        if valid_ipv4(out):
            return out
    return None


def _ext_refresh_once() -> str | None:
    """Один синхронный опрос (single-flight, чтобы потоки не дублировали curl)."""
    with _ext_fetch_lock:
        ip = _ext_fetch()
    if ip and ip != "0.0.0.0":
        _remember_ext(ip)
        return ip
    return None


def _ext_loop() -> None:
    cfg = get_config()
    time.sleep(1)
    while True:
        try:
            _ext_refresh_once()
        except Exception:
            logger.exception("external IP refresh failed")
        time.sleep(cfg.ext_ip_retry)


def _ensure_ext_thread() -> None:
    global _ext_thread
    with _ext_thread_lock:
        if _ext_thread and _ext_thread.is_alive():
            return
        _ext_thread = threading.Thread(target=_ext_loop, daemon=True)
        _ext_thread.start()


def detect_external() -> str:
    """Внешний IP: из кэша, обновление — в фоне.

    Запрос никогда не ждёт сеть, если IP уже известен; при первом старте
    допускается один ограниченный синхронный опрос.
    """
    cfg = get_config()
    if cfg.external_endpoint:
        return cfg.external_endpoint
    now = time.time()
    with _ext_lock:
        val, ts = _ext_cache["value"], _ext_cache["ts"]
    if val and now - ts < cfg.ext_ip_ttl:
        return val
    if not val:
        try:
            with open(cfg.ext_ip_cache_file, encoding="utf-8") as fh:
                ip = fh.read().strip()
            if valid_ipv4(ip):
                with _ext_lock:
                    _ext_cache.update({"value": ip, "ts": time.time()})
                _ensure_ext_thread()
                return ip
        except OSError as exc:
            logger.debug("no external IP cache: %s", exc)
    _ensure_ext_thread()
    if val:
        return val
    ip = _ext_refresh_once()
    return ip or "0.0.0.0"


# ================== СТАТУС ИНТЕРФЕЙСОВ ==================


def service_state(iface: str) -> str:
    """Состояние systemd-сервиса интерфейса."""
    cfg = get_config()
    result = run_cmd(["systemctl", "is-active", cfg.iface_services[iface]])
    if not result:
        return "unknown"
    return (result.stdout or b"").decode(errors="ignore").strip() or "unknown"


def service_uptime(iface: str) -> float | None:
    """Время работы сервиса интерфейса в секундах (из /proc/uptime)."""
    cfg = get_config()
    result = run_cmd(
        [
            "systemctl",
            "show",
            cfg.iface_services[iface],
            "-p",
            "ActiveEnterTimestampMonotonic",
            "--value",
        ]
    )
    if not result:
        return None
    try:
        start_us = int((result.stdout or b"0").decode().strip() or 0)
        if start_us <= 0:
            return None
        with open("/proc/uptime", encoding="ascii") as fh:
            uptime = float(fh.read().split()[0])
        seconds = uptime - start_us / 1e6
        return seconds if seconds >= 0 else None
    except (OSError, ValueError, IndexError) as exc:
        logger.debug("cannot compute uptime for %s: %s", iface, exc)
        return None


def parse_iface(iface: str) -> dict[str, Any]:
    """Разобрать вывод ``awg show <iface>``."""
    info: dict[str, Any] = {"port": None, "pubkey": None, "peers": []}
    result = run_cmd(["awg", "show", iface])
    if not result or result.returncode != 0:
        return info
    current: dict[str, Any] | None = None
    for line in (result.stdout or b"").decode(errors="ignore").splitlines():
        text = line.strip()
        if text.startswith("interface:"):
            current = None
        elif text.startswith("public key:"):
            info["pubkey"] = text.split(":", 1)[1].strip()
        elif text.startswith("listening port:"):
            info["port"] = text.split(":", 1)[1].strip()
        elif text.startswith("peer:"):
            current = {"handshake": None, "rx": 0, "tx": 0}
            info["peers"].append(current)
        elif current is not None and text.startswith("latest handshake:"):
            current["handshake"] = parse_ago(text.split(":", 1)[1])
        elif current is not None and text.startswith("transfer:"):
            match = re.search(
                r"([\d.]+)\s+(\w+) received,\s+([\d.]+)\s+(\w+) sent", text
            )
            if match:
                current["rx"] = to_bytes(float(match.group(1)), match.group(2))
                current["tx"] = to_bytes(float(match.group(3)), match.group(4))
    return info


def peer_stats(iface: str) -> dict[str, dict[str, Any]]:
    """Точные данные по пирам из ``awg show <iface> dump``."""
    stats: dict[str, dict[str, Any]] = {}
    result = run_cmd(["awg", "show", iface, "dump"])
    if not result or result.returncode != 0:
        return stats
    for line in (result.stdout or b"").decode(errors="ignore").splitlines()[1:]:
        fields = line.split("\t")
        if len(fields) < 8:
            continue
        try:
            handshake_ts = int(fields[4])
        except ValueError:
            handshake_ts = 0
        try:
            rx, tx = int(fields[5]), int(fields[6])
        except ValueError:
            rx, tx = 0, 0
        endpoint = fields[2]
        stats[fields[0]] = {
            "endpoint": None if endpoint in ("(none)", "") else endpoint,
            "handshake_ts": handshake_ts,
            "rx": rx,
            "tx": tx,
        }
    return stats


# ================== MAC ПИРОВ ==================
# WireGuard — L3-туннель, MAC в нём не передаётся. Но клиенты из локальной сети
# видны в ARP-таблице eth0, поэтому для них MAC получить можно.

_peer_info: dict[str, dict[str, Any]] = {}
_peer_info_lock = threading.Lock()
_peer_info_loaded = False
_peer_info_thread: threading.Thread | None = None
_peer_info_thread_lock = threading.Lock()


def _load_peer_info() -> None:
    global _peer_info_loaded
    cfg = get_config()
    with _peer_info_lock:
        if _peer_info_loaded:
            return
        _peer_info_loaded = True
    try:
        with open(cfg.peer_info_file, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            with _peer_info_lock:
                _peer_info.update(
                    {
                        key: {
                            k: v for k, v in value.items() if k in ("mac", "mac_ts")
                        }
                        for key, value in data.items()
                        if isinstance(value, dict)
                    }
                )
    except (OSError, ValueError) as exc:
        logger.debug("cannot load peer info: %s", exc)


def _save_peer_info() -> None:
    cfg = get_config()
    try:
        with _peer_info_lock:
            data = json.dumps(_peer_info, ensure_ascii=False)
        atomic_write(cfg.peer_info_file, data, mode=0o600)
    except (OSError, TypeError) as exc:
        logger.warning("cannot save peer info: %s", exc)


def endpoint_ip(endpoint: str | None) -> str:
    """Выделить IP из строки endpoint (поддерживает IPv6 в скобках)."""
    if not endpoint:
        return ""
    text = endpoint.strip()
    if text.startswith("["):
        match = re.match(r"^\[([0-9a-fA-F:]+)\]", text)
        return match.group(1) if match else ""
    ip = text.rsplit(":", 1)[0]
    return ip if valid_ipv4(ip) else ""


def _neigh_mac(ip: str) -> str:
    try:
        result = subprocess.run(
            ["ip", "neigh", "show", ip], capture_output=True, timeout=3
        )
        match = re.search(
            r"lladdr ([0-9a-fA-F:]{17})", result.stdout.decode(errors="ignore")
        )
        return match.group(1).lower() if match else ""
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("neighbour lookup failed for %s: %s", ip, exc)
        return ""


def lookup_peer_info(ip: str, force: bool = False) -> str:
    """MAC устройства по IP из локальной сети (с кэшем)."""
    cfg = get_config()
    _load_peer_info()
    if not is_lan_ip(ip):
        return ""
    now = time.time()
    with _peer_info_lock:
        current = dict(_peer_info.get(ip) or {})
    if (
        force
        or not current.get("mac")
        or now - current.get("mac_ts", 0) > cfg.peer_mac_ttl
    ):
        mac = _neigh_mac(ip)
        current["mac_ts"] = now
        changed = bool(mac) and mac != current.get("mac")
        if mac:
            current["mac"] = mac
        with _peer_info_lock:
            _peer_info[ip] = current
        if changed:
            _save_peer_info()
    return current.get("mac", "")


def cached_peer_mac(endpoint: str | None) -> str:
    """MAC пира из кэша (без обращения к ARP)."""
    ip = endpoint_ip(endpoint)
    if not ip or not is_lan_ip(ip):
        return ""
    _load_peer_info()
    with _peer_info_lock:
        current = _peer_info.get(ip) or {}
    return current.get("mac", "")


def forget_peer_ip(ip: str) -> None:
    """Удалить MAC-запись пира из кэша."""
    if not ip:
        return
    with _peer_info_lock:
        _peer_info.pop(ip, None)
    _save_peer_info()


def refresh_peer_info(force: bool = False) -> dict[str, dict[str, Any]]:
    """Обновить MAC'и для всех LAN-endpoint'ов и вернуть статистику пиров."""
    stats = peer_stats("awg0")
    seen: list[str] = []
    for item in stats.values():
        ip = endpoint_ip(item.get("endpoint"))
        if ip and is_lan_ip(ip) and ip not in seen:
            seen.append(ip)
    for ip in seen:
        try:
            lookup_peer_info(ip, force=force)
        except Exception:
            logger.exception("MAC lookup failed for %s", ip)
    return stats


def _peer_info_loop() -> None:
    from awgweb.services.stats import sample_history

    time.sleep(2)
    while True:
        try:
            stats = refresh_peer_info()
            sample_history(stats)
        except Exception:
            logger.exception("peer info background loop failed")
        time.sleep(45)


def ensure_peer_info_thread() -> None:
    """Запустить фоновый поток обновления MAC'ов и выборок статистики."""
    global _peer_info_thread
    with _peer_info_thread_lock:
        if _peer_info_thread and _peer_info_thread.is_alive():
            return
        _peer_info_thread = threading.Thread(target=_peer_info_loop, daemon=True)
        _peer_info_thread.start()


def hs_state(age: int | None, now: float | None = None) -> tuple[str, str, str]:
    """Цвет handshake: (класс текста, класс точки, класс карточки)."""
    cfg = get_config()
    if age is None:
        return "hs-none", "", ""
    if age <= cfg.hs_ok_age:
        return "hs-ok", "on", ""
    if age <= cfg.hs_err_age:
        return "hs-warn", "warn", "stale-warn"
    return "hs-err", "err", "stale-err"


def peer_view(
    stats: dict[str, dict[str, Any]],
    public_key: str | None,
    now: float | None = None,
) -> dict[str, Any]:
    """Подготовить живые данные пира для HTML/API."""
    cfg = get_config()
    item = stats.get(public_key or "")
    now = time.time() if now is None else now
    if not item:
        return {
            "endpoint": "—",
            "handshake": "нет",
            "online": False,
            "rx": "0 B",
            "tx": "0 B",
            "mac": "—",
            "hs_cls": "hs-none",
            "dot_cls": "",
        }
    age = (
        max(0, int(now - item["handshake_ts"])) if item["handshake_ts"] else None
    )
    hs_cls, dot_cls, _ = hs_state(age)
    return {
        "endpoint": item["endpoint"] or "—",
        "handshake": "нет" if age is None else ru_duration(age) + " назад",
        "online": age is not None and age <= cfg.hs_ok_age,
        "rx": human_bytes(item["rx"]),
        "tx": human_bytes(item["tx"]),
        "mac": cached_peer_mac(item["endpoint"]) or "—",
        "hs_cls": hs_cls,
        "dot_cls": dot_cls,
    }


def iface_status(iface: str) -> dict[str, Any]:
    """Собрать статус интерфейса для карточки на главной."""
    cfg = get_config()
    state = service_state(iface)
    info = parse_iface(iface) if state == "active" else {"port": None, "peers": []}
    peers = info["peers"]
    hs = [p["handshake"] for p in peers if p.get("handshake") is not None]
    best_age = min(hs) if hs else None
    peers_active = sum(
        1
        for p in peers
        if p.get("handshake") is not None and p["handshake"] <= cfg.hs_ok_age
    )
    # Карточка «зелёная», только если есть живые пиры.
    if peers_active:
        hs_cls, hs_card_cls = "hs-ok", ""
    elif best_age is not None and best_age <= cfg.hs_err_age:
        hs_cls, hs_card_cls = "hs-warn", "stale-warn"
    elif peers:
        hs_cls, hs_card_cls = "hs-err", "stale-err"
    else:
        hs_cls, hs_card_cls = "hs-none", ""
    up = service_uptime(iface)
    return {
        "name": iface,
        "state": state,
        "state_ru": {
            "active": "работает",
            "inactive": "остановлен",
            "failed": "ошибка",
            "activating": "запускается",
            "deactivating": "останавливается",
        }.get(state, state),
        "cls": "ok" if state == "active" else ("err" if state == "failed" else "warn"),
        "port": info.get("port") or "—",
        "peers": len(peers),
        "peers_active": peers_active,
        "handshake": "нет" if best_age is None else ru_duration(best_age) + " назад",
        "hs_cls": hs_cls,
        "hs_card_cls": hs_card_cls,
        "rx": human_bytes(sum(p["rx"] for p in peers)),
        "tx": human_bytes(sum(p["tx"] for p in peers)),
        "uptime": ru_duration(up) if up is not None else "—",
    }


def restart_interface(iface: str) -> tuple[bool, str]:
    """Перезапустить интерфейс и применить правила; вернуть (успех, сообщение)."""
    cfg = get_config()
    try:
        result = subprocess.run(
            ["systemctl", "restart", cfg.iface_services[iface]],
            capture_output=True,
            timeout=60,
        )
        if result.returncode != 0:
            err = (result.stderr or result.stdout or b"").decode(
                errors="ignore"
            ).strip()
            return False, (
                f"Не удалось перезапустить {iface}: "
                f"{err[:300] or 'код ' + str(result.returncode)}"
            )
        subprocess.run(
            ["systemctl", "restart", cfg.rules_service],
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("restart %s failed: %s", iface, exc)
        return False, f"Не удалось перезапустить {iface}: {exc}"
    return True, f"{iface} перезапущен"


# ================== RU ROUTES ==================

_ru_lock = threading.Lock()
_ru_state: dict[str, Any] = {
    "running": False,
    "ok": None,
    "msg": None,
    "finished": None,
}


def ru_routes_info() -> dict[str, Any]:
    """Сводка по таблице RU-маршрутов и последнему обновлению."""
    cfg = get_config()
    count = 0
    result = run_cmd(["ip", "route", "show", "table", cfg.ru_table])
    if result and result.returncode == 0:
        count = sum(
            1
            for line in (result.stdout or b"").decode(errors="ignore").splitlines()
            if f"via {cfg.ru_gateway}" in line
        )
    updated = "—"
    with contextlib.suppress(OSError):
        updated = time.strftime(
            "%d.%m %H:%M", time.localtime(os.path.getmtime(cfg.ru_list_file))
        )
    last_log = "—"
    try:
        with open(cfg.ru_log, encoding="utf-8", errors="replace") as fh:
            lines = [x.strip() for x in fh.read().splitlines() if x.strip()]
        if lines:
            pick = next(
                (x for x in reversed(lines) if "Added" in x or "ERROR" in x),
                lines[-1],
            )
            last_log = pick.split(": ", 1)[-1]
    except OSError as exc:
        logger.debug("cannot read RU log: %s", exc)
    return {"count": count, "updated": updated, "last_log": last_log}


def ru_state_view() -> dict[str, Any]:
    """Статус обновления RU-маршрутов для карточки на главной."""
    with _ru_lock:
        state = dict(_ru_state)
    info = ru_routes_info()
    info.update(
        {
            "running": state["running"],
            "ok": state["ok"],
            "finished": state["finished"],
        }
    )
    return info


def _run_ru_update() -> None:
    cfg = get_config()
    ok, out = False, ""
    try:
        result = subprocess.run(
            ["flock", "-n", cfg.ru_lock, cfg.ru_script],
            capture_output=True,
            timeout=600,
        )
        ok = result.returncode == 0
        out = (result.stdout + result.stderr).decode(errors="ignore").strip()
        if result.returncode == 1 and not out:
            out = "скрипт уже выполняется (flock)"
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("RU update failed: %s", exc)
        ok, out = False, str(exc)
    with _ru_lock:
        _ru_state.update(
            {"running": False, "ok": ok, "msg": out[-500:], "finished": time.time()}
        )


def start_ru_update() -> bool:
    """Запустить обновление RU-маршрутов в фоне; False — уже идёт."""
    with _ru_lock:
        if _ru_state["running"]:
            return False
        _ru_state.update({"running": True, "ok": None, "msg": None})
    threading.Thread(target=_run_ru_update, daemon=True).start()
    return True


def reset_state() -> None:
    """Сбросить кэши и флаги модуля (для тестов)."""
    global _listen_port, _ext_thread, _peer_info_loaded, _peer_info_thread
    _listen_port = None
    with _ext_lock:
        _ext_cache.update({"value": None, "ts": 0.0})
    _ext_thread = None
    with _peer_info_lock:
        _peer_info.clear()
    _peer_info_loaded = False
    _peer_info_thread = None
    with _ru_lock:
        _ru_state.update({"running": False, "ok": None, "msg": None, "finished": None})
