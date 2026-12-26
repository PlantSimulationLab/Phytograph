import { useEffect, useMemo, useRef, useState } from 'react';
import { useThree } from '@react-three/fiber';
import { PointCloudOctree, PointColorType, PointSizeType, ClipMode, createClipBox } from 'potree-core';
import * as THREE from 'three';
import { ColormapName, isDiscreteColormap, sampleColormap } from '../../../lib/colormaps';
import { categoricalSchemeForCloud, buildCategoricalGradientStops, UNKNOWN_CLASS_COLOR, type CategoricalScheme } from '../../../lib/classification';
import { categoricalTexels, discreteColormapScheme } from '../../../lib/categoricalTexture';
import type { CloudFilters, OverlayColumn, PointCloudData } from '../../../lib/pointCloudTypes';
import { fetchSessionColumn, fetchSessionColumnRows } from '../../../utils/backendApi';
import {
  applyOverlayColumnsToVisibleNodes, loadOverlayColumn, overlayReadyKey, requestTileColumnsForVisibleNodes,
  tileColumnGroups, tileColumnsComplete, type OverlayColumnValues,
} from './octreeOverlayColumns';
import { resolveOctreeFilterSpec, mergeOctreeFilterSpecs, EMPTY_FILTER_SPEC, withHiddenLabelClasses } from '../../../lib/octreeFilterSpec';
import { ORIG_INTENSITY_ATTRIBUTE } from '../../../lib/pointPick';
import { isWideOctreeAttribute } from '../../../lib/octreeWideAttributes';
import { getPotreeManager, OctreeRequestManager, registerOctreeForFrame } from '../potreeManager';
import { applyOctreePose } from './octreePose';
import type { OctreePose } from '../../../lib/octreePoseCompose';
import { basePointSize, installCoverageFill } from './octreeCoverageFill';
import {
  applyCropMaskToVisibleNodes,
  clearCropMaskFromVisibleNodes,
  visibilityMaskKey,
  type CropMaskRule,
  publishCropMaskStats,
  octreeMaskStatsKey,
} from './octreeCropMask';
import {
  applyLabelOverlayToVisibleNodes,
  LABEL_ATTRIBUTE,
  clearLabelOverlayFromVisibleNodes,
  type LabelOverlayState,
} from './octreeLabelOverlay';

// =====================================================================
// Octree streaming (0.3.0+)
// =====================================================================
// Renders a point cloud whose source of truth is an on-disk Potree 2.0
// octree (metadata.json + hierarchy.bin + octree.bin in the backend's
// cache dir). Tiles stream into the GPU via the `app://octree/...`
// protocol registered in src/main/octreeProtocol.ts. This replaces the
// flat-Float32Array path for any cloud large enough to hit V8's heap
// limit — the renderer never holds more than the visible point set
// (capped by pointBudget).

// Silence potree-core's "loaded node with 0 bytes: rN" console.warn.
// PotreeConverter legitimately writes zero-byte hierarchy entries (octants
// whose points all landed in children after subsampling, or empty leaves
// kept for structure — a 13 M-point scan has hundreds of them), and
// potree-core handles them correctly (empty geometry, renders nothing) but
// warns unconditionally for each one, flooding the dev console on import.
// The warn is buried in its bundle with no opt-out, so filter that exact
// message and pass everything else through untouched. The marker keeps the
// wrapper from stacking when Vite HMR re-evaluates this module.
const POTREE_WARN_FILTER = Symbol.for('phytograph.potreeWarnFilter');
if (!(console.warn as unknown as Record<symbol, boolean>)[POTREE_WARN_FILTER]) {
  const originalWarn = console.warn.bind(console);
  const filtered = (...args: unknown[]) => {
    if (typeof args[0] === 'string' && args[0].startsWith('loaded node with 0 bytes:')) return;
    originalWarn(...args);
  };
  (filtered as unknown as Record<symbol, boolean>)[POTREE_WARN_FILTER] = true;
  console.warn = filtered;
}

export interface OctreePointCloudProps {
  data: PointCloudData;  // must have data.octree set
  pointSize?: number;
  colorMode?: 'rgb' | 'intensity' | 'height' | 'single' | 'scalar';
  // When colorMode is 'scalar', the on-disk attribute slug to color by
  // (e.g. 'Reflectance_dB'). Matches a key in data.octree.attributeRanges and
  // a named THREE.Float32 BufferAttribute on each loaded tile geometry.
  selectedScalarField?: string;
  singleColor?: string;
  // Active colormap selected in the UI (viridis, plasma, etc.). When
  // colorMode is 'height' or 'intensity' we build a potree-core
  // IGradient from this and assign it to the material — without this,
  // the cloud uses potree-core's default rainbow gradient instead of
  // matching the toolbar selection (and the colorbar overlay).
  colormap?: ColormapName;
  // User-overridden colorbar range (toolbar's Min/Max inputs). When
  // set, override the data-derived heightMin/Max + intensityRange so
  // the on-screen gradient sweeps over the user's chosen window
  // instead of the cloud's natural extrema.
  rangeMin?: number;
  rangeMax?: number;
  // Optional AABB clip volume. When set, points outside the box are
  // discarded by the shader on the GPU — no re-fetch, no re-mount, runs
  // at frame rate. Used for the live crop preview while the user drags
  // the gizmo. Apply still goes through the backend re-conversion so the
  // final cropped octree is full-resolution. `invert=true` flips the
  // semantic to "discard points INSIDE the box" so the preview matches
  // the Crop tool's invert checkbox.
  clipBox?: {
    min: THREE.Vector3;
    max: THREE.Vector3;
    invert?: boolean;
  } | null;
  // Optional clip-box volumes — the live erase-brush preview. Each entry is the
  // world→box transform of an oriented box (camera-aligned, square cross-section,
  // extruded deep along the view axis) so painting a square stamp removes the
  // points behind it. potree-core's shader ORs all boxes together (a point is
  // "inside" if it falls within ANY box); under CLIP_INSIDE it culls them on the
  // GPU at frame rate, matching the screen-space squares the strokes commit on
  // Apply (crop_octree squares_union region). Mutually exclusive with `clipBox`
  // — the material has one `clipMode`, so the two are resolved into a single
  // `clipState` (crop box wins) by the clip-arbitration memo below, which is
  // the ONLY place clipMode is written. We take the box transform matrix and
  // derive the inverse the shader needs there, keeping potree-core's IClipBox
  // detail out of the parent.
  clipBoxes?: Array<{ matrix: THREE.Matrix4 }> | null;
  // Exact per-point crop preview for a SCREEN-SPACE region (freeform polygon,
  // or a rect drawn from an arbitrary camera). Those regions aren't boxes, so
  // the GPU clip volume above can't express them and potree's material has no
  // per-point discard to drive — the predicate runs on the CPU over the loaded
  // tiles instead, and rejected points are hidden with an index buffer (see
  // octreeCropMask.ts). Box crops keep using `clipBox`: it's exact for an AABB
  // and runs on the GPU at frame rate, which matters while the gizmo drags.
  //
  // A STACK of clauses, all of which a point must satisfy to draw: the crop
  // being drawn right now, plus every crop already applied to this cloud whose
  // octree rebuild is still catching up in the background. Each clause's
  // `predicate` takes WORLD coordinates and returns "inside the region";
  // `invert` flips it for Keep-Outside; `key` changes whenever that clause's
  // region changes and is what triggers a re-mask — pass stable strings.
  // Null or empty hides nothing.
  cropMask?: readonly CropMaskRule[] | null;
  /**
   * Live filter preview. The Filter panel's committed ranges for THIS cloud;
   * points failing any enabled one are hidden through the same per-point mask
   * the crop preview uses (they share the geometry index, so they must).
   *
   * Undefined/no-enabled-filter hides nothing. Unlike the crop preview this
   * does NOT cap the LOD — a filter is static between edits, so it can preview
   * at the full point budget (see the note in octreeCropMask.ts).
   */
  filters?: CloudFilters | null;
  /**
   * A COMMITTED filter whose octree has not caught up yet
   * (`CloudEditState.committedFilters`): the points it excludes are already
   * deleted on the backend, but the octree on screen still holds them until
   * the background rebuild swaps it out. Drawn through the same mask as
   * `filters`, ANDed with it, so a live preview opened meanwhile composes on
   * the committed result rather than re-showing the removed points.
   */
  committedFilters?: CloudFilters | null;
  /**
   * A committed filter the edit state has already retired because the rebuilt
   * octree without its points has LANDED, but which that octree is not yet
   * drawn: it stages off-scene while this one, still holding the points, stays
   * on screen. ANDed in like `committedFilters` until the handover attaches.
   */
  handoverFilters?: CloudFilters | null;
  /**
   * A split child drawn from its PARENT's octree (`CloudEditState.drawnFrom`):
   * the class mask that keeps only its own points. ANDed in like the others.
   */
  viewFilters?: CloudFilters | null;
  /**
   * Live manual-labeling preview, read through a REF.
   *
   * A label change cannot be shown the way a deletion can: deletions are a GPU
   * clip volume, but class values are baked into octree.bin at conversion time,
   * so a repaint is invisible until a rebuild (minutes). The overlay paints a
   * per-tile label column client-side instead — see octreeLabelOverlay.ts.
   *
   * A ref, not a prop value, because the hover/stroke list changes far more
   * often than this 900-line component should re-render — the same reason
   * `frameStateRef` exists.
   */
  labelOverlayRef?: React.MutableRefObject<LabelOverlayState | null> | null;
  /** Octree attribute holding COMMITTED labels, so a post-commit tile starts
   *  from the baked values rather than blank. */
  labelCommittedSlug?: string | null;
  /** Cloud id the overlay's E2E stats are filed under (`__labelOverlayByCloud`). */
  labelStatsId?: string;
  /** Palette positions of label classes the user has HIDDEN (the label tool's
   *  eye). Their points are dropped by the per-point visibility mask, composed
   *  with any crop or filter rather than written separately. */
  labelHiddenIndices?: readonly number[] | null;
  /** Categorical scheme for the overlay's dense INDEX values, so the points and
   *  the legend agree while previewing. Null when not labeling. */
  labelIndexScheme?: { attribute: string; classes: Array<{ value: number; label: string; color: [number, number, number] }> } | null;
  /**
   * Cross-section slab, as world-space half-space planes (see
   * lib/crossSection.ts `slabToPlanes`). When set, points outside the slab are
   * culled on the GPU so the user works in a thin, unoccluded section.
   *
   * Planes rather than a clip BOX on purpose: they AND-intersect and can only
   * clear `insideAny`, so they compose with the rest of the clip system instead
   * of fighting it — and, unlike a box, they do not trip the crop preview's
   * LOD/point-budget reduction. A section must render at FULL resolution: the
   * whole argument for the workflow is that the slab already bounds the point
   * count (this is what ArcGIS does), so degrading it would defeat the purpose.
   */
  slabBoxMatrix?: THREE.Matrix4 | null;
  /**
   * The same slab box, but GHOSTING instead of clipping: points inside draw in
   * their own color and points outside draw gray. Used while a section is
   * suspended ("Show full cloud"), so the whole cloud is visible for context
   * and the user can still see where the section sits. Ignored when
   * `slabBoxMatrix` is set — a clipping slab wins.
   */
  slabGhostMatrix?: THREE.Matrix4 | null;
  // World-space translation for this cloud (the Translate tool / T-modal value).
  // The PointCloudOctree is attached directly to the scene root (not inside the
  // parent's React `<group position>`), so the group transform does NOT reach it
  // — we have to set the offset on the octree object itself. Defaults to origin.
  translation?: { x: number; y: number; z: number };
  // World-space draft ROTATION (Euler XYZ, DEGREES) from the Transformation tool,
  // applied about `pivot`. Like `translation` it's a render-only preview baked on
  // OK. Because the octree lives on the scene root we compose it into the object's
  // matrix (position alone can't carry a pivot rotation). Defaults to no rotation.
  rotation?: { x: number; y: number; z: number };
  // World-space pivot the rotation turns about (scene origin, or the cloud's bbox
  // center when none is set). Ignored when rotation is zero. Defaults to origin.
  pivot?: { x: number; y: number; z: number };
  // The full WORLD pose when it is affine (a draft or committed SCALE) — see
  // `OctreePose.matrix`. When set it replaces translation/rotation/pivot for
  // placing the octree; those stay passed for the readers that only need to
  // know "is this cloud posed at all".
  poseMatrix?: THREE.Matrix4 | null;
  /** The pose for a given octree id. Asked only while the octree on screen is not
   *  yet the one `data` names (a replacement is streaming in). */
  poseForCacheId?: (cacheId: string) => OctreePose;
  // Render-only display offset (Layer 2 precision safety net). The whole scene
  // renders at (world − displayOffset) so large UTM coordinates land near the
  // origin. The octree attaches to the scene root, so — like `translation` — the
  // offset must be applied to pco.position directly. potree node-local positions
  // are already small float32 (re-origined server-side before tiling), so this is
  // a pure float64 placement: no buffer rewrite, no precision concern. Defaults
  // to origin (small-coord scenes are unaffected).
  displayOffset?: { x: number; y: number; z: number };
  // Fired once, the first time LOD tiles have actually streamed in for this
  // mount. The parent uses it to force a single fresh-material remount so a
  // cloud that mounted directly into a gradient color mode recompiles its
  // shader with geometry present (see octreePaintGen in PointCloudViewer).
  onFirstTilesReady?: () => void;
  // Hands the live PointCloudOctree to the parent (and null on unmount) so the
  // erase-brush gizmo can call octree.pick(...) to anchor the brush to the
  // hovered surface point. The instance lives inside this component's load
  // effect; this is the narrowest way to expose it without plumbing the potree
  // manager's internals through React.
  onOctreeReady?: (octree: PointCloudOctree | null) => void;
  // Fired when an octree is actually ATTACHED to the scene — i.e. on screen —
  // with its cache id. Not the same moment `data.octree.cacheId` changes: a
  // replacement stages off-scene first (see the loader effect), and anything
  // that must wait for the new octree to be VISIBLE (a label hold whose strokes
  // the new octree now carries) has to key on this instead.
  onOctreeDrawn?: (cacheId: string) => void;
  // Called when the octree files can't be loaded because they're absent on disk
  // (the app:// protocol handler 404s and the loader rejects). The parent owns
  // recovery: rebuild the octree from the source descriptor or surface an
  // actionable message. Invoked at most once per cacheId (guarded here) so a
  // genuinely unrecoverable cloud can't spin a rebuild loop.
  onOctreeMissing?: () => void;
  // An overlay column (`data.octree.overlayColumns`) could not be fetched: its
  // session is gone, or the column changed since this octree was handed over.
  // The parent rebuilds the cloud an octree of its own, which needs neither.
  onOverlayUnavailable?: () => void;
  // The overlay columns (`slug:token`) fetched and now written into every tile
  // this cloud loads. A label commit's hold waits for its column here.
  onOverlayColumnsReady?: (ready: string[]) => void;
}

