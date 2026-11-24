# LAD benchmark protocol (frozen before the test split was generated)

This file fixes every choice that could move a reported number. It was committed before
`make_scenes.py --split test` was first run; the commit that adds it is cited in
`README.md`. Everything here was decided on the development split (seed 1) or taken from
each tool's defaults and documentation. The test split (seed 2) is generated, run and
scored once.

## Tools and versions

| Tool | Version | How it is run |
|---|---|---|
| Phytograph | this repository at the protocol commit | `main._do_lad_computation` (the function behind Compute LAD and `pg.Backend.lad`), request defaults |
| AMAPVox | 2.4.2, git 95b7d2e (tag v2.4.2), built from source on macOS arm64 with Liberica JDK 21.0.13.1 full and Maven 3.9.16, tests skipped; R package AMAPVox 2.4.2 (CRAN) | Java voxelisation headless (`org.amapvox.Main cfg.xml --T=1 --TT=1`), then `plantAreaDensity()` in R |
| VoxLAD_RT | V1, git f505e66 (Zenodo 10.5281/zenodo.21537175); MATLAB R2023a (Intel, Rosetta); `wooRaytrace.cpp` compiled with `mex -R2017b` and the classic linker | user-guide File 11 (ray tracing) and File 12 (LAD statistics), parameters substituted at run time |

## Data

* Splits: `dev` (seed 1) and `test` (seed 2). Same scene types and scan configurations;
  the seed changes the leaf positions and orientations of the boxes and the plants grown.
* Leaf-only scenes (head-to-head): `box_sph`, `box_plano`, `asym`, `almond`, `olive`,
  `walnut`, `row` (definitions in `common.py`).
* Second tier: `almond_wood` (wood kept, base scan only).
* Diagnostics (base scan only): `almond_shuf`, `olive_shuf`, and the Phytograph-only
  `fine` scan (0.05°) of every leaf-only scene, run with the `tri` configuration.
* Scan configurations: `base` and the one-factor departures `onepos`, `coarse`, `noise`,
  `multi`, `multiwide` (`common.py`). Voxel sizes 0.25, 0.5 and 1 m on `base`; 0.5 m
  elsewhere.
* Truth: one-sided leaf area of the scanned triangles clipped to each voxel; total wood
  surface the same way; true G per voxel from the leaf normals and scanner directions.
  A leaf built from two coincident patches of opposite winding (front and back face, as
  every Helios olive leaf is) counts once: within a leaf object, a primitive whose centroid
  lies within 0.5 mm of one already kept and whose normal is parallel or antiparallel is
  dropped, from the scan and from the truth.

## Identical inputs

Every tool's input is derived from one canonical beam table per scan (`beams.npz`): each
pulse of each scan grid, its origin, and its returns or its absence of return. What a
tool cannot use is recorded, not hidden:

* VoxLAD_RT keeps the first return of each pulse only (its RXP reader does so).
* AMAPVox has no leaf/wood split; VoxLAD_RT and Phytograph receive the true classes on
  the wood scene. AMAPVox is therefore not scored on the wood scene: its PAD includes the
  wood and has no leaf-only counterpart.
* Only pulses that enter the grid are written for VoxLAD_RT (its miss branch assumes a
  scanner inside the plot).

## Configurations

Head-to-head (`beta`): every tool receives the two-parameter beta fitted by moments to
the scene's true leaf inclinations, in its own convention (AMAPVox's `twoParamBeta`
takes the parameters swapped; VoxLAD_RT takes the distribution's mass in its nine 10°
bins).

Secondary: `sph` (spherical for all three); Phytograph `tri` (app default: G per voxel
from the triangulation, Lmax chosen as the app's "auto" does).

Phytograph ablations: `fill` (LAD-kriging of occluded voxels), `first_beta` (first
returns only), `nowood_beta` (wood scene without classes), `gapfill_beta` (no recorded
misses; Backfill Misses rebuilds them from timestamps), and the screen-off scoring
variant `phytograph_noscreen`.

Primary estimator per tool:

* Phytograph: `lad` of each cell; retained = not `under_sampled` (default occlusion
  threshold, 100 x voxel side) and not filled.
* AMAPVox: `pad_attenuation_FPL_unbiasedMLE`, package defaults `pad.max = 5`,
  `pulse.min = 5`, echo weighting `EqualEchoWeight` (GUI default), laser specification
  equal to the scan's beam. `angleMean` is passed to `computeG()` in radians (the voxel
  file holds degrees and `plantAreaDensity()` does not convert them); the package's own
  call is scored as `amapvox_asis`. Voxels at the cap are counted (`n_capped`); the side
  variant `amapvox_nocap` lifts the cap (`pad.max = 1e9`).
