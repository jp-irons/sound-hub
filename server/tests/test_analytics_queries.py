"""The Analytics tab's queries must stay off full scans of the big tables.

Checked via the plans SQLite picks for the SQL actually run, plus the results.
"""
import asyncio
import sqlite3
import time

import pytest

from server import config, db


@pytest.fixture
def path(tmp_path, monkeypatch):
    p = str(tmp_path / "t.db")
    monkeypatch.setattr(config, "DB_PATH", p)
    asyncio.run(db.init_db())
    return p


def _plan_of(coro_fn, monkeypatch, path):
    """Run coro_fn and return (result, plans of every statement it executed)."""
    seen = []
    real = db.connect

    class Spy:
        def __init__(self): self.cm = real()
        async def __aenter__(self):
            conn = await self.cm.__aenter__()
            execute = conn.execute
            async def spy(sql, params=()):
                seen.append((sql, params))
                return await execute(sql, params)
            conn.execute = spy
            return conn
        async def __aexit__(self, *a): return await self.cm.__aexit__(*a)

    monkeypatch.setattr(db, "connect", Spy)
    result = asyncio.run(coro_fn())
    monkeypatch.setattr(db, "connect", real)
    with sqlite3.connect(path) as c:
        return result, " | ".join(
            r[3] for sql, params in seen
            for r in c.execute("EXPLAIN QUERY PLAN " + sql, params))


def test_push_event_queries_use_the_date_index(path, monkeypatch):
    with sqlite3.connect(path) as c:
        c.executemany(
            """INSERT INTO audio_events (node_id, triggered, received_at, bytes,
               analysis_status, detection_count, top_confidence) VALUES (?, ?, ?, 1, 'analyzed', ?, ?)""",
            [("a", 1, "2026-12-24T00:00:00", 1, 0.9),   # out of range
             ("a", 1, "2026-12-26T00:00:00", 1, 0.9), ("a", 0, "2026-12-26T00:00:01", 0, 0.2),
             ("b", 0, "2026-12-26T00:00:02", 0, 0.4)])
    since = "2026-12-25T14:00:00.000Z"
    rows, plan = _plan_of(lambda: db.audio_event_summary(from_ts=since), monkeypatch, path)
    assert "SEARCH audio_events USING COVERING INDEX idx_audio_events_received_at" in plan
    a, b = rows
    assert (a["node_id"], a["total_pushes"], a["triggered_pushes"], a["pushes_with_detections"]) == ("a", 2, 1, 1)
    assert a["avg_near_miss_confidence"] == pytest.approx(0.2)
    assert a["last_trigger_at"] == "2026-12-26T00:00:00"
    assert (b["node_id"], b["total_pushes"]) == ("b", 1)

    rows, plan = _plan_of(lambda: db.list_audio_events(from_ts=since), monkeypatch, path)
    assert "SEARCH audio_events USING INDEX idx_audio_events_received_at" in plan
    assert "TEMP B-TREE" not in plan
    assert [r["id"] for r in rows] == [4, 3, 2]


def test_trigger_queries(path, monkeypatch):
    now_us = int(time.time() * 1e6)
    old = now_us - 3600 * 10**6
    raw = [("a", old + i, 2.0 + i, 1.0, int(i == 0), "x") for i in range(3)]
    raw += [("a", old + 90 * 10**6, 10.0, 3.0, 0, "x"), ("b", old, 4.0, 2.0, 0, "x")]
    with sqlite3.connect(path) as c:
        c.executemany("""INSERT INTO trigger_events
            (node_id, t_us, energy_ratio, flux_ratio, fired, inserted_at) VALUES (?, ?, ?, ?, ?, ?)""", raw)
        expected = {r[0]: r[1:] for r in c.execute(
            """SELECT node_id, COUNT(*), SUM(fired), SUM(fired = 0), AVG(energy_ratio),
               AVG(flux_ratio), MAX(t_us) FROM trigger_events GROUP BY node_id""")}
    asyncio.run(db.rollup_trigger_events())
    rows, plan = _plan_of(db.trigger_event_summary, monkeypatch, path)
    assert "INDEX idx_trigger_event_rollups_bucket" in plan and "SCAN" not in plan
    assert {r["node_id"]: tuple(r[k] for k in (
        "total_rows", "fired_rows", "near_miss_rows", "avg_energy_ratio",
        "avg_flux_ratio", "last_t_us")) for r in rows} == {
            k: pytest.approx(v) for k, v in expected.items()}

    hist, plan = _plan_of(lambda: db.trigger_ratio_histogram(None, old - 1, now_us), monkeypatch, path)
    assert plan.count("COVERING INDEX idx_trigger_events_t_us_ratios") == 2
    assert hist["energy"] == [
        {"bucket": 2, "count": 1, "fired_count": 1}, {"bucket": 3, "count": 1, "fired_count": 0},
        {"bucket": 4, "count": 2, "fired_count": 0}, {"bucket": 10, "count": 1, "fired_count": 0}]


def test_startup_replaces_the_old_trigger_index_once(path):
    with sqlite3.connect(path) as c:
        c.execute("DROP INDEX idx_trigger_events_t_us_ratios")
        c.execute("CREATE INDEX idx_trigger_events_t_us ON trigger_events(t_us DESC, id DESC)")
    for _ in range(2):
        asyncio.run(db.init_db())
    with sqlite3.connect(path) as c:
        names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert "idx_trigger_events_t_us" not in names
    assert {"idx_trigger_events_t_us_ratios", "idx_audio_events_received_at"} <= names
