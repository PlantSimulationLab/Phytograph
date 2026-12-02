"""Advisories carry stable codes, and recipes capture warnings into their record."""
from __future__ import annotations

import ast
import json
import warnings
from pathlib import Path

import pytest

from phytograph import advisories, recipes
from phytograph._transport import Transport
from phytograph.advisories import ADVISORIES, Advisory, QSMFailedWarning
from phytograph.errors import PhytographError

PKG = Path(advisories.__file__).resolve().parent


def _emitted_codes():
    """Every code literal passed to _advise/Advisory, every `code = "..."` on a
    warning class, and every value of recipes._ADVISORY_KEYS."""
    codes = set(recipes._ADVISORY_KEYS.values())
    for path in PKG.glob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", None))
                if name in ("_advise", "Advisory") and node.args and \
                        isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    codes.add(node.args[0].value)
            if isinstance(node, ast.ClassDef):
                for stmt in node.body:
                    if isinstance(stmt, ast.Assign) and any(
                            getattr(t, "id", None) == "code" for t in stmt.targets) \
                            and isinstance(stmt.value, ast.Constant):
                        codes.add(stmt.value.value)
    return codes


def test_every_emitted_code_is_registered():
    codes = _emitted_codes()
    assert "qsm.inferred_radius" in codes and "qsm.tree_failed" in codes   # the scan works
    assert codes <= set(ADVISORIES), sorted(codes - set(ADVISORIES))


def test_an_unregistered_code_is_refused():
    with pytest.raises(ValueError, match="unregistered"):
        Advisory("made.up", "x")


def test_the_stderr_line_is_one_parseable_line():
    line = Advisory("backend.warning", "two\nlines", "segment_wood").line()
    assert line == "PHYTOGRAPH ADVISORY [backend.warning] (segment_wood): two\\nlines"
    assert "\n" not in line


def test_response_fields_map_to_codes():
    got = recipes._advisories({"warnings": ["w1"], "ground_warning": True,
                               "fusion_warning": "two trunks", "scene_advisory": "orchard?",
                               "points": 5})
    assert ("backend.warning", "w1") in got
    assert ("backend.fusion_warning", "two trunks") in got
    assert ("registration.scene", "orchard?") in got
    assert any(code == "backend.ground_warning" for code, _ in got)
    assert len(got) == 4


def _record():
    return recipes.RecipeRecord(recipe="t", params={}, phytograph_version="0", backend_version=None,
                                input={})


def test_a_dropped_tree_lands_in_the_record_and_is_still_shown():
    @recipes._records_warnings
    def recipe():
        warnings.warn("QSM failed for tree 3: too few points", QSMFailedWarning)
        warnings.warn("something generic", RuntimeWarning)
        return None, _record()

    with warnings.catch_warnings(record=True) as shown:
        warnings.simplefilter("always")
        _, rec = recipe()
    codes = {a["code"]: a["message"] for a in rec.advisories}
    assert codes["qsm.tree_failed"] == "QSM failed for tree 3: too few points"
    assert codes["python.warning"] == "RuntimeWarning: something generic"
    assert {w.category for w in shown} == {QSMFailedWarning, RuntimeWarning}
    json.dumps(rec.to_dict())


def test_a_failing_recipe_carries_its_warnings_in_the_error():
    @recipes._records_warnings
    def recipe():
        rec = _record()
        warnings.warn("QSM failed for tree 1: x", QSMFailedWarning)
        raise rec._fail("nothing usable")

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with pytest.raises(recipes.RecipeError) as e:
            recipe()
    assert any(a["code"] == "qsm.tree_failed" for a in e.value.detail["advisories"])


def test_an_auto_confirmed_cost_gate_is_a_coded_warning():
    t = Transport("http://127.0.0.1:1", None)
    sent = []

    def send(body):
        sent.append(body)
        if not body.get("acknowledge_cost"):
            raise PhytographError("x", status=409, detail={"cost_warning": {"message": "~5 min"},
                                                           "message": "~5 min"})
        return {"ok": True}

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert t._with_cost_gate("/api/x", {}, send) == {"ok": True}
    assert [w.category.code for w in caught] == ["backend.cost_acknowledged"]
    assert sent[-1]["acknowledge_cost"] is True


def test_deprecations_are_shown_but_not_recorded():
    @recipes._records_warnings
    def recipe():
        warnings.warn("old API", DeprecationWarning)
        return None, _record()

    with warnings.catch_warnings(record=True) as shown:
        warnings.simplefilter("always")
        _, rec = recipe()
    assert rec.advisories == []
    assert [w.category for w in shown] == [DeprecationWarning]


class StarletteDeprecationWarning(UserWarning):
    """Shaped like the one some starlette releases raise: a deprecation that
    does not derive from DeprecationWarning."""


def test_a_deprecation_by_name_is_not_recorded_either():
    @recipes._records_warnings
    def recipe():
        warnings.warn("You should not use the 'timeout' argument", StarletteDeprecationWarning)
        warnings.warn("a real result warning", UserWarning)
        return None, _record()

    with warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        _, rec = recipe()
    assert [a["code"] for a in rec.advisories] == ["python.warning"]
    assert "real result" in rec.advisories[0]["message"]


