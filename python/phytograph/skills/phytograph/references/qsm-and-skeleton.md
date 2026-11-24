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

## Skeleton (`skeleton`)

- Spurs: raise `threshold_filter`, or separate wood first.
- Missing branches: raise `search_radius` (or `search_radius=0` for automatic), merge scans, or
  lower `threshold_filter`.
- `branch_orders` are Strahler orders counted from the tips, not QSM ranks.
