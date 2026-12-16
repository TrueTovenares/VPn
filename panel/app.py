import os, re, json, secrets, subprocess, fcntl, hmac, hashlib, time, threading, io, zipfile
import ipaddress, shutil, tempfile, sqlite3
from collections import defaultdict, deque
from flask import Flask, request, redirect, url_for, send_file, Response, abort, render_template_string
from werkzeug.serving import WSGIRequestHandler

os.umask(0o077)

CONFIG_DIR = "/etc/amnezia/amneziawg"
AWG_CONF = os.path.join(CONFIG_DIR, "awg0.conf")
CLIENTS_DIR = os.path.join(CONFIG_DIR, "clients")

WEB_USER = os.environ.get("WEB_USER", "admin")
WEB_PASSWORD = os.environ.get("WEB_PASSWORD", "")
WEB_PASSWORD_FILE = os.environ.get("WEB_PASSWORD_FILE", "")
if not WEB_PASSWORD and WEB_PASSWORD_FILE and os.path.exists(WEB_PASSWORD_FILE):
    with open(WEB_PASSWORD_FILE, "r", encoding="utf-8") as f:
        WEB_PASSWORD = f.read().strip()
if not WEB_PASSWORD:
    raise SystemExit("FATAL: WEB_PASSWORD or WEB_PASSWORD_FILE is required")

WEB_PORT = int(os.environ.get("WEB_PORT", "51821"))
WEB_BIND = os.environ.get("WEB_BIND", "0.0.0.0")
TLS_CERT = os.environ.get("WEB_TLS_CERT", "")
TLS_KEY = os.environ.get("WEB_TLS_KEY", "")
if TLS_CERT or TLS_KEY:
    if not (TLS_CERT and TLS_KEY and os.path.exists(TLS_CERT) and os.path.exists(TLS_KEY)):
        raise SystemExit("FATAL: WEB_TLS_CERT/WEB_TLS_KEY set but certificate files are missing")

LISTEN_PORT = os.environ.get("AWG_LISTEN_PORT", "")
EXTERNAL_ENDPOINT = os.environ.get("EXTERNAL_ENDPOINT", "")
INTERNAL_ENDPOINT = os.environ.get("INTERNAL_ENDPOINT", "")

CSRF_TOKEN = hmac.new(WEB_PASSWORD.encode("utf-8"), b"awg-web-csrf-v1", hashlib.sha256).hexdigest()

FAIL_WINDOW = 600
FAIL_MAX = 10
_fails = defaultdict(deque)
_fails_lock = threading.Lock()

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024

def _client_ip():
    return request.remote_addr or "unknown"

def _rate_limited(ip):
    now = time.time()
    with _fails_lock:
        dq = _fails.get(ip)
        if not dq:
            return False
        while dq and now - dq[0] > FAIL_WINDOW:
            dq.popleft()
        if not dq:
            _fails.pop(ip, None)
            return False
        return len(dq) >= FAIL_MAX

def _record_fail(ip):
    now = time.time()
    with _fails_lock:
        dq = _fails[ip]
        while dq and now - dq[0] > FAIL_WINDOW:
            dq.popleft()
        dq.append(now)

def _clear_fails(ip):
    with _fails_lock:
        _fails.pop(ip, None)

def get_listen_port():
    global LISTEN_PORT
    if LISTEN_PORT:
        return LISTEN_PORT
    if os.path.exists(AWG_CONF):
        with open(AWG_CONF, encoding="utf-8") as f:
            for line in f:
                m = re.match(r'ListenPort\s*=\s*(\d+)', line.strip())
                if m:
                    LISTEN_PORT = m.group(1)
                    return LISTEN_PORT
    return "51820"

def _tunnel_addrs():
    """IPv4-адреса туннельных интерфейсов — их нельзя выдавать как LAN-endpoint."""
    addrs = set()
    for iface in ('awg0', 'awg1'):
        try:
            out = subprocess.check_output(['ip', '-4', '-o', 'addr', 'show', iface], timeout=3).decode()
            addrs.update(re.findall(r'inet\s+(\d+\.\d+\.\d+\.\d+)', out))
        except Exception:
            pass
    return addrs

def detect_internal():
    if INTERNAL_ENDPOINT:
        return INTERNAL_ENDPOINT
    # Адреса туннелей (awg0/awg1) не годятся: клиент до них не достучится,
    # пока не поднят VPN. При policy-routing `ip route get 1.1.1.1` может
    # вернуть src из awg1 — такой ответ нужно отбросить.
    skip = _tunnel_addrs()
    # 1) адрес-источник для внешнего трафика, если это не туннель
    try:
        out = subprocess.check_output(['ip', '-4', 'route', 'get', '1.1.1.1'], timeout=3).decode()
        m = re.search(r'\bsrc\s+(\d+\.\d+\.\d+\.\d+)', out)
        if m and not m.group(1).startswith('127.') and m.group(1) not in skip:
            return m.group(1)
    except Exception:
        pass
    # 2) адрес на интерфейсе default-маршрута (кроме туннелей)
    try:
        route = subprocess.check_output(['ip', 'route', 'show', 'default'], timeout=3).decode()
        m = re.search(r'dev\s+(\S+)', route)
        if m and m.group(1) not in ('awg0', 'awg1'):
            out = subprocess.check_output(['ip', '-4', 'addr', 'show', m.group(1)], timeout=3).decode()
            m2 = re.search(r'inet\s+(\d+\.\d+\.\d+\.\d+)', out)
            if m2 and not m2.group(1).startswith('127.'):
                return m2.group(1)
    except Exception:
        pass
    # 3) резерв: первый глобальный адрес, кроме адресов туннелей
    try:
        out = subprocess.check_output(['ip', '-4', '-o', 'addr', 'show', 'scope', 'global'],
                                      timeout=3).decode()
        for line in out.splitlines():
            m = re.search(r'inet\s+(\d+\.\d+\.\d+\.\d+)/', line)
            if m:
                ip = m.group(1)
                if ip not in skip and not ip.startswith('127.'):
                    return ip
    except Exception:
        pass
    return "127.0.0.1"

EXT_IP_CACHE_FILE = "/var/lib/awg-web/last-external-ip"
EXT_IP_TTL = 600            # доверяем полученному IP 10 минут
EXT_IP_RETRY = 120          # как часто обновляем в фоне
EXT_IP_PROVIDERS = ("https://api.ipify.org", "https://icanhazip.com", "https://ifconfig.me")
_ext_cache = {"value": None, "ts": 0.0}
_ext_lock = threading.Lock()
_ext_fetch_lock = threading.Lock()
_ext_thread = None
_ext_thread_lock = threading.Lock()

def _valid_ip(s):
    """Строгая проверка IPv4-адреса."""
    try:
        ipaddress.IPv4Address(s or "")
        return True
    except (ipaddress.AddressValueError, ValueError, TypeError):
        return False

def _atomic_write(path, text, mode=0o600):
    """Атомарная запись: временный файл в том же каталоге + os.replace."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix="-" + os.path.basename(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

def _remember_ext(ip):
    with _ext_lock:
        _ext_cache.update({"value": ip, "ts": time.time()})
    try:
        os.makedirs(os.path.dirname(EXT_IP_CACHE_FILE), mode=0o700, exist_ok=True)
        with open(EXT_IP_CACHE_FILE, "w", encoding="utf-8") as f:
            f.write(ip)
    except Exception:
        pass

def _ext_fetch():
    """Опросить провайдеров по очереди, вернуть валидный IPv4 или None."""
    for url in EXT_IP_PROVIDERS:
        try:
            out = subprocess.check_output(
                ['curl', '-4', '-s', '--max-time', '3', url], timeout=5).decode().strip()
        except Exception:
            continue
        if _valid_ip(out):
            return out
    return None

def _ext_refresh_once():
    """Один синхронный опрос (single-flight, чтобы потоки не дублировали curl)."""
    with _ext_fetch_lock:
        ip = _ext_fetch()
    if ip and ip != "0.0.0.0":
        _remember_ext(ip)
        return ip
    return None

def _ext_loop():
    time.sleep(1)
    while True:
        try:
            _ext_refresh_once()
        except Exception:
            pass
        time.sleep(EXT_IP_RETRY)

def _ensure_ext_thread():
    global _ext_thread
    with _ext_thread_lock:
        if _ext_thread and _ext_thread.is_alive():
            return
        _ext_thread = threading.Thread(target=_ext_loop, daemon=True)
        _ext_thread.start()

def detect_external():
    """Внешний IP: из кэша, обновление — в фоне.

    Раньше каждый запрос `/` (раз в 60 с) синхронно ходил в ifconfig.me:
    при мёртвом VPN/DNS страница висела до 5 с, а создание клиента падало
    с 0.0.0.0. Теперь запрос никогда не ждёт сеть, если IP уже известен.
    """
    if EXTERNAL_ENDPOINT: return EXTERNAL_ENDPOINT
    now = time.time()
    with _ext_lock:
        val, ts = _ext_cache["value"], _ext_cache["ts"]
    if val and now - ts < EXT_IP_TTL:
        return val
    if not val:
        # первый запрос после старта — читаем с диска, без сети
        try:
            with open(EXT_IP_CACHE_FILE, encoding="utf-8") as f:
                ip = f.read().strip()
            if _valid_ip(ip):
                with _ext_lock: _ext_cache.update({"value": ip, "ts": time.time()})
                _ensure_ext_thread()
                return ip
        except Exception:
            pass
    _ensure_ext_thread()
    if val:
        return val
    # истории нет совсем — один ограниченный синхронный опрос
    ip = _ext_refresh_once()
    return ip or "0.0.0.0"

def parse_peers():
    """Пиры из awg0.conf.

    Блок каждого пира сохраняется целиком (`raw`), поэтому delete/rename/
    откат не теряют PresharedKey, PersistentKeepalive, комментарии и прочие
    директивы — раньше при перезаписи оставались только PublicKey/AllowedIPs.
    """
    if not os.path.exists(AWG_CONF):
        return []
    with open(AWG_CONF, encoding="utf-8") as f:
        lines = f.readlines()

    starts = []          # индексы строк, с которых начинается группа пира
    i, n = 0, len(lines)
    while i < n:
        s = lines[i].strip()
        if s.startswith('# Name = '):
            j = i + 1
            while j < n and lines[j].strip() == '':
                j += 1
            if j < n and lines[j].strip() == '[Peer]':
                starts.append(i)
                i = j + 1
                continue
        elif s == '[Peer]':
            starts.append(i)
        i += 1

    peers = []
    for k, start in enumerate(starts):
        end = starts[k + 1] if k + 1 < len(starts) else n
        block = lines[start:end]
        while block and block[-1].strip() == '':
            block.pop()
        peer = {'name': None, 'public_key': None, 'allowed_ips': None, 'raw': block}
        for line in block:
            s = line.strip()
            if s.startswith('# Name = '):
                peer['name'] = s[len('# Name = '):]
            elif s.startswith('PublicKey = '):
                peer['public_key'] = s[len('PublicKey = '):]
            elif s.startswith('AllowedIPs = '):
                peer['allowed_ips'] = s[len('AllowedIPs = '):]
        if peer['public_key']:
            peers.append(peer)
    return peers

def rewrite_peers(peers):
    with open(AWG_CONF, encoding="utf-8") as f:
        content = f.read()
    m = re.search(r'(?:^|\n)(?:# Name = \S+\n)?\[Peer\]', content)
    interface = content[:m.start()].rstrip() if m else content.rstrip()
    if not interface.strip():
        interface = "[Interface]"
    out = [interface]
    for p in peers:
        out.append("")
        raw = list(p.get('raw') or [])
        if not raw:
            if p.get('name'):
                out.append(f"# Name = {p['name']}")
            out.append("[Peer]")
            out.append(f"PublicKey = {p['public_key']}")
            out.append(f"AllowedIPs = {p['allowed_ips']}")
            continue
        body = [ln.rstrip('\n') for ln in raw]
        if p.get('name'):
            if body and body[0].startswith('# Name = '):
                body[0] = f"# Name = {p['name']}"
            else:
                body.insert(0, f"# Name = {p['name']}")
        out.extend(body)
    _atomic_write(AWG_CONF, "\n".join(out) + "\n")

def get_server_public():
    with open(AWG_CONF, encoding="utf-8") as f:
        content = f.read()
    m = re.search(r'\[Interface\][^\[]*?PrivateKey\s*=\s*(\S+)', content, re.DOTALL)
    if not m:
        return None
    r = subprocess.run(['awg', 'pubkey'], input=m.group(1).encode(),
                       capture_output=True, timeout=10)
    return r.stdout.decode().strip() if r.returncode == 0 else None

def gen_keypair():
    priv = subprocess.check_output(['awg', 'genkey'], timeout=10).decode().strip()
    r = subprocess.run(['awg', 'pubkey'], input=priv.encode(),
                       capture_output=True, timeout=10)
    if r.returncode != 0:
        raise RuntimeError("awg pubkey завершился с ошибкой")
    return priv, r.stdout.decode().strip()

def next_ip(peers):
    used = set()
    for p in peers:
        if p.get('allowed_ips'):
            for aip in p['allowed_ips'].split(','):
                mm = re.match(r'10\.8\.0\.(\d+)/32', aip.strip())
                if mm:
                    used.add(int(mm.group(1)))
    for i in range(2, 255):
        if i not in used:
            return i
    return None

def write_client_confs(name, priv, ip32):
    server_pub = get_server_public()
    if not server_pub:
        raise RuntimeError("не удалось получить публичный ключ сервера")
    port = get_listen_port()
    ext = detect_external()
    loc = detect_internal()
    if not _valid_ip(ext) or ext == "0.0.0.0":
        raise RuntimeError("не удалось определить внешний IP")
    base = f"""[Interface]
