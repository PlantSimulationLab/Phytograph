# Your first import

Let's load a scan and look at it in 3D. You'll need a point cloud
file — any `.las`, `.laz`, `.e57`, `.ptx`, `.ply`, `.pcd`, `.xyz`, `.txt`,
`.csv`, `.pts`, `.asc`, `.ascii` or `.pth` will do. A small scan from a single tripod position
is the easiest way to see how the app works before moving on to large
multi-position datasets.

## Open the app

When you launch Phytograph you land directly in the **3D viewer**. With
nothing loaded yet, the empty viewport shows a hint with the file
extensions you can drop here: `.las`, `.laz`, `.e57`, `.ptx`, `.ply`, `.pcd`,
`.xyz`, `.txt`, `.csv`, `.pts`, `.asc`, `.ascii`, `.pth`, `.obj`, `.stl`, `.json`.

![Empty Phytograph viewer](../assets/screenshots/01-empty-viewer.png){ width="900" }

## Import the file

You have four ways to import:

=== "Drag and drop"

    Drag the file from your file manager anywhere onto the Phytograph
    window. Phytograph auto-detects the format.

=== "File menu"

    Open **File → Import** and pick **Auto-detect** to let Phytograph
    choose the format, or force a specific one (**Point Cloud**, **Mesh**,
    **Skeleton**) when auto-detection picks the wrong type for an
    ambiguous format like `.ply`. Phytograph's import browser opens. Find
    your file, check its options on the right, and click **Import**. See
    [The import browser](../workflows/import-export.md#the-import-browser).

=== "Command palette"

    Press <kbd>⌘</kbd>+<kbd>K</kbd> (macOS) or <kbd>Ctrl</kbd>+<kbd>K</kbd>
    (Windows) and type "import".

=== "Open with Phytograph"

    From your file manager, right-click the file and choose **Open With →
    Phytograph** (macOS / Windows / Linux). Phytograph launches if needed
    and auto-imports the file; if it's already open, the file loads into the
    current scene. See
    [Import & export](../workflows/import-export.md#import) for details.

    On **Linux**, an AppImage only appears in the *Open With* list once it
    is executable and has been launched at least once — see
    [Install on Linux](install.md#install-on-linux).

A progress indicator appears while the file is parsed, advancing through the
stages of the import. ASCII files in the multi-million-point range typically
import in a few seconds; LAS/LAZ binary formats are faster still. If an import
is taking longer than you want, **Cancel** stops it for real — see
[Import & export](../workflows/import-export.md#import).

## See it in 3D

Phytograph centers the camera on your data and the import hint
disappears.

![First scan in the viewer](../assets/screenshots/03-first-scan.png){ width="900" }

Try the basic camera controls:

- **Rotate**: left-click drag on the 3D canvas
- **Pan**: right-click drag (or middle-click drag)
- **Zoom**: mouse wheel
- **Zoom to selection**: select an object and press <kbd>F</kbd> (or click
  the **Zoom to Selection** button) to fit it in view without changing the angle
- **Reset / fit all**: click the **Reset View** button in the top toolbar to
  frame everything from the default isometric angle

On the right, the **Scans** panel lists everything currently loaded
(meshes and skeletons get their own panels below it once present).
For each scan row you have:

- :material-eye: a visibility toggle
- a color dot showing how it's drawn (more on this in
  [Color modes](../reference/color-modes.md))
- the point count
- :material-close: a remove button

A scan can also carry [scan parameters](../concepts/scans.md) like the
scanner origin — you'll see additional controls on the row when those
are attached.

The cloud is colored by height (Z-axis) by default — taller parts of the
plant in yellow-green, lower parts in deep blue. This is one of seven
[color modes](../reference/color-modes.md) you can switch between.

## What's next

Now that you have a scan loaded, take the
**[Tour of the interface](interface-tour.md)** to see what every panel
and toolbar button does. Or jump straight to a workflow:

- **[Clean a point cloud](../workflows/clean-point-cloud.md)** — crop out the ground, remove outliers
- **[Triangulate a mesh](../workflows/triangulate.md)** — reconstruct surfaces
- **[Extract a skeleton](../workflows/extract-skeleton.md)** — get branching topology
