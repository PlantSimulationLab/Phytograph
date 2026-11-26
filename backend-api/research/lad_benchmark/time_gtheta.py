"""Phytograph LAD time with each triangulated-G estimator, as time_tools.py times it:
each leaf-only scene, base scan, 0.5 m voxels, single-threaded, auto-Lmax triangulation
plus inversion, in-process. Run with nothing else on the machine.

    venv/bin/python research/lad_benchmark/time_gtheta.py --split test
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import BACKEND, RESULTS, SCENES, THREAD_ENV  # noqa: E402

LEAF_SCENES = [s for s, spec in SCENES.items() if not spec.wood and not spec.diag and not spec.dev_only]


def main_cli():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--split", required=True)
    args = ap.parse_args()
    os.environ.update(THREAD_ENV)
    sys.path.insert(0, str(BACKEND))
    import main  # noqa: E402
    import run_phytograph as rp
    rows = []
    for scene in LEAF_SCENES:
        rp.export_phyto_inputs(args.split, scene, "base")
        rec = dict(split=args.split, scene=scene)
        for cfg in ("tri", "tri_liad", "tri", "tri_liad"):      # twice each, keep the second
            _, entries, grid = rp._request(main, args.split, scene, "base", 0.5, cfg)
            a = time.perf_counter()
            est = rp.auto_lmax(main, entries, grid)
            req, _, _ = rp._request(main, args.split, scene, "base", 0.5, cfg, lmax=est.get("lmax"))
            res = main._do_lad_computation(req)
            rec[f"{cfg}_s"] = time.perf_counter() - a
            assert res["success"], res.get("error")
        rows.append(rec)
        print(rec, flush=True)
    df = pd.DataFrame(rows)
    df.to_csv(RESULTS / f"{args.split}_time_gtheta.csv", index=False, float_format="%.3f")
    print(df[["tri_s", "tri_liad_s"]].median().round(2).to_dict())


if __name__ == "__main__":
    main_cli()
