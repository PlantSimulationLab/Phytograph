"""Nothing outside the app may write to the desktop app's octree cache.

The OS-default octree root (~/Library/Caches/Phytograph/octrees on macOS) is the
packaged app's cache. A process that imports `main` with nothing pinned writes its
octrees there, pushing it over its 20 GB cap, and any trim it runs knows only its own
sessions, so it can evict the octree of a cloud the app has open and edited, the only
copy of those edits. That happened with a research harness: its Backfill Misses runs
left 300 miss octrees (3.4 GB) in the app's cache. pytest pins the root in conftest.py;
research harnesses pin it through research/research_env.py. These tests keep both
pins in place.
"""
import os
import re
import sys
import tempfile
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
RESEARCH = BACKEND / "research"
REPO = BACKEND.parent

_IMPORTS_MAIN = re.compile(
    r"^\s*(import main\b|from main import|import main as)|import_module\(['\"]main['\"]\)",
    re.M)


def _default_root(monkeypatch):
    import main
    monkeypatch.delenv("PHYTOGRAPH_OCTREE_CACHE_ROOT", raising=False)
    return main._octree_cache_root()


def test_pytest_never_resolves_the_apps_octree_cache(monkeypatch):
    import main
    pinned = main._octree_cache_root()
    assert os.environ.get("PHYTOGRAPH_OCTREE_CACHE_ROOT"), "conftest.py must pin the root"
    assert pinned != _default_root(monkeypatch)
    assert str(pinned).startswith(tempfile.gettempdir()), pinned


def _harnesses_importing_main():
    for path in sorted(RESEARCH.rglob("*.py")):
        if "__pycache__" in path.parts or path.name == "research_env.py":
            continue
        if _IMPORTS_MAIN.search(path.read_text(errors="replace")):
            yield path


def test_there_are_harnesses_to_check():
    """Guards the guard: the scan must find the harnesses it is meant to police."""
    assert len(list(_harnesses_importing_main())) >= 5


@pytest.mark.parametrize("path", list(_harnesses_importing_main()),
                         ids=lambda p: str(p.relative_to(RESEARCH)))
def test_every_harness_that_imports_main_pins_the_octree_cache(path):
    text = path.read_text(errors="replace")
    if "pin_octree_cache(" in text:
        return
    # A package may pin once in a shared module it imports at the top (lad_benchmark's
    # common.py does).
    common = path.parent / "common.py"
    imports_common = re.search(r"^\s*(from common import|import common\b)", text, re.M)
    assert imports_common and common.exists() and "pin_octree_cache(" in common.read_text(), (
        f"{path.relative_to(BACKEND)} imports main but never calls "
        "research_env.pin_octree_cache(): its octrees would land in the desktop app's cache")


def test_research_root_is_outside_the_app_cache_and_the_repo(monkeypatch):
    sys.path.insert(0, str(RESEARCH))
    import research_env
    root = research_env.research_octree_root("x")
    default = _default_root(monkeypatch)
    assert default not in root.parents and root != default
    assert REPO not in root.resolve().parents, "octrees must not land in the Dropbox checkout"
