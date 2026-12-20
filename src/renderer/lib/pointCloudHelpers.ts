// Pure, stateless helpers extracted from PointCloudViewer.tsx. No React, no
// component state — safe to unit-test directly.
import * as THREE from 'three';
import type { AlignedArrays, CloudFilters, FilterRange, HitPoints, MeshData, ShapeType, MeshColorMode, LADVoxel, PointCloudData, ScalarField } from './pointCloudTypes';
import type { GThetaOverrideSpec, HeliosGrid, HeliosScanEntry, HeliosTriangulationRequest, LADDemRaster, LADRequest, LADScanEntry, LADWoodSplit } from '../utils/backendApi';
import { scanDisplayName, type Scan } from './scan';
import { poseStreamToWire, shiftPoseStream } from './poseStream';
import { colormapColorForValueInto, type ColormapName } from './colormaps';
import { applyTriangleFilter } from './triangleFilter';
import { MISS_ATTRIBUTE } from './classification';

// Does one field's committed filter keep the value `v`? The single definition
// of what a FilterRange means, at the level of one value.
//
// Extracted so the OCTREE preview can share it: octree clouds have no flat
// `PointCloudData` to index into (their values live in per-tile
// `geometry.attributes[slug]` buffers), so `pointPassesFilters` below cannot be
// called on them — but a second, parallel implementation of the same rules is
// exactly the drift that made a categorical filter preview as a no-op and then
// delete points on commit. Everything that decides "does this value survive the
// filter" — flat preview, octree preview, destructive commit — routes here.
//
// Categorical: keep iff the ROUNDED value is a selected class. Values are
// float32, so a class id of 2 can read back as 1.9999999, and a bare
// `includes(v)` would drop every point of that class.
export function filterValueKeeps(f: FilterRange, v: number): boolean {
  if (f.selectedClasses) return f.selectedClasses.includes(Math.round(v));
  if (f.excludedClasses) return !f.excludedClasses.includes(Math.round(v));
  return v >= f.min && v <= f.max;
}

// Does point `i` of a FLAT cloud pass every enabled filter? The single
// definition of the filter predicate, shared by the live viewport preview
// (`PointCloud.tsx`'s drawIndices) and the destructive commit
// (`PointCloudViewer.tsx`'s buildFlatKeepPredicate).
//
// They were two copies, and they had drifted: the preview compared only
// `min`/`max` and ignored `selectedClasses` entirely, so a categorical filter
// (ground_class, wood_class, noise_class) previewed as "nothing removed" — its
// min/max span the whole class range — and then deleted points on commit. One
// predicate means the preview cannot disagree with what Filter/Segment do.
//
// Erased points are NOT handled here: only the commit path knows about them,
// and the preview draws them via a separate index list.
export function pointPassesFilters(
  data: PointCloudData,
  filters: CloudFilters,
  i: number,
): boolean {
  const x = data.positions[i * 3];
  const y = data.positions[i * 3 + 1];
  const z = data.positions[i * 3 + 2];
  if (filters.x.enabled && !filterValueKeeps(filters.x, x)) return false;
  if (filters.y.enabled && !filterValueKeeps(filters.y, y)) return false;
  if (filters.z.enabled && !filterValueKeeps(filters.z, z)) return false;
  if (filters.intensity?.enabled && data.intensities) {
    if (!filterValueKeeps(filters.intensity, data.intensities[i])) return false;
  }
  for (const name in filters.scalarFields) {
    const sf = filters.scalarFields[name];
    if (sf.enabled && data.scalarFields?.[name]) {
      if (!filterValueKeeps(sf, data.scalarFields[name].values[i])) return false;
    }
  }
  return true;
}

// A cloud's filter set with every filter present but disabled: axis ranges
// spanning its bounds, intensity when it has any, and one entry per scalar
// field. Shared by the Filter panel (which seeds its editing state from this)
// and the Noise section (which needs a base to add `noise_class` onto when the
// user has not touched the panel yet).
export function defaultCloudFilters(data: PointCloudData): CloudFilters {
  return {
    x: { min: data.bounds.min.x, max: data.bounds.max.x, enabled: false },
    y: { min: data.bounds.min.y, max: data.bounds.max.y, enabled: false },
    z: { min: data.bounds.min.z, max: data.bounds.max.z, enabled: false },
    intensity: data.intensities ? { min: 0, max: 1, enabled: false } : undefined,
    scalarFields: Object.fromEntries(
      Object.entries(data.scalarFields || {}).map(([name, field]) => [
        name,
        { min: field.min, max: field.max, enabled: false },
      ]),
    ),
  };
}

// Is any filter on `filters` actually enabled? Shared so the preview, the two
// commit handlers and the panel's button gating can't disagree about what
// "has a filter" means.
export function hasEnabledFilter(filters: CloudFilters | undefined | null): boolean {
  if (!filters) return false;
  return !!(filters.x.enabled || filters.y.enabled || filters.z.enabled ||
    filters.intensity?.enabled ||
    Object.values(filters.scalarFields).some(f => f.enabled));
}

// Format a numeric range tick so the colorbar labels stay readable across
// many orders of magnitude.
export function formatColorbarTick(value: number): string {
  if (!isFinite(value)) return '—';
  const abs = Math.abs(value);
  if (abs !== 0 && (abs >= 1e5 || abs < 1e-3)) return value.toExponential(2);
  return value.toLocaleString(undefined, { maximumFractionDigits: 3 });
}

// Round a coordinate suggested for an editable input field. Scene-derived
// values (bounding-box centers, etc.) carry full floating-point precision —
// e.g. -0.035371989011764526 — which is meaningless noise to show in a number
// box the user is meant to read and tweak. Snap to millimeter precision (3
// decimals), matching the crop panel's dimension/center inputs.
export function roundCoord(value: number, decimals = 3): number {
  if (!isFinite(value)) return 0;
  const f = 10 ** decimals;
  return Math.round(value * f) / f;
}

// Round each axis of an {x,y,z} coordinate suggested for input fields.
export function roundCoord3(
  p: { x: number; y: number; z: number },
  decimals = 3,
): { x: number; y: number; z: number } {
  return {
    x: roundCoord(p.x, decimals),
    y: roundCoord(p.y, decimals),
    z: roundCoord(p.z, decimals),
  };
}

// ── Render-only display offset (Layer 2 precision safety net) ──────────────
//
// Projected/UTM scans carry huge coordinates (5e5–1e6+ m). float32 has ~24
// mantissa bits, so at magnitude 5e5 the representable spacing is ~6 cm — and
// vertex BufferAttributes are float32. The grid kinks and QSM/skeleton/triangle
// meshes z-fight because the *vertex data itself* is already quantized the
// moment it lands in the Float32Array, before any matrix is applied. Merely
// translating the object via a float64 `.position` does NOT recover those lost
// bits.
//
// The fix is a render-only `displayOffset`: an INTEGER per-axis offset near the
// scene center. We subtract it from the owned vertex buffers (so the stored
// float32 values are small, ~30 µm spacing) and from the camera (so the image
// is unchanged), then ADD IT BACK at every boundary where a coordinate is shown
// to the user or sent to the backend — exports/payloads stay in true world
// space. `displayOffset` is transient and render-only; it is conceptually
// distinct from a cloud's persistent `worldShift` (world = stored + worldShift).

export type Vec3Like = { x: number; y: number; z: number };

// Per axis: 0 when |center| is below `threshold` (small-coord scenes are a
// complete no-op — buffers shared uncopied, image identical), else the rounded
// integer nearest the center. Integers are exact in float32/float64, so the
// offset is stable across recomputes and never reintroduces fractional error.
export function computeDisplayOffset(
  worldCenter: Vec3Like,
  threshold = 1e4,
): { x: number; y: number; z: number } {
  const pick = (c: number) =>
    !isFinite(c) || Math.abs(c) < threshold ? 0 : Math.round(c);
  return { x: pick(worldCenter.x), y: pick(worldCenter.y), z: pick(worldCenter.z) };
}

// Subtract `offset` from interleaved [x,y,z,...] positions to move them into
// display space. When the offset is all-zero the source array is returned
// UNCHANGED (zero copy — preserves the shared-buffer memory model that keeps
// big flat clouds off the heap twice).
//
// PRECISION NOTE: this only RECOVERS precision when `src` still carries the
// full-precision value. Flat-cloud positions arrive from the backend ALREADY
// float32-quantized (the float64→float32 cast happens server-side in
// `_pack_pointcloud_response`), so re-centering them here cannot restore the
// lost low bits — it only fixes the SECONDARY error (a huge modelView
// translation column / depth-buffer range), which still meaningfully reduces
// shimmer. The PRIMARY fix for renderer-built geometry (QSM/skeleton, whose
// vertices are computed from float64 JSON into a number[] before the single
// float32 cast) is to subtract the offset on that float64 path, where it lands
// the vertex small BEFORE quantization. See QSM3D.appendTube / Skeleton3D.
export function recenterPositions(
  src: Float32Array,
  count: number,
  offset: Vec3Like,
): Float32Array {
  if (offset.x === 0 && offset.y === 0 && offset.z === 0) return src;
  const out = new Float32Array(count * 3);
  for (let i = 0; i < count; i++) {
    out[i * 3] = src[i * 3] - offset.x;
    out[i * 3 + 1] = src[i * 3 + 1] - offset.y;
    out[i * 3 + 2] = src[i * 3 + 2] - offset.z;
  }
  return out;
}

// World↔display scalar point conversion (display = world − offset).
export function worldToDisplay(p: Vec3Like, offset: Vec3Like): { x: number; y: number; z: number } {
  return { x: p.x - offset.x, y: p.y - offset.y, z: p.z - offset.z };
}
export function displayToWorld(p: Vec3Like, offset: Vec3Like): { x: number; y: number; z: number } {
  return { x: p.x + offset.x, y: p.y + offset.y, z: p.z + offset.z };
}

// Convert a display-space view matrix (the live offset camera's
// matrixWorldInverse) into the WORLD-space view matrix the backend needs.
//
// The scene renders a world point p at p − offset, and the display camera's
// view V_disp maps display points to eye space, so V_disp · (p − offset) is the
// eye-space position the user actually saw. The backend reprojects TRUE WORLD
// positions p through the frozen view, so it needs V_world with
// V_world · p == V_disp · (p − offset), i.e.
//   V_world = V_disp · T(−offset)
// (right-multiply by a translation of −offset). The projection matrix is
// unaffected by a uniform translation of geometry + camera (it consumes only
// eye space), so it is frozen and sent unchanged.
export function displayViewToWorldView(
  vDisp: THREE.Matrix4,
  offset: Vec3Like,
): THREE.Matrix4 {
  return vDisp
    .clone()
    .multiply(new THREE.Matrix4().makeTranslation(-offset.x, -offset.y, -offset.z));
}

// Compute bounding box center and size from interleaved [x,y,z,...] positions
export function computeBoundsFromPositions(positions: Float32Array, count: number) {
  const min = new THREE.Vector3(Infinity, Infinity, Infinity);
  const max = new THREE.Vector3(-Infinity, -Infinity, -Infinity);
  for (let i = 0; i < count; i++) {
    const x = positions[i * 3];
    const y = positions[i * 3 + 1];
    const z = positions[i * 3 + 2];
    min.x = Math.min(min.x, x);
    min.y = Math.min(min.y, y);
    min.z = Math.min(min.z, z);
    max.x = Math.max(max.x, x);
    max.y = Math.max(max.y, y);
    max.z = Math.max(max.z, z);
  }
  const center = new THREE.Vector3().addVectors(min, max).multiplyScalar(0.5);
  const size = new THREE.Vector3().subVectors(max, min);
  return { center, size };
}

