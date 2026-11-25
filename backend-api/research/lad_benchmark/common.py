"""Shared definitions for the LAD benchmark: paths, scenes, scan configurations, grids.

Everything that decides WHAT is measured lives here, so the protocol (PROTOCOL.md) can
point at one file. Large data go to example-datasets/lad_benchmark/ (gitignored); the
committed scored tables go to results/.
"""
from __future__ import annotations

import math
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # research/
from research_env import pin_octree_cache, research_octree_root  # noqa: E402

pin_octree_cache("lad_benchmark")

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[1]
REPO = HERE.parents[2]
DATA = REPO / "example-datasets" / "lad_benchmark"
SCENES_DIR = DATA / "scenes"      # canonical beams + truth, one folder per (scene, scan)
RUNS_DIR = DATA / "runs"          # per-tool outputs
TOOLS = DATA / "tools"            # external tools (VoxLAD_RT, AMAPVox, JDK, Maven, R lib)
OUT = HERE / "out"                # per-run JSON (gitignored)
RESULTS = HERE / "results"        # committed scored tables

# Single-threaded everywhere: the machine has crashed from oversubscription before, and
# timings must be comparable across tools.
THREAD_ENV = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
              "VECLIB_MAXIMUM_THREADS": "1", "NUMBA_NUM_THREADS": "1",
              "MKL_NUM_THREADS": "1",
              # Backfill Misses builds a miss octree: keep it out of the desktop app's
              # cache and out of Dropbox (research_env.py).
              "PHYTOGRAPH_OCTREE_CACHE_ROOT": str(research_octree_root("lad_benchmark"))}
MAX_PROCS = 4

LEAF_W = 0.05          # side of the square leaves of the synthetic leaf boxes (m)
VOXEL_SIZES = (0.25, 0.5, 1.0)
BASE_VOXEL = 0.5
SCANNER_HEIGHT = 1.5

# Splits differ only by the random seed: same scene TYPES, different leaves / trees.
SPLIT_SEED = {"dev": 1, "test": 2}


@dataclass(frozen=True)
class ScanConfig:
    """One scanning configuration, applied to every scanner of a scene."""
    name: str
    step_deg: float = 0.1            # angular step in zenith and azimuth
    n_scanners: int = 4              # 4 = ring around the scene; 1 = first of the ring
    rays_per_pulse: int = 1          # 1 = exact single ray (idealized discrete return)
    exit_diameter: float = 0.0       # m (only meaningful with rays_per_pulse > 1)
    divergence_mrad: float = 0.0     # full-angle beam divergence, mrad
    multi: bool = False              # record up to MAX_RETURNS returns per pulse
    pulse_distance_threshold: float = 0.02  # m, the app default for synthetic scans
    range_noise: float = 0.0         # m, Gaussian range noise
    note: str = ""


DIAG_SCANS = ("fine", "noise3", "tls04", "twopos")   # run only when asked for by name (Phytograph G diagnostic)

MAX_RETURNS = 5  # nearest returns kept per pulse: the app's max_returns default, and within
                 # the 7 echoes AMAPVox's shot format holds

# Base configuration plus one-factor-at-a-time departures from it.
SCAN_CONFIGS: Dict[str, ScanConfig] = {c.name: c for c in [
    ScanConfig("base", note="4 positions, 0.1 deg, exact single ray, no noise"),
    ScanConfig("onepos", n_scanners=1, note="a single position: heavy self-occlusion"),
    ScanConfig("coarse", step_deg=0.2, note="half the angular resolution"),
    ScanConfig("noise", range_noise=0.01, note="1 cm range noise"),
    # Phytograph-only diagnostic (not in matrix()): does finer sampling remove the
    # triangulated-G bias? Twice the angular resolution of base.
    ScanConfig("fine", step_deg=0.05, note="twice the angular resolution (G diagnostic)"),
    # Dev-only, post-freeze: a realistic range noise for the triangulated-G work.
    ScanConfig("noise3", range_noise=0.003, note="3 mm range noise (G diagnostic)"),
    ScanConfig("tls04", step_deg=0.04, note="0.04 deg step, a typical TLS setting (G diagnostic)"),
    ScanConfig("twopos", n_scanners=2, note="the first two ring positions (G diagnostic)"),
    # RIEGL VZ-400-like beam: 7 mm exit, 0.35 mrad. Multi-return, recorded the way a real
    # instrument records (no partial-miss row for the escaped energy of a partly hit pulse).
    ScanConfig("multi", rays_per_pulse=100, exit_diameter=0.007, divergence_mrad=0.35,
               multi=True, note="finite footprint, multi-return (VZ-400-like beam)"),
    # A wide beam where most pulses that touch a leaf are only partly intercepted.
    ScanConfig("multiwide", rays_per_pulse=100, exit_diameter=0.007, divergence_mrad=3.0,
               multi=True, note="finite footprint, 3 mrad divergence, multi-return"),
]}


