# Running in a sandbox (one-shot mode)

`python -m phytograph run` runs **one recipe and exits**. It starts no server and
opens no socket of any kind, not even on loopback. It never downloads anything,
and it writes only to folders you name. It is built for harnesses that run each
evaluation in a confined process: no network, a read-only engine, one writable
work directory, a thread budget, and nothing left running afterwards.

```bash
python -m phytograph run tree_qsm \
    --in tree.txt --out results/ --work /tmp/eval-17 \
    --threads 2 --param fork_symmetry=0.85
```

It writes `results/qsm_treeqsm.csv`, `results/qsm.json`, `results/fitted.npz`
(the exact points the QSM was fitted to) and `results/record.json`.
The exit status says how it went:

| Status | Meaning |
|---|---|
| 0 | Success. |
| 1 | Anything else, including a step of `--steps` that failed while running; the record has `status: "error"` and the message. |
| 2 | Bad usage: an unknown recipe, a misspelled `--param`, a missing input file, or a bad step (an unknown op or keyword, a column the cloud does not have). No record is written. |
| 3 | The recipe's check failed (`RecipeError`). The record is still written, with `status: "failed"`. |
| 4 | No engine is installed (see [Install it first](#install-it-first)). |

The recipes `run` supports, and what each writes into `--out` besides the record:

| Recipe | Writes |
|---|---|
| `tree_qsm` | `qsm_treeqsm.csv` (see [The QSM file](#the-qsm-file)), `qsm.json` (cylinders, shoots, metrics), `fitted.npz` |
| `tree_qsms` | One `tree_<id>_treeqsm.csv` and one `tree_<id>_fitted.npz` per tree, and `qsms.json`, an index of both with each tree's metrics and the trees that failed |
| `plot_trees` | `trees.npz`: the whole cloud with `tree_instance`, `ground_class` and `height_above_ground` |
| `plot_inventory` | `inventory.csv` |

`run --help` prints the same table; it comes from `SUPPORTED` in
`backend-api/oneshot.py`, the one place that says what `run` can do.

## How it works

`python -m phytograph run` finds the installed engine and **execs** it, so the
process you started *is* the engine. The engine imports its web app and runs
the recipe against it in the same process, through starlette's `TestClient`.
The recipe code is the same code a script runs against a server.

That has three consequences:

- **No socket.** The seatbelt rule `(deny network*)` and an unshared network
  namespace both work.
- **Process lifetime.** Its only children are the point-cloud converter during
  import and the segmentation workers. All of them stay in **your** process
  group, so killing the group you started kills everything. A worker also polls
  its parent, so it exits within a few seconds even if only the engine's pid is
  killed. Spawn-pool children of a worker exit with it. Nothing daemonizes.
- **Exit status and stderr are the interface.** Nothing needs importing to read
  them.

## Options

| Option | Meaning |
|---|---|
| `RECIPE` | `tree_qsm`, `tree_qsms`, `plot_trees` or `plot_inventory`. |
| `--in FILE` | The point cloud. Any format the app imports. |
| `--out DIR` | Where the outputs go. |
| `--steps FILE.json` | Edits applied to the opened cloud before the recipe (see [Preparing the cloud](#preparing-the-cloud-steps)). |
| `--export-prepared` | Also write `prepared.npz`, the cloud after the steps, as the recipe received it. |
| `--work DIR` | Writable folder for everything else the engine writes (see [Paths](#paths)). |
| `--record PATH` | Where the record goes (default `OUT/record.json`). |
| `--param K=V` | A recipe keyword. `V` is parsed as JSON, else taken as a string (`--param wood_method=null`). An unknown keyword exits 2, and so does one `run` sets itself (`points_path`, `points_dir`). |
| `--import K=V` | An import option for the file, as `pg.Backend.open` takes it (`--import source_units=mm`). |
| `--threads N` | Cap on every thread pool (see [Threads](#threads)). |
| `--ml-device cpu\|auto` | ML segmentation device. The default is `cpu`, because GPU kernels can change the last digits. |
| `--engine PATH`, `--source` | Which engine, as for `pg.Backend(executable=..., source=...)`. |

## Preparing the cloud (`--steps`)

`--steps FILE.json` is a JSON list of edits applied, in order, to the cloud
after it is opened and before the recipe runs. Each step is an object with an
`op` and that op's keywords, which are the keywords of the `Cloud` method of the
same name (`help(pg.Cloud.segment_wood)` lists them):

```json
[
  {"op": "translate", "dx": -500000.0, "dy": -4200000.0, "dz": 0.0},
  {"op": "crop", "min": [-15, -15, -2], "max": [15, 15, 40]},
  {"op": "select", "where": {"Scalar_field_3": [1]}}
]
```

| Op | Does | Keywords |
|---|---|---|
| `transform` | Applies a 4x4 affine, world coordinates. | `matrix` (4x4, or 16 row-major numbers) |
| `translate` | Moves the cloud. | `dx`, `dy`, `dz` (meters) |
| `crop` | Keeps the points inside a box. | `min`, `max` (`[x, y, z]`), `invert` |
| `filter` | Keeps the points passing a box AND every `where` condition. | `box`, `where`, `invert` |
| `select` | Keeps the points whose column takes one of the given values. | `where` only |
| `denoise` | Flags outliers in `noise_class`; it deletes nothing. | as `Cloud.denoise` |
| `segment_ground` | Adds `ground_class`. | as `Cloud.segment_ground` |
| `segment_wood` | Adds `wood_class`. | as `Cloud.segment_wood` |
| `segment_trees` | Adds `tree_instance`. | as `Cloud.segment_trees` (`seeds` as a list of `[x, y, z]`) |
| `compute_normals` | Adds `nx`, `ny`, `nz`, `curvature`, `verticality`. | as `Cloud.compute_normals` |
| `dem` | Builds a terrain model; with `add_height_column` it adds `height_above_ground`. Run `segment_ground` first. | as `Cloud.dem` |
| `resample` | Thins the cloud: a random share, or one point per voxel. | as `Cloud.resample` (`mode` is required) |
| `segment_organs` | Adds `plant_organ` and `leaflet_id` (one herbaceous plant). | as `Cloud.segment_organs` |

Any other op is refused with exit 2 before the engine loads. Every step's
keywords are bound against the real method before the cloud is opened, so an
unknown keyword, a missing one, or one the chosen `method` does not use also
exits 2, as `--param` does.

**`where`.** A list (or a single number) is a set of class values, matched
after rounding, so it works on a label column stored as floats. An object
`{"min": lo, "max": hi}` is an inclusive range, and either end may be left
out; only `filter` takes ranges. A list is never read as a range. `intensity`
is 0-1 and takes only a range. A `where` naming a column the cloud does not
have exits 2 and lists the columns it does have, and a `select` whose values no
point carries exits 2 and lists the values present.

**Column names.** A column keeps the name the importer gives it, which is the
name `prepared.npz` and `Cloud.columns` show. An ASCII file's header name is
cleaned to letters, digits and underscores: `Scalar field #3` becomes
`Scalar_field_3`, `Reflectance[dB]` becomes `Reflectance_dB`. A column with no
header name is `col_<N>`, N counted from 1 (the fourth column is `col_4`). A
header whose names contain spaces must be comma-separated, or the names are
split at the spaces and the file is refused. When unsure, run once with
`--export-prepared` and read the names from `prepared.npz`.

**Order.** `denoise` only flags; follow it with
`{"op": "select", "where": {"noise_class": [1]}}` to delete the noise.
`segment_trees` expects `ground_class` (run `segment_ground` first) and, for
stem seeds, `height_above_ground`, which only the recipes add; a plot is
usually better left to `plot_trees` or `tree_qsms`, which do the whole order.
A cloud that already carries a wood label can be reduced to wood with
`select` and run with `--param wood_method=null`.

**In the record.** Each step is in the record's `steps` as `steps.<op>`, with
the keywords it was given and a summary ending in `points` (the count after
it), before the recipe's own steps. `input.prepared_points` and
`input.prepared_columns` describe the cloud the recipe received, and
`steps_file` holds the file's path and sha256. A step that fails while running
is recorded with its error, and `run` exits 1.

## The points a result was built from

Every point file `run` writes is an uncompressed `.npz` that `numpy.load`
reads, so a harness never parses a point-cloud format:

| Array | Meaning |
|---|---|
| `xyz` | (n, 3) float64, world coordinates in meters (the import's shift is added back). |
| `colors` | (n, 3) 0-1, when the session carries colors. An import with no color columns may still carry a uniform default, so do not read its presence as "the file had colors". |
| `intensity` | (n,) 0-1, when present. |
| one per column | (n,) under the column's name, in the type `Cloud.to_numpy` gives: the declared type for a LAS or PLY column, but **float32** for an ASCII file's extra columns, labels included. Compare class labels after rounding (`np.rint(a).astype(int)`), never by dtype. |

Row i of every array is the same point. Sky/miss points are left out, as they
are from every tool. The same points always give the same bytes.

- `prepared.npz` (`--export-prepared`): the cloud after the steps, exactly as
  the recipe received it.
- `fitted.npz` (`tree_qsm`) and `tree_<id>_fitted.npz` (`tree_qsms`): the exact
  points passed to the QSM, after ground removal, wood extraction and thinning.
  Its row count is the `points_used` the QSM reports (in the record's `qsm`
  step), which is `max_points` whenever the tree was thinned. It is written
  just before the fit, so a run whose QSM check fails still has it.
- `trees.npz` (`plot_trees`): the whole cloud with the columns the recipe added.

In a script the same files come from `cloud.to_npz(path)`, and from
`recipes.tree_qsm(cloud, points_path=...)` and
`recipes.tree_qsms(cloud, points_dir=...)`. Every file `run` wrote is listed in
the record's `outputs` with its sha256, a failed run's included.

## Install it first

The engine is about 400 MB and is installed once, outside the sandbox:

```bash
python -m phytograph download --dest /opt/phytograph-engine
```

Inside the sandbox, set `PHYTOGRAPH_BACKEND_CACHE=/opt/phytograph-engine`. The
same variable controls both where `download` installs and where every later
lookup looks. That location can be read-only, because the engine is a
PyInstaller *onedir* bundle that never unpacks itself.

`run` never tries the network. For scripts that use `pg.Backend()`, set
`PHYTOGRAPH_OFFLINE=1` (or pass `pg.Backend(offline=True)`). A missing engine
then raises `BackendNotFound` at once instead of starting a download.

## Paths

Every location the engine writes is set under `--work` before anything loads:

| What | Where | Variable |
|---|---|---|
| Temporary files, matplotlib config | `WORK/tmp` | `TMPDIR` |
| Logs | `WORK/logs` | `PHYTOGRAPH_LOG_DIR` |
| Octree cache and the session spill | `WORK/octrees` | `PHYTOGRAPH_OCTREE_CACHE_ROOT` |
| User-imported ML models | `WORK/ml_models` | `PHYTOGRAPH_ML_MODELS_DIR` |
| numba's compile cache | `WORK/numba` | `NUMBA_CACHE_DIR` |
| RIEGL extracts and shim | `WORK/riegl` | `PHYTOGRAPH_RIEGL_EXTRACT_ROOT`, `PHYTOGRAPH_RXP_SHIM_CACHE` |
| Anything using the XDG cache | `WORK/cache` | `XDG_CACHE_HOME` |

The current directory is `WORK`. The bundled ML weights are read from the
engine's own `resources/ml_models`, and nothing is downloaded. `$HOME` is never
read or written. `python/tests/test_sandbox.py` runs `run tree_qsm` under a
seatbelt profile that refuses the network, every write outside the work and
output folders, and every read under the home folder except the engine itself.

## Engine identity

```bash
python -m phytograph identity --json
```

This prints the exact build of the engine `run` (or `pg.Backend()`) would use,
without starting it or using the network. The same document is in every
record as `engine`, and `pg.engine_identity()` and `Backend.identity` return it.

| Field | Meaning |
|---|---|
| `key` | sha256 over the fields that define the build. Changes whenever the native code does. **Use it as the cache key.** |
| `engine_version`, `phytograph_version` | Engine and package versions. |
| `libhelios_sha256` | The compiled Helios library inside the engine. |
| `sources_sha256` | Every Python source compiled into the bundle, plus the PyHelios pins. |
| `pyhelios`, `helios_core` | `git describe` and commit of each. |
| `python`, `packages` | Interpreter version, and numpy, scipy, open3d, scikit-learn, torch, numba … versions. |
| `archive_sha256` | The verified digest of the downloaded archive (null for the app or a dev checkout). |
| `source`, `location` | `bundle` or `dev`, and where it is. |
| `dev_tree`, `dirty` | Dev checkouts only: HEAD plus the uncommitted diff, hashed. |

Rebuilding libhelios, or changing a dependency, changes `key` even when no
version number moves. `key` leaves out the install location and
`archive_sha256`, so the same bundle has the same key whether it came from the
app or from a download.

## Advisories

An advisory is a result that passed the recipe's checks but deserves a look.
The record lists each one as `{"code", "message", "step"}`. `run` also prints
each one to stderr as one line:

```
PHYTOGRAPH ADVISORY [qsm.inferred_radius] (qsm): 72% of the wood's volume (80% of cylinders) has radii from the taper model …
```

Match on `code`, which never changes for a condition. The message may be
reworded. In `tree_qsms` each tree's advisories name the tree in `step`
(`tree_3.qsm`), so the same advisory from two trees is two entries. Newlines in a message are escaped as `\n`. The full list is
`phytograph.advisories.ADVISORIES`:

| Code | Meaning |
|---|---|
| `clean.noise_fraction_high` | More than 3% of points flagged as noise. |
| `ground.dem_sparse` | Fewer than half of the DEM cells have ground. |
| `inventory.tool_warning` | `tree_inventory` reported a warning. |
| `inventory.no_stem` | Trees with no stem fitted (merged or occluded). |
| `qsm.inferred_radius` | Most of the wood's volume has radii from the taper model, not from the points; the message gives the share by volume, by cylinder and per rank (see [The QSM file](#the-qsm-file)). |
| `qsm.twig_radius` | Halving the twig radius would change the total woody volume by more than 10%: the volume rests on that per-species setting, which the scan cannot measure; the message gives the change at half and at double it (see [The QSM file](#the-qsm-file)). |
| `qsm.basal_stems_joined` | The tree divides at its base; the extra stems are order-1 shoots off a short trunk (see [The QSM file](#the-qsm-file)). |
| `qsm.codominant_fork` | The trunk meets near-equal stems: it ends there, or continues along the one carrying its axis farthest (where, in the message; see [The QSM file](#the-qsm-file)). |
| `qsm.fragments_dropped` | Pieces at least 0.10 m across could not be connected to the base and are not in the QSM. |
| `qsm.tree_failed` | A tree's QSM failed and is missing (`tree_qsms`). |
| `registration.zero_rmse` | ICP reported zero RMSE (possibly no overlap). |
| `registration.scene` | The registration's scene-type advisory. |
| `backend.warning` | A backend tool's non-fatal warning. |
| `backend.quality_warning` | A backend tool's result-quality warning. |
| `backend.fusion_warning` | Tree segmentation merged trunks; the count is a minimum. |
| `backend.ground_warning` | Tree segmentation ran without usable ground labels. |
| `backend.cost_acknowledged` | A cost gate was confirmed automatically (`confirm_costly=True`). |
| `python.warning` | Any other Python warning raised while the recipe ran (the category is in the message). |

Deprecation warnings are not recorded, because they describe code, not results.
That includes a library's own deprecation class that does not derive from
`DeprecationWarning` (any class whose name ends in `DeprecationWarning`).
Scripts see all of these as Python warnings as well: the recipes re-raise
what they record, and `PhytographWarning` subclasses carry `.code`.

## Threads

`--threads N`, `PHYTOGRAPH_THREADS=N` or `pg.Backend(threads=N)` caps every
thread pool the engine uses:

- OpenMP (open3d, scikit-learn), BLAS (OpenBLAS, MKL, Accelerate), numexpr and
  numba, pinned before they load;
- torch's intra- and inter-op threads;
- `cKDTree` queries and every Python executor;
- the tile process pools.

Segmentation workers inherit the cap. The record's `runtime.threads` shows
what each native pool actually runs with. A value that is not a positive
integer is an error, not "use every core".

## Reproducibility

The same input, parameters and seed on the same engine build (`key`) and the
same `--threads` (and the same steps file) give byte-identical outputs,
`.npz` files included. The record's `outputs` holds
their sha256, so a harness can compare runs without opening the files. The
`tree_qsm` path has no unseeded randomness:

- the thinning to `max_points` is seeded by `seed`;
- ML wood segmentation's crop order, the geometric wood split and TreeIso's
  sampling use fixed seeds;
- the QSM solver has no random step at all.

The device is fixed to CPU by default.

**Measured.** The leaf-off eastern redbud scan (1.2 M points) ran with
`tree_qsm` defaults (ground removal, ML wood separation, thinning to 60 000
points, QSM) inside the sandbox. Both output files had the same sha256 in every
run: twice at 4 threads, and once each at 1 and 8 threads. All runs produced
3198 cylinders. The tolerance is therefore **zero**: any difference in the
output bytes means something changed. `python/tests/test_determinism.py` checks
the same property on a small tree, at 1, 2 and 4 threads.

Two things are outside this guarantee. A different engine build (a new `key`)
may change the numbers, which is the reason `key` exists. `--ml-device auto`
on a GPU may change the last digits of ML results.

## The QSM file

`qsm_treeqsm.csv` (and `QSM.to_treeqsm_csv(path)` in a script) is byte for byte
what the app's File → Export QSM writes. It has one row per cylinder, base to
tip within each branch, in metres:

| Column | Meaning |
|---|---|
| `ID`, `parentID` | Cylinder id, and its parent cylinder (-1 for the base). |
| `branchID` | The cylinder's shoot (Phytograph's branch). |
| `branchOrder` | The shoot's rank: trunk 0, +1 per branching. |
| `segmentID` | Equal to `branchID`. Phytograph's only branch notion is the continuous shoot. |
| `parentSegmentID` | The parent shoot (-1 for the trunk). |
| `startX..Z`, `endX..Z` | Axis end points, world coordinates. |
| `axisX..Z` | Unit axis direction (0, 0, 0 for a zero-length cylinder). |
| `radius`, `length` | Metres. |
| `surfaceCoverage` | Fraction of the cylinder surface the points cover. Empty when the radius was not fitted from points. |
| `meanAbsDeviation` | Mean absolute distance of the points from the surface (m). Empty as above. |

`growthLength` and `reverseBranchOrder` are not written; rTwig derives them.
`QSM.to_csv` is a different file: a flat dump of every cylinder field.

A QSM is one tree with **exactly one root**: one row with `parentID` -1 (the
trunk's base cylinder) and one shoot with `parentSegmentID` -1 (the trunk).
Every other cylinder descends from that one. When the stems divide at the
base, within the first level set above the lowest points (the root-set height,
0.05 m, plus one bin of geodesic distance, 6x the point spacing), the stem
carrying the most branch length (GrowthLength) is the trunk and each other stem is an order-1 shoot
attached to the trunk's base cylinder. That is how a fork higher up is
written too, so with axis termination on a codominant base becomes a
one-cylinder trunk with every stem at rank 1. The record's `qsm` step counts
them as `basal_stems_joined`, with a `qsm.basal_stems_joined` advisory. A
patch of ground left under a multi-stemmed shrub produces the same picture,
so look at the base when it fires. A thick trunk whose bark ring has gaps
(occlusion, thinning) is not a divided base: arcs of a level set that lie on
one ring, by the standard the cylinder fit uses to trust a circle (most of
each arc within 0.8-1.2 r, the arcs covering at least half the circle, and
the ring continuing from the level below), are joined into one node at the
ring's center, so only stems with a ring of their own count.

Which child continues an axis at a fork is decided from what the points
carry: a child measured clearly thinner than a measured sibling (radius ratio
under `fork_symmetry`) never continues, then a child with under half the
largest subtree never continues, and of near-equal stems the one whose leader
reaches farthest along the axis does. A fork on the trunk where no stem is
clearly larger is listed in the response's `codominant_forks` (`x`, `y`, `z`,
`height_m` above the lowest cylinder, `arms`, and `trunk`: `ends` where axis
termination stops it, `continues` otherwise), and the recipe gives a
`qsm.codominant_fork` advisory naming each one. Which stem is "the trunk"
there is a convention, not a measurement, so look at the picture when it
matters; `fork_symmetry` moves where the trunk ends.

Every cylinder says whether its radius was measured (`radius_measured`: its
own fit stood on at least 8 points in the radial band, the points wrap the axis
with no empty arc over 120°, and the radius is at least 6x the fit residual) or
comes from the taper model, and the response sums that up as `radius_inferred_fraction` (share of
cylinders), `radius_inferred_volume_fraction` (share of the volume) and
`radius_inferred_by_rank`. The `qsm` step records them as
`inferred_radius_fraction`, `inferred_radius_volume_fraction` and
`inferred_radius_volume_fraction_trunk` / `_rank1` / `_rank2plus`, and
`qsm.inferred_radius` fires when more than half of the VOLUME is inferred. At
60 000 points most cylinders of a large tree are crown twigs no fit can
measure, so the count alone reads as a guess even where the trunk, which holds
most of the wood, was measured all the way up; a backend that does not send
these fields falls back to the old test (surface coverage under 0.7, by count).

The twig radius (`twig_radius_mm`) is the radius the taper ends at in the
finest twigs. The scan cannot measure it, and every twig the skeleton resolves
gets at least that radius, so on a fine-branched tree or a dense cloud it sets
much of the volume. Each build therefore reports `twig_volume_change_half` and
`twig_volume_change_double`: the change in total woody volume had it used half
or double its twig radius, all else equal (`-0.16` = 16% less). The `qsm` step
records both, and `qsm.twig_radius` fires when halving would move the total by
more than 10%. On a well-scanned tree whose measured radii hold the taper both
stay within a few percent, and either sign is possible: a smaller twig radius
thins the twigs but steepens the taper between measured radii.

Pieces of the cloud that the skeleton cannot connect to the base (separated
by more than the bridge distance, 15x the point spacing) are never a second
root. They are left out. The `qsm` step counts the ones at least 0.10 m across
as `fragments_dropped`, and a `qsm.fragments_dropped` advisory gives their
points and the largest's size. The engine's QSM response carries the same
counts (`basal_stems_joined`, `fragments_dropped`, `fragment_points_dropped`,
`largest_fragment_m`).
