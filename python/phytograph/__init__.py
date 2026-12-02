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

AI coding agents: read the guide shipped with this version before writing code.
``python -m phytograph skills path`` prints where it is (``SKILL.md`` and its
``references/``), and ``python -m phytograph agent-files`` puts it in a project's
``AGENTS.md`` and ``CLAUDE.md``. Start from :mod:`phytograph.recipes`.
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
    folders, one per kind of work), at ``<package>/.agents/skills/`` where
    ``library-skills`` and similar tools look for a library's own skills. A
    harness links or copies them into an agent's skills directory, so the
    instructions it reads match the package it calls."""
    return _Path(__file__).resolve().parent / ".agents" / "skills"


__all__ = ["recipes", "skills_dir", "engine_identity", "Backend", "Cloud", "PhytographError", "BackendNotFound", "BackendStartError",
           "VersionMismatch", "Canceled", "CostWarning", "EXPECTED_BACKEND_VERSION", "__version__",
           "DEM", "Crowns", "Material", "Mesh", "QSM", "Skeleton", "Inventory", "Registration", "MultiRegistration", "LADResult", "LeafMesh", "Scan", "Grid", "Trajectory", "TreeQSMs",
           "GROUND", "NON_GROUND", "WOOD", "LEAF", "NOISE", "NOISE_CLEAN"]
