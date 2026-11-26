# LAD benchmark

Validates Phytograph's voxel leaf area density (LAD) inversion against exact synthetic
ground truth, alongside AMAPVox and VoxLAD_RT run on identical inputs. Not shipped. Large
data go to `example-datasets/lad_benchmark/` (gitignored); per-run JSON to `out/`
(gitignored); the scored tables in `results/` are committed. The user-facing summary is
`docs/docs/reference/lad-benchmark.md`.

The choices that move numbers are frozen in [`PROTOCOL.md`](PROTOCOL.md), committed before
the test split existed (commit cited under "Test results").

## What "truth" is

Every scene is a triangle soup, and the truth is computed from the very triangles that are
ray-traced:

* **Leaf area per voxel**: one-sided area of every leaf triangle clipped to the voxel
  (Sutherland-Hodgman against its faces), so a leaf straddling a face is split, not
  assigned. LAD = leaf area / voxel volume.
* **Wood area per voxel** (wood scene only): total surface area of the internode and petiole
  tubes, clipped the same way. This is the convention of Phytograph's WAD (total surface,
  G = 0.25 for random cylinders).
* **Leaf angles**: area-weighted inclination of every leaf triangle; the head-to-head gives
  every tool the two-parameter beta fitted to them by moments.
* **True G per voxel**: area-weighted mean |n . d| of the voxel's leaves, averaged over the
  directions from each scanner to the voxel center.

