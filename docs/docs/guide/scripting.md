# Scripting with Python

The `phytograph` Python package runs Phytograph's point-cloud processing from a
script, with no window. Use it for batch jobs over many files and for
reproducible pipelines.

!!! note "Early version"
    Scripts can import, edit and export clouds and run the main analysis tools:
    normals, ground, DEM, denoise, tree, wood and organ segmentation,
    inventory, QSM, skeleton, triangulation, crown fitting, registration and
    LAD. Opening and saving `.phyto` projects, and the in-app scripting window,
    are planned for later.

## Install

```bash
pip install phytograph
```

That's all you need; the desktop app doesn't have to be installed. The package
itself is small (it depends only on `httpx` and `numpy`). The first time a
script starts, it downloads Phytograph's processing engine for your computer,
about 400 MB. It checks the download against a fingerprint built into the
package, stores it in your user cache, and reuses it from then on:

| System | Engine cache |
|---|---|
| macOS (Apple Silicon or Intel) | `~/Library/Caches/Phytograph/backend` |
| Windows 10/11 (x64) | `%LOCALAPPDATA%\Phytograph\cache\backend` |
| Linux (x64, glibc 2.38 or newer: Ubuntu 23.10+/24.04, Debian 13, Fedora 39+) | `~/.cache/Phytograph/backend` |

To download it ahead of time, for example before working offline, run:

```bash
python -m phytograph download
```

`python -m phytograph where` shows which engine your scripts will use.

When scripts run from a Phytograph source checkout, the engine recompiles its
native library the first time it starts after the C++ sources change. That can
take a few minutes. The script prints `Phytograph engine: [pyhelios] …` lines
while it does, rather than waiting silently.

**If you already have the app,** and its version matches the package, scripts
use the app's engine and nothing is downloaded. The app also includes the
matching package. You can install it from there instead of PyPI, for example
`pip install /Applications/Phytograph.app/Contents/Resources/resources/python/phytograph-*.whl`
on macOS.

**Driving the app that is open.** `pg.Backend.attach_app()` connects to the
engine of the Phytograph app running on your screen instead of starting one.
It reads the address and access token the app writes to
`backend-connection.json` in its settings folder while it is open (readable by
your account only, removed when the app quits). Use it when a script or agent
runs somewhere a separate engine cannot reach everything the app can, such as
a sandbox that blocks Docker (so no RIEGL import) or online-only cloud-drive
files. Clouds a script opens this way live in the app's engine but do not
appear in its viewer, and closing the script disconnects without stopping the
app.

