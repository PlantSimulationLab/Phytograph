"""Export the cylinder tables of the Demol TreeQSM .mat files to CSV, with
rTwig's TreeQSM column names, because rTwig 1.0.2's import_qsm() fails on these
TreeQSM v2.3 files. Output: out/demol/treeqsm_cyl/<tree>.csv
Usage (from backend-api/): venv/bin/python research/qsm_benchmark/export_treeqsm_cylinders.py
"""
from pathlib import Path

import numpy as np
import scipy.io as sio

HERE = Path(__file__).resolve().parent
QSMS = HERE.parents[2] / "example-datasets" / "qsm_benchmark" / "demol2021" / "qsms"
OUT = HERE / "out" / "demol" / "treeqsm_cyl"
OUT.mkdir(parents=True, exist_ok=True)

for f in sorted(QSMS.glob("*.mat")):
    q = sio.loadmat(f, squeeze_me=True, struct_as_record=False)["qsm"]
    c = q.cylinder
    cols = {
        "radius": c.radius, "length": c.length,
        "start.x": c.start[:, 0], "start.y": c.start[:, 1], "start.z": c.start[:, 2],
        "axis.x": c.axis[:, 0], "axis.y": c.axis[:, 1], "axis.z": c.axis[:, 2],
        "parent": c.parent, "extension": c.extension, "added": c.added,
        "UnmodRadius": c.UnmodRadius, "branch": c.branch,
        "BranchOrder": c.BranchOrder, "PositionInBranch": c.PositionInBranch,
    }
    arr = np.column_stack([np.asarray(v, dtype=float) for v in cols.values()])
    np.savetxt(OUT / f"{f.stem}.csv", arr, delimiter=",", header=",".join(cols),
               comments="", fmt="%.8g")
    vol = float(np.sum(np.pi * c.radius ** 2 * c.length))
    print(f"{f.stem:8s} {len(c.radius):6d} cyl  vol {vol:.3f} m3  "
          f"treedata {q.treedata.TotalVolume / 1000:.3f} m3")
