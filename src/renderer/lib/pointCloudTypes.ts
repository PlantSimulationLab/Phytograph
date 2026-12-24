// Shared type definitions for the point-cloud viewer. These were originally
// declared inside PointCloudViewer.tsx; they live here so the viewer, its
// extracted leaf components (components/viewer/**), and the lib parsers can all
// import them without a components → lib cycle. Pure types only — no runtime
// code, so importing this module has zero side effects.
import type { PolylineHalfspaceRegion } from './profileLine';
import type { DepthLimit } from './frontSurface';
import type { VoxelSetRegion } from './voxelSet';
import * as THREE from 'three';
import type { BackendPointSource, ColumnPlan, ScanParamsFromFile, TriangulationMethod, DemLayer, LADMultireturnCorrection } from '../utils/backendApi';
import type { ScanParameters } from './scanParameters';
import type { ClassPalette } from './classPalettes';
import type { SlabRegionPayload } from './crossSection';
import type { LengthUnit } from './units';

// potree-core's RequestManager interface isn't re-exported from the package
// root in v2.0.15. The shape is small and stable, so mirror it locally
// instead of importing from a deep subpath.
export interface PotreeRequestManager {
  fetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response>;
  getUrl(url: string): Promise<string>;
}

// Scalar field data with min/max for normalization
export interface ScalarField {
  values: Float32Array;
  min: number;
  max: number;
}

// Reference to a Potree 2.0 octree on disk (in the backend's cache). Present
// on every cloud produced by the XYZ importer post-0.3.0; absent on
// renderer-side synthetic data (skeleton/mesh-derived overlays). The viewer
// renders via potree-core streaming when this is set, falling back to the
// flat-typed-array path otherwise.
/** One overlay column: where to fetch its values, and the label and range the
 *  octree's attribute list would have carried had it been built with it. */
export interface OverlayColumn {
  slug: string;
  token: string;
  sessionId: string;
  label: string;
  min: number;
  max: number;
  /** 'whole': fetched once, in row order. 'tile': too big for that (the five
   *  normal columns of a large cloud), so fetched for each tile as it loads. */
  fetch?: 'whole' | 'tile';
}

export interface OctreeRef {
  cacheId: string;            // sha1 hex; also the cache dir name
  sourceXyzPath: string;       // original on-disk source — needed for re-crop
  // True once this cloud's geometry has DIVERGED from `sourceXyzPath` — a baked
  // translation/transform, an applied crop/erase, a filter, a split, or a
  // segmentation rebuild. The source file is never rewritten, so after any of
  // those the on-disk file no longer describes this cloud.
  //
  // Load-bearing for octree recovery: when a cached octree goes missing (temp
  // sweep, cacheVersion bump, session evicted on backend restart) the recovery
  // path rebuilds the session FROM `sourceXyzPath`. Doing that on a diverged
  // cloud silently restores deleted points and undoes baked transforms — the
  // user's edits vanish with a success-path toast. When this is set, recovery
  // must refuse and tell the user instead of quietly reverting their work.
  divergedFromSource?: boolean;
  // Backend cloud-session id (Family-1 mutable model). When set, this cloud's
  // points live in an in-RAM backend array that is the source of truth: crop /
  // erase route through delete_region (instant mask, no rebuild), downstream
  // ops read the masked array via PointSource.session_id, and "Permanently
  // apply" bakes a fresh octree (updating `cacheId`). Octree clouds imported
  // via the editable flow always carry this.
  sessionId?: string | null;
  // CloudCompare-style global shift [x, y, z] applied at import (SUBTRACTED from
  // every point, so the in-RAM/backend array — and this octree — hold small,
  // precision-friendly coords; world = stored + worldShift). null/absent when the
  // cloud kept its original coordinates. Provenance + lets world-coord readouts
  // add it back; the backend session restores world coords for downstream ops.
  worldShift?: [number, number, number] | null;
  // The length unit the SOURCE FILE was in, and the factor applied to reach
  // meters. PROVENANCE ONLY: positions are already meters everywhere in the
  // app, exactly as `worldShift` records a shift that has already been
  // subtracted. Kept so the UI can explain why a scan's coordinates differ
  // from the file it came from.
  //
  // `sourceUnitScale === 1` means "known to be meters"; `undefined`/`null`
  // means the scan predates units or was never asked — different states, so
  // they are not collapsed.
  sourceUnits?: LengthUnit | null;
  sourceUnitScale?: number | null;
  asciiFormat?: string | null; // Helios <ASCII_format> hint, when known
  // Optional per-attribute min/max from PotreeConverter's metadata.
  // Keyed by attribute name ("intensity", "rgb", "classification", …).
  // The OctreePointCloud material effect uses these to set the shader's
  // heightMin/Max + intensityRange uniforms — without them the gradient
  // lookups all hit the same texel and the cloud renders solid color.
  attributeRanges?: Record<string, { min: number[]; max: number[] }>;
  // Outlier-resistant [lo, hi] per attribute slug — the 1st-99th percentile of
  // the column, measured by the backend at import over the hit points (see
  // `_robust_attribute_ranges` in main.py).
  //
  // This is what a COLORBAR should stretch across. `attributeRanges` above is
  // PotreeConverter's absolute extrema, so one hot return or one noise spike
  // sets the end of the ramp and every real point crowds into a fraction of the
  // colormap. Cannot be derived renderer-side: rejecting the tail needs the
  // values, and an octree cloud holds none.
  //
  // CONTAINS CATEGORICAL SLUGS TOO. Whether a column is a class ID or a
  // measurement is the user's import-wizard choice, held in this process's
  // `classification.ts` registries and changeable after import — so the backend
  // reports the percentile for everything and the gate lives here. Trimming a
  // class-ID range drops the rarest class from the palette, so always resolve
  // the categorical scheme FIRST and only reach for this when there is none.
  robustAttributeRanges?: Record<string, [number, number]>;
  // Exact distinct integer values per attribute slug, computed by the backend
  // over the points that actually survive (alive AND not sky/miss).
  //
  // A categorical class list must come from HERE, not from attributeRanges: a
  // [min,max] pair cannot express gaps, and its floor is not the lowest
  // surviving class. Filtering a plot to "Tree 3" leaves the range [3,3], which
  // a 0..max enumeration still renders as Unassigned/Tree 1/Tree 2/Tree 3 —
  // three classes owning no points; keeping Trees 1 and 3 leaves [1,3], and
  // Tree 2 reappears however carefully the endpoints are read.
  //
  // Absent for clouds whose octree metadata didn't come from a live session, so
  // consumers must keep the range-derived fallback.
  observedClasses?: Record<string, number[]>;
  // Display-name map for imported extra-dimension scalars, keyed by the
  // on-disk attribute slug (e.g. 'Reflectance_dB' → 'Reflectance [dB]').
  // Drives the scalar picker's option labels; slugs without an entry fall
  // back to showing the slug verbatim.
  attributeLabels?: Record<string, string>;
  // Explicit column layout chosen in the import wizard (ASCII sources only),
  // kept as provenance of how this cloud was imported. With the cloud-session
  // flow the wizard plan is honored once at session create and the points then
  // live in the in-RAM array, so edits never re-auto-detect columns — a
  // renamed/remapped/categorical scalar survives crop/erase/bake. Absent for
  // auto-detected imports.
  columnPlan?: ColumnPlan | null;
  // On-disk attribute slugs the user marked categorical in the wizard. The
  // renderer registers these so they color as discrete classes rather than a
  // continuous gradient. See classification.ts registerCategoricalSlug.
  categoricalAttributes?: string[];
  // On-disk attribute slugs the user forced to "Scalar" that would otherwise
  // color categorically by name (e.g. a Miss Flag downgraded to Scalar keeps
  // the is_miss slug for LAD but should render as a gradient). The renderer
  // registers these as continuous overrides so the fixed Hit/Miss scheme is
  // suppressed for this cloud. See classification.ts registerContinuousSlug.
  continuousAttributes?: string[];
  // User-defined class palettes bound to this cloud's categorical columns, keyed
  // by attribute slug. A SIBLING of categoricalAttributes rather than a widening
  // of it: that field is a bare string[] threaded through half a dozen call
  // sites, and an optional new field is additive (older clouds simply have none).
  //
  // Must be carried forward through EVERY octree-rebuild path, because
  // categoricalSchemeForRange derives its class list from the OBSERVED value
  // range — a cloud painted with only classes 0 and 3 reports [0,3] and would
  // otherwise come back from a rebuild with invented "Class 1"/"Class 2" entries
  // and the user's own names gone.
  classPalettes?: Record<string, ClassPalette>;
  // Sky/miss points (laser pulses that returned nothing). They live in the
  // backend session for LAD but are NOT in THIS (hits) octree (their ~20 km
  // coords would poison its bounding box). The backend builds them into their
  // OWN projected octree (`missOctreeCacheId`), streamed with full LOD just like
  // the hits — see MissOctree. `hasMisses` gates the "Show misses" toggle;
  // `scanOrigin` (when the source carried it) is the true beam apex used both for
  // the projection and as the Backfill Misses origin.
  hasMisses?: boolean;
  scanOrigin?: [number, number, number] | null;
  // sha1 of the derived projected-miss octree (built alongside the hits octree at
  // create / bake / backfill). Streamed via app://octree/<id>/ and rendered
  // flat-orange by MissOctree. null/absent when the scan has no placeable misses;
  // it changes on backfill, so keying the MissOctree loader on it remounts the
  // shell when the miss set changes (replacing the old missRefresh mechanism).
  missOctreeCacheId?: string | null;
  // Columns this octree was built WITHOUT, shown by looking each tile point's
  // session row up in the column (see octreeOverlayColumns.ts). Set from the
  // backend's `overlay_columns`; a split child drawn from its parent lists the
  // PARENT's, since the tiles' rows are the parent's.
  overlayColumns?: OverlayColumn[];
  // Full scan-pattern parameters recovered from the source file (E57 pose +
  // angular sweep + grid resolution; PCD VIEWPOINT origin), when present. The
  // import path turns this into the Scan's ScanParameters so a lone-file import
  // auto-creates a populated scan, mirroring the Helios-XML path. Absent for
  // formats/files that carry no scan metadata. See buildScanFromWizardResult.
  scanParams?: ScanParamsFromFile | null;
}