**On a machine with no internet** (an HPC compute node, for example), copy two
files from the [release page](https://github.com/PlantSimulationLab/Phytograph/releases):
`phytograph-backend-<version>-<system>.tar.gz` (`.zip` on Windows) and the
`.sha256` file next to it. Then install the archive from where you copied it:

```bash
python -m phytograph download --archive phytograph-backend-0.98.0-linux-x64.tar.gz
```

**Versions.** The package and the engine version always match. Engines are
kept for download for the two newest releases. To run an older pinned version
(`pip install phytograph==X`), you need either a Phytograph app of that version
or that engine already downloaded. Otherwise the script stops and tells you how
to upgrade.

## A first script

```python
import phytograph as pg

with pg.Backend(progress=True) as be:
    cloud = be.open("plot.laz")
    print(len(cloud), "points; columns:", cloud.columns)

    # Keep a 20 m x 20 m square, from the ground up to 40 m (world coordinates).
    cloud.crop([0, 0, -5], [20, 20, 40])

    # Keep the bright returns only.
    cloud.filter(where={"intensity": (0.2, None)})

    cloud.export("plot-clean.laz")
```

`pg.Backend()` starts a private processing engine in the background. The engine
shuts down when the `with` block ends, and also if the script crashes or you
press Ctrl-C.

## Working with clouds

| Call | What it does |
|---|---|
| `be.open(path)` | Import LAS/LAZ/E57/PLY/PCD/PTX/XYZ with the same importer the app uses. Accepts `world_shift=[x, y, z]` and `source_units="ft"`, like the import wizard; by default the unit a file declares is converted, as in the app. A file holding several scan positions (multi-scan E57, multi-block PTX) is not merged into one cloud: pass `scan_index=i` to get one scan. |
| `be.from_numpy(xyz, colors=..., intensity=..., timestamp=..., columns={...})` | A cloud made from arrays you already have, such as simulation output or points edited with NumPy. `xyz` is `(N, 3)` in world coordinates; colors and intensity are 0–1 (uint8/uint16 colors are rescaled). Each entry in `columns` becomes a per-point column, and `{"is_miss": ...}` marks sky/miss points as on an imported scan. Rows keep their order, so a tool's result column lines up with your input arrays. |
| `be.open_scans(path)` | One cloud per scan position, each with its own scanner pose, as the app does. Any other file gives a list of one. |
| `be.open_riegl(project, scans=[...], frame=...)` | A raw RIEGL project (`.riproject` folder or `.PROJ`), one cloud per scan position, with every RIEGL attribute (GPS time, return numbers, reflectance, amplitude, deviation), as the app's [RIEGL import](../workflows/import-riegl-project.md) does. `frame` is `"local"` (default: each scanner at its own origin), `"sensor"` (leveled by the inclinometer) or `"registered"` (a `.PROJ`'s registration applied). `be.inspect_riegl(project)` lists the positions without reading points. |
| `be.riegl_status()`, `be.build_riegl_reader()` | Whether RIEGL import works here, and (macOS) building the Docker reader image from your RiVLib download, as in Settings. Both take `rivlib_path=`. |
| `be.preview(path)` | What the import options panel shows before importing: the detected columns and roles, the first rows, the declared unit and a suggested shift. `open()` takes the panel's options by name (`ascii_format`, `column_plan`, `drop_slugs`, `role_overrides`, `scalar_labels`, `miss_distance_threshold`); a misspelled one raises. |
| `len(cloud)`, `cloud.columns`, `cloud.info()` | Point count (sky/miss points not counted), scalar column names, and details, including `source_units` (the unit you imported with) and each column's source type. |
| `cloud.positions` | An `(N, 3)` NumPy array of world coordinates, as float64. |
| `cloud.to_numpy()` | Positions, colors, intensity, and every scalar column, all in the same row order. A column comes back in the type its source file declared (a PLY `int` is `int32`), else `int32` for whole numbers, so the same column has the same dtype from every file. |
| `cloud.column("ground_class")` | One scalar column, in the same row order as `positions`. |
| `cloud.set_column("my_class", values)` | Write an array you computed (one value per point, in `to_numpy` order) back onto the cloud as a column, usable by `filter`/`extract`/`split` and exported with the rest. Integers and float64 keep their type. |
| `cloud.crop(min, max, invert=False)` | Keep the points inside a box, or outside it with `invert=True`. |
| `cloud.filter(box=..., where={...})` | Keep only the points that pass. In `where`, a tuple `(lo, hi)` is an inclusive range (use `None` for an open end), and a list such as `[1, 2]` matches those class numbers. Intensity is 0–1 here, the same as when you read it. |
| `cloud.extract(...)` | Same arguments as `filter`, but returns the selected points as a **new** cloud and leaves this one unchanged. |
| `cloud.split("tree_instance")` | One new cloud per class value, as `{value: Cloud}`. Value 0 is skipped by default. |
| `cloud.split_off(box=..., where={...})` | **Segment** mode: keep the points that pass on this cloud and move the rest into a new cloud, which is returned. |
| `cloud.delete(box=... / spheres=[(center, r)] / slab={...})` | Delete the points inside a world-coordinate region. `cloud.undo_deletes()` restores them; `filter`, `crop`, `split_off` and `resample` are committed and cannot be undone. |
| `cloud.resample(mode="random", fraction=0.25)`, `cloud.resample(mode="voxel", voxel_size=0.02)` | **Resample** in place: a seeded random share, or one real point per voxel (which also evens out density). |
| `cloud.copy()` | An independent copy of the cloud with every column. |
| `be.merge([a, b, ...])` | **Stitch**: one new cloud of all the points, columns unioned. Register the clouds first. |
| `cloud.fields()`, `cloud.stats("z")`, `be.stats([a, b], "intensity")` | The **Scalar Fields** panel: the fields, and count, mean, percentiles and a histogram of one field over a cloud or pooled over several (sky/miss points excluded). |
| `cloud.compute_field("h2", "z * 2")`, `rename_field`, `copy_field`, `delete_field` | A new field from an expression, and managing fields. In expressions `x`, `y`, `z` are world coordinates minus the cloud's `world_shift`, and intensity is on its stored 0–65535 scale. |
| `cloud.merge_trees([a, b])`, `cloud.split_tree(id, max_gap=0.65)` | The **Segment Trees** panel's **Refine**: join trees, or split one at gaps wider than `max_gap`. The trees are renumbered 1..K afterwards. |
| `cloud.label(2, box=..., from_classes=[1])`, `cloud.pick_segment(xyz)`, `cloud.undo_labels()` | **Label Points** with world-coordinate regions (a box, spheres or a slab, or the piece `pick_segment` finds under a point): paints a class into `manual_class` (or any `column=`), only over the `from_classes` given. `label_counts`, `label_extent` and `unlabeled_clusters` report on it. |
| `cloud.transform(m)`, `cloud.translate(dx, dy, dz)` | Move the cloud with a 4×4 matrix in world coordinates. Rotation, translation and positive scaling are allowed; mirroring is not. |
| `cloud.export(path, columns=[...], las_scale=None)` | Write LAS/LAZ/XYZ/TXT/CSV/PLY. The format comes from the file extension. LAS/LAZ keep the grid the points are already on, else 10 µm; pass `las_scale=0.001` (meters) for a smaller file on a 1 mm grid. Integer columns are written as integers. |
| `be.export_scans(scans, folder, format="e57")` | The scan export: one file per scan (LAS, LAZ, PLY, XYZ, PCD, **E57** or **PTX**, which keep the scanner position), or with `write_xml=True` a Helios scan XML bundle that records each scanner's geometry. `cloud.export(..., class_palettes={...})` names a label column's classes in a LAS file. |
| `be.ml_models()`, `be.import_ml_model(path)` | The installed ML models, with the `id` that `segment_wood(method="ml", model_id=...)` takes; install your own model package. |
| `cloud.close()` | Free the cloud's memory. A `with` block does this for you. |

