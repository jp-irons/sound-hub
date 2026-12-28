"""GPS positioning trial — compares GPS-derived positions with the known ones.

Pure calculation, no I/O: routes.py feeds it per-minute averages from the
gps_fixes table (see db.gps_minute_means) and the known node geometry.

compare_pairs() is the real test. It works per *pair* of nodes, using only
minutes where both have fixes. Nodes this close together share most of the satellite and
atmospheric error, so differencing simultaneous fixes cancels it — and TDOA
only depends on relative positions anyway.

compare_nodes() sets each node's own average against its stored position. That
also picks up any error in the array origin, and whatever error the nodes share.
"""
import math
from itertools import combinations
from typing import Optional

# Averaging periods compared, in minutes.
WINDOW_MINUTES = (30, 360, 1440)

# A window only counts if the pair has common fixes for at least this share of
# it; otherwise a "24 h average" could really be a couple of hours.
MIN_COVERAGE = 0.75


def metres_per_degree(lat_deg: float) -> tuple[float, float]:
    """WGS84 metres per degree of (latitude, longitude) at lat_deg.

    Computed rather than reusing status_mapper's constants: its latitude
    figure is ~0.5% high at this site, which would show up as GPS error here.
    """
    p = math.radians(lat_deg)
    lat_m = 111132.92 - 559.82 * math.cos(2 * p) + 1.175 * math.cos(4 * p)
    lon_m = 111412.84 * math.cos(p) - 93.5 * math.cos(3 * p)
    return lat_m, lon_m


def reference_for_pair(a: str, b: str, positions: dict[str, dict],
                       measured: dict[tuple[str, str], dict]) -> Optional[dict]:
    """Known geometry of a pair: {"horizontal_m", "height_m", "source"} or None.

    height_m is b minus a. A taped antenna-to-antenna measurement wins over
    the hub's stored positions; those are used only when both are 'surveyed'
    (an 'estimated' one may itself have come from GPS).
    """
    m = measured.get((a, b))
    if m is not None:
        horizontal = math.sqrt(max(m["distance_m"] ** 2 - m["height_m"] ** 2, 0.0))
        return {"horizontal_m": horizontal, "height_m": m["height_m"], "source": "measured"}

    pa, pb = positions.get(a), positions.get(b)
    for p in (pa, pb):
        if (not p or p.get("pos_status") != "surveyed"
                or any(p.get(k) is None for k in ("pos_e", "pos_n", "pos_alt"))):
            return None
    return {
        "horizontal_m": math.hypot(pb["pos_e"] - pa["pos_e"], pb["pos_n"] - pa["pos_n"]),
        "height_m": pb["pos_alt"] - pa["pos_alt"],
        "source": "surveyed",
    }


def _median(values: list[float]) -> float:
    s = sorted(values)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2


