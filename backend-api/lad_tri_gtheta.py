"""Triangulated G(theta) estimated from the mesh's leaf orientations (``gtheta_estimator``).

Two estimators share the streaming machinery here:

* ``"liad"``: the mesh's leaf INCLINATION distribution, turned into G with the standard
  projection kernel. It uses the mesh for the quantity Murithi et al. (2025, New Phytol.
  248:415) validated it for. Dev and test results are in research/lad_benchmark/README.md
  ("LIAD-based G").
* ``"fit"``: EXPERIMENTAL. The pooled mesh plus a truncated beta fit per layer. More accurate
  where leaves are wide relative to the point spacing, but it fails silently on narrow leaves
  (KNOWN LIMITS below).

LIAD-BASED G. Per voxel, the area x sin(own beam zenith) weighted (Bailey & Mahaffee 2017)
inclination histogram of its triangles, in 5 deg bins, with bridges dropped (the rule
below). It is shrunk toward its horizontal layer's histogram as
g_v = (n_v h_v + K g_layer) / (n_v + K), so a voxel with few triangles leans on its layer.
G(v) = sum over scanners w_s sum_b g_v[b] A(theta_beam(s, v), theta_L[b]), with the
Warren-Wilson kernel A, beams to the voxel center, and w_s equal over the scanners with
returns in the voxel. (Weighting by each scanner's returns or triangles would tilt G toward
the scanner that sees the leaves face on, since both scale with that scanner's own G.) A layer with under 30 triangles uses the spherical
distribution; a layer whose mean inclination is under 15 deg (a ground plane) is flagged.
The bridge rule takes the scan's ZENITH step only, (theta_max - theta_min) / (n_theta - 1).
That is exact for the usual square scan grid. For a grid with a coarser azimuth step it
under-states the spacing, and for a scan whose sample count was estimated from its point
count the step is an estimate too. On the dev split, turning the rule off entirely moved
the median error 1.6 points (planophile seen from below: -22.5% without, +1.0% with).
Residual bias: from near-horizontal beams, near-horizontal leaves are edge-on and are not
meshed, so planophile canopies seen from the side read high (+37% to +64% on the test
split, Helios's own-beam G +57% to +87%).

THE FIT ("fit") is described from here on.

WHY THE DEFAULT IS BIASED. Helios's ``computeGtheta`` averages |n.d| over each voxel's
mesh triangles, every triangle paired with the beam of the scan that made it. Two things
bias that average, and they partly cancel:

* **Oblique leaves cannot be meshed.** A leaf seen at small |n.d| gets fewer than two scan
  lines, so its points form no triangle. The mesh holds only the leaves its scanners saw
  near face on, and G reads high (spherical box: 0.66 from leaf triangles alone, true
  0.50; planophile: 0.50, true 0.29).
* **Bridges.** Triangles that span the gap between two leaves are edge-on to the beam and
  pull G down again.

Pairing each triangle with its own scan adds a third bias: a leaf meshed by a scanner that
saw it face on is counted at that scanner's |n.d|, although the voxel's other scanners see
it obliquely.

WHAT THIS DOES (research/lad_benchmark/README.md, "Revised C"; frozen before testing):

1. **Covered part, per voxel.** Each triangle is set against EVERY scanner's beam to the
   voxel center. Weight a/k, where k is how many scanners could have meshed that
   orientation, so a leaf meshed by several scans counts once. A triangle too oblique for
   its own scan to mesh cannot be a leaf and is dropped as a bridge.
2. **A leaf-angle distribution per horizontal grid layer.** A beta distribution is fitted by
   maximum likelihood, conditioned on which orientations were meshable, so the orientations
   no scanner could mesh are filled in by the model rather than missing. One fit per layer
   rather than per grid keeps a ground plane, or a canopy with layers of differing leaf
   angle, from setting every voxel's G. A per-voxel refit was tried and was unstable.
3. **G per voxel** = covered share x covered mean |n.d| (from the mesh) + the model's
   expectation over the orientations nobody could mesh, averaged over the scanners.

Meshable means |n.d| > max(1/aspect, R x zenith step / Lmax) for that scanner, from the
triangulation's own aspect and edge-length cuts.

Each voxel's ``fitted_share`` says how much of its G came from the model rather than the
mesh; above ``FITTED_SHARE_FLAG`` the voxel is reported as model-dominated.

KNOWN LIMITS (measured on the dev split of the benchmark):

* Planophile canopies seen at grazing angles from far away stay 30-80% high.
* From a single position, leaves with a preferred azimuth defeat every model that assumes
  a uniform azimuth.
* Range noise around a fifth of the leaf width scatters normals, which no variant fixes.
* **Narrow leaves (width under about twice the point spacing) break it, silently.** Most of
  the kept mesh is then gap-bridging triangles that pass the bridge rule (98.7% of kept area
  on 2.5 cm leaves at 19 mm spacing), and the fit reads them as leaves too oblique to mesh:
  G low, LAD high. The lidar plugin's leaf cube (1 cm leaves, 6 mm spacing, one scanner)
  gives LAD 3.3 against a true 2.0 (Helios's own G gives 2.2). None of the flags fire.
* A wide beam (3 mrad) blurs the mesh: G stays 5-73% high (Helios's 59-168%).

The correction does not remove these; on dev scenes with leaves wider than about twice the
point spacing it is a large improvement. A prescribed
leaf-angle distribution is still the better choice when the canopy's is known.

MEMORY. Triangles arrive one scan at a time (the LAD triangulation sink) and are reduced
to O(cells x scanners) per-voxel sums and an O(layers x 9k) likelihood histogram. The
mesh is never retained.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

import numpy as np

# ---- Frozen settings (README "Revised C"). Changing one invalidates the benchmark. ----
MU_NU_BOUNDS = (0.25, 20.0)        # beta parameters, both
MIN_LAYER_TRIANGLES = 30           # kept triangles a layer needs for its own fit
FITTED_SHARE_FLAG = 0.5            # voxel flagged when the model supplies more than this
BOUND_FLAG_REL = 0.01              # a fit within 1% of a bound is flagged
NQ_INC, NQ_AZ = 18, 24             # quadrature for the per-voxel expectation
G_MIN = 1e-4                       # Helios requires G in (0, 1]

# ---- LIAD-based G (method="liad"); variants chosen on the dev split, then frozen. ----
LIAD_BINS = 18                     # 5 deg inclination bins
LIAD_BRIDGE_RULE = True            # drop triangles too oblique for their own scan to mesh
LIAD_PER_VOXEL = True              # voxel histogram shrunk toward its layer's
LIAD_SHRINK_K = 100.0              # layer weight, in triangles, in that shrinkage
LIAD_SCANNER_WEIGHTS = True        # average only over scanners with returns in the voxel
FLAT_LAYER_DEG = 15.0              # a layer whose mean inclination is below this is flagged

# Likelihood binning, identical to research/lad_benchmark/proto_tri_g.py.
NL, NZ, NPHI = 90, 91, 181
NC = 101                           # cutoff in steps of 0.01 on [0, 1]
_SUB_CHUNK = 200_000               # triangles per vectorized pass


def _beta_bin_density(mu: float, nu: float, n_bins: int) -> np.ndarray:
    """Leaf-inclination AREA fraction per bin over [0, pi/2] in Phytograph's convention,
    t = 2 theta_L / pi ~ Beta(nu, mu) (lad_gtheta.beta_density)."""
    from scipy.stats import beta as beta_dist
    p = np.diff(beta_dist.cdf(np.linspace(0.0, 1.0, n_bins + 1), nu, mu))
    s = p.sum()
    return p / s if s > 0 else np.full(n_bins, 1.0 / n_bins)


def _spherical_bin_density(n_bins: int) -> np.ndarray:
    """The spherical distribution, g(theta_L) = sin(theta_L), integrated per bin."""
    e = np.linspace(0.0, math.pi / 2, n_bins + 1)
    p = np.cos(e[:-1]) - np.cos(e[1:])
    return p / p.sum()


_PK_CACHE: Dict[str, np.ndarray] = {}


def _pk_table() -> np.ndarray:
    """P(|n.d| > c | theta_L, beam zenith) with azimuth uniform, shape (NL, NZ*NC)."""
    if "pk" not in _PK_CACHE:
        tl = (np.arange(NL) + 0.5) * (math.pi / 2) / NL
        tz = np.linspace(0.0, math.pi / 2, NZ)
        ph = np.linspace(0.0, math.pi, NPHI)
        cos = np.abs(np.cos(tl)[:, None, None] * np.cos(tz)[None, :, None]
                     + np.sin(tl)[:, None, None] * np.sin(tz)[None, :, None]
                     * np.cos(ph)[None, None, :])
        cs = np.round(np.arange(0.0, 1.0001, 0.01), 2)
        pk = np.empty((NL, NZ, NC))
        for j, c in enumerate(cs):
            pk[:, :, j] = (cos > c).mean(axis=2)
        _PK_CACHE["pk"] = pk.reshape(NL, NZ * NC)
    return _PK_CACHE["pk"]


def _quadrature_normals() -> np.ndarray:
    """(NQ_INC, NQ_AZ, 3) unit normals at the inclination-bin centers and fixed azimuths.
    Deterministic, so the same input always gives the same G."""
    tl = (np.arange(NQ_INC) + 0.5) * (math.pi / 2) / NQ_INC
    az = (np.arange(NQ_AZ) + 0.5) * (2 * math.pi / NQ_AZ)
    st, ct = np.sin(tl)[:, None], np.cos(tl)[:, None]
    return np.stack([st * np.cos(az)[None, :], st * np.sin(az)[None, :],
                     np.broadcast_to(ct, (NQ_INC, NQ_AZ))], axis=-1)


@dataclass
class LayerFit:
    layer: int
    kept_triangles: int
    mu: Optional[float]
    nu: Optional[float]
    source: str                    # 'fit' | 'liad' | 'fallback_sparse' | 'fallback_no_convergence'
    at_bound: bool = False         # fit at a bound, or (liad) a nearly all-flat layer
    mean_inclination_deg: Optional[float] = None

    def as_dict(self) -> dict:
        return {"layer": self.layer, "kept_triangles": self.kept_triangles,
                "mu": self.mu, "nu": self.nu, "source": self.source,
                "at_bound": self.at_bound,
                "mean_inclination_deg": self.mean_inclination_deg}


@dataclass
class TriGthetaResult:
    gtheta: np.ndarray             # (n_cells,) in [G_MIN, 1]
    fitted_share: np.ndarray       # (n_cells,) in [0, 1]; NaN where not computed (or liad)
    layer_fits: List[LayerFit]
    stats: Dict[str, float] = field(default_factory=dict)
    mesh_triangles: Optional[np.ndarray] = None   # (n_cells,) triangles behind each G (liad)
    method: str = "fit"


class TriGthetaCorrection:
    """Streams triangles in, returns a corrected G(theta) per voxel.

    Args:
        origins: (S, 3) scanner positions, in the triangles' frame, indexed by scan id.
        zenith_steps: (S,) angular zenith step of each scan, radians.
        lmax, aspect: the triangulation's max edge length and max aspect ratio.
        cell_centers: (N, 3) WORLD-frame voxel centers (rotation and terrain offsets
            applied), indexed like Helios's grid cells.
        cell_layer: (N,) horizontal layer index of each cell (lattice k).
        wood_mask: optional callable (T, 3, 3) vertices -> (T,) bool, True for a
            triangle with any wood vertex; those are left out entirely.
        checkpoint: optional callable, called between batches (raises to cancel).
    """

    def __init__(self, origins, zenith_steps, lmax: float, aspect: float,
                 cell_centers, cell_layer,
                 wood_mask: Optional[Callable[[np.ndarray], np.ndarray]] = None,
                 method: str = "liad", checkpoint: Optional[Callable[[], None]] = None):
        if method not in ("liad", "fit"):
            raise ValueError(f"method must be 'liad' or 'fit', not {method!r}")
        self.method = method
        self.O = np.asarray(origins, dtype=np.float64).reshape(-1, 3)
        self.steps = np.asarray(zenith_steps, dtype=np.float64).reshape(-1)
        if len(self.steps) != len(self.O):
            raise ValueError("zenith_steps must have one entry per scanner")
        if not (lmax > 0 and aspect > 0):
            raise ValueError("lmax and aspect must be positive")
        self.lmax, self.aspect = float(lmax), float(aspect)
        self.centers = np.asarray(cell_centers, dtype=np.float64).reshape(-1, 3)
        self.layer = np.asarray(cell_layer, dtype=np.int64).reshape(-1)
        if len(self.layer) != len(self.centers):
            raise ValueError("cell_layer must have one entry per cell")
        self.n_cells, self.S = len(self.centers), len(self.O)
        self.n_layers = int(self.layer.max()) + 1 if self.n_cells else 0
        self.wood_mask = wood_mask
        self.checkpoint = checkpoint or (lambda: None)
        fit = method == "fit"            # the fit's accumulators; LIAD needs none of them
        self.W = np.zeros(self.n_cells) if fit else None
        self.WC = np.zeros((self.n_cells, self.S)) if fit else None
        self.h_inc = np.zeros((self.n_layers, NL)) if fit else None
        self.h_zc = np.zeros((self.n_layers, NZ * NC)) if fit else None
        self.n_kept_layer = np.zeros(self.n_layers, dtype=np.int64)
        # LIAD histograms (weight a x sin(own beam zenith)), per layer and per cell
        self.l_layer = np.zeros((self.n_layers, LIAD_BINS))
        self.l_cell = (np.zeros((self.n_cells, LIAD_BINS), dtype=np.float32)
                       if method == "liad" and LIAD_PER_VOXEL else None)
        self.l_cell_n = np.zeros(self.n_cells, dtype=np.int64)
        self.l_layer_n = np.zeros(self.n_layers, dtype=np.int64)
        self.n_seen = 0
        self.n_in_grid = 0
        self.n_wood = 0
        self.n_bridge = 0
        self.area_in_grid = 0.0
        self.area_bridge = 0.0

    # ------------------------------------------------------------------ streaming
    def add_chunk(self, vertices, scan_ids, cells) -> None:
        """One batch of triangles: vertices (T, 9) or (T, 3, 3); scan_ids (T,) and
        cells (T,) as Helios assigned them (cell < 0 is outside the grid)."""
        v = np.asarray(vertices)
        if v.size == 0:
            return
        v = v.reshape(-1, 3, 3)
        sid = np.asarray(scan_ids, dtype=np.int64).reshape(-1)
        cell = np.asarray(cells, dtype=np.int64).reshape(-1)
        if not (len(sid) == len(cell) == len(v)):
            raise ValueError("vertices, scan_ids and cells must have the same length")
        self.n_seen += len(v)
        for i0 in range(0, len(v), _SUB_CHUNK):
            self.checkpoint()
            self._add(v[i0:i0 + _SUB_CHUNK], sid[i0:i0 + _SUB_CHUNK], cell[i0:i0 + _SUB_CHUNK])

    def _add(self, v, sid, cell):
        m = (cell >= 0) & (cell < self.n_cells) & (sid >= 0) & (sid < self.S)
        if not m.any():
            return
        v, sid, cell = v[m].astype(np.float64), sid[m], cell[m]
        if self.wood_mask is not None:
            wood = np.asarray(self.wood_mask(v), dtype=bool)
            self.n_wood += int(wood.sum())
            v, sid, cell = v[~wood], sid[~wood], cell[~wood]
        nrm = np.cross(v[:, 1] - v[:, 0], v[:, 2] - v[:, 0])
        a = 0.5 * np.linalg.norm(nrm, axis=1)
        ok = np.isfinite(a) & (a > 0)
        if not ok.all():
            v, sid, cell, nrm, a = v[ok], sid[ok], cell[ok], nrm[ok], a[ok]
        T = len(v)
        if T == 0:
            return
        n = nrm / (2 * a)[:, None]
        c = v.mean(axis=1)
        self.n_in_grid += T
        self.area_in_grid += float(a.sum())

        if self.method == "liad":
            # LIAD needs only each triangle's OWN scanner (its beam zenith and the bridge
            # rule), so no (T, S, 3) array against every scanner.
            d_own = c - self.O[sid]
            R_own = np.linalg.norm(d_own, axis=1)
            d_own /= np.maximum(R_own, 1e-12)[:, None]
            keep = (np.abs((n * d_own).sum(axis=1))
                    > np.maximum(1.0 / self.aspect, R_own * self.steps[sid] / self.lmax))
            self.n_bridge += int((~keep).sum())
            self.area_bridge += float(a[~keep].sum())
            self._add_liad(n, a, cell, d_own, keep if LIAD_BRIDGE_RULE else None)
            return
        d = c[:, None, :] - self.O[None, :, :]                       # (T, S, 3)
        R = np.linalg.norm(d, axis=2)
        d /= np.maximum(R, 1e-12)[:, :, None]
        cos = np.abs(np.einsum("tj,tsj->ts", n, d))
        cut = np.maximum(1.0 / self.aspect, R * self.steps[None, :] / self.lmax)
        rows = np.arange(T)
        cos_own, cut_own = cos[rows, sid], cut[rows, sid]
        keep = cos_own > cut_own
        self.n_bridge += int((~keep).sum())
        self.area_bridge += float(a[~keep].sum())
        if not keep.any():
            return
        k = np.maximum((cos > cut).sum(axis=1), 1)
        n, a, cell, k = n[keep], a[keep], cell[keep], k[keep]
        d_own = d[rows[keep], sid[keep]]
        cut_own = cut_own[keep]

        # covered part: per-voxel sums of a/k and a/k x |n.d_s(voxel center)|
        w = a / k
        dv = self.centers[cell][:, None, :] - self.O[None, :, :]
        dv /= np.maximum(np.linalg.norm(dv, axis=2), 1e-12)[:, :, None]
        cosv = np.abs(np.einsum("tj,tsj->ts", n, dv))
        uc, inv = np.unique(cell, return_inverse=True)
        self.W[uc] += np.bincount(inv, weights=w, minlength=len(uc))
        for s in range(self.S):
            self.WC[uc, s] += np.bincount(inv, weights=w * cosv[:, s], minlength=len(uc))

        # likelihood histogram per layer, weight a x sin(own beam zenith)
        lay = self.layer[cell]
        th_l = np.arccos(np.clip(np.abs(n[:, 2]), 0.0, 1.0))
        li = np.clip((th_l / (math.pi / 2) * NL).astype(np.int64), 0, NL - 1)
        zen = np.arccos(np.clip(np.abs(d_own[:, 2]), 0.0, 1.0))
        zi = np.clip(np.rint(zen / (math.pi / 2) * (NZ - 1)).astype(np.int64), 0, NZ - 1)
        ci = np.clip(np.rint(cut_own * 100).astype(np.int64), 0, NC - 1)
        wf = a * np.sin(zen)
        self.h_inc += np.bincount(lay * NL + li, weights=wf,
                                  minlength=self.n_layers * NL).reshape(self.n_layers, NL)
        self.h_zc += np.bincount(lay * (NZ * NC) + zi * NC + ci, weights=wf,
                                 minlength=self.n_layers * NZ * NC).reshape(self.n_layers, NZ * NC)
        self.n_kept_layer += np.bincount(lay, minlength=self.n_layers)

    def _add_liad(self, n, a, cell, d_own, keep):
        if keep is not None:
            n, a, cell, d_own = n[keep], a[keep], cell[keep], d_own[keep]
        if len(n) == 0:
            return
        th_l = np.arccos(np.clip(np.abs(n[:, 2]), 0.0, 1.0))
        b = np.clip((th_l / (math.pi / 2) * LIAD_BINS).astype(np.int64), 0, LIAD_BINS - 1)
        w = a * np.sqrt(np.clip(1.0 - d_own[:, 2] ** 2, 0.0, 1.0))
        lay = self.layer[cell]
        self.l_layer += np.bincount(lay * LIAD_BINS + b, weights=w,
                                    minlength=self.n_layers * LIAD_BINS).reshape(self.n_layers, LIAD_BINS)
        self.l_layer_n += np.bincount(lay, minlength=self.n_layers)
        self.n_kept_layer += np.bincount(lay, minlength=self.n_layers)
        uc, inv = np.unique(cell, return_inverse=True)
        self.l_cell_n[uc] += np.bincount(inv, minlength=len(uc))
        if self.l_cell is not None:
            self.l_cell[uc] += np.bincount(inv * LIAD_BINS + b, weights=w,
                                           minlength=len(uc) * LIAD_BINS
                                           ).reshape(len(uc), LIAD_BINS).astype(np.float32)

    def _finalize_liad(self, active, cells_per_pass, scan_visible):
        from lad_gtheta import _A_kernel, _fold_beam_zenith
        tl = (np.arange(LIAD_BINS) + 0.5) * (math.pi / 2) / LIAD_BINS
        sph = _spherical_bin_density(LIAD_BINS)
        fits, g_layer = [], np.zeros((self.n_layers, LIAD_BINS))
        for L in range(self.n_layers):
            nk = int(self.l_layer_n[L])
            tot = self.l_layer[L].sum()
            if nk < MIN_LAYER_TRIANGLES or not tot > 0:
                g_layer[L] = sph
                fits.append(LayerFit(L, nk, None, None, "fallback_sparse"))
                continue
            g_layer[L] = self.l_layer[L] / tot
            mean_deg = float(np.degrees(g_layer[L] @ tl))
            fits.append(LayerFit(L, nk, None, None, "liad", mean_deg < FLAT_LAYER_DEG, mean_deg))
        G = np.full(self.n_cells, 0.5)
        idx_all = np.flatnonzero(np.ones(self.n_cells, bool) if active is None
                                 else np.asarray(active, bool))
        for i0 in range(0, len(idx_all), cells_per_pass):
            self.checkpoint()
            idx = idx_all[i0:i0 + cells_per_pass]
            gl = g_layer[self.layer[idx]]                                       # (C, B)
            if self.l_cell is not None:
                h = self.l_cell[idx].astype(np.float64)
                hs = h.sum(axis=1, keepdims=True)
                gv = np.where(hs > 0, h / np.where(hs > 0, hs, 1.0), 0.0)
                nv = self.l_cell_n[idx].astype(np.float64)[:, None]
                g = (nv * gv + LIAD_SHRINK_K * gl) / (nv + LIAD_SHRINK_K)
            else:
                g = gl
            dv = self.centers[idx][:, None, :] - self.O[None]
            dv /= np.maximum(np.linalg.norm(dv, axis=2), 1e-12)[:, :, None]
            tb = _fold_beam_zenith(np.arccos(np.clip(dv[:, :, 2], -1.0, 1.0)))    # (C, S)
            A = _A_kernel(tb[:, :, None], tl[None, None, :])                    # (C, S, B)
            gs = np.einsum("csb,cb->cs", A, g)                                  # (C, S)
            if LIAD_SCANNER_WEIGHTS and scan_visible is not None:
                # Equal weight over the scanners with returns IN this voxel. Not weighted
                # by how much each returned: returns (and triangles) scale with each
                # scanner's own G, so such weights tilt G toward whichever scanner sees
                # the leaves face on.
                ws = np.asarray(scan_visible)[idx].astype(np.float64)
                tot = ws.sum(axis=1, keepdims=True)
                ws = np.where(tot > 0, ws / np.where(tot > 0, tot, 1.0), 1.0 / self.S)
                G[idx] = (gs * ws).sum(axis=1)
            else:
                G[idx] = gs.mean(axis=1)
        return np.clip(G, G_MIN, 1.0), fits

    # ------------------------------------------------------------------ fitting
    def _fit_layer(self, L: int) -> LayerFit:
        from scipy.optimize import minimize
        nk = int(self.n_kept_layer[L])
        if nk < MIN_LAYER_TRIANGLES:
            return LayerFit(L, nk, None, None, "fallback_sparse")
        hi, hz = self.h_inc[L], self.h_zc[L]
        tot = hi.sum()
        if not tot > 0:
            return LayerFit(L, nk, None, None, "fallback_sparse")
        hi = hi / tot
        nzc = np.flatnonzero(hz > 0)
        hz_n = hz[nzc] / tot
        pk = _pk_table()[:, nzc]
        lo, hi_b = math.log(MU_NU_BOUNDS[0]), math.log(MU_NU_BOUNDS[1])

        def nll(x):
            g = _beta_bin_density(math.exp(x[0]), math.exp(x[1]), NL)
            z = g @ pk
            return float(-(hi @ np.log(np.maximum(g, 1e-300)))
                         + hz_n @ np.log(np.maximum(z, 1e-300)))
        res = minimize(nll, x0=np.log([1.5, 1.5]), method="L-BFGS-B",
                       bounds=[(lo, hi_b), (lo, hi_b)])
        if not (res.success and np.all(np.isfinite(res.x))):
            return LayerFit(L, nk, None, None, "fallback_no_convergence")
        mu, nu = float(math.exp(res.x[0])), float(math.exp(res.x[1]))
        at_bound = any(abs(p - b) <= BOUND_FLAG_REL * b
                       for p in (mu, nu) for b in MU_NU_BOUNDS)
        return LayerFit(L, nk, mu, nu, "fit", at_bound)

    # ------------------------------------------------------------------ result
    def finalize(self, active=None, cells_per_pass: int = 1024,
                 scan_visible=None) -> TriGthetaResult:
        """Corrected G for every cell. ``active`` (bool, n_cells) limits the work to cells
        that can be solved (have returns); the rest get 0.5 and a NaN fitted share.
        ``scan_visible`` (bool, n_cells x S): which scanners have returns in each cell;
        LIAD averages a voxel's G over those only (all scanners when omitted)."""
        if self.method == "liad":
            G, fits = self._finalize_liad(active, cells_per_pass, scan_visible)
            return TriGthetaResult(G, np.full(self.n_cells, np.nan), fits,
                                   self._stats(fits), self.l_cell_n.copy(), "liad")
        fits = [self._fit_layer(L) for L in range(self.n_layers)]
        dens = np.stack([_spherical_bin_density(NQ_INC) if f.mu is None
                         else _beta_bin_density(f.mu, f.nu, NQ_INC) for f in fits]) \
            if fits else np.zeros((0, NQ_INC))
        wq_layer = np.repeat(dens / NQ_AZ, NQ_AZ, axis=1).astype(np.float32)   # (L, Q)
        Nq = _quadrature_normals().reshape(-1, 3).astype(np.float32)          # (Q, 3)

        G = np.full(self.n_cells, 0.5)
        share = np.full(self.n_cells, np.nan)
        idx_all = np.flatnonzero(np.ones(self.n_cells, bool) if active is None
                                 else np.asarray(active, bool))
        O32 = self.O.astype(np.float32)
        for i0 in range(0, len(idx_all), cells_per_pass):
            idx = idx_all[i0:i0 + cells_per_pass]
            dv = self.centers[idx].astype(np.float32)[:, None, :] - O32[None]   # (C, S, 3)
            R = np.linalg.norm(dv, axis=2)
            dv /= np.maximum(R, 1e-12)[:, :, None]
            cutv = np.maximum(1.0 / self.aspect,
                              R * self.steps[None, :].astype(np.float32) / self.lmax)
            cosN = np.abs(np.einsum("qj,csj->csq", Nq, dv))                    # (C, S, Q)
            cov = (cosN > cutv[:, :, None]).any(axis=1)                         # (C, Q)
            wq = wq_layer[self.layer[idx]]                                      # (C, Q)
            F = (wq * cov).sum(axis=1)                                          # (C,)
            e_unc = np.einsum("csq,cq->cs", cosN, wq * ~cov)                    # (C, S)
            e_all = np.einsum("csq,cq->cs", cosN, wq)                           # (C, S)
            W = self.W[idx]
            has = W > 0
            e_cov = np.where(has[:, None], self.WC[idx] / np.where(has, W, 1.0)[:, None], 0.0)
            g_cov = (F[:, None] * e_cov + e_unc).mean(axis=1)
            G[idx] = np.where(has, g_cov, e_all.mean(axis=1))
            share[idx] = np.where(has, 1.0 - F, 1.0)
        G = np.clip(G, G_MIN, 1.0)
        return TriGthetaResult(G, share, fits, self._stats(fits), None, "fit")

    def _stats(self, fits):
        return {
            "triangles_seen": int(self.n_seen),
            "triangles_in_grid": int(self.n_in_grid),
            "triangles_wood_excluded": int(self.n_wood),
            "bridge_area_fraction": (self.area_bridge / self.area_in_grid
                                     if self.area_in_grid > 0 else 0.0),
            "layers_fitted": sum(f.source in ("fit", "liad") for f in fits),
            "layers_fallback": sum(f.source.startswith("fallback") for f in fits),
            "layers_at_bound": sum(f.at_bound for f in fits),
        }