// Per-point arrays a caller needs kept in lockstep with a hit-filtered position
// list. Keyed by a caller-chosen name; each is filtered by the SAME mask as the
// positions, so index i of every output refers to the same point.
export type AlignedArrays = Record<string, ArrayLike<number> | undefined>;

// A flat cloud's HIT points, pre-filtered — the output of `collectHitPoints`.
//
// `points` excludes sky/miss points (`is_miss != 0`) and is therefore SHORTER
// than the cloud's `pointCount`. Any per-point result computed from it is
// indexed against this subset, so writing it back to a scalar field REQUIRES
// `scatterToFullLength(values, hitIndices, pointCount)` — writing directly
// mislabels every point after the first miss.
export interface HitPoints {
  /** Hit positions as the `number[][]` the compute endpoints take. */
  points: number[][];
  /** Original cloud index of each entry in `points`; feeds scatterToFullLength. */
  hitIndices: number[];
  /** Caller-requested per-point arrays, filtered by the same mask. */
  aligned: Record<string, number[]>;
  /** How many sky/miss points were dropped (0 when the cloud records none). */
  droppedMisses: number;
}

// Result of buildPointSource: either an in-memory cloud (flat path) or a
// backend source descriptor (octree path). Downstream-op handlers branch on
// `kind`. The `source` shape is the BackendPointSource fields the renderer
// fills in (the per-op `max_points`/`want_colors` are added at the call site).
//
// ── Why the inline branch carries `hits` ──────────────────────────────────
// The `source` branch is filtered SERVER-side (`_read_points_from_source` with
// `include_misses=False`). The inline branch has no such chokepoint: the
// backend passes an inline `points` array through verbatim, so the renderer is
// the ONLY defense. Leaving each call site to filter `data.positions` itself
// made miss-exclusion something every new tool had to REMEMBER, and it was
// repeatedly forgotten — an audit found eight tools shipping raw positions,
// six of them the un-filtered twin of a correctly-filtered sibling in the same
// file.
//
// So the filtering happens ONCE, here, and every consumer gets `hits` already
// clean. Reach for `data` only when you genuinely need misses (export
// round-trip fidelity, LAD's Beer's-law denominator) — and say why at the site.
export type PointSourcePayload =
  | {
      kind: 'inline';
      /** Hit points only. The default input for every compute path. */
      hits: HitPoints;
      /**
       * The unfiltered cloud, misses INCLUDED. Needed for per-point metadata
       * (colors, scalar fields, pointCount) and for the two paths that must
       * keep misses. Do NOT read `data.positions` to build a compute payload —
       * use `hits.points`.
       */
      data: PointCloudData;
    }
  | { kind: 'source'; source: Pick<BackendPointSource, 'source_path' | 'ascii_format' | 'translation' | 'session_id'> };