Plants are Helios PlantArchitecture models with their leaves inserted untextured, so each
leaf is its tessellated outline without the alpha mask: the scanned and the scored area are
the same triangles, and the leaf area is larger than the textured model's
`getPrimitiveArea` (almond 27.0 against 17.2 m²). There is no ground; nothing stands
between the scanners and the grid, and nothing behind it: a pulse that passes the canopy
finds nothing to return from. That sets the multi-return results (see "Multi-return scans
after the test run").

What the truth is not: a field measurement. The scenes are idealized in ways a real canopy
is not (no wind, no ground, exact positions, an idealized detector whose faintest return is
one sub-ray, 1/100 of the pulse on the multi-return scans), so the benchmark measures
the inversions, not the instruments.

## Scenes

Defined in `common.py`; the split (dev seed 1, test seed 2) changes leaf positions and the
plants grown, never the scene type.

| Scene | What it is | Why |
|---|---|---|
| `box_sph` | 5 cm square leaves, uniform in a 2 x 2 x 2 m box, LAD 1.5, spherical angles | the inversion's own assumptions hold |
| `box_plano` | the same, planophile (de Wit) | a G or zenith error cannot hide behind G = 0.5 |
| `asym` | two off-center blocks of different LAD (2.0, 0.75) at different heights | catches axis, index-order and offset errors |
| `almond` | Helios almond, 1300 days | broadleaf tree |
| `olive` | Helios olive, 1600 days | small narrow leaves, dense shoots |
| `walnut` | Helios walnut, 1000 days | compound leaves |
| `row` | three Helios pistachios 2.5 m apart | crowns touch: neighbor occlusion |
| `almond_wood` | the almond with its wood | leaf/wood split (second tier) |
| `almond_shuf`, `olive_shuf` | every leaf moved to a random position inside its own 0.25 m cell | diagnostic: removes within-cell clumping |

Grids are square-floored, whole-meter boxes around the geometry (VoxLAD_RT needs a square
floor and a box that is a whole number of voxels); voxel sizes 0.25, 0.5 and 1 m.

## Scans

Helios synthetic scanner, four positions on a ring 3 m beyond the grid corners at 1.5 m
height (azimuths 45/135/225/315°), each scan window covering the grid. One-factor-at-a-time
departures from `base`:

| Config | Setting |
|---|---|
| `base` | 0.1° step, 4 positions, exact single ray, no noise |
| `onepos` | the first position only |
| `coarse` | 0.2° step |
| `noise` | 1 cm Gaussian range noise |
| `multi` | 100 rays per pulse, 7 mm exit, 0.35 mrad (VZ-400-like), up to 5 returns |
| `multiwide` | the same with 3 mrad divergence |
| `fine` | 0.05° step (Phytograph-only G diagnostic) |

Multi-return scans record what a real instrument records: no "partial miss" row for the
escaped energy of a partly intercepted pulse (`setScanRecordPartialMisses(False)`, as the
app's synthetic scan does). What a real scene adds and these do not is a surface behind the
canopy, which returns that energy as a later echo. Helios takes `beam_divergence` as the
1/e² half-angle (helios-core `LiDAR.cpp`, `syntheticScan`), although `ScanConfig` calls
`divergence_mrad` full-angle. At 4-6 m the 7 mm exit dominates, and the footprint is about
8% wider than a 0.35 mrad full-angle beam's (1/e² radius 3.9 vs 3.6 mm at 5 m). They use Helios' limited-return mode keeping the nearest 5
returns: its MULTI mode ignores `maxReturns` (helios-core `LiDAR.h`) and wrote up to 26
returns per pulse here, more than AMAPVox's shot format holds.

Helios records misses only for pulses whose ray reaches the scene's bounding box. The
generator rebuilds every other pulse of the scan grid as a miss, from the grid geometry
(timestamp = column x Ntheta + row; azimuth advanced by row x dphi / Ntheta while the head
sweeps a column, helios-core `LiDAR.cpp`); against the exact single-ray returns the rebuilt
directions agree to 4e-5°.

## Identical inputs

`make_scenes.py` writes one canonical beam table per scan (`beams.npz`: every pulse of every
scan grid, its returns or its absence of return, return numbers, wood flag). Each tool's
input is derived from it:

* **Phytograph**: one ASCII file per scanner, `x y z is_miss timestamp`
  (+ `target_index target_count` for multi-return, + `wood_class` on the wood scene), read
  by the file-path branch of `_do_lad_computation`.
* **AMAPVox**: its text shot format (`SHT`), one line per pulse: origin, unit direction,
  number of echoes, echo ranges; a pulse with no return has `nbEchoes = 0`.
* **VoxLAD_RT**: the binary stream its RXP reader writes (bbox; per pulse origin + unit
  direction; the first return if inside the bbox, class 1 leaf / 2 wood) and one RiSCAN-style
  `.RPY` file per position.

What a tool cannot use is said rather than hidden: VoxLAD_RT keeps the first return of each
pulse only (its reader does); AMAPVox has no leaf/wood split.

## Tools

Sources and builds live in `example-datasets/lad_benchmark/tools/`.

| Tool | Version | Notes |
|---|---|---|
| AMAPVox | 2.4.2, git 95b7d2e (tag v2.4.2) from github.com/umr-amap/AMAPVox; R package 2.4.2 (CRAN), CeCILL-B / CeCILL-2 | forge.ird.fr (the package registry and the R package's `installVersion()`) was unreachable, so the Java app was built from source: Liberica JDK 21.0.13.1 full (sha1 3e1faab5) and Maven 3.9.16 (sha512 checked), `mvn clean install -DskipTests`. R package in a private library (`tools/Rlib`) |
| VoxLAD_RT | V1, git f505e66 (tags V1 = HEAD), Zenodo 10.5281/zenodo.21537175 (CC-BY-4.0 on Zenodo; the repository README and user guide state "no licence" fair-use terms) | MATLAB R2023a (Intel build under Rosetta). `wooRaytrace.cpp` compiled with `mex -R2017b LDFLAGS='$LDFLAGS -Wl,-ld_classic'` (the new Apple linker ignores mex's `-U` for the C++ export map); no Statistics Toolbox function is needed, so no shim |

### AMAPVox settings

* Voxelization job written in AMAPVox's own XML schema, element for element as
  `VoxelizationCfg.writeProcessElements` writes it; default output variables; laser
  specification = the scan's exit diameter and divergence (0, 0 for exact single rays, which
  AMAPVox treats as a constant unit beam section); echo weighting `EqualEchoWeight`, the GUI
  default. Run headless, single-threaded: `org.amapvox.Main cfg.xml --T=1 --TT=1`.
* PAD with the R package's `plantAreaDensity()`, defaults `pad.max = 5`, `pulse.min = 5`.
  Primary estimator `pad_attenuation_FPL_unbiasedMLE` (Pimont et al. 2018's bias-corrected
  maximum likelihood estimator).
* **Beta convention.** Phytograph draws t = 2 thetaL / pi ~ Beta(nu, mu); AMAPVox's
  `dtwoParamBeta` uses `dbeta(t, mu, nu)`, so the same distribution is passed as
  (mu_A, nu_A) = (nu_P, mu_P). Checked: AMAPVox's G of the swapped almond beta is
  planophile-like (0.77 at nadir, 0.33 at the horizon), as the fitted distribution is.
* **Angle units (a defect in AMAPVox 2.4.2's R step).** The voxel file's `angleMean` is in
  degrees (`Shot.java`: `Math.toDegrees(acos(dz))`; `OutputVariable` unit "degree"), while
  `computeG()` takes radians (`theta %% pi`) and `plantAreaDensity()` passes `angleMean` to
  it unconverted. On the dev planophile box the G it applied had a median of 0.59 where the
  correct value at those beam angles is about 0.28. Spherical runs are unaffected (G = 0.5 at
  every angle). The primary AMAPVox result passes the angle in radians
  (`angleMeanRad`, `amapvox_pad.R`); the package's own call is scored as `amapvox_asis`.

### VoxLAD_RT settings

* User-guide steps File 11 (`wooRaytraceTests_mb_v3_binary_split_workers.m`) and File 12
  (`read_RXP_statistics_compute_LAD_multidirectional_pathlenght.m`), unmodified except for
  run-time substitutions asserted to match exactly once (`run_voxladrt.py: patch_scripts`):
  data path, voxel size, number of scan positions, and the leaf-angle table (the beta's mass in
  nine 10° bins, or its own `spheri` row). No VoxLAD_RT code is committed here.
* Only pulses that enter the grid are written: its miss branch traces a missing pulse to the
  box exit found by a slab test along the reversed direction, which assumes a scanner inside
  the plot (its protocol); for a pulse that never enters the box it would trace to a clamped
  point on the surface. A first return before the grid would be traced as transmitted; it
  happens only for 80 of 1.07 M pulses on the test `asym` wide-beam scan (counted, see the
  input-check deviations).
* File 12's voxel LAD is the contact-frequency estimate sum(1/G) / total path (hit path +
  gap path). Its printed "total leaf area" is the sum of voxel LADs (File 13 multiplies by
  the voxel volume); every tool's total here is LAD x voxel volume summed by `score.py`.
* File 13 (occlusion fill and clumping) is not run: its Poisson factor, clumping curve and
  LAD cap are site-calibrated, and it drops four voxel layers above the lowest return (it
  assumes a forest floor). Its 30 m total-path threshold is applied at scoring time
  (`voxladrt30`).

### Phytograph settings

`main._do_lad_computation` with request defaults (element width 0.05 m, occlusion threshold
100 x voxel side, kriging off). Configurations: `beta` (the head-to-head distribution as a
`GThetaValueSpec(kind="beta")`), `sph` (de Wit spherical), `tri` (the app default: G per voxel
from the triangulation, with Lmax chosen as the app's "auto" does: a first triangulation at
the triangulation default, the backend's Otsu estimate, then the inversion at that Lmax).
Ablations: `fill`, `first_beta`, `nowood_beta`, `gapfill_beta` (`run_phytograph.py`).

## Development split: what it showed and what was fixed before freezing

Everything here was found on dev (seed 1) before the protocol was committed and the test
split existed.

**Input route (harness fixes).**
* Helios omits pulses that never reach the scene's bounding box; they are rebuilt from the
  scan grid (above). Without them, edge voxels lose transmitted beams.
* Helios' MULTI mode ignores `maxReturns` (documented in helios-core): up to 26 returns
  per pulse came back with a cap of 5. Multi-return scans use the limited-return mode
  instead. The same mismatch affects the app's synthetic-scan dialog, which shows a cap
  for multi mode; that fix is agreed for after the test run (PROTOCOL.md).
* Every Helios **olive** leaf is two coincident patches of opposite winding (front and back
  face). The first truth counted both, doubling the olive's leaf area (13.75 instead of
  6.88 m²) and making it read -58%; returns were unchanged (62,926 vs 62,893), so the extra
  face is optically invisible. Coincident faces within a leaf object are now dropped from
  the scan and the truth. Almond, walnut and pistachio have none. The olive's first
  shuffled scene was an artifact of the same thing (shuffling separated the two faces).
* Return numbers in the limited-return scans are self-consistent (`tcount` = rows per
  pulse, `tidx` = 1..n in every pulse), and full-grid multi-return runs report no hidden
  returns, so Phytograph and AMAPVox see the same pulses.
* VoxLAD_RT's File 11 opens a position's output files when it starts that position, so a
  crashed run leaves a partial last file; the runner trusts only a completion sentinel and
  rejects an empty gap file.

**AMAPVox angle units** (above): as shipped, -34.6% on the planophile box; -0.4% with the
angle in radians. An upstream issue is drafted (`example-datasets/lad_benchmark/drafts/`); not yet filed.

**The three single-return estimators agree at 0.5 m.** With the same G, the three tools were
within about one percentage point of each other on every four-position single-return dev scan
at 0.5 m, boxes and plants (at 0.25 m and 1 m see Test results).

**One prescribed G per grid.** Phytograph's prescribed-G path applies one G, integrated over
all beam zeniths, to every voxel; AMAPVox and VoxLAD_RT evaluate G at each voxel's beam
angle. On the planophile box the totals agree (-0.5% vs -0.4%), but Phytograph's layers run
from -8% (bottom, true G 0.269 vs 0.292 applied) to +10% (top, true G 0.319), where AMAPVox
stays within +-2%. A per-voxel G from each voxel's own beam zeniths would remove it.
(Since built into the backend: see "Post-freeze: per-voxel prescribed G" below. The frozen
results describe the one-G version.)

**Clumping.** With the true leaf angles every tool read the plants 15-40% low at 0.5 m (olive
-15%, almond -20%, walnut -23%, row -40%), more at 1 m, less at 0.25 m. Moving each leaf to a
random position inside its own 0.25 m cell halved the error at 0.5 m (almond -20% to -10%,
olive -15% to -6%, the same for all three tools). In Phytograph the remainder at 0.25 m sat in
dense voxels (estimate/true 0.94-0.99 below LAD 4, 0.88 at 4-8, 0.70 above 8); the test set
traced that to the inversion's LAD > 5 override (Test results).

**Triangulated G (the app default).** At the auto Lmax the triangulation over-represents
leaves seen face on: obliquely viewed leaves are sampled too sparsely for their triangles to
pass the Lmax cut. Dev sweep, 0.5 m voxels, base scan:

| Lmax (m) | box_sph G (true 0.50) | box_plano G (true 0.29) | olive_shuf* G (true 0.46) |
|---|---|---|---|
| 0.02 | 0.77 | 0.67 | 0.70 |
| 0.045 | 0.64 | 0.51 | 0.43 |
| 0.06 (auto) | 0.62 | 0.50 | 0.37 |
| 0.1 | 0.59 | 0.48 | 0.27 |
| 0.2 | 0.51 | 0.40 | 0.14 |

(*with the doubled olive faces, before the fix above; the trend is what matters.) Sparse
canopies want a large Lmax and dense ones a small one, because a large Lmax bridges separate
leaves and the bridges are edge-on. At 0.05° the auto Lmax shrank with the point spacing
(0.015 m on `box_sph`), and on the `fine` scan of every leaf-only scene G read 18-56% high
(LAD 18-57% low). A fix is a follow-up agreed for after the test run (PROTOCOL.md).

**Uncertainty.** Per-voxel Pimont 95% intervals covered the truth in 40-65% of voxels on the
boxes and less on plants. The group-scale interval was +-1-3% wide and covered the truth in
9 of 15 single-return box runs; it never covers clumping or multi-return bias, which is not
sampling error.

**Occlusion screen and kriging.** No voxel was flagged on the four-position scans; the screen
and the fill act only on `onepos`.

## Test results

Protocol frozen at commit `a42ee245` (PROTOCOL.md), before `make_scenes.py --split test`
first ran; the test split (seed 2) was generated, run and scored once. PROTOCOL.md has changed
since only by one word respelled for American English (`ea75fc35`); no choice changed. Tables:
`results/test_runs.csv` (one row per run) and `results/test_summary_*.csv`
(`summarize.py`); crop ablation `results/test_crop.csv`; timing `results/test_timing.csv`.

**Head-to-head** (true leaf-angle beta for every tool, 0.5 m, error in total leaf area, median
over the 3 boxes / 4 plants):

| Scan | Boxes P / A / V | Plants P / A / V |
|---|---|---|
| base | -1.6 / -1.7 / -1.1 | -23.8 / -23.6 / -23.1 |
| onepos | -1.9 / -1.4 / -1.0 | -26.1 / -22.5 / -21.3 |
| coarse | -1.7 / -1.8 / -1.2 | -23.2 / -23.3 / -22.9 |
| noise | -1.6 / -1.7 / -1.2 | -23.9 / -23.6 / -23.1 |
| multi | +52 / +44 / +56 | +6 / -2 / +11 |
| multiwide | +149 / +167 / +292 | +66 / +58 / +135 |

(P Phytograph, A AMAPVox with the angle in radians, V VoxLAD_RT File 12.) Per plant at
base: olive -14.9 / -15.5 / -15.1, almond -20.9 / -20.2 / -19.6, walnut -26.8 / -26.9 /
-26.6, row -41.6 / -40.3 / -39.1. Per-voxel R^2 1.0 on the boxes, 0.6-1.0 on the plants.
`voxladrt30` equals `voxladrt` except on `onepos` (plants -22.4); `amapvox_asis` reads the
planophile box -34.6 and the almond -46.9. Voxel size (plants, P / A / V): 0.25 m -20.4 /
-21.1 / -12.9; 1 m -37.5 / -37.3 / -31.0.

**Clumping diagnostic**: at 0.5 m almond -20.9 -> -11.3 shuffled, olive -14.9 -> -5.6
(Phytograph; the others alike); the remainder is the unevenness between 0.25 m cells inside
each 0.5 m voxel. At 0.25 m, where the shuffle removes clumping completely, the shuffled
almond reads P -8.5 / A -10.7 / A uncapped -2.9 / V -1.1.

**The tools part ways at 0.25 m and 1 m** (plants, P / A / A uncapped / V): 0.25 m almond
-17.6 / -18.9 / -15.1 / -13.6, walnut -23.2 / -23.2 / -13.8 / -12.3, row -35.0 / -36.3 / -25.6 /
-24.2; 1 m row -50.2 / -50.7 / -50.7 / -31.9, olive -33.9 / -33.9 / -33.9 / -24.6. At 0.25 m
AMAPVox's `pad.max = 5` binds (36-93 capped voxels per plant) and lifting it brings AMAPVox
to VoxLAD_RT. Why VoxLAD_RT's contact-frequency estimate reads clumped plants higher at 1 m
was not investigated.

**Dense-voxel override in the Helios inversion (a Phytograph defect, found on test).**
helios-core `invertLAD` (`plugins/lidar/src/LiDAR.cpp`, after the secant solve) has an
"additional constraint for high LAD values": if the solution a > 5 it is replaced by
`fmin((1-P)/dr_bar/G, -log(P)/dr_bar/G)`, which is always the linear term, (1 - P)/(dr_bar G),
since 1 - P < -ln P. At low transmission that reads far low (P = 0.1: 39% of -ln P). Stage by
stage on the shuffled almond at 0.25 m (rerun in-process, reading each cell's relative density
index, mean path and G): 52 voxels, 23% of the true leaf area, carry exactly the linear value
with a Beer-Lambert value above 5; they read 0.77 of truth where the mean-chord Beer-Lambert
value from the same cell reads 0.95; substituting it moves the total from -8.5% to -4.3%. Per
true-LAD bin at 0.25 m, est/true for P / A uncapped / V: 4-8 0.86 / 1.00 / 1.01, above 8
0.71 / 1.06 / 1.08. Not fixed: it is in the helios-core submodule and is the user's call.

**Leaf angles** (Phytograph, base): spherical assumed -42.5 (planophile box), -43.8
(almond); triangulated G: box_sph -20.8, box_plano -42.4, asym -21.3, almond -45.2, olive
-7.7, walnut -42.4, row -54.0 (G +24%, +73%, +24%, +47%, -6%, +27%, +30%). `fine` scan: G
+20% to +58% on every scene.

**Phytograph ablations**: `gapfill_beta` = `beta` on every scan; wood scene leaf -23.4 with
the split (the leaf-only almond reads -20.9), -13.3 without it, wood 3.5 vs 4.3 m^2; crop
(row middle tree): single-return full -40.9 / precrop -45.1, multi-return -27.3 / -32.2 (the
gap is no smaller with multiple returns, so the return-number inference is not isolated by
this test); `first_beta` vs `beta` on
multi-return scans within a few points either way (first returns higher on 5 of 7 scenes
with the wide beam). Occlusion: from one position 3, 2 and 13 voxels flagged on almond,
walnut and row (up to 7% of the leaf area), bias of flagged voxels -47%, +38%, -37%; kriging
filled those voxels with errors +155%, -75%, -28% (too few to conclude). Per-voxel 95%
interval coverage: median 49% (boxes) and 41% (plants); group interval (+-1.2-1.4%) covered 5 of 18 single-return box
runs and 0 of 33 plant runs.

**Timing** (Apple M1 Max; MATLAB R2023a is an Intel build under Rosetta; single-threaded,
serial, base scan, 0.5 m, medians over 7
scenes): Phytograph 2.6 s (prescribed G) / 3.5 s (triangulated), AMAPVox 6.8 s (Java 4.5 s
+ R 2.3 s, of which ~3.8 s JVM and R start-up), VoxLAD_RT 130 s (trace 117 s + stats 13 s,
of which ~23 s two MATLAB starts). Startup costs are in `test_timing.csv`.

**Deviations of the per-scan input check** (`pulse_counts_match`, PROTOCOL.md): 258 of 302
comparisons equal; the rest are two cases. (1) walnut (every scan) and almond `coarse`:
VoxLAD_RT received one pulse more than AMAPVox processed, a single beam grazing a box edge
where the two slab tests round differently. (2) asym `multiwide`: 80 of 1,070,316 pulses have
a first return just before the grid face (block A touches the face at y = -2 and the 3 mrad
footprint places some returns outside it), so they were dropped from VoxLAD_RT's input by
design. The README's earlier statement that no first return lies before the grid held on
dev but not here. Both affect under 0.01% of pulses.

## Multi-return scans after the test run (dev split)

Analysis made after the test run, on the dev split only, outside the frozen protocol; no
test-split number changed. Scripts and a fuller write-up are in
`example-datasets/lad_benchmark/drafts/` (`multireturn_findings.md`,
`footprint_dilation_model.py`, `multireturn_background_dev.py`,
`real_vs_synthetic_returns.py`). Truth is `leaf_area_in_grid`; errors at 0.5 m with the true
beta.

**The boxes are Kent & Bailey (2024)'s "upper voxel".** With nothing behind the canopy, a
pulse that touches a leaf at all is a full interception, so the inversion sees every leaf
dilated by the footprint. The paper reports the same for every method without partial
misses, first hits and equal weighting alike: LAD high by roughly 280% x F_r (their
Fig. 6, read off the plot). A one-parameter model (the Steiner area of each projected leaf
grown by r = c x r0, r0 the 1/e² radius with aperture and divergence in quadrature) with
c = 1 predicts the first-return result at 0.35 mrad:

| dev, 0.35 mrad | model c = 1 (0.9-1.1) | Phytograph first | VoxLAD_RT | Phytograph equal |
|---|---|---|---|---|
| box_sph | +55 (+49 to +61) | +56 | +57 | +48 |
| box_plano | +87 (+77 to +96) | +85 | +86 | +85 |
| asym | +53 (+48 to +59) | +51 | +52 | +50 |

At 3 mrad the model gives +310 / +495 / +242 and VoxLAD_RT +298 / +437 / +273. Checked per
cell on dev box_sph (`relative_density_index` = 1 − P against the mean-chord Beer-Lambert
value), Phytograph reads lower for two reasons:
- **Equal weighting (+150%)**: the LAD > 5 override touches one cell (1% of the estimate).
  The shortfall is later leaf echoes in downstream voxels counting as transmission.
- **First returns (+142%)**: the override holds 40% of the estimate; mean-chord
  Beer-Lambert there gives +200%.

**A background removes most of it.** The dev box rescanned with the multi beam, recorded
the same way:

| behind the box | leaf-touching pulses with an echo from behind | equal | first |
|---|---|---|---|
| nothing (= benchmark) | 0.00 | +48.3 | +56.4 |
| ground 0.3 m below the grid | 0.06 | +38.7 | +56.0 |
| ground + 5 m walls 12 m out | 0.26 | +16.9 | +56.0 |
| the same, every return kept | 0.26 | +16.4 | +56.0 |
| 3 mrad: ground + walls, nearest 5 / every return | 0.28 / 0.60 | +97.7 / +31.0 | +143.4 |

With partial-miss rows kept as far returns, i.e. a background behind every pulse, the box
reads +1.6% (0.35 mrad) and +27.1% (3 mrad), from `drafts/partial_miss_repro.py`. Two more
sweeps, both with nothing behind:
- 400 rays per pulse (a finer effective detection floor): +53.3 / +64.1.
- `pulse_distance_threshold` 0.11 m: +47.1 / +56.3.

First returns are no better than equal weighting only because nothing lies behind the
canopy. With a background they are far worse, as in the paper's lower voxel.

**Returns per pulse are not a real instrument's.** For pulses whose first return lies 2-12 m
out:

| | 2+ returns | most returns per pulse | spacing within a pulse (p1 / p10) | multi-return pulses with an echo > 3 m behind the first |
|---|---|---|---|---|
| RIEGL olive hedgerow, 5 positions (registered, from each scanner's true position) | 4-11% | 3 (4 in under 1 in 10^6) | 0.57-0.68 / 1.0-1.5 m | 53-71% |
| RIEGL GrapeX vineyard, leaf-on, 3 positions (the same way) | 9-17% | 3 (4 rarely) | 0.59-0.64 / 1.1-1.3 m | 20-57% |
| benchmark multi scans | 45-64% | the cap of 5 | 0.01 / 0.01-0.03 m | 0 |

The real row was first computed from one unregistered export each of olive, peach and grape,
measuring from (0, 0, 0). Those exports are not centered on the scanner: the lines through
each multi-return pulse's returns meet 2.1-3.1 m from it. The peach project is leaf-off, and
the grape's leaf state was then unverified. The corrected rows use the evergreen olive and the
GrapeX vineyard (leaf-on, confirmed), with scanner positions recovered from those lines
(`drafts/olive_origins.py`, `drafts/real_stats_v3.py`).

**Earlier verifications used the other recording.** The multi-return LAD tests keep Helios'
partial-miss rows (its default), which amounts to a background behind every pulse:
- `tests/fixtures/lad-leafcube-multi` has 2,377 of 9,301 rows as partial misses.
- `TestEightVoxelIsotropicPatches` scans with `RETURN_MODE_MULTI` defaults.

`multireturn_weighting.py` measured the real-instrument recording, but in a scene with
nothing behind the canopy.

## Post-freeze dev research: triangulated G (not part of the frozen protocol)

Dev split only (plus two dev-only boxes with 2.5 and 10 cm leaves and a 3 mm noise scan,
`dev_only` / `DIAG_SCANS` in `common.py`, never in `matrix()`).

**Mechanism** (`diag_tri_g.py`, labels each mesh triangle intra-leaf or bridge from the exact
leaf squares). Intra-leaf triangles alone give G 0.66 (true 0.50, spherical box) and 0.50
(true 0.29, planophile box) at every Lmax and aspect tried: a leaf seen at |n.d| below
~0.2-0.3 gets fewer than two scan lines and cannot be triangulated. The default's 0.62 is
that truncation partly cancelled by bridges (17% of mesh area, edge-on). Bailey & Mahaffee
(2017, RSE) weight triangles by area x sin(zenith) and name, without correcting, the
near-parallel leaves and the multiple sampling of a leaf by several scans; this work builds
on that.

**Meshability scales with leaf width / spacing** (`diag_mesh_ramp.py`, cross-scan matching):
on 2.5, 5 and 10 cm leaves the matching rate falls on one ramp in u = |n.d| x width /
spacing (half at u ~ 1.1-1.3), except where the app's auto Lmax fell to 2-3 point spacings
(fine scans, 10 cm leaves) and its cut, not leaf size, decided. The auto Lmax is a problem of
its own on well-resolved leaves.

**Prototype** (`proto_tri_g.py`, `results/dev_proto_tri_g*.csv`; one G per scene, scored
against the true G, then used as a constant G in the inversion):

| | default | pooled | A | B | C (v1) | C (v2, est. width) |
|---|---|---|---|---|---|---|
| median abs G error, 48 dev runs | 24.4% | | | | **3.3%** | 11.0% |
| median abs (LAD - true-angle LAD) | 17.0 | | | | **2.5** | 12.3 |

- *pooled*: every triangle against every scanner's beam (Helios pairs it with its own scan).
- *A*: pooled, weight 1/k over scanners that could mesh the orientation (cutoff
  max(1/aspect, spacing/Lmax)), triangles too oblique for their own scan dropped as bridges.
- *B*: beta fitted by maximum likelihood conditioned on meshability.
- *C*: A where some scanner can mesh the orientation, B for the rest.
- v1 C, first 35 runs: median abs G error 5.3% (default 24%); one position 2.2% (default
  24.9%). Worst v1 C cases are planophile: coarse +44%, 1 cm noise +28%, one position +21%,
  base +18%.
- v2 replaces the hard cutoff by the measured ramp with a leaf width estimated from face-on
  mesh patches. It fixes the planophile box (+18% to +1.7%) and the olive (+12% to +1.0%)
  when the width is right. The width estimator collapses under noise and at coarse
  resolution (1-2.5 cm for 5 cm leaves), so the model believes nothing is meshable and the
  fit extrapolates (row coarse +450% LAD). Not robust; not carried forward.
- Independent review (Fable 5.2, read-only) found the headline flattered by spherical
  scenes: six of nine have true G 0.50-0.51, where a constant G = 0.5 scores 5.1% (C 3.3%);
  on the four non-spherical scenes C scores 10.4% against 32.4% (default) and 27.6% (0.5).
  C differs from B alone by a median of 1.05 points, so the one-beta fit, uniform azimuth
  and the hard cutoff carry it. The per-voxel form the app needs is untested.
- 1 cm range noise on 5 cm leaves scatters normals and flips the default's sign (-18%); it
  is a separate effect, which no variant fixes (B&M 2017, "noise in position measurements").

### Robustness tests of C (`proto_voxel.py`, `results/dev_proto_voxel_test{1..4}.csv`)

Per-voxel G against the true per-voxel G, LAD from the true-angle run scaled by G_beta / G
(exact for this inversion). C's fitted distribution is supplied three ways: one per scene
(`C_scene`), one per horizontal layer (`C_layer`), one per voxel (`C_voxel`, unguarded).
All dev split; new scenes are `dev_only`.

1. **Per voxel (existing scenes, 0.25 and 0.5 m).** `C_scene` and `C_layer` keep the
   scene-level gains: weighted-median voxel G error +0-2% on spherical boxes, walnut and row
   (default +18-32%), almond +5-7% at base (default +45%), planophile box +15-20% at base
   (default +68-72%). Coarse scans stay worst (planophile +42%, almond +14-21%), and the olive
   stays worse than the default (+8-12% against -2 to -10%). `C_voxel` is unstable: worst
   voxels reach -94% (G near zero), which makes per-voxel LAD explode (row 0.25 m: total
   +5.7% against -36.6% with the true angles, from a few voxels). Rejected.
2. **Viewing geometry.** Erectophile canopies are fine at 3 m standoff (about 0%) but
   overshoot at 30 m (G -12%, default +5.5%). Planophile canopies seen from far away remain
   badly biased: +31-49% at 15-30 m with a 0.04 deg step and +78% at 30 m with 0.1 deg
   (default +57-88%; at 30 m and 0.1 deg C's LAD is no better than the default's). Under the
   canopy, looking up at planophile leaves, C fixes the default completely (G 0% against
   -34%; LAD +2% against +69%).
3. **Preferred leaf azimuth.** With four or two positions C is fine (+2-4%). From one
   position, C reads +38% (leaves edge-on to the scanner; default +52%) and -15% (leaves
   facing it; default +4%). Every uniform-azimuth model fails here, the true-angle beta too
   (LAD +33% and -38%).
4. **Mixed surfaces.** A ground plane is catastrophic for `C_scene`: the ground's horizontal
   triangles dominate the scene fit and every leaf voxel's G goes 74% low (LAD +688%).
   `C_layer` isolates the ground in its own layer (leaf voxels +1%). Wood on the almond: G
   +7-10% with C against +45% default. Two leaf-angle layers: `C_layer` +11%, `C_scene` +18%.

Conclusion: C with a per-layer fit is a large improvement in most geometries, including per
voxel and under the canopy. It is not safe as-is: non-leaf surfaces must be kept out of the
fit (ground and wood classification exist in Phytograph), planophile canopies seen at grazing
angles stay 30-80% high, single positions with azimuthally preferred leaves are unsolved by
any uniform-azimuth model, and per-voxel refitting is unstable.

### Test 5: parameter sensitivity and the bridge rule (`test5_sensitivity.py`, `results/dev_test5_sensitivity.csv`)

- **Triangulation settings** (re-triangulate with Lmax or max_aspect_ratio x0.7 / x1.3,
  model consistent): C moves at most about 2 points on spherical-type scenes (spherical box,
  asym, walnut), up to 6 on the row and up to 10 on almond and the planophile box. The
  default moves far more with the same changes, up to 22 points (row: +33% at the auto
  Lmax, +51% at x0.7). C is much less sensitive to the Lmax a user picks.
- **The model's own cutoff** (mesh fixed, model inputs x0.7 / x1.3): spacing and Lmax
  matter little, but the aspect term carries the cutoff on planophile canopies. Cutoffs of
  0.36 and 0.19 move the planophile box from +18% to +7% and +27%, and the almond from
  +8% to -3.5% and +13%. The cutoff is C's main lever and is not pinned down: the true
  meshing floor depends on leaf width over spacing, so 1/aspect is right only by
  coincidence at the base resolution.
- **Bridge rule** (boxes, against exact labels). It removes only 13-26% of bridge area. At
  base, 12-15% of the kept mesh is bridges; at coarse resolution 44-51% is. With perfect
  bridge removal C gets worse at coarse resolution (spherical box -2.4% to +8.4%, asym
  -1.5% to +5.9%), and a little better on the planophile box at base (+18.3% to +14.5%).
  So C's good coarse-scan results on spherical canopies are partly bridges cancelling
  truncation the cutoff underestimates: the same compensation the default relied on.

### Option 1: a range-discontinuity bridge detector (`diag_bridges.py`) — negative

Per triangle edge, the range is extrapolated across the edge from both sides along the scan
grid (2 r_p - r_{p-delta}); the edge is continuous when either prediction is within
tau = max(4 sqrt(6) sigma, 0.25 x spacing), sigma being the scan's range noise from the lower
quartile of second differences along scan columns. Spherical box, against exact labels:

| | bridge area removed | intra-leaf area kept | G error of C |
|---|---|---|---|
| old rule (too oblique for its own scan), base | 26% | 97% | +1.4% |
| continuity rule, base | 99% | 50% | +8.4% |
| continuity rule, coarse | 37% | 68% | -6.4% |

The rule separates bridges almost perfectly at base resolution, but only by dropping
obliquely seen leaves along with them. It keeps 70% of the leaf area seen face on
(|n.d| 0.8-1), 37% at 0.4-0.6, 11% at 0.3-0.4, and none below 0.3. A leaf only a couple of
points across in an edge's direction has no third point on the same leaf on either side, so
the local range pattern cannot tell it from a bridge: the information is not there at this
resolution. On coarse scans the noise estimate fails too (147 mm on a noise-free scan; few
consecutive triples lie on one leaf). Not carried forward. (The run over all nine cases was
killed by the machine's memory pressure, swap 26.7 of 27.6 GB, after two cases; the two
cases and the per-incidence check above are what it measured.)

### Revised C, as built into the backend (frozen 2026-11-25, before tests 6 and 7)

Option 2 of the follow-up: C with a per-layer fit, made safe enough to ship as an opt-in
method. Every setting below was fixed before tests 6 and 7 and the test-split run, and none
is tuned on them.

- **Triangles used.** Grid triangles from the app's own triangulation. When the cloud carries
  a wood/leaf classification, a triangle with any wood vertex is left out of both parts below.
  The LAD path carries no ground classification, so a ground plane inside the grid is kept
  apart only by the per-layer fit.
- **Covered part (A), per voxel.** A triangle is kept when |n.d| > cut for its own scan, with
  cut = max(1/aspect, R x step / Lmax). Here step is the scan's zenith step,
  (theta_max - theta_min) / (n_theta - 1), and R is the range to the triangle centroid.
  Weight a/k, where k is the number of scanners with |n.d| > cut at that triangle.
  e_cov[v, s] = sum(w |n.d_s(v)|) / sum(w), with d_s(v) the beam from scanner s to the voxel
  center.
- **Fit, per horizontal grid layer.** Truncated maximum-likelihood beta, Phytograph's
  convention t = 2 theta_L / pi ~ Beta(nu, mu), on kept triangles weighted a x sin(own beam
  zenith). Binned exactly as in `proto_tri_g.py` (90 inclination bins, 91 zenith bins, cut
  in steps of 0.01). mu and nu are bounded to [0.25, 20] by L-BFGS-B in log space, starting
  from (1.5, 1.5). A fit within 1% of a bound is flagged.
- **Fallback.** A layer with fewer than 30 kept triangles, or whose fit does not converge,
  takes the spherical distribution. A sparse layer holds little leaf area, and falling back to
  a whole-grid fit would bring the ground back in, which was the +688% case in test 4.
- **Uncovered part, and G per voxel.** Deterministic quadrature replaces the Monte Carlo
  draw: 18 inclination bins (5 deg) x 24 azimuths. For voxel v and scanner s, cov = some
  scanner has |n.d| > cut(v). G(v) = mean over scanners of (F_cov e_cov[v, s] +
  E[|n.d_s| 1(not cov)]), as in `proto_voxel.py` `C_layer`. The scanners are weighted
  equally, as in the per-voxel truth.
- **Voxels with no kept triangle** take the layer distribution's own G at that voxel (B
  alone).
- **Coverage report.** fitted share = 1 - F_cov, or 1 for a voxel with no kept triangle. A
  voxel whose fitted share exceeds 0.5 is flagged: most of its G comes from the model rather
  than from the mesh.
- **Wood.** With a classification, the leaf G is blended with the wood coefficient by each
  voxel's wood share of returns, exactly as the supplied-G path does.

How it is judged. Tests 6 and 7 are judged on **per-voxel G error** against the true
per-voxel G: the leaf-area-weighted median and the 5th/95th percentiles, against the default.
They are not judged on LAD totals. Test 6 sits on the open multi-return defect and test 7 on
the LAD > 5 override in `invertLAD`, and where that override fires the LAD scaling used here
is not exact.

### Revised C in the backend: dev results (`run_tri_correction.py`, `results/dev_tri_correction_*.csv`)

Every row is a real inversion through `_do_lad_computation`, with and without
`gtheta_correction`, plus the true-angle (beta) run. Errors are the leaf-area-weighted median
per-voxel G error against the true per-voxel G, 0.5 m voxels.

- **Path.** Passing Helios's own per-voxel triangulated G back through the supplied-G path
  gives bit-identical LAD in every voxel with triangles. In voxels without triangles (G = 0,
  LAD 0 before), the largest LAD becomes 0.001. The only change is G.
- **Reproduces the prototype.** Agrees with `proto_voxel.py` `C_layer` within about 1.5
  points: box_sph +1.3% (prototype +1.6%), box_plano +17.2% (+18.6%), almond +5.1%
  (+6.3%), walnut -1.4% (-1.3%), box_layers +12.1% (+10.8%).
- **Test 6.**
  - Fine scans and 3 mm noise: within -4% to +10% (default +14% to +66%).
  - Multi-return at 0.35 mrad: -2% to +10% (default +38% to +104%).
  - Wide beam (3 mrad): +5% to +73% (default +59% to +168%). The blurred mesh is not fixed.
  - 1 cm noise: -13.5% to +16% (default -21% to +30%). It is not made worse where the
    default reads low, except walnut (-8.4% against -7.8%).
- **Test 7, dense (LAD 4).**
  - Spherical: -1.8% to +0.1% from four, two and one positions (default +16% to +18%).
  - Planophile: +16% to +20% (default +62% to +67%).
- **Mixed surfaces.**
  - Almond with wood: +2.6% with the wood classification, +6.3% without (default +45%).
  - Ground plane inside the grid: leaf voxels +0.7% to +1.1%. The ground layer fits at the
    planophile bound (flagged) and its LAD inflates, so total LAD is +158% to +190%
    (default +111%).
- **Forced fallback and bounds.** All-spherical fallback on box_sph: +1.0%. Bounds
  [0.9, 1.1] on box_plano: +14.9%, all four layers flagged at the bound.
- **Coverage flag.** The voxels flagged as model-dominated (fitted share > 0.5) held at most
  5% of the true leaf area in any case. As built it is not an informative warning.

**A failure the frozen dev sets missed: narrow leaves.** The lidar plugin's leaf cube
(1 cm spherical leaves, 6 mm spacing, one scanner, LAD 2.0):

| | G | LAD |
|---|---|---|
| truth | 0.5 | 2.0 |
| Helios default | 0.44 | 2.23 |
| C as frozen | 0.30 | 3.34 |
| C with mu, nu >= 1 | 0.37 | 2.68 |

The diagnosis, against exact labels (2.5 cm-leaf box), is bridges, not only the cutoff. On
box_sph_w2 at coarse resolution (19 mm spacing), 98.7% of the area C keeps is gap-bridging
triangles; intra-leaf triangles exist only above |n.d| 0.6. Even at base resolution 37% is.
C reads -13% at coarse and +1.7% at base, but +12.7% and +8.1% with exact labels, so its
base-resolution result is two errors cancelling. On the leaf cube 42% of kept area lies at
|n.d| 0.1-0.3, which 1 cm leaves cannot produce at 6 mm spacing, and the fit turns those
bridges into a U-shaped distribution (mu, nu ~ 0.5) with most of its mass on near-horizontal
leaves no scanner sees. None of the three guards (flag, bound, fallback) fired.

**Gate candidates** (`diag_gate.py`, `results/dev_diag_gate.csv`, 21 dev cases):
- *Lmax vs spacing* cannot gate: the auto Lmax is about 7x the spacing in every case.
- *Share of the kept mesh seen edge-on* does not separate the cases.
- *Cross-scan repeat share* (kept area with a twin triangle from another scan within twice
  the point spacing, normals within 20 deg) tracks mesh quality well. It is 0.65-0.80 where
  bridges are 1-17% of kept area and 0.07-0.34 where they are 48-99%.
- But falling back to Helios's G where it is low would lose more than it saves. C still beats
  the default there on the 2.5 cm box coarse (-13% against -24%), the planophile box coarse
  (+44% against +88%), almond coarse (+22% against +37%) and the row coarse (-8% against
  +29%). It is worse only on the olive (+11.8% against +1.2%, repeat 0.27). A single scan
  (the leaf cube) has no repeat signal at all.

**Option C's cost: what a repeat filter leaves per voxel** (`diag_repeat_counts.py`,
`results/dev_repeat_counts.csv`). Filtering the kept mesh to triangles with a twin from
another scan, in 0.5 m voxels that hold leaf area:

| case | triangles kept | of which repeat | median per voxel, repeat | leaf area in voxels with < 30 repeat |
|---|---|---|---|---|
| box_sph base | 114k | 74% | 1379 | 0% |
| box_plano base | 65k | 71% | 712 | 0% |
| walnut base | 96k | 56% | 534 | 0.4% |
| almond base | 67k | 50% | 238 | 0.7% |
| box_sph_w2 base | 48k | 39% | 260 | 0% |
| olive base | 23k | 26% | 75 | 9% |
| box_sph coarse | 14k | 37% | 78 | 19% |
| box_plano coarse | 6.6k | 33% | 34 | 37% |
| row coarse | 12k | 28% | 23 | 65% |
| almond coarse | 9.5k | 20% | 10 | 82% |
| box_sph_w2 coarse | 3.2k | 5% | 0 | 100% |
| box_sph_dense, two positions | 75k | 23% | 11 | 61% |

At base resolution with four positions the filter keeps plenty. On coarse scans it leaves most
voxels with tens of triangles or none. A dense canopy seen from two positions 90 deg apart
keeps 23%, because each scanner sees mostly its own side and the two meshes barely overlap.
A single scan has nothing to repeat against. So C would trade the bridge problem for a
coverage problem in exactly the cases (coarse, dense, few positions) where it is needed.

**G from the mesh's inclination distribution** (`diag_liad_g.py`, `results/dev_liad_g.csv`,
27 dev cases, scene level). Murithi et al. (2025, New Phytol. 248:415) found that the Bailey
& Mahaffee mesh recovers the leaf inclination distribution (LIAD) well. computeGtheta does not
use the LIAD; it averages |n.d| against each triangle's own beam. Here the LIAD is the
area x sin(own beam zenith) weighted inclination histogram of every triangle (no bridge
rule, no fit), turned into G with the standard kernel and uniform leaf azimuth:

| | default | LIAD-based G | C |
|---|---|---|---|
| median abs G error, all 27 | 24.0% | 10.1% | 2.4% |
| median abs, non-spherical scenes | 43.1% | 25.9% | 13.2% |
| spherical box / asym / walnut, any scan | +18% to +26% | +1.5% to +5.5% | -5% to +6% |
| 2.5 cm leaves, coarse | -23.8% | -4.6% | -13.3% |
| leaf cube (1 cm leaves, one scanner) | -9% (0.456) | -4% (0.478) | -41% (0.297) |
| planophile box, base / coarse / onepos | +68% to +88% | +38% to +59% | +18% to +44% |
| planophile from below | -35.4% | -23.7% | -2.1% |
| olive, base | +1.2% | +14.1% | +11.8% |

The LIAD-based G has no fit and no cutoff, so it does not break on narrow leaves or one
scanner. Its residual bias is the inclination selection Murithi et al. also show at the
horizontal end of their uniform tree: from near-horizontal beams, near-horizontal leaves are
edge-on and are not meshed, so planophile canopies seen from the side stay high.

### LIAD-based G in the backend (frozen 2026-11-25, before the test-split run)

`gtheta_estimator="liad"` (lad_tri_gtheta.py). Chosen on the dev split
(`results/dev_tri_correction_liad.csv`, 59 cases, median abs per-voxel G error):

| own beam (Helios) | LIAD per voxel, bridge rule | LIAD per layer | LIAD, no bridge rule | fit (C) | true angles |
|---|---|---|---|---|---|
| 31.0% | 14.2% | 13.0% | 12.6% | 5.1% | 0.4% |

The three LIAD variants are within 1.6 points of each other. The bridge rule decides the
planophile-from-below case (+1.0% with it, -22.5% without), and the per-voxel form keeps
heterogeneity within a layer that these scenes lack, so the frozen settings are:

- **Triangles.** Grid triangles. Wood triangles are left out (any wood vertex). Bridges are
  dropped: |n.d| <= max(1/aspect, R x zenith step / Lmax) for the triangle's own scan.
- **Histogram.** Inclination histogram in 5 deg bins, weight area x sin(own beam zenith)
  (Bailey & Mahaffee 2017), per layer and per voxel.
- **Per voxel.** g_v = (n_v h_v + K g_layer) / (n_v + K) with K = 100 triangles. A layer
  with fewer than 30 triangles uses the spherical distribution.
- **G.** G(v) = mean over scanners (amended: over the scanners with returns in the voxel) of
  sum_b g_v[b] A(theta_beam(s, v), theta_L[b]), with
  the Warren-Wilson kernel and beams to the voxel center.
- **Flags.** A layer with mean inclination under 15 deg is flagged (the ground-plane
  signature).
- **Wood.** Blended like a supplied G.

How the test-split run is judged (`run_tri_correction.py --set test_split --split test`,
once): per-voxel G error (leaf-area-weighted median and 95th percentile) of LIAD against the
own-beam default, on all 50 test cases. The fit is reported alongside for reference. Predicted
from dev: LIAD's median absolute error well below the default's; LIAD worse than the default
on the olive and with 1 cm range noise on planophile-leaning canopies; planophile canopies
seen from the side still 30-60% high.

**Test-split result** (the one run, `results/test_tri_gtheta_estimators.csv`, 50 cases,
0.5 m voxels):

| | own beam (Helios) | LIAD | fit (C) | true angles |
|---|---|---|---|---|
| median over cases of \|leaf-area-weighted median signed error\| (the pre-declared statistic: a bias) | 33.1% | **11.4%** | 4.7% | 0.5% |
| median over cases of the per-voxel median absolute error | 34.6% | **12.4%** | 6.3% | 5.6% |
| median over cases of \|weighted 95th percentile\| | 47.2% | 22.8% | 13.5% | 9.2% |
| worst case | 169.9% | 93.6% | 76.2% | 2.6% |
| median abs total-LAD error | 30.9% | 30.1% | 23.3% | 20.9% |

- **Where LIAD is worse than Helios: 6 of 50 cases**, all predicted from dev. The olive at
  base, coarse and onepos reads +12.7% to +16.2% (Helios -3% to -13%). 1 cm noise on the
  almond reads +32.3% (+20.5%) and on the planophile box +58.0% (+30.6%). The almond at
  coarse resolution reads +39.1% (+32.0%).
- **Planophile box seen from the side** stays +37% to +64% (Helios +57% to +87%), as
  predicted.
- **Total LAD** moves toward the true-angle run on single-return scans (spherical box base
  -7.3%, Helios -20.8%, true angles -1.6%), but not overall. On multi-return scans Helios's
  high G had been partly cancelling the separate multi-return overestimate. With LIAD the G
  is close and that defect shows: spherical box multi +33.5% (Helios +1.2%, true angles
  +47.1%).

**Amendments after the test-split run (2026-11-25; dev only, the test table above is the
version it measured):**

1. **Wood on a reused mesh** (corrected 2026-11-26). The first version of this amendment
   said the app's reused mesh has rounded vertices, so the exact vertex match found 18 wood
   triangles where a fresh mesh had 10,771. That was an artifact of the check itself, which
   rounded the vertices the way an older triangulation export did. The current export
   ships each vertex's actual value, so the app's reuse path matches exactly; the wood
   E2E's "measured" G_wood depends on it. What remains:
   - **Fallback.** A 0.1 mm nearest-point lookup, as a safety net for a mesh that is not
     bit-identical (+0.42 GB and about 12 us per triangle at 13 M classified points, paid
     only then).
   - **Guard.** If even that labels too few vertices, the run warns and does not blend
     wood back in on top of a G that still contains it.
   - **Speed.** The exact lookup now sorts its queries: 3 M triangles against 13 M points
     went from 22.6 s to 3.4 s.

   Pinned by `test_rounded_reused_mesh_still_excludes_wood` and
   `test_unmatchable_reused_mesh_keeps_wood_in_and_does_not_blend_it_twice`.
2. **Scanner weights.** The frozen version averaged a voxel's G equally over every scanner,
   including ones that never reached it. That is harmless with the benchmark's four scanners,
   but not in a 13- or 26-scan project.
   - **First fix, withdrawn after independent review.** Weighting each scanner by the
     triangles it meshed in the voxel. Triangle and return counts scale with each scanner's
     own G, so those weights tilt the voxel's G toward the scanner that sees the leaves face
     on (simulated: 0.69 against a truth of 0.56).
   - **Now.** Equal weight over the scanners with RETURNS in the voxel, from the per-scan
     hit points. Pinned by `test_liad_g_follows_the_scanners_that_see_the_voxel` and
     `test_liad_scanner_weights_do_not_follow_how_much_each_scanner_meshed`. Dev rerun in
     `results/dev_tri_correction_liad_weights.csv` (`liad` = visibility weights, `liad_eq` =
     all scanners): at most 0.07 points in any of the 59 cases, since on these scenes
     nearly every voxel has returns from every scanner.
3. **Review fixes (2026-11-25).**
   - **Wrong Lmax on the dialog's default path.** With Lmax on Auto, the dialog's "run a new
     triangulation" path sent its 0.1 m placeholder as the request Lmax, while the reused
     mesh was filtered at the Otsu estimate. The bridge rule then used the wrong cut. The
     renderer now sends the filter the mesh was cut at, and the result echoes
     `bridge_rule_lmax` / `bridge_rule_aspect`. The harness always passed the resolved
     Lmax, so no reported number is affected.
   - **Voxels with returns but no triangles** now get their layer's G and a leaf area. Under
     own beam they got G = 0 and so no leaf area. They are counted in a warning.
   - **Memory.** LIAD computes only each triangle's own-scanner geometry (it built
     (T, S, 3) arrays) and skips the fit's per-cell arrays. Cancel checkpoints were added
     between batches.
   - **Statistic wording.** The headline is a per-case bias, so it is now reported next to
     the per-voxel absolute error (table above).
   - **Unpaired voxel sets.** The comparison is not paired: voxels where own beam has
     G = 0 (no triangles) are excluded for it and scored for LIAD (21 of 50 test cases,
     up to 24 voxels).

