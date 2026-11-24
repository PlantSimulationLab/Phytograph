"""Stage C: segment tree, GrowthLength, axis continuation, and SHOOT RANK.

This is the headline stage. It turns the rooted skeleton graph (nodes + parent
links) into a QSM whose cylinders are grouped into **continuous shoots**, each
classified by **shoot rank** (trunk = 0, scaffolds = 1, ...).

Algorithm (verified against TreeQSM / aRchi / SimpleForest -- findings.md Phase 6):
  1. Collapse the node tree into SEGMENTS = maximal chains of degree-2 nodes
     between forks (or between a fork and a leaf / the root).
  2. Compute GrowthLength per segment = its own length + the GrowthLength of all
     segments it supports (cumulative distal length). One post-order pass.
  3. At each fork, the CONTINUATION child = arg max of a weighted score:
        w_L * norm(GrowthLength) + w_A * norm(CSA) + w_theta * norm(cos angle)
     Defaults (1, 0, 0) reproduce aRchi/SimpleForest (largest-subtree rule).
     The continuation child inherits the parent segment's shoot + rank; every
     other child starts a NEW shoot at rank + 1.
  4. A SHOOT = a maximal chain of continuation-linked segments.
  5. rank = number of forks between the base and the shoot's first segment
     (trunk = 0). Equivalent to TreeQSM's extension-based BranchOrder.

Emits a ``QSM``. Cylinders are the skeleton edges (one cylinder per node->parent
edge); radius is a provisional estimate here (point-count proxy) and is replaced
by the real fit in Phase D. The TOPOLOGY and SHOOT/RANK assignment are final.

Deterministic: post-order traversal, arg-max with lowest-index tie-break.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .model import NO_PARENT, QSM, Cylinder, Shoot
from .skeleton import SkeletonGraph


@dataclass
class SegmentOptions:
    # Continuation-score weights: subtree GrowthLength, cross-sectional area,
    # colinearity. (1,0,0) = pure largest-subtree (aRchi/SimpleForest default).
    w_growthlength: float = 1.0
    w_area: float = 0.0
    w_colinear: float = 0.0
    # COLINEARITY GATE for axis continuation (DISABLED by default, = 0.0). When
    # > 0, a child may only CONTINUE the parent's axis (keep its rank+shoot) if it
    # is at least this colinear (cos) with the parent; if NO child clears the gate
    # the parent axis TERMINATES and all children become rank+1 laterals.
    #
    # This was added to match the PyHelios GT's short determinate TRUNK (which ends
    # in a whorl of scaffolds), and on GT geometry it separates continuation (cos
    # ~0.99) from laterals (cos <=0.89) cleanly. BUT on the RECONSTRUCTED skeleton
    # the separation collapses (true continuations dip to cos ~0.73 from level-set
    # noise, and the skeleton merges the whorl into an ordinary 2-way fork), so the
    # gate wrongly terminates real scaffolds -- rank-1 recall fell to 0.17-0.33.
    #
    # SUPERSEDED, and worth reading before re-enabling this: the trunk-into-scaffold
    # over-extension is now FIXED, but in ``qsm/continuation.py`` (Stage F) rather
    # than here. The reason this gate could not do it is that an ABSOLUTE angle to
    # the parent is fragile on a smoothed skeleton, while a SIBLING-to-sibling
    # radius comparison at the same junction is relative and largely cancels that
    # noise -- and it needs the Stage-E CORRECTED radii, which do not exist yet at
    # this point in the pipeline (measured at the redbud's true fork: symmetry 0.50
    # provisional / 0.39 raw-fit / 0.90 corrected). So this gate stays OFF and
    # Stage C keeps pure largest-GrowthLength continuation; termination is decided
    # after radius correction, where the evidence is good enough to decide it.
    continuation_min_colinear: float = 0.0
    # Provisional radius from node point-count: r = clip(k * sqrt(count), ...).
    # Only used until Phase D fits real radii; topology/rank don't depend on it
    # unless w_area > 0.
    prov_radius_scale: float = 0.0015
    prov_radius_min: float = 0.002
    prov_radius_max: float = 0.10
    # Prune spurious short branches: a non-continuation LEAF segment whose
    # GrowthLength is below this absolute length (m) is a skeleton-fragmentation
    # artifact (a few level-set noise nodes), not a real branch, so it is removed
    # entirely -- eliminating the spurious fork/shoot without distorting the parent
    # axis. Only short *leaf* fragments are pruned (a short internal segment that
    # carries a sub-branch is kept), and the continuation child at a fork is never
    # pruned, so no real branch or trunk wood is lost. 0 disables. 0.10 m balances
    # removing spurious forks against retaining short real sub-branches (verified
    # on Layer-1 trees; Layer-2 PyHelios scans may warrant retuning once available).
    min_branch_growth_length: float = 0.10


@dataclass
class _Segment:
    seg_id: int
    node_ids: list[int]  # ordered base->tip (parent end first)
    parent_seg: int = NO_PARENT
    children: list[int] = field(default_factory=list)  # child segment ids
    length: float = 0.0
    growth_length: float = 0.0
    shoot_id: int = NO_PARENT
    rank: int = -1


def build_segments(graph: SkeletonGraph) -> list[_Segment]:
    """Collapse the node tree into segments between forks. Returns segments with
    parent/child links (no shoot/rank yet)."""
    if len(graph) == 0:
        return []
    children = graph.children_of()
    parent = graph.parent

    # Fork nodes (>=2 children) and the root start new segments; degree-2 nodes
    # continue the current segment.
    is_break = np.zeros(len(graph), dtype=bool)
    is_break[graph.root] = True
    for n, kids in children.items():
        if len(kids) >= 2:
            for c in kids:
                is_break[c] = True  # each child of a fork starts a new segment

    # Build a segment starting at each break node, walking down through degree-2
    # nodes until the next break or a leaf.
    node_to_seg: dict[int, int] = {}
    segments: list[_Segment] = []
    # Deterministic order: by node id.
    break_nodes = [graph.root] + sorted(
        n for n in range(len(graph)) if is_break[n] and n != graph.root
    )
    for bn in break_nodes:
        if bn in node_to_seg:
            continue
        chain = [bn]
        node_to_seg[bn] = len(segments)
        cur = bn
        while True:
            kids = children[cur]
            if len(kids) != 1:
                break  # fork or leaf ends the segment
            nxt = kids[0]
            if is_break[nxt]:
                break
            chain.append(nxt)
            node_to_seg[nxt] = len(segments)
            cur = nxt
        seg = _Segment(seg_id=len(segments), node_ids=chain)
        # length along the chain + the edge from the chain's first node to its
        # parent node (so segments meet end-to-end).
        L = 0.0
        for a, b in zip(chain[:-1], chain[1:]):
            L += float(np.linalg.norm(graph.nodes[a] - graph.nodes[b]))
        seg.length = L
        segments.append(seg)

    # Link parent/child: a segment's parent is the segment containing the parent
    # node of its first node.
    for seg in segments:
        first = seg.node_ids[0]
        p = int(parent[first])
        if p >= 0 and p in node_to_seg:
            seg.parent_seg = node_to_seg[p]
            # include the connecting edge length (parent node -> first node)
            seg.length += float(np.linalg.norm(graph.nodes[p] - graph.nodes[first]))
            segments[seg.parent_seg].children.append(seg.seg_id)
    return segments


def _compute_growth_length(segments: list[_Segment]) -> None:
    """GrowthLength = segment length + sum of children's GrowthLength. Post-order
    (process children before parents) via reverse topological order."""
    # Topological order from root: BFS, then process in reverse.
    order: list[int] = []
    roots = [s.seg_id for s in segments if s.parent_seg == NO_PARENT]
    stack = list(roots)
    while stack:
        sid = stack.pop()
        order.append(sid)
        stack.extend(segments[sid].children)
    for sid in reversed(order):
        seg = segments[sid]
        seg.growth_length = seg.length + sum(
            segments[c].growth_length for c in seg.children
        )


def _prune_short_branches(
    segments: list[_Segment], min_growth_length: float
) -> list[_Segment]:
    """Remove spurious short LEAF segments (GrowthLength < threshold) that hang off
    a fork. At a fork, a non-continuation child that is itself a leaf (no live
    children of its own) and whose GrowthLength is below the threshold is a
    skeleton-fragmentation artifact -- a handful of level-set noise nodes -- so it
    is removed entirely, eliminating the spurious fork without distorting the
    parent axis.

    Deliberately conservative: only LEAF fragments are pruned (a short internal
    segment that supports a sub-branch is kept, since dropping it would orphan real
    wood), and the largest-GrowthLength child at each fork (the continuation) is
    never pruned, so the trunk and all real branches are preserved. The loop
    repeats until no more fragments qualify (a fork can become a leaf once its
    spurious sibling is gone). Re-indexes segments.
    """
    # Map id -> segment for mutation, then rebuild.
    by_id = {s.seg_id: s for s in segments}
    alive = {s.seg_id: True for s in segments}

    changed = True
    while changed:
        changed = False
        for seg in segments:
            if not alive[seg.seg_id]:
                continue
            live_children = [c for c in seg.children if alive[c]]
            if len(live_children) < 2:
                continue
            # Keep the largest-GrowthLength child (the continuation); consider
            # pruning the others if short AND they are leaves (no live children).
            order = sorted(live_children, key=lambda c: by_id[c].growth_length, reverse=True)
            for c in order[1:]:
                child = by_id[c]
                child_live_kids = [k for k in child.children if alive[k]]
                if child.growth_length < min_growth_length and not child_live_kids:
                    # Drop the short spurious leaf child (a few-node level-set
                    # fragment). It is removed entirely -- its handful of nodes
                    # are skeleton noise, not a real branch, so removing it
                    # eliminates the spurious fork without distorting the parent
                    # axis. (Real branches exceed the threshold and survive.)
                    alive[c] = False
                    seg.children = [x for x in seg.children if x != c]
                    changed = True

    survivors = [s for s in segments if alive[s.seg_id]]
    # Re-index and remap parent/child ids.
    remap = {s.seg_id: i for i, s in enumerate(survivors)}
    new_segs: list[_Segment] = []
    for i, s in enumerate(survivors):
        new_segs.append(
            _Segment(
                seg_id=i,
                node_ids=s.node_ids,
                parent_seg=remap.get(s.parent_seg, NO_PARENT) if s.parent_seg != NO_PARENT else NO_PARENT,
                children=[remap[c] for c in s.children if c in remap],
                length=s.length,
                growth_length=s.growth_length,
            )
        )
    return new_segs


def _seg_direction(seg: _Segment, graph: SkeletonGraph) -> np.ndarray:
    """Unit direction of a segment (first->last node)."""
    a = graph.nodes[seg.node_ids[0]]
    b = graph.nodes[seg.node_ids[-1]]
    v = b - a
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


def _assign_shoots_and_ranks(
    segments: list[_Segment],
    graph: SkeletonGraph,
    opts: SegmentOptions,
    prov_radius: dict[int, float],
) -> None:
    """At each fork pick the continuation child -- the best-scoring child that also
    clears the colinearity gate (its axis genuinely continues the parent's). The
    continuation keeps the parent's shoot+rank; every other child starts a new
    shoot at rank+1. If NO child clears the gate the parent axis terminates and ALL
    children become rank+1 laterals (a determinate whorl). Assign shoot ids."""
    next_shoot = 0

    def norm(vals: list[float]) -> list[float]:
        m = max(vals) if vals else 0.0
        return [v / m if m > 0 else 0.0 for v in vals]

    # Process from root outward (BFS) so parents get shoot/rank before children.
    roots = [s.seg_id for s in segments if s.parent_seg == NO_PARENT]
    from collections import deque

    q = deque()
    for r in roots:
        segments[r].shoot_id = next_shoot
        segments[r].rank = 0
        next_shoot += 1
        q.append(r)

    while q:
        sid = q.popleft()
        seg = segments[sid]
        kids = seg.children
        if not kids:
            continue
        if len(kids) == 1:
            # straight continuation, same shoot+rank
            c = kids[0]
            segments[c].shoot_id = seg.shoot_id
            segments[c].rank = seg.rank
            q.append(c)
            continue

        # Fork: score each child, pick the continuation.
        gl = [segments[c].growth_length for c in kids]
        area = [np.pi * prov_radius.get(c, 0.0) ** 2 for c in kids]
        parent_dir = _seg_direction(seg, graph)
        colin = [
            float(np.clip(np.dot(parent_dir, _seg_direction(segments[c], graph)), -1, 1))
            for c in kids
        ]
        gl_n, area_n, col_n = norm(gl), norm(area), norm(colin)
        scores = [
            opts.w_growthlength * gl_n[i]
            + opts.w_area * area_n[i]
            + opts.w_colinear * col_n[i]
            for i in range(len(kids))
        ]
        # Colinearity gate: when enabled (>0), only children whose axis actually
        # continues the parent's may inherit its rank; if none qualifies the axis
        # TERMINATES (a determinate whorl) and ALL children become rank+1 laterals.
        # When disabled (<=0, the default) every child is eligible -- pure
        # score-based continuation, so there is always a continuation.
        # A zero-length segment (the root node alone, when the root is itself a
        # fork) has no direction to be colinear with, so the gate would end an
        # axis that never started and leave the trunk with no cylinder: the
        # root always continues.
        if opts.continuation_min_colinear > 0.0 and seg.length > 0.0:
            eligible = [
                i for i in range(len(kids))
                if colin[i] >= opts.continuation_min_colinear
            ]
        else:
            eligible = list(range(len(kids)))
        # arg max with lowest-index (== lowest seg id, deterministic) tie-break,
        # restricted to gate-eligible children. best = -1 => no continuation.
        best = (
            max(eligible, key=lambda i: (scores[i], -kids[i])) if eligible else -1
        )

        for i, c in enumerate(kids):
            if i == best:
                segments[c].shoot_id = seg.shoot_id  # continuation
                segments[c].rank = seg.rank
            else:
                segments[c].shoot_id = next_shoot
                segments[c].rank = seg.rank + 1
                next_shoot += 1
            q.append(c)


def segments_to_qsm(
    graph: SkeletonGraph, opts: SegmentOptions | None = None
) -> QSM:
    """Full Stage C: skeleton graph -> QSM with shoots + ranks.

    Cylinders are the per-edge segments of the skeleton; radius is provisional
    (Phase D replaces it). Topology and shoot/rank are final.
    """
    opts = opts or SegmentOptions()
    if len(graph) == 0:
        return QSM(meta={"empty": True})

    # Provisional per-node radius from point count (sqrt scaling).
    prov_node_r = {
        i: float(
            np.clip(
                opts.prov_radius_scale * np.sqrt(max(graph.point_count[i], 1)),
                opts.prov_radius_min,
                opts.prov_radius_max,
            )
        )
        for i in range(len(graph))
    }

    segments = build_segments(graph)
    _compute_growth_length(segments)
    if opts.min_branch_growth_length > 0:
        segments = _prune_short_branches(segments, opts.min_branch_growth_length)
        _compute_growth_length(segments)

    # Provisional per-segment radius (mean of its node radii) for the area term.
    prov_seg_r = {
        s.seg_id: float(np.mean([prov_node_r[n] for n in s.node_ids]))
        for s in segments
    }
    _assign_shoots_and_ranks(segments, graph, opts, prov_seg_r)

    # Build the QSM: one cylinder per skeleton edge, tagged with its segment's
    # shoot + rank. Cylinder parent = the cylinder of the previous edge.
    cylinders: list[Cylinder] = []
    node_pair_to_cyl: dict[tuple[int, int], int] = {}
    next_cid = 0

    # ONE ROOT. The skeleton has one root node, but when that node is itself a
    # fork -- stems that divide within the first level set above the lowest
    # points (a trunk cut right at its division, a multi-stemmed shrub) -- the
    # root segment is that single node and has no edge, so no cylinder. Its
    # children's first cylinders then had no parent cylinder, and each became a
    # parentless chain: one rank-0 "trunk" per stem. Instead the CONTINUATION
    # child (the largest GrowthLength, chosen above exactly as at any fork) is
    # emitted first, its first cylinder (root node -> its first node) is the
    # trunk's base, and every other child of the root hangs from that cylinder as
    # an order-1 shoot -- the way the QSM already represents a fork higher up.
    #
    # "Near the base" is therefore not a new threshold: a basal stem is a child
    # of the root node, i.e. a stem that separates within one level-set bin
    # (SkeletonOptions.bin_width, 6x the point spacing by default) of geodesic
    # distance from the root set (the points within root_height of the lowest
    # point of the main component), or a base-level component the skeleton
    # reconnected to the root. A stem that separates higher already hangs from a
    # trunk cylinder. Pieces the neighbor graph could not reach from the root set
    # have no skeleton nodes at all (see SkeletonGraph.meta "unreached_*").
    root_segs = [s.seg_id for s in segments if s.parent_seg == NO_PARENT]
    if len(root_segs) != 1:
        raise ValueError(f"segment tree has {len(root_segs)} roots; expected 1")
    root_seg = segments[root_segs[0]]
    edgeless_root = len(root_seg.node_ids) == 1
    basal_stems_joined = len(root_seg.children) - 1 if edgeless_root and root_seg.children else 0

    # Order segments base->tip so parent cylinders exist before children.
    seg_order: list[int] = []
    from collections import deque

    q = deque(root_segs)
    while q:
        sid = q.popleft()
        seg_order.append(sid)
        kids = segments[sid].children
        if sid == root_seg.seg_id and edgeless_root:
            # The root continuation first, so it owns the trunk-base cylinder.
            # Only here: reordering anywhere else would renumber the cylinders
            # of QSMs that were already single-rooted.
            kids = sorted(kids, key=lambda c: segments[c].shoot_id != root_seg.shoot_id)
        q.extend(kids)

    # Map: the cylinder a child segment's first cylinder hangs from -- the
    # segment's last cylinder (its tip), or, for a root segment with no edge of
    # its own, the first cylinder emitted after it (the continuation's base).
    seg_last_cyl: dict[int, int] = {}

    for sid in seg_order:
        seg = segments[sid]
        # The parent cylinder for this segment's first edge: the parent segment's
        # last cylinder (its tip), or NO_PARENT for the root segment.
        if seg.parent_seg != NO_PARENT and seg.parent_seg in seg_last_cyl:
            parent_cyl = seg_last_cyl[seg.parent_seg]
            parent_node = segments[seg.parent_seg].node_ids[-1]
        else:
            parent_cyl = NO_PARENT
            parent_node = NO_PARENT

        # Walk this segment's nodes, plus the connecting edge from the parent
        # node to the first node (so cylinders are continuous across forks).
        chain = seg.node_ids
        if parent_node != NO_PARENT:
            edge_nodes = [parent_node] + chain
        else:
            edge_nodes = chain

        prev_cyl = parent_cyl
        first_cyl = NO_PARENT
        for a, b in zip(edge_nodes[:-1], edge_nodes[1:]):
            start = graph.nodes[a]
            end = graph.nodes[b]
            if float(np.linalg.norm(end - start)) <= 0:
                continue
            r = prov_seg_r[sid]
            cyl = Cylinder(
                cyl_id=next_cid, start=start, end=end, radius=r,
                parent_id=prev_cyl, shoot_id=seg.shoot_id, rank=seg.rank,
            )
            cylinders.append(cyl)
            node_pair_to_cyl[(a, b)] = next_cid
            if first_cyl == NO_PARENT:
                first_cyl = next_cid
            prev_cyl = next_cid
            next_cid += 1
        seg_last_cyl[sid] = prev_cyl
        # The first cylinder emitted under an edgeless root is the trunk base:
        # the root's other children (the basal stems) hang from it.
        if (seg.parent_seg != NO_PARENT and first_cyl != NO_PARENT
                and seg_last_cyl.get(seg.parent_seg) == NO_PARENT):
            seg_last_cyl[seg.parent_seg] = first_cyl

    roots = [c.cyl_id for c in cylinders if c.parent_id == NO_PARENT]
    if cylinders and len(roots) != 1:
        raise ValueError(f"Stage C emitted {len(roots)} root cylinders; expected 1")

    # The skeleton lists only its largest unreached fragments, so the count is
    # exact whenever fewer than that many reach the floor (always, in practice).
    floor = opts.min_branch_growth_length
    dropped = [f for f in graph.meta.get("unreached_fragments", []) if f["extent_m"] >= floor]

    # Build Shoot records.
    shoot_ids = sorted({s.shoot_id for s in segments if s.shoot_id != NO_PARENT})
    shoots: list[Shoot] = []
    seg_by_shoot: dict[int, list[_Segment]] = {sid: [] for sid in shoot_ids}
    for s in segments:
        if s.shoot_id in seg_by_shoot:
            seg_by_shoot[s.shoot_id].append(s)

    cyl_by_shoot: dict[int, list[int]] = {sid: [] for sid in shoot_ids}
    for c in cylinders:
        if c.shoot_id in cyl_by_shoot:
            cyl_by_shoot[c.shoot_id].append(c.cyl_id)

    # Parent shoot + attach cylinder for each shoot.
    for sid in shoot_ids:
        segs = seg_by_shoot[sid]
        rank = segs[0].rank
        # The shoot's parent shoot = the shoot of the parent segment of this
        # shoot's base segment (the first segment whose parent is in another shoot).
        parent_shoot = NO_PARENT
        parent_cyl = NO_PARENT
        for s in segs:
            if s.parent_seg != NO_PARENT and segments[s.parent_seg].shoot_id != sid:
                parent_shoot = segments[s.parent_seg].shoot_id
                parent_cyl = seg_last_cyl.get(s.parent_seg, NO_PARENT)
                break
        shoots.append(
            Shoot(
                shoot_id=sid, rank=rank, cylinder_ids=cyl_by_shoot[sid],
                parent_shoot_id=parent_shoot, parent_cyl_id=parent_cyl,
            )
        )

    # child_shoot_ids
    by_id = {s.shoot_id: s for s in shoots}
    for s in shoots:
        if s.parent_shoot_id in by_id:
            by_id[s.parent_shoot_id].child_shoot_ids.append(s.shoot_id)

    return QSM(
        cylinders=cylinders,
        shoots=shoots,
        units="meters",
        meta={
            "stage": "segments",
            "n_segments": len(segments),
            "n_shoots": len(shoots),
            "max_rank": max((s.rank for s in shoots), default=0),
            "provisional_radius": True,
            # Stems the root node forked into, beyond the trunk, now order-1
            # shoots off the trunk-base cylinder (see ONE ROOT above).
            "basal_stems_joined": basal_stems_joined,
            # What the skeleton could not reach from the root set and so left
            # out of the model. A FRAGMENT counts as dropped wood when it is at
            # least min_branch_growth_length across -- the length below which
            # this stage prunes a branch as skeleton noise -- so stray points
            # and specks are not reported as missing branches.
            "unreached_points": int(graph.meta.get("unreachable_points", 0)),
            "fragments_dropped": len(dropped),
            "fragment_points_dropped": int(sum(f["points"] for f in dropped)),
            "largest_fragment_m": float(max((f["extent_m"] for f in dropped), default=0.0)),
        },
    )
