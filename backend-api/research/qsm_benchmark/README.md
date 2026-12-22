# QSM benchmark

> **Reading this file:** sections are in the order the work was done
> (2026-11-23). The early "Findings so far" numbers came from code that changed
> during the run and are superseded; the current results are under
> "Fix shipped in the working tree (v2)" and, for users, in
> `docs/docs/reference/qsm-benchmark.md`. Result tables in `results/` are named
> by variant: `old_9a597c4` = the code before the fix, `v2` = after.

Validates Phytograph's QSM against destructively harvested trees, alongside
published TreeQSM models of the same trees. Not shipped. Large per-tree outputs
go to `out/` (gitignored); the scored tables in `results/` are committed.

## Dataset: Demol et al. (2021)

65 harvested trees from five Belgian stands, scanned with RIEGL VZ-400/VZ-1000:
Fraxinus excelsior (FEXC, 15), Fagus sylvatica (FSYL, 15), Larix decidua (LXDC,
5), Pinus sylvestris (PSYLA, PSYLB, 30). Each tree has a cleaned single-tree
point cloud, its optimal TreeQSM (v2.3) model, and harvested fresh mass and
density, from which whole-tree and stem woody volume were derived.

- Demol, M. et al. (2021). *Trees* 35, 671–684. doi:10.1007/s00468-020-02067-7
- Data: Zenodo doi:10.5281/zenodo.4557401, CC-BY-4.0

Download into `example-datasets/qsm_benchmark/demol2021/`:

```bash
D=example-datasets/qsm_benchmark/demol2021; mkdir -p $D
for f in Destructive_and_qsm_data_DEMOL.csv pointclouds_clean.7z optimal_QSMs.zip; do
  curl -L -o $D/$f "https://zenodo.org/records/4557401/files/$f?download=1"; done
# extract pointclouds_clean.7z to $D/clouds/ (7z or py7zr) and optimal_QSMs.zip to $D/qsms/
```

The cloud FEXC12 has no harvest record and is excluded from scoring.

## Running

From `backend-api/`:

```bash
# Phytograph: one JSON per tree per configuration
venv/bin/python research/qsm_benchmark/run_demol.py --config app --jobs 6
venv/bin/python research/qsm_benchmark/run_demol.py --config full --jobs 4
# (also n30, n120, n250, vox10, vox20, vox40 for the resolution sweep)

# TreeQSM + rTwig baseline (R, rTwig >= 1.0)
venv/bin/python research/qsm_benchmark/export_treeqsm_cylinders.py
Rscript research/qsm_benchmark/rtwig_demol.R

# Score everything -> results/demol_per_tree.csv, results/demol_summary.csv
venv/bin/python research/qsm_benchmark/analyze_demol.py
```

`run_demol.py` calls `main._qsm_pipeline`, the same function the app's Build QSM
runs, with `QSMBuildRequest` defaults (twig radius 4.23 mm, axis termination on,
fork symmetry 0.75).

Configurations:

| Config | Input to the QSM |
|---|---|
| `app` | stride-thinned to 60 000 points, as the app does |
| `n30`, `n120`, `n250` | stride-thinned to 30k / 120k / 250k points |
| `full` | every point (80k–930k per tree) |
| `vox10`, `vox20`, `vox40` | one point per 10 / 20 / 40 mm voxel |

## Methods compared

| Method | Source |
|---|---|
| Phytograph | this repo, per configuration |
| TreeQSM (published) | `qsm_mean_volume`, `qsm_stem_volumes` in the dataset CSV: the mean over the authors' repeated optimal-parameter TreeQSM runs |
| TreeQSM + rTwig | rTwig `correct_radii` applied to the published optimal model, with genus twig radii from rTwig's database (Fraxinus 2.51, Fagus sylvatica 1.21, Larix 0.59, Pinus 3.01 mm) |

## What the reference volume is (and is not)

From Demol et al. (2021, *Trees*, Methods), which covers 31 of the 65 trees:

- **Mass is measured.** Each felled tree was cut into a stem part (below the
  first living branch > 5 cm diameter) and a crown part, and each part was
  weighed fresh on site with a dynamometer (0.5 kg precision).
- **Volume is derived:** fresh mass ÷ fresh wood density. Density was measured
  on ~5 cm stem discs (Archimedes volume, over bark) at 1.3 m and every 3 m up
  the main stem. No branch wood was sampled, so the crown's volume assumes
  stem-disc density holds for branches and twigs.
- **The density weighting uses TreeQSM.** The CSV's `FWD_corrected` equals
  `Fresh_mass / Volume`, and the paper's volume-weighted density assigns each
  QSM cylinder (> 7 cm diameter) the density of the nearest disc. So the
  reference volume depends weakly on the TreeQSM model. The correction is small
  (`FWD_corrected` differs from the base-disc density by about 1–3%).
- **Pines were scanned with needles on** (larch, ash and beech leaf-off). The
  paper does not say whether needles were stripped before weighing. If not,
  pine crown "volume" includes needle mass converted at wood density.
- **"Stem" here is not the QSM main axis.** It is the bole below the first
  living branch > 5 cm, so the stem rows in `demol_summary.csv` compare
  different quantities and should not be reported until Phytograph's volume
  is cut at that height (which the CSV does not give).
