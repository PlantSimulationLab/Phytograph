"""Isolation for research harnesses that import the backend (`main`) in-process.

A harness that imports `main` runs the backend's code in its own process, with nothing
pinning where that code writes. The octree cache then resolves to the OS default,
which is the desktop app's own cache (~/Library/Caches/Phytograph/octrees on macOS).
Anything that builds an octree there (an import, a bake, Backfill Misses' miss octree)
fills the app's cache past its cap, and anything that trims it (bake, merge, transform,
rebuild) does so knowing only its own sessions, so it can evict the octree of a cloud
the app has open and edited: the only copy of those edits. The packaged app, `npm run
dev`, E2E, the `pg` scripting client and `oneshot.py` each pin their own root; pytest
does it in tests/conftest.py; research harnesses do it here.

Call `pin_octree_cache("<harness name>")` at import, before the first backend call.
It always overrides, so a shell that pins the variable for `npm run dev` does not route
a harness into that cache either. Worker processes inherit it from the environment.
`tests/test_research_harness_isolation.py` fails for a harness that imports `main`
without calling it.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

OCTREE_CACHE_ENV = "PHYTOGRAPH_OCTREE_CACHE_ROOT"


def research_octree_root(name: str) -> Path:
    """Throwaway, per-harness octree root: outside the app's cache and outside the
    Dropbox checkout (octrees are regenerable and run to gigabytes)."""
    return Path(tempfile.gettempdir()) / "phytograph-research" / name / "octrees"


def pin_octree_cache(name: str) -> Path:
    root = research_octree_root(name)
    os.environ[OCTREE_CACHE_ENV] = str(root)
    return root
