"""Does the cloud look upright and in meters? Warnings for the plant-organ model.

The organ model was trained on upright plants (+Z up, crops tilted at most 4
degrees) in meters (scale jittered 10 %), so a cloud in another frame is
segmented worse, silently. Measured on the synthetic tomato fixture (IoU,
stem / leaf): upright 0.82 / 0.97; tilted 30 degrees 0.79 / 0.51 and 45
degrees 0.74 / 0.27; lying on its side 0.66 / 0.73; upside down 0.70 / 0.95;
10x too large 0.00 / 0.60. Nothing here changes the result: it only tells the
user what looks wrong, through the same ``warnings`` the units check uses.

**Which axis is up** comes from two independent cues:

- *The main stem.* The largest connected run of points the model called stem,
  and its long axis. It needs a straight stretch of main stem, not the base, so
  an occluded base does not matter. When that run is not line-like
  (``STEM_MIN_LINEARITY``) or too small, the cue abstains.
- *The model's confidence* with each coordinate axis turned up, on the same
  points. It is only ever compared within one cloud: between plants it varies
  more than between orientations, so it cannot be a threshold on its own.

Leaf orientation is deliberately NOT a cue: "leaf normals point up" fails on
erect or sun-tracking leaves (on 11 Demeter soybeans it found the right axis 4
times; the stem cue found it on every plant it did not abstain on).

**Which end is up** is decided only by soil: soil predicted above the leaves
means upside down. Neither cue above can tell the two ends apart.

**Scale** is checked by the same confidence comparison, with the cloud read at
one tenth and ten times its size. The model's confidence is flat within about
3x of the true size and falls off by 10x, so a decade it prefers by a clear
margin is a units error or a normalized cloud (deep-learning datasets are often
scaled to unit size, which the size check reads as a plausible 1 m plant).

Every confidence comparison runs on at most ``PROBE_MAX_VOXELS`` voxels, a
ball around the cloud's center, and is scored on the inner part of that ball
only, where every candidate saw a full neighborhood.
"""

from __future__ import annotations

import numpy as np
import scipy.sparse as sp
from scipy.sparse.csgraph import connected_components
from scipy.spatial import cKDTree

from .grid import grid_sample
from .organs import PLANT_SIZE_M, robust_diagonal

AXES = ("X", "Y", "Z")
# Rotations that turn the cloud's X (or Y) axis up, i.e. onto +Z.
_TURN_UP = {
    "X": np.array([[0.0, 0, -1], [0, 1, 0], [1, 0, 0]]),
    "Y": np.array([[1.0, 0, 0], [0, 0, -1], [0, 1, 0]]),
}

STEM_MIN_VOXELS = 40          # fewer stem voxels in the largest run: no stem cue
STEM_MIN_LINEARITY = 0.7      # 1 - (2nd / 1st eigenvalue) of that run
TILT_WARN_DEG = 30.0          # stem this far from vertical, and Z not the most confident axis: tilted
TILT_SURE_DEG = 40.0          # ... this far: tilted, whatever the confidence says
SIDE_LEAN_DEG = 60.0          # stem this far from vertical: lying on its side
SIDE_MAX_DEG = 20.0           # ... or within this of X or Y
# Confidence lead an axis needs to count as a vote. Small, but on 17 upright
# clouds (tomatoes, beet, soybeans) Z was the most confident axis every time,
# while two sideways soybeans led by only 0.008.
AXIS_MARGIN = 0.005
SCALE_MARGIN = 0.03           # confidence lead a decade needs to be reported
PROBE_MAX_VOXELS = 40_000     # axis comparison: a ball of at most this many voxels
PROBE_INNER = 0.7             # ... scored on its inner 70 % (by distance)
UPSCALE_MAX_VOXELS = 400_000  # x10 reading of the whole cloud only up to this many voxels
MIN_VOXELS = 300              # a reading with fewer voxels says nothing
SOIL_MIN_FRACTION = 0.02


def _keep(xyz: np.ndarray, voxel: float) -> np.ndarray:
    keep, _ = grid_sample(xyz - xyz.mean(axis=0), voxel)
    return keep


def stem_axis(xyz: np.ndarray, is_stem: np.ndarray, voxel: float) -> dict | None:
    """Long axis of the largest connected run of stem points, or None when
    there is too little stem to say. ``{"axis", "linearity", "voxels"}``."""
    s = xyz[is_stem]
    if len(s) < STEM_MIN_VOXELS:
        return None
    s = s[_keep(s, voxel)]
    if len(s) < STEM_MIN_VOXELS:
        return None
    # Link voxels within 2.5 voxels, or 1.5x the stem's own spacing on a
    # sparser scan, so a stem sampled coarser than the grid still connects.
    tree = cKDTree(s)
    d, _ = tree.query(s, k=2)
    link = max(2.5 * voxel, 1.5 * float(np.median(d[:, 1])))
    pairs = tree.query_pairs(link, output_type="ndarray")
    g = sp.coo_matrix((np.ones(len(pairs)), (pairs[:, 0], pairs[:, 1])), shape=(len(s), len(s)))
    _, lab = connected_components(g, directed=False)
    run = s[lab == np.bincount(lab).argmax()]
    if len(run) < STEM_MIN_VOXELS:
        return None
    q = run - run.mean(axis=0)
    w, v = np.linalg.eigh(q.T @ q)
    return {"axis": v[:, 2], "linearity": float(1.0 - w[1] / max(w[2], 1e-30)), "voxels": int(len(run))}


