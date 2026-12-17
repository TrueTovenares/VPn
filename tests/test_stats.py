"""Тесты SQLite-статистики и графиков."""

from __future__ import annotations

import time

from awgweb.services import stats


def test_schema_created(cfg) -> None:
    conn = stats.db_connect()
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    indexes = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        ).fetchall()
    }
    conn.close()
    assert {"peers", "peer_samples"} <= tables
    assert "peer_samples_peer_ts" in indexes


def test_totals_and_periods(cfg, peer_samples: int) -> None:
    now = int(time.time())
    conn = stats.db_connect()
    total = stats.peer_totals(conn, peer_samples, 0)
    hour = stats.peer_totals(conn, peer_samples, now - 3600)
    conn.close()
    assert total["rx"] == 8_999_000
    assert total["tx"] == 3_499_500
    assert hour["rx"] == 7_000_000
    assert hour["tx"] == 2_600_000


def test_history_rates_skips_resets() -> None:
    samples = [
        (0, 100, 100),
        (10, 300, 200),
        (20, 50, 400),  # сброс rx — интервал пропускается
        (30, 150, 600),
    ]
    rates = stats.history_rates(samples)
    assert rates == [(10, 20.0, 10.0), (30, 10.0, 20.0)]


def test_period_rates_and_bucket(cfg, peer_samples: int) -> None:
    conn = stats.db_connect()
    raw = stats.period_rates(conn, peer_samples, "6h")
    hourly = stats.period_rates(conn, peer_samples, "all")
    conn.close()
    assert raw
    assert hourly
    assert all(len(point) == 3 for point in raw)

    sparse = [(i, float(i), float(i) * 2) for i in range(10)]
    merged = stats.bucket(sparse, max_points=3)
    assert len(merged) == 3
    assert all(len(point) == 3 for point in merged)


def test_live_rate(cfg, peer_samples: int) -> None:
    conn = stats.db_connect()
    last = conn.execute(
        "SELECT ts FROM peer_samples ORDER BY ts DESC LIMIT 1"
    ).fetchone()
    live = stats.live_rate(
        conn,
        peer_samples,
        {"rx": 9_600_000, "tx": 3_800_000},
        last["ts"] + 100,
    )
    reset = stats.live_rate(
        conn,
        peer_samples,
        {"rx": 1, "tx": 1},
        last["ts"] + 100,
    )
    conn.close()
    assert live is not None
    assert round(live[0]) == 6000
    assert round(live[1]) == 3000
    assert reset is None


def test_sample_history_throttles(cfg, monkeypatch) -> None:
    times = iter([1_000_000, 1_000_010, 1_000_130])
    monkeypatch.setattr(stats.time, "time", lambda: next(times))
    stats.sample_history(
        {"PUB1": {"endpoint": "1.2.3.4:1", "handshake_ts": 0, "rx": 100, "tx": 50}}
    )
    stats.sample_history(
        {"PUB1": {"endpoint": "1.2.3.4:1", "handshake_ts": 0, "rx": 200, "tx": 80}}
    )
    stats.sample_history(
        {"PUB1": {"endpoint": "1.2.3.4:1", "handshake_ts": 0, "rx": 300, "tx": 90}}
    )
    conn = stats.db_connect()
    count = conn.execute("SELECT COUNT(*) FROM peer_samples").fetchone()[0]
    conn.close()
    assert count == 2


def test_drop_history_cascades(cfg, peer_samples: int) -> None:
    stats.drop_history("PUB1")
    conn = stats.db_connect()
    peers_count = conn.execute("SELECT COUNT(*) FROM peers").fetchone()[0]
    samples_count = conn.execute(
        "SELECT COUNT(*) FROM peer_samples"
    ).fetchone()[0]
    conn.close()
    assert peers_count == 0
    assert samples_count == 0


def test_traffic_series(cfg, peer_samples: int) -> None:
    data = stats.traffic_series("all")
    assert data["period"] == "all"
    assert data["peers"]
    peer = data["peers"][0]
    assert peer["name"] == "peer_abc"
    assert peer["named"] is True
    assert peer["points"]
    assert len(peer["points"][0]) == 4
    assert stats.traffic_series("bogus")["period"] == "1h"


def test_history_graph(cfg) -> None:
    rates = [(1_000_000, 10_000.0, 5_000.0), (1_003_600, 20_000.0, 8_000.0)]
    graph = stats.history_graph(rates)
    assert graph is not None
    assert graph["width"] == 800
    assert graph["rx"]
    assert len(graph["yticks"]) == 5
    assert len(graph["xticks"]) == 5
    assert stats.history_graph([(1, 0.0, 0.0), (2, 0.0, 0.0)]) is None
    assert stats.history_graph([(1, 1.0, 1.0)]) is None