// Collect a flat cloud's HIT points as the `number[][]` the compute endpoints
// take, dropping sky/miss points (`is_miss != 0`).
//
// A miss is a ray that hit nothing, projected ~1 km out along the beam. Feeding
// misses to any gridding / KD-tree / CSF / triangulation tool inflates the XY/Z
// extent ~1000x, which makes the algorithm HANG rather than error — the single
// most recurring bug class in this codebase. LAD is the one legitimate exception
// (it needs misses for the Beer's-law transmission denominator) and reads them
// on its own path, not through here.
//
// Returns `hitIndices` alongside the points so a caller can scatter a per-point
// result (labels, height-above-ground) back to FULL cloud length — the filtered
// arrays are shorter than `pointCount`, so writing them back directly would
// misalign every scalar field. Pass any per-point arrays that must stay in
// lockstep via `aligned`; each is filtered with the same mask.
/** `[[x, y, z], ...]` as one flat Float32Array, for a binary request frame. */
export function flatFloat32(points: ArrayLike<ArrayLike<number>>): Float32Array {
  const out = new Float32Array(points.length * 3);
  for (let i = 0; i < points.length; i++) {
    const p = points[i];
    out[i * 3] = p[0];
    out[i * 3 + 1] = p[1];
    out[i * 3 + 2] = p[2];
  }
  return out;
}

export function collectHitPoints(
  data: PointCloudData,
  aligned?: AlignedArrays,
): HitPoints {
  const count = data.pointCount;
  const missField = data.scalarFields?.[MISS_ATTRIBUTE];
  // Only trust the miss column when it is aligned to the cloud; a stale or
  // partial column must not silently drop real points.
  const hasMiss = !!missField && missField.values.length === count;

  const points: number[][] = [];
  const hitIndices: number[] = [];
  const out: Record<string, number[]> = {};
  const alignedEntries = Object.entries(aligned ?? {}).filter(
    ([, arr]) => !!arr && arr.length === count,
  ) as [string, ArrayLike<number>][];
  for (const [key] of alignedEntries) out[key] = [];

  for (let i = 0; i < count; i++) {
    if (hasMiss && missField!.values[i] !== 0) continue;
    hitIndices.push(i);
    points.push([
      data.positions[i * 3],
      data.positions[i * 3 + 1],
      data.positions[i * 3 + 2],
    ]);
    for (const [key, arr] of alignedEntries) out[key].push(arr[i]);
  }

  return { points, hitIndices, aligned: out, droppedMisses: count - points.length };
}

// The per-axis extent to seed an absolute-distance PARAMETER from (CSF cloth
// resolution, DEM cell size, and anything else calibrated to "how big is this
// scene").
//
// `bounds.size` is the wrong number for that. It is defined by the most extreme
// point on each axis, so a sky/miss point -- a ray that hit nothing, drawn ~1 km
// out -- sets it single-handedly. On a measured vineyard scan the raw extent is
// ~40 km across where the data is ~1 km, which seeds a CSF cloth resolution
// ~1000x too coarse (one cell covering the whole plot) or a DEM cell size to
// match: not a crash, just silently useless defaults the user has to discover
// and correct by hand.
//
// Preference order:
//   1. `robustExtent` -- the backend's 1st-99th percentile span, computed at
//      import. Present on session/octree clouds only.
//   2. a hits-only min/max, computed here. Flat (in-RAM) clouds carry no
//      robustExtent, so they were the ones actually exposed.
//   3. `bounds.size` -- only when the cloud records no miss column at all, in
//      which case it is already the honest extent.
export function extentForParameterSeeding(data: PointCloudData): Vec3Like | null {
  const robust = data.robustExtent;
  if (robust) return { x: robust[0], y: robust[1], z: robust[2] };

  const count = data.pointCount;
  const missField = data.scalarFields?.[MISS_ATTRIBUTE];
  const hasMiss = !!missField && missField.values.length === count;
  const size = data.bounds?.size;
  // No miss column (or no points to measure): the raw size is all there is, and
  // is correct when nothing was projected out to the miss shell.
  if (!hasMiss || count === 0 || !data.positions?.length) {
    return size ? { x: size.x, y: size.y, z: size.z } : null;
  }

  let minX = Infinity, minY = Infinity, minZ = Infinity;
  let maxX = -Infinity, maxY = -Infinity, maxZ = -Infinity;
  for (let i = 0; i < count; i++) {
    if (missField!.values[i] !== 0) continue;
    const x = data.positions[i * 3], y = data.positions[i * 3 + 1], z = data.positions[i * 3 + 2];
    if (x < minX) minX = x; if (x > maxX) maxX = x;
    if (y < minY) minY = y; if (y > maxY) maxY = y;
    if (z < minZ) minZ = z; if (z > maxZ) maxZ = z;
  }
  // Every point was a miss -- nothing to measure; fall back rather than return
  // an infinite extent.
  if (!isFinite(minX)) return size ? { x: size.x, y: size.y, z: size.z } : null;
  return { x: maxX - minX, y: maxY - minY, z: maxZ - minZ };
}

// The hits-only bounding-box DIAGONAL, for the callers that scale a world-space
// interaction (the erase brush and its slider range) to "how big is this cloud".
// Same argument as `extentForParameterSeeding`, which it delegates to: with the
// ~1 km miss shell included the diagonal is ~1000x the real one, so the brush is
// seeded far larger than the whole visible cloud AND the slider bounds derived
// from it are too, leaving no way to dial it back. Returns 0 when the extent is
// unknown, matching the `diag > 0` guards at the call sites.
export function eraseDiagonal(data: PointCloudData): number {
  const e = extentForParameterSeeding(data);
  if (!e) return 0;
  const d = Math.sqrt(e.x * e.x + e.y * e.y + e.z * e.z);
  return Number.isFinite(d) ? d : 0;
}

// `collectHitPoints` + a point budget: filter misses FIRST, then stride the
// survivors down to `maxPoints`.
//
// The ORDER is the whole point, and getting it backwards is a real bug this
// codebase shipped. Striding first spends the budget on the ~1 km miss shell:
// on a measured vineyard scan (21.06 M points, 61% misses) a 60 k budget strode
// by 351 across the WHOLE array, so ~37 k of the 60 k kept points were misses
// and the actual tree was decimated to ~23 k — a badly-thinned trunk fed to QSM
// even in the cases where the miss extent didn't hang the algorithm outright.
// Filtering first spends the entire budget on real returns.
//
// `used`/`total` report the stride outcome over HITS (total = hit count, not
// cloud size) so a caller's "used N of M points" message describes the data.
export function collectHitPointsCapped(
  data: PointCloudData,
  maxPoints: number,
  aligned?: AlignedArrays,
): HitPoints & { used: number; total: number } {
  const hits = collectHitPoints(data, aligned);
  const total = hits.points.length;
  const stride = maxPoints > 0 && total > maxPoints ? Math.ceil(total / maxPoints) : 1;
  if (stride === 1) return { ...hits, used: total, total };

  const points: number[][] = [];
  const hitIndices: number[] = [];
  const out: Record<string, number[]> = {};
  for (const key of Object.keys(hits.aligned)) out[key] = [];
  for (let i = 0; i < total; i += stride) {
    points.push(hits.points[i]);
    hitIndices.push(hits.hitIndices[i]);
    for (const key of Object.keys(hits.aligned)) out[key].push(hits.aligned[key][i]);
  }
  return {
    points, hitIndices, aligned: out,
    droppedMisses: hits.droppedMisses,
    used: points.length, total,
  };
}

// Scatter a per-hit-point result back to full cloud length, filling non-hit
// (miss) slots with `fill`. Inverse of `collectHitPoints`'s `hitIndices`.
export function scatterToFullLength(
  values: ArrayLike<number>,
  hitIndices: number[],
  fullLength: number,
  fill = 0,
): Float32Array {
  const out = new Float32Array(fullLength);
  if (fill !== 0) out.fill(fill);
  const n = Math.min(values.length, hitIndices.length);
  for (let i = 0; i < n; i++) out[hitIndices[i]] = values[i];
  return out;
}

// Deep-copy a FLAT (in-RAM) point cloud so the copy shares no typed-array
// buffers with the source — mutating one must never corrupt the other. Every
// position/color/intensity array and each scalar field gets a fresh
// Float32Array; the bounds Vector3s are cloned. Callers pass only flat clouds:
// octree-backed clouds carry no points here (they live in a backend session and
// are duplicated server-side), so any `octree` ref is intentionally NOT carried
// over — duplicating that path goes through the backend, not this helper.
export function cloneFlatPointCloudData(data: PointCloudData): PointCloudData {
  const scalarFields = data.scalarFields
    ? Object.fromEntries(
        Object.entries(data.scalarFields).map(([name, f]) => [
          name,
          { ...f, values: new Float32Array(f.values) },
        ]),
      )
    : undefined;
  return {
    positions: new Float32Array(data.positions),
    colors: data.colors ? new Float32Array(data.colors) : undefined,
    intensities: data.intensities ? new Float32Array(data.intensities) : undefined,
    scalarFields,
    pointCount: data.pointCount,
    bounds: {
      min: data.bounds.min.clone(),
      max: data.bounds.max.clone(),
      center: data.bounds.center.clone(),
      size: data.bounds.size.clone(),
    },
    fileName: data.fileName,
  };
}

// Fit a voxel box to a set of world-space axis-aligned bounding boxes (one per
// selected scan, already translation-baked). Returns the center/size a voxel
// mesh needs — a voxel's base geometry is a unit cube (±0.5), so mesh position
// == world center and mesh scale == world size (see voxelMeshToHeliosGrid).
// The box is padded on every side by `eps`, computed as 2% of the largest span
// (floored at 1 cm) so points on the very edge of the cloud aren't clipped by a
// grid face. Returns null when given no boxes or non-finite bounds.
export function fitGridToBounds(
  boxes: Array<{ min: { x: number; y: number; z: number }; max: { x: number; y: number; z: number } }>,
): { center: { x: number; y: number; z: number }; size: { x: number; y: number; z: number } } | null {
  if (boxes.length === 0) return null;
  let minX = Infinity, minY = Infinity, minZ = Infinity;
  let maxX = -Infinity, maxY = -Infinity, maxZ = -Infinity;
  for (const b of boxes) {
    minX = Math.min(minX, b.min.x); minY = Math.min(minY, b.min.y); minZ = Math.min(minZ, b.min.z);
    maxX = Math.max(maxX, b.max.x); maxY = Math.max(maxY, b.max.y); maxZ = Math.max(maxZ, b.max.z);
  }
  if (!Number.isFinite(minX) || !Number.isFinite(maxX)) return null;
  const span = Math.max(maxX - minX, maxY - minY, maxZ - minZ);
  const eps = Math.max(span * 0.02, 0.01);
  return {
    center: { x: (minX + maxX) / 2, y: (minY + maxY) / 2, z: (minZ + maxZ) / 2 },
    size: { x: maxX - minX + 2 * eps, y: maxY - minY + 2 * eps, z: maxZ - minZ + 2 * eps },
  };
}

