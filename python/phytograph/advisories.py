"""Machine-readable advisories: a stable code, a message, and the step.

An advisory is a result that passed a recipe's checks but deserves a look
(the app would show a warning toast). A harness that makes someone
acknowledge each one needs to match them by ``code``, which never changes
for a given condition; the ``message`` is for people and may be reworded.

Every code a recipe can emit is in :data:`ADVISORIES`. Warnings raised with
the :mod:`warnings` module while a recipe runs are captured into its record
too: a :class:`PhytographWarning` under its own ``code``, any other warning as
``python.warning`` with the category in the message. Deprecation warnings are
not recorded: they describe code, not results.

Outside a recipe, every tool call warns too: a backend response that carries a
warning field (:data:`RESPONSE_FIELDS`, the fields the app turns into a warning
toast) raises a :class:`BackendWarning` subclass through :mod:`warnings`,
attributed to the line of your script that made the call. Silence one kind
with ``warnings.filterwarnings("ignore", category=TreeFusionWarning)``, or all
of them with ``category=BackendWarning``.
"""
from __future__ import annotations

import os
import sys
import warnings
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Tuple

#: code -> what it means. A new code must be added here (a test enforces it).
ADVISORIES: Dict[str, str] = {
    "clean.noise_fraction_high":
        "More than 3% of points were flagged as noise; real scanner noise is 0.1-3%.",
    "ground.dem_sparse":
        "Fewer than half of the DEM cells have ground; consider fill_voids=True.",
    "inventory.tool_warning":
        "tree_inventory reported a warning (the message carries it).",
    "inventory.no_stem":
        "Some trees have no stem fitted: merged with a neighbour or occluded.",
    "qsm.inferred_radius":
        "Most of the wood's volume has radii from the taper model, not from the "
        "points (the message gives the share by volume, by cylinder and per rank; "
        "from a backend that does not say which radii it measured: most cylinders "
        "under the surface-coverage threshold).",
    "qsm.twig_radius":
        "Halving the twig radius would change the total woody volume by more than "
        "10%: the volume rests on that per-species setting, which the scan cannot "
        "measure (the message gives the change at half and at double it).",
    "qsm.basal_stems_joined":
        "The tree divides at its base (stems separating within the first level set "
        "above its lowest points), each stem with a ring of points of its own; the "
        "extra stems are order-1 shoots off a short trunk, which is the QSM's one "
        "root. Ground or a neighbor left in the cloud looks the same.",
    "qsm.codominant_fork":
        "The trunk meets near-equal stems (no stem clearly thicker or longer) and "
        "either ends there or continues along the stem that carries its axis "
        "farthest; the message says where (height above the base and x, y, z).",
    "qsm.fragments_dropped":
        "Pieces of the cloud at least 0.10 m across could not be connected to the "
        "tree's base and are not in the QSM (the message gives how many, their "
        "points and the largest's size).",
    "qsm.tree_failed":
        "The QSM failed for one tree; that tree is missing from the result.",
    "registration.zero_rmse":
        "ICP reported zero RMSE, which can mean the clouds do not overlap at all.",
    "registration.scene":
        "The registration's scene-type advisory (the message carries it).",
    "backend.warning":
        "A non-fatal warning from a backend tool (the message carries it).",
    "backend.quality_warning":
        "A backend tool's result-quality warning (the message carries it).",
    "backend.fusion_warning":
        "Tree segmentation found more than one trunk in a segment: trees merged, "
        "so the count is a minimum.",
    "backend.ground_warning":
        "Tree or wood/leaf segmentation ran on a cloud with no ground labels; if it "
        "still contains ground, the result counts it as tree, wood or leaf.",
    "backend.grid_warning":
        "No grid box was given, so the tool fit one to every point; ground and "
        "trunk should already be segmented or cropped.",
    "backend.cost_acknowledged":
        "A tool stopped at the backend's cost estimate and the script confirmed it "
        "automatically (confirm_costly=True); the message carries the estimate.",
    "python.warning":
        "A Python warning raised while the recipe ran (the category is in the message).",
}


@dataclass(frozen=True)
class Advisory:
    code: str
    message: str
    step: Optional[str] = None

    def __post_init__(self):
        if self.code not in ADVISORIES:
            raise ValueError(f"unregistered advisory code {self.code!r}; add it to ADVISORIES")

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def line(self) -> str:
        """One line for a log or stderr: ``PHYTOGRAPH ADVISORY [code] (step): message``.
        Newlines in the message are escaped so a parser can split on lines."""
        msg = self.message.replace("\\", "\\\\").replace("\r", "\\r").replace("\n", "\\n")
        step = f" ({self.step})" if self.step else ""
        return f"{STDERR_PREFIX} [{self.code}]{step}: {msg}"


STDERR_PREFIX = "PHYTOGRAPH ADVISORY"