def _rotation_to_z(a: np.ndarray) -> np.ndarray:
    """A rotation taking unit vector ``a`` (either sign) onto +Z."""
    a = a / np.linalg.norm(a)
    if a[2] < 0:
        a = -a
    v = np.cross(a, [0.0, 0.0, 1.0])
    c = float(a[2])
    if np.linalg.norm(v) < 1e-12:
        return np.eye(3)
    vx = np.array([[0, -v[2], v[1]], [v[2], 0, -v[0]], [-v[1], v[0], 0]])
    return np.eye(3) + vx + vx @ vx / (1.0 + c)


def _probe_ball(vox: np.ndarray, n: int) -> tuple[np.ndarray, np.ndarray]:
    """``(ball, inner)``: the ``n`` voxels nearest the cloud's median, and the
    mask of those in the inner ``PROBE_INNER`` of the ball by distance."""
    n = min(n, len(vox))
    d, idx = cKDTree(vox).query(np.median(vox, axis=0), k=n)
    d, idx = np.atleast_1d(d), np.atleast_1d(idx)
    return vox[idx], d <= np.quantile(d, PROBE_INNER)


def _mean_conf(probs: np.ndarray, mask: np.ndarray | None = None) -> float:
    c = probs.max(axis=1)
    return float((c if mask is None else c[mask]).mean())


