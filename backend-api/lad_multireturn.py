"""Multi-return LAD bias correction: C1 = first-return LAD / kappa.

Why. With a finite beam footprint, equal-weighting multi-return LAD (every return of a
pulse weighted equally) reads too HIGH wherever a pulse's escaped energy produces no later
echo: sky behind the voxel ("open" directions, typically the upper crown). First-return
LAD is the same whatever lies behind, but footprint dilation inflates it everywhere by a
factor kappa (a leaf edge clipped by the footprint still stops the pulse's first return).

How. Where something solid lies behind the canopy, equal weighting is (close to)
unbiased. So kappa is MEASURED in the scan itself:
  * a pulse is CLOSED when its ray, continued past the voxel grid, meets the ground
    model inside the ground model's footprint -- pure geometry, never the pulse's own
    outcome (selecting by outcome biases kappa);
  * kappa = sum F_closed / sum E_closed over voxels both closed sub-inversions resolve,
    zero-LAD voxels included, on extinction (LAD x G, the inversions run at G = 1);
  * C1 = F_all / (kappa * G_v) in every voxel, G_v being the run's own per-voxel G.

What it does not fix. kappa is measured where ground lies behind the canopy (usually the
lower crown) and applied everywhere. On synthetic canopies the upper crown still read
8-13 points high against an exact single ray after correction, and nothing measurable in
a scan predicted that spread; totals were within -8/+6% of the single-ray estimate. The
target is the single-ray (zero-footprint) estimate, NOT truth: C1 removes the
multi-return excess, not equal weighting's other errors. Investigation record:
example-datasets/lad_benchmark/drafts/multireturn_correction_exploration.md.

Everything here is pure numpy on the arrays the LAD path already assembles, so it is
testable without Helios. In the single pass (default) `main._do_lad_computation` adds
`subset_flags` to each scan's rows and Helios gathers the three extra inversions in the
same walk of the beams (LiDARcloud::enableLeafAreaChannels); PHYTOGRAPH_MRC_SUBRUNS=1 runs
them as separate inversions on `filter_scan` subsets instead, the oracle the single pass
was checked against. `assemble` combines either.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

import numpy as np

import lad_scan_store

MISS_SLUG = "is_miss"
MISS_TARGET_INDEX = 99

# Gate. A kappa needs closed voxels to be measured in; with fewer, refuse rather than
# guess. The jackknife interval is a REFUSAL test only: on synthetic canopies it was 3-7x
# narrower than kappa's actual error, so the reported uncertainty is the empirical band.
MIN_KAPPA_VOXELS = 5
MAX_KAPPA_REL_HALFWIDTH = 0.15
KAPPA_BLOCK_M = 1.0
# Effective detection floor (energy share of a clear echo the scanner still records).
# On a synthetic box the corrected total read +3.2/+3.9/+5.9/+8.1/+15.8% at floors
# 0.001/0.005/0.01/0.02/0.05 (uncorrected +16/+12/+10/+8/+5%): no better than
# uncorrected from about 0.02. Real RIEGL scans measured 0.0008-0.0022.
FLOOR_WARN = 0.005
# Stated uncertainty of the corrected LAD against an exact single ray, from the
# shipped code on 10 synthetic cases at realistic floors (c1_app_validation.py):
# totals -7.9..+6.2%, single height layers -11..+13%. Real kappa varied by layer
# about as much (10-15%), so the layer band is kept at 15%.
TOTAL_BAND = (-0.08, 0.06)
LAYER_BAND = 0.15


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------

def grid_slab(o: np.ndarray, d: np.ndarray, center, size, rotation_deg: float = 0.0,
              column_offsets=None):
    """Entry and exit distances (tmin, tmax) of rays o + t d through the grid box, in
    the grid's own (rotated) frame. A terrain-following grid's z-slab spans its lowest
    column's bottom to its highest column's top, as `_cull_to_grid` does."""
    o = np.asarray(o, dtype=np.float64)
    d = np.asarray(d, dtype=np.float64)
    c = np.asarray(center, dtype=np.float64)
    half = np.asarray(size, dtype=np.float64) / 2.0
    lo, hi = c - half, c + half
    if column_offsets is not None and len(column_offsets):
        off = np.asarray(column_offsets, dtype=np.float64)
        lo = lo.copy(); hi = hi.copy()
        lo[2] += min(0.0, float(off.min())); hi[2] += max(0.0, float(off.max()))
    if abs(float(rotation_deg or 0.0)) > 1e-9:
        a = -math.radians(float(rotation_deg))
        ca, sa = math.cos(a), math.sin(a)

        def rot(v, about):
            v = np.array(v, dtype=np.float64, copy=True)
            x, y = v[..., 0] - about[0], v[..., 1] - about[1]
            v[..., 0] = ca * x - sa * y + about[0]
            v[..., 1] = sa * x + ca * y + about[1]
            return v
        o = rot(o, c)
        d = rot(d, (0.0, 0.0))
    with np.errstate(divide="ignore", invalid="ignore"):
        t1 = (lo - o) / d
        t2 = (hi - o) / d
    tmin = np.nanmax(np.minimum(t1, t2), axis=-1)
    tmax = np.nanmin(np.maximum(t1, t2), axis=-1)
    return tmin, tmax


@dataclass
class GroundModel:
    """A DEM raster as a ground surface. Void cells are filled from the nearest valid
    cell: a void under the canopy is ground nobody saw, not a hole. The footprint (the
    raster's rectangle) is the area a closed ray must land in -- the rectangle, not the
    cells that happened to receive ground returns, because those depend on what the
    canopy let through (selecting by them would select pulses by outcome)."""
    z: np.ndarray            # (ny, nx), row 0 = min y, voids filled
    x0: float
    y0: float
    cell: float

    @classmethod
    def from_raster(cls, grid_z: Sequence[float], nx: int, ny: int, cell: float,
                    origin: Sequence[float], shift=None,
                    nodata: Optional[float] = None) -> "GroundModel":
        z = np.asarray(grid_z, dtype=np.float64).reshape(ny, nx)
        # JSON carries no NaN, so both the renderer and the client send voids as the
        # raster's `nodata` sentinel (-9999). Left as a value, a void is ground 9 km
        # down that no ray reaches, and the closed set would follow where ground
        # returns happened to fall: selection by outcome again.
        if nodata is not None:
            z = np.where(z == float(nodata), np.nan, z)
        bad = ~np.isfinite(z)
        if bad.all():
            raise ValueError("the DEM has no valid cells")
        if bad.any():
            from scipy import ndimage
            idx = ndimage.distance_transform_edt(bad, return_distances=False, return_indices=True)
            z = z[idx[0], idx[1]]
        x0, y0 = float(origin[0]), float(origin[1])
        if shift is not None:
            x0 -= float(shift[0]); y0 -= float(shift[1]); z = z - float(shift[2])
        return cls(z=z, x0=x0, y0=y0, cell=float(cell))

    def height(self, x: np.ndarray, y: np.ndarray):
        """Ground height (nearest cell) and whether (x, y) lies in the footprint."""
        ny, nx = self.z.shape
        i = np.floor((x - self.x0) / self.cell).astype(np.int64)
        j = np.floor((y - self.y0) / self.cell).astype(np.int64)
        inside = (i >= 0) & (i < nx) & (j >= 0) & (j < ny)
        h = self.z[np.clip(j, 0, ny - 1), np.clip(i, 0, nx - 1)]
        return h, inside

    def ray_hit(self, o: np.ndarray, d: np.ndarray, iterations: int = 8, tol: float = 0.05):
        """Distance along each downward ray to the ground surface, NaN where the ray
        does not meet it inside the footprint. Fixed-point on t (exact on a plane,
        converges on gentle terrain); a ray that does not settle within `tol` counts
        as not meeting it, which can only shrink the closed set."""
        o = np.asarray(o, dtype=np.float64)
        d = np.asarray(d, dtype=np.float64)
        n = d.shape[0]
        t = np.full(n, np.nan)
        down = d[:, 2] < -1e-6
        if not down.any():
            return t
        oo = np.broadcast_to(o, d.shape)[down]
        dd = d[down]
        tt = (float(np.median(self.z)) - oo[:, 2]) / dd[:, 2]
        for _ in range(iterations):
            p = oo + tt[:, None] * dd
            h, _ins = self.height(p[:, 0], p[:, 1])
            tt = (h - oo[:, 2]) / dd[:, 2]
        p = oo + tt[:, None] * dd
        h, inside = self.height(p[:, 0], p[:, 1])
        ok = inside & (tt > 0) & (np.abs(p[:, 2] - h) < tol)
        t[np.nonzero(down)[0][ok]] = tt[ok]
        return t


# ---------------------------------------------------------------------------
# Pulses
# ---------------------------------------------------------------------------

def _col(labels: List[str], vals: Optional[np.ndarray], slug: str):
    if vals is None or slug not in labels:
        return None
    return np.asarray(vals[:, labels.index(slug)])


def first_return_rows(target_index: np.ndarray, miss: np.ndarray) -> np.ndarray:
    """The first return of each pulse: the smallest return index present in THIS scan
    (Helios synthetic is 0-based, LAS/RIEGL 1-based), misses excluded."""
    ti = np.asarray(target_index)
    valid = (ti != MISS_TARGET_INDEX) & ~miss
    if not valid.any():
        return np.zeros(ti.shape, dtype=bool)
    return valid & (ti == ti[valid].min())


@dataclass
class ScanPulses:
    """Per-row pulse bookkeeping for one scan (static origin)."""
    pulse: np.ndarray        # (N,) pulse id per row
    first: np.ndarray        # (N,) row is its pulse's first return
    miss: np.ndarray         # (N,) row is a miss
    n_pulses: int
    enters: np.ndarray       # (P,) pulse ray crosses the grid
    closed: np.ndarray       # (P,) pulse ray meets the ground past the grid
    t_entry: np.ndarray      # (P,) grid entry distance
    t_exit: np.ndarray       # (P,) grid exit distance


def scan_pulses(xyz: np.ndarray, labels: List[str], vals: Optional[np.ndarray], origin,
                grid, ground: GroundModel) -> ScanPulses:
    """Group a multi-return scan's rows into pulses (shared timestamp) and decide each
    pulse's closure ONCE, from the direction of its first row in range order (its returns
    sit within millimeters of one ray, so a per-row test could split a pulse)."""
    ts = _col(labels, vals, "timestamp")
    ti = _col(labels, vals, "target_index")
    miss_c = _col(labels, vals, MISS_SLUG)
    if ts is None or ti is None:
        raise ValueError("multi-return correction needs timestamp and target_index")
    miss = (miss_c != 0) if miss_c is not None else np.zeros(len(xyz), bool)
    if len(xyz) == 0:  # a scan the grid cull emptied: no pulses, nothing to add
        empty_b, empty_f = np.zeros(0, bool), np.zeros(0)
        return ScanPulses(pulse=np.zeros(0, np.int64), first=empty_b, miss=empty_b, n_pulses=0,
                          enters=empty_b, closed=empty_b, t_entry=empty_f, t_exit=empty_f)
    o = np.asarray(origin, dtype=np.float64)
    rng = np.linalg.norm(xyz - o, axis=1)
    uk, pulse = np.unique(ts, return_inverse=True)
    pulse = pulse.ravel()
    order = np.lexsort((rng, pulse))
    head = order[np.r_[True, pulse[order][1:] != pulse[order][:-1]]]   # nearest row per pulse
    d = xyz[head] - o
    d /= np.maximum(np.linalg.norm(d, axis=1, keepdims=True), 1e-12)
    tmin, tmax = grid_slab(o, d, grid["center"], grid["size"], grid.get("rotation_deg", 0.0),
                           grid.get("column_offsets"))
    enters = tmax > np.maximum(tmin, 0.0)
    tg = ground.ray_hit(o, d)
    closed = np.isfinite(tg) & (tg > tmax)
    return ScanPulses(pulse=pulse, first=first_return_rows(ti, miss), miss=miss,
                      n_pulses=len(uk), enters=enters, closed=closed,
                      t_entry=np.maximum(tmin, 0.0), t_exit=tmax)


# Hit data label Helios reads the closed (ground-backed) subset from, per row (single pass).
SUBSET_LABEL = "mrc_ground_backed"


def subset_flags(xyz, labels: List[str], vals, origin, grid, ground: GroundModel):
    """Per row, 1.0 when its pulse belongs to the closed subset and 0.0 otherwise, for
    Helios's single-pass channels (LiDARcloud::enableLeafAreaChannels), with the closed
    pulses' statistics. The subset is the closed_equal sub-run's: closed pulses, plus pulses
    that never enter the grid (they add no path). Every row of a pulse gets its pulse's value,
    misses included, as Helios requires."""
    sp = scan_pulses(xyz, labels, vals, origin, grid, ground)
    flag = (sp.closed | ~sp.enters)[sp.pulse].astype(np.float64)
    return flag, _closed_stats(xyz, labels, vals, origin, sp)


@dataclass
class SubsetStats:
    """What the closed-pulse sub-inversions saw, summed over scans."""
    pulses_entering: int = 0
    pulses_closed: int = 0
    closed_with_return: int = 0          # closed pulses with a return inside the grid
    closed_with_background: int = 0      # ... that also returned an echo beyond the grid
    closed_at_cap_no_background: int = 0 # ... that filled the return cap and had none
    pulses_without_first: int = 0        # pulses whose first return is absent

    def add(self, other: "SubsetStats"):
        for k in self.__dataclass_fields__:
            setattr(self, k, getattr(self, k) + getattr(other, k))


def filter_scan(mode: str, xyz, dirs, labels: List[str], vals, origin, grid,
                ground: GroundModel):
    """Rows of one scan for a correction sub-inversion.

    mode "first":        every pulse's first return (and every miss), single-return.
    mode "closed_equal": every row of closed pulses and of pulses that never enter the
                         grid (those add no path), multi-return as recorded.
    mode "closed_first": first returns of the same pulses, single-return.

    A first-return subset drops target_index/target_count so Helios reads it as
    single-return rather than as a cropped multi-return cloud. Returns
    (xyz, dirs, labels, vals, multi, stats)."""
    sp = scan_pulses(xyz, labels, vals, origin, grid, ground)
    stats = SubsetStats()
    if mode == "first":
        keep = sp.first | sp.miss
    elif mode in ("closed_equal", "closed_first"):
        sel_p = sp.closed | ~sp.enters
        keep = sel_p[sp.pulse]
        if mode == "closed_first":
            keep &= sp.first | sp.miss
        stats = _closed_stats(xyz, labels, vals, origin, sp)
    else:
        raise ValueError(f"unknown subset mode {mode!r}")
    has_first = np.zeros(sp.n_pulses, bool)
    has_first[sp.pulse[sp.first | sp.miss]] = True
    stats.pulses_without_first = int((~has_first & sp.enters).sum()) if mode != "closed_equal" else 0
    xyz2, dirs2 = xyz[keep], (dirs[keep] if dirs is not None else None)
    vals2 = vals[keep] if vals is not None else None
    labels2 = list(labels)
    multi = mode == "closed_equal"
    if not multi and vals2 is not None:
        drop = [i for i, s in enumerate(labels2) if s in ("target_index", "target_count")]
        if drop:
            keepc = [i for i in range(len(labels2)) if i not in drop]
            vals2 = vals2[:, keepc]
            labels2 = [labels2[i] for i in keepc]
    return xyz2, dirs2, labels2, vals2, multi, stats


def subset_flags_in_chunks(xyz, column, origin, grid, ground: GroundModel,
                           chunk_rows: Optional[int] = None, checkpoint=None):
    """`subset_flags` over a scan's stored rows (`xyz`, and `column(label)` for the rest),
    reading whole pulses a chunk at a time. Flags come as bytes, in row order."""
    labels = ["timestamp", "target_index", "target_count", MISS_SLUG]
    columns = []
    for c in labels:
        try:
            columns.append(column(c))
        except KeyError:            # a scan with no is_miss column
            columns.append(None)
    labels = [c for c, a in zip(labels, columns) if a is not None]
    columns = [a for a in columns if a is not None]
    flags, stats = np.zeros(len(xyz), dtype=np.uint8), SubsetStats()
    if len(xyz) == 0:
        return flags, stats

    def _rows(rows):
        return np.column_stack([np.asarray(a[rows], dtype=np.float64) for a in columns])

    # The scan's return cap, which one chunk's pulses may not reach.
    cap = None
    step = chunk_rows or lad_scan_store.CHUNK_ROWS
    for a in range(0, len(xyz), step):
        part = _rows(slice(a, a + step))
        tc, miss = _col(labels, part, "target_count"), _col(labels, part, MISS_SLUG)
        tc = tc if miss is None else tc[miss == 0]
        tc = tc[~np.isnan(tc)]
        if len(tc):
            cap = int(tc.max()) if cap is None else max(cap, int(tc.max()))
    times = np.asarray(column("timestamp"), dtype=np.float64)
    for rows in lad_scan_store.pulse_chunks(times, rows=chunk_rows):
        if checkpoint is not None:
            checkpoint()
        points, vals = np.asarray(xyz[rows]), _rows(rows)
        sp = scan_pulses(points, labels, vals, origin, grid, ground)
        flags[rows] = (sp.closed | ~sp.enters)[sp.pulse]
        stats.add(_closed_stats(points, labels, vals, origin, sp, return_cap=cap))
    return flags, stats


def _closed_stats(xyz, labels, vals, origin, sp: ScanPulses,
                  return_cap: Optional[int] = None) -> SubsetStats:
    """`return_cap`: the scan's largest target_count, when these rows are part of one."""
    o = np.asarray(origin, dtype=np.float64)
    rng = np.linalg.norm(xyz - o, axis=1)
    tc = _col(labels, vals, "target_count")
    hit = ~sp.miss
    texit = sp.t_exit[sp.pulse]
    P = sp.n_pulses
    # in-grid / beyond-grid echoes per pulse (a row's range against its pulse's exit)
    beyond = hit & (rng > texit + 1e-6)
    inside = hit & ~beyond & (rng >= sp.t_entry[sp.pulse] - 1e-6)
    has_in = np.bincount(sp.pulse, weights=inside, minlength=P) > 0
    has_bg = np.bincount(sp.pulse, weights=beyond, minlength=P) > 0
    cap = None
    if tc is not None and hit.any():
        cmax = int(np.nanmax(tc[hit])) if return_cap is None else return_cap
        at_cap = np.bincount(sp.pulse, weights=hit & (tc >= cmax), minlength=P) > 0
        cap = at_cap
    sel = sp.closed & sp.enters & has_in
    s = SubsetStats(pulses_entering=int(sp.enters.sum()),
                    pulses_closed=int((sp.closed & sp.enters).sum()),
                    closed_with_return=int(sel.sum()),
                    closed_with_background=int((sel & has_bg).sum()))
    if cap is not None:
        s.closed_at_cap_no_background = int((sel & cap & ~has_bg).sum())
    return s


