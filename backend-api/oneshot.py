"""One-shot mode: run one recipe in this process and exit. No server, no socket.

    phytograph_backend --run-recipe RECIPE --in CLOUD --out DIR --work DIR \\
        [--steps FILE.json] [--export-prepared] [--record PATH] [--param k=v ...]
        [--import k=v ...] [--threads N] [--ml-device cpu]

Usually reached through ``python -m phytograph run ...``, which finds the
installed engine (never downloading it) and execs this. Built for a confined
harness: no network (not even loopback), a read-only engine, one writable
work directory, a thread budget, and nothing left running afterwards.

The recipe runs against the FastAPI app through a starlette ``TestClient``,
which calls the ASGI app directly, so the client code (``phytograph.recipes``)
is the same code a script runs against a server.

Two phases, because of import order:

* :func:`prepare` runs at the very top of ``backend_wrapper.py``, before
  anything imports numpy. It parses the arguments (and the ``--steps`` file's
  ops), points every location the engine writes at the work directory, and
  sets the thread cap, both of which native libraries read only when they
  load. Standard library only.
* :func:`run` runs once ``main.app`` is imported. It checks every step's
  keywords against the real ``Cloud`` method before opening the cloud.

Exit status: 0 success; 2 bad usage, a bad parameter or a bad step; 3 the
recipe's check failed (``RecipeError``; the record is still written, with
``status: "failed"``); 1 anything else, a step that failed while running
included (the record is written, with ``status: "error"``). Each advisory is
also printed to stderr as one line,
``PHYTOGRAPH ADVISORY [code] (step): message``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional

FLAG = "--run-recipe"

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_RECIPE = 0, 1, 2, 3

# Recipes `run` can execute, and the files each writes into --out (`<id>` is a
# tree_instance id). This table is the one source of what `run` can do.
SUPPORTED = {
    "tree_qsm": ("qsm_treeqsm.csv", "qsm.json", "fitted.npz"),
    "tree_qsms": ("qsms.json", "tree_<id>_treeqsm.csv", "tree_<id>_fitted.npz"),
    "plot_trees": ("trees.npz",),
    "plot_inventory": ("inventory.csv",),
}
# Recipe keywords `run` sets itself, to write into --out.
RUN_OWNED_PARAMS = {"tree_qsm": ("points_path",), "tree_qsms": ("points_dir",)}
PREPARED_NAME = "prepared.npz"

# `--steps` ops: the Cloud method each one calls (`select` is `filter` with a
# check that the column and its values exist). Anything else is refused.
STEP_OPS = {
    "transform": "transform",
    "translate": "translate",
    "crop": "crop",
    "filter": "filter",
    "select": "filter",
    "denoise": "denoise",
    "segment_ground": "segment_ground",
    "segment_wood": "segment_wood",
    "segment_trees": "segment_trees",
    "compute_normals": "compute_normals",
    "dem": "dem",
    "resample": "resample",
    "segment_organs": "segment_organs",
}


class UsageError(Exception):
    pass


class StepError(Exception):
    """A step that was valid but failed while running."""


def requested(argv: List[str]) -> bool:
    return len(argv) > 1 and argv[1] == FLAG


def _epilog() -> str:
    lines = ["recipes, and the files each writes into --out (<id> is a tree id):"]
    lines += [f"  {name:15s} {', '.join(files)}" for name, files in SUPPORTED.items()]
    lines += ["", f"--steps ops: {', '.join(STEP_OPS)}",
              f"--export-prepared writes {PREPARED_NAME}: the cloud the recipe received.",
              "Every .npz holds xyz ((n, 3) float64, world meters) and one array per column."]
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="phytograph_backend --run-recipe",
        description="Run one Phytograph recipe in-process and exit (no server, no network).",
        epilog=_epilog(), formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("recipe", help=f"one of: {', '.join(SUPPORTED)}")
    ap.add_argument("--in", dest="input", required=True, type=Path, help="point cloud file")
    ap.add_argument("--out", required=True, type=Path, help="folder for the outputs")
    ap.add_argument("--work", required=True, type=Path,
                    help="writable folder for everything else the engine writes "
                         "(temp files, logs, caches)")
    ap.add_argument("--steps", type=Path, metavar="FILE.json",
                    help="a JSON list of {\"op\": NAME, ...keywords} applied in order to the "
                         "opened cloud before the recipe")
    ap.add_argument("--export-prepared", action="store_true",
                    help=f"write {PREPARED_NAME}: the cloud after --steps, as the recipe got it")
    ap.add_argument("--record", type=Path,
                    help="where to write the RecipeRecord JSON (default: OUT/record.json)")
    ap.add_argument("--param", action="append", default=[], metavar="K=V",
                    help="a recipe keyword; V is parsed as JSON, else taken as a string")
    ap.add_argument("--import", dest="import_opts", action="append", default=[], metavar="K=V",
                    help="an import option for the cloud file (e.g. source_units=mm)")
    ap.add_argument("--threads", type=int,
                    help="cap on every thread pool (default: PHYTOGRAPH_THREADS, else uncapped)")
    ap.add_argument("--ml-device", default=None, choices=("cpu", "auto"),
                    help="ML segmentation device; default cpu, for reproducible numbers")
    return ap


def _kv(items: List[str], what: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for item in items:
        if "=" not in item:
            raise UsageError(f"{what} {item!r} is not K=V")
        k, v = item.split("=", 1)
        try:
            out[k.strip()] = json.loads(v)
        except ValueError:
            out[k.strip()] = v
    return out


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_steps(path: Path) -> List[Dict[str, Any]]:
    """The steps file's list, every op on the whitelist. Keywords are checked
    later, against the real methods (:func:`_check_steps`)."""
    if not path.is_file():
        raise UsageError(f"--steps: no such file: {path}")
    try:
        steps = json.loads(path.read_text())
    except ValueError as e:
        raise UsageError(f"--steps: {path} is not JSON: {e}") from None
    if not isinstance(steps, list):
        raise UsageError("--steps: the file must hold a JSON list of steps")
    allowed = ", ".join(STEP_OPS)
    for i, step in enumerate(steps):
        if not isinstance(step, dict) or not isinstance(step.get("op"), str):
            raise UsageError(f"--steps: step {i} must be an object with an \"op\" string")
        if step["op"] not in STEP_OPS:
            raise UsageError(f"--steps: step {i}: unknown op {step['op']!r}; allowed: {allowed}")
    return steps


def prepare(argv: List[str]) -> argparse.Namespace:
    """Parse ``argv`` (everything after ``--run-recipe``) and set up the
    environment. Exits with status 2 on bad usage."""
    try:
        opts = _parser().parse_args(argv)
        if opts.recipe not in SUPPORTED:
            raise UsageError(f"recipe {opts.recipe!r} is not supported by run; "
                             f"supported: {', '.join(SUPPORTED)}")
        opts.params = _kv(opts.param, "--param")
        owned = [k for k in RUN_OWNED_PARAMS.get(opts.recipe, ()) if k in opts.params]
        if owned:
            raise UsageError(f"--param {owned[0]} is set by run (it writes into --out)")
        opts.imports = _kv(opts.import_opts, "--import")
        if opts.threads is not None and opts.threads < 1:
            raise UsageError("--threads must be a positive integer")
        if not opts.input.is_file():
            raise UsageError(f"--in: no such file: {opts.input}")
        opts.steps_list = []
        if opts.steps is not None:
            opts.steps = opts.steps.expanduser().resolve()
            opts.steps_list = _load_steps(opts.steps)
    except UsageError as e:
        sys.stderr.write(f"phytograph run: error: {e}\n")
        sys.exit(EXIT_USAGE)

    work = opts.work.expanduser().resolve()
    opts.work = work
    opts.input = opts.input.expanduser().resolve()
    opts.out = opts.out.expanduser().resolve()
    opts.record = (opts.record.expanduser().resolve() if opts.record
                   else opts.out / "record.json")
    for sub in ("tmp", "logs", "octrees", "ml_models", "numba", "cache", "riegl"):
        (work / sub).mkdir(parents=True, exist_ok=True)
    opts.out.mkdir(parents=True, exist_ok=True)

    env = os.environ
    env["TMPDIR"] = env["TEMP"] = env["TMP"] = str(work / "tmp")
    env["PHYTOGRAPH_LOG_DIR"] = str(work / "logs")
    env["PHYTOGRAPH_OCTREE_CACHE_ROOT"] = str(work / "octrees")
    env["PHYTOGRAPH_ML_MODELS_DIR"] = str(work / "ml_models")
    env["NUMBA_CACHE_DIR"] = str(work / "numba")
    env["XDG_CACHE_HOME"] = str(work / "cache")
    env["PHYTOGRAPH_RIEGL_EXTRACT_ROOT"] = str(work / "riegl" / "extracts")
    env["PHYTOGRAPH_RXP_SHIM_CACHE"] = str(work / "riegl" / "shim")
    if opts.threads is not None:
        env["PHYTOGRAPH_THREADS"] = str(opts.threads)
    if opts.ml_device != "auto":
        env["PHYTOGRAPH_ML_DEVICE"] = "cpu"
    env["PHYTOGRAPH_ONESHOT"] = "1"   # children stay in the caller's process group
    # In-process: no token to check, and no parent pipe to watch (the process
    # the caller started IS the engine).
    for k in ("PHYTOGRAPH_BACKEND_TOKEN", "PHYTOGRAPH_EXIT_WITH_PARENT",
              "PHYTOGRAPH_DEV_BACKEND", "PHYTOGRAPH_RENDERER_PORT"):
        env.pop(k, None)
    os.chdir(work)
    return opts


# --------------------------------------------------------------------------
# --steps
# --------------------------------------------------------------------------
def _step_kwargs(step: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in step.items() if k != "op"}


def _check_steps(steps: List[Dict[str, Any]], cloud_cls: Any) -> None:
    """Bind every step's keywords against the ``Cloud`` method it calls, as
    ``--param`` is bound against the recipe: an unknown or missing keyword, or
    one the chosen ``method`` does not use, is a usage error before anything
    is opened."""
    import inspect
    for i, step in enumerate(steps):
        op, kw = step["op"], _step_kwargs(step)
        label = f"--steps: step {i} ({op})"
        if op == "select":
            if set(kw) != {"where"} or not isinstance(kw["where"], dict) or not kw["where"]:
                raise UsageError(f"{label}: takes exactly one keyword, \"where\": "
                                 "{column: [values]}")
            _where(kw["where"], label, ranges=False)
            continue
        fn = getattr(cloud_cls, STEP_OPS[op])
        try:
            inspect.signature(fn).bind(None, **kw)
            check = getattr(fn, "_tool_check", None)
            if check is not None:
                check((None,), kw)
        except (TypeError, ValueError) as e:
            valid = [n for n in inspect.signature(fn).parameters if n != "self"]
            raise UsageError(f"{label}: {e} (its keywords: {', '.join(valid)})") from None
        _call_args(op, kw, label)


def _integer_values(values: Any, label: str) -> List[int]:
    vals = values if isinstance(values, list) else [values]
    out = []
    for v in vals:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or float(v) != int(v):
            raise UsageError(f"{label}: class values must be whole numbers, got {v!r}; "
                             "a range is {\"min\": lo, \"max\": hi} under the filter op")
        out.append(int(v))
    if not out:
        raise UsageError(f"{label}: no values given")
    return out


def _where(raw: Any, label: str, *, ranges: bool) -> Dict[str, Any]:
    """A JSON ``where`` as ``Cloud.filter`` takes it: a list (or one number)
    is a set of class values; ``{"min": lo, "max": hi}`` (either end may be
    left out) is an inclusive range. A JSON list is never read as a range."""
    if not isinstance(raw, dict) or not raw:
        raise UsageError(f"{label}: \"where\" must be an object {{column: condition}}")
    out: Dict[str, Any] = {}
    for col, cond in raw.items():
        if isinstance(cond, dict):
            if not ranges:
                raise UsageError(f"{label}: select keeps class values; use the filter op "
                                 f"for a range on {col!r}")
            extra = set(cond) - {"min", "max"}
            if extra or not cond or any(not isinstance(v, (int, float)) or isinstance(v, bool)
                                        for v in cond.values()):
                raise UsageError(f"{label}: a range on {col!r} is "
                                 "{\"min\": lo, \"max\": hi} (numbers; either may be left out)")
            out[col] = (cond.get("min"), cond.get("max"))
        else:
            out[col] = _integer_values(cond, f"{label}: {col!r}")
    return out


def _box(raw: Any, label: str):
    try:
        lo, hi = raw
        if len(lo) != 3 or len(hi) != 3:
            raise ValueError
        return ([float(v) for v in lo], [float(v) for v in hi])
    except (TypeError, ValueError):
        raise UsageError(f"{label}: \"box\" is [[xmin, ymin, zmin], [xmax, ymax, zmax]]") from None


def _call_args(op: str, kw: Dict[str, Any], label: str) -> Dict[str, Any]:
    """JSON values as the Cloud method takes them."""
    kw = dict(kw)
    if op in ("filter", "select") and kw.get("where") is not None:
        kw["where"] = _where(kw["where"], label, ranges=(op == "filter"))
    if op == "filter" and kw.get("box") is not None:
        kw["box"] = _box(kw["box"], label)
    if op == "segment_trees" and kw.get("seeds") is not None:
        import numpy as np
        try:
            kw["seeds"] = np.asarray(kw["seeds"], dtype=float).reshape(-1, 3)
        except (TypeError, ValueError):
            raise UsageError(f"{label}: \"seeds\" is a list of [x, y, z] points") from None
    return kw


def _check_columns(cloud: Any, where: Dict[str, Any], label: str, *, values: bool) -> None:
    """Every ``where`` column exists on the cloud; with ``values``, at least
    one point carries one of the requested class values."""
    import numpy as np
    columns = cloud.columns
    for col, wanted in where.items():
        if col not in columns:
            raise UsageError(f"{label}: the cloud has no column {col!r}; it has: "
                             f"{', '.join(columns) or '(none)'}")
        if not values or isinstance(wanted, tuple):
            continue
        present = np.unique(np.rint(cloud.column(col)).astype(np.int64))
        if not np.isin(wanted, present).any():
            shown = ", ".join(str(int(v)) for v in present[:30])
            raise UsageError(f"{label}: no point has {col!r} in {wanted}; its values are: "
                             f"{shown}{' ...' if len(present) > 30 else ''}")


def _apply_steps(cloud: Any, steps: List[Dict[str, Any]], rec: Any) -> None:
    """Run the steps on ``cloud`` in order, recording each in ``rec`` as
    ``steps.<op>`` with its keywords and a summary ending in the point count."""
    from phytograph.errors import PhytographError
    for i, step in enumerate(steps):
        op, kw = step["op"], _step_kwargs(step)
        label = f"--steps: step {i} ({op})"
        args = _call_args(op, kw, label)
        if args.get("where"):
            _check_columns(cloud, args["where"], label, values=(op == "select"))
        try:
            res = getattr(cloud, STEP_OPS[op])(**args)
        except PhytographError as e:
            rec._step(f"steps.{op}", kw, {"error": str(e)})
            raise StepError(f"{label} failed: {e}") from None
        except (TypeError, ValueError) as e:
            raise UsageError(f"{label}: {e}") from None
        rec._step(f"steps.{op}", kw, res if isinstance(res, dict) else None)
        rec.steps[-1].summary["points"] = len(cloud)


# --------------------------------------------------------------------------
# outputs
# --------------------------------------------------------------------------
def _recipe_kwargs(recipe: str, params: Dict[str, Any], out: Path) -> Dict[str, Any]:
    kw = dict(params)
    if recipe == "tree_qsm":
        kw["points_path"] = str(out / "fitted.npz")
    elif recipe == "tree_qsms":
        kw["points_dir"] = str(out)
    return kw


def _write_outputs(recipe: str, result: Any, record: Dict[str, Any], cloud: Any,
                   out: Path) -> List[Path]:
    """The files a successful recipe adds to --out (the fitted points are
    written by the recipe itself and found through the record)."""
    if recipe == "tree_qsm":
        q = result
        q.to_treeqsm_csv(out / "qsm_treeqsm.csv")
        (out / "qsm.json").write_text(json.dumps(
            {"cylinders": q.cylinders, "shoots": q.shoots, "metrics": q.metrics},
            indent=1, default=_json_default))
        return [out / "qsm_treeqsm.csv", out / "qsm.json"]
    if recipe == "tree_qsms":
        failed = next((s["summary"].get("failed", {}) for s in reversed(record["steps"])
                       if s["op"] == "tree_qsms"), {})
        index: Dict[str, Any] = {"trees": {}, "failed": failed}
        written = []
        for tid in sorted(result):
            q = result[tid]
            csv_path = out / f"tree_{tid}_treeqsm.csv"
            q.to_treeqsm_csv(csv_path)
            written.append(csv_path)
            index["trees"][str(tid)] = {
                "treeqsm_csv": csv_path.name, "fitted_points": f"tree_{tid}_fitted.npz",
                "cylinders": len(q), "metrics": q.metrics}
        (out / "qsms.json").write_text(json.dumps(index, indent=1, sort_keys=True,
                                                  default=_json_default))
        return [out / "qsms.json", *written]
    if recipe == "plot_trees":
        return [cloud.to_npz(out / "trees.npz")]
    if recipe == "plot_inventory":
        result.to_csv(out / "inventory.csv")
        return [out / "inventory.csv"]
    raise AssertionError(recipe)


def _exported_points(record: Dict[str, Any]) -> List[Path]:
    """Files the recipe's ``export_points`` steps wrote, failed runs included."""
    out = []
    for s in record.get("steps") or []:
        if str(s.get("op", "")).split(".")[-1] == "export_points":
            p = Path(s["params"]["path"])
            if p.is_file():
                out.append(p)
    return out