def _window_stats(diffs: dict[int, tuple[float, float, float]], start_minute: int,
                  end_minute: int, length: int, ref: Optional[dict]) -> dict:
    """Stats for one averaging period. diffs: minute -> (dE, dN, dAlt), either
    between two nodes or between a node and its stored position."""
    buckets: dict[int, list[tuple[float, float, float]]] = {}
    for minute, d in diffs.items():
        buckets.setdefault((minute - start_minute) // length, []).append(d)

    windows = []
    for idx in sorted(buckets):
        rows = buckets[idx]
        w_start = start_minute + idx * length
        if w_start + length > end_minute or len(rows) < MIN_COVERAGE * length:
            continue
        n = len(rows)
        e, nn, alt = (sum(r[i] for r in rows) / n for i in range(3))
        windows.append({"start_ms": w_start * 60_000, "e": e, "n": nn,
                        "horizontal_m": math.hypot(e, nn), "height_m": alt})

    out = {
        "minutes": length, "count": len(windows),
        "median_error_m": None, "worst_error_m": None,
        "median_height_error_m": None, "worst_height_error_m": None,
        "scatter_m": None,
        "windows": [{k: w[k] for k in ("start_ms", "horizontal_m", "height_m")} for w in windows]
                   if length == max(WINDOW_MINUTES) else [],
    }
    if windows and ref is not None:
        errs = [abs(w["horizontal_m"] - ref["horizontal_m"]) for w in windows]
        h_errs = [abs(w["height_m"] - ref["height_m"]) for w in windows]
        out.update(median_error_m=_median(errs), worst_error_m=max(errs),
                   median_height_error_m=_median(h_errs), worst_height_error_m=max(h_errs))
    if len(windows) >= 2:
        # Largest shift of the horizontal offset from its own mean. Needs no
        # known distance, so it is available for every pair.
        me = sum(w["e"] for w in windows) / len(windows)
        mn = sum(w["n"] for w in windows) / len(windows)
        out["scatter_m"] = max(math.hypot(w["e"] - me, w["n"] - mn) for w in windows)
    return out


def compare_nodes(minute_means: dict[str, dict[int, tuple[float, float, float]]],
                  positions: dict[str, dict], origin: Optional[dict],
                  start_minute: int, end_minute: int) -> list[dict]:
    """Each node's average GPS position against its stored one.

    Differences are GPS minus stored, in metres. Nodes without a full stored
    position or any usable fix are left out, as is everything when there is no
    array origin to place the stored offsets on the earth.
    """
    if origin is None:
        return []
    lat_m, lon_m = metres_per_degree(origin["lat"])
    exact = {"horizontal_m": 0.0, "height_m": 0.0}
    results = []
    for node_id, minutes in sorted(minute_means.items()):
        pos = positions.get(node_id) or {}
        stored = tuple(pos.get(k) for k in ("pos_e", "pos_n", "pos_alt"))
        if not minutes or None in stored:
            continue
        diffs = {t: ((lon - origin["lon"]) * lon_m - stored[0],
                     (lat - origin["lat"]) * lat_m - stored[1],
                     alt - origin["alt_m"] - stored[2])
                 for t, (lat, lon, alt) in minutes.items()}
        diff = tuple(sum(d[i] for d in diffs.values()) / len(diffs) for i in range(3))
        results.append({
            "node_id": node_id, "surveyed": pos["pos_status"] == "surveyed",
            "minutes": len(diffs), "stored": stored,
            "gps": tuple(s + d for s, d in zip(stored, diff)),
            "difference": diff, "horizontal_m": math.hypot(diff[0], diff[1]),
            "periods": [_window_stats(diffs, start_minute, end_minute, length, exact)
                        for length in WINDOW_MINUTES],
        })
    return results


def compare_pairs(minute_means: dict[str, dict[int, tuple[float, float, float]]],
                  positions: dict[str, dict], measured: dict[tuple[str, str], dict],
                  start_minute: int, end_minute: int) -> list[dict]:
    """Compare every pair of nodes over [start_minute, end_minute).

    minute_means: node_id -> {epoch minute: (lat, lon, alt_m)}.
    Pairs with no minute in common are still listed, with common_minutes = 0,
    so a silent node is visible rather than missing.
    """
    results = []
    for a, b in combinations(sorted(minute_means), 2):
        ma, mb = minute_means[a], minute_means[b]
        common = sorted(ma.keys() & mb.keys())
        ref = reference_for_pair(a, b, positions, measured)
        diffs = {}
        if common:
            lat_m, lon_m = metres_per_degree(ma[common[0]][0])
            for t in common:
                (la, oa, ha), (lb, ob, hb) = ma[t], mb[t]
                diffs[t] = ((ob - oa) * lon_m, (lb - la) * lat_m, hb - ha)
        overall_h = overall_alt = None
        if diffs:
            e, n, alt = (sum(d[i] for d in diffs.values()) / len(diffs) for i in range(3))
            overall_h, overall_alt = math.hypot(e, n), alt
        results.append({
            "node_a": a, "node_b": b, "common_minutes": len(common),
            "reference": ref,
            "gps_horizontal_m": overall_h, "gps_height_m": overall_alt,
            "periods": [_window_stats(diffs, start_minute, end_minute, length, ref)
                        for length in WINDOW_MINUTES],
        })
    return results
