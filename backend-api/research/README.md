# Research harnesses

Exploratory studies that validate backend behavior. **Not shipped** — nothing here is
bundled by PyInstaller; these are run by hand from a dev machine. Generated artifacts go
to `out/` (gitignored).

## `leaf_triangulation_separation.py`

Answers: *can a label-free scan statistic predict how cleanly the Helios triangulation can
separate intra-leaf from inter-leaf triangles, and suggest a good `Lmax`?*

### The idea

The Helios triangulation keeps a candidate triangle only if its longest edge ≤ `Lmax`.
Valid triangles connect adjacent points **on one leaf** (short edges ≈ surface point
spacing); erroneous triangles **bridge leaves** (long edges ≈ inter-leaf gaps). When those
two scales separate, almost any `Lmax` in the gap works; when leaves are close relative to
scan resolution, they overlap and no `Lmax` separates them.

We can't see leaf identity in real scans, but we *can* in synthetic ones: each
PlantArchitecture organ is a distinct Helios compound object, so we stamp a unique
`organ_id` on every primitive and sample it onto each hit (`column_format=["organ_id"]`).
That gives ground-truth per-triangle valid/erroneous labels, against which we score
label-free statistics.

Granularity is **per leaflet**, not per compound leaf: a trifoliate leaf (e.g. bean) is
built as three separate leaflet objects, so each leaflet gets its own `organ_id` and a
triangle bridging two leaflets of the same leaf is correctly counted erroneous — the case
that matters most, since leaflets sit closer together than separate leaves. (See the
`label_organs()` docstring for the Helios source backing this.)

`build_labeled_plant(model, age, seed=...)` accepts an optional `seed` for reproducible
builds (the generation is otherwise stochastic).

### Pipeline (per run)

1. Build + label a plant (`build_labeled_plant`).
2. Synthetic-scan it with per-hit organ labels (`scan_plant`).
3. Triangulate the returned points through the **shipping** path
   (`main._do_helios_computation`) with `Lmax = ∞` so all candidate triangles survive
   (`triangulate_candidates`). Vertices map back to organs by nearest hit.
4. Label triangles valid/erroneous; record each one's longest edge.
5. Ground truth: AUC of "longest edge predicts inter-organ" and the label-optimal `Lmax*`.
6. Label-free statistics on the pooled (unlabeled) longest edges:
   - **Otsu** on log-edges → suggested `Lmax`; confidence = separability η.
   - **Two-Gaussian mixture** (1-D EM) → crossover `Lmax`; confidence = 1 − Bhattacharyya overlap.
   - **NN-spacing** baseline → `Lmax = k · median nearest-neighbor spacing`.

### Run

From `backend-api/` with the venv active:

```bash
python research/leaf_triangulation_separation.py            # default sweep
python research/leaf_triangulation_separation.py --quick    # fast subset
python research/leaf_triangulation_separation.py \
    --models cherrytomato,bean,almond --resolutions 200,400,800 --scanners 1,3
python research/leaf_triangulation_separation.py --no-plots  # CSV only
```

Species/ages/scanners/resolutions are all configurable; any bundled model is valid
(`getAvailablePlantModels()`), validated up front so a typo fails fast. The default set
(`cherrytomato`, `tomato`, `bean`, `cowpea`, `almond`) spans hard → easy separation
regimes on purpose.

### Outputs (`out/`)

- `results.csv` — one row per run: ground-truth separability (`gt_auc`, `lmax_optimal`,
  recall/contamination at `Lmax*`) plus each statistic's suggested `Lmax`, confidence,
  and the recall/contamination it actually achieves.
- `hist_<model>_age<a>_sc<n>_res<r>.png` — longest-edge histogram, valid vs erroneous,
  with `Lmax*` / Otsu / GMM thresholds overlaid. Inspect these to *see* whether the two
  scales separate in a given regime.
- `summary_confidence_vs_truth.png` — scatter of each label-free confidence vs the
  ground-truth AUC. **This is the key validation:** a good confidence should rise with
  true separability. The console also prints `Pearson(confidence, GT AUC)` for each.

### Interpreting

