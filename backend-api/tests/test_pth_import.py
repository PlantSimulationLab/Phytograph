"""PyTorch `.pth` point clouds (Pointcept / Point Transformer datasets).

The reader (`pth_reader`) decodes torch.save's zip archive WITHOUT torch and
without executing the pickle, so these tests never import torch either: the
fixtures were written once by `fixtures/generate_pth_fixtures.py`, and the
expected values below are recomputed here from the same recipe.
"""

import io
import pickle
import zipfile
from pathlib import Path

import numpy as np
import pytest

import main
import pth_reader
from tests.binframe import decode_streamed_json

REPO = Path(__file__).resolve().parents[2]
TINY = REPO / "tests" / "e2e" / "fixtures" / "tiny.pth"
TINY_XYZ = REPO / "tests" / "e2e" / "fixtures" / "tiny.xyz"
FIX = Path(__file__).resolve().parent / "fixtures" / "pth"


def _tiny_expected():
    xyz = np.loadtxt(TINY_XYZ, dtype=np.float32)
    n = len(xyz)
    segment = (np.arange(n) % 3).astype(np.int64)
    segment[:4] = -1
    return {
        "xyz": xyz,
        "segment": segment,
        "instance": np.arange(n) // 20,
        "strength": np.linspace(0.0, 100.0, n).astype(np.float32),
        "color": np.stack([np.linspace(0, 1, n), np.full(n, 0.5), np.linspace(1, 0, n)],
                          axis=1).astype(np.float32),
    }


# ---------------------------------------------------------------- the reader

def test_reader_decodes_views_offsets_strides_and_numpy_payloads():
    m = 8
    with pth_reader.PthArchive(str(FIX / "views.pth")) as a:
        obj = a.obj
        coord = a.read_tensor(obj["coord"])
        # A transposed (4, m) tensor: stride (1, m), float64.
        assert coord.dtype == np.float64
        np.testing.assert_array_equal(coord, (np.arange(4 * m) / 4.0).reshape(4, m).T)
        # A slice starting at element 5 of a shared storage.
        np.testing.assert_array_equal(a.read_tensor(obj["label"]), (np.arange(m + 10) * 7)[5:5 + m])
        # bfloat16 widens to float32 exactly (bf16 is the top half of a float32).
        half = a.read_tensor(obj["half"])
        assert half.dtype == np.float32
        np.testing.assert_allclose(half, np.linspace(0, 1, m), atol=1 / 128)
        np.testing.assert_array_equal(a.read_tensor(obj["mask"]), np.arange(m) % 2 == 0)
        # A numpy array saved inside the pickle comes back as itself.
        np.testing.assert_array_equal(obj["feat"], np.arange(m * 2, dtype=np.float32).reshape(m, 2))
        # Leading-rows read (the preview) agrees with the full read.
        np.testing.assert_array_equal(a.read_tensor(obj["coord"], rows=3), coord[:3])


def test_reader_matches_the_tiny_fixture_values():
    exp = _tiny_expected()
    with pth_reader.PthArchive(str(TINY)) as a:
        np.testing.assert_array_equal(a.read_tensor(a.obj["coord"]), exp["xyz"])
        np.testing.assert_array_equal(a.read_tensor(a.obj["segment"]), exp["segment"])
        assert a.obj["scene_id"] == "tiny"


def _zip_with_pickle(path: Path, payload: bytes) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("archive/data.pkl", payload)
        z.writestr("archive/byteorder", "little")
    return path


class _Evil:
    def __init__(self, marker):
        self.marker = marker

    def __reduce__(self):
        import os
        return (os.system, (f"touch {self.marker}",))


def test_a_pickle_that_would_run_code_is_refused_without_running_it(tmp_path):
    marker = tmp_path / "pwned"
    p = _zip_with_pickle(tmp_path / "evil.pth", pickle.dumps({"coord": _Evil(marker)}, protocol=2))
    with pytest.raises(pth_reader.PthError, match="refusing to load"):
        pth_reader.PthArchive(str(p))
    assert not marker.exists()


def test_codecs_encode_is_allowed_only_for_plain_strings(tmp_path):
    # GLOBAL _codecs encode, then call it with a non-string argument.
    payload = (b"\x80\x02c_codecs\nencode\nq\x00K\x01X\x06\x00\x00\x00base64\x86R.")
    p = _zip_with_pickle(tmp_path / "codecs.pth", payload)
    with pytest.raises(pth_reader.PthError):
        pth_reader.PthArchive(str(p))


def test_a_model_checkpoint_is_refused_with_its_contents_named():
    with pth_reader.PthArchive(str(FIX / "checkpoint.pth")) as a:
        with pytest.raises(pth_reader.PthError, match=r"no point positions.*encoder\.weight \[4, 3\]"):
            pth_reader.find_point_dict(a.obj)


