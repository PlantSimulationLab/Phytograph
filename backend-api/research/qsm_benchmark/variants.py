"""QSM option variants applied in a worker process (by wrapping the options
dataclasses' __init__), so settings can be swept on the benchmark without
editing the shipped defaults.

Variant spec: '+'-joined tokens, e.g. 'gap120+rmad10+b0.4'. 'baseline' = the
shipped defaults.
  gapN    CylinderFitOptions.anchor_max_gap_deg = N        (0 disables)
  rmadN   CylinderFitOptions.anchor_min_radius_over_mad = N (0 disables)
  bX      RadiusCorrectionOptions.taper_exponent = X (fixed); 'bfit' = per-tree fit
  mergeX  ContinuationOptions.fork_merge_radii = X (0 disables close-fork merging)
  clipX   CylinderFitOptions.pipe_clip_ratio = X (0 disables the distal-length bound)
  legacy  the pre-2026-11-23 behaviour: point-count anchors only, fixed b = 0.4,
          no close-fork merging, no distal-length bound (= gap0+rmad0+b0.4+merge0+clip0)
"""

from __future__ import annotations

import subprocess
from pathlib import Path


def git_commit() -> str:
    repo = Path(__file__).resolve().parents[3]
    try:
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(repo), "status", "--porcelain",
                                "backend-api/qsm", "backend-api/main.py"],
                               capture_output=True, text=True).stdout.strip()
        return head + ("+dirty" if dirty else "")
    except Exception:
        return "unknown"


def _wrap_defaults(cls, overrides: dict) -> None:
    if not overrides:
        return
    orig = cls.__init__

    def init(self, *a, **k):
        orig(self, *a, **k)
        for key, val in overrides.items():
            if key not in k:  # explicit caller arguments still win
                setattr(self, key, val)
    cls.__init__ = init


def parse(spec: str) -> tuple[dict, dict, dict]:
    fit, rad, cont = {}, {}, {}
    if not spec or spec == "baseline":
        return fit, rad, cont
    for tok in spec.split("+"):
        if tok == "legacy":
            fit.update(anchor_max_gap_deg=0.0, anchor_min_radius_over_mad=0.0,
                       pipe_clip_ratio=0.0)
            rad.update(taper_exponent=0.4)
            cont.update(fork_merge_radii=0.0)
        elif tok.startswith("clip"):
            fit["pipe_clip_ratio"] = float(tok[4:])
        elif tok.startswith("merge"):
            cont["fork_merge_radii"] = float(tok[5:])
        elif tok.startswith("gap"):
            fit["anchor_max_gap_deg"] = float(tok[3:])
        elif tok.startswith("rmad"):
            fit["anchor_min_radius_over_mad"] = float(tok[4:])
        elif tok == "bfit":
            rad["taper_exponent"] = None
        elif tok.startswith("b"):
            rad["taper_exponent"] = float(tok[1:])
        else:
            raise ValueError(f"unknown variant token {tok!r}")
    return fit, rad, cont


def apply(spec: str) -> None:
    import qsm.cylinders as C
    import qsm.continuation as K
    import qsm.radius as R
    fit, rad, cont = parse(spec)
    _wrap_defaults(C.CylinderFitOptions, fit)
    _wrap_defaults(R.RadiusCorrectionOptions, rad)
    _wrap_defaults(K.ContinuationOptions, cont)