// Convert a voxel-box mesh into the explicit Helios triangulation grid the
// backend expects. A voxel shape's base geometry is a unit cube spanning
// ±0.5, so its world center is the mesh position and its world size equals the
// mesh scale directly. `subdivisions` becomes the grid's per-axis cell count
// (defaulting to a single cell when unset). `rotationDeg` is the box's z-Euler
// angle (degrees); a meaningful non-zero value becomes the grid's azimuthal
// rotation (only z is representable in a Helios grid — x/y tilt is ignored).
// Returns null when the mesh carries no grid subdivisions (i.e. it isn't a
// voxel box).
export function voxelMeshToHeliosGrid(
  position: { x: number; y: number; z: number } | undefined,
  scale: { x: number; y: number; z: number } | undefined,
  subdivisions: { x: number; y: number; z: number } | undefined,
  rotationDeg?: number,
  // Terrain-following ("snapped") grid: per-column z offsets + kept mask. When
  // present they ride along into the HeliosGrid so the backend builds exactly the
  // displaced grid the viewport shows (authoritative — no DEM re-sampling).
  groundSnap?: { columnOffsets: Float32Array; keptMask: Uint8Array },
): HeliosGrid | null {
  if (!subdivisions) return null;
  const p = position ?? { x: 0, y: 0, z: 0 };
  const s = scale ?? { x: 1, y: 1, z: 1 };
  const grid: HeliosGrid = {
    center: [p.x, p.y, p.z],
    size: [s.x, s.y, s.z],
    nx: Math.max(1, Math.round(subdivisions.x)),
    ny: Math.max(1, Math.round(subdivisions.y)),
    nz: Math.max(1, Math.round(subdivisions.z)),
  };
  if (rotationDeg && Math.abs(rotationDeg) > 1e-6) grid.rotation = rotationDeg;
  if (groundSnap && groundSnap.columnOffsets.length === grid.nx * grid.ny) {
    grid.column_offsets = Array.from(groundSnap.columnOffsets);
    grid.kept_columns = Array.from(groundSnap.keptMask, v => v !== 0);
  }
  return grid;
}

// Signature of a voxel grid's transform + subdivisions. Stored on a snap so a
// reactive guard can clear stale offsets the instant the grid is moved, resized,
// rotated, or re-divided (the offsets are computed against this exact geometry).
export function gridSnapSignature(
  position: { x: number; y: number; z: number } | undefined,
  scale: { x: number; y: number; z: number } | undefined,
  subdivisions: { x: number; y: number; z: number } | undefined,
  rotationDeg?: number,
): string {
  const p = position ?? { x: 0, y: 0, z: 0 };
  const s = scale ?? { x: 1, y: 1, z: 1 };
  const g = subdivisions ?? { x: 1, y: 1, z: 1 };
  const r = rotationDeg ?? 0;
  const f = (n: number) => Number(n).toFixed(6);
  return `${f(p.x)},${f(p.y)},${f(p.z)}|${f(s.x)},${f(s.y)},${f(s.z)}|${f(r)}|` +
    `${Math.round(g.x)},${Math.round(g.y)},${Math.round(g.z)}`;
}

// Convert a snapped grid's per-column WORLD-z offsets into LOCAL-space offsets for
// rendering. The grid renders as a unit cube (±0.5 local) scaled by size.z, so a
// world-z shift maps to localZ = worldZ / size.z. The shift is purely vertical and
// the grid's only rotation is azimuthal (about +z, applied by the parent group
// AFTER), so it is rotation-invariant — matching how Helios bakes z then rotates.
// This is the single helper feeding BOTH the wireframe and the face geometry, so
// they can never diverge. Returns a Float32Array (len nx*ny) of local offsets.
export function gridColumnLocalOffsets(
  columnOffsets: Float32Array,
  sizeZ: number,
): Float32Array {
  const inv = sizeZ !== 0 ? 1 / sizeZ : 0;
  const out = new Float32Array(columnOffsets.length);
  for (let i = 0; i < columnOffsets.length; i++) out[i] = columnOffsets[i] * inv;
  return out;
}

// Per-triangle geometry derived from the face normal, in the leaf-angle
// convention (Z up). Single source of truth for the mesh pseudocolor modes
// (computeMeshTriangleScalars) and the leaf-angle distribution
// (leafAngleDistribution.ts), so both read identical angles/areas.
//   inclination — angle of the face normal from +Z, folded to [0,90]deg
//                 (0 = horizontal face, 90 = vertical); NaN for degenerate tris.
//   azimuth     — bearing of the (outward) normal's horizontal projection in
//                 [0,360)deg; NaN for (near-)horizontal faces with no meaningful
//                 azimuth. See `outwardRef` for how "outward" is decided.
//   area        — triangle area in the mesh's squared units (always finite >= 0).
// `vertices` is x,y,z-interleaved; `indices` is the flat triangle index list;
// `t` is the triangle ordinal (reads indices[t*3 .. t*3+2]).
//
// `outwardRef` (optional) is a point the facet's outward normal should face —
// the sensor origin that scanned this triangle. When given, the normal is
// oriented toward it (away from the surface, toward the scanner), so a scanned
// closed surface like a sphere reads a CONTINUOUS outward azimuth with no
// hemisphere seam. When omitted (no scan provenance, or unreliable winding), we
// fall back to orienting the normal into the upper hemisphere (flip when nz<0),
// which is deterministic but seams a sphere at its equator. Inclination is
// orientation-independent (uses |nz|), so this only affects azimuth.
export function triangleGeometry(
  vertices: Float32Array | number[],
  indices: Uint32Array | number[],
  t: number,
  outwardRef?: { x: number; y: number; z: number } | null,
): { inclination: number; azimuth: number; area: number } {
  const out = { inclination: 0, azimuth: 0, area: 0 };
  triangleGeometryInto(vertices, indices, t, outwardRef ?? null, out);
  return out;
}

// Allocation-free variant of `triangleGeometry`: writes the result into the
// caller-supplied `out` object instead of returning a fresh one. Hot per-
// triangle loops (millions of facets) reuse a single scratch object so they
// don't spawn millions of throwaway objects — the GC churn that otherwise
// freezes the UI and OOMs the renderer when coloring a large mesh.
export function triangleGeometryInto(
  vertices: Float32Array | number[],
  indices: Uint32Array | number[],
  t: number,
  outwardRef: { x: number; y: number; z: number } | null,
  out: { inclination: number; azimuth: number; area: number },
): void {
  const i0 = indices[t * 3], i1 = indices[t * 3 + 1], i2 = indices[t * 3 + 2];
  const ax = vertices[i0 * 3], ay = vertices[i0 * 3 + 1], az = vertices[i0 * 3 + 2];
  const bx = vertices[i1 * 3], by = vertices[i1 * 3 + 1], bz = vertices[i1 * 3 + 2];
  const cx = vertices[i2 * 3], cy = vertices[i2 * 3 + 1], cz = vertices[i2 * 3 + 2];
  // n = (b - a) x (c - a); |n| = 2 * area; direction = face normal.
  const e1x = bx - ax, e1y = by - ay, e1z = bz - az;
  const e2x = cx - ax, e2y = cy - ay, e2z = cz - az;
  const nx = e1y * e2z - e1z * e2y;
  const ny = e1z * e2x - e1x * e2z;
  const nz = e1x * e2y - e1y * e2x;
  const len = Math.hypot(nx, ny, nz);
  const area = 0.5 * len;
  out.area = area;

  if (len < 1e-20) {
    out.inclination = NaN;
    out.azimuth = NaN;
    return;
  }
  // Inclination folds up/down faces together via |n.z|.
  out.inclination = Math.acos(Math.min(1, Math.abs(nz / len))) * (180 / Math.PI);

  // Orient the normal before reading its bearing.
  let ox = nx, oy = ny, oz = nz;
  if (outwardRef) {
    // Point the normal toward the scanner: flip it if it currently points away
    // from `outwardRef` (negative dot with centroid→ref). Gives the true
    // outward direction on a scanned surface regardless of triangle winding.
    const gx = (ax + bx + cx) / 3, gy = (ay + by + cy) / 3, gz = (az + bz + cz) / 3;
    const rx = outwardRef.x - gx, ry = outwardRef.y - gy, rz = outwardRef.z - gz;
    if (nx * rx + ny * ry + nz * rz < 0) { ox = -ox; oy = -oy; oz = -oz; }
  } else if (nz < 0) {
    // No reference: fold into the upper hemisphere for determinism.
    ox = -ox; oy = -oy; oz = -oz;
  }

  // Azimuth: compass bearing of the oriented normal's horizontal projection.
  const h = Math.hypot(ox, oy);
  if (h < 1e-12) {
    out.azimuth = NaN;  // (near-)horizontal face has no meaningful azimuth
  } else {
    let deg = Math.atan2(oy, ox) * (180 / Math.PI);
    if (deg < 0) deg += 360;
    out.azimuth = deg;
  }
}

// Resolve the per-triangle outward reference (the scanner origin that saw
// triangle `t`) from a mesh's scan provenance, or null when the mesh carries no
// scan origins. Pass the result as `triangleGeometry`'s `outwardRef` so azimuth
// uses the true outward normal. Returns a closure so the flat scanOrigins
// buffer is decoded lazily per triangle without per-call allocation.
export function outwardRefForMesh(
  data: MeshData,
): ((t: number) => { x: number; y: number; z: number } | null) | null {
  const { triangleScanIds, scanOrigins } = data;
  if (!triangleScanIds || !scanOrigins) return null;
  const nScans = scanOrigins.length / 3;
  return (t: number) => {
    const s = triangleScanIds[t];
    if (s < 0 || s >= nScans) return null;
    return { x: scanOrigins[s * 3], y: scanOrigins[s * 3 + 1], z: scanOrigins[s * 3 + 2] };
  };
}

// Compute one scalar per triangle of a mesh for a given pseudocolor mode.
// Returns the per-triangle values plus their finite min/max (for the colorbar).
// 'solid' returns null — there's nothing to scale.
//   inclination: angle between the face normal and the +Z axis, in degrees,
//                folded to [0,90] so up- and down-facing faces read the same
//                (a horizontal face is 0deg, a vertical one 90deg).
//   azimuth:     compass bearing of the normal's horizontal projection, in
//                [0,360) degrees; near-horizontal faces (no azimuth) are NaN.
//   area:        triangle area in the mesh's units squared.
//
// IMPORTANT (azimuth/normal orientation): a triangulated point cloud has no
// consistent face winding, so the raw cross-product normal points to an
// arbitrary side per triangle. For azimuth we orient each normal toward the
// scanner that saw the triangle when the mesh carries scan origins (true
// outward bearing, continuous across a closed surface); otherwise we fall back
// to folding into the upper hemisphere (deterministic but seams a sphere at the
// equator). See `triangleGeometry`/`outwardRefForMesh`. Inclination uses |n.z|
// and is orientation-independent.
export function computeMeshTriangleScalars(
  data: MeshData,
  mode: MeshColorMode,
  layerValues?: Float32Array,
): { values: Float32Array; min: number; max: number } | null {
  if (mode === 'solid') return null;

  const { vertices, indices, triangleCount } = data;
  const values = new Float32Array(triangleCount);
  let min = Infinity;
  let max = -Infinity;

  // Layer: color each triangle by the centroid of its 3 vertices' stored layer
  // values (a DTM's elevation / density / intensity / hillshade / slope / aspect
  // band). `layerValues` is one value per mesh vertex, aligned to `vertices`.
  if (mode === 'layer') {
    if (!layerValues) return null;
    for (let t = 0; t < triangleCount; t++) {
      const a = indices[t * 3], b = indices[t * 3 + 1], c = indices[t * 3 + 2];
      const v = (layerValues[a] + layerValues[b] + layerValues[c]) / 3;
      values[t] = v;
      if (Number.isFinite(v)) { if (v < min) min = v; if (v > max) max = v; }
    }
    if (!Number.isFinite(min) || !Number.isFinite(max)) return { values, min: 0, max: 1 };
    return { values, min, max };
  }

  // Geometric modes: inclination (normal zenith), azimuth (normal bearing), area.
  const geomKind = mode === 'inclination' ? 'inclination'
    : mode === 'azimuth' ? 'azimuth'
    : 'area';
  // Only azimuth needs the outward reference; skip the lookup otherwise.
  const refFor = geomKind === 'azimuth' ? outwardRefForMesh(data) : null;

  // Reused scratch — see `triangleGeometryInto`. Allocating one object per
  // triangle here (millions of them) is what flooded the GC and OOM'd the
  // renderer on large meshes.
  const g = { inclination: 0, azimuth: 0, area: 0 };
  for (let t = 0; t < triangleCount; t++) {
    triangleGeometryInto(vertices, indices, t, refFor ? refFor(t) : null, g);
    const v = geomKind === 'area' ? g.area
      : geomKind === 'inclination' ? g.inclination
      : g.azimuth;

    values[t] = v;
    if (Number.isFinite(v)) {
      if (v < min) min = v;
      if (v > max) max = v;
    }
  }

  if (!Number.isFinite(min) || !Number.isFinite(max)) {
    return { values, min: 0, max: 1 };
  }
  return { values, min, max };
}

