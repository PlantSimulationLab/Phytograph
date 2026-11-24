"""The Python port of the app's QSM tube mesh export (phytograph/_qsm_mesh.py)
against src/shared/qsmMesh.contract.json, which vitest generates from and
asserts against the renderer's qsmTube.ts / qsmExport.ts.

Structure must match exactly: file names, line count, every non-numeric token,
every integer (face indices, counts). Numbers match to rounding: cos/sin/acos
may differ in the last bit between V8 and CPython, and the app writes a QSM's
leaves from float32 storage where the port keeps full precision. No backend."""
from __future__ import annotations

import base64
import json
import math
from pathlib import Path

import pytest

from phytograph import QSM, Mesh
from phytograph import _qsm_mesh

ROOT = Path(__file__).resolve().parents[2]
DOC = json.loads((ROOT / "src" / "shared" / "qsmMesh.contract.json").read_text())
INPUT, OUTPUTS = DOC["input"], DOC["outputs"]

CASES = {
    "obj_rank": dict(base_name="tree"),
    "obj_shoot": dict(base_name="tree", color_mode="shoot"),
    "obj_color": dict(base_name="my tree", color_mode="color", solid_color="#336699"),
    "obj_texture": dict(base_name="tree", color_mode="texture", tile_size=0.3,
                        bark=base64.b64decode(INPUT["bark_b64"])),
    "obj_leaves": dict(base_name="tree", leaves=True),
}


def _num(tok: str):
    try:
        return float(tok)
    except ValueError:
        return None


def _same_text(got: str, want: str, label: str) -> None:
    g, w = got.split("\n"), want.split("\n")
    assert len(g) == len(w), f"{label}: {len(g)} lines, contract has {len(w)}"
    for i, (lg, lw) in enumerate(zip(g, w)):
        tg, tw = lg.replace("/", " / ").split(" "), lw.replace("/", " / ").split(" ")
        assert len(tg) == len(tw), f"{label}:{i + 1}: {lg!r} vs {lw!r}"
        for a, b in zip(tg, tw):
            if a == b:
                continue
            fa, fb = _num(a), _num(b)
            assert fa is not None and fb is not None and "." in a + b and \
                math.isclose(fa, fb, rel_tol=1e-7, abs_tol=1e-9), \
                f"{label}:{i + 1}: {lg!r} vs {lw!r}"


def _same_files(got, want, label: str) -> None:
    assert [n for n, _ in got] == [f["name"] for f in want], label
    for (name, content), f in zip(got, want):
        if "bytes_b64" in f:
            assert content == base64.b64decode(f["bytes_b64"]), f"{label}/{name}"
        else:
            _same_text(content, f["text"], f"{label}/{name}")


def _leaves() -> Mesh:
    return Mesh._from_textured_json(INPUT["leaves"])


@pytest.mark.parametrize("case", sorted(CASES))
def test_obj_bundle_matches_the_app(case):
    kw = dict(CASES[case])
    if kw.pop("leaves", False):
        kw["leaves"] = _leaves()
    got = _qsm_mesh.obj_bundle(INPUT["qsm"]["cylinders"], INPUT["qsm"]["shoots"], **kw)
    _same_files(got, OUTPUTS[case], case)


def test_ply_matches_the_app():
    got = _qsm_mesh.ply_text(INPUT["qsm"]["cylinders"], INPUT["qsm"]["shoots"])
    _same_text(got, OUTPUTS["ply"][0]["text"], "ply")


def test_qsm_to_obj_writes_the_bundle_beside_the_path(tmp_path):
    q = QSM(cylinders=INPUT["qsm"]["cylinders"], shoots=INPUT["qsm"]["shoots"], metrics={})
    out = q.to_obj(tmp_path / "my tree.obj", color_mode="color", color="#336699")
    assert out == tmp_path / "my_tree.obj"
    want = OUTPUTS["obj_color"]
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(f["name"] for f in want)
    _same_text(out.read_text(), want[0]["text"], "to_obj")
    ply = q.to_ply(tmp_path / "t.ply")
    _same_text(ply.read_text(), OUTPUTS["ply"][0]["text"], "to_ply")


def test_textured_qsm_writes_the_bark_image(tmp_path):
    q = QSM(cylinders=INPUT["qsm"]["cylinders"], shoots=INPUT["qsm"]["shoots"], metrics={})
    bark = base64.b64decode(INPUT["bark_b64"])
    q.to_obj(tmp_path / "tree.obj", color_mode="texture", bark=bark, tile_size=0.3)
    assert (tmp_path / "tree_bark.jpg").read_bytes() == bark
    assert "map_Kd tree_bark.jpg" in (tmp_path / "tree.mtl").read_text()
    with pytest.raises(ValueError, match="color_mode"):
        q.to_obj(tmp_path / "x.obj", color_mode="rainbow")


@pytest.mark.parametrize("value,js", [(0.0078125, "0.007813"), (-0.0078125, "-0.007813"),
                                      (-1e-9, "-0.000000"), (-0.0, "0.000000"), (1.5, "1.500000")])
def test_f6_rounds_as_javascripts_tofixed(value, js):
    assert _qsm_mesh.f6(value) == js