@dataclass
class SceneSpec:
    name: str
    kind: str                     # "box" | "plant" | "row"
    params: dict = field(default_factory=dict)
    wood: bool = False            # keep woody surfaces (second-tier scenes)
    diag: bool = False            # diagnostic scene: base scan only
    dev_only: bool = False        # post-freeze dev research scene: never in matrix()


# Scene TYPES (identical for dev and test; the split sets the seed).
SCENES: Dict[str, SceneSpec] = {s.name: s for s in [
    # Uniform random leaves in a 2 x 2 x 2 m box, spherical leaf angles.
    SceneSpec("box_sph", "box", dict(lad=1.5, dist="spherical")),
    # Same, planophile (de Wit): a G(theta) or zenith error cannot hide behind G = 0.5.
    SceneSpec("box_plano", "box", dict(lad=1.5, dist="planophile")),
    # Two off-center blocks of different density at different heights: catches axis,
    # index-order and coordinate-offset errors that a centred uniform box cannot.
    SceneSpec("asym", "box", dict(blocks=[([0.0, -2.0, 2.0], [1.0, -1.0, 3.0], 2.0),
                                          ([-1.0, 0.5, 0.5], [0.0, 1.0, 1.5], 0.75)],
                                  dist="spherical")),
    SceneSpec("almond", "plant", dict(model="almond", age=1300)),
    SceneSpec("olive", "plant", dict(model="olive", age=1600)),
    SceneSpec("walnut", "plant", dict(model="walnut", age=1000)),
    # Three pistachios 2.5 m apart: crowns touch, so neighbors occlude each other.
    SceneSpec("row", "row", dict(model="pistachio", age=1000, n=3, spacing=2.5)),
    # Second tier: the almond with its wood kept, for the leaf/wood split.
    SceneSpec("almond_wood", "plant", dict(model="almond", age=1300), wood=True),
    # Diagnostics: the same plants with every leaf triangle moved to a uniformly random
    # position inside its own 0.25 m cell (orientation and per-cell leaf area kept), which
    # removes the aggregation of foliage within a cell.
    SceneSpec("almond_shuf", "shuffle", dict(base="almond", cell=0.25), diag=True),
    SceneSpec("olive_shuf", "shuffle", dict(base="olive", cell=0.25), diag=True),
    # Dev-only research scenes added after the protocol was frozen (triangulated-G work,
    # proto_tri_g.py): the spherical box with 2.5 cm and 10 cm leaves, to test that the
    # triangulation's meshability scales with leaf width over point spacing.
    SceneSpec("box_sph_w2", "box", dict(lad=1.5, dist="spherical", leaf_w=0.025), dev_only=True),
    SceneSpec("box_sph_w10", "box", dict(lad=1.5, dist="spherical", leaf_w=0.10), dev_only=True),
    # Dev-only robustness tests of the triangulated-G correction (proto_voxel.py):
    # viewing geometry (far scanners, scanners under the canopy),
    SceneSpec("box_plano_far15", "box", dict(lad=1.5, dist="planophile", standoff=15.0), dev_only=True),
    SceneSpec("box_plano_far30", "box", dict(lad=1.5, dist="planophile", standoff=30.0), dev_only=True),
    SceneSpec("box_erect", "box", dict(lad=1.5, dist="erectophile"), dev_only=True),
    SceneSpec("box_erect_far30", "box", dict(lad=1.5, dist="erectophile", standoff=30.0), dev_only=True),
    SceneSpec("box_plano_under", "box", dict(
        dist="planophile", blocks=[([-1.0, -1.0, 3.0], [1.0, 1.0, 5.0], 1.5)],
        grid=((-2.0, -2.0, 0.0), (4.0, 4.0, 6.0)), under=0.7, n_scanners=2), dev_only=True),
    # preferred leaf azimuth (toward the first ring scanner at compass 45 deg, or the second
    # at 135 deg; math-convention azimuths 45 and -45),
    SceneSpec("box_azim_face", "box", dict(lad=1.5, dist="spherical", facing_az_deg=45.0), dev_only=True),
    SceneSpec("box_azim_edge", "box", dict(lad=1.5, dist="spherical", facing_az_deg=-45.0), dev_only=True),
    # and mixed surfaces: two leaf-angle layers, a ground plane.
    SceneSpec("box_layers", "box", dict(dist="planophile", blocks=[
        ([-1.0, -1.0, 1.0], [1.0, 1.0, 2.0], 1.5, "planophile"),
        ([-1.0, -1.0, 2.0], [1.0, 1.0, 3.0], 1.5, "erectophile")]), dev_only=True),
    SceneSpec("box_sph_ground", "box", dict(lad=1.5, dist="spherical", ground=True), dev_only=True),
    # Test 7 of the revised correction (run_tri_correction.py): dense canopies, scanned
    # from all four positions and from a lopsided two or one.
    SceneSpec("box_sph_dense", "box", dict(lad=4.0, dist="spherical"), dev_only=True),
    SceneSpec("box_plano_dense", "box", dict(lad=4.0, dist="planophile"), dev_only=True),
]}