def test_legacy_and_non_torch_files_are_refused_with_a_reason(tmp_path):
    legacy = tmp_path / "legacy.pth"
    legacy.write_bytes(pickle.dumps({"x": 1}, protocol=2))
    with pytest.raises(pth_reader.PthError, match="legacy"):
        pth_reader.PthArchive(str(legacy))
    site = tmp_path / "easy-install.pth"
    site.write_text("/usr/lib/python3/site-packages\n")
    with pytest.raises(pth_reader.PthError, match="not a PyTorch archive"):
        pth_reader.PthArchive(str(site))


def test_integer_fields_narrow_to_int32_only_when_they_fit():
    assert main._pth_field_dtype(np.array([-1, 0, 7], dtype=np.int64)) == np.dtype("int32")
    assert main._pth_field_dtype(np.array([0, 2 ** 40], dtype=np.int64)) == np.dtype("float64")
    assert main._pth_field_dtype(np.array([True, False])) == np.dtype("uint8")
    assert main._pth_field_dtype(np.zeros(3, dtype=np.float16)) == np.dtype("float32")


def test_color_scale_is_detected_from_the_values():
    np.testing.assert_array_equal(main._pth_rgb8(np.array([[0.0, 0.5, 1.0]], np.float32)), [[0, 128, 255]])
    np.testing.assert_array_equal(main._pth_rgb8(np.array([[0.0, 128.0, 255.0]], np.float32)), [[0, 128, 255]])
    np.testing.assert_array_equal(main._pth_rgb8(np.array([[0, 128, 255]], np.uint8)), [[0, 128, 255]])


# ---------------------------------------------------------------- the endpoints

def _preview(client, path):
    res = client.post("/api/pointcloud/preview", json={"file_path": str(path)})
    assert res.status_code == 200, res.text
    return res.json()


def test_preview_offers_every_field_with_the_right_role(client):
    body = _preview(client, TINY)
    assert body["kind"] == "pth"
    cols = {c["header_name"]: c for c in body["columns"]}
    assert [cols[f"coord[{i}]"]["detected_role"] for i in range(3)] == ["x", "y", "z"]
    assert [cols[f"color[{i}]"]["detected_role"] for i in range(3)] == ["r255", "g255", "b255"]
    assert cols["strength"]["detected_role"] == "intensity"
    assert [cols[f"normal[{i}]"]["suggested_slug"] for i in range(3)] == ["nx", "ny", "nz"]
    # Class and instance ids are offered as Labels (categorical), not gradients.
    for name in ("segment", "instance"):
        assert cols[name]["detected_role"] == "label"
        assert cols[name]["type_hint"] == "categorical"
    assert "scene_id" not in cols            # metadata string, not a field
    assert all(not c["remappable"] for c in body["columns"])
    # Sample rows are the file's first rows; color is shown on the 0-255 scale.
    first = dict(zip([c["header_name"] for c in body["columns"]], body["sample_rows"][0]))
    exp = _tiny_expected()
    assert float(first["coord[0]"]) == pytest.approx(float(exp["xyz"][0, 0]))
    assert first["color[0]"] == "0" and first["color[2]"] == "255"
    assert first["segment"] == "-1"


def test_preview_explains_a_file_it_cannot_import(client):
    body = _preview(client, FIX / "checkpoint.pth")
    assert body["columns"] == []
    assert "no point positions" in body["warning"]


def _import(client, path, **body):
    res = client.post("/api/cloud/session/create-multi",
                      json={"source_path": str(path), **body})
    assert res.status_code == 200, res.text
    scans = decode_streamed_json(res.content)["scans"]
    assert len(scans) == 1, scans
    return scans[0]