// Expand a mesh's indexed vertices into the non-indexed position buffer that
// per-triangle coloring requires (3 unique vertices per triangle, 9 floats per
// triangle). This depends ONLY on the geometry, not the color mode or colormap,
// so callers cache it once per mesh and reuse it across color-mode changes —
// re-expanding it on every recolor wastes a 100+ MB allocation and GPU upload
// on multi-million-triangle meshes.
export function buildMeshNonIndexedPositions(data: MeshData): Float32Array {
  const { vertices, indices, triangleCount } = data;
  const positions = new Float32Array(triangleCount * 9);
  for (let t = 0; t < triangleCount; t++) {
    for (let k = 0; k < 3; k++) {
      const src = indices[t * 3 + k] * 3;
      const dst = (t * 3 + k) * 3;
      positions[dst] = vertices[src];
      positions[dst + 1] = vertices[src + 1];
      positions[dst + 2] = vertices[src + 2];
    }
  }
  return positions;
}

// Build just the non-indexed per-triangle color buffer for a scalar mode (9
// floats per triangle, all three vertices of a face share the face's color),
// plus the scalar range used. Separate from the positions so a recolor only
// rebuilds/uploads the colors. `rangeOverride` pins the colorbar scale;
// otherwise the data's own min/max is used. Returns null for 'solid'.
export function buildMeshTriangleColors(
  data: MeshData,
  mode: MeshColorMode,
  colormap: ColormapName,
  rangeOverride?: { min: number; max: number },
  layerValues?: Float32Array,
): { colors: Float32Array; min: number; max: number } | null {
  const scalars = computeMeshTriangleScalars(data, mode, layerValues);
  if (!scalars) return null;

  const { triangleCount } = data;
  const colors = new Float32Array(triangleCount * 9);

  const min = rangeOverride?.min ?? scalars.min;
  const max = rangeOverride?.max ?? scalars.max;
  // Reused 3-slot scratch so the colormap lookup doesn't allocate per triangle.
  // Value-keyed: a discrete (label) colormap colors a layer by its integer
  // value, a gradient by its position in [min,max].
  const rgb = new Float32Array(3);
  for (let t = 0; t < triangleCount; t++) {
    const value = scalars.values[t];
    colormapColorForValueInto(colormap, Number.isFinite(value) ? value : min, min, max, rgb, 0);
    const base = t * 9;
    for (let k = 0; k < 3; k++) {
      const dst = base + k * 3;
      colors[dst] = rgb[0];
      colors[dst + 1] = rgb[1];
      colors[dst + 2] = rgb[2];
    }
  }

  return { colors, min, max };
}

// Build non-indexed geometry buffers that color each triangle by a per-triangle
// scalar (positions + colors together). Thin wrapper over
// `buildMeshNonIndexedPositions` + `buildMeshTriangleColors`; the viewer caches
// those two halves separately, but this combined form is convenient for tests
// and one-shot callers. Returns null for 'solid'.
export function buildMeshTriangleColorBuffers(
  data: MeshData,
  mode: MeshColorMode,
  colormap: ColormapName,
  rangeOverride?: { min: number; max: number },
  layerValues?: Float32Array,
): { positions: Float32Array; colors: Float32Array; min: number; max: number } | null {
  const built = buildMeshTriangleColors(data, mode, colormap, rangeOverride, layerValues);
  if (!built) return null;
  return {
    positions: buildMeshNonIndexedPositions(data),
    colors: built.colors,
    min: built.min,
    max: built.max,
  };
}

// Human-readable colorbar label for a mesh pseudocolor mode. The 'layer' mode's
// caption comes from the selected layer's stored `label`, not from here.
export function meshColorModeLabel(mode: MeshColorMode): string {
  switch (mode) {
    case 'inclination': return 'Inclination (°)';
    case 'azimuth': return 'Azimuth (°)';
    case 'area': return 'Triangle area';
    case 'scan': return 'Source scan';
    default: return '';
  }
}

// Whether a mesh carries the per-triangle scan provenance needed for the
// 'scan' color mode (a Helios multi-scan mesh).
export function meshHasScanColors(data: MeshData): boolean {
  return !!data.triangleScanIds
    && data.triangleScanIds.length === data.triangleCount
    && !!data.scanColors
    && data.scanColors.length > 0;
}

// Build non-indexed buffers that color each triangle by its source scan's
// color. Categorical (no colormap/normalization): each triangle's scan index
// looks up a hex color in `data.scanColors`. Returns null when the mesh has no
// scan provenance. Like the scalar builder, expands to 3 unique vertices per
// triangle (9 floats per triangle).
export function buildMeshScanColorBuffers(
  data: MeshData,
): { positions: Float32Array; colors: Float32Array } | null {
  const colors = buildMeshScanColors(data);
  if (!colors) return null;
  return { positions: buildMeshNonIndexedPositions(data), colors };
}

// Build just the non-indexed per-triangle scan-color buffer (9 floats per
// triangle). Like `buildMeshTriangleColors` but categorical: each triangle's
// scan index looks up a hex color in `data.scanColors`. Separate from the
// positions so the viewer caches them independently. Returns null with no scan
// provenance.
export function buildMeshScanColors(data: MeshData): Float32Array | null {
  if (!meshHasScanColors(data)) return null;

  const { triangleCount, triangleScanIds, scanColors } = data;
  const ids = triangleScanIds!;
  const palette = scanColors!;
  const colors = new Float32Array(triangleCount * 9);

  // Pre-parse each scan's hex color to linear-ish RGB once.
  const rgb = palette.map(hex => {
    const c = new THREE.Color(hex);
    return [c.r, c.g, c.b] as const;
  });
  const fallback = [0.6, 0.6, 0.6] as const; // out-of-range scan id

  for (let t = 0; t < triangleCount; t++) {
    const sid = ids[t];
    const [r, g, b] = (sid >= 0 && sid < rgb.length) ? rgb[sid] : fallback;
    const base = t * 9;
    for (let k = 0; k < 3; k++) {
      const dst = base + k * 3;
      colors[dst] = r;
      colors[dst + 1] = g;
      colors[dst + 2] = b;
    }
  }

  return colors;
}

// Fuzzy search helper. Returns 2 for an exact substring match, 1 for an
// in-order subsequence match (or empty query), 0 otherwise.
export function fuzzyMatch(query: string, text: string): number {
  const q = query.toLowerCase();
  const t = text.toLowerCase();
  if (!q) return 1;
  if (t.includes(q)) return 2; // Exact substring match
  // Check if all chars appear in order
  let qi = 0;
  for (let ti = 0; ti < t.length && qi < q.length; ti++) {
    if (t[ti] === q[qi]) qi++;
  }
  return qi === q.length ? 1 : 0;
}

// Octree attribute names that have a dedicated render path (geometry / color /
// intensity), so they must never appear in the *scalar* picker. Everything else
// in the octree metadata IS a user-selectable scalar — including the standard
// LAS dimensions the backend now carries explicitly (classification, scan_angle,
// point_source_id, user_data, …; see `_read_las_into_arrays`). Those used to be
// filtered out here, but the backend rebuilds the octree from session arrays and
// only surfaces a dim when it holds non-constant data, so carrying them through
// to the picker is the whole point of the fix. Compared case-insensitively.
// PotreeConverter 2.x can emit position/color with spaces ('rgb', 'position');
// the potree-core decoder uses the squashed forms — list both spellings.
//
// PotreeConverter also writes LAS standard point dimensions (return number,
// scan angle rank, gps-time, …) even when the source is a plain XYZ with no such
// data — they come through degenerate (all-zero). These are sensor/schema
// plumbing, not user-meaningful scalars, so they must NOT appear in the
// color-by picker. Names are PotreeConverter's exact spellings (spaces and the
// hyphen in 'gps-time'); the filter lowercases before comparing.
//
// NOTE: 'classification' is intentionally NOT filtered — it's a real LAS dim a
// user may have segmented (ground/wood/leaf), so it stays selectable.
// PotreeConverter emits the per-point time column under its LAS dimension name,
// `gps-time`. Phytograph's canonical slug for the same data is `timestamp` —
// what the export allowlist, missColumnsAvailable and the multi-return columns
// all look for.
//
// The two names live at DIFFERENT layers and must not be conflated:
//
//   `gps-time`  is the octree BUFFER KEY. `swapScalarIntoIntensity` does a bare
//               `geometry.attributes[field]` lookup, so color-by only works if
//               the name matches what PotreeConverter actually wrote. Renaming
//               it in the octree view made that lookup miss and no-op, leaving
//               the shader on the previous buffer: the legend showed the
//               timestamp range while the points stayed colored by intensity.
//
//   `timestamp` is the EXPORT/COMPUTE slug. The backend allowlist and the
//               multi-return join key both use it.
//
// So the mapping happens at the presentation boundary, via these two helpers,
// and never by rewriting the attribute name in `attributeRanges`.
export const OCTREE_GPS_TIME_ATTRIBUTE = 'gps-time';
export const TIMESTAMP_SLUG = 'timestamp';

/** Octree buffer key → canonical Phytograph slug (identity for everything else). */
export function octreeAttributeSlug(name: string): string {
  return name === OCTREE_GPS_TIME_ATTRIBUTE ? TIMESTAMP_SLUG : name;
}

/**
 * Display label for a column, given the octree's label map.
 *
 * The maps are keyed by the octree BUFFER name (`gps-time`), but callers hold
 * the CANONICAL slug (`timestamp`) — the export picker renames on the way in.
 * A direct lookup therefore misses for exactly that column, which is how the
 * export list ended up showing a bare lowercase `timestamp` while the Scans
 * panel and the Color-by picker both said "Timestamp".
 *
 * Falls back to the slug itself, so an unlabeled column still reads sensibly.
 */
export function displayLabelFor(
  slug: string,
  labels?: Record<string, string>,
): string {
  if (!labels) return slug;
  if (labels[slug] !== undefined) return labels[slug];
  const bufferKey = slugToOctreeAttribute(slug, Object.keys(labels));
  return labels[bufferKey] ?? slug;
}

/** Canonical slug → octree buffer key. Inverse of `octreeAttributeSlug`. */
export function slugToOctreeAttribute(
  slug: string,
  available: Iterable<string>,
): string {
  if (slug !== TIMESTAMP_SLUG) return slug;
  // Only remap when the octree really carries PotreeConverter's spelling: an
  // ASCII import can have a genuine `timestamp` attribute of its own.
  for (const a of available) {
    if (a === TIMESTAMP_SLUG) return TIMESTAMP_SLUG;
  }
  for (const a of available) {
    if (a === OCTREE_GPS_TIME_ATTRIBUTE) return OCTREE_GPS_TIME_ATTRIBUTE;
  }
  return slug;
}

