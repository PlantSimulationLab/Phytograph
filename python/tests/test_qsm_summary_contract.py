"""QSM.summary() (phytograph/_qsm_summary.py) against
src/shared/qsmSummary.contract.json, which vitest generates from and asserts
against the renderer's qsmDistributions.ts: the numbers the app's QSM results
window shows. Keys, lengths, booleans and labels exact; numbers to rounding
(acos may differ in the last bit). No backend."""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from phytograph import QSM

ROOT = Path(__file__).resolve().parents[2]
DOC = json.loads((ROOT / "src" / "shared" / "qsmSummary.contract.json").read_text())


def _same(got, want, where="summary"):
    if isinstance(want, dict):
        assert isinstance(got, dict) and set(got) == set(want), f"{where}: keys {set(got) ^ set(want)}"
        for k in want:
            _same(got[k], want[k], f"{where}.{k}")
    elif isinstance(want, list):
        assert isinstance(got, list) and len(got) == len(want), f"{where}: length"
        for i, (g, w) in enumerate(zip(got, want)):
            _same(g, w, f"{where}[{i}]")
    elif want is None:
        assert got is None or (isinstance(got, float) and math.isnan(got)), f"{where}: {got!r}"
    elif isinstance(want, bool) or isinstance(want, str):
        assert got == want, f"{where}: {got!r} != {want!r}"
    else:
        assert not isinstance(got, bool) and math.isclose(got, want, rel_tol=1e-12, abs_tol=1e-12), \
            f"{where}: {got!r} != {want!r}"


def test_summary_matches_the_app():
    q = QSM(cylinders=DOC["input"]["cylinders"], shoots=DOC["input"]["shoots"], metrics={})
    got = json.loads(json.dumps(q.summary(), allow_nan=True).replace("NaN", "null"))
    _same(got, DOC["output"])


def test_dbh_is_never_extrapolated():
    q = QSM(cylinders=DOC["input"]["cylinders"], shoots=DOC["input"]["shoots"], metrics={})
    assert q.summary(breast_height_m=1.3)["dbh_mm"] == pytest.approx(DOC["output"]["dbh_mm"])
    assert q.summary(breast_height_m=50.0)["dbh_mm"] is None
    assert len(q.summary(angle_bins=9)["branch_angle_histogram"]["counts"]) == 9