// Point cloud data interface
export interface PointCloudData {
  positions: Float32Array;  // x, y, z interleaved — empty when `octree` is set
  colors?: Float32Array;    // r, g, b interleaved (0-1 range)
  intensities?: Float32Array;
  scalarFields?: Record<string, ScalarField>;  // name -> values with min/max
  pointCount: number;
  bounds: {
    min: THREE.Vector3;
    max: THREE.Vector3;
    center: THREE.Vector3;
    size: THREE.Vector3;
  };
  fileName?: string;
  octree?: OctreeRef;  // present iff the cloud is streamed from an octree
  // Outlier-resistant ground level (world Z, same frame as `bounds`), computed
  // by the backend at import from a low Z percentile.
  //
  // Prefer this over `bounds.min.z` for anything that means "the ground" — the
  // default scene origin's height, the ground grid, a ground-plane pick. The raw
  // minimum is set by a single point, so one bad low return sinks it arbitrarily;
  // the percentile ignores a thin noise tail while still tracking real terrain.
  // Undefined on clouds that predate this or were built renderer-side; callers
  // fall back to `bounds.min.z`.
  groundZ?: number;
  // Outlier-resistant per-axis extent [dx, dy, dz], computed by the backend at
  // import from a 1st-99th percentile span per axis (world units, same frame as
  // `bounds`).
  //
  // Prefer this over `bounds.size` for anything that means "how big is this
  // scene" — the camera's zoom limits, in particular. The raw size is set by the
  // most extreme point on each axis, so a few stray returns hundreds of meters
  // out inflate it by orders of magnitude and produce zoom limits calibrated to
  // empty space instead of to the data. Undefined on clouds that predate this or
  // were built renderer-side; callers fall back to `bounds.size`.
  robustExtent?: [number, number, number];
  // The percentile box `robustExtent` was measured across (world coords, same
  // frame as `bounds`). Prefer its center over `bounds.center` for "where is the
  // content" — the raw center is the midpoint of the outlier-inflated box, which
  // on a scene with far strays lands in empty space nowhere near the data.
  robustBounds?: { min: [number, number, number]; max: [number, number, number] };
  // Median 3D nearest-neighbor spacing (world units), computed by the backend
  // at import.
  //
  // The ground-segmentation tool switches CSF recipe on it: an airborne tile and
  // a close-range plant scan want opposite cloth resolutions, and no property of
  // the bounding box distinguishes them (extent doesn't — measured across the 15
  // ISPRS filtertest samples, the best cloth has no relationship to it). Cannot
  // be derived renderer-side: an octree cloud holds no positions here.
  // Undefined on clouds that predate this or were built renderer-side; callers
  // fall back to the close-range path, which is what every such cloud is.
  pointSpacing?: number;
}

// Point cloud entry with metadata. Internal alias matching the data-bearing
// shape of `Scan` for legacy callsites — every PointCloudEntry seen inside
// this file is derived from `scans.filter(hasData)`.
export interface PointCloudEntry {
  id: string;
  data: PointCloudData;
  visible: boolean;
  color: string; // Label color for identification
  // On-disk source path, when known. Set at import time via the
  // electron `webUtils.getPathForFile` bridge or the Helios XML
  // resolver. Lets the apply-crop path delegate the heavy filter
  // work to the Python backend (which can re-read the file) instead
  // of allocating big intermediates in V8 — see handleApplyCrop.
  sourcePath?: string;
  // Helios <ASCII_format> hint preserved from the importing XML so the
  // backend can re-parse XYZ-family files with the same column layout.
  asciiFormat?: string | null;
  // Mirrors Scan.showMisses — whether to draw the sky/miss overlay for this
  // cloud (off by default; offered only when data.octree.hasMisses).
  showMisses?: boolean;
  // Scanner geometry (origin etc.) when the scan carries params, so the miss
  // overlay can project misses along the true beam direction.
  params?: ScanParameters;
}

// Per-cloud edit state. The crop region is no longer per-cloud — it
// lives at the viewer level so a single crop applies uniformly across
// every selected scan (see CropRegion / cropRegion state below).
export interface CloudEditState {
  translation: { x: number; y: number; z: number };
  // Render-only draft rotation (Euler XYZ, DEGREES) from the Transformation tool.
  // Like `translation` it is a preview offset — the octree/points are drawn rotated
  // about the active pivot (scene origin, or the cloud's bbox center when no origin
  // is set) while the backend session still holds the un-rotated points. Baked into
  // real geometry on OK (bakeCloudTransform) and reset to {0,0,0}. Optional so older
  // constructions default to no rotation; treat a missing value as {0,0,0}.
  rotation?: { x: number; y: number; z: number };
  // Render-only draft SCALE (per world axis, about the same pivot, applied
  // before the rotation — see `poseToMatrix`). Absent means (1, 1, 1). Baked on
  // OK like the rest of the draft.
  scale?: { x: number; y: number; z: number };
  erasedIndices: Set<number>;  // Set of erased point indices (flat clouds only)
  // Session-backed clouds (Family-1): the ordered stack of delete regions
  // applied this session but NOT yet baked. Each is the exact CropOctreeRegion
  // sent to the backend's delete_region. Drives (a) the GPU clip-volume preview
  // so deleted points vanish instantly, (b) undo via reset_edits(count), and
  // (c) the "unbaked deletions" indicator + on-close bake prompt. Cleared on
  // bake. Absent/empty when nothing is pending. The region shape is kept as a
  // plain object (PendingDeleteRegion) to avoid a backendApi import cycle here.
  pendingDeletes?: PendingDeleteRegion[];
  // Backend-reported count of points currently deleted by the pending (unbaked)
  // deletes, so the scan row's point count reflects the deletion immediately
  // (the octree metadata's pointCount only drops on bake). 0 when none pending.
  pendingDeletedCount?: number;
  // A COMMITTED filter whose octree has not caught up yet. `Remove points`
  // deletes the excluded points on the backend in milliseconds
  // (`session_filter` with `rebuild: false`) and hands the PotreeConverter
  // rebuild to the background refresh queue, exactly as crop does; until the
  // rebuilt octree lands the same per-tile predicate that drew the live
  // preview keeps drawing the filtered result. Cleared by the refresh runner
  // in the same commit that swaps the octree in.
  committedFilters?: CloudFilters;
  /**
   * A split child that has no octree of its own yet and is drawn from its
   * PARENT's octree (`cacheId`), masked to its own class by `filters`. A split
   * of a 45 M-point cloud used to convert every child before showing it; now a
   * child is built only when an edit gives it a reason (the edit's background
   * refresh builds it from the child's own session). Cleared the first time an
   * octree other than `cacheId` is DRAWN for this cloud, not when one is
   * installed, so the other classes never flash back during the handover.
   */
  drawnFrom?: { cacheId: string; filters: CloudFilters };
  /**
   * A COMMITTED transform whose octree has not caught up yet.
   *
   * Distinct from `translation`/`rotation` above, which are a live DRAFT the user
   * is still adjusting. `storedPose` means the opposite: the session geometry has
   * already moved (so every compute path, which reads the session arrays, is
   * correct), and only the octree — the display cache — is behind. A rotation
   * cannot reuse the octree's nodes, so refreshing it costs a full PotreeConverter
   * reindex (~83 s on a 10 M-point scan); posing the octree instead costs nothing.
   *
   * Rendered ON TOP of the draft, composed by `composeCloudPose`.
   *
   * `pivot` is frozen at commit because the matrix was built about it; the scene
   * origin may move afterwards, and `composeCloudPose` handles that by composing
   * in world space and re-decomposing against the live pivot.
   *
   * `cacheId` is the safety mechanism, and it is what makes this cheap: the pose
   * applies ONLY while it matches the cloud's current octree. Every rebuild path
   * (filter, split, segment, crop-apply, extract, DEM, commit-labels, bake,
   * refresh) produces a new id from already-moved arrays — so the pose is already
   * baked into that octree, the ids stop matching, and the pose is ignored. No
   * rebuild path needs to know this field exists.
   *
   * REPLACE, never mutate in place: `cloneCloudEditState` copies it shallowly per
   * field, and an in-place edit would leak across an undo snapshot.
   */
  storedPose?: {
    translation: { x: number; y: number; z: number };
    rotation: { x: number; y: number; z: number };  // Euler XYZ, DEGREES
    pivot: { x: number; y: number; z: number };     // WORLD, frozen at commit
    cacheId: string;
    /**
     * The full pose as a THREE column-major 4x4, present only when it is NOT
     * rigid (a committed scale). An affine pose composed onto a rotation has no
     * (translation, rotation, pivot) form, so when this is set it wins and the
     * triple above is only the nearest rigid description.
     */
    matrix?: number[];
  };
}

