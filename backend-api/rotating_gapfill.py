"""Pulses a rotating mobile scanner fired without a return, from the returns alone.

A single-beam head turns at a steady rate, so its pulses lie on a cone about its axis, evenly
spaced in time. For each gap in the pulse clock the axis is fitted to about one turn of returns
on either side, and the missing pulses are placed on the cone by their times. The scanner's
own angle is not needed. The platform's attitude is only when the platform turns noticeably
within one turn of the head: not for a RIEGL scanner on a van at 100 turns a second (known
pulses hidden in arcs of up to 160 degrees came back within 0.16 degrees), but always for a
drone's at 10. Where a trajectory gives one, `survey` tries both ways and keeps the better.

Not every pulse without a return passed through to the sky:
  * one aimed down, or at ground close by, should have come back: the scanner lost it;
  * at some head angles the platform itself is in the way, turn after turn.
Both are left out. Counting them as transmitted would push leaf area density down.

`Scan` is the input, `survey` decides whether the method applies (raising `NotRecoverable`
with the reason in the user's terms) and `recover` yields the misses.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Callable, Iterator, Optional

import numpy as np

MAX_ARC = np.radians(200)       # longest gap filled: beyond it too little of the turn is left
WINDOW_TURNS = 0.6              # returns the cone is fitted to, on either side of a gap
BLOCK_PULSES = 400_000
MIN_CLOCK_FIT = 0.98            # share of time steps that are a whole number of periods
MAX_ERROR_STEPS = 2.0           # self-check: 95th percentile, in angles between two pulses
MAX_ERROR = np.radians(0.5)     # and never more than this
MIN_SPREAD = 0.005              # a cone fit needs an arc of about 80 degrees
GROUND_REACH_M = 25.0           # a pulse that meets the ground within this should return
GROUND_CELL_M = 1.0
LOOKS_DOWN = np.sin(np.radians(-10))    # as should any pulse aimed lower than this
STEEP = np.sin(np.radians(-30))         # and these at any range a scanner is flown at
WARN_GROUND_EMPTY = 0.05        # share of such pulses without a return: complete scans have
MAX_GROUND_EMPTY = 0.10         # 1-4%, and more means that returns were removed
# Head angles are counted in slots. Those that never return are blocked by the platform or see
# only open sky, and both mistakes are costly: a mast taken for sky made leaves behind it read
# 74% too thin, and sky taken for a mast made the top of a hedge read 26% too dense. A run of
# them is the platform's when it holds returns off the platform, or is aimed at the ground, or
# has a sharp edge on both sides, where a canopy thins out. Only such slots are left out, with
# no margin: dropping the empty pulses of an angle whose leaf hits stay in the cloud makes
# those leaves read too dense (27%).
SLOTS = 1440
BLOCKED_SHARE = 0.002           # "never": of its pulses returned from beyond the platform
MIN_SLOT_PULSES = 20            # needed to say so
PLATFORM_M = 0.6                # a return nearer than this is the platform itself
_NEEDS_ATTITUDE = (". A scanner that turns slowly needs the platform's orientation: attach a "
                   "trajectory that has it")


class NotRecoverable(ValueError):
    """The scan's empty pulses cannot be recovered; the message says why."""


@dataclass
class Scan:
    """One scan's pulses in time order. `times` are distinct and increasing; `rays(a, b)`
    gives pulses a..b as (unit directions, ranges to the first return, emission points).
    `origins_at(t)` and `attitude_at(t)` (unit quaternions xyzw, body to world) come from a
    trajectory; without them the points are fitted, the platform is taken to hold still for a
    turn, and up stands in for its attitude."""
    times: np.ndarray
    rays: Callable
    origins_at: Optional[Callable] = None
    attitude_at: Optional[Callable] = None

    def turned(self, times, vectors, to_world: bool):
        """World directions in the platform's frame at `times`, or back."""
        if self.attitude_at is None:
            return vectors
        from scipy.spatial.transform import Rotation
        q = Rotation.from_quat(self.attitude_at(times))
        return (q if to_world else q.inv()).apply(vectors)


