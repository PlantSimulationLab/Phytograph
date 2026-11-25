"""Compute time and accuracy of Phytograph, TreeQSM, AdTree and raycloudtools on
the Demol harvest trees (same machine, same clouds, single-threaded, one tree
and one tool at a time).

Tools are built locally under example-datasets/qsm_benchmark/tools/ (see
README.md, "Compute time"). Subcommands, run from backend-api/:

    venv/bin/python research/qsm_benchmark/compete.py prepare
    venv/bin/python research/qsm_benchmark/compete.py phytograph [--config full|r60]
    venv/bin/python research/qsm_benchmark/compete.py adtree
    venv/bin/python research/qsm_benchmark/compete.py raycloud
    venv/bin/python research/qsm_benchmark/compete.py treeqsm      # runs MATLAB
    venv/bin/python research/qsm_benchmark/compete.py summary

Each run writes out/compete/<tool>[_<config>].csv: tree, n_points, seconds,
volume_m3, ok. What is timed:
  phytograph -- main._qsm_pipeline in-process (input already in memory);
  treeqsm    -- treeqsm(P, inputs) in-process, MATLAB -singleCompThread, with
                each tree's published optimal inputs (qsm.rundata.inputs);
  adtree     -- the AdTree process wall time (reads its .xyz input itself);
  raycloud   -- the `rayextract trees` process wall time (reads its ray cloud
                itself); the xyz -> ray cloud import is timed separately.
"""

from __future__ import annotations

import argparse
import csv
import os
import platform
import struct
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

# Keep backend octrees out of the desktop app's cache (research_env.py).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research_env import pin_octree_cache  # noqa: E402
pin_octree_cache("qsm_compete")

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[1]
REPO = BACKEND.parent
DATA = REPO / "example-datasets" / "qsm_benchmark" / "demol2021"
CLOUDS = DATA / "clouds" / "pointclouds_clean"
TOOLS = REPO / "example-datasets" / "qsm_benchmark" / "tools"
OUT = HERE / "out" / "compete"
INP = OUT / "inputs"
ADTREE = TOOLS / "AdTree/build/bin/AdTree.app/Contents/MacOS/AdTree"
RAYBIN = TOOLS / "raycloudtools/build/raycloudtools"
MATLAB = Path("/Applications/MATLAB_R2026a.app/bin/matlab")
SINGLE = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1",
          "VECLIB_MAXIMUM_THREADS": "1", "NUMBA_NUM_THREADS": "1"}


def trees() -> list[str]:
    return sorted(p.stem for p in CLOUDS.glob("*.txt"))


def write_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def _ply_points(path: Path, p: np.ndarray) -> None:
    with open(path, "wb") as f:
        f.write(f"ply\nformat binary_little_endian 1.0\nelement vertex {len(p)}\n"
                "property float x\nproperty float y\nproperty float z\nend_header\n".encode())
        f.write(p.astype("<f4").tobytes())


def _ply_ground(path: Path, p: np.ndarray, spacing: float = 0.2, pad: float = 1.0) -> None:
    """A flat binary ground mesh just under the tree base, with vertices every
    `spacing` m: rayextract grows trees from ground-mesh vertices."""
    z0 = p[:, 2].min() - 0.02
    lo, hi = p[:, :2].min(0) - pad, p[:, :2].max(0) + pad
    xs, ys = np.arange(lo[0], hi[0] + spacing, spacing), np.arange(lo[1], hi[1] + spacing, spacing)
    X, Y = np.meshgrid(xs, ys, indexing="ij")
    V = np.c_[X.ravel(), Y.ravel(), np.full(X.size, z0)].astype("<f4")
    ny = len(ys)
    F = [(3, a, a + ny, a + ny + 1) for i in range(len(xs) - 1) for j in range(ny - 1)
         for a in [i * ny + j]] + \
        [(3, a, a + ny + 1, a + 1) for i in range(len(xs) - 1) for j in range(ny - 1)
         for a in [i * ny + j]]
    with open(path, "wb") as f:
        f.write(f"ply\nformat binary_little_endian 1.0\nelement vertex {len(V)}\n"
                "property float x\nproperty float y\nproperty float z\n"
                f"element face {len(F)}\nproperty list int int vertex_indices\nend_header\n".encode())
        f.write(V.tobytes())
        f.write(np.asarray(F, "<i4").tobytes())


def prepare() -> None:
    """Per tree: recentred xyz (.npy for Python, .xyz for AdTree, .txt for
    MATLAB), a binary ply and ground mesh for raycloudtools."""
    INP.mkdir(parents=True, exist_ok=True)
    for t in trees():
        p = np.loadtxt(CLOUDS / f"{t}.txt", usecols=(0, 1, 2))
        p = p - [p[:, 0].mean(), p[:, 1].mean(), p[:, 2].min()]
        np.save(INP / f"{t}.npy", p)
        np.savetxt(INP / f"{t}.xyz", p, fmt="%.4f")
        _ply_points(INP / f"{t}.ply", p)
        _ply_ground(INP / f"{t}_ground.ply", p)
        print(t, len(p), flush=True)


