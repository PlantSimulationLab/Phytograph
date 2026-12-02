# Leaf area density (`be.lad`)

Part of the `phytograph` skill. `help(pg.Backend.lad)` gives every parameter.

- It needs the misses (beams that hit nothing). Formats that keep them: E57, structured PLY,
  ASCII with an `is_miss` column, `from_numpy(columns={"is_miss": ...})`. A scan that dropped
  them but kept timestamps or row/column indices: `cloud.backfill_misses(scan)` first, on the
  uncropped scan.
- First-echo-only data biases LAD high.
- GPS time must be float64.
- Scan geometry (`pg.Scan` origin, sample counts, sweep) must be the scanner's own:
  `pg.Scan.from_cloud(cloud)` reads it from an E57/PTX and follows registration. For an
  `open_riegl()` cloud it returns no raster and `return_type="single"`: LAD tolerates that
  when misses are present (it detects multi-return from the columns), but don't rely on
  those fields elsewhere.
- A moving platform (drone, vehicle): `pg.Scan(..., trajectory=be.read_trajectory(path))`, an
  SBET or a text trajectory (Euler angles over 2*pi are read as degrees).
  The trajectory is world coordinates; move it with `traj.transformed(m)` when you move its
  cloud.
- Georeferenced input is shifted automatically on import (the default `world_shift="auto"`);
  keep it. The inversion runs in float32, which resolves only ~0.5 m at a UTM northing, and
  an unshifted UTM leaf cube fails outright.
- Crop only outside the grid.
- `lmax="auto"` is what the app does: triangulate (`be.leaf_triangulate`), take the backend's
  estimate, invert on that mesh. READ `res.warnings`: when the estimate is many times the
  point spacing it bridges leaves and biases LAD (an auto run on the test leaf cube reads 4.5
  against a true 2.0, and says so). Then pass a number nearer the spacing
  (`be.check_spacing(scans, grid, lmax=...)`). The API's own default is a fixed 0.1 m.
- To reuse one triangulation: `mesh = be.leaf_triangulate(scans, grid)`, then
  `be.lad(scans, grid, lmax=..., mesh=mesh)`; `mesh.leaf_angles()` gives its leaf angle
  distribution and G(theta).
- Outputs: `res.profile()` (per-height LAD and the LAI the app shows; occluded voxels are
  excluded, not zero), `res.export(folder, format="csv"|"tif"|"vox"|"txt")`.
- `pg.Grid.fit(clouds, n=...)` sizes a grid to the real returns; `be.snap_grid(grid, dtm)`
  makes its columns follow the ground.
- The leaf/wood split uses `wood_class` by default when the cloud has it. Pass
  `wood_split={"slug": None}` to turn it off, or name another column with `wood_values` and
  `leaf_values`.
- Multi-return equal weighting reads LAD high where sky lies behind the canopy (upper crown).
  `be.lad(scans, grid, dem=cloud.dem(surface="dtm"), multireturn_correction=True)` adds
  `res.lad_corrected` (first-return LAD / kappa, kappa measured on pulses whose ray meets the
  ground past the grid) and `res.correction`. `res.lad` and `res.total_leaf_area` stay
  uncorrected; compare `correction["total_leaf_area_corrected"]` with
  `correction["total_leaf_area_uncorrected_same_voxels"]`, not with `total_leaf_area`. READ
  `correction["applied"]`: with no ground behind any of the crown (all of it above the
  scanner), or under a leaf/wood split (`wood_split={"slug": None}`), it refuses with a
  `reason` rather than guess. Its error bars are wider in the upper
  crown (about +-15% per height layer, simulated).
- `NaN` in the result is unsolved, not zero. Voxels flagged `under_sampled` are biased high.
- Never invert on a leaf-only cloud: beams stopped by wood would read as transmitted.