@dataclass
class Survey:
    period: float
    rate: float
    missing: int                # pulses without a return, in gaps short enough to fill
    ground: "Ground"
    reference: Optional[tuple]  # what the head angle is measured from (see `_slots`)
    error_p95: float
    scan: Scan                  # as it was read: without its attitude if that was no help
    blocked: np.ndarray = field(default_factory=lambda: np.zeros(SLOTS, bool))
    unplaced: int = 0           # in gaps too long, or with too few returns around them
    at_ground: int = 0
    in_shadow: int = 0
    recovered: int = 0
    never: int = 0              # of the recovered, those at angles that never return
    never_up: Optional[tuple] = None        # and between which elevations, in degrees
    ground_empty: float = 0.0
    slots_judged: bool = True   # enough pulses at each head angle to look for the platform


# --- the clock and the head --------------------------------------------------------------

def pulse_clock(times: np.ndarray):
    """(period, share of steps that are whole periods) of sorted, distinct pulse times."""
    step = np.diff(times)
    if len(step) < 1000:
        return None, 0.0
    period = float(np.median(step[step < 1.5 * np.percentile(step, 10)]))
    # The median of steps that float64 rounds (1 MHz in GPS seconds) is off by up to 1%.
    n = np.round(step / period)
    near = n < 20
    period = float(step[near].sum() / n[near].sum())
    n = step / period
    near = n < 200
    return period, float(np.mean(np.abs(n[near] - np.round(n[near])) < 0.15))


def _wrap(angle):
    return (angle + np.pi) % (2 * np.pi) - np.pi


class _Block:
    """Pulses a0..b0 of a scan, with running sums that give the cone through any range of
    them without reading it again. `d` are the directions in the world and `c` in the
    platform's frame, where the cone is."""

    def __init__(self, scan: Scan, a0: int, b0: int, period: float):
        self.a0, self.t = a0, scan.times[a0:b0]
        self.d, self.r, self.o = scan.rays(a0, b0)
        self.rel = self.t - self.t[0]
        self.c = d = scan.turned(self.t, self.d, False)
        i, j = np.triu_indices(3)
        self._pairs = i, j
        turn = np.cross(d[:-1], d[1:])
        turn[np.diff(self.t) > 40 * period] = 0         # which way the head goes round
        turn = np.vstack([turn, np.zeros((1, 3))])
        self._sums = self._running(np.column_stack([d, d[:, i] * d[:, j], turn]))
        self._origin_sums = None

    @staticmethod
    def _running(values):
        return np.vstack([np.zeros((1, values.shape[1])), np.cumsum(values, axis=0)])

    def window(self, a, b, seconds):
        """Rows lo..a and b..hi: `seconds` of pulses on either side of each gap a, b."""
        return (np.searchsorted(self.t, self.t[a] - seconds),
                np.searchsorted(self.t, self.t[b] + seconds, side="right"))

    @staticmethod
    def _around(sums, lo, a, b, hi):
        return sums[a + 1] - sums[lo] + sums[hi] - sums[b]

    def cones(self, lo, a, b, hi):
        """(axis, height along it, usable) of the cone through rows lo..a and b..hi. The
        axis points so that the head turns counterclockwise about it."""
        n = (a + 1 - lo + hi - b).astype(float)
        s = self._around(self._sums, lo, a, b, hi)
        mean = s[:, :3] / n[:, None]
        cov = np.empty((len(n), 3, 3))
        i, j = self._pairs
        cov[:, i, j] = cov[:, j, i] = s[:, 3:9] / n[:, None] - mean[:, i] * mean[:, j]
        spread, v = np.linalg.eigh(cov)
        axis = v[:, :, 0]
        axis = axis * np.where(np.einsum("ij,ij->i", axis, s[:, 9:12]) < 0, -1.0, 1.0)[:, None]
        return axis, np.einsum("ij,ij->i", mean, axis), (n >= 50) & (spread[:, 1] > MIN_SPREAD)

    def origins(self, lo, a, b, hi, at, gap, directions):
        """Emission points of pulses at relative times `at` in gaps `gap`. A scanner's optics
        move the point as the head turns, so it is fitted to time and beam direction together
        rather than drawn straight across the gap."""
        if self._origin_sums is None:
            f = np.column_stack([np.ones(len(self.rel)), self.rel, self.d])
            p, q = np.triu_indices(5)
            self._origin_ref = self.o[0].copy()
            y = self.o - self._origin_ref
            self._origin_sums = self._running(np.column_stack(
                [f[:, p] * f[:, q], (f[:, :, None] * y[:, None, :]).reshape(len(f), 15)]))
        s = self._around(self._origin_sums, lo, a, b, hi)
        p, q = np.triu_indices(5)
        # The time column is moved to each gap's start: running sums keep it from the
        # block's start, where it is nearly constant over one gap's window.
        shift = np.tile(np.eye(5), (len(a), 1, 1))
        shift[:, 0, 1] = -self.rel[a]
        m = np.empty((len(a), 5, 5))
        m[:, p, q] = m[:, q, p] = s[:, :15]
        m = np.einsum("nji,njk,nkl->nil", shift, m, shift)
        y = np.einsum("nji,njk->nik", shift, s[:, 15:].reshape(-1, 5, 3))
        scale = np.sqrt(np.maximum(np.einsum("nii->ni", m), 1e-30))
        m = m / (scale[:, :, None] * scale[:, None, :])
        fit = np.einsum("nij,njk->nik", np.linalg.pinv(m, rcond=1e-9, hermitian=True),
                        y / scale[:, :, None]) / scale[:, :, None]

        def value(t, k, d):
            return (np.einsum("ni,nij->nj", np.column_stack([np.ones(len(t)), t - self.rel[a[k]], d]),
                              fit[k]))
        # The fit is moved to meet the recorded points on either side.
        every = np.arange(len(a))
        off_a = self.o[a] - self._origin_ref - value(self.rel[a], every, self.d[a])
        off_b = self.o[b] - self._origin_ref - value(self.rel[b], every, self.d[b])
        w = ((at - self.rel[a[gap]]) / (self.rel[b] - self.rel[a])[gap])[:, None]
        return (self._origin_ref + value(at, gap, directions)
                + off_a[gap] * (1 - w) + off_b[gap] * w)