export const OCTREE_BUILTIN_ATTRIBUTES = new Set([
  'position', 'rgb', 'rgba', 'color', 'intensity',
  'normal', 'indices', 'spacing',
  // LAS sensor/schema dimensions PotreeConverter always emits (degenerate for
  // non-LAS sources); never user-meaningful as a color-by field.
  'return number', 'number of returns',
  'scan angle rank', 'user data', 'point source id',
  // NOT 'gps-time': on a LAS/LAZ or .riproject import it IS the real time
  // column — colorable, exportable, and the key LAD joins a trajectory on. A
  // cloud that never had one reports an all-zero range, which the
  // degenerate-range filter below suppresses.
]);

// Derive the selectable scalar-field options for an octree-backed cloud from
// its per-attribute ranges, filtering out builtin schema attributes and
// applying human-readable labels. Returns `{ value, label }` pairs sorted by
// label so the picker order is stable. `value` is the on-disk attribute slug
// (what OctreePointCloud uses to find the geometry buffer); `label` is the
// display text (falls back to the slug when no label was supplied).
export function octreeScalarFieldOptions(
  attributeRanges?: Record<string, { min: number[]; max: number[] }>,
  attributeLabels?: Record<string, string>,
): Array<{ value: string; label: string }> {
  if (!attributeRanges) return [];
  return Object.keys(attributeRanges)
    .filter((name) => !OCTREE_BUILTIN_ATTRIBUTES.has(name.toLowerCase()))
    // Drop `gps-time` ONLY when it is a degenerate schema artifact.
    //
    // PotreeConverter writes the full LAS point schema even for an ASCII source,
    // so a cloud carrying a real `timestamp` column ALSO reports an all-zero
    // `gps-time`. Offering both shows the same quantity twice, one of them
    // empty — and with the label applied they read identically in the menu.
    //
    // Scoped to the time column on purpose. A blanket degenerate filter would
    // also hide an all-zero `classification`, which is deliberately KEPT: a user
    // may have segmented into it, and an empty class column is meaningful there
    // in a way an empty duplicate of an existing column is not.
    .filter((name) => {
      if (name !== OCTREE_GPS_TIME_ATTRIBUTE) return true;
      const r = attributeRanges[name];
      if (!r?.min?.length || !r?.max?.length) return true;  // no range ⇒ keep
      return !(r.min.every((v) => v === 0) && r.max.every((v) => v === 0));
    })
    .map((name) => ({ value: name, label: attributeLabels?.[name] ?? name }))
    .sort((a, b) => a.label.localeCompare(b.label));
}

// Turn a synthetic scan's returned per-hit scalar arrays into the cloud's
// color-by `scalarFields` map, honoring the user's retained-fields selection.
//
//   - `intensity` is never a scalar field — it owns a dedicated color mode and
//     the cloud's `intensities` array — so it's skipped here (the caller pulls
//     it out separately) and returned via `intensities`.
//   - A STANDARD field (per `standardSlugs`) the user did NOT retain is pruned,
//     so it never reaches the picker.
//   - A RETAINED field is kept even when constant (bypassing the variance check)
//     so e.g. a single-sweep `timestamp` still shows in Color by. Anything else
//     keeps the legacy varies-only rule (constant fields are useless to color by
//     and would clutter the picker).
//   - All-NaN fields are always dropped (the backend already prunes them, but
//     guard here too).
export function assembleScanScalarFields(
  scalars: Record<string, Float32Array>,
  n: number,
  retainedSlugs: Iterable<string>,
  standardSlugs: Iterable<string>,
): { scalarFields: Record<string, ScalarField>; intensities?: Float32Array } {
  const retainedSet = new Set(retainedSlugs);
  const standardSet = new Set(standardSlugs);
  const scalarFields: Record<string, ScalarField> = {};
  let intensities: Float32Array | undefined;
  for (const [name, arr] of Object.entries(scalars)) {
    if (!arr || arr.length !== n) continue;
    if (name === 'intensity') { intensities = arr; continue; }
    // Prune any standard field the user didn't retain.
    if (standardSet.has(name) && !retainedSet.has(name)) continue;
    let mn = Infinity, mx = -Infinity;
    for (const v of arr) { if (Number.isFinite(v)) { if (v < mn) mn = v; if (v > mx) mx = v; } }
    if (!Number.isFinite(mn) || !Number.isFinite(mx)) continue; // all-NaN
    if (retainedSet.has(name) || mn !== mx) {
      scalarFields[name] = { values: arr, min: mn, max: mx };
    }
  }
  return { scalarFields, intensities };
}

// Generate mesh data from shape type with default unit size
export function generateShapeMesh(shapeType: ShapeType): MeshData {
  let geometry: THREE.BufferGeometry;
  const segments = 32;

  switch (shapeType) {
    case 'voxel':
      // Unit cube
      geometry = new THREE.BoxGeometry(1, 1, 1);
      break;
    case 'sphere':
      // Unit sphere (radius 0.5, diameter 1)
      geometry = new THREE.SphereGeometry(0.5, segments, segments / 2);
      break;
    case 'cylinder':
      // Unit cylinder (radius 0.5, height 1), rotated so flat side is down (Z-up)
      geometry = new THREE.CylinderGeometry(0.5, 0.5, 1, segments, 1);
      geometry.rotateX(-Math.PI / 2);
      break;
    case 'cone':
      // Unit cone (base radius 0.5, height 1), rotated so flat side is down (Z-up)
      geometry = new THREE.CylinderGeometry(0, 0.5, 1, segments, 1);
      geometry.rotateX(-Math.PI / 2);
      break;
    case 'plane':
      // Unit quad in the XY plane (facing +Z). Width/length come from the mesh's
      // per-axis scale transform; Euler rotation reorients it.
      geometry = new THREE.PlaneGeometry(1, 1);
      break;
    default:
      geometry = new THREE.BoxGeometry(1, 1, 1);
  }

  // Ensure geometry has non-indexed buffer
  const nonIndexedGeometry = geometry.toNonIndexed ? geometry.toNonIndexed() : geometry;
  nonIndexedGeometry.computeVertexNormals();

  // Extract vertices and create indices
  const positionAttr = nonIndexedGeometry.getAttribute('position') as THREE.BufferAttribute;
  const normalAttr = nonIndexedGeometry.getAttribute('normal') as THREE.BufferAttribute;

  const vertexCount = positionAttr.count;
  const vertices = new Float32Array(positionAttr.array);
  const normals = normalAttr ? new Float32Array(normalAttr.array) : undefined;

  // Create triangle indices (for non-indexed geometry, just sequential)
  const triangleCount = Math.floor(vertexCount / 3);
  const indices = new Uint32Array(vertexCount);
  for (let i = 0; i < vertexCount; i++) {
    indices[i] = i;
  }

  geometry.dispose();
  nonIndexedGeometry.dispose();

  return {
    vertices,
    indices,
    normals,
    vertexCount,
    triangleCount,
  };
}

// ==================== LEAF AREA DENSITY (LAD) HELPERS ====================

// Normalize a LAD value to a [0,1] colormap parameter, clamped. Returns 0 when
// the domain is degenerate (min >= max) or the value isn't finite, so empty
// cells map to the low end of the colormap rather than producing NaN colors.
export function ladColorT(lad: number, min: number, max: number): number {
  if (!isFinite(lad) || !isFinite(min) || !isFinite(max) || max <= min) return 0;
  const t = (lad - min) / (max - min);
  return t < 0 ? 0 : t > 1 ? 1 : t;
}

// Finite min/max of LAD across a voxel set, ignoring empty cells when asked.
// Falls back to [0, 0] when there's nothing to scale.
export function ladRange(
  voxels: LADVoxel[],
  ignoreEmpty = true,
  field: 'lad' | 'wad' | 'pad' | 'lad_corrected' = 'lad',
): { min: number; max: number } {
  let min = Infinity;
  let max = -Infinity;
  for (const v of voxels) {
    // Same value the renderer paints, so the colorbar domain cannot disagree
    // with the ramp. A voxel with no wood fields reads 0 for wad/pad, which is
    // the correct "no wood attributed here".
    const value = field === 'wad'
      ? (v.wad ?? 0)
      : field === 'pad'
        ? (v.pad ?? (v.lad + (v.wad ?? 0)))
        : field === 'lad_corrected'
          ? (v.ladCorrected ?? 0)
          : v.lad;
    if (ignoreEmpty && (v.hitCount === 0 || value <= 0)) continue;
    if (!isFinite(value)) continue;
    if (value < min) min = value;
    if (value > max) max = value;
  }
  if (!isFinite(min) || !isFinite(max)) return { min: 0, max: 0 };
  return { min, max };
}

// Resolve a scan's point-data SOURCE for a Helios request (triangulation or LAD)
// by the priority the backend feed expects, and write it onto `entry`:
//   1. session_id — a session-backed (octree) cloud: the backend triangulates its
//      surviving in-RAM HIT points (deletions honored, sky/miss points excluded).
//      This is the source of truth after ANY edit (crop/erase/backfill/segment),
//      so the original file is never re-read. Sent ALONE, never with file_path:
//      the file predates every edit and every import-wizard choice, so a
//      "restart fallback" would silently compute on data the user never saw.
//      A stale session must fail loudly and tell the user to re-import.
//   2. file_path — a file-backed cloud with no session (Helios reads it from disk;
//      tiny request body, original columns preserved).
//   3. inline points — a FLAT in-RAM cloud with populated positions and neither a
//      session nor a source file (e.g. a synthetic scan).
// The `positions.length > 0` guard on (3) is load-bearing: an octree cloud has
// EMPTY positions but a full pointCount, so an unguarded points loop would
// serialize millions of `[undefined, undefined, undefined]` (including any
// backfilled misses) into a multi-hundred-MB JSON body that OOM'd the backend's
// pydantic parse. Returns true if a source was found, false if the scan has none.
export function resolveHeliosScanSource(scan: Scan, entry: HeliosScanEntry): boolean {
  const sessionId = scan.data?.octree?.sessionId;
  if (sessionId) {
    entry.session_id = sessionId;
    return true;
  }
  if (scan.sourcePath) {
    entry.file_path = scan.sourcePath;
    entry.ascii_format = scan.asciiFormat ?? null;
    return true;
  }
  if (scan.data && scan.data.positions.length > 0) {
    const points: number[][] = [];
    for (let i = 0; i < scan.data.pointCount; i++) {
      const idx = i * 3;
      points.push([scan.data.positions[idx], scan.data.positions[idx + 1], scan.data.positions[idx + 2]]);
    }
    entry.points = points;
    return true;
  }
  return false;
}