- The clouds were already voxel-thinned by the authors to 10 or 15 mm spacing
  and range-filtered at 45 m. The authors themselves found TreeQSM could not
  model branches < ~5 cm and restricted their own analysis to cylinders
  > 7 cm.

Net: total-tree volume is a measured mass with a density conversion, not a
model output. Expect a few percent uncertainty from density, more in the pine
crowns.

## Metrics

Against harvested volume: relative bias of the summed volume, mean absolute
percentage error (MAPE), relative RMSE, R², and Lin's concordance correlation
coefficient (CCC). "Stem" is Phytograph's rank-0 axis, TreeQSM's branch order 0,
and the harvested main stem; these definitions are close but not identical
(Phytograph's axis can end at a codominant fork).

## Findings so far (2026-11-23)

See `results/demol_summary.csv`.

- At the app's default 60k-point input, Phytograph's total woody volume has a
  +1.2% bias and CCC 0.93, against +21.8% and CCC 0.86 for the published
  TreeQSM models.
- **That result depends on point density.** Total-volume bias rises steadily
  with input density (+8% at 30k, +1% at 60k, +14% at 120k, +21% at 250k, +27%
  with every point, and +39–53% with voxel thinning). The excess sits in the
  2–10 cm diameter classes (2–5 cm volume roughly triples from the app input
  to every point; > 10 cm classes are stable). Branch length grows ~1.9× while
  the < 2 cm class barely grows, so newly resolved branches are being given
  radii of 1–5 cm. These small cylinders have LOW surface coverage (median
  0.04–0.19) and mean fit residuals of 6–10 mm, comparable to their radius:
  their radii are fitted at the noise level. Switching off the pipe-model bound
  on 12 trees removed only ~5–8 points of the ~32-point app-to-full gap, so the
  fitted radii themselves, not the pipe model, carry most of the inflation.
- DBH (tape-measured, so free of the density conversion) is stable at every
  density: bias −3% to −5%, MAPE 4–5%, vs TreeQSM −3.1% / 3.8%.
- TreeQSM + rTwig: −11.7% bias, MAPE 10.8%, CCC 0.92 overall. It is best on
  broadleaves and larch (FEXC −0.1%, FSYL −3.0%, LXDC −9.7%) but under-predicts
  pine (−19% to −21%), where the Pinus genus twig radius is a poor proxy.
- Stem volume is robust to density (bias within about +1% to +13%).
- Larch (5 trees) is the worst case for both Phytograph and TreeQSM.

## Synthetic Helios trees (exact ground truth)

`make_helios_trees.py` grows 13 leaf-off trees with Helios PlantArchitecture
(almond 3/6/10 y, apple 3/6 y, walnut 3/6 y, olive 3/6 y, pistachio 3/6 y,
eastern redbud 3/10 y; seed 1; 2.2–7.6 m tall, trunk radius 14–108 mm), writes
the exact cylinders and Helios shoot ranks as a ground-truth topology JSON, and
ray-traces each tree from four positions with a RIEGL-like beam (7 mm exit,
0.35 mrad): `hi` (0.04°, 5 mm range noise), `lo` (0.08°, 5 mm) and `hinoisy`
(0.04°, 15 mm). Data go to `example-datasets/qsm_benchmark/helios/` (263 MB).
`run_helios.py` runs every tree × scan × density config and scores it with
`qsm.validation.report.build_report`; `summarize_helios.py` tabulates.

Caveats: these are young orchard trees, so 67% of ground-truth volume sits in
wood < 5 cm diameter (harsher than the Demol forest trees). Helios shoot rank
keeps rank along a shoot's annual extensions and adds 1 at every lateral; it
never ends an axis at a codominant fork, so it is not the same convention as
Phytograph's axis termination.

### Baseline (2026-11-23, `results/helios_baseline_per_run.csv`)

Total volume bias vs exact truth (13 trees):

| Scan | n30 | app (60k) | n120 | full | vox10 | vox20 |
|---|---|---|---|---|---|---|
| hi | +15% | +23% | +29% | +20% | +61% | +141% |
| lo | +29% | +31% | +33% | +36% | +65% | +123% |
| hinoisy | +100% | +129% | +163% | +150% | +254% | +493% |

The error is fine-branch radius inflation: the 1–2 cm class is over by
+130–250%, wood < 1 cm is under-counted (it is either missed or absorbed into
the inflated class), and median branch radius error is +31% to +240%. Range
noise drives it most, then voxel thinning. Stem diameter at reference height is
within about ±3% at 5 mm noise. This confirms the Demol finding with exact
ground truth: branch radii are fitted at the noise level.

### Candidate fix: geometric "measured" gate (2026-11-23)

An independent study found that `qsm.cylinders._supported` admits a fitted radius
as "measured" on a point count (>= 8 band points), so denser input admits more
thin, inflated fits, which Stage E then propagates. `variants.py` implements the
proposed geometric gate (`gapN`: largest empty azimuthal gap <= N deg; `rmadN`:
radius >= N x fit residual). `run_*.py --fit-variant` applies it.

On the synthetic trees (grid gap 90/120/150 x rmad 6/10/14, 13 trees, hi and
hinoisy scans) it reduces the spread across densities but raises fine-branch
volume: with the default 4.23 mm twig radius, `gap120+rmad10` gives hi-scan
bias +18 / +36 / +63 / +114% (n30 / app / full / vox20) vs baseline +15 / +23 /
+20 / +141%. The cylinders it stops trusting fall back to the taper, whose
fine-branch radii are also too large. On 6 trees (hi scan), using the species
twig radius (median terminal radius, 1.5–4 mm) instead of 4.23 mm:

| variant | app | full | vox20 | 1-2 cm class (full) |
|---|---|---|---|---|
| baseline, twig 4.23 mm | +44% | +20% | +187% | +191% |
| baseline, species twig | +21% | +15% | +165% | +165% |
| gap120+rmad10, twig 4.23 mm | +42% | +66% | +167% | +321% |
| gap120+rmad10, species twig | +6% | +24% | +120% | +107% |

The pipe-model bound is not a factor (off vs on changes < 5 points). So the gate
fix is necessary but not sufficient: the fallback radius model for unmeasured
fine branches needs to change too. Demol has not been re-run with any fix.

## Fix shipped in the working tree (v2, 2026-11-23)

Three changes, all with the thresholds chosen on the synthetic trees only:

1. `qsm/cylinders.py`: a new per-cylinder flag `radius_anchor`. A fitted radius
   anchors the Stage-E taper only if its band points leave no empty azimuthal
   gap > 120° (`anchor_max_gap_deg`) and radius >= 6 x the fit's mean absolute
   residual (`anchor_min_radius_over_mad`). `radius_measured` (point count) is
   unchanged and still drives the continuation and fork decisions.
2. `qsm/radius.py`: unmeasured cylinders taper as r = r_twig + s * GL^b with
   b = 0.5 (`taper_exponent`, area-preserving branching; Treegraph, Yang et al.
   2024) instead of the implicit 1/pipe_exponent = 0.4. A per-tree fitted b is
   available (`taper_exponent=None`) but not the default: small trees have too
   few anchors to fit it.
3. `qsm/continuation.py`: forks within `fork_merge_radii` = 3 parent radii are
   tested as one multi-way fork, so a headed tree's scaffold fork, which the
   skeleton splits into a ladder of 2-way forks, still ends the trunk.

`--fit-variant legacy` reproduces the old behaviour exactly (checked: identical
numbers to the pre-change code on all 234 synthetic runs).

### Synthetic trees (variant `v2` vs old code)

| Scan | old: app / full / spread | v2: app / full / spread |
|---|---|---|
| hi (5 mm noise) | +23% / +20% / 126 pts | +5% / +23% / 57 pts |
| lo (5 mm noise) | +31% / +36% / 94 pts | −2% / +14% / 38 pts |
| hinoisy (15 mm) | +129% / +150% / 393 pts | +103% / +57% / 135 pts |

15 mm noise on trunks of 15–48 mm radius is outside what any cylinder fit can
resolve; both versions fail there (10–38x on the small olive/apple/almond
trees). Stem diameter at reference height stays within ±4% (5 mm noise).

### Demol harvest trees, run once with the frozen settings

Total woody volume vs harvest, all 65 trees:

| Config | old code | v2 |
|---|---|---|
| n30 | +8.1% | −6.5% |
| app (60k) | +9.3% | −4.2% |
| n120 | +13.4% | −1.9% |
| n250 | +20.5% | +2.1% |
| full | +35.1% | +5.9% |
| vox10 | +39.1% | +9.5% |
| vox20 | +53.7% | +8.4% |
| vox40 | +48.9% | +2.3% |
| spread | 46 pts | 16 pts |

At the app default: bias −4.2%, MAPE 9.7%, CCC 0.96, against TreeQSM published
+21.8% / 25.9% / 0.86 and TreeQSM + rTwig −11.7% / 10.8% / 0.92. By species
(app): ash −0.8%, beech −2.2%, Scots pine −12.6% and −5.9%, larch +17.5%
(CCC 0.31). Larch remains a separate failure (dense whorls assigned to the stem
axis at low density), as the independent study found. DBH unchanged (median
−3.3%, MAPE 3.9%). Scaffold count still rises with density (median 23 at n30
to 46 at full): topology is not yet density-invariant.

## Distal-length bound (v3, 2026-11-24)

Larch was +17.5% (CCC 0.31) at the app default and +60% at full under v2. A
follow-up study (scripts and diagnostics kept outside the repo) found the trunk
correct (within ~1 cm of the TreeQSM taper to 14 m; the 0.5 m radius cap never
hit) and the excess in branch wood. Nearest-axis assignment hands a thin
branch the unresolved spur shoots and twigs within 0.5 m, which form a SHELL
4–8 cm round a ~1 cm branch, so the fit inflates and still passes the anchor
tests (interior-fill / ring-shape tests do not separate it from real bark);
Stage E then spreads the inflated anchor's taper scale over its subtree.

Fix (`qsm/cylinders.py`, `CylinderFitOptions.pipe_clip_*`): fit root to tip;
bound each branch fit by b = s_bound * sqrt(GL) + 5 mm with
s_bound = min(parent's s_bound, 2 x r_parent / sqrt(GL_parent)) (area-
preserving branching; never grows toward the tips); refit a wider fit from the
points within b of the skeleton axis, else leave the radius to the taper. The
root and fits with SurfCov >= 0.7 are exempt. `--fit-variant clip0` disables
it (reproduces v2 exactly, checked).

Chosen on the synthetic trees (K = 1.5 / 2 / 3, mean MAPE 59.5 / 58.8 / 59.8;
the SurfCov exemption added because a blunt-ended 45 mm test stem was clipped).
Disclosures: the Helios trees rarely show the twig halo (1% of anchors vs 40% on
larch), so the larch result is out of sample but the mechanism was barely
present in tuning; one rejected early variant was smoke-tested on LXDC3 before
freezing. An alternative Stage E gate (drop branch anchors whose taper scale
exceeds 2x the parent's, factor partly chosen on Demol) gave similar results
and is unnecessary on top of this bound (< 1 point).

### Demol, run once (variant `v3`; `results/demol_v3_*.csv`)

| Config | v2 | v3 |
|---|---|---|
| n30 | −6.5% | −7.3% |
| app | −4.2% (MAPE 9.7, CCC 0.96) | −6.7% (MAPE 7.1, CCC 0.97) |
| n120 | −1.9% | −5.1% |
| n250 | +2.1% | −4.2% |
| full | +5.9% (MAPE 14.3, CCC 0.95) | −3.8% (MAPE 7.7, CCC 0.98) |
| vox10 | +9.5% | −2.6% |
| vox20 | +8.4% | −1.8% |
| vox40 | +2.3% | −3.5% |
| spread | 16 pts | 5.5 pts |

By species, app / full: ash −3.1 / −1.7%, beech −3.0 / +1.2%, larch −4.0 /
+10.1% (CCC 0.97 / 0.95; was 0.31 / 0.29), pine A −13.4 / −12.9%, pine B −7.3 /
−5.4%. The pines drop ~8 points at full vs v2 (needle-on reference caveat).
DBH unchanged (median −3.4%, MAPE 4.0% at app). Scaffold count still rises
with density (23 at n30 to 46 at full).

### Synthetic trees (variant `v3`)

| Scan | n30 | app | n120 | full | vox10 | vox20 | spread |
|---|---|---|---|---|---|---|---|
| hi | −9.8% | +0.5% | +6.7% | +15.4% | +13.3% | +19.1% | 29 pts (v2 57) |
| lo | −10.1% | −3.2% | +3.0% | +8.8% | +10.5% | +10.6% | 21 pts (v2 38) |
| hinoisy | +5.0% | +12.1% | +6.9% | −2.2% | −1.3% | +37.7% | 40 pts (v2 135) |

Stem diameter within ±1% at 5 mm noise (+32% median at 15 mm noise). The 2–5 cm
class goes more negative (hi full −21%, was −8%).

## Scaffold count (2026-11-24)

`n_scaffolds` counted every rank-1 shoot; on Demol (v3) the median rose from 23
(n30) to 46 (full). `scaffold_defs.py` compares definitions on the stored
outputs: counting only rank-1 shoots whose subtree carries >= 1% of the tree's
GrowthLength (= ContinuationOptions.min_arm_fraction, the axis-termination
"structural arm" floor, so no new parameter) gives medians 13 / 14 / 14 / 13 /
13 / 12 at n30 / app / n120 / n250 / full / vox20, per-tree full/n30 ratio
1.00 (IQR 0.89–1.14), CV 0.12 (raw count 0.30). Base-radius and subtree-volume
floors were less stable. Shipped in `qsm/metrics.py::compute_metrics`; the raw
count stays in `per_rank[1].n_shoots`.

Synthetic trees (variant `v3s`, hi/lo x n30/app/full/vox20): recon vs exact
truth under the same definition, median 4 vs 4, mean absolute error 0.8–1.5
(the all-rank-1 count gave 1.2–1.9). The Helios trees have few tiny rank-1
shoots, so they do not show the density effect themselves; the redbuds read
5 vs 8 because Helios never ends an axis at a codominant fork (convention).

## Thinning method: stride vs seeded random (2026-11-24)

The app thins with a row stride (`app`, `n120`); `phytograph.recipes` with a
seeded uniform subsample (`r60`, `r60s1`, `r60s2`, `r120`; same draw as
`recipes._thin`). Code v3.

| Config | Demol bias / MAPE / CCC | larch | pine A | median time per tree |
|---|---|---|---|---|
| stride 60k (`app`) | −6.7% / 7.1% / 0.97 | −4.0% | −13.4% | 3.9 s |
| random 60k, seeds 0/1/2 | −6.5 / −6.9 / −6.6%, MAPE 7.0–7.7% | −2.0 to −5.4% | −13.2 to −14.0% | 4.5 s |
| stride 120k (`n120`) | −5.1% / 7.0% / 0.98 | −1.8% | −12.6% | 6.4 s |
| random 120k (`r120`) | −5.3% / 7.2% / 0.98 | +1.2% | −12.5% | 7.9 s |

- Per tree, stride vs random at 60k differ by 1.5% median (4.4% at the 90th
  percentile), about the same as the random subsample's own seed-to-seed
  spread (CV 1.2% median, 2.8% 90th percentile, 8.0% max on LXDC3).
- DBH: −3.4 to −3.7% median, MAPE 4.0–4.4% in all four.
- Synthetic (13 trees, hi / lo): stride 60k +0.5 / −3.2%, random 60k −3.0 /
  +2.6%, stride 120k +6.7 / +3.0%, random 120k +8.9 / +8.2%.

Conclusion: the method does not matter for accuracy (differences are within
the sampling noise), and 120k buys ~1.5 points of Demol bias at ~1.7x the time
while doing slightly worse on the synthetic trees, so 60k stays a sound
default. A seeded random subsample is order-independent (no aliasing with a
scanner raster or concatenated scans) at no accuracy cost.

**Shipped (2026-11-24):** every QSM path now thins once, on the backend, after
merging, by a seeded uniform subsample to 60 000 points
(`backend-api/qsm/thin.py`; `QSMBuildRequest.max_points` / `thin_seed`,
`TreeQSMRequest.max_points_per_tree` / `thin_seed`, `Cloud.qsm(max_points=60_000)`).
That is the benchmark's `r60`; `app` keeps its old stride meaning.

## Compute time and other tools (2026-11-24)

`compete.py` runs Phytograph, TreeQSM, AdTree and raycloudtools on the 65 Demol
trees: same machine (Apple M2 Pro, 16 GB, macOS 26.7), same recentred clouds
(full published resolution; Phytograph also at its 60k default), single-threaded
(MATLAB `-singleCompThread`, `OMP_NUM_THREADS=1`), one tool and one tree at a
time. Results: `results/compete_*.csv`.

Tools, built under `example-datasets/qsm_benchmark/tools/` (gitignored):
- TreeQSM v2.4.1 (InverseTampere/TreeQSM 6630bbf), MATLAB R2026a, run per tree
  with the authors' optimal inputs (`qsm.rundata.inputs` of the published
  models). This MATLAB lacks the Statistics toolbox, so `tools/matlab_shims/pdist2.m`
  supplies the Euclidean `pdist2(X, Y)` TreeQSM calls. MATLAB's JIT crashed once
  (after 58 trees); the runner resumes.
- AdTree (tudelft3d/AdTree 3ca1ad5), Homebrew Boost. Volume = truncated cones
  along its exported skeleton (per-vertex radius). It exits nonzero after
  writing its outputs; success = skeleton file present.
- raycloudtools (csiro-robotics/raycloudtools 69a1e1d) with Eigen 3.4 and
  libnabo (e13befe, patched to C++14) built locally and Homebrew libomp; one-line
  patch to raylib/CMakeLists.txt to split the OpenMP flags for AppleClang.
  Input: `rayimport cloud.ply ray 0,0,-10 --max_intensity 0` (no scanner
  positions; bounded rays) and `rayextract trees` with a flat ground grid
  (0.2 m vertex spacing) just under the tree base, since trees grow from
  ground-mesh vertices. Volume = sum of pi r^2 L over its segments.

Timed: Phytograph and TreeQSM in-process (reconstruction only); AdTree and
`rayextract` as process wall time (including their own input reading).

| Tool | Median s / tree | Total min (65) | Bias | MAPE | CCC |
|---|---|---|---|---|---|
| Phytograph, 60k | 4.8 | 5.2 | −6.5% | 7.0% | 0.97 |
| Phytograph, every point | 15.7 | 20.5 | −3.8% | 7.7% | 0.98 |
| raycloudtools | 1.0 | 1.3 | −9.6% | 11.4% | 0.95 |
| AdTree | 4.4 | 5.9 | +156% | 178% | 0.10 |
| TreeQSM v2.4.1, one run | 61.8 | 89.0 | +61% | 67% | 0.62 |
| TreeQSM published (v2.3, optimized) | — | — | +21.8% | 25.9% | 0.86 |

- TreeQSM is ~4.6x slower than Phytograph at full resolution per tree (5.4x
  above 500k points; larch 1.1M points 366 s). The published models needed a
  70-model parameter search per tree (Demol et al. 2021): ~72 min per tree,
  ~104 h for the 65 trees on this machine, extrapolated from the single runs.
- Our v2.4.1 single runs read 1.30x (median) the published v2.3 models with the
  same inputs, so TreeQSM accuracy should be quoted from the published models;
  our runs serve for timing only.
- AdTree is bimodal: a quarter of trees within +18% (FEXC5 +3%), half 1.6–13x;
  on the worst its trunk is ~3x too thick its whole height (PSYLB9: DBH 18 cm,
  AdTree up to 53 cm), from the base radius it scales the tree from.
- raycloudtools is ~5x faster than Phytograph's default and close in accuracy on
  ash and beech (+1% / −5%), weaker on larch (−26%, CCC 0.51) and pine (−18% /
  −9%). Its default output has no branch grouping (section_id unique per
  segment) and no ranks; AdTree exports a skeleton graph without branch ids or
  order, and a branch mesh in thousands of unjoined pieces.

## Cylinders keep the skeleton's endpoints (v4, 2026-12-09)

`fit_qsm_cylinders` used to give an accepted fit's cylinder the endpoints of its
own fitted axis (the skeleton nodes projected onto it). A cylinder is about as
long as its branch is thick, so the axis direction is barely constrained: on a
real walnut scan (Heliades walnut calibration, 60k points) fitted axes leaned a
median 36 deg off the skeleton, joints within a shoot opened a median 18 mm, and
the cylinders summed to 82 m of a 104 m skeleton. Against the Helios ground
truth, over spans matched to one true shoot, the skeleton chain reads
1.001–1.009 of the true length, the fitted cylinders 0.67–0.97 (code 9a597c4)
and the midpoint-joined path 1.015–1.035; the skeleton chord is within 2–3 deg
of the true tangent, the fitted axes 10–50 deg. Rings fitted to the full walnut
cloud (109 joints on the leader and six scaffolds) step 4.9 mm across a joint
and 5.7 mm within a cylinder, while the fitted ends stepped 15.8 mm. The fit
now sets radii only. `--fit-variant fitends` restores the old geometry
(reproduces v3 exactly, checked on both datasets below).

Final radii barely move (Stage E reads lengths through growth length and
distance from base): median new/old 1.000 for anchored and inferred cylinders on
the walnut Helios runs, 10th-90th percentile 0.99-1.00 on the real walnut, and
volume-weighted +0.4% there under 9a597c4. Nearly every change below is length.
Volume rises more than total length (walnut_6y noisy full: length +4%, volume
+28%) because the old axes shortened the thick cylinders most.

### Demol (`results/demol_v4*.csv`; control = `v4_fitends`)

| Config | before | after |
|---|---|---|
| app | −6.7% (MAPE 7.1, CCC 0.97) | −4.7% (MAPE 7.0, CCC 0.98) |
| full | −3.8% (MAPE 7.7, CCC 0.98) | +2.3% (MAPE 8.5, CCC 0.99, rRMSE 11.2 → 9.7) |

Every density, after (bias / MAPE / CCC): n30 −6.4 / 8.2 / 0.96; app −4.7 /
7.0 / 0.98; r60 (the app's seeded random thinning) −4.0 / 7.1 / 0.98; n120
−1.5 / 7.3 / 0.98; n250 +1.0 / 8.7 / 0.98; full +2.3 / 8.5 / 0.99; vox10 +3.3 /
8.3 / 0.99; vox20 +3.1 / 8.8 / 0.99; vox40 −1.5 / 7.7 / 0.98. Spread 9.7 points
(v3 5.5). Larch is most of it: +14 to +21% from n250 up. DBH unchanged.

By species, app / full after: ash +0.9 / +6.6%, beech −1.4 / +5.8%, larch
−1.3 / +17.9% (CCC 0.97 / 0.87; was +10.1%, 0.95 at full), pine A −12.2 /
−8.0%, pine B −5.4 / +1.7%. The app-to-full spread grew from 2.9 to 7.0 points.

### Synthetic trees (`results/helios_v4*_per_run.csv`)

Volume bias before → after, app / full: hi +0.5 → +4.6% / +15.4 → +21.8%; lo
−3.2 → +0.1% / +8.8 → +13.8%; hinoisy +12.1 → +20.8% / −2.2 → +10.9%. Median
recon/true length rises 1–6% in every cell (hi full 0.85 → 0.91). The
length-weighted branch radius error rises (hinoisy full +20% → +66%) because
cylinders whose fitted radius was already inflated now count over their full
span, not because their radii grew. Stem diameter, centerline error and rank
accuracy are within a few points (rank on hinoisy full 0.66 → 0.62).

Reading: the shortening was hiding part of the radius inflation the fit has
on noisy and dense input (the 1–2 cm class reads +140 to +230% in both
variants). The radius thresholds were tuned with the short lengths in place
and have not been retuned.

## Dense-input volume: it is the twig radius (diagnosis, 2026-12-10)

After v4, volume still rises with input density (Demol −6.4% at 30k to +3.3%
at 10 mm voxels; larch +18–21% from 250k points up). `radius_attribution.py`
files every reconstructed cylinder's volume error under (radius source, TRUE
diameter class) on the synthetic trees, and measures missed true wood
(`out/attribution/<variant>/`).

- **Anchored radii are not the problem.** Cylinders whose radius is their own
  trusted fit read 0.72–0.99 of the true radius in every class above 1 cm (1.2–1.6
  on the few under 1 cm), on all three scans, and contribute −4% to 0% of volume.
- **Taper radii on true sub-centimeter wood carry the whole excess**: +20 to +34%
  of true volume at the default 4.23 mm twig radius, at 2.2–2.3x the true radius.
  The true twig radii of these trees are 1.5–4 mm (median 2.0). More points
  resolve more fine shoots (hi scan: 33k sub-cm taper cylinders at 60k points,
  105k with every point), and each gets at least the twig radius, so the excess
  grows with density. The `summarize_helios.py` class tables show it as 1–2 cm
  wood +140–230% because they bin by reconstructed diameter.
- **With each tree's true twig radius** the per-tree median volume ratio is
  0.89 / 0.90 / 1.05 at 60k (hi / lo / hinoisy) and 0.99 / 0.95 / 1.02 with every
  point (4.23 mm: 1.37 / 1.27 / 1.42 and 1.42 / 1.42 / 1.26). Pooled totals are
  lower at 60k (0.79 hi) because two large trees (almond_10y, olive_6y) keep only
  ~40% of their length at 60k points; that missing fine wood is what the 4.23 mm
  default was offsetting at the app density.
- **What remains with the true twig radius:** sub-cm taper 1.3–1.5x (+6 to +13%),
  2–5 cm taper 0.85–0.93x (−5 to −7%), anchors −4%, partly cancelling.
- **The additive form r = r_twig + s·GL^0.5 explains the 1.3x**, but changing it
  is not a fix by itself. Scored on the synthetic trees only (hi, hinoisy x app,
  full): r = sqrt(r_twig² + (s·GL^0.5)²) and r = max(r_twig, s·GL^0.5) bring
  sub-cm wood to 1.00–1.14x with the true twig radius, but totals then read
  0.69–0.85 on the hi scan (the 1–5 cm thin bias is no longer offset), and with
  15 mm noise at full density they are unstable (pooled 1.27–1.72; an inflated
  anchor's s is no longer reduced by r_twig).
- **Demol, same picture:** from 60k to every point, wood length grows 1.5x
  (ash), 1.9x (beech), 2.4x (pine), 5x (larch), and the added volume sits in
  rank-2+ shoots in the reconstructed 1–2 cm class. Larch at full density has
  ~6,500 terminal shoots per tree with median length 22 cm (10th percentile
  ~2 skeleton bins, the spur-pruning limit) and surface coverage ~0: whether they
  are real wood cannot be checked from the scan. Ash is the exception: its rise
  is spread across classes, including the trunk.

Disclosure: during this diagnosis a twig-radius sweep (4.23 / 2 / 1 / 0.59 mm)
was run on seven Demol trees (LXDC1–5, FEXC1, FSYL1) at 60k and full density.
At 2 mm the larch 60k/full gap closed (e.g. LXDC1 −16% / −11%, was −9% / +12%);
ash and beech moved ≤ 3 points. No value or form has been chosen from it.

### Estimating the twig radius from the scan (2026-12-10): not reliable enough

`twig_estimate.py` reads r_twig as the intercept of the anchors' radius against
GL^0.5 (the Stage E taper) at GL -> 0, in four variants (Theil-Sen on all
anchors, on the half nearest the tips, surface-coverage-weighted least squares,
and r² against GL), each on the raw anchor radii and on the radii after Stage
E's one-sided-arc shrink; estimates clamped to 0.5–10 mm. 13 trees x hi / lo /
hinoisy x app / full (78 builds, median 45 anchors per build).

Best variant (shrunk radii, anchors nearest the tips): estimate / true twig
radius median 1.03, but 10th–90th percentile 0.17–2.60 on hi + lo, only 40% of
estimates within 0.67–1.5x, 12 of 78 at the 0.5 mm clamp, and the same tree's
estimate at full vs 60k points ranges 0.35–5.5x. Per-tree volume error (MAPE),
hi + lo: default 4.23 mm 62% (60k) / 64% (full); estimate 39% / 46%; true twig
radius 22% / 15%. Medians of the per-tree volume ratio are close to the
true-radius ones (0.98 / 1.05 vs 0.89 / 0.98), but the per-tree scatter is
too large to set a user's twig radius automatically. The anchors are wood
of 1 cm and up; reaching the 1.5–4 mm tips from them is a long extrapolation
through noisy points. The other variants are worse (MAPE 60–99%).

Note the 4.23 mm default's per-tree MAPE on these young trees (62–84% across
scans): the pooled synthetic bias in the docs (+5% at 60k on the hi scan) is
dominated by the two largest trees.

### Estimating the wood a build leaves unresolved (2026-12-20): not yet

`unresolved_wood.py` builds each synthetic tree at 15k-120k points and at a
quarter, half and all of its points (254 builds; scans hi, lo, hinoisy), gives
each its TRUE twig radius, and measures what is missed.

- **Points per meter of wood governs it.** Over all trees, budgets and both 5 mm
  scans, median missed length is 0.88 at 15-30 points per true meter, 0.72-0.74
  at 30-60, 0.42-0.44 at 60-120, 0.18-0.20 at 120-250 and 0.03-0.08 above 250.
- **Missed wood is whole long shoots, not short ones**: 89% of true length is on
  shoots over 40 cm, and at 60k points (hi) 44% of it is missed, pooled.
- **The median tree has little to recover**: at 60k (hi) it misses 7% of length
  and 3% of volume; its -12% volume is mostly thin radii (-6%). The pooled loss is
  a few trees with 370-1600 m of wood.

Estimators of true length, 5 mm scans, builds under 250 points per reconstructed
meter (13 builds, but only 4 trees of 3 species), median error (mean absolute); volume adds the estimated
missing length at a cross-section taken from other species:

| Estimator | length | volume |
|---|---|---|
| none | -38% (38%) | -17% (18%) |
| L = L_inf n/(n+n0) through two budgets | 0% (10%) | -1% (16%) |
| Aitken over three budgets | +118% (122%) | +51% (71%) |
| exponential shoot lengths below the detection length | -37% (37%) | -16% (17%) |
| points-per-meter curve, species left out | +3% (13%) | -3% (10%) |

Above 250 points per meter the first and last change volume error by +2-3 points
for the worse.

**It does not transfer to real scans** (`length_self_prediction.py`). Predicting
the full-density length from two coarser builds is within 1-4% (median) on the
synthetic scans, but short in every Demol group: -11 to -42% from 30k+60k and
-5 to -17% from 60k+120k; the real walnut is -12% from 60k+250k. Real skeletons
keep gaining length at 350-900 points per meter, where the synthetic trees have
converged. Either real trees carry finer wood than the Helios trees, or the extra
shoots are false; the scans alone cannot say which. Not shipped.

Disclosure: that check read Demol LENGTHS at five budgets, with the estimator
already fixed. No harvest volume was used and nothing was changed after it.

### Are the shoots a denser cloud adds real? (2026-12-22): most, not all

`new_shoot_check.py`: split a scan into two disjoint random halves, build a QSM
from each, take the wood half A's build has and the 60k build lacks, and ask
whether half B's build finds it too and whether B's points lie along it.
(The leaf-on walnut scans cannot answer this: other season, other frame.)

| Scan | new length | found again in B | true wood | new shoots with B points on >= 70% of 1 cm stations (decoys) |
|---|---|---|---|---|
| walnut 1 (real) | 22 m | 62% | ? | 35% (4%) |
| walnut 2 (real) | 36 m | 55% | ? | 58% (15%) |
| walnut_6y hinoisy | 17 m | 71% | 71% | 74% (4%) |
| apple_6y hinoisy | 61 m | 83% | 83% | 90% (5%) |
| olive_6y lo | 122 m | 50% | 75% | 5% (0%) |
| walnut_6y hi | 9 m | 93% | 97% | 100% (8%) |
| apple_6y hi | 34 m | 98% | 99% | 98% (6%) |

- On the noisy synthetic scans 84-88% of the new wood that repeats is true, and
  37-60% of what does not. Those rates put the real walnuts' new wood at roughly
  63-77% true: a guide from two trees, not a measurement. Both halves share the
  scan's own artifacts, so repeats are not proof.
- Thin shoots the 60k build already had repeat 90-92% of the time on the walnuts.
- The added length is not double tracks (under 1%) or zigzag (paths present at
  both densities lengthen 3-4%). New shoots are short: median 13-15 cm, just
  above the 0.10 m prune.
- Point support does not separate them: on walnut 1 well- and poorly-supported
  new shoots repeat equally often (53%).

So part of the shortfall in the length self-prediction above is false shoots, and
raising the point budget would add both kinds.

## Default twig radius 4.23 -> 1.5 mm (v5, 2026-12-22)

1.5 mm is the mean of the 37 genus averages in rTwig's `twigs` table (1.52;
`src/renderer/lib/twigRadius.ts`), chosen from that table and not from a
benchmark score. 4.23 mm, rTwig's worked example, is Gymnocladus, the thickest
entry. Disclosure: the 4.23 / 2 / 1 / 0.59 mm sweep on seven Demol trees above
had been seen before the choice. `v5` = the new default; `v5_genus` =
`run_demol.py --twig genus`, the dialog's genus presets (2.24 / 0.92 / 0.59 /
3.01 mm for ash / beech / larch / pine).