Address = {ip32}
PrivateKey = {priv}
DNS = 1.1.1.1
MTU = 1280

[Peer]
PublicKey = {server_pub}
AllowedIPs = 0.0.0.0/0
PersistentKeepalive = 25
"""
    os.makedirs(CLIENTS_DIR, exist_ok=True)
    os.chmod(CLIENTS_DIR, 0o700)
    for suffix, endpoint in (("", ext), ("-local", loc)):
        path = os.path.join(CLIENTS_DIR, f"{name}{suffix}.conf")
        _atomic_write(path, base + f"Endpoint = {endpoint}:{port}\n")

# ================== INTERFACES STATUS ==================
IFACE_SERVICES = {"awg0": "awg-quick@awg0", "awg1": "awg-quick@awg1"}
RULES_SERVICE = "awg-rules.service"

def _run(cmd, timeout=6):
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout)
    except Exception:
        return None

def _svc_state(iface):
    r = _run(["systemctl", "is-active", IFACE_SERVICES[iface]])
    if not r: return "unknown"
    return (r.stdout or b"").decode(errors="ignore").strip() or "unknown"

def _svc_uptime(iface):
    r = _run(["systemctl", "show", IFACE_SERVICES[iface], "-p", "ActiveEnterTimestampMonotonic", "--value"])
    if not r: return None
    try:
        start_us = int((r.stdout or b"0").decode().strip() or 0)
        if start_us <= 0: return None
        with open("/proc/uptime", encoding="ascii") as f:
            up = float(f.read().split()[0])
        sec = up - start_us / 1e6
        return sec if sec >= 0 else None
    except Exception:
        return None

def _parse_ago(text):
    mult = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800}
    total, found = 0, False
    for n, u in re.findall(r"(\d+)\s+(second|minute|hour|day|week)s?", text):
        total += int(n) * mult[u]
        found = True
    return total if found else None

def _to_bytes(v, unit):
    mult = {"B": 1, "KIB": 1024, "MIB": 1024**2, "GIB": 1024**3, "TIB": 1024**4,
            "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4}
    return int(v * mult.get(unit.upper(), 1))

def _human(n):
    n = float(n)
    for u in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or u == "TiB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} TiB"

def _ru_dur(sec):
    sec = int(sec)
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if d: parts.append(f"{d} дн")
    if h: parts.append(f"{h} ч")
    if m and not d: parts.append(f"{m} мин")
    if s and not d and not h: parts.append(f"{s} сек")
    return " ".join(parts) or "0 сек"

def _parse_iface(iface):
    info = {"port": None, "pubkey": None, "peers": []}
    r = _run(["awg", "show", iface])
    if not r or r.returncode != 0: return info
    cur = None
    for line in (r.stdout or b"").decode(errors="ignore").splitlines():
        s = line.strip()
        if s.startswith("interface:"):
            cur = None
        elif s.startswith("public key:"):
            info["pubkey"] = s.split(":", 1)[1].strip()
        elif s.startswith("listening port:"):
            info["port"] = s.split(":", 1)[1].strip()
        elif s.startswith("peer:"):
            cur = {"handshake": None, "rx": 0, "tx": 0}
            info["peers"].append(cur)
        elif cur is not None and s.startswith("latest handshake:"):
            cur["handshake"] = _parse_ago(s.split(":", 1)[1])
        elif cur is not None and s.startswith("transfer:"):
            m = re.search(r"([\d.]+)\s+(\w+) received,\s+([\d.]+)\s+(\w+) sent", s)
            if m:
                cur["rx"] = _to_bytes(float(m.group(1)), m.group(2))
                cur["tx"] = _to_bytes(float(m.group(3)), m.group(4))
    return info

def _peer_stats(iface):
    """Точные данные по пирам из `awg show <iface> dump`."""
    stats = {}
    r = _run(["awg", "show", iface, "dump"])
    if not r or r.returncode != 0: return stats
    for line in (r.stdout or b"").decode(errors="ignore").splitlines()[1:]:
        f = line.split("\t")
        if len(f) < 8: continue
        ep = f[2]
        try:
            hs = int(f[4])
        except ValueError:
            hs = 0
        try:
            rx, tx = int(f[5]), int(f[6])
        except ValueError:
            rx, tx = 0, 0
        stats[f[0]] = {
            "endpoint": None if ep in ("(none)", "") else ep,
            "handshake_ts": hs,
            "rx": rx,
            "tx": tx,
        }
    return stats

# ================== MAC ПИРОВ ==================
# WireGuard — L3-туннель, MAC в нём не передаётся. Но клиенты из локальной сети
# видны в ARP-таблице eth0, поэтому для них MAC получить можно.
PEER_INFO_FILE = "/var/lib/awg-web/peer-info.json"
PEER_MAC_TTL = 120     # MAC — раз в 2 минуты (может быть рандомизирован)
_peer_info = {}
_peer_info_lock = threading.Lock()
_peer_info_loaded = False
_peer_info_thread = None
_peer_info_thread_lock = threading.Lock()

def _load_peer_info():
    global _peer_info_loaded
    with _peer_info_lock:
        if _peer_info_loaded:
            return
        _peer_info_loaded = True
    try:
        with open(PEER_INFO_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            with _peer_info_lock:
                _peer_info.update({
                    k: {kk: vv for kk, vv in v.items() if kk in ("mac", "mac_ts")}
                    for k, v in data.items() if isinstance(v, dict)
                })
    except Exception:
        pass

def _save_peer_info():
    try:
        with _peer_info_lock:
            data = json.dumps(_peer_info, ensure_ascii=False)
        _atomic_write(PEER_INFO_FILE, data, mode=0o600)
    except Exception:
        pass

def _endpoint_ip(endpoint):
    if not endpoint: return ""
    ep = endpoint.strip()
    if ep.startswith("["):
        m = re.match(r'^\[([0-9a-fA-F:]+)\]', ep)
        return m.group(1) if m else ""
    ip = ep.rsplit(":", 1)[0]
    return ip if _valid_ip(ip) else ""

def _is_lan_ip(ip):
    try:
        return ipaddress.IPv4Address(ip).is_private
    except (ipaddress.AddressValueError, ValueError, TypeError):
        return False

def _neigh_mac(ip):
    try:
        r = subprocess.run(["ip", "neigh", "show", ip], capture_output=True, timeout=3)
        m = re.search(r'lladdr ([0-9a-fA-F:]{17})', r.stdout.decode(errors="ignore"))
        return m.group(1).lower() if m else ""
    except Exception:
        return ""

def lookup_peer_info(ip, force=False):
    """MAC устройства по IP из локальной сети (с кэшем)."""
    _load_peer_info()
    if not _is_lan_ip(ip):
        return ""
    now = time.time()
    with _peer_info_lock:
        cur = dict(_peer_info.get(ip) or {})
    if force or not cur.get("mac") or now - cur.get("mac_ts", 0) > PEER_MAC_TTL:
        mac = _neigh_mac(ip)
        cur["mac_ts"] = now
        changed = bool(mac) and mac != cur.get("mac")
        if mac:
            cur["mac"] = mac
        with _peer_info_lock:
            _peer_info[ip] = cur
        if changed:
            _save_peer_info()
    return cur.get("mac", "")

def cached_peer_mac(endpoint):
    ip = _endpoint_ip(endpoint)
    if not ip or not _is_lan_ip(ip): return ""
    _load_peer_info()
    with _peer_info_lock:
        cur = _peer_info.get(ip) or {}
    return cur.get("mac", "")

def refresh_peer_info(force=False):
    stats = _peer_stats("awg0")
    seen = []
    for s in stats.values():
        ip = _endpoint_ip(s.get("endpoint"))
        if ip and _is_lan_ip(ip) and ip not in seen:
            seen.append(ip)
    for ip in seen:
        try: lookup_peer_info(ip, force=force)
        except Exception: pass
    return stats

def _peer_info_loop():
    time.sleep(2)
    while True:
        try:
            stats = refresh_peer_info()
            _sample_history(stats)
        except Exception: pass
        time.sleep(45)

def _ensure_peer_info_thread():
    global _peer_info_thread
    with _peer_info_thread_lock:
        if _peer_info_thread and _peer_info_thread.is_alive(): return
        _peer_info_thread = threading.Thread(target=_peer_info_loop, daemon=True)
        _peer_info_thread.start()

# ================== ИСТОРИЯ ТРАФИКА ПИРОВ (SQLite) ==================
# Выборки счётчиков awg лежат в /var/lib/awg-web/peers.db и переживают
# перезапуски панели и роутера. Схема типовая: peers (один пир = одна строка)
# и peer_samples (много выборок на пира, внешний ключ + индекс по времени).
# Храним всё время; длинные периоды агрегируются в SQL по часам.
PEER_DB = "/var/lib/awg-web/peers.db"
HISTORY_STEP = 120          # минимальный интервал между выборками, сек

PEER_DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS peers (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    public_key TEXT    NOT NULL UNIQUE,
    name       TEXT,
    first_seen INTEGER NOT NULL,
    last_seen  INTEGER
);
CREATE TABLE IF NOT EXISTS peer_samples (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    peer_id  INTEGER NOT NULL REFERENCES peers(id) ON DELETE CASCADE,
    ts       INTEGER NOT NULL,
    rx_bytes INTEGER NOT NULL,
    tx_bytes INTEGER NOT NULL,
    UNIQUE(peer_id, ts)
);
CREATE INDEX IF NOT EXISTS peer_samples_peer_ts ON peer_samples(peer_id, ts);
"""

PERIODS = (
    ("1h", "1 час", 3600),
    ("6h", "6 часов", 6 * 3600),
    ("24h", "24 часа", 86400),
    ("7d", "7 дней", 7 * 86400),
    ("30d", "30 дней", 30 * 86400),
    ("all", "всё время", None),
)
PERIOD_KEYS = {p[0] for p in PERIODS}

_db_lock = threading.Lock()
_db_ready = False

