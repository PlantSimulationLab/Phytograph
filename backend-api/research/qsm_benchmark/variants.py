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
  fitends the pre-2026-12-09 geometry: an accepted fit's cylinder takes its own fitted
          axis's endpoints (joints within a shoot open; child shoot bases snapped
          back onto the parent axis) instead of keeping the skeleton's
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
        if tok == "fitends":
            continue  # geometry, not an option: handled in apply()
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
    if "fitends" in (spec or "").split("+"):
        _restore_fitted_endpoints(C)


def _restore_fitted_endpoints(C) -> None:
    """Reproduce the endpoint rule fit_qsm_cylinders used before 2026-12-09.
    Idempotent: a pool worker applies the variant once per task."""
    import numpy as np
    if getattr(C.fit_qsm_cylinders, "_fitends", False):
        return
    last: dict = {}
    orig_accept, orig_fit = C._fit_and_accept, C.fit_qsm_cylinders

    def accept(c, pts, opts):
        fit, ok = orig_accept(c, pts, opts)
        last[c.cyl_id] = (fit, ok)  # the clip refit calls again; the last call is the one used
        return fit, ok

    def fit_qsm_cylinders(qsm, cloud, opts=None):
        last.clear()
        out = orig_fit(qsm, cloud, opts)
        for c in out.cylinders:
            fit, ok = last.get(c.cyl_id, (None, False))
            if fit is not None and ok and c.radius == fit.radius:
                c.start, c.end = fit.start.copy(), fit.end.copy()
        by = {c.cyl_id: c for c in out.cylinders}
        for c in out.cylinders:
            p = by.get(c.parent_id)
            if p is None or p.shoot_id == c.shoot_id:
                continue
            ab = p.end - p.start
            L2 = float(ab @ ab)
            t = 0.0 if L2 == 0 else float(np.clip((c.start - p.start) @ ab / L2, 0.0, 1.0))
            c.start = p.start + t * ab
        return out

    fit_qsm_cylinders._fitends = True
    C._fit_and_accept = accept
    C.fit_qsm_cylinders = fit_qsm_cylinders