- High-resolution / well-spaced canopies (e.g. `almond`) → high `gt_auc`, low contamination
  at `Lmax*`, clearly bimodal histogram.
- Low-resolution / densely-packed broadleaves (e.g. `cherrytomato`) → degraded `gt_auc`,
  unavoidable contamination, overlapping histogram — exactly the case a shipped confidence
  value must flag.
- "Decide empirically": whichever statistic's confidence best tracks `gt_auc` *and* whose
  suggested `Lmax` lands nearest `lmax_optimal` is the one to wire into the product later.

A fast end-to-end check of the machinery (not the science) lives at
`backend-api/tests/test_leaf_separation_harness.py` (`pytest tests/test_leaf_separation_harness.py`).

### Findings (sweep: 5 models × res {200,400,800} × noise {0, 0.5, 1.5 cm}, age 35, 1 scanner; 45 runs)

**Recommendation: ship Otsu separability (η), not the Gaussian mixture.** "Decide
empirically" came out decisively for Otsu on every axis that matters:

| criterion | Otsu | GMM | NN baseline |
|---|---|---|---|
| confidence vs GT separability — Spearman ρ (vs AUC / vs optimal contamination) | **0.64 / −0.66** | 0.33 / −0.35 | n/a |
| suggested `Lmax` vs `Lmax*` — median error factor | **×1.49** (slightly permissive) | ×1.65 | ×1.84 |
| extra contamination vs best achievable — 90th pct | **+8.7%** | +18.7% | −0.3%* |
| max confidence on *hard* runs (GT AUC<0.90, n=12) | **0.70** | 0.76 | n/a |

Why Otsu wins:
- **Monotonic.** Otsu's confidence ranks regimes correctly (Spearman 0.64); GMM's is
  *bistable* — it collapses to ~0.18 or jumps to ~0.8 with little in between (Spearman
  0.33, vs a similar Pearson 0.66 — the gap is the tell). See `summary_confidence_vs_truth.png`.
- **Tracks noise cleanly.** Mean confidence vs range noise {0, 0.5, 1.5 cm}: Otsu
  0.81 → 0.67 → 0.59 (monotone down, matching GT AUC 0.96 → 0.94 → 0.86). GMM:
  0.68 → **0.79** → 0.36 (rises then crashes — wrong).
- **Doesn't bluff.** On the 12 hardest runs Otsu's confidence never exceeds 0.70; GMM
  reports up to 0.76, and its suggested `Lmax` occasionally blows up (10–11 cm) — a
  dangerous over-confident failure for a value users would trust.

Caveats: (\*) the NN baseline's low contamination is misleading — it picks a tight `Lmax`
that also drops real leaf surface (poor recall), so it's not a free win. Even Otsu is only
a *moderate* predictor (ρ≈0.65), and it runs ~1.5× permissive — fine for leaf triangulation
(mild over-shoot keeps real surface at the cost of a little contamination, and the method
is meant to be insensitive within a band) but worth surfacing as "suggested, review."
This sweep fixes age=35 and 1 scanner; re-run with `--ages`/`--scanners` before final
sign-off if multi-view or age strongly change the picture.

## `clumping_scale.py`

