"""Tests for the GPS positioning trial: comparison maths, storage and API."""
import asyncio
import math
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import config, db, gps_trial, registry, routes
from server.auth import require_admin, require_viewer

LAT0, LON0 = -27.5, 153.0
LAT_M, LON_M = gps_trial.metres_per_degree(LAT0)


def at(e, n, alt=0.0):
    return (LAT0 + n / LAT_M, LON0 + e / LON_M, alt)


def test_metres_per_degree_matches_wgs84_at_site():
    # Reference: meridian/prime-vertical radii of curvature at 27.5 deg S.
    a, e2 = 6378137.0, 6.69437999014e-3
    s = math.sin(math.radians(LAT0))
    m = a * (1 - e2) / (1 - e2 * s * s) ** 1.5
    n = a / math.sqrt(1 - e2 * s * s)
    assert LAT_M == pytest.approx(math.radians(m), abs=1.0)
    assert LON_M == pytest.approx(math.radians(n * math.cos(math.radians(LAT0))), abs=1.0)


def test_shared_drift_cancels_and_error_is_reported():
    # Both nodes drift by metres together; b also reads 0.3 m too far east.
    drift = [3 * math.sin(t / 200) for t in range(2880)]
    means = {"a": {t: at(d, d) for t, d in enumerate(drift)},
             "b": {t: at(8.3 + d, d, 2.0) for t, d in enumerate(drift)}}
    measured = {("a", "b"): {"distance_m": math.hypot(8.0, 1.5), "height_m": 1.5}}
    pair, = gps_trial.compare_pairs(means, {}, measured, 0, 2880)
    assert [p["count"] for p in pair["periods"]] == [96, 8, 2]
    for p in pair["periods"]:
        assert p["worst_error_m"] == pytest.approx(0.3, abs=1e-3)
        assert p["median_height_error_m"] == pytest.approx(0.5, abs=1e-6)
        assert p["scatter_m"] == pytest.approx(0.0, abs=1e-3)
    assert len(pair["periods"][-1]["windows"]) == 2


def test_node_average_is_compared_with_its_stored_position():
    origin = {"lat": LAT0, "lon": LON0, "alt_m": 40.0}
    pos = {"a": {"pos_e": 5.0, "pos_n": -2.0, "pos_alt": 3.0, "pos_status": "surveyed"},
           "b": {"pos_e": 0.0, "pos_n": 0.0, "pos_alt": 0.0, "pos_status": "estimated"},
           "c": {"pos_e": 0.0, "pos_n": 0.0, "pos_alt": None, "pos_status": "estimated"}}
    # a reads 0.3 m east, 0.4 m south and 1 m high; its first day wanders 1 m
    # further east and its second 1 m back west.
    means = {"a": {t: at(5.3 + (1 if t < 1440 else -1), -2.4, 44.0) for t in range(2880)},
             "b": {}, "c": {0: at(0, 0)}, "new": {0: at(0, 0)}}
    a, = gps_trial.compare_nodes(means, pos, origin, 0, 2880)   # the rest can't be compared
    assert (a["node_id"], a["surveyed"], a["minutes"]) == ("a", True, 2880)
    assert a["difference"] == pytest.approx((0.3, -0.4, 1.0), abs=1e-3)
    assert a["gps"] == pytest.approx((5.3, -2.4, 4.0), abs=1e-3)
    assert a["horizontal_m"] == pytest.approx(0.5, abs=1e-3)
    day = a["periods"][-1]
    assert day["worst_error_m"] == pytest.approx(math.hypot(1.3, 0.4), abs=1e-3)
    assert day["median_height_error_m"] == pytest.approx(1.0, abs=1e-6)
    assert day["scatter_m"] == pytest.approx(1.0, abs=1e-3)
    assert gps_trial.compare_nodes(means, pos, None, 0, 2880) == []


def test_only_common_minutes_and_well_covered_windows_count():
    means = {"a": {t: at(0, 0) for t in range(60)},
             "b": {t: at(5, 0) for t in range(40)}}
    pair, = gps_trial.compare_pairs(means, {}, {}, 0, 60)
    assert pair["common_minutes"] == 40
    assert pair["periods"][0]["count"] == 1   # second half hour is only 1/3 covered
    assert pair["periods"][0]["median_error_m"] is None  # no reference
    assert pair["periods"][2]["count"] == 0