**Total LAD on the test split, by return type.**

| | cases | Helios own beam | LIAD | true angles | LIAD further from truth |
|---|---|---|---|---|---|
| single-return | 36 | 34.8% | 29.2% | 15.4% | 8 (olive, 1 cm noise, almond coarse) |
| multi-return | 14 | 23.6% | 34.9% | 53.7% | 10 |

On multi-return scans Helios's high G partly cancels the separate multi-return
overestimate; with LIAD the G is close and that defect shows.

**Harness and timing after the default changed.** `run_phytograph.py`'s `"tri"` config now
pins `gtheta_estimator="own_beam"`, the estimator the frozen protocol ran, so the published
"triangulated G" results stay reproducible; `"tri_liad"` runs the new default.
`time_gtheta.py` times both as `time_tools.py` does (seven leaf-only test scenes, base scan,
0.5 m, single-threaded, auto-Lmax triangulation plus inversion,
`results/test_time_gtheta.csv`): median 3.54 s own beam, 3.58 s LIAD.

Status (2026-11-25): `gtheta_estimator="liad"` is the default in the backend, the LAD
dialog and the Python client; the user chose it everywhere, knowing that multi-return LAD
totals get worse until the multi-return defect is fixed. Helios's per-beam average stays
selectable as "own_beam". The fit ("fit") is API-only and experimental, and its leaf-cube
failure is pinned as a strict xfail. The test split is now spent on the estimators.