// Mirror of backendApi's CropOctreeRegion, duplicated here to keep this
// types-only module free of a backendApi import. Kept structurally identical so
// a PendingDeleteRegion passes straight to deleteCloudRegion / the clip preview.
export type PendingDeleteRegion =
  | { kind: 'box'; min: [number, number, number]; max: [number, number, number]; invert?: boolean }
  | {
      kind: 'polygon';
      points: Array<[number, number]>;
      projection: number[];
      view: number[];
      canvas: { width: number; height: number };
      invert?: boolean;
    }
  | {
      kind: 'squares_union';
      centers: Array<[number, number]>;
      half_sizes: number[];
      projection: number[];
      view: number[];
      canvas: { width: number; height: number };
      invert?: boolean;
    }
  | {
      /**
       * The label brush: a union of WORLD-space spheres.
       *
       * Deliberately not the erase brush's `squares_union`. A square stamp is a
       * screen-space test, so it extrudes through the whole cloud and paints
       * the trunk behind the leaf you aimed at. A sphere is bounded in every
       * direction, so it is depth-limited by its own geometry — and it carries
       * no projection/view/canvas, which means the renderer's preview and the
       * backend's replay evaluate the same closed form rather than two
       * projection implementations that have to agree.
       */
      kind: 'spheres_union';
      centers: Array<[number, number, number]>;
      radii: number[];
      invert?: boolean;
    }
  // Above / below / near a line drawn in a cross-section (lib/profileLine).
  | PolylineHalfspaceRegion
  // A piece picked with the label tool's click-to-pick (lib/voxelSet).
  | VoxelSetRegion;

/**
 * One manual-labeling edit: "inside `region`, points whose current class is in
 * `fromClasses` become `toClass`".
 *
 * Reuses `PendingDeleteRegion` rather than defining a parallel region union, so
 * crop, erase and labeling share ONE region vocabulary — a new region kind
 * lands in `_canonical_region`/`_region_mask` once and every tool gets it.
 *
 * `fromClasses` is TerraScan's From-class gate, and `undefined` means "any
 * visible" — deliberately NOT the same as listing every palette value, because
 * a point holding a class the palette doesn't define (imported data, or a class
 * the user deleted) must still be repaintable.
 *
 * `strokeId` is generated renderer-side and is the join key to the backend's
 * label history, so undo can truncate both to the same point.
 */
export interface LabelStroke {
  strokeId: string;
  region: PendingDeleteRegion;
  toClass: number;
  fromClasses?: number[];
  /** Classes the stroke must never change: hidden or locked when it was drawn.
   *  Captured per stroke so a replay (undo/redo, the overlay) honors the
   *  visibility and locks the user had AT THE TIME. */
  excludeClasses?: number[];
  /**
   * Cross-section slab the stroke was drawn inside, INTERSECTED with `region`.
   * The lasso says where on screen, the slab says how deep — so a stroke drawn
   * in a section does not paint the points behind it. Captured per-stroke so
   * undo replays the section that was actually active at the time.
   */
  slab?: SlabRegionPayload;
  /** Front-surface limit ("Front" mode): only what was visible in the outline. */
  depthLimit?: DepthLimit;
  /** Limiting box ("Box" mode), ANDed in like the slab. */
  limitBox?: { kind: 'box'; min: [number, number, number]; max: [number, number, number] };
  /**
   * Pre-label (F8): take each point's class from another column instead of
   * `toClass` — through `map` (source value → class; unmapped values are left
   * alone), or unchanged when `map` is absent.
   */
  fromColumn?: { slug: string; map?: Record<string, number> };
}

/**
 * A cloud's pre-commit labeling state.
 *
 * A SIBLING of CloudEditState, never a field on it: CloudEditState is
 * deep-cloned on every transform drag, so piggybacking a several-hundred-stroke
 * list would copy the whole labeling session on every camera-adjacent gesture.
 * The two also have different boundary rules — bake clears both, but committing
 * labels clears neither.
 */
export interface LabelEditState {
  /** Ordered; the undo cursor is simply `strokes.length`. */
  strokes: LabelStroke[];
  /** Class the next stroke paints. */
  activeClass: number;
  /** Classes currently shown; drives the "any visible" From gate. */
  visibleClasses?: number[];
  /** Classes protected from edits. */
  lockedClasses?: number[];
  /** Which palette the cloud's classes come from. */
  paletteId?: string;
  /** True when the octree is behind the label column (needs a commit). */
  dirty?: boolean;
}

// (Undo/redo history types now live in src/renderer/state/sceneActions.ts —
// the old HistoryEntry/ObjectState snapshots were replaced by the unified
// scene-store action model.)

// Mesh data from triangulation
export interface MeshData {
  vertices: Float32Array;  // x, y, z interleaved
  indices: Uint32Array;    // triangle indices
  normals?: Float32Array;  // vertex normals
  vertexColors?: Float32Array;  // r, g, b interleaved (0-1 range)
  uvCoordinates?: Float32Array;  // u, v interleaved (for textures)
  vertexCount: number;
  triangleCount: number;
  surfaceArea?: number;
  // Helios-only provenance: source scan index per triangle (aligned 1:1 with
  // `indices`/3), plus the display color of each scan as a hex string keyed by
  // that index. Present when a multi-scan Helios mesh was built; drives the
  // 'scan' pseudocolor mode. Absent for cloud-only / plant / shape meshes.
  triangleScanIds?: Uint32Array;
  scanColors?: string[];
  // Plant-only provenance: Helios organ-type code per triangle (aligned 1:1 with
  // `indices`/3); see ORGAN_SCHEME in lib/classification.ts. Present on generated
  // plant meshes; carried into a synthetic scan so hits can be labeled by organ.
  triangleOrganCodes?: Uint8Array;
  // Helios-only: each source scan's sensor origin [x,y,z], flat-packed and keyed
  // by scan index (so scan s is scanOrigins[s*3 .. s*3+2]). Used to orient each
  // facet's normal toward the scanner that saw it before deriving azimuth, so a
  // scanned closed surface (e.g. a sphere) reads a continuous outward bearing
  // instead of a 180° seam. Aligned with `triangleScanIds`.
  scanOrigins?: Float32Array;
  // Helios-only: the grid cell index per triangle (row-major i + nx*(j + ny*k))
  // its centroid fell in; 0xffffffff (-1 as uint32) means outside the grid.
  // Paired with `grid` below, this lets the leaf-angle plot split the
  // distribution per voxel. Present when a Helios mesh was built with a grid.
  triangleCellIds?: Uint32Array;
  // The Helios triangulation grid this mesh was built in (full extents +
  // per-axis subdivisions). Lets the leaf-angle plot label and locate cells.
  grid?: {
    center: [number, number, number];
    size: [number, number, number];
    nx: number;
    ny: number;
    nz: number;
    // Azimuthal rotation of the grid box about +z, in degrees. Carried so a LAD
    // run that reuses this triangulation gets the rotated grid. Absent/0 = axis-aligned.
    rotation?: number;
  };
  // Helios-only: per-triangle filter metrics (aligned 1:1 with `indices`/3),
  // computed by the backend at full precision so the front-end can apply the
  // Lmax / aspect filter interactively and reproduce the C++ filter exactly
  // (see lib/triangleFilter.ts). triEdgeMax = max of the triangle's three 3-D
  // edge lengths (m); triAspect = maxEdge / minEdge. Present on an unfiltered
  // Helios triangulation mesh and on the filtered views derived from it.
  triEdgeMax?: Float32Array;
  triAspect?: Float32Array;
  // Object groups from an imported OBJ's `o`/`g` lines: the group index per
  // triangle (aligned 1:1 with `indices`/3) and each group's name. Both are
  // present or both absent. The Meshes panel lists them as the mesh's sub-groups,
  // and group operations (transform, recolor, delete, extract) act on the
  // triangles tagged with the selected ids. See lib/meshGroups.ts.
  triangleGroupIds?: Uint32Array;
  groupNames?: string[];
}

