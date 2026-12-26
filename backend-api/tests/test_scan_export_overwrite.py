"""A scan export must not destroy files it was not told to replace.

The destination is a FOLDER, so no save dialog asks, and a lone scan's default
name is its own: exporting a cropped `bean.xyz` back into its folder replaced the
raw scan silently. Files were also written in place, so a full disk truncated
the one being replaced, and a cancel deleted every file "written so far",
including ones that had replaced the user's.
"""

import queue
import threading

import numpy as np
import pytest

import main

_ORIGINAL = "the user's raw scan\n"


def _scan(label, n=50):
    rng = np.random.default_rng(len(label))
    return {"label": label, "origin": [0.0, 0.0, 2.0], "n_theta": 10, "n_phi": 10,
            "points": rng.uniform(-1.0, 1.0, (n, 3)).tolist()}


def _body(dest, labels=("bean",), **kw):
    return {"scans": [_scan(name) for name in labels], "base_name": "", "write_xml": False,
            "data_format": "xyz", "dest_dir": str(dest), **kw}


def _contents(folder):
    return {p.name: p.read_text() for p in folder.iterdir()}


@pytest.mark.parametrize("kw, blocked", [
    ({}, ["bean.xyz"]),
    ({"write_xml": True, "base_name": "bean"}, ["bean.xml", "bean.xyz"]),
])
def test_the_endpoint_refuses_and_names_the_files(client, tmp_path, kw, blocked):
    if kw.get("write_xml"):
        pytest.importorskip("pyhelios")
    for name in blocked:
        (tmp_path / name).write_text(_ORIGINAL)
    before = _contents(tmp_path)
    resp = client.post("/api/scan/export-xml", json=_body(tmp_path, **kw))
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["code"] == "files_exist" and detail["existing_files"] == blocked
    assert _contents(tmp_path) == before

    # Told to, it replaces them, and leaves nothing else behind.
    resp = client.post("/api/scan/export-xml", json=_body(tmp_path, overwrite=True, **kw))
    assert resp.status_code == 200
    after = _contents(tmp_path)
    assert sorted(after) == blocked
    assert all(text != _ORIGINAL for text in after.values())
    assert len(after["bean.xyz"].splitlines()) == 51


def test_a_different_name_is_not_blocked(client, tmp_path):
    (tmp_path / "bean.xyz").write_text(_ORIGINAL)
    assert client.post("/api/scan/export-xml",
                       json=_body(tmp_path, base_name="cropped")).status_code == 200
    assert sorted(_contents(tmp_path)) == ["bean.xyz", "cropped.xyz"]
    assert (tmp_path / "bean.xyz").read_text() == _ORIGINAL


def test_a_cancel_leaves_the_files_it_would_have_replaced(tmp_path):
    for name in ("a.xyz", "b.xyz"):
        (tmp_path / name).write_text(_ORIGINAL)
    evt = threading.Event()

    class CancelOnSecond(main._ProgressReporter):
        def __call__(self, fraction, message):
            if "(2/2)" in message:
                evt.set()
            super().__call__(fraction, message)

    with pytest.raises(main.ScanCanceled):
        main._do_scan_export(
            main.ScanExportRequest(**_body(tmp_path, labels=("a", "b"), overwrite=True)),
            progress=CancelOnSecond(queue.Queue(), evt), cancel_event=evt)
    assert _contents(tmp_path) == {"a.xyz": _ORIGINAL, "b.xyz": _ORIGINAL}


def test_a_failed_write_leaves_the_file_it_would_have_replaced(tmp_path, monkeypatch):
    (tmp_path / "bean.xyz").write_text(_ORIGINAL)

    def disk_full(self, data):
        with open(self, "wb") as fh:
            fh.write(data[:20])
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(main.Path, "write_bytes", disk_full)
    res = main._do_scan_export(main.ScanExportRequest(**_body(tmp_path, overwrite=True)))
    assert res["success"] is False and "No space left" in res["error"]
    monkeypatch.undo()
    assert _contents(tmp_path) == {"bean.xyz": _ORIGINAL}


@pytest.mark.parametrize("fmt", ["las", "laz", "ply", "xyz", "csv", "txt", "obj", "asc",
                                 "pts", "pcd", "e57", "ptx"])
def test_the_names_checked_are_the_names_written(tmp_path, fmt):
    """The refusal predicts names; a format that wrote another one would slip past it."""
    req = main.ScanExportRequest(**_body(tmp_path, labels=("a", "b"), data_format=fmt))
    res = main._do_scan_export(req)
    assert res["success"] is True, res.get("error")
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(main._scan_export_file_names(req))