class PhytographWarning(UserWarning):
    """A warning a recipe records under a stable advisory ``code``.

    ``text`` is the advisory's message and ``step`` the tool that reported it
    (or ``None``); the warning prints as ``"<step>: <text>"``."""
    code = "python.warning"

    def __init__(self, text: Any = "", *, step: Optional[str] = None):
        self.text = str(text)
        self.step = step
        super().__init__(f"{step}: {self.text}" if step else self.text)


class CostAcknowledgedWarning(PhytographWarning):
    """A tool's cost gate was confirmed automatically (``confirm_costly=True``)."""
    code = "backend.cost_acknowledged"


class QSMFailedWarning(PhytographWarning):
    """``tree_qsms``: one tree's QSM failed and is missing from the result."""
    code = "qsm.tree_failed"


class BackendWarning(PhytographWarning):
    """A non-fatal warning a backend tool returned with its result: what the
    app shows as a warning toast. The subclasses name the specific fields."""
    code = "backend.warning"


class QualityWarning(BackendWarning):
    """A result-quality warning (``quality_warning``), e.g. a mesh registration
    that converged on a poor fit."""
    code = "backend.quality_warning"


class TreeFusionWarning(BackendWarning):
    """Tree segmentation found more than one trunk in a segment: trees merged,
    so the count is a minimum (``fusion_warning``)."""
    code = "backend.fusion_warning"


class GroundLabelsWarning(BackendWarning):
    """Tree or wood/leaf segmentation ran on a cloud that has not been through
    ``segment_ground`` (``ground_warning``): any ground left in it is counted
    as part of a tree, or classified as wood or leaf."""
    code = "backend.ground_warning"


class SceneAdvisoryWarning(BackendWarning):
    """Registration's scene-type advisory (``scene_advisory``)."""
    code = "registration.scene"


class GridWarning(BackendWarning):
    """No grid box was given and the tool fit one to every point
    (``grid_warning``)."""
    code = "backend.grid_warning"


#: Response field -> the warning class it raises. The recipes record the same
#: fields under each class's ``code``.
RESPONSE_FIELDS: Dict[str, type] = {
    "warning": BackendWarning,
    "warnings": BackendWarning,
    "advisories": BackendWarning,
    "quality_warning": QualityWarning,
    "fusion_warning": TreeFusionWarning,
    "scene_advisory": SceneAdvisoryWarning,
    "ground_warning": GroundLabelsWarning,
    "grid_warning": GridWarning,
}

# The app's reminders for `ground_warning` (TREE_/WOOD_GROUND_REMINDER in the
# renderer), worded for a script. The flag carries no text of its own.
_GROUND_PREFIX = ("This cloud hasn't been through segment_ground(). If it still contains "
                  "ground, run that first; otherwise ")
_GROUND_TEXT = {
    "wood": _GROUND_PREFIX + "ground points are classified as wood or leaf.",
    "tree": _GROUND_PREFIX + "ground under each crown is counted as part of that tree.",
    None: _GROUND_PREFIX + "ground points are counted as part of the result.",
}


def _flag_text(key: str, res: Dict[str, Any], step: Optional[str]) -> str:
    if key == "grid_warning":
        return str(res.get("grid_message") or (
            "No grid box was specified; the tool fit one to every point, which assumes "
            "ground and trunk are already segmented or cropped."))
    s = step or ""   # "segment_wood", "steps.segment_trees", "segment/trees", ...
    return _GROUND_TEXT["wood" if "wood" in s else "tree" if "tree" in s else None]


def response_warnings(res: Any, step: Optional[str] = None) -> List[Tuple[type, str]]:
    """The warnings a backend response carries: ``[(warning class, text), ...]``.
    ``step`` names the tool, which picks the wording of a flag that has no text
    of its own (``ground_warning``)."""
    if isinstance(res, tuple) and res and isinstance(res[0], dict):
        res = res[0]   # a (meta, buffers) frame
    if not isinstance(res, dict):
        return []
    out: List[Tuple[type, str]] = []
    for key, cls in RESPONSE_FIELDS.items():
        v = res.get(key)
        if v is True and key in ("ground_warning", "grid_warning"):
            out.append((cls, _flag_text(key, res, step)))
        elif isinstance(v, str) and v:
            out.append((cls, v))
        elif isinstance(v, (list, tuple)):
            out.extend((cls, str(w)) for w in v if w)
    return out


_PKG_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep


def warn(cls: type, text: str, step: Optional[str] = None) -> None:
    """Raise ``cls(text, step=step)`` through :mod:`warnings`, attributed to the
    first frame outside this package: the line of the caller's script, however
    deep in the client the warning was found."""
    level, f = 2, sys._getframe(1)   # stacklevel=2 is warn()'s caller
    while f is not None and os.path.abspath(f.f_code.co_filename).startswith(_PKG_DIR):
        level += 1
        f = f.f_back
    warnings.warn(cls(text, step=step), stacklevel=level)


def warn_response(res: Any, step: Optional[str]) -> None:
    """Warn once for every warning field in a backend response."""
    for cls, text in response_warnings(res, step):
        warn(cls, text, step)
