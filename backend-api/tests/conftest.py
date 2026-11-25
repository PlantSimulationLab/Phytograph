"""Shared pytest fixtures.

`main.py` lives in the parent directory; tests is a sibling. Add the parent
to sys.path so `import main` works without needing an editable install.
"""

import os
import sys
from pathlib import Path

import numpy as np
import pytest

# TestClient addresses the app as http://testserver, which LocalRequestGuard
# would refuse as a non-loopback Host. test_local_request_guard.py clears this.
os.environ["PHYTOGRAPH_EXTRA_ALLOWED_HOSTS"] = "testserver"
os.environ.pop("PHYTOGRAPH_BACKEND_TOKEN", None)

# Octrees built by tests (import, bake, Backfill Misses' miss octree, ...) go to a
# throwaway root, never the OS default. That default IS the desktop app's cache
# (~/Library/Caches/Phytograph/octrees on macOS): test octrees pushed it over its
# 20 GB cap, and a test that trims the cache knows nothing of the app's live
# sessions, so it could evict an edited cloud's octree, the only copy of those
# edits. Set at import, not in a function fixture, so module- and session-scoped
# fixtures that build octrees are covered too. Always overridden: a developer shell
# that pins it for `npm run dev` must not route tests into that cache either. A test
# that needs another root still monkeypatches it (test_octree_cache_root.py clears
# it to exercise the default).
import atexit  # noqa: E402
import shutil  # noqa: E402
import tempfile  # noqa: E402

_TEST_OCTREE_ROOT = tempfile.mkdtemp(prefix="phytograph-pytest-octrees-")
os.environ["PHYTOGRAPH_OCTREE_CACHE_ROOT"] = _TEST_OCTREE_ROOT
atexit.register(shutil.rmtree, _TEST_OCTREE_ROOT, ignore_errors=True)

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


@pytest.fixture(autouse=True)
def _riegl_host_state_is_not_the_developers(monkeypatch, tmp_path_factory):
    """Keep RIEGL probes off the machine running pytest.

    Two settings resolve from the environment and would otherwise let a
    developer's own setup decide what a test sees:

    PHYTOGRAPH_RIVLIB_PATH / PHYTOGRAPH_RIEGL_RUNTIME are direct overrides. A
    shell that exported either -- which is exactly what someone debugging the
    native path does -- silently rewrites the answer for every test that does
    not set them itself.

    XDG_DATA_HOME / LOCALAPPDATA are subtler and now matter much more.
    _riegl_default_rivlib_root() consults them, so once the docs tell Linux
    users to extract RiVLib to ~/.local/share/Phytograph/rivlib, a developer who
    FOLLOWS THEIR OWN DOCS turns the unmocked status test into a host-dependent
    one that shells out to a compiler. The same two vars root
    _riegl_extract_dir(), which several tests call with its override deleted,
    and which then creates directories in the developer's real home -- on this
    project's HPC checkout that meant `Disk quota exceeded` on a full /home,
    surfacing as a RIEGL bug rather than a disk one.

    Pointing all of it at a tmp dir makes both hermetic. Autouse fixtures at the
    same scope set up before non-autouse ones, so a test or fixture that sets
    these itself (test_riegl_fake_rivlib's `native`) still wins.
    """
    monkeypatch.delenv("PHYTOGRAPH_RIVLIB_PATH", raising=False)
    monkeypatch.delenv("PHYTOGRAPH_RIEGL_RUNTIME", raising=False)
    base = tmp_path_factory.mktemp("userdata")
    monkeypatch.setenv("XDG_DATA_HOME", str(base))
    monkeypatch.setenv("LOCALAPPDATA", str(base))


@pytest.fixture(autouse=True)
def _riegl_image_stamp_is_current(monkeypatch):
    """Keep the RIEGL image-staleness probe out of the test machine's Docker.

    The probe shells out to `docker image inspect` to read the identity stamp
    off phytograph-riegl:latest. Tests that fake "the image is built" (by
    patching `_riegl_image_built`) must not then have the verdict swing on
    whether the machine running pytest happens to have a real image, and a
    hermetic suite must not shell out to a daemon at all.

    So the default is "the built image matches the sources on disk", which is
    what every pre-existing test means by "built". A test about staleness itself
    overrides this with its own monkeypatch — see test_riegl_status.py.
    """
    import main

    monkeypatch.setattr(
        main, "_riegl_image_stamp", lambda: main._riegl_expected_stamp()
    )


