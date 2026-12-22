"""Stage E: radius correction.

Phase D fits each cylinder's radius independently from its assigned points. That
is locally noisy (short, often one-sided point rings give swingy fits) and, where
a cylinder is occluded, systematically biased -- a one-sided arc looks locally
planar so least-squares prefers too-large OR, after the SurfCov gate, the fit is
distrusted and something else must fill in. Stage E turns the per-cylinder fits
into a coherent, botanically-sensible radius field.

The model has five ingredients, applied in the order listed in `correct_radii`
(no GPL, no ML, deterministic):

  1. PER-SHOOT MONOTONE TAPER vs DISTANCE-FROM-BASE. A shoot is one continuous
     axis; its radius should shrink monotonically from base to tip. For each shoot
     we fit radius as a non-increasing function of path-length-from-the-tree-base,
     using isotonic regression (PAVA) WEIGHTED by SurfCov so the well-covered
     cylinders define the curve and the poorly-covered ones follow it.
     CRITICAL: the taper coordinate is DISTANCE, not GrowthLength. GrowthLength
     collapses at every fork (a big lateral leaving the trunk drops the trunk's
     GrowthLength sharply), which made the old global GrowthLength taper assign a
     still-thick trunk thin radii right after a fork -- the "slender middle" bug.
     Distance increases monotonically along the real axis, so the trunk stays a
     trunk.

  2. PIPE-MODEL (da Vinci) LOWER BOUND -- the occlusion backbone. A parent must be
     at least as fat as the wood it carries: r_parent >= (sum_children r_child^k)^(1/k)
     with k = 2.5 by default (`pipe_exponent`; da Vinci/Leonardo's rule has k=2
     for exact area conservation, and a slightly higher k suppresses the long
     tail of small branches -- see the option's comment). Propagated tip->base,
     this makes the trunk thick BY CONSTRUCTION from the branches it supports, even
     when the trunk's own points are sparse/one-sided. This is what stops a heavily
     occluded trunk (typical of real single-side scans) from collapsing to the
     minimum radius. It only ever RAISES toward the structural minimum, so it can't
     manufacture the over-fat one-sided-arc bias.

  3. TWIG ANCHOR (tip boundary condition). Leaf cylinders are floored at a
     measured / per-species twig radius so tips don't taper to zero; this is a
     boundary condition on the taper, not a force applied along the whole branch.

  4. BRANCH OCCLUSION SHRINK. A poorly-covered BRANCH (rank>=1) cylinder is shrunk
     toward the taper by up to `branch_shrink_max` * (1 - trust) (default 0.45),
     undoing the one-sided-arc over-estimate of branch radius. Trunks are exempt.
     Applied right after the taper, before the pipe-model.

  5. CROSS-FORK CAP. Last, a child-shoot base is capped at `cross_fork_ratio` x its
     parent's radius (default 1.0) and the cap is flowed down the child shoot. It
     only ever LOWERS a child, so a thin parent fit cannot cascade.

Topology / shoot / rank / axes are never modified -- only radius. Deterministic:
PAVA is exact; all traversals are post-order / id-ordered; no RNG.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .model import NO_PARENT, QSM, Cylinder


# The twig radius when nobody gives one (meters): the average over the 37 tree
# genera of rTwig's twig database (mean 1.52 mm, range 0.50-4.23;
# src/renderer/lib/twigRadius.ts lists them), rounded. Taken from those
# measurements, not tuned on any QSM benchmark. It was 4.23 mm until 2026-12-22:
# rTwig's worked example, which is Kentucky coffeetree, the thickest in the table.
DEFAULT_TWIG_RADIUS = 0.0015


@dataclass
class RadiusCorrectionOptions:
    # Measured twig radius leaf cylinders are floored to (meters). Per species, and
    # not measurable from the scan, so the user should set it.
    twig_radius: float = DEFAULT_TWIG_RADIUS
    # SurfCov at/above which a cylinder's fit is trusted to define the per-shoot
    # taper curve. Below this the fit is down-weighted (continuously) so the curve
    # is anchored by the well-seen cylinders, but a low-SurfCov fit still nudges it
    # rather than being thrown away.
    sc_full: float = 0.7
    # Floor weight for a zero-SurfCov cylinder in the taper fit (so it contributes
    # a little, not nothing -- avoids a shoot of all-low-SurfCov cylinders having no
    # signal at all).
    sc_floor_weight: float = 0.05
    # Pipe-model exponent k in r_parent >= (sum r_child^k)^(1/k). k=2 is exact CSA
    # conservation; real trees carry LESS than strict conservation implies (much
    # cross-section is "lost" to many small branches), so a strict k=2 summed up a
    # deep tree grossly over-inflates the trunk. A higher k weights the largest
    # child more and suppresses the long tail of small branches -- closer to how an
    # axis's radius actually relates to its dominant continuation. ~2.5 validated
    # well against the synthetic ground truth.
    pipe_exponent: float = 2.5
    # The pipe-model is applied ONLY to the extent a cylinder is poorly covered:
    # target = lerp(taper_value, pipe_min, 1 - trust), trust = clip(SurfCov/sc_full).
    # A WELL-covered cylinder keeps its measured taper (so well-scanned trunks --
    # e.g. the synthetic fixtures -- are NOT inflated); a poorly-covered / occluded
    # cylinder (typical real trunk) leans on the structural minimum so it stays
    # thick. This makes the pipe-model a rescue for occlusion, not a blanket bound.
    pipe_strength: float = 1.0
    # Branch occlusion-shrink. Phase D's cylinder fit over-estimates radius on
    # one-sided/occluded BRANCHES (a partial arc looks locally flatter, so least-
    # squares prefers a larger circle) -- the documented Demol +20% branch-volume
    # bias. We shrink a poorly-covered BRANCH (rank>=1) cylinder toward the taper
    # by up to branch_shrink_max * (1 - trust): a well-covered branch is untouched,
    # a fully-occluded one is shrunk most. Trunks (rank 0, well covered, and held
    # up by the pipe-model) are exempt so this never re-thins the trunk. Tuned so
    # synthetic total-volume error returns under the L2 bar without re-introducing
    # the real-tree thin-trunk / collapsed-branch failures.
    branch_shrink_max: float = 0.45
    # Absolute floor on any radius (meters).
    radius_min: float = 0.001
    # SurfCov assumed for a cylinder Phase D couldn't fit (None surf_cov).
    missing_surfcov: float = 0.0
    # CROSS-FORK CAP. A child branch cannot be fatter than the parent it grows from.
    # The within-shoot monotone taper does not see across forks, and the coverage-
    # gated pipe-model + per-shoot PAVA can leave a child-shoot BASE wider than its
    # parent cylinder at the junction. As a FINAL, LOCAL pass we cap each such base
    # at cross_fork_ratio * parent_radius and re-flow the cap down the child shoot
    # (cumulative-min base->tip) so the child stays monotone. It only ever LOWERS a
    # child (never touches the parent), so a thin parent fit cannot cascade DOWN and
    # re-inflation is impossible -- it is a one-directional structural ceiling, not a
    # pipe-model. cross_fork_ratio slightly above 1.0 tolerates real junction bulge /
    # fit noise so we don't shave physically-plausible bases.
    cross_fork_cap: bool = True
    cross_fork_ratio: float = 1.0
    # TAPER EXPONENT b of the model unmeasured cylinders take between and beyond
    # the measured ones: r = r_twig + s * GL^b (GL = GrowthLength). 0.5 is
    # area-preserving branching (da Vinci's rule: cross-sectional area
    # proportional to the length carried), which Treegraph found across 18,657
    # nodes of real harvested trees (Yang et al. 2024). It replaces the old
    # implicit 1/pipe_exponent = 0.4, whose shallower taper left fine branches too
    # thick. None fits b per tree to its own measured cylinders (robust log-log
    # slope, clamped to [taper_exponent_min, taper_exponent_max], falling back to
    # 1/pipe_exponent below taper_fit_min_anchors cylinders or
    # taper_fit_min_decades decades of GrowthLength). It is not the default: on
    # small trees the measured cylinders are little more than the trunk, too
    # narrow a range to fit, and a few inflated tip fits can drag the slope down.
    taper_exponent: float | None = 0.5
    taper_exponent_min: float = 0.15
    taper_exponent_max: float = 0.75
    taper_fit_min_anchors: int = 15
    taper_fit_min_decades: float = 1.0


# ---------------------------------------------------------------------------
# Topology helpers
# ---------------------------------------------------------------------------


def _children_of(qsm: QSM, by_id: dict | None = None) -> dict[int, list[int]]:
    by_id = by_id if by_id is not None else qsm.cylinder_by_id()
    kids: dict[int, list[int]] = {c.cyl_id: [] for c in qsm.cylinders}
    for c in qsm.cylinders:
        if c.parent_id in kids:
            kids[c.parent_id].append(c.cyl_id)
    for k in kids:
        kids[k].sort()
    return kids


def _topo_order(qsm: QSM, by_id: dict, kids: dict) -> list[int]:
    """Cylinder ids in root->descendant order (parents before children)."""
    roots = [c.cyl_id for c in qsm.cylinders if c.parent_id not in by_id]
    order: list[int] = []
    stack = list(sorted(roots, reverse=True))
    while stack:
        cid = stack.pop()
        order.append(cid)
        stack.extend(sorted(kids[cid], reverse=True))
    return order


def growth_length(
    qsm: QSM, by_id: dict | None = None, kids: dict | None = None
) -> dict[int, float]:
    """GrowthLength per cylinder = own length + GrowthLength of all children
    (cumulative distal length). Retained as a public helper (used by tests and
    callers); the radius taper no longer keys on it. ``by_id``/``kids`` optional."""
    by_id = by_id if by_id is not None else qsm.cylinder_by_id()
    kids = kids if kids is not None else _children_of(qsm, by_id)
    gl: dict[int, float] = {}
    order = _topo_order(qsm, by_id, kids)
    for cid in reversed(order):
        gl[cid] = by_id[cid].length + sum(gl[k] for k in kids[cid])
    return gl


def _distance_from_base(qsm: QSM, by_id: dict) -> dict[int, float]:
    """Path length from the tree base to the FAR end of each cylinder, summed
    along the parent chain. Monotonically increases along every shoot/axis (unlike
    GrowthLength, which drops at forks), so it is the right taper coordinate."""
    dist: dict[int, float] = {}
    # Resolve in root->child order so a parent's distance is known first.
    kids = _children_of(qsm, by_id)
    for cid in _topo_order(qsm, by_id, kids):
        p = by_id[cid].parent_id
        base = dist[p] if p in dist else 0.0
        dist[cid] = base + by_id[cid].length
    return dist


def root_to_tip_paths(
    qsm: QSM, by_id: dict | None = None, kids: dict | None = None
) -> list[list[int]]:
    """Every root->leaf path as an ordered list of cylinder ids (base->tip)."""
    by_id = by_id if by_id is not None else qsm.cylinder_by_id()
    kids = kids if kids is not None else _children_of(qsm, by_id)
    roots = [c.cyl_id for c in qsm.cylinders if c.parent_id not in by_id]
    paths: list[list[int]] = []
    for r in sorted(roots):
        stack: list[tuple[int, tuple[int, ...]]] = [(r, ())]
        while stack:
            cid, prefix = stack.pop()
            path = prefix + (cid,)
            if not kids[cid]:
                paths.append(list(path))
            else:
                for k in sorted(kids[cid], reverse=True):
                    stack.append((k, path))
    return paths


# ---------------------------------------------------------------------------
# Isotonic regression (PAVA) -- exact, deterministic
# ---------------------------------------------------------------------------


def _pava(y: np.ndarray, w: np.ndarray) -> np.ndarray:
    """Weighted isotonic regression: the NON-DECREASING sequence minimizing
    sum w_i (y_i - yhat_i)^2 (Pool-Adjacent-Violators). Caller orders y so the
    desired monotone direction is non-decreasing."""
    n = y.shape[0]
    if n == 0:
        return y.copy()
    bval: list[float] = []
    bw: list[float] = []
    bcount: list[int] = []
    for i in range(n):
        bval.append(float(y[i]))
        bw.append(float(w[i]) if w[i] > 0 else 1e-9)
        bcount.append(1)
        while len(bval) >= 2 and bval[-2] > bval[-1]:
            tw = bw[-1] + bw[-2]
            tv = (bval[-1] * bw[-1] + bval[-2] * bw[-2]) / tw
            tc = bcount[-1] + bcount[-2]
            bval.pop(); bw.pop(); bcount.pop()
            bval[-1] = tv; bw[-1] = tw; bcount[-1] = tc
    out = np.empty(n, dtype=np.float64)
    pos = 0
    for v, c in zip(bval, bcount):
        out[pos:pos + c] = v
        pos += c
    return out


# ---------------------------------------------------------------------------
# Mechanism 1: per-shoot monotone taper vs distance-from-base
# ---------------------------------------------------------------------------


def _per_shoot_taper(
    qsm: QSM,
    dist: dict[int, float],
    surfcov: dict[int, float],
    by_id: dict,
    opts: RadiusCorrectionOptions,
) -> dict[int, float]:
    """For each shoot, fit radius as a NON-INCREASING function of distance-from-
    base via SurfCov-weighted isotonic regression over the shoot's own cylinders.
    The well-covered cylinders define the curve; poorly-covered ones are pulled
    onto it (rather than onto a global thin curve). Returns {cyl_id: r_taper}.

    A cylinder that belongs to no shoot (shouldn't happen) keeps its fitted radius.
    """
    r_taper: dict[int, float] = {c.cyl_id: c.radius for c in qsm.cylinders}

    for shoot in qsm.shoots:
        cids = [c for c in shoot.cylinder_ids if c in by_id]
        if not cids:
            continue
        # Order base->tip by distance-from-base.
        cids.sort(key=lambda c: dist[c])
        rs = np.array([by_id[c].radius for c in cids], dtype=np.float64)
        scs = np.array(
            [surfcov.get(c, opts.missing_surfcov) or 0.0 for c in cids],
            dtype=np.float64,
        )
        w = np.clip(scs / opts.sc_full, opts.sc_floor_weight, 1.0)

        # Radius must be NON-INCREASING base->tip. PAVA fits non-DECREASING, so we
        # isotonic-fit the REVERSED sequence (tip->base is non-decreasing) and flip
        # back. Weighted so well-covered cylinders dominate.
        r_iso = _pava(rs[::-1], w[::-1])[::-1]
        for i, c in enumerate(cids):
            r_taper[c] = float(max(opts.radius_min, r_iso[i]))
    return r_taper


def _is_anchor(c: Cylinder) -> bool:
    """Does this cylinder's fitted radius anchor the taper? ``radius_anchor`` when
    the fitting stage set it, else ``radius_measured`` (an older QSM)."""
    return bool(c.radius_anchor if c.radius_anchor is not None else c.radius_measured)


def fit_taper_exponent(
    radii: np.ndarray, gl: np.ndarray, r_tip: float, opts: RadiusCorrectionOptions
) -> tuple[float, bool]:
    """The tree's taper exponent b in r - r_twig = s * GL^b, from its measured
    cylinders: the Theil-Sen (median pairwise) slope of log(r - r_twig) on log GL,
    over cylinders thicker than 1.5 x the twig radius. Returns (b, fitted); fitted
    is False when the fixed or fallback value was used. Deterministic: at most
    1500 cylinders, taken evenly in GL order."""
    default = (opts.taper_exponent if opts.taper_exponent is not None
               else 1.0 / opts.pipe_exponent)
    if opts.taper_exponent is not None:
        return float(default), False
    m = (radii > 1.5 * r_tip) & (gl > 0)
    if int(m.sum()) < opts.taper_fit_min_anchors:
        return float(default), False
    x = np.log(gl[m])
    y = np.log(radii[m] - r_tip)
    if (x.max() - x.min()) / np.log(10.0) < opts.taper_fit_min_decades:
        return float(default), False
    order = np.argsort(x, kind="stable")
    if len(order) > 1500:
        order = order[np.linspace(0, len(order) - 1, 1500).astype(int)]
    from scipy.stats import theilslopes
    b = float(theilslopes(y[order], x[order])[0])
    if not np.isfinite(b):
        return float(default), False
    return float(np.clip(b, opts.taper_exponent_min, opts.taper_exponent_max)), True


def _anchored_taper(
    qsm: QSM,
    dist: dict[int, float],
    surfcov: dict[int, float],
    by_id: dict,
    kids: dict,
    opts: RadiusCorrectionOptions,
) -> tuple[dict[int, float], dict]:
    """The per-shoot taper when Stage D says which radii it MEASURED
    (``Cylinder.radius_measured``). Returns ({cyl_id: r_taper}, info) with info
    holding the taper exponent used and whether it was fitted.

    Only measured radii are data. A cylinder Stage D could not fit keeps the
    radius it was born with, the skeleton's point-count proxy 0.0015 x
    sqrt(points), and the old taper fed those to the isotonic fit as if they
    were measurements. Held to circles fitted to the full-density scans, that
    proxy reads 0.12-0.45 of the bark's radius (median) on the L1 trees and the
    redbuds, while accepted fits read 1.00-1.03. PAVA honors any DROP, so a
    shoot came out stepped wherever a fitted cylinder was followed by a proxy
    one: on a 26 m L1 tree all 25 consecutive >2x steps inside a shoot were that.

    So, per shoot, base to tip:

      - the MEASURED cylinders (the anchors) get the SurfCov-weighted isotonic
        fit of their radii, as before; a branch's anchors are first shrunk for
        the one-sided-arc bias exactly as ``_apply_branch_occlusion_shrink``
        does, since that bias is a property of a fit;
      - every other cylinder takes the PIPE-MODEL taper through the anchors,
        r = r_twig + s * GL^b, with GL its GrowthLength, b the tree's taper
        exponent (``fit_taper_exponent``: fitted to this tree's measured
        cylinders unless fixed) and r_twig the twig radius it tends to at a tip
        (GL -> 0). s is
        interpolated in distance from the base between the anchors on either
        side and held at the nearest anchor's beyond them. (r - r_twig)^k is
        then proportional to the distal length a cylinder carries, the rule
        ``_apply_pipe_model`` enforces as a bound: across a fork the
        continuation keeps its share of the parent, a stretch between two
        anchors runs from one to the other, and a tip ends at the twig radius
        rather than at zero;
      - a shoot with NO measured cylinder takes s from the cylinder it grows
        from, so it starts at the pipe model's share of the parent's wood.

    The root shoot with no measured cylinder at all (nothing to anchor to) falls
    back to the isotonic fit of whatever radii it has.
    """
    r_tip = max(opts.twig_radius, 0.0)
    gl = growth_length(qsm, by_id, kids)
    r_out: dict[int, float] = {}
    measured = [c.cyl_id for c in qsm.cylinders if _is_anchor(c)]
    b, b_fitted = fit_taper_exponent(
        np.array([by_id[c].radius for c in measured], dtype=np.float64),
        np.array([gl[c] for c in measured], dtype=np.float64), r_tip, opts)
    taper_info = {"taper_exponent": b, "taper_exponent_fitted": b_fitted}

    def gl_root(cid: int) -> float:
        return max(gl[cid], 1e-12) ** b

    def s_of(cid: int, r: float) -> float:
        return max(r - r_tip, 0.0) / gl_root(cid)

    for shoot in sorted(qsm.shoots, key=lambda s: (s.rank, s.shoot_id)):
        cids = sorted((c for c in shoot.cylinder_ids if c in by_id), key=lambda c: dist[c])
        if not cids:
            continue
        anchors = [c for c in cids if _is_anchor(by_id[c])]
        if anchors:
            rs = np.array([by_id[c].radius for c in anchors], dtype=np.float64)
            scs = np.array([surfcov.get(c, opts.missing_surfcov) or 0.0 for c in anchors])
            trust = np.clip(scs / opts.sc_full, 0.0, 1.0)
            if opts.branch_shrink_max > 0:
                ranks = np.array([by_id[c].rank for c in anchors])
                rs = np.where(ranks >= 1, rs * (1.0 - opts.branch_shrink_max * (1.0 - trust)), rs)
            w = np.clip(scs / opts.sc_full, opts.sc_floor_weight, 1.0)
            r_iso = np.maximum(_pava(rs[::-1], w[::-1])[::-1], opts.radius_min)
            for c, r in zip(anchors, r_iso):
                r_out[c] = float(r)
            xa = np.array([dist[c] for c in anchors])
            sa = np.array([s_of(c, r) for c, r in zip(anchors, r_iso)])

            def s_at(cid: int) -> float:
                return float(np.interp(dist[cid], xa, sa))
        else:
            p = by_id[cids[0]].parent_id
            if p not in r_out:
                # No anchor and nothing to inherit from: the legacy fit.
                rs = np.array([by_id[c].radius for c in cids], dtype=np.float64)
                scs = np.array([surfcov.get(c, opts.missing_surfcov) or 0.0 for c in cids])
                w = np.clip(scs / opts.sc_full, opts.sc_floor_weight, 1.0)
                for c, r in zip(cids, _pava(rs[::-1], w[::-1])[::-1]):
                    r_out[c] = float(max(opts.radius_min, r))
                continue
            s_parent = s_of(p, r_out[p])

            def s_at(cid: int, s_parent=s_parent) -> float:
                return s_parent
        for c in cids:
            if c not in r_out:
                r_out[c] = float(max(opts.radius_min, r_tip + s_at(c) * gl_root(c)))
    for c in qsm.cylinders:  # a cylinder in no shoot (should not happen) keeps its radius
        r_out.setdefault(c.cyl_id, c.radius)
    return r_out, taper_info


def _apply_branch_occlusion_shrink(
    radius: dict[int, float],
    qsm: QSM,
    surfcov: dict[int, float],
    opts: RadiusCorrectionOptions,
) -> None:
    """In place: shrink poorly-covered BRANCH (rank>=1) cylinders to counter the
    one-sided-arc radius over-estimation (Demol's +20% branch-volume bias). The
    shrink is gated by coverage -- factor = 1 - branch_shrink_max*(1-trust),
    trust = clip(SurfCov/sc_full) -- so a well-covered branch is untouched and a
    fully-occluded one is shrunk most. Trunks (rank 0) are exempt: they are well
    covered and are the pipe-model's job to keep thick, so we never thin them."""
    if opts.branch_shrink_max <= 0:
        return
    for c in qsm.cylinders:
        if c.rank < 1:
            continue
        sc = surfcov.get(c.cyl_id, opts.missing_surfcov) or 0.0
        trust = float(np.clip(sc / opts.sc_full, 0.0, 1.0))
        factor = 1.0 - opts.branch_shrink_max * (1.0 - trust)
        radius[c.cyl_id] = max(opts.radius_min, radius[c.cyl_id] * factor)


# ---------------------------------------------------------------------------
# Mechanism 2: pipe-model (da Vinci) lower bound -- occlusion backbone
# ---------------------------------------------------------------------------


def _apply_pipe_model(
    radius: dict[int, float],
    qsm: QSM,
    by_id: dict,
    kids: dict,
    surfcov: dict[int, float],
    opts: RadiusCorrectionOptions,
) -> None:
    """In place: raise an UNDER-FED, POORLY-COVERED cylinder toward the pipe-model
    minimum r >= (sum_children r_child^k)^(1/k). Propagated tip->base (reverse topo
    order) so a parent sees its children's already-resolved radii.

    Gated by coverage: target = lerp(current, pipe_min, (1 - trust) * strength),
    trust = clip(SurfCov / sc_full, 0, 1), and only ever RAISES (never shrinks). So
    a well-covered cylinder keeps its measured taper radius (synthetic/well-scanned
    trunks are not inflated), while a poorly-covered / occluded cylinder leans on
    the structural minimum and stays thick -- the occlusion rescue. Because the
    raise propagates tip->base, a thick child correctly forces a thick parent."""
    order = _topo_order(qsm, by_id, kids)
    k = opts.pipe_exponent
    for cid in reversed(order):  # tip -> base
        ck = kids[cid]
        if not ck:
            continue
        csa_sum = sum(radius[c] ** k for c in ck)
        pipe_min = csa_sum ** (1.0 / k) if csa_sum > 0 else 0.0
        if pipe_min <= radius[cid]:
            continue
        sc = surfcov.get(cid, opts.missing_surfcov) or 0.0
        trust = float(np.clip(sc / opts.sc_full, 0.0, 1.0))
        frac = (1.0 - trust) * opts.pipe_strength
        target = radius[cid] + (pipe_min - radius[cid]) * frac
        radius[cid] = max(opts.radius_min, target)


def _enforce_shoot_monotonicity(
    radius: dict[int, float],
    qsm: QSM,
    dist: dict[int, float],
    surfcov: dict[int, float],
    by_id: dict,
    opts: RadiusCorrectionOptions,
    measured_only: bool = False,
) -> None:
    """In place: make each shoot's radius NON-INCREASING base->tip again. The taper
    guarantees this, but the coverage-gated pipe-model can leave small bumps. We
    restore monotonicity with a SurfCov-weighted isotonic projection (PAVA) -- the
    closest non-increasing sequence to the current radii -- rather than a tip->base
    cumulative max. PAVA distributes the adjustment (pooling violators to their
    weighted mean) so a single over-fat distal cylinder does NOT lift the whole
    proximal trunk; well-covered cylinders (high weight) anchor the result. Only the
    monotonicity is imposed; magnitudes stay close to the measured/structural input.

    ``measured_only``: a cylinder whose radius Stage D did not measure weighs the
    floor weight, whatever its SurfCov (which was taken around a radius nobody
    measured), so modeled radii give way to measured ones."""
    for shoot in qsm.shoots:
        cids = [c for c in shoot.cylinder_ids if c in by_id]
        if len(cids) < 2:
            continue
        cids.sort(key=lambda c: dist[c])  # base -> tip
        rs = np.array([radius[c] for c in cids], dtype=np.float64)
        scs = np.array(
            [surfcov.get(c, opts.missing_surfcov) or 0.0 for c in cids],
            dtype=np.float64,
        )
        w = np.clip(scs / opts.sc_full, opts.sc_floor_weight, 1.0)
        if measured_only:
            w = np.where([bool(by_id[c].radius_measured) for c in cids], w, opts.sc_floor_weight)
        # Non-increasing base->tip == non-decreasing tip->base: fit reversed, flip.
        r_mono = _pava(rs[::-1], w[::-1])[::-1]
        for i, c in enumerate(cids):
            radius[c] = float(max(opts.radius_min, r_mono[i]))


def _apply_cross_fork_cap(
    radius: dict[int, float],
    qsm: QSM,
    by_id: dict,
    dist: dict[int, float],
    opts: RadiusCorrectionOptions,
) -> int:
    """In place: cap every child-shoot BASE cylinder at its parent's radius (times
    cross_fork_ratio), then re-flow the cap down the child shoot so it stays
    non-increasing base->tip. Returns the number of bases capped.

    The within-shoot taper/monotonicity never compares ACROSS a fork, so a child
    branch can end up fatter than the parent it grows from -- physically impossible.
    This is the structural ceiling for that case. It is applied LAST (nothing after
    re-introduces the violation) and is strictly ONE-DIRECTIONAL: it only lowers a
    child, never raises a parent, so unlike a pipe-model bound a single thin parent
    fit cannot cascade outward/downward -- the cap is bounded below by the child's
    own taper, and a child already thinner than its parent is left untouched.

    Shoots are processed in RANK order (root->leaf) so a parent shoot's radii are
    final before its children are capped against them; a capped child then correctly
    constrains its OWN children on the next rank. Same-shoot (continuation) parents
    are skipped -- those joins are the monotone taper's job, not a fork."""
    if not opts.cross_fork_cap:
        return 0
    n_capped = 0
    # Child shoots in rank order; within a rank, deterministic by shoot_id.
    shoots = sorted(qsm.shoots, key=lambda s: (s.rank, s.shoot_id))
    for shoot in shoots:
        cids = [c for c in shoot.cylinder_ids if c in by_id]
        if not cids:
            continue
        cids.sort(key=lambda c: dist[c])  # base -> tip
        base = cids[0]
        p = by_id[base].parent_id
        if p not in by_id or by_id[p].shoot_id == shoot.shoot_id:
            continue  # root, or a within-shoot join (not a fork)
        ceiling = opts.cross_fork_ratio * radius[p]
        if radius[base] <= ceiling + 1e-12:
            continue  # base already within its parent -- nothing to do
        radius[base] = max(opts.radius_min, ceiling)
        n_capped += 1
        # Re-flow: each subsequent cylinder in this shoot is capped at the running
        # min so the child stays non-increasing base->tip after lowering the base.
        run = radius[base]
        for cid in cids[1:]:
            if radius[cid] > run:
                radius[cid] = run
            else:
                run = radius[cid]
    return n_capped


# ---------------------------------------------------------------------------
# Mechanism 3: twig anchor (tip boundary condition)
# ---------------------------------------------------------------------------


def _apply_twig_anchor(
    radius: dict[int, float], qsm: QSM, kids: dict, opts: RadiusCorrectionOptions
) -> None:
    """Floor each LEAF cylinder (no children) at the twig radius so tips don't
    taper to ~zero. Boundary condition only -- interior cylinders are untouched."""
    if opts.twig_radius <= 0:
        return
    for c in qsm.cylinders:
        if not kids[c.cyl_id]:
            radius[c.cyl_id] = max(radius[c.cyl_id], opts.twig_radius)


# ---------------------------------------------------------------------------
# Top-level correction
# ---------------------------------------------------------------------------


def correct_radii(qsm: QSM, opts: RadiusCorrectionOptions | None = None) -> QSM:
    """Apply the Stage-E radius correction. Returns a NEW QSM with corrected radii;
    topology / shoot / rank / axes unchanged.

    Pipeline: (1) per-shoot monotone taper vs distance-from-base, anchored by the
    well-covered fits; (1b) occlusion shrink of poorly-covered branch (rank>=1)
    cylinders by up to `branch_shrink_max`; (2) twig-radius floor at the leaves;
    (3) coverage-gated pipe-model lower bound propagated tip->base so trunks are
    thick from what they carry even under occlusion; (4) per-shoot monotonicity
    restored; (5) cross-fork cap. Steps 2-3 only ever RAISE toward a structural
    minimum and step 5 only ever LOWERS a child base; the taper sets the measured
    shape."""
    opts = opts or RadiusCorrectionOptions()
    if not qsm.cylinders:
        return _rebuild(qsm, {}, opts)

    by_id = qsm.cylinder_by_id()
    kids = _children_of(qsm, by_id)
    surfcov = {c.cyl_id: c.surf_cov for c in qsm.cylinders}
    dist = _distance_from_base(qsm, by_id)

    # Did Stage D say which radii it measured? (A QSM built here always does; an
    # imported or hand-built one does not, and keeps the original taper.)
    flagged = any(c.radius_measured is not None for c in qsm.cylinders)
    if flagged:
        # 1) + 1b) The taper through the MEASURED radii, the pipe model between
        #     them; the branch shrink is applied to the measured fits inside.
        corrected, taper_info = _anchored_taper(qsm, dist, surfcov, by_id, kids, opts)
    else:
        taper_info = {}
        # 1) Per-shoot monotone taper (the measured shape).
        corrected = _per_shoot_taper(qsm, dist, surfcov, by_id, opts)

        # 1b) Shrink poorly-covered branches to undo the one-sided-arc over-estimation
        #     (before the pipe-model, so trunk rescue uses the corrected branch radii).
        _apply_branch_occlusion_shrink(corrected, qsm, surfcov, opts)

    # 2) Twig anchor at the leaves (tip boundary condition).
    _apply_twig_anchor(corrected, qsm, kids, opts)

    if flagged:
        # 2b) Cap each child-shoot base at its parent BEFORE the pipe model reads
        #     it: a branch fitted fatter than its parent (a one-sided arc) would
        #     otherwise raise the parent, and the parent's continuation would
        #     then step down from the raised value.
        _apply_cross_fork_cap(corrected, qsm, by_id, dist, opts)

    # 3) Pipe-model lower bound (the occlusion backbone -- keeps trunks thick),
    #    gated by coverage so well-scanned cylinders keep their measured taper.
    _apply_pipe_model(corrected, qsm, by_id, kids, surfcov, opts)

    # 4) Restore per-shoot monotonicity (the gated pipe-model can leave bumps).
    _enforce_shoot_monotonicity(corrected, qsm, dist, surfcov, by_id, opts, flagged)

    # 5) Cross-fork cap (FINAL): a child branch cannot be fatter than the parent it
    #    grows from. Local + one-directional, so it cannot cascade a thin parent fit
    #    downward. Runs last so the monotonicity step (which is shoot-local and can
    #    re-lower a parent at a fork) does not re-introduce the violation.
    n_capped = _apply_cross_fork_cap(corrected, qsm, by_id, dist, opts)

    # Final floor.
    for cid in corrected:
        corrected[cid] = max(corrected[cid], opts.radius_min)

    qsm_out = _rebuild(qsm, corrected, opts)
    qsm_out.meta["cross_fork_capped"] = n_capped
    qsm_out.meta.update(taper_info)
    return qsm_out


def _rebuild(qsm: QSM, corrected: dict[int, float], opts: RadiusCorrectionOptions) -> QSM:
    new_cyls: list[Cylinder] = []
    for c in qsm.cylinders:
        new_cyls.append(
            Cylinder(
                cyl_id=c.cyl_id, start=c.start.copy(), end=c.end.copy(),
                radius=corrected.get(c.cyl_id, c.radius),
                parent_id=c.parent_id, shoot_id=c.shoot_id, rank=c.rank,
                surf_cov=c.surf_cov, mad=c.mad, radius_measured=c.radius_measured,
                radius_anchor=c.radius_anchor,
            )
        )
    meta = dict(qsm.meta)
    meta.update(
        stage="radius_corrected",
        radius_corrected=True,
        twig_radius=opts.twig_radius,
        pipe_exponent=opts.pipe_exponent,
    )
    return QSM(cylinders=new_cyls, shoots=qsm.shoots, units=qsm.units, meta=meta)
