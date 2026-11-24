# Running inside a confined harness: `python -m phytograph run`

Part of the `phytograph` skill. Use this path, not `pg.Backend()`, when the process has no
network (not even loopback), cannot write outside one or two folders, or must leave nothing
running. `pg.Backend()` starts an engine and talks to it over a loopback socket; `run` starts no
server, opens no socket, never downloads, and writes only under `--work` and `--out`. If a
`pg.Backend()` call fails in a sandbox with a connection or permission error, switch to this.

```bash
python -m phytograph run tree_qsm --in tree.laz --out OUT --work WORK \
    --threads 2 --steps steps.json --export-prepared --param fork_symmetry=0.85
```

The engine must already be installed: `python -m phytograph download --dest DIR` outside the
sandbox, then set the environment variable `PHYTOGRAPH_BACKEND_CACHE` to DIR inside it.
`run --help` lists the recipes, the files each writes and the step ops.

## Recipes and outputs

| Recipe | Writes into `--out` (plus `record.json`) |
|---|---|
| `tree_qsm` | `qsm_treeqsm.csv`, `qsm.json`, `fitted.npz` |
| `tree_qsms` | `tree_<id>_treeqsm.csv` and `tree_<id>_fitted.npz` per tree, `qsms.json` (index, failures) |
| `plot_trees` | `trees.npz`: the cloud with `tree_instance`, `ground_class`, `height_above_ground` |
| `plot_inventory` | `inventory.csv` |

`--param K=V` passes a recipe keyword (V is JSON, else a string: `--param wood_method=null`).
`--import K=V` passes an import option (`--import source_units=mm`: get the units right, nothing
later warns). `run` sets the recipe's point-file keyword itself, so passing it is refused.

## `--steps FILE.json`: prepare the cloud before the recipe

A JSON list of `{"op": NAME, ...keywords}` applied in order. The keywords are those of the
`Cloud` method of the same name; read its `help()` rather than guessing.

```json
[
  {"op": "translate", "dx": -612000.0, "dy": -4270000.0, "dz": 0.0},
  {"op": "crop", "min": [-15, -15, -2], "max": [15, 15, 40]},
  {"op": "filter", "where": {"intensity": {"min": 0.1}}},
  {"op": "select", "where": {"Scalar_field_3": [1]}}
]
```

- Ops: `transform` (`matrix`), `translate` (`dx`, `dy`, `dz`), `crop` (`min`, `max`, `invert`),
  `filter` (`box`, `where`, `invert`), `select` (`where` only), `denoise`, `segment_ground`,
  `segment_wood`, `segment_trees` (`seeds` as `[[x, y, z], ...]`), `compute_normals`, `dem`
  (`add_height_column: true` writes `height_above_ground`; run `segment_ground` first),
  `resample` (`mode` `"random"` with `fraction`, or `"voxel"` with `voxel_size`; committed),
  `segment_organs`.
- In `where`, a list is a set of whole-number class values (matched after rounding, so a float
  label column works); `{"min": lo, "max": hi}` is an inclusive range, `filter` only. A list is
  never a range. `intensity` is 0-1 and takes only a range.
- `select` keeps the points whose column has one of the values: a tree
  (`{"tree_instance": [3]}` after `segment_trees`) or a label the file already carries.
- Column names: an ASCII header name is cleaned to letters, digits and underscores
  (`Scalar field #3` is `Scalar_field_3`); a column with no header name is `col_<N>`, counted
  from 1. A header with spaces inside names must be comma-separated. When unsure, run once with
  `--export-prepared` and read the names from `prepared.npz`.
- `denoise` only flags `noise_class`; add `{"op": "select", "where": {"noise_class": [1]}}`.
- A file that already separates wood: `select` the wood label and pass `--param wood_method=null`.
- A plot: prefer `tree_qsms` or `plot_trees`, which run ground, heights, stems and trees in order.

## Points out: `.npz`

`prepared.npz` (`--export-prepared`: the cloud the recipe received), `fitted.npz` /
`tree_<id>_fitted.npz` (the exact points given to the QSM, after ground removal, wood
extraction and thinning) and `trees.npz` all hold `xyz` ((n, 3) float64, world meters) and one
(n,) array per column (`colors` and `intensity` 0-1 when present; `colors` may be a uniform
default for a file with none). An ASCII file's extra columns, labels included, come back as
float32: round before comparing labels. Read them with `numpy.load`.
A fitted file's row count is the `points_used` in the record's `qsm` step. Its file is written
before the fit, so it survives a failed QSM check. In a script: `cloud.to_npz(path)`, and the
`points_path` / `points_dir` keywords of `recipes.tree_qsm` / `recipes.tree_qsms`.

## Exit status, record and advisories

| Status | Meaning |
|---|---|
| 0 | Success. |
| 1 | Anything else, including a step that failed while running (record `status: "error"`). |
| 2 | Bad usage: unknown recipe, op, keyword or column, or a missing file. No record written. |
| 3 | The recipe's check failed (record `status: "failed"`, outputs so far listed). |
| 4 | No engine installed. |

`record.json` holds the parameters, every step (yours first, as `steps.<op>`, each with its
summary and point count), the engine identity (`engine.key` changes with the build), and
`outputs`: every file written, with its sha256. Same input, steps, parameters, seed, engine key
and `--threads` give the same bytes. Each advisory is also one stderr line,
`PHYTOGRAPH ADVISORY [code] (step): message`; match on `code`.