def _db_connect():
    """Соединение с базой статистики; при первом вызове создаёт схему."""
    global _db_ready
    os.makedirs(os.path.dirname(PEER_DB), mode=0o700, exist_ok=True)
    conn = sqlite3.connect(PEER_DB, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    if not _db_ready:
        with _db_lock:
            if not _db_ready:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript(PEER_DB_SCHEMA)
                _db_ready = True
    return conn

def _sample_history(stats):
    """Записать текущие счётчики пиров в базу (не чаще HISTORY_STEP)."""
    now = int(time.time())
    try:
        conn = _db_connect()
    except Exception:
        return
    try:
        with conn:
            for pk, s in stats.items():
                row = conn.execute("SELECT id FROM peers WHERE public_key=?", (pk,)).fetchone()
                if row:
                    peer_id = row["id"]
                else:
                    peer_id = conn.execute("INSERT INTO peers(public_key, first_seen) VALUES(?,?)",
                                           (pk, now)).lastrowid
                last = conn.execute("SELECT ts FROM peer_samples WHERE peer_id=? ORDER BY ts DESC LIMIT 1",
                                    (peer_id,)).fetchone()
                if last and now - last["ts"] < HISTORY_STEP:
                    continue
                # При сбросе счётчиков (рестарт интерфейса) значение просто
                # уменьшится — при подсчёте разниц такие интервалы отбрасываются.
                conn.execute("INSERT OR IGNORE INTO peer_samples(peer_id, ts, rx_bytes, tx_bytes) VALUES(?,?,?,?)",
                             (peer_id, now, int(s["rx"]), int(s["tx"])))
                conn.execute("UPDATE peers SET last_seen=? WHERE id=?", (now, peer_id))
    except Exception:
        pass
    finally:
        conn.close()

def _drop_history(pk):
    """Удалить статистику пира (только при явном удалении пира)."""
    try:
        conn = _db_connect()
    except Exception:
        return
    try:
        with conn:
            conn.execute("DELETE FROM peers WHERE public_key=?", (pk,))
    except Exception:
        pass
    finally:
        conn.close()

def _history_rates(arr):
    out = []
    for (t0, r0, x0), (t1, r1, x1) in zip(arr, arr[1:]):
        dt = t1 - t0
        if dt <= 0:
            continue
        dr, dx = r1 - r0, x1 - x0
        if dr < 0 or dx < 0:
            continue
        out.append((t1, dr / dt, dx / dt))
    return out

# Разницы соседних выборок: первая строка окна берётся на одну выборку раньше,
# чтобы интервал на границе периода не потерялся. Отрицательные разницы
# (сброс счётчиков после рестарта) не суммируются.
_DELTA_CTE = """
WITH base AS (
    SELECT ts, rx_bytes, tx_bytes FROM (
        SELECT ts, rx_bytes, tx_bytes FROM peer_samples
         WHERE peer_id = :pid AND ts <= :start ORDER BY ts DESC LIMIT 1
    )
    UNION ALL
    SELECT ts, rx_bytes, tx_bytes FROM peer_samples
     WHERE peer_id = :pid AND ts > :start
),
s AS (
    SELECT ts, rx_bytes, tx_bytes,
           LAG(ts) OVER (ORDER BY ts) AS pts,
           LAG(rx_bytes) OVER (ORDER BY ts) AS prx,
           LAG(tx_bytes) OVER (ORDER BY ts) AS ptx
      FROM base
)
"""

def _peer_totals(conn, peer_id, start):
    row = conn.execute(_DELTA_CTE + """
        SELECT COALESCE(SUM(CASE WHEN rx_bytes >= prx THEN rx_bytes - prx ELSE 0 END), 0) AS rx,
               COALESCE(SUM(CASE WHEN tx_bytes >= ptx THEN tx_bytes - ptx ELSE 0 END), 0) AS tx,
               COUNT(*) AS n, MIN(ts) AS t0, MAX(ts) AS t1
          FROM s WHERE pts IS NOT NULL
    """, {"pid": peer_id, "start": start}).fetchone()
    return dict(row)

def _peer_raw_rates(conn, peer_id, start):
    """Точки скорости из сырых выборок (короткие периоды)."""
    prev = conn.execute(
        "SELECT ts, rx_bytes, tx_bytes FROM peer_samples WHERE peer_id=? AND ts<=? ORDER BY ts DESC LIMIT 1",
        (peer_id, start)).fetchone()
    rows = conn.execute(
        "SELECT ts, rx_bytes, tx_bytes FROM peer_samples WHERE peer_id=? AND ts>? ORDER BY ts",
        (peer_id, start)).fetchall()
    arr = ([tuple(prev)] if prev else []) + [(r["ts"], r["rx_bytes"], r["tx_bytes"]) for r in rows]
    return _history_rates(arr)

def _peer_hourly_rates(conn, peer_id, start):
    """Почасовые суммы из SQL (длинные периоды): средняя скорость за час."""
    rows = conn.execute(_DELTA_CTE + """
        SELECT (ts / 3600) * 3600 AS h,
               SUM(CASE WHEN rx_bytes >= prx THEN rx_bytes - prx ELSE 0 END) AS rx,
               SUM(CASE WHEN tx_bytes >= ptx THEN tx_bytes - ptx ELSE 0 END) AS tx,
               MAX(ts) - MIN(pts) AS secs
          FROM s WHERE pts IS NOT NULL GROUP BY h ORDER BY h
    """, {"pid": peer_id, "start": start}).fetchall()
    out = []
    for r in rows:
        secs = r["secs"] or 0
        if secs > 0:
            out.append((r["h"] + 1800, (r["rx"] or 0) / secs, (r["tx"] or 0) / secs))
    return out

def _period_rates(conn, peer_id, period):
    seconds = next(p[2] for p in PERIODS if p[0] == period)
    start = 0 if seconds is None else int(time.time()) - seconds
    if seconds is not None and seconds <= 86400:
        return _peer_raw_rates(conn, peer_id, start)
    return _peer_hourly_rates(conn, peer_id, start)

def _bucket(points, max_points=120):
    """Слить соседние точки, чтобы график оставался читаемым."""
    n = len(points)
    if n <= max_points:
        return points
    size = (n + max_points - 1) // max_points
    out = []
    for i in range(0, n, size):
        chunk = points[i:i + size]
        out.append((chunk[-1][0],
                    sum(p[1] for p in chunk) / len(chunk),
                    sum(p[2] for p in chunk) / len(chunk)))
    return out

def _live_rate(conn, peer_id, sample, now):
    """Скорость «сейчас»: живой счётчик минус последняя выборка в базе."""
    if not sample:
        return None
    last = conn.execute("SELECT ts, rx_bytes, tx_bytes FROM peer_samples WHERE peer_id=? ORDER BY ts DESC LIMIT 1",
                        (peer_id,)).fetchone()
    if not last:
        return None
    dt = now - last["ts"]
    if dt <= 0 or sample["rx"] < last["rx_bytes"] or sample["tx"] < last["tx_bytes"]:
        return None
    return ((sample["rx"] - last["rx_bytes"]) / dt, (sample["tx"] - last["tx_bytes"]) / dt)

def _period_row(key, label, t, active):
    if t["n"] and t["t1"] and t["t1"] > t["t0"]:
        return {"key": key, "label": label, "active": active,
                "rx": _human(t["rx"]), "tx": _human(t["tx"]),
                "span": _ru_dur(t["t1"] - t["t0"])}
    return {"key": key, "label": label, "active": active,
            "rx": "—", "tx": "—", "span": "нет данных"}

def traffic_series(period="1h"):
    """Ряды суммарной скорости по всем пирам для графика на главной."""
    if period not in PERIOD_KEYS:
        period = "1h"
    seconds = next(p[2] for p in PERIODS if p[0] == period)
    now = int(time.time())
    start = 0 if seconds is None else now - seconds
    out = []
    try:
        conn = _db_connect()
    except Exception:
        conn = None
    if conn:
        try:
            for p in parse_peers():
                pk = p.get("public_key") or ""
                prow = conn.execute("SELECT id FROM peers WHERE public_key=?", (pk,)).fetchone()
                if not prow:
                    continue
                pid = prow["id"]
                if seconds is not None and seconds <= 86400:
                    pts = _peer_raw_rates(conn, pid, start)
                else:
                    pts = _peer_hourly_rates(conn, pid, start)
                pts = _bucket(pts, 90)
                if not pts:
                    continue
                out.append({
                    "name": p.get("name") or pk[:10],
                    "named": bool(p.get("name")),
                    "pk": pk,
                    "points": [[int(t), round(rx + tx, 1), round(rx, 1), round(tx, 1)]
                               for t, rx, tx in pts],
                })
        finally:
            conn.close()
    allp = [q for p in out for q in p["points"]]
    return {
        "period": period,
        "from": min((q[0] for q in allp), default=now),
        "to": max((q[0] for q in allp), default=now),
        "max": max((q[1] for q in allp), default=0),
        "peers": out,
    }

def _history_graph(rates, width=800, height=220):
    """SVG-график скорости с подписанными осями (скорость и время)."""
    if len(rates) < 2:
        return None
    maxv = max(max(p[1], p[2]) for p in rates)
    if maxv <= 0:
        return None
    left, right, top, bottom = 78, 12, 12, 28
    pw, ph = width - left - right, height - top - bottom
    t0, t1 = rates[0][0], rates[-1][0]
    span = max(1, t1 - t0)
    def X(t):
        return left + pw * (t - t0) / span
    def Y(v):
        return top + ph - ph * (v / maxv)
    def _poly(idx):
        return " ".join(f"{X(p[0]):.1f},{Y(p[idx]):.1f}" for p in rates)
    def _area(idx):
        pts = " ".join(f"{X(p[0]):.1f},{Y(p[idx]):.1f}" for p in rates)
        return f"{left:.1f},{top + ph:.1f} {pts} {left + pw:.1f},{top + ph:.1f}"
    yticks = [{"y": round(Y(maxv * i / 4), 1), "label": _human(maxv * i / 4) + "/с"}
              for i in range(5)]
    fmt = "%d.%m %H:%M" if span >= 86400 else ("%H:%M" if span >= 3600 else "%H:%M:%S")
    xticks = []
    for i in range(5):
        t = t0 + span * i / 4
        xticks.append({"x": round(X(t), 1), "label": time.strftime(fmt, time.localtime(t)),
                       "anchor": "start" if i == 0 else ("end" if i == 4 else "middle")})
    return {"rx": _poly(1), "tx": _poly(2),
            "rx_area": _area(1), "tx_area": _area(2),
            "max": _human(maxv) + "/с", "width": width, "height": height,
            "left": left, "right": width - right,
            "top": top, "bottom": top + ph,
            "yticks": yticks, "xticks": xticks,
            "from": time.strftime("%d.%m %H:%M", time.localtime(t0)),
            "to": time.strftime("%d.%m %H:%M", time.localtime(t1))}

# ================== ЖУРНАЛ И ПРОБЛЕМЫ ==================
LOG_TAIL_FILES = (
    ("awg-health", "/var/log/awg-health.log"),
    ("ru-routes", "/var/log/ru-routes-update.log"),
)
_logs_cache = {"ts": 0.0, "data": None}
_logs_lock = threading.Lock()

def _looks_like_error(line):
    """Похоже ли на настоящую ошибку (а не «failed 0» или «не рестартим»)."""
    if re.search(r"\bfailed\s+0\b", line, re.I):
        return False
    return bool(re.search(r"\bERROR\b|\bCRITICAL\b|Traceback|\bfailed\b|\bfailure\b|ошибк|не удалось",
                          line, re.I))

def _tail_lines(path, n=4):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 16384))
            data = f.read().decode("utf-8", errors="replace")
        lines = [ln.rstrip() for ln in data.splitlines() if ln.strip()]
        return lines[-n:]
    except Exception:
        return []

def _failed_units():
    r = _run(["systemctl", "--failed", "--plain", "--no-legend", "--no-pager"])
    if not r or r.returncode != 0:
        return []
    units = []
    for line in (r.stdout or b"").decode(errors="ignore").splitlines():
        parts = line.split()
        if parts and re.match(r"^[\w@:.-]+\.(service|timer|socket|mount|path|slice)$", parts[0]):
            units.append(parts[0])
    return units

def _logs_view_uncached():
    failed = _failed_units()
    tails = []
    tail_err = False
    for label, path in LOG_TAIL_FILES:
        lines = _tail_lines(path)
        if any(_looks_like_error(ln) for ln in lines):
            tail_err = True
        tails.append({"label": label, "text": "\n".join(lines) if lines else "—"})
    if failed:
        badge_cls, badge_text = "err", "есть сбои"
    elif tail_err:
        badge_cls, badge_text = "warn", "есть ошибки"
    else:
        badge_cls, badge_text = "ok", "чисто"
    return {
        "failed": failed,
        "failed_text": ", ".join(failed) if failed else "нет",
        "tails": tails,
        "badge_cls": badge_cls,
        "badge_text": badge_text,
    }

def logs_view(max_age=15):
    with _logs_lock:
        cached = _logs_cache["data"]
        if cached is not None and time.time() - _logs_cache["ts"] < max_age:
            return cached
    data = _logs_view_uncached()
    with _logs_lock:
        _logs_cache.update({"ts": time.time(), "data": data})
    return data

HS_OK_AGE = 180        # handshake не старше 3 минут — интерфейс/пир на связи
HS_ERR_AGE = 86400     # handshake старше суток — явно нет связи

def _hs_state(age):
    """Цвет handshake: (класс текста, класс точки, класс карточки)."""
    if age is None: return "hs-none", "", ""
    if age <= HS_OK_AGE: return "hs-ok", "on", ""
    if age <= HS_ERR_AGE: return "hs-warn", "warn", "stale-warn"
    return "hs-err", "err", "stale-err"

def peer_view(stats, public_key, now=None):
    s = stats.get(public_key or "")
    now = time.time() if now is None else now
    if not s:
        return {"endpoint": "—", "handshake": "нет", "online": False,
                "rx": "0 B", "tx": "0 B", "mac": "—",
                "hs_cls": "hs-none", "dot_cls": ""}
    age = max(0, int(now - s["handshake_ts"])) if s["handshake_ts"] else None
    hs_cls, dot_cls, _ = _hs_state(age)
    return {
        "endpoint": s["endpoint"] or "—",
        "handshake": "нет" if age is None else _ru_dur(age) + " назад",
        "online": age is not None and age <= HS_OK_AGE,
        "rx": _human(s["rx"]),
        "tx": _human(s["tx"]),
        "mac": cached_peer_mac(s["endpoint"]) or "—",
        "hs_cls": hs_cls,
        "dot_cls": dot_cls,
    }

def iface_status(iface):
    state = _svc_state(iface)
    info = _parse_iface(iface) if state == "active" else {"port": None, "peers": []}
    peers = info["peers"]
    hs = [p["handshake"] for p in peers if p.get("handshake") is not None]
    best_age = min(hs) if hs else None
    peers_active = sum(1 for p in peers if p.get("handshake") is not None and p["handshake"] <= HS_OK_AGE)
    # Карточка «зелёная», только если есть живые пиры. Раньше цвет считался по
    # самому свежему handshake, поэтому карточка светилась зелёной при мёртвых
    # клиентах.
    if peers_active:
        hs_cls, hs_card_cls = "hs-ok", ""
    elif best_age is not None and best_age <= HS_ERR_AGE:
        hs_cls, hs_card_cls = "hs-warn", "stale-warn"
    elif peers:
        hs_cls, hs_card_cls = "hs-err", "stale-err"
    else:
        hs_cls, hs_card_cls = "hs-none", ""
    up = _svc_uptime(iface)
    return {
        "name": iface,
        "state": state,
        "state_ru": {"active": "работает", "inactive": "остановлен", "failed": "ошибка",
                     "activating": "запускается", "deactivating": "останавливается"}.get(state, state),
        "cls": "ok" if state == "active" else ("err" if state == "failed" else "warn"),
        "port": info.get("port") or "—",
        "peers": len(peers),
        "peers_active": peers_active,
        "handshake": "нет" if best_age is None else _ru_dur(best_age) + " назад",
        "hs_cls": hs_cls,
        "hs_card_cls": hs_card_cls,
        "rx": _human(sum(p["rx"] for p in peers)),
        "tx": _human(sum(p["tx"] for p in peers)),
        "uptime": _ru_dur(up) if up is not None else "—",
    }

