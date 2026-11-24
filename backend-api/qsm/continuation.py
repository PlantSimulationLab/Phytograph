"""Stage F: AXIS TERMINATION -- let a shoot END at a true fork.

Stage C (``segments.py``) picks a continuation child at every fork by
``argmax(w_growthlength * GL + ...)``. An arg-max always has a winner, so under
that rule **an axis can never terminate**: the trunk is traced up one arm of
every fork, all the way to the crown. That is the SimpleForest v5 rule and it is
correct for a monopodial (central-leader) tree, but wrong for the two shapes this
module exists for:

  - a **central leader that ends in a symmetric 'Y'** (eastern redbud): rank 0
    should stop at the fork and BOTH arms become rank 1;
  - a **headed / open-center orchard tree** (almond): a short thick trunk cut at
    ~0.5-0.9 m that splits into 3-5 co-dominant scaffolds. Rank 0 should end at
    the heading cut, not trace the trunk plus one scaffold as a single shoot.

Drenou (2000, J. Arboriculture 26:264) names the structure: a headed scaffold set
is an *accidental fork* deliberately induced and then managed into a *main fork*.

WHY THIS IS A SEPARATE STAGE AFTER RADIUS CORRECTION
----------------------------------------------------
The discriminator is aRchi's sibling-radius symmetry (Martin-Ducup et al. 2020):
at a fork, ``sym = r_2 / r_1`` over the two largest children. A sibling-to-sibling
comparison is RELATIVE, so skeleton smoothing largely cancels -- unlike an
absolute angle to the parent, which is what the earlier (abandoned)
``continuation_min_colinear`` gate in ``segments.py`` used, and why it failed.

But ``sym`` is only separable once radii are GOOD. Measured on the real redbud
cloud at the true 'Y' junction, versus every other fork on the rank-0 chain:

    provisional radius (Stage C, ~sqrt(point count))   sym = 0.50   NOT separable
    fitted radius      (Stage D, raw per-cylinder)     sym = 0.39   NOT separable
    corrected radius   (Stage E, taper + pipe model)   sym = 0.90   separable

(In the first two cases unrelated non-fork junctions reach sym 0.89-0.94, i.e. the
signal is buried.) So this pass runs AFTER ``correct_radii``. It changes only
``rank`` / ``shoot_id`` labels -- never geometry -- so Stage D's point assignment
and Stage E's per-shoot monotone taper still see the full physical axis, which is
what we want: a trunk-plus-scaffold really is one smooth taper even when it is
correctly labeled as two shoots.

THE TEST
--------
Symmetry alone is not enough: a short fat stub off the trunk can also be
near-symmetric in radius. The size test is what rejects it. At each fork, with
children ranked by radius and (independently) by GrowthLength::

    sym   = r_2   / r_1     over the 2 largest children BY RADIUS
    glrat = GL_2  / GL_1    over the 2 largest children BY GROWTHLENGTH

Terminate the parent axis when BOTH are high (a codominant fork: two real arms of
comparable thickness AND comparable subtree), or when NO child continues the
parent's direction (plantscan3d's 60-degree veto -- the axis bends away).
Otherwise the Stage-C continuation stands. On the redbud this fires uniquely at
the true 'Y' (sym 0.90, glrat 0.76); every other symmetric fork there has
glrat <= 0.04 (a stub) and every other large-glrat fork is asymmetric.

Published anchors for the defaults: aRchi's fork test is r2/r1 >= 0.75; the
corroborating codominance values disagree BY CRITERION -- 0.50 (ISA definition),
0.75 (Eisner et al. 2002, hydraulic), 0.83 (Dahle et al. 2022, mechanical) -- so
0.75 is a defensible default, not a law, which is why it is exposed as a control.
The 60-degree axis veto is plantscan3d's ``angle_between_trunk_and_lateral``.

Deterministic: post-order / BFS traversals, id-ordered tie-breaks, no RNG.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace

import numpy as np

from .model import NO_PARENT, QSM, Shoot


@dataclass
class ContinuationOptions:
    """Thresholds for the axis-termination test. Defaults are the published
    values (aRchi 0.75; plantscan3d 60 degrees) and are validated on the redbud +
    almond datasets -- see the module docstring."""

    # aRchi fork test: r_2 / r_1 over the two largest children BY RADIUS. At or
    # above this the two arms are codominant, so the parent axis is a fork rather
    # than a stem carrying a lateral. Higher = the trunk continues through more
    # forks; lower = the trunk ends more readily.
    fork_symmetry: float = 0.75
    # Size floor: GL_2 / GL_1 over the two largest children BY GROWTHLENGTH. This
    # is what stops a short fat STUB (near-symmetric in radius, but supporting
    # almost nothing) from ending the trunk. Measured: at the redbud's true 'Y'
    # this is 0.76, while every other near-symmetric fork there is <= 0.04.
    fork_min_size_ratio: float = 0.50
    # plantscan3d's veto (cos 60 deg = 0.5): if NO child continues the parent's
    # direction this well, the axis has bent away and terminates regardless of
    # symmetry.
    fork_min_colinear: float = 0.50
    # Axis direction is measured over this distance (m) rather than from a single
    # cylinder. Skeleton bin width auto-scales with point density, so cylinders
    # are short and individually noisy -- per-cylinder directions produced
    # degenerate values on real data. Windowing fixed a false positive on the
    # redbud.
    direction_window_m: float = 0.30
    # Absolute floor: both arms of a claimed fork must carry at least this much
    # distal length (m), so skeleton fragments can never terminate an axis. Same
    # scale as SegmentOptions.min_branch_growth_length.
    min_arm_length_m: float = 0.10
    # RELATIVE floor -- the one that actually matters, and the reason an absolute
    # floor is not enough. Deep in the crown, thin twigs routinely fork into two
    # near-equal arms, so the symmetry+size conjunction alone fires everywhere:
    # measured on the redbud it terminated 156 axes, 138 of them with a second arm
    # under 1 m and a median parent radius of 8.8 mm. Those are twigs, not
    # structural forks, and each one pushed every branch beyond it a rank deeper
    # (max rank 5 -> 9, scaffolds demoted to rank 2-3).
    #
    # A fork is STRUCTURAL only if both arms are substantial relative to the whole
    # tree, so the floor scales with the tree instead of being another constant.
    # At 1% of total tree GrowthLength this cuts the redbud from 173 spurious
    # terminations to 16 while the true 'Y' (a 13.6 m arm) still terminates.
    min_arm_fraction: float = 0.01
    # STRUCTURAL-THICKNESS gate, and the scale-free half of the pair. An axis may
    # only END where it is still a structural member of the tree, expressed as a
    # fraction of the trunk's own radius. This is what the length fractions cannot
    # do on a small tree: 1% of a 6.7 m sapling's GrowthLength is 6.7 cm, which a
    # crown twig clears, whereas "at least a third as thick as the trunk" means the
    # same thing at every tree size.
    #
    # On the redbud, of the 173 forks passing symmetry+size the TRUE 'Y' has the
    # LARGEST parent radius of all (0.587 of the trunk); the median candidate is
    # 0.228. So this is the sharpest single discriminator available here.
    min_parent_radius_fraction: float = 0.35
    # CLOSE FORKS ARE ONE FORK. The skeleton splits a multi-way fork (a headed
    # tree's 3-5 scaffolds leaving the trunk at one point) into a ladder of 2-way
    # forks a few cm apart. Tested rung by rung, the first rung compares one
    # scaffold with the short connector carrying the rest, and the pipe model
    # rightly makes that connector thicker (two 29 mm scaffolds -> ~41 mm), so the
    # symmetry test fails though the scaffolds are equal. A child whose run to its
    # own next fork is shorter than this many parent radii is therefore replaced,
    # for the fork test, by that fork's children. If the axis ends there, the
    # connector stays on the parent axis and ends at its far fork too, so every
    # scaffold gets the same rank. 0 disables.
    fork_merge_radii: float = 3.0
    # Master switch. False reproduces the pre-Stage-F behavior exactly.
    enabled: bool = True


def _children_map(qsm: QSM) -> dict[int, list[int]]:
    """cyl_id -> ordered list of child cyl_ids (ascending, for determinism)."""
    kids: dict[int, list[int]] = {}
    for c in qsm.cylinders:
        if c.parent_id != NO_PARENT:
            kids.setdefault(c.parent_id, []).append(c.cyl_id)
    for v in kids.values():
        v.sort()
    return kids


def _growth_length(qsm: QSM, kids: dict[int, list[int]]) -> dict[int, float]:
    """GrowthLength per cylinder = own length + sum over children (cumulative
    distal length). One post-order pass; iterative so deep trees can't overflow
    the recursion limit."""
    by_id = {c.cyl_id: c for c in qsm.cylinders}
    roots = [c.cyl_id for c in qsm.cylinders if c.parent_id == NO_PARENT]
    order: list[int] = []
    stack = list(roots)
    while stack:
        cid = stack.pop()
        order.append(cid)
        stack.extend(kids.get(cid, ()))
    gl: dict[int, float] = {}
    for cid in reversed(order):
        gl[cid] = by_id[cid].length + sum(gl[k] for k in kids.get(cid, ()))
    return gl


def _dir_back(cid: int, by_id: dict, parent_of: dict[int, int], window: float) -> np.ndarray:
    """Unit direction of the axis ARRIVING at cylinder ``cid``, measured over
    ``window`` meters walking up the parent chain (or as far as it goes)."""
    end = by_id[cid].end
    start = by_id[cid].start
    acc = 0.0
    cur = cid
    while acc < window:
        acc += by_id[cur].length
        start = by_id[cur].start
        p = parent_of.get(cur, NO_PARENT)
        if p == NO_PARENT:
            break
        cur = p
    v = end - start
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else np.zeros(3)


def _dir_fwd(
    cid: int, by_id: dict, kids: dict[int, list[int]], gl: dict[int, float], window: float
) -> np.ndarray:
    """Unit direction of the subtree LEAVING cylinder ``cid``, measured over
    ``window`` meters following the largest-GrowthLength child at each step (the
    child's own axis, i.e. where that branch is actually heading)."""
    start = by_id[cid].start
    end = by_id[cid].end
    acc = 0.0
    cur = cid
    while acc < window:
        acc += by_id[cur].length
        end = by_id[cur].end
        ch = kids.get(cur)
        if not ch:
            break
        cur = max(ch, key=lambda k: (gl[k], -k))
    v = end - start
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else np.zeros(3)


def _expand_close_forks(
    ch: list[int], by_id: dict, kids: dict[int, list[int]], merge_len: float
) -> tuple[list[int], dict[int, int]]:
    """Children of a fork with each short connector replaced by the children of the
    fork it reaches within ``merge_len`` metres (recursively). Returns (effective
    children, {connector head cyl: the fork cylinder it ends at})."""
    eff: list[int] = []
    connectors: dict[int, int] = {}
    for k in ch:
        cur, acc = k, by_id[k].length
        while len(kids.get(cur, [])) == 1 and acc <= merge_len:
            cur = kids[cur][0]
            acc += by_id[cur].length
        if acc <= merge_len and len(kids.get(cur, [])) >= 2:
            sub_eff, sub_conn = _expand_close_forks(kids[cur], by_id, kids, merge_len - acc)
            eff.extend(sub_eff)
            connectors[k] = cur
            connectors.update(sub_conn)
        else:
            eff.append(k)
    return eff, connectors


def _should_terminate(
    cid: int,
    ch: list[int],
    by_id: dict,
    kids: dict[int, list[int]],
    gl: dict[int, float],
    parent_of: dict[int, int],
    opts: ContinuationOptions,
    tree_growth_length: float,
    trunk_radius: float,
) -> tuple[bool, str, dict[int, int]]:
    """Decide whether the axis arriving at ``cid`` ENDS at this fork.

    Returns (terminate, reason, connectors). Reason is recorded in QSM.meta for
    diagnosis; connectors maps each short connector merged into this fork
    (``fork_merge_radii``) to the fork cylinder it ends at.
    """
    connectors: dict[int, int] = {}
    if opts.fork_merge_radii > 0:
        ch_eff, connectors = _expand_close_forks(
            ch, by_id, kids, opts.fork_merge_radii * by_id[cid].radius)
    else:
        ch_eff = ch
    stop, reason = _fork_test(cid, ch, ch_eff, by_id, kids, gl, parent_of, opts,
                              tree_growth_length, trunk_radius)
    return stop, reason, (connectors if stop and reason == "codominant" else {})


def _fork_test(
    cid: int,
    ch: list[int],
    ch_eff: list[int],
    by_id: dict,
    kids: dict[int, list[int]],
    gl: dict[int, float],
    parent_of: dict[int, int],
    opts: ContinuationOptions,
    tree_growth_length: float,
    trunk_radius: float,
) -> tuple[bool, str]:
    """The fork test of ``_should_terminate``: symmetry, size and the arm floors on
    the effective children ``ch_eff`` (close forks merged), the direction veto on
    the immediate children ``ch``."""
    # Both arms must be real STRUCTURAL branches -- not skeleton fragments
    # (absolute floor) and not crown twigs (floor relative to the whole tree).
    by_gl = sorted(ch_eff, key=lambda k: (-gl[k], k))
    second_arm = gl[by_gl[1]]
    if second_arm < opts.min_arm_length_m:
        return False, ""
    if second_arm < opts.min_arm_fraction * tree_growth_length:
        return False, ""
    # The axis must still be structurally significant where it ends.
    if by_id[cid].radius < opts.min_parent_radius_fraction * trunk_radius:
        return False, ""

    # aRchi fork test on the two largest children BY RADIUS.
    by_r = sorted(ch_eff, key=lambda k: (-by_id[k].radius, k))
    r1 = by_id[by_r[0]].radius
    r2 = by_id[by_r[1]].radius
    sym = r2 / r1 if r1 > 0 else 0.0

    # Size test on the two largest children BY GROWTHLENGTH.
    gl1 = gl[by_gl[0]]
    glrat = gl[by_gl[1]] / gl1 if gl1 > 0 else 0.0

    if sym >= opts.fork_symmetry and glrat >= opts.fork_min_size_ratio:
        return True, "codominant"

    # plantscan3d veto: no child continues the parent's direction.
    pd = _dir_back(cid, by_id, parent_of, opts.direction_window_m)
    if np.any(pd):
        best = max(
            float(np.dot(pd, _dir_fwd(k, by_id, kids, gl, opts.direction_window_m)))
            for k in ch
        )
        if best < opts.fork_min_colinear:
            return True, "axis_bends_away"
    return False, ""


def _rebuild_shoots(qsm: QSM, kids: dict[int, list[int]]) -> list[Shoot]:
    """Rebuild Shoot records from the (already re-tagged) per-cylinder shoot_id /
    rank. Mirrors the assembly in segments.py so both paths agree on what a Shoot
    record means."""
    by_id = {c.cyl_id: c for c in qsm.cylinders}
    cyl_by_shoot: dict[int, list[int]] = {}
    for c in qsm.cylinders:
        cyl_by_shoot.setdefault(c.shoot_id, []).append(c.cyl_id)

    shoots: list[Shoot] = []
    for sid in sorted(cyl_by_shoot):
        cids = cyl_by_shoot[sid]
        rank = by_id[cids[0]].rank
        # The shoot's parent = the shoot of the parent cylinder of this shoot's
        # base cylinder (the one whose parent lies in a different shoot).
        parent_shoot = NO_PARENT
        parent_cyl = NO_PARENT
        for cid in cids:
            p = by_id[cid].parent_id
            if p != NO_PARENT and by_id[p].shoot_id != sid:
                parent_shoot = by_id[p].shoot_id
                parent_cyl = p
                break
        shoots.append(
            Shoot(
                shoot_id=sid,
                rank=rank,
                cylinder_ids=cids,
                parent_shoot_id=parent_shoot,
                parent_cyl_id=parent_cyl,
            )
        )
    by_shoot = {s.shoot_id: s for s in shoots}
    for s in shoots:
        if s.parent_shoot_id in by_shoot:
            by_shoot[s.parent_shoot_id].child_shoot_ids.append(s.shoot_id)
    return shoots


def _child_window(k: int, by_id: dict, kids: dict[int, list[int]], window: float) -> list[int]:
    """The cylinders along child ``k``'s own axis for ``window`` meters, ending
    at the next fork (the forking cylinder included): the stretch whose radius
    belongs to this child alone."""
    out: list[int] = []
    acc = 0.0
    cur: int | None = k
    while cur is not None and acc < window:
        out.append(cur)
        acc += by_id[cur].length
        ch = kids.get(cur, [])
        cur = ch[0] if len(ch) == 1 else None
    return out


def measured_child_radii(qsm: QSM, opts: ContinuationOptions | None = None) -> dict[int, float]:
    """{child cylinder id: radius the points measured at that child's base} for
    every child of every fork: the median of the Stage-D radii of the cylinders
    in its first ``direction_window_m`` (to the next fork) that Stage D marked
    ``radius_measured``. A child with none is left out: its radius is unknown,
    and a radius from the taper model is not evidence for choosing it."""
    opts = opts or ContinuationOptions()
    by_id = {c.cyl_id: c for c in qsm.cylinders}
    kids = _children_map(qsm)
    out: dict[int, float] = {}
    for cid, ch in kids.items():
        if len(ch) < 2:
            continue
        for k in ch:
            rs = [by_id[c].radius for c in _child_window(k, by_id, kids, opts.direction_window_m)
                  if by_id[c].radius_measured]
            if rs:
                out[k] = float(np.median(rs))
    return out


def _choose_continuation(
    cid: int,
    ch: list[int],
    by_id: dict,
    kids: dict[int, list[int]],
    gl: dict[int, float],
    parent_of: dict[int, int],
    opts: ContinuationOptions,
    tree_growth_length: float,
    measured_r: dict[int, float],
    axis_base: np.ndarray | None = None,
    default: int | None = None,
) -> tuple[int, bool]:
    """Which child of fork ``cid`` continues its axis, and whether the fork was
    CODOMINANT (no child clearly larger than the others, so the choice fell to
    direction). Returns (child, codominant).

    Largest GrowthLength alone (SimpleForest) follows whichever stem the scan
    resolved more twigs on: on the eastern redbud it ran the trunk up a leaning
    arm instead of the straight one reaching the top, the two arms' subtrees
    within a factor of two of each other. At a STRUCTURAL fork -- two or more
    children past the arm floors ``_should_terminate`` uses -- the choice rests
    on what the points carry, in this order:

      1. a child MEASURED clearly thinner than a measured sibling (radius ratio
         below ``fork_symmetry``, the codominance bar) never continues, however
         long its subtree: a thin stem is not the trunk's continuation when the
         points show a much thicker sibling;
      2. of the rest, a child with clearly less GrowthLength (ratio below
         ``fork_min_size_ratio``) never continues: so a short fat stub, or the
         thick straight decoy of ``tricky_fork_tree``, does not steal the axis;
      3. if more than one child is left the fork is codominant, and the child
         whose leader (its own largest-GrowthLength path) reaches farthest
         along the parent axis's direction -- from the axis's base
         (``axis_base``) to this fork -- continues it, ties to the larger
         GrowthLength, then the lower id: of near-equal stems, the one that
         carries the axis on (on the eastern redbud, the arm that reaches the
         top rather than the one leaning away).

    A radius counts only where Stage D measured it (``measured_r``); a child
    with no measured radius is judged on GrowthLength and direction alone.
    Below the arm floors -- twig forks, where no radius can be measured anyway
    -- ``default`` continues (Stage C's choice, when given), else the largest
    GrowthLength, as before.
    """
    largest = default if default in ch else max(ch, key=lambda k: (gl[k], -k))
    floor = max(opts.min_arm_length_m, opts.min_arm_fraction * tree_growth_length)
    cand = [k for k in ch if gl[k] >= floor]
    if len(cand) < 2:
        return largest, False
    known = [k for k in cand if k in measured_r]
    if len(known) >= 2:
        # (A bar above 1 -- "nothing is codominant" -- keeps the thickest.)
        bar = min(opts.fork_symmetry, 1.0) * max(measured_r[k] for k in known)
        cand = [k for k in cand if k not in measured_r or measured_r[k] >= bar]
    gl_max = max(gl[k] for k in cand)
    cand = [k for k in cand if gl[k] >= opts.fork_min_size_ratio * gl_max]
    if len(cand) == 1:
        return cand[0], False
    fork = by_id[cid].end
    axis = None if axis_base is None else fork - axis_base
    if axis is None or float(np.linalg.norm(axis)) < opts.direction_window_m:
        axis = _dir_back(cid, by_id, parent_of, opts.direction_window_m)
    axis = axis / (float(np.linalg.norm(axis)) or 1.0)
    reach = {k: float(np.dot(_leader_tip(k, kids, gl, by_id) - fork, axis)) for k in cand}
    return max(cand, key=lambda k: (reach[k], gl[k], -k)), True


def _leader_tip(k: int, kids: dict[int, list[int]], gl: dict[int, float], by_id: dict) -> np.ndarray:
    """The tip of child ``k``'s own leader: follow the largest-GrowthLength
    child to a leaf. Where a stem gets to, not which way it leaves the fork: on
    L1 Tree_1.txt the arm that reaches the top of the tree left its fork at
    cos 0.74 to the trunk, and the arm that ends 2.5 m to the side at 0.81."""
    cur = k
    while kids.get(cur):
        cur = max(kids[cur], key=lambda c: (gl[c], -c))
    return by_id[cur].end


def _walk(qsm: QSM, opts: ContinuationOptions, terminate: bool, measured_r: dict[int, float],
          keep_input_below_floor: bool = False):
    """Re-tag shoot ids + ranks from the root: at each fork the chosen
    continuation keeps the parent's shoot and rank, every other child starts a
    new shoot at rank + 1, and (``terminate``) an axis ends where
    ``_should_terminate`` fires. ``keep_input_below_floor``: at a fork below the
    arm floors keep the input's own continuation (the child sharing its
    parent's shoot) rather than the largest GrowthLength. Works on copies.
    Returns (qsm, stats)."""
    input_shoot = {c.cyl_id: c.shoot_id for c in qsm.cylinders}
    cyls = [replace(c) for c in qsm.cylinders]
    work = QSM(cylinders=cyls, shoots=qsm.shoots, units=qsm.units, meta=qsm.meta)
    by_id = {c.cyl_id: c for c in cyls}
    parent_of = {c.cyl_id: c.parent_id for c in cyls}
    kids = _children_map(work)
    gl = _growth_length(work, kids)

    # Size of the whole tree, for the relative arm floor. Sum over roots so a
    # multi-stem cloud is handled the same way.
    tree_gl = sum(gl[c.cyl_id] for c in cyls if c.parent_id == NO_PARENT)
    # Trunk radius = the thickest root cylinder (the tree's structural scale).
    trunk_r = max(
        (c.radius for c in cyls if c.parent_id == NO_PARENT), default=0.0
    )
    z0 = min((min(c.start[2], c.end[2]) for c in cyls), default=0.0)

    next_shoot = 0
    n_terminated = 0
    # Far forks of connectors merged into a fork where the axis ended: the axis
    # carried along the connector ends there too.
    forced_stop: set[int] = set()
    reasons: dict[str, int] = {}
    codominant: list[dict] = []

    roots = sorted(c.cyl_id for c in cyls if c.parent_id == NO_PARENT)
    q: deque[int] = deque()
    shoot_base: dict[int, np.ndarray] = {}  # new shoot id -> where it starts
    for r in roots:
        by_id[r].shoot_id = next_shoot
        by_id[r].rank = 0
        shoot_base[next_shoot] = by_id[r].start
        next_shoot += 1
        q.append(r)

    while q:
        cid = q.popleft()
        cur = by_id[cid]
        ch = kids.get(cid, [])
        if not ch:
            continue
        if len(ch) == 1:
            k = ch[0]
            by_id[k].shoot_id = cur.shoot_id
            by_id[k].rank = cur.rank
            q.append(k)
            continue

        connectors: dict[int, int] = {}
        if cid in forced_stop:
            stop, reason = True, "codominant"
        elif terminate:
            stop, reason, connectors = _should_terminate(
                cid, ch, by_id, kids, gl, parent_of, opts, tree_gl, trunk_r)
        else:
            stop, reason = False, ""
        forced_stop.update(connectors.values())
        if stop:
            n_terminated += 1
            reasons[reason] = reasons.get(reason, 0) + 1
            cont = None
            codom = reason == "codominant"
        else:
            default = None
            if keep_input_below_floor:
                default = next((k for k in ch if input_shoot[k] == input_shoot[cid]), None)
            cont, codom = _choose_continuation(
                cid, ch, by_id, kids, gl, parent_of, opts, tree_gl, measured_r,
                axis_base=shoot_base.get(cur.shoot_id), default=default,
            )
        if codom and cur.rank == 0 and cid not in forced_stop:
            # The trunk meets near-equal stems here: say where and what was done.
            p = by_id[cid].end
            codominant.append({
                "cyl_id": int(cid),
                "x": float(p[0]), "y": float(p[1]), "z": float(p[2]),
                "height_m": float(p[2] - z0),
                "arms": int(sum(1 for k in ch if gl[k] >= opts.fork_min_size_ratio
                                * max(gl[j] for j in ch))),
                "trunk": "ends" if cont is None else "continues",
            })

        for k in ch:
            if k == cont or k in connectors:
                by_id[k].shoot_id = cur.shoot_id
                by_id[k].rank = cur.rank
            else:
                by_id[k].shoot_id = next_shoot
                by_id[k].rank = cur.rank + 1
                shoot_base[next_shoot] = by_id[k].start
                next_shoot += 1
            q.append(k)

    shoots = _rebuild_shoots(work, kids)
    out = QSM(cylinders=cyls, shoots=shoots, units=qsm.units, meta=dict(qsm.meta))
    return out, {"n_terminated": n_terminated, "reasons": reasons, "codominant": codominant}


def choose_continuations(qsm: QSM, opts: ContinuationOptions | None = None) -> QSM:
    """Stage D2: re-choose the continuation at every fork from what the points
    carry (``_choose_continuation``), BEFORE the radius taper, so the taper runs
    along the axes that will be the shoots. Run on the Stage-D QSM: the child
    radii it compares are Stage D's measured ones (``measured_child_radii``),
    which it records in ``meta["measured_child_radius"]`` so Stage F makes the
    same choice where an axis does not end. No axis ends here, and below the
    arm floors Stage C's own choice (its ``w_*`` weights) stands."""
    opts = opts or ContinuationOptions()
    if not qsm.cylinders:
        return qsm
    measured = measured_child_radii(qsm, opts)
    out, stats = _walk(qsm, opts, terminate=False, measured_r=measured,
                       keep_input_below_floor=True)
    out.meta["measured_child_radius"] = measured
    # Stage F replaces this with its own list (where the trunk also ends);
    # with axis termination off it is the final word.
    out.meta["codominant_forks"] = stats["codominant"]
    return out


def retag_ranks(qsm: QSM, opts: ContinuationOptions | None = None) -> QSM:
    """Stage F: re-assign shoot ids + ranks, allowing an axis to TERMINATE at a
    codominant fork.

    Walks the cylinder tree from the root. When ``_should_terminate`` fires at a
    fork, EVERY child starts a new shoot at ``rank + 1``; otherwise the child
    ``_choose_continuation`` picks keeps the parent's shoot and rank -- with the
    measured child radii Stage D2 recorded, or, on a QSM that did not come
    through D2, with whatever radii this QSM's cylinders say were measured
    (none on an imported or hand-built QSM, where the choice is GrowthLength
    and direction alone). Only ``shoot_id`` / ``rank`` change -- geometry,
    radii, parent links and cylinder ids are untouched.

    ``meta["codominant_forks"]`` lists the forks on the trunk where no stem was
    clearly larger: where the trunk ENDS (a codominant termination) or
    CONTINUES along the straightest of near-equal stems, with the fork's
    position and height above the lowest cylinder.
    """
    opts = opts or ContinuationOptions()
    if not opts.enabled or not qsm.cylinders:
        return qsm

    measured = qsm.meta.get("measured_child_radius")
    if measured is None:
        measured = measured_child_radii(qsm, opts)
    out, stats = _walk(qsm, opts, terminate=True, measured_r=measured)
    out.meta.update(
        {
            "axis_termination": True,
            "n_axes_terminated": stats["n_terminated"],
            "termination_reasons": stats["reasons"],
            "fork_symmetry": opts.fork_symmetry,
            "n_shoots": len(out.shoots),
            "max_rank": max((s.rank for s in out.shoots), default=0),
            "codominant_forks": stats["codominant"],
        }
    )
    return out
