"""Chirp survey maths: find the test chirp in a clip, and locate nodes from it.

Pure calculation, no I/O (chirp_mode.py does the pulling and saving).

The operator walks round with a speaker playing a burst of five identical
sweeps, unevenly spaced so that nothing else on the site matches the rhythm.
Every node timestamps its audio against GPS, so each burst gives one arrival
time per node. Neither the spot nor the moment of any burst is known; with
enough bursts, all of those are solved for together with the node positions.
"""
import io
import math
from dataclasses import dataclass, field
from functools import lru_cache

import numpy as np
import soundfile as sf
from scipy.ndimage import maximum_filter1d
from scipy.optimize import least_squares
from scipy.signal import butter, fftconvolve, hilbert, sosfiltfilt

# ---------------------------------------------------------------------------
# The burst. Must match the WAV file played by the speaker.
# ---------------------------------------------------------------------------
SWEEP_S = 0.1
SWEEP_LOW_HZ, SWEEP_HIGH_HZ = 1500.0, 8000.0
SWEEP_EDGE = 0.15                                # raised-cosine share at each end
SWEEP_STARTS_S = (0.0, 0.25, 0.54, 0.88, 1.29)   # gaps 250, 290, 340, 410 ms
BURST_S = SWEEP_STARTS_S[-1] + SWEEP_S

# Similarity (0..1) of a stretch of audio to the sweep, whatever its loudness.
# Noise scores about 0.03 and a steady whistle about 0.2.
MIN_SIMILARITY = 0.25
# Sweeps that must fit the rhythm: enough to look closer (the clip may have
# cut the burst short), and enough to accept as a measurement.
MIN_SWEEPS_PARTIAL = 3
MIN_SWEEPS_FULL = 4

# How far ahead of the strongest copy to look for the direct sound: in the
# forest an echo can be louder than the sound that came straight.
_LOOK_BACK_S = 0.04
_LOOK_AHEAD_S = 0.004

# A burst this much louder at one node than at any other was made beside it.
# 30 cm against 3 m is 20 dB; 3 m against 10 m is 10 dB.
BESIDE_MIN_DB = 14.0


@dataclass
class Burst:
    """A burst found in one clip. start_s is when its first sweep began."""
    start_s: float
    sweeps: int
    level_db: float   # relative to full scale
    spread_us: float  # disagreement between the sweeps

    @property
    def complete(self) -> bool:
        return self.sweeps >= MIN_SWEEPS_FULL


@lru_cache(maxsize=4)
def sweep(fs: int) -> np.ndarray:
    t = np.arange(int(SWEEP_S * fs)) / fs
    rate = (SWEEP_HIGH_HZ - SWEEP_LOW_HZ) / (2 * SWEEP_S)
    out = np.sin(2 * np.pi * (SWEEP_LOW_HZ * t + rate * t * t))
    n = int(SWEEP_EDGE * len(t))
    ramp = 0.5 - 0.5 * np.cos(np.pi * np.arange(n) / n)
    out[:n] *= ramp
    out[-n:] *= ramp[::-1]
    return out


def read_wav(source: str | bytes) -> tuple[np.ndarray, int]:
    samples, fs = sf.read(io.BytesIO(source) if isinstance(source, bytes) else source,
                          dtype="float64", always_2d=True)
    return samples[:, 0], fs


