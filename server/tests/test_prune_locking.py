"""The trigger clean-up must not lock other writers out, and a failed save must
cost a sentinel node one window, not its whole queue."""
import asyncio
import sqlite3
import time
from collections import deque

import pytest

from server import config, db, routes, sentinel_poller


@pytest.fixture
def path(tmp_path, monkeypatch):
    p = str(tmp_path / "t.db")
    monkeypatch.setattr(config, "DB_PATH", p)
    asyncio.run(db.init_db())
    return p


def _fill(path, old, new):
    now = int(time.time() * 1e6)
    expired = now - (db.TRIGGER_EVENTS_RETENTION_HOURS + 1) * 3_600_000_000
    with sqlite3.connect(path) as c:
        c.executemany(
            """INSERT INTO trigger_events
               (node_id, t_us, energy_ratio, flux_ratio, fired, inserted_at)
               VALUES ('n', ?, 1, 1, 0, '')""",
            [(expired + i,) for i in range(old)] + [(now - i,) for i in range(new)])


@pytest.mark.parametrize("old", [0, 7, 10, 25])
def test_prune_deletes_exactly_the_expired_rows(path, monkeypatch, old):
    monkeypatch.setattr(db, "TRIGGER_EVENTS_PRUNE_BATCH", 10)
    monkeypatch.setattr(db, "TRIGGER_EVENTS_PRUNE_PAUSE_S", 0)
    _fill(path, old, 3)
    assert asyncio.run(db.prune_trigger_events()) == old
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT COUNT(*) FROM trigger_events").fetchone() == (3,)


def test_other_writers_get_in_between_batches(path, monkeypatch):
    monkeypatch.setattr(db, "TRIGGER_EVENTS_PRUNE_BATCH", 10)
    _fill(path, 50, 0)

    async def go():
        prune = asyncio.create_task(db.prune_trigger_events())
        saves = 0
        while not prune.done():
            await db.insert_audio_event(
                node_id="n", triggered=False, received_at="", bytes_=0,
                analysis_status="analyzed")
            saves += 1
            await asyncio.sleep(0.02)
        return saves

    # Five pauses; a single-transaction prune would leave room for one or two.
    assert asyncio.run(go()) >= 5


def test_failed_save_keeps_the_sentinel_queue(path, tmp_path, monkeypatch):
    seen = []

    async def fetch(node_id, start, end, *, purpose):
        return b"wav", start, end, None

    async def analyze(**kw):
        seen.append(kw["t_start_us"])
        if len(seen) == 1:
            raise sqlite3.OperationalError("database is locked")

    async def yes(node_id):
        return True

    monkeypatch.setattr(routes, "_AUDIO_DIR", str(tmp_path / "audio"))
    monkeypatch.setattr(routes, "_fetch_audio_direct", fetch)
    monkeypatch.setattr(routes, "_analyze_and_persist_detection", analyze)
    monkeypatch.setattr(sentinel_poller, "_still_sentinel", yes)
    monkeypatch.setitem(sentinel_poller._queues, "n", deque([(2, 3, 0.0), (3, 4, 0.0)]))
    asyncio.run(sentinel_poller._node_worker("n", 1, 2, 0.0))
    assert seen == [1, 2, 3]