# ---------------------------------------------------------------------------
# Detection floor (RIEGL reflectance)
# ---------------------------------------------------------------------------

def detection_floor(xyz, origin, reflectance_db, target_index, target_count,
                    ground: GroundModel, band_m: float = 0.15) -> Optional[dict]:
    """Effective detection floor from calibrated reflectance (dB). A ground echo that
    follows an earlier echo carries only the energy that got past the earlier target, so
    its reflectance deficit against single-echo ground at the same range is that share.
    The 5th percentile of the share bounds the weakest echo the scanner records (p1 sits
    near RIEGL's -40 dB clamp). Returns None when there is too little ground to tell."""
    return detection_floor_in_chunks([(xyz, reflectance_db, target_index, target_count)],
                                     origin, ground, band_m)


def detection_floor_in_chunks(chunks, origin, ground: GroundModel,
                              band_m: float = 0.15) -> Optional[dict]:
    """`detection_floor` over (xyz, reflectance, target_index, target_count) chunks,
    keeping only the ground returns between them."""
    base, kept = None, []
    for xyz, refl, ti, tc in chunks:
        xyz = np.asarray(xyz, dtype=np.float64)
        refl = np.asarray(refl, dtype=np.float64)
        ti, tc = np.asarray(ti), np.asarray(tc)
        if (tc > 0).any():
            low = ti[tc > 0].min()
            base = low if base is None else min(base, low)
        h, inside = ground.height(xyz[:, 0], xyz[:, 1])
        on = inside & (np.abs(xyz[:, 2] - h) < band_m) & np.isfinite(refl)
        kept.append((np.linalg.norm(xyz[on] - np.asarray(origin, dtype=np.float64), axis=1),
                     refl[on], ti[on], tc[on]))
    if base is None:                                 # base: 0- or 1-based numbering
        return None
    rng, refl, ti, tc = (np.concatenate(x) for x in zip(*kept))
    behind = (tc > 1) & ((ti - base) == (tc - 1))    # last of several echoes
    clear = tc == 1
    shares = []
    for lo, hi in ((5.0, 10.0), (10.0, 15.0), (15.0, 25.0)):
        a = behind & (rng >= lo) & (rng < hi)
        c = clear & (rng >= lo) & (rng < hi)
        if a.sum() < 500 or c.sum() < 500:
            continue
        shares.append(10 ** ((np.percentile(refl[a], 5) - np.median(refl[c])) / 10.0))
    if not shares:
        return None
    return {"share_p5": float(max(shares)), "range_bins": len(shares)}


