"""The crown table (phytograph/_crowns.py) against src/shared/crownCsv.contract.json,
which vitest generates from and asserts against crownExport.ts: the CSV byte
for byte and the alpha crowns' mesh file names. No backend."""
from __future__ import annotations

import json
from pathlib import Path

from phytograph import _crowns

ROOT = Path(__file__).resolve().parents[2]
DOC = json.loads((ROOT / "src" / "shared" / "crownCsv.contract.json").read_text())


def test_crown_csv_and_mesh_names_match_the_app():
    inp, used, rows, names = DOC["input"], set(), [], []
    for r in inp["rows"]:
        c = r["crown"]
        name = (_crowns.mesh_file_name(inp["base"], r["scan_name"], c["tree_instance_id"],
                                       inp["mesh_format"], used) if c["shape"] == "alpha" else None)
        names.append(name)
        rows.append((r["scan_name"], c, name))
    assert names == DOC["outputs"]["mesh_files"]
    assert _crowns.crown_csv(rows, inp["strictness"]) == DOC["outputs"]["csv"]