def run_phytograph(config: str) -> None:
    os.environ.update(SINGLE)
    sys.path.insert(0, str(BACKEND))
    sys.path.insert(0, str(HERE))
    os.chdir(BACKEND)
    import main
    from qsm.thin import thin_points
    rows = []
    for t in trees():
        p = np.load(INP / f"{t}.npy")
        if config == "r60":
            p = thin_points(p, 60_000, 0)
        t0 = time.perf_counter()
        try:
            q, m = main._qsm_pipeline(p, main.QSMBuildRequest(), lambda f, s: None)
            vol, ok = m.total_woody_volume_m3, True
        except Exception:
            vol, ok = float("nan"), False
        dt = time.perf_counter() - t0
        rows.append(dict(tree=t, n_points=len(p), seconds=round(dt, 3), volume_m3=vol, ok=ok))
        print(t, len(p), f"{dt:.1f}s", flush=True)
    write_csv(OUT / f"phytograph_{config}.csv", rows)


def _adtree_volume(skel: Path) -> float:
    """Sum of truncated cones along the skeleton edges (per-vertex radius)."""
    raw = skel.read_bytes()
    head, body = raw.split(b"end_header\n", 1)
    nv = int(next(l for l in head.decode().splitlines() if l.startswith("element vertex")).split()[-1])
    ne = int(next(l for l in head.decode().splitlines() if l.startswith("element edge")).split()[-1])
    v = np.frombuffer(body, dtype="<f4", count=nv * 4).reshape(nv, 4)
    # Each edge: uint32 count (= 2) + two int32 vertex indices = 12 bytes.
    e = np.frombuffer(body, dtype=np.dtype([("n", "<u4"), ("a", "<i4"), ("b", "<i4")]),
                      offset=nv * 16, count=ne)
    assert np.all(e["n"] == 2), "unexpected AdTree skeleton edge layout"
    a, b = v[e["a"]], v[e["b"]]
    L = np.linalg.norm(a[:, :3] - b[:, :3], axis=1)
    r1, r2 = a[:, 3], b[:, 3]
    return float(np.sum(np.pi * L * (r1 * r1 + r1 * r2 + r2 * r2) / 3.0))


def run_adtree(rescore: bool = False) -> None:
    """AdTree exits nonzero even after writing its outputs, so success is
    judged by the skeleton file. ``rescore`` recomputes volumes from existing
    outputs, keeping the recorded times."""
    work = OUT / "adtree_out"
    work.mkdir(parents=True, exist_ok=True)
    old = {r["tree"]: r for r in csv.DictReader(open(OUT / "adtree.csv"))} if rescore else {}
    rows = []
    for t in trees():
        if rescore:
            dt = float(old[t]["seconds"])
        else:
            t0 = time.perf_counter()
            subprocess.run([str(ADTREE), str(INP / f"{t}.xyz"), str(work), "-s"],
                           capture_output=True, text=True, env={**os.environ, **SINGLE})
            dt = time.perf_counter() - t0
        skel = work / f"{t}_skeleton.ply"
        ok = skel.exists()
        vol = _adtree_volume(skel) if ok else float("nan")
        rows.append(dict(tree=t, n_points=sum(1 for _ in open(INP / f"{t}.xyz")),
                         seconds=round(dt, 3), volume_m3=vol, ok=ok))
        print(t, f"{dt:.1f}s", f"{vol:.3f}", flush=True)
    write_csv(OUT / "adtree.csv", rows)


def _raycloud_volume(trees_txt: Path) -> float:
    """Sum over segments of pi r^2 |x - x_parent| (treetools' convention)."""
    vol = 0.0
    for line in trees_txt.read_text().splitlines():
        if not line or line.startswith("#") or line.startswith("x,"):
            continue
        v = np.array([float(x) for x in line.replace(",", " ").split()]).reshape(-1, 6)
        for i, (x, y, z, r, par, _sec) in enumerate(v):
            if par >= 0:
                vol += np.pi * r * r * float(np.linalg.norm(v[int(par), :3] - (x, y, z)))
    return vol


def run_raycloud() -> None:
    work = OUT / "raycloud_out"
    work.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, **SINGLE}
    rows = []
    for t in trees():
        for f in (f"{t}.ply", f"{t}_ground.ply"):
            (work / f).write_bytes((INP / f).read_bytes())
        t0 = time.perf_counter()
        subprocess.run([str(RAYBIN / "rayimport/rayimport-0.1.0"), f"{t}.ply", "ray", "0,0,-10",
                        "--max_intensity", "0"], cwd=work, capture_output=True, env=env)
        t_imp = time.perf_counter() - t0
        t0 = time.perf_counter()
        r = subprocess.run([str(RAYBIN / "rayextract/rayextract-0.1.0"), "trees",
                            f"{t}_raycloud.ply", f"{t}_ground.ply"],
                           cwd=work, capture_output=True, text=True, env=env)
        dt = time.perf_counter() - t0
        out = work / f"{t}_raycloud_trees.txt"
        vol = _raycloud_volume(out) if out.exists() else float("nan")
        ok = r.returncode == 0 and vol > 0
        rows.append(dict(tree=t, n_points=None, seconds=round(dt, 3), import_seconds=round(t_imp, 3),
                         volume_m3=vol, ok=ok))
        print(t, f"{dt:.2f}s (+{t_imp:.2f}s import)", f"{vol:.3f}", flush=True)
    write_csv(OUT / "raycloud.csv", rows)