// Assemble a Helios triangulation request from the selected scans + optional
// voxel grid. Pure so it can be unit-tested. Runs UNFILTERED (lmax/aspect huge):
// the backend returns every candidate triangle and the interactive Lmax/aspect
// filter is applied client-side afterwards. Throws if a scan has no resolvable
// point source (see resolveHeliosScanSource).
export function buildHeliosTriangulationRequest(
  scans: Scan[],
  grid: HeliosGrid | null,
): HeliosTriangulationRequest {
  const requestScans: HeliosScanEntry[] = scans.map(scan => {
    const p = scan.params!;
    const entry: HeliosScanEntry = {
      origin: [p.origin.x, p.origin.y, p.origin.z],
      n_theta: p.zenithPoints,
      n_phi: p.azimuthPoints,
      theta_min: p.zenithMinDeg,
      theta_max: p.zenithMaxDeg,
      phi_min: p.azimuthMinDeg,
      phi_max: p.azimuthMaxDeg,
    };
    if (!resolveHeliosScanSource(scan, entry)) {
      throw new Error(
        `Scan "${scan.label}" has no triangulation source: no session, no source file, and no in-RAM points. Re-import the scan and try again.`,
      );
    }
    return entry;
  });

  // The backend triangulates WORLD-frame points (it reads them via the world-frame
  // reader that adds worldShift back), but the grid is built in the STORED scene
  // frame; shift the grid box into WORLD so the crop/bin matches the points. The
  // per-scan origins (above) are already WORLD (params.origin), and the resulting
  // mesh is WORLD too — reuse/render translate it back to STORED at their boundary.
  // A pure translation of `center` leaves column_offsets (relative z) and the
  // about-center rotation unchanged. No-op when the cloud carries no shift.
  const ws = scans[0]?.data?.octree?.worldShift ?? [0, 0, 0];
  const toWorld = (g: HeliosGrid): HeliosGrid =>
    (ws[0] === 0 && ws[1] === 0 && ws[2] === 0)
      ? g
      : { ...g, center: [g.center[0] + ws[0], g.center[1] + ws[1], g.center[2] + ws[2]] };

  // A snapped grid's triangulation crops to the flat ENVELOPE that contains every
  // displaced column (the Helios <grid> can't undulate), so a reused mesh spans
  // all the LAD voxels. Non-snapped grids pass through unchanged.
  const triGrid = grid ? toWorld(triangulationGridEnvelope(grid)) : null;
  // For a snapped grid the envelope crop still admits the ground UNDER the lifted
  // columns and canopy ABOVE the voxel tops, so the backend must bin triangles into
  // the actual displaced voxels and drop the out-of-grid ones. Send the SNAPPED grid
  // (with column_offsets) as `bin_grid` for that. Only meaningful when offsets exist;
  // a flat grid is binned against `grid` itself, so omit bin_grid there.
  const isSnapped = !!(grid && grid.column_offsets && grid.column_offsets.length > 0);

  return {
    scans: requestScans,
    lmax: 1.0e9,
    max_aspect_ratio: 1.0e9,
    theta_min: 30,
    theta_max: 130,
    phi_min: 0,
    phi_max: 360,
    ...(triGrid ? { grid: triGrid } : {}),
    ...(isSnapped ? { bin_grid: toWorld(grid!) } : {}),
    // Triangulate in the cloud's STORED frame, so the returned vertices come back
    // relative to it (see lib/meshFrame.ts for why not world).
    frame_origin: [ws[0], ws[1], ws[2]],
  };
}

// Assemble a LADRequest from the selected scans, the chosen voxel grid, and the
// algorithm parameters. Pure so it can be unit-tested. Uses the same source
// priority as buildHeliosTriangulationRequest / the backend feed (session →
// file → inline points), plus each scan's angular geometry, return type, and —
// for multi-return scans — the per-pulse beam fields.
// The per-pulse multi-return columns Helios needs to run the full-waveform LAD
// algorithm. On a synthetic-scan cloud they live in `scalarFields` under exactly
// these names (the backend records them under the same keys).
const LAD_MULTI_RETURN_FIELDS = ['timestamp', 'target_index', 'target_count'] as const;

// Sentinel for DEM voids on the wire. JSON can't carry NaN; matches the GeoTIFF
// export path's NODATA so the two encodings agree.
export const LAD_DEM_NODATA = -9999;

// Convert a DEM mesh's `demGrid` into the wire raster terrain-following LAD needs.
// The demGrid origin is in DISPLAY (STORED) coords; LAD samples the DEM in the same
// STORED frame as the scan origins/grid/session points that buildLADRequest sends
// (worldShift is subtracted from those origins), so the DEM origin is forwarded
// STORED — no shift. (The separate GeoTIFF DEM *export* still round-trips worldShift
// for georeferencing; that path is unchanged.) `worldShift` is carried on the type
// for that export sibling but intentionally unused here. Voids (NaN) → LAD_DEM_NODATA.
export function demGridToLADRaster(demGrid: {
  z: Float32Array; nx: number; ny: number; cellSize: number;
  origin: [number, number]; worldShift: [number, number, number];
}): LADDemRaster {
  return {
    grid_z: Array.from(demGrid.z, v => (Number.isFinite(v) ? v : LAD_DEM_NODATA)),
    nx: demGrid.nx,
    ny: demGrid.ny,
    cell: demGrid.cellSize,
    origin: [demGrid.origin[0], demGrid.origin[1]],
    nodata: LAD_DEM_NODATA,
  };
}

// A snapped (terrain-following) grid's bottom undulates, but the Helios
// triangulation `<grid>` block crops to a single FLAT box (no per-column offsets).
// Triangulating against the original flat box would under-cover the up-slope
// columns (lifted above the box top), so a reused mesh wouldn't span every voxel.
// Return a flat box (no offsets) whose z-extent CONTAINS every displaced column,
// so the surface mesh covers all voxels and reuse is consistent. The LAD grid
// still uses the exact per-column offsets; only the triangulation crop is widened.
// A grid with no offsets is returned unchanged.
export function triangulationGridEnvelope(grid: HeliosGrid): HeliosGrid {
  const offs = grid.column_offsets;
  if (!offs || offs.length === 0) return grid;
  let lo = Infinity, hi = -Infinity;
  for (let i = 0; i < offs.length; i++) {
    // Only kept columns bound the envelope; dropped columns aren't inverted.
    if (grid.kept_columns && grid.kept_columns[i] === false) continue;
    if (offs[i] < lo) lo = offs[i];
    if (offs[i] > hi) hi = offs[i];
  }
  if (!Number.isFinite(lo) || !Number.isFinite(hi)) return grid;
  const [cx, cy, cz] = grid.center;
  const [sx, sy, sz] = grid.size;
  const zLo = (cz - sz / 2) + lo;   // lowest displaced cell bottom
  const zHi = (cz + sz / 2) + hi;   // highest displaced cell top
  const { column_offsets, kept_columns, ...flat } = grid;
  void column_offsets; void kept_columns;
  return { ...flat, center: [cx, cy, (zLo + zHi) / 2], size: [sx, sy, zHi - zLo] };
}

// The axis-aligned crop box (min/max corners + optional azimuthal rotation) that
// triangulation should crop points to before meshing a grid. Built from the grid's
// FLAT envelope (triangulationGridEnvelope), so a terrain-snapped grid's lifted
// columns are fully covered — cropping to the raw center ± size/2 would clip away
// the uphill canopy (visible as a clear-cut line at the unshifted grid's top, and
// empty uphill voxels when the mesh feeds LAD). A non-snapped grid is unchanged.
// Shared by the Helios and ball-pivot triangulation paths so both crop identically.
export function gridCropBox(grid: HeliosGrid): {
  min: [number, number, number];
  max: [number, number, number];
  rotationDeg?: number;
} {
  const env = triangulationGridEnvelope(grid);
  const [cx, cy, cz] = env.center;
  const [sx, sy, sz] = env.size;
  return {
    min: [cx - sx / 2, cy - sy / 2, cz - sz / 2],
    max: [cx + sx / 2, cy + sy / 2, cz + sz / 2],
    ...(grid.rotation ? { rotationDeg: grid.rotation } : {}),
  };
}

// Pick the grid a REUSED triangulation should drive the LAD inversion on.
//
// The grid stored on a Helios mesh is the FLAT triangulation envelope:
// `triangulationGridEnvelope` strips `column_offsets` (and widens z) so the
// Helios `<grid>` can crop to a box. That's correct for triangulation but WRONG
// for the inversion — re-using it would lay the LAD voxels out on a flat grid,
// dropping the terrain follow the user set up with "Snap to ground".
//
// When the source voxel box is still in the scene, its LIVE HeliosGrid carries
// the current snap offsets, so the inversion should run on THAT — reproducing
// the displaced grid the viewport shows, exactly like the first (new-
// triangulation) run did. When the box was deleted there's nothing to recover,
// so fall back to the stored (flat) grid.
//
// `liveGrid` should be the grid box's live HeliosGrid (or null/undefined if the
// box is gone). `storedGrid` is the mesh's recorded grid (the flat envelope).
export function ladReuseGrid(
  storedGrid: HeliosGrid,
  liveGrid: HeliosGrid | null | undefined,
): HeliosGrid {
  return liveGrid ?? storedGrid;
}