@pytest.fixture(autouse=True)
def _session_spill_registries_start_empty(monkeypatch, tmp_path_factory):
    """Keep one test's spilled cloud sessions out of the next one's view, and
    off the developer's machine.

    `_spilled_sessions` is module-level and, unlike `_cloud_sessions`, is read by
    `_live_session_octree_ids` — so a test that pushed sessions past
    `_MAX_CLOUD_SESSIONS` left their octree ids pinned for every later test,
    which is exactly how `test_octree_cache_eviction`'s "pins nothing" case
    started failing in a full run while passing on its own.

    The spill FILES need their own redirect. The octree root (which the spill
    dir lives under) resolves from LOCALAPPDATA on Windows — covered by the
    RIEGL fixture above — but from XDG_CACHE_HOME / ~/Library/Caches elsewhere,
    neither of which that fixture touches. Without this, a macOS or Linux run of
    `test_session_eviction.py` (no cache override, cap forced to 2) pickled real
    sessions into the developer's ~/Library/Caches/Phytograph — the running
    desktop app's directory. Hermetic on Windows only is not hermetic.

    `_cloud_sessions` is deliberately NOT cleared — plenty of tests reach into it
    directly and clearing it would change what they see.
    """
    import main

    monkeypatch.setenv(
        "PHYTOGRAPH_SESSION_SPILL_ROOT",
        str(tmp_path_factory.mktemp("spill")),
    )
    # The octree pins that are not tied to a session object leak the same way:
    # a replaced octree stays pinned for a grace period, a store directory can
    # be queued for a later delete. Both are process-wide.
    registries = (main._spilled_sessions, main._spilling_sessions,
                  main._session_restore_locks, main._inflight_session_pins,
                  main._recently_replaced_octrees, main._save_pinned_octrees,
                  main._pending_store_deletes)
    for registry in registries:
        registry.clear()
    yield
    for registry in registries:
        registry.clear()


@pytest.fixture(scope="session")
def client():
    """FastAPI TestClient bound to the real app. No mocks."""
    from fastapi.testclient import TestClient
    import main

    return TestClient(main.app)


@pytest.fixture
def cylinder_points() -> np.ndarray:
    """A thin vertical cylinder, r=0.3, h=1.5, 60 points (matches tests/e2e/fixtures/tiny.xyz)."""
    pts = []
    for ring in range(5):
        z = ring * 0.375
        for k in range(12):
            theta = k * (2 * np.pi / 12)
            pts.append([0.3 * np.cos(theta), 0.3 * np.sin(theta), z])
    return np.array(pts, dtype=np.float64)


@pytest.fixture
def make_file_session():
    """Register a real in-RAM CloudSession from a point-cloud file, WITHOUT
    building an octree, and return its session_id.

    Downstream compute/export endpoints refuse a file-only `source` — a cloud is
    read from disk once at import, and its session arrays are the source of truth
    thereafter (see `_read_points_from_source`). Tests that exercise those
    endpoints therefore need a session, but `/api/cloud/session/create` also runs
    PotreeConverter, which many of these tests deliberately avoid depending on.

    This builds the same session the import would (positions + colors +
    intensity + extras, read through the SAME `_load_pointcloud_arrays` loader),
    minus the derived octree cache. Sessions are removed again at teardown so
    they don't leak between tests.
    """
    import time
    import uuid
    import numpy as np
    import main

    created: list = []

    def _make(source_path, ascii_format=None, extras=None):
        positions, colors, intensity = main._load_pointcloud_arrays(
            str(source_path), ascii_format
        )
        n = len(positions)
        sess = main.CloudSession(
            session_id=uuid.uuid4().hex,
            source_path=str(source_path),
            ascii_format=ascii_format,
            column_plan=None,
            positions=np.asarray(positions, dtype=np.float64),
            # The session stores colors/intensity at LAS uint16 scale; the
            # loader returns 0-1 floats, so scale up to match a real import.
            colors=(np.clip(np.asarray(colors), 0, 1) * 65535).astype(np.uint16)
            if colors is not None else None,
            intensity=(np.clip(np.asarray(intensity), 0, 1) * 65535).astype(np.uint16)
            if intensity is not None else None,
            extras=dict(extras or {}),
            extra_dims_meta=[],
            deleted=np.zeros(n, dtype=bool),
            deleted_history=[],
            octree_cache_id=None,
            created_at=time.time(),
        )
        with main._cloud_session_lock:
            main._cloud_sessions[sess.session_id] = sess
        created.append(sess.session_id)
        return sess.session_id

    yield _make

    with main._cloud_session_lock:
        for sid in created:
            main._cloud_sessions.pop(sid, None)


@pytest.fixture(scope="session")
def git_reference_formatter():
    """The `_format_points_as_text` implementation as committed at HEAD.

    Lets a test pin the current (optimized) formatter against the real previous
    one byte-for-byte, rather than against a hand-rebuilt equivalent that could
    re-derive the same mistake.

    Reads the blob through `dulwich`-free plumbing: a plain `git show` subprocess
    segfaults once this process has loaded the native stack (open3d/pyhelios), so
    the file is recovered by shelling out BEFORE those are imported is not an
    option either — instead we read the committed copy that `conftest` stashes on
    disk at collection time. Falls back to skipping when it isn't available.
    """
    import ast
    import typing

    import numpy as np

    ref_path = BACKEND_DIR / "tests" / "_reference_format_points.py"
    if not ref_path.is_file():
        pytest.skip(
            "reference formatter snapshot missing — regenerate with:\n"
            "  git show HEAD:backend-api/main.py > /tmp/h.py && "
            "python backend-api/tests/_make_reference.py /tmp/h.py"
        )

    src = ref_path.read_text(encoding="utf-8")
    ns = {"np": np, "Optional": typing.Optional}
    exec(compile(ast.parse(src), str(ref_path), "exec"), ns)
    return ns["_format_points_as_text"]