// Point a tile geometry's `intensity` attribute at the named scalar
// attribute's buffer so the INTENSITY_GRADIENT shader path colors by it.
// The Potree 2.0 loader decodes every non-builtin octree attribute into a
// named Float32 BufferAttribute (geometry.attributes[field]); aliasing it
// into `intensity` is a zero-copy reference swap. Idempotent — re-running on
// an already-swapped geometry is a no-op (same buffer reference). Returns
// true if the geometry had the field (so callers can detect missing data).
//
// Before the first swap the REAL intensity buffer is re-registered under
// ORIG_INTENSITY_ATTRIBUTE. potree's picker reports a point's value for every
// named attribute on the geometry, so without this the point picker would read
// the aliased scalar and label it "intensity". It's another zero-copy
// reference (no second upload — three.js only uploads attributes the active
// shader program actually binds).
function swapScalarIntoIntensity(geometry: any, field: string): boolean {
  const src = geometry?.attributes?.[field];
  if (!src) return false;
  if (geometry.attributes.intensity !== src) {
    if (!geometry.attributes[ORIG_INTENSITY_ATTRIBUTE] && geometry.attributes.intensity) {
      geometry.setAttribute(ORIG_INTENSITY_ATTRIBUTE, geometry.attributes.intensity);
    }
    geometry.setAttribute('intensity', src);
  }
  return true;
}

// `isWideOctreeAttribute` (a `double` gps-time, an int64 …) lives in
// lib/octreeWideAttributes.ts, shared with the point picker: potree
// pre-normalizes those buffers into 0..1, and every reader has to undo it the
// same way. See the long note at the intensityRange assignment below.

// Cache-id handover (see the loader effect): a replacement octree is committed
// once its visible node set has been stable, with nothing loading, for this
// many consecutive frames...
const OCTREE_HANDOVER_STABLE_FRAMES = 3;
// ...or after this long regardless. A cloud that shows nothing (off-screen,
// fully clipped) never "settles", and its swap is invisible anyway.
const OCTREE_HANDOVER_TIMEOUT_MS = 2000;

// Walk an octree's currently-loaded tiles and apply the scalar→intensity
// buffer swap to each. Tiles stream in asynchronously, so this is called both
// from the material effect (already-loaded tiles) and per-frame (newly
// arrived tiles).
function applyScalarSwapToVisibleNodes(octree: any, field: string): void {
  const visible = octree?.visibleNodes;
  if (!Array.isArray(visible)) return;
  for (const node of visible) {
    const geom = node?.sceneNode?.geometry;
    if (geom) swapScalarIntoIntensity(geom, field);
  }
}

// Octree LOD level cap applied WHILE a crop box is previewing. Limiting the
// preview by point budget alone makes potree refine the highest-priority nodes
// deeply and leave the rest coarse — visibly uneven density (a sparse "notch"
// beside dense blobs). Capping the level instead makes potree render every
// region at one consistent level, so the reduced preview is uniform. Removed
// on exit.
//
// This is the UNIFORMITY knob, not the cost knob — cost is bounded by the
// point budget (resolveCropPreviewPointBudget), which potree enforces however
// deep the tree is allowed to go. That division matters because `maxLevel` is
// a HARD traversal cap: set it too low and it, not the budget, decides the
// point count, so raising the budget buys nothing on a deep cloud.
//
// It was 4, which did exactly that. Measured on a real cloud in this very
// file's history: capping at 4 dropped it from 42 loaded tiles to 3 (722k
// points to 143k). Combined with the old flat 150k budget, Box mode was
// decimated twice over — the "almost non-viewable while cropping" report. 6
// keeps the render uniform while leaving the budget in charge of the cost.
const CROP_PREVIEW_MAX_LEVEL = 6;

// How long the filter preview waits after the last edit before re-masking.
// Long enough that typing "12.5" is one mask pass rather than four, short
// enough to still read as live. The panel's own state is never debounced.
const FILTER_PREVIEW_DEBOUNCE_MS = 80;

// Module-level and frozen so `cropMask ?? EMPTY_CROP_MASK` is referentially
// stable: a fresh `[]` per render would re-run the mask effect (and its
// clear-then-reapply cleanup) on every parent render with no crop active.
const EMPTY_CROP_MASK: readonly CropMaskRule[] = Object.freeze([]);
// Same reasoning, for the overlay column lists.
const EMPTY_OVERLAY: readonly OverlayColumn[] = Object.freeze([]);
const EMPTY_OVERLAY_VALUES: readonly OverlayColumnValues[] = Object.freeze([]);

// True when the crop clip box provably yields an EMPTY result for this cloud —
// so the per-frame LOD update can be skipped and the cloud simply hidden.
//
// Why this matters: potree fills its point budget from UN-clipped nodes only
// (a node whose bbox misses the clip box is `continue`d before its points are
// counted). When the box excludes the whole cloud the budget never fills, which
// defeats the LOD early-out — potree keeps descending and streaming the region
// to try to reach the budget. On a large cloud that's the "ultra laggy the
// moment the crop box leaves the points" bug. Skipping the update kills it.
//
// Conservative by construction: returns true only when emptiness is CERTAIN
// from the AABBs (box disjoint from the cloud for keep-inside; box fully
// containing the cloud for keep-outside), so it can never hide points that
// should be visible. The clip box and the cloud's bounds share the
// (data-bounds + translation) world frame — display/base offsets are render-only
// and cancel in the shader, so they're irrelevant to this test.
function cropClipsEverything(
  clipBox: { min: THREE.Vector3; max: THREE.Vector3; invert?: boolean },
  bounds: { min: THREE.Vector3; max: THREE.Vector3 },
  translation: { x: number; y: number; z: number },
  rotation?: { x: number; y: number; z: number } | null,
  poseMatrix?: THREE.Matrix4 | null,
): boolean {
  if (poseMatrix) return false;  // affine pose: see below
  // Bail whenever ANY pose is active — rotation or translation.
  //
  // `bounds` is world and already carries every committed move, while the
  // `translation`/`rotation` passed in are the COMPOSED pose (draft + the stored
  // pose standing in for an un-re-tiled octree). Adding them to `bounds` counts
  // a committed move twice, so the test answers about a place the cloud is not:
  // a box sitting plainly over the cloud reads as disjoint and the cloud is
  // HIDDEN the moment the user opens Crop. Under rotation there is the separate
  // problem that the true extent is an oriented box.
  //
  // The whole value of this function is that its conservativeness is obvious at
  // a glance ("returns true only when emptiness is CERTAIN"), and it is a
  // LOD-lag optimization, not a correctness feature — so give up the rare win
  // rather than try to reconstruct which part of the pose `bounds` already has.
  const posed = (rotation && (rotation.x !== 0 || rotation.y !== 0 || rotation.z !== 0))
    || translation.x !== 0 || translation.y !== 0 || translation.z !== 0;
  if (posed) return false;
  const { x: tx, y: ty, z: tz } = translation;
  const bminx = bounds.min.x + tx, bminy = bounds.min.y + ty, bminz = bounds.min.z + tz;
  const bmaxx = bounds.max.x + tx, bmaxy = bounds.max.y + ty, bmaxz = bounds.max.z + tz;
  const { min, max } = clipBox;
  if (clipBox.invert) {
    // keep-outside (CLIP_INSIDE): empty iff the box fully contains the cloud.
    return min.x <= bminx && max.x >= bmaxx &&
           min.y <= bminy && max.y >= bmaxy &&
           min.z <= bminz && max.z >= bmaxz;
  }
  // keep-inside (CLIP_OUTSIDE): empty iff the box is disjoint from the cloud.
  return max.x < bminx || min.x > bmaxx ||
         max.y < bminy || min.y > bmaxy ||
         max.z < bminz || min.z > bmaxz;
}

