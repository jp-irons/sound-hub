"""Tests for the chirp survey: finding the chirp, the solver, and the whole
path from a pushed clip to an applied position, against simulated nodes."""
import asyncio
import io
import time

import numpy as np
import pytest
import soundfile as sf
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from server import birdnet_worker, chirp_mode, chirp_survey as cs, config, db, registry, routes
from server.auth import require_admin, require_node, require_viewer

FS = 48000
SPEED = 347.0
# Three deck nodes in a line seen from above, two in the forest below.
TRUE = {
    "deck-a": (0.0, 0.0, -1.588), "deck-b": (3.841, 0.0, 2.624), "deck-c": (5.862, 0.0, 0.203),
    "forest-a": (-2.0, 9.5, -8.0), "forest-b": (9.0, 8.5, -8.0),
}
ROUGH = {**TRUE, "forest-a": (-0.7, 10.6, -7.1), "forest-b": (10.2, 7.3, -8.9)}
FOREST = {"forest-a", "forest-b"}
BASE_US = 1_798_000_000_000_000


def burst_at(times_s, fs=FS, length_s=3.0, level=0.3, noise=0.003, seed=0):
    """Audio with a burst beginning at each time, to a fraction of a sample."""
    n = int(length_s * fs)
    spectrum = np.zeros(4 * n // 2 + 1, complex)
    freqs = np.fft.rfftfreq(4 * n, 1 / fs)
    sweep = np.fft.rfft(cs.sweep(fs), 4 * n)
    for t in times_s:
        for s in cs.SWEEP_STARTS_S:
            if -cs.SWEEP_S < t + s < length_s:
                # One clip-length of lead-in, so sweeps can start before it.
                spectrum += sweep * np.exp(-2j * np.pi * freqs * (t + s + length_s))
    audio = level * np.fft.irfft(spectrum)[n:2 * n]
    return np.clip(audio + np.random.default_rng(seed).normal(0, noise, n), -1, 1)


def wav(samples):
    buf = io.BytesIO()
    sf.write(buf, samples, FS, format="WAV", subtype="PCM_16")
    return buf.getvalue()


# --- finding the chirp ------------------------------------------------------

def test_arrival_is_timed_to_a_few_microseconds():
    b = cs.find_burst(burst_at([0.7123456]), FS)
    assert (b.sweeps, b.complete) == (5, True)
    assert b.start_s == pytest.approx(0.7123456, abs=5e-6)


def test_direct_sound_wins_over_a_louder_echo():
    x = burst_at([0.7], level=0.1) + burst_at([0.709], level=0.2, noise=0)
    assert cs.find_burst(x, FS).start_s == pytest.approx(0.7, abs=5e-5)


@pytest.mark.parametrize("start, sweeps", [(-0.5, 3), (2.0, 4)])
def test_burst_cut_off_by_the_clip_is_still_placed(start, sweeps):
    b = cs.find_burst(burst_at([start]), FS)
    assert b.sweeps == sweeps
    assert b.start_s == pytest.approx(start, abs=2e-5)


def test_other_sounds_are_not_chirps():
    rng = np.random.default_rng(1)
    t = np.arange(3 * FS) / FS
    noise = rng.normal(0, 0.1, len(t))
    whistle = 0.3 * np.sin(2 * np.pi * 3000 * t)
    # The right sweeps, evenly spaced: the rhythm is wrong.
    even = np.zeros(len(t))
    for k in range(9):
        i = int((0.1 + 0.3 * k) * FS)
        even[i:i + int(0.1 * FS)] += 0.3 * cs.sweep(FS)
    for x in (np.zeros(len(t)), noise, whistle + noise, even + 0.01 * noise):
        assert cs.find_burst(x, FS) is None


def test_beside_needs_a_clear_lead_in_loudness():
    assert cs.nearest_node({"a": (5, -10), "b": (9, -40)}) == ("a", True)
    assert cs.nearest_node({"a": (9, -30), "b": (5, -20)}) == ("b", False)


# --- solving ----------------------------------------------------------------

def spots(seed=0, per_node=3, loose=0):
    """[(where, loudspeaker spot)]: beside each node by eye, then in the open."""
    rng = np.random.default_rng(seed)
    out = []
    for k, p in TRUE.items():
        for _ in range(per_node):
            u = rng.normal(size=3) * (1, 1, 0.4)
            out.append((k, np.array(p) + u / np.linalg.norm(u) * rng.normal(0.3, 0.04)))
    for _ in range(loose):
        out.append((None, rng.uniform((1, 3, -7), (6, 7, -5))))
    return out


def travel_us(spot, node):
    return np.linalg.norm(np.array(TRUE[node]) - spot) / SPEED * 1e6


def survey(seed=0, **kw):
    rng = np.random.default_rng(100 + seed)
    return [cs.Chirp(i, k or min(TRUE, key=lambda n: travel_us(p, n)), k is not None,
                     {n: BASE_US + i * 10e6 + travel_us(p, n) + rng.normal(0, 40) for n in TRUE})
            for i, (k, p) in enumerate(spots(seed, **kw))]


def miss(solution, node):
    return np.linalg.norm(np.subtract(solution.positions[node], TRUE[node]))


def test_forest_nodes_are_located():
    s = cs.solve(survey(loose=2), ROUGH, FOREST)
    assert set(s.positions) == FOREST
    for n in FOREST:
        assert miss(s, n) < min(0.35, 2.5 * s.errors[n])
        assert s.errors[n] < 0.4
    assert s.speed_of_sound == pytest.approx(SPEED, abs=2)
    assert len(s.distances) == 3
    for d in s.distances:
        assert d["chirp_m"] == pytest.approx(d["surveyed_m"], abs=0.12)
    assert (s.left_out, s.ignored, s.not_beside) == ([], [], [])


def test_echo_and_misjudged_chirp_are_set_aside():
    chirps = survey(loose=2)
    chirps[4].arrivals["forest-b"] += 4000        # 1.4 m late
    chirps[-1].beside = True                      # really metres from anything
    chirps[0].arrivals = dict(list(chirps[0].arrivals.items())[:2])
    s = cs.solve(chirps, ROUGH, FOREST)
    assert (4, "forest-b") in s.ignored
    assert s.not_beside == [chirps[-1].id]
    assert s.left_out == [0]
    assert max(miss(s, n) for n in FOREST) < 0.35


def test_constant_delay_on_some_nodes_is_solved_for():
    chirps = survey()
    late = {"deck-a", "forest-a"}
    for c in chirps:
        for n in late:
            c.arrivals[n] += 5300
    s = cs.solve(chirps, ROUGH, FOREST, unknown_clocks=late, temperature_c=25)
    assert max(miss(s, n) for n in FOREST) < 0.35


@pytest.mark.parametrize("chirps, estimated, says", [
    ([], FOREST, "Only 0"),
    (survey(), set(), "No node"),
    (survey(), {*FOREST, "deck-a"}, "three surveyed"),
])
def test_says_what_is_missing(chirps, estimated, says):
    with pytest.raises(cs.NotEnoughData, match=says):
        cs.solve(chirps, ROUGH, estimated)


# --- the hub, end to end ----------------------------------------------------

class Nodes:
    """Stands in for the five nodes' audio-pull servers."""

    def __init__(self):
        self.bursts = []      # (epoch us, spot)
        self.busy = {}        # node -> 404s still to give
        self.dead = set()

    def play(self, spot):
        self.bursts.append((int(time.time() * 1e6) - 6_000_000 - 10_000_000 * len(self.bursts), spot))
        return self.bursts[-1][0]

    def audio(self, node, start_us, end_us):
        out = 0
        for t, spot in self.bursts:
            at = (t + travel_us(spot, node) - start_us) / 1e6
            if -2 < at < (end_us - start_us) / 1e6:
                gap = max(np.linalg.norm(np.array(TRUE[node]) - spot), 0.1)
                out = out + burst_at([at], length_s=(end_us - start_us) / 1e6,
                                     level=0.1 / gap, noise=0.001)
        return wav(out)

    async def fetch(self, node, start_us, end_us, *, purpose):
        if node in self.dead:
            raise HTTPException(424, "no address")
        if self.busy.get(node, 0) > 0:
            self.busy[node] -= 1
            raise HTTPException(404, "slot busy")
        return self.audio(node, start_us, end_us), start_us, end_us, None


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(routes, "_AUDIO_DIR", str(tmp_path / "audio"))
    monkeypatch.setattr(routes, "_CHIRP_AUDIO_DIR", str(tmp_path / "audio" / "chirps"))
    monkeypatch.setattr(chirp_mode, "_loaded", False)
    monkeypatch.setattr(chirp_mode, "PULL_RETRY_S", 0.01)
    chirp_mode._recent.clear()
    nodes = Nodes()
    nodes.birdnet = []
    monkeypatch.setattr(routes, "_fetch_audio_direct", nodes.fetch)
    monkeypatch.setattr(birdnet_worker, "ready", lambda: True)
    monkeypatch.setattr(birdnet_worker, "analyze_wav_full",
                        lambda path, use_geo: nodes.birdnet.append(path) or [])

    async def setup():
        await db.init_db()
        for n, (e, north, alt) in ROUGH.items():
            await registry.upsert_node(n, n, None, "manual")
            await registry.set_approval_status(n, db.APPROVED)
            await db.upsert_node_position(
                n, pos_e=e, pos_n=north, pos_alt=alt, updated_at="",
                pos_status="estimated" if n in FOREST else "surveyed")
    asyncio.run(setup())

    app = FastAPI()
    app.include_router(routes.router, prefix="/api")
    for dep in (require_viewer, require_admin, require_node):
        app.dependency_overrides[dep] = lambda: {}
    with TestClient(app) as client:
        nodes.client = client
        yield nodes


def push(hub, node, start_us, audio=None):
    """A node's own trigger: 1 s before the sound to 2 s after."""
    audio = audio or hub.audio(node, start_us, start_us + 3_000_000)
    r = hub.client.post("/api/audio/push", content=audio, params={
        "srcMac": "aa", "nodeId": node, "tStartUs": start_us, "tEndUs": start_us + 3_000_000})
    assert r.status_code == 200


def wait_for(check, seconds=20):
    end = time.time() + seconds
    while not check():
        assert time.time() < end, "timed out"
        time.sleep(0.02)


def state(hub, **params):
    r = hub.client.get("/api/chirp-survey", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_walk_round_calculate_apply_undo(hub):
    c = hub.client
    assert state(hub)["enabled"] is False
    assert c.post("/api/chirp-survey/mode", json={"enabled": True}).status_code == 204

    walk = spots(loose=1)
    hub.busy = {"deck-b": 2}
    for i, (where, spot) in enumerate(walk):
        t = hub.play(spot)
        # Two nodes report the same burst; it must be saved once.
        push(hub, where or "deck-c", t - 1_000_000)
        push(hub, "deck-a", t - 1_000_000)
        wait_for(lambda: len(state(hub)["chirps"]) == i + 1)
    wait_for(lambda: state(hub)["pending"] == 0)
    body = state(hub)
    assert len(body["chirps"]) == len(walk)
    assert hub.birdnet == []
    beside = [x["nearestNode"] for x in body["chirps"] if x["beside"]]
    assert sorted(beside) == sorted(w for w, _ in walk if w)
    assert all(a["status"] == "heard" for x in body["chirps"] for a in x["arrivals"])

    sid = body["sessionId"]
    url = f"/api/chirp-survey/sessions/{sid}"
    r = c.post(f"{url}/calculate", json={"temperatureC": 26})
    assert r.status_code == 204, r.text
    result = state(hub)["result"]
    assert {n["nodeId"] for n in result["nodes"]} == FOREST
    for n in result["nodes"]:
        assert np.linalg.norm(np.subtract(n["new"], TRUE[n["nodeId"]])) < 0.35
        assert n["old"] == list(ROUGH[n["nodeId"]])

    # Applying moves that node only, and leaves it estimated.
    assert c.post(f"{url}/apply/forest-a").status_code == 204
    pos = asyncio.run(db.list_node_positions())
    new = next(n["new"] for n in result["nodes"] if n["nodeId"] == "forest-a")
    assert [pos["forest-a"][k] for k in ("pos_e", "pos_n", "pos_alt")] == new
    assert pos["forest-a"]["pos_status"] == "estimated"
    assert pos["forest-b"]["pos_e"] == ROUGH["forest-b"][0]
    note = next(n for n in state(hub)["nodes"] if n["nodeId"] == "forest-a")["applied"]
    assert note["likelyErrorM"] > 0
    assert c.post(f"{url}/apply/forest-a").status_code == 409   # already moved
    assert c.post(f"{url}/apply/deck-a").status_code == 404     # surveyed

    assert c.post("/api/chirp-survey/undo/forest-a").status_code == 204
    pos = asyncio.run(db.list_node_positions())
    assert pos["forest-a"]["pos_e"] == ROUGH["forest-a"][0]
    assert c.post("/api/chirp-survey/undo/forest-a").status_code == 404

    # Unticking a chirp makes the result out of date, so it can't be applied.
    first = body["chirps"][0]["id"]
    assert c.put(f"/api/chirp-survey/chirps/{first}", json={"included": False}).status_code == 204
    assert state(hub)["resultStale"] is True
    assert c.post(f"{url}/apply/forest-b").status_code == 409

    # Marked surveyed since: never moved.
    c.put(f"/api/chirp-survey/chirps/{first}", json={"included": True})
    e, n, alt = ROUGH["forest-b"]
    asyncio.run(db.upsert_node_position("forest-b", pos_e=e, pos_n=n, pos_alt=alt,
                                        pos_status="surveyed", updated_at=""))
    assert c.post(f"{url}/apply/forest-b").status_code == 409


def test_sets_restart_and_survive_a_hub_restart(hub):
    c = hub.client
    assert c.post("/api/chirp-survey/restart").status_code == 409
    c.post("/api/chirp-survey/mode", json={"enabled": True})
    first = state(hub)["sessionId"]
    t = hub.play(spots()[0][1])
    hub.dead = {"forest-b"}
    push(hub, "deck-a", t - 1_000_000)
    wait_for(lambda: state(hub)["chirps"])
    status = {a["nodeId"]: a["status"] for a in state(hub)["chirps"][0]["arrivals"]}
    assert status == {**dict.fromkeys(TRUE, "heard"), "forest-b": "no_audio"}
    r = c.post(f"/api/chirp-survey/sessions/{first}/calculate", json={})
    assert (r.status_code, "Only 1 chirp" in r.json()["detail"]) == (422, True)

    c.post("/api/chirp-survey/restart")
    now = state(hub)
    assert (now["sessionId"], now["chirps"]) == (first + 1, [])
    assert len(state(hub, sessionId=first)["chirps"]) == 1

    chirp_mode._loaded = False      # what a new process starts with
    assert state(hub)["sessionId"] == first + 1
    c.post("/api/chirp-survey/mode", json={"enabled": False})
    assert state(hub)["enabled"] is False


def test_ordinary_clips_still_reach_birdnet(hub):
    quiet = wav(np.random.default_rng(0).normal(0, 0.01, 3 * FS))
    chirp = wav(burst_at([1.0]))
    push(hub, "deck-a", BASE_US, chirp)             # mode off: not looked for
    wait_for(lambda: len(hub.birdnet) == 1)
    hub.client.post("/api/chirp-survey/mode", json={"enabled": True})
    push(hub, "deck-a", BASE_US + 10_000_000, quiet)
    push(hub, "deck-a", BASE_US + 20_000_000, b"not a wav file")
    wait_for(lambda: len(hub.birdnet) == 3)
    assert state(hub)["chirps"] == []
