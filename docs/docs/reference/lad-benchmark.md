# LAD benchmark

How accurate is Phytograph's [leaf area density](../concepts/leaf-area-density.md)?
This page compares it with exact ground truth on synthetic canopies, alongside
**AMAPVox** and **VoxLAD_RT** run on identical inputs. A synthetic canopy is the only
kind whose leaf area is known in every voxel, which is what a voxel method has to be
judged against.

!!! summary "In short"
    - Given the same leaf angle distribution and the same beams, Phytograph, AMAPVox
      and VoxLAD_RT agree with each other to within about one percentage point on
      every four-position single-return scan at 0.5 m voxels. At 0.25 m Phytograph
      reads dense voxels low (a cap in its Helios inversion, below); at 1 m VoxLAD_RT
      reads the plants higher than the other two.
    - On randomly placed leaves, the setting the method assumes, all three recover the
      true leaf area within 1–3% from four positions, and nearly as well from one.
    - On Helios plants all three read **15–42% low** at 0.5 m voxels, because leaves
      clump on shoots inside a voxel. The error grows with voxel size.
    - Multi-return scans read **high** for every tool, +44% to +56% on the leaf boxes
      with a VZ-400-class beam, more with a wider one. The scenes have nothing behind
      the canopy, so the part of a pulse that slips past a leaf edge never returns
      and a grazed pulse counts as fully intercepted. This reproduces Kent & Bailey's
      (2024) result for a voxel with nothing behind it; a ground or neighboring
      canopy behind the leaves shrinks it.
    - The leaf angle distribution matters more than the choice of tool: assuming
      spherical leaves on a planophile canopy reads ~43% low.
    - Phytograph's triangulated G(θ) used to be a per-beam average that reads high,
      so LAD came out 19–42% lower than with the true leaf angles on six of seven
      scenes. It is now computed from the mesh's leaf angle distribution: on the
      held-out test scenes a typical voxel's G is off by 12%, against 35%. Flat-leaved
      canopies scanned from the side still read high.
    - AMAPVox 2.4.2's R step evaluates G(θ) at the wrong angle for non-spherical leaf
      angle distributions, a units defect found here. Corrected, it agrees with the
      others.

## What was tested

### Scenes and truth

Each scene is a set of triangles. The truth is computed from the very triangles that
are ray-traced: one-sided leaf area of every leaf triangle clipped to every voxel, so
the reference is exact, not estimated.

| Scene | What it is |
|---|---|
| Spherical box | 5 cm square leaves placed at random in a 2 × 2 × 2 m box, LAD 1.5, random leaf angles |
| Planophile box | the same with mostly horizontal leaves |
| Asymmetric | two off-center blocks of different density, to catch axis and offset errors |
| Almond, olive, walnut | Helios PlantArchitecture trees, leaves kept, wood removed |
| Row | three Helios pistachios 2.5 m apart, crowns touching |
| Almond with wood | the almond with its trunk and branches, for the leaf/wood split |

The scenes were ray-traced with the Helios synthetic scanner from four positions around
each grid. Each scan configuration below changes one thing from the four-position
baseline (0.1° step, exact single ray):

