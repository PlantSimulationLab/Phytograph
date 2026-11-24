"""Trajectory.from_text against src/shared/poseText.contract.json, which vitest
generates from and asserts against the renderer's parsePoseStreamCsv: the same
poses for every accepted text (to rounding), the same message for every
refused one. No backend."""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from phytograph import PhytographError, Trajectory

ROOT = Path(__file__).resolve().parents[2]
CASES = json.loads((ROOT / "src" / "shared" / "poseText.contract.json").read_text())["cases"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_parses_as_the_app_parses(case):
    kw = {} if "euler_in_degrees" not in case else {"euler_in_degrees": case["euler_in_degrees"]}
    want = case["expected"]
    if "error" in want:
        with pytest.raises(PhytographError) as e:
            Trajectory.from_text(case["text"], **kw)
        assert str(e.value) == want["error"]
        return
    t = Trajectory.from_text(case["text"], **kw)
    assert len(t) == len(want["poses"])
    for row, p in zip(t.poses, want["poses"]):
        for v, k in zip(row, ("t", "x", "y", "z", "qx", "qy", "qz", "qw")):
            assert math.isclose(v, p[k], rel_tol=1e-12, abs_tol=1e-15), (k, v, p[k])


def test_read_trajectory_routes_text_locally(backend, tmp_path):
    p = tmp_path / "pass.traj"
    p.write_text("0 0 0 2 0 0 0 1\n1 1 0 2 0 0 0 1\n")
    t = backend.read_trajectory(p)
    assert len(t) == 2 and t.poses[1, 1] == 1.0
