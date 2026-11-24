"""Generate synthetic leaf-off trees with exact ground truth for the QSM benchmark.

Each tree is grown with Helios PlantArchitecture (PyHelios) to a target age with a
fixed seed, defoliated, and its exact woody structure exported as a ground-truth
topology JSON in the schema ``qsm.validation.gt_io`` parses (one cylinder per
internode segment, true Helios shoot ``rank``). Fruit, peduncles and flowers are
then deleted and the tree is ray-traced by the Helios LiDAR plugin from four
scanner positions 90 degrees apart, at several scan settings.

Output (per tree, in example-datasets/qsm_benchmark/helios/):
    <tree>_topology.json
    <tree>__<scan>_cloud_<0..3>.xyz        (x y z, metres)
    <tree>.json                            (generation metadata)

Scan settings (RIEGL VZ-400-like beam: 7 mm exit diameter, 0.35 mrad divergence;
first-return single-return mode):
    hi      0.04 deg angular step, 5 mm range noise
    lo      0.08 deg angular step, 5 mm range noise
    hinoisy 0.04 deg angular step, 15 mm range noise

Usage (from backend-api/):
    venv/bin/python research/qsm_benchmark/make_helios_trees.py --jobs 3
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
OUT = REPO / "example-datasets" / "qsm_benchmark" / "helios"

YEAR = 365
# (species, age in years). Woody species from the Helios plant library.
TREES = [
    ("almond", 3), ("almond", 6), ("almond", 10),
    ("apple", 3), ("apple", 6),
    ("walnut", 3), ("walnut", 6),  # walnut stops growing after ~6 y: 10 y == 6 y
    ("olive", 3), ("olive", 6),
    ("pistachio", 3), ("pistachio", 6),
    ("easternredbud", 3), ("easternredbud", 10),
]
SEED = 1

SCANS = {
    "hi": dict(step_deg=0.04, range_noise=0.005),
    "lo": dict(step_deg=0.08, range_noise=0.005),
    "hinoisy": dict(step_deg=0.04, range_noise=0.015),
}
EXIT_DIAMETER = 0.007
DIVERGENCE = 0.35e-3
SCANNER_HEIGHT = 1.5


def tree_name(species: str, years: int) -> str:
    return f"{species}_{years}y"


def extract_ground_truth(pa, pid) -> dict:
    """One cylinder per internode segment of every shoot, with the shoot's rank.
    parent_cyl_id is left for gt_io to derive (nearest parent-shoot cylinder)."""
    shoots, cylinders = [], []
    cyl_id = 0
    for sid in pa.getAllShootIDs(pid):
        topo = pa.getShoot(pid, sid)
        verts = np.asarray(pa.getShootInternodeVertices(pid, sid), dtype=float)
        radii = np.asarray(pa.getShootInternodeRadii(pid, sid), dtype=float)
        if len(verts) < 2:
            continue
        rank = int(topo["rank"])
        length = float(np.linalg.norm(np.diff(verts, axis=0), axis=1).sum())
        shoots.append({
            "shoot_id": int(sid), "rank": rank,
            "parent_shoot_id": int(topo["parent_shoot_id"]),
            "parent_node_index": int(topo["parent_node_index"]),
            "base_position": verts[0].tolist(),
            "child_shoot_ids": [int(c) for c in pa.getShootChildIDs(pid, sid)],
            "length": length,
        })
        for i in range(len(verts) - 1):
            a, b = verts[i], verts[i + 1]
            if np.linalg.norm(b - a) < 1e-6:
                continue
            # Radius of the segment: mean of its two vertex radii.
            r = 0.5 * (radii[i] + radii[min(i + 1, len(radii) - 1)])
            cylinders.append({
                "cyl_id": cyl_id, "shoot_id": int(sid), "rank": rank,
                "phytomer_index": i, "segment_index": 0,
                "start": a.tolist(), "end": b.tolist(), "radius": float(r),
            })
            cyl_id += 1
    return {"shoots": shoots, "cylinders": cylinders}


def scanner_layout(cyl: list[dict]) -> tuple[list[list[float]], np.ndarray, np.ndarray]:
    pts = np.array([c["start"] for c in cyl] + [c["end"] for c in cyl])
    lo, hi = pts.min(axis=0), pts.max(axis=0)
    centre = 0.5 * (lo + hi)
    height = hi[2] - lo[2]
    crown = 0.5 * max(hi[0] - lo[0], hi[1] - lo[1])
    dist = crown + max(3.0, 1.0 * height)
    origins = [[centre[0] + dist * math.cos(a), centre[1] + dist * math.sin(a),
                lo[2] + SCANNER_HEIGHT] for a in np.deg2rad([0, 90, 180, 270])]
    return origins, lo, hi


def angular_window(origin, lo, hi, pad_deg=3.0):
    """Zenith/azimuth window (radians) covering the tree's bounding box."""
    corners = np.array([[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1])
                        for z in (lo[2], hi[2])]) - np.asarray(origin)
    r = np.linalg.norm(corners, axis=1)
    zen = np.arccos(np.clip(corners[:, 2] / r, -1, 1))
    # Helios azimuth: 0 = +y, 90 deg = +x (compass), phi_min must be in [0, 2pi).
    az = np.arctan2(corners[:, 0], corners[:, 1])
    az_c = math.atan2(np.mean(np.sin(az)), np.mean(np.cos(az)))
    daz = np.angle(np.exp(1j * (az - az_c)))
    pad = math.radians(pad_deg)
    phi0 = (az_c + daz.min() - pad) % (2 * math.pi)
    span = (daz.max() - daz.min()) + 2 * pad
    return ((max(0.0, zen.min() - pad), min(math.pi, zen.max() + pad)),
            (phi0, phi0 + span))