/**
 * Rewrites potree's HIGHLIGHT_INSIDE clip mode into "gray out the outside".
 *
 * potree's own highlight adds red to the points INSIDE the clip volumes, which
 * is the opposite of what a suspended section wants: the slab should keep its
 * real colors and everything around it recede. The line only exists under
 * `#if defined clip_highlight_inside`, so installing this on a material in any
 * other clip mode changes nothing. Module-level on purpose: three.js keys the
 * program cache on `onBeforeCompile.toString()`, so one shared function means
 * one extra program, not one per cloud.
 */
function ghostOutsideShader(shader: { vertexShader: string }) {
  shader.vertexShader = shader.vertexShader.replace(
    'if (insideAny) { vColor.r += 0.5; }',
    'if (!insideAny) { vColor = vec3(0.3 + 0.2 * dot(vColor, vec3(0.299, 0.587, 0.114))); }',
  );
}

export function OctreePointCloud({
  data,
  pointSize = 2,
  colorMode = 'rgb',
  selectedScalarField,
  singleColor = '#a1a1aa',
  colormap = 'viridis',
  rangeMin,
  rangeMax,
  clipBox = null,
  clipBoxes = null,
  labelOverlayRef = null,
  labelCommittedSlug = null,
  labelStatsId,
  labelHiddenIndices = null,
  labelIndexScheme = null,
  slabBoxMatrix = null,
  slabGhostMatrix = null,
  cropMask = null,
  filters = null,
  committedFilters = null,
  handoverFilters = null,
  viewFilters = null,
  translation,
  rotation,
  pivot,
  poseMatrix = null,
  poseForCacheId,
  displayOffset,
  onFirstTilesReady,
  onOctreeReady,
  onOctreeDrawn,
  onOctreeMissing,
  onOverlayUnavailable,
  onOverlayColumnsReady,
}: OctreePointCloudProps) {
  const [octree, setOctree] = useState<PointCloudOctree | null>(null);
  const firstTilesFiredRef = useRef(false);
  // NOTE (first paint): there is deliberately NO extra shader rebuild here when
  // the first tiles land. The parent used to force a full REMOUNT at that moment
  // to cure a potree-core material bug, and the obvious replacement — re-running
  // the material effect in place — is worse than it looks: that effect calls
  // `updateShaderSource()` + `needsUpdate`, and three.js keys programs on the
  // shader SOURCE, so any run whose #defines differ links a brand-new GL program.
  // Those programs are released only by `material.dispose()`, which potree only
  // reaches from `PointCloudOctree.dispose()` — i.e. never, while the cloud is
  // alive (the LRU frees geometry only). So an extra per-cloud rebuild leaks a
  // program per cloud with no matching free; measured on the per-tree split it
  // cost the WebGL context outright (3 of 8 runs of segment-trees.spec.ts died,
  // 0 of 8 without it). The material is already kept correct without it: the
  // material effect runs on mount with the real props, and `afterUpdate` re-
  // asserts `sn.material = cur` on every visible node each frame.
  // Tracks the last crop-empty/hidden state so the E2E hook (__octreeCropHidden)
  // is only written on transition, not every frame.
  const cropHiddenRef = useRef<boolean | null>(null);
  // Ticks every time the material effect recreates the material. The
  // ClipBox effect depends on this so it re-applies the clip volume to
  // the fresh material instance — otherwise toggling color mode while a
  // crop preview is active would drop the ClipBox.
  const [materialVersion, setMaterialVersion] = useState(0);
  const manager = getPotreeManager();
  const { scene, gl } = useThree();
  // Point size is CSS px (see basePointSize); re-run the material effect when
  // the window moves to a display with a different pixel ratio.
  const dpr = useThree((s) => s.viewport.dpr);
  // The class-color texture this cloud's material samples (see below); kept
  // so a replacement or unmount frees the previous one.
  const categoricalTexRef = useRef<THREE.DataTexture | null>(null);
  useEffect(() => () => { categoricalTexRef.current?.dispose(); }, []);

  // Keep the latest onOctreeReady in a ref so the load effect (keyed on
  // cacheId) doesn't re-run when the parent passes a new callback identity.
  const onOctreeReadyRef = useRef(onOctreeReady);
  onOctreeReadyRef.current = onOctreeReady;
  const onOctreeDrawnRef = useRef(onOctreeDrawn);
  onOctreeDrawnRef.current = onOctreeDrawn;
  // Which cache id each loaded octree came from, for onOctreeDrawn.
  const cacheIdOfRef = useRef(new WeakMap<PointCloudOctree, string>());

  // Same ref pattern for the missing-octree callback, so the cacheId-keyed loader
  // effect doesn't re-run when the parent passes a new callback identity.
  const onOctreeMissingRef = useRef(onOctreeMissing);
  onOctreeMissingRef.current = onOctreeMissing;
  const onOverlayUnavailableRef = useRef(onOverlayUnavailable);
  onOverlayUnavailableRef.current = onOverlayUnavailable;

  // Overlay columns (see octreeOverlayColumns.ts): fetched once per token and
  // written into each tile as it loads. `overlayReady` holds the ones fetched
  // so far; keyed by the list's identity-free description so a re-render with
  // an equal list neither refetches nor re-masks.
  // Whole columns are fetched once; per-tile ones ('tile', too big for that)
  // as each tile loads — see octreeOverlayColumns.ts.
  const allOverlay = data.octree?.overlayColumns ?? EMPTY_OVERLAY;
  const allOverlayKey = allOverlay.map((c) => `${c.sessionId}|${c.slug}|${c.token}|${c.fetch}`).join(',');
  const overlayList = useMemo(
    () => allOverlay.filter((c) => c.fetch !== 'tile'),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [allOverlayKey]);
  const tileGroups = useMemo(
    () => tileColumnGroups(allOverlay),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [allOverlayKey]);
  const tileReadyKeys = useMemo(
    () => tileGroups.flatMap((g) => g.columns.map((c) => `${c.slug}:${c.token}`)),
    [tileGroups]);
  const overlayListKey = overlayList.map((c) => `${c.sessionId}|${c.slug}|${c.token}`).join(',');
  const [overlayReady, setOverlayReady] = useState<{ key: string; columns: OverlayColumnValues[] }>(
    { key: '', columns: [] });
  useEffect(() => {
    if (!overlayListKey) { setOverlayReady({ key: '', columns: [] }); return; }
    let live = true;
    Promise.all(overlayList.map((c) =>
      loadOverlayColumn(c, fetchSessionColumn).then((values) => ({ slug: c.slug, token: c.token, values })),
    )).then((columns) => {
      if (live) setOverlayReady({ key: overlayListKey, columns });
    }, (err) => {
      if (!live) return;
      console.warn(`Overlay column unavailable for ${data.octree?.cacheId}:`, err);
      onOverlayUnavailableRef.current?.();
    });
    return () => { live = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [overlayListKey]);
  const overlayColumns = overlayReady.key === overlayListKey ? overlayReady.columns : EMPTY_OVERLAY_VALUES;
  const onOverlayColumnsReadyRef = useRef(onOverlayColumnsReady);
  onOverlayColumnsReadyRef.current = onOverlayColumnsReady;
  // Ready = whole columns fetched, plus per-tile ones once every loaded tile
  // has its values (reported from the frame loop, below).
  const wholeReadyRef = useRef<string[]>([]);
  const tileReadyRef = useRef<string[]>([]);
  const reportOverlayReady = () => {
    const ready = [...wholeReadyRef.current, ...tileReadyRef.current];
    if (ready.length) onOverlayColumnsReadyRef.current?.(ready);
  };
  useEffect(() => {
    // After this commit's effects have written the columns into the loaded
    // tiles (the mask effect does so, and every later frame for new ones).
    wholeReadyRef.current = overlayColumns.map((c) => `${c.slug}:${c.token}`);
    reportOverlayReady();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [overlayColumns]);
  const tileReportedRef = useRef('');
  // A per-tile fetch that 404s/409s means the same as a whole one that does.
  const tileUnavailableRef = useRef('');
  const onTileUnavailable = () => {
    const key = tileReadyKeys.join(',');
    if (tileUnavailableRef.current === key) return;
    tileUnavailableRef.current = key;
    onOverlayUnavailableRef.current?.();
  };
  const overlayPending = !!overlayListKey && overlayReady.key !== overlayListKey;

  // The cacheId we've already reported as missing, so a load failure fires the
  // recovery callback at most once per octree — even if React re-runs the effect.
  // A rebuild produces a new mount (bumped paint generation) with a working
  // octree, so this guard never blocks a legitimate retry.
  const reportedMissingRef = useRef<string | null>(null);

  // Latest translation in a ref so the cacheId-keyed loader effect can seed the
  // initial position without taking `translation` as a dependency (which would
  // tear down and reload the whole octree on every drag tick).
  const translationRef = useRef(translation);
  translationRef.current = translation;

  // Same ref pattern for the draft rotation + pivot, so the loader effect seeds
  // the initial matrix without reloading the octree on every rotation tick.
  const rotationRef = useRef(rotation);
  rotationRef.current = rotation;
  const pivotRef = useRef(pivot);
  pivotRef.current = pivot;
  const poseMatrixRef = useRef(poseMatrix);
  poseMatrixRef.current = poseMatrix;
  const poseForCacheIdRef = useRef(poseForCacheId);
  poseForCacheIdRef.current = poseForCacheId;
  // Value key for the matrix: a fresh Matrix4 arrives every render, so the pose
  // effect keys on its elements rather than its identity.
  const poseMatrixKey = poseMatrix ? poseMatrix.elements.join(',') : '';

  // Same pattern for the render-only display offset, so the cacheId-keyed loader
  // seeds the initial position with the offset already applied (no streaming jump)
  // without reloading the octree when the offset recomputes.
  const displayOffsetRef = useRef(displayOffset);
  displayOffsetRef.current = displayOffset;

  // The position potree-core assigns the cloud at load time. PotreeConverter
  // stores points relative to a per-cloud offset (usually the bounding-box min),
  // and potree-core bakes that offset into pco.position so the cloud lands in
  // world space. Our Translate offset must be ADDED on top of this base — setting
  // pco.position outright would wipe the loader's offset and slam the cloud's
  // min-corner to the origin. Captured once per load.
  const basePositionRef = useRef<THREE.Vector3>(new THREE.Vector3());

  // The octree currently ATTACHED to the scene — i.e. the one on screen. Owned
  // by the attach effect below, not by the loader: the loader's cleanup runs
  // the moment the cache id changes, and disposing the drawn octree there is
  // what made every cache-id swap blank the cloud until the new one streamed in.
  const attachedRef = useRef<PointCloudOctree | null>(null);
  // True while a replacement octree is STAGING (streaming off-scene). The drawn
  // octree is skipped by the frame driver meanwhile, so the replacement gets the
  // whole point budget instead of half of it — see the loader effect.
  const stagingRef = useRef(false);

  // Load on cacheId change. The resulting PointCloudOctree lives directly on the
  // scene root (explicit scene.add / scene.remove is what the potree-core README
  // recommends; `<primitive object>` is fiddly with a shared manager).
  //
  // A cache-id change on a cloud that is already drawn is a HANDOVER, not a
  // reload. A relabel (scalar-field rename), a crop apply, a filter commit or a
  // label bake each hand back a new cache id, and this used to dispose the drawn
  // octree immediately and stream the new one from nothing — so the cloud
  // vanished and refilled node by node, and a rename across a dozen clouds made
  // the whole scene blink although nothing on screen had changed. Now the new
  // octree STAGES: it streams its visible nodes while detached from the scene
  // (potree's visibility pass needs `matrixWorld` and `visible`, not scene
  // membership), with the drawn octree frozen in place. Once its visible set has
  // settled — nothing loading, node count stable — it is committed as `octree`,
  // and the attach effect swaps the two in the same effect flush as the material
  // and mask effects configure it, so no frame shows either a gap or an
  // unconfigured material.
  useEffect(() => {
    if (!data.octree) return;
    const url = `app://octree/${data.octree.cacheId}/metadata.json`;
    let canceled = false;
    // A replacement that has loaded but not yet been committed. Disposed here if
    // the cache id moves on again (or the cloud unmounts) before it lands.
    let staged: PointCloudOctree | null = null;
    let unregisterStage: (() => void) | null = null;
    manager
      .loadPointCloud(url, OctreeRequestManager)
      .then((pco) => {
        if (canceled) {
          pco.dispose();
          return;
        }
        // E2E seam: how many times each octree has been LOADED into the scene.
        // A cache id that reaches 2 was remounted, which is the flicker
        // regression (see tests/e2e/octree-no-remount.spec.ts): a remount drops
        // the cloud from the shared frame driver and re-streams its nodes, so on
        // a many-cloud split the user watches clouds blink in and out. A plain
        // counter increment on a path that already does async work.
        if (data.octree?.cacheId) {
          const counts = ((globalThis as any).__octreeLoadCounts ??= {});
          counts[data.octree.cacheId] = (counts[data.octree.cacheId] ?? 0) + 1;
        }
        // The loader's base offset for THIS octree. Held locally rather than
        // written to basePositionRef, which still describes the drawn octree
        // until the commit.
        if (data.octree?.cacheId) cacheIdOfRef.current.set(pco, data.octree.cacheId);
        // Before the material effect's first shader build, so the only program
        // ever linked for this cloud is the patched one.
        installCoverageFill(pco.material);
        const base = pco.position.clone();
        const seatPose = () => {
          applyOctreePose(
            pco, base,
            translationRef.current, rotationRef.current, pivotRef.current, displayOffsetRef.current,
            poseMatrixRef.current,
          );
          pco.updateMatrixWorld(true);
        };
        // Seed our transform (translation + rotation about the pivot) on top of
        // the base before the first frame, so the cloud streams in at its
        // transformed pose (no visible jump). Kept live by the pose effect as the
        // user drags a gizmo / types a value.
        const commit = () => {
          basePositionRef.current.copy(base);
          seatPose();
          staged = null;   // ownership passes to the attach effect
          setOctree(pco);
        };

        if (!attachedRef.current) {
          // Nothing drawn yet: a first load has nothing to hand over from.
          commit();
          return;
        }

        staged = pco;
        seatPose();
        stagingRef.current = true;
        const startedAt = performance.now();
        let lastCount = -1;
        let stableFrames = 0;
        unregisterStage = registerOctreeForFrame({
          octree: pco,
          afterUpdate: () => {
            if (canceled || staged !== pco) return;
            // Follow a gizmo drag that happens mid-stage, so LOD is chosen for
            // where the cloud will actually be drawn.
            seatPose();
            const count = (pco as any).visibleNodes?.length ?? 0;
            const loading = (pco as any).pcoGeometry?.numNodesLoading ?? 0;
            // Settled = something visible, nothing in flight, and no growth for
            // a few frames. The last clause matters: potree uploads at most two
            // loaded nodes to the GPU per frame, so "nothing loading" alone
            // fires while loaded nodes are still queued for upload.
            stableFrames = count > 0 && loading === 0 && count === lastCount
              ? stableFrames + 1 : 0;
            lastCount = count;
            // The timeout covers a cloud that never shows anything (off-screen,
            // fully clipped): the swap is invisible then, so there is nothing to
            // wait for — just don't wait forever.
            if (stableFrames >= OCTREE_HANDOVER_STABLE_FRAMES
                || performance.now() - startedAt > OCTREE_HANDOVER_TIMEOUT_MS) {
              unregisterStage?.();
              unregisterStage = null;
              stagingRef.current = false;
              commit();
            }
          },
        });
      })
      .catch((err) => {
        if (canceled) return;
        // The session id lets this line be matched to the backend's
        // `rebuild_octree <session>` line, which says what that session held.
        console.error(
          `Octree load failed for ${data.octree?.cacheId} ` +
          `(cloud "${data.fileName ?? '?'}", session ${data.octree?.sessionId ?? 'none'}):`, err);
        // A load rejection here means the octree files are unavailable on disk:
        // the app:// protocol handler 404s and potree-core throws (a JSON-parse
        // error on the 404 body). Don't string-match the message — any failure to
        // load is treated as "octree missing" and handed to the parent for
        // recovery (rebuild from source / actionable toast). Guard so it fires at
        // most once per cacheId.
        const id = data.octree?.cacheId;
        if (id && reportedMissingRef.current !== id) {
          reportedMissingRef.current = id;
          onOctreeMissingRef.current?.();
        }
      });
    return () => {
      canceled = true;
      // Only a replacement still STAGING is this effect's to dispose. The drawn
      // octree stays on screen until its successor commits (attach effect), or
      // until the component unmounts (unmount effect).
      unregisterStage?.();
      unregisterStage = null;
      stagingRef.current = false;
      if (staged) {
        staged.dispose();
        staged = null;
      }
    };
  }, [data.octree?.cacheId, manager, scene]);

  // Keep the octree's world pose in sync with the Transformation tool. The cloud
  // is attached to the scene root, so the parent's `<group position>` doesn't
  // reach it — we set position (pure translation) or the full matrix (rotation
  // about the pivot) on the octree object directly. Runs at frame rate via React
  // state, which is plenty for a gizmo drag.
  useEffect(() => {
    if (!octree) return;
    const base = basePositionRef.current;
    // While a replacement streams in, the octree on screen is still the previous
    // one, which may lag its geometry by a committed transform. The pose props
    // are for the NEW id, so ask for the one that fits what is drawn; otherwise
    // the cloud jumps to its old position for the length of the handover.
    const drawnId = cacheIdOfRef.current.get(octree);
    const drawnPose = drawnId && drawnId !== data.octree?.cacheId
      ? poseForCacheIdRef.current?.(drawnId) : undefined;
    if (drawnPose) {
      applyOctreePose(octree, base, drawnPose.translation, drawnPose.rotation, drawnPose.pivot,
        displayOffset, drawnPose.matrix ?? null);
    } else {
      applyOctreePose(octree, base, translation, rotation, pivot, displayOffset, poseMatrixRef.current);
    }
    // E2E hook: expose the live octree's net translation (offset from its base
    // load position) keyed by cacheId. Tests assert on THIS (the three.js object
    // state) rather than React state, because the translate bug was precisely
    // that React state was correct while the rendered object ignored it. For a
    // pure translation `octree.position` equals base + t − offset, so net/world
    // read exactly as before; with a rotation active `position` also carries the
    // rotation's translation term (no existing test reads net mid-rotation).
    // Cleaned up on unmount.
    const cacheId = data.octree?.cacheId;
    if (cacheId) {
      const reg = ((window as any).__octreePositions ??= {});
      const off = displayOffset ?? { x: 0, y: 0, z: 0 };
      reg[cacheId] = {
        net: {
          x: octree.position.x - base.x + off.x,
          y: octree.position.y - base.y + off.y,
          z: octree.position.z - base.z + off.z,
        },
        world: {
          x: octree.position.x + off.x,
          y: octree.position.y + off.y,
          z: octree.position.z + off.z,
        },
        displayOffset: { x: off.x, y: off.y, z: off.z },
        // The full object matrix. `net`/`world` above are derived from
        // `octree.position` alone, which describes the pose completely only while
        // it is a pure translation — with a rotation active the position also
        // carries the rotation's translation term. Rotation assertions read this
        // instead; the two older fields stay as they are so the existing
        // translation specs keep passing.
        matrix: octree.matrix.toArray(),
      };
    }
  }, [octree, translation?.x, translation?.y, translation?.z, rotation?.x, rotation?.y, rotation?.z, pivot?.x, pivot?.y, pivot?.z, poseMatrixKey, displayOffset?.x, displayOffset?.y, displayOffset?.z, data.octree?.cacheId]);

  // Drop the E2E position + crop-hidden hooks for this cloud on unmount.
  useEffect(() => {
    const cacheId = data.octree?.cacheId;
    return () => {
      if (cacheId && (window as any).__octreePositions) {
        delete (window as any).__octreePositions[cacheId];
      }
      // Same reason as the two above: a cloud that is gone must not leave its
      // last mask tally behind, or the panel's percentage (and any test reading
      // this hook) would keep counting a scan that no longer exists.
      if (cacheId && (window as any).__octreeMaskByCloud) {
        delete (window as any).__octreeMaskByCloud[cacheId];
      }
      if (cacheId && (window as any).__octreeCropHidden) {
        delete (window as any).__octreeCropHidden[cacheId];
      }
    };
  }, [data.octree?.cacheId]);

  // Material settings.
  //
  // Three coordinates have to land together for octree color to look right:
  //
  //   1. `newFormat` is mutually exclusive with non-RGB modes. The shader's
  //      POINT COLOR SELECTION starts with `#ifdef new_format → vColor = rgba`,
  //      which short-circuits every pointColorType-keyed branch that comes
  //      after. So `newFormat=true` only for colorMode==='rgb'; every other
  //      mode needs newFormat=false so `#elif defined color_type_color /
  //      height / intensity` can fire. newFormat is a plain instance field
  //      (no @J() decorator), so changing it doesn't auto-trigger
  //      updateShaderSource — we call it explicitly below.
  //
  //   2. `inputColorEncoding = LINEAR (0)` and `outputColorEncoding = LINEAR (0)`.
  //      potree-core's defaults (input=sRGB, output=LINEAR) trigger a
  //      `vColor = fromLinear(vColor)` at the bottom of the fragment shader.
  //      That re-encodes the display-encoded uint8 RGB PotreeConverter wrote
  //      into the cloud, collapsing every channel toward grayscale — the
  //      "mostly white with random color flecks" symptom. Matching them at
  //      LINEAR makes the conditional fall through and vColor flows
  //      untouched.
  //
  //   3. Component re-mount on colorMode change. The dispatch below keys
  //      `<OctreePointCloud key={`octree-${colorMode}`}>` so React unmounts
  //      and remounts when the mode changes. That gives us a fresh
  //      PointCloudMaterial from potree-core's loader, fresh BindingStates
  //      for every per-tile sceneNode, and a clean WebGLProgram compile.
  //      Without the re-mount, three.js's BindingState cache keeps the old
  //      attribute slot mapping (e.g. position@0 only) and the new attribute
  //      (rgba@8 in newFormat=true mode) goes unbound — symptom: cloud
  //      renders effectively black after a mode change. Re-mount cost on
  //      the cached octree is ~10 ms (the octree.bin tiles stay in
  //      potree-core's PCOGeometry cache; only the GPU material/program
  //      gets rebuilt).
  useEffect(() => {
    if (!octree) return;

    // NOTE: this effect MUTATES the one material potree created for this cloud
    // (`octree.material`); it does not dispose or replace it. An older version
    // of this comment described a dispose-and-recreate that the code no longer
    // does — worth knowing, because nothing here ever frees GPU resources.
    // Every distinct set of #defines this material passes through links a
    // program that three.js retains on it until `material.dispose()`, and the
    // only caller of that is `PointCloudOctree.dispose()` on unmount (potree's
    // LRU frees geometry only). So keep the number of times this effect runs
    // proportional to real prop changes: a gratuitous extra run per cloud is
    // enough to exhaust the WebGL context on a many-cloud scene.
    //
    // Tile propagation: per-tile sceneNodes (created by potree-core's
    // toTreeNode as the LOD streamer loads each node) capture the cloud
    // material at construction time. The cloud's `set material(m)`
    // setter only updates `octree._material` — it does NOT push the new
    // material to existing tile.material refs. We walk the scene graph
    // after the swap and overwrite each Points.material so tiles that
    // were already loaded see the new instance. Tiles streamed AFTER
    // this effect runs will see the new octree.material at their own
    // construction time, so forward propagation is automatic.
    // newFormat is mutually exclusive with non-RGB modes (the shader's
    // POINT COLOR SELECTION starts with `#ifdef new_format → vColor =
    // rgba`, short-circuiting every pointColorType-keyed branch). So
    // newFormat only for colorMode==='rgb'.
    const isRgbMode = colorMode === 'rgb';
    // Scalar mode is active only when a field is selected AND the octree
    // actually carries a range for it (i.e. the attribute survived import).
    // When inactive, scalar falls back to a solid color like 'single'.
    const scalarRange =
      colorMode === 'scalar' && selectedScalarField
        ? data.octree?.attributeRanges?.[selectedScalarField]
        : undefined;
    // The labeling overlay supplies its own range (dense palette indices), and
    // it must work BEFORE the first commit — at which point the octree carries
    // no `manual_class` attribute at all, so attributeRanges has no entry and
    // the check above would leave scalar mode inactive, silently falling back to
    // a solid color with the painted classes invisible.
    const scalarActive = !!scalarRange || !!labelIndexScheme;
    const m = octree.material;

    // Mutate newFormat directly. potree-core doesn't expose a setter for
    // this — it's a plain instance field read at shader-compile time —
    // so we have to force a shader rebuild after changing it.
    (m as any).newFormat = isRgbMode;
    // Force the shader to do linear→sRGB on its output so the framebuffer
    // bytes match the user-intended display color. Three.js's
    // RawShaderMaterial bypasses the renderer's outputColorSpace conversion
    // — whatever the shader writes goes to the framebuffer as raw bytes.
    // potree-core's conditional that calls fromLinear() (linear→sRGB) is
    // gated on `output_color_encoding_linear && input_color_encoding_sRGB`.
    // That's the combination we want active.
    // No shader-side conversion. Three.js's RawShaderMaterial bypasses
    // the renderer's outputColorSpace conversion, so the shader's output
    // bytes land in the framebuffer unchanged. To get a sRGB-display-
    // correct render, we feed the shader uColor / gradient stops / rgba
    // pre-encoded in sRGB (uniforms are stored in linear-as-sRGB-bytes,
    // so `new THREE.Color(hex)` followed by `convertLinearToSRGB()` keeps
    // them in [0,1] but with sRGB-encoded values that the shader passes
    // straight to the framebuffer).
    (m as any).inputColorEncoding = 0;
    (m as any).outputColorEncoding = 0;
    // Coverage fill (see octreeCoverageFill.ts): ADAPTIVE only for potree's
    // per-point LOD walk — `size` is still pixels, drawn as-is wherever the
    // cloud is at full detail and grown just enough to keep the same coverage
    // where the point budget cut the LOD short.
    m.pointSizeType = PointSizeType.ADAPTIVE;
    m.size = basePointSize(pointSize, dpr);
    m.minSize = basePointSize(pointSize, dpr);

    // Height: getElevation() in the shader is
    //   w = (world.z - heightMin) / (heightMax - heightMin)
    // and samples a gradient texture at (w, 1-w). Without setting
    // heightMin/heightMax, the cloud's `set material` setter would have
    // populated them from the tight bounding box — but only when the
    // setter fires, which we bypass by mutating the existing material in
    // place.
    //
    // When the user has explicitly set Min/Max in the Color By panel
    // (rangeMin / rangeMax), honor those values directly. Otherwise
    // derive from data.bounds.z and pad by 20% on each end so the top
    // and bottom of the cloud aren't pinned exactly at the gradient
    // texture's edge texels (mirrors potree-core's own setter).
    if (rangeMin !== undefined && rangeMax !== undefined && rangeMax > rangeMin) {
      // rangeMin/rangeMax are WORLD Z (a user-typed override, or the scene-wide
      // shared height domain), but the shader reads the DISPLAY frame — so the
      // offset comes off here exactly as it does in the derived branch below.
      // Without this the gradient shifts by the whole offset on a UTM scene,
      // painting every cloud one flat end-of-ramp color.
      const dz = displayOffset?.z ?? 0;
      (m as any).heightMin = rangeMin - dz;
      (m as any).heightMax = rangeMax - dz;
    } else {
      // potree's height shader reads `modelMatrix * position`, i.e. the DISPLAY
      // frame (world − displayOffset) with the pose already applied. `data.bounds`
      // is world, so the offset has to come off or the whole gradient shifts by
      // it — invisible at the origin, meters out on a UTM scene.
      const dz = displayOffset?.z ?? 0;
      const zMin = data.bounds.min.z - dz;
      const zMax = data.bounds.max.z - dz;
      const zPad = 0.2 * Math.max(zMax - zMin, 1e-6);
      (m as any).heightMin = zMin - zPad;
      (m as any).heightMax = zMax + zPad;
    }

    // Intensity: getIntensity() does
    //   w = (intensity - intensityRange.x) / (intensityRange.y - intensityRange.x)
    // potree-core's default is [0, 65000], but PotreeConverter's
    // metadata carries the actual per-attribute extrema. For the typical
    // BPPtree workflow `intensity = reflectance × 256` clamped to
    // [0, 65535] — so a typical reflectance 0-255 maps to 0-65280 — but
    // the actual range PotreeConverter saw is in the metadata.
    // Without setting this, every point maps to roughly w ≈ 0 because
    // [0, 65000] is much wider than typical input, and the cloud
    // renders as the gradient's "low" texel — a uniform color.
    // The shader's getIntensity() reads the geometry attribute named
    // `intensity` and maps it through intensityRange → gradient. Scalar mode
    // reuses this exact pipeline by (a) pointing intensityRange at the
    // selected attribute's extrema here, and (b) copying the selected
    // attribute's buffer into each tile's `intensity` slot below.
    const gradientRange = scalarActive
      ? scalarRange
      : data.octree?.attributeRanges?.intensity;
    // The effective [min,max] the SHADER uses to normalize each value into the
    // gradient's 0..1 sample coordinate (t = (value - min) / (max - min)). The
    // categorical step gradient below MUST be built against this SAME range, not
    // the raw attribute range — otherwise the class bands and the sampled t land
    // in different value spaces. For a constant column (e.g. an all-hits is_miss,
    // range [0,0]) the widened [min-1, min+1] makes every point sample t=0.5; if
    // the bands were laid out on the raw [0,0] that midpoint falls on the seam
    // and every point picks up the wrong class (all "Miss"). Keeping them in sync
    // makes t=0.5 land squarely inside the single present class's band.
    let effectiveRange: [number, number] | undefined;
    if (rangeMin !== undefined && rangeMax !== undefined && rangeMax > rangeMin) {
      // User-overridden range from the Color By panel — use it directly.
      // The backend backs this with the actual intensity (reflectance ×
      // 256) so the user's UI values are in the same units as the
      // gradient sweep.
      effectiveRange = [rangeMin, rangeMax];
    } else if (gradientRange && gradientRange.min.length > 0 && gradientRange.max.length > 0) {
      const iMin = gradientRange.min[0];
      const iMax = gradientRange.max[0];
      // Guard against a zero-width range (constant values) — set
      // [min-1, min+1] so the divisor isn't zero and the cloud renders
      // as the middle of the gradient instead of NaN.
      effectiveRange = iMax > iMin ? [iMin, iMax] : [iMin - 1, iMin + 1];
    }
    if (effectiveRange) {
      (m as any).intensityRange = effectiveRange;
    }

    // WIDE (>4-byte) ATTRIBUTES ARRIVE PRE-NORMALIZED TO 0..1.
    //
    // potree's binary decoder special-cases any attribute whose type is larger
    // than a float32, because the GPU buffer it fills is always a Float32Array
    // and a float64 (or int64) value would lose precision on the way in:
    //
    //     if (attribute.type.size > 4) {
    //       const [lo, hi] = attribute.range;
    //       offset = lo; scale = 1 / (hi - lo);
    //     }
    //     buffer[i] = (value - offset) * scale;     // → 0..1
    //
    // So for a `double` column the shader's `intensity` attribute holds 0..1,
    // NOT the raw values — while `effectiveRange` above was taken from the
    // metadata's raw extrema. getIntensity() then computes
    // (0..1 − 85.15) / 148.4 ≈ −0.57 for EVERY point, which clamps to the
    // gradient's low texel: the cloud renders as one flat color while the
    // legend correctly reads 85–233. (4-byte columns skip potree's branch
    // entirely, which is why the same data exported as a float32 extra dim
    // colors correctly — the bug is the width, not the column.)
    //
    // The gradient stops are laid out on `effectiveRange`/`bandRange` below, so
    // only the shader's value space is corrected here; the legend and the
    // categorical band layout keep speaking in real units.
    if (scalarActive && selectedScalarField && !labelIndexScheme
        && isWideOctreeAttribute(octree, selectedScalarField)) {
      (m as any).intensityRange = [0, 1];
    }
    // The labeling overlay writes DENSE PALETTE INDICES into the intensity
    // slot, so the shader's value space must be [0, n-1] to match. Without this
    // the stops are laid out over the palette's index range while the shader
    // maps each index against the OCTREE attribute's range — every point then
    // samples the wrong part of the gradient (in practice: the whole cloud
    // renders as one flat color, usually the unclassified gray, no matter what
    // was painted).
    if (labelIndexScheme) {
      const n = Math.max(1, labelIndexScheme.classes.length - 1);
      (m as any).intensityRange = [0, n];
    }

    switch (colorMode) {
      case 'rgb': m.pointColorType = PointColorType.RGB; break;
      case 'intensity':
        // INTENSITY_GRADIENT samples the cloud's gradient texture; the
        // plain INTENSITY mode writes vColor=vec3(w) which renders as
        // grayscale and is hard to distinguish from background. Use
        // gradient by default — matches what the flat-array PointCloud
        // dispatch does via its sampleColormap path.
        m.pointColorType = PointColorType.INTENSITY_GRADIENT;
        break;
      case 'height': m.pointColorType = PointColorType.HEIGHT; break;
      case 'scalar':
        if (scalarActive) {
          // Reuse the intensity gradient pipeline; the selected attribute's
          // buffer is swapped into `intensity` below so getIntensity()
          // samples the chosen scalar. Range + gradient set above/below.
          m.pointColorType = PointColorType.INTENSITY_GRADIENT;
        } else {
          // No usable attribute (unknown field, or octree predates this
          // feature) — render a solid color like 'single'.
          m.pointColorType = PointColorType.COLOR;
          m.color = new THREE.Color(singleColor ?? '#a1a1aa').convertLinearToSRGB();
        }
        break;
      case 'single':
        m.pointColorType = PointColorType.COLOR;
        // Pre-encode the swatch as sRGB. THREE.Color('#hex') parses the
        // hex as sRGB and stores it linearized (ColorManagement default
        // since r152). The shader passes uColor straight to the
        // framebuffer (potree-core's RawShaderMaterial bypasses
        // three.js's outputColorSpace conversion), so we have to put
        // sRGB-encoded values in the uniform ourselves —
        // convertLinearToSRGB() takes the linear THREE.Color and
        // applies the linear→sRGB encode so the bytes written by the
        // shader display as the swatch the user picked.
        m.color = new THREE.Color(singleColor ?? '#a1a1aa').convertLinearToSRGB();
        break;
      default: m.pointColorType = PointColorType.RGB;
    }

    // Gradient texture for height / intensity_gradient modes. sampleColormap
    // returns sRGB display values directly — exactly what we want the
    // shader to output. We feed those values into THREE.Color via the
    // setRGB(...) overload WITHOUT a colorSpace argument, so THREE
    // treats them as linear and stores them unchanged. The shader then
    // passes the stop bytes straight to the framebuffer (RawShaderMaterial
    // bypasses the renderer's outputColorSpace conversion), so the
    // colormap on screen exactly matches what the colorbar overlay
    // shows from the same sampleColormap call.
    // The value range a nearest-filtered class texture was laid out over, when
    // one is bound (categorical column or discrete label colormap). E2E seam.
    let classTextureRange: [number, number] | null = null;
    if (colorMode === 'height' || colorMode === 'intensity' || scalarActive) {
      // Categorical scalar (e.g. ground_class): build a STEP gradient so each
      // class renders as a flat distinct color rather than a position along a
      // continuous ramp. Reuses the same INTENSITY_GRADIENT pipeline — only the
      // stop array differs — so no shader change. The intensityRange set above
      // (the attribute's [min,max]) is the value space the stops map against.
      // Resolve the scheme from the RAW attribute range (it picks the class
      // LIST — e.g. how many tree-instance classes exist), but lay the bands out
      // against `effectiveRange` (the shader's actual t-mapping). They differ
      // only for a constant column, where effectiveRange is widened to avoid a
      // zero divisor; using it here keeps the sampled t inside the right band.
      // While the labeling overlay is active it OWNS the intensity slot and
      // writes dense palette indices, so the gradient must be built from the
      // palette's index scheme over [0, n-1] — not from the octree attribute's
      // own range, which describes the (stale) committed column.
      const labelScheme = labelIndexScheme ?? null;
      const bandRange = labelScheme
        ? [0, Math.max(0, labelScheme.classes.length - 1)] as [number, number]
        : effectiveRange ?? (scalarRange ? [scalarRange.min[0], scalarRange.max[0]] : null);
      // Resolved per-cloud so a user palette bound to this column supplies the
      // class colors once the labels are COMMITTED — while the tool is open
      // `labelScheme` already wins, so without this the cloud would visibly
      // change color at commit, from the user's palette back to the by-name
      // default.
      const categorical = labelScheme ?? (scalarActive && scalarRange
        ? categoricalSchemeForCloud(
            selectedScalarField,
            [scalarRange.min[0], scalarRange.max[0]],
            data.octree?.classPalettes,
            data.octree?.observedClasses?.[selectedScalarField ?? ''],
          )
        : null);
      const applyClassTexture = (scheme: CategoricalScheme, range: [number, number]) => {
        const stops = buildCategoricalGradientStops(scheme, range);
        (m as any).gradient = stops.map(([t, [r, g, b]]) => [t, new THREE.Color(r, g, b)]);
        // ...but SAMPLE our own texture. potree-core bakes those stops into a
        // 64-pixel, linearly filtered canvas, so past ~64 classes neighbors
        // shared a pixel and drew as one averaged color (lib/categoricalTexture).
        const { width, data } = categoricalTexels(
          scheme, range, UNKNOWN_CLASS_COLOR, gl.capabilities.maxTextureSize);
        const tex = new THREE.DataTexture(data, width, 1, THREE.RGBAFormat);
        tex.magFilter = THREE.NearestFilter;
        tex.minFilter = THREE.NearestFilter;
        tex.needsUpdate = true;
        (m as any).uniforms.gradient.value = tex;
        categoricalTexRef.current?.dispose();
        categoricalTexRef.current = tex;
      };
      // A discrete (label) colormap colors by VALUE, cycling, and the shader
      // only has t — so lay one class per integer over the range the shader
      // maps t against, colored by the map, and draw it through the same
      // nearest-filtered class texture as a categorical column. Height mode's
      // shader maps over heightMin/heightMax (display frame), so its bands go
      // over the same range in world Z, which is what the values are in.
      const discreteRange: [number, number] | null = !categorical && isDiscreteColormap(colormap)
        ? (colorMode === 'height'
          ? [(m as any).heightMin + (displayOffset?.z ?? 0), (m as any).heightMax + (displayOffset?.z ?? 0)]
          : effectiveRange ?? null)
        : null;
      if (categorical && bandRange) {
        applyClassTexture(categorical, [bandRange[0], bandRange[1]]);
        classTextureRange = [bandRange[0], bandRange[1]];
      } else if (discreteRange && isDiscreteColormap(colormap)) {
        applyClassTexture(
          discreteColormapScheme(colormap, discreteRange, gl.capabilities.maxTextureSize),
          discreteRange);
        classTextureRange = discreteRange;
      } else {
        const stopCount = 32;
        const gradient: Array<[number, THREE.Color]> = [];
        for (let i = 0; i < stopCount; i++) {
          const t = i / (stopCount - 1);
          const [r, g, b] = sampleColormap(colormap, t);
          gradient.push([t, new THREE.Color(r, g, b)]);
        }
        (m as any).gradient = gradient;
      }
    }

    // Scalar mode: alias the selected attribute's buffer into `intensity` on
    // every already-loaded tile. Tiles that arrive later get swapped in the
    // per-frame loop below. (selectedScalarField is in the re-mount key, so
    // changing fields gives a fresh material + a fresh pass here.)
    if (scalarActive && selectedScalarField) {
      applyScalarSwapToVisibleNodes(octree, selectedScalarField);
    }

    // Force shader source rebuild (newFormat is a plain field with no
    // setter that calls updateShaderSource for us).
    if (typeof (m as any).updateShaderSource === 'function') {
      (m as any).updateShaderSource();
    }
    m.needsUpdate = true;

    // E2E seam: what the material was ACTUALLY configured with. Published here,
    // from inside the material effect, rather than by the parent — a seam that
    // echoes the parent's intent is self-confirming and cannot detect the very
    // bug it exists for (labels written into the intensity slot while the
    // shader is in an RGB mode that never samples it).
    if (data.octree?.cacheId) {
      ((globalThis as any).__octreeRenderMode ??= {})[data.octree.cacheId] = {
        colorMode,
        pointColorType: (m as any).pointColorType,
        scalarField: scalarActive ? (selectedScalarField ?? null) : null,
        // The class texture actually bound to the shader's `gradient` uniform
        // (null for a smooth potree gradient): its texels and the value range
        // they span, so a spec can look up the color the shader samples for a
        // value — t = (v - lo) / (hi - lo), texel floor(t * width).
        classTexture: (() => {
          const tex = (m as any).uniforms?.gradient?.value;
          // Keyed on the bound uniform alone, so a class texture left bound after
          // switching back to a gradient shows up here instead of hiding.
          if (!(tex instanceof THREE.DataTexture)) return null;
          const img = tex.image as { width: number; data: Uint8Array };
          return {
            nearest: tex.magFilter === THREE.NearestFilter,
            width: img.width,
            range: classTextureRange,
            rgba: Array.from(img.data),
          };
        })(),
      };
    }

    setMaterialVersion(v => v + 1);
  // `data.bounds` and `displayOffset` are deps because the height-color range
  // is derived from them: a committed transform moves the bounds, and without
  // these the gradient keeps describing the cloud's previous extent.
  }, [octree, pointSize, dpr, colorMode, selectedScalarField, singleColor, colormap, rangeMin, rangeMax, labelIndexScheme,
      data.bounds.min.z, data.bounds.max.z, displayOffset?.z]);

  // ── Clip arbitration ──────────────────────────────────────────────────────
  //
  // ONE effect owns the material's clip state. This is not tidiness: the
  // material has exactly ONE `clipMode` uniform, and its volume lists combine
  // as (boxes ∪ spheres) ∩ planes. Two independent effects writing `clipMode`
  // can only ever race, and each has to defensively guess what the other is
  // doing (the old erase effect literally checked `!clipBox` before clearing).
  //
  // So the props are resolved into a single discriminated `clipState` here, and
  // the effect below is the only place that calls setClipBoxes / writes
  // clipMode. Adding a new clip volume kind (e.g. a cross-section slab on clip
  // PLANES) means adding a variant here — a type error if you forget a case —
  // rather than bolting on a fourth effect that fights the other three.
  //
  // Precedence: crop box wins over the erase/delete union. They belong to
  // different edit modes and never legitimately coexist, but a stale prop
  // during a mode switch must resolve deterministically rather than by
  // whichever effect happened to run last.
  type ClipState =
    | { mode: 'none' }
    | { mode: 'crop-box'; boxes: any[]; invert: boolean }
    | { mode: 'delete-union'; boxes: any[] }
    | { mode: 'slab'; boxes: any[] }
    | { mode: 'slab-ghost'; boxes: any[] };

  // Identity key for the oriented-box union, so the effect re-runs only when
  // the boxes actually move (matrices are new objects every parent render).
  const clipBoxesKey = (clipBoxes ?? [])
    .map(b => b.matrix.elements.map(e => e.toFixed(4)).join(','))
    .join('|');
  // Same idea for the slab: planes are new objects each render, so key on value.
  const slabMatrix = slabBoxMatrix ?? slabGhostMatrix;
  const slabPlanesKey = slabMatrix
    ? `${slabBoxMatrix ? 'clip' : 'ghost'}:${slabMatrix.elements.map(e => e.toFixed(4)).join(',')}`
    : '';

  const clipState = useMemo<ClipState>(() => {
    if (slabMatrix) {
      // A slab as an oriented clip BOX, not clip planes.
      //
      // potree declares `uniform vec4 clipPlanes[max_clip_planes]` and the
      // shader logic is correct, but the plane path could not be made to cull in
      // practice: define set, clipPlaneCount=4, correct normals uploaded, and
      // points still drew. Clip BOXES are the path crop and erase already use
      // successfully every day, and a slab is exactly an oriented box — so use
      // the mechanism that is known to work rather than keep pushing on one
      // that is not exercised anywhere else in the codebase.
      const matrix = slabMatrix.clone();
      // World → display frame, matching the crop box above.
      matrix.premultiply(new THREE.Matrix4().makeTranslation(
        -(displayOffset?.x ?? 0), -(displayOffset?.y ?? 0), -(displayOffset?.z ?? 0),
      ));
      const inverse = matrix.clone().invert();
      const position = new THREE.Vector3().setFromMatrixPosition(matrix);
      return {
        mode: slabBoxMatrix ? 'slab' : 'slab-ghost',
        boxes: [{
          box: new THREE.Box3(
            new THREE.Vector3(-0.5, -0.5, -0.5), new THREE.Vector3(0.5, 0.5, 0.5),
          ),
          inverse, matrix, position,
        }],
      };
    }
    if (clipBox) {
      // `createClipBox(size, position)` takes a SIZE vector (not min/max) and a
      // CENTER; the box renders as a unit cube transformed by (scale=size,
      // translate=position). Converting here keeps the prop API symmetric with
      // the rest of the codebase's crop-box state.
      const size = new THREE.Vector3(
        clipBox.max.x - clipBox.min.x,
        clipBox.max.y - clipBox.min.y,
        clipBox.max.z - clipBox.min.z,
      );
      // clipBox is in WORLD coords, but the octree renders at world − displayOffset
      // (its pco.position carries −offset). potree clip volumes are world-space, so
      // shift the box center into the same display frame the cloud renders in.
      const center = new THREE.Vector3(
        (clipBox.min.x + clipBox.max.x) / 2 - (displayOffset?.x ?? 0),
        (clipBox.min.y + clipBox.max.y) / 2 - (displayOffset?.y ?? 0),
        (clipBox.min.z + clipBox.max.z) / 2 - (displayOffset?.z ?? 0),
      );
      return {
        mode: 'crop-box',
        boxes: [createClipBox(size, center)],
        invert: !!clipBox.invert,
      };
    }
    if (clipBoxes && clipBoxes.length > 0) {
      // Erase-brush / committed-delete preview: camera-aligned, view-extruded
      // boxes. The shader maps a world point into each box's unit cube via the
      // box's INVERSE matrix, so derive it here and keep potree-core's IClipBox
      // shape out of the parent. Only `inverse.elements` is read by
      // setClipBoxes; the rest is bookkeeping.
      const boxes = (clipBoxes ?? []).map(b => {
        const matrix = b.matrix.clone();
        const inverse = matrix.clone().invert();
        const position = new THREE.Vector3().setFromMatrixPosition(matrix);
        return {
          box: new THREE.Box3(
            new THREE.Vector3(-0.5, -0.5, -0.5), new THREE.Vector3(0.5, 0.5, 0.5),
          ),
          inverse, matrix, position,
        };
      });
      return { mode: 'delete-union', boxes };
    }
    return { mode: 'none' };
    // clipBoxesKey stands in for the clipBoxes array identity; the individual
    // clipBox scalars are listed so a gizmo drag re-derives the volume.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [clipBox?.min.x, clipBox?.min.y, clipBox?.min.z,
      clipBox?.max.x, clipBox?.max.y, clipBox?.max.z, clipBox?.invert,
      clipBoxesKey, slabPlanesKey,
      displayOffset?.x, displayOffset?.y, displayOffset?.z]);

  useEffect(() => {
    if (!octree) return;
    const m = octree.material as any;
    if (clipState.mode === 'none') {
      // Only clear when there's actually something to clear. Calling
      // setClipBoxes([]) on a material that already has zero clip boxes
      // unconditionally triggers updateShaderSource() (the `t` flag in its body
      // fires when going 0↔non-zero), which thrashes the shader cache for no
      // reason and can leave per-tile draw calls binding a freshly-recompiling
      // program that hasn't finished — symptom: the cloud disappears entirely.
      if (m.numClipBoxes > 0 || m.clipMode !== ClipMode.DISABLED) {
        m.setClipBoxes([]);
        m.clipMode = ClipMode.DISABLED;
      }
      return;
    }
    if (clipState.mode === 'slab' || clipState.mode === 'slab-ghost') {
      // CLIP_OUTSIDE with the slab box: keep what is inside, cull the rest.
      // Ghost: HIGHLIGHT_INSIDE, whose highlight is rewritten to gray out the
      // OUTSIDE instead (see ghostOutsideShader).
      m.onBeforeCompile = ghostOutsideShader;
      m.setClipBoxes(clipState.boxes);
      m.clipMode = clipState.mode === 'slab' ? ClipMode.CLIP_OUTSIDE : ClipMode.HIGHLIGHT_INSIDE;
      if (data.octree?.cacheId) {
        ((globalThis as any).__octreeClipState ??= {})[data.octree.cacheId] = {
          mode: clipState.mode, numClipBoxes: m.numClipBoxes ?? null, clipMode: m.clipMode,
        };
      }
      return;
    }
    m.setClipBoxes(clipState.boxes);
    // crop-box: CLIP_OUTSIDE keeps what's inside the box; `invert` flips it to
    // "discard what's inside", matching the Crop tool's Keep-Outside checkbox.
    // delete-union: always CLIP_INSIDE — a point inside ANY painted box is
    // culled (the shader ORs the volumes).
    m.clipMode = clipState.mode === 'crop-box'
      ? (clipState.invert ? ClipMode.CLIP_INSIDE : ClipMode.CLIP_OUTSIDE)
      : ClipMode.CLIP_INSIDE;
    // materialVersion: the material is recreated on color/size changes, so the
    // clip state has to be re-applied to the new one.
  }, [octree, materialVersion, clipState]);

  // Exact per-point masking for screen-space crop regions. Masks the tiles that
  // are already loaded; tiles that stream in afterwards are caught by the
  // per-frame afterUpdate below (same pattern as the scalar→intensity swap).
  // Keyed on the whole stack, so redrawing the polygon (or an applied crop's
  // octree finally landing, which drops its clause) re-masks, and an empty stack
  // restores full density. The cleanup runs on unmount and on every key change,
  // which is what un-hides points rather than leaving an earlier mask behind.
  const cropMaskRules = cropMask ?? EMPTY_CROP_MASK;
  // The key this instance's mask stats publish under. Normally the octree id;
  // a split child drawn from its parent's octree shares that id with its
  // siblings, and one slot for several masks would hand each the other's
  // counts (and its empty-filter LOD skip).
  const cacheId = octreeMaskStatsKey(data.octree?.cacheId, labelStatsId, !!viewFilters);

  // The filter preview, DEBOUNCED. The panel commits a new range on every
  // keystroke (so a flat cloud previews as you type), which for an octree would
  // mean re-masking every loaded tile once per character. Debouncing the MASK
  // rather than the input keeps the panel's own state instant — the typed value
  // and the Active Filters list update immediately — while the GPU-side work
  // coalesces. Trailing edge only; a filter is meaningless mid-keystroke.
  const liveFilterSpec = useMemo(
    () => mergeOctreeFilterSpecs(
      resolveOctreeFilterSpec(filters, octree),
      mergeOctreeFilterSpecs(
        mergeOctreeFilterSpecs(
          resolveOctreeFilterSpec(committedFilters, octree),
          resolveOctreeFilterSpec(handoverFilters, octree),
        ),
        resolveOctreeFilterSpec(viewFilters, octree),
      ),
    ),
    [filters, committedFilters, handoverFilters, viewFilters, octree],
  );
  // Born with the masks that are not a typing preview: a split child drawn
  // from its parent's octree must never show the parent's other classes, not
  // even for one debounce interval.
  const [filterSpec, setFilterSpec] = useState(() => liveFilterSpec);
  const hasLivePreview = !!filters && resolveOctreeFilterSpec(filters, null).clauses.length > 0;
  useEffect(() => {
    // Clearing is applied immediately: restoring hidden points is what the user
    // is waiting to see, and it costs a setIndex(null) per tile. So is a mask
    // with no live preview in it (committed, handover, view): those change on
    // an edit or a swap, never per keystroke, and are already the truth.
    if (liveFilterSpec.clauses.length === 0 || !hasLivePreview) {
      setFilterSpec(liveFilterSpec.clauses.length === 0 ? EMPTY_FILTER_SPEC : liveFilterSpec);
      return;
    }
    const t = setTimeout(() => setFilterSpec(liveFilterSpec), FILTER_PREVIEW_DEBOUNCE_MS);
    return () => clearTimeout(t);
  }, [liveFilterSpec, hasLivePreview]);

  // ONE mask, two clause sources — see the header of octreeCropMask.ts. The key
  // covers both, so a change to either re-masks and an empty stack restores full
  // density. The cleanup runs on unmount and on every key change, which is what
  // un-hides points rather than leaving an earlier mask behind.
  // An overlay column that arrives re-masks the tiles masked without it: a
  // clause on an attribute a tile lacks does not apply, so they kept everything.
  const readyKey = overlayReadyKey(overlayColumns);
  const maskSpec = useMemo(
    () => (readyKey && filterSpec.clauses.length > 0
      ? { ...filterSpec, key: `${filterSpec.key}|ov:${readyKey}` } : filterSpec),
    [filterSpec, readyKey],
  );
  const cropMaskKey = visibilityMaskKey(cropMaskRules, maskSpec);
  const labelMaskUsedRef = useRef(false);
  useEffect(() => {
    if (!octree) return;
    applyOverlayColumnsToVisibleNodes(octree, overlayColumns);
    requestTileColumnsForVisibleNodes(octree, tileGroups, fetchSessionColumnRows, () => frameStateRef.current.onTileUnavailable());
    if (cropMaskRules.length === 0 && maskSpec.clauses.length === 0) {
      clearCropMaskFromVisibleNodes(octree, cacheId);
      return;
    }
    applyCropMaskToVisibleNodes(octree, displayOffset, cropMaskRules, cropMaskKey, maskSpec, cacheId);
    return () => clearCropMaskFromVisibleNodes(octree, cacheId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [octree, cropMaskKey, cacheId, displayOffset?.x, displayOffset?.y, displayOffset?.z]);

  // Cap the octree LOD level while a crop box is previewing so potree spreads
  // the (reduced) budget across a shallower, cheaper, more even part of the tree
  // instead of deeply refining a few high-priority nodes and leaving others
  // coarse. Density still varies with the view (potree streams by camera
  // distance) — the accepted tradeoff for a responsive preview; the applied crop
  // re-renders at full resolution. `cropPreviewActive` is a stable boolean so
  // this fires only on enter/exit, not on every box move. Restored to unlimited
  // (Infinity) when the box clears.
  // Deliberately keyed on `clipBox` ALONE, not on `cropMask`. The cap pays for
  // itself when the BOX gizmo is dragging: the volume changes every frame, so
  // potree is re-deciding visibility continuously and a shallower tree keeps
  // that responsive. A screen-space region is closed and frozen — it re-masks
  // once, not per frame — so the cap buys nothing there and costs a lot: it
  // dropped this cloud from 42 loaded tiles to 3 (722k points to 143k), which
  // reads as the crop having eaten ~80% of the cloud that it never touched.
  // The masking work is bounded by the point budget regardless of depth.
  // Keyed on `clipBox` ONLY — deliberately not on the slab.
  //
  // A crop preview trades detail for responsiveness while a gizmo drags. A
  // cross-section must NOT: the entire argument for the workflow (and what
  // ArcGIS does) is that the slab already bounds the point count, so the
  // section renders at full resolution. Implementing the slab as a clip BOX
  // would have silently inherited this cap and rendered every section sparse.
  const cropPreviewActive = !!clipBox;
  useEffect(() => {
    if (!octree) return;
    (octree as any).maxLevel = cropPreviewActive ? CROP_PREVIEW_MAX_LEVEL : Infinity;
  }, [octree, cropPreviewActive]);

  // Per-frame LOD work. The potree update itself is NOT driven here — the point
  // budget and node LRU are global to the shared manager, so one cloud updating
  // alone claims the whole budget and evicts the other clouds' nodes (see
  // potreeManager). Instead we register this octree's skip test and its
  // post-update sync with the registry, and a single useFrame in the viewer
  // updates every registered cloud in one call.
  //
  // The hooks close over props that change on most renders (clipBox, colorMode,
  // …), so they read through a ref — the registration itself stays keyed on the
  // octree alone and doesn't churn every render.
  // Tracks whether the overlay was active last frame, so it is torn down
  // exactly once when the tool closes rather than every frame after.
  const labelOverlayWasActiveRef = useRef(false);
  // The filter spec key that was last observed to hide EVERY loaded point, or
  // null. Drives the zero-result LOD skip in shouldSkip above; see the note
  // there for why it is keyed rather than a bare boolean.
  const emptyFilterKeyRef = useRef<string | null>(null);
  const frameStateRef = useRef({
    clipBox, translation, rotation, poseMatrix, data, colorMode, selectedScalarField, onFirstTilesReady,
    cropMask: cropMaskRules, cropMaskKey, displayOffset, labelCommittedSlug, labelOverlayRef,
    labelStatsId, labelHiddenIndices, filterSpec: maskSpec, cacheId,
    overlayColumns, hideUntilOverlay: false,
    tileGroups, tileReadyKeys, onTileUnavailable, reportTileReady: () => {},
  });
  frameStateRef.current = {
    // `rotation` rides along so the per-frame LOD-skip test can refuse to claim
    // emptiness for a rotated cloud (see cropClipsEverything).
    clipBox, translation, rotation, poseMatrix, data, colorMode, selectedScalarField, onFirstTilesReady,
    cropMask: cropMaskRules, cropMaskKey, displayOffset, labelCommittedSlug, labelOverlayRef,
    labelStatsId, labelHiddenIndices, filterSpec: maskSpec, cacheId,
    overlayColumns,
    // A split child is drawn from its parent's octree through a class mask on
    // an overlay column; until that column has arrived the mask cannot hide
    // anything, and the child would draw the whole parent. Draw nothing.
    hideUntilOverlay: overlayPending && !!viewFilters,
    tileGroups, tileReadyKeys, onTileUnavailable,
    reportTileReady: () => {
      const key = tileReadyKeys.join(',');
      if (tileReportedRef.current === key) return;
      tileReportedRef.current = key;
      tileReadyRef.current = tileReadyKeys;
      reportOverlayReady();
    },
  };

  useEffect(() => {
    if (!octree) return;
    return registerOctreeForFrame({
      octree,
      // When the crop clip box makes this cloud empty (it left the points, or a
      // keep-outside box swallowed them), skip potree's LOD update — an under-
      // filled point budget otherwise makes it stream the whole region (ultra-lag
      // on large clouds). Hide the cloud while empty; restore on the next frame
      // the box overlaps again.
      // A replacement is staging: freeze this octree's LOD where it is, still
      // drawn, so the replacement streams with the whole point budget rather
      // than splitting it with a cloud it is about to replace. Frozen, not
      // skipped: afterUpdate below keeps the overlay/masks/material applied to
      // the tiles it is still showing.
      frozen: () => stagingRef.current,
      shouldSkip: () => {
        const { clipBox: cb, data: d, translation: t } = frameStateRef.current;
        const cropEmpty = !!cb && cropClipsEverything(cb, d.bounds, t ?? { x: 0, y: 0, z: 0 }, frameStateRef.current.rotation, frameStateRef.current.poseMatrix);
        if (cropEmpty !== cropHiddenRef.current) {
          cropHiddenRef.current = cropEmpty;
          const cacheId = d.octree?.cacheId;
          if (cacheId) ((window as any).__octreeCropHidden ??= {})[cacheId] = cropEmpty;
        }
        if (cropEmpty || frameStateRef.current.hideUntilOverlay) {
          if (octree.visible) octree.visible = false;
          return true;
        }
        // Same pathology for a filter that keeps NOTHING: an unfilled point
        // budget makes potree stream the whole region, so a cloud that is
        // entirely masked away costs the most to render. But unlike a crop box
        // this cannot be predicted from bounds — a filter's result depends on
        // per-point attribute values — so it is read back from the LAST mask
        // pass (`drawn === 0` over tiles that were actually loaded) rather than
        // computed ahead. That makes it lag by a frame, which is harmless: the
        // frame it lags by is one that drew nothing anyway.
        //
        // Latched on the FILTER KEY, not on the stats alone. Skipping an entry
        // excludes it from the shared update, so its `afterUpdate` — the thing
        // that refreshes these stats — never runs again (see updateAllPointClouds).
        // Keying on the spec means any edit to the filter re-admits the cloud
        // for one frame, which re-masks and either clears the latch or renews
        // it. Without this a filter that emptied the cloud once would leave it
        // invisible no matter how far the user then widened the range.
        const fs = frameStateRef.current.filterSpec;
        if (fs.clauses.length > 0 && emptyFilterKeyRef.current === fs.key) {
          if (octree.visible) octree.visible = false;
          return true;
        }
        if (!octree.visible) octree.visible = true;
        return false;
      },
      // Keeps per-tile sceneNode.material in sync with the cloud's current
      // material — tiles loaded between material-effect runs get their ref
      // synced here on the next frame.
      afterUpdate: () => {
        const {
          data: d, colorMode: cm, selectedScalarField: field,
          onFirstTilesReady: onReady,
          cropMask: mask, cropMaskKey: maskKey, displayOffset: offset,
          filterSpec: fspec, cacheId: cid,
        } = frameStateRef.current;
        const cur = octree.material;
        const visible = (octree as any).visibleNodes;
        if (!Array.isArray(visible)) return;
        // First frame with geometry actually present. Tell the parent so its
        // bookkeeping / E2E seam sees the event. Deliberately does NOT trigger a
        // shader rebuild — see the note at the top of this component.
        if (!firstTilesFiredRef.current && visible.length > 0) {
          firstTilesFiredRef.current = true;
          onReady?.();
        }
        // Overlay columns into tiles that streamed in since the last frame,
        // BEFORE anything below reads `geometry.attributes`. Per-tile ones
        // start NaN-filled and land a few frames later.
        const fsr = frameStateRef.current;
        applyOverlayColumnsToVisibleNodes(octree, fsr.overlayColumns);
        if (fsr.tileGroups.length > 0) {
          requestTileColumnsForVisibleNodes(octree, fsr.tileGroups, fetchSessionColumnRows,
            () => frameStateRef.current.onTileUnavailable());
          if (tileColumnsComplete(octree, fsr.tileGroups)) fsr.reportTileReady();
        }
        const scalarActive =
          cm === 'scalar' && !!field && !!d.octree?.attributeRanges?.[field];
        // Manual-labeling overlay. Runs BEFORE the scalar swap decision below
        // because while the tool is open the label column OWNS the intensity
        // slot — you cannot paint classes while coloring by reflectance and
        // have any idea what you painted. Tiles already built for this stroke
        // key are skipped, so steady state is a string compare per node.
        // Through frameStateRef: this callback is registered ONCE (deps are
        // [octree]), so a prop read from the closure is frozen at its mount
        // value — labelOverlayRef was null then, and the overlay never ran.
        const overlay = frameStateRef.current.labelOverlayRef?.current ?? null;
        if (overlay) {
          applyLabelOverlayToVisibleNodes(
            octree, offset, overlay, frameStateRef.current.labelCommittedSlug ?? null,
            frameStateRef.current.labelStatsId,
          );
        } else if (labelOverlayWasActiveRef.current) {
          // Tool closed / committed: drop the overlay so the octree's own
          // attribute (or whatever scalar the user picked) colors again.
          clearLabelOverlayFromVisibleNodes(octree, frameStateRef.current.labelStatsId);
        }
        labelOverlayWasActiveRef.current = !!overlay;

        for (const node of visible) {
          const sn = (node as any).sceneNode;
          if (sn && sn.material !== cur) sn.material = cur;
          // Re-apply the scalar→intensity buffer swap to tiles that streamed
          // in since the last material effect. Cheap and idempotent (a
          // reference compare short-circuits already-swapped geometries).
          // Suppressed while the label overlay owns the intensity slot.
          if (!overlay && scalarActive && sn?.geometry) {
            swapScalarIntoIntensity(sn.geometry, field!);
          }
        }
        // Mask tiles that streamed in (or were evicted and reloaded) since the
        // crop effect ran — without this they render their cropped-away points
        // as the LOD fills in. Skips any tile already masked under this key, so
        // the steady-state cost is one string compare per visible node.
        // A FILTER preview needs this just as much as a crop does, and for the
        // same reason: potree streams tiles in continuously, so an unmasked
        // arrival would render the points the filter is meant to hide.
        // The label tool's hidden classes join the same mask. The clause reads
        // the overlay buffer the block above just wrote, and its key carries the
        // overlay's, so a stroke into a hidden class re-masks what it touched.
        // Once used, the pass keeps running (a string compare per tile) so tiles
        // masked while out of view drop the hide when they come back into view.
        const hidden = frameStateRef.current.labelHiddenIndices;
        const labelHide = !!overlay && !!hidden && hidden.length > 0;
        if (labelHide) labelMaskUsedRef.current = true;
        const spec = labelHide
          ? withHiddenLabelClasses(fspec, LABEL_ATTRIBUTE, hidden!, overlay!.key)
          : fspec;
        const key = spec === fspec ? maskKey : visibilityMaskKey(mask, spec);
        if (mask.length > 0 || spec.clauses.length > 0 || labelMaskUsedRef.current) {
          applyCropMaskToVisibleNodes(octree, offset, mask, key, spec, cid);
          // Record whether THIS filter emptied the cloud, so shouldSkip can stop
          // potree refilling an unfillable budget next frame. Keyed by spec, so
          // the latch dies with the filter that caused it.
          const s = (window as any).__octreeMaskByCloud?.[cid ?? ''];
          emptyFilterKeyRef.current =
            fspec.clauses.length > 0 && s && s.tiles > 0 && s.drawn === 0 ? fspec.key : null;
        } else {
          // Keep the E2E stats hook truthful while no mask is active, so a test
          // can read a real "nothing hidden" baseline before drawing.
          publishCropMaskStats(octree, cid);
        }
      },
    });
  }, [octree]);

  // Scene attach + handover. DECLARED LAST ON PURPOSE: passive effects run in
  // declaration order within one flush, so by the time this adds the new octree
  // to the scene, the pose, material, clip, mask and frame-registration effects
  // above have already configured it for `octree` — and removing its
  // predecessor in the same synchronous flush means no rendered frame ever holds
  // both, neither, or a new octree still wearing potree's default material.
  useEffect(() => {
    if (!octree) return;
    const prev = attachedRef.current;
    if (prev === octree) return;
    scene.add(octree);
    attachedRef.current = octree;
    onOctreeReadyRef.current?.(octree);
    const drawnId = cacheIdOfRef.current.get(octree);
    if (drawnId) onOctreeDrawnRef.current?.(drawnId);
    if (prev) {
      scene.remove(prev);
      prev.dispose();
    }
  }, [octree, scene]);

  // Unmount: detach whatever is drawn. (A replacement still staging is disposed
  // by the loader effect's own cleanup.)
  useEffect(() => () => {
    const drawn = attachedRef.current;
    attachedRef.current = null;
    onOctreeReadyRef.current?.(null);
    if (drawn) {
      scene.remove(drawn);
      drawn.dispose();
    }
  }, [scene]);

  // This component returns null because the cloud lives directly on the scene
  // root, not inside a React-managed `<primitive>` element. We still need to
  // render *something* so the component participates in React's tree
  // (useFrame requires a mounted component).
  return null;
}