// Per-triangle pseudocolor modes for a triangulated mesh. 'solid' uses the
// mesh's label color (or its baked vertex colors); the geometric modes color each
// triangle by a scalar derived from its face normal / area.
//   inclination — zenith of the face normal (0deg = horizontal, 90deg = vertical)
//   azimuth     — compass direction the face normal points (0..360deg)
//   area        — triangle surface area
//   scan        — the source scan each triangle came from, in that scan's color
//                 (Helios multi-scan meshes only)
//   layer       — color by one of a DTM's stored scalar layers (elevation /
//                 density / intensity / hillshade / slope / aspect). Which layer is
//                 held in `selectedMeshLayer` (mirrors the cloud's 'scalar' mode +
//                 selectedScalarField). The per-vertex layer values are on the mesh.
export type MeshColorMode =
  | 'solid' | 'inclination' | 'azimuth' | 'area' | 'scan' | 'layer';

// Material definition for textured meshes
export interface PlantMaterialDef {
  name: string;
  color?: [number, number, number];  // RGB 0-1
  textureData?: string;  // base64 PNG data
  hasAlpha: boolean;
  triangleIndices: number[];  // Indices of triangles using this material
}

// Mesh entry with metadata
export interface MeshEntry {
  id: string;
  sourceCloudId: string;  // Which point cloud this mesh came from
  data: MeshData;
  visible: boolean;
  color: string;
  method: TriangulationMethod;
  // User-assigned display name. When set, overrides the computed default name
  // (plant type/age, or source cloud filename). Cleared back to default when blank.
  name?: string;
  // Triangulation provenance: the parameters actually used to reconstruct this
  // mesh. Present on meshes produced by /api/triangulate (absent for imported
  // OBJ meshes and Helios plants). Drives the default display name and the
  // provenance readout in the mesh list. `pointsUsed` reflects any octree
  // downsampling; the per-method fields are only set when relevant to `method`.
  triangulationParams?: {
    // Cloud-triangulation fields (ball_pivoting / poisson / alpha_shape / delaunay)
    pointsUsed?: number;
    normalRadius?: number;
    normalMaxNn?: number;
    depth?: number;        // poisson octree depth
    alpha?: number;        // alpha-shape radius
    radii?: number[];      // ball-pivoting radii (auto-computed when omitted)
    // Helios-triangulation fields (method === 'helios')
    lmax?: number;             // max triangle edge length (m)
    maxAspectRatio?: number;   // max triangle aspect ratio
    scanCount?: number;        // number of scans fused into the mesh
    // Filter breakdown from the Helios run (method === 'helios'). Each dropped
    // candidate is attributed to one primary reason, so
    // candidates === kept + droppedLmax + droppedAspect + droppedDegenerate.
    // Lets the mesh's provenance readout show whether Lmax/aspect did the
    // pruning — and how much survived.
    candidateTriangles?: number;
    droppedLmax?: number;
    droppedAspect?: number;
    droppedDegenerate?: number;
    // Helios-only: the scan ids that were fused into this mesh, recorded so the
    // LAD tool can REUSE this triangulation — re-running the inversion against
    // the exact same scans + grid (mesh.data.grid) + lmax/aspect reproduces this
    // mesh's G-function. Absent on older meshes / cloud triangulations.
    sourceScanIds?: string[];
    // Helios-only: the voxel-box mesh id this triangulation was built in (when an
    // explicit grid box was used). Lets a LAD reuse hide that box so its faces
    // don't z-fight the LAD voxel result. Absent for the auto-grid path.
    gridMeshId?: string;
  };
  // Interactive triangle filter — present on ANY triangulated mesh (Helios or
  // the Open3D methods). `unfilteredMesh.data` holds the unfiltered candidate
  // mesh with per-triangle metrics computed from its geometry; `cap` is the
  // loosening limit of that set (the front-end can filter down to it but not past
  // it without a re-run). `estimate` is the Helios backend auto-estimate (seeds
  // the default + separation / merged-cloud readout), or the 'n/a' sentinel for
  // Open3D meshes (no backend estimate; the panel then shows only the Lmax /
  // aspect inputs). `triangleFilter` is the Lmax / aspect the user has dialed in.
  // `data` is always the FILTERED view derived from unfilteredMesh.data via
  // applyTriangleFilter, so every consumer of `mesh.data` (rendering, leaf
  // angles, exports) sees the chosen filter — and for Helios that chosen
  // lmax/maxAspectRatio is what gets carried into the LAD inversion.
  unfilteredMesh?: {
    data: MeshData;
    estimate: import('./triangleFilter').TriangleFilterEstimate;
    cap: { lmax: number; maxAspectRatio: number };
  };
  triangleFilter?: { lmax: number; maxAspectRatio: number };
  // World offset of the vertex frame: world = vertex + vertexOffset. Set on Helios
  // triangulations to the source cloud's worldShift (vertices in its STORED
  // frame), because float32 world coordinates of a georeferenced cloud are
  // quantized to ~0.5 m. Absent = vertices are world coordinates. Read it only
  // through lib/meshFrame.ts. The mesh's grid and scanOrigins share this frame.
  vertexOffset?: [number, number, number];
  // Opt-in point-spacing cross-check (method === 'helios'). The auto-Lmax
  // estimator can silently overshoot on a sparse surface (bridging across the
  // gaps), which corrupts G(theta); the candidate-edge distribution can't
  // self-diagnose that, so when the Otsu indicators aren't both High the panel
  // offers a button that measures the real in-grid point spacing (a KD-tree pass,
  // potentially slow on huge clouds) and compares it to the current Lmax. Holds
  // the in-flight status and the latest verdict for display. Absent until run.
  heliosSpacingCheck?: {
    status: 'idle' | 'running' | 'done' | 'error';
    medianSpacing?: number;   // median NN distance (m) of in-grid points
    ratio?: number;           // lmax / medianSpacing the verdict was computed at
    likelyBridging?: boolean; // true when the ratio suggests the run is bridging
    message?: string;         // human-readable verdict / error
  };
  // Plant-specific fields (for Helios plants)
  isPlant?: boolean;
  plantType?: string;
  plantAge?: number;
  plantPosition?: { x: number; y: number; z: number };  // Position for regeneration
  plantSeed?: number;  // Random seed for reproducible regeneration
  // Beta leaf-inclination distribution the plant was steered toward (backend
  // LeafInclinationSpec). Sent again on every rebuild -- age scrub, growth
  // animation, GIF -- or the rebuilt plant would silently revert to the model's
  // own leaf angles. Absent = the model's own.
  plantLeafInclination?: { beta_mu: number; beta_nu: number };
  plantSessionId?: string;  // Session ID for stateful time-stepping (keeps plant consistent across ages)
  regenerationKey?: number;  // Counter that increments on each regeneration to force React remount
  heliosXml?: string;  // Plant structure XML for Helios simulation export
  plantMaterials?: PlantMaterialDef[];  // Materials with textures for plant rendering
  // Ids (into `data.groupNames`) of object groups whose eye is off in the
  // Meshes panel. View state like `visible`: not undoable, saved with the project.
  hiddenGroups?: number[];
  // Canopy-specific: grid dimensions when this plant mesh is a multi-plant canopy.
  // Drives the display name (e.g. "bean canopy 3×3 (30d)"); absent for single plants.
  plantCanopy?: { countX: number; countY: number; plantCount: number };
  // Voxel-specific: per-axis grid subdivision count for the PyHelios LiDAR grid.
  // Only set on shape-voxel meshes; renders as a wireframe overlay when any axis > 1.
  gridSubdivisions?: { x: number; y: number; z: number };
  // Voxel-grid "snap to ground": per-(x,y)-column vertical offsets that make the
  // grid follow a DEM surface. Computed ONCE by the backend (/api/lad/snap-grid),
  // rendered as the displaced grid in the viewport, AND sent verbatim to the LAD
  // inversion (HeliosGrid.column_offsets) — so the viewport and the backend run on
  // exactly the same geometry. `columnOffsets` is row-major [j*nx + i], length
  // nx*ny, in WORLD-z meters (added to the regular lattice). `keptMask` marks
  // columns inside the DEM footprint (0 = dropped: not drawn, not inverted).
  // Cleared whenever the grid's transform or subdivisions change (offsets would be
  // stale). Absent => flat grid.
  gridGroundSnap?: {
    columnOffsets: Float32Array;   // len nx*ny, row-major [j*nx+i], world-z meters
    keptMask: Uint8Array;          // len nx*ny; 0 = dropped column
    demMeshId: string;             // provenance: which DEM it was snapped to
    safetyFraction: number;
    // Transform signature (the grid's center/size/rotation/subdivisions) at snap
    // time, so a reactive guard can auto-clear the snap the moment the grid is
    // moved/resized/rotated/re-divided — the offsets would otherwise be stale.
    // Format: "cx,cy,cz|sx,sy,sz|rotZ|nx,ny,nz" (see gridSnapSignature()).
    signature: string;
  };
  // Set on shape-plane meshes. A flat plane is usually placed at the ground
  // (z=0), coplanar with the ground grid; this flags the renderer to apply a
  // depth polygon-offset so it doesn't z-fight the grid.
  isPlane?: boolean;
  // DEM-only (method === 'dem'): the regular elevation grid behind the surface
  // mesh, kept so the raster-export path can write ESRI ASCII / GeoTIFF (the
  // triangulated surface alone has lost the grid structure). `z` is row-major
  // (ny*nx), row 0 = min y, NaN for voids; `origin` is the lower-left corner in
  // display coords and `worldShift` recovers true-world coordinates for
  // georeferencing.
  demGrid?: {
    z: Float32Array;
    nx: number;
    ny: number;
    cellSize: number;
    origin: [number, number];
    worldShift: [number, number, number];
    crsEpsg?: number | null;
  };
  // DEM-only (method === 'dem'): which surface product this is. Shown as the
  // mesh-row badge. Absent on older/legacy DEM meshes → 'dtm'.
  demSurfaceType?: 'dtm' | 'dsm' | 'chm';
  // DTM-only: the scalar LAYERS this surface carries (name → layer grid + per-vertex
  // values + range + label). The user colors the terrain by the selected layer
  // (see selectedMeshLayer) and exports any of them as a raster. Includes
  // 'elevation' so every band is handled uniformly.
  demLayers?: Record<string, DemLayer>;
  // Crown-fit-only (method === 'crown'): the per-crown metrics from /api/fit/crown
  // (tree height, crown volume, center, dimensions, …). Present iff this mesh is a
  // fitted crown; drives the metrics block in the Meshes panel and the CSV export.
  // `crownShape` / `crownTreeId` are provenance shown in the row.
  crownMetrics?: import('../utils/backendApi').CrownMetrics;
  crownShape?: string;
  crownTreeId?: number;
}