**Units.** Clouds are in meters once imported. As in the app, `be.open()`
converts the unit a file declares: a LAS/LAZ whose coordinate system is in feet
comes in as meters. PLY, PCD, PTX and ASCII files declare no unit and are read
as meters, so pass `source_units` (`"mm"`, `"cm"`, `"ft"`, …) for anything else;
`source_units="m"` turns the conversion off. `cloud.info()["source_units"]`
records the unit used.

**Coordinates are always world coordinates.** If you import with a large
`world_shift` (UTM coordinates, for example), you still crop with, read and
export real-world values. The script never sees the shift.

**Sky/miss points** (beams that hit nothing) are left out of `positions`,
`to_numpy()` and every tool except `be.lad()` by default, just as in the app.
To get them, pass `to_numpy(include_misses=True)`. `export` writes them, so a round trip keeps
everything you imported.

## Analysis tools

A forest plot, from file to tree list:

```python
import warnings
import phytograph as pg

with pg.Backend(progress=True) as be:
    plot = be.open("plot.laz")
    plot.segment_ground(auto_class_threshold=True)  # adds ground_class; tolerance measured
    plot.dem(add_height_column=True).to_raster("dtm.tif")
    plot.segment_trees(seeds=plot.detect_stems())   # adds tree_instance
    plot.tree_inventory().to_csv("trees.csv")       # DBH, height, crown, ...
    plot.segment_wood(method="ml")                  # QSMs want wood only
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        qsms = plot.tree_qsms()                     # a failed tree is a warning
    for tree_id, qsm in qsms.items():
        qsm.to_csv(f"qsm-{tree_id}.csv")
    failed = [w for w in caught if issubclass(w.category, pg.advisories.QSMFailedWarning)]
    print(len(failed), "tree(s) without a QSM")
```