# ================== RU ROUTES ==================
RU_SCRIPT = "/usr/local/bin/update-ru-routes.sh"
RU_LOCK = "/run/update-ru-routes.lock"
RU_TABLE = "100"
RU_GATEWAY = "192.168.89.1"
RU_LIST_FILE = "/var/lib/ru-routes/ru-aggregated.zone"
RU_LOG = "/var/log/ru-routes-update.log"

_ru_lock = threading.Lock()
_ru_state = {"running": False, "ok": None, "msg": None, "finished": None}

def ru_routes_info():
    count = 0
    r = _run(["ip", "route", "show", "table", RU_TABLE])
    if r and r.returncode == 0:
        count = sum(1 for l in (r.stdout or b"").decode(errors="ignore").splitlines()
                    if f"via {RU_GATEWAY}" in l)
    updated = "—"
    try:
        updated = time.strftime("%d.%m %H:%M", time.localtime(os.path.getmtime(RU_LIST_FILE)))
    except OSError:
        pass
    last_log = "—"
    try:
        with open(RU_LOG, encoding="utf-8", errors="replace") as f:
            lines = [x.strip() for x in f.read().splitlines() if x.strip()]
        if lines:
            pick = next((x for x in reversed(lines) if "Added" in x or "ERROR" in x), lines[-1])
            last_log = pick.split(": ", 1)[-1]
    except Exception:
        pass
    return {"count": count, "updated": updated, "last_log": last_log}

def ru_state_view():
    with _ru_lock:
        st = dict(_ru_state)
    info = ru_routes_info()
    info.update({"running": st["running"], "ok": st["ok"], "finished": st["finished"]})
    return info

def _run_ru_update():
    ok, out = False, ""
    try:
        r = subprocess.run(["flock", "-n", RU_LOCK, RU_SCRIPT], capture_output=True, timeout=600)
        ok = r.returncode == 0
        out = (r.stdout + r.stderr).decode(errors="ignore").strip()
        if r.returncode == 1 and not out:
            out = "скрипт уже выполняется (flock)"
    except Exception as e:
        ok, out = False, str(e)
    with _ru_lock:
        _ru_state.update({"running": False, "ok": ok, "msg": out[-500:], "finished": time.time()})

def _public_asset(path):
    """Служебные иконки, которые iOS/Safari запрашивает без Basic-кредов."""
    return path == "/favicon.ico" or path.startswith("/apple-touch-icon")

@app.before_request
def auth():
    # Safari на iOS тянет favicon/apple-touch-icon отдельным процессом
    # (NetworkingExtension) без Authorization. Ответ 401 с WWW-Authenticate
    # вызывает второе окно пароля сразу после успешного входа. Отдаём 204.
    if request.method == "GET" and _public_asset(request.path):
        return Response(status=204)
    # Healthcheck для systemd/мониторинга: без пароля и без данных.
    if request.method == "GET" and request.path == "/healthz":
        return Response("ok\n", mimetype="text/plain")
    ip = _client_ip()
    if _rate_limited(ip):
        return Response("Too many failed login attempts. Try again later.\n", 429,
                        {'Retry-After': str(FAIL_WINDOW), 'Content-Type': 'text/plain'})
    a = request.authorization
    if a is not None:
        user_ok = hmac.compare_digest((a.username or "").encode("utf-8"), WEB_USER.encode("utf-8"))
        pass_ok = hmac.compare_digest((a.password or "").encode("utf-8"), WEB_PASSWORD.encode("utf-8"))
        if user_ok and pass_ok:
            _clear_fails(ip)
            return None
        _record_fail(ip)
    return Response('Auth required', 401, {'WWW-Authenticate': 'Basic realm="AWG", charset="UTF-8"'})

@app.before_request
def csrf_protect():
    if request.method == "POST":
        token = request.form.get("csrf", "")
        if not hmac.compare_digest(token.encode("utf-8"), CSRF_TOKEN.encode("utf-8")):
            abort(400)

@app.after_request
def security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    )
    return resp