# ---------------------------------------------------------------------------
# kappa and the corrected field
# ---------------------------------------------------------------------------

def kappa_jackknife(F: np.ndarray, E: np.ndarray, centers: np.ndarray,
                    block_m: float = KAPPA_BLOCK_M):
    """kappa = sum F / sum E with a block jackknife (blocks of `block_m` meters) 95%
    half-width, relative. Returns (kappa, rel_halfwidth, n_blocks). A grid too small
    for four blocks falls back to leaving out one voxel at a time (blocks exist to
    keep neighboring, correlated voxels together; with fewer than four there is no
    interval to speak of)."""
    if len(F) == 0 or float(np.sum(E)) <= 0:
        return float("nan"), float("nan"), 0
    blk = np.floor(np.asarray(centers) / block_m).astype(np.int64)
    if len(np.unique(blk, axis=0)) < 4:
        blk = np.arange(len(F))[:, None]
    _, bi = np.unique(blk, axis=0, return_inverse=True)
    bi = bi.ravel()
    nb = int(bi.max()) + 1
    fs, es = np.bincount(bi, weights=F, minlength=nb), np.bincount(bi, weights=E, minlength=nb)
    k = float(F.sum() / E.sum())
    if nb < 2:
        return k, float("nan"), nb
    with np.errstate(invalid="ignore", divide="ignore"):
        jk = (F.sum() - fs) / (E.sum() - es)
    jk = jk[np.isfinite(jk)]
    if len(jk) < 2:
        return k, float("nan"), nb
    n = len(jk)
    se = math.sqrt((n - 1) / n * float(np.sum((jk - jk.mean()) ** 2)))
    return k, 1.96 * se / k, nb


