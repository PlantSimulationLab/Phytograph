# QSM benchmark

How accurate is a Phytograph [QSM](../concepts/qsm.md)? This page reports two
tests: **destructively harvested trees**, which give real woody volume, and
**synthetic trees with exact ground truth**, which give every branch's true
radius, length and rank. Both are run with the same code the app uses, at the
defaults you get when you click **Build QSM**.

!!! summary "In short"
    - On 65 harvested trees, total woody volume is within **−9.0%** of harvest
      on average (mean absolute error 8.4%, concordance 0.96) at the app's
      default settings, and −8.2% with each tree's genus twig radius set, against +21.8% for the published TreeQSM models of the
      same trees and −11.7% for TreeQSM corrected with rTwig.
    - The answer depends only moderately on how dense the input cloud is: the
      bias stays between −9.9% and −4.3% from 30 000 points to every point.
    - On small synthetic orchard trees, a typical tree reads 19–20% low at
      60 000 points and 6–10% low with every point (5 mm range noise).
    - Trunk diameter at breast height is 3% low on average (4% mean absolute
      error), the same as TreeQSM.
    - Scots pine reads 9–16% low, possibly partly because the pines were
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
| **Phytograph** | this release, Build QSM defaults (twig radius 1.5 mm) |
| **Phytograph, genus set** | the same, with the twig radius picked by genus in the dialog (ash 2.24, beech 0.92, larch 0.59, pine 3.01 mm) |
| **TreeQSM** | the published, parameter-optimized TreeQSM v2.3 models (mean of the authors' repeated runs) |
| **TreeQSM + rTwig** | the same models with [rTwig](https://doi.org/10.1093/forestry/cpae046)'s twig correction, using rTwig's genus twig radii |

### Accuracy at the app default

The app thins a cloud to 60 000 points before building. Against harvested
total woody volume:

| Method | Bias | Mean abs. error | RMSE (rel.) | R² | Concordance (CCC) |
|---|---|---|---|---|---|
| **Phytograph** | −9.0% | 8.4% | 15.4% | **0.98** | 0.96 |
| **Phytograph, genus set** | **−8.2%** | **8.1%** | **14.4%** | **0.98** | **0.97** |
| TreeQSM | +21.8% | 25.9% | 35.1% | 0.85 | 0.86 |
| TreeQSM + rTwig | −11.7% | 10.8% | 21.6% | 0.92 | 0.92 |

By species (bias):

| Species | Phytograph | Phytograph, genus set | TreeQSM | TreeQSM + rTwig |
|---|---|---|---|---|
| Ash | −2.7% | −1.9% | +35.3% | −0.1% |
| Beech | −5.8% | −6.4% | +20.8% | −3.0% |
| Larch | −9.7% | −11.8% | +111.0% | −9.7% |
| Scots pine A | −16.3% | −14.3% | +3.2% | −20.5% |
| Scots pine B | −9.1% | −7.3% | +10.9% | −19.1% |

### Input density

A QSM should describe the tree, not the scan. The same trees were rebuilt
from the same clouds thinned to different densities:

| Input | Bias | Mean abs. error | CCC |
|---|---|---|---|
| 30 000 points | −9.9% | 9.1% | 0.95 |
| 60 000 points (app) | −9.0% | 8.4% | 0.96 |
| 120 000 points | −6.8% | 7.8% | 0.97 |
| 250 000 points | −5.6% | 7.8% | 0.98 |
| every point | −5.8% | 7.4% | 0.98 |
| one point per 10 mm voxel | −4.8% | 7.1% | 0.98 |
| one point per 20 mm voxel | −4.3% | 6.8% | 0.98 |
| one point per 40 mm voxel | −6.6% | 7.4% | 0.98 |

With the genus set, every point reads −4.5% (mean absolute error 7.1%).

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
thick ones, so total length read short and so did volume.

Last, the **default twig radius** went from 4.23 mm to 1.5 mm. Every twig the
scan resolves gets at least the twig radius, and 4.23 mm is Kentucky
coffeetree, the thickest in [rTwig](https://aidanmorales.github.io/rTwig/)'s
table; 1.5 mm is the average over its 37 tree genera. On these forest trees the
old value read closer at 60 000 points (−4.7%, mean absolute error 7.0%),
because twigs that were too thick made up for twigs the thinned cloud no longer
resolved. That balance held at one density only: with every point it read
+2.3% (8.5%), and larch +18%, against −5.8% (7.4%) and −11% now. The spread
over densities fell from 9.7 to 5.6 points.

!!! note "How the settings were chosen"
    The thresholds of both fixes were chosen on the synthetic trees below and
    only then run on these harvested trees, once each. Two disclosures: the
    synthetic trees rarely show the twig halos that inflate larch branches, so
    the larch result is out of sample but its mechanism was barely present
    where the bound was tuned; and while developing the bound one rejected
    early variant was tried on a single larch tree before the rule was frozen.
    The 1.5 mm twig radius comes from rTwig's measurements, not from either set
    of trees, but a sweep of twig radii (0.59–4.23 mm) had been looked at on
    seven of the harvested trees before it was chosen.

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
| **Phytograph** (app default, 60 000 points) | 4.8 s | 5.2 min | −8.6% | 8.5% | 0.96 |
| **Phytograph** (every point) | 15.7 s | 20.5 min | **−5.8%** | **7.4%** | **0.98** |
| raycloudtools | **1.0 s** | 1.3 min | −9.6% | 11.4% | 0.95 |
| AdTree | 4.4 s | 5.9 min | +156% | 178% | 0.10 |
| TreeQSM, one run | 61.8 s | 89 min | (see below) | | |
| TreeQSM, the authors' optimized models | — | — | +21.8% | 25.9% | 0.86 |

- **TreeQSM** takes about 4.6 times as long per run as Phytograph at the same
  input, and it needs its parameters optimized for each tree: the published
  models of these trees took 70 runs each, about 72 minutes per tree here.
  Phytograph runs once; the one thing to set is the twig radius. (Its accuracy row uses the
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

Total woody volume against the exact truth, at the default 1.5 mm twig
radius. Each cell gives the error of the 13 trees' summed volume, then the
median tree's error, then the mean absolute error per tree:

| Scan | 30k pts | 60k (app) | 120k | every point | 10 mm voxels | 20 mm voxels |
|---|---|---|---|---|---|---|
| fine | −34% / −24% (25%) | −26% / −20% (26%) | −19% / −11% (27%) | −13% / −6% (13%) | −5% / +1% (36%) | −16% / −11% (17%) |
| coarse | −35% / −17% (22%) | −28% / −19% (19%) | −24% / −12% (17%) | −18% / −10% (13%) | −18% / −9% (20%) | −23% / −14% (25%) |
| fine, noisy | −24% / −15% (40%) | −15% / −7% (57%) | −21% / −8% (42%) | +11% / 0% (74%) | +7% / +16% (124%) | +23% / +77% (158%) |

The summed volume is dominated by the two largest trees (a 10-year almond
and a 6-year walnut, 60% of the total wood), which hold the most wood that a
thinned cloud cannot resolve. At 60 000 points the trees read low for two
reasons: unresolved twigs, and a default twig radius under these trees' own
(1.5–4 mm). With each tree's own twig radius, the median tree reads −11% to
+5% at 60 000 points and −5% to +2% with every point.

The previous default, 4.23 mm, read a typical tree 27–42% high at 60 000 points
and every point, with a mean absolute error per tree of 59–66% on the fine and
coarse scans. On the noisy scan neither value is reliable on the smallest
trees.

Stem diameter is within 5% at 5 mm noise from 60 000 points up, but 6–45%
high at 15 mm noise, where the noise rivals the trunk radius of these young
trees. At 5 mm noise, wood under 1 cm and 2–5 cm branches are underestimated
(by 7–40% and 23–39% in volume from 60 000 points up); 1–2 cm branches are
within about 12%.

Branch length is right where the branches were resolved: along spans matched
to one true branch (measured on the two walnuts), the reconstructed length is
within 1% of the truth. The
whole tree still reads 9–19% short at the app default and every point (median
over the 13 trees), because the finest twigs are not resolved.

## Known limitations

- **Large, fine-branched trees at 60 000 points** read low, because the thinned
  cloud no longer resolves many of their twigs. The Python client can build
  from every point (`max_points=None`).
- **Scots pine** reads 9–16% low; part of that may be the reference, since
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
  with much fine wood. The default, 1.5 mm, is an average over tree genera:
  pick your tree's genus in the dialog, or measure its twigs.

## Reproducing

Everything above is produced by the scripts in
`backend-api/research/qsm_benchmark/` (`run_demol.py`, `analyze_demol.py`,
`rtwig_demol.R`, `make_helios_trees.py`, `run_helios.py`,
`summarize_helios.py`); its `README.md` lists the download and run commands
and records every result table. The scored tables are in its `results/`
folder.
