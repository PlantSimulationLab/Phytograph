# Reading QSM and skeleton results

Part of the `phytograph` skill. Parameters named here are keywords of `Cloud.qsm`,
`Cloud.tree_qsms` and `Cloud.skeleton`; `help()` gives their units and defaults.

## QSM (`qsm`, `tree_qsms`, `recipes.tree_qsm`, `recipes.tree_qsms`)

- Run it on ONE tree, wood only, thinned to ~60 000 points. `recipes.tree_qsm` does all three.
- Leaf-on trees: leaves are fitted as spurious branches. Separate wood first.
- `metrics["trunk_diameter_mm"]` is in **mm**; cylinder `radius` is in **m**.
  `metrics["tree_height_m"]` is in m.
- `fork_symmetry` 0.6-0.7 for open-center trees, 0.85-0.95 for a central leader. A trunk running
  up a scaffold means lower it; a leader cut short means raise it.
- `qsm.codominant_fork`: the trunk meets near-equal stems (no stem clearly thicker or longer) and
  either ends there or continues along the one carrying its axis farthest; the message and
  `qsm.raw["codominant_forks"]` say where (`height_m`, `x`, `y`, `z`, `trunk`). Which stem is the
  trunk there is a convention: look before relying on rank 0 above that height.
- `twig_radius_mm` anchors the radius taper at the tips; 4.23 is rTwig's published example, not
  your species.
- Each cylinder's `radius_measured` says whether its radius was measured (its own fit stood on
  at least 8 points in the radial band, its points wrap the axis with no empty arc over 120°,
  and the radius is at least 6x the fit residual) or comes from the taper model; `qsm.raw` sums it up as
  `radius_inferred_fraction` (cylinders), `radius_inferred_volume_fraction` (volume) and
  `radius_inferred_by_rank`. Read the volume share: most crown twigs are inferred on any large
  tree. `qsm.inferred_radius` fires when more than half the volume is inferred.
- "No cylinders could be fitted: the skeleton reached only N of M points" means the crown is
  disconnected from the base (over-cropped trunk, over-thinned, or a single view).
- Below 50 points, nothing is fitted.
- A QSM has exactly one root: one cylinder with `parent_id` -1 and one shoot with
  `parent_shoot_id` -1 (the trunk). Stems that divide at the base become order-1 shoots off the
  trunk's base cylinder, reported as `qsm.basal_stems_joined` (count in `qsm.raw`). With axis
  termination on, a codominant base gives a one-cylinder trunk and every stem at rank 1. Ground
  left under a shrub looks the same, so check the base when it fires. A thick trunk seen through
  gaps in its bark ring is one stem (arcs on one ring are joined), not a divided base.
- Pieces the skeleton cannot connect to the base are left out, never a second root:
  `qsm.fragments_dropped` (pieces >= 0.10 m across; `qsm.raw["fragments_dropped"]`,
  `["fragment_points_dropped"]`, `["largest_fragment_m"]`). Many dropped points means a gap
  (occlusion, over-thinning) or a second plant in the cloud.
- `tree_qsms` leaves a failed tree out and reports it as a Python *warning*; catch warnings
  before counting trees.
- To save a QSM for TreeQSM, SimpleForest or rTwig, call `qsm.to_treeqsm_csv(path)`: the app's
  File -> Export QSM layout, byte for byte (meters, one row per cylinder, base to tip).
  `QSM.to_csv` is a different file, a flat dump of every cylinder field.
- `recipes.tree_qsm(cloud, points_path=...)` also writes the exact points the QSM was fitted to
  (`.npz`, see [headless-run.md](headless-run.md)); `recipes.tree_qsms` does the same per tree
  with `points_dir`. `Cloud.tree_qsms` thins inside the engine and cannot.
- Several registered scans of ONE tree: `cloud.qsm(also=[other, ...])` fuses them into one QSM
  (the app's "One QSM from all scans"); they are thinned once, after merging. Register first:
  the points are concatenated as they stand. Different trees get one QSM each.
- `cloud.qsm(also=[...])` raises when a scan is not connected to the others (separate trees,
  or views never registered), naming it: `Tree_1 (0% reached) is not connected to the rest`.
  For separate trees call `qsm()` on each cloud; for views of one tree, register them first.
- `be.open_qsm(path)` reads a QSM CSV back (the app's, `to_treeqsm_csv`'s, or another
  SimpleForest/TreeQSM-family tool's); the metrics are recomputed.
- `qsm.to_obj(path, color_mode=..., leaves=...)` and `qsm.to_ply(path)` write the tube mesh the
  app draws, for viewing. A mesh cannot be read back as a QSM; keep the CSV for that.
- `qsm.summary()` gives the app's results window: `dbh_mm` is interpolated from the trunk taper
  at 1.3 m and is `None` on a shorter trunk (never extrapolated). `coverage["grade"] == "low"`
  means the model infers more wood than the scan saw (add scan positions), not a failed fit.
- Leaves: `qsm.add_leaves()` returns a textured `Mesh`, its phyllotaxis read from the branching
  unless `phyllotaxis_deg` is given; write it with the tree as `qsm.to_obj(path, leaves=leaves)`.

## Skeleton (`skeleton`)

- Spurs: raise `threshold_filter`, or separate wood first.
- Missing branches: raise `search_radius` (or `search_radius=0` for automatic), merge scans, or
  lower `threshold_filter`.
- `branch_orders` are Strahler orders counted from the tips, not QSM ranks.
