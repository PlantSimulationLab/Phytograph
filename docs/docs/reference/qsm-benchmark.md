# QSM benchmark

How accurate is a Phytograph [QSM](../concepts/qsm.md)? This page reports two
tests: **destructively harvested trees**, which give real woody volume, and
**synthetic trees with exact ground truth**, which give every branch's true
radius, length and rank. Both are run with the same code the app uses, at the
defaults you get when you click **Build QSM**.

!!! summary "In short"
    - On 65 harvested trees, total woody volume is within **−4.7%** of harvest
      on average (mean absolute error 7.0%, concordance 0.98) at the app's
      default input, against +21.8% for the published TreeQSM models of the
      same trees and −11.7% for TreeQSM corrected with rTwig.
    - The answer depends only moderately on how dense the input cloud is: the
      bias stays between −6.4% and +3.3% from 30 000 points to every point,
      except larch, which reads up to 21% high from very dense input.
    - Trunk diameter at breast height is 3% low on average (4% mean absolute
      error), the same as TreeQSM.
    - Scots pine reads 5–12% low, possibly partly because the pines were
      weighed with needles.

## Harvested trees

### Data

The [Demol et al. (2021)](https://doi.org/10.1007/s00468-020-02067-7)
dataset ([Zenodo](https://doi.org/10.5281/zenodo.4557401), CC-BY-4.0): 65
trees from five Belgian stands, scanned with RIEGL VZ-400 / VZ-1000 terrestrial
scanners from 9–20 positions and then felled.

| Species | Trees | Leaf condition when scanned |
|---|---|---|
| Common ash (*Fraxinus excelsior*) | 15 | leaf-off |
| European beech (*Fagus sylvatica*) | 15 | leaf-off |
| European larch (*Larix decidua*) | 5 | needle-off |
| Scots pine (*Pinus sylvestris*), two stands | 30 | needles on |

Each tree comes as a cleaned single-tree cloud (80 000 – 930 000 points,
already thinned by the dataset authors to 10–15 mm spacing), the authors'
optimized TreeQSM model, and the harvest measurements.

!!! note "What the reference volume is"
    Each tree's stem and crown were **weighed** fresh on site, and the mass was
    converted to volume with the fresh density of stem discs cut every 3 m. So
    the reference is a measurement plus a density conversion, not a model.
    Two caveats: branch wood was not sampled for density (the stem value is
    applied to the whole crown), and the pines were scanned with needles on
    and the source does not say whether needles were stripped before weighing.
    Expect a few percent of reference uncertainty, more in the pine crowns.
    The harvested "stem" is the bole below the first living branch over 5 cm,
    which is not the QSM's trunk axis, so only **total** volume is compared.

### Methods compared

| Method | What it is |
|---|---|
| **Phytograph** | this release, Build QSM defaults (twig radius 4.23 mm) |
| **TreeQSM** | the published, parameter-optimized TreeQSM v2.3 models (mean of the authors' repeated runs) |
| **TreeQSM + rTwig** | the same models with [rTwig](https://doi.org/10.1093/forestry/cpae046)'s twig correction, using rTwig's genus twig radii |

### Accuracy at the app default

The app thins a cloud to 60 000 points before building. Against harvested
total woody volume:

| Method | Bias | Mean abs. error | RMSE (rel.) | R² | Concordance (CCC) |
|---|---|---|---|---|---|
| **Phytograph** | **−4.7%** | **7.0%** | **12.2%** | **0.98** | **0.98** |
| TreeQSM | +21.8% | 25.9% | 35.1% | 0.85 | 0.86 |
| TreeQSM + rTwig | −11.7% | 10.8% | 21.6% | 0.92 | 0.92 |

By species (bias, Phytograph / TreeQSM / TreeQSM + rTwig):

| Species | Phytograph | TreeQSM | TreeQSM + rTwig |
|---|---|---|---|
| Ash | +0.9% | +35.3% | −0.1% |
| Beech | −1.4% | +20.8% | −3.0% |
| Larch | −1.3% | +111.0% | −9.7% |
| Scots pine A | −12.2% | +3.2% | −20.5% |
| Scots pine B | −5.4% | +10.9% | −19.1% |

### Input density

A QSM should describe the tree, not the scan. The same trees were rebuilt
from the same clouds thinned to different densities:

| Input | Bias | Mean abs. error | CCC |
|---|---|---|---|
| 30 000 points | −6.4% | 8.2% | 0.96 |
| 60 000 points (app) | −4.7% | 7.0% | 0.98 |
| 120 000 points | −1.5% | 7.3% | 0.98 |
| 250 000 points | +1.0% | 8.7% | 0.98 |
| every point | +2.3% | 8.5% | 0.99 |
| one point per 10 mm voxel | +3.3% | 8.3% | 0.99 |
| one point per 20 mm voxel | +3.1% | 8.8% | 0.99 |
| one point per 40 mm voxel | −1.5% | 7.7% | 0.98 |

This was not always so. Before the fixes described in
[Build a QSM → How it works](../workflows/build-qsm.md#how-it-works), the bias
climbed from +8% at 30 000 points to +54% at 20 mm voxels: a denser cloud let
more thin branches be "measured" at the scanner's noise level, with radii far
too large. A second fix, a bound on each branch's radius from the wood it
grows from, removed the larch error (+60% → +10% at full density), where
unresolved spur shoots and twigs inflated thin branches.

A third fix, in December 2026, made each cylinder keep the skeleton's
endpoints (see [Build a QSM → How it works](../workflows/build-qsm.md#how-it-works)).
Cylinders had been tilted off their branch and shortened, most of all the
thick ones, so total length read short and so did volume. With true lengths
the bias moved up by 2 points at the app default and by 6 at full density,
and the remaining radius overestimate on dense input shows: larch reads
+18% at full density and up to +21% at 10–20 mm voxels (it was +10%). Ash
and beech stay between −3% and +8% at every density, Scots pine between −14%
and +3%.

!!! note "How the settings were chosen"
    The thresholds of both fixes were chosen on the synthetic trees below and
    only then run on these harvested trees, once each. Two disclosures: the
    synthetic trees rarely show the twig halos that inflate larch branches, so
    the larch result is out of sample but its mechanism was barely present
    where the bound was tuned; and while developing the bound one rejected
    early variant was tried on a single larch tree before the rule was frozen.

### Trunk diameter

Diameter at 1.3 m on the reconstructed trunk against the tape-measured DBH:
**−3.3%** median, **3.9%** mean absolute error at the app default, stable across
input densities. TreeQSM's own DBH on the same trees: −3.1% / 3.8%.

## Speed, and other QSM tools

The same 65 harvested trees were reconstructed by three other open tools on
the same computer (Apple M2 Pro, 16 GB), one tree and one tool at a time,
single-threaded, from the same clouds at full resolution:
[TreeQSM](https://github.com/InverseTampere/TreeQSM) v2.4.1 (MATLAB),
[AdTree](https://github.com/tudelft3d/AdTree) and
[raycloudtools](https://github.com/csiro-robotics/raycloudtools) (both C++).

| Tool | Time per tree (median) | All 65 trees | Bias | Mean abs. error | Concordance |
|---|---|---|---|---|---|
| **Phytograph** (app default, 60 000 points) | 4.8 s | 5.2 min | −4.0% | **7.1%** | **0.98** |
| **Phytograph** (every point) | 15.7 s | 20.5 min | +2.3% | 8.5% | **0.99** |
| raycloudtools | **1.0 s** | 1.3 min | −9.6% | 11.4% | 0.95 |
| AdTree | 4.4 s | 5.9 min | +156% | 178% | 0.10 |
| TreeQSM, one run | 61.8 s | 89 min | (see below) | | |
| TreeQSM, the authors' optimized models | — | — | +21.8% | 25.9% | 0.86 |

- **TreeQSM** takes about 4.6 times as long per run as Phytograph at the same
  input, and it needs its parameters optimized for each tree: the published
  models of these trees took 70 runs each, about 72 minutes per tree here.
  Phytograph runs once, with no parameters to tune. (Its accuracy row uses the
  authors' published models; a single run of the current TreeQSM version with
  the same parameters read about 30% higher.)
- **raycloudtools** is the fastest tool and the closest in accuracy on ash
  and beech, but weaker on larch (−26%) and pine (−18%). It is faster mainly
  because it does not fit branch radii to the points: each branch's radius
  comes from a tree-wide taper and an area-preserving split rule (its own
  documentation says so), while Phytograph fits every cylinder to its own
  points (about two-thirds of Phytograph's time) and resolves about 5–10 times
  as many cylinders. raycloudtools is also compiled C++, where Phytograph's
  fitting loop is Python.
- **AdTree** is bimodal: a quarter of the trees are within 18%, but on half
  its trunk is up to three times too thick its whole height, so volume is not
  reliable.

What each tool hands back also differs. Phytograph returns continuous shoots
with a rank (trunk, scaffolds, secondaries). raycloudtools returns a chain of
short cylinders with parent links and no branch grouping or rank; AdTree
returns a skeleton graph without branch identities and a branch mesh in
thousands of unjoined pieces; TreeQSM returns cylinders with branch order but
no codominant-fork handling.

## Synthetic trees

### Data

Thirteen leaf-off orchard and ornamental trees grown with the Helios plant
library at fixed seeds: almond (3, 6 and 10 years), apple (3, 6), walnut (3,
6), olive (3, 6), pistachio (3, 6) and eastern redbud (3, 10). They are
2.2–7.6 m tall with trunk radii of 14–108 mm, and the exact cylinder of every
internode is known. Each tree was ray-traced by the Helios LiDAR simulator from
four positions with a RIEGL-like beam (7 mm exit diameter, 0.35 mrad
divergence) at three settings:

| Scan | Angular step | Range noise |
|---|---|---|
| fine | 0.04° | 5 mm |
| coarse | 0.08° | 5 mm |
| fine, noisy | 0.04° | 15 mm |

These young trees hold 67% of their wood in branches under 5 cm, so they are a
harder test of fine-branch radii than mature forest trees.

### Results

Total woody volume against the exact truth, at the default 4.23 mm twig
radius. Each cell gives the error of the 13 trees' summed volume, then the
median tree's error, then the mean absolute error per tree:

| Scan | 30k pts | 60k (app) | 120k | every point | 10 mm voxels | 20 mm voxels |
|---|---|---|---|---|---|---|
| fine | −7% / +27% (54%) | +5% / +37% (65%) | +12% / +38% (64%) | +22% / +42% (66%) | +20% / +20% (60%) | +24% / +55% (76%) |
| coarse | −7% / +33% (55%) | 0% / +27% (59%) | +7% / +42% (60%) | +14% / +42% (62%) | +15% / +46% (61%) | +15% / +50% (71%) |
| fine, noisy | +10% / +29% (77%) | +21% / +42% (84%) | +16% / +39% (73%) | +11% / +26% (71%) | +11% / +20% (102%) | +51% / +120% (183%) |

The summed volume is dominated by the two largest trees (a 10-year almond
and a 6-year walnut, 60% of the total wood), so it reads close to the truth
while a typical tree reads 27–42% high. Most of that is the twig radius: these
trees' true twig radii are 1.5–4 mm, and every twig the scan resolves gets at
least the 4.23 mm default. With each tree's own twig radius, the median tree
reads −11% to +5% at 60 000 points and −5% to +2% with every point, and the
mean absolute error per tree drops to 15–22% on the clean scans (see
[Build a QSM](../workflows/build-qsm.md), step 3).

Stem diameter is within ±2% at 5 mm noise (but +32% at 15 mm noise, where
the noise rivals the trunk radius of these young trees). Fine branches
(1–2 cm diameter) are still overestimated, by roughly a factor of two to
three in volume, while wood under 1 cm and 2–5 cm branches are
underestimated; the errors partly cancel in the total.

Branch length is right where the branches were resolved: along spans matched
to one true branch (measured on the two walnuts), the reconstructed length is
within 1% of the truth. The
whole tree still reads 9–19% short at the app default and every point (median
over the 13 trees), because the finest twigs are not resolved.

## Known limitations

- **Larch at full density** is still +10%, mostly wood under 2 cm (at the
  app default it is −4%).
- **Scots pine** reads 7–13% low; part of that may be the reference, since
  the pines were scanned and possibly weighed with needles.
- **Scaffold count** used to depend on density (median 23 rank-1 shoots at
  30 000 points, 46 with every point, on the harvested trees), because a
  denser scan resolves more small shoots on the trunk. It now counts only
  structural rank-1 shoots (at least 1% of the tree's branch length), which
  gives the same median (13–14) at every density and, on the synthetic
  trees, a mean error of about one scaffold against the truth.
- **Fine-branch radii** are modeled, not measured: below the scanner's
  resolution a branch's radius comes from the taper through the measured
  cylinders down to the **twig radius**, so that setting matters on trees
  with much fine wood. On the synthetic trees, entering each species' true
  twig radius (1.5–4 mm) instead of the 4.23 mm default moved total volume by
  about −20 to −25 points (measured before the branch-radius bound was added). The default happens to suit the harvested forest trees;
  for small orchard trees, check the volume against the twig radius you use.

## Reproducing

Everything above is produced by the scripts in
`backend-api/research/qsm_benchmark/` (`run_demol.py`, `analyze_demol.py`,
`rtwig_demol.R`, `make_helios_trees.py`, `run_helios.py`,
`summarize_helios.py`); its `README.md` lists the download and run commands
and records every result table. The scored tables are in its `results/`
folder.
