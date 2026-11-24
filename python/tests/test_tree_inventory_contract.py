"""Inventory.stand_summary() and the app-layout CSVs (phytograph/_inventory.py)
against src/shared/treeInventory.contract.json, which vitest generates from and
asserts against the renderer's standSummary.ts / treeInventory.ts. The CSVs
byte for byte; summaries to 1e-12. No backend."""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from phytograph import QSM, Inventory, TreeQSMs

ROOT = Path(__file__).resolve().parents[2]
DOC = json.loads((ROOT / "src" / "shared" / "treeInventory.contract.json").read_text())
INP, OUT = DOC["input"], DOC["outputs"]
EDITS = {int(k): v for k, v in INP["edits"].items()}

KW = {  # the contract's StandSettings in Inventory.stand_summary()'s keywords
    name: dict(min_dbh_cm=s["minDbhCm"], plot_area_m2=s["plotAreaM2"],
               exclude_dead=s["excludeDead"], dbh_class_cm=s["dbhClassCm"],
               height_class_m=s["heightClassM"], biomass=s["biomassMethod"],
               wood_density=s["woodDensity"], jenkins_group=s["jenkinsGroup"])
    for name, s in DOC["settings"].items()}


def _inv() -> Inventory:
    return Inventory(trees=INP["trees"], stem_curve=INP["stem_curve"], stand=INP["stand"],
                     warnings=[])


def _qsms() -> TreeQSMs:
    out = TreeQSMs()
    out.records = INP["qsm_records"]
    for r in INP["qsm_records"]:
        if r["success"]:
            out[r["tree_id"]] = QSM._from(r, tree_id=r["tree_id"])
    return out


def _same(got, want, where):
    if isinstance(want, dict):
        assert set(got) == set(want), where
        for k in want:
            _same(got[k], want[k], f"{where}.{k}")
    elif isinstance(want, list):
        assert len(got) == len(want), where
        for i, (g, w) in enumerate(zip(got, want)):
            _same(g, w, f"{where}[{i}]")
    elif want is None or isinstance(want, (str, bool)):
        assert got == want, f"{where}: {got!r} != {want!r}"
    else:
        assert math.isclose(got, want, rel_tol=1e-12, abs_tol=1e-12), f"{where}: {got} != {want}"


@pytest.mark.parametrize("name", sorted(KW))
def test_stand_summary_and_csv_match_the_app(name, tmp_path):
    inv = _inv()
    got = inv.stand_summary(qsms=_qsms(), edits=EDITS, **KW[name])
    _same(got, OUT["stand"][name]["summary"], name)
    p = inv.to_stand_csv(tmp_path / "s.csv", scan_name=INP["scan_name"], qsms=_qsms(),
                         edits=EDITS, **KW[name])
    assert p.read_text() == OUT["stand"][name]["csv"]


def test_tree_list_csv_matches_the_app(tmp_path):
    s = KW["chave_entered_area"]
    p = _inv().to_tree_list_csv(tmp_path / "t.csv", scan_name=INP["scan_name"], edits=EDITS,
                                qsms=_qsms(), biomass=s["biomass"], wood_density=s["wood_density"],
                                jenkins_group=s["jenkins_group"], min_dbh_cm=s["min_dbh_cm"],
                                exclude_dead=s["exclude_dead"])
    assert p.read_text() == OUT["tree_list_csv"]
    plain = _inv().to_tree_list_csv(tmp_path / "plain.csv", scan_name=INP["scan_name"])
    assert plain.read_text() == OUT["tree_list_plain_csv"]


def test_stem_curve_and_qsm_csvs_match_the_app(tmp_path):
    assert _inv().to_stem_curve_csv(tmp_path / "sc.csv", scan_name=INP["scan_name"]) \
        .read_text() == OUT["stem_curve_csv"]
    assert Inventory.to_tree_qsm_csv(tmp_path / "q.csv", _qsms(), scan_name=INP["scan_name"]) \
        .read_text() == OUT["tree_qsm_csv"]
    assert _qsms().failed == {99: 'too few points, "3"'}