TREEQSM_M = r"""
addpath(genpath('{src}'));
addpath('{shims}');  % pdist2 (Euclidean) without the Statistics toolbox
maxNumCompThreads(1);
fid = fopen('{out}', 'a');
names = {names};
for k = 1:numel(names)
    t = names{{k}};
    P = load(fullfile('{inp}', [t '.txt']));
    S = load(fullfile('{qsms}', [t '.mat']));
    in = S.qsm.rundata.inputs;
    in.savemat = 0; in.savetxt = 0; in.plot = 0; in.disp = 0; in.name = t;
    ok = 1; vol = NaN;
    tic;
    try
        Q = treeqsm(P, in);
        vol = Q.treedata.TotalVolume / 1000;
    catch err
        ok = 0; disp(err.message);
    end
    dt = toc;
    fprintf(fid, '%s,%d,%.3f,%.6f,%d\n', t, size(P,1), dt, vol, ok);
    fprintf('%s %d pts %.1f s vol %.3f\n', t, size(P,1), dt, vol);
end
fclose(fid);
"""


def run_treeqsm() -> None:
    """Writes .txt copies MATLAB can load(), then one -singleCompThread session
    over the trees not yet in treeqsm.csv (MATLAB R2026a's JIT crashed once
    mid-run; rerunning resumes)."""
    out = OUT / "treeqsm.csv"
    if not out.exists():
        out.write_text("tree,n_points,seconds,volume_m3,ok\n")
    done = {r["tree"] for r in csv.DictReader(open(out))}
    todo = [t for t in trees() if t not in done]
    if not todo:
        return
    for t in todo:
        txt = INP / f"{t}.txt"
        if not txt.exists():
            np.savetxt(txt, np.load(INP / f"{t}.npy"), fmt="%.4f")
    script = OUT / "run_treeqsm.m"
    script.write_text(TREEQSM_M.format(
        src=TOOLS / "TreeQSM/src", shims=TOOLS / "matlab_shims", out=OUT / "treeqsm.csv", inp=INP, qsms=DATA / "qsms",
        names="{" + ",".join(f"'{t}'" for t in todo) + "}"))
    subprocess.run([str(MATLAB), "-nodisplay", "-nosplash", "-singleCompThread",
                    "-batch", f"run('{script}')"], check=False)


def summary() -> None:
    import analyze_demol as A
    harvest = A.load_harvest()
    print(f"machine: {platform.machine()} {platform.platform()}")
    print(f"{'tool':18s} {'n':>3s} {'ok':>3s} {'median s':>9s} {'mean s':>8s} {'total min':>9s} "
          f"{'bias%':>7s} {'MAPE%':>6s} {'CCC':>5s}")
    for name in ["phytograph_r60", "phytograph_full", "treeqsm", "adtree", "raycloud"]:
        p = OUT / f"{name}.csv"
        if not p.exists():
            continue
        rows = [r for r in csv.DictReader(open(p)) if r["tree"] in harvest]
        sec = np.array([float(r["seconds"]) for r in rows])
        good = [r for r in rows if r["ok"] in ("True", "1") and np.isfinite(float(r["volume_m3"]))]
        est = np.array([float(r["volume_m3"]) for r in good])
        ref = np.array([float(harvest[r["tree"]]["Volume_total_tree_harvested"]) / 1000 for r in good])
        s = A.stats(est, ref) if len(good) > 2 else None
        print(f"{name:18s} {len(rows):3d} {len(good):3d} {np.median(sec):9.2f} {sec.mean():8.2f} "
              f"{sec.sum()/60:9.1f} " + (f"{s['rel_bias_pct']:+7.1f} {s['mape_pct']:6.1f} {s['ccc']:5.2f}"
                                          if s else ""))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["prepare", "phytograph", "adtree", "raycloud", "treeqsm", "summary"])
    ap.add_argument("--config", default="full", choices=["full", "r60"])
    ap.add_argument("--rescore", action="store_true", help="adtree: rescore existing outputs")
    a = ap.parse_args()
    sys.path.insert(0, str(HERE))
    {"prepare": prepare, "adtree": lambda: run_adtree(a.rescore), "raycloud": run_raycloud, "treeqsm": run_treeqsm,
     "summary": summary}.get(a.cmd, lambda: run_phytograph(a.config))()