Demol, bias / MAPE / CCC:

| Config | v4 (4.23 mm) | v5 (1.5 mm) | v5_genus |
|---|---|---|---|
| n30 | -6.4 / 8.2 / 0.96 | -9.9 / 9.1 / 0.95 | |
| app | -4.7 / 7.0 / 0.98 | -9.0 / 8.4 / 0.96 | -8.2 / 8.1 / 0.97 |
| r60 | -4.0 / 7.1 / 0.98 | -8.6 / 8.5 / 0.96 | |
| n120 | -1.5 / 7.3 / 0.98 | -6.8 / 7.8 / 0.97 | |
| n250 | +1.0 / 8.7 / 0.98 | -5.6 / 7.8 / 0.98 | |
| full | +2.3 / 8.5 / 0.99 | -5.8 / 7.4 / 0.98 | -4.5 / 7.1 / 0.98 |
| vox10 | +3.3 / 8.3 / 0.99 | -4.8 / 7.1 / 0.98 | |
| vox20 | +3.1 / 8.8 / 0.99 | -4.3 / 6.8 / 0.98 | |
| vox40 | -1.5 / 7.7 / 0.98 | -6.6 / 7.4 / 0.98 | |

Spread over densities 9.7 -> 5.6 points. Worse at 30k-120k, where the thick
twigs had offset unresolved ones; better from 250k up.

Synthetic trees, per-tree MAPE at app / full: hi 65 -> 26% / 66 -> 13%, lo 59 ->
19% / 62 -> 13%, hinoisy 84 -> 57% / 71 -> 74%. With every point all 26 hi and lo
builds are within 25% of the truth (9 of 26 before). On hinoisy the voxel
configs get no better (vox10 102 -> 124%): a smaller r_twig steepens the taper
from an inflated anchor, so noise-inflated anchors reach further.