// Short human-readable label for each DEM surface product, shown as the mesh-row
// badge so DTM / DSM / CHM are distinguishable at a glance.
export const DEM_SURFACE_LABELS: Record<NonNullable<MeshEntry['demSurfaceType']>, string> = {
  dtm: 'Terrain (DTM)',
  dsm: 'Surface (DSM)',
  chm: 'Canopy height (CHM)',
};

// Order the DTM's scalar layers appear in the "Color by" dropdown and export
// picker. Names must match the backend `_DEM_LAYER_NAMES`.
export const DEM_LAYER_ORDER = [
  'elevation', 'hillshade', 'slope', 'aspect',
  'point_density', 'return_density', 'intensity',
] as const;

// Human-readable label for a triangulation method, used in the default mesh
// name and the provenance readout.
export const TRIANGULATION_METHOD_LABELS: Record<TriangulationMethod, string> = {
  ball_pivoting: 'Ball-pivoting',
  poisson: 'Poisson',
  alpha_shape: 'Alpha-shape',
  delaunay: 'Delaunay',
  helios: 'Helios',
  dem: 'DEM',
  crown: 'Crown',
};

// The label shown for a mesh in the scene list, delete confirm, and export panel.
// A user-assigned `name` wins; otherwise plants show type/age (or canopy grid),
// triangulated meshes show their method + "triangulation" + source filename
// (e.g. "Poisson triangulation (tree.xyz)", "Helios triangulation") — the word
// "triangulation" disambiguates a Helios *triangulation* mesh from a Helios
// *plant model* — and any other mesh falls back to its source filename, then a
// generic "Mesh".
// `sourceFileName` is the imported/triangulated source cloud's filename when known.
export function meshDisplayName(mesh: MeshEntry, sourceFileName?: string): string {
  if (mesh.name) return mesh.name;
  if (mesh.isPlant) {
    return mesh.plantCanopy
      ? `${mesh.plantType} canopy ${mesh.plantCanopy.countX}×${mesh.plantCanopy.countY} (${mesh.plantAge}d)`
      : `${mesh.plantType} (${mesh.plantAge}d)`;
  }
  // Meshes built by triangulation carry params; name them after the method so
  // they're distinguishable from imported OBJ meshes, plant models, and each other.
  if (mesh.triangulationParams) {
    const label = TRIANGULATION_METHOD_LABELS[mesh.method] ?? 'Triangulated';
    const base = `${label} triangulation`;
    return sourceFileName ? `${base} (${sourceFileName})` : base;
  }
  if (mesh.isPlane) return 'Plane';
  return sourceFileName || 'Mesh';
}