## Post-freeze: per-voxel prescribed G (dev split, not part of the frozen protocol)

The test run used one prescribed G for the whole grid. It averaged G over the zenith of every
return left after the frustum cull, misses excluded: the returns inside the grid plus the
returns beyond it of beams that crossed it. That made G depend on what lies behind the canopy
(a beam ending on ground counts, the same beam ending in the sky does not), on top of the
one-G-per-grid layer bias above. The backend now resolves a prescribed distribution per voxel
(`lad_gtheta.VoxelPathGtheta`, `main._prescribed_gtheta_per_cell`):
- **Which beams:** G is averaged over every beam crossing the voxel, intercepted or not, each
  weighted by its path there, up to its last return.
- **One per pulse:** a multi-return pulse is marched once, to its farthest return.
- **Cost:** 0.2 to 0.4 s on these grids, with at most 200,000 beams marched.

Dev split, exact single-ray scans at 0.5 m, true beta distribution. "Ground" adds the
benchmark's ground plane at -0.3 m and "walls" adds walls around the plot:

| scene, background | one G (before): total | per-voxel G: total, layers, voxel RMSE |
|---|---|---|
| box_plano, none | -0.5% (layers -8 to +10%) | -0.3%, -2 to +1%, 0.078 |
| box_plano, ground | -8.8% | -0.3%, -2 to +1%, 0.078 |
| box_plano, walls | -6.0% | not run |
| almond, none / ground | -20.4% / -22.8% | -20.0% / -20.0%, RMSE 0.382 |
| almond_shuf, none / ground | not run | -10.2% / -10.2%, RMSE 0.236 |

