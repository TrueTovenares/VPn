"""История трафика пиров в SQLite и построение графиков.

Схема: таблица ``peers`` (один пир = одна строка) и ``peer_samples``
(много выборок на пира, внешний ключ + индекс по времени). Выборки хранятся
всё время; длинные периоды агрегируются в SQL по часам.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from typing import Any

from awgweb.core.config import get_config
from awgweb.core.logging import get_logger
from awgweb.services.util import human_bytes, ru_duration
from awgweb.services.wgconf import parse_peers

logger = get_logger("stats")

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

PERIODS: tuple[tuple[str, str, int | None], ...] = (
    ("1h", "1 час", 3600),
    ("6h", "6 часов", 6 * 3600),
    ("24h", "24 часа", 86400),
    ("7d", "7 дней", 7 * 86400),
    ("30d", "30 дней", 30 * 86400),
    ("all", "всё время", None),
)
PERIOD_KEYS = {period[0] for period in PERIODS}

_db_lock = threading.Lock()
_db_ready_for: str | None = None


def db_connect() -> sqlite3.Connection:
    """Соединение с базой статистики; при первом вызове создаёт схему."""
    global _db_ready_for
    cfg = get_config()
    os.makedirs(os.path.dirname(cfg.peer_db), mode=0o700, exist_ok=True)
    conn = sqlite3.connect(cfg.peer_db, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    with _db_lock:
        if _db_ready_for != cfg.peer_db:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(PEER_DB_SCHEMA)
            _db_ready_for = cfg.peer_db
    return conn


def reset_state() -> None:
    """Сбросить флаг инициализации схемы (для тестов)."""
    global _db_ready_for
    with _db_lock:
        _db_ready_for = None


def sample_history(stats: dict[str, dict[str, Any]]) -> None:
    """Записать текущие счётчики пиров в базу (не чаще ``history_step``)."""
    cfg = get_config()
    now = int(time.time())
    try:
        conn = db_connect()
    except sqlite3.Error as exc:
        logger.warning("cannot open peer DB: %s", exc)
        return
    try:
        with conn:
            for public_key, sample in stats.items():
                row = conn.execute(
                    "SELECT id FROM peers WHERE public_key=?", (public_key,)
                ).fetchone()
                if row:
                    peer_id = row["id"]
                else:
                    peer_id = conn.execute(
                        "INSERT INTO peers(public_key, first_seen) VALUES(?,?)",
                        (public_key, now),
                    ).lastrowid
                last = conn.execute(
                    "SELECT ts FROM peer_samples WHERE peer_id=? "
                    "ORDER BY ts DESC LIMIT 1",
                    (peer_id,),
                ).fetchone()
                if last and now - last["ts"] < cfg.history_step:
                    continue
                # При сбросе счётчиков (рестарт интерфейса) значение просто
                # уменьшится — при подсчёте разниц такие интервалы отбрасываются.
                conn.execute(
                    "INSERT OR IGNORE INTO peer_samples"
                    "(peer_id, ts, rx_bytes, tx_bytes) VALUES(?,?,?,?)",
                    (peer_id, now, int(sample["rx"]), int(sample["tx"])),
                )
                conn.execute(
                    "UPDATE peers SET last_seen=? WHERE id=?", (now, peer_id)
                )
    except sqlite3.Error as exc:
        logger.warning("cannot store peer samples: %s", exc)
    finally:
        conn.close()


def drop_history(public_key: str) -> None:
    """Удалить статистику пира (только при явном удалении пира)."""
    try:
        conn = db_connect()
    except sqlite3.Error as exc:
        logger.warning("cannot open peer DB: %s", exc)
        return
    try:
        with conn:
            conn.execute("DELETE FROM peers WHERE public_key=?", (public_key,))
    except sqlite3.Error as exc:
        logger.warning("cannot drop peer history: %s", exc)
    finally:
        conn.close()


def history_rates(
    samples: list[tuple[int, int, int]],
) -> list[tuple[int, float, float]]:
    """Пересчитать абсолютные счётчики выборок в скорости (байт/с)."""
    out: list[tuple[int, float, float]] = []
    for (t0, r0, x0), (t1, r1, x1) in zip(samples, samples[1:]):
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


def peer_totals(
    conn: sqlite3.Connection, peer_id: int, start: int
) -> dict[str, Any]:
    """Суммарные rx/tx пира за период с учётом границы окна."""
    row = conn.execute(
        _DELTA_CTE
        + """
        SELECT COALESCE(SUM(CASE WHEN rx_bytes >= prx THEN rx_bytes - prx ELSE 0 END), 0) AS rx,
               COALESCE(SUM(CASE WHEN tx_bytes >= ptx THEN tx_bytes - ptx ELSE 0 END), 0) AS tx,
               COUNT(*) AS n, MIN(ts) AS t0, MAX(ts) AS t1
          FROM s WHERE pts IS NOT NULL
    """,
        {"pid": peer_id, "start": start},
    ).fetchone()
    return dict(row)


def peer_raw_rates(
    conn: sqlite3.Connection, peer_id: int, start: int
) -> list[tuple[int, float, float]]:
    """Точки скорости из сырых выборок (короткие периоды)."""
    prev = conn.execute(
        "SELECT ts, rx_bytes, tx_bytes FROM peer_samples "
        "WHERE peer_id=? AND ts<=? ORDER BY ts DESC LIMIT 1",
        (peer_id, start),
    ).fetchone()
    rows = conn.execute(
        "SELECT ts, rx_bytes, tx_bytes FROM peer_samples "
        "WHERE peer_id=? AND ts>? ORDER BY ts",
        (peer_id, start),
    ).fetchall()
    samples = (
        ([tuple(prev)] if prev else [])
        + [(row["ts"], row["rx_bytes"], row["tx_bytes"]) for row in rows]
    )
    return history_rates(samples)


def peer_hourly_rates(
    conn: sqlite3.Connection, peer_id: int, start: int
) -> list[tuple[int, float, float]]:
    """Почасовые суммы из SQL (длинные периоды): средняя скорость за час."""
    rows = conn.execute(
        _DELTA_CTE
        + """
        SELECT (ts / 3600) * 3600 AS h,
               SUM(CASE WHEN rx_bytes >= prx THEN rx_bytes - prx ELSE 0 END) AS rx,
               SUM(CASE WHEN tx_bytes >= ptx THEN tx_bytes - ptx ELSE 0 END) AS tx,
               MAX(ts) - MIN(pts) AS secs
          FROM s WHERE pts IS NOT NULL GROUP BY h ORDER BY h
    """,
        {"pid": peer_id, "start": start},
    ).fetchall()
    out: list[tuple[int, float, float]] = []
    for row in rows:
        secs = row["secs"] or 0
        if secs > 0:
            out.append(
                (
                    row["h"] + 1800,
                    (row["rx"] or 0) / secs,
                    (row["tx"] or 0) / secs,
                )
            )
    return out


def period_rates(
    conn: sqlite3.Connection, peer_id: int, period: str
) -> list[tuple[int, float, float]]:
    """Точки скорости пира за выбранный период."""
    seconds = next(item[2] for item in PERIODS if item[0] == period)
    start = 0 if seconds is None else int(time.time()) - seconds
    if seconds is not None and seconds <= 86400:
        return peer_raw_rates(conn, peer_id, start)
    return peer_hourly_rates(conn, peer_id, start)


def bucket(
    points: list[tuple[int, float, float]], max_points: int = 120
) -> list[tuple[int, float, float]]:
    """Слить соседние точки, чтобы график оставался читаемым."""
    total = len(points)
    if total <= max_points:
        return points
    size = (total + max_points - 1) // max_points
    out: list[tuple[int, float, float]] = []
    for index in range(0, total, size):
        chunk = points[index : index + size]
        out.append(
            (
                chunk[-1][0],
                sum(point[1] for point in chunk) / len(chunk),
                sum(point[2] for point in chunk) / len(chunk),
            )
        )
    return out


def live_rate(
    conn: sqlite3.Connection,
    peer_id: int,
    sample: dict[str, Any] | None,
    now: float,
) -> tuple[float, float] | None:
    """Скорость «сейчас»: живой счётчик минус последняя выборка в базе."""
    if not sample:
        return None
    last = conn.execute(
        "SELECT ts, rx_bytes, tx_bytes FROM peer_samples "
        "WHERE peer_id=? ORDER BY ts DESC LIMIT 1",
        (peer_id,),
    ).fetchone()
    if not last:
        return None
    dt = now - last["ts"]
    if (
        dt <= 0
        or sample["rx"] < last["rx_bytes"]
        or sample["tx"] < last["tx_bytes"]
    ):
        return None
    return (
        (sample["rx"] - last["rx_bytes"]) / dt,
        (sample["tx"] - last["tx_bytes"]) / dt,
    )


def period_row(
    key: str, label: str, totals: dict[str, Any], active: bool
) -> dict[str, Any]:
    """Строка таблицы периодов для страницы пира."""
    if totals["n"] and totals["t1"] and totals["t1"] > totals["t0"]:
        return {
            "key": key,
            "label": label,
            "active": active,
            "rx": human_bytes(totals["rx"]),
            "tx": human_bytes(totals["tx"]),
            "span": ru_duration(totals["t1"] - totals["t0"]),
        }
    return {
        "key": key,
        "label": label,
        "active": active,
        "rx": "—",
        "tx": "—",
        "span": "нет данных",
    }


def traffic_series(period: str = "1h") -> dict[str, Any]:
    """Ряды суммарной скорости по всем пирам для графика на главной."""
    if period not in PERIOD_KEYS:
        period = "1h"
    seconds = next(item[2] for item in PERIODS if item[0] == period)
    now = int(time.time())
    start = 0 if seconds is None else now - seconds
    out: list[dict[str, Any]] = []
    try:
        conn = db_connect()
    except sqlite3.Error as exc:
        logger.warning("cannot open peer DB for traffic: %s", exc)
        conn = None
    if conn:
        try:
            for peer in parse_peers():
                public_key = peer.get("public_key") or ""
                row = conn.execute(
                    "SELECT id FROM peers WHERE public_key=?", (public_key,)
                ).fetchone()
                if not row:
                    continue
                peer_id = row["id"]
                if seconds is not None and seconds <= 86400:
                    points = peer_raw_rates(conn, peer_id, start)
                else:
                    points = peer_hourly_rates(conn, peer_id, start)
                points = bucket(points, 90)
                if not points:
                    continue
                out.append(
                    {
                        "name": peer.get("name") or public_key[:10],
                        "named": bool(peer.get("name")),
                        "pk": public_key,
                        "points": [
                            [
                                int(ts),
                                round(rx + tx, 1),
                                round(rx, 1),
                                round(tx, 1),
                            ]
                            for ts, rx, tx in points
                        ],
                    }
                )
        finally:
            conn.close()
    all_points = [point for peer in out for point in peer["points"]]
    return {
        "period": period,
        "from": min((point[0] for point in all_points), default=now),
        "to": max((point[0] for point in all_points), default=now),
        "max": max((point[1] for point in all_points), default=0),
        "peers": out,
    }


def history_graph(
    rates: list[tuple[int, float, float]], width: int = 800, height: int = 220
) -> dict[str, Any] | None:
    """SVG-график скорости с подписанными осями (скорость и время)."""
    if len(rates) < 2:
        return None
    maxv = max(max(point[1], point[2]) for point in rates)
    if maxv <= 0:
        return None
    left, right, top, bottom = 78, 12, 12, 28
    plot_w, plot_h = width - left - right, height - top - bottom
    t0, t1 = rates[0][0], rates[-1][0]
    span = max(1, t1 - t0)

    def to_x(ts: float) -> float:
        return left + plot_w * (ts - t0) / span

    def to_y(value: float) -> float:
        return top + plot_h - plot_h * (value / maxv)

    def polyline(index: int) -> str:
        return " ".join(
            f"{to_x(point[0]):.1f},{to_y(point[index]):.1f}" for point in rates
        )

    def area(index: int) -> str:
        points = " ".join(
            f"{to_x(point[0]):.1f},{to_y(point[index]):.1f}" for point in rates
        )
        return f"{left:.1f},{top + plot_h:.1f} {points} {left + plot_w:.1f},{top + plot_h:.1f}"

    yticks = [
        {"y": round(to_y(maxv * i / 4), 1), "label": human_bytes(maxv * i / 4) + "/с"}
        for i in range(5)
    ]
    fmt = (
        "%d.%m %H:%M"
        if span >= 86400
        else ("%H:%M" if span >= 3600 else "%H:%M:%S")
    )
    xticks = []
    for i in range(5):
        ts = t0 + span * i / 4
        xticks.append(
            {
                "x": round(to_x(ts), 1),
                "label": time.strftime(fmt, time.localtime(ts)),
                "anchor": "start" if i == 0 else ("end" if i == 4 else "middle"),
            }
        )
    return {
        "rx": polyline(1),
        "tx": polyline(2),
        "rx_area": area(1),
        "tx_area": area(2),
        "max": human_bytes(maxv) + "/с",
        "width": width,
        "height": height,
        "left": left,
        "right": width - right,
        "top": top,
        "bottom": top + plot_h,
        "yticks": yticks,
        "xticks": xticks,
        "from": time.strftime("%d.%m %H:%M", time.localtime(t0)),
        "to": time.strftime("%d.%m %H:%M", time.localtime(t1)),
    }
