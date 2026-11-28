"""`Backend.attach_app()`: driving the running app's backend through the connection file the
app writes (src/main/connectionFile.ts). The session's real backend stands in for the app's:
the test writes the file the app would, with that backend's port and token."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

import phytograph as pg
from phytograph.backend import APP_CONNECTION_FILE
from phytograph.errors import BackendNotFound


def _write_connection(folder, backend, pid):
    token = backend._transport._client.headers.get("X-Phytograph-Token")
    port = int(backend.url.rsplit(":", 1)[1])
    (folder / APP_CONNECTION_FILE).write_text(json.dumps({
        "port": port, "token": token, "pid": pid, "version": backend.version,
        "url": backend.url}))


def test_attach_app_drives_the_apps_backend_and_close_only_disconnects(backend, tmp_path):
    _write_connection(tmp_path, backend, os.getpid())
    attached = pg.Backend.attach_app(user_data_dir=tmp_path)
    try:
        assert attached.url == backend.url
        assert attached.version == backend.version
        assert isinstance(attached.riegl_status()["available"], bool)   # an authenticated call
    finally:
        attached.close()
    # The "app's" backend is still serving after the script disconnected.
    assert isinstance(backend.riegl_status()["available"], bool)


def test_attach_app_reads_the_folder_from_the_environment(backend, tmp_path, monkeypatch):
    _write_connection(tmp_path, backend, os.getpid())
    monkeypatch.setenv("PHYTOGRAPH_APP_USER_DATA", str(tmp_path))
    attached = pg.Backend.attach_app()
    try:
        assert attached.url == backend.url
    finally:
        attached.close()


def test_attach_app_without_a_running_app_says_so(tmp_path):
    with pytest.raises(BackendNotFound, match="No running Phytograph app"):
        pg.Backend.attach_app(user_data_dir=tmp_path)


@pytest.mark.skipif(sys.platform == "win32", reason="the stale-pid check is POSIX-only")
def test_attach_app_refuses_a_file_left_by_an_app_that_exited(backend, tmp_path):
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    _write_connection(tmp_path, backend, gone.pid)
    with pytest.raises(BackendNotFound, match="stale"):
        pg.Backend.attach_app(user_data_dir=tmp_path)
