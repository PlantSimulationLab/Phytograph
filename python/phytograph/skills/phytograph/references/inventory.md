# Reading a tree inventory

Part of the `phytograph` skill. `Cloud.tree_inventory` and `recipes.plot_inventory` return an
`Inventory`: `.trees` (one dict per tree: `dbh_m`, `height_m`, `stem_base`, lean, crown,
`flags`), `.stem_curve`, `.stand`, `.warnings`.

## Before running it

- It needs `tree_instance` (`segment_trees`) and `height_above_ground` (`dem(add_height_column=True)`).
- US breast height is `breast_height_m=1.37`; the default is 1.3.

## Per-tree flags

- `partial_arc` is normal for one scan.
- `few_points` and `high_residual` mean a doubtful DBH.
- `no_stem` means merged or occluded.
- `ground_from_tree_min` means no ground was found under the tree, which biases height on
  slopes.

`recipes.plot_inventory` counts each flag into its record and turns `no_stem` into an advisory.

## Stand figures and the app's files

- `inv.stand_summary(...)` gives what the app's Stand tab shows: stems/ha, basal area, QMD,
  Lorey's height, cover and class tables. `inv.stand` is geometry only (plot area, crown
  union); the per-hectare figures need the summary.
- Trees below `min_dbh_cm=5` are left out by default, and dead ones when `edits` marks them
  (`{tree_id: {"status": "dead"}}`). The area is the measured plot boundary unless you pass
  `plot_area_m2`; a boundary fitted around few trees overstates density.
- Biomass is opt-in: `biomass="chave2014"` (needs height and `wood_density`, g/cm3),
  `"jenkins2003"` with a `jenkins_group` (trees past the group's data are counted in
  `biomass_trees_beyond_equation_range`), or `"qsm"` with `qsms=cloud.tree_qsms()`.
  `biomass_trees_missing` counts trees the method could not estimate; do not report a total
  without it.
- `inv.to_tree_list_csv`, `to_stem_curve_csv`, `to_stand_csv` and
  `Inventory.to_tree_qsm_csv(path, qsms)` write the app's exports byte for byte. `inv.to_csv`
  is a generic dump with other columns.