Answers: *can the scan itself tell us the scale at which vegetation is clumped, so we can
pick a LAD voxel size (or correct the Beer's-law inversion) instead of guessing?*

Beer's law assumes a voxel is homogeneous. Clumping inside a voxel makes the inversion
read LOW; a voxel approaching leaf size makes it read HIGH (about `+0.2 (leaf width /
voxel)^2`, measured on uniform canopies). The two cancel somewhere, so "total leaf area vs
voxel size" has no plateau to look for.

The harness builds leaf scenes with a known clump scale and exact leaf area (uniform,
Neyman-Scott clumps, crowns-with-gaps) plus PlantArchitecture trees, scans them with the
Helios synthetic scanner (single ray or finite-footprint multi-return), and scores
label-free estimators against that truth. Everything is computed from per-cell hits `H`,
summed free path `Z` and summed potential path `D` of ONE fine traversal:

- **Scale ladder** (`ladder`): `H` and `Z` are additive, so every coarser voxel's estimate
  is `sum(H)/sum(Z)` of its children. The ratio of a level's mean to the reference is the
  predicted Beer's-law bias at that voxel size.
- **Clump scale** (`covariance_profile`, `fit_covariance`): autocovariance of the fine
  attenuation field from cross-cell products only, so per-cell noise drops out unmodeled.
- **Reference** (`decoupled_field`, `pair_up`, `analyze`): a fine-level estimate with no
  leaf-size term, so **no leaf width is required**. Hits over free path is biased where a
  cell holds a leaf or two because each hit shortens that cell's own free path; dividing
  by potential path and taking the shading factor from the neighbors breaks that coupling.
  A leaf width, if supplied, only trims a few-percent residual.

```bash
python research/clumping_scale.py            # synthetic scenes (~2 min)
python research/clumping_scale.py --plants   # + almond and walnut trees
```

Known limits: clumps only a few leaf widths across (tight shoots) are not recoverable at
any voxel size; `recommend_voxel` is a sketch whose sampling floor over-rejects fine
voxels in crown-and-gap scenes. Separate from clumping: a finite beam footprint makes even
a uniform canopy read low on Helios synthetic scans (0.93 at 0.35 mrad, 0.78 at 3 mrad);
`multireturn_weighting.py` below shows that is a synthetic-recording artifact, and that
recorded as a real instrument records them they read HIGH instead wherever nothing behind the
canopy returns the escaped energy (that harness's scene has nothing behind it). The ladder's relative shape survives either way, the absolute
reference does not.

## `multireturn_weighting.py`

How a finite-footprint pulse's returns should be weighted in the inversion. Uniform leaf
canopy, 40 rays/pulse, pooled attenuation / truth (a single ray reads 0.987):

| footprint, leaf 5 cm | equal, Helios rows | equal, real rows | energy, true fraction |
|---|---|---|---|
| 0.35 mrad, threshold 0 / 0.05 | 0.99 / 0.93 | 1.27 / 1.14 | 0.99 / 0.94 |
| 3 mrad, threshold 0 / 0.05 | 1.04 / 0.80 | 1.57 / 1.48 | 0.99 / 0.78 |

- Helios' MULTI mode writes a "partial miss" row for the energy that escaped a pulse; real
  instruments never do. Without that row, and with nothing behind the canopy (this scene has
  no ground), equal weighting (accumulateBeamCell) counts every partial edge hit as a full
  interception, and LAD reads 15-57% high (10 cm leaves: 15-50%). This is Kent & Bailey
  (2024)'s "upper voxel". A surface behind the canopy returns the escaped energy as a later
  echo and shrinks the bias: the LAD benchmark's dev box read +48% with nothing behind it
  and +17% with a ground and walls behind a quarter of its leaf-touching pulses
  (`lad_benchmark/README.md`, "Multi-return scans after the test run").
- Helios' own `calculateLeafArea` (0.5 m voxels, G = 0.5) on the same canopy at the new
  0.001 default threshold: 0.99 / 1.04 with partial-miss rows, 1.39 / 1.95 without them
  (0.35 / 3 mrad). Per-voxel inversion amplifies the pooled bias. Phytograph's synthetic
  scan now records without them (`setScanRecordPartialMisses(False)`).
- The real RIEGL floor (`--real`, reflectance - amplitude) is 30-40 dB below a full
  footprint return, 0.0002-0.002 of pulse energy, in olive, peach and grape scans at 3-80 m.
  Helios' default `detectionThreshold` was 0.05, ~100x higher (now 0.001; with N sub-rays per
  pulse the effective floor is also never below 1/N). For beams with nothing behind them,
  real TLS is the threshold-0 column.
- Energy weighting is exact with the true fraction but, driven by reflectance, a 1 dB error
  in the full-return calibration moves it 10-35%. Taking a pulse as fully intercepted when
  its last return is strong (tau = 0.3) halves that for narrow beams only. In real scans the
  upper quantiles of 2-return pulse sums match single returns to ~0.5-1 dB, which is the
  self-calibration signal, not yet good enough.

```bash
python research/multireturn_weighting.py                      # synthetic tables (~2 min)
python research/multireturn_weighting.py --real scan.laz ...  # RIEGL floor vs full return
```