Each segmentation tool writes its result as a **column** on the cloud, just as
the app does. Read the column with `cloud.column(...)`, filter on it, or split by
it.

### Warnings

When a tool's result deserves a second look, the app shows a yellow warning
toast. A script gets the same message as a Python warning, printed once to
stderr and pointing at the line of your script that called the tool. For
example, segmenting trees with no ground labels prints:

```text
plot.py:12: GroundLabelsWarning: segment_trees: This cloud hasn't been through segment_ground(). If it still contains ground, run that first; otherwise ground under each crown is counted as part of that tree.
```

Each kind has its own class in `phytograph.advisories`, all under
`BackendWarning`: `TreeFusionWarning` (trees merged, so the count is a
minimum), `GroundLabelsWarning`, `QualityWarning`, `SceneAdvisoryWarning`
(registration) and `GridWarning` (no grid box given). To turn them into
errors, or to silence one kind, use Python's own filters:

```python
import warnings
from phytograph.advisories import BackendWarning, TreeFusionWarning

warnings.filterwarnings("error", category=BackendWarning)          # stop on any
warnings.filterwarnings("ignore", category=TreeFusionWarning)      # or hide one kind
```

An error raised this way comes after the tool has run: the cloud already holds
its result, such as the new column.

Warnings the app works out in the viewer itself, such as a tiled tree
segmentation that may have cut trees at a tile edge, or a triangulation that
was downsampled, are not raised. Their numbers are in the tool's return value.
Recipes (below) collect every warning into their record.

Every tool lists its parameters, with units, defaults and which way to move
them, in its signature: `help(pg.Cloud.segment_trees)`. A misspelled keyword, or
one the chosen `method` does not use, raises an error that names the valid
ones.

**Parameters you leave out.** For ground, DEM and tree segmentation, the values
are based on the size of this cloud, as the app fills them in;
`cloud.defaults()` shows them. A few defaults differ from the app's:

| Tool | Script default | The app's choice |
|---|---|---|
| `segment_ground` | `auto_class_threshold=False` | `auto_class_threshold=True` (tolerance measured from the scan) |
| `segment_wood` | `method="sota"` | `method="ml"` (more accurate) |
| `skeleton` | `search_radius=0.05`, `threshold_filter=30` | `search_radius=0` (automatic), `threshold_filter=5` |
| `be.lad` | `lmax=0.1` | estimated from the scan |