def build_tree(species: str, years: int, out_dir: str) -> dict:
    from pyhelios import Context, LiDARCloud, PlantArchitecture
    from pyhelios.wrappers.DataTypes import vec3

    name = tree_name(species, years)
    out = Path(out_dir)
    t0 = time.perf_counter()
    meta = {"tree": name, "species": species, "age_years": years, "seed": SEED,
            "scans": {}}
    with Context() as ctx:
        ctx.seedRandomGenerator(SEED)
        with PlantArchitecture(ctx) as pa:
            pa.loadPlantModelFromLibrary(species)
            pid = pa.buildPlantInstanceFromLibrary(base_position=vec3(0, 0, 0),
                                                   age=years * YEAR)
            pa.removePlantLeaves(pid)
            gt = extract_ground_truth(pa, pid)
            non_wood = (pa.getPlantPeduncleObjectIDs(pid) + pa.getPlantFruitObjectIDs(pid)
                        + pa.getPlantFlowerObjectIDs(pid) + pa.getPlantPetioleObjectIDs(pid))
        # PlantArchitecture is closed: deleting objects can no longer break it.
        if non_wood:
            ctx.deleteObject(non_wood)

        origins, lo, hi = scanner_layout(gt["cylinders"])
        topo = {"units": "meters", "seed": SEED, "plant_age": years * YEAR,
                "species": species, "scanner_positions": origins, **gt}
        (out / f"{name}_topology.json").write_text(json.dumps(topo))
        r = np.array([c["radius"] for c in gt["cylinders"]])
        L = np.array([np.linalg.norm(np.subtract(c["end"], c["start"]))
                      for c in gt["cylinders"]])
        meta.update(height_m=float(hi[2] - lo[2]), n_shoots=len(gt["shoots"]),
                    n_cylinders=len(r), max_rank=int(max(c["rank"] for c in gt["cylinders"])),
                    volume_m3=float(np.sum(np.pi * r ** 2 * L)), length_m=float(L.sum()),
                    base_radius_m=float(r.max()), scanner_positions=origins)

        for scan_name, sp in SCANS.items():
            step = math.radians(sp["step_deg"])
            counts = []
            for k, origin in enumerate(origins):
                (z0, z1), (p0, p1) = angular_window(origin, lo, hi)
                with LiDARCloud() as lidar:
                    lidar.disableMessages()
                    lidar.addScan(origin=origin,
                                  Ntheta=max(2, int(round((z1 - z0) / step))),
                                  theta_range=(z0, z1),
                                  Nphi=max(2, int(round((p1 - p0) / step))),
                                  phi_range=(p0, p1),
                                  exit_diameter=EXIT_DIAMETER,
                                  beam_divergence=DIVERGENCE,
                                  range_noise_stddev=sp["range_noise"])
                    lidar.syntheticScan(ctx, record_misses=False, append=False)
                    xyz, _ = lidar.getHitsXYZRGBArrays()
                xyz = np.asarray(xyz, dtype=np.float64)
                np.savetxt(out / f"{name}__{scan_name}_cloud_{k}.xyz", xyz, fmt="%.4f")
                counts.append(int(len(xyz)))
            meta["scans"][scan_name] = {**sp, "points_per_scan": counts}
    meta["seconds"] = time.perf_counter() - t0
    (out / f"{name}.json").write_text(json.dumps(meta, indent=1))
    return meta


def main_cli() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--trees", nargs="*", help="subset, e.g. almond_3y")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    todo = [(s, y) for s, y in TREES
            if (not args.trees or tree_name(s, y) in args.trees)
            and (args.force or not (OUT / f"{tree_name(s, y)}.json").exists())]
    # Largest trees first so the long jobs start early.
    todo.sort(key=lambda t: -t[1])
    print(f"{len(todo)} trees -> {OUT}", flush=True)
    with ProcessPoolExecutor(max_workers=args.jobs) as ex:
        futs = {ex.submit(build_tree, s, y, str(OUT)): (s, y) for s, y in todo}
        for f in as_completed(futs):
            s, y = futs[f]
            try:
                m = f.result()
                print(f"{m['tree']:18s} h={m['height_m']:.2f}m cyl={m['n_cylinders']} "
                      f"vol={m['volume_m3']:.4f}m3 pts(hi)={sum(m['scans']['hi']['points_per_scan'])} "
                      f"t={m['seconds']:.0f}s", flush=True)
            except Exception as e:
                print(f"{tree_name(s, y)} FAILED: {e!r}", flush=True)


if __name__ == "__main__":
    main_cli()