// Like meshDisplayName, but disambiguates auto-generated names that collide
// across the scene by appending " (2)", " (3)", … in list order. Only
// AUTO names participate: a user-renamed mesh (mesh.name set) keeps its exact
// text and never gets a suffix, nor does it bump the counter for others. The
// first mesh of a given auto-name stays bare; each later duplicate gets the
// next ordinal. Numbering is positional, so deleting an earlier duplicate
// renumbers the rest — acceptable since these are throwaway defaults the user
// can rename. `allMeshes` must be the full scene list in display order;
// `fileNameFor` resolves a mesh's source-cloud filename (or undefined).
export function meshDisplayNameFor(
  mesh: MeshEntry,
  allMeshes: MeshEntry[],
  fileNameFor: (m: MeshEntry) => string | undefined,
): string {
  const base = meshDisplayName(mesh, fileNameFor(mesh));
  // A user-assigned name is taken verbatim — no collision numbering.
  if (mesh.name) return base;
  // Count how many earlier auto-named meshes share this exact base name.
  let priorCollisions = 0;
  for (const m of allMeshes) {
    if (m.id === mesh.id) break;
    if (m.name) continue;  // manual names don't collide with autos
    if (meshDisplayName(m, fileNameFor(m)) === base) priorCollisions++;
  }
  return priorCollisions === 0 ? base : `${base} (${priorCollisions + 1})`;
}

// Skeleton data from extraction
export interface SkeletonData {
  points: Float32Array;  // x, y, z interleaved
  edges: number[][] | null;  // [[from_idx, to_idx], ...] - connections between points
  branchOrders: number[] | null;  // Branch order (Strahler number) for each point
  maxBranchOrder: number;  // Maximum branch order in the skeleton
  diameters: Float32Array | null;  // diameter at each point
  pointCount: number;
  totalLength: number;
}

// Skeleton entry with metadata
export interface SkeletonEntry {
  id: string;
  sourceCloudId: string;
  data: SkeletonData;
  visible: boolean;
  color: string;
}

// A built QSM (Quantitative Structure Model): cylinders + shoots + metrics from
// /api/qsm/build, plus per-entry display state. The cylinder/shoot/metrics shapes
// mirror the backend response types in utils/backendApi.ts.
export interface QSMEntry {
  id: string;
  // The scan this QSM is anchored to. For an aggregate QSM (fused from several
  // multi-view scans of one tree) this is the FIRST contributing scan, and
  // sourceLabel overrides the displayed name; visibility/lookup still resolve
  // through this id.
  sourceCloudId: string;
  // Display name override. Set for aggregate QSMs ("Fused 2 scans: A + B"); when
  // absent the results panel falls back to the source scan's fileName.
  sourceLabel?: string;
  // The worldShift the cylinder coordinates are expressed against, for a QSM with
  // no source scan to read it from (i.e. one imported from a CSV — a built QSM
  // resolves it through sourceCloudId instead). Cylinders are always WORLD-frame;
  // the renderer subtracts this to place them in the scene's stored frame. Without
  // it an imported QSM built from a UTM cloud renders ~thousands of km away.
  worldShift?: [number, number, number] | null;
  // Raw backend response payload (cylinders, shoots, metrics, counts).
  cylinders: import('../utils/backendApi').QSMCylinder[];
  shoots: import('../utils/backendApi').QSMShoot[];
  metrics: import('../utils/backendApi').QSMMetrics | null;
  visible: boolean;
  // Phase-1 procedural foliage: leaves placed on the terminal shoots, as a
  // pre-flattened textured mesh (rendered via TexturedPlantMesh). Set once the
  // Add Leaves tool runs; absent until then.
  leaves?: {
    data: MeshData;
    plantMaterials?: PlantMaterialDef[];
    leafCount: number;
    // The originating Phase-1 placement request, kept so Phase 2 ("Adjust Leaf
    // Angles") can re-place the leaves identically before matching their angles
    // to a measured distribution. Absent for leaves placed before this field existed.
    request?: import('../utils/backendApi').QSMLeavesRequest;
  };
  leavesVisible?: boolean;
}

// A single voxel of a leaf-area-density result. center/size are world-space;
// lad is leaf area density (m²/m³); gtheta is the per-cell G-function;
// hitCount is how many points fell inside (0 = empty cell).
export interface LADVoxel {
  index: number;
  center: [number, number, number];
  size: [number, number, number];
  leafArea: number;   // m²
  lad: number;        // m²/m³
  gtheta: number;
  hitCount: number;
  // Pimont et al. (2018) per-voxel sampling uncertainty. Absent when undefined
  // for the cell. Carried through the model but not surfaced in the hover tooltip
  // (single-voxel intervals are wide/unreliable; the panel shows the group CI).
  beamCount?: number;
  relativeDensityIndex?: number;
  meanPathLength?: number;        // m
  ladVariance?: number;           // (1/m)²
  ladStd?: number;                // sqrt(ladVariance)
  ciValid?: boolean;
  leafAreaCiLower?: number;       // m²
  leafAreaCiUpper?: number;       // m²
  // Whether Beer's law actually SOLVED here. Helios returns NaN for an unsolved
  // (occluded) voxel and the backend squashes it to 0, so `lad === 0` alone can't
  // tell "no beam ever reached this" from "genuinely empty air". Export gates on
  // this: unsolved voxels become NoData rather than zeros, which would otherwise
  // bias any mean LAD / LAI computed downstream. Absent on legacy results.
  solved?: boolean;
  // Total probed beam path through this voxel (m) = beamCount x meanPathLength.
  pathLengthTotal?: number;
  // True => the voxel was not probed well enough for its inversion to be trusted
  // (Soma, Pimont & Dupuy 2021). This is the flag that actually fires: `solved` is
  // nearly always true because Helios writes a hard 0 for a beam-starved voxel
  // rather than NaN, so it would otherwise read as a confident measured zero.
  // Renderers must draw these distinctly from empty air; aggregates must exclude them.
  underSampled?: boolean;
  // True => `lad` here is an INTERPOLATION (LAD-kriging) over neighboring reliable
  // voxels, not a measurement. Never counted into a measured total.
  ladFilled?: boolean;
  // ---- Leaf / wood split ---------------------------------------------------
  // Present only when the source cloud carried a wood/leaf classification (run
  // Segment Wood / Leaf first). When present, `lad`/`leafArea` above hold the
  // LEAF-only part, so every existing reader keeps its meaning.
  //
  // The two densities use different, deliberate conventions and both mean "area
  // that intercepts light": `lad` is one-sided leaf area per m³, `wad` is TOTAL
  // woody SURFACE area per m³. Hence pad === lad + wad, and LAI + WAI = PAI.
  wad?: number;              // m²/m³
  woodArea?: number;         // m²
  pad?: number;              // lad + wad
  // Wood share of this voxel's classified interceptions — what the split is made
  // on. An unbiased estimator of the extinction ratio for well-mixed media.
  woodFraction?: number;
  woodHitCount?: number;
  leafHitCount?: number;
  woodGtheta?: number;       // pooled per cloud, not per voxel
  // ---- Multi-return correction (present only when it was requested and applied) --
  // First-return LAD, and first-return LAD / kappa: the equal-weighting `lad` above
  // corrected for the multi-return bias. Absent where first returns could not
  // resolve the voxel. With a leaf/wood split these are pre-split (all surfaces).
  ladFirst?: number;
  ladCorrected?: number;
}