def check_frame(xyz: np.ndarray, values: np.ndarray, probs: np.ndarray, predict_probs,
                classes: dict, voxel: float) -> tuple[list[str], dict]:
    """``(warnings, details)`` for a cloud already read in meters.

    ``values`` and ``probs`` are the model's class and class probabilities per
    point, ``classes`` maps "soil" / "stem" / "leaf" to class values,
    ``predict_probs(points)`` runs the model again and returns per-point
    probabilities, and ``voxel`` is the model's grid. ``details`` holds every
    measurement, for logs and tests."""
    xyz = np.asarray(xyz, np.float64)
    keep = _keep(xyz, voxel)
    vox, vprobs = xyz[keep], probs[keep]
    details: dict = {}

    # ---- the main stem ----------------------------------------------------
    stem = stem_axis(xyz, values == classes["stem"], voxel)
    stem_vote, lean = None, None
    if stem is not None:
        a = stem["axis"]
        details["stem_axis"] = [round(float(c), 3) for c in a]
        details["stem_linearity"] = round(stem["linearity"], 3)
        if stem["linearity"] >= STEM_MIN_LINEARITY:
            lean = float(np.degrees(np.arccos(min(1.0, abs(a[2])))))
            k = int(np.argmax(np.abs(a)))
            off_axis = float(np.degrees(np.arccos(min(1.0, abs(a[k])))))
            if lean < TILT_WARN_DEG:
                stem_vote = "Z"
            elif k < 2 and (off_axis <= SIDE_MAX_DEG or lean >= SIDE_LEAN_DEG):
                stem_vote = AXES[k]
            else:
                stem_vote = "tilted"
            details["stem_lean_deg"] = round(lean, 1)

    # ---- the model's confidence with each axis up, on the same points -----
    ball, inner = _probe_ball(vox, PROBE_MAX_VOXELS)
    conf_vote = None
    if len(ball) >= MIN_VOXELS:
        axis_conf = {"Z": _mean_conf(predict_probs(ball), inner)}
        for ax, rot in _TURN_UP.items():
            axis_conf[ax] = _mean_conf(predict_probs(ball @ rot.T), inner)
        details["axis_confidence"] = {k: round(v, 4) for k, v in axis_conf.items()}
        best = max(axis_conf, key=lambda k: axis_conf[k])
        conf_vote = best if axis_conf[best] - axis_conf["Z"] >= AXIS_MARGIN else "Z"
    # The predicted stem's run can include a branch and lean ~30 degrees on an
    # upright plant (one soybean did), so a modest lean counts only when the
    # model's confidence also says Z is not the right way up.
    if stem_vote == "tilted" and lean < TILT_SURE_DEG and conf_vote in ("Z", None):
        stem_vote = "Z"
    details["stem_vote"], details["confidence_vote"] = stem_vote, conf_vote

    # ---- scale, on a copy stood upright by what the cues above found -------
    # A badly tilted cloud is uncertain at every size, and a smaller reading
    # can win on that alone (a 30-degree tilt did), so the comparison is made
    # with the plant upright: along the stem when there is one, else along the
    # axis the confidence picked.
    if stem_vote in ("X", "Y", "tilted"):
        level = _rotation_to_z(stem["axis"])
    elif stem_vote is None and conf_vote in _TURN_UP:
        level = _TURN_UP[conf_vote]
    else:
        level = np.eye(3)
    upright = vox @ level.T
    base_probs = vprobs if level is np.eye(3) or np.allclose(level, np.eye(3)) else predict_probs(upright)
    base = _mean_conf(base_probs)
    # A reading that makes the cloud no plant's size is not a candidate: read
    # ten times larger, a noisy 1.2 m tomato (Crops3D) scored better as a 12 m
    # one, since noise blown up looks like smooth leaf.
    diag = robust_diagonal(xyz)
    lo, hi = PLANT_SIZE_M
    scale_conf = {}
    small = upright * 0.1
    if lo <= 0.1 * diag and len(small[_keep(small, voxel)]) >= MIN_VOXELS:
        scale_conf[0.1] = (base, _mean_conf(predict_probs(small)))
    if 10.0 * diag > hi:
        pass
    elif len(upright) * 100 <= UPSCALE_MAX_VOXELS:
        scale_conf[10.0] = (base, _mean_conf(predict_probs(upright * 10.0)))
    else:
        # Too many voxels to read the whole cloud ten times larger: compare on
        # a ball, both readings on the same points.
        b, inn = _probe_ball(upright, UPSCALE_MAX_VOXELS // 100)
        scale_conf[10.0] = (_mean_conf(predict_probs(b), inn), _mean_conf(predict_probs(b * 10.0), inn))
    details["scale_confidence"] = {str(f): {"as_read": round(b_, 4), "scaled": round(a_, 4)}
                                   for f, (b_, a_) in scale_conf.items()}
    gains = {f: a_ - b_ for f, (b_, a_) in scale_conf.items()}
    warnings: list[str] = []
    if gains and max(gains.values()) >= SCALE_MARGIN:
        factor = max(gains, key=gains.get)
        size, reading = ("large", "one tenth") if factor < 1 else ("small", "ten times")
        warnings.append(
            f"Segmentation was clearly more confident with the cloud read at {reading} its size, so it may "
            f"be several times too {size} (wrong units, or scaled to unit size as deep-learning datasets "
            f"often are). The model needs meters: pick the cloud's real units, or scale it, and run again.")
        details["scale_suspect"] = factor
        # Orientation read off a mis-scaled cloud means little: fix scale first.
        return warnings, details

    # ---- which axis is up -------------------------------------------------
    up = "Z"
    side = ("The model expects +Z up and labels stems and leaves less accurately otherwise. Rotate the "
            "cloud so the plant stands upright and run again.")
    if stem_vote in ("X", "Y"):
        up = stem_vote
        msg = (f"The main stem runs along the cloud's {stem_vote} axis, so the plant looks like it is lying "
               f"on its side. {side}")
        if conf_vote not in (stem_vote, None):
            msg += (f" (The model's own confidence did not clearly favor {stem_vote} up, so check the "
                    f"stem by eye.)")
        warnings.append(msg)
    elif stem_vote == "tilted":
        warnings.append(
            f"The main stem leans about {lean:.0f}\u00b0 from vertical. If the plant grew upright, the cloud "
            f"is tilted, and a tilt of 30\u00b0 or more costs the model a lot of accuracy. Level it so the "
            f"stem points up (+Z) and run again.")
    elif stem_vote is None and conf_vote in ("X", "Y"):
        up = conf_vote
        warnings.append(
            f"The model was more confident with the cloud's {conf_vote} axis up than with Z up, so the "
            f"plant may be lying on its side (there was too little straight stem to check against). {side}")
    details["up_axis"] = up

    # ---- which end is up: only soil can say ------------------------------
    k = AXES.index(up)
    soil, leaf = values == classes["soil"], values == classes["leaf"]
    if soil.sum() >= max(200, SOIL_MIN_FRACTION * len(values)) and leaf.sum() >= 200:
        soil_h, leaf_h = float(np.median(xyz[soil, k])), float(np.median(xyz[leaf, k]))
        details["soil_below_leaves"] = soil_h < leaf_h
        if up == "Z" and stem_vote != "tilted" and soil_h > leaf_h:
            warnings.append(
                "Soil sits above the leaves, so the cloud looks upside down. Stems are labeled less "
                "accurately that way, and leaflets are numbered by height, so their order is reversed. "
                "Flip the cloud so +Z points up and run again.")
        elif up != "Z":
            sign = "+" if soil_h < leaf_h else "-"
            other = "-" if sign == "+" else "+"
            warnings[-1] += f" The soil is at the {other}{up} end, so {sign}{up} is up."
    return warnings, details