def find_burst(samples: np.ndarray, fs: int) -> Burst | None:
    """The best match for the burst in a clip, or None.

    start_s may be negative when the clip begins part-way through the burst.
    """
    template = sweep(fs)
    n = len(template)
    if len(samples) < 2 * n or fs < 2.2 * SWEEP_HIGH_HZ:
        return None

    band = butter(2, [0.8 * SWEEP_LOW_HZ, 1.05 * SWEEP_HIGH_HZ], "band", fs=fs, output="sos")
    x = np.concatenate([sosfiltfilt(band, samples), np.zeros(n)])
    # Complex template, so this is an envelope that never looks outside the
    # stretch it is compared with (loud neighbours would swamp quiet audio).
    envelope = np.abs(fftconvolve(x, np.conj(hilbert(template))[::-1])[n - 1:len(x)])
    energy = fftconvolve(x * x, np.ones(n))[n - 1:len(x)]
    norm = float(np.sum(template ** 2))
    similarity = envelope / np.sqrt(norm * np.maximum(energy, 1e-9))

    # Slide the rhythm along the clip, allowing each sweep +-1.5 ms.
    offsets = [int(round(s * fs)) for s in SWEEP_STARTS_S]
    pad = offsets[-1]
    near = np.pad(maximum_filter1d(similarity, int(0.003 * fs)), pad)
    starts = np.arange(0, len(similarity) + pad, max(1, fs // 2000))
    scores = np.stack([np.where((s := near[starts + o]) >= MIN_SIMILARITY, s, 0.0)
                       for o in offsets])
    counts = (scores > 0).sum(axis=0)
    best = int(np.argmax(counts + scores.sum(axis=0) / 10))
    if counts[best] < MIN_SWEEPS_PARTIAL:
        return None

    coarse = int(starts[best]) - pad
    noise = float(np.median(envelope))
    times, levels = [], []
    for k, offset in enumerate(offsets):
        if scores[k, best] == 0:
            continue
        lo = max(coarse + offset - int(_LOOK_BACK_S * fs), 1)
        hi = min(coarse + offset + int(_LOOK_AHEAD_S * fs), len(envelope) - 1)
        seg = envelope[lo - 1:hi + 1]
        peak = float(seg.max())
        mid = seg[1:-1]
        candidates = np.flatnonzero(
            (mid > seg[:-2]) & (mid >= seg[2:]) & (mid > max(0.35 * peak, 6 * noise)))
        if not len(candidates):
            continue
        i = lo + int(candidates[0])
        a, b, c = envelope[i - 1:i + 2]
        times.append((i + 0.5 * (a - c) / (a - 2 * b + c)) / fs - SWEEP_STARTS_S[k])
        levels.append(b / norm)
    if len(times) < MIN_SWEEPS_PARTIAL:
        return None
    start = float(np.median(times))
    return Burst(
        start_s=start, sweeps=len(times),
        level_db=20 * math.log10(float(np.median(levels))),
        spread_us=float(np.median(np.abs(np.array(times) - start))) * 1e6,
    )


def nearest_node(arrivals: dict[str, tuple[float, float]]) -> tuple[str, bool]:
    """(node the burst reached first, whether it was made beside that node).

    arrivals: node_id -> (time in us, level in dB).
    """
    first = min(arrivals, key=lambda k: arrivals[k][0])
    others = [level for k, (_, level) in arrivals.items() if k != first]
    return first, not others or arrivals[first][1] - max(others) >= BESIDE_MIN_DB


# ---------------------------------------------------------------------------
# Solver
# ---------------------------------------------------------------------------
# What is believed before looking at the arrivals, as one standard deviation.
BESIDE_M, BESIDE_SIGMA_M = 0.30, 0.05   # chirper held about 30 cm away, by eye
NOT_BESIDE_SIGMA_M = 20.0
NODE_SIGMA_M = 5.0                      # hand-placed positions
WIND_SIGMA = 0.5                        # m/s, under the canopy
CLOCK_SIGMA_M = 0.025                   # ~70 us between nodes, as a distance
# SD-card buffering labels audio several ms late, by an amount never measured.
CLOCK_SIGMA_UNKNOWN_M = 3.0
SPEED_DEFAULT, SPEED_DEFAULT_SIGMA = 346.0, 4.0
SPEED_FROM_TEMP_SIGMA = 1.5
# Trust in one arrival: path, wind gusts and timing together.
ARRIVAL_SIGMA_M = 0.025

MIN_ARRIVALS = 4        # fewer and a burst says nothing about the nodes
MIN_CHIRPS = 5
OUTLIER_M = 0.15        # an echo mistaken for the direct sound is later than this
STARTS = 8              # attempts from different first guesses
_REF = SPEED_DEFAULT    # turns times into metres; not an estimate


class NotEnoughData(ValueError):
    """The survey can't be solved yet; the message says what is missing."""


@dataclass
class Chirp:
    id: int
    nearest: str
    beside: bool
    arrivals: dict[str, float]   # node_id -> time in us


@dataclass
class Solution:
    positions: dict[str, tuple[float, float, float]]
    errors: dict[str, float]            # node_id -> likely 3D error, m
    speed_of_sound: float
    misfit_m: float                     # typical arrival disagreement
    used: list[int]
    left_out: list[int]                 # chirps with too few usable arrivals
    ignored: list[tuple[int, str]]      # single arrivals that didn't fit
    not_beside: list[int]               # looked beside a node but weren't
    distances: list[dict] = field(default_factory=list)


class _Problem:
    """Unknowns, all in metres or m/s: free node positions, speed of sound,
    wind (E, N), a clock offset per node, then each burst's spot and moment."""

    def __init__(self, chirps, beside, mask, positions, free, unknown_clocks, speed, speed_sigma):
        self.ids = list(positions)
        self.base = np.array([positions[k] for k in self.ids], float)
        self.free = [i for i, k in enumerate(self.ids) if k in free]
        self.n, self.f, self.m = len(self.ids), len(self.free), len(chirps)
        self.near = np.array([self.ids.index(c.nearest) for c in chirps])
        self.beside = beside
        self.speed, self.speed_sigma = speed, speed_sigma
        self.clock_sigma = np.array([CLOCK_SIGMA_UNKNOWN_M if k in unknown_clocks
                                     else CLOCK_SIGMA_M for k in self.ids])
        times = np.full((self.m, self.n), np.nan)
        for i, c in enumerate(chirps):
            origin = min(c.arrivals.values())
            for k, t in c.arrivals.items():
                if k in self.ids:
                    times[i, self.ids.index(k)] = (t - origin) * 1e-6 * _REF
        self.set_mask(mask & ~np.isnan(times))
        self.times = np.nan_to_num(times)
        self.i_clock = 3 * self.f + 3
        self.i_spot = self.i_clock + self.n
        self.i_time = self.i_spot + 3 * self.m
        self.size = self.i_time + self.m

    def set_mask(self, mask):
        self.mask = mask
        self.rows, self.cols = np.nonzero(mask)

    def unpack(self, x):
        nodes = self.base.copy()
        nodes[self.free] = x[:3 * self.f].reshape(-1, 3)
        return (nodes, x[3 * self.f], x[3 * self.f + 1:self.i_clock],
                x[self.i_clock:self.i_spot], x[self.i_spot:self.i_time].reshape(-1, 3),
                x[self.i_time:])

    @staticmethod
    def travel(nodes, spots, speed, wind):
        """Travel (as metres at _REF) between broadcastable node and spot arrays."""
        delta = nodes - spots
        dist = np.sqrt((delta ** 2).sum(-1) + 1e-12)
        return delta, dist, _REF * (dist / speed - delta[..., :2] @ wind / speed ** 2)

    def misfit(self, x):
        """Measured minus modelled arrival, metres, for every chirp and node."""
        nodes, speed, wind, clock, spots, moment = self.unpack(x)
        travel = self.travel(nodes[None], spots[:, None], speed, wind)[2]
        return self.times - (moment[:, None] + travel + clock)

    def residuals(self, x):
        nodes, speed, wind, clock, spots, _ = self.unpack(x)
        gap = np.linalg.norm(spots - nodes[self.near], axis=1)
        return np.concatenate([
            self.misfit(x)[self.mask] / ARRIVAL_SIGMA_M,
            (gap - BESIDE_M) / self.gap_sigma(),
            (nodes - self.base)[self.free].ravel() / NODE_SIGMA_M,
            [(speed - self.speed) / self.speed_sigma],
            wind / WIND_SIGMA,
            clock / self.clock_sigma,
        ])

    def gap_sigma(self):
        return np.where(self.beside, BESIDE_SIGMA_M, NOT_BESIDE_SIGMA_M)

    def jacobian(self, x):
        nodes, speed, wind, _, spots, _ = self.unpack(x)
        delta, dist, _ = self.travel(nodes[None], spots[:, None], speed, wind)
        grad = _REF * (delta / dist[..., None] / speed)          # d travel / d node
        grad[..., :2] -= _REF * wind / speed ** 2
        d_speed = _REF * (-dist / speed ** 2 + 2 * (delta[..., :2] @ wind) / speed ** 3)
        d_wind = -_REF * delta[..., :2] / speed ** 2

        r, c = self.rows, self.cols
        k = len(r)
        jac = np.zeros((k + self.m + 3 * self.f + 3 + self.n, self.size))
        row = np.arange(k)
        slot = np.full(self.n, -1)
        slot[self.free] = np.arange(self.f)
        moves = slot[c] >= 0
        for a in range(3):
            jac[row[moves], 3 * slot[c[moves]] + a] = -grad[r[moves], c[moves], a]
            jac[row, self.i_spot + 3 * r + a] = grad[r, c, a]
        jac[row, 3 * self.f] = -d_speed[r, c]
        jac[row, 3 * self.f + 1] = -d_wind[r, c, 0]
        jac[row, 3 * self.f + 2] = -d_wind[r, c, 1]
        jac[row, self.i_clock + c] = -1
        jac[row, self.i_time + r] = -1
        jac[:k] /= ARRIVAL_SIGMA_M

        gap = spots - nodes[self.near]
        unit = gap / np.sqrt((gap ** 2).sum(1) + 1e-12)[:, None] / self.gap_sigma()[:, None]
        for i in range(self.m):
            jac[k + i, self.i_spot + 3 * i:self.i_spot + 3 * i + 3] = unit[i]
            s = slot[self.near[i]]
            if s >= 0:
                jac[k + i, 3 * s:3 * s + 3] = -unit[i]
        k += self.m
        jac[np.arange(k, k + 3 * self.f), np.arange(3 * self.f)] = 1 / NODE_SIGMA_M
        k += 3 * self.f
        jac[k, 3 * self.f] = 1 / self.speed_sigma
        jac[k + 1, 3 * self.f + 1] = jac[k + 2, 3 * self.f + 2] = 1 / WIND_SIGMA
        k += 3
        jac[np.arange(k, k + self.n), self.i_clock + np.arange(self.n)] = 1 / self.clock_sigma
        return jac

    def first_guess(self, rng, jitter):
        """Nodes near where they were put; each burst at the best of many random spots."""
        nodes = self.base.copy()
        nodes[self.free] += rng.normal(0, jitter, (self.f, 3))
        x = np.zeros(self.size)
        x[:3 * self.f] = nodes[self.free].ravel()
        x[3 * self.f] = self.speed
        for i in range(self.m):
            if self.beside[i]:
                step = rng.normal(size=(40, 3))
                step *= BESIDE_M / np.linalg.norm(step, axis=1)[:, None]
            else:
                step = rng.normal(size=(600, 3)) * rng.uniform(1, 12, (600, 1))
            spots = nodes[self.near[i]] + step
            heard = self.mask[i]
            travel = self.travel(nodes[heard][None], spots[:, None], self.speed, np.zeros(2))[2]
            moment = self.times[i, heard] - travel
            pick = int(np.argmin(moment.std(axis=1)))
            x[self.i_spot + 3 * i:self.i_spot + 3 * i + 3] = spots[pick]
            x[self.i_time + i] = moment[pick].mean()
        return x

    def fit(self, x0):
        return least_squares(self.residuals, x0, jac=self.jacobian, x_scale="jac",
                             loss="soft_l1", f_scale=2.0, max_nfev=200)

    def best_fit(self, rng):
        fits = [self.fit(self.first_guess(rng, 0.0 if s == 0 else 1.5)) for s in range(STARTS)]
        return min(fits, key=lambda q: q.cost)

    def covariance(self, x):
        """Covariance of the unknowns, widened if the data fit worse than expected."""
        jac, res = self.jacobian(x), self.residuals(x)
        dof = max(len(res) - self.size, 1)
        return np.linalg.pinv(jac.T @ jac) * max(1.0, float(res @ res) / dof)


def _solve(chirps, positions, free, unknown_clocks, speed, speed_sigma):
    beside = np.array([c.beside for c in chirps])
    problem = _Problem(chirps, beside, np.ones((len(chirps), len(positions)), bool),
                       positions, free, unknown_clocks, speed, speed_sigma)
    rng = np.random.default_rng(0)   # same chirps, same answer
    q = problem.best_fit(rng)

    # Drop what clearly doesn't belong, then settle on what is left.
    nodes, *_, spots, _ = problem.unpack(q.x)
    gap = np.linalg.norm(spots - nodes[problem.near], axis=1)
    not_beside = beside & (np.abs(gap - BESIDE_M) > 4 * BESIDE_SIGMA_M)
    bad = problem.mask & (np.abs(problem.misfit(q.x)) > OUTLIER_M)
    if bad.any() or not_beside.any():
        problem.beside = beside & ~not_beside
        problem.set_mask(problem.mask & ~bad)
        again = problem.fit(q.x)
        fresh = problem.best_fit(rng)
        q = min(again, fresh, key=lambda r: r.cost)
    return problem, q.x, bad, not_beside


def solve(chirps: list[Chirp], positions: dict[str, tuple[float, float, float]],
          estimated: set[str], *, unknown_clocks: set[str] = frozenset(),
          temperature_c: float | None = None) -> Solution:
    """Locate the estimated nodes. The others are taken as exactly right.

    positions: every node's current position. The rough ones also say which
    side to look on, since nodes in a line can't tell left from right.
    unknown_clocks: nodes whose audio carries an unmeasured constant delay.
    """
    if not estimated:
        raise NotEnoughData("No node is marked estimated, so there is nothing to locate.")
    if len(positions) - len(estimated) < 3:
        raise NotEnoughData("At least three surveyed nodes are needed as fixed references.")
    kept = [c for c in chirps if c.nearest in positions
            and sum(k in positions for k in c.arrivals) >= MIN_ARRIVALS]
    left_out = [c.id for c in chirps if c not in kept]
    if len(kept) < MIN_CHIRPS:
        raise NotEnoughData(
            f"Only {len(kept)} chirp(s) were heard by at least {MIN_ARRIVALS} nodes. "
            f"At least {MIN_CHIRPS} are needed, and three beside each node is best.")
    unheard = [k for k in sorted(estimated) if not any(k in c.arrivals for c in kept)]
    if unheard:
        raise NotEnoughData(f"No usable chirp was heard by {', '.join(unheard)}.")

    if temperature_c is None:
        speed, speed_sigma = SPEED_DEFAULT, SPEED_DEFAULT_SIGMA
    else:
        # Dry-air figure plus a typical humidity correction for this climate.
        speed, speed_sigma = 331.3 + 0.606 * temperature_c + 1.0, SPEED_FROM_TEMP_SIGMA

    args = (unknown_clocks, speed, speed_sigma)
    problem, x, bad, not_beside = _solve(kept, positions, estimated, *args)
    cov = problem.covariance(x)
    nodes = problem.unpack(x)[0]
    found, errors = {}, {}
    for s, i in enumerate(problem.free):
        found[problem.ids[i]] = tuple(float(v) for v in nodes[i])
        errors[problem.ids[i]] = float(math.sqrt(np.trace(cov[3 * s:3 * s + 3, 3 * s:3 * s + 3])))
    misfit = problem.misfit(x)[problem.mask]
    return Solution(
        positions=found, errors=errors,
        speed_of_sound=float(x[3 * problem.f]),
        misfit_m=float(np.sqrt(np.mean(misfit ** 2))),
        used=[c.id for c in kept], left_out=left_out,
        ignored=[(kept[r].id, problem.ids[c]) for r, c in zip(*np.nonzero(bad))],
        not_beside=[c.id for c, flag in zip(kept, not_beside) if flag],
        distances=_check_known_distances(kept, positions, estimated, args),
    )


def _check_known_distances(chirps, positions, estimated, args) -> list[dict]:
    """Distances between surveyed nodes as the chirps alone would have them.

    Solves again with every node free. Where the whole group sits is then
    arbitrary, but the distances within it are not.
    """
    problem, x, *_ = _solve(chirps, positions, set(positions), *args)
    nodes, cov = problem.unpack(x)[0], problem.covariance(x)
    known = [i for i, k in enumerate(problem.ids) if k not in estimated]
    out = []
    for n, i in enumerate(known):
        for j in known[n + 1:]:
            delta = nodes[j] - nodes[i]
            dist = float(np.linalg.norm(delta))
            grad = np.zeros(problem.size)
            grad[3 * j:3 * j + 3], grad[3 * i:3 * i + 3] = delta / dist, -delta / dist
            out.append({
                "node_a": problem.ids[i], "node_b": problem.ids[j],
                "surveyed_m": float(np.linalg.norm(problem.base[j] - problem.base[i])),
                "chirp_m": dist, "likely_error_m": float(math.sqrt(grad @ cov @ grad)),
            })
    return out
