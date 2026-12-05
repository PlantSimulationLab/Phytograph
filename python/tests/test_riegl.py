"""RIEGL project import from Python (`Backend.open_riegl` and its helpers), against a
real backend. The reader needs RiVLib (and on macOS Docker plus the reader image), which
CI does not have: those tests prove the calls reach the backend and fail cleanly, and the
real import runs only where RIEGL import is available and PHYTOGRAPH_TEST_RIEGL_PROJECT
names a project to read."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from phytograph.errors import PhytographError


def test_riegl_status_reports_the_settings_fields(backend):
    st = backend.riegl_status()
    for key in ("available", "platform_supported", "runtime", "reason"):
        assert key in st, f"riegl_status() lacks {key!r}: {sorted(st)}"
    # Only the Docker runtime (macOS) has a daemon to report on; Windows and Linux
    # call RiVLib directly and their status carries no docker_state.
    if st["runtime"] == "docker":
        assert "docker_state" in st, f"riegl_status() lacks 'docker_state': {sorted(st)}"
    assert isinstance(st["available"], bool)
    assert isinstance(st["reason"], str) and st["reason"]


def test_open_riegl_rejects_a_misspelled_option_before_any_work(backend, tmp_path):
    with pytest.raises(TypeError, match="frame"):
        backend.open_riegl(tmp_path / "x.riproject", frames="sensor")


def test_open_riegl_fails_cleanly(backend, tmp_path):
    """Whether this machine can read RIEGL or not, a folder that is no project must raise a
    PhytographError carrying the backend's reason (RIEGL unavailable, or not a project),
    not a transport error or a bare dict."""
    missing = tmp_path / "not_a_project.riproject"
    missing.mkdir()
    with pytest.raises(PhytographError) as err:
        backend.open_riegl(missing)
    assert err.value.status in (400, 404, 422, 503), err.value
    assert str(err.value).strip()


@pytest.mark.skipif(not os.environ.get("PHYTOGRAPH_TEST_RIEGL_PROJECT"),
                    reason="set PHYTOGRAPH_TEST_RIEGL_PROJECT to a .riproject or .PROJ to run")
def test_open_riegl_imports_positions_with_their_attributes(backend):
    project = Path(os.environ["PHYTOGRAPH_TEST_RIEGL_PROJECT"])
    st = backend.riegl_status()
    if not st["available"]:
        pytest.skip(f"RIEGL import unavailable here: {st['reason']}")
    names = [s["name"] for s in backend.inspect_riegl(project)["scans"] if not s.get("error")]
    assert names, "the project lists no readable scan position"
    clouds = backend.open_riegl(project, scans=names[:1], frame="local")
    try:
        assert len(clouds) == 1 and clouds[0].name == names[0]
        cols = set(clouds[0].columns)
        for col in ("timestamp", "target_index", "target_count", "reflectance"):
            assert col in cols, f"{col} missing from the imported columns {sorted(cols)}"
        assert len(clouds[0]) > 1000
    finally:
        for c in clouds:
            c.close()


def _store_dir(home: Path) -> Path:
    import sys
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "phytograph"
    if sys.platform == "win32":
        return home / "AppData" / "Roaming" / "phytograph"
    return home / ".config" / "phytograph"


def test_rivlib_falls_back_to_the_apps_setting(monkeypatch, tmp_path):
    """With no argument and no PHYTOGRAPH_RIVLIB_PATH, the client sends the RiVLib folder
    chosen in the app's Settings, and ignores a setting that no longer exists or a store
    it cannot parse."""
    import json
    from phytograph.backend import Backend, _app_rivlib_path
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData" / "Roaming"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("PHYTOGRAPH_RIVLIB_PATH", raising=False)
    store = _store_dir(tmp_path)
    store.mkdir(parents=True)
    rivlib = tmp_path / "rivlib-x86_64-linux"
    rivlib.mkdir()
    (store / "phytograph-store.json").write_text(json.dumps({"settings": {"rivlibPath": str(rivlib)}}))
    assert _app_rivlib_path() == str(rivlib)
    assert Backend._rivlib(None) == str(rivlib)
    assert Backend._rivlib(tmp_path / "explicit") == str(tmp_path / "explicit")
    monkeypatch.setenv("PHYTOGRAPH_RIVLIB_PATH", "/somewhere")
    assert Backend._rivlib(None) is None          # the backend reads the env var itself
    monkeypatch.delenv("PHYTOGRAPH_RIVLIB_PATH")
    (store / "phytograph-store.json").write_text(json.dumps({"settings": {"rivlibPath": str(tmp_path / "gone")}}))
    assert _app_rivlib_path() is None
    (store / "phytograph-store.json").write_text("{not json")
    assert _app_rivlib_path() is None
