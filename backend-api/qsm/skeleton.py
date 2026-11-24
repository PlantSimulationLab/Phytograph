"""Stage B: deterministic geodesic level-set skeleton.

Evolves the existing BFS skeleton (Li et al. 2017) into the cleaner
Verroust-Lazarus / Xu geodesic level-set form, which is fully deterministic and
bridges occlusion gaps:

  1. build a kNN/radius neighbor graph (cKDTree) with Euclidean edge weights;
  2. pick a root at the tree base: the lowest points of the LARGEST connected
     component (never the global minimum -- a stray patch of unremoved ground
     below the tree would otherwise become the root and wall the tree off);
  3. TRUE geodesic distance from the root via scipy.sparse.csgraph.dijkstra
     (not hop count);
  4. bin points into level sets by geodesic distance (width = bin_width);
  5. connected components within each level set => one skeleton node per
     component (centroid); a level with >1 component marks a bifurcation;
  6. connect a node to the adjacent-lower-level node it is graph-adjacent to
     => a rooted tree (acyclic by construction; parent is always lower geodesic);
  7. reconnect components the graph left orphaned (occlusion gaps) to the
     nearest lower-level node within a gap tolerance.

Output is a ``SkeletonGraph``: node positions + parent links, rooted at the base.
Deterministic: cKDTree + csgraph + fixed binning + lowest-index tie-breaking; no
RNG, no iterative non-convex optimization.

All distances meters.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components, dijkstra
from scipy.spatial import cKDTree


@dataclass
class SkeletonOptions:
    # Neighbor graph: connect points within this radius (auto from density if None).
    graph_radius: float | None = None
    max_neighbors: int = 30
    # Root: points within this height of the minimum z are the root set.
    root_height: float = 0.05
    # Level-set bin width along geodesic distance (auto from density if None).
    bin_width: float | None = None
    # Minimum points for a level-set component to become a node (noise guard).
    min_component_size: int = 3
    # Prune dead-end spurs (leaf chains) shorter than this many nodes -- removes
    # transient small fragments that create spurious forks. 0 disables.
    min_spur_nodes: int = 2
    # Laplacian smoothing passes on node positions (reduces centroid zigzag that
    # inflates centerline arc length). Forks/root are pinned. 0 disables.
    smooth_iterations: int = 5
    smooth_alpha: float = 0.5
    # Reconnect orphaned components within this multiple of bin_width.
    gap_tolerance_bins: float = 3.0
    # Bridge disconnected graph components (occlusion gaps) up to this length
    # (auto: 15x density if None) so the geodesic field reaches the crown.
    bridge_max: float | None = None
    # Join same-level nodes that are arcs of ONE ring (a thick stem's bark ring
    # split by occlusion gaps), judged by the standard Stage D holds a circle fit
    # to (see _merge_ring_arcs). False reproduces the earlier skeleton.
    ring_merge: bool = True


@dataclass
class SkeletonGraph:
    """A rooted skeleton: nodes (3D positions) with parent links.

    ``parent[i]`` is the index of node i's parent, or -1 for the root. ``level[i]``
    is the geodesic level-set index of node i. ``point_count[i]`` is how many
    cloud points the node's component contained (a density proxy used later for
    GrowthLength-style decisions and radius seeding).

    ``node_of_point`` and ``point_geodesic`` are the per-input-point connectivity
    fields (both length N = the input cloud, or None for degenerate/fallback
    builds). ``node_of_point[p]`` is the final node index point p was assigned to,
    or -1 if p was unreachable from the root (occlusion island below the bridge
    limit) OR fell on a node that was later pruned as a short spur. ``-1`` points
    therefore have no skeleton membership and callers should fall back to a
    point-wise decision for them. ``point_geodesic[p]`` is the true geodesic
    distance from the root set (``inf`` for unreachable points). These are
    populated for the connectivity-based wood/leaf segmenter; QSM build ignores
    them, so they are purely additive.
    """

    nodes: np.ndarray  # (K, 3)
    parent: np.ndarray  # (K,) int, -1 for root
    level: np.ndarray  # (K,) int level-set index
    point_count: np.ndarray  # (K,) int
    root: int = 0
    meta: dict = field(default_factory=dict)
    node_of_point: np.ndarray | None = None  # (N,) int, -1 = unreached/pruned
    point_geodesic: np.ndarray | None = None  # (N,) float, inf = unreachable

    def __len__(self) -> int:
        return int(self.nodes.shape[0])

    def edges(self) -> list[tuple[int, int]]:
        """(parent, child) pairs."""
        return [(int(p), i) for i, p in enumerate(self.parent) if p >= 0]

    def children_of(self) -> dict[int, list[int]]:
        out: dict[int, list[int]] = {i: [] for i in range(len(self))}
        for i, p in enumerate(self.parent):
            if p >= 0:
                out[int(p)].append(i)
        return out

    def is_acyclic_single_root(self) -> bool:
        """True when `parent` is one rooted tree: exactly one root, no cycles,
        and every node reachable from that root.

        Vectorized pointer doubling, O(K log depth), not the obvious
        walk-every-node-to-root. That walk is O(K x depth) with a Python `set`
        and an `int()` box per step, and a QSM skeleton is chain-like by
        construction (a trunk spine), so depth scales with K: measured 56.8s on
        a real 57,863-node skeleton with a 30%-of-K spine. It ran unconditionally
        under `assert` on every /api/qsm/build -- and nothing in the build passes
        `-O`, so it shipped.

        Method: repeatedly replace each node's pointer with its grandparent
        (root = self-pointer). After ceil(log2(K)) rounds every node in a tree
        reaches the root; any node still not at a root is on a cycle, because
        only a cycle can survive unbounded doubling.
        """
        n = len(self)
        if n == 0:
            return False
        parent = np.asarray(self.parent, dtype=np.int64)
        if int(np.count_nonzero(parent < 0)) != 1:
            return False
        # Out-of-range pointers are corruption, not merely a cycle.
        finite = parent >= 0
        if finite.any() and int(parent[finite].max()) >= n:
            return False
        # A self-parent is a 1-cycle. The final all-reached-the-root test already
        # rejects it (such a node never moves), so this is a redundant fast path
        # kept for explicitness, not a correctness requirement.
        idx = np.arange(n, dtype=np.int64)
        if np.any(finite & (parent == idx)):
            return False
        ptr = np.where(finite, parent, idx)          # roots point at themselves
        for _ in range(max(1, int(n).bit_length())):
            nxt = ptr[ptr]
            if np.array_equal(nxt, ptr):
                break
            ptr = nxt
        # Every node must have landed on THE root (the sole negative-parent node).
        return bool(np.all(ptr == int(idx[~finite][0])))


def _density(points: np.ndarray, sample: int = 2000) -> float:
    n = len(points)
    if n < 2:
        return 0.01
    idx = np.linspace(0, n - 1, min(sample, n)).astype(np.int64)
    tree = cKDTree(points)
    d, _ = tree.query(points[idx], k=2)
    nn = d[:, 1]
    nn = nn[nn > 0]
    return float(np.median(nn)) if nn.size else 0.01


def _build_graph(points: np.ndarray, radius: float, max_neighbors: int, bridge_max: float):
    """Symmetric radius graph as a sparse weighted adjacency (Euclidean weights).

    To survive occlusion gaps (which would otherwise leave the crown unreachable
    from the root), if the radius graph has multiple connected components we add
    bridge edges between the closest points of distinct components, up to
    ``bridge_max`` length. This keeps the geodesic field defined across gaps
    while never bridging genuinely far-apart debris. Deterministic.
    """
    tree = cKDTree(points)
    pairs = tree.query_pairs(radius, output_type="ndarray")
    n = len(points)
    if len(pairs) == 0:
        return coo_matrix((n, n)).tocsr(), tree, pairs

    w = np.linalg.norm(points[pairs[:, 0]] - points[pairs[:, 1]], axis=1)
    rows_a, cols_a = pairs[:, 0], pairs[:, 1]
    bridges = _bridge_components(points, pairs, n, bridge_max)
    if bridges:
        # Arrays end to end: round-tripping tens of millions of pair indices
        # through Python lists cost seconds on a 1 M-point cloud.
        b = np.asarray(bridges, dtype=np.float64)
        rows_a = np.concatenate([rows_a, b[:, 0].astype(rows_a.dtype)])
        cols_a = np.concatenate([cols_a, b[:, 1].astype(cols_a.dtype)])
        w = np.concatenate([w, b[:, 2]])
    adj = coo_matrix(
        (np.concatenate([w, w]),
         (np.concatenate([rows_a, cols_a]), np.concatenate([cols_a, rows_a]))),
        shape=(n, n),
    ).tocsr()
    all_pairs = np.column_stack([rows_a, cols_a])
    return adj, tree, all_pairs


def _bridge_components(points, pairs, n, bridge_max):
    """Return bridge edges (i, j, dist) connecting distinct components of the
    radius graph, growing the LARGEST component by repeatedly adding the single
    globally-nearest other-component point to it (a Prim-style star rooted at the
    largest component), stopping when the nearest remaining gap exceeds
    ``bridge_max``. Deterministic (lowest-index tie-breaking).

    This is the near-linear reformulation of the original O(components x N) loop
    (which rebuilt a KD-tree over the main component every iteration). On a dense
    leaf-on cloud the radius graph fragments into thousands of foliage islands and
    the old loop became quadratic (~minutes); here every candidate bridge edge --
    every inter-component point pair within ``bridge_max`` -- is enumerated ONCE
    by KD-tree pair queries within ``bridge_max`` (any bridge the greedy could add
    is <= bridge_max, so none are missed), then a bounded Prim grows the main
    component over the candidate graph. Same greedy choice as before, same
    determinism, no per-iteration KD-tree rebuilds.
    """
    import heapq

    data = np.ones(len(pairs), dtype=np.int8)
    adj = coo_matrix((data, (pairs[:, 0], pairs[:, 1])), shape=(n, n))
    ncomp, labels = connected_components(adj, directed=False)
    if ncomp <= 1:
        return []

    counts = np.bincount(labels, minlength=ncomp)
    main = int(np.argmax(counts))

    # Every inter-component point pair within bridge_max = the full candidate set.
    # No such pair has both ends in the main component, so enumerate only pairs
    # with an end outside it: rest x rest (then drop same-component pairs) and
    # rest x main (all cross). One query_pairs over the whole cloud produced the
    # same set by way of every pair INSIDE the main component -- on a dense trunk
    # surface ~110 M of the ~113 M pairs, 1.8 GB and ~4 s, to keep ~1.7 M.
    rest = np.flatnonzero(labels != main)
    core = np.flatnonzero(labels == main)
    rest_tree = cKDTree(points[rest])
    rr = rest_tree.query_pairs(bridge_max, output_type="ndarray")
    a1, b1 = rest[rr[:, 0]], rest[rr[:, 1]]
    keep = labels[a1] != labels[b1]
    rc = rest_tree.sparse_distance_matrix(cKDTree(points[core]), bridge_max,
                                          output_type="ndarray")
    a = np.concatenate([a1[keep], rest[rc["i"]]])
    b = np.concatenate([b1[keep], core[rc["j"]]])
    if len(a) == 0:
        return []
    # Recomputed rather than taken from the tree, so the heap compares exactly
    # the floats it always has (ties are broken on them).
    cd = np.linalg.norm(points[a] - points[b], axis=1)

    # Per-component adjacency: comp -> (dist, point_in_comp, point_in_other_comp,
    # other_comp) edges, both directions of each, ordered as the heap orders
    # them. Kept as arrays grouped by component, and a component's edges become
    # Python tuples only when Prim reaches it: the old loop built a tuple per
    # direction of every cross-component candidate (3.4 M on a leaf-on 1 M-point
    # tree with ~365 k components) although Prim typically reaches a handful.
    # Heap contents per reached component are exactly as before, so the bridges
    # (ties included) are unchanged.
    src = np.concatenate([labels[a], labels[b]])
    order = np.argsort(src, kind="stable")
    src = src[order]
    dst = np.concatenate([labels[b], labels[a]])[order]
    p = np.concatenate([a, b])[order]
    q = np.concatenate([b, a])[order]
    dd = np.concatenate([cd, cd])[order]
    comp_ids = np.arange(ncomp)
    starts = np.searchsorted(src, comp_ids, side="left")
    ends = np.searchsorted(src, comp_ids, side="right")

    def edges_of(c: int):
        lo, hi = starts[c], ends[c]
        return zip(dd[lo:hi].tolist(), p[lo:hi].tolist(),
                   q[lo:hi].tolist(), dst[lo:hi].tolist())

    # Prim from the largest component: a min-heap of candidate bridges out of the
    # current merged super-component. Pop the globally nearest; if it reaches a new
    # component, accept the bridge (deterministic: ties broken by (dist, i, j) via
    # the heap tuple) and push that component's outgoing edges.
    # connected_components labels are contiguous in [0, ncomp).
    merged = np.zeros(ncomp, dtype=bool)
    merged[main] = True

    heap: list[tuple[float, int, int, int]] = []
    for dist, i, j, oc in edges_of(main):
        heapq.heappush(heap, (dist, i, j, oc))

    bridges: list[tuple[int, int, float]] = []
    while heap:
        dist, i, j, oc = heapq.heappop(heap)
        if dist > bridge_max:
            break  # nearest remaining gap too large -> stop (real debris)
        if merged[oc]:
            continue  # that component already attached
        bridges.append((i, j, float(dist)))
        merged[oc] = True
        for d2, p2, q2, oc2 in edges_of(oc):
            if not merged[oc2]:
                heapq.heappush(heap, (d2, p2, q2, oc2))
    return bridges


def _component_adjacency(
    labels_per_point: np.ndarray, node_of_point: np.ndarray, pairs: np.ndarray, n_nodes: int
) -> set[tuple[int, int]]:
    """Which skeleton nodes are graph-adjacent (some cloud edge crosses between
    their components)."""
    adj: set[tuple[int, int]] = set()
    if len(pairs) == 0:
        return adj
    a = node_of_point[pairs[:, 0]]
    b = node_of_point[pairs[:, 1]]
    mask = (a >= 0) & (b >= 0) & (a != b)
    for x, y in zip(a[mask], b[mask]):
        lo, hi = (int(x), int(y)) if x < y else (int(y), int(x))
        adj.add((lo, hi))
    return adj


def extract_skeleton(points: np.ndarray, opts: SkeletonOptions | None = None) -> SkeletonGraph:
    """Extract a rooted geodesic level-set skeleton from a (preprocessed) cloud."""
    opts = opts or SkeletonOptions()
    points = np.asarray(points, dtype=np.float64)
    n = len(points)
    if n < 2:
        return SkeletonGraph(
            nodes=points.reshape(-1, 3).copy(),
            parent=np.full(max(n, 0), -1, dtype=np.int64),
            level=np.zeros(n, dtype=np.int64),
            point_count=np.ones(n, dtype=np.int64),
            meta={"degenerate": True},
        )

    density = _density(points)
    # Graph radius must reliably connect the tubular surface AND bridge axial
    # spacing; 2.5x density fragments the graph (Dijkstra can't reach the crown).
    # 4x density gives a single connected component on test trees -- use it as the
    # floor. (Verified empirically: 2.5x -> ~300 components, 4x -> 1 component.)
    radius = opts.graph_radius if opts.graph_radius is not None else 4.0 * density
    # Level-set bin width: a few graph-radii so each level spans a short tube
    # section but stays wider than the local spacing.
    bin_width = opts.bin_width if opts.bin_width is not None else 6.0 * density

    bridge_max = opts.bridge_max if opts.bridge_max is not None else 15.0 * density
    adj, tree, pairs = _build_graph(points, radius, opts.max_neighbors, bridge_max)

    # Root set: lowest points of the largest connected component. Rooting at the
    # global minimum let an isolated debris patch below the tree (18 points of
    # leftover ground, 3 m off and 0.4 m under the trunk base) own the whole root
    # set: Dijkstra then reached only the patch and the skeleton was one node.
    # Other components stay unreachable, which the level-set pass already handles.
    z = points[:, 2]
    if adj.nnz:
        _, comp = connected_components(adj, directed=False)
        in_main = comp == np.argmax(np.bincount(comp))
    else:
        comp = np.zeros(n, dtype=np.int64)
        in_main = np.ones(n, dtype=bool)
    root_mask = in_main & ((z - z[in_main].min()) <= opts.root_height)
    root_idx = np.where(root_mask)[0]
    if root_idx.size == 0:
        root_idx = np.array([int(np.argmin(z))])

    # Geodesic distance from the root set (multi-source dijkstra = min over sources).
    geo = dijkstra(adj, directed=False, indices=root_idx, min_only=True)
    # Unreachable points (occlusion islands): assign them later; for now mark inf.
    reachable = np.isfinite(geo)
    # They never become nodes, so they are not in the model. Describe them so the
    # build can say what it left out instead of dropping it silently.
    fragments = _unreached_fragments(points, comp, reachable)

    # Level-set index per reachable point.
    level = np.full(n, -1, dtype=np.int64)
    level[reachable] = np.floor(geo[reachable] / bin_width).astype(np.int64)

    # Within each level set, connected components on the cloud graph => nodes.
    node_of_point = np.full(n, -1, dtype=np.int64)
    node_positions: list[np.ndarray] = []
    node_level: list[int] = []
    node_count: list[int] = []

    # Precompute CSR for sub-graph component extraction.
    adj_csr = adj.tocsr() if adj.nnz else adj

    for lv in range(int(level[reachable].max()) + 1 if reachable.any() else 0):
        members = np.where(level == lv)[0]
        if members.size == 0:
            continue
        if adj.nnz == 0:
            comps = np.zeros(members.size, dtype=np.int64)
            ncomp = 1
        else:
            sub = adj_csr[members][:, members]
            ncomp, comps = connected_components(sub, directed=False)
        for ci in range(ncomp):
            comp_members = members[comps == ci]
            if comp_members.size < opts.min_component_size:
                continue
            nid = len(node_positions)
            node_of_point[comp_members] = nid
            node_positions.append(points[comp_members].mean(axis=0))
            node_level.append(lv)
            node_count.append(int(comp_members.size))

    if not node_positions:
        # Fallback: single node at centroid.
        return SkeletonGraph(
            nodes=points.mean(axis=0).reshape(1, 3),
            parent=np.array([-1], dtype=np.int64),
            level=np.array([0], dtype=np.int64),
            point_count=np.array([n], dtype=np.int64),
            meta={"fallback": "single_node"},
        )

    nodes = np.asarray(node_positions)
    node_level_arr = np.asarray(node_level, dtype=np.int64)
    node_count_arr = np.asarray(node_count, dtype=np.int64)

    # Merge same-level nodes that are spatially close: a single branch's
    # cross-section can fragment into several arc-components within one level
    # set, producing spurious sibling nodes (and spurious forks). Nodes in the
    # same level within ``merge_radius`` are the same cross-section -> merge.
    merge_radius = max(bin_width, 2.0 * radius)
    nodes, node_level_arr, node_count_arr, node_of_point = _merge_colevel_nodes(
        nodes, node_level_arr, node_count_arr, node_of_point, merge_radius
    )
    # A THICK stem's cross-section can split into arcs farther apart than
    # merge_radius (a bark ring with occlusion gaps, one diameter across): join
    # those that lie on one ring. See _merge_ring_arcs.
    n_ring_merged = 0
    if opts.ring_merge:
        nodes, node_level_arr, node_count_arr, node_of_point, n_ring_merged = _merge_ring_arcs(
            points, nodes, node_level_arr, node_count_arr, node_of_point, pairs
        )
    K = len(nodes)

    # Node adjacency from cloud-edge crossings.
    node_adj = _component_adjacency(level, node_of_point, pairs, K)

    # Parent = adjacent node at the next lower level. Ties -> nearest, then lowest id.
    parent = np.full(K, -1, dtype=np.int64)
    neighbors_by_node: dict[int, list[int]] = {i: [] for i in range(K)}
    # Sort the adjacency set before consuming it so iteration order is explicit and
    # never depends on set internals (determinism the pipeline contract requires).
    for lo, hi in sorted(node_adj):
        neighbors_by_node[lo].append(hi)
        neighbors_by_node[hi].append(lo)

    for i in range(K):
        lvl = node_level_arr[i]
        if lvl == node_level_arr.min():
            continue  # base level -> root candidates
        # Parent must be at a STRICTLY lower level so the parent relation is
        # acyclic by construction. We deliberately do NOT fall back to a same-level
        # neighbor: two mutually-nearest co-level nodes with no lower neighbor would
        # then pick each other and form a 2-cycle (corrupting the rooted tree).
        # A node with no strictly-lower neighbor is left an orphan (parent = -1)
        # and attached to the nearest strictly-lower node by _reconnect_orphans,
        # which preserves acyclicity.
        lower = [j for j in neighbors_by_node[i] if node_level_arr[j] < lvl]
        if lower:
            # nearest lower node; tie -> lowest id
            d = [float(np.linalg.norm(nodes[i] - nodes[j])) for j in lower]
            order = sorted(range(len(lower)), key=lambda k: (d[k], lower[k]))
            parent[i] = lower[order[0]]

    # Choose the single root: the base-level node with the most points (the
    # trunk base). Other parentless nodes get reconnected (occlusion gaps).
    base_level = node_level_arr.min()
    base_nodes = np.where(node_level_arr == base_level)[0]
    root = int(base_nodes[np.argmax(node_count_arr[base_nodes])])
    parent[root] = -1

    _reconnect_orphans(nodes, parent, node_level_arr, root, bin_width, opts.gap_tolerance_bins)

    if opts.min_spur_nodes > 0:
        nodes, parent, node_level_arr, node_count_arr, root, spur_remap = _prune_spurs(
            nodes, parent, node_level_arr, node_count_arr, root, opts.min_spur_nodes
        )
        # Re-index per-point node assignments through the spur remap: points on a
        # pruned spur node become -1 (no skeleton membership) and the connectivity
        # segmenter falls back to a point-wise decision for them. Assigned points
        # have node_of_point in [0, K); unassigned were already -1.
        assigned = node_of_point >= 0
        node_of_point = node_of_point.copy()
        node_of_point[assigned] = spur_remap[node_of_point[assigned]]

    if opts.smooth_iterations > 0:
        nodes = _smooth_nodes(
            nodes, parent, root, opts.smooth_iterations, opts.smooth_alpha
        )

    graph = SkeletonGraph(
        nodes=nodes,
        parent=parent,
        level=node_level_arr,
        point_count=node_count_arr,
        root=root,
        meta={
            "density": density,
            "graph_radius": radius,
            "bin_width": bin_width,
            "n_nodes": K,
            # Same-level nodes joined because they are arcs of one ring.
            "ring_arcs_merged": int(n_ring_merged),
            "unreachable_points": int(np.sum(~reachable)),
            # Each piece the neighbor graph (bridges included) could not connect
            # to the root set: {"points", "extent_m"}, largest extent first,
            # at most _MAX_FRAGMENTS_REPORTED of them.
            "unreached_fragment_count": int(len(fragments)),
            "unreached_fragments": fragments[:_MAX_FRAGMENTS_REPORTED],
        },
        node_of_point=node_of_point.astype(np.int64, copy=False),
        point_geodesic=geo.astype(np.float64, copy=False),
    )
    # The parent relation is acyclic + single-rooted by construction; assert it so
    # any future regression (e.g. a parent-selection change re-introducing a cycle)
    # fails loudly here rather than corrupting the downstream segment tree.
    assert graph.is_acyclic_single_root(), "skeleton produced a cyclic/multi-root parent tree"
    return graph


_MAX_FRAGMENTS_REPORTED = 50


def _unreached_fragments(points: np.ndarray, comp: np.ndarray, reachable: np.ndarray) -> list[dict]:
    """The pieces of the cloud the skeleton cannot reach from the root set: one
    entry per connected component of the neighbor graph (bridges included) that
    holds unreachable points, as {"points": n, "extent_m": largest bounding-box
    side}, sorted by extent then size, largest first (component label breaks
    ties, so the order is deterministic). Vectorized: a leaf-on cloud can leave
    hundreds of thousands of single-point islands."""
    un = np.flatnonzero(~reachable)
    if un.size == 0:
        return []
    lab = comp[un]
    order = np.argsort(lab, kind="stable")
    lab = lab[order]
    P = points[un[order]]
    starts = np.flatnonzero(np.r_[True, lab[1:] != lab[:-1]])
    counts = np.diff(np.r_[starts, lab.size])
    lo = np.minimum.reduceat(P, starts, axis=0)
    hi = np.maximum.reduceat(P, starts, axis=0)
    extent = (hi - lo).max(axis=1)
    rank = np.lexsort((lab[starts], -counts, -extent))
    return [{"points": int(counts[i]), "extent_m": float(extent[i])} for i in rank]


def _merge_colevel_nodes(nodes, level, count, node_of_point, merge_radius):
    """Merge nodes in the SAME level set whose centroids are within
    ``merge_radius`` -- these are arc-fragments of one branch cross-section, not
    distinct branches. Returns updated (nodes, level, count, node_of_point).
    Deterministic: union-find with lowest-index representative.

    NOTE: only same-level merging, so a genuine bifurcation (children diverging
    INTO higher levels) is preserved -- its children live at higher levels and
    are never merged with each other here once they separate beyond merge_radius.
    """
    K = len(nodes)
    if K == 0:
        return nodes, level, count, node_of_point

    parent = np.arange(K)

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)  # lowest index is representative

    # Union same-level nodes within merge_radius.
    for lv in np.unique(level):
        members = np.where(level == lv)[0]
        if members.size < 2:
            continue
        sub = nodes[members]
        tree = cKDTree(sub)
        for a, b in tree.query_pairs(merge_radius):
            union(int(members[a]), int(members[b]))

    # Relabel into compact merged ids.
    roots = np.array([find(i) for i in range(K)])
    uniq = {r: new for new, r in enumerate(sorted(set(roots.tolist())))}
    new_id = np.array([uniq[r] for r in roots])
    M = len(uniq)

    new_count = np.zeros(M, dtype=np.int64)
    sum_pos = np.zeros((M, 3), dtype=np.float64)
    new_level = np.zeros(M, dtype=np.int64)
    for i in range(K):
        m = new_id[i]
        new_count[m] += count[i]
        sum_pos[m] += nodes[i] * count[i]  # point-count-weighted centroid
        new_level[m] = level[i]  # same within a merge group
    new_nodes = sum_pos / new_count[:, None]

    # Remap point->node.
    nop = node_of_point.copy()
    mapped = nop >= 0
    nop[mapped] = new_id[nop[mapped]]
    return new_nodes, new_level, new_count, nop


def _kasa_circle(xy: np.ndarray) -> tuple[np.ndarray, float]:
    """Algebraic (Kasa) least-squares circle through 2-D points: (center, radius).
    Radius is nan when the points do not define a circle."""
    A = np.column_stack([2.0 * xy, np.ones(len(xy))])
    b = (xy * xy).sum(axis=1)
    sol, *_ = np.linalg.lstsq(A, b, rcond=None)
    c = sol[:2]
    r2 = sol[2] + c @ c
    return c, float(np.sqrt(r2)) if r2 > 0 else float("nan")


def _ring_through(parts: list[np.ndarray], lower: np.ndarray | None, fit_opts) -> np.ndarray | None:
    """Do ``parts`` (the points of several same-level nodes) lie on ONE ring?
    Returns the ring's center (3-D) if so, else None.

    The ring is a circle fitted to all of them in the plane of their slab (the
    level set cuts a stem across, so the slab's thinnest direction is the stem's
    axis), held to the standard Stage D holds a cylinder fit to before trusting
    its radius (``CylinderFitOptions``):

      - every part has most of its points in the radial band [band_lo, band_hi]
        x r of the circle, so each part is a piece of the ring and not, say, a
        thin stem the circle merely passes near;
      - the band points cover at least ``runaway_angular_cov`` of the circle and
        number at least ``runaway_min_band_points``: two small stems standing
        apart are each a short piece of any circle through both, so together
        they cover a small share of it;
      - the radius is at most ``radius_max``, the largest Stage D fits;
      - and, when the level below has nodes touching these, the circle through
        them agrees with this one to within the same band, center and radius:
        a ring continues from one level to the next.
    """
    U = np.concatenate(parts, axis=0)
    ns = fit_opts.surfcov_max_sectors
    if len(U) < max(fit_opts.runaway_min_band_points, int(np.ceil(fit_opts.runaway_angular_cov * ns))):
        return None
    C = U.mean(axis=0)
    _, evecs = np.linalg.eigh(np.cov((U - C).T))
    e1, e2 = evecs[:, 2], evecs[:, 1]

    def plane(X):
        D = X - C
        return np.column_stack([D @ e1, D @ e2])

    def wrapped(xy, c, R):
        """Is xy a circle fit Stage D would trust (enough band points, covering
        enough of the circle, most points in the band)?"""
        Q = xy - c
        d = np.linalg.norm(Q, axis=1)
        band = (d >= fit_opts.surfcov_band_lo * R) & (d <= fit_opts.surfcov_band_hi * R)
        if int(band.sum()) < fit_opts.runaway_min_band_points or band.mean() < 0.5:
            return False
        ang = np.arctan2(Q[band, 1], Q[band, 0])
        sectors = np.clip(((ang + np.pi) / (2.0 * np.pi) * ns).astype(int), 0, ns - 1)
        return len(np.unique(sectors)) >= fit_opts.runaway_angular_cov * ns

    c, R = _kasa_circle(plane(U))
    if not np.isfinite(R) or R <= 0 or R > fit_opts.radius_max:
        return None
    lo, hi = fit_opts.surfcov_band_lo * R, fit_opts.surfcov_band_hi * R
    for X in parts:
        d = np.linalg.norm(plane(X) - c, axis=1)
        if np.mean((d >= lo) & (d <= hi)) < 0.5:
            return None
    if not wrapped(plane(U), c, R):
        return None
    if len(parts) > 1:
        # A part that is itself a wrapped circle clearly smaller than the ring
        # (below the band) is a stem's whole cross-section, not an arc of this
        # ring: two stems side by side just above a fork, say.
        for X in parts:
            ci, ri = _kasa_circle(plane(X))
            if np.isfinite(ri) and ri < lo and wrapped(plane(X), ci, ri):
                return None
    if lower is not None and len(lower) >= 3:
        cl, Rl = _kasa_circle(plane(lower))
        tol = (fit_opts.surfcov_band_hi - 1.0) * R
        if not np.isfinite(Rl) or np.linalg.norm(cl - c) > tol or abs(Rl - R) > tol:
            return None
    return C + c[0] * e1 + c[1] * e2


def _merge_ring_arcs(points, nodes, level, count, node_of_point, pairs):
    """Join same-level nodes that are ARCS OF ONE RING. Returns (nodes, level,
    count, node_of_point, n_merged).

    ``_merge_colevel_nodes`` joins arc fragments whose centroids are within
    ``merge_radius`` (about one bin width), which covers a stem up to a few
    centimeters across. A thick stem's level set is a ring a diameter across,
    and where occlusion or thinning leaves gaps in it the ring falls apart into
    arcs on opposite sides. Each arc then became its own node, and its own
    chain up the trunk: "stems" with no points of their own lying inside the
    bark ring, the trunk's own chain pulled off center by the missing side, and,
    at the lowest level, a root node that looked like a fork
    (``basal_stems_joined`` on a single clean trunk).

    Levels are visited from the root up, so a ring is checked against the level
    below after that level's own arcs are joined. A joined node sits at the
    ring's center, not at the centroid of its unevenly sampled arcs.
    Deterministic: id-ordered pairs, lowest-index representative.
    """
    from .cylinders import CylinderFitOptions

    fit_opts = CylinderFitOptions()
    K = len(nodes)
    if K < 2:
        return nodes, level, count, node_of_point, 0
    lv_vals, lv_counts = np.unique(level, return_counts=True)
    if not np.any(lv_counts >= 2):
        return nodes, level, count, node_of_point, 0

    # Points of each node, by one stable sort.
    assigned = np.flatnonzero(node_of_point >= 0)
    order = assigned[np.argsort(node_of_point[assigned], kind="stable")]
    starts = np.searchsorted(node_of_point[order], np.arange(K + 1), side="left")

    def pts_of(i):
        return points[order[starts[i]:starts[i + 1]]]

    # Which nodes touch which in the level below (a cloud edge crosses).
    below: dict[int, set[int]] = {}
    if len(pairs):
        a = node_of_point[pairs[:, 0]]
        b = node_of_point[pairs[:, 1]]
        ok = (a >= 0) & (b >= 0)
        a, b = a[ok], b[ok]
        la, lb = level[a], level[b]
        up = la == lb + 1
        dn = lb == la + 1
        hi_ = np.concatenate([a[up], b[dn]])
        lo_ = np.concatenate([b[up], a[dn]])
        if hi_.size:
            enc = np.unique(hi_.astype(np.int64) * K + lo_)
            for h, l in zip((enc // K).tolist(), (enc % K).tolist()):
                below.setdefault(h, set()).add(l)

    uf = np.arange(K)

    def find(x):
        while uf[x] != x:
            uf[x] = uf[uf[x]]
            x = uf[x]
        return x

    members: dict[int, list[int]] = {i: [i] for i in range(K)}
    # Each node's extent (its bounding-box diagonal). Two arcs can cover half a
    # ring between them only if their extents add up to at least the distance
    # between their centroids: an arc no longer than a half circle is at most
    # pi/2 times its chord, so a cheaper test the ring test implies, which keeps
    # the crown's many small, far-apart nodes from ever being fitted.
    ext = np.zeros(K)
    for i in range(K):
        P_i = pts_of(i)
        if len(P_i):
            ext[i] = float(np.linalg.norm(P_i.max(axis=0) - P_i.min(axis=0)))
    reach = 2.0 * fit_opts.radius_max
    n_merged = 0
    for lv in lv_vals[lv_counts >= 2]:
        ids = np.flatnonzero(level == lv)
        for ia, ib in sorted(cKDTree(nodes[ids]).query_pairs(reach)):
            na, nb = int(ids[ia]), int(ids[ib])
            if ext[na] + ext[nb] < np.linalg.norm(nodes[na] - nodes[nb]):
                continue
            ra, rb = find(na), find(nb)
            if ra == rb:
                continue
            group = members[ra] + members[rb]
            low = sorted({find(l) for m in group for l in below.get(m, ())})
            lower = (np.concatenate([pts_of(m) for r in low for m in members[r]])
                     if low else None)
            parts = [np.concatenate([pts_of(m) for m in members[r]]) for r in (ra, rb)]
            if _ring_through(parts, lower, fit_opts) is None:
                continue
            keep, drop = min(ra, rb), max(ra, rb)
            uf[drop] = keep
            members[keep] = sorted(members[keep] + members.pop(drop))
            n_merged += 1
    if n_merged == 0:
        return nodes, level, count, node_of_point, 0

    roots = np.array([find(i) for i in range(K)])
    uniq = np.unique(roots)
    new_id = np.searchsorted(uniq, roots)
    M = len(uniq)
    new_nodes = np.empty((M, 3), dtype=np.float64)
    new_level = level[uniq].astype(np.int64)
    new_count = np.bincount(new_id, weights=count, minlength=M).astype(np.int64)
    for m, r in enumerate(uniq.tolist()):
        group = members[int(r)]
        if len(group) == 1:
            new_nodes[m] = nodes[group[0]]
            continue
        # The joined ring's center; each pair passed, so the whole normally
        # does too, else the count-weighted centroid as for a proximity merge.
        center = _ring_through([np.concatenate([pts_of(g) for g in group])], None, fit_opts)
        if center is None:
            w = count[group].astype(np.float64)
            center = (nodes[group] * w[:, None]).sum(axis=0) / w.sum()
        new_nodes[m] = center
    nop = node_of_point.copy()
    mapped = nop >= 0
    nop[mapped] = new_id[nop[mapped]]
    return new_nodes, new_level, new_count, nop, n_merged


def _smooth_nodes(nodes, parent, root, iterations, alpha):
    """Laplacian smoothing of node positions along the tree: each non-fork,
    non-leaf, non-root node moves toward the average of its parent and its single
    child. Forks (>=2 children), leaves, and the root are PINNED so topology and
    extent are preserved (only the zigzag along straight runs is removed).
    Deterministic."""
    K = len(nodes)
    if K < 3:
        return nodes
    children: dict[int, list[int]] = {i: [] for i in range(K)}
    for i in range(K):
        if parent[i] >= 0:
            children[int(parent[i])].append(i)
    # Pin: root, forks (>=2 children), leaves (0 children).
    pinned = np.zeros(K, dtype=bool)
    pinned[root] = True
    for i in range(K):
        if len(children[i]) != 1:
            pinned[i] = True

    pos = nodes.copy()
    for _ in range(iterations):
        new = pos.copy()
        for i in range(K):
            if pinned[i]:
                continue
            p = int(parent[i])
            kids = children[i]
            if p < 0 or len(kids) != 1:
                continue
            neigh = 0.5 * (pos[p] + pos[kids[0]])
            new[i] = (1 - alpha) * pos[i] + alpha * neigh
        pos = new
    return pos


def _prune_spurs(nodes, parent, level, count, root, min_spur_nodes):
    """Iteratively remove short dead-end spurs: a leaf whose branch (walking up
    until a fork or the root) has fewer than ``min_spur_nodes`` nodes is a
    transient fragment, not a real branch. Removing these collapses spurious
    forks. Re-indexes the surviving nodes. Deterministic.

    Also returns ``remap`` (K,) int: old-node-id -> new-node-id, with -1 for
    pruned nodes, so a caller holding per-point node assignments can re-index
    them against the surviving nodes (pruned -> -1)."""
    K = len(nodes)
    if K == 0:
        return nodes, parent, level, count, root, np.zeros(0, dtype=np.int64)

    alive = np.ones(K, dtype=bool)
    changed = True
    while changed:
        changed = False
        # children counts among alive nodes
        child_count = np.zeros(K, dtype=np.int64)
        for i in range(K):
            if alive[i] and parent[i] >= 0 and alive[parent[i]]:
                child_count[parent[i]] += 1
        for i in range(K):
            if not alive[i] or i == root or child_count[i] > 0:
                continue  # not a leaf
            # walk up the spur collecting single-child ancestors
            spur = [i]
            cur = int(parent[i])
            while cur >= 0 and cur != root and child_count[cur] == 1 and alive[cur]:
                spur.append(cur)
                cur = int(parent[cur])
            if len(spur) < min_spur_nodes:
                for s in spur:
                    alive[s] = False
                changed = True

    # Re-index survivors.
    old_ids = np.where(alive)[0]
    remap = {int(o): n for n, o in enumerate(old_ids)}
    new_nodes = nodes[old_ids]
    new_level = level[old_ids]
    new_count = count[old_ids]
    new_parent = np.full(len(old_ids), -1, dtype=np.int64)
    for n, o in enumerate(old_ids):
        p = int(parent[o])
        new_parent[n] = remap.get(p, -1) if p >= 0 else -1
    new_root = remap.get(root, 0)
    # Dense old->new remap array (pruned nodes -> -1) for re-indexing per-point
    # node assignments. Indexable by any old node id in [0, K).
    remap_arr = np.full(K, -1, dtype=np.int64)
    for o, nn in remap.items():
        remap_arr[o] = nn
    return new_nodes, new_parent, new_level, new_count, new_root, remap_arr


def _reconnect_orphans(
    nodes: np.ndarray,
    parent: np.ndarray,
    level: np.ndarray,
    root: int,
    bin_width: float,
    gap_tolerance_bins: float,
) -> None:
    """Attach parentless non-root nodes (occlusion gaps left them disconnected)
    to the nearest node at a strictly lower level within the gap tolerance.
    Modifies ``parent`` in place; preserves acyclicity (parent is lower level)."""
    K = len(nodes)
    tol = gap_tolerance_bins * bin_width
    orphans = [i for i in range(K) if parent[i] < 0 and i != root]
    if not orphans:
        return
    for i in orphans:
        candidates = np.where(level < level[i])[0]
        if candidates.size == 0:
            candidates = np.array([root])
        d = np.linalg.norm(nodes[candidates] - nodes[i], axis=1)
        j = int(candidates[np.argmin(d)])
        if d.min() <= tol or level[i] > level.min():
            parent[i] = j
        else:
            parent[i] = root  # last resort: keep the graph connected