def test_reference_prefers_tape_and_ignores_estimated_positions():
    pos = {k: {"pos_e": e, "pos_n": 0.0, "pos_alt": 0.0, "pos_status": "surveyed"}
           for k, e in (("a", 0.0), ("b", 8.0))}
    assert gps_trial.reference_for_pair("a", "b", pos, {})["source"] == "surveyed"
    tape = {("a", "b"): {"distance_m": 5.0, "height_m": 3.0}}
    ref = gps_trial.reference_for_pair("a", "b", pos, tape)
    assert (ref["source"], ref["horizontal_m"]) == ("measured", pytest.approx(4.0))
    pos["b"]["pos_status"] = "estimated"
    assert gps_trial.reference_for_pair("a", "b", pos, {}) is None


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "t.db"))
    asyncio.run(db.init_db())
    app = FastAPI()
    app.include_router(routes.router, prefix="/api")
    app.dependency_overrides[require_viewer] = lambda: {}
    app.dependency_overrides[require_admin] = lambda: {}
    return TestClient(app)


def _gps(lat, lon, **kw):
    return {"available": True, "receiving": True, "latitude": lat, "longitude": lon,
            "altitudeM": 40.0, "satellites": 11, "hdop": 0.8, **kw}


def test_log_and_report_through_the_api(client):
    async def setup():
        for node in ("b", "a"):
            await registry.upsert_node(node, node, None, "manual")
        assert await db.insert_gps_fix("a", _gps(*at(0, 0)[:2]))
        assert await db.insert_gps_fix("b", _gps(*at(6, 0)[:2]))
        await asyncio.sleep(0.005)
        # Logged but unusable: old firmware (no hdop), too few satellites.
        assert await db.insert_gps_fix("a", _gps(0.0, 0.0, hdop=None))
        await asyncio.sleep(0.005)
        assert await db.insert_gps_fix("a", _gps(0.0, 0.0, satellites=5))
        # Not a fix at all.
        assert not await db.insert_gps_fix("a", _gps(None, None))
        assert not await db.insert_gps_fix("a", None)
    asyncio.run(setup())

    # Given b-to-a, so the height sign must flip for the stored a-to-b pair.
    url = "/api/analytics/gps-trial/distances"
    assert client.put(f"{url}/b/a", json={"distanceM": 5, "heightM": 3}).status_code == 204
    assert client.put(f"{url}/a/b", json={"distanceM": 1, "heightM": 3}).status_code == 422
    assert client.put(f"{url}/a/zz", json={"distanceM": 1}).status_code == 404

    now = int(time.time() * 1000)
    params = {"sinceMs": now - 600_000, "untilMs": now + 60_000}
    body = client.get("/api/analytics/gps-trial", params=params).json()
    a = body["nodes"][0]
    assert (a["fixes"], a["usedFixes"], a["lowPrecisionFixes"]) == (3, 1, 1)
    pair, = body["pairs"]
    assert pair["reference"] == {"horizontalM": 4.0, "heightM": -3.0, "source": "measured"}
    assert (body["hasOrigin"], body["positions"]) == (False, [])
    # At a minute boundary the two fixes may land in different minutes.
    if pair["commonMinutes"]:
        assert pair["gpsHorizontalM"] == pytest.approx(6.0, abs=0.01)

    assert client.delete(f"{url}/a/b").status_code == 204
    body = client.get("/api/analytics/gps-trial", params=params).json()
    assert body["pairs"][0]["reference"] is None

    async def place():
        await db.set_array_origin(lat=LAT0, lon=LON0, alt_m=30.0, set_from=None, set_at="")
        await db.upsert_node_position("b", pos_e=5.0, pos_n=0.0, pos_alt=10.0,
                                      pos_status="estimated", updated_at="")
    asyncio.run(place())
    b, = client.get("/api/analytics/gps-trial", params=params).json()["positions"]
    assert (b["nodeId"], b["surveyed"], b["minutes"]) == ("b", False, 1)
    assert b["difference"] == pytest.approx([1.0, 0.0, 0.0], abs=1e-6)


def test_prune_removes_only_old_fixes(client):
    async def run():
        await db.insert_gps_fix("a", _gps(*at(0, 0)[:2]))
        async with db.connect() as conn:
            await conn.execute("INSERT INTO gps_fixes (t_ms, node_id, lat, lon) VALUES (1, 'a', 0, 0)")
            await conn.commit()
        assert await db.prune_gps_fixes() == 1
        assert await db.prune_gps_fixes() == 0
    asyncio.run(run())