| Scan | What changes |
|---|---|
| One position | a single scanner, so the canopy occludes itself |
| Coarse | 0.2° step |
| Noise | 1 cm range noise |
| Multi-return | a 7 mm, 0.35 mrad beam (VZ-400 class; Helios reads the divergence as a half-angle, so the footprint is about 8% wider than a VZ-400's at 4–6 m), 100 sub-rays, up to 5 returns per pulse |
| Wide beam | the same beam at 3 mrad |

Voxels are 0.5 m unless stated (also 0.25 m and 1 m on the baseline scan).

### Identical inputs

Every tool reads input derived from one table of beams per scan: each pulse of the
scan grid, its origin, its returns or the fact that it returned nothing. The two other
tools get that table in their own formats: AMAPVox as its text shot file, VoxLAD_RT as
the binary stream its RIEGL reader writes. Where a tool cannot use something, it is
said, not hidden:

- VoxLAD_RT uses the **first return** of each pulse only (its reader keeps nothing
  else).
- AMAPVox has **no leaf/wood split**, so it is left out of the wood comparison.

All three tools receive the **same leaf angle distribution**: a two-parameter beta
fitted to each scene's true leaf angles. That isolates the inversion; the leaf angle
question is treated separately below.

### Protocol

The benchmark mirrors the [QSM benchmark](qsm-benchmark.md):

- **No tuning on the test data.** Every setting was fixed on a development set of
  scenes grown from a different random seed. The protocol was committed before the
  test scenes existed; the test set was run once.
- **Tool settings.** Each external tool was run with its own documented defaults:
  - AMAPVox 2.4.2: the Java voxelizer headless, then the R package's
    `plantAreaDensity()` with the bias-corrected estimator.
  - VoxLAD_RT V1: its MATLAB ray tracing and LAD statistics, File 11 and File 12 of
    its user guide.
- **Scoring.** Every output was mapped onto the truth grid by voxel center.

The scripts, the frozen protocol and every result table are in
`backend-api/research/lad_benchmark/` in the repository.

## Results

### Same leaf angles, same beams

Error in total leaf area, median over scenes:

| Scan | Boxes: Phytograph | AMAPVox | VoxLAD_RT | Plants: Phytograph | AMAPVox | VoxLAD_RT |
|---|---|---|---|---|---|---|
| Baseline | −1.6% | −1.7% | −1.1% | −23.8% | −23.6% | −23.1% |
| One position | −1.9% | −1.4% | −1.0% | −26.1% | −22.5% | −21.3% |
| Coarse | −1.7% | −1.8% | −1.2% | −23.2% | −23.3% | −22.9% |
| Noise | −1.6% | −1.7% | −1.2% | −23.9% | −23.6% | −23.1% |
| Multi-return | +52% | +44% | +56% | +6% | −2% | +11% |
| Wide beam | +149% | +167% | +292% | +66% | +58% | +135% |

By plant, baseline scan:

| Plant | Phytograph | AMAPVox | VoxLAD_RT |
|---|---|---|---|
| Olive | −14.9% | −15.5% | −15.1% |
| Almond | −20.9% | −20.2% | −19.6% |
| Walnut | −26.8% | −26.9% | −26.6% |
| Row | −41.6% | −40.3% | −39.1% |

Voxel by voxel the agreement with truth is close: R² of 1.0 on the boxes and 0.6–1.0
on the plants. The tools part ways in four places:

- **The single position.** Phytograph leaves out the voxels its occlusion screen flags.
- **Multiple returns.** With the 0.35 mrad beam the two first-return estimates agree
  (spherical box: Phytograph given first returns +55%, VoxLAD_RT +56%); Phytograph's
  equal weighting reads +47% and AMAPVox +37%. With the 3 mrad beam the voxels are
  nearly opaque and the spread is mostly how each inversion handles that: VoxLAD_RT's
  estimate has no density cap (+292%), while Phytograph's equal weighting counts
  later leaf echoes inside the box as transmission (+149%).
- **Fine voxels.** At 0.25 m the plants read −20% (Phytograph), −21% (AMAPVox) and
  −13% (VoxLAD_RT). AMAPVox's default caps plant area density at 5 m²/m³; lifting the
  cap gives −15% to −26% by plant, close to VoxLAD_RT. Phytograph has a cap of its own,
  below.
- **Coarse voxels.** At 1 m VoxLAD_RT reads the plants −31%, against −37% for the other
  two.

**Known limitation: dense voxels are capped.** When a voxel's solution exceeds a leaf area
density of 5, the Helios inversion Phytograph uses replaces it with a linear
approximation, (1 − P)/(path × G). That approximation reads far low when little light
gets through. On the shuffled almond (below) at 0.25 m it applied to voxels holding 23%
of the leaf area, which read 77% of their true value. Phytograph's total was −8.5%,
against −1.1% for VoxLAD_RT and −2.9% for AMAPVox without its cap. It matters only for
fine voxels in dense foliage.

### Why plants read low: clumping

Beer's law assumes the foliage inside a voxel is scattered at random. On a plant it is
not: leaves sit on shoots, shading one another, so less light is intercepted than the
same leaf area spread evenly would intercept, and the inversion reads low. Every tool
does this, and it grows with voxel size (plants: −20% at 0.25 m, −24% at 0.5 m, −37% at
1 m for Phytograph).

To check that it is clumping and not the method, the same plants were rebuilt with every
leaf moved to a random position inside its own 0.25 m cell, keeping its angle and the
leaf area per cell. At 0.5 m the error halves (almond −21% to −11%, olive −15% to −6%)
in all three tools; what remains is the unevenness between the 0.25 m cells inside each
0.5 m voxel. At 0.25 m voxels, where the shuffle removed the clumping completely,
VoxLAD_RT reads the shuffled almond −1% and AMAPVox without its cap −3%. Phytograph reads
−8.5%, the cap above.

**Practical consequence:** on real plants, voxel LAD is a lower bound whose bias depends
on how clumped the foliage is at the voxel scale. Prefer the finest voxel your beam
density supports, and compare canopies scanned and voxelized the same way.

### Multi-return scans read high

The multi-return scans were recorded as a real instrument records them: nothing for
the part of a pulse that slipped past a leaf edge. The scenes have nothing behind the
canopy, so that energy never comes back as an echo, and a pulse that grazed a leaf counts
as fully intercepted. Every leaf is in effect enlarged by the beam footprint. Every tool
reads high, more so with a wider beam, and taking only the first return (VoxLAD_RT, or
Phytograph given first returns only) reads the same or higher.

This is Kent and Bailey's ([2024](https://doi.org/10.1016/j.rse.2024.114229)) result for
a voxel with nothing behind it. There, every method that cannot see the escaped energy
read LAD high by roughly 280% times the ratio of footprint diameter to leaf size. Here
that ratio, in their definition (exit diameter plus divergence times range, over leaf
width), is about 0.18, which predicts about +50%. The size of the bias also follows
from geometry alone: grow each leaf's outline, as seen from each scanner, by the
footprint radius, and the area it presents to the beam rises by +55% on the spherical
box and +87% on the planophile box. The first-return results read +56% and +85% on the
development scenes. The planophile box reads higher because leaves seen obliquely keep
their outline while their projected area shrinks.

**It depends on what lies behind the canopy.** After the test run, the spherical box of
the development set was scanned again with the same beam, recorded the same way, with
surfaces added behind it. This is not part of the frozen protocol.

| Behind the box | Pulses touching leaves that also echo from behind | Equal weighting | First returns |
|---|---|---|---|
| nothing (as benchmarked) | 0% | +48% | +56% |
| a ground plane | 6% | +39% | +56% |
| ground and 5 m walls 12 m out | 26% | +17% | +56% |
| every pulse (Helios' partial-miss rows kept as far returns) | all | +2% | — |

With the 3 mrad beam, ground and walls gave +98%. Keeping every return instead of the
nearest five gave +31%: five closely spaced leaf echoes had filled the cap before the
wall's echo arrived.

So on real data, voxels whose beams exit to the sky read high by about this much, and
voxels in front of ground or other canopy much less. First returns never help: with a
background they read far higher than equal weighting, since they ignore the echo that
carries the transmitted energy. See
[multi-return scans read high where nothing lies behind the canopy](../concepts/leaf-area-density.md#multi-return-scans-read-high-where-nothing-lies-behind-the-canopy).

The synthetic multi-return scans also make more returns than a terrestrial instrument
does. With returns resolved 2 cm apart, 45–64% of pulses touching the canopy carried two
or more returns, up to the cap of five. In RIEGL scans of an olive hedgerow (five
positions) and a vineyard (three), 4–17% of pulses whose first return was 2–12 m away
carried two or more, almost never more than three, and fewer than one in a hundred
consecutive returns of a pulse were closer than 0.5 m.

### Leaf angles matter more than the tool

The inversion divides by G(θ), the leaf projection coefficient, so an error in G is an
error in LAD of the opposite sign. Baseline scan, 0.5 m:

| Scene | True leaf angles | Spherical assumed | Triangulated G, leaf angle distribution (default) | Triangulated G, per-beam average (former default) |
|---|---|---|---|---|
| Spherical box | −1.6% | −1.6% | −7.3% | −20.8% |
| Planophile box | −1.3% | −42.5% | −29.6% | −42.4% |
| Almond | −20.9% | −43.8% | −36.1% | −45.2% |
| Olive | −14.9% | −22.2% | −26.5% | −7.7% |
| Walnut | −26.8% | −25.0% | −29.8% | −42.4% |
| Row | −41.6% | −43.7% | −46.0% | −54.0% |

AMAPVox and VoxLAD_RT do not estimate G; they need a distribution from you, and with
the spherical one they read exactly as Phytograph does in the middle column.

### Triangulated G from the leaf angle distribution

**Why the per-beam average read high.** Phytograph estimates G per voxel from a
triangulation of the scan. The former method averaged each triangle's orientation against
its own scan's beam. A leaf seen nearly edge-on is sampled too sparsely to be
triangulated, so the mesh over-represents leaves seen face on, and that average read
high:
- +24% on the spherical box;
- +73% on the planophile box;
- +27–47% on the trees.

A finer scan did not cure it, because the automatic Lmax shrinks with the point spacing.

**What the default does now.** The triangulation still recovers each leaf's
*inclination* well, which is what Murithi et al. ([2025](https://doi.org/10.1111/nph.70379)) found across synthetic and real
trees. G is therefore computed from each voxel's leaf inclination distribution:
- triangles that bridge gaps between leaves are dropped;
- the projection kernel is evaluated for the beams that reach the voxel.

The method was chosen on the development scenes and run once on the held-out test scenes
(50 scene and scan combinations, 0.5 m voxels):

| G error, median over the 50 combinations | Leaf angle distribution | Per-beam average | True leaf angles |
|---|---|---|---|
| a voxel's absolute error (median over voxels) | 12.4% | 34.6% | 5.6% |
| bias (leaf-area-weighted median of the signed error) | 11.4% | 33.1% | 0.5% |

The true-angle column is not zero on the first row because a single voxel's G depends on
the few leaves in it.

**Where it is worse than the per-beam average** (6 of the 50 combinations):
- the olive, whose leaves are much fuller on one face than the other;
- 1 cm range noise on flat-leaved canopies;
- the almond at half resolution.

**Flat-leaved canopies seen from the side still read high**: the planophile box +37% to
+64%, against +57% to +87% with the per-beam average. From near-horizontal beams,
near-horizontal leaves are edge-on and never triangulated. Scanning from beneath or
above recovers them: on a development scene scanned from under the canopy, G was within
3%. Prescribe the distribution when you know it
([Override G(θ)](../workflows/estimate-leaf-area-density.md#override-g-directly)).

**Total LAD.** The more accurate G moves single-return LAD toward the true-angle result
(median error 29% against 35%). On multi-return scans the per-beam average's high G had
partly cancelled the multi-return overestimate described above, so with the accurate G
that overestimate shows (median 35% against 24%).

The test numbers are from the method as frozen before the run. Since then, each voxel's G
averages only the scanners with returns in that voxel (on the 59 development cases this
moved no result by more than 0.07 points).

**Prescribed G was one value per grid (fixed since).** In the test run, a prescribed
distribution gave one G, averaged over the beams' returns, for every voxel. AMAPVox and
VoxLAD_RT use each voxel's own beam angle. Totals agreed, but on a strongly non-spherical
canopy Phytograph's vertical profile was off by up to ±10% per layer (planophile box), where
the others stayed within ±2%. That G also shifted with what lay behind the canopy: a ground
plane moved the box from −0.5% to −8.8%. Phytograph now resolves a prescribed distribution
per voxel. On the dev split, the box reads −0.3% with every layer within ±2%, with or
without ground. The frozen results above are from the one-G version.

### Phytograph's own pieces

| Piece | What the benchmark shows |
|---|---|
| Misses rebuilt by **Backfill Misses** from timestamps | identical to recorded misses (to 0.1%) on every scan |
| **Leaf/wood split** (almond with wood) | leaf area −23.4% with the split, close to the −20.9% the same almond reads without its wood; without the split −13.3%, the wood counted as leaf. Wood area 3.5 m² against 4.3 m² true (−19%) |
| **Cropped clouds** (middle tree of the row, neighbors touching) | a tree cropped before import, then backfilled, reads 4–5 points lower than the uncropped scan (−45.1% vs −40.9% single-return, −32.2% vs −27.3% multi-return). The gap is no smaller with multiple returns, so this test does not isolate the return-number inference |
| **Occlusion screen** | flags almost nothing from four positions; from one position, 2–13 voxels per plant, holding up to 7% of the leaf area. Too few to show which way they are biased |
| **Kriging fill** | filled only those voxels, with errors from −75% to +155%: no conclusion from this test |
| **Per-voxel 95% intervals** | cover the truth in about half the voxels, not 95% |
| **Group 95% interval** | ±1–1.5% wide; covers the truth in 5 of 18 single-return box runs and none of 33 plant runs. It measures sampling error, not clumping or recording bias, which dominate here |

### AMAPVox angle units

AMAPVox's voxel file stores each voxel's mean beam angle in degrees, and the R package's
`plantAreaDensity()` passes it to `computeG()`, which expects radians. For any leaf angle
distribution except spherical, G is evaluated at the wrong angle. As shipped, AMAPVox
read the planophile box −34.6% and the almond −46.9%. With the angle converted it read
−1.1% and −20.2%, in line with the other tools. The corrected run is the one reported
above.

## Speed

Each tool was run on the same seven four-position scans (1.4–1.9 million pulses each),
single-threaded, one at a time, on one computer (Apple M1 Max; MATLAB R2023a is an Intel build
running under Rosetta), 0.5 m voxels. Times are
medians and include reading the input:

| Tool | Time per scene | Of which runtime start-up |
|---|---|---|
| Phytograph, prescribed G(θ) | 2.6 s | — (in-process; backend import 1.7 s once) |
| Phytograph, triangulated G(θ) (leaf angle distribution; former per-beam average 3.5 s) | 3.6 s | — |
| AMAPVox (Java voxelization + R) | 6.8 s | ~3.8 s (JVM 0.3 s, R 3.5 s) |
| VoxLAD_RT (MATLAB ray tracing + statistics) | 130 s | ~23 s (two MATLAB starts) |

VoxLAD_RT's ray tracing walks one pulse at a time in interpreted MATLAB, about 10 000
pulses per second here; AMAPVox and Phytograph trace in compiled code.

## Caveats

- **Synthetic scenes.** No wind, no ground, exact positions, an idealized detector (any
  sub-ray that hits makes a return, so at 100 sub-rays the faintest return is 1% of the
  pulse). The benchmark measures the inversions, not the instruments. Real canopies add
  every one of those. Having no ground matters most for multi-return scans (above).
- **The plants are Helios models**, with leaves taken as their full outline (without
  the texture's transparency). They are clumped the way Helios grows them, which may not
  match a given real species.
- **Same leaf angles for all tools** is a choice that isolates the inversion. It
  deliberately does not reward a tool for estimating G well; the leaf-angle section
  above covers that.
- **External tools as documented, with three disclosed conversions:**
  - AMAPVox's angle-units correction, reported both ways.
  - VoxLAD_RT is given only the pulses that enter the grid. Its protocol puts the
    scanners inside the plot; here they stand outside.
  - VoxLAD_RT's site-calibrated occlusion and clumping corrections (its File 13) were
    not applied, since they are calibrated to its authors' forest plots.
- **Three Phytograph limitations** were found here. One prescribed G per grid has since
  been fixed. Triangulated G and the dense-voxel cap are open. See the repository's
  benchmark README for the evidence.
