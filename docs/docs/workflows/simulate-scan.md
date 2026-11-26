# Simulate a LiDAR scan

Place a virtual scanner in the scene and synthesize the point cloud a
real TLS would produce. Use this to plan field campaigns, generate
ground-truth data, or run sensitivity studies. See
[Scans](../concepts/scans.md) for the concept — what you're placing
here is a scan with only parameters; the point data lands once you run
the simulation.

## Prerequisite

You need geometry in the scene to scan: typically a generated
[plant model](generate-plant.md) or an imported mesh.

## Place a scanner

1. Click **Add Scan** (radio icon in the toolbar) or the `+` in the
   Scans panel. The Add Scan popup opens.

2. **Label** — a name for this scan (e.g., `north-1`, `position-A`).
   The label appears on the scanner marker in the 3D view.

3. **Scanner model** — pick the instrument the scan represents. Choosing
   a specific model (RIEGL VZ-400i, VZ-1000 or VZ-2000i, RIEGL VZ-series
   for another V-Line scanner, Leica ScanStation P40, Leica BLK360 (G1),
   Leica BLK360 (G2), FARO Focus S350, Velodyne HDL-32E, RIEGL
   miniVUX-3UAV, or a Livox rosette — **Mid-40**, **Mid-70**, **Avia**)
   does two things:

    - **Marks the position with that instrument's shape**, drawn to its
      real-world size (a Velodyne puck is ~14 cm; a Leica P40 ~40 cm).
    - **Auto-fills the instrument-fixed parameters** — scan pattern,
      per-channel beam elevations (for spinning sensors), and the maximum
      angular sweep — from the manufacturer's datasheet. It also suggests a
      typical survey resolution (for example 3,333 × 6,000 on a RIEGL VZ-400i,
      about 20 million rays), unless you entered a resolution or it came from
      a file. Every auto-filled value stays editable, and for a quick test
      simulation you will usually want a much coarser grid.

    Picking a model also records that instrument's datasheet **return type and
    beam optics** on the scan. Those are kept as the instrument's identity —
    they travel with a Helios XML export — but they do **not** drive a
    simulation: the return type and beam optics a run uses are chosen in
    **Synthetic Scan Options**, once for the whole run.

    The RIEGL miniVUX-3UAV is the **single-channel** spinning case: one
    laser folded through a 45° rotating mirror that sweeps a flat 360°
    **plane** (not a tilted cone — that conical geometry is the separate
    miniVUX-1DL), modeled as a spinning multibeam with a single 0° beam
    elevation. Its datasheet pins the azimuth resolution (a 0.018°–0.36°
    step, so 1,000–20,000 points per revolution), so it presets a
    points-per-revolution starting value (~3,600 ≈ 0.1°). Like the
    Velodyne, it is a moving-platform
    sensor and so requires a trajectory.

    The three **Livox** models are non-repeating rosettes (Risley-prism
    sensors). Selecting one loads its verified rotating-prism stack (wedge
    angles, refractive indices, rotor rates) from the manufacturer /
    HELIOS++ reference values and switches the pattern to the **Livox
    rosette** — see the pattern tab below. All three share the Avia body
    marker.

    Leave it on **Generic / custom** for an unknown or hand-tuned
    scanner; the position is marked with a plain sphere and no values are
    changed.

