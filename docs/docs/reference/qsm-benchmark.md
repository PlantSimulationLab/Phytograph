# QSM benchmark

How accurate is a Phytograph [QSM](../concepts/qsm.md)? This page reports two
tests: **destructively harvested trees**, which give real woody volume, and
**synthetic trees with exact ground truth**, which give every branch's true
radius, length and rank. Both are run with the same code the app uses, at the
defaults you get when you click **Build QSM**.

!!! summary "In short"
    - On 65 harvested trees, total woody volume is within **−4.2%** of harvest
      on average (mean absolute error 9.7%, concordance 0.96) at the app's
      default input, against +21.8% for the published TreeQSM models of the
      same trees and −11.7% for TreeQSM corrected with rTwig.
    - The answer does not depend much on how dense the input cloud is: the bias
      stays between −7% and +10% from 30 000 points to every point.
    - Trunk diameter at breast height is 3% low on average (4% mean absolute
      error), the same as TreeQSM.
    - Larch, with its dense whorls, is the weak case (+17%), and very noisy
      scans of thin trees (range noise comparable to the trunk radius) are
      outside what any cylinder fit can resolve.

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
| **Phytograph** | **−4.2%** | **9.7%** | **15.8%** | **0.94** | **0.96** |
| TreeQSM | +21.8% | 25.9% | 35.1% | 0.85 | 0.86 |
| TreeQSM + rTwig | −11.7% | 10.8% | 21.6% | 0.92 | 0.92 |

By species (bias, Phytograph / TreeQSM / TreeQSM + rTwig):

| Species | Phytograph | TreeQSM | TreeQSM + rTwig |
|---|---|---|---|
| Ash | −0.8% | +35.3% | −0.1% |
| Beech | −2.2% | +20.8% | −3.0% |
| Larch | +17.5% | +111.0% | −9.7% |
| Scots pine A | −12.6% | +3.2% | −20.5% |
| Scots pine B | −5.9% | +10.9% | −19.1% |

### Input density

A QSM should describe the tree, not the scan. The same trees were rebuilt
from the same clouds thinned to different densities:

| Input | Bias | Mean abs. error | CCC |
|---|---|---|---|
| 30 000 points | −6.5% | 8.3% | 0.96 |
| 60 000 points (app) | −4.2% | 9.7% | 0.96 |
| 120 000 points | −1.9% | 8.1% | 0.98 |
| 250 000 points | +2.1% | 10.9% | 0.98 |
| every point | +5.9% | 14.3% | 0.95 |
| one point per 10 mm voxel | +9.5% | 15.7% | 0.92 |
| one point per 20 mm voxel | +8.4% | 12.8% | 0.95 |
| one point per 40 mm voxel | +2.3% | 10.3% | 0.97 |

This was not always so. Before the fix described in
[Build a QSM → Radius correction](../workflows/build-qsm.md#how-it-works),
the bias climbed from +8% at 30 000 points to +54% at 20 mm voxels: a denser
cloud let more thin branches be "measured" at the scanner's noise level, with
radii far too large. The thresholds of the fix were chosen on the synthetic
trees below and only then run, once, on these harvested trees.

### Trunk diameter

Diameter at 1.3 m on the reconstructed trunk against the tape-measured DBH:
**−3.3%** median, **3.9%** mean absolute error at the app default, stable across
input densities. TreeQSM's own DBH on the same trees: −3.1% / 3.8%.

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

Total woody volume against the exact truth (all 13 trees):

| Scan | 30k pts | 60k (app) | 120k | every point | 10 mm voxels | 20 mm voxels |
|---|---|---|---|---|---|---|
| fine | −4% | +5% | +11% | +23% | +37% | +53% |
| coarse | −2% | −2% | +12% | +14% | +29% | +36% |
| fine, noisy | +167% | +103% | +192% | +57% | +190% | +182% |

Stem diameter is within ±4% at 5 mm noise. Fine branches (1–2 cm diameter)
are still overestimated, by roughly a factor of two to three in volume, and
wood under 1 cm is partly missed; the two partly cancel in the total.

With 15 mm range noise on trunks only 15–48 mm in radius, no cylinder fit can
recover the radius, and volume is overestimated several-fold on the smallest
trees. Keep range noise well below the radius of the wood you want to measure.

## Known limitations

- **Larch** (+17.5%, CCC 0.31): dense branch whorls along the stem are partly
  absorbed into the trunk axis. Under investigation.
- **Scaffold count still depends on density** (median 23 at 30 000 points to
  46 with every point on the harvested trees): a denser cloud resolves more
  side branches, and some of them pass the size floors for a scaffold.
- **Fine-branch radii** are modeled, not measured: below the scanner's
  resolution a branch's radius comes from the taper through the measured
  cylinders down to the **twig radius**, so that setting matters on trees
  with much fine wood. On the synthetic trees, entering each species' true
  twig radius (1.5–4 mm) instead of the 4.23 mm default moved total volume by
  about −20 to −25 points (fine scan: +5% → −20% at 60 000 points, +23% → −5%
  with every point). The default happens to suit the harvested forest trees;
  for small orchard trees, check the volume against the twig radius you use.

## Reproducing

Everything above is produced by the scripts in
`backend-api/research/qsm_benchmark/` (`run_demol.py`, `analyze_demol.py`,
`rtwig_demol.R`, `make_helios_trees.py`, `run_helios.py`,
`summarize_helios.py`); its `README.md` lists the download and run commands
and records every result table. The scored tables are in its `results/`
folder.