The [recipes](#recipes) use the app's choices.

| Call | Result |
|---|---|
| `cloud.compute_normals()` | Columns `nx`, `ny`, `nz`, `curvature`, `verticality`. |
| `cloud.segment_ground()` | Column `ground_class`: `pg.GROUND` (1) or `pg.NON_GROUND` (2). |
| `cloud.dem(cell_size=..., surface="dtm"/"dsm", add_height_column=False)` | A `DEM`: `.z` grid (NaN in empty cells), `.origin`, `.cell_size`, `.mesh`, `.layers` (slope, aspect, …). Write it with `.to_raster("dem.tif")` or `.asc`. `add_height_column=True` also adds a `height_above_ground` column. |
| `cloud.denoise(method="ror"/"sor"/"voxel_count")` | Column `noise_class` (`pg.NOISE` = 2). No points are deleted; use `filter(where={"noise_class": [pg.NOISE_CLEAN]})` to remove the flagged points. |
| `cloud.detect_stems()` | An `(N, 3)` array of trunk positions at breast height. Needs `height_above_ground`, so run `dem(add_height_column=True)` first. |
| `cloud.segment_trees(seeds=None, method="treeiso"/"chm")` | Column `tree_instance` (0 = ground or unassigned). Run `segment_ground()` first. |
| `cloud.segment_wood()` | Column `wood_class`: `pg.WOOD` (1) or `pg.LEAF` (2). |
| `cloud.segment_organs()` | Columns `plant_organ` and `leaflet_id` (uses an ML model). |
| `cloud.tree_inventory()` | An `Inventory`: `.trees` (one dict per tree: `dbh_m`, `height_m`, `stem_base`, lean, crown, …), `.stem_curve`, `.stand`. Write it with `.to_csv()`. |
| `inv.stand_summary(biomass="chave2014", ...)` | The **Stand** tab: stems/ha, basal area, QMD, Lorey's height, cover, class tables and above-ground biomass (Chave 2014, Jenkins 2003 by species group, or each tree's QSM volume). |
| `inv.to_tree_list_csv(path)`, `to_stem_curve_csv`, `to_stand_csv`, `pg.Inventory.to_tree_qsm_csv(path, qsms)` | The Tree Inventory window's CSV exports, byte for byte. `cloud.tree_qsms()` keeps every tree's record, failed ones included (`qsms.failed`). |
| `cloud.tree_qsms()` | `{tree_id: QSM}`, one QSM per segmented tree. |
| `cloud.qsm()` | A `QSM` of the whole cloud as one tree: `.cylinders`, `.metrics` (height, trunk diameter, woody volume, …), `.to_csv()`. Thins the input to 60 000 points by a seeded uniform subsample, exactly as the app does (`max_points=None` for every point). |
| `cloud.qsm(also=[other, ...])` | One QSM from several registered scans of the same tree, as **One QSM from all scans** does in the app. The scans are fused in world coordinates and thinned once. Raises if one scan is not connected to the others (separate trees, or not registered). |
| `be.open_qsm(path)` | Read a QSM CSV back (one exported by the app or by `QSM.to_treeqsm_csv`, or a SimpleForest/TreeQSM-family file from another tool). The metrics are recomputed. |
| `qsm.add_leaves(...)` | Leaves on the terminal shoots, as **Add Leaves** places them: a textured `Mesh` (UVs, materials and the leaf image). The phyllotaxis is read from the branching unless you pass `phyllotaxis_deg` (`qsm.phyllotaxis()` shows what was read). `mesh.to_obj(path)` writes the `.obj`, its `.mtl` and the image together; `be.leaf_textures()` lists the built-in leaves. |
| `qsm.to_obj(path, color_mode=, leaves=)`, `qsm.to_ply(path)` | The tube mesh the viewer draws, written as **File → Export QSM** writes OBJ and PLY: one seamless tube per shoot, the `.mtl` for the chosen **Color by** (`rank`, `shoot`, `color` or `texture` with a bark image), and the leaves when given. Use `to_treeqsm_csv` to keep the fitted cylinders themselves. |
| `qsm.summary()` | What the QSM results window shows: the volume-weighted scan-coverage grade, a DBH interpolated from the trunk taper at 1.3 m (`None` on a shorter trunk), the taper, fork angles and their histogram, the vertical profile, and the per-shoot table. The whole-tree figures and fractal dimension are in `qsm.metrics`. |
| `cloud.skeleton()` | A `Skeleton`: `.points` `(N, 3)`, `.edges` `(M, 2)`. The app thins to `max_points=20000`. |
| `sk.to_json(path)`, `sk.to_obj(path, tubes=True)`, `sk.to_ply(path)` | The skeleton exports: JSON nodes and edges, OBJ lines or a cylinder per edge, PLY with branch orders. |
| `cloud.triangulate(method="ball_pivoting"/"poisson"/"alpha_shape"/"delaunay")` | A `Mesh`: `.vertices`, `.faces`, `.area`, `.to_ply()`, `.to_obj()`. |
| `cloud.fit_crown("ellipsoid"/"prism"/"cone"/"alpha")` | Crown envelopes with their volume and area. |
| `crowns.meshes`, `crowns.to_csv(path)` | The fitted crown envelopes as meshes, and the app's crown table; an alpha crown's mesh is written beside the CSV and named in it. |
| `dem.to_raster(path, layer="hillshade")` | One raster per DEM layer, as the app exports them. `cloud.detect_stems(details=True)` gives each stem's fitted radius and arc coverage. |
| `cloud.register_to(target, method="icp"/"global")` | Moves this cloud onto `target` and returns a `Registration` holding the 4×4 `.matrix`, `.fitness` and `.rmse`. Pass `apply=False` to compute the alignment without moving the cloud. |
| `be.register_scans([a, b, c, ...], reference=0)` | **Auto-Register** a set of scans together, validated by loop closure: a wrong but well-fitting pose (a row-shifted orchard) does not close around a loop of three or more scans. Moves every placed scan onto the reference; returns the matrices, `unresolved` scans, `validated` and the loop errors. Prefer it to chained `register_to` calls whenever three or more scans overlap. |
| `be.open_mesh(path, up="Y", forward="-Z")` | Import a mesh (OBJ with its materials, PLY, STL); `up`/`forward` name the file's axes, as the import window's choice does. |
| `cloud.distance_to(mesh)` | **Cloud-to-Mesh Distance**: mean, RMSE, percentiles and coverage bands of the points' distances to the surface. |
| `be.register_mesh(mesh, cloud_or_mesh)` | **Align Mesh to Cloud / to Mesh** by ICP; `mesh.transformed(reg.matrix)` is the aligned mesh. |