4. **Scan pattern** — choose how the rays are laid out. The pattern
   determines which inputs the popup shows next:

    === "Raster"

        A uniform zenith × azimuth grid — the classic gimbal/dome sweep
        of a terrestrial laser scanner. You set both a vertical (zenith)
        and horizontal (azimuth) ray count and sweep. This is the
        default and matches most TLS instruments.

    === "Spinning multibeam"

        A rotating multi-channel sensor (Velodyne / Ouster / Hesai
        style). Each laser channel fires at a fixed elevation as the head
        spins, so instead of a zenith sweep you list the **beam elevation
        angles** directly (see step 4). The number of channels sets the
        vertical resolution.

        A spinning sensor rotates **continuously**, so it is a
        moving-platform pattern and **requires a trajectory** — the popup
        won't let you add a multibeam scan without one. See
        [Moving-platform scans](#moving-platform-drone-robot-tractor-scans)
        below; for a stationary capture, use a trajectory with two poses at
        the same position one revolution apart.

    === "Livox rosette"

        A Livox non-repeating rosette (Risley-prism sensor). A single beam
        is steered by a stack of rotating wedge prisms, tracing a dense
        non-repetitive pattern that fills a **circular** field of view. Pick
        a Livox model (Mid-40 / Mid-70 / Avia) to load its prism stack — the
        popup shows it read-only.

        Because the field of view is **emergent** from the prism optics,
        this pattern has **no zenith/azimuth sweep or point counts** (those
        fields are hidden). Like a spinning sensor, it rotates continuously
        and so **requires a trajectory**; for a stationary tripod capture,
        use a trajectory with **two identical poses** separated in time by
        the acquisition duration. The pulse count is `pulse rate × duration`,
        shown in the popup. See
        [Livox non-repeating rosette](../concepts/scans.md#livox-non-repeating-rosette-risley-prism)
        for the details and limitations (no triangulation / gap-fill / XML
        export).

5. **Origin** — (X, Y, Z) in meters of the scanner head. A typical TLS
   campaign places scanners 1.5–2 m above ground, 3–5 m from the
   plant.

    !!! tip "Nudge a placed scanner without reopening this dialog"

        Once the scan exists, select its marker in the 3D view (or its row
        in the **Scans** panel) and press <kbd>T</kbd> to slide it, or
        <kbd>R</kbd> to adjust its tilt — <kbd>X</kbd>/<kbd>Y</kbd>/<kbd>Z</kbd>
        constrain the axis, and you can type an exact amount. The keys write
        these very fields. See
        [Transform gestures → Scan positions](../reference/shortcuts.md#scan-positions).

6. **Scan size** and **angular sweep** — what you enter here depends on
   the pattern:

    === "Raster"

        - **Scan size** — **Zenith points** (rays vertically) and
          **Azimuth points** (rays horizontally). For reference: a Riegl
          VZ-400 at fine resolution is roughly 20,000 × 30,000 rays. For
          preview work, 500 × 1000 is fast and produces a usable cloud.
          The **use °/ray** toggle switches **both** fields to enter the
          **angular resolution** (degrees between rays) instead of a point
          count — handy for transcribing a datasheet that quotes a step
          width for the whole grid. Each axis is equivalent (points =
          its own sweep ÷ resolution) and both values auto-convert when you
          toggle.
        - **Angular sweep** — min and max angular positions of the sweep;
          the range is the difference between them, so asymmetric sweeps
          are supported:
            - **Zenith (θ) min / max** — vertical bounds in degrees
              (e.g. 30–130 from straight up; 0–180 for full vertical
              coverage)
            - **Azimuth (φ) min / max** — horizontal bounds (e.g. 0–360
              for a full pan)

    === "Spinning multibeam"

        - **Azimuth (per rev)** — number of azimuth steps in one full
          revolution (the angular resolution). A spinning sensor always
          rotates a full 360°, so there is **no azimuth min/max range** —
          just this per-revolution count. A **use °/ray** toggle lets you
          enter the step width in degrees instead (e.g. a Velodyne
          HDL-32E's ~0.2° at 10 Hz); over the full 360° revolution that
          converts to points = 360 ÷ resolution, and the value
          auto-converts when you toggle.
        - **Beam elevation angles** — a comma- or space-separated list of
          per-channel elevation angles, in **degrees above the horizon**
          (positive = above horizon, the convention on manufacturer spec
          sheets). For example `15, 10, 5, 0, -5, -10, -15, -20` is an
          8-channel sensor. The channel count sets the vertical
          resolution; there is no separate zenith point count or zenith
          sweep.
        - **Trajectory** — required (a spinning sensor is moving-only). The
          total pulses fired ≈ pulse rate × flight duration; how many
          revolutions result is derived from those. See
          [Moving-platform scans](#moving-platform-drone-robot-tractor-scans).
        - **Azimuth (φ) min / max** — horizontal bounds, as for raster.

7. **Scanner tilt** — residual lean of the scanner away from level, in
   degrees. Real terrestrial scanners are never perfectly plumb; a
   dual-axis inclinometer reports the lean as two angles:
    - **Roll** — applied first, about the scanner's lateral axis
    - **Pitch** — applied second, about its forward axis

    Leave both at `0` for a perfectly level scanner. Tilt is a property
    of the scan (it describes the instrument), so it's stored on the scan
    and editable later — useful even for documenting a real scan's pose.
    <kbd>R</kbd> <kbd>X</kbd> and <kbd>R</kbd> <kbd>Y</kbd> on a selected
    scan set roll and pitch directly in the 3D view.

8. **Scanner heading** — the initial azimuth the scanner faces in the
   horizontal plane, in degrees (`0` is the default heading; counter-clockwise
   positive). Like tilt, it's a property of the scan and editable later. The
   heading rotates both the scanner **marker** in the 3D view and the
   synthetic-scan **rays** — the simulated sweep is offset about the vertical
   axis so a partial-azimuth scan points where the marker faces. The field is
   stored and round-trips through XML (`<scanAzimuthOffset>`).

9. Click **Add Scan** to place the scanner. A marker — the selected
   instrument's shape, or a sphere for a generic scanner — appears in the
   3D view at the origin. To preview the scanner's angular coverage, enable
   **View → Show Scan Pattern Wireframes** — a faint shell (a partial sphere
   for a raster scan, beam cones for a spinning multibeam) shows what the
   sweep ranges cover. See [Scan pattern wireframes](../concepts/scans.md#scan-pattern-wireframes).

## Import scan positions from a real campaign

If you already have scanner positions from field data, import a Helios
scan XML any of three ways: click **Import from XML file** in the Add
Scan popup, choose **File → Import → Scan XML…** (or **Auto-detect…**),
or drag the `.xml` onto the viewport. All three run the same import.
This reads the same format the Helios scan simulator uses; one scan is
created per `<scan>` element, and any top-level `<grid>` blocks become
voxel-grid boxes.
A `<scanTilt>` tag (two numbers, `roll pitch` in degrees) populates the
scanner tilt; absent, the scan imports level. A `<scanAzimuthOffset>` tag
(a single number, degrees) populates the scanner heading; absent, the
scan imports at heading 0 — so XML written before this field existed
still loads.
A `<scanPattern>spinning_multibeam</scanPattern>` tag imports the scan as
a spinning-multibeam scan; its per-channel `<beamElevationAngles>` (a
space-separated list of elevation degrees above the horizon) and the
azimuth resolution populate the pattern's inputs. The azimuth count comes
from `<Nphi>`, `<size>`, or `<azimuthStep>` (degrees per firing step —
the form PyHelios writes for spinning scans, from which Phytograph
recovers the per-revolution count). Without a `<scanPattern>` tag the
scan imports as a raster scan, as before. Scans exported from Phytograph
round-trip: a multibeam scan you save as Helios XML re-imports as a
multibeam scan.
If a `<scan>` carries a `<filename>` tag and that file is on disk
alongside the XML (or in the current working directory), Phytograph
auto-loads the point data and attaches it to the new scan. Otherwise
you can attach it later from the row's paperclip button.

## Moving-platform (drone / robot / tractor) scans

A static scanner fires from one fixed position. To simulate a **moving
platform**, attach a *trajectory* to the scan. In the Add Scan popup you can
either:

- **Import trajectory file…** — pick a CSV/text file of poses, or a binary
  Applanix **SBET** (`.sbet` / `.out`) — see
  [Scans → Moving-platform scans](../concepts/scans.md#moving-platform-scans)
  and [File formats → Platform trajectory files](../reference/file-formats.md#platform-trajectory-files)
  for the formats (`t x y z` plus a quaternion or roll/pitch/yaw per row, or a
  binary SBET projected to UTM).
- **Build trajectory manually…** — open the [trajectory
  editor](#building-and-editing-a-trajectory-by-hand) and author the poses in a
  table + the 3D view, with no file needed.

### Building and editing a trajectory by hand

Clicking **Build trajectory manually…** (or the **Edit trajectory** button —
the compass icon — on a moving scan's row in the Scans panel) opens the
**trajectory editor**: a docked pose table on the right, with the scanner model
drawn at every pose in the 3D view.

- **Table** — one row per pose, kept **ordered by time**, with columns for time
  `t`, position (`X`/`Y`/`Z`, meters) and orientation (`Roll`/`Pitch`/`Yaw`,
  degrees). Edit a cell to move or re-orient that pose; the scanner model updates
  live. Editing a pose's time re-sorts the rows automatically so the list always
  reads top-to-bottom along the flight.
- **Add / remove poses** — **Add pose** appends a pose after the last one.
  Hovering the path line in the 3D view reveals a **+** that inserts an
  interpolated pose (position and orientation half-way between its neighbors) at
  that point. The trash icon on a row deletes that pose.
- **Move / rotate in 3D** — click a scanner model in the view to select that
  pose (its row highlights and the model glows), then press **`t`** to translate
  or **`r`** to rotate it, exactly like editing a mesh: move the mouse (or type
  an exact value), lock an axis with `x`/`y`/`z`, and click or press `Enter` to
  confirm (`Esc` cancels).
- **Preview** flies the scanner smoothly along the whole path as a ~5-second
  animation (position interpolated, orientation SLERPed between poses), so you
  can sanity-check the motion before committing. Click **Stop** to end it early;
  it stops on its own when the run finishes.
- **Times must strictly increase.** Because the rows stay time-sorted, the only
  way to break this is two poses sharing a time; if that happens **Save** is
  disabled and the offending row is flagged, and **Renumber t** reassigns an
  even, increasing sequence in one click.
- **Save trajectory** attaches the result to the scan (creating the scan if you
  started from the Add Scan popup); **Cancel** discards the edits.

Once a trajectory is attached:

- The scan is flagged **moving** in the Scans panel, and its path is drawn
  as a line in the 3D view, with the selected scanner model placed at each
  pose — posed by that sample's position and orientation and drawn at its
  real-world size. A generic scanner instead marks each pose with a small
  sphere and a forward-pointing arrow.
- The **Origin** field is replaced by a read-only anchor — position now
  comes from the trajectory, not a single point.
- A **Pulse rate / PRF (Hz)** field appears, pre-filled from the selected
  scanner model. This is the laser's fixed pulse repetition rate — a
  property of the instrument, not something you normally change (editable
  for a generic/custom scanner).
- The **azimuth point count** is now interpreted as points **per
  revolution** (the sensor's angular resolution). For a multibeam sensor
  the zenith rows are its laser channels (the beam elevation angles), so
  there is no separate zenith count.

!!! warning "Coordinate-frame mismatch"

    Trajectory files are often recorded in a **projected coordinate frame**
    (e.g. UTM easting/northing, in the hundreds of thousands to millions of
    meters). If you add such a trajectory to a scene whose other geometry sits
    near the origin (a ground plane, a generated plant), the two are millions of
    meters apart — the view would otherwise fit both and show nothing. When
    Phytograph detects this, it **frames the new trajectory on its own** so it
    stays visible and shows a warning with two choices:

    - **Move onto scene** — recenters the trajectory so it sits over the
      existing content (its first pose is anchored to the scene center). Undoable.
    - **Keep as-is** — leaves the trajectory in its original coordinate frame.

The scan simulates a real spinning sensor: it fires continuously at the
PRF, the head spins at the rate the PRF and the per-revolution resolution
imply, and the platform flies the trajectory — **for the entire flight**.
The popup shows the derived **rotation rate**, **number of revolutions**,
and **total pulse count** before you run, so you can see the cost. Because
a real PRF over a multi-second flight is millions of pulses, a warning
appears for very large scans — lower the azimuth-per-revolution count or
use a shorter trajectory for a quick test. Unlike a static dome scan, you
do **not** size a fixed pulse budget; the flight duration sets how many
revolutions (and total points) result.

The resulting cloud carries each return's per-beam origin and timestamp,
so it feeds straight into a moving-platform
[leaf area density](estimate-leaf-area-density.md#moving-platform-scans)
inversion.

Large scans (anything past a few hundred megabytes — typical for a TLS
campaign) are parsed by the Python backend rather than in the browser,
so multi-gigabyte files load without hitting browser memory limits.
This covers `.xyz`/`.txt`/`.csv`/`.pts`/`.asc`/`.ascii` (via pandas) and
`.ply`/`.pcd` (via open3d, ASCII or binary). If the `<scan>` also
includes an `<ASCII_format>` tag (for example
`x y z r255 g255 b255 reflectance`), Phytograph forwards that hint to
the parser so RGB and reflectance land in the right columns. Without
the tag, the parser auto-detects layout from the first non-comment
row. The hint is ignored for PLY and PCD, which carry their column
layout in the file header.

## Run the scan

The **Synthetic LiDAR Scan** action runs a true ray-traced scan through
the PyHelios `lidar` plugin: the scan positions you pick trace their rays
against the scene geometry, so the result respects occlusion, scanner
position, field of view, and resolution — not a uniform random sprinkle
of points over the surface.

Leaf transparency is honored too. Plant leaves (and textured imported
meshes) are modeled as flat quads carrying a leaf-shaped texture with a
transparent background; the scan ray-traces against that texture's alpha
channel, so rays pass **through** the transparent parts of the quad and
only return hits where the leaf is actually opaque. A scanned canopy
therefore samples realistic foliage gaps rather than treating every leaf
as a solid rectangle.

1. The options dialog lists **every** scan position, whether or not it's
   currently visible or selected — visibility (the eye icon) only affects
   the 3D view, not which positions can scan. Toggle the positions you
   want to ray-trace in the dialog; you don't need to make hidden
   scanners visible first.
2. Make sure the geometry to scan is visible. **Plant models**, **meshes
   imported from file** and **generated shapes** (a plane, sphere, cube,
   cylinder or cone, for example a ground plane) are scanned. Triangulation
   results and the voxel grid are ignored.
3. Run it: click **Run Synthetic LiDAR Scan** at the top of the **Scans
   panel** (this button appears as soon as one scanner exists). The same
   action is also available on a selected mesh's toolbar and from the
   command palette (search "scan").

### Synthetic scan options

Running opens the **Synthetic Scan Options** dialog as soon as at least
one scanner position exists — you don't need geometry in the scene yet.
If there's nothing to scan, the dialog still opens so you can review your
scan positions and settings, but it shows a notice to add a plant or
mesh and keeps **Run** disabled until scannable geometry is visible.

A small **GPU** or **CPU** pill next to the dialog title tells you which
compute path the ray tracing will use on your machine — GPU when this
build was compiled with CUDA support *and* a compatible NVIDIA GPU and
driver are present, otherwise CPU. macOS builds are always CPU; on
Windows and Linux, GPU acceleration kicks in automatically when a
supported GPU is detected (no setup needed — and a missing or
unsupported GPU simply falls back to CPU). Hover the pill for details.

Unlike a scan's properties (origin, sweep, tilt — set per scan), these
are simulation settings chosen per run; your last-used values are
remembered and pre-filled next time:

- **Measurement noise** — Gaussian noise added during ray-tracing, to
  mimic a real instrument's error. **Range** (mm) displaces each hit
  along its beam; **angle** (mrad) jitters the beam direction. `0`
  disables each (a perfect scan).
- **Include sky / miss points** — keep the rays that hit nothing (the
  "sky"). When on, the scan is routed through a session so the misses
  show up under the row's **sky/miss** toggle (projected onto a sphere
  just past the farthest hit) and feed leaf-area-density. On by default.
- **Crop scan to grid** — restrict ray-tracing to the cells of a voxel
  grid. Enabled only when exactly one voxel grid is visible; the scan
  then ignores geometry outside that grid.
- **Returns** — **return type**, and the one control that follows from it:

    === "Single"

        At most **one** return per pulse, chosen by **return selection** —
        **strongest**, **first** (nearest), or **last** (farthest). Models
        single-return instruments (Leica, FARO, single-return spinning
        sensors).

    === "Multi"

        **All** detected returns up to a **max returns** cap (when a pulse
        resolves more, the nearest ones are kept, as on an N-echo instrument) —
        partial penetration of foliage and porous canopy. Models full-waveform /
        multi-echo instruments (RIEGL VZ-400i, miniVUX), and produces
        realistic returns from leaves.

        As on a real instrument, a pulse that a leaf only partly blocks
        records just its detected returns, with no miss point for the part
        of the beam that escaped. A return is kept when it carries at least
        0.001 of the pulse energy, near what terrestrial RIEGL scans detect.
        Each sub-ray carries 1/**rays per pulse** of the energy, though, so at
        the default 100 sub-rays the faintest return is 1% of the pulse.

        Leaf area density computed from a multi-return synthetic scan reads
        high wherever nothing behind the canopy returns the escaped energy,
        as it would on real data
        ([why](../concepts/leaf-area-density.md#multi-return-scans-read-high-where-nothing-lies-behind-the-canopy)).
        A scene of plants alone, with no ground or neighbors, has nothing
        behind the canopy at all, so it shows the largest bias a real site
        could. Include the ground and the surrounding canopy to see what a
        real site would show.

        Two settings make more returns than a terrestrial instrument does:

        - The default **pulse distance threshold** of 0.02 m resolves echoes
          2 cm apart; in terrestrial RIEGL scans of an olive hedgerow and a
          vineyard, fewer than one in a hundred echoes of a pulse were closer
          than 0.55 m.
        - Under a **max returns** cap the nearest returns are kept, so a wide
          beam can fill its cap with leaf echoes and lose the echo from the
          ground behind them.

    One setting applies to every scan position in the run, so a scene mixing
    instruments is simulated with the same optics.

- **Beam-cone sampling** — **rays per pulse** (sub-rays fired across each
  pulse's beam cone), **pulse distance threshold** (m, how close sub-ray
  hits must be to merge into one return), and the cone's geometry: **beam
  exit diameter** (m — note the unit; default `0.01`, i.e. 1 cm) and **beam
  divergence** (mrad), the half-angle of the cone to the beam's 1/e² edge.
  Datasheets usually quote the full angle (RIEGL at 1/e², Leica as FWHM), so
  enter half of a RIEGL figure, or 0.85 × a FWHM figure. A scanner model's
  datasheet optics are not used here (see above). Set **rays per pulse** to 1 for an idealized exact
  scan — the cone collapses to one exact ray and the two beam-geometry
  fields stop mattering.
- **Retained per-hit fields** — which auto-generated per-hit scalars are
  kept on the resulting cloud and offered in the viewer's **Color by**
  list. Check **distance**, **timestamp**, **return index/count**, **pulse
  deviation**, **sub-rays hit**, **reflectance**, or **organ type**. A checked
  field appears in **Color by** *even when it's constant* across the cloud — e.g.
  **timestamp** is a single value for one static sweep, and **return
  index/count** are `0`/`1` for a single-return scan. (An unchecked field is
  dropped, and a constant field that you didn't retain is hidden, to keep the
  picker uncluttered.) **Pulse deviation** and **sub-rays hit** are only
  recorded for multi-return scans (**rays per pulse** > 1); **reflectance** is
  sampled from primitive data when present. *Intensity* isn't listed here — it
  always has its own color mode.

    **Organ type** is opt-in and plant-specific: when checked, each hit is
    tagged with the organ it struck — **leaf**, **petiole**, **shoot**
    (stem/internode), **peduncle**, or **fruit** — carried from the source
    plant's Helios plant-architecture model. Coloring by **organ type** draws
    each class in a distinct color with a legend (it's categorical, not a
    gradient). Hits on imported (non-plant) meshes have no organ data and read
    as *Unknown*. Leave it unchecked to send nothing extra — the organ labels
    are only computed, transmitted, and sampled when the box is ticked.

Click **Run scan** to proceed.

!!! tip "Memory budget for very large scans"
    A high-resolution scan with many rays per pulse can fan a single pulse
    into a huge batch of sub-rays — enough to exhaust RAM if traced all at
    once. **Settings → Performance → Synthetic scan memory budget (MB)**
    caps the transient ray-tracing buffers: when set, Phytograph processes
    each scan's beam fan-out in chunks sized to stay near that budget, so a
    large scan completes instead of running out of memory. It bounds only
    the trace-time scratch buffers, not the output cloud, and chunking is
    result-invariant — the points are identical to an uncapped run. Leave
    the field **blank** to use the engine's automatic default
    (≈4 GiB); lower it only if a large scan is straining your machine.
    Either way it never exceeds **Settings → Performance → Memory budget
    (MB)**, so a machine pinned to a small overall budget does not get a
    large scan buffer by leaving this field blank.

Phytograph loads all visible scannable geometry into one Helios scene,
ray-traces it once from each scan position you selected, then writes each
scanner's hit points back **onto that scanner's own scan** — the row's
subtitle changes from `params · origin (…)` to include the point count,
and the scan now carries both its parameters and the point data. Each
point also carries the per-hit scalar fields you chose under **Retained
per-hit fields** above — **intensity** (beam–surface angle × reflectivity),
**distance**, **timestamp**, **return index/count**, and the multi-return
extras — which you can color by or filter on. Switch the viewer's color mode
to *Intensity* or any retained scalar to inspect them. (A field you didn't
retain won't appear in **Color by**; re-run with it checked to keep it.)

While the scan runs, a status indicator appears at the top-center of the
viewer (the same one used for triangulation, leaf-area density, and other
long operations). It shows the current stage (loading geometry → configuring
scanners → ray-tracing → extracting hits → building point clouds) with a
progress bar and percentage that advance as the scan proceeds, plus a
**Cancel** button to abandon a long or hung scan without force-quitting the
app. Canceling genuinely stops the work: it signals the backend to break out
of the ray trace, so the computation halts and its memory is released within a
moment rather than running to completion in the background. (A scan with a
single, very high-resolution scanner finishes the current tracing pass before
it can stop, so cancellation is near-immediate for typical multi-scanner or
multi-stage runs and may take a beat on one enormous single scan.) The
ray-tracing pass reports real progress per scanner: in a multi-scanner scan the
bar glides steadily and is corrected to each scanner's true fraction as its
trace completes (labeled *scan i/N*), pacing itself from the scanners already
done so it tracks the scan's actual speed. A single scanner has no per-scan
checkpoint, so during its one trace the bar advances at an estimated pace
(scaled to the scan's pulse count) and settles onto the next real stage when it
completes. Either way the bar never runs ahead of confirmed progress, so on a
slow scanner it eases up to just below the next checkpoint and waits there
rather than stalling at a random spot. Meanwhile the **Run Synthetic
LiDAR Scan** button in the Scans panel shows a "Scanning…" spinner with a
**Cancel** button beside it — the same cancellation as the status indicator,
placed where you started the scan.

If a scanner already holds point data (e.g. an imported scan), Phytograph
asks whether to **overwrite** it, **keep the original and add a duplicate**
scan for the synthetic points, or **cancel**.

If no scanner exists at all, or no scannable geometry is visible, the
app shows a message explaining what's missing instead of scanning.

!!! note "Scanned colors"
    Point colors come from the surface each ray strikes. Plant organs are
    texture-mapped, so a scanned plant currently takes each organ's solid
    fallback color (e.g. leaf green) rather than the per-pixel texture
    color; texture-accurate scan colors arrive with a pending Helios
    update. Color by *Intensity* in the meantime for the most informative
    view.

!!! note "Flat geometry"
    The scanner culls rays against each object's 3-D bounding box, so a
    perfectly flat (single-plane) mesh produces no hits. Plant models and
    real imported meshes are genuinely three-dimensional, so this only
    affects degenerate test geometry.

## Use cases

**Plan a field campaign.** Place 3–4 candidate scanners around a
generated plant of your target species and age. Run the scan, then
visually inspect the resulting cloud for coverage gaps. Iterate scanner
positions until the combined coverage is acceptable, then take those
positions to the field.

**Generate training data.** Generate a procedural plant, scan it from
several positions, and use the resulting clouds. The scan respects
occlusion just like a real TLS, so the cloud has realistic topology but
perfectly known ground truth. Repeat for many plants to build a labeled
dataset.

**Sensitivity to scan resolution.** Vary zenith/azimuth point counts;
run your downstream analysis (triangulation, skeleton extraction); plot
metric quality vs. resolution. This quantifies how good a scan you
need for your specific analysis.

## What's next

- **[Triangulate](triangulate.md)** the simulated cloud — especially
  Helios Triangulation, which uses the scan geometry you just set up.
- **[Register & compare](register-compare.md)** the simulated cloud
  against the original mesh to quantify reconstruction error.