def _across(axis):
    """Two unit vectors that make a right-handed frame with each axis."""
    pick = np.where(np.abs(axis[:, 2:3]) < 0.9, [[0.0, 0.0, 1.0]], [[1.0, 0.0, 0.0]])
    e = np.cross(pick, axis)
    e /= np.linalg.norm(e, axis=1)[:, None]
    return e, np.cross(axis, e)


def _dot(u, v):
    return np.einsum("ij,ij->i", u, v)


def place(block: _Block, a, b, at, gap, rate: float):
    """Directions of pulses at relative times `at`, each in the gap number `gap` between the
    kept rows a[gap] and b[gap]. Returns (directions in the platform's frame, gap axes, usable
    gaps, windows)."""
    lo, hi = block.window(a, b, WINDOW_TURNS * 2 * np.pi / rate)
    axis, height, usable = block.cones(lo, a, b, hi)
    e, f = _across(axis)
    angle = [np.arctan2(_dot(block.c[k], f), _dot(block.c[k], e)) for k in (a, b)]
    span = block.rel[b] - block.rel[a]
    swept = rate * span + _wrap(angle[1] - angle[0] - rate * span)
    turned = (angle[0][gap] + swept[gap] * (at - block.rel[a[gap]]) / span[gap])[:, None]
    across = np.sqrt(np.maximum(0.0, 1.0 - height ** 2))[gap, None]
    d = (height[gap, None] * axis[gap]
         + across * (np.cos(turned) * e[gap] + np.sin(turned) * f[gap]))
    return d, axis, usable, (lo, hi)