- **The background no longer changes anything:** per-voxel results are identical with and
  without ground.
- **Clumping remains:** the plants still read low, which G cannot fix.
- **The LAD-5 override costs the plants a little more:** a few dense voxels (3 on
  almond_shuf, 1 on almond) exceed LAD 5, where the inversion's linear override reads low.
  Without it, almond_shuf would read -7.7% (RMSE 0.135) and almond -19.2%; every other voxel
  is identical (`g_pervoxel_diag.py` in the drafts).
- **Spherical runs are unchanged:** G is 0.5 at every zenith.
- **The frozen "beta" config no longer reproduces bit for bit:** it ran the one-G version,
  which is commit `a62485d8` and earlier.

## Running

From `backend-api/`, at most four processes in all (each runner's `--jobs` counts children):

```bash
venv/bin/python research/lad_benchmark/make_scenes.py --split test --jobs 3
venv/bin/python research/lad_benchmark/make_scenes.py --split test --scans fine --jobs 3
venv/bin/python research/lad_benchmark/run_phytograph.py --split test --jobs 3 \
    --configs tri beta sph fill first_beta nowood_beta gapfill_beta
venv/bin/python research/lad_benchmark/run_phytograph.py --split test --scans fine --configs tri --jobs 3
venv/bin/python research/lad_benchmark/run_amapvox.py --split test --jobs 3
venv/bin/python research/lad_benchmark/run_voxladrt.py --split test --jobs 3
venv/bin/python research/lad_benchmark/run_crop.py --split test
venv/bin/python research/lad_benchmark/score.py --split test
venv/bin/python research/lad_benchmark/summarize.py --split test
venv/bin/python research/lad_benchmark/time_tools.py --split test     # nothing else running
```

Backfill Misses builds a miss octree for every gap-filled scan. `common.THREAD_ENV` pins
`PHYTOGRAPH_OCTREE_CACHE_ROOT` to `~/Library/Caches/phytograph-lad-benchmark/octrees`, out of
the desktop app's cache and out of Dropbox. (The first runs predate the pin and left 300 miss
octrees, 3.4 GB, in the app's cache, taking it over its 20 GB cap; they were removed by id.)

The agreed return-cap fix to the app's synthetic scan does not touch this benchmark: the
generator calls Helios directly, in limited-return mode.

Tool installation (once): see "Tools"; the exact commands are in the session log summarized
there (`git clone`, `mvn -Dmaven.repo.local=tools/m2 clean install -DskipTests`,
`install.packages("AMAPVox", lib = "tools/Rlib")`, `mex` as above).