### Leaf area density

LAD needs the sky/miss points, because they are the beams that passed through
the canopy. It also needs the geometry of each scan. You can find this in the
scanner's metadata or in a Helios scan XML file.

```python
cloud = be.open("leafcube.xyz", ascii_format="x y z is_miss", origin=[-5, 0, 0.5])
scan = pg.Scan(cloud, origin=[-5, 0, 0.5], n_theta=2600, n_phi=5200,
               theta=(0, 180), phi=(0, 360))
grid = pg.Grid(center=[0, 0, 0.5], size=[1, 1, 1], n=[2, 2, 2])
res = be.lad([scan], grid)
res.lad              # (nx, ny, nz) array in m²/m³
res.total_leaf_area
res.to_csv("lad.csv")   # one row per voxel
```

Scan origins, the grid and the cell centers in the result are world coordinates.
Scans inverted together must share one `world_shift` (or none).

When the file records the scan geometry (an E57 pose and grid, a PTX block),
`pg.Scan.from_cloud(cloud)` builds the `Scan` from it, the way the app fills
**Scan Parameters** at import. `cloud.scanner_origin` is where the scanner stands
now: a registration or `transform` moves it with the cloud.

The rest of the app's LAD workflow:

| Call | What it does |
|---|---|
| `be.lad(scans, grid, dem=dtm, multireturn_correction=True)` | The LAD dialog's **Correct multi-return bias**. `res.lad_corrected` is first-return LAD divided by κ, measured on pulses whose ray meets the ground in `dem`. `res.correction` holds κ, the corrected and uncorrected leaf area over the same voxels, and `reason` when it refuses. `res.lad` stays uncorrected. |
| `be.lad(scans, grid, lmax="auto")` | Triangulates first and inverts on that mesh at the backend's Lmax estimate, as the app does. `res.warnings` says when that Lmax is so long it bridges separate leaves; `res.raw["lmax_used"]` says what was used. |
| `be.leaf_triangulate(scans, grid)` | The Helios leaf triangulation (**Triangulate → Helios**): every candidate triangle, its cell and scan, and the Lmax `estimate`. `tri.filtered(lmax, max_aspect_ratio)` applies a filter; `be.lad(..., mesh=tri)` inverts on it. |
| `be.check_spacing(scans, grid, lmax=...)` | Compares an Lmax with the point spacing inside the grid and says whether it is likely to bridge leaves. |
| `cloud.backfill_misses(scan)` | **Backfill Misses**: rebuilds the sky/miss points of a scan that dropped them, from its timestamps or row/column indices. For a moving platform it follows the scanner's rotation (experimental; one rotating beam, 64-bit pulse times). |
| `be.read_trajectory("flight.sbet")` | A moving platform's trajectory, for `pg.Scan(..., trajectory=...)`: an SBET file, or a text trajectory (`.csv`, `.txt`, `.tsv`, `.traj`; `t x y z qx qy qz qw` or `t x y z roll pitch yaw`, a header naming the columns in any order). |
| `pg.Grid.fit(clouds, n=(nx, ny, nz))`, `be.snap_grid(grid, dtm)` | A grid around the clouds, and the same grid with each column following the ground of a `dem()` result. |
| `res.profile()`, `res.export(folder, format=...)` | The **LAD Profile** window (per-height LAD and the LAI), and the LAD export: `csv`, `tif`, `vox` or the `txt` summary. |
| `qsm.adjust_leaf_angles(leaves, mesh)` | **Adjust Leaf Angles**: turns leaves from `qsm.add_leaves()` to the leaf angles a leaf triangulation measured in each voxel. |