def head_rate(scan: Scan, period: float, samples: int = 200):
    """The head's speed in rad/s, or None when it is not steady to 1%. Measured first over
    short runs, then over whole turns."""
    n = len(scan.times)
    rate = None
    for passes in range(2):
        half = 200 if rate is None else int(min(20_000, WINDOW_TURNS * 2 * np.pi / rate / period))
        found = []
        for i in np.linspace(half, max(half, n - half - 1), samples).astype(int):
            lo, hi = max(0, i - half), min(n, i + half)
            t = scan.times[lo:hi]
            if hi - lo < 50 or t[-1] - t[0] > 20 * half * period:
                continue
            block = _Block(scan, lo, hi, period)
            mid = np.array([(hi - lo) // 2])
            axis, _height, _usable = block.cones(np.array([0]), mid, mid + 1, np.array([hi - lo]))
            e, f = _across(axis)
            angle = np.arctan2(block.c @ f[0], block.c @ e[0])
            if rate is None:
                close = np.diff(t) < 1.5 * period
                if close.sum() > 20:
                    found.append(abs(np.median(_wrap(np.diff(angle))[close])) / period)
            else:
                left = _wrap(angle - rate * block.rel)
                left = _wrap(left - np.arctan2(np.sin(left).mean(), np.cos(left).mean()))
                found.append(rate + np.polyfit(block.rel, left, 1)[0])
        if len(found) < 20 or np.median(found) <= 0:
            return None
        rate = float(np.median(found))
        off = np.abs(np.array(found) / rate - 1)
        if np.percentile(off, 75) > (0.05 if passes == 0 else 0.01):
            return None
    return rate


def gaps(times, period: float, rate: float):
    """(last pulse before, number missing) of every gap no longer than MAX_ARC, and how
    many pulses are missing from gaps longer than that but shorter than a turn. A pause of
    a turn or more is the scanner stopping, not a run of empty pulses."""
    step = np.diff(times)
    missing = np.round(step / period).astype(np.int64) - 1
    arc = step * rate
    at = np.flatnonzero((missing > 0) & (arc <= MAX_ARC))
    return at, missing[at], int(missing[(arc > MAX_ARC) & (arc < 2 * np.pi)].sum())


def _blocks(scan: Scan, rate: float, period: float) -> Iterator[tuple]:
    """(block, first and last pulse it is responsible for), with a window's worth of extra
    pulses on either side."""
    n, reach = len(scan.times), (WINDOW_TURNS * 2 * np.pi + MAX_ARC) / rate + period
    for a in range(0, n - 1, BLOCK_PULSES):
        b = min(n - 1, a + BLOCK_PULSES)
        lo = int(np.searchsorted(scan.times, scan.times[a] - reach))
        hi = int(np.searchsorted(scan.times, scan.times[b] + reach, side="right"))
        yield _Block(scan, lo, hi, period), a, b


def self_check(scan: Scan, period: float, rate: float, trials: int = 600, seed: int = 0):
    """Errors (radians) of known pulses hidden and placed again, in arcs up to a third of a
    turn, taken from ten places in the scan."""
    rng = np.random.default_rng(seed)
    n, errors = len(scan.times), []
    size = int(min(n, max(20_000, 12 * np.pi / rate / period)))
    for start in np.linspace(0, n - size, 10).astype(int):
        block = _Block(scan, int(start), int(start) + size, period)
        turn = 2 * np.pi / rate
        a = rng.integers(0, size - 2, trials // 10)
        a = a[(block.rel[a] > turn) & (block.rel[a] < block.rel[-1] - 1.4 * turn)]
        b = np.searchsorted(block.t, block.t[a] + rng.uniform(2 * period, turn / 3, len(a)))
        ok = (b - a >= 2) & (b < size)
        a, b = a[ok], b[ok]
        ok = (block.rel[b] - block.rel[a]) * rate < MAX_ARC
        a, b = a[ok], b[ok]
        if not len(a):
            continue
        rows = [np.unique(np.linspace(i + 1, j - 1, 20).astype(int)) for i, j in zip(a, b)]
        gap = np.repeat(np.arange(len(a)), [len(r) for r in rows])
        rows = np.concatenate(rows)
        d, _axis, usable, _w = place(block, a, b, block.rel[rows], gap, rate)
        errors.append(np.linalg.norm(d - block.c[rows], axis=1)[usable[gap]])
    return np.concatenate(errors) if errors else np.empty(0)


# --- what an empty pulse means -----------------------------------------------------------

class Ground:
    """The lowest return in each cell of a grid along the path."""

    def __init__(self, low, high):
        self.low = np.asarray(low, float)[:2] - GROUND_REACH_M
        size = np.asarray(high, float)[:2] + GROUND_REACH_M - self.low
        self.cell = max(GROUND_CELL_M, float(np.sqrt(size.prod() / 16e6)))
        self.shape = tuple(np.ceil(size / self.cell).astype(int) + 1)
        self.z = np.full(self.shape, np.inf)

    def _cells(self, xy):
        at = np.floor((xy - self.low) / self.cell).astype(np.int64)
        return at, ((at >= 0) & (at < self.shape)).all(axis=1)

    def add(self, xyz):
        at, inside = self._cells(xyz[:, :2])
        np.minimum.at(self.z, tuple(at[inside].T), xyz[inside, 2])

    def finish(self):
        from scipy import ndimage
        empty = ~np.isfinite(self.z)
        if empty.all():
            return
        near = ndimage.distance_transform_edt(empty, return_distances=False, return_indices=True)
        # The median drops noise below the ground. Then the lowest within a few meters: where
        # only leaves were seen, their height is not the ground's, and a beam that passed
        # under them must not be taken for one that met it. Too low is the safe side.
        self.z = ndimage.minimum_filter(ndimage.median_filter(self.z[tuple(near)], size=3), size=7)

    def is_met(self, origins, directions):
        """Whether each beam reaches the ground within GROUND_REACH_M."""
        met = np.zeros(len(origins), bool)
        left = np.flatnonzero(directions[:, 2] < 0)
        for s in np.arange(1.0, GROUND_REACH_M + 0.5):
            p = origins[left] + s * directions[left]
            at, inside = self._cells(p[:, :2])
            below = np.zeros(len(left), bool)
            below[inside] = p[inside, 2] < self.z[tuple(at[inside].T)]
            met[left[below]] = True
            left = left[~below]
            if not len(left):
                break
        return met


def _should_return(ground: Ground, origins, directions):
    met = directions[:, 2] < LOOKS_DOWN
    rest = np.flatnonzero(~met & (directions[:, 2] < 0))
    met[rest] = ground.is_met(origins[rest], directions[rest])
    return met


def _platform(returned, on_platform, empty, met):
    """(slots the platform blocks, other slots that never return), from each slot's returns
    beyond and off the platform, its empty pulses, and those that should have returned."""
    fired = returned + on_platform + empty
    used = np.flatnonzero(fired >= MIN_SLOT_PULSES)     # in order round the head
    blocked, sky = np.zeros(SLOTS, bool), np.zeros(SLOTS, bool)
    share = returned[used] / fired[used]
    own = on_platform[used] > returned[used]
    never = own | (share < BLOCKED_SHARE)
    if not never.any() or never.all():
        blocked[used[own]] = True
        sky[used[never & ~own]] = True
        return blocked, sky
    n = len(used)
    start = int(np.argmin(never))                       # a slot that returns, to unroll from
    order = (start + np.arange(n)) % n
    edge = np.diff(np.r_[0, never[order].astype(int), 0])

    def sharp(rows):
        """Whether returns are back to normal at once, going out along `rows`: the first
        slot may be blocked in part, so it is not asked."""
        near, far = share[rows[1:4]], share[rows[4:13]]
        return len(far) and far.mean() > 10 * BLOCKED_SHARE and near.mean() > 0.5 * far.mean()

    for a, b in zip(np.flatnonzero(edge == 1), np.flatnonzero(edge == -1)):
        run = order[a:b]
        rows = used[run]
        out = [order[(a - 1 - np.arange(13)) % n], order[(b + np.arange(13)) % n]]
        if own[run].any() or met[rows].sum() > 0.5 * empty[rows].sum() or all(map(sharp, out)):
            blocked[rows] = True
        else:
            sky[rows] = True
    return blocked, sky


def _slots(reference, axis, directions, travel):
    """Each pulse's head angle as a slot number: the angle about `axis` from the direction
    `reference`, which is fixed to the platform (None: the direction of travel)."""
    ref = travel if reference is None else np.asarray(reference)[None]
    e = ref - _dot(np.broadcast_to(ref, axis.shape), axis)[:, None] * axis
    f = np.cross(axis, e)
    angle = np.arctan2(_dot(directions, f), _dot(directions, e))
    return np.minimum((angle % (2 * np.pi) / (2 * np.pi) * SLOTS).astype(np.int64), SLOTS - 1)


def _turns(block: _Block, a: int, b: int, rate: float):
    """The cone of each whole turn of the block's own pulses a..b: (turn number of each of
    those pulses, axes, direction of travel, usable turns)."""
    rows = np.arange(a - block.a0, b - block.a0)
    turn = np.floor((block.rel[rows] - block.rel[rows[0]]) * rate / (2 * np.pi)).astype(np.int64)
    turn = np.unique(turn, return_inverse=True)[1]
    first = np.flatnonzero(np.r_[True, np.diff(turn) > 0]) + rows[0]
    last = np.r_[first[1:], rows[-1] + 1]
    axis, _height, usable = block.cones(first, last - 1, last, last)
    return rows, turn, axis, block.o[last - 1] - block.o[first], usable


def _empty_pulses(found: Survey, progress) -> Iterator[tuple]:
    """Every empty pulse that can be placed, a part at a time: (times, directions, emission
    points, slots, whether it should have returned)."""
    scan = found.scan
    at, count, _long = gaps(scan.times, found.period, found.rate)
    n = len(scan.times)
    for block, a0, b0 in _blocks(scan, found.rate, found.period):
        progress(a0 / n)
        i, j = np.searchsorted(at, [a0, b0])
        if i == j:
            continue
        a, m = at[i:j] - block.a0, count[i:j]
        gap = np.repeat(np.arange(len(a)), m)
        k = np.arange(len(gap)) - np.repeat(np.cumsum(m) - m, m) + 1
        rel = block.rel[a][gap] + k * ((block.rel[a + 1] - block.rel[a]) / (m + 1))[gap]
        c, axis, usable, (lo, hi) = place(block, a, a + 1, rel, gap, found.rate)
        slot = _slots(found.reference, axis[gap], c, (block.o[hi - 1] - block.o[lo])[gap])
        t = block.t[0] + rel
        d = scan.turned(t, c, True)
        o = (scan.origins_at(t) if scan.origins_at is not None
             else block.origins(lo, a, a + 1, hi, rel, gap, d))
        keep = usable[gap]
        t, d, o, slot = t[keep], d[keep], o[keep], slot[keep]
        yield t, d, o, slot, _should_return(found.ground, o, d)


def survey(scan: Scan, progress: Callable = lambda fraction: None) -> Survey:
    """Check that the method fits the scan and count what it will recover."""
    times = scan.times
    period, fit = pulse_clock(times)
    if period is None:
        raise NotRecoverable("it has too few pulses")
    if fit < MIN_CLOCK_FIT:
        raise NotRecoverable(
            "its pulse times do not follow one steady clock. Times rounded on export, several "
            "scanners merged into one cloud, or a scanner that fires several beams would do "
            "this. Export each scanner's points to its own file, with full-precision (64-bit) "
            "times")
    # With the trajectory's attitude and without it: a fast head does not need one, and one
    # that is wrong or too coarse does harm.
    tried = [scan] if scan.attitude_at is None else [scan, replace(scan, attitude_at=None)]
    results = []
    for option in tried:
        rate = head_rate(option, period)
        errors = np.empty(0) if rate is None else self_check(option, period, rate)
        if len(errors) >= 200:
            results.append((float(np.percentile(errors, 95)), rate, option))
    if not results:
        raise NotRecoverable("its beams do not sweep round at a steady speed as a rotating "
                             "scanner's do, or too little of each turn has returns to tell"
                             + _NEEDS_ATTITUDE * (scan.attitude_at is None))
    p95, rate, scan = min(results, key=lambda r: r[0])
    limit = min(MAX_ERROR, MAX_ERROR_STEPS * rate * period)
    if p95 > limit:
        raise NotRecoverable(
            f"a test on its own pulses failed: hidden and worked out again, they were "
            f"{np.degrees(p95):.2f} degrees off, and {np.degrees(limit):.2f} is the most that "
            "is allowed. " + (_NEEDS_ATTITUDE.lstrip(". ") if tried[0].attitude_at is None else
                              "The trajectory may not match the points, or its orientation "
                              "may be too coarse"))

    # First reading: the ground, which way the beams look, and which head angles return.
    n, low, high = len(times), np.full(3, np.inf), np.full(3, -np.inf)
    for a in range(0, n, BLOCK_PULSES):
        o = scan.rays(a, min(n, a + BLOCK_PULSES))[2]
        low, high = np.minimum(low, o.min(axis=0)), np.maximum(high, o.max(axis=0))
    ground = Ground(low, high)
    found = Survey(period, rate, 0, ground, (0.0, 0.0, 1.0), p95, scan)
    returned, on_platform = np.zeros(SLOTS, np.int64), np.zeros(SLOTS, np.int64)
    steep_back, level, first = np.zeros(SLOTS, np.int64), 0, True
    for block, a, b in _blocks(scan, rate, period):
        progress(0.3 * a / n)
        rows, turn, axis, travel, usable = _turns(block, a, b, rate)
        d, r, o = block.d[rows], block.r[rows], block.o[rows]
        if first and usable.any():
            # Up, unless the head turns about the vertical.
            if abs(axis[usable].mean(axis=0)[2]) > 0.8:
                found.reference = None if scan.attitude_at is None else (1.0, 0.0, 0.0)
            first = False
        ground.add(o + r[:, None] * d)
        level += int((d[:, 2] > LOOKS_DOWN).sum())
        ok = usable[turn]
        slot = _slots(found.reference, axis[turn][ok], block.c[rows][ok], travel[turn][ok])
        near = r[ok] < PLATFORM_M
        returned += np.bincount(slot[~near], minlength=SLOTS)
        on_platform += np.bincount(slot[near], minlength=SLOTS)
        steep_back += np.bincount(slot[~near & (d[ok][:, 2] < STEEP)], minlength=SLOTS)
    ground.finish()
    if level < 0.01 * n:
        raise NotRecoverable(
            "it looks only down at the ground. Leaf Area Density does not need sky/miss "
            "points for such a flight: run it directly, keeping the ground points")

    _at, count, too_long = gaps(times, period, rate)
    found.missing = int(count.sum())
    empty, met = np.zeros(SLOTS, np.int64), np.zeros(SLOTS, np.int64)
    low, high = np.full(SLOTS, 1.0), np.full(SLOTS, -1.0)       # of the pulses kept, if it is
    steep, nearby = np.zeros(SLOTS, np.int64), np.zeros(SLOTS, np.int64)
    for _t, d, o, slot, should in _empty_pulses(found, lambda f: progress(0.3 + 0.7 * f)):
        empty += np.bincount(slot, minlength=SLOTS)
        met += np.bincount(slot[should], minlength=SLOTS)
        np.minimum.at(low, slot[~should], d[~should, 2])
        np.maximum.at(high, slot[~should], d[~should, 2])
        steep += np.bincount(slot[d[:, 2] < STEEP], minlength=SLOTS)
        surely = should & ~(d[:, 2] < STEEP)
        surely[surely] = ground.is_met(o[surely], d[surely])
        nearby += np.bincount(slot[surely], minlength=SLOTS)
    found.unplaced = found.missing - int(empty.sum()) + too_long
    found.blocked, never = _platform(returned, on_platform, empty, met)
    never &= empty > met
    found.slots_judged = bool(np.median((returned + on_platform + empty)[empty > 0])
                              >= MIN_SLOT_PULSES) if empty.any() else True
    found.in_shadow = int(empty[found.blocked].sum())
    found.at_ground = int(met[~found.blocked].sum())
    found.recovered = int(empty.sum()) - found.in_shadow - found.at_ground
    found.never = int((empty - met)[never].sum())
    if found.never:
        found.never_up = tuple(np.degrees(np.arcsin([low[never].min(), high[never].max()])))

    # Pulses aimed at the ground nearly all return. If many did not, returns were taken out of
    # the file, and the rest of the gaps are not empty pulses either. Removing points thins
    # every head angle and the platform's legs only some, so the median angle is what counts.
    aimed = steep + steep_back
    judged = (aimed >= MIN_SLOT_PULSES) & ~found.blocked
    if judged.sum() >= 20:
        found.ground_empty = float(np.median(steep[judged] / aimed[judged]))
    else:                       # the head does not look steeply down: all of them together
        came_back = sampled = 0
        for a in np.unique(np.linspace(0, max(0, n - 20_000), 20).astype(int)):
            d, _r, o = scan.rays(a, min(n, a + 20_000))
            came_back += int(((d[:, 2] < STEEP) | ground.is_met(o, d)).sum())
            sampled += len(d)
        gone = int((steep + nearby)[~found.blocked].sum())
        found.ground_empty = gone / max(1.0, gone + came_back * n / max(1, sampled))
    if found.ground_empty > MAX_GROUND_EMPTY:
        raise NotRecoverable(
            f"{found.ground_empty:.0%} of the pulses aimed at the ground close by have no "
            "return, where a complete scan has 1-4%. Points were probably removed (cropped, "
            "thinned or filtered) before import, and those pulses would be taken for sky. "
            "Import the complete scan")
    return found


def recover(found: Survey, progress: Callable = lambda fraction: None):
    """The `found.recovered` pulses that passed through, a part at a time: (times,
    directions, emission points)."""
    for t, d, o, slot, met in _empty_pulses(found, progress):
        keep = ~met & ~found.blocked[slot]
        yield t[keep], d[keep], o[keep]