TEMPLATE = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>AWG Router</title>
<style>
body{font-family:-apple-system,sans-serif;max-width:1000px;margin:20px auto;padding:0 15px}
h1{border-bottom:2px solid #333;padding-bottom:5px}
table{width:100%;border-collapse:collapse;margin:20px 0}
.table-scroll{overflow-x:auto;-webkit-overflow-scrolling:touch}
.table-scroll table{margin:0}
th,td{border:1px solid #ccc;padding:8px;text-align:left;font-size:14px}
th{background:#f0f0f0}
.btn{display:inline-block;padding:8px 14px;background:#007bff;color:white;text-decoration:none;border-radius:4px;border:none;cursor:pointer;font-size:14px}
.btn:hover{background:#0056b3}.btn-danger{background:#dc3545}.btn-danger:hover{background:#a71d2a}
.btn-sm{padding:4px 10px;font-size:12px}
.info{background:#e7f3ff;padding:12px;border-left:4px solid #007bff;margin:15px 0;font-size:14px}
.info code{background:rgba(0,0,0,0.05);padding:2px 5px;border-radius:3px}
.cards{display:flex;gap:14px;flex-wrap:wrap;margin:10px 0 20px}
.card{flex:1 1 320px;border:1px solid #ccc;border-radius:8px;padding:12px 14px;background:#fafafa}
.card-top{display:flex;justify-content:space-between;align-items:center;margin-bottom:6px}
.card-name{font-size:16px}
table.kv{width:100%;border:0;margin:0 0 8px}
table.kv th,table.kv td{border:0;padding:3px 0;font-size:13px;vertical-align:top}
table.kv th{background:none;color:#666;font-weight:500;width:105px;text-align:left}
.badge{display:inline-block;padding:3px 10px;border-radius:999px;font-size:12px;font-weight:600}
.badge.ok{background:#dcfce7;color:#166534}
.badge.err{background:#fee2e2;color:#991b1b}
.badge.warn{background:#fef9c3;color:#713f12}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:#bbb;margin-right:6px;vertical-align:middle}
.dot.on{background:#22c55e}
.dot.warn{background:#f59e0b}
.dot.err{background:#dc2626}
.hs-ok{color:#15803d;font-weight:600}
.hs-warn{color:#b45309;font-weight:600}
.hs-err{color:#dc2626;font-weight:600}
.hs-none{color:#999}
.card.stale-warn{border-color:#f59e0b;background:#fffdf5}
.card.stale-err{border-color:#dc2626;background:#fff5f5}
td code{background:rgba(0,0,0,0.05);padding:1px 4px;border-radius:3px;font-size:12px}
.btn-ghost{background:#e9ecef;color:#333;padding:2px 7px;font-size:12px}
.btn-ghost:hover{background:#d3d8dd}
.rename-form{display:none;gap:4px;align-items:center;margin:0}
.rename-form input{width:120px;padding:2px 5px;font-size:13px;border:1px solid #bbb;border-radius:4px}
.msgbar{padding:10px 14px;border-radius:8px;margin:10px 0;font-size:14px}
.msgbar.ok{background:#dcfce7;color:#166534;border:1px solid #86efac}
.msgbar.err{background:#fee2e2;color:#991b1b;border:1px solid #fca5a5}
.log{background:#f6f8fa;border:1px solid #e1e4e8;border-radius:6px;padding:8px 10px;font-size:11.5px;line-height:1.45;white-space:pre-wrap;word-break:break-word;margin:0;max-height:220px;overflow:auto;font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
.peer-link{color:#2563eb;text-decoration:none;font-weight:600}
.peer-link:hover{text-decoration:underline}
.periods{display:flex;gap:6px;flex-wrap:wrap}
.btn-active{box-shadow:inset 0 0 0 2px rgba(255,255,255,.55)}
.legend{display:flex;gap:14px;font-size:12px;color:#555;margin-top:8px;flex-wrap:wrap}
.legend span{cursor:default}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;vertical-align:middle;margin-right:5px}
.note{color:#666;font-size:12.5px}
.traffic-tip{position:absolute;pointer-events:none;background:rgba(17,24,39,.92);color:#fff;padding:6px 9px;border-radius:6px;font-size:12px;line-height:1.45;white-space:nowrap;transform:translate(-50%,-110%);z-index:2}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.45);display:flex;align-items:center;justify-content:center;padding:16px;z-index:10}
.modal[hidden]{display:none}
.modal-card{background:#fff;color:#111;border-radius:12px;padding:16px 18px;max-width:440px;width:100%;box-shadow:0 10px 40px rgba(0,0,0,.3)}
.modal-head{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:8px;font-size:16px}
</style></head><body>
<div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap">
<h1 style="flex:1;margin:0 0 5px">AWG Router — Управление клиентами</h1>
<form method="post" action="/reboot" style="margin:0"
      onsubmit="return confirm('Перезагрузить Raspberry Pi? VPN будет недоступен 1–2 минуты.')">
<input type="hidden" name="csrf" value="{{ csrf }}">
<button type="submit" class="btn btn-danger">⟳ Перезагрузить RPi</button>
</form>
</div>
<p style="margin:10px 0 15px"><a href="/upstream" style="color:#2563eb">⚙️ Настройки upstream (awg1.conf)</a></p>
{% if msg %}<div class="msgbar {{ 'ok' if ok else 'err' }}">{{ msg }}</div>{% endif %}
<h2 style="font-size:1.15rem;margin:20px 0 6px">Интерфейсы</h2>
<div class="cards">
{% for i in ifaces %}
<div class="card {{ i.hs_card_cls }}" id="if-{{ i.name }}">
<div class="card-top"><b class="card-name">{{ i.name }}</b><span class="badge {{ i.cls }}" data-f="state">{{ i.state_ru }}</span></div>
<table class="kv">
<tr><th>Порт</th><td data-f="port">{{ i.port }}</td></tr>
<tr><th>Пиры</th><td data-f="peers">{{ i.peers }} (активных {{ i.peers_active }})</td></tr>
<tr><th>Последний handshake</th><td><span class="{{ i.hs_cls }}" data-f="hs" title="зелёный — есть живой пир, оранжевый — был недавно, красный — нет связи больше суток">{{ i.handshake }}</span></td></tr>
<tr><th>Трафик</th><td><span data-f="rx">{{ i.rx }}</span> ↓ / <span data-f="tx">{{ i.tx }}</span> ↑</td></tr>
<tr><th>Uptime</th><td data-f="uptime">{{ i.uptime }}</td></tr>
</table>
<form method="post" action="/restart/{{ i.name }}" style="margin:0"
      onsubmit="return confirm('Перезапустить {{ i.name }}? Соединения через этот интерфейс кратковременно прервутся.')">
<input type="hidden" name="csrf" value="{{ csrf }}">
<button type="submit" class="btn btn-sm btn-danger">↻ Перезапустить {{ i.name }}</button>
</form>
</div>
{% endfor %}
<div class="card" id="ru-card">
<div class="card-top"><b class="card-name">RU-маршруты</b><span class="badge {{ ru.badge_cls }}" data-f="ru-badge">{{ ru.badge_text }}</span></div>
<table class="kv">
<tr><th>Сетей</th><td data-f="ru-count">{{ ru.count }}</td></tr>
<tr><th>Список от</th><td data-f="ru-updated">{{ ru.updated }}</td></tr>
<tr><th>Лог</th><td data-f="ru-log" style="font-size:12px;color:#555">{{ ru.last_log }}</td></tr>
</table>
<form method="post" action="/update-ru" style="margin:0"
      onsubmit="return confirm('Обновить таблицу российских адресов? Маршруты будут перестроены, это может занять до минуты.')">
<input type="hidden" name="csrf" value="{{ csrf }}">
<button type="submit" class="btn btn-sm">↻ Обновить RU-маршруты</button>
</form>
</div>
</div>
<h2 style="font-size:1.15rem;margin:20px 0 6px">История скорости</h2>
<div class="card" id="traffic-card">
<div class="card-top" style="margin-bottom:8px">
<div class="periods" id="traffic-periods">
{% for p in tperiods %}
<a class="btn btn-sm {{ 'btn-active' if p[0]=='1h' else 'btn-ghost' }}" data-period="{{ p[0] }}" href="#" onclick="setTrafficPeriod('{{ p[0] }}');return false">{{ p[1] }}</a>
{% endfor %}
</div>
<span class="note" id="traffic-summary"></span>
</div>
<div id="traffic-chart" style="position:relative"><div class="note">Загрузка…</div></div>
<div class="legend" id="traffic-legend"></div>
</div>
<div id="traffic-modal" class="modal" hidden>
<div class="modal-card">
<div class="modal-head"><b id="tm-name"></b><button type="button" class="btn btn-sm btn-ghost" onclick="closeTrafficCard()">✕</button></div>
<div id="tm-point" class="note" style="margin-bottom:8px"></div>
<div id="tm-live" style="font-size:13px;line-height:1.6">Загрузка…</div>
<div style="margin-top:12px"><a id="tm-link" class="btn btn-sm" href="#">Открыть карточку пира</a></div>
</div>
</div>
<h2 style="font-size:1.15rem;margin:20px 0 6px">Журнал и проблемы</h2>
<div class="card" id="logs-card">
<div class="card-top"><b class="card-name">Сервер</b><span class="badge {{ logs.badge_cls }}" data-f="logs-badge">{{ logs.badge_text }}</span></div>
<div style="font-size:13px;margin:2px 0 8px">Сбойные юниты: <b data-f="logs-failed">{{ logs.failed_text }}</b></div>
{% for t in logs.tails %}
<div style="font-size:13px;color:#666;margin:8px 0 3px">{{ t.label }}</div>
<pre class="log">{{ t.text }}</pre>
{% endfor %}
</div>
<div class="info">
<b>External endpoint:</b> <code>{{ ext }}:{{ port }}</code><br>
<b>Internal endpoint:</b> <code>{{ loc }}:{{ port }}</code><br>
<b>Peers:</b> {{ peers|length }}
</div>
<form method="post" action="/create"><input type="hidden" name="csrf" value="{{ csrf }}"><button type="submit" class="btn">+ Создать клиента</button></form>
<div class="table-scroll">
<table>
<tr><th>#</th><th>Имя</th><th>IP</th><th>Endpoint</th><th>MAC</th><th>Handshake</th><th>Трафик</th><th>QR</th><th>Конфиги</th><th></th></tr>
{% for p in peers %}
<tr data-pk="{{ p.public_key }}">
<td>{{ loop.index }}</td>
<td style="white-space:nowrap">{% if p.name %}<a class="peer-link" data-p="name" href="/peer/{{ p.name|urlencode }}" title="Подробная статистика по пиру">{{ p.display }}</a>{% else %}<span data-p="name">{{ p.display }}</span>{% endif %}{% if p.name %} <button type="button" class="btn btn-sm btn-ghost" title="Переименовать" onclick="showRename(this)">✎</button>
<form method="post" action="/rename/{{ p.name|urlencode }}" class="rename-form">
<input type="hidden" name="csrf" value="{{ csrf }}">
<input name="name" value="{{ p.name }}" maxlength="32" required title="Буквы, цифры, _ и -, до 32 символов">
<button type="submit" class="btn btn-sm" title="Сохранить">✓</button>
</form>{% endif %}</td>
<td>{{ p.ip }}</td>
<td><code data-p="endpoint">{{ p.endpoint }}</code></td>
<td><code data-p="mac" title="MAC из ARP-таблицы (только для клиентов локальной сети)">{{ p.mac }}</code></td>
<td style="white-space:nowrap"><span class="dot {{ p.dot_cls }}" data-p="dot"></span><span class="{{ p.hs_cls }}" data-p="hs" title="зелёный — на связи, оранжевый — был недавно, красный — нет связи больше суток">{{ p.handshake }}</span></td>
<td style="white-space:nowrap"><span data-p="rx">{{ p.rx }}</span> ↓ / <span data-p="tx">{{ p.tx }}</span> ↑</td>
{% if p.has_client %}
<td><a href="/qr/{{ p.name|urlencode }}" class="btn btn-sm">QR</a></td>
<td><a href="/config/{{ p.name|urlencode }}" class="btn btn-sm">.conf ×2</a></td>
{% else %}
<td colspan="2" style="color:#888">— нет файлов конфига —</td>
{% endif %}
<td>{% if p.name %}<form method="post" action="/delete/{{ p.name|urlencode }}" style="margin:0"><input type="hidden" name="csrf" value="{{ csrf }}"><button type="submit" class="btn btn-sm btn-danger" onclick="return confirm('Удалить пира {{ p.name }}?')">×</button></form>{% else %}—{% endif %}</td>
</tr>
{% endfor %}
</table>
</div>
<script>
function showRename(btn){
  const form = btn.nextElementSibling;
  if(!form) return;
  form.style.display = 'inline-flex';
  btn.style.display = 'none';
  const inp = form.querySelector('input[name="name"]');
  if(inp){ inp.focus(); inp.select(); }
}
async function refreshStatus(){
  try{
    const r = await fetch('/api/status', {cache:'no-store'});
    if(!r.ok) return;
    const d = await r.json();
    for(const n in d){
      const card = document.getElementById('if-'+n);
      if(!card) continue;
      const v = d[n];
      const set = (f, val) => { const el = card.querySelector('[data-f="'+f+'"]'); if(el) el.textContent = val; };
      const st = card.querySelector('[data-f="state"]');
      if(st){ st.textContent = v.state_ru; st.className = 'badge ' + v.cls; }
      set('port', v.port);
      set('peers', v.peers + ' (активных ' + v.peers_active + ')');
      const hsEl = card.querySelector('[data-f="hs"]');
      if(hsEl){ hsEl.textContent = v.handshake; hsEl.className = v.hs_cls || ''; }
      card.className = 'card' + (v.hs_card_cls ? ' ' + v.hs_card_cls : '');
      set('rx', v.rx); set('tx', v.tx);
      set('uptime', v.uptime);
    }
  }catch(e){}
}
async function refreshPeers(){
  try{
    const r = await fetch('/api/peers', {cache:'no-store'});
    if(!r.ok) return;
    const d = await r.json();
    document.querySelectorAll('tr[data-pk]').forEach(tr => {
      const v = d[tr.dataset.pk];
      if(!v) return;
      const q = f => tr.querySelector('[data-p="'+f+'"]');
      const ep = q('endpoint'); if(ep) ep.textContent = v.endpoint;
      const mac = q('mac'); if(mac) mac.textContent = v.mac;
      const hs = q('hs'); if(hs){ hs.textContent = v.handshake; hs.className = v.hs_cls || ''; }
      const rx = q('rx'); if(rx) rx.textContent = v.rx;
      const tx = q('tx'); if(tx) tx.textContent = v.tx;
      const dot = q('dot'); if(dot) dot.className = 'dot' + (v.dot_cls ? ' ' + v.dot_cls : '');
    });
  }catch(e){}
}
async function refreshRu(){
  try{
    const r = await fetch('/api/ru', {cache:'no-store'});
    if(!r.ok) return;
    const v = await r.json();
    const card = document.getElementById('ru-card');
    if(!card) return;
    const set = (f, val) => { const el = card.querySelector('[data-f="'+f+'"]'); if(el) el.textContent = val; };
    set('ru-count', v.count);
    set('ru-updated', v.updated);
    set('ru-log', v.last_log || '—');
    const b = card.querySelector('[data-f="ru-badge"]');
    if(b){
      if(v.running){ b.textContent = 'обновляется…'; b.className = 'badge warn'; }
      else if(v.ok === false){ b.textContent = 'ошибка'; b.className = 'badge err'; }
      else { b.textContent = 'актуально'; b.className = 'badge ok'; }
    }
  }catch(e){}
}
async function refreshLogs(){
  try{
    const r = await fetch('/api/logs', {cache:'no-store'});
    if(!r.ok) return;
    const v = await r.json();
    const card = document.getElementById('logs-card');
    if(!card) return;
    const set = (f, val) => { const el = card.querySelector('[data-f="'+f+'"]'); if(el) el.textContent = val; };
    set('logs-failed', v.failed_text);
    const b = card.querySelector('[data-f="logs-badge"]');
    if(b){ b.textContent = v.badge_text; b.className = 'badge ' + v.badge_cls; }
  }catch(e){}
}
const TRAFFIC_COLORS = ['#2563eb','#f59e0b','#10b981','#ef4444','#8b5cf6','#06b6d4','#f97316','#84cc16','#ec4899','#14b8a6','#eab308','#6366f1'];
let trafficPeriod = '1h';
let trafficData = null;
let trafficCtx = null;

function trafficFmt(v){
  if(v >= 1048576) return (v/1048576).toFixed(1)+' MiB/с';
  if(v >= 1024) return (v/1024).toFixed(1)+' KiB/с';
  return Math.round(v)+' B/с';
}
function trafficTime(ts, span){
  const d = new Date(ts*1000);
  const hm = String(d.getHours()).padStart(2,'0')+':'+String(d.getMinutes()).padStart(2,'0');
  if(span >= 86400) return d.getDate()+'.'+String(d.getMonth()+1).padStart(2,'0')+' '+hm;
  if(span >= 3600) return hm;
  return hm+':'+String(d.getSeconds()).padStart(2,'0');
}
function trafficEsc(s){
  return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function setTrafficPeriod(p){
  trafficPeriod = p;
  document.querySelectorAll('#traffic-periods a').forEach(a => {
    a.className = 'btn btn-sm ' + (a.dataset.period === p ? 'btn-active' : 'btn-ghost');
  });
  loadTraffic();
}
async function loadTraffic(){
  try{
    const r = await fetch('/api/traffic?period='+trafficPeriod, {cache:'no-store'});
    if(!r.ok) return;
    trafficData = await r.json();
    renderTraffic();
  }catch(e){}
}
function renderTraffic(){
  const host = document.getElementById('traffic-chart');
  if(!host) return;
  const legend = document.getElementById('traffic-legend');
  const summary = document.getElementById('traffic-summary');
  const peers = (trafficData && trafficData.peers) || [];
  if(!peers.length){
    host.innerHTML = '<div class="note">Нет данных за этот период.</div>';
    legend.innerHTML = ''; summary.textContent = '';
    trafficCtx = null;
    return;
  }
  const W=800, H=240, L=78, R=12, T=12, B=28;
  const pw=W-L-R, ph=H-T-B;
  const all = peers.flatMap(p => p.points);
  const t0 = Math.min(...all.map(q => q[0])), t1 = Math.max(...all.map(q => q[0]));
  const span = Math.max(1, t1-t0);
  const maxv = Math.max(...all.map(q => q[1])) || 1;
  const X = t => L + pw*(t-t0)/span;
  const Y = v => T + ph - ph*(v/maxv);
  const colors = peers.map((_,i) => TRAFFIC_COLORS[i % TRAFFIC_COLORS.length]);
  trafficCtx = {W, H, L, T, pw, ph, t0, span, maxv, peers, colors};

  let s = '<svg id="traffic-svg" viewBox="0 0 '+W+' '+H+'" style="width:100%;height:auto;display:block">';
  for(let i=0;i<=4;i++){
    const v=maxv*i/4, y=Y(v);
    s += '<line x1="'+L+'" y1="'+y+'" x2="'+(W-R)+'" y2="'+y+'" stroke="currentColor" opacity="0.12"/>'+
         '<text x="'+(L-6)+'" y="'+(y+3)+'" text-anchor="end" font-size="10" fill="currentColor" opacity="0.55">'+trafficFmt(v)+'</text>';
  }
  for(let i=0;i<=4;i++){
    const t=t0+span*i/4, x=X(t);
    s += '<line x1="'+x+'" y1="'+T+'" x2="'+x+'" y2="'+(T+ph)+'" stroke="currentColor" opacity="0.07"/>'+
         '<text x="'+x+'" y="'+(T+ph+15)+'" text-anchor="'+(i===0?'start':i===4?'end':'middle')+'" font-size="10" fill="currentColor" opacity="0.55">'+trafficTime(t, span)+'</text>';
  }
  peers.forEach((p,i) => {
    const pts = p.points.map(q => X(q[0]).toFixed(1)+','+Y(q[1]).toFixed(1)).join(' ');
    s += '<polyline class="traffic-line" data-i="'+i+'" fill="none" stroke="'+colors[i]+'" stroke-width="1.6" points="'+pts+'"/>';
  });
  s += '<line id="traffic-guide" x1="0" y1="'+T+'" x2="0" y2="'+(T+ph)+'" stroke="currentColor" opacity="0.35" stroke-dasharray="3 3" style="display:none"/>';
  s += '<g id="traffic-dots"></g></svg>';
  s += '<div class="traffic-tip" id="traffic-tip" style="display:none"></div>';
  host.innerHTML = s;
  summary.textContent = peers.length + ' пиров · пик ' + trafficFmt(maxv);

  const cur = peers.map((p,i) => ({i, name:p.name, v: p.points.length ? p.points[p.points.length-1][1] : 0, color: colors[i]}));
  cur.sort((a,b) => b.v - a.v);
  legend.innerHTML = cur.map(c => '<span data-i="'+c.i+'"><i style="background:'+c.color+'"></i>'+trafficEsc(c.name)+' · '+trafficFmt(c.v)+'</span>').join('');
  legend.querySelectorAll('span').forEach(el => {
    el.addEventListener('pointerenter', () => trafficHighlight(parseInt(el.dataset.i,10)));
    el.addEventListener('pointerleave', () => trafficHighlight(-1));
    el.addEventListener('click', () => openTrafficCard(parseInt(el.dataset.i,10)));
  });

  const svg = document.getElementById('traffic-svg');
  svg.addEventListener('pointermove', ev => {
    const best = trafficNearest(ev);
    if(!best){ trafficHighlight(-1); return; }
    trafficHighlight(best.i, best.point);
  });
  svg.addEventListener('pointerleave', () => trafficHighlight(-1));
  svg.addEventListener('click', ev => {
    const best = trafficNearest(ev);
    if(best) openTrafficCard(best.i, best.point);
  });
}
function trafficHighlight(idx, point){
  const svg = document.getElementById('traffic-svg');
  const c = trafficCtx;
  if(!svg || !c) return;
  const tip = document.getElementById('traffic-tip');
  const guide = document.getElementById('traffic-guide');
  const dots = document.getElementById('traffic-dots');
  const lines = svg.querySelectorAll('.traffic-line');
  if(idx < 0){
    lines.forEach(l => { l.setAttribute('opacity','1'); l.setAttribute('stroke-width','1.6'); });
    guide.style.display='none'; tip.style.display='none'; dots.innerHTML='';
    return;
  }
  lines.forEach(l => {
    const i = parseInt(l.dataset.i,10);
    l.setAttribute('opacity', i===idx ? '1' : '0.15');
    l.setAttribute('stroke-width', i===idx ? '3' : '1.6');
  });
  if(!point) return;
  const px = c.L + c.pw*(point[0]-c.t0)/c.span;
  const py = c.T + c.ph - c.ph*(point[1]/c.maxv);
  guide.setAttribute('x1',px); guide.setAttribute('y1',c.T);
  guide.setAttribute('x2',px); guide.setAttribute('y2',c.T+c.ph);
  guide.style.display='';
  dots.innerHTML = '<circle cx="'+px+'" cy="'+py+'" r="3.5" fill="'+c.colors[idx]+'" stroke="#fff" stroke-width="1"/>';
  tip.innerHTML = '<b>'+trafficEsc(c.peers[idx].name)+'</b><br>↓ '+trafficFmt(point[2])+' · ↑ '+trafficFmt(point[3])+
                  '<br><span style="opacity:.7">'+new Date(point[0]*1000).toLocaleTimeString()+'</span>';
  tip.style.display='';
  const rect = svg.getBoundingClientRect();
  tip.style.left = (px / c.W * rect.width) + 'px';
  tip.style.top = Math.max(44, py / c.H * rect.height) + 'px';
}
function trafficNearest(ev){
  const c = trafficCtx;
  const svg = document.getElementById('traffic-svg');
  if(!c || !svg) return null;
  const rect = svg.getBoundingClientRect();
  const x = (ev.clientX - rect.left) / rect.width * c.W;
  const y = (ev.clientY - rect.top) / rect.height * c.H;
  if(x < c.L || x > c.W - 12 || y < c.T || y > c.T + c.ph) return null;
  const t = c.t0 + (x - c.L) / c.pw * c.span;
  let best = null;
  c.peers.forEach((p,i) => {
    let bp = null, bd = Infinity;
    for(const q of p.points){
      const d = Math.abs(q[0]-t);
      if(d < bd){ bd = d; bp = q; }
    }
    if(!bp) return;
    const dist = Math.abs((c.T + c.ph - c.ph*(bp[1]/c.maxv)) - y);
    if(!best || dist < best.dist) best = {i, point: bp, dist};
  });
  if(!best || best.dist > 34) return null;
  return best;
}
async function openTrafficCard(idx, point){
  const c = trafficCtx;
  const modal = document.getElementById('traffic-modal');
  if(!c || !modal) return;
  const p = c.peers[idx];
  const pt = point || (p.points.length ? p.points[p.points.length-1] : null);
  document.getElementById('tm-name').textContent = p.name;
  document.getElementById('tm-point').innerHTML = pt
    ? new Date(pt[0]*1000).toLocaleString()+' · ↓ '+trafficFmt(pt[2])+' · ↑ '+trafficFmt(pt[3])
    : 'Нет данных за выбранный период.';
  const link = document.getElementById('tm-link');
  if(p.named){
    link.href = '/peer/' + encodeURIComponent(p.name);
    link.style.display = '';
  }else{
    link.style.display = 'none';
  }
  const live = document.getElementById('tm-live');
  live.textContent = 'Загрузка…';
  modal.hidden = false;
  try{
    const r = await fetch('/api/peers', {cache:'no-store'});
    const d = await r.json();
    const v = d[p.pk];
    live.innerHTML = v
      ? 'Endpoint <code>'+trafficEsc(v.endpoint)+'</code><br>Handshake '+trafficEsc(v.handshake)+
        '<br>Всего ↓ '+trafficEsc(v.rx)+' · ↑ '+trafficEsc(v.tx)
      : 'Нет живых данных по этому пиру.';
  }catch(e){
    live.textContent = 'Нет живых данных по этому пиру.';
  }
}
function closeTrafficCard(){
  const modal = document.getElementById('traffic-modal');
  if(modal) modal.hidden = true;
}

setInterval(refreshStatus, 10000);
setInterval(refreshPeers, 10000);
setInterval(refreshRu, 10000);
setInterval(refreshLogs, 30000);
const trafficModal = document.getElementById('traffic-modal');
if(trafficModal){
  trafficModal.addEventListener('click', ev => { if(ev.target === trafficModal) closeTrafficCard(); });
}
document.addEventListener('keydown', ev => { if(ev.key === 'Escape') closeTrafficCard(); });
loadTraffic();
setInterval(loadTraffic, 60000);
</script>
</body></html>"""

@app.route('/')
def index():
    _ensure_peer_info_thread()
    peers = parse_peers()
    stats = _peer_stats('awg0')
    now = time.time()
    for p in peers:
        p['ip'] = (p.get('allowed_ips') or '').split(',')[0].strip() or '—'
        p['display'] = p.get('name') or f"({(p.get('public_key') or '')[:12]}…)"
        p['has_client'] = bool(p.get('name') and os.path.exists(os.path.join(CLIENTS_DIR, f"{p['name']}.conf")))
        p.update(peer_view(stats, p.get('public_key'), now))
    ru = ru_state_view()
    ru["badge_cls"] = "warn" if ru["running"] else ("err" if ru["ok"] is False else "ok")
    ru["badge_text"] = "обновляется…" if ru["running"] else ("ошибка" if ru["ok"] is False else "актуально")
    return render_template_string(TEMPLATE, peers=peers, ext=detect_external(), loc=detect_internal(),
                                  port=get_listen_port(), csrf=CSRF_TOKEN,
                                  ifaces=[iface_status(n) for n in IFACE_SERVICES], ru=ru,
                                  logs=logs_view(), tperiods=[p[:2] for p in PERIODS],
                                  msg=request.args.get('msg'), ok=request.args.get('ok') == '1')

@app.route('/api/status')
def api_status():
    return Response(json.dumps({n: iface_status(n) for n in IFACE_SERVICES}, ensure_ascii=False),
                    mimetype='application/json')

@app.route('/api/ru')
def api_ru():
    return Response(json.dumps(ru_state_view(), ensure_ascii=False), mimetype='application/json')

@app.route('/api/logs')
def api_logs():
    return Response(json.dumps(logs_view(max_age=5), ensure_ascii=False), mimetype='application/json')

@app.route('/api/traffic')
def api_traffic():
    return Response(json.dumps(traffic_series(request.args.get('period', '1h')), ensure_ascii=False),
                    mimetype='application/json')

@app.post('/update-ru')
def update_ru():
    with _ru_lock:
        if _ru_state["running"]:
            return redirect(url_for('index', msg='Обновление RU-маршрутов уже выполняется', ok=0))
        _ru_state.update({"running": True, "ok": None, "msg": None})
    threading.Thread(target=_run_ru_update, daemon=True).start()
    return redirect(url_for('index', msg='Обновление RU-маршрутов запущено — это займёт до минуты', ok=1))

@app.route('/api/peers')
def api_peers():
    _ensure_peer_info_thread()
    stats = _peer_stats('awg0')
    now = time.time()
    return Response(json.dumps({pk: peer_view(stats, pk, now) for pk in stats}, ensure_ascii=False),
                    mimetype='application/json')

@app.post('/restart/<iface>')
def restart_iface(iface):
    if iface not in IFACE_SERVICES: abort(404)
    msg, ok = f"{iface} перезапущен", True
    try:
        r = subprocess.run(["systemctl", "restart", IFACE_SERVICES[iface]],
                           capture_output=True, timeout=60)
        if r.returncode != 0:
            ok = False
            err = (r.stderr or r.stdout or b"").decode(errors="ignore").strip()
            msg = f"Не удалось перезапустить {iface}: {err[:300] or 'код ' + str(r.returncode)}"
        else:
            subprocess.run(["systemctl", "restart", RULES_SERVICE], capture_output=True, timeout=60)
    except Exception as e:
        ok, msg = False, f"Не удалось перезапустить {iface}: {e}"
    return redirect(url_for('index', msg=msg, ok=1 if ok else 0))

@app.post('/create')
def create():
    os.makedirs(CLIENTS_DIR, exist_ok=True)
    if detect_external() == "0.0.0.0":
        return redirect(url_for('index', msg='Не удалось определить внешний IP — клиент не создан', ok=0))
    if _svc_state('awg0') != 'active':
        # Иначе пир попадёт в конфиг, но не в работающий интерфейс: клиент
        # получит .conf, который «не подключается», до следующего рестарта.
        return redirect(url_for('index', msg='awg0 не запущен — сначала поднимите интерфейс', ok=0))
    with open(AWG_CONF + '.lock', 'w', encoding="utf-8") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            peers = parse_peers()
            ip_last = next_ip(peers)
            if ip_last is None:
                return "Все IP в подсети 10.8.0.0/24 заняты", 400
            try:
                priv, pub = gen_keypair()
            except Exception as e:
                return redirect(url_for('index', msg=f'Не удалось сгенерировать ключи: {e}', ok=0))
            existing = {p.get('name') for p in peers}
            while True:
                name = "peer_" + secrets.token_hex(3)
                if name not in existing:
                    break
            ip32 = f"10.8.0.{ip_last}/32"
            with open(AWG_CONF, 'a', encoding="utf-8") as f:
                f.write(f"\n# Name = {name}\n[Peer]\nPublicKey = {pub}\nAllowedIPs = {ip32}\n")
            os.chmod(AWG_CONF, 0o600)
            r = subprocess.run(['awg', 'set', 'awg0', 'peer', pub, 'allowed-ips', ip32],
                               capture_output=True, timeout=10)
            if r.returncode != 0:
                rewrite_peers(peers)
                err = (r.stderr or b'').decode(errors='ignore').strip()
                return redirect(url_for('index', msg=f'awg set не применил пира: {err[:200] or r.returncode}', ok=0))
            try:
                write_client_confs(name, priv, ip32)
            except Exception as e:
                # откат: пир не должен остаться без конфигов
                rewrite_peers(peers)
                subprocess.run(['awg', 'set', 'awg0', 'peer', pub, 'remove'],
                               check=False, timeout=10)
                return redirect(url_for('index', msg=f'Не удалось записать конфиги клиента: {e}', ok=0))
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)
    return redirect(url_for('index'))

NAME_RE = re.compile(r'^[\w-]{1,32}$')

@app.post('/delete/<name>')
def delete(name):
    if not NAME_RE.match(name): abort(400)
    with open(AWG_CONF + '.lock', 'w', encoding="utf-8") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            peers = parse_peers()
            target = next((p for p in peers if p.get('name') == name), None)
            if target and target.get('public_key'):
                ep = (_peer_stats('awg0').get(target['public_key']) or {}).get('endpoint')
                ip = _endpoint_ip(ep)
                # Удаляем из ядра раньше конфига: если не получилось — конфиг
                # не трогаем, иначе пир останется живым до перезагрузки.
                r = subprocess.run(['awg', 'set', 'awg0', 'peer', target['public_key'],
                                    'remove'], capture_output=True, timeout=10)
                if r.returncode != 0 and _svc_state('awg0') == 'active':
                    err = (r.stderr or b'').decode(errors='ignore').strip()
                    return redirect(url_for('index', msg=f'awg не удалил пира: {err[:200] or r.returncode}', ok=0))
                if ip:
                    with _peer_info_lock:
                        _peer_info.pop(ip, None)
                    _save_peer_info()
                _drop_history(target['public_key'])
            else:
                return redirect(url_for('index', msg=f'Пир «{name}» не найден в конфиге', ok=0))
            peers = [p for p in peers if p.get('name') != name]
            rewrite_peers(peers)
            for suffix in ('', '-local'):
                fp = os.path.join(CLIENTS_DIR, f"{name}{suffix}.conf")
                if os.path.exists(fp): os.remove(fp)
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)
    return redirect(url_for('index'))

@app.post('/rename/<old>')
def rename(old):
    if not NAME_RE.match(old): abort(400)
    new = (request.form.get('name') or '').strip()
    if not NAME_RE.match(new):
        return redirect(url_for('index', msg='Недопустимое имя: буквы, цифры, _ и -, до 32 символов', ok=0))
    if new == old:
        return redirect(url_for('index', msg='Имя не изменилось', ok=1))
    with open(AWG_CONF + '.lock', 'w', encoding="utf-8") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            peers = parse_peers()
            if not any(p.get('name') == old for p in peers):
                return redirect(url_for('index', msg=f'Пир {old} не найден', ok=0))
            if any(p.get('name') == new for p in peers):
                return redirect(url_for('index', msg=f'Имя «{new}» уже занято', ok=0))
            with open(AWG_CONF, encoding="utf-8") as f:
                lines = f.readlines()
            marker = f'# Name = {old}'
            idx = next((i for i, line in enumerate(lines) if line.strip() == marker), None)
            if idx is None:
                return redirect(url_for('index', msg='Не нашёл имя в конфиге', ok=0))
            lines[idx] = f'# Name = {new}\n'
            _atomic_write(AWG_CONF, "".join(lines))
            for suffix in ('', '-local'):
                src = os.path.join(CLIENTS_DIR, f"{old}{suffix}.conf")
                dst = os.path.join(CLIENTS_DIR, f"{new}{suffix}.conf")
                if os.path.exists(src):
                    os.replace(src, dst)
                    os.chmod(dst, 0o600)
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)
    return redirect(url_for('index', msg=f'Пир «{old}» переименован в «{new}»', ok=1))

# ================== СТРАНИЦА ПИРА ==================
def peer_detail(name, period="24h"):
    peer = next((p for p in parse_peers() if p.get("name") == name), None)
    if not peer:
        return None
    if period not in PERIOD_KEYS:
        period = "24h"
    stats = _peer_stats("awg0")
    pk = peer.get("public_key") or ""
    sample = stats.get(pk)
    v = peer_view(stats, pk)
    files = []
    for suffix, label, kind in (("", "внешний", "external"), ("-local", "локальный", "local")):
        path = os.path.join(CLIENTS_DIR, f"{name}{suffix}.conf")
        try:
            st = os.stat(path)
        except OSError:
            continue
        files.append({"label": label, "kind": kind, "name": os.path.basename(path),
                      "size": st.st_size,
                      "mtime": time.strftime("%d.%m.%Y %H:%M", time.localtime(st.st_mtime))})
    raw = [ln.strip() for ln in peer.get("raw") or []]
    allowed = [a.strip() for a in (peer.get("allowed_ips") or "—").split(",")]
    now = int(time.time())

    rows, samples, first_seen = [], 0, "—"
    graph, period_label, avg_rx, avg_tx = None, "24 часа", "—", "—"
    rate_rx = rate_tx = "—"
    try:
        db_size = _human(os.path.getsize(PEER_DB)) if os.path.exists(PEER_DB) else "—"
    except OSError:
        db_size = "—"
    try:
        conn = _db_connect()
    except Exception:
        conn = None
    if conn:
        try:
            prow = conn.execute("SELECT id, first_seen FROM peers WHERE public_key=?", (pk,)).fetchone()
            if prow:
                peer_id = prow["id"]
                with conn:
                    conn.execute("UPDATE peers SET name=? WHERE id=? AND (name IS NULL OR name<>?)",
                                 (name, peer_id, name))
                samples = conn.execute("SELECT COUNT(*) FROM peer_samples WHERE peer_id=?",
                                       (peer_id,)).fetchone()[0]
                first_seen = time.strftime("%d.%m.%Y %H:%M", time.localtime(prow["first_seen"]))
                for key, label, seconds in PERIODS:
                    start = 0 if seconds is None else now - seconds
                    t = _peer_totals(conn, peer_id, start)
                    rows.append(_period_row(key, label, t, key == period))
                    if key == period:
                        period_label = label
                        span = (t["t1"] - t["t0"]) if t["n"] and t["t1"] > t["t0"] else 0
                        if span:
                            avg_rx = _human(t["rx"] / span) + "/с"
                            avg_tx = _human(t["tx"] / span) + "/с"
                graph = _history_graph(_bucket(_period_rates(conn, peer_id, period)))
                live = _live_rate(conn, peer_id, sample, now)
                if live:
                    rate_rx, rate_tx = _human(live[0]) + "/с", _human(live[1]) + "/с"
        finally:
            conn.close()
    if not rows:
        empty = {"n": 0, "t0": None, "t1": None, "rx": 0, "tx": 0}
        rows = [_period_row(key, label, empty, key == period) for key, label, _ in PERIODS]
    return {
        "name": name,
        "ip": allowed[0] if allowed else "—",
        "public_key": pk,
        "endpoint": v["endpoint"],
        "mac": v["mac"],
        "handshake": v["handshake"],
        "hs_cls": v["hs_cls"],
        "dot_cls": v["dot_cls"],
        "rx": v["rx"],
        "tx": v["tx"],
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
        "psk": "есть" if any(ln.startswith("PresharedKey") for ln in raw) else "нет",
        "keepalive": next((ln.split("=", 1)[1].strip() for ln in raw
                           if ln.startswith("PersistentKeepalive")), "—"),
    }

PEER_TEMPLATE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>Пир {{ name }} — AWG Router</title>
<style>
:root{--bg:#f5f6f8;--card:#fff;--text:#111827;--muted:#6b7280;--border:#e5e7eb;--chip:#f3f4f6;--accent:#2563eb;--accent2:#f59e0b;--ok:#16a34a;--warn:#d97706;--err:#dc2626}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#171a21;--text:#e5e7eb;--muted:#9ca3af;--border:#2a2f3a;--chip:#20242d;--accent:#60a5fa;--accent2:#fbbf24;--ok:#4ade80;--warn:#fbbf24;--err:#f87171}}
*{box-sizing:border-box}
body{font-family:-apple-system,system-ui,sans-serif;background:var(--bg);color:var(--text);margin:0;padding:24px 16px;line-height:1.45}
.wrap{max-width:980px;margin:0 auto}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
h1{font-size:1.5rem;margin:0 0 4px;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
h2{font-size:1rem;margin:0 0 12px}
.topbar{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:18px}
.topbar .links{display:flex;gap:8px;flex-wrap:wrap}
.head{display:flex;justify-content:space-between;align-items:flex-start;gap:14px;flex-wrap:wrap;margin-bottom:16px}
.sub{color:var(--muted);font-size:13px}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:16px;margin:0 0 16px;box-shadow:0 1px 2px rgba(0,0,0,.04)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:16px}
.tile{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:12px 14px}
.tile-label{color:var(--muted);font-size:12px;margin-bottom:4px}
.tile-value{font-size:1.25rem;font-weight:700;font-variant-numeric:tabular-nums}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:0 16px}
code{background:var(--chip);padding:1px 5px;border-radius:4px;font-size:12.5px;word-break:break-all}
.dot{display:inline-block;width:10px;height:10px;border-radius:50%;background:#9ca3af}
.dot.on{background:var(--ok)}.dot.warn{background:var(--warn)}.dot.err{background:var(--err)}
.hs-ok{color:var(--ok);font-weight:600}.hs-warn{color:var(--warn);font-weight:600}.hs-err{color:var(--err);font-weight:600}.hs-none{color:var(--muted)}
.badge{display:inline-flex;align-items:center;padding:5px 12px;border-radius:999px;background:var(--chip);font-size:12px;white-space:nowrap}
table.kv{width:100%;border-collapse:collapse}
table.kv th,table.kv td{border-bottom:1px solid var(--border);padding:7px 4px;font-size:13.5px;text-align:left;vertical-align:top}
table.kv tr:last-child th,table.kv tr:last-child td{border-bottom:0}
table.kv th{color:var(--muted);font-weight:500;width:150px}
table.files{width:100%;border-collapse:collapse}
table.files th,table.files td{border-bottom:1px solid var(--border);padding:8px 6px;font-size:13px;text-align:left}
table.files th{color:var(--muted);font-weight:500}
table.files tr:last-child td{border-bottom:0}
tr.active td{background:var(--chip);font-weight:600}
.btn{display:inline-block;padding:7px 12px;background:var(--accent);color:#fff;text-decoration:none;border-radius:8px;border:none;cursor:pointer;font-size:13px}
.btn:hover{filter:brightness(.93);text-decoration:none}
.btn-sm{padding:5px 10px;font-size:12px}
.btn-ghost{background:var(--chip);color:var(--text)}
.btn-danger{background:var(--err)}
.btn-active{box-shadow:inset 0 0 0 2px rgba(255,255,255,.55)}
.periods{display:flex;gap:6px;flex-wrap:wrap}
.card-head{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:10px}
.card-head h2{margin:0}
.legend{display:flex;gap:16px;font-size:12px;color:var(--muted);margin-top:8px;flex-wrap:wrap}
.legend i{display:inline-block;width:14px;height:3px;vertical-align:middle;margin-right:5px;border-radius:2px}
.note{color:var(--muted);font-size:12.5px}
input[type=text]{padding:6px 10px;border:1px solid var(--border);border-radius:8px;font-size:13px;width:150px;background:var(--card);color:var(--text)}
form.inline{display:inline-flex;gap:8px;align-items:center;margin:0 10px 0 0}
.configs{display:grid;grid-template-columns:1fr auto;gap:18px;align-items:start}
@media (max-width:640px){.configs{grid-template-columns:1fr}}
.file-row{display:flex;justify-content:space-between;gap:10px;align-items:center;padding:8px 0;border-bottom:1px solid var(--border);flex-wrap:wrap}
.file-row:last-child{border-bottom:0}
.file-actions{display:flex;gap:8px}
.qr{width:170px;height:170px;image-rendering:pixelated;background:#fff;padding:8px;border-radius:12px;border:1px solid var(--border)}
</style></head><body>
<div class="wrap">
<div class="topbar">
<a href="/">← Все клиенты</a>
<div class="links">
<a class="btn btn-sm btn-ghost" href="/qr/{{ name|urlencode }}">QR-коды</a>
<a class="btn btn-sm btn-ghost" href="/config/{{ name|urlencode }}">Скачать .zip</a>
</div>
</div>

<div class="head">
<div>
<h1><span class="dot {{ dot_cls }}"></span>{{ name }}</h1>
<div class="sub"><code>{{ ip }}</code> · endpoint <code data-p="endpoint">{{ endpoint }}</code> · MAC <code data-p="mac">{{ mac }}</code></div>
</div>
<span class="badge"><span class="{{ hs_cls }}" data-p="hs">{{ handshake }}</span></span>
</div>

<div class="tiles">
<div class="tile"><div class="tile-label">Получено ↓</div><div class="tile-value" data-p="rx">{{ rx }}</div></div>
<div class="tile"><div class="tile-label">Отправлено ↑</div><div class="tile-value" data-p="tx">{{ tx }}</div></div>
<div class="tile"><div class="tile-label">Скорость ↓</div><div class="tile-value">{{ rate_rx }}</div></div>
<div class="tile"><div class="tile-label">Скорость ↑</div><div class="tile-value">{{ rate_tx }}</div></div>
</div>

<div class="card">
<div class="card-head">
<h2>История скорости</h2>
<div class="periods">
{% for p in periods %}
<a class="btn btn-sm {{ 'btn-active' if p.active else 'btn-ghost' }}" href="/peer/{{ name|urlencode }}?period={{ p.key }}">{{ p.label }}</a>
{% endfor %}
</div>
</div>
{% if graph %}
<svg viewBox="0 0 {{ graph.width }} {{ graph.height }}" style="width:100%;height:auto;display:block">
{% for y in graph.yticks %}<line x1="{{ graph.left }}" y1="{{ y.y }}" x2="{{ graph.right }}" y2="{{ y.y }}" stroke="currentColor" opacity="0.12" stroke-width="1"/><text x="{{ graph.left - 6 }}" y="{{ y.y + 3 }}" text-anchor="end" font-size="10" fill="currentColor" opacity="0.55">{{ y.label }}</text>{% endfor %}
{% for x in graph.xticks %}<line x1="{{ x.x }}" y1="{{ graph.top }}" x2="{{ x.x }}" y2="{{ graph.bottom }}" stroke="currentColor" opacity="0.07" stroke-width="1"/><text x="{{ x.x }}" y="{{ graph.bottom + 15 }}" text-anchor="{{ x.anchor }}" font-size="10" fill="currentColor" opacity="0.55">{{ x.label }}</text>{% endfor %}
<polygon points="{{ graph.rx_area }}" fill="var(--accent)" opacity="0.10"/>
<polygon points="{{ graph.tx_area }}" fill="var(--accent2)" opacity="0.10"/>
<polyline fill="none" stroke="var(--accent)" stroke-width="1.6" points="{{ graph.rx }}"/>
<polyline fill="none" stroke="var(--accent2)" stroke-width="1.6" points="{{ graph.tx }}"/>
</svg>
<div class="legend"><span><i style="background:var(--accent)"></i>принято</span><span><i style="background:var(--accent2)"></i>отправлено</span><span>пик {{ graph.max }}</span><span>средний ↓ {{ avg_rx }} / ↑ {{ avg_tx }}</span></div>
<div class="note">{{ period_label }}: {{ graph.from }} — {{ graph.to }}</div>
{% else %}
<div class="note">За период «{{ period_label }}» данных нет: выборки идут раз в ~2 минуты. Выберите период побольше или подождите.</div>
{% endif %}
</div>

<div class="grid">
<div class="card">
<h2>За период</h2>
<div style="overflow-x:auto">
<table class="files">
<tr><th>Период</th><th>Получено ↓</th><th>Отправлено ↑</th><th>Интервал</th></tr>
{% for row in periods %}
<tr class="{{ 'active' if row.active else '' }}"><td><a href="/peer/{{ name|urlencode }}?period={{ row.key }}">{{ row.label }}</a></td><td>{{ row.rx }}</td><td>{{ row.tx }}</td><td>{{ row.span }}</td></tr>
{% endfor %}
</table>
</div>
</div>
<div class="card">
<h2>Параметры</h2>
<table class="kv">
<tr><th>Публичный ключ</th><td><code>{{ public_key }}</code></td></tr>
<tr><th>AllowedIPs</th><td><code>{{ allowed }}</code></td></tr>
<tr><th>PresharedKey</th><td>{{ psk }}</td></tr>
<tr><th>Keepalive</th><td>{{ keepalive }}</td></tr>
<tr><th>Первая выборка</th><td>{{ first_seen }}</td></tr>
<tr><th>Выборок в базе</th><td>{{ samples }}</td></tr>
<tr><th>Размер базы</th><td>{{ db_size }}</td></tr>
</table>
</div>
</div>

<div class="card">
<h2>Конфиги клиента</h2>
{% if files %}
<div class="configs">
<div>
{% for f in files %}
<div class="file-row">
<div><b>{{ f.label }}</b> <code>{{ f.name }}</code><div class="note">{{ f.size }} Б · {{ f.mtime }}</div></div>
<div class="file-actions">
<a class="btn btn-sm btn-ghost" href="/qr/{{ name|urlencode }}/{{ f.kind }}">QR</a>
<a class="btn btn-sm" href="/config/{{ name|urlencode }}/{{ f.kind }}">Скачать</a>
</div>
</div>
{% endfor %}
</div>
<div>
<img class="qr" src="/qr/{{ name|urlencode }}/external" alt="QR внешнего конфига">
<div class="note" style="text-align:center;margin-top:6px">QR внешнего конфига</div>
</div>
</div>
{% else %}
<div class="note">Файлы конфигов не найдены в {{ clients_dir }}.</div>
{% endif %}
</div>

<div class="card">
<h2>Действия</h2>
<form method="post" action="/rename/{{ name|urlencode }}" class="inline">
<input type="hidden" name="csrf" value="{{ csrf }}">
<input type="text" name="name" value="{{ name }}" maxlength="32" required title="Буквы, цифры, _ и -, до 32 символов">
<button type="submit" class="btn btn-sm">Переименовать</button>
</form>
<form method="post" action="/delete/{{ name|urlencode }}" class="inline"
      onsubmit="return confirm('Удалить пира {{ name }}?')">
<input type="hidden" name="csrf" value="{{ csrf }}">
<button type="submit" class="btn btn-sm btn-danger">Удалить пира</button>
</form>
</div>

<script>
const PK = {{ public_key|tojson }};
async function refreshPeer(){
  try{
    const r = await fetch('/api/peers', {cache:'no-store'});
    if(!r.ok) return;
    const d = await r.json();
    const v = d[PK];
    if(!v) return;
    const set = (f, val) => { document.querySelectorAll('[data-p="'+f+'"]').forEach(el => el.textContent = val); };
    set('endpoint', v.endpoint); set('mac', v.mac); set('rx', v.rx); set('tx', v.tx);
    set('hs', v.handshake);
    document.querySelectorAll('[data-p="hs"]').forEach(el => el.className = v.hs_cls || '');
    const dot = document.querySelector('.head .dot');
    if(dot) dot.className = 'dot' + (v.dot_cls ? ' ' + v.dot_cls : '');
  }catch(e){}
}
setInterval(refreshPeer, 10000);
</script>
</div>
</body></html>"""

@app.route('/peer/<name>')
def peer_page(name):
    if not NAME_RE.match(name):
        abort(400)
    _ensure_peer_info_thread()
    d = peer_detail(name, request.args.get("period", "24h"))
    if not d:
        abort(404)
    return render_template_string(PEER_TEMPLATE, clients_dir=CLIENTS_DIR, csrf=CSRF_TOKEN, **d)

@app.route('/qr/<name>/<kind>')
def qr(name, kind):
    if kind not in ('external', 'local'):
        abort(404)
    if not NAME_RE.match(name):
        abort(400)
    path = os.path.join(CLIENTS_DIR, f"{name}{'-local' if kind == 'local' else ''}.conf")
    if not os.path.exists(path):
        abort(404)
    with open(path, encoding="utf-8") as f:
        content = f.read()
    try:
        png = subprocess.check_output(
            ['qrencode', '-t', 'PNG', '-o', '-', '-s', '6', content], timeout=15)
    except (OSError, subprocess.SubprocessError):
        abort(500)
    return Response(png, mimetype='image/png')

@app.route('/config/<name>/<kind>')
def config(name, kind):
    if kind not in ('external', 'local'):
        abort(404)
    if not NAME_RE.match(name):
        abort(400)
    fname = f"{name}{'-local' if kind == 'local' else ''}.conf"
    path = os.path.join(CLIENTS_DIR, fname)
    if not os.path.exists(path):
        abort(404)
    return send_file(path, as_attachment=True, download_name=fname, mimetype='text/plain')

QR_TEMPLATE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>QR — {{ name }}</title>
<style>
body{font-family:system-ui,sans-serif;max-width:860px;margin:2rem auto;padding:0 1rem;color:#222}
h1{font-size:20px;border-bottom:2px solid #333;padding-bottom:6px}
.qrs{display:flex;gap:20px;flex-wrap:wrap}
.qr{flex:1 1 320px;border:1px solid #ddd;border-radius:8px;padding:14px;text-align:center;background:#fff}
.qr h2{font-size:15px;margin:4px 0 10px}
.qr img{width:100%;max-width:320px;height:auto}
.note{color:#666;font-size:12px;margin-top:8px}
.btn{display:inline-block;padding:8px 14px;background:#007bff;color:#fff;text-decoration:none;border-radius:4px;margin:16px 8px 0 0}
</style></head><body>
<h1>QR — {{ name }}</h1>
<div class="qrs">
<div class="qr"><h2>Внешний</h2><img src="/qr/{{ name|urlencode }}/external" alt="QR внешний"><div class="note">Endpoint — внешний IP</div></div>
<div class="qr"><h2>Локальный</h2><img src="/qr/{{ name|urlencode }}/local" alt="QR локальный"><div class="note">Endpoint — адрес в локальной сети</div></div>
</div>
<p><a class="btn" href="/config/{{ name|urlencode }}">Скачать оба конфига (.zip)</a>
<a class="btn" style="background:#6c757d" href="/">← Назад</a></p>
</body></html>"""

@app.route('/qr/<name>')
def qr_page(name):
    if not NAME_RE.match(name): abort(400)
    if not os.path.exists(os.path.join(CLIENTS_DIR, f"{name}.conf")): abort(404)
    return render_template_string(QR_TEMPLATE, name=name)

@app.route('/config/<name>')
def config_zip(name):
    if not NAME_RE.match(name): abort(400)
    files = [os.path.join(CLIENTS_DIR, f"{name}{s}") for s in (".conf", "-local.conf")]
    files = [p for p in files if os.path.exists(p)]
    if not files: abort(404)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        for p in files:
            z.write(p, os.path.basename(p))
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"{name}-awg.zip",
                     mimetype="application/zip")


# ================== UPSTREAM (awg1.conf) ==================
AWG1_CONF = os.path.join(CONFIG_DIR, "awg1.conf")
UPSTREAM_SERVICE = "awg-quick@awg1"

UPSTREAM_TEMPLATE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<title>AWG Router — Upstream</title>
<style>
body{font-family:system-ui,sans-serif;max-width:900px;margin:2rem auto;padding:0 1rem;color:#222}
h1{font-size:1.6rem}
textarea{width:100%;min-height:480px;font-family:ui-monospace,monospace;font-size:13px;padding:10px;border:1px solid #ccc;border-radius:8px;box-sizing:border-box}
button{padding:10px 18px;background:#2563eb;color:#fff;border:none;border-radius:8px;cursor:pointer;font-size:15px}
button:hover{background:#1d4ed8}
.msg{padding:10px 14px;border-radius:8px;margin:10px 0}
.msg.ok{background:#dcfce7;color:#166534;border:1px solid #86efac}
.msg.err{background:#fee2e2;color:#991b1b;border:1px solid #fca5a5}
.note{background:#fef9c3;border:1px solid #fde047;padding:10px 14px;border-radius:8px;color:#713f12;font-size:14px;line-height:1.45}
a{color:#2563eb}
</style></head><body>
<p><a href="/">← назад к клиентам</a></p>
<h1>Upstream (awg1.conf)</h1>
<div class="note">
  <b>Внимание:</b> вставляй <b>полный</b> конфиг от VPN-провайдера (секции <code>[Interface]</code> и <code>[Peer]</code>).
  После сохранения сервис <code>awg-quick@awg1</code> перезапустится. Если handshake не появится за 25 сек — конфиг откатится к бэкапу.
  <br>Строка <code>Table = off</code> добавляется автоматически (защита от поломки RPi).
</div>
{% if msg %}<div class="msg {{ 'ok' if ok else 'err' }}">{{ msg }}</div>{% endif %}
<form method="post" action="/upstream">
  <input type="hidden" name="csrf" value="{{ csrf }}">
  <p><textarea name="config" spellcheck="false">{{ current }}</textarea></p>
  <button type="submit">Сохранить и перезапустить awg1</button>
</form>
{% if backup_path %}<p>Бэкап: <code>{{ backup_path }}</code></p>{% endif %}
</body></html>
"""

def _is_valid_upstream(text):
    t = text.strip()
    if not t: return False, "пустой конфиг"
    for marker in ("[Interface]", "[Peer]", "PrivateKey", "PublicKey", "Endpoint"):
        if marker not in t: return False, f"в конфиге нет {marker}"
    return True, ""

def _test_upstream(text):
    fd, tmp = tempfile.mkstemp(prefix="awg1-test-", suffix=".conf")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        r = subprocess.run(["awg-quick", "strip", tmp], capture_output=True, timeout=10)
        return r.returncode == 0, (r.stderr or r.stdout).decode(errors="ignore")
    except Exception as e:
        return False, str(e)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass

def _wait_handshake(max_sec=25):
    deadline = time.time() + max_sec
    while time.time() < deadline:
        try:
            out = subprocess.check_output(["awg", "show", "awg1"], timeout=5, stderr=subprocess.DEVNULL).decode()
            if any("latest handshake" in l and "ago" in l for l in out.splitlines()):
                return True
        except Exception: pass
        time.sleep(2)
    return False

@app.route("/upstream", methods=["GET", "POST"])
def upstream():
    # Авторизация и CSRF уже проверены в before_request.
    msg, ok, backup_path = None, True, None
    if request.method == "POST":
        text = (request.form.get("config") or "").replace("\r\n", "\n").strip()

        # Защита от человеческого фактора: принудительно добавляем Table = off
        if "Table = off" not in text:
            text = text.replace("[Interface]", "[Interface]\nTable = off")

        valid, err = _is_valid_upstream(text)
        if not valid:
            msg, ok = f"Не сохранено: {err}", False
        else:
            syntax_ok, syntax_err = _test_upstream(text)
            if not syntax_ok:
                msg, ok = f"Не сохранено: awg-quick strip ругается — {syntax_err[:300]}", False
            else:
                ts = time.strftime("%Y%m%d-%H%M%S")
                backup_path = f"{AWG1_CONF}.bak.{ts}"
                try:
                    if os.path.exists(AWG1_CONF):
                        shutil.copy2(AWG1_CONF, backup_path)
                    _atomic_write(AWG1_CONF, text + "\n")
                    subprocess.run(["systemctl", "restart", UPSTREAM_SERVICE],
                                   check=True, timeout=30)
                    subprocess.run(["systemctl", "restart", RULES_SERVICE], timeout=30)
                    time.sleep(2)
                    if _wait_handshake(25):
                        msg, ok = "Конфиг сохранён, awg1 перезапущен, handshake есть.", True
                    else:
                        raise RuntimeError("handshake не появился за 25 сек")
                except Exception as e:
                    ok = False
                    if os.path.exists(backup_path):
                        try:
                            shutil.copy2(backup_path, AWG1_CONF)
                            os.chmod(AWG1_CONF, 0o600)
                            subprocess.run(["systemctl", "restart", UPSTREAM_SERVICE],
                                           timeout=30)
                            subprocess.run(["systemctl", "restart", RULES_SERVICE],
                                           timeout=30)
                            msg = f"Не сохранено ({e}) — конфиг откачен к бэкапу."
                        except Exception as e2:
                            msg = f"Ошибка ({e}); откат не удался: {e2}"
                    else:
                        msg = f"Ошибка при сохранении: {e}"

    try:
        with open(AWG1_CONF, encoding="utf-8") as f:
            current = f.read()
    except Exception as e:
        current = f"# не удалось прочитать {AWG1_CONF}: {e}"

    html = render_template_string(UPSTREAM_TEMPLATE, current=current, msg=msg, ok=ok, backup_path=backup_path, csrf=CSRF_TOKEN)
    return Response(html, mimetype="text/html")


# ================== REBOOT ==================
REBOOT_PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="5;url=/">
<title>AWG Router — Перезагрузка</title>
<style>
body{font-family:system-ui,sans-serif;max-width:640px;margin:4rem auto;padding:0 1rem;color:#222;text-align:center}
.box{background:#fef9c3;border:1px solid #fde047;padding:20px;border-radius:10px;color:#713f12;font-size:16px;line-height:1.5}
</style></head><body>
<h1>⟳ Raspberry Pi перезагружается…</h1>
<div class="box">Команда перезагрузки отправлена. VPN будет недоступен около 1–2 минут.<br>
Страница обновится автоматически.</div>
</body></html>"""

@app.post('/reboot')
def reboot():
    def _do_reboot():
        time.sleep(1.5)
        try:
            subprocess.call(["systemctl", "reboot", "--no-block"], timeout=10)
        except Exception:
            pass
    threading.Thread(target=_do_reboot, daemon=True).start()
    return Response(REBOOT_PAGE, mimetype="text/html")


class QuietHandler(WSGIRequestHandler):
    # Не светим версию Werkzeug/Python в заголовке Server
    def version_string(self):
        return "awg"

if __name__ == '__main__':
    ssl_ctx = None
    if TLS_CERT and TLS_KEY:
        ssl_ctx = (TLS_CERT, TLS_KEY)
        scheme = "https"
    else:
        scheme = "http"
        print("WARNING: TLS is not configured — serving plain HTTP", flush=True)
    print(f"Serving on {scheme}://{WEB_BIND}:{WEB_PORT} (auth user: {WEB_USER})", flush=True)
    app.run(host=WEB_BIND, port=WEB_PORT, threaded=True, debug=False, ssl_context=ssl_ctx,
            request_handler=QuietHandler)