Georeferenced coordinates are shifted automatically on import (the default
`world_shift="auto"`, chosen as the app chooses it), and clouds of one site share
the shift. Keep it: the Helios tools compute in float32, which resolves only about
half a meter at a UTM northing.

## Recipes

The tools above each do one thing. `phytograph.recipes` runs the usual sequences
in the right order, with the settings the app uses where the bare tool's default
differs (ground tolerance measured from the scan, wood separated by the ML
model), and checks the result the way the app's warnings would:

```python
import json
from phytograph import recipes

with pg.Backend() as be, be.open("plot.laz") as plot:
    inv, record = recipes.plot_inventory(plot)   # ground → DEM → stems → trees → inventory
    print(record.advisories)                     # what the app would show as warnings
    json.dump(record.to_dict(), open("inventory-record.json", "w"))
```

| Recipe | Does |
|---|---|
| `clean(cloud)` | Flags outliers and removes them from the cloud. Refuses if more than 20% would go. |
| `ground_and_heights(cloud)` | Adds `ground_class` and `height_above_ground`, and returns the DTM. |
| `plot_trees(cloud)` | Adds `tree_instance`, seeded from the stems at breast height. |
| `plot_inventory(cloud)` | Measures DBH, height and crown for every tree. |
| `tree_qsm(tree)` | Builds a QSM of one tree: ground off, wood kept, thinned to 60 000 points. `points_path=` also writes the points it was fitted to. |
| `tree_qsms(plot)` | Builds a QSM of every tree in a plot, one tree at a time, the same way. A tree that fails is left out and named in an advisory. |
| `register_pair(moving, target)` | Global search, then ICP. Refuses a poor fit and puts `moving` back. |
| `herbaceous_organs(plant)` | Adds organ and leaflet labels on one herbaceous plant. |

Each returns a record of what it ran, its parameters and the package and engine
versions. Keep it with your results. A result that fails a check raises
`recipes.RecipeError`, and the message says what to change.

## Using it with an AI coding agent

The package ships guidance for AI coding agents (Claude Code, Codex, Cursor,
Gemini CLI, …): an agent skill describing the recipes, the order of
operations, where the defaults differ from the app's, and what a failed result
looks like. It always matches the installed version. Pip cannot put anything in
your project when it installs a package, so an agent finds this guidance only
if it is pointed at it. There are four ways, and the first is the most reliable:

- **Write it into your project (recommended).** From your project folder, run
  `python -m phytograph agent-files`. This writes `AGENTS.md`, which Codex,
  Cursor and Claude Code read, and a one-line `CLAUDE.md` that points Claude
  Code at it. Run it again after upgrading the package. A file is updated only
  while its first line is the `phytograph-managed-file` marker. Delete that
  line to keep your own edits, and the command never touches the file again.
  Set `PHYTOGRAPH_AGENT_FILES=0` to turn the command off. If you already have
  a `CLAUDE.md`, add the line `@AGENTS.md` to it. Gemini CLI reads `AGENTS.md`
  once you add it to its `context.fileName` setting. An agent reads these
  files at the start of every session, so it never has to decide to look the
  guidance up. A skill, by contrast, is loaded only when the agent chooses to,
  and agents sometimes don't.
- **Install the skill** into an agent's skills folder:
  `python -m phytograph skills install` copies it into `.claude/skills/`;
  pass `--to` for another folder. `python -m phytograph skills path` (or
  `pg.skills_dir()`) shows where the installed package keeps it.
- **[Library Skills](https://library-skills.io/).** The skill sits at
  `phytograph/.agents/skills/phytograph/` inside the installed package, where
  `uvx library-skills` looks for the skills of a project's dependencies. It
  links them into `.agents/skills/` (add `--claude` for `.claude/skills/`), so
  an upgrade updates the skill too.
- **Claude Code plugin.** In Claude Code, run
  `/plugin install phytograph --marketplace PlantSimulationLab/Phytograph`
  (or, from a shell,
  `claude plugin marketplace add PlantSimulationLab/Phytograph`, then
  `claude plugin install phytograph@plantsimulationlab-phytograph`). The plugin finds the
  installed package's skill and reads that, so it always matches your
  version.

Until one of these is in place, the package points agents at the guidance
itself: `help(phytograph)` names it, and `pg.Backend()` prints a one-line note
with its path the first time it starts in a project that has none of the above
(a parent folder counts). A project is the nearest folder holding `.git` or
`pyproject.toml`; the note is shown once per project. Set
`PHYTOGRAPH_AGENT_FILES=0` to turn it off everywhere. A request the engine refuses as malformed (HTTP 400 or 422)
ends with the same path.

When something in that guidance is wrong, an agent is told to end its reply
with a one-line suggested correction. Please send it to us as an issue.

## Long runs, cancel and cost warnings

- `pg.Backend(progress=True)` shows a progress bar if `tqdm` is installed, and
  prints one line per step otherwise. You can also pass your own
  `callback(fraction, message)`.
- **Ctrl-C** always stops your script, and it also cancels the work in the
  engine for import, filter, split, export and the analysis tools. Two quick
  edits, `extract` and `transform`, still finish in the engine even if you
  interrupt them.
- Some heavy tools first estimate how long they will take, and the app asks you
  before running a long job. A script goes ahead by default. To get an error
  instead, use `pg.Backend(confirm_costly=False)`; the error is
  `pg.CostWarning`, and it includes the estimate.

## Where the engine comes from

`pg.Backend()` looks for an engine in this order:

1. `pg.Backend(executable=...)` or the `PHYTOGRAPH_BACKEND_EXE` environment variable.
2. A Phytograph source checkout that contains the package, using its `backend-api/venv`.
3. An installed Phytograph app **of the same version**:
    - macOS: `/Applications/Phytograph.app`
    - Windows: `%LOCALAPPDATA%\Programs\Phytograph`
    - Linux: an extracted AppImage (`squashfs-root/`) in your home folder
4. An engine downloaded earlier.
5. Otherwise, it downloads one (see [Install](#install)).

Pass `pg.Backend(source="download")` to always use the downloaded engine, or
`source="app"` to require the installed app. `pg.Backend(offline=True)` (or
`PHYTOGRAPH_OFFLINE=1`) never downloads: a missing engine is an error.

To run a recipe with no server and no network, for example inside a sandbox,
use `python -m phytograph run`. See [Running in a sandbox](headless.md).