def _json_default(o: Any) -> Any:
    import numpy as np
    if isinstance(o, np.generic):
        return o.item()
    if isinstance(o, np.ndarray):
        return o.tolist()
    raise TypeError(f"{type(o).__name__} is not JSON serializable")


def _ensure_client_importable() -> None:
    """The client package ships inside the frozen bundle; in a dev checkout
    it is the sibling python/ folder."""
    if getattr(sys, "frozen", False):
        return
    here = Path(__file__).resolve().parent
    client = here.parent / "python"
    if (client / "phytograph" / "__init__.py").is_file() and str(client) not in sys.path:
        sys.path.insert(0, str(client))


def _emit(advisories: List[Dict[str, Any]]) -> None:
    from phytograph.advisories import Advisory
    for a in advisories:
        sys.stderr.write(Advisory(a["code"], a["message"], a.get("step")).line() + "\n")
    sys.stderr.flush()


def run(app: Any, opts: argparse.Namespace) -> int:
    """Apply the steps, run the recipe against ``app`` in-process, and write
    the outputs and the record."""
    _ensure_client_importable()
    import logging
    import warnings
    import thread_cap
    # One line per in-process request is server-log noise on the caller's stderr.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    from starlette.testclient import TestClient

    import phytograph as pg
    from phytograph import recipes
    from phytograph._identity import running_identity

    fn = getattr(recipes, opts.recipe)
    steps: List[Dict[str, Any]] = getattr(opts, "steps_list", [])
    identity = running_identity()
    status, code, record, error = "ok", EXIT_OK, None, None
    pre: Optional[Any] = None          # what the steps did, as a RecipeRecord
    outputs: List[Path] = []
    # raise_server_exceptions=False: an endpoint's 500 must reach the client as
    # an HTTP error (PhytographError), exactly as it does over a socket.
    with TestClient(app, base_url="http://127.0.0.1",
                    raise_server_exceptions=False) as client:
        be = pg.Backend._in_process(client, identity=identity)
        try:
            _check_steps(steps, pg.Cloud)
            try:
                cloud = be.open(opts.input, **opts.imports)
            except TypeError as e:
                raise UsageError(f"--import: {e}") from None
            with cloud:
                pre = recipes._start("steps", cloud, {})
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    try:
                        _apply_steps(cloud, steps, pre)
                    finally:
                        seen = list(caught)
                        for a in recipes._warning_advisories(seen):
                            pre._advise(a["code"], a["message"], "steps")
                recipes._reemit(seen)
                pre.input["prepared_points"] = len(cloud)
                pre.input["prepared_columns"] = cloud.columns
                if opts.export_prepared:
                    outputs.append(cloud.to_npz(opts.out / PREPARED_NAME))
                try:
                    res = fn(cloud, **_recipe_kwargs(opts.recipe, opts.params, opts.out))
                except TypeError as e:
                    if "keyword" in str(e) or "argument" in str(e):
                        raise UsageError(f"--param: {e}") from None
                    raise
                result, rec = res if isinstance(res, tuple) else (None, res)
                record = rec.to_dict()
                outputs += _write_outputs(opts.recipe, result, record, cloud, opts.out)
        except UsageError as e:
            sys.stderr.write(f"phytograph run: error: {e}\n")
            return EXIT_USAGE
        except StepError as e:
            status, code, error = "error", EXIT_ERROR, str(e)
            record = {"recipe": opts.recipe}
        except recipes.RecipeError as e:
            status, code, error = "failed", EXIT_RECIPE, str(e)
            record = e.detail if isinstance(e.detail, dict) else {"recipe": opts.recipe}
        except Exception as e:
            status, code, error = "error", EXIT_ERROR, f"{type(e).__name__}: {e}"
            traceback.print_exc()
            record = record or {"recipe": opts.recipe}
        finally:
            be.close()

    record = dict(record or {})
    if pre is not None:
        # The steps come first: the record shows everything done to the input.
        mine = pre.to_dict()
        record["steps"] = mine["steps"] + list(record.get("steps") or [])
        adv = list(mine["advisories"])
        adv += [a for a in record.get("advisories") or [] if a not in adv]
        record["advisories"] = adv
        record.setdefault("input", {}).update(
            {k: v for k, v in mine["input"].items() if k.startswith("prepared_")})
    record.setdefault("engine", identity)
    record["status"] = status
    if error is not None:
        record["error"] = error
    record["runtime"] = {"threads": thread_cap.report(),
                         "ml_device": os.environ.get("PHYTOGRAPH_ML_DEVICE", "auto")}
    record.setdefault("input", {})["path"] = str(opts.input)
    record["input"]["import_options"] = opts.imports
    record["input_sha256"] = _sha256(opts.input)
    if opts.steps is not None:
        record["steps_file"] = {"path": str(opts.steps), "sha256": _sha256(opts.steps)}
    outputs += [p for p in _exported_points(record) if p not in outputs]
    record["outputs"] = {p.name: _sha256(p) for p in outputs}
    opts.record.parent.mkdir(parents=True, exist_ok=True)
    opts.record.write_text(json.dumps(record, indent=2, sort_keys=True, default=_json_default))
    _emit(record.get("advisories") or [])
    if error is not None:
        sys.stderr.write(f"phytograph run: {status}: {error}\n")
    return code