# The full matrix: every scene at the base scan; the OFAT scan departures on every
# leaf-only scene; the wood scene at the base scan only.
def matrix() -> List[Tuple[str, str]]:
    out = []
    for s in SCENES.values():
        if s.dev_only:
            continue
        if s.wood or s.diag:
            out.append((s.name, "base"))
            continue
        for c in SCAN_CONFIGS:
            if c in DIAG_SCANS:
                continue
            out.append((s.name, c))
    return out


def diag_matrix(scans) -> List[Tuple[str, str]]:
    """(scene, scan) pairs for diagnostic scans asked for by name: every leaf-only,
    non-diagnostic scene."""
    return [(s.name, c) for c in scans if c in DIAG_SCANS
            for s in SCENES.values() if not s.wood and not s.diag and not s.dev_only]


def scene_dir(split: str, scene: str, scan: str) -> Path:
    return SCENES_DIR / split / f"{scene}__{scan}"


def run_dir(tool: str, split: str, scene: str, scan: str) -> Path:
    return RUNS_DIR / tool / split / f"{scene}__{scan}"


@dataclass(frozen=True)
class Grid:
    """Axis-aligned voxel box. ``lo`` and ``size`` are multiples of 1 m (so every voxel
    size in VOXEL_SIZES tiles it exactly) and the floor is square (VoxLAD_RT needs that)."""
    lo: Tuple[float, float, float]
    size: Tuple[float, float, float]

    def dims(self, voxel: float) -> Tuple[int, int, int]:
        n = [int(round(s / voxel)) for s in self.size]
        for s, k in zip(self.size, n):
            assert abs(k * voxel - s) < 1e-9, (self.size, voxel)
        return tuple(n)

    @property
    def hi(self):
        return tuple(a + b for a, b in zip(self.lo, self.size))

    @property
    def center(self):
        return tuple(a + b / 2 for a, b in zip(self.lo, self.size))


def grid_around(lo_xyz, hi_xyz, z_floor: float = 0.0, pad: float = 0.25) -> Grid:
    """Smallest square-floored, whole-meter grid enclosing a bounding box (+pad)."""
    lo = [math.floor(lo_xyz[0] - pad), math.floor(lo_xyz[1] - pad), math.floor(z_floor)]
    hi = [math.ceil(hi_xyz[0] + pad), math.ceil(hi_xyz[1] + pad), math.ceil(hi_xyz[2] + pad)]
    side = max(hi[0] - lo[0], hi[1] - lo[1])
    # widen the shorter horizontal axis symmetrically (whole meters) to make it square
    for ax in (0, 1):
        extra = side - (hi[ax] - lo[ax])
        lo[ax] -= extra // 2
        hi[ax] = lo[ax] + side
    return Grid(tuple(float(v) for v in lo), (float(side), float(side), float(hi[2] - lo[2])))


def scanner_ring(grid: Grid, n: int, standoff: float = 3.0) -> List[List[float]]:
    """Scanners on a circle around the grid, ``standoff`` m beyond its corners, at
    azimuths 45/135/225/315 deg so no scan window straddles azimuth 0."""
    cx, cy, _ = grid.center
    r = 0.5 * math.hypot(grid.size[0], grid.size[1]) + standoff
    az = [math.radians(45 + 90 * i) for i in range(4)][:n]
    return [[cx + r * math.sin(a), cy + r * math.cos(a), grid.lo[2] + SCANNER_HEIGHT] for a in az]


def scene_scanners(spec: "SceneSpec", grid: Grid, n: int) -> List[List[float]]:
    """Scanner positions for a scene: the standard ring unless the scene's params say
    otherwise (dev-only geometry tests): ``standoff`` (m beyond the grid corners) or
    ``under`` = radius (m) of a ring of scanners under the canopy, inside the footprint;
    ``n_scanners`` caps how many."""
    p = spec.params
    n = min(n, p.get("n_scanners", n))
    if p.get("under"):
        cx, cy, _ = grid.center
        r = p["under"]
        az = [math.radians(45 + 90 * i) for i in range(4)][:n]
        return [[cx + r * math.sin(a), cy + r * math.cos(a), grid.lo[2] + SCANNER_HEIGHT]
                for a in az]
    return scanner_ring(grid, n, p.get("standoff", 3.0))


def thread_env(extra: dict | None = None) -> dict:
    env = dict(os.environ)
    env.update(THREAD_ENV)
    if extra:
        env.update(extra)
    return env
