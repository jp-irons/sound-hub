"""Chirp mode: collect survey chirps from the audio the hub already receives.

While the mode is on, every clip that would go to BirdNET (node triggers and
sentinel pulls alike) is first checked for the survey chirp. A hit makes the
hub pull the same couple of seconds from every positioned node, straight away
because some nodes only keep about 40 s, and save when each heard it. The
operator then asks for a calculation (chirp_survey.py) and applies its results
node by node. While the mode is off, the only cost is one comparison per clip.
"""
import asyncio
import json
import logging
import os
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

from fastapi import HTTPException

from . import chirp_survey, db, registry

log = logging.getLogger("sound_hub.chirp_mode")

# Two sightings closer than this are one burst (the file repeats every 4 s at
# the fastest, and sound crosses the site in a fraction of a second).
SAME_BURST_US = 1_500_000
# Audio pulled either side of the burst: room for the travel time between nodes.
PULL_MARGIN_S = 0.35
# A node serves one pull at a time and answers 404 while busy with a sentinel
# pull, so keep asking, but not past what its buffer holds.
PULL_RETRY_S = 1.5
PULL_GIVE_UP_S = 35.0

Fetch = Callable[..., Awaitable[tuple[bytes, int, int, float | None]]]

_session_id: int | None = None
_loaded = False
_recent: deque[int] = deque(maxlen=20)       # start times of bursts already taken
_tasks: set[asyncio.Task] = set()


async def session_id() -> int | None:
    """The running session, or None while chirp mode is off."""
    global _session_id, _loaded
    if not _loaded:
        _session_id = await db.running_chirp_session()
        _loaded = True
    return _session_id


async def set_enabled(enabled: bool) -> None:
    """Turn the mode on or off. Turning on always begins a new set."""
    global _session_id
    if enabled == (await session_id() is not None):
        return
    _session_id = await db.end_chirp_sessions(start_new=enabled)
    log.info("chirp mode %s", f"on, session {_session_id}" if enabled else "off")


async def restart() -> None:
    """Begin a new set of chirps; the old one is kept."""
    global _session_id
    if await session_id() is None:
        raise HTTPException(status_code=409, detail="Chirp mode is off")
    _session_id = await db.end_chirp_sessions(start_new=True)


def pending() -> int:
    """Bursts recognised but still being pulled from the nodes."""
    return len(_tasks)


# ---------------------------------------------------------------------------
# Collecting
# ---------------------------------------------------------------------------

def _find(source: str | bytes) -> chirp_survey.Burst | None:
    return chirp_survey.find_burst(*chirp_survey.read_wav(source))


async def check_clip(node_id: str | None, path: str, t_start_us: int | None,
                     node_ids: Callable[[], Awaitable[list[str]]], fetch: Fetch,
                     save_dir: str) -> bool:
    """True if this clip holds the survey chirp, so BirdNET can skip it.

    Collecting it from the other nodes carries on in the background. Never
    raises: chirp mode must not cost the hub an ordinary detection.
    """
    if node_id is None or t_start_us is None:
        return False
    try:
        session = await session_id()
        if session is None:
            return False
        burst = await asyncio.to_thread(_find, path)
        if burst is None:
            return False
        start_us = t_start_us + round(burst.start_s * 1e6)
        if any(abs(start_us - t) < SAME_BURST_US for t in _recent):
            return True
        _recent.append(start_us)
        log.info("chirp heard by %s (%d of 5 sweeps, %.0f dB)",
                 node_id, burst.sweeps, burst.level_db)
        task = asyncio.create_task(
            _collect(session, start_us, await node_ids(), fetch, save_dir))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
        return True
    except Exception:
        log.exception("chirp check failed for %s", path)
        return False


async def _pull(node_id: str, start_us: int, end_us: int, fetch: Fetch):
    """The node's audio for the window, or None if it can't be had in time."""
    give_up = time.monotonic() + PULL_GIVE_UP_S
    while True:
        try:
            wav, actual_start_us, _, _ = await fetch(node_id, start_us, end_us, purpose="chirp")
            return wav, actual_start_us
        except HTTPException as exc:
            # 424: no address for the node, so asking again won't help.
            if exc.status_code == 424 or time.monotonic() + PULL_RETRY_S > give_up:
                log.warning("chirp pull %s gave up (%s): %s", node_id, exc.status_code, exc.detail)
                return None
        await asyncio.sleep(PULL_RETRY_S)


async def _listen(node_id: str, start_us: int, fetch: Fetch, save_dir: str) -> dict:
    """Pull one node's copy of the burst and time it."""
    margin = PULL_MARGIN_S * 1e6
    pulled = await _pull(node_id, round(start_us - margin),
                         round(start_us + chirp_survey.BURST_S * 1e6 + margin), fetch)
    raw = registry.get_live_status(node_id).get("raw_status") or {}
    out = {"node_id": node_id, "status": "no_audio",
           "buffer_mode": (raw.get("audio") or {}).get("bufferMode")}
    if pulled is None:
        return out
    wav, actual_start_us = pulled

    def work():
        # Kept in a subfolder, which the audio clean-up doesn't touch, so a
        # puzzling result can be looked into later.
        os.makedirs(save_dir, exist_ok=True)
        with open(os.path.join(save_dir, f"{start_us}_{node_id}_{actual_start_us}.wav"), "wb") as fh:
            fh.write(wav)
        return _find(wav)

    burst = await asyncio.to_thread(work)
    if burst is None or not burst.complete:
        return {**out, "status": "not_heard"}
    return {**out, "status": "heard", "level_db": burst.level_db, "spread_us": burst.spread_us,
            "t_us": actual_start_us + round(burst.start_s * 1e6)}