def test_import_carries_every_field_with_exact_values(client):
    scan = _import(client, TINY)
    assert not scan.get("error"), scan
    sid = scan["session"]["session_id"]
    try:
        sess = main._cloud_sessions[sid]
        exp = _tiny_expected()
        assert len(sess.positions) == 60
        np.testing.assert_array_equal(sess.positions, exp["xyz"].astype(np.float64))
        np.testing.assert_array_equal(np.asarray(sess.extras["segment"]), exp["segment"])
        np.testing.assert_array_equal(np.asarray(sess.extras["instance"]), exp["instance"])
        assert np.asarray(sess.extras["segment"]).min() == -1      # signed: the ignore label survives
        np.testing.assert_allclose(np.asarray(sess.extras["nx"]) ** 2 + np.asarray(sess.extras["ny"]) ** 2,
                                   1.0, atol=1e-6)
        rgb8 = (np.asarray(sess.colors) // 256).astype(int)
        np.testing.assert_array_equal(rgb8, np.clip(np.rint(exp["color"] * 255), 0, 255).astype(int))
        assert sess.intensity is not None
        # Strength is a linear ramp, so its LAS intensity is too.
        assert int(np.asarray(sess.intensity)[0]) == 0 and int(np.asarray(sess.intensity)[-1]) == 65535

        # Every slug the preview offered is a slug the import wrote: the wizard's
        # drop / role choices travel by slug for this format.
        offered = {c["suggested_slug"] for c in _preview(client, TINY)["columns"] if c["suggested_slug"]}
        assert offered <= set(sess.extras)
    finally:
        main._cloud_sessions.pop(sid, None)


def test_an_unticked_field_is_dropped_by_slug(client):
    scan = _import(client, TINY, drop_slugs=["instance"])
    sid = scan["session"]["session_id"]
    try:
        extras = main._cloud_sessions[sid].extras
        assert "instance" not in extras and "segment" in extras
    finally:
        main._cloud_sessions.pop(sid, None)


def test_importing_a_checkpoint_fails_with_the_reason(client):
    res = client.post("/api/cloud/session/create-multi",
                      json={"source_path": str(FIX / "checkpoint.pth")})
    if res.status_code == 200:
        scan = decode_streamed_json(res.content)["scans"][0]
        assert "no point positions" in (scan.get("error") or ""), scan
    else:
        assert "no point positions" in res.text


def test_path_loaders_read_pth(tmp_path):
    exp = _tiny_expected()
    pos, colors, intensity = main._load_pointcloud_arrays(str(TINY), None)
    np.testing.assert_array_equal(pos, exp["xyz"].astype(np.float64))
    assert colors.shape == (60, 3) and intensity.shape == (60,)
    assert main._is_binary_scan_file(str(TINY))
    assert main._file_miss_mask(str(TINY), None) is None


def test_a_bad_tensor_view_is_refused_rather_than_read_out_of_bounds(tmp_path):
    # GLOBAL torch._utils._rebuild_tensor_v2 over a 4-element FloatStorage with
    # storage_offset -1: as_strided would read before the buffer.
    payload = (b"\x80\x02}X\x05\x00\x00\x00coordctorch._utils\n_rebuild_tensor_v2\n("
               b"(X\x07\x00\x00\x00storagectorch\nFloatStorage\nX\x01\x00\x00\x000X\x03\x00\x00\x00cpuK\x04tQ"
               b"J\xff\xff\xff\xffK\x04\x85K\x01\x85\x89ccollections\nOrderedDict\n)RtRs.")
    p = tmp_path / "bad.pth"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("archive/data.pkl", payload)
        z.writestr("archive/data/0", np.zeros(4, np.float32).tobytes())
    with pytest.raises(pth_reader.PthError, match="negative or mismatched"):
        pth_reader.PthArchive(str(p))


def test_views_fixture_imports_every_kind_of_field_through_the_plan(client):
    m = 8
    body = _preview(client, FIX / "views.pth")
    cols = {c["header_name"]: c for c in body["columns"]}
    # Columns past the third of the position tensor, an (N, 2) numpy array split
    # per column, a bool and a bfloat16 tensor; `grid` (3x3) is not per point.
    assert cols["coord[3]"]["suggested_slug"] == "coord_3"
    assert [cols[f"feat[{i}]"]["suggested_slug"] for i in range(2)] == ["feat_0", "feat_1"]
    assert cols["label"]["detected_role"] == "label"
    assert cols["mask"]["detected_role"] == "extra" and cols["half"]["detected_role"] == "extra"
    assert "grid" not in cols and "grid [3, 3]" in body["warning"]

    scan = _import(client, FIX / "views.pth")
    assert not scan.get("error"), scan
    sid = scan["session"]["session_id"]
    try:
        s = main._cloud_sessions[sid]
        coord = (np.arange(4 * m) / 4.0).reshape(4, m).T
        np.testing.assert_array_equal(s.positions, coord[:, :3])
        ex = {k: np.asarray(v, dtype=np.float64) for k, v in s.extras.items()}
        np.testing.assert_array_equal(ex["coord_3"], coord[:, 3])
        np.testing.assert_array_equal(ex["label"], (np.arange(m + 10) * 7)[5:5 + m])
        np.testing.assert_array_equal(ex["mask"], (np.arange(m) % 2 == 0).astype(float))
        np.testing.assert_allclose(ex["half"], np.linspace(0, 1, m), atol=1 / 128)
        np.testing.assert_array_equal(np.stack([ex["feat_0"], ex["feat_1"]], axis=1),
                                      np.arange(m * 2).reshape(m, 2))
        assert set(s.extras) == {c["suggested_slug"] for c in body["columns"] if c["suggested_slug"]}
    finally:
        main._cloud_sessions.pop(sid, None)


def test_strength_is_not_mistaken_for_a_class_column():
    with pth_reader.PthArchive(str(TINY)) as a:
        plan = main._pth_column_plan(a)
    assert plan["intensity_key"] == "strength"
    assert {f["slug"]: f["role"] for f in plan["fields"]}["segment"] == "label"