export function buildLADRequest(
  scans: Scan[],
  grid: HeliosGrid,
  params: {
    lmax: number; maxAspectRatio: number; minVoxelHits: number;
    elementWidth?: number;
    // Occlusion screening. `occlusionThresholdM` is the total probed beam path (m)
    // below which a voxel is reported as occluded; omit to let the backend resolve
    // it from the grid (100x mean voxel side, per Soma/Pimont 2021).
    occlusionThresholdM?: number;
    fillOccluded?: boolean;
    // Mean leaf-projection coefficient G(theta) — required for moving-platform
    // scans (no triangulation to derive it), ignored for static scans.
    gtheta?: number;
    // Direct G(theta) / leaf-angle-distribution override (the third triangulation
    // source). When set, selects the supplied-G(theta) path and wins over gtheta.
    gthetaSpec?: GThetaOverrideSpec;
    // How a triangulated G(θ) is estimated from the mesh; omit for the backend default.
    gthetaEstimator?: 'liad' | 'own_beam';
    // Terrain following: when `dem` is supplied, each voxel column rides the DEM
    // surface. `safetyFraction` is the clearance (fraction of a cell's height)
    // between the surface and the lowest cell.
    dem?: LADDemRaster;
    safetyFraction?: number;
    // Leaf/wood split column; omit for the default (`wood_class` when present).
    woodSplit?: LADWoodSplit;
    // Multi-return bias correction: the DEM the ground-backed pulses meet. Sent as
    // the request's `dem` WITHOUT terrain_follow (that rides on the snapped grid).
    correctionDem?: LADDemRaster;
  },
): LADRequest {
  const requestScans: LADScanEntry[] = scans.map(scan => {
    const p = scan.params!;
    // The backend feeds LAD from the session's STORED points (world − worldShift),
    // and the grid is built in the same STORED scene frame; but params.origin and
    // params.trajectory are WORLD-frame (from the file / first pose). Shift them
    // into the cloud's STORED frame so origins, beams, points, and grid all agree.
    // No-op when the cloud carries no shift (worldShift null → [0,0,0]).
    const ws = scan.data?.octree?.worldShift ?? [0, 0, 0];
    const entry: LADScanEntry = {
      label: scanDisplayName(scan),
      origin: [p.origin.x - ws[0], p.origin.y - ws[1], p.origin.z - ws[2]],
      n_theta: p.zenithPoints,
      n_phi: p.azimuthPoints,
      theta_min: p.zenithMinDeg,
      theta_max: p.zenithMaxDeg,
      phi_min: p.azimuthMinDeg,
      phi_max: p.azimuthMaxDeg,
      // The scan's DECLARED return mode, deliberately — not the detected one.
      //
      // The backend picks the algorithm from the resolved columns regardless of this
      // field ("detected AUTHORITATIVELY ... never from the return_type label
      // alone"), and reads it for exactly one purpose: warning when the label claims
      // multi-return but the per-pulse columns are missing. That warning only means
      // anything if this carries a DECLARED INTENT, so sending the detected value
      // would make it unreachable — the two could never disagree. A synthetic scan
      // writes its run's return mode back onto params (see executeScan), so a
      // multi-return run whose columns didn't survive still trips the warning.
      //
      // Beam optics are deliberately NOT sent: helios-core reads exit diameter and
      // divergence only inside syntheticScan, so they never influenced an inversion.
      return_type: p.returnMode,
    };
    // Moving-platform scan: forward the trajectory so the backend reconstructs a
    // per-beam origin per return (joined by timestamp) and runs the beam-based
    // (Gtheta) inversion. The point data must carry a `timestamp` column for the
    // join — session-backed clouds surface it from their extras; for an inline
    // cloud it must be included in scalar_columns below. Shifted into the STORED
    // frame (same as origin) so the reconstructed per-beam origins land on the cloud.
    if (p.trajectory) {
      entry.trajectory = poseStreamToWire(shiftPoseStream(p.trajectory, ws));
    }
    // Source priority mirrors the backend's feed resolution:
    //   1. session_id — a session-backed (octree) cloud, fed from its in-RAM
    //      arrays (honors unbaked deletions, carries multi-return columns).
    //   2. file_path — a cloud that never had a session; Helios reads it from
    //      disk with its own columns (no huge JSON, multi-return preserved).
    //   3. inline points (+ scalar_columns) — an in-memory cloud with neither a
    //      session nor a source file (e.g. a synthetic full-waveform scan).
    // A session-backed cloud sends session_id ALONE — never alongside file_path.
    // The file predates every edit AND every import-wizard choice (column roles,
    // dropped columns, global shift), so falling back to it after a backend
    // restart would invert a different cloud and report a confident LAD for data
    // the user never saw. A stale session is a hard error telling them to
    // re-import. (`sourcePath` may not even be a point-cloud file — for a
    // .riproject it is the project DIRECTORY, kept only as provenance.)
    const sessionId = scan.data?.octree?.sessionId;
    if (sessionId) {
      entry.session_id = sessionId;
    } else if (scan.sourcePath) {
      entry.file_path = scan.sourcePath;
      entry.ascii_format = scan.asciiFormat ?? null;
    } else if (scan.data && scan.data.positions.length > 0) {
      const points: number[][] = [];
      for (let i = 0; i < scan.data.pointCount; i++) {
        const idx = i * 3;
        points.push([
          scan.data.positions[idx],
          scan.data.positions[idx + 1],
          scan.data.positions[idx + 2],
        ]);
      }
      entry.points = points;
      // Carry the per-pulse columns for a synthetic full-waveform cloud so the
      // backend runs the multi-return algorithm. Attach only when ALL three are
      // present and aligned with the points.
      const fields = scan.data.scalarFields;
      const cols: Record<string, number[]> = {};
      if (fields && LAD_MULTI_RETURN_FIELDS.every(
        f => fields[f] && fields[f].values.length === scan.data!.pointCount)) {
        for (const f of LAD_MULTI_RETURN_FIELDS) {
          cols[f] = Array.from(fields[f].values);
        }
      }
      // A moving scan needs the per-return timestamp (the trajectory join key) and
      // is_miss; include whichever columns the inline cloud carries even when the
      // full multi-return triple is absent (single-return moving clouds).
      if (p.trajectory && fields) {
        for (const f of ['timestamp', 'is_miss']) {
          if (!cols[f] && fields[f] && fields[f].values.length === scan.data!.pointCount) {
            cols[f] = Array.from(fields[f].values);
          }
        }
      }
      if (Object.keys(cols).length > 0) {
        entry.scalar_columns = cols;
      }
    }
    return entry;
  });

  return {
    scans: requestScans,
    grid,
    lmax: params.lmax,
    max_aspect_ratio: params.maxAspectRatio,
    min_voxel_hits: params.minVoxelHits,
    // Drives the Pimont (2018) uncertainty; omit to let the backend default it.
    ...(params.elementWidth !== undefined ? { element_width: params.elementWidth } : {}),
    // Occlusion screening. Omitted when unset so the backend applies its
    // grid-derived default rather than a hardcoded number from the UI.
    ...(params.occlusionThresholdM !== undefined
      ? { occlusion_threshold_m: params.occlusionThresholdM } : {}),
    ...(params.fillOccluded ? { fill_occluded: true } : {}),
    ...(params.woodSplit !== undefined ? { wood_split: params.woodSplit } : {}),
    // G(theta) for moving-platform scans (no-op for static); omit to let the
    // backend default it to 0.5 (spherical) with a warning.
    ...(params.gtheta !== undefined ? { gtheta: params.gtheta } : {}),
    // Direct G(theta) override (constant or vertical profile, value/de Wit/Beta).
    ...(params.gthetaSpec !== undefined ? { gtheta_spec: params.gthetaSpec } : {}),
    ...(params.gthetaEstimator !== undefined ? { gtheta_estimator: params.gthetaEstimator } : {}),
    // Terrain following: only sent when a DEM is supplied. The backend requires a
    // DEM whenever terrain_follow is true, so the two travel together.
    ...(params.dem !== undefined
      ? {
          terrain_follow: true,
          dem: params.dem,
          ...(params.safetyFraction !== undefined
            ? { safety_fraction: params.safetyFraction }
            : {}),
        }
      : {}),
    // The correction's DEM travels alone: it marks which pulses have ground behind
    // the canopy, and must not switch on terrain following. (A terrain `dem` above
    // wins the field; the dialog never sends both.)
    ...(params.correctionDem !== undefined && params.dem === undefined
      ? { multireturn_correction: true, dem: params.correctionDem }
      : {}),
    // Request-level angular fallbacks (per-scan values above take precedence).
    theta_min: 30,
    theta_max: 130,
    phi_min: 0,
    phi_max: 360,
  };
}

// The indexed triangle mesh + per-triangle scan ids to inject into a reused LAD
// run. `vertices`/`indices` are the filtered mesh's buffers (vertices shared,
// unexpanded); `scanIds` is remapped to the LAD request's scan order (see
// extractReuseMeshPayload). The backend expands indices->soup before injection.
export interface ReuseMeshPayload {
  vertices: Float32Array;  // (V*3) interleaved xyz
  indices: Uint32Array;    // (T*3) triangle vertex indices
  scanIds: Int32Array;     // (T) source scan index in request-scan order
  triangleCount: number;
}

// The uint32 sentinel the backend packs for a triangle whose centroid fell
// outside every grid cell (-1 & 0xffffffff). Such triangles must not feed the
// LAD inversion — only in-grid geometry is valid for the per-cell G(theta).
const CELL_OUTSIDE = 0xffffffff;

// Build the mesh payload for reusing a triangulation in LAD. Reusing a mesh must
// reproduce EXACTLY the triangulation the user sees, so:
//   1. Apply the current interactive filter (lmax/maxAspectRatio) — the inversion
//      keys on the filtered triangle set, not the unfiltered candidate set. (A
//      ball-pivot mesh has no edge/aspect metrics, so the filter is a no-op and
//      every triangle passes through.)
//   2. Drop any triangle whose grid cell id is the "outside" sentinel, so only
//      in-grid triangles reach the inversion. The backend crop already confines
//      ball-pivot points to the grid, but a centroid can still straddle a cell
//      boundary — this is the belt-and-suspenders for "only in-grid triangles".
//   3. Remap each surviving triangle's scan id. A Helios mesh's triangleScanIds
//      are indices into the ORIGINAL triangulation's scan list (sourceScanIds
//      order). At LAD time the cloud's scans are added in the request's scan
//      order, so each id is translated: originalIdx -> sourceScanIds[originalIdx]
//      (scan-id string) -> its position in requestScanIdOrder. A per-scan
//      ball-pivot mesh carries NO triangleScanIds (one source scan, so every
//      triangle is scan index 0) — synthesized here. Throws if any source scan is
//      missing from the request order — a partial mesh would silently change
//      G(theta).
// `meshData` is the mesh to reuse (the UNFILTERED Helios candidate set, or a
// ball-pivot mesh's `data`); pass requestScanIdOrder = the exact scan-id list, in
// order, that buildLADRequest will emit (i.e. selectedScans.map(s => s.id)).
// `worldShift` is the translation to SUBTRACT from the mesh vertices to land in
// the cloud's STORED frame, which LAD runs against: `shiftToStored(mesh, cloud
// worldShift)` from lib/meshFrame.ts. That is the cloud's whole worldShift for a
// world-frame mesh, and zero for a Helios mesh already kept in the stored frame.
// Null/zero → passed through unshifted (no allocation, bit-exact).
export function extractReuseMeshPayload(
  meshData: MeshData,
  lmax: number,
  maxAspectRatio: number,
  sourceScanIds: string[],
  requestScanIdOrder: string[],
  worldShift: [number, number, number] | null = null,
): ReuseMeshPayload {
  const filtered = applyTriangleFilter(meshData, lmax, maxAspectRatio);
  const n = filtered.triangleCount;

  // Per-triangle scan ids. Helios meshes carry them; a per-scan ball-pivot mesh
  // (exactly one source scan) does not — every triangle is scan index 0.
  let triScan = filtered.triangleScanIds;
  if (!triScan || triScan.length !== n) {
    if (sourceScanIds.length === 1) {
      triScan = new Uint32Array(n); // all zeros: the single source scan
    } else {
      throw new Error(
        'Cannot reuse this triangulation: it has no per-triangle scan ids '
        + '(re-run the Helios triangulation to record them).');
    }
  }

  const requestIndexOf = new Map<string, number>();
  requestScanIdOrder.forEach((id, i) => requestIndexOf.set(id, i));

  // Drop out-of-grid triangles (sentinel cell id) so only in-grid geometry feeds
  // the inversion. With no cell ids (legacy Helios meshes) keep every triangle.
  const cellIds = filtered.triangleCellIds;
  const hasCellIds = !!cellIds && cellIds.length === n;

  const srcIdx = filtered.indices;
  const keptIndices: number[] = [];
  const keptScanIds: number[] = [];
  for (let t = 0; t < n; t++) {
    if (hasCellIds && cellIds![t] === CELL_OUTSIDE) continue;
    const originalIdx = triScan[t];
    const scanIdStr = sourceScanIds[originalIdx];
    const reqIdx = scanIdStr !== undefined ? requestIndexOf.get(scanIdStr) : undefined;
    if (reqIdx === undefined) {
      throw new Error(
        'Cannot reuse this triangulation: one of its source scans is no longer '
        + 'available, so the result would not match the original mesh.');
    }
    keptIndices.push(srcIdx[t * 3], srcIdx[t * 3 + 1], srcIdx[t * 3 + 2]);
    keptScanIds.push(reqIdx);
  }

  // Translate WORLD-frame vertices into the cloud's STORED frame to match the
  // session points LAD runs against. New buffer — filtered.vertices is the shared
  // buffer the mesh renders from, so it must not be mutated.
  const ws = worldShift ?? [0, 0, 0];
  let vertices = filtered.vertices;
  if (ws[0] !== 0 || ws[1] !== 0 || ws[2] !== 0) {
    const src = filtered.vertices;
    vertices = new Float32Array(src.length);
    for (let i = 0; i < src.length; i += 3) {
      vertices[i] = src[i] - ws[0];
      vertices[i + 1] = src[i + 1] - ws[1];
      vertices[i + 2] = src[i + 2] - ws[2];
    }
  }

  const T = keptScanIds.length;
  return {
    vertices,
    indices: Uint32Array.from(keptIndices),
    scanIds: Int32Array.from(keptScanIds),
    triangleCount: T,
  };
}

// Randomly downsample a flat point cloud, keeping a fraction of the points.
// `targetCount` is derived from `originalCount * fraction` (the original count is
// passed in so a live preview resamples against the pristine point total, not a
// previously-previewed subset), then that many points are drawn from `data`
// without replacement (Fisher–Yates, kept indices sorted to preserve order).
// All parallel buffers — colors, intensities, scalar fields — are carried along,
// and bounds are recomputed. Returns a new PointCloudData; `data` is untouched.
export function resampleCloud(
  data: PointCloudData,
  fraction: number,
  originalCount: number,
): PointCloudData {
  // FLAT CLOUDS ONLY. An octree-backed cloud carries `positions: Float32Array(0)`
  // (the renderer reads from the octree), while `pointCount` is the real total —
  // so sizing the work from `pointCount` and reading from `positions` silently
  // produced all-NaN geometry and NaN bounds. Worse, the returned object keeps
  // the `octree` ref, which makes handleUpdateScanData force `divergedFromSource`
  // and drop `sourcePath`, so the corrupted cloud can never be rebuilt from its
  // file. Fail loudly instead; callers gate on `!data.octree` and route octree
  // clouds through backend decimation.
  const available = Math.floor(data.positions.length / 3);
  if (available < data.pointCount) {
    throw new Error(
      `resampleCloud requires a flat cloud: pointCount is ${data.pointCount} but ` +
      `positions holds ${available} points. An octree-backed cloud must be ` +
      `downsampled by the backend, not in the renderer.`,
    );
  }
  const sourceCount = data.pointCount;
  const targetCount = Math.max(1, Math.round(originalCount * fraction));

  // Fisher–Yates shuffle of [0..sourceCount), then take the first targetCount.
  const indices: number[] = [];
  for (let i = 0; i < sourceCount; i++) indices.push(i);
  for (let i = indices.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [indices[i], indices[j]] = [indices[j], indices[i]];
  }
  const keptIndices = indices.slice(0, targetCount).sort((a, b) => a - b);
  return subsetFlatCloud(data, keptIndices);
}