def test_an_injected_client_is_never_handed_a_per_request_timeout():
    """starlette's TestClient warns on every request given `timeout`, and the
    one-shot mode sends every request through one."""
    import httpx

    seen = []

    def handler(request):
        seen.append(request.extensions.get("timeout"))
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(base_url="http://in-process", transport=httpx.MockTransport(handler),
                          timeout=httpx.Timeout(7.0))
    sent = []

    class Spy:
        def __getattr__(self, name):
            fn = getattr(client, name)

            def call(*a, **kw):
                sent.append((name, kw.get("timeout", "absent")))
                return fn(*a, **kw)
            return call

    t = Transport("http://in-process", None, client=Spy())
    t.post_json("/api/x", {})
    t.post_bytes("/api/y", b"")
    assert sent == [("post", "absent"), ("post", "absent")]
    assert all(s["read"] == 7.0 for s in seen)


def _mock_transport(body):
    import httpx
    client = httpx.Client(base_url="http://in-process",
                          transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)))
    return Transport("http://in-process", None, client=client)


def test_a_tool_response_s_warning_fields_are_python_warnings_at_the_callers_line():
    """What the app shows as a warning toast, a low-level call raises through
    `warnings`: one coded warning per field, named for the tool, and attributed
    to this file, not to the client's internals."""
    t = _mock_transport({"success": True, "warnings": ["w1", "w2"],
                         "fusion_warning": "two trunks in segment 4", "ground_warning": True,
                         "grid_warning": True, "grid_message": "No grid box was specified"})
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        t.post_json("/api/cloud/session/abc/segment_trees", {})
    got = [(w.category, str(w.message)) for w in caught]
    assert got == [
        (advisories.BackendWarning, "segment_trees: w1"),
        (advisories.BackendWarning, "segment_trees: w2"),
        (advisories.TreeFusionWarning, "segment_trees: two trunks in segment 4"),
        (advisories.GroundLabelsWarning,
         "segment_trees: This cloud hasn't been through segment_ground(). If it still "
         "contains ground, run that first; otherwise ground under each crown is counted "
         "as part of that tree."),
        (advisories.GridWarning, "segment_trees: No grid box was specified"),
    ]
    assert {Path(w.filename).resolve() for w in caught} == {Path(__file__).resolve()}
    assert all(issubclass(w.category, advisories.BackendWarning) for w in caught)
    assert caught[2].message.text == "two trunks in segment 4"
    assert caught[2].message.step == "segment_trees"


def test_a_read_and_a_quiet_response_raise_nothing():
    t = _mock_transport({"success": True, "warnings": [], "ground_warning": False,
                         "warning": None, "points": 5})
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        t.post_json("/api/cloud/session/abc/segment_ground", {})
    assert caught == []
    preview = _mock_transport({"warnings": ["PTX structured scan, 1 position"]})
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        preview.post_json("/api/pointcloud/preview", {})  # the options panel's notes
    assert caught == []
    loud = _mock_transport({"warnings": ["stale"]})
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        loud.get_json("/api/cloud/session/abc/info")      # a read repeats nothing
    assert caught == []


def test_a_frame_s_meta_is_read_for_warnings():
    found = advisories.response_warnings(({"quality_warning": "poor fit"}, {"xyz": None}))
    assert found == [(advisories.QualityWarning, "poor fit")]


def test_every_response_field_is_registered_and_recipes_use_the_same_table():
    assert recipes._ADVISORY_KEYS == {k: c.code for k, c in advisories.RESPONSE_FIELDS.items()}
    assert {c.code for c in advisories.RESPONSE_FIELDS.values()} <= set(ADVISORIES)


def test_a_recipe_records_a_tool_s_warning_once():
    """A step records its response's warning fields, and the same call raised
    them as Python warnings: the record holds each once, under the step's name.
    A tool warning a recipe re-words under its own code (as plot_inventory does
    with tree_inventory's) is not recorded a second time either."""
    res = {"warnings": ["base looks like ground"], "fusion_warning": "two trunks"}

    @recipes._records_warnings
    def recipe():
        rec = _record()
        advisories.warn_response(res, "segment_wood")    # what the transport does
        rec._step("segment_wood", {}, res)
        advisories.warn_response({"warnings": ["a stem was occluded"]}, "tree_inventory")
        rec._step("tree_inventory", {}, {"trees": 3})     # a summary, no warning fields
        rec._advise("inventory.tool_warning", "a stem was occluded", "tree_inventory")
        advisories.warn(advisories.BackendWarning, "only a warning", "lad")
        return None, rec

    with warnings.catch_warnings(record=True) as shown:
        warnings.simplefilter("always")
        _, rec = recipe()
    assert [(a["code"], a["message"], a["step"]) for a in rec.advisories] == [
        ("backend.warning", "base looks like ground", "segment_wood"),
        ("backend.fusion_warning", "two trunks", "segment_wood"),
        ("inventory.tool_warning", "a stem was occluded", "tree_inventory"),
        ("backend.warning", "only a warning", "lad"),
    ]
    assert len(shown) == 4      # still shown, once each


def test_the_ground_reminder_is_worded_for_the_tool_and_recipes_agree():
    """`ground_warning` carries no text, so the tool picks the app's reminder;
    a recipe step of the same tool gets the same sentence, which is what lets
    the record keep it once."""
    wood = advisories.response_warnings({"ground_warning": True}, "segment_wood")
    assert wood[0][1].endswith("ground points are classified as wood or leaf.")
    assert recipes._advisories({"ground_warning": True}, "steps.segment_wood")[0][1] == wood[0][1]
    trees = advisories.response_warnings({"ground_warning": True}, "segment/trees")
    assert trees[0][1].endswith("counted as part of that tree.")