async def _collect(session: int, start_us: int, node_ids: list[str], fetch: Fetch,
                   save_dir: str) -> None:
    try:
        # A sentinel clip can end part-way through the burst: let it finish.
        ready_at = start_us / 1e6 + chirp_survey.BURST_S + PULL_MARGIN_S + 0.5
        await asyncio.sleep(min(max(ready_at - time.time(), 0), 5))
        rows = []
        for node_id, row in zip(node_ids, await asyncio.gather(
                *(_listen(n, start_us, fetch, os.path.join(save_dir, str(session)))
                  for n in node_ids), return_exceptions=True)):
            if isinstance(row, BaseException):
                log.error("chirp from %s failed", node_id, exc_info=row)
                row = {"node_id": node_id, "status": "no_audio"}
            rows.append(row)
        heard = {r["node_id"]: (r["t_us"], r["level_db"]) for r in rows if r["status"] == "heard"}
        if not heard:
            log.info("chirp at %d not confirmed by any node, dropped", start_us)
            return
        nearest, beside = chirp_survey.nearest_node(heard)
        await db.insert_chirp(session, heard[nearest][0], nearest, beside, rows)
        log.info("chirp saved: %s %s, heard by %d of %d nodes",
                 "beside" if beside else "nearest", nearest, len(heard), len(rows))
    except Exception:
        log.exception("collecting chirp at %d failed", start_us)


# ---------------------------------------------------------------------------
# Calculating and applying
# ---------------------------------------------------------------------------

def _is_sd(mode: str | None) -> bool:
    return (mode or "").upper() == "SD"


async def calculate(session: int, positions: dict[str, tuple[float, float, float]],
                    estimated: set[str], temperature_c: float | None) -> dict:
    """Solve a session from its ticked chirps and keep the result with it."""
    chirps = [c for c in await db.list_chirps(session) if c["included"]]
    modes = {(a["node_id"], _is_sd(a["buffer_mode"]))
             for c in chirps for a in c["arrivals"] if a["status"] == "heard"}
    # SD-card audio is labelled a few ms late. Harmless if all nodes share it.
    on_sd = {n for n, sd in modes if sd}
    mixed = bool(on_sd) and any(not sd for _, sd in modes)
    try:
        s = await asyncio.to_thread(
            chirp_survey.solve,
            [chirp_survey.Chirp(
                id=c["id"], nearest=c["nearest_node"], beside=bool(c["beside"]),
                arrivals={a["node_id"]: a["t_us"] for a in c["arrivals"]
                          if a["status"] == "heard"}) for c in chirps],
            positions, estimated,
            unknown_clocks=on_sd if mixed else set(), temperature_c=temperature_c,
        )
    except chirp_survey.NotEnoughData as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    result = {
        "calculated_at": datetime.now(timezone.utc).isoformat(),
        "chirp_ids": [c["id"] for c in chirps],
        "temperature_c": temperature_c,
        "nodes": [{
            "node_id": n, "old": positions[n], "new": s.positions[n],
            "moved_m": sum((a - b) ** 2 for a, b in zip(positions[n], s.positions[n])) ** 0.5,
            "likely_error_m": s.errors[n],
        } for n in sorted(s.positions)],
        "speed_of_sound": s.speed_of_sound,
        "misfit_m": s.misfit_m,
        "used": s.used, "left_out": s.left_out, "not_beside": s.not_beside,
        "ignored": [{"chirp_id": c, "node_id": n} for c, n in s.ignored],
        "distances": s.distances,
        "mixed_buffers": mixed,
    }
    await db.set_chirp_session_result(session, json.dumps(result))
    return result


async def result_of(session: int) -> tuple[dict | None, bool]:
    """(stored result, whether the ticked chirps have changed since)."""
    row = await db.get_chirp_session(session)
    if row is None:
        raise HTTPException(status_code=404, detail="Chirp set not found")
    if not row["result_json"]:
        return None, False
    result = json.loads(row["result_json"])
    now = [c["id"] for c in await db.list_chirps(session) if c["included"]]
    return result, sorted(now) != sorted(result["chirp_ids"])


async def apply(session: int, node_id: str) -> None:
    """Move one estimated node to its calculated position. It stays estimated."""
    result, stale = await result_of(session)
    if stale:
        raise HTTPException(status_code=409, detail="The chirps have changed. Calculate again first.")
    node = next((n for n in (result or {}).get("nodes", []) if n["node_id"] == node_id), None)
    if node is None:
        raise HTTPException(status_code=404, detail="No calculated position for this node")
    if not await db.move_node_for_chirps(
            node_id, tuple(node["old"]), tuple(node["new"]),
            {"session_id": session, "likely_error_m": node["likely_error_m"]}):
        raise HTTPException(
            status_code=409,
            detail="This node has been moved or marked surveyed since the calculation. "
                   "Nothing was changed.")
    log.info("chirp position applied to %s: %s -> %s", node_id, node["old"], node["new"])


async def undo(node_id: str) -> None:
    """Put a node back where it was before its chirp position was applied."""
    a = (await db.list_chirp_applied_positions()).get(node_id)
    if a is None:
        raise HTTPException(status_code=404, detail="No chirp position to undo for this node")
    if not await db.move_node_for_chirps(
            node_id, (a["pos_e"], a["pos_n"], a["pos_alt"]),
            (a["old_e"], a["old_n"], a["old_alt"]), None):
        raise HTTPException(
            status_code=409,
            detail="This node has been moved or marked surveyed since. Nothing was changed.")
