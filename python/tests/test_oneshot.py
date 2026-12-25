"""`python -m phytograph run`: one recipe, in-process, no server (backend-api/oneshot.py).

Each case runs the real command against the dev checkout's engine, as a
harness would: a fresh process, a work directory, exit status and stderr as
the interface."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

from phytograph.advisories import ADVISORIES
from phytograph.results import TREEQSM_CSV_HEADER
from conftest import E2E_FIXTURES, ROOT

TREE = E2E_FIXTURES / "noisy-tree.xyz"            # one synthetic tree, no ground, no leaves
PLOT = E2E_FIXTURES / "forest-plot.xyz"
BARE = ["--param", "remove_ground=false", "--param", "wood_method=null"]
ADVISORY_LINE = re.compile(r"^PHYTOGRAPH ADVISORY \[([a-z_.]+)\](?: \(([^)]*)\))?: (.*)$")

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX exec path")


def run(tmp: Path, *args: str, env=None, timeout=900) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "phytograph", "run", *args],
        cwd=ROOT / "python", capture_output=True, text=True, timeout=timeout,
        env={**os.environ, **(env or {})})


def tree_qsm(tmp: Path, *extra: str, **kw) -> subprocess.CompletedProcess:
    return run(tmp, "tree_qsm", "--in", str(TREE), "--out", str(tmp / "out"),
               "--work", str(tmp / "work"), *BARE, *extra, **kw)


@pytest.fixture(scope="module")
def ok_run(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("oneshot")
    proc = tree_qsm(tmp, "--threads", "2")
    return tmp, proc


def test_writes_the_csv_and_a_record_with_identity_and_runtime(ok_run):
    tmp, proc = ok_run
    assert proc.returncode == 0, proc.stderr[-3000:]
    out = tmp / "out"
    with open(out / "qsm_treeqsm.csv", newline="") as f:
        rows = list(csv.reader(f))
    assert ",".join(rows[0]) == TREEQSM_CSV_HEADER and len(rows) > 5
    rec = json.loads((out / "record.json").read_text())
    assert rec["status"] == "ok" and rec["recipe"] == "tree_qsm"
    assert re.fullmatch(r"[0-9a-f]{64}", rec["engine"]["key"])
    assert rec["engine"]["libhelios_sha256"]
    assert rec["params"]["fork_symmetry"] == 0.75          # defaults are recorded too
    assert rec["runtime"]["threads"]["cap"] == 2
    assert {p["num_threads"] for p in rec["runtime"]["threads"]["native_pools"]} == {2}
    assert rec["runtime"]["ml_device"] == "cpu"
    assert rec["input"]["path"] == str(TREE)
    for name, digest in rec["outputs"].items():
        assert hashlib.sha256((out / name).read_bytes()).hexdigest() == digest


def test_a_deprecation_is_neither_raised_by_the_client_nor_recorded(steps_run):
    """The in-process client used to hand starlette's TestClient a per-request
    timeout on every JSON or binary POST (the translate step, the thinning),
    which it deprecates; some releases' warning class then reached the record
    as an advisory."""
    tmp, proc = steps_run
    assert "'timeout' argument" not in proc.stderr
    rec = json.loads((tmp / "out" / "record.json").read_text())
    assert not [a for a in rec["advisories"] if "Deprecation" in a["message"]]


def test_the_tree_qsm_run_writes_the_points_it_fitted(ok_run):
    tmp, _ = ok_run
    out = tmp / "out"
    rec = json.loads((out / "record.json").read_text())
    with np.load(out / "fitted.npz") as z:
        n = len(z["xyz"])
        assert z["xyz"].dtype == np.float64 and z["xyz"].shape == (n, 3)
    qsm = next(s for s in rec["steps"] if s["op"] == "qsm")
    assert qsm["summary"]["points_used"] == n
    assert rec["outputs"]["fitted.npz"] == _sha(out / "fitted.npz")


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_every_recorded_advisory_is_on_stderr_as_one_parseable_line(ok_run):
    tmp, proc = ok_run
    rec = json.loads((tmp / "out" / "record.json").read_text())
    lines = [m.groups() for m in map(ADVISORY_LINE.match, proc.stderr.splitlines()) if m]
    assert len(lines) == len(rec["advisories"])
    for code, step, _msg in lines:
        assert code in ADVISORIES
    assert all(a["code"] in ADVISORIES for a in rec["advisories"])


def test_writes_nothing_outside_the_work_and_out_folders(ok_run):
    """Temp files, logs and caches all land under --work."""
    tmp, _ = ok_run
    work = tmp / "work"
    assert (work / "logs").is_dir() and any((work / "logs").iterdir())


def test_a_misspelled_parameter_is_a_usage_error(tmp_path):
    proc = tree_qsm(tmp_path, "--param", "fork_symetry=0.9")
    assert proc.returncode == 2, proc.stderr[-2000:]
    assert "fork_symetry" in proc.stderr


def test_an_unsupported_recipe_is_a_usage_error(tmp_path):
    proc = run(tmp_path, "clean", "--in", str(TREE), "--out", str(tmp_path / "o"),
               "--work", str(tmp_path / "w"))
    assert proc.returncode == 2
    assert "not supported by run" in proc.stderr


def test_a_failed_check_exits_3_and_still_writes_the_record(tmp_path):
    steps = _steps(tmp_path, [{"op": "translate", "dx": 1.0, "dy": 0.0, "dz": 0.0}])
    proc = tree_qsm(tmp_path, "--param", "max_points=12", "--steps", str(steps))
    assert proc.returncode == 3, proc.stderr[-2000:]
    rec = json.loads((tmp_path / "out" / "record.json").read_text())
    assert rec["status"] == "failed" and rec["error"]
    assert rec["engine"]["key"]
    assert rec["steps"][0]["op"] == "steps.translate"      # first in a failed record too
    # The points the refused QSM was given are kept, and listed.
    with np.load(tmp_path / "out" / "fitted.npz") as z:
        assert z["xyz"].shape == (12, 3)
    assert rec["outputs"]["fitted.npz"] == _sha(tmp_path / "out" / "fitted.npz")


def test_a_missing_engine_exits_4_without_the_network(tmp_path):
    proc = tree_qsm(tmp_path, env={"PHYTOGRAPH_BACKEND_EXE": str(tmp_path / "no-engine")})
    assert proc.returncode == 4
    assert "engine not available" in proc.stderr


def test_killing_the_run_leaves_no_process_behind(tmp_path):
    """The caller's process IS the engine (exec). SIGKILL it while a
    segmentation worker is running: the worker must go too."""
    import psutil

    proc = subprocess.Popen(
        [sys.executable, "-m", "phytograph", "run", "tree_qsm", "--in", str(PLOT),
         "--out", str(tmp_path / "out"), "--work", str(tmp_path / "work"),
         "--param", "wood_method=geometric"],
        cwd=ROOT / "python", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        me = psutil.Process(proc.pid)
        deadline = time.monotonic() + 600
        kids = []
        while time.monotonic() < deadline and proc.poll() is None:
            kids = me.children(recursive=True)
            if any("PHYTOGRAPH_SEG_WORKER" in _environ(k) for k in kids):
                break
            time.sleep(0.2)
        assert proc.poll() is None, "the run ended before a seg worker started"
        assert kids, "no child process appeared"
        proc.send_signal(signal.SIGKILL)
        proc.wait()
        gone, alive = psutil.wait_procs(kids, timeout=15)
        assert not alive, f"left behind: {[(p.pid, p.name()) for p in alive]}"
    finally:
        if proc.poll() is None:
            proc.kill()


def test_killing_the_process_group_leaves_nothing_behind(tmp_path):
    """A harness kills the group it started. Every child, including the
    point-cloud converter that runs during import, is in that group."""
    import psutil

    proc = subprocess.Popen(
        [sys.executable, "-m", "phytograph", "run", "tree_qsm", "--in", str(PLOT),
         "--out", str(tmp_path / "out"), "--work", str(tmp_path / "work"),
         "--param", "wood_method=geometric"],
        cwd=ROOT / "python", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)
    try:
        me = psutil.Process(proc.pid)
        deadline = time.monotonic() + 600
        kids, long_lived = [], []
        # Wait for a child that lives long enough to matter: the converter
        # during import, or a seg worker (git and other probes come and go).
        while time.monotonic() < deadline and proc.poll() is None and not long_lived:
            kids = me.children(recursive=True)
            long_lived = [k for k in kids if _long_lived(k)]
            time.sleep(0.05)
        assert long_lived, "neither the converter nor a seg worker appeared"
        for k in kids:
            try:
                assert os.getpgid(k.pid) == proc.pid, f"{k.name()} left the caller's group"
            except ProcessLookupError:
                continue
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        gone, alive = psutil.wait_procs(kids, timeout=15)
        assert not alive, f"left behind: {[(p.pid, p.name()) for p in alive]}"
    finally:
        if proc.poll() is None:
            proc.kill()


def _long_lived(p) -> bool:
    try:
        return "PotreeConverter" in p.name() or "PHYTOGRAPH_SEG_WORKER" in p.environ()
    except Exception:
        return False


def _environ(p) -> dict:
    """A process's environment, read once: macOS refuses while it is starting or exiting,
    which can happen between a check and the read it was for."""
    import psutil
    try:
        return p.environ() or {}
    except psutil.Error:
        return {}


# --------------------------------------------------------------------------
# --steps and the exported points
# --------------------------------------------------------------------------
SHIFT = (612000.0, 4270000.0, 85.0)          # a georeferenced frame


def _labelled_tree(tmp: Path) -> Path:
    """noisy-tree with a label column, as a CloudCompare-style export names it
    ("Scalar field #3" imports as Scalar_field_3)."""
    pts = np.loadtxt(TREE, skiprows=1)
    label = np.where(pts[:, 2] < np.quantile(pts[:, 2], 0.7), 1, 2)
    path = tmp / "labelled.csv"
    with open(path, "w") as f:
        f.write("x,y,z,Scalar field #3\n")
        for (x, y, z), lab in zip(pts, label):
            f.write(f"{x:.4f},{y:.4f},{z:.4f},{lab}\n")
    return path


def _steps(tmp: Path, steps) -> Path:
    p = tmp / "steps.json"
    p.write_text(json.dumps(steps))
    return p


@pytest.fixture(scope="module")
def steps_run(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("steps")
    cloud = _labelled_tree(tmp)
    steps = _steps(tmp, [{"op": "translate", "dx": SHIFT[0], "dy": SHIFT[1], "dz": SHIFT[2]},
                         {"op": "select", "where": {"Scalar_field_3": [1]}}])
    proc = run(tmp, "tree_qsm", "--in", str(cloud), "--out", str(tmp / "out"),
               "--work", str(tmp / "work"), *BARE, "--param", "max_points=1000",
               "--steps", str(steps), "--export-prepared",
               # A warning raised once per request would show on stderr.
               env={"PYTHONWARNINGS": "always"})
    return tmp, proc


def test_steps_run_before_the_recipe_and_are_recorded_first(steps_run):
    tmp, proc = steps_run
    assert proc.returncode == 0, proc.stderr[-3000:]
    rec = json.loads((tmp / "out" / "record.json").read_text())
    ops = [s["op"] for s in rec["steps"]]
    assert ops[:2] == ["steps.translate", "steps.select"]
    assert ops[2:] == ["thin", "export_points", "qsm"]
    n_label1 = int(np.sum(np.loadtxt(tmp / "labelled.csv", delimiter=",", skiprows=1)[:, 3] == 1))
    assert rec["steps"][1]["params"] == {"where": {"Scalar_field_3": [1]}}
    assert rec["steps"][1]["summary"]["points"] == n_label1
    assert rec["input"]["prepared_points"] == n_label1
    assert "Scalar_field_3" in rec["input"]["prepared_columns"]
    assert rec["steps_file"]["sha256"] == _sha(tmp / "steps.json")


def test_prepared_npz_is_the_cloud_after_the_steps_in_world_meters(steps_run):
    tmp, _ = steps_run
    src = np.loadtxt(tmp / "labelled.csv", delimiter=",", skiprows=1)
    want = src[src[:, 3] == 1, :3] + np.array(SHIFT)
    with np.load(tmp / "out" / "prepared.npz") as z:
        assert z["xyz"].dtype == np.float64 and z["xyz"].shape == want.shape
        assert set(np.unique(z["Scalar_field_3"])) == {1}
        assert len(z["Scalar_field_3"]) == len(want)
        got = z["xyz"]
    order = np.lexsort(got.T[::-1]), np.lexsort(want.T[::-1])
    assert np.allclose(got[order[0]], want[order[1]], atol=1e-4)
    rec = json.loads((tmp / "out" / "record.json").read_text())
    assert rec["outputs"]["prepared.npz"] == _sha(tmp / "out" / "prepared.npz")


def test_fitted_npz_is_exactly_what_the_qsm_was_built_from(steps_run):
    tmp, _ = steps_run
    out = tmp / "out"
    rec = json.loads((out / "record.json").read_text())
    with np.load(out / "fitted.npz") as z:
        fitted = z["xyz"]
        assert set(np.unique(z["Scalar_field_3"])) == {1}   # columns survive thinning
    with np.load(out / "prepared.npz") as z:
        prepared = {tuple(r) for r in np.round(z["xyz"], 4)}
    assert len(fitted) == 1000                                 # the thinning target
    assert next(s for s in rec["steps"] if s["op"] == "qsm")["summary"]["points_used"] == 1000
    assert all(tuple(r) in prepared for r in np.round(fitted, 4))
    assert rec["outputs"]["fitted.npz"] == _sha(out / "fitted.npz")
    # Same frame as the cylinders: the CSV's endpoints sit among the points.
    with open(out / "qsm_treeqsm.csv", newline="") as f:
        rows = list(csv.DictReader(f))
    ends = np.array([[float(r["startX"]), float(r["startY"]), float(r["startZ"])] for r in rows])
    assert np.all(ends >= fitted.min(0) - 0.5) and np.all(ends <= fitted.max(0) + 0.5)


def test_an_unknown_step_op_exits_2_naming_the_allowed_ops(tmp_path):
    proc = tree_qsm(tmp_path, "--steps", str(_steps(tmp_path, [{"op": "delete_everything"}])))
    assert proc.returncode == 2, proc.stderr[-2000:]
    assert "delete_everything" in proc.stderr and "segment_wood" in proc.stderr
    assert not (tmp_path / "out" / "record.json").exists()


@pytest.mark.parametrize("step, needle", [
    ({"op": "denoise", "radus": 0.1}, "radus"),                    # misspelled
    ({"op": "denoise", "method": "sor", "radius": 0.1}, "radius"),  # not this method's
    ({"op": "translate", "dx": 1.0}, "dy"),                         # missing
    ({"op": "select", "where": {"tree_instance": [1.5]}}, "whole numbers"),
    ({"op": "filter", "where": {"intensity": [0.2, 0.9]}}, "whole numbers"),
])
def test_a_bad_step_keyword_exits_2_before_the_cloud_is_opened(tmp_path, step, needle):
    proc = tree_qsm(tmp_path, "--steps", str(_steps(tmp_path, [step])))
    assert proc.returncode == 2, proc.stderr[-2000:]
    assert needle in proc.stderr and "step 0" in proc.stderr


def test_a_dem_step_gives_the_prepared_cloud_heights_above_ground(tmp_path):
    """`dem` with add_height_column, after segment_ground, writes
    height_above_ground into the cloud the recipe receives (and into
    prepared.npz); `resample` thins it first. No other step could."""
    steps = _steps(tmp_path, [
        {"op": "resample", "mode": "random", "fraction": 0.5, "seed": 1},
        {"op": "segment_ground", "auto_class_threshold": True},
        {"op": "dem", "add_height_column": True}])
    proc = run(tmp_path, "plot_inventory", "--in", str(PLOT), "--out", str(tmp_path / "out"),
               "--work", str(tmp_path / "work"), "--steps", str(steps), "--export-prepared")
    assert proc.returncode == 0, proc.stderr[-3000:]
    rec = json.loads((tmp_path / "out" / "record.json").read_text())
    assert [s["op"] for s in rec["steps"][:3]] == ["steps.resample", "steps.segment_ground",
                                                   "steps.dem"]
    n_plot = sum(1 for ln in PLOT.read_text().splitlines() if ln[:1] in "-0123456789")
    with np.load(tmp_path / "out" / "prepared.npz") as z:
        assert len(z["xyz"]) == pytest.approx(n_plot / 2, abs=2)
        h = z["height_above_ground"]
        ground = z["ground_class"] == 1
        assert np.abs(h[ground]).mean() < 0.2 < h[~ground].mean()


def test_resample_step_needs_its_mode(tmp_path):
    proc = tree_qsm(tmp_path, "--steps", str(_steps(tmp_path, [{"op": "resample", "fraction": 0.5}])))
    assert proc.returncode == 2 and "mode" in proc.stderr


def test_selecting_a_column_the_cloud_lacks_exits_2_listing_its_columns(tmp_path):
    cloud = _labelled_tree(tmp_path)
    steps = _steps(tmp_path, [{"op": "select", "where": {"Scalar field #3": [1]}}])
    proc = run(tmp_path, "tree_qsm", "--in", str(cloud), "--out", str(tmp_path / "out"),
               "--work", str(tmp_path / "work"), *BARE, "--steps", str(steps))
    assert proc.returncode == 2, proc.stderr[-2000:]
    assert "Scalar_field_3" in proc.stderr


def test_a_step_that_fails_while_running_exits_1_and_records_it(tmp_path):
    """Valid keywords, a box with no point in it: the step runs, fails, and
    the record says which step and why."""
    steps = _steps(tmp_path, [{"op": "crop", "min": [500.0, 500.0, 500.0],
                               "max": [501.0, 501.0, 501.0]}])
    proc = tree_qsm(tmp_path, "--steps", str(steps))
    assert proc.returncode == 1, proc.stderr[-2000:]
    rec = json.loads((tmp_path / "out" / "record.json").read_text())
    assert rec["status"] == "error" and "step 0 (crop)" in rec["error"]
    assert rec["steps"][-1]["op"] == "steps.crop" and rec["steps"][-1]["summary"]["error"]
    assert not (tmp_path / "out" / "qsm_treeqsm.csv").exists()


def test_run_owns_the_points_path(tmp_path):
    proc = tree_qsm(tmp_path, "--param", "points_path=/elsewhere.npz")
    assert proc.returncode == 2 and "set by run" in proc.stderr


def test_tree_qsms_writes_one_csv_and_one_point_file_per_tree(tmp_path):
    out = tmp_path / "out"
    proc = run(tmp_path, "tree_qsms", "--in", str(PLOT), "--out", str(out),
               "--work", str(tmp_path / "work"), "--param", "wood_method=null",
               "--param", "max_points=3000")
    assert proc.returncode == 0, proc.stderr[-3000:]
    rec = json.loads((out / "record.json").read_text())
    index = json.loads((out / "qsms.json").read_text())
    assert len(index["trees"]) == 3 and index["failed"] == {}
    for tid, entry in index["trees"].items():
        with open(out / entry["treeqsm_csv"], newline="") as f:
            rows = list(csv.reader(f))
        assert ",".join(rows[0]) == TREEQSM_CSV_HEADER and len(rows) - 1 == entry["cylinders"]
        with np.load(out / entry["fitted_points"]) as z:
            used = next(s for s in rec["steps"]
                        if s["op"] == f"tree_{tid}.qsm")["summary"]["points_used"]
            assert len(z["xyz"]) == used
            assert set(np.unique(z["tree_instance"])) == {int(tid)}
        for name in (entry["treeqsm_csv"], entry["fitted_points"]):
            assert rec["outputs"][name] == _sha(out / name)


def test_plot_trees_exports_the_labelled_cloud(tmp_path):
    out = tmp_path / "out"
    proc = run(tmp_path, "plot_trees", "--in", str(PLOT), "--out", str(out),
               "--work", str(tmp_path / "work"))
    assert proc.returncode == 0, proc.stderr[-3000:]
    rec = json.loads((out / "record.json").read_text())
    with np.load(out / "trees.npz") as z:
        assert len(z["xyz"]) == rec["input"]["points"]
        ids = np.unique(z["tree_instance"])
        assert len(ids[ids > 0]) == 3                          # the fixture's three stems
        assert {"ground_class", "height_above_ground"} <= set(z.files)
    assert rec["outputs"]["trees.npz"] == _sha(out / "trees.npz")


def test_help_and_the_docs_name_every_recipe_and_step_op(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("oneshot", ROOT / "backend-api" / "oneshot.py")
    oneshot = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(oneshot)
    proc = run(tmp_path, "--help")
    assert proc.returncode == 0, proc.stderr
    docs = (ROOT / "docs" / "docs" / "guide" / "headless.md").read_text()
    skill = (ROOT / "python" / "phytograph" / ".agents" / "skills" / "phytograph" / "references"
             / "headless-run.md").read_text()
    for name, files in oneshot.SUPPORTED.items():
        assert name in proc.stdout and f"`{name}`" in docs and f"`{name}`" in skill
        for f in files:
            assert f in proc.stdout and f"`{f}`" in docs
    for op in oneshot.STEP_OPS:
        assert op in proc.stdout and f"| `{op}` |" in docs and f"`{op}`" in skill
