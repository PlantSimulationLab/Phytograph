"""Phytograph scripting API.

Run Phytograph's point-cloud processing headless, from a script::

    import phytograph as pg

    with pg.Backend() as be:                 # launches a private headless backend
        cloud = be.open("plot.laz")
        cloud.crop([0, 0, -5], [20, 20, 40])
        cloud.export("plot-cropped.laz")
        xyz = cloud.positions                # (N, 3) float64, world coordinates

The package is pure Python (httpx + numpy). The compute runs in the same backend
the desktop app ships, located automatically (see :class:`Backend`).
"""
from pathlib import Path as _Path

from ._version import EXPECTED_BACKEND_VERSION, __version__
from .backend import Backend
from ._identity import engine_identity
from .cloud import Cloud
from .errors import (BackendNotFound, BackendStartError, Canceled, CostWarning,
                     PhytographError, VersionMismatch)
from .results import (DEM, GROUND, LEAF, NOISE, NOISE_CLEAN, NON_GROUND, QSM, WOOD, Grid,
                      Crowns, Inventory, LADResult, LeafMesh, Material, Mesh, MultiRegistration, Registration, Scan, Skeleton, Trajectory, TreeQSMs)
from . import recipes  # noqa: E402  (after the classes it names in its type hints)


def skills_dir() -> _Path:
    """The agent skills shipped with this version (agentskills.io ``SKILL.md``
    folders, one per kind of work). A harness copies them into an agent's
    skills directory, so the instructions it reads match the package it calls."""
    return _Path(__file__).resolve().parent / "skills"


__all__ = ["recipes", "skills_dir", "engine_identity", "Backend", "Cloud", "PhytographError", "BackendNotFound", "BackendStartError",
           "VersionMismatch", "Canceled", "CostWarning", "EXPECTED_BACKEND_VERSION", "__version__",
           "DEM", "Crowns", "Material", "Mesh", "QSM", "Skeleton", "Inventory", "Registration", "MultiRegistration", "LADResult", "LeafMesh", "Scan", "Grid", "Trajectory", "TreeQSMs",
           "GROUND", "NON_GROUND", "WOOD", "LEAF", "NOISE", "NOISE_CLEAN"]