// A leaf-area-density result: a 3D grid of voxels each carrying an LAD scalar.
// Kept separate from MeshEntry (which is triangle/vertex oriented) — LAD is
// rendered as instanced translucent voxel cells colored by the shared colormap.
export interface LADResultEntry {
  id: string;
  sourceScanIds: string[];   // provenance: which scans produced it
  voxels: LADVoxel[];
  nx: number;
  ny: number;
  nz: number;
  bounds: { min: [number, number, number]; max: [number, number, number] };
  // Azimuthal rotation of the grid box about +z (degrees). Non-zero when the LAD
  // was run in a rotated voxel grid. Helios returns voxel centers UNROTATED (the
  // azimuthal rotation is stored per-cell and honored only in its physics, not in
  // getCellCenter), so the renderer must rotate each center about `gridCenter` by
  // this angle AND orient each cube by it — exactly as Helios's own visualizer
  // does (rotatePointAboutLine about the anchor). Absent/0 = axis-aligned.
  gridRotationDeg?: number;
  // World-space grid center — the pivot the voxel centers are rotated about when
  // gridRotationDeg is non-zero. Absent => no rotation needed (or legacy result).
  gridCenter?: [number, number, number];
  // Which Beer's-law weighting actually ran: 'single' (discrete) or 'multi'
  // (full-waveform, beams grouped + misses gap-filled). Derived from the
  // backend's authoritative detection, not the requested return type.
  returnMode: 'single' | 'multi';
  visible: boolean;
  color: string;             // fallback/solid swatch in the object list
  // Colorbar domain override; undefined => auto from the voxel LAD range.
  ladMinOverride?: number;
  ladMaxOverride?: number;
  hideEmpty: boolean;        // hide cells with lad<=0 / hitCount===0
  // Which density the voxels are COLORED by: 'lad' (one-sided leaf area, the
  // default and the historical behavior), 'wad' (total woody surface area) or
  // 'pad' (their sum). Only offered when `wood.hasWood`; absent means 'lad'.
  // Purely a display choice — it changes nothing about the stored values.
  displayField?: 'lad' | 'wad' | 'pad' | 'lad_corrected';
  // The multi-return correction, when the run asked for it: what it measured
  // (kappa and its diagnostics) or why it refused. Mirrors the backend block.
  multireturnCorrection?: LADMultireturnCorrection;
  // The mesh behind G(theta) when the run was too large to show it: the limits it was
  // cut at and how many triangles were left. Otherwise the mesh is in the Meshes list.
  hiddenMesh?: { lmax: number; lmaxEstimated: boolean; maxAspectRatio: number; triangles: number };
  opacity: number;           // 0..1 cell translucency
  // Group-scale Pimont (2018) uncertainty summary over solved voxels — the
  // recommended aggregate, shown in the result panel. Absent for results
  // computed before this field existed (backward compat).
  uncertainty?: {
    elementWidth: number;       // m
    confidenceLevel: number;    // e.g. 0.95
    groupCiValid: boolean;
    groupLadMean?: number;      // m²/m³
    groupLadCiLower?: number;   // m²/m³
    groupLadCiUpper?: number;   // m²/m³
  };
  // Leaf/wood split summary. Absent (or hasWood false) => the source cloud had
  // no wood/leaf classification and every voxel's wood field is undefined.
  // `gtheta` is the wood projection coefficient applied and `gthetaSource` says
  // whether it was MEASURED from the triangulation's branch axis ('mesh') or
  // ASSUMED ('default'). The panel must never let an assumption read as a
  // measurement, so both travel together. `axisTriangles` is the evidence
  // behind a measured value.
  wood?: {
    hasWood: boolean;
    totalWoodArea?: number;    // m², measured voxels only
    gtheta?: number;
    gthetaSource?: string;
    axisTriangles?: number;
  };
  // ---- Export support ----------------------------------------------------
  // These exist so a result can be written out faithfully; nothing renders them.
  //
  // THE FRAME TRAP: `voxels[].center`, `bounds` and `gridCenter` above are all in
  // the STORED frame, because buildLADRequest deliberately sends scan origins,
  // the grid and the DEM with worldShift SUBTRACTED so they agree with the
  // session's stored points. World = stored + worldShift. Any export writing
  // georeferenced coordinates MUST add it back (as the DEM raster export does);
  // forgetting puts the raster hundreds of km from the scan.
  worldShift?: [number, number, number];
  // EPSG of the source scans when they all agree, else null. From the backend
  // (CloudSession.crs_epsg), not re-derived here.
  crsEpsg?: number | null;
  // Full grid extents [x, y, z] in meters. Needed for the .vox header and to
  // recover the cell size (grid_size / (nx, ny, nz)) — the response has no
  // explicit cell-size field.
  gridSize?: [number, number, number];
  // A snapped ("follow terrain") grid has per-column z offsets, so its voxels are
  // NOT a regular lattice and cannot be written as a raster. Together with
  // gridRotationDeg this gates the GeoTIFF option.
  terrainFollow?: boolean;
  droppedColumns?: number;
  totalLeafArea?: number;     // m², summed over MEASURED voxels (excludes filled)
  // Occlusion screening summary. Absent on results computed before this existed.
  occlusion?: {
    thresholdM: number;       // total-probe-length threshold actually applied (m)
    underSampledCount: number;
    filledCount: number;
    byLayer: number[];        // under-sampled voxels per z-level, 0 = lowest
    filledLeafArea: number;   // m², interpolated — reported apart from the total
    fillMethod?: 'kriging' | 'layer_mean' | 'none';
  };
  // Resolved G(theta) per z-level when a vertical-profile override was used.
  gthetaProfile?: number[];
}

// Color mapping modes
// 'per-scan' = each scan colored by its own swatch (the same color shown
// next to the scan in the side panel). Implemented internally as a 'single'
// render with a different singleColor per cloud. Default for newly loaded
// scans since it tells you at a glance which points came from which scanner.
export type ColorMode = 'x' | 'y' | 'height' | 'intensity' | 'rgb' | 'single' | 'per-scan' | 'scalar';

// Shape types for shape creator
export type ShapeType = 'voxel' | 'cylinder' | 'sphere' | 'cone' | 'plane';

// Filter range for a single field. Continuous fields use [min, max]; a
// categorical field (e.g. ground_class / tree_instance) instead sets
// `selectedClasses` — the integer class ids to KEEP — and the backend filters by
// set membership rather than a range. min/max still carry the field's full
// extent so a disabled/cleared filter has sensible bounds.
export interface FilterRange {
  min: number;
  max: number;
  enabled: boolean;
  selectedClasses?: number[];
  /** Drop these classes, keep every other value (including classes nobody
   *  listed). Used to hide classes in the label tool. */
  excludedClasses?: number[];
}

// All filters for a point cloud
export interface CloudFilters {
  x: FilterRange;
  y: FilterRange;
  z: FilterRange;
  intensity?: FilterRange;
  scalarFields: Record<string, FilterRange>;
}