/**
 * Indices (ascending) of one point per occupied cube of edge `voxelSize`: the
 * point nearest the cube's center, so every kept point is a real measured
 * point, not an average. Grid anchored at the points' minimum corner. Mirrors
 * the backend's `_resample_keep_mask` voxel mode, so flat and streamed clouds
 * thin identically.
 */
export function voxelKeepIndices(positions: ArrayLike<number>, count: number, voxelSize: number): number[] {
  if (count === 0 || !(voxelSize > 0)) return [];
  let mx = Infinity, my = Infinity, mz = Infinity;
  for (let i = 0; i < count; i++) {
    mx = Math.min(mx, positions[i * 3]);
    my = Math.min(my, positions[i * 3 + 1]);
    mz = Math.min(mz, positions[i * 3 + 2]);
  }
  const best = new Map<string, { i: number; d2: number }>();
  for (let i = 0; i < count; i++) {
    const x = positions[i * 3], y = positions[i * 3 + 1], z = positions[i * 3 + 2];
    const cx = Math.floor((x - mx) / voxelSize);
    const cy = Math.floor((y - my) / voxelSize);
    const cz = Math.floor((z - mz) / voxelSize);
    const dx = x - (mx + (cx + 0.5) * voxelSize);
    const dy = y - (my + (cy + 0.5) * voxelSize);
    const dz = z - (mz + (cz + 0.5) * voxelSize);
    const d2 = dx * dx + dy * dy + dz * dz;
    const key = `${cx},${cy},${cz}`;
    const cur = best.get(key);
    if (!cur || d2 < cur.d2) best.set(key, { i, d2 });
  }
  return [...best.values()].map(b => b.i).sort((a, b) => a - b);
}

/** Voxel-thin a FLAT cloud (see voxelKeepIndices). */
export function voxelResampleCloud(data: PointCloudData, voxelSize: number): PointCloudData {
  if (Math.floor(data.positions.length / 3) < data.pointCount) {
    throw new Error('voxelResampleCloud requires a flat cloud; streamed clouds resample on the backend.');
  }
  return subsetFlatCloud(data, voxelKeepIndices(data.positions, data.pointCount, voxelSize));
}

/**
 * A new flat cloud holding only `keptIndices` (ascending) of `data`, with
 * colors / intensities / scalar fields carried along and bounds recomputed.
 */
export function subsetFlatCloud(data: PointCloudData, keptIndices: ArrayLike<number>): PointCloudData {
  const targetCount = keptIndices.length;
  const newPositions = new Float32Array(targetCount * 3);
  const newColors = data.colors ? new Float32Array(targetCount * 3) : undefined;
  const newIntensities = data.intensities ? new Float32Array(targetCount) : undefined;
  const newScalarFields: Record<string, { values: Float32Array; min: number; max: number }> = {};

  Object.keys(data.scalarFields || {}).forEach(name => {
    newScalarFields[name] = { values: new Float32Array(targetCount), min: Infinity, max: -Infinity };
  });

  for (let i = 0; i < targetCount; i++) {
    const srcIdx = keptIndices[i];
    newPositions[i * 3] = data.positions[srcIdx * 3];
    newPositions[i * 3 + 1] = data.positions[srcIdx * 3 + 1];
    newPositions[i * 3 + 2] = data.positions[srcIdx * 3 + 2];

    if (newColors && data.colors) {
      newColors[i * 3] = data.colors[srcIdx * 3];
      newColors[i * 3 + 1] = data.colors[srcIdx * 3 + 1];
      newColors[i * 3 + 2] = data.colors[srcIdx * 3 + 2];
    }
    if (newIntensities && data.intensities) {
      newIntensities[i] = data.intensities[srcIdx];
    }
    Object.entries(data.scalarFields || {}).forEach(([name, field]) => {
      const val = field.values[srcIdx];
      newScalarFields[name].values[i] = val;
      newScalarFields[name].min = Math.min(newScalarFields[name].min, val);
      newScalarFields[name].max = Math.max(newScalarFields[name].max, val);
    });
  }

  let minX = Infinity, minY = Infinity, minZ = Infinity;
  let maxX = -Infinity, maxY = -Infinity, maxZ = -Infinity;
  for (let i = 0; i < targetCount; i++) {
    const x = newPositions[i * 3];
    const y = newPositions[i * 3 + 1];
    const z = newPositions[i * 3 + 2];
    minX = Math.min(minX, x); maxX = Math.max(maxX, x);
    minY = Math.min(minY, y); maxY = Math.max(maxY, y);
    minZ = Math.min(minZ, z); maxZ = Math.max(maxZ, z);
  }

  return {
    ...data,
    positions: newPositions,
    colors: newColors,
    intensities: newIntensities,
    scalarFields: newScalarFields,
    pointCount: targetCount,
    bounds: {
      min: new THREE.Vector3(minX, minY, minZ),
      max: new THREE.Vector3(maxX, maxY, maxZ),
      center: new THREE.Vector3((minX + maxX) / 2, (minY + maxY) / 2, (minZ + maxZ) / 2),
      size: new THREE.Vector3(maxX - minX, maxY - minY, maxZ - minZ),
    },
  } as PointCloudData;
}

// Split a cloud's columns into the ones carrying DATA and the ones that are
// only LAS schema padding, for the expanded scan row's "fields:" line.
//
// The problem this solves: PotreeConverter writes the full LAS point schema for
// EVERY source, so a three-column ASCII file comes back reporting eleven fields
// — `classification`, `user data`, `point source id`, `scan angle rank`,
// `return number`, `number of returns` — all of them identically zero because
// the file never had them. Listing all eleven as one flat run buries the three
// the user actually imported, which is the exact question the line exists to
// answer.
//
// The split is by OBSERVED RANGE, not by name: a builtin is padding only when
// it is degenerate (min == max == 0). A real LAS file's populated
// `point source id` has a non-zero range and stays in the primary list where it
// belongs; a name-based filter would have hidden it.
//
// `classification` is not in OCTREE_BUILTIN_ATTRIBUTES at all, so it is never
// padding even when empty — the same deliberate exception `octreeScalarFieldOptions`
// makes, and for the same reason: it is where segmentation results land, so an
// empty class column is an available field rather than an absent one.
//
// `padding` is returned rather than dropped — a column being empty is itself
// worth being able to see, and hiding it silently is the failure mode
// `importedColumnsFor` was written to avoid in the first place.
export function partitionImportedColumns(scan: {
  data?: {
    octree?: {
      attributeRanges?: Record<string, { min: number[]; max: number[] }>;
      attributeLabels?: Record<string, string>;
    };
    scalarFields?: Record<string, unknown>;
  };
}): { present: string[]; padding: string[] } {
  const ranges = scan.data?.octree?.attributeRanges ?? {};
  const labels = scan.data?.octree?.attributeLabels ?? {};
  const flatKeys = new Set(Object.keys(scan.data?.scalarFields ?? {}));

  const isDegenerate = (name: string): boolean => {
    // A flat cloud's own scalarFields are always real data — only the octree's
    // written schema can be padding.
    if (flatKeys.has(name)) return false;
    if (!OCTREE_BUILTIN_ATTRIBUTES.has(name.toLowerCase())) return false;
    const r = ranges[name];
    if (!r?.min?.length || !r?.max?.length) return false;  // no range ⇒ assume real
    return r.min.every((v) => v === 0) && r.max.every((v) => v === 0);
  };

  const present = new Set<string>();
  const padding = new Set<string>();
  for (const name of importedColumnNames(scan)) {
    (isDegenerate(name) ? padding : present).add(labels[name] ?? name);
  }
  // A label that appears in BOTH groups is data (the populated key wins) — e.g.
  // a real `timestamp` alongside the all-zero `gps-time` that shares its label.
  for (const label of present) padding.delete(label);
  const byName = (a: string, b: string) => a.localeCompare(b);
  return { present: [...present].sort(byName), padding: [...padding].sort(byName) };
}

// Every scalar column a cloud actually carries, for the "fields:" line in the
// expanded scan row.
//
// This is deliberately BROADER than `octreeScalarFieldOptions`, which answers a
// different question ("what can I color by?") and therefore hides `intensity`,
// the LAS schema builtins, and anything constant. Those omissions made the
// Color-by dropdown a misleading way to check what an import produced: a column
// that was silently dropped looked exactly like one that was kept but happened
// to be constant. This answers "what did I import?" instead, so it keeps
// everything except `position` itself.
//
// Works for both cloud shapes: octree-backed clouds hold their columns in
// `octree.attributeRanges`, flat clouds in `scalarFields`.
// The RAW buffer keys of every scalar column a cloud carries, before display
// labels are applied. Shared by `importedColumnsFor` (which labels them) and
// `partitionImportedColumns` (which needs the keys to look up their ranges).
function importedColumnNames(scan: {
  data?: {
    octree?: { attributeRanges?: Record<string, unknown> };
    scalarFields?: Record<string, unknown>;
  };
}): string[] {
  const names = new Set<string>();
  for (const k of Object.keys(scan.data?.octree?.attributeRanges ?? {})) names.add(k);
  for (const k of Object.keys(scan.data?.scalarFields ?? {})) names.add(k);
  // `position` is the geometry, not a scalar field; `rgb`/`rgba` are color and
  // are already visible as a color mode.
  for (const geom of ['position', 'rgb', 'rgba', 'color', 'normal', 'indices', 'spacing']) {
    names.delete(geom);
  }
  return [...names];
}

export function importedColumnsFor(scan: {
  data?: {
    octree?: { attributeRanges?: Record<string, unknown>; attributeLabels?: Record<string, string> };
    scalarFields?: Record<string, unknown>;
  };
}): string[] {
  const names = importedColumnNames(scan);
  // Show the DISPLAY label, not the raw octree buffer key.
  //
  // The keys are PotreeConverter's own attribute names, and for the time column
  // that is `gps-time` — an implementation detail of the LAS dimension it was
  // read from. Phytograph calls that quantity `timestamp` in the import wizard,
  // the export picker and every tool gate, and the Color-by dropdown already
  // renders the label. Listing the raw key here made one column read as two
  // different fields depending on which panel you were looking at.
  //
  // The labels map is keyed by the same buffer name, so this is a pure display
  // substitution — nothing downstream keys off this list.
  //
  // Dedupe AFTER the substitution, not before. An ASCII import whose time column
  // round-tripped through the LAS gps_time dimension carries BOTH keys — the
  // PotreeConverter builtin `gps-time` and its own `timestamp` — and they label
  // identically, so keying the set on the raw name listed "Timestamp, Timestamp"
  // and read as two separate fields.
  const labels = scan.data?.octree?.attributeLabels ?? {};
  const labeled = new Set([...names].map((n) => labels[n] ?? n));
  return [...labeled].sort((a, b) => a.localeCompare(b));
}