* VoxLAD_RT: File 12's voxel LAD, no screening (`voxladrt`); `voxladrt30` also drops
  voxels with a total probed path below 30 m (the threshold of its File 13). File 13's
  site-calibrated Poisson factor, clumping curve and fill are not applied.

## Metrics

Computed by `score.py` and fixed here:

* `total_err_pct`: leaf area summed over each tool's retained voxels against the true
  leaf area in the grid.
* Per-voxel `vox_relbias_pct`, `vox_rmse`, `vox_r2` on the common set: voxels holding
  true leaf area that every compared tool retains (side variants excluded from the set).
* `profile_rrmse_pct`: RMSE of per-layer leaf area over the mean true layer leaf area.
* `coverage_pct`: share of the true leaf area in retained voxels.
* Phytograph: G error against the true per-voxel G, Pimont 95% interval coverage per
  voxel, bias of voxels flagged `under_sampled`, error of filled voxels.
* Timing: each tool single-threaded, one at a time, nothing else running, on the `base`
  scan of each leaf-only scene at 0.5 m (`time_tools.py`).
* Input check, per scan: the pulses AMAPVox reports as processed must equal the pulses
  written for VoxLAD_RT (`pulse_counts_match`).

Headline numbers are medians over scenes of the per-scene values, reported by scan
configuration, with the per-scene table alongside.

## Expected effects, stated before the test run

Seen on the dev split and expected to recur; they are reported as findings of the
benchmark, not discovered on the test set:

1. **Clumping.** Leaves aggregated within a voxel make every Beer's-law tool read low.
   On the dev plants the leaf area at 0.5 m was 15-40% low for all three tools with the
   true leaf angles, growing with voxel size; moving each leaf to a random position inside
   its 0.25 m cell (`_shuf`) halved it (almond -20% to -10%, olive -15% to -6%). The
   remainder sits in the densest voxels.
2. **Multi-return without partial-miss rows.** Equal weighting reads high, more so with a
   wider beam (research/README.md, `multireturn_weighting.py`).
3. **Triangulated G.** At app defaults the triangulation over-represents leaves seen face
   on (obliquely viewed leaves are sampled too sparsely to pass the Lmax cut), so G reads
   high and LAD low on sparse canopies, while on dense foliage a large Lmax bridges leaves
   and G reads low. Finer angular resolution did not remove it on dev (the auto Lmax
   shrinks with the point spacing).
4. **AMAPVox angle units.** Without the radians conversion, AMAPVox's PAD for a
   non-spherical distribution uses G at a wrong angle (dev planophile box: -34.6% as
   shipped, -0.4% corrected).
5. **One prescribed G per grid.** Phytograph's prescribed-G path applies a single G,
   integrated over all beam zeniths, to every voxel, while AMAPVox and VoxLAD_RT evaluate
   G at each voxel's beam angle. Totals agree; for a non-spherical distribution the
   vertical profile does not (dev planophile box: layer errors -8% to +10% for
   Phytograph, within +-2% for AMAPVox).
6. **The three single-return estimators agree.** With the same G, the three tools were
   within about one percentage point of each other on every single-return dev scan.

## Changes after the test run

None are permitted that change a parameter, threshold or estimator. Harness bug fixes
that change no choice above are allowed and listed in the README with their effect.

Two Phytograph changes were agreed in advance as permitted after the test run, each
developed on the dev split only, followed by one re-run of the affected test runs, with
both the before and after results reported:

* the synthetic-scan return cap (an app change that does not touch the LAD inversion);
* a fix of the triangulated-G bias (expected effect 3), if one is made.