def _solved(c: dict) -> bool:
    """A voxel the inversion measured. One entered by fewer beams than min_voxel_hits gets
    leaf area 0 and mean path 0 from Helios without being solved, and counting it as a
    measured zero pulls kappa low wherever first returns are sparser than all returns."""
    path = c.get("mean_path_length")
    return ((not c.get("under_sampled")) and (c.get("beam_count") or 0) > 0
            and (path is None or path > 0))


def assemble(main_cells: List[dict], first_cells: List[dict], ec_cells: List[dict],
             fc_cells: List[dict], stats: SubsetStats, floor: Optional[dict],
             floor_checked: bool, notes: List[str]) -> dict:
    """Combine the run's own result with the three G = 1 sub-inversions.

    Adds `lad_first` and `lad_corrected` to every main cell (None where first returns
    could not resolve the voxel) and returns the `multireturn_correction` block. The
    run's own `lad`, `leaf_area` and totals are never changed."""
    by = lambda cells: {c["index"]: c for c in cells}
    F, Ec, Fc = by(first_cells), by(ec_cells), by(fc_cells)
    # kappa over voxels BOTH closed sub-inversions resolve, chosen by sampling, zeros
    # included (choosing "leafy" voxels would select by outcome).
    idx = [i for i in Ec if i in Fc and _solved(Ec[i]) and _solved(Fc[i])]
    f = np.array([Fc[i]["lad"] for i in idx], dtype=np.float64)
    e = np.array([Ec[i]["lad"] for i in idx], dtype=np.float64)
    cen = np.array([Ec[i]["center"] for i in idx], dtype=np.float64).reshape(-1, 3)
    leafy = (e > 0) | (f > 0)
    kappa, rel_hw, n_blocks = kappa_jackknife(f, e, cen)
    n_leafy = int(leafy.sum())
    block = {
        "applied": False, "kappa": None, "kappa_rel_halfwidth": None,
        "kappa_voxels": n_leafy, "kappa_blocks": n_blocks,
        "pulses_entering_grid": stats.pulses_entering,
        "closed_pulse_share": (stats.pulses_closed / stats.pulses_entering
                               if stats.pulses_entering else None),
        "background_echo_share": (stats.closed_with_background / stats.closed_with_return
                                  if stats.closed_with_return else None),
        "return_cap_share": (stats.closed_at_cap_no_background / stats.closed_with_return
                             if stats.closed_with_return else None),
        "detection_floor": floor["share_p5"] if floor else None,
        "detection_floor_checked": bool(floor_checked and floor is not None),
        "uncertainty_total": list(TOTAL_BAND), "uncertainty_layer": LAYER_BAND,
        "reason": None, "notes": list(notes),
    }
    reason = None
    if n_leafy < MIN_KAPPA_VOXELS:
        reason = (f"Only {n_leafy} voxel(s) with leaves were seen against the ground (at "
                  f"least {MIN_KAPPA_VOXELS} are needed to measure kappa). Every pulse through "
                  "the canopy looks at the sky or beyond the ground model. Scan from a position "
                  "that looks down through part of the crown, or extend the DEM.")
    elif not (kappa == kappa) or kappa <= 0:
        reason = "kappa could not be measured: the ground-backed voxels intercepted nothing."
    elif not (rel_hw == rel_hw) or rel_hw > MAX_KAPPA_REL_HALFWIDTH:
        reason = (f"kappa = {kappa:.2f} is too uncertain to apply (95% interval "
                  f"±{100 * rel_hw:.0f}% over {n_blocks} blocks; at most "
                  f"±{100 * MAX_KAPPA_REL_HALFWIDTH:.0f}%).")
    if reason is not None:
        block["reason"] = reason
        for c in main_cells:
            c["lad_first"] = None
            c["lad_corrected"] = None
        return block
    block.update(applied=True, kappa=kappa, kappa_rel_halfwidth=rel_hw)
    if floor is not None and floor["share_p5"] > FLOOR_WARN:
        block["notes"].append(
            f"The scanner's weakest recorded background echoes carry {100 * floor['share_p5']:.1f}% "
            "of a clear echo's energy. Above about 0.5% the ground-backed kappa reads low, so "
            "the corrected LAD may read high (in simulation +8% at 2%, +16% at 5%, where "
            "it was no better than the uncorrected LAD).")
    elif not block["detection_floor_checked"]:
        block["notes"].append(
            "The scanner's detection floor could not be checked (no calibrated reflectance, "
            "or too little ground). A scanner that misses weak background echoes makes the "
            "corrected LAD read high.")
    if block["return_cap_share"] is not None and block["return_cap_share"] > 0.05:
        block["notes"].append(
            f"{100 * block['return_cap_share']:.0f}% of ground-backed pulses with a return in "
            "the grid filled the scanner's return limit without a ground echo, so kappa may "
            "read low and the corrected LAD high.")
    total_corr = total_uncorr = gap_area = 0.0
    n_corr = 0
    for c in main_cells:
        fc = F.get(c["index"])
        g = c.get("gtheta") or 0.0
        if fc is None or not _solved(fc) or g <= 0:
            c["lad_first"] = None
            c["lad_corrected"] = None
            if not c.get("under_sampled"):
                gap_area += float(c.get("leaf_area") or 0.0)
            continue
        a_first = float(fc["lad"])            # extinction (G = 1 run)
        c["lad_first"] = a_first / g
        c["lad_corrected"] = a_first / (kappa * g)
        vol = float(np.prod(c["size"]))
        if not c.get("under_sampled"):
            total_corr += c["lad_corrected"] * vol
            total_uncorr += float(c.get("leaf_area") or 0.0)
            n_corr += 1
    block.update(total_leaf_area_corrected=total_corr,
                 total_leaf_area_uncorrected_same_voxels=total_uncorr,
                 corrected_voxels=n_corr,
                 leaf_area_unresolved_by_first_returns=gap_area)
    return block
