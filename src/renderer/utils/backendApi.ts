// ==================== REQUEST TIMEOUTS ====================

/**
 * Thrown when a backend request exceeds its client-side deadline.
 *
 * Every fetch helper below guards itself with an `AbortController` + `setTimeout`.
 * Aborting with NO reason makes `fetch` reject with Chromium's own DOMException,
 * whose message is the useless `"signal is aborted without reason"` — which is
 * what users saw in the Export Failed toast: no operation, no endpoint, no
 * duration, no hint at what to do. `AbortController.abort(reason)` lets us supply
 * the rejection value ourselves, so the error that reaches the catch block (and
 * therefore the toast) is already a self-describing message.
 *
 * Just as important: it is DISTINGUISHABLE from a user cancel. Several callers
 * treat `DOMException`/`name === 'AbortError'` as "the user pressed Cancel" and
 * silently swallow it — so before this, a genuine timeout on those paths showed
 * the user nothing at all. A cancel still aborts with no reason (a plain
 * AbortError); only the deadline produces this type.
 */
export class BackendTimeoutError extends Error {
  readonly endpoint: string;
  readonly timeoutMs: number;
  constructor(endpoint: string, timeoutMs: number) {
    const secs = timeoutMs >= 60000
      ? `${Math.round(timeoutMs / 60000)} min`
      : `${Math.round(timeoutMs / 1000)} s`;
    super(
      `The backend did not respond within ${secs} (POST ${endpoint}). ` +
      `Requests run concurrently, so this is not another tool holding it up — the ` +
      `operation itself is either still working on an unusually large cloud or it ` +
      `is stuck. The backend logs a "[slow]" line naming any request over 5 s; if ` +
      `nothing is progressing there, restart the backend.`,
    );
    this.name = 'BackendTimeoutError';
    this.endpoint = endpoint;
    this.timeoutMs = timeoutMs;
  }
}

/**
 * Arm a request deadline. Returns the timer id to `clearTimeout` on completion.
 * Prefer this over a bare `setTimeout(() => controller.abort(), ms)` — the reason
 * is what the user ends up reading. `endpoint` is the route (a `:id` placeholder
 * is fine; it is for the human, not for parsing).
 */
export function abortOnTimeout(
  controller: AbortController,
  timeoutMs: number,
  endpoint: string,
): ReturnType<typeof setTimeout> {
  return setTimeout(
    () => controller.abort(new BackendTimeoutError(endpoint, timeoutMs)),
    timeoutMs,
  );
}

/**
 * Idle deadline for the whole-cloud session operations (split, extract,
 * duplicate, transform, rebuild_octree). They are requested with `?keepalive=1`,
 * so the backend sends a few bytes at least every 5 s while it works and
 * fetchJsonWithProgress restarts this clock on each one. The request is cut off
 * only if the backend goes silent for this long, never because a big cloud
 * simply takes a while. These used to be fixed 5- and 10-minute limits on the
 * WHOLE request, which is how issue #7's stitch failed with its work done.
 */
export const SESSION_OP_IDLE_TIMEOUT_MS = 300000;

/**
 * Make `controller` abort when the caller's `signal` does, INCLUDING when it
 * already has. `addEventListener('abort', …)` never fires for a signal that was
 * aborted before the listener was attached, so a Cancel clicked just before a
 * request started was silently ignored and the request ran to completion: a
 * stitch canceled while it was still re-creating its inputs went on to merge
 * and commit.
 */
export function linkAbort(signal: AbortSignal | undefined, controller: AbortController): void {
  if (!signal) return;
  if (signal.aborted) controller.abort();
  else signal.addEventListener('abort', () => controller.abort(), { once: true });
}

// ==================== SHARED POINT SOURCE ====================

/**
 * Tells a downstream endpoint to read points from a file on disk instead of
 * an inline `points` array. Octree-backed clouds keep no positions in the
 * renderer (geometry lives only in the on-disk octree), so skeleton /
 * triangulate / c2m / icp / export send this and the backend reads the
 * original source file — mirrors the M3 crop path. Matches the backend
 * `PointSource` Pydantic model.
 */
export interface BackendPointSource {
  source_path: string;
  ascii_format?: string | null;
  max_points?: number | null;     // stride-downsample cap; omit/null = full res
  translation?: [number, number, number] | null;  // ADDED to every point
  want_colors?: boolean;
  // When set, points come from a live cloud session's in-RAM array with its
  // per-point deletions already applied — NOT from `source_path` on disk. This
  // is how downstream ops honor unbaked deletions without a rebuild. The
  // backend ignores `source_path` (kept for provenance) when this is present.
  session_id?: string | null;
}

// ==================== KILLABLE SEGMENTATION HELPER ====================

/**
 * Advisory workload estimate for a tree segmentation run. TreeIso's cost tracks
 * the POST-DECIMATION voxel count, not raw point count (it decimates before every
 * expensive stage), so `nodes` — not `points` — is what makes a run slow.
 *
 * Receiving one is a prompt, not a refusal: re-send the request with
 * `acknowledge_cost: true` to run it anyway. There is no workload the backend
 * will refuse outright, so a user willing to wait can always proceed (and Cancel
 * mid-run).
 */
export interface TreeCostWarning {
  nodes: number;           // voxels TreeIso will actually process
  node_guideline: number;  // the advisory threshold that was exceeded
  points: number;          // non-ground input points
  decimate_res1: number;   // resolved stage-1 voxel size, meters
  message: string;         // ready-to-display copy
  // Stitch only: how many of the merged points are sky/miss points, so the
  // prompt can offer to leave them out.
  misses?: number;
}

/** Thrown when a segmentation endpoint wants explicit confirmation before
 *  running an expensive job. Carries the estimate so the UI can prompt. */
export class CostWarningError extends Error {
  readonly costWarning: TreeCostWarning;
  constructor(costWarning: TreeCostWarning) {
    super(costWarning.message);
    this.name = 'CostWarningError';
    this.costWarning = costWarning;
  }
}

/**
 * POST a JSON request to a (non-streaming) segmentation endpoint, with a 5-minute
 * safety timeout AND optional external cancellation. The external `signal` is the
 * Cancel button: aborting the fetch closes the TCP connection, the backend detects
 * the disconnect and SIGKILLs its worker subprocess (see `_run_killable`). The
 * fetch aborts when EITHER the timeout fires OR the external signal aborts — and
 * the two are deliberately distinguishable at the catch site: a cancel aborts with
 * no reason (a plain DOMException 'AbortError', which callers swallow as user
 * intent), the deadline aborts with a `BackendTimeoutError` (a real failure that
 * must surface).
 */
async function postSegment<T>(path: string, request: unknown, signal?: AbortSignal, timeoutMs = 300000): Promise<T> {
  const baseUrl = getBackendUrl();
  const controller = new AbortController();
  const timeoutId = abortOnTimeout(controller, timeoutMs, path);
  // Mirror the external signal into our controller so the fetch aborts on either
  // the timeout or a user-initiated cancel. `once` keeps the listener from leaking.
  const onExternalAbort = () => controller.abort();
  if (signal) {
    if (signal.aborted) controller.abort();
    else signal.addEventListener('abort', onExternalAbort, { once: true });
  }
  try {
    const response = await keepaliveFetch(`${baseUrl}${path}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(request),
      signal: controller.signal,
    }, { controller, timeoutId, timeoutMs, endpoint: path });
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      const detail = errorData?.detail;
      // A 409 carrying a structured `cost_warning` is a CONFIRMATION prompt, not
      // a failure: the workload is above the cost guideline and the backend wants
      // an explicit "run it anyway". Surface it as a typed error so callers can
      // prompt and retry with `acknowledge_cost` instead of showing a raw
      // stringified object to the user.
      if (response.status === 409 && detail && typeof detail === 'object'
          && (detail as { cost_warning?: TreeCostWarning }).cost_warning) {
        throw new CostWarningError((detail as { cost_warning: TreeCostWarning }).cost_warning);
      }
      throw new Error(
        (typeof detail === 'string' ? detail : (detail as { message?: string })?.message)
        || `HTTP ${response.status}: ${response.statusText}`
      );
    }
    return await response.json();
  } finally {
    clearTimeout(timeoutId);
    if (signal) signal.removeEventListener('abort', onExternalAbort);
  }
}

// ==================== TRIANGULATION API ====================

export type TriangulationMethod = 'ball_pivoting' | 'poisson' | 'alpha_shape' | 'delaunay' | 'helios' | 'dem' | 'crown';

export interface TriangulationRequest {
  points?: number[][];  // [[x, y, z], ...] — omit when `source` is set
  source?: BackendPointSource;  // octree-backed clouds read from disk
  // Merged multi-scan triangulation: every contributing octree source. The
  // backend reads + vstacks them (folding in any inline `points` too) before
  // meshing. Takes precedence over `source` when non-empty.
  sources?: BackendPointSource[];
  method: TriangulationMethod;
  // Crop-to-grid box [min_x, min_y, min_z, max_x, max_y, max_z] (world coords).
  // When set, points outside this box are dropped before meshing (a numpy mask
  // applied backend-side to the resolved points, regardless of source kind).
  // Omit for no crop.
  crop_box?: number[];
  // Azimuthal rotation of the crop box about +z (degrees, about the box center).
  // Non-zero → the backend crops the ROTATED box, not its AABB (crop_box gives
  // the box's axis-aligned extent before rotation). Omit/0 = axis-aligned.
  crop_box_rotation_deg?: number;
  // PIN this triangulation to a voxel grid so the mesh can later be re-used as the
  // external triangulation for the leaf-area (LAD) inversion. The renderer also
  // sets crop_box from the SAME grid (so points outside the box are dropped before
  // meshing); `grid` drives the per-triangle cell binning the response echoes back
  // (triangleCellIds), which the LAD reuse path uses to keep only in-grid
  // triangles. Omit = not pinned (mesh isn't LAD-reusable).
  grid?: HeliosGrid;
  // The frame the returned vertices are in (world = vertex + vertexOrigin, which
  // then equals this): the source cloud's worldShift, so the mesh lands in the
  // cloud's STORED frame (lib/meshFrame.ts). Points, crop_box and grid stay world.
  frame_origin?: [number, number, number];
  // Ball pivoting parameters
  radii?: number[];
  // Poisson parameters
  depth?: number;
  // Alpha shape parameters
  alpha?: number;
  // General parameters
  estimate_normals?: boolean;
  normal_radius?: number;
  normal_max_nn?: number;
}

// Decoded Open3D triangulation result — big arrays are zero-copy typed-array
// views over the PHB1 binary frame.
export interface TriangulationResult {
  success: boolean;
  error?: string;
  vertices: Float32Array;   // flat xyz (numVertices*3), relative to vertexOrigin
  vertexOrigin: [number, number, number]; // world = vertex + vertexOrigin (float64)
  triangles: Uint32Array;   // flat indices (numTriangles*3)
  normals?: Float32Array;   // flat per-vertex xyz
  surfaceArea?: number;
  numTriangles: number;
  numVertices: number;
  methodUsed: string;
  pointsUsed?: number;      // input points actually triangulated (post-crop, post-cap)
  // True iff the max_points cap actually downsampled. Distinct from
  // pointsUsed < cloud size, which a crop alone also makes true — gate the
  // "downsampled" warning on THIS, not on the count comparison.
  downsampled?: boolean;
  // Exact duplicate coordinates dropped before Ball Pivoting (0 for the other
  // methods, which don't dedup). Coincident points add no surface and, past 50%
  // of the cloud, collapse the auto ball radius to 0 — which Open3D rejects as
  // an "invalid, negative radius". `pointsUsed` is already net of them.
  duplicatesDropped?: number;
  // Per-triangle grid cell (0xffffffff = outside) when the request pinned the
  // mesh to a `grid`. Aligned 1:1 with `triangles`. Undefined when not pinned.
  triangleCellIds?: Uint32Array;
}

import { BACKEND_PORT_PROD } from '../../shared/constants';
import { trackedFetch } from '../lib/renderActivity';
// The wire shape of the backend `scan_params` dict (E57/PCD scan-pattern
// metadata). Canonically defined in scanParameters.ts alongside the converter
// that turns it into ScanParameters; imported here for CloudSessionMetadata and
// re-exported below so backendApi consumers get it without a second import.
import type { ScanParamsFromFile } from '../lib/scanParameters';
import type { MeshData, PlantMaterialDef } from '../lib/pointCloudTypes';
import type { DepthLimit } from '../lib/frontSurface';
import type { VoxelSetRegion } from '../lib/voxelSet';

// Cached backend base URL. The port is chosen per-instance by the main process
// (src/main/backend.ts) so concurrent app instances / dev sessions / E2E runs
// never collide on a fixed port. We can't read it synchronously from a static
// renderer bundle, so initBackendUrl() fetches it once from main via the
// preload bridge and caches it here for the many synchronous getBackendUrl()
// callers. Until that resolves we fall back to the prod default (8008), which
// is correct for any single-instance run.
let cachedBackendUrl = `http://127.0.0.1:${BACKEND_PORT_PROD}`;
let cachedBackendToken = '';

/**
 * Every request in this module goes through here, and it deliberately SHADOWS
 * the global so a new endpoint cannot forget the token: the backend answers a
 * request without it with 401. Only requests to the backend carry the secret.
 */
const BACKEND_TOKEN_HEADER = 'X-Phytograph-Token';
function fetch(input: string, init?: RequestInit): Promise<Response> {
  return trackedFetch(() => {
    if (!cachedBackendToken || !input.startsWith(cachedBackendUrl)) return globalThis.fetch(input, init);
    const headers = new Headers(init?.headers);
    headers.set(BACKEND_TOKEN_HEADER, cachedBackendToken);
    return globalThis.fetch(input, { ...init, headers });
  });
}

/**
 * Fetch the real backend URL from the main process and cache it. Call once at
 * renderer startup, before issuing API calls. Idempotent and safe to await
 * multiple times. Falls back silently to the default if the bridge is absent
 * (e.g. unit tests run outside Electron).
 */
export async function initBackendUrl(): Promise<string> {
  try {
    const info = await window.electronAPI?.backend?.getInfo?.();
    if (info?.url) cachedBackendUrl = info.url;
    if (info?.token) cachedBackendToken = info.token;
  } catch {
    // Keep the default; getBackendUrl() stays usable.
  }
  return cachedBackendUrl;
}

/**
 * Get the backend API base URL. Returns the per-instance URL once
 * initBackendUrl() has resolved; before that, the prod default.
 */
export function getBackendUrl(): string {
  return cachedBackendUrl;
}

/**
 * Turn a raw fetch rejection into an actionable message. `fetch` rejects with a
 * bare `TypeError: Failed to fetch` when the connection never completes — the
 * backend is down, still starting, or crashed mid-response (a 500 that resets
 * the socket before the body is sent). That message tells the user nothing, so
 * we rewrite it; genuine HTTP-status errors (which we throw ourselves with the
 * backend's `detail`) pass through untouched.
 */
/**
 * Whether an error means the backend could not be REACHED, as opposed to the
 * backend answering with a failure. Callers with a local fallback path use this
 * to tell the two apart: falling back is right when the backend is genuinely
 * absent, but reporting "the backend was unavailable" for an error the backend
 * itself returned (or for a client-side decode failure) sends users chasing a
 * process that was up the whole time.
 */
export function isBackendUnreachable(error: unknown): boolean {
  if (!(error instanceof Error)) return false;
  // A deadline abort means the backend was reachable but too slow — not absent.
  if (error instanceof BackendTimeoutError) return false;
  // Match only the phrasings fetch ITSELF rejects with (Chromium's "Failed to
  // fetch" and mid-body "network error", Firefox's "NetworkError when attempting
  // to fetch", WebKit's "Load failed"), anchored to the start of the message.
  // This used to accept any TypeError and any message containing "connection",
  // so a backend that answered with a failure quoting a tool's own output — a
  // `docker build` log saying "connection reset" while pulling its base image —
  // was reported as "could not reach the backend", hiding the real error behind
  // one that sent the user looking for a crash that never happened.
  return /^(failed to fetch|network ?error|load failed)/i.test(error.message);
}

/**
 * Render a FastAPI `detail` as text.
 *
 * A raised HTTPException gives a plain string, but a 422 VALIDATION error gives
 * an ARRAY of `{loc, msg, type}` objects — and interpolating that into a
 * template literal yields the useless "[object Object]" a user actually saw.
 * Flatten those into "field: message" so a malformed request says which field
 * was wrong.
 */
export function formatBackendDetail(detail: unknown): string {
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((e) => {
        if (typeof e === 'string') return e;
        const err = e as { loc?: unknown[]; msg?: string };
        // `loc` is like ["body", "keep_columns"]; the last element names the
        // offending field, which is the part worth showing.
        const field = Array.isArray(err.loc) ? String(err.loc[err.loc.length - 1]) : '';
        return field ? `${field}: ${err.msg ?? 'invalid'}` : (err.msg ?? 'invalid');
      })
      .join('; ');
  }
  if (detail && typeof detail === 'object') {
    const d = detail as { msg?: string; detail?: string };
    return d.msg ?? d.detail ?? JSON.stringify(detail);
  }
  return '';
}

export function describeBackendError(error: unknown, action: string): Error {
  if (error instanceof Error) {
    const isConnectionFailure = isBackendUnreachable(error);
    if (isConnectionFailure) {
      return new Error(
        `${action} failed: could not reach the backend (it may still be starting, ` +
          `or it crashed processing this file). Check the backend status and try again.`,
      );
    }
    // A deadline abort already carries the endpoint, the elapsed budget and what
    // to do about it (see BackendTimeoutError) — only prefix the operation name.
    if (error instanceof BackendTimeoutError) {
      return new Error(`${action} timed out. ${error.message}`);
    }
    // A reason-less AbortError is a user-initiated cancel (the Cancel button
    // mirrors its signal into the request's controller without a reason).
    if (error.name === 'AbortError') {
      return new Error(`${action} was canceled.`);
    }
    return error;
  }
  return new Error(`${action} failed: ${String(error)}`);
}

/**
 * Whether synthetic-scan ray tracing will run on the GPU or the CPU, and why.
 * The packaged Windows/Linux builds always contain the CUDA path (the release
 * CI fails otherwise) and macOS is always CPU-only, so the path is decided by a
 * runtime probe for a usable NVIDIA GPU (`gpuPresent`). See /api/device-info.
 */
export interface DeviceInfo {
  gpuPresent: boolean;
  gpuCount: number;
  gpuName: string | null;
  driverVersion: string | null;
  effectivePath: 'gpu' | 'cpu';
  reason: string;
}

export async function getDeviceInfo(signal?: AbortSignal): Promise<DeviceInfo> {
  const res = await fetch(`${getBackendUrl()}/api/device-info`, { signal });
  if (!res.ok) throw new Error(`device-info failed: ${res.status}`);
  const j = (await res.json()) as Record<string, unknown>;
  return {
    gpuPresent: j.gpu_present === true,
    gpuCount: typeof j.gpu_count === 'number' ? j.gpu_count : 0,
    gpuName: typeof j.gpu_name === 'string' ? j.gpu_name : null,
    driverVersion: typeof j.driver_version === 'string' ? j.driver_version : null,
    effectivePath: j.effective_path === 'gpu' ? 'gpu' : 'cpu',
    reason: typeof j.reason === 'string' ? j.reason : '',
  };
}

// ==================== ML MODELS ====================

/** One installed point-classification model (GET /api/ml/models). */
export interface MlModelSummary {
  id: string;
  name: string;
  description: string;
  task: string;
  arch: string;
  variant?: string | null;
  channels: string[];
  classes: { value: number; name: string; color: string }[];
  output_slug: string;
  metrics: Record<string, unknown>;
  origin: 'bundled' | 'user';
  is_default: boolean;
}

export async function listMlModels(task?: string, signal?: AbortSignal): Promise<MlModelSummary[]> {
  const q = task ? `?task=${encodeURIComponent(task)}` : '';
  const res = await fetch(`${getBackendUrl()}/api/ml/models${q}`, { signal });
  if (!res.ok) throw new Error(`ml/models failed: ${res.status}`);
  return ((await res.json()) as { models: MlModelSummary[] }).models;
}

/** Where ML inference runs on this machine, as torch itself reports it.
 * Distinct from getDeviceInfo (Helios ray tracing): the two can disagree. */
export interface MlDeviceInfo {
  device: 'cuda' | 'mps' | 'cpu';
  deviceName: string | null;
  vramGb: number | null;
  reason: string | null;
}

export async function getMlDevice(signal?: AbortSignal): Promise<MlDeviceInfo> {
  const res = await fetch(`${getBackendUrl()}/api/ml/device`, { signal });
  if (!res.ok) throw new Error(`ml/device failed: ${res.status}`);
  const j = (await res.json()) as Record<string, unknown>;
  const device = j.device === 'cuda' || j.device === 'mps' ? j.device : 'cpu';
  return {
    device,
    deviceName: typeof j.device_name === 'string' ? j.device_name : null,
    vramGb: typeof j.vram_gb === 'number' ? j.vram_gb : null,
    reason: typeof j.reason === 'string' ? j.reason : null,
  };
}

/**
 * What the backend's memory budget actually resolved to, for the Settings
 * readout. `source` is 'env' when the user pinned a value (Settings → Memory
 * budget, or the env var) and 'fraction' when it was derived automatically
 * from the machine's RAM — which is the case the UI needs to explain, since a
 * blank field otherwise gives the user no way to see what "auto" chose.
 *
 * `admissionBytes` is the budget concurrent work is actually admitted against
 * right now: the budget capped by what the OS currently has free, so it can sit
 * well below `budgetBytes` on a busy machine. `psutil` false means the measurement
 * degraded to an os.sysconf fallback (or to the 4 GB unmeasurable default).
 */
export interface MemoryBudgetInfo {
  physicalBytes: number;
  availableBytes: number;
  rssBytes: number;
  budgetBytes: number;
  admissionBytes: number;
  fraction: number;
  source: 'env' | 'fraction';
  psutil: boolean;
}

/** Resolve once the backend answers /health. A file the OS hands us at a cold
 *  launch (a double-clicked project) arrives while the backend is still
 *  starting behind the splash. */
export async function waitForBackendHealthy(timeoutMs = 120_000): Promise<void> {
  const t0 = Date.now();
  for (;;) {
    try {
      const res = await fetch(`${getBackendUrl()}/health`);
      if (res.ok) return;
    } catch { /* not listening yet */ }
    if (Date.now() - t0 > timeoutMs) throw new Error('The backend did not start.');
    await new Promise((r) => setTimeout(r, 1000));
  }
}

export async function getMemoryBudget(signal?: AbortSignal): Promise<MemoryBudgetInfo> {
  const res = await fetch(`${getBackendUrl()}/health`, { signal });
  if (!res.ok) throw new Error(`health failed: ${res.status}`);
  const j = (await res.json()) as Record<string, unknown>;
  const m = (j.memory ?? {}) as Record<string, unknown>;
  const num = (v: unknown): number => (typeof v === 'number' && Number.isFinite(v) ? v : 0);
  return {
    physicalBytes: num(m.physical_bytes),
    availableBytes: num(m.available_bytes),
    rssBytes: num(m.rss_bytes),
    budgetBytes: num(m.budget_bytes),
    admissionBytes: num(m.admission_budget_bytes),
    fraction: num(m.budget_fraction),
    source: m.budget_source === 'env' ? 'env' : 'fraction',
    psutil: m.psutil === true,
  };
}

/**
 * Whether RIEGL raw-project (.riproject / .rxp) import is available here, and
 * why not when it isn't.
 *
 * Reading .rxp needs RIEGL's closed-source RiVLib, whose license forbids us
 * from shipping it — so this is a runtime probe rather than a build-time flag.
 * What else is required depends on `runtime`; see /api/riegl/status.
 */
export type RieglRuntime = 'docker' | 'native' | null;

/**
 * Why Docker is unreachable, when it is — the two causes need different words.
 *
 * 'no_cli'    — the `docker` command was not found. NOT fixable by starting
 *               anything: a GUI-launched app inherits launchd's bare PATH, so
 *               this reads as "down" on a machine where Docker is running fine.
 * 'no_daemon' — the CLI is there but the daemon does not answer. "Start Docker
 *               Desktop" is the right advice for this one, and only this one.
 * 'ok'        — reachable.
 */
export type RieglDockerState = 'ok' | 'no_cli' | 'no_daemon' | null;

/**
 * The OS the BACKEND probed, which is not necessarily the one Electron is
 * running on: PHYTOGRAPH_RIEGL_RUNTIME can force a runtime that
 * `process.platform` would contradict, and the whole fake-RiVLib suite depends
 * on exactly that. Every RIEGL probe answers for this value, so the UI must
 * render it rather than consulting the renderer's own idea of the platform.
 *
 * Needed because 'native' now covers TWO hosts whose remediation differs in
 * every particular — which download, which folder, which compiler.
 */
export type RieglHostOs = 'windows' | 'darwin' | 'linux' | null;

export interface RieglStatus {
  available: boolean;
  platformSupported: boolean;
  /** See RieglHostOs — the backend's own platform.system(), not process.platform. */
  hostOs: RieglHostOs;
  /**
   * How this machine reads .rxp, and therefore which other fields mean
   * anything.
   *
   * 'docker'  — macOS. RiVLib has no Darwin build at all, so the reader runs in
   *             a linux/amd64 container: Docker must be reachable and the image
   *             built. `dockerPresent`/`imageBuilt`/`imageStale` apply.
   * 'native'  — Windows, or x86_64 Linux. RiVLib runs directly, so there is no
   *             daemon and no image; RiVLib alone decides `available`, and the
   *             docker fields are inert (false/true placeholders, never
   *             rendered). Read `hostOs` to tell the two apart.
   * null      — no runtime on this OS/arch: arm64 Linux (RIEGL publishes no
   *             arm64 build), or an OS with no RiVLib at all.
   */
  runtime: RieglRuntime;
  dockerPresent: boolean;
  /** Why Docker is unreachable when `dockerPresent` is false. Docker runtime only. */
  dockerState: RieglDockerState;
  imageBuilt: boolean;
  /**
   * The image exists but was built by an earlier Phytograph. Docker only.
   *
   * Distinct from `!imageBuilt` because the remedy differs in kind: an import
   * heals this one itself (the rebuild is one cached layer, ~2s), whereas a
   * missing image is first-run setup and a cold Docker cache. `available` is
   * false either way — it reports what is on disk right now — so the UI reads
   * this flag to tell "needs setting up" apart from "will sort itself out".
   */
  imageStale: boolean;
  /**
   * A C++ toolchain is available to build the miss-recovery shim.
   *
   * Native only, and deliberately NOT part of `available`. Points, attributes,
   * GNSS and registration need no compiler; only no-return (sky) shots do,
   * because on Windows that part of RiVLib is a static library RIEGL's license
   * forbids us shipping pre-linked. Withholding the whole import over it would
   * refuse a scan the user can read perfectly well.
   */
  toolchainPresent: boolean;
  /** Whether an import will carry its sky/miss shell — what LAD needs. */
  missesAvailable: boolean;
  rivlibPath: string | null;
  rivlibValid: boolean;
  image: string;
  reason: string;
}

/**
 * Build the RIEGL reader Docker image from the bundled Dockerfile.
 *
 * The image is always built locally and never pulled: publishing it would mean
 * redistributing RiVLib, which its license forbids. The build itself carries no
 * licensed bytes (RiVLib is bind-mounted at run time), so it is safe to re-run
 * and cheap on a warm cache.
 *
 * Streams PHP1 progress like every other long backend operation.
 */
export async function buildRieglImage(
  rivlibPath: string | null,
  opts?: ImportProgressOptions,
): Promise<{ ok: boolean; image: string }> {
  return fetchJsonWithProgress<{ ok: boolean; image: string }>(
    '/api/riegl/image/build',
    { rivlib_path: rivlibPath },
    opts?.signal,
    // Docker pulls a ~150 MB base image on a cold cache, so allow well beyond
    // the default; the backend enforces its own 30-minute ceiling.
    30 * 60 * 1000,
    opts?.onProgress,
    opts?.onRunId,
  );
}

/** One scan position inside a raw RIEGL project. */
/**
 * How well a scan position is placed.
 *
 * - `registered` — a real registration result (a .PROJ's plane or voxel .sopv).
 *   Placed to the registration's own accuracy, millimeters in practice.
 * - `prior` — only the inclinometer/compass/GNSS estimate. Meter-level; the
 *   user should refine it with ICP.
 * - `none` — no pose at all: an aborted acquisition, or any .riproject, which
 *   carries no registration whatsoever.
 */
export type RieglRegistration = 'registered' | 'prior' | 'none';

/**
 * Which frame an imported RIEGL scan position lands in.
 *
 * - `local` — the scanner's own frame, unrotated. Origin from the GNSS prior
 *   when there is a fix.
 * - `sensor` — additionally leveled by the position's own inclinometer, which
 *   is survey-grade (agrees with RiSCAN PRO's SOPs to ≤0.05°). The cloud comes
 *   out plumb, so ground/DEM assumptions hold — but it is NOT turned to north
 *   and NOT aligned to the other positions: the onboard compass is 10–14° wrong
 *   on measured data, so no heading is applied and ICP still owns the rest.
 *   A position with no usable inclinometer record imports unleveled.
 * - `registered` — the position's SOP is applied, so a .PROJ's scans land
 *   pre-aligned in the project frame.
 */
export type RieglFrame = 'local' | 'registered' | 'sensor';

export interface RieglScanPosition {
  name: string;
  /** How this position is placed — see RieglRegistration. */
  registration?: RieglRegistration;
  /**
   * SOCS -> project-frame transform as a 4x4, row-major. Present only for a
   * .PROJ, and only when the position has a pose. The backend applies it; this
   * is here so the UI can describe the placement.
   */
  sop?: number[][];
  /**
   * What the instrument measured about its own attitude, when it measured
   * anything. `source` says which record it came from: `scanner_pose_hr` is
   * the fused GNSS/inclinometer/compass solution, `hk_incl` the raw
   * inclinometer averaged over the scan.
   *
   * Its presence is what makes the `sensor` frame available for a position —
   * and it is genuinely per-position (4 of 8 in one real project have no
   * usable record). `yaw_deg` is carried for a future coarse-ICP seed and is
   * deliberately NOT applied; see RieglFrame.
   */
  sensor_pose?: {
    roll_deg: number;
    pitch_deg: number;
    yaw_deg?: number;
    yaw_acc_deg?: number;
    source: 'scanner_pose_hr' | 'hk_incl';
  };
  /**
   * project.json's own verdict on this position's registration, kept distinct
   * from `registration`: a position can be absent from the manifest entirely
   * (an aborted acquisition) and still hold perfectly good point data.
   */
  manifest_success?: boolean | null;
  /**
   * The cloud session the backend built for this position, present after
   * extraction. The importer streams points straight into a session — no
   * intermediate LAS is written, so there is no file for the renderer to
   * re-import (that round trip cost ~10 s and ~1.6 GB per position).
   */
  session?: CloudSessionMetadata;
  /** Exact after extraction; a bounded probe read during inspect. */
  point_count?: number;
  point_count_probed?: number;
  /**
   * Approximate count from the .rxp's size. A .PROJ preview reads no points at
   * all (all its metadata is in JSON sidecars), so this is the only figure
   * available before extraction — approximate, not a floor like
   * `point_count_probed`.
   */
  point_count_estimated?: number;
  size_bytes?: number;
  max_returns_per_pulse?: number;
  instrument?: { model?: string; serial?: string };
  /** The commanded scan pattern, from the position's .pat or .scn file. */
  scan_params?: ScanParamsFromFile & {
    theta_increment?: number;
    phi_increment?: number;
  };
  gnss?: {
    latitude: number;
    longitude: number;
    height_m: number;
    height_datum: string;
  } | null;
  /** Centroid-anchored ENU offset (meters) derived from the GNSS fix. */
  enu?: { east_m: number; north_m: number; up_m: number } | null;
  origin_prior?: [number, number, number];
  /** Set when pulse grouping disagreed with RiVLib's echo flags. */
  warning?: string;
  error?: string;
}

export interface RieglProject {
  project: string;
  rivlib_version: string;
  scan_count: number;
  gnss_anchor: {
    latitude: number;
    longitude: number;
    height_m: number;
  } | null;
  /** Which layout the backend detected. */
  layout?: 'riproject' | 'proj';
  /** The reader container's contract version. */
  reader_version?: number;
  /** The frame the points were placed in. */
  frame?: RieglFrame;
  /**
   * Whether ANY position carried a real registration. Always false for a
   * .riproject: raw scanner data carries no registration (that is what RiSCAN
   * PRO produces), so every position sits in its own frame and the
   * GNSS-derived `origin_prior` is a meters-level seed for ICP, not a
   * placement. A .PROJ reports what it actually found — check
   * `registered_count` and each position's `registration`, because a project
   * is routinely a mix.
   */
  registered: boolean;
  /** How many positions carried a real registration. */
  registered_count?: number;
  scans: RieglScanPosition[];
  /** Extraction only: the directory holding the written LAS files. */
  extract_dir?: string;
}

/** List a RIEGL project's scan positions without extracting point data. */
export async function inspectRieglProject(
  projectPath: string,
  rivlibPath: string | null,
  signal?: AbortSignal,
  frame: RieglFrame = 'registered',
): Promise<RieglProject> {
  const res = await fetch(`${getBackendUrl()}/api/riegl/project/inspect`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      project_path: projectPath,
      rivlib_path: rivlibPath,
      frame,
    }),
    signal,
  });
  if (!res.ok) {
    // 503 carries the capability remediation ("start Docker", "choose a RiVLib
    // folder"); surface it verbatim rather than a generic status message.
    const detail = await res.json().catch(() => null);
    throw new Error(detail?.detail ?? `riegl inspect failed: ${res.status}`);
  }
  return (await res.json()) as RieglProject;
}

/**
 * Extract the chosen scan positions to LAS, one file per position.
 *
 * Each written file is an ordinary point cloud: the caller imports it through
 * the normal `parsePointCloudFromPath` path, so nothing downstream has to know
 * what a .riproject is.
 */
export async function extractRieglProject(
  projectPath: string,
  scans: string[] | null,
  rivlibPath: string | null,
  /**
   * Scalar columns to keep, from the import wizard. null/undefined keeps
   * everything the scanner recorded. `is_miss` is always retained regardless —
   * it is a system flag driving the Hit/Miss scheme and the octree exclusion,
   * not a user column.
   */
  keepColumns?: string[] | null | ImportProgressOptions,
  opts?: ImportProgressOptions,
  /**
   * `registered` applies each position's SOP so a .PROJ's scans land
   * pre-aligned; `local` keeps scanner-local coordinates, which is all a
   * .riproject can offer and what a user wanting the exact LAD raster picks.
   */
  frame: RieglFrame = 'registered',
): Promise<RieglProject> {
  // Tolerate the options object being passed in the keepColumns position.
  // A caller written against the older 4-arg signature does exactly that, and
  // the failure mode was ugly: the object reached the backend as
  // `keep_columns`, which 422'd with "Input should be a valid list" — rendered
  // in the UI as "[object Object]". Detecting it here costs nothing and turns a
  // silent shape mismatch into correct behavior.
  let keep: string[] | null = null;
  let options = opts;
  if (Array.isArray(keepColumns)) {
    keep = keepColumns;
  } else if (keepColumns && typeof keepColumns === 'object') {
    options = keepColumns as ImportProgressOptions;
  }

  return fetchJsonWithProgress<RieglProject>(
    '/api/riegl/project/extract',
    {
      project_path: projectPath,
      scans,
      rivlib_path: rivlibPath,
      keep_columns: keep,
      frame,
    },
    options?.signal,
    // ~14 M points per position, plus LAS writing, under x86 emulation: a
    // six-position project runs into the minutes. An IDLE deadline (restarted
    // by every progress chunk), as is the backend's: it stops the reader only
    // after an hour with no progress, however long the whole project takes.
    60 * 60 * 1000,
    options?.onProgress,
    options?.onRunId,
  );
}

export async function getRieglStatus(
  rivlibPath?: string | null,
  signal?: AbortSignal,
): Promise<RieglStatus> {
  // The path travels per request because the backend sidecar is spawned once at
  // launch: passing it in the environment would go stale as soon as the user
  // picked a different folder, and only an app restart would pick it up.
  const url = new URL(`${getBackendUrl()}/api/riegl/status`);
  if (rivlibPath) url.searchParams.set('rivlib_path', rivlibPath);

  const res = await fetch(url.toString(), { signal });
  if (!res.ok) throw new Error(`riegl-status failed: ${res.status}`);
  const j = (await res.json()) as Record<string, unknown>;
  // Validate every field: a backend that omits one should yield a safe default
  // (i.e. "not available"), never `undefined` leaking into the UI.
  return {
    available: j.available === true,
    platformSupported: j.platform_supported === true,
    hostOs:
      j.host_os === 'windows' || j.host_os === 'darwin' || j.host_os === 'linux'
        ? j.host_os
        : null,
    runtime:
      j.runtime === 'docker' || j.runtime === 'native' ? j.runtime : null,
    dockerPresent: j.docker_present === true,
    dockerState:
      j.docker_state === 'ok' ||
      j.docker_state === 'no_cli' ||
      j.docker_state === 'no_daemon'
        ? j.docker_state
        : null,
    imageBuilt: j.image_built === true,
    imageStale: j.image_stale === true,
    toolchainPresent: j.toolchain_present === true,
    missesAvailable: j.misses_available === true,
    rivlibPath: typeof j.rivlib_path === 'string' ? j.rivlib_path : null,
    rivlibValid: j.rivlib_valid === true,
    image: typeof j.image === 'string' ? j.image : '',
    reason: typeof j.reason === 'string' ? j.reason : '',
  };
}

/**
 * Send triangulation request to backend API
 */
export async function triangulatePointCloud(
  request: TriangulationRequest,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
): Promise<TriangulationResult> {
  const { meta, buffers } = await fetchBinaryFrame('/api/triangulate', request, signal, 600000, onProgress, onRunId);
  if (!meta.success) {
    return {
      success: false,
      error: (meta.error as string) ?? 'Triangulation failed',
      vertices: new Float32Array(0),
      vertexOrigin: [0, 0, 0],
      triangles: new Uint32Array(0),
      numTriangles: 0,
      numVertices: 0,
      methodUsed: (meta.method_used as string) ?? request.method,
      pointsUsed: meta.points_used as number | undefined,
    };
  }
  return {
    success: true,
    vertices: (buffers.vertices as Float32Array) ?? new Float32Array(0),
    vertexOrigin: (meta.vertex_origin as [number, number, number] | undefined) ?? [0, 0, 0],
    triangles: (buffers.indices as Uint32Array) ?? new Uint32Array(0),
    normals: buffers.normals as Float32Array | undefined,
    surfaceArea: meta.surface_area as number | undefined,
    numTriangles: meta.num_triangles as number,
    numVertices: meta.num_vertices as number,
    methodUsed: meta.method_used as string,
    pointsUsed: meta.points_used as number | undefined,
    downsampled: meta.downsampled as boolean | undefined,
    duplicatesDropped: meta.duplicates_dropped as number | undefined,
    triangleCellIds: buffers.triangle_cell_ids as Uint32Array | undefined,
  };
}

// ==================== GROUND SEGMENTATION API ====================

/**
 * Classify a point cloud into ground (1) and plant (2) points via the Cloth
 * Simulation Filter. Send inline `points` for flat clouds or a `source`
 * descriptor for octree-backed clouds (the backend re-reads the file at full
 * resolution; labels align 1:1 with the resolved point order). The CSF defaults
 * are tuned for close-range plant scans, not airborne LiDAR.
 */
export interface GroundSegmentationRequest {
  points?: number[][];          // [[x, y, z], ...] — omit when `source` is set
  source?: BackendPointSource;  // octree-backed clouds read from disk
  cloth_resolution?: number;
  rigidness?: number;
  class_threshold?: number;
  iterations?: number;
  slope_smooth?: boolean;
  // Measure the tolerance off the settled cloth instead of using
  // `class_threshold`. The seeded value scales with the cloud's horizontal
  // extent, which is unrelated to how thick the ground return band actually is.
  auto_class_threshold?: boolean;
}

export interface GroundSegmentationResponse {
  success: boolean;
  labels: number[];   // 1=ground, 2=plant, aligned to resolved point order
  num_ground: number;
  num_plant: number;
  num_points: number;
  error?: string;
  // What the run actually used, and how it was chosen:
  // 'manual' | 'knee' | 'tail' | 'fallback'.
  class_threshold_used?: number;
  class_threshold_method?: string;
}

export async function segmentGround(
  request: GroundSegmentationRequest,
  signal?: AbortSignal
): Promise<GroundSegmentationResponse> {
  return postSegment<GroundSegmentationResponse>('/api/segment/ground', request, signal);
}

// ==================== NOISE FILTER API ====================

// The three noise criteria the Filter panel's Noise section offers.
//   'ror'         — isolated points: fewer than N other returns within r meters.
//                   The DEFAULT. Local, physical, density-invariant, idempotent.
//   'voxel_count' — sparse voxels: O(N), no KD-tree, for clouds too large for
//                   the others. Coarser at branch ends.
//   'sor'         — statistical, the conventional field method. ADVANCED: its
//                   threshold is set by the extremes still in the cloud, so it
//                   gets more aggressive on every pass. See backend-api/denoise.py.
export type NoiseMethod = 'ror' | 'voxel_count' | 'sor';

// Every parameter is optional: omitted means "derive it from this cloud's own
// point spacing" (the backend's `resolve_params`), and what it resolved to comes
// back in `params_used` so the panel can show it.
export interface NoiseParams {
  method?: NoiseMethod;
  radius?: number;        // ror
  nb_points?: number;     // ror
  voxel?: number;         // voxel_count
  min_points?: number;    // voxel_count
  nb_neighbors?: number;  // sor
  std_ratio?: number;     // sor
}

export interface DenoiseStats {
  flagged: number;
  kept: number;
  fraction: number;          // flagged / total, 0..1
  non_finite: number;
  // True above the backend's OVER_REMOVAL_FRACTION. Real TLS noise is 0.1–3%,
  // so this means the parameters are almost certainly wrong — the panel makes
  // the user confirm before the destructive commit.
  over_removal: boolean;
  warnings: string[];
  method: NoiseMethod;
  params_used: Record<string, number>;
  // null when the cloud was too small to measure, and when the run needed no
  // spacing at all — a `voxel_count` with its voxel size pinned skips the
  // measurement, which is a whole-cloud KD-tree build (see `needs_spacing`).
  spacing_m?: number | null;
  elapsed_s?: number | null;
}

export interface DenoiseRequest extends NoiseParams {
  // Hits only — the renderer sends `ps.hits.points`. Omit when `source` is set.
  points?: number[][];
  source?: BackendPointSource;
  previously_denoised?: boolean;
}

export interface DenoiseResponse extends DenoiseStats {
  success: boolean;
  labels: number[];    // 1=clean, 2=noise, aligned to the resolved point order
  num_points: number;
  error?: string;
}

/** Classify noise on a FLAT (in-RAM) cloud. Returns per-point labels; nothing is
 * persisted or removed — the caller writes them onto the cloud as a
 * `noise_class` scalar and the Filter tool's existing Remove / Segment buttons
 * do the commit. */
export async function denoisePoints(
  request: DenoiseRequest,
  signal?: AbortSignal,
): Promise<DenoiseResponse> {
  return postSegment<DenoiseResponse>('/api/pointcloud/denoise', request, signal, 600000);
}

/** Classify noise on a session's in-RAM points, append a `noise_class` column
 * (1=clean, 2=noise), and rebuild the octree so the flagged points RENDER in the
 * noise color — that redraw is the preview the user judges before committing.
 * No file read, nothing deleted. */
export async function sessionDenoise(
  sessionId: string,
  params: NoiseParams,
  signal?: AbortSignal,
): Promise<CloudSessionBakeResult & DenoiseStats & { analyzed_points: number }> {
  return postSegment<CloudSessionBakeResult & DenoiseStats & { analyzed_points: number }>(
    `/api/cloud/session/${sessionId}/denoise`, params, signal, 600000);
}

// ==================== DEM (DIGITAL ELEVATION MODEL) API ====================

export type DemInterpMethod = 'tin' | 'idw' | 'nearest';

// Which surface product to build: DTM (bare-earth ground), DSM (first-return /
// top-of-canopy), CHM (canopy height = DSM − DTM). A DTM additionally carries a
// bundle of scalar LAYERS (density/intensity/hillshade/slope/aspect) — see
// DemLayer — that the renderer colors the terrain by and exports as rasters.
export type DemSurfaceType = 'dtm' | 'dsm' | 'chm';

export interface DemGenerateRequest {
  points?: number[][];          // flat clouds — omit when `source` is set
  source?: BackendPointSource;  // octree-backed clouds read from disk
  ground_labels?: number[];     // 1=ground; restricts gridding to ground points
  // Per-point return index (0 = first return) aligned to `points`; feeds the DSM /
  // CHM first-return surface. Omit for single-return clouds (all treated as first).
  first_return_labels?: number[];
  // Per-point intensity aligned to `points`; feeds the intensity raster. Omit when
  // not building an intensity surface (or when the cloud carries no intensity).
  intensity?: number[];
  surface_type?: DemSurfaceType;
  auto_segment_ground?: boolean;
  cloth_resolution?: number;
  rigidness?: number;
  class_threshold?: number;
  cell_size?: number | null;
  bbox?: number[] | null;
  method?: DemInterpMethod;
  ground_percentile?: number;
  fill_voids?: boolean;
  // Also return a per-point height-above-ground buffer (gap-free ground under
  // every point). Used by the flat-cloud CHM path.
  compute_height_above_ground?: boolean;
}

export interface DemSessionRequest {
  surface_type?: DemSurfaceType;  // 'dtm' (default) | 'dsm' | 'chm'
  auto_segment_ground?: boolean;
  cloth_resolution?: number;
  rigidness?: number;
  class_threshold?: number;
  cell_size?: number | null;
  bbox?: number[] | null;
  method?: DemInterpMethod;
  ground_percentile?: number;
  fill_voids?: boolean;
  add_height_column?: boolean;  // also write height_above_ground + rebuild octree
}

// The regular DEM grid, kept alongside the surface mesh so raster export can
// reconstruct the raster (the mesh has lost the grid structure). `z` is
// row-major (ny*nx), row 0 = min y, with NaN for void cells. `origin` is the
// lower-left corner in the cloud's DISPLAY coordinates; `worldShift` re-adds the
// import-time global shift to recover true-world coordinates for georeferencing.
export interface DemGrid {
  z: Float32Array;
  nx: number;
  ny: number;
  cellSize: number;
  origin: [number, number];
  worldShift: [number, number, number];
  // EPSG code of the source cloud's CRS (from the LAS/LAZ header), when known —
  // written into the GeoTIFF for georeferencing. null/undefined when unknown.
  crsEpsg?: number | null;
}

// One scalar layer of a DTM surface (elevation / point density / return density /
// intensity / hillshade / slope / aspect). `grid` is the per-cell raster (for
// export); `vertexValues` is one value per mesh vertex (for coloring the surface,
// aligned 1:1 with `vertices`); `min`/`max` bound the colorbar; `label` is the
// human-readable caption.
export interface DemLayer {
  grid: DemGrid;
  vertexValues: Float32Array;
  min: number;
  max: number;
  label: string;
}

export interface DemResult {
  success: boolean;
  error?: string;
  vertices: Float32Array;
  triangles: Uint32Array;
  normals?: Float32Array;
  surfaceArea?: number;
  numVertices: number;
  numTriangles: number;
  surfaceType?: DemSurfaceType;  // which product was built ('dtm'|'dsm'|'chm')
  groundSource?: string;   // "column" | "csf_auto" | "all_points"
  surfaceSource?: string;  // DSM/CHM first-return provenance ("first_return"|"all_points")
  warning?: string;
  grid?: DemGrid;
  // DTM scalar layers (name → layer). The renderer colors the terrain by the
  // selected layer and exports any of them as a raster. Present only for a DTM.
  layers?: Record<string, DemLayer>;
  // Per-point height-above-ground (point z − gap-free ground), aligned to the
  // resolved points. Present when compute_height_above_ground was set (flat path).
  heightAboveGround?: Float32Array;
  // Set only when a session DEM wrote a height_above_ground column and rebuilt:
  cacheId?: string;
  pointCount?: number;
  // Raw frame meta (octree fields etc.) for buildSessionOctreeData after a rebuild.
  rawMeta?: Record<string, unknown>;
}

function decodeDemFrame(meta: Record<string, unknown>, buffers: Record<string, ArrayBufferView>): DemResult {
  if (!meta.success) {
    return {
      success: false,
      error: (meta.error as string) ?? 'DEM generation failed',
      vertices: new Float32Array(0),
      triangles: new Uint32Array(0),
      numVertices: 0,
      numTriangles: 0,
    };
  }
  const gridZ = buffers.grid_z as Float32Array | undefined;
  const origin = (meta.grid_origin as number[]) ?? [0, 0];
  const ws = (meta.world_shift as number[]) ?? [0, 0, 0];
  // Shared grid geometry for the surface grid + every layer grid (they align).
  const gridGeom = {
    nx: meta.grid_nx as number,
    ny: meta.grid_ny as number,
    cellSize: meta.grid_cell as number,
    origin: [origin[0], origin[1]] as [number, number],
    worldShift: [ws[0], ws[1], ws[2]] as [number, number, number],
    crsEpsg: (meta.crs_epsg as number | undefined) ?? null,
  };

  // Decode the DTM scalar layers (meta.layers lists min/max/label per name; the
  // per-cell grid + per-vertex arrays ride as layer_grid_<name> / layer_vert_<name>).
  const layerMeta = meta.layers as Record<string, { min: number; max: number; label: string }> | undefined;
  let layers: Record<string, DemLayer> | undefined;
  if (layerMeta) {
    layers = {};
    for (const [name, info] of Object.entries(layerMeta)) {
      const grid = buffers[`layer_grid_${name}`] as Float32Array | undefined;
      const vertexValues = buffers[`layer_vert_${name}`] as Float32Array | undefined;
      if (!grid || !vertexValues) continue;
      layers[name] = {
        grid: { z: grid, ...gridGeom },
        vertexValues,
        min: info.min,
        max: info.max,
        label: info.label,
      };
    }
  }

  return {
    success: true,
    vertices: (buffers.vertices as Float32Array) ?? new Float32Array(0),
    triangles: (buffers.indices as Uint32Array) ?? new Uint32Array(0),
    normals: buffers.normals as Float32Array | undefined,
    surfaceArea: meta.surface_area as number | undefined,
    numVertices: meta.num_vertices as number,
    numTriangles: meta.num_triangles as number,
    surfaceType: meta.surface_type as DemSurfaceType | undefined,
    groundSource: meta.ground_source as string | undefined,
    surfaceSource: meta.surface_source as string | undefined,
    warning: meta.warning as string | undefined,
    heightAboveGround: buffers.hag as Float32Array | undefined,
    grid: gridZ ? { z: gridZ, ...gridGeom } : undefined,
    layers,
    cacheId: meta.cache_id as string | undefined,
    pointCount: meta.point_count as number | undefined,
    rawMeta: meta,
  };
}

/** Generate a DEM from a flat cloud (inline points / source). Returns a
 * heightmap surface mesh + the regular grid (PHB1 binary frame). */
export async function generateDEM(
  request: DemGenerateRequest,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
): Promise<DemResult> {
  const { meta, buffers } = await fetchBinaryFrame('/api/dem', request, signal, 600000, onProgress, onRunId);
  return decodeDemFrame(meta, buffers);
}

/** Generate a DEM from a session's in-RAM survivors (ground-aware). When
 * `add_height_column`, also appends a height_above_ground scalar and rebuilds
 * the octree (cacheId in the result). */
export async function generateSessionDEM(
  sessionId: string,
  request: DemSessionRequest,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
): Promise<DemResult> {
  const { meta, buffers } = await fetchBinaryFrame(
    `/api/cloud/session/${sessionId}/dem`, request, signal, 600000, onProgress, onRunId);
  return decodeDemFrame(meta, buffers);
}

export interface DemRasterExportRequest {
  format: 'asc' | 'tif';
  grid_z: number[];         // row-major (ny*nx); voids encoded as `nodata`
  nx: number;
  ny: number;
  cell_size: number;
  origin: [number, number]; // true-world lower-left corner
  nodata?: number;
  crs_epsg?: number | null;
}

/** Write a DEM grid to ESRI ASCII (.asc) or GeoTIFF (.tif); returns the file
 * bytes (base64) for the renderer to save via the main-process fs bridge. */
export async function exportDemRaster(
  request: DemRasterExportRequest,
): Promise<{ success: boolean; format: string; data_base64: string }> {
  const baseUrl = getBackendUrl();
  const controller = new AbortController();
  const timeoutId = abortOnTimeout(controller, 120000, '/api/dem/export-raster');
  try {
    const response = await keepaliveFetch(`${baseUrl}/api/dem/export-raster`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(request),
      signal: controller.signal,
    }, { controller, timeoutId, timeoutMs: 120000, endpoint: '/api/dem/export-raster' });
    clearTimeout(timeoutId);
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }
    return await response.json();
  } catch (error) {
    clearTimeout(timeoutId);
    console.error('DEM raster export failed:', error);
    throw error;
  }
}

// ==================== GRIDDED LAD EXPORT API ====================
// Writes a computed LAD voxel grid as a multi-band GeoTIFF (one band per vertical
// level), a per-voxel CSV, AMAPVox .vox, or a plain-text summary carrying LAI.
// See /api/lad/export.
//
// COORDINATES ON THIS WIRE ARE WORLD-FRAME. LADResultEntry holds voxel centers in
// the STORED frame (world = stored + worldShift); the caller adds the shift back
// before building this request. Get that wrong and the raster georeferences
// hundreds of km from the scan.

export interface LADExportCell {
  center: [number, number, number];   // world
  size: [number, number, number];
  lad: number;
  leaf_area: number;
  gtheta: number;
  hit_count: number;
  beam_count?: number | null;
  relative_density_index?: number | null;
  mean_path_length?: number | null;
  lad_variance?: number | null;
  lad_std?: number | null;
  ci_valid?: boolean | null;
  leaf_area_ci_lower?: number | null;
  leaf_area_ci_upper?: number | null;
  // false => occluded. Written as NoData rather than 0 (see the backend's
  // "THE NODATA RULE"): counting occluded voxels as zeros biases LAD/LAI low.
  solved?: boolean;
  path_length_total?: number | null;
  under_sampled?: boolean | null;
  lad_filled?: boolean | null;
  // Leaf/wood split; null throughout when the source cloud had no wood/leaf
  // classification. Gated on `solved` by the writers exactly like lad/leaf_area,
  // so an occluded voxel never exports a confident wood zero either.
  wad?: number | null;
  wood_area?: number | null;
  pad?: number | null;
  wood_fraction?: number | null;
  wood_hit_count?: number | null;
  leaf_hit_count?: number | null;
  wood_gtheta?: number | null;
  lad_first?: number | null;
  lad_corrected?: number | null;
}

export interface LADExportRequest {
  format: 'tif' | 'csv' | 'vox' | 'txt';
  cells: LADExportCell[];
  nx: number;
  ny: number;
  nz: number;
  origin: [number, number, number];   // world lower-left-bottom corner
  cell_size: [number, number, number];
  // Which per-voxel variables to write as rasters — one FILE each, every file
  // carrying nz bands. Ignored by the text formats, which carry every field.
  variables?: string[];
  grid_rotation?: number;             // deg; non-zero => raster rejected
  terrain_follow?: boolean;           // snapped grid => raster rejected
  nodata?: number;
  crs_epsg?: number | null;
  // Write server-side into this directory instead of returning base64. Required
  // past the inline cap — a large grid can't survive base64 in a JSON string.
  dest_dir?: string | null;
}

export interface LADExportResponse {
  success: boolean;
  format: string;
  files: {
    name: string;
    // Exactly one of these is set: base64 for the inline path, path when the
    // backend wrote the file itself via dest_dir.
    data_base64: string | null;
    path: string | null;
    bytes: number;
  }[];
}

export async function exportLAD(request: LADExportRequest): Promise<LADExportResponse> {
  try {
    return await fetchJsonWithProgress<LADExportResponse>(
      '/api/lad/export?keepalive=1', request, undefined, SESSION_OP_IDLE_TIMEOUT_MS);
  } catch (error) {
    console.error('LAD export failed:', error);
    throw error;
  }
}

// ==================== TRAJECTORY PARSE API ====================
// Parse a binary trajectory file (SBET .sbet/.out) server-side into the canonical
// PoseStream wire shape. Binary parsing lives on the backend (it needs pyproj for
// the geographic->UTM projection); text trajectories are parsed in the renderer.
// `path` is a server-readable file path (same as the cloud-import endpoints).
export async function parseTrajectory(
  path: string,
  options?: { smrmsgPath?: string; targetPoses?: number }
): Promise<unknown> {
  const baseUrl = getBackendUrl();
  const controller = new AbortController();
  const timeoutId = abortOnTimeout(controller, 120000, '/api/trajectory/parse'); // 2 minutes

  try {
    const response = await keepaliveFetch(`${baseUrl}/api/trajectory/parse`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        path,
        smrmsg_path: options?.smrmsgPath,
        target_poses: options?.targetPoses,
      }),
      signal: controller.signal,
    }, { controller, timeoutId, timeoutMs: 120000, endpoint: '/api/trajectory/parse' });
    clearTimeout(timeoutId);
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }
    return await response.json();
  } catch (error) {
    clearTimeout(timeoutId);
    console.error('Trajectory parse failed:', error);
    throw error;
  }
}

// ==================== WOOD/LEAF SEGMENTATION API ====================

/**
 * Classify a point cloud into wood (1, trunk/branches) and leaf (2) points from
 * XYZ geometry alone (verticality + low-sphericity; non-ML). Send inline
 * `points` for flat clouds or a `source` descriptor for octree-backed clouds
 * (the backend re-reads the file at full resolution; labels align 1:1 with the
 * resolved point order). `wood_bias` is the wood-vs-leaf sensitivity (lower →
 * more wood); `reg_iters` the smoothing strength; `voxel_size` (>0) enables
 * downsample-classify-propagate for very large clouds.
 */
export interface WoodSegmentationRequest {
  points?: number[][];          // [[x, y, z], ...] — omit when `source` is set
  source?: BackendPointSource;  // octree-backed clouds read from disk
  // Aggregate: several pre-registered scans segmented TOGETHER. Read and
  // concatenated in order; `source_counts` in the response lets the caller
  // slice the labels back per scan. Takes precedence over points/source.
  sources?: BackendPointSource[];
  k_min?: number;
  k_max?: number;
  k_step?: number;
  wood_bias?: number;
  reg_k?: number;
  reg_iters?: number;
  min_speckle?: number;
  voxel_size?: number;
  // REFLECTANCE ASSIST: when the cloud carries a per-point reflectance/intensity
  // scalar, supplement the geometric score with it — auto-weighted per cloud by
  // how separable wood/leaf are in the reflectance (≈0 on low-contrast species,
  // so it never hurts). `reflectance` is the inline path (aligned 1:1 with
  // `points`); for `source`/`sources`/session clouds the backend re-reads it
  // (`scalar_slug` picks which session extra-dim). `reflectance_weight_max`
  // caps the blend (0 disables the assist).
  reflectance?: number[];
  scalar_slug?: string;
  reflectance_weight_max?: number;
  // METHOD: 'sota' (default) = segment-wise classifier — skeleton branch-segments
  // classified by cylinder-fit quality, recovering thin branches without flooding
  // leaves; 'connectivity' = geodesic-skeleton backbone recovery; 'geometric' =
  // original point-wise classifier. 'sota'/'connectivity' need the ground removed.
  // `backbone_support` (0 = auto) tunes connectivity's isolated-false-wood pruning.
  // 'ml' = a trained point-classification model (see listMlModels); none of
  // the geometric tuning fields apply, and `model_id` picks the model
  // (omitted = the bundled default).
  method?: WoodSegMethod;
  backbone_support?: number;
  model_id?: string;
  // Per-point ground/plant labels (1=ground) aligned 1:1 with `points`, from a
  // prior Ground Segmentation that kept the ground. Ground points are left out
  // of the classifier and come back labeled 0. Omitted ⇒ `ground_warning`.
  ground_class?: number[];
}

export type WoodSegMethod = 'ml' | 'sota' | 'connectivity' | 'geometric';

export interface WoodSegmentationResponse {
  success: boolean;
  labels: number[];   // 1=wood, 2=leaf, 0=ground; aligned to resolved point order
  num_wood: number;
  num_leaf: number;
  num_points: number;
  source_counts: number[];  // per-source point counts (aggregate); else []
  // Non-fatal advisories from the connectivity method (e.g. base looks like
  // un-removed ground). Surfaced as a warning toast; the result is still valid.
  warnings?: string[];
  // True when no ground labels came with the points (Ground Segmentation never
  // ran). A reminder, not a detection — the file may have arrived ground-free.
  ground_warning?: boolean;
  error?: string;
}

export async function segmentWood(
  request: WoodSegmentationRequest,
  signal?: AbortSignal
): Promise<WoodSegmentationResponse> {
  return postSegment<WoodSegmentationResponse>('/api/segment/wood', request, signal);
}

// ==================== PLANT ORGAN SEGMENTATION API ====================

/**
 * Plant organs from the bundled ML model (backend-api/ml/organs.py): per point
 * `organ` 1=soil, 2=stem, 3=leaf, and `leaflet` 0=not a leaflet, 1..N one id
 * per leaflet, numbered by height (lowest first). Send HIT points only.
 * `units` is what the coordinates are in; 'auto' reads it from the cloud's size
 * (more than 30 units across = millimeters) and the response says which.
 */
export type OrganUnits = 'auto' | 'm' | 'cm' | 'mm';

export interface OrganSegmentationRequest {
  points?: number[][];
  source?: BackendPointSource;
  units?: OrganUnits;
  model_id?: string;
}

export interface OrganSegmentationCounts {
  num_soil: number;
  num_stem: number;
  num_leaf: number;
  num_leaflets: number;
  units: 'm' | 'cm' | 'mm' | null;
  model_id: string | null;
  // e.g. the cloud is not plant-sized in the units it was read in.
  warnings: string[];
}

export interface OrganSegmentationResponse extends OrganSegmentationCounts {
  success: boolean;
  organ: number[];
  leaflet: number[];
  num_points: number;
  error?: string;
}

export async function segmentOrgans(
  request: OrganSegmentationRequest,
  signal?: AbortSignal,
): Promise<OrganSegmentationResponse> {
  return postSegment<OrganSegmentationResponse>('/api/segment/organs', request, signal, 600000);
}

// ==================== TREE INSTANCE SEGMENTATION API ====================

/**
 * Segment a multi-tree point cloud into per-point tree instance ids via TreeIso
 * (cut-pursuit graph method, CPU-only). Send inline `points` for flat clouds or
 * a `source` descriptor for octree-backed clouds (full resolution; labels align
 * 1:1 with the resolved point order). Labels are 0 = unassigned, 1..N = trees.
 * TreeIso expects ground-removed input — `ground_warning` flags a likely
 * un-removed ground surface. Optional `seed_points` ([[x,y,z], ...]) are trunk
 * seeds for human-in-the-loop: each seed yields exactly one tree.
 */
export interface TreeSegmentationRequest {
  points?: number[][];          // [[x, y, z], ...] — omit when `source` is set
  source?: BackendPointSource;  // octree-backed clouds read from disk
  seed_points?: number[][];     // [[x, y, z], ...] trunk seeds (HITL)
  ground_class?: number[];      // per-point ground/plant labels (1=ground) to exclude
  // Confirms an expensive run. When the workload is above the cost guideline the
  // backend returns a `cost_warning` (inline) / 409 `CostWarningError` (session)
  // instead of running; re-send with this true to proceed. Not a cap — purely a
  // "are you sure" step, so any workload can ultimately run.
  acknowledge_cost?: boolean;

  // TreeIso parameters (defaults match the backend / Xi & Hopkinson 2022).
  reg_strength1?: number;
  min_nn1?: number;
  decimate_res1?: number;
  reg_strength2?: number;
  min_nn2?: number;
  decimate_res2?: number;
  max_gap?: number;
  rel_height_length_ratio?: number;
  vertical_weight?: number;
  min_nn3?: number;
  score_candidate_thresh?: number;
  init_stem_rel_length_thresh?: number;
  max_outlier_gap?: number;

  // 'treeiso' (default, terrestrial scans) or 'chm' — canopy-height-model
  // watershed for airborne / closed canopy (backend-api/chm_trees.py). The
  // TreeIso fields above are ignored for 'chm', the chm_* ones for 'treeiso'.
  method?: TreeSegmentMethod;
  chm_cell?: number | null;      // meters; null/absent = chm_crown_scale / 12
  chm_min_height?: number;       // meters above ground
  chm_crown_scale?: number;      // meters; about the width of the smaller crowns
}

export type TreeSegmentMethod = 'treeiso' | 'chm';

export interface TreeSegmentationResponse {
  success: boolean;
  labels: number[];        // 0 = unassigned, 1..N = tree ids; aligned to input
  num_trees: number;
  num_points: number;
  ground_warning: boolean;
  // Set (with success=false and no error) when the run needs confirmation.
  // Re-send with `acknowledge_cost: true` to proceed.
  cost_warning?: TreeCostWarning;
  // Set on a SUCCESSFUL run when an instance holds several trunks, i.e. trees
  // were probably fused into one. The only signal that an otherwise plausible
  // tree count is wrong — surface it, don't swallow it.
  fusion_warning?: string | null;
  error?: string;
}

export async function segmentTrees(
  request: TreeSegmentationRequest,
  signal?: AbortSignal
): Promise<TreeSegmentationResponse> {
  return postSegment<TreeSegmentationResponse>('/api/segment/trees', request, signal);
}

// ==================== HELIOS TRIANGULATION API ====================

export interface HeliosScanEntry {
  // Point-data source priority (backend resolves session → file → points):
  //   session_id — a session-backed (octree) cloud; the backend triangulates its
  //     in-RAM surviving HIT points (deletions honored, misses excluded). This is
  //     the source of truth after any edit (crop/erase/backfill/segment), so the
  //     file is never re-read, and file_path is NOT sent alongside it — a stale
  //     session must fail loudly, not silently fall back to the pre-edit file.
  session_id?: string | null;
  file_path?: string;       // Path to scan file on disk (cloud that never had a session)
  ascii_format?: string | null;  // Column format e.g. "x y z timestamp" (auto-detected if omitted/null)
  points?: number[][];      // [[x, y, z], ...] flat in-RAM cloud (no session, no file)
  colors?: number[][];      // [[r, g, b], ...] point colors (0-1 range)
  origin: number[];         // [x, y, z] scanner position
  // Per-scan acquisition geometry from the scan's own ScanParameters. Helios
  // triangulates each scan in its scanner-angular (theta, phi) grid, so these
  // describe how it was actually sampled. Omit to let the backend fall back to
  // request-level angles and a count-based grid estimate.
  n_theta?: number;         // Zenith samples (Ntheta)
  n_phi?: number;           // Azimuth samples (Nphi)
  theta_min?: number;       // Zenith angle min (degrees)
  theta_max?: number;       // Zenith angle max (degrees)
  phi_min?: number;         // Azimuth angle min (degrees)
  phi_max?: number;         // Azimuth angle max (degrees)
}

// An explicit triangulation grid derived from a voxel box in the viewer:
// center/size are the box's world transform; nx/ny/nz its cell subdivisions.
export interface HeliosGrid {
  center: [number, number, number];
  size: [number, number, number];
  nx: number;
  ny: number;
  nz: number;
  // Azimuthal rotation about +z, in degrees. Optional — omitted for
  // axis-aligned grids. Carried so a rotated grid round-trips into the
  // Helios XML's <rotation> tag on scan export.
  rotation?: number;
  // Per-(x,y)-column z offsets for a terrain-following ("snapped") grid,
  // row-major [j*nx + i], length nx*ny. When present these are authoritative —
  // the backend uses them verbatim (no DEM re-sampling). `kept_columns` marks
  // columns inside the DEM footprint (false = dropped). Both come from
  // /api/lad/snap-grid via the grid mesh's gridGroundSnap.
  column_offsets?: number[];
  kept_columns?: boolean[];
}

export interface HeliosTriangulationRequest {
  scans: HeliosScanEntry[];
  lmax: number;              // Maximum triangle edge length
  max_aspect_ratio: number;  // Maximum triangle aspect ratio (default 4.0)
  // Request-level angular fallbacks for scans that don't carry their own.
  theta_min: number;         // Zenith angle min (degrees, default 30)
  theta_max: number;         // Zenith angle max (degrees, default 130)
  phi_min: number;           // Azimuth angle min (degrees, default 0)
  phi_max: number;           // Azimuth angle max (degrees, default 360)
  // Explicit grid from a voxel box. When omitted, the backend auto-creates a
  // single-cell grid over all points and sets grid_warning on the response.
  grid?: HeliosGrid;
  // Snapped-grid only: `grid` is the flat envelope Helios crops/triangulates
  // within; `bin_grid` is the actual SNAPPED grid (with column_offsets) the backend
  // bins triangles into so it can drop the ground-below / canopy-above triangles the
  // flat crop admits. Omitted for non-snapped grids (binned against `grid`).
  bin_grid?: HeliosGrid;
  // The source cloud's worldShift: Helios (float32) triangulates relative to it,
  // and the returned vertices are relative to `vertexOrigin`, which then equals it.
  frame_origin?: [number, number, number];
}

// Auto-estimate fields as returned by the backend.
export interface HeliosFilterEstimateDTO {
  lmax: number | null;
  eta: number;
  label: string;
  sep_ratio?: number | null;
  sep_label?: string;
  merged: boolean;
  merged_message?: string | null;
}

export interface HeliosTriangulationDiagnostics {
  candidates: number;          // pre-filter triangle count
  kept: number;                // survivors (=== num_triangles)
  dropped_lmax: number;        // dropped: an edge exceeded Lmax
  dropped_aspect: number;      // dropped: aspect-ratio / separation-ratio limit
  dropped_degenerate: number;  // dropped: degenerate (NaN) area
}

// Decoded Helios triangulation result. The big arrays arrive as zero-copy
// typed-array views over the PHB1 binary frame (no .flat()/JSON.parse).
export interface HeliosTriangulationResult {
  success: boolean;
  error?: string;
  vertices: Float32Array;          // flat xyz (numVertices*3), relative to vertexOrigin
  vertexOrigin: [number, number, number]; // world = vertex + vertexOrigin (float64)
  triangles: Uint32Array;          // flat indices (numTriangles*3)
  triangleScanIds?: Uint32Array;   // source scan per triangle
  triangleCellIds?: Uint32Array;   // grid cell per triangle (0xffffffff = outside)
  numTriangles: number;
  numVertices: number;
  surfaceArea?: number;
  // Interactive-filter support — see lib/triangleFilter.ts.
  capLmax: number;
  capAspect: number;
  candidateCount: number;
  estimate?: HeliosFilterEstimateDTO | null;
  diagnostics?: HeliosTriangulationDiagnostics;
  gridWarning?: boolean;
  gridMessage?: string | null;
}

/**
 * Send Helios triangulation request to the backend (PyHelios spherical hull
 * triangulation). The response is a PHB1 binary frame decoded to typed arrays.
 */
export async function heliosTriangulate(
  request: HeliosTriangulationRequest,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
): Promise<HeliosTriangulationResult> {
  const { meta, buffers } = await fetchBinaryFrame('/api/triangulate/helios', request, signal, 600000, onProgress, onRunId);
  if (!meta.success) {
    return {
      success: false,
      error: (meta.error as string) ?? 'Triangulation failed',
      vertices: new Float32Array(0),
      vertexOrigin: [0, 0, 0],
      triangles: new Uint32Array(0),
      numTriangles: 0,
      numVertices: 0,
      capLmax: 0,
      capAspect: 0,
      candidateCount: 0,
      diagnostics: meta.diagnostics as HeliosTriangulationDiagnostics | undefined,
      gridWarning: meta.grid_warning as boolean | undefined,
      gridMessage: meta.grid_message as string | null | undefined,
    };
  }
  return {
    success: true,
    vertices: (buffers.vertices as Float32Array) ?? new Float32Array(0),
    vertexOrigin: (meta.vertex_origin as [number, number, number] | undefined) ?? [0, 0, 0],
    triangles: (buffers.triangles as Uint32Array) ?? new Uint32Array(0),
    triangleScanIds: buffers.triangle_scan_ids as Uint32Array | undefined,
    triangleCellIds: buffers.triangle_cell_ids as Uint32Array | undefined,
    numTriangles: meta.num_triangles as number,
    numVertices: meta.num_vertices as number,
    surfaceArea: meta.surface_area as number | undefined,
    capLmax: meta.cap_lmax as number,
    capAspect: meta.cap_aspect as number,
    candidateCount: meta.candidate_count as number,
    estimate: meta.estimate as HeliosFilterEstimateDTO | null | undefined,
    diagnostics: meta.diagnostics as HeliosTriangulationDiagnostics | undefined,
    gridWarning: meta.grid_warning as boolean | undefined,
    gridMessage: meta.grid_message as string | null | undefined,
  };
}

// Lmax is no longer suggested by a separate (slow) backend endpoint: the
// triangulation now returns every candidate triangle plus per-triangle metrics,
// so the auto-estimate (Otsu separability + merged-cloud guard) runs instantly
// once during the main triangulation run and returned in `estimate`.

// ==================== LEAF AREA DENSITY (LAD) API ====================
// Per-voxel leaf area density (m²/m³). The triangulation (Lmax/aspect) only
// supplies the G-function; Helios traces beam paths through the voxel grid and
// inverts Beer's law per voxel. The grid is REQUIRED (unlike triangulation).

// A scan for LAD: same as HeliosScanEntry plus the return type (single- vs
// multi-return changes the backend weighting algorithm).
export interface LADScanEntry extends HeliosScanEntry {
  label?: string;                // names the scan in warnings, errors and the log
  return_type?: 'single' | 'multi';
  beam_exit_diameter?: number;   // meters (multi-return only)
  beam_divergence?: number;      // milliradians (multi-return only)
  // Point-data source for LAD (see backend HeliosScanEntry). A session-backed
  // cloud passes session_id (the backend dumps its surviving in-RAM points +
  // any multi-return columns). A flat in-RAM cloud (e.g. a synthetic
  // full-waveform scan) passes points plus, for multi-return, the aligned
  // per-pulse columns in scalar_columns (timestamp/target_index/target_count).
  session_id?: string | null;
  scalar_columns?: Record<string, number[]>;
  // Moving-platform trajectory (backend `PoseStream` wire shape). When present
  // this scan is a moving-platform acquisition: the backend reconstructs a
  // per-beam emission origin for every return by joining its timestamp to this
  // trajectory and runs the beam-based (Gtheta) inversion (no triangulation).
  // `origin` is then only a fallback anchor. Build it via poseStreamToWire().
  trajectory?: unknown;
}

// A DEM elevation raster sent to terrain-following LAD. Mirrors the backend
// DemRaster model. `grid_z` is row-major (row 0 = min y), `origin` is the world
// lower-left corner [minx, miny], and voids are encoded as `nodata` (JSON can't
// carry NaN). Built from a DEM MeshEntry's demGrid (origin shifted to world).
export interface LADDemRaster {
  grid_z: number[];
  nx: number;
  ny: number;
  cell: number;
  origin: [number, number];
  nodata?: number;
}

// "Snap to ground": ask the backend to sample a DEM under each voxel column so
// the grid can be displaced to follow the terrain. The returned offsets are
// rendered in the viewport AND fed back to LAD verbatim (single source of truth).
export interface SnapGridRequest {
  grid: HeliosGrid;
  dem: LADDemRaster;
  safety_fraction: number;
}

export interface SnapGridResponse {
  column_offsets: number[];  // row-major [j*nx + i], len nx*ny, world-z meters
  kept_columns: boolean[];   // false = column outside the DEM footprint (dropped)
  dropped_columns: number;
}

export async function snapGridToGround(
  request: SnapGridRequest,
): Promise<SnapGridResponse> {
  const baseUrl = getBackendUrl();
  const response = await fetch(`${baseUrl}/api/lad/snap-grid`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(request),
  });
  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
  }
  return await response.json();
}

// ---- Direct G(theta) / leaf-angle-distribution override -------------------
// The third triangulation source (alongside "run a new triangulation" and
// "reuse a triangulation"): specify the leaf-angle distribution / G(theta)
// directly, either constant across the grid or as a vertical profile (per
// z-level), with G(theta) given as a constant value, derived from a de Wit
// classical distribution, or derived from Beta (Goel-Strebel) parameters.
export type DeWitDistribution =
  | 'spherical' | 'planophile' | 'erectophile'
  | 'plagiophile' | 'extremophile' | 'uniform';

export interface GThetaValueSpec {
  kind: 'constant' | 'dewit' | 'beta';
  value?: number;               // kind='constant', in (0,1]
  dewit?: DeWitDistribution;    // kind='dewit'
  beta_mu?: number;             // kind='beta' (toward-horizontal weight)
  beta_nu?: number;             // kind='beta' (toward-vertical weight)
}

export interface GThetaOverrideSpec {
  spatial: 'constant' | 'profile';
  spec?: GThetaValueSpec;          // spatial='constant'
  profile?: GThetaValueSpec[];     // spatial='profile', length === grid.nz (z0 = lowest)
}

export interface LADRequest {
  scans: LADScanEntry[];
  grid: HeliosGrid;              // REQUIRED — the LAD voxel grid
  lmax: number;                 // max triangle edge length (G-function)
  max_aspect_ratio: number;     // max triangle aspect ratio
  // Set when the mesh is too large for the app to hold (see checkLADMeshSize): the
  // backend triangulates inside the run, as "New triangulation" does, and keeps
  // triangles within these limits instead of the two above. No `lmax` = estimate it.
  new_triangulation?: { lmax?: number; max_aspect_ratio: number };
  min_voxel_hits: number;       // min ray hits for a voxel to be solved
  // Occlusion screening: a voxel probed by less than this much TOTAL beam path
  // (meters) is reported as occluded rather than measured. Omit to let the
  // backend resolve it from the grid as 100x the mean voxel side length
  // (Soma, Pimont & Dupuy 2021) — a fixed value is not portable across
  // voxel resolutions.
  occlusion_threshold_m?: number;
  // Estimate occluded voxels from the reliable ones by LAD-kriging.
  fill_occluded?: boolean;
  // Characteristic vegetation element width (m), e.g. broadleaf ≈ 0.05, conifer
  // ≈ 0.002. Drives the Pimont et al. (2018) per-voxel sampling uncertainty.
  element_width?: number;
  // Request-level angular fallbacks (degrees) for scans lacking their own.
  theta_min: number;
  theta_max: number;
  phi_min: number;
  phi_max: number;
  // Mean leaf-projection coefficient G(theta), in (0, 1] (0.5 = spherical).
  // Required only for moving-platform scans, whose pulses can't be triangulated
  // to derive G(theta) per cell. Ignored for static scans.
  gtheta?: number;
  // Direct G(theta) override (the third triangulation source). When set, it
  // selects the supplied-G(theta) inversion path and wins over `gtheta`.
  gtheta_spec?: GThetaOverrideSpec;
  // How a triangulated G(θ) is estimated from the mesh (backend default "liad").
  gtheta_estimator?: 'liad' | 'own_beam' | 'fit';
  // Terrain following: when true (with a DEM), each voxel column rides the DEM
  // surface. `safety_fraction` is the clearance between the surface and the lowest
  // cell, as a fraction of one cell's height. `dem` is required when enabled.
  terrain_follow?: boolean;
  safety_fraction?: number;
  dem?: LADDemRaster;
  // Which column drives the leaf/wood split. Omitted: `wood_class` when the cloud
  // carries it. `slug: null` turns the split off.
  wood_split?: LADWoodSplit;
  // Multi-return bias correction (backend lad_multireturn.py). Needs `dem` (the
  // ground that ground-backed pulses meet), used for this without terrain_follow.
  multireturn_correction?: boolean;
}

/** What the multi-return correction measured and applied, or why it refused.
 *  `applied` false => only `reason` (and maybe the diagnostics) are set. */
export interface LADMultireturnCorrection {
  applied: boolean;
  reason?: string | null;
  kappa?: number | null;
  kappa_rel_halfwidth?: number | null;   // 95% block-jackknife half-width, relative
  kappa_voxels?: number;
  kappa_blocks?: number;
  pulses_entering_grid?: number;
  closed_pulse_share?: number | null;    // ground-backed share of pulses through the grid
  background_echo_share?: number | null;
  return_cap_share?: number | null;
  detection_floor?: number | null;       // weakest recorded echo, share of a clear one
  detection_floor_checked?: boolean;
  uncertainty_total?: [number, number];  // simulated, against an exact single ray
  uncertainty_layer?: number;
  total_leaf_area_corrected?: number;
  total_leaf_area_uncorrected_same_voxels?: number;
  corrected_voxels?: number;
  leaf_area_unresolved_by_first_returns?: number;
  notes?: string[];
}

/** A leaf/wood classification column for LAD and which of its values are wood
 * and which leaf (every other value counts as unclassified). `wood_class` needs
 * no values — it already uses 1 = wood, 2 = leaf. */
export interface LADWoodSplit {
  slug: string | null;
  wood_values?: number[];
  leaf_values?: number[];
}

export interface LADVoxelResult {
  index: number;
  center: [number, number, number];
  size: [number, number, number];
  leaf_area: number;   // m²
  lad: number;         // m²/m³
  gtheta: number;      // G(theta)
  hit_count: number;
  // LIAD estimator: triangles behind this voxel's own leaf-angle histogram (0 = its
  // G(θ) comes from its layer's distribution alone).
  gtheta_mesh_triangles?: number | null;
  // With a leaf/wood split: the leaf G(θ) the leaf LAD was divided by (`gtheta` is the
  // wood-blended coefficient the inversion used).
  leaf_gtheta?: number | null;
  // Pimont et al. (2018) per-voxel sampling uncertainty. null/absent when
  // undefined for the cell (unsolved voxel, or outside the validity range).
  beam_count?: number | null;
  relative_density_index?: number | null;
  mean_path_length?: number | null;
  lad_variance?: number | null;       // (1/m)²
  lad_std?: number | null;            // sqrt(lad_variance)
  ci_valid?: boolean | null;
  leaf_area_ci_lower?: number | null; // m² (only when ci_valid)
  leaf_area_ci_upper?: number | null; // m² (only when ci_valid)
  // Whether Beer's law solved for this voxel. Unsolved (occluded) cells have
  // their NaN squashed to 0 for JSON, so this is the only way to tell them from
  // genuinely empty air. null/absent on results predating the flag.
  lad_solved?: boolean | null;
  // Total probed beam path through the voxel (m), and the occlusion verdict
  // derived from it. `under_sampled` is the flag that actually fires —
  // `lad_solved` is nearly always true even for a beam-starved voxel.
  path_length_total?: number | null;
  under_sampled?: boolean | null;
  // True => `lad` is an interpolation over neighbors, not a measurement.
  lad_filled?: boolean | null;
  // ---- Leaf / wood split -------------------------------------------------
  // Present only when the cloud carried a wood/leaf classification; null or
  // absent otherwise, so "unclassified" is distinguishable from "no wood here".
  // When present, `lad`/`leaf_area` above are the LEAF-only part.
  //
  // Units differ by design and both mean "area that intercepts light": `lad` is
  // one-sided leaf area per m³, `wad` is TOTAL woody surface area per m³. So
  // pad === lad + wad, and LAI + WAI = PAI.
  wad?: number | null;            // m²/m³, total woody surface area
  wood_area?: number | null;      // m² within the voxel
  pad?: number | null;            // lad + wad
  // Wood share of this voxel's classified interceptions — the quantity the
  // split is made on. Misses and unclassified points are in neither class.
  wood_fraction?: number | null;
  wood_hit_count?: number | null;
  leaf_hit_count?: number | null;
  wood_gtheta?: number | null;    // pooled per cloud, not per voxel
  // Multi-return correction; null where not requested, refused, or first returns
  // cannot resolve the voxel.
  lad_first?: number | null;
  lad_corrected?: number | null;
}

export interface LADResponse {
  success: boolean;
  cells: LADVoxelResult[];
  nx: number;
  ny: number;
  nz: number;
  grid_center: number[];
  grid_size: number[];
  // Azimuthal rotation of the grid box about +z (degrees). Non-zero for a
  // rotated voxel grid; the renderer orients each result voxel cube by it so the
  // LAD grid aligns with the original (rotated) grid mesh. Omitted/0 = axis-aligned.
  grid_rotation?: number;
  // The mesh built inside the run, when `new_triangulation` asked for one.
  new_triangulation?: {
    lmax: number;
    lmax_estimated: boolean;
    max_aspect_ratio: number;
    triangles: number;         // kept within the limits
    candidates: number;
  } | null;
  bounds: number[][];          // [[lo...], [hi...]]
  is_multi_return: boolean;
  return_mode: string;         // "single" | "multi"
  total_leaf_area: number;      // measured voxels only; excludes filled ones
  occlusion_threshold_m?: number | null;   // the threshold actually applied (m)
  under_sampled_count?: number;
  filled_count?: number;
  occluded_by_layer?: number[];            // index 0 = lowest z-level
  filled_leaf_area?: number;               // interpolated area, reported apart
  fill_method_used?: string | null;        // 'kriging' | 'layer_mean' | 'none'
  method_used: string;
  // Group-scale LAD confidence interval (Pimont et al. 2018, Eq. 39) over solved
  // voxels — the recommended aggregate. group_ci_valid=false => not reported.
  group_ci_valid?: boolean | null;
  group_lad_mean?: number | null;       // m²/m³
  group_lad_ci_lower?: number | null;   // m²/m³
  group_lad_ci_upper?: number | null;   // m²/m³
  confidence_level?: number | null;     // e.g. 0.95
  element_width?: number | null;        // width used (m)
  // Resolved G(theta) per z-level when a vertical-profile override was used
  // (index 0 = lowest band). null/absent otherwise.
  gtheta_profile?: number[] | null;
  // Which G(θ) the run used ('liad' | 'own_beam' | 'fit' | 'supplied') and, for a
  // mesh-derived estimate, its per-layer leaf-angle summary.
  gtheta_estimator?: string;
  gtheta_estimate?: {
    method: string;
    voxels_with_returns: number;
    layers: { layer: number; kept_triangles: number; source: string; at_bound: boolean;
              mean_inclination_deg?: number | null }[];
    [key: string]: unknown;
  } | null;
  // Terrain following: when true the voxel columns ride the DEM, so the grid is
  // NOT a regular lattice and cannot be written as a raster. dropped_columns
  // counts (x,y) columns whose footprint fell outside the DEM and were excluded.
  terrain_follow?: boolean;
  dropped_columns?: number;
  // EPSG shared by every source scan, else null. Drives raster georeferencing.
  crs_epsg?: number | null;
  // ---- Leaf / wood split ---------------------------------------------------
  // false => the cloud carried no wood/leaf classification and every wood field
  // is null. Run Segment Wood / Leaf first to populate them.
  has_wood_classification?: boolean;
  // Total woody surface area over MEASURED voxels only (never under-sampled,
  // never filled) — the same rule total_leaf_area follows.
  total_wood_area?: number | null;
  // The wood projection coefficient applied, and where it came from:
  // 'mesh' (measured from the branch axis the triangulation supplies) or
  // 'default' (the randomly-oriented-cylinder assumption — no mesh, or no
  // confident axis). wood_axis_triangles is the evidence behind a 'mesh' value.
  wood_gtheta?: number | null;
  wood_gtheta_source?: string | null;
  wood_axis_triangles?: number | null;
  // What the inversion inferred from target_count for pulses whose returns are
  // no longer in the cloud (a crop to the grid). hidden_after were placed beyond
  // the grid and counted as transmitted; hidden_ambiguous could not be placed
  // (the cloud was cropped INSIDE the grid). null when the native library
  // predates the tally.
  cropped_returns?: {
    beams_with_hidden_returns: number;
    hidden_before: number;
    hidden_after: number;
    hidden_ambiguous: number;
    beams_ambiguous: number;
    standins_ignored: number;
  } | null;
  // Present when the request asked for multireturn_correction.
  multireturn_correction?: LADMultireturnCorrection | null;
  warnings: string[];
  error?: string;
}

/**
 * Compute per-voxel leaf area density via the PyHelios LiDAR plugin.
 * Mirrors heliosTriangulate: long timeout, and the StreamingResponse body is
 * leading PHP1 progress markers (reported via `onProgress`) followed by the JSON
 * result. See fetchJsonWithProgress.
 */
/**
 * A LAD result from the backend's column frame (`_lad_cells_frame`): `meta` is
 * every response field but `cells`, and each per-voxel field is one float64
 * column. JSON cost 576 B per voxel and is decoded into ONE string before
 * parsing, so a grid past ~0.93 M voxels failed after the whole inversion had
 * finished. The records rebuilt here are the ones JSON gave: NaN is null, a
 * "bool" column is true/false, a "vec3" column is [x, y, z], and a field with a
 * `.present` mask is left off the records it was missing from.
 */
export function ladResponseFromFrame(frame: BinaryFrame): LADResponse {
  const { cell_columns, cell_count, ...rest } = frame.meta as Record<string, unknown> & {
    cell_columns?: Array<{ name: string; kind: 'number' | 'bool' | 'vec3' }>;
    cell_count?: number;
  };
  const n = cell_count ?? 0;
  const cells: Record<string, unknown>[] = new Array(n);
  for (let i = 0; i < n; i++) cells[i] = {};
  // Column by column, so every record gains its fields in the same order and
  // they share one hidden class.
  for (const { name, kind } of cell_columns ?? []) {
    const data = frame.buffers[`cells.${name}`];
    const present = frame.buffers[`cells.${name}.present`];
    if (!data) throw new Error(`LAD result frame is missing column "${name}"`);
    for (let i = 0; i < n; i++) {
      if (present && !present[i]) continue;
      if (kind === 'vec3') {
        cells[i][name] = [data[3 * i], data[3 * i + 1], data[3 * i + 2]];
      } else {
        const x = data[i];
        cells[i][name] = Number.isNaN(x) ? null : kind === 'bool' ? x !== 0 : x;
      }
    }
  }
  return { ...rest, cells } as unknown as LADResponse;
}

/** Whether a new triangulation of a LAD request's scans is too large to hold in the app,
 *  by the returns inside its grid. */
export function checkLADMeshSize(
  request: LADRequest,
  signal?: AbortSignal,
): Promise<{ returns: number; limit: number; too_large: boolean }> {
  return postSegment('/api/lad/mesh-size', { scans: request.scans, grid: request.grid }, signal);
}

export async function computeLAD(
  request: LADRequest,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
  // When reusing a previously-run triangulation, the indexed mesh + per-triangle
  // scan ids to inject. The request is then sent as a PHB1 binary frame (request
  // fields in the header, mesh as raw buffers) so a 1M+ triangle mesh rides back
  // compactly and the backend injects it instead of re-triangulating.
  reuseMesh?: { vertices: Float32Array; indices: Uint32Array; scanIds: Int32Array } | null,
): Promise<LADResponse> {
  console.log('LAD compute - scans:', request.scans.length,
    'grid:', `${request.grid.nx}×${request.grid.ny}×${request.grid.nz}`,
    reuseMesh ? `(reuse ${reuseMesh.indices.length / 3} tris)` : '');
  try {
    // The PHB1 frame format carries f32/u32 buffers; scan ids are non-negative
    // small ints, so send them as u32 (the backend reads them back as int32).
    const body = reuseMesh
      ? encodeBinaryFrame(request as unknown as Record<string, unknown>, [
        { name: 'mesh_vertices', data: reuseMesh.vertices },
        { name: 'mesh_indices', data: reuseMesh.indices },
        { name: 'mesh_scan_ids', data: new Uint32Array(reuseMesh.scanIds.buffer, reuseMesh.scanIds.byteOffset, reuseMesh.scanIds.length) },
      ])
      : undefined;
    // The result comes back as per-voxel columns, not JSON (see ladResponseFromFrame).
    const frame = await fetchBinaryFrame(
      '/api/lad/compute?voxel_columns=1', request, signal, 600000, onProgress, onRunId, body);
    return ladResponseFromFrame(frame);
  } catch (error) {
    console.error('LAD computation failed:', error);
    throw error;
  }
}

// ==================== TRIANGULATION SPACING CHECK ====================

// Verdict from /api/triangulate/check-spacing — an opt-in cross-check of the
// auto-estimated Lmax against the actual in-grid point spacing. Offered as a
// button when the Otsu indicators (separation confidence / mode separation)
// aren't both High, because that's when the edge-based estimate can silently
// overshoot on a sparsely-sampled surface (bridging across the gaps), which
// corrupts the leaf normals and G(theta). Potentially expensive (a KD-tree over
// up to tens of millions of points), hence opt-in rather than automatic.
export interface SpacingCheckResult {
  success: boolean;
  medianSpacing?: number;    // median NN distance (m) of in-grid points
  lmax: number;              // the Lmax this verdict was checked against
  ratio?: number;            // lmax / medianSpacing
  nPoints: number;           // in-grid points the spacing was measured on
  likelyBridging: boolean;   // true when ratio is large enough to suspect bridging
  message?: string;
  error?: string;
}

/**
 * Cross-check a triangulation's Lmax against the real point spacing inside the
 * grid. Reuses the HeliosTriangulationRequest so the caller passes the exact
 * scans + grid + lmax it triangulated with. The backend streams keepalive
 * whitespace during the (possibly long) KD-tree pass; response.json() tolerates
 * the leading whitespace.
 */
export async function checkTriangulationSpacing(
  request: HeliosTriangulationRequest,
  signal?: AbortSignal,
): Promise<SpacingCheckResult> {
  const baseUrl = getBackendUrl();
  const response = await fetch(`${baseUrl}/api/triangulate/check-spacing`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(request),
    signal,
  });
  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
  }
  const r = await response.json();
  return {
    success: r.success,
    medianSpacing: r.median_spacing ?? undefined,
    lmax: r.lmax,
    ratio: r.ratio ?? undefined,
    nPoints: r.n_points ?? 0,
    likelyBridging: !!r.likely_bridging,
    message: r.message ?? undefined,
    error: r.error ?? undefined,
  };
}

// ==================== SKELETON EXTRACTION API (BFS Graph-Based Algorithm) ====================
// Based on Li et al. 2017 "An Automatic Tree Skeleton Extracting Method"

export type DominantAxis = 'x' | 'y' | 'z';

export interface SkeletonRequest {
  points?: number[][];  // [[x, y, z], ...] — omit when `source` is set
  source?: BackendPointSource;  // octree-backed clouds read from disk

  // Pre-processing options
  remove_outliers?: boolean;  // Statistical outlier removal (default: true)
  outlier_nb_neighbors?: number;  // Neighbors for outlier detection (default: 20)
  outlier_std_ratio?: number;  // Std deviation threshold (default: 2.0)

  // Graph building parameters (BFS algorithm)
  search_radius?: number;  // Radius for KD-tree neighbor search (default: 0.05)
  max_neighbors?: number;  // Maximum neighbors per point (default: 20)

  // Root detection
  root_threshold?: number;  // Height threshold for root set selection (default: 0.02)

  // Quantization parameters
  quantization_levels?: number;  // Number of quantization intervals (default: 60)
  use_nonlinear_quantization?: boolean;  // Use sqrt scaling (default: true)

  // Filtering parameters
  threshold_filter?: number;  // Minimum points per block (default: 30)
  use_proportion_filter?: boolean;  // Use parent/child ratio filter (default: true)
  proportion_threshold?: number;  // Min ratio of child to parent block (default: 0.1)

  // Smoothing
  smooth_skeleton?: boolean;  // Apply Laplace smoothing (default: true)
  smoothing_iterations?: number;  // Number of smoothing passes (default: 2)

  // Legacy parameters (for API compatibility)
  dominant_axis?: DominantAxis;  // Not used in BFS algorithm
}

export interface SkeletonBlock {
  block_id: number;
  center: number[];  // [x, y, z] centroid (skeleton node)
  quantized_level: number;  // BFS level after quantization
  num_points: number;  // Number of points in block
  parent_block_id?: number;  // Parent block ID
  child_block_ids?: number[];  // Child block IDs
}

export interface SkeletonResponse {
  success: boolean;
  // Skeleton data - ordered from root to tips
  skeleton_points: number[][];  // [[x, y, z], ...] skeleton nodes
  skeleton_edges?: number[][];  // [[from_idx, to_idx], ...] connections
  branch_orders?: number[];  // Branch order (Strahler number) for each node
  // Metrics
  total_length: number | null;  // Total skeleton length
  num_nodes: number;  // Number of skeleton nodes
  num_edges?: number;  // Number of skeleton edges
  num_branches?: number;  // Number of branch points (nodes with >2 connections)
  max_branch_order?: number;  // Maximum branch order in the skeleton
  // Block info (optional detailed output)
  blocks?: SkeletonBlock[];
  // Processing info
  points_before_filtering: number | null;
  points_after_filtering: number | null;
  num_blocks_before_filter?: number;
  num_blocks_after_filter?: number;
  // Legacy fields for API compatibility
  dominant_axis: string;
  slice_thickness?: number;
  num_slices?: number;  // Alias for num_nodes
  diameters?: number[] | null;
  error?: string;
}

/**
 * Extract skeleton from a stem point cloud
 */
export async function extractSkeleton(
  request: SkeletonRequest,
  signal?: AbortSignal
): Promise<SkeletonResponse> {
  return postSegment<SkeletonResponse>('/api/skeleton/extract', request, signal);
}

// ==================== PLANT MODEL GENERATION API ====================
// Uses pyhelios3d PlantArchitecture to generate procedural plant models

/** A Beta leaf-inclination distribution generated plants are steered toward as
 * they grow (backend LeafInclinationSpec). Helios's convention: `beta_nu` pulls
 * toward vertical, `beta_mu` toward horizontal, mean inclination
 * 90 * nu / (mu + nu) deg. See DE_WIT_BETA for the named presets. */
export interface LeafInclinationSpec {
  beta_mu: number;
  beta_nu: number;
}

export interface PlantGenerationRequest {
  plant_type: string;  // Plant model name from library (e.g., 'bean', 'maize', 'tomato')
  age: number;  // Age in days
  position_x?: number;
  position_y?: number;
  position_z?: number;
  // Advanced parameters (optional)
  random_seed?: number;  // Random seed for reproducibility
  // Steer leaf inclination toward a Beta distribution; absent = the model's own.
  leaf_inclination?: LeafInclinationSpec;
}

export interface PlantCanopyRequest {
  plant_type: string;  // Plant model name from library
  age: number;         // Age of all plants in days
  center_x?: number;   // Canopy center (meters)
  center_y?: number;
  center_z?: number;
  spacing_x?: number;  // Spacing between plants in x (meters)
  spacing_y?: number;  // Spacing between plants in y (meters)
  count_x?: number;    // Plants in x
  count_y?: number;    // Plants in y
  germination_rate?: number;  // Probability (0-1) each grid position is filled
  // Advanced parameters (optional)
  random_seed?: number;  // Random seed for reproducibility
  // Steer leaf inclination toward a Beta distribution; absent = the model's own.
  leaf_inclination?: LeafInclinationSpec;
}

export interface PlantMaterial {
  name: string;
  color?: number[];  // [r, g, b] ambient/diffuse color (0-1 range)
  texture_name?: string;  // Name of texture in textures dict
  has_alpha: boolean;  // Whether texture has alpha transparency
}

export interface PlantMaterialGroup {
  material_name: string;
  triangle_indices: number[];  // Indices into the main indices array
}

export interface PlantGenerationResponse {
  success: boolean;
  vertices: number[][];  // [[x, y, z], ...]
  indices: number[][];   // [[v0, v1, v2], ...] triangle indices
  normals?: number[][];  // [[nx, ny, nz], ...]
  colors?: number[][];   // [[r, g, b], ...] vertex colors (0-1 range)
  // Texture support (OBJ export)
  uv_coordinates?: number[][];  // [[u, v], ...] per vertex
  materials?: PlantMaterial[];  // Material definitions
  material_groups?: PlantMaterialGroup[];  // Triangle-to-material mapping
  textures?: Record<string, string>;  // {texture_name: base64_png_data}
  vertex_count: number;
  triangle_count: number;
  plant_type: string;
  age: number;
  height?: number;
  available_models?: string[];
  helios_xml?: string;   // Plant structure XML for Helios simulation
  error?: string;
  // Retained session for age stepping (single-plant streaming builds)
  session_id?: string;
  // Canopy support (echoed back from /api/plant/canopy/generate)
  plant_count?: number;  // Total plants actually built (after germination)
  count_x?: number;      // Grid columns requested
  count_y?: number;      // Grid rows requested
  spacing_x?: number;    // Spacing used in x (meters)
  spacing_y?: number;    // Spacing used in y (meters)
}

/**
 * Get list of available plant models from pyhelios library
 */
export async function getAvailablePlantModels(): Promise<{ success: boolean; models: string[] }> {
  const baseUrl = getBackendUrl();

  try {
    const response = await fetch(`${baseUrl}/api/plant/models`, {
      method: 'GET',
    });

    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }

    return await response.json();
  } catch (error) {
    console.error('Failed to get plant models:', error);
    throw error;
  }
}

/**
 * Generate a procedural plant model using pyhelios PlantArchitecture
 */
export async function generatePlantModel(
  request: PlantGenerationRequest
): Promise<PlantGenerationResponse> {
  const baseUrl = getBackendUrl();
  console.log('Plant generation - baseUrl:', baseUrl, 'type:', request.plant_type, 'age:', request.age);

  // Use AbortController for 5 minute timeout (plant generation can be slow)
  const controller = new AbortController();
  const timeoutId = abortOnTimeout(controller, 300000, '/api/plant/generate'); // 5 minutes

  try {
    const response = await keepaliveFetch(`${baseUrl}/api/plant/generate`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(request),
      signal: controller.signal,
    }, { controller, timeoutId, timeoutMs: 300000, endpoint: '/api/plant/generate' });

    clearTimeout(timeoutId);

    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }

    return await response.json();
  } catch (error) {
    clearTimeout(timeoutId);
    console.error('Plant generation failed:', error);
    throw error;
  }
}

/**
 * Generate a canopy of regularly spaced plants using pyhelios PlantArchitecture.
 * Returns one merged mesh (same shape as generatePlantModel) for all plants.
 */
export async function generatePlantCanopy(
  request: PlantCanopyRequest
): Promise<PlantGenerationResponse> {
  const baseUrl = getBackendUrl();
  console.log(
    'Plant canopy - baseUrl:', baseUrl, 'type:', request.plant_type,
    'grid:', `${request.count_x}x${request.count_y}`, 'age:', request.age,
  );

  // Canopies build N plants, so allow the full 5 minute timeout.
  const controller = new AbortController();
  const timeoutId = abortOnTimeout(controller, 300000, '/api/plant/canopy/generate'); // 5 minutes

  try {
    const response = await keepaliveFetch(`${baseUrl}/api/plant/canopy/generate`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(request),
      signal: controller.signal,
    }, { controller, timeoutId, timeoutMs: 300000, endpoint: '/api/plant/canopy/generate' });

    clearTimeout(timeoutId);

    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }

    return await response.json();
  } catch (error) {
    clearTimeout(timeoutId);
    console.error('Plant canopy generation failed:', error);
    throw error;
  }
}

/**
 * A single plant or a canopy build, streamed with progress (SSE). The viewer
 * uses this so large canopies (and single plants) report a live progress bar.
 */
export type PlantStreamPayload =
  | { mode: 'single'; request: PlantGenerationRequest }
  | { mode: 'canopy'; request: PlantCanopyRequest };

/**
 * Generate a plant or canopy via the SSE endpoint, reporting progress through
 * `onProgress(fraction 0-1, message)`. Resolves with the final
 * PlantGenerationResponse (single plants include a session_id). Pass an
 * AbortSignal to cancel a long build.
 */
export async function generatePlantStreaming(
  payload: PlantStreamPayload,
  onProgress: (progress: number, message: string) => void,
  signal?: AbortSignal,
  onRunId?: (runId: string) => void,
): Promise<PlantGenerationResponse> {
  const baseUrl = getBackendUrl();
  // The stream request flattens mode + the relevant fields; the backend reads
  // the subset it needs per mode.
  const body = { mode: payload.mode, ...payload.request };

  const response = await fetch(`${baseUrl}/api/plant/generate/stream`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal,
  });

  if (!response.ok || !response.body) {
    const errorData = await response.json().catch(() => ({}));
    throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      // SSE frames are separated by a blank line ("\n\n").
      let boundary: number;
      while ((boundary = buffer.indexOf('\n\n')) !== -1) {
        const frame = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);

        let eventType = 'message';
        let data = '';
        for (const line of frame.split('\n')) {
          if (line.startsWith('event:')) eventType = line.slice(6).trim();
          else if (line.startsWith('data:')) data = line.slice(5).trim();
        }
        if (!data) continue;

        if (eventType === 'run_id') {
          const parsed = JSON.parse(data);
          if (parsed.run_id && onRunId) onRunId(parsed.run_id);
        } else if (eventType === 'progress') {
          const parsed = JSON.parse(data);
          onProgress(parsed.progress, parsed.message);
        } else if (eventType === 'result') {
          return JSON.parse(data) as PlantGenerationResponse;
        } else if (eventType === 'canceled') {
          // The backend aborted the build and freed its memory — surface a typed
          // cancel so the caller treats it as a no-op, not a failure.
          throw new ScanCanceledError();
        } else if (eventType === 'error') {
          const parsed = JSON.parse(data);
          throw new Error(parsed.detail || 'Plant generation failed');
        }
      }
    }
  } finally {
    reader.cancel().catch(() => {});
  }

  throw new Error('Stream ended without a result');
}

// ==================== PLANT SESSION API (Age Stepping) ====================

export interface PlantSessionCreateRequest {
  plant_type: string;
  initial_age: number;
  position_x?: number;
  position_y?: number;
  position_z?: number;
  random_seed?: number;
  leaf_inclination?: LeafInclinationSpec;
}

export interface PlantSessionCreateResponse {
  success: boolean;
  session_id?: string;
  plant_type: string;
  current_age: number;
  height?: number;
  helios_xml?: string;
  error?: string;
}

export interface PlantSessionAdvanceRequest {
  dt: number;  // Days to advance
}

export interface PlantSessionAdvanceResponse {
  success: boolean;
  session_id: string;
  previous_age: number;
  current_age: number;
  height?: number;
  vertices: number[][];
  indices: number[][];
  colors?: number[][];
  // Texture data (real Helios UVs, V-flipped) so session-generated plants
  // render textured, matching /api/plant/generate.
  normals?: number[][];
  uv_coordinates?: number[][];
  materials?: PlantMaterial[];
  material_groups?: PlantMaterialGroup[];
  textures?: Record<string, string>;
  vertex_count: number;
  triangle_count: number;
  error?: string;
}

export interface PlantSessionStatusResponse {
  success: boolean;
  session_id: string;
  plant_type: string;
  current_age: number;
  height?: number;
  error?: string;
}

/**
 * Create a new plant session for incremental growth simulation
 */
export async function createPlantSession(
  request: PlantSessionCreateRequest
): Promise<PlantSessionCreateResponse> {
  const baseUrl = getBackendUrl();
  console.log('Creating plant session:', request.plant_type, 'initial_age:', request.initial_age);

  const controller = new AbortController();
  const timeoutId = abortOnTimeout(controller, 60000, '/api/plant/session/create');

  try {
    const response = await keepaliveFetch(`${baseUrl}/api/plant/session/create`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(request),
      signal: controller.signal,
    }, { controller, timeoutId, timeoutMs: 60000, endpoint: '/api/plant/session/create' });

    clearTimeout(timeoutId);

    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }

    return await response.json();
  } catch (error) {
    clearTimeout(timeoutId);
    console.error('Plant session creation failed:', error);
    throw error;
  }
}

/**
 * Advance time for a plant session and get updated geometry
 */
export async function advancePlantSession(
  sessionId: string,
  dt: number
): Promise<PlantSessionAdvanceResponse> {
  const baseUrl = getBackendUrl();
  console.log('Advancing plant session:', sessionId, 'dt:', dt);

  const controller = new AbortController();
  const timeoutId = abortOnTimeout(controller, 60000, '/api/plant/session/:id/advance');

  try {
    const response = await keepaliveFetch(`${baseUrl}/api/plant/session/${sessionId}/advance`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ dt }),
      signal: controller.signal,
    }, { controller, timeoutId, timeoutMs: 60000, endpoint: '/api/plant/session/:id/advance' });

    clearTimeout(timeoutId);

    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }

    return await response.json();
  } catch (error) {
    clearTimeout(timeoutId);
    console.error('Plant session advance failed:', error);
    throw error;
  }
}

/**
 * Get the status of a plant session
 */
export async function getPlantSessionStatus(
  sessionId: string
): Promise<PlantSessionStatusResponse> {
  const baseUrl = getBackendUrl();

  const response = await fetch(`${baseUrl}/api/plant/session/${sessionId}`, {
    method: 'GET',
  });

  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
  }

  return await response.json();
}

/**
 * Delete a plant session and free resources
 */
export async function deletePlantSession(sessionId: string): Promise<{ success: boolean }> {
  const baseUrl = getBackendUrl();
  console.log('Deleting plant session:', sessionId);

  const response = await fetch(`${baseUrl}/api/plant/session/${sessionId}`, {
    method: 'DELETE',
  });

  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
  }

  return await response.json();
}

// ==================== PLANT MORPH API ====================
// XML-based approach: parse the plant structure XML from a generated plant,
// expose its per-phytomer parameters for tuning, then rebuild via readPlantStructureXML.

export interface PlantMorphPhytomer {
  internode: Record<string, string>;
  petioles: Array<{
    leaves: Array<Record<string, string>>;
    [key: string]: string | Array<Record<string, string>>;
  }>;
}

export interface PlantMorphShoot {
  shoot_id: number;
  shoot_type_label: string;
  parent_shoot_id: number;
  parent_node_index: number;
  parent_petiole_index: number;
  base_rotation: string;
  phytomers: PlantMorphPhytomer[];
}

export interface DistributionParam {
  distribution: string;   // 'constant' | 'uniform' | 'normal' | 'weibull'
  parameters: number[];   // e.g. [0.025] for constant, [40.0, 60.0] for uniform
}

export interface PlantMorphParseResponse {
  success: boolean;
  plant_type: string;
  plant_age: number;
  base_position: string;
  shoots: PlantMorphShoot[];
  distribution_params: Record<string, Record<string, DistributionParam | boolean | Record<string, unknown>>>;
  error?: string;
}

export interface PlantMorphRequest {
  plant_type: string;
  helios_xml: string;
}

export interface PlantMorphResponse {
  success: boolean;
  session_id?: string;
  vertices: number[][];
  indices: number[][];
  colors?: number[][];
  normals?: number[][];
  uv_coordinates?: number[][];
  materials?: PlantMaterial[];
  material_groups?: PlantMaterialGroup[];
  textures?: Record<string, string>;
  vertex_count: number;
  triangle_count: number;
  current_age: number;
  height?: number;
  helios_xml?: string;
  error?: string;
}

/**
 * Parse a plant structure XML into editable parameters
 */
export async function parsePlantMorphParameters(
  heliosXml: string,
  plantType: string
): Promise<PlantMorphParseResponse> {
  const baseUrl = getBackendUrl();

  try {
    const response = await fetch(`${baseUrl}/api/plant/morph/parse`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ helios_xml: heliosXml, plant_type: plantType }),
    });

    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }

    return await response.json();
  } catch (error) {
    console.error('Failed to parse plant morph parameters:', error);
    throw error;
  }
}

/**
 * Morph/regrow a plant from modified structure XML
 */
export async function morphPlant(
  request: PlantMorphRequest
): Promise<PlantMorphResponse> {
  const baseUrl = getBackendUrl();
  console.log('Morphing plant:', request.plant_type);

  const controller = new AbortController();
  const timeoutId = abortOnTimeout(controller, 300000, '/api/plant/morph'); // 5 minutes

  try {
    const response = await keepaliveFetch(`${baseUrl}/api/plant/morph`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(request),
      signal: controller.signal,
    }, { controller, timeoutId, timeoutMs: 300000, endpoint: '/api/plant/morph' });

    clearTimeout(timeoutId);

    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }

    return await response.json();
  } catch (error) {
    clearTimeout(timeoutId);
    console.error('Plant morph failed:', error);
    throw error;
  }
}

// ==================== SYNTHETIC LIDAR SCAN API ====================

// One textured material on a scan mesh. `texture_data` is a base64-encoded
// image (PNG/JPG); when it has an alpha channel, Helios uses that channel as a
// transparency mask during ray tracing (leaf-shaped cutouts), so the scan only
// returns hits where the leaf is opaque. `triangle_indices` are ordinals into
// the mesh's `triangles` array that use this material.
export interface LidarScanMaterial {
  name: string;
  texture_data: string;  // base64 PNG/JPG
  has_alpha: boolean;
  triangle_indices: number[];
}

// One mesh to load into the scannable scene (world-space coordinates — the
// renderer applies each mesh's scale/rotation/translation before sending).
export interface LidarScanMesh {
  vertices: number[][];  // [[x, y, z], ...]
  triangles: number[][];  // [[i, j, k], ...] - triangle vertex indices
  colors?: number[][];  // [[r, g, b], ...] - per-vertex colors (0-1 range)
  uv_coordinates?: number[][];  // [[u, v], ...] per-vertex (required when materials set)
  materials?: LidarScanMaterial[];  // textured material groups (alpha-masked leaves)
  // Per-triangle Helios organ-type code (parallel to `triangles`). Populated only
  // when the user opts into organ carry; lets the scan label each hit by organ.
  organ_codes?: number[];
}

// One scanner position + acquisition geometry (mirrors ScanParameters; angles
// stay in degrees and the backend converts to radians). `id` is the renderer's
// scan id — results come back keyed by it so each scanner's points attach to its
// own scan.
export interface LidarScanScanner {
  id: string;
  origin: number[];  // [x, y, z]
  // 'raster' (uniform Ntheta x Nphi grid), 'spinning_multibeam' (one channel per
  // beam_elevation_angles_deg entry; n_theta/theta_* are ignored), or
  // 'risley_prism' (Livox non-repeating rosette: a single beam through the
  // rotating `risley_prisms` wedge stack; n_theta/n_phi/theta_*/phi_* are ignored
  // — the FOV is emergent, and the scan is always trajectory-driven).
  scan_pattern: 'raster' | 'spinning_multibeam' | 'risley_prism';
  // Per-channel beam elevation angles, degrees above horizon (multibeam only).
  // The backend converts each to a zenith angle (zenith = 90 - elevation).
  beam_elevation_angles_deg?: number[];
  n_theta: number;
  n_phi: number;
  theta_min_deg: number;
  theta_max_deg: number;
  phi_min_deg: number;
  phi_max_deg: number;
  // How many returns the pulse reports (an instrument property):
  //   'single' — one return per pulse (return_selection picks which)
  //   'multi'  — all returns up to max_returns
  // For an idealized exact scan, send rays_per_pulse = 1 (a run option), which
  // collapses the beam cone to one ray for either mode.
  return_mode: 'single' | 'multi';
  max_returns?: number;                              // 'multi' only (cap on returns/pulse)
  return_selection?: 'strongest' | 'first' | 'last'; // 'single' only
  exit_diameter_m: number;     // beam cone optics (single + multi)
  beam_divergence_mrad: number;
  // Scanner tilt (degrees; backend converts to radians). A scan property, so
  // it's sent for every scan regardless of return type. 0/0 = level.
  tilt_roll_deg: number;
  tilt_pitch_deg: number;
  // Initial scanner heading (degrees). Applied by the backend synthetic-scan
  // generator (PyHelios addScan/addScanMultibeam scan_azimuth_offset, v0.1.23+).
  scan_azimuth_offset_deg: number;
  // Synthetic measurement-error model (0 disables). Applies to single + multi.
  range_noise_m: number;       // Gaussian along-beam range noise stddev (meters)
  angle_noise_mrad: number;    // Gaussian beam-pointing jitter stddev (mrad)
  // Moving-platform scan. When `trajectory` is set the backend drives the scan
  // with addScanMoving (the pose walks the trajectory over the sweep); `origin`
  // is then ignored and every hit records its own per-beam origin + timestamp.
  // `pulse_rate_hz` spaces pulses in time (required when trajectory is set).
  // Build the trajectory via poseStreamToWire(). Omit both for a static scan.
  trajectory?: unknown;
  pulse_rate_hz?: number;
  // Risley-prism (Livox rosette) only. The rotating wedge prisms in beam-traversal
  // order. Wedge angle is in DEGREES and rotor rate in Hz (datasheet units); the
  // backend converts to radians / rad-per-second at the addScanRisley call site.
  // A Risley scan always carries a trajectory (moving-only).
  risley_prisms?: {
    wedge_angle_deg: number;
    refractive_index: number;
    rotor_rate_hz: number;
    phase_deg?: number;
  }[];
  refractive_index_air?: number;  // medium index around the prisms (typically 1.0)
}

export interface LidarScanRequest {
  meshes: LidarScanMesh[];
  scanners: LidarScanScanner[];
  // Extra per-hit scalar fields to record beyond the always-read standard set.
  // Engine-produced optionals (deviation/nRaysHit) are just read; everything else
  // is a column-format label, so the scan samples that named primitive data onto
  // hits. The backend splits the two (see _ENGINE_OPTIONAL_FIELDS in main.py).
  extra_fields?: string[];
  // Which of the standard fields to keep on the resulting cloud. Used on the
  // misses-on (session) path so the color-by list matches the flat-cloud path.
  // Omitted => keep all standards.
  retained_standard_fields?: string[];
  // Beam-cone sampling: sub-rays fired per pulse across the cone, and the distance
  // (m) within which their hits merge into one return. rays_per_pulse=1 collapses
  // the cone to one exact ray per pulse (an idealized scan).
  rays_per_pulse?: number;
  pulse_distance_threshold?: number;
  // Synthetic-scan run options (from the Synthetic Scan Options popup):
  record_misses?: boolean;  // include sky/miss points (default backend = false)
  scan_grid_only?: boolean; // restrict ray-tracing to the supplied grid's cells
  grid?: HeliosGrid;        // voxel grid to crop to when scan_grid_only is set
  // Soft cap (MB) on the ray-tracing scratch buffers; omitted = Helios default.
  synthetic_scan_memory_budget_mb?: number;
}

// Per-scanner scan result, decoded from the binary frame as zero-copy typed
// arrays. `points`/`colors` are flat (xyz / rgb); `scalars` maps a field name
// (intensity, distance, timestamp, target_index, target_count, plus any
// extra_fields the engine recorded) to per-point values aligned with `points`.
export interface LidarScanResult {
  scannerId: string;
  points: Float32Array;        // flat xyz (numPoints*3)
  colors?: Float32Array;       // flat rgb (numPoints*3)
  scalars: Record<string, Float32Array>;
  numPoints: number;
  // When the scan recorded misses, the backend builds a cloud session (one per
  // scanner) so the existing session-based miss overlay + LAD work. Carries the
  // session id and miss summary; octree cache metadata is best-effort (absent if
  // PotreeConverter is unavailable — the synthetic cloud renders from its
  // in-memory points, so the octree isn't required for misses/LAD). Absent when
  // no session was created.
  session?: Partial<CloudSessionMetadata> & {
    session_id: string;
    has_misses?: boolean;
    miss_count?: number;
    scan_origin?: [number, number, number] | null;
  };
}

export interface LidarScanResponse {
  success: boolean;
  results: LidarScanResult[];
  error?: string;
}

/**
 * Run a true ray-traced synthetic LiDAR scan via the PyHelios `lidar` plugin.
 *
 * Loads the supplied geometry into a Helios Context, adds one scan per scanner,
 * ray-traces the scene, and returns the resulting hit points as a point cloud.
 * Unlike random surface sampling, the output respects occlusion, scanner
 * position, field of view, and resolution.
 */
export async function runLidarScan(
  request: LidarScanRequest,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
): Promise<LidarScanResponse> {
  // A high-resolution scan ray-traces Ntheta×Nphi rays per scanner; the points +
  // scalars come back as a PHB1 binary frame (5-min allowance for big scans).
  // When onProgress is supplied the backend streams PHP1 markers ahead of the
  // frame so the run button can show per-stage progress (mirrors triangulation/LAD).
  // onRunId captures the cancellation token so the user can stop a long scan.
  const { meta, buffers } = await fetchBinaryFrame('/api/lidar/scan', request, signal, 300000, onProgress, onRunId);
  if (!meta.success) {
    return { success: false, error: (meta.error as string) ?? 'LiDAR scan failed', results: [] };
  }
  const scanners = (meta.scanners as Array<{
    scanner_id: string; num_points: number; has_colors: boolean; scalar_fields: string[];
    session?: LidarScanResult['session'];
  }>) ?? [];
  const results: LidarScanResult[] = scanners.map((s, i) => {
    const scalars: Record<string, Float32Array> = {};
    s.scalar_fields.forEach((name, j) => {
      const buf = buffers[`s${i}.scalar${j}`];
      if (buf) scalars[name] = buf as Float32Array;
    });
    return {
      scannerId: s.scanner_id,
      points: (buffers[`s${i}.points`] as Float32Array) ?? new Float32Array(0),
      colors: s.has_colors ? (buffers[`s${i}.colors`] as Float32Array) : undefined,
      scalars,
      numPoints: s.num_points,
      session: s.session,
    };
  });
  return { success: true, results };
}

// Cancel an in-flight streaming op (synthetic scan / triangulation / LAD) by the
// run_id the backend emitted as its first PHP1 marker. Fire-and-forget: the
// backend flips the run's cancel flag, the C++ ray loop / stage checkpoints bail,
// and the memory is freed. Errors are swallowed — a failed cancel POST must not
// mask the abort the caller also performs on the fetch.
export async function cancelRun(runId: string): Promise<void> {
  try {
    await fetch(`${getBackendUrl()}/api/cancel/${encodeURIComponent(runId)}`, { method: 'POST' });
  } catch {
    // best-effort; the fetch abort still tears down the request
  }
}

// ==================== POINT CLOUD LAS/LAZ IMPORT/EXPORT API ====================

export interface PointCloudExportRequest {
  points?: number[][];  // [[x, y, z], ...] — omit when `source` is set
  colors?: number[][];  // [[r, g, b], ...] in 0-1 range
  source?: BackendPointSource;  // octree-backed clouds export from disk
  // Flat clouds send 'las'/'laz' here (text formats are built in the renderer);
  // octree clouds may send any of these (the backend formats the text).
  format: 'las' | 'laz' | 'xyz' | 'txt' | 'csv' | 'ply' | 'obj' | 'asc' | 'pts' | 'pcd';
  filename?: string;
  // Absolute path for the backend to write directly. Always set this when a
  // destination is known: the base64-in-JSON alternative inflates the body ~1.8x,
  // so a 25 M-point cloud lands near 1 GB and `response.json()` dies on V8's
  // ~512 MB string cap ("Unexpected end of JSON input"). With dest_path the
  // response is ~100 bytes of metadata and `data` comes back null.
  dest_path?: string;
  // Ordered column slugs from the export modal's column picker, e.g.
  // ['x','y','z','reflectance','ground_class']. Applies to the TEXT formats
  // (xyz/txt/csv) and to PLY's property list; a slug this cloud doesn't carry is
  // dropped rather than written as zeros. Omit for the format's default layout.
  //
  // LAS/LAZ ignore it by design: the format has a fixed standard schema plus
  // named extra dimensions, so the backend writes EVERY available scalar as its
  // own extra dimension and the UI hides the picker for it.
  columns?: string[];
  // LAS/LAZ: the class column written to the classification byte ('' = none);
  // omitted = automatic (hand labels, then imported, ground, wood).
  classification_column?: string;
  // Class palettes by column slug, written into the file as the LAS
  // classification lookup and a Phytograph palette record (F9).
  class_palettes?: Record<string, unknown>;
  // xyz/asc: false = no `#` legend line naming the columns (default true; a
  // plain x/y/z selection is bare either way).
  text_header?: boolean;
}

export interface PointCloudExportResponse {
  success: boolean;
  data?: string;  // Base64-encoded file content
  filename: string;
  point_count: number;
  has_colors: boolean;
  format: string;
  error?: string;
}

export interface PointCloudImportResponse {
  success: boolean;
  points?: number[][];  // [[x, y, z], ...]
  colors?: number[][];  // [[r, g, b], ...] in 0-1 range
  point_count: number;
  has_colors: boolean;
  filename?: string;
  error?: string;
}

/**
 * Export a point cloud via the backend (LAS/LAZ via laspy, text formats via the
 * vectorized formatter).
 *
 * Streams PHP1 progress markers ahead of its JSON tail, so `onProgress` gets a
 * real percentage rather than an indeterminate spinner: formatting a text export
 * is ~97% of its wall time and the backend reports it per chunk. `signal` +
 * `onRunId` make the export cancelable — POST /api/cancel/{runId} stops the
 * backend work, and aborting the signal tears down the fetch.
 *
 * 10 minute budget, matching the import: a 25 M-point cloud takes ~35 s to read,
 * format and write on a fast disk. fetchJsonWithProgress refreshes the deadline
 * on every chunk, so a slow-but-streaming export is never killed mid-write.
 */
export async function exportPointCloudLasLaz(
  request: PointCloudExportRequest,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
): Promise<PointCloudExportResponse> {
  console.log('Point cloud export -', request.points ? `${request.points.length} points` : `source:${request.source?.source_path}`, 'format:', request.format);
  const t0 = performance.now();
  try {
    return await fetchJsonWithProgress<PointCloudExportResponse>(
      '/api/pointcloud/export', request, signal, 600000, onProgress, onRunId);
  } catch (error) {
    console.error(`Point cloud export failed after ${Math.round(performance.now() - t0)} ms:`, error);
    throw describeBackendError(error, 'Export');
  }
}

// One scan to export to the Helios XML + per-scan ASCII bundle. Point source is
// EXACTLY one of session_id / points / file_path (resolved in that order,
// backend-side). A session-backed cloud sends session_id alone: a stale session
// is an error, never a fall-back to the pre-edit source file.
export interface ScanExportEntry {
  origin: [number, number, number];
  // Display name, used only for the export's progress messages ("Writing
  // plot_A…"). The backend ignores it everywhere else.
  label?: string;
  // 'raster' (default), 'spinning_multibeam', or 'risley_prism'. Multibeam scans
  // are exported via beam_elevation_angles_deg; n_theta/theta_* are ignored for
  // them. A Risley rosette can only be written to the DATA formats — the Helios
  // XML bundle and PTX both need a grid it doesn't have, and the backend rejects
  // it for the bundle with its own message.
  scan_pattern?: 'raster' | 'spinning_multibeam' | 'risley_prism';
  beam_elevation_angles_deg?: number[];  // degrees above horizon (multibeam only)
  n_theta?: number;
  n_phi?: number;
  theta_min?: number;
  theta_max?: number;
  phi_min?: number;
  phi_max?: number;
  beam_exit_diameter?: number;
  beam_divergence?: number;
  // Initial scanner heading (degrees). Round-trips into the XML: the backend
  // writes a <scanAzimuthOffset> tag via PyHelios exportScans (v0.1.23+) and
  // reads it back on import.
  scan_azimuth_offset?: number;
  // Scanner instrument id (ScannerModelId, e.g. 'riegl_vz400i'). Round-trips into
  // the XML: the backend injects a <scannerModel> tag and the renderer's XML
  // importer reads it back. 'generic'/undefined writes no tag.
  scanner_model?: import('../lib/scannerModels').ScannerModelId;
  // Precise pulse return mode. Helios scan XML has no native field for it and it
  // can't be inferred faithfully from columns/optics, so the backend injects
  // <returnMode>/<returnSelection>/<maxReturns> tags the renderer reads back on
  // import. Omitting return_mode writes no tags (importer falls back to its
  // legacy optics heuristic).
  return_mode?: 'single' | 'multi';
  return_selection?: 'strongest' | 'first' | 'last';  // single only
  max_returns?: number;                                // multi only
  session_id?: string;
  points?: number[][];
  scalar_columns?: Record<string, number[]>;
  file_path?: string;
  ascii_format?: string | null;
  // World-space offset applied to the points (viewer translation), or omitted.
  translation?: [number, number, number];
  // Ordered ASCII column slugs (x y z + kept scalars, in the chosen order).
  columns?: string[];
}

export interface ScanExportRequest {
  scans: ScanExportEntry[];
  base_name?: string;
  // Multi-object file names: 'prefix' → <base>_<label>, 'suffix' → <label>_<base>.
  base_position?: 'prefix' | 'suffix';
  include_misses: boolean;
  // true → write the Helios XML + per-scan data (re-loadable bundle);
  // false → write only the per-scan data files (no XML), in `data_format`.
  write_xml: boolean;
  // Data-only output format (write_xml=false): las/laz/ply/xyz/csv/txt/obj/e57.
  // 'las' | 'laz' | 'ply' | 'xyz' | 'csv' | 'txt' | 'obj' | 'e57' | 'ptx'.
  data_format?: string;
  // Voxel-box grids to write as <grid> blocks (XML mode only). Omitted/empty →
  // no grid blocks. Lets a bundle like sphere.xml round-trip its grid.
  grids?: HeliosGrid[];
  // Absolute directory for the backend to write the bundle into. Always set this
  // when the destination is known: base64-in-JSON inflates each file ~1.33x and
  // this response carries EVERY scan at once, so exporting several scans (the LAZ
  // case especially) overruns V8's ~512 MB string cap in `response.json()` and
  // fails as "Unexpected end of JSON input". With dest_dir the backend writes the
  // files and returns names + sizes only.
  dest_dir?: string;
  // Replace files of the same names already in dest_dir. Without it the backend
  // refuses (`FilesExistError`) before doing any work.
  overwrite?: boolean;
}

/** The export would replace files already in the chosen folder. Nothing was
 *  written: ask the user, then resend with `overwrite`. */
export class FilesExistError extends Error {
  readonly status = 409;
  constructor(readonly files: string[], message?: string) {
    super(message || `Already in the destination folder: ${files.join(', ')}`);
    this.name = 'FilesExistError';
  }
}

export interface ScanExportFile {
  name: string;
  // base64 file content — null when the backend wrote the file itself (dest_dir).
  data: string | null;
  is_xml: boolean;
  bytes?: number;    // size on disk
  written?: boolean; // true → already written by the backend; renderer must skip it
}

export interface ScanExportResponse {
  success: boolean;
  files?: ScanExportFile[];
  point_count?: number;
  scan_count?: number;
  error?: string;
}

/**
 * Export one or more objects: either a Helios XML metadata file + one ASCII data
 * file per scan (re-loadable via PyHelios loadXML), or one data file per object
 * in a chosen format. Preserves the `is_miss` flag and other per-hit scalar
 * columns, applies viewer translation, and honors session edits — so the bundle
 * round-trips losslessly back into Phytograph/Helios.
 *
 * Streams PHP1 progress markers ahead of its JSON tail, so `onProgress` gets a
 * real per-object percentage rather than an indeterminate spinner, and `signal`
 * + `onRunId` make it cancelable (POST /api/cancel/{runId} stops the backend
 * work; aborting the signal tears down the fetch).
 *
 * 10 minute budget, matching the point-cloud export: a multi-scan LAZ bundle is
 * tens of seconds of formatting. fetchJsonWithProgress refreshes the deadline on
 * every chunk, so a slow-but-streaming export is never killed mid-write.
 */
export async function exportScanXml(
  request: ScanExportRequest,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
): Promise<ScanExportResponse> {
  try {
    return await fetchJsonWithProgress<ScanExportResponse>(
      '/api/scan/export-xml', request, signal, 600000, onProgress, onRunId);
  } catch (error) {
    if (error instanceof FilesExistError) throw error;   // a question, not a failure
    console.error('Scan export failed:', error);
    // Same treatment the point-cloud export gets: a raw fetch failure here is
    // almost always "the backend went away", which needs saying in those words.
    // A user cancel arrives as a reason-less AbortError; the caller checks its
    // own signal first, so wrapping it is harmless.
    throw describeBackendError(error, 'Scan export');
  }
}

// Result of a path-based point-cloud import. Positions/colors/intensity are
// raw Float32Array slices from the backend's binary response; callers wrap
// them into PointCloudData.
export interface ImportPointCloudByPathResult {
  pointCount: number;
  positions: Float32Array;        // length = pointCount * 3
  colors: Float32Array | null;    // length = pointCount * 3 (0-1) when present
  intensity: Float32Array | null; // length = pointCount when present
}

// ==================== IMPORT WIZARD (preview + column plan) ====================

// One column's explicit import mapping, produced by the import wizard.
// `role` is a Helios token (x/y/z/r255/g255/b255/r/g/b/intensity/reflectance/
// skip) or the literal 'extra' for a carried scalar field. For 'extra' columns,
// `slug`/`label` set the on-disk attribute name + picker label (rename) and
// `categorical` marks it for discrete coloring. `index` is the 0-based source
// column position.
export interface ColumnPlanEntry {
  index: number;
  role: string;
  slug?: string | null;
  label?: string | null;
  categorical?: boolean;
}

// Explicit column layout for an XYZ-family file. When attached to an import,
// it fully overrides backend auto-detection. `rgbIs255` records whether r/g/b
// are 0-255 ints (true) or 0-1 floats (false). ASCII formats only.
export interface ColumnPlan {
  columns: ColumnPlanEntry[];
  rgbIs255: boolean;
}

// Serialize a ColumnPlan to the backend's snake_case request shape.
export function columnPlanToPayload(plan: ColumnPlan): {
  columns: Array<{ index: number; role: string; slug: string | null; label: string | null; categorical: boolean }>;
  rgb_is_255: boolean;
} {
  return {
    columns: plan.columns.map((c) => ({
      index: c.index,
      role: c.role,
      slug: c.slug ?? null,
      label: c.label ?? null,
      categorical: !!c.categorical,
    })),
    rgb_is_255: plan.rgbIs255,
  };
}

export interface PreviewColumn {
  index: number;
  header_name: string | null;
  detected_role: string;          // x/y/z/r255/g255/b255/intensity/reflectance/extra/skip
  suggested_label: string;
  suggested_slug: string;
  type_hint: string;              // integer | float | categorical | empty
  remappable: boolean;            // true for ASCII; false for PLY/PCD/LAS
  // Whether the column's ROLE may be reassigned even though the layout is fixed
  // (LAS/LAZ extra dims, .riproject scalars). Orthogonal to `remappable`, which
  // is about column POSITION and is ASCII-only.
  role_assignable?: boolean;
  // Whether the wizard pre-ticks this column's Import checkbox. Absent/true for
  // every format that has no opinion; false means "offered but off by default"
  // (a RIEGL instrument-diagnostic scalar). Distinct from detected_role 'skip',
  // which means there is nothing in the column to import at all.
  import_by_default?: boolean;
}

export interface PointCloudPreviewResponse {
  kind: string;                   // ascii | ply | pcd | las
  delimiter: string | null;       // comma | whitespace | tab | semicolon | null
  has_header: boolean;
  columns: PreviewColumn[];
  sample_rows: string[][];
  warning?: string | null;
  // CloudCompare-style suggested global shift [x, y, z] = floor(min) per axis,
  // present only when the cloud's coordinates are large enough to lose float32
  // precision (any |axis min| > ~1e4). null otherwise. The wizard pre-fills its
  // shift fields from this (Z defaulted off). See _suggest_global_shift (backend).
  suggested_shift?: [number, number, number] | null;
  // The length unit the SOURCE declares, when it declares one ("m", "ftUS", …).
  // `units_certain` is true only when the FORMAT is authoritative — a CRS in a
  // LAS header, or E57/RIEGL which are meters by specification. False means the
  // format cannot say and the wizard is asking (defaulted to meters). See
  // _detect_source_units (backend).
  detected_units?: string | null;
  units_certain?: boolean;
  // PLY only: `element face N` from the header (0 = a point cloud). The import
  // browser shows mesh options for a face-bearing PLY. Absent for other
  // formats, and from a backend that predates it (treated as unknown).
  face_count?: number | null;
}

// Cheaply inspect a point-cloud file for the import wizard. The backend reads
// only the header + a handful of rows and never 500s on a parse problem (it
// returns a 200 with `warning` and empty columns), so the wizard can always
// fall back to auto-detect.
export async function previewPointCloud(
  filePath: string,
  asciiFormat?: string | null,
  maxRows = 20,
  // Caller-side cancel (the file browser drops a preview the moment the user
  // clicks on to another file). An abort through it rejects with the raw
  // AbortError, not a "backend unreachable" message, so callers can ignore it.
  signal?: AbortSignal,
): Promise<PointCloudPreviewResponse> {
  const baseUrl = getBackendUrl();
  const controller = new AbortController();
  const timeoutId = abortOnTimeout(controller, 60000, '/api/pointcloud/preview');
  const forwardAbort = () => controller.abort(signal?.reason);
  if (signal?.aborted) forwardAbort();
  else signal?.addEventListener('abort', forwardAbort, { once: true });
  try {
    const response = await keepaliveFetch(`${baseUrl}/api/pointcloud/preview`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        file_path: filePath,
        ascii_format: asciiFormat ?? null,
        max_rows: maxRows,
      }),
      signal: controller.signal,
    }, { controller, timeoutId, timeoutMs: 60000, endpoint: '/api/pointcloud/preview' });
    clearTimeout(timeoutId);
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }
    return (await response.json()) as PointCloudPreviewResponse;
  } catch (error) {
    clearTimeout(timeoutId);
    if (signal?.aborted) throw error;
    console.error('pointcloud preview failed:', error);
    const described = describeBackendError(error, 'Preview');
    // Says nothing about the FILE: the backend was unreachable or slow. The
    // file browser retries these instead of keeping the failure.
    if (error instanceof Error && (isBackendUnreachable(error) || error instanceof BackendTimeoutError)) {
      (described as Error & { transient?: boolean }).transient = true;
    }
    throw described;
  } finally {
    signal?.removeEventListener('abort', forwardAbort);
  }
}

// Pulls a point-cloud file from disk via the backend rather than reading it
// into a string in the renderer (V8 caps strings at ~512 MB, which trips on
// multi-hundred-MB TLS scans). Backend dispatches by extension: XYZ-family
// via pandas (honors `asciiFormat`), PLY/PCD via open3d. `asciiFormat` is
// ignored on the PLY/PCD path.
export async function importPointCloudByPath(
  filePath: string,
  asciiFormat?: string | null,
  columnPlan?: ColumnPlan | null,
  worldShift?: [number, number, number] | null,
  // Scalar slugs to leave out (wizard Import checkboxes), for formats whose
  // layout the file fixes. ASCII skips ride `columnPlan` as role 'skip'.
  droppedSlugs?: string[] | null,
): Promise<ImportPointCloudByPathResult> {
  try {
    // Keepalive mode: the backend sends 4-byte whitespace keepalives while it
    // parses, then the packed cloud, and the deadline restarts on every chunk.
    // It used to be a fixed 10 minutes for parse AND transfer together.
    const bytes = await fetchBytesWithIdleTimeout(
      '/api/pointcloud/import_by_path?keepalive=1',
      {
        file_path: filePath,
        ascii_format: asciiFormat ?? null,
        column_plan: columnPlan ? columnPlanToPayload(columnPlan) : null,
        world_shift: worldShift ?? null,
        drop_slugs: droppedSlugs?.length ? droppedSlugs : null,
      },
      SESSION_OP_IDLE_TIMEOUT_MS,
    );
    return decodePointCloudBinary(stripStreamPreamble(bytes));
  } catch (error) {
    console.error('Point-cloud by-path import failed:', error);
    throw describeBackendError(error, 'Import');
  }
}

/**
 * `fetch` for a request that has no progress to stream but may run long: asks
 * the backend for keepalives (`?keepalive=1`, see KeepaliveResponses in
 * main.py) and turns the caller's deadline into an IDLE one.
 *
 * The caller arms its deadline as before (`abortOnTimeout(controller, ms, …)`)
 * and passes it here; this restarts that clock on every chunk received, reads
 * the whole body, and returns an ordinary `Response` holding it. So the call
 * site's own `.ok` / `.json()` / `.arrayBuffer()` handling is unchanged, and
 * the request is cut off only if the backend goes SILENT for `timeoutMs`,
 * never because the work simply takes long (issue #7).
 *
 * A quick answer comes back exactly as the endpoint sent it, status included.
 * A slow one arrives as 200 with keepalive whitespace ahead of the payload,
 * which is stripped here; a failure reported in that stream is thrown as an
 * Error carrying the backend's message (or ScanCanceledError).
 */
export async function keepaliveFetch(
  input: string,
  init: RequestInit,
  idle: { controller: AbortController; timeoutId: ReturnType<typeof setTimeout>; timeoutMs: number; endpoint: string },
): Promise<Response> {
  const url = input + (input.includes('?') ? '&' : '?') + 'keepalive=1';
  let timer = idle.timeoutId;
  const restart = () => {
    clearTimeout(timer);
    timer = abortOnTimeout(idle.controller, idle.timeoutMs, idle.endpoint);
  };
  try {
    const response = await fetch(url, init);
    restart();
    const head = { status: response.status, statusText: response.statusText, headers: response.headers };
    if (!response.body) return response;
    const reader = response.body.getReader();
    const chunks: Uint8Array[] = [];
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        restart();
        chunks.push(value);
      }
    } finally {
      reader.cancel().catch(() => {});
    }
    const bytes = concatBytes(chunks);
    if (!response.ok || response.headers.get('x-phytograph-keepalive') !== '1') {
      // Passed through untouched by the backend: hand it on the same way.
      return new Response(bytes.byteLength ? bytes : null, head);
    }
    return new Response(stripStreamPreamble(bytes), head);
  } finally {
    clearTimeout(timer);
  }
}

/**
 * POST `request` and return the whole response body, under an IDLE deadline:
 * the clock restarts on every chunk received, so a response that keeps
 * arriving (keepalives, then a large payload) is never cut off for being long.
 * A non-2xx reply throws with the backend's detail.
 */
export async function fetchBytesWithIdleTimeout(
  path: string, request: unknown, timeoutMs: number, signal?: AbortSignal,
): Promise<Uint8Array> {
  const controller = new AbortController();
  let timeoutId = abortOnTimeout(controller, timeoutMs, path);
  linkAbort(signal, controller);
  try {
    const response = await fetch(`${getBackendUrl()}${path}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(request),
      signal: controller.signal,
    });
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(
        formatBackendDetail(errorData.detail) || `HTTP ${response.status}: ${response.statusText}`);
    }
    if (!response.body) return new Uint8Array(await response.arrayBuffer());
    const reader = response.body.getReader();
    const chunks: Uint8Array[] = [];
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        clearTimeout(timeoutId);
        timeoutId = abortOnTimeout(controller, timeoutMs, path);
        chunks.push(value);
      }
    } finally {
      reader.cancel().catch(() => {});
    }
    return concatBytes(chunks);
  } finally {
    clearTimeout(timeoutId);
  }
}

/**
 * The payload of a keepalive stream: `bytes` without the whitespace keepalives
 * and PHP1 markers that precede it. Throws if the stream ended in an `error`
 * or `canceled` marker instead of a payload. Returns a buffer that starts at
 * the payload, so typed-array views into it stay 4-byte aligned.
 */
export function stripStreamPreamble(bytes: Uint8Array): ArrayBuffer {
  throwIfTerminalMarker(bytes);
  const { consumed } = parseProgressMarkers(bytes, 0);
  let start = consumed;
  while (start < bytes.length && isWhitespaceByte(bytes[start])) start++;
  // No preamble and a buffer of its own: hand it over as is (no second copy of
  // a large cloud).
  if (start === 0 && bytes.byteOffset === 0 && bytes.byteLength === bytes.buffer.byteLength) {
    return bytes.buffer as ArrayBuffer;
  }
  return bytes.buffer.slice(bytes.byteOffset + start, bytes.byteOffset + bytes.byteLength) as ArrayBuffer;
}

// ==================== TEXTURED MESH IMPORT (OBJ + MTL) ====================

/**
 * Which imported mesh colors are sRGB and need decoding into three.js's LINEAR
 * working space. Both places an imported color lands treat their input as
 * already linear: `MeshData.vertexColors` (a `color` BufferAttribute, encoded to
 * sRGB at output) and `PlantMaterialDef.color` (`new THREE.Color(r, g, b)`,
 * whose numeric form applies no conversion).
 *
 *   - **PLY**: an 8-bit vertex color is a display color, so it is decoded.
 *     Unconverted it gets encoded a second time and renders washed out.
 *   - **OBJ**: an MTL `Kd` is taken as LINEAR and passed through untouched. The
 *     format never says, and tools split; we match Blender and Helios, whose
 *     `writeOBJ` writes linear reflectances (see linearChannelToSrgb in
 *     lib/meshExport.ts, the writer this must stay the inverse of). Decoding a
 *     Helios `Kd 0.15 0.2 0.1` as sRGB rendered it near-black.
 */
export const importedMeshColorsAreSrgb = (filePath: string): boolean =>
  filePath.toLowerCase().endsWith('.ply');

export const srgbChannelToLinear = (c: number): number =>
  c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);

/** In-place sRGB -> linear over a packed rgb buffer. Undefined passes through. */
function srgbBufferToLinear(buf: Float32Array | undefined): Float32Array | undefined {
  if (!buf) return buf;
  for (let i = 0; i < buf.length; i++) buf[i] = srgbChannelToLinear(buf[i]);
  return buf;
}

/** sRGB -> linear for a single material color triple. Undefined passes through. */
function srgbTripleToLinear(
  c: [number, number, number] | undefined,
): [number, number, number] | undefined {
  return c
    ? [srgbChannelToLinear(c[0]), srgbChannelToLinear(c[1]), srgbChannelToLinear(c[2])]
    : c;
}

export interface MeshImportResult {
  success: boolean;
  data: MeshData;
  plantMaterials?: PlantMaterialDef[];
  filename?: string;
  hasTextures: boolean;
  /** Material files the OBJ names that are not on disk; its colors and textures
   *  could not be applied. */
  missingMtl: string[];
  error?: string;
}

/**
 * Import a mesh (OBJ + sibling MTL + texture images, or ASCII/binary PLY) from a
 * disk path. The backend resolves the MTL and image files relative to the OBJ and
 * returns geometry, real per-vertex UVs, and base64 textures.
 *
 * Transport is a PHB1 binary frame, not JSON: a scanner-grade mesh (millions of
 * triangles) serializes to a JSON body past V8's ~512 MB string cap, where
 * `response.json()` throws ERR_STRING_TOO_LONG regardless of timeout. The frame's
 * buffers become the returned MeshData's typed arrays with no per-element
 * repacking, so this also skips the number[][] round-trip entirely.
 */
export async function importTexturedMesh(
  filePath: string,
  onProgress?: BinaryFrameProgress,
): Promise<MeshImportResult> {
  // 10 minutes: reading + normal-generating a multi-million-triangle mesh off
  // disk is tens of seconds, and the frame still has to cross the socket.
  // `onProgress` surfaces the backend's stage messages — chiefly "Loading
  // Open3D…" when a PLY import lands before open3d has finished loading.
  const { meta, buffers } = await fetchBinaryFrame(
    '/api/mesh/import', { path: filePath }, undefined, 600000, onProgress,
  );
  if (!meta.success) {
    throw new Error((meta.error as string) ?? 'Mesh import failed');
  }

  const materials = (meta.materials as PlantMaterial[] | null) ?? undefined;
  const materialGroups = (meta.material_groups as PlantMaterialGroup[] | null) ?? undefined;
  const textures = (meta.textures as Record<string, string> | null) ?? undefined;

  const decode = importedMeshColorsAreSrgb(filePath);
  let plantMaterials: PlantMaterialDef[] | undefined;
  if (materials && materialGroups) {
    plantMaterials = materials.map((mat) => {
      const group = materialGroups.find((g) => g.material_name === mat.name);
      const textureData = mat.texture_name && textures ? textures[mat.texture_name] : undefined;
      const color = mat.color as [number, number, number] | undefined;
      return {
        name: mat.name,
        color: decode ? srgbTripleToLinear(color) : color,
        textureData,
        hasAlpha: mat.has_alpha,
        triangleIndices: group?.triangle_indices ?? [],
      };
    });
  }

  return {
    success: true,
    data: {
      vertices: (buffers.vertices as Float32Array) ?? new Float32Array(0),
      indices: (buffers.indices as Uint32Array) ?? new Uint32Array(0),
      normals: buffers.normals as Float32Array | undefined,
      vertexColors: decode
        ? srgbBufferToLinear(buffers.colors as Float32Array | undefined)
        : (buffers.colors as Float32Array | undefined),
      uvCoordinates: buffers.uv_coordinates as Float32Array | undefined,
      vertexCount: meta.vertex_count as number,
      triangleCount: meta.triangle_count as number,
      ...(buffers.triangle_group_ids && Array.isArray(meta.group_names)
        ? {
            triangleGroupIds: buffers.triangle_group_ids as Uint32Array,
            groupNames: meta.group_names as string[],
          }
        : {}),
    },
    plantMaterials,
    filename: meta.filename as string | undefined,
    hasTextures: Boolean(meta.has_textures),
    missingMtl: (meta.missing_mtl as string[] | null | undefined) ?? [],
  };
}

// 32-byte header: 4s magic, I count, B has_colors, B has_intensity, 22x reserved.
const POINTCLOUD_BIN_HEADER_SIZE = 32;
const POINTCLOUD_BIN_MAGIC = 'PHX1';

function decodePointCloudBinary(buf: ArrayBuffer): ImportPointCloudByPathResult {
  if (buf.byteLength < POINTCLOUD_BIN_HEADER_SIZE) {
    throw new Error(`Binary response too short: ${buf.byteLength} bytes`);
  }
  const view = new DataView(buf);
  const magic = String.fromCharCode(view.getUint8(0), view.getUint8(1), view.getUint8(2), view.getUint8(3));
  if (magic !== POINTCLOUD_BIN_MAGIC) {
    throw new Error(`Unexpected binary magic: got "${magic}", want "${POINTCLOUD_BIN_MAGIC}"`);
  }
  const pointCount = view.getUint32(4, true);
  const hasColors = view.getUint8(8) === 1;
  const hasIntensity = view.getUint8(9) === 1;

  let offset = POINTCLOUD_BIN_HEADER_SIZE;
  const positions = new Float32Array(buf, offset, pointCount * 3);
  offset += pointCount * 3 * 4;

  let colors: Float32Array | null = null;
  if (hasColors) {
    colors = new Float32Array(buf, offset, pointCount * 3);
    offset += pointCount * 3 * 4;
  }

  let intensity: Float32Array | null = null;
  if (hasIntensity) {
    intensity = new Float32Array(buf, offset, pointCount);
    offset += pointCount * 4;
  }

  // Defensive: a short payload would silently truncate the typed-array view.
  // Re-check that the response covered everything we expected.
  if (offset > buf.byteLength) {
    throw new Error(`Binary response shorter than declared: expected ${offset} bytes, got ${buf.byteLength}`);
  }

  return { pointCount, positions, colors, intensity };
}

// ==================== GENERIC BINARY FRAME (PHB1) ====================
// Decoder for the backend's PHB1 frame (see _bin_frame_bytes in main.py): a
// small JSON header (scalar metadata + buffer descriptors) followed by the
// typed-array buffers, concatenated. Large array responses use this instead of
// JSON — ~3-4x smaller, parsed as zero-copy typed-array views (no .flat() /
// JSON.parse), and immune to V8's ~512 MB string-length limit.

export type BinBuffer = Float32Array | Uint32Array | Float64Array;
export interface BinaryFrame {
  meta: Record<string, unknown>;
  buffers: Record<string, BinBuffer>;
}
const BIN_FRAME_MAGIC = 'PHB1';
const PROGRESS_MARKER_MAGIC = 'PHP1';

export interface ProgressMarker {
  progress: number | null;
  message: string;
  // The first marker of a cancelable streaming op carries its run_id (so the
  // renderer can POST /api/cancel/{run_id}); the terminal marker of a canceled
  // run carries canceled:true in place of a frame. Both optional on other markers.
  runId?: string;
  canceled?: boolean;
  // The terminal marker of a FAILED run carries the error message in place of a
  // frame. These endpoints stream, so the backend has already sent `200 OK` and
  // its headers before the worker runs — a later exception cannot change the
  // status code, so the failure has to travel in-band. Without this the client
  // saw a 200 with a truncated body and reported a decode error instead of the
  // real cause.
  error?: string;
}

function isWhitespaceByte(b: number): boolean {
  return b === 0x20 || b === 0x09 || b === 0x0a || b === 0x0d;
}

function magicAt(bytes: Uint8Array, off: number, magic: string): boolean {
  if (off + 4 > bytes.length) return false;
  return (
    bytes[off] === magic.charCodeAt(0) &&
    bytes[off + 1] === magic.charCodeAt(1) &&
    bytes[off + 2] === magic.charCodeAt(2) &&
    bytes[off + 3] === magic.charCodeAt(3)
  );
}

/**
 * Parse leading PHP1 progress markers (and whitespace keepalives) from `bytes`
 * starting at `offset`. Returns the complete markers found and how many bytes
 * were consumed — stopping at the first PHB1 magic, or at an incomplete trailing
 * marker (so a marker split across stream reads is deferred to the next call).
 */
export function parseProgressMarkers(
  bytes: Uint8Array,
  offset: number,
): { markers: ProgressMarker[]; consumed: number } {
  const markers: ProgressMarker[] = [];
  let o = offset;
  for (;;) {
    while (o < bytes.length && isWhitespaceByte(bytes[o])) o++;
    if (!magicAt(bytes, o, PROGRESS_MARKER_MAGIC)) break; // PHB1 frame or no data yet
    if (o + 8 > bytes.length) break; // header not fully arrived
    const dv = new DataView(bytes.buffer, bytes.byteOffset + o + 4, 4);
    const jsonLen = dv.getUint32(0, true);
    if (o + 8 + jsonLen > bytes.length) break; // payload not fully arrived
    const json = new TextDecoder().decode(bytes.subarray(o + 8, o + 8 + jsonLen));
    try {
      const parsed = JSON.parse(json) as ProgressMarker & { run_id?: string };
      markers.push({
        progress: parsed.progress ?? null,
        message: parsed.message ?? '',
        runId: parsed.run_id,
        canceled: parsed.canceled,
        error: parsed.error,
      });
    } catch {
      // Ignore a malformed marker rather than wedging the stream.
    }
    o += 8 + jsonLen;
  }
  return { markers, consumed: o - offset };
}

/** True once `bytes` (what follows the parsed markers) holds the start of the
 *  payload: a non-whitespace byte that cannot begin a PHP1 marker. */
function payloadHasBegun(bytes: Uint8Array): boolean {
  let o = 0;
  while (o < bytes.length && isWhitespaceByte(bytes[o])) o++;
  const n = Math.min(4, bytes.length - o);
  for (let k = 0; k < n; k++) {
    if (bytes[o + k] !== PROGRESS_MARKER_MAGIC.charCodeAt(k)) return true;
  }
  return false;   // nothing yet, or a marker (possibly partial)
}

/**
 * Read a streamed body of leading PHP1 markers (and keepalive whitespace)
 * followed by one payload, reporting each marker as it completes; returns the
 * bytes after the last marker. Linear in the body: once the payload has begun,
 * chunks are only collected and joined once at the end. Both readers used to
 * re-merge everything after the markers with every chunk, which is quadratic in
 * the payload: a 200 MB result in 64 KB chunks copied ~300 GB.
 */
export async function drainMarkerStream(
  reader: ReadableStreamDefaultReader<Uint8Array>,
  onChunk: () => void,
  onMarker: (m: ProgressMarker) => void,
): Promise<Uint8Array> {
  let head: Uint8Array = new Uint8Array(0);   // bytes not yet known to be payload
  const payload: Uint8Array[] = [];
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    onChunk();
    if (payload.length) { payload.push(value); continue; }
    const merged = head.length ? concatBytes([head, value]) : value;
    const { markers, consumed } = parseProgressMarkers(merged, 0);
    for (const m of markers) onMarker(m);
    const rest = merged.subarray(consumed);
    if (payloadHasBegun(rest)) payload.push(rest); else head = rest;
  }
  return payload.length ? concatBytes(payload) : head;
}

/**
 * Throw if a buffered (non-streaming) response body carries a terminal
 * `canceled` / `error` marker in place of its payload.
 *
 * The streaming readers check each marker as it arrives, but the buffered
 * fallbacks (`!onProgress` / `!response.body`) read the whole body at once and
 * would otherwise skip straight past a terminal marker to decode a payload that
 * was never written — turning a real backend error into a confusing "frame too
 * short" / JSON parse failure.
 */
function throwIfTerminalMarker(bytes: Uint8Array): void {
  const { markers } = parseProgressMarkers(bytes, 0);
  for (const m of markers) {
    if (m.canceled) throw new ScanCanceledError();
    if (m.error) throw new Error(m.error);
  }
}

export function decodeBinaryFrame(buf: ArrayBuffer): BinaryFrame {
  const bytes = new Uint8Array(buf);
  // Skip the streaming keepalive (4-byte whitespace chunks) and any PHP1
  // progress markers that precede the frame on long-compute endpoints.
  let start = 0;
  for (;;) {
    while (start < bytes.length && isWhitespaceByte(bytes[start])) start++;
    if (!magicAt(bytes, start, PROGRESS_MARKER_MAGIC)) break;
    const dv = new DataView(buf, start + 4, 4);
    start += 8 + dv.getUint32(0, true);
  }
  if (bytes.length - start < 8) throw new Error('Binary frame too short');
  const magic = String.fromCharCode(bytes[start], bytes[start + 1], bytes[start + 2], bytes[start + 3]);
  if (magic !== BIN_FRAME_MAGIC) throw new Error(`Unexpected binary magic "${magic}"`);

  const dv = new DataView(buf);
  const headerLen = dv.getUint32(start + 4, true);
  const header = JSON.parse(new TextDecoder().decode(new Uint8Array(buf, start + 8, headerLen)));

  let payloadStart = start + 8 + headerLen;
  let src = buf;
  // Zero-copy views need a 4-byte-aligned offset; the protocol guarantees it
  // (8 + padded header, after a 4-byte-multiple of keepalive), but fall back to
  // a single aligned copy if anything upstream injected odd padding.
  if (payloadStart % 4 !== 0) { src = buf.slice(payloadStart); payloadStart = 0; }

  const buffers: Record<string, BinBuffer> = {};
  let o = payloadStart;
  for (const d of header.buffers as Array<{ name: string; dtype: string; length: number }>) {
    if (d.dtype === 'f64') {
      // A Float64Array view needs an 8-byte-aligned offset, which the 4-byte
      // padded layout does not promise: view when aligned, else copy just this.
      if (o + d.length * 8 > src.byteLength) throw new Error('Binary frame shorter than declared');
      buffers[d.name] = o % 8 === 0
        ? new Float64Array(src, o, d.length)
        : new Float64Array(src.slice(o, o + d.length * 8));
      o += d.length * 8;
      continue;
    }
    buffers[d.name] = d.dtype === 'f32'
      ? new Float32Array(src, o, d.length)
      : new Uint32Array(src, o, d.length);
    o += d.length * 4;
  }
  if (o > src.byteLength) throw new Error('Binary frame shorter than declared');
  return { meta: header.meta, buffers };
}

// Encode a PHB1 frame for sending in the REQUEST direction (the mirror of the
// backend's _bin_frame_bytes and of decodeBinaryFrame above). `meta` holds the
// scalar request fields; `buffers` are named typed arrays. Layout (little-endian):
// 'PHB1' + uint32 headerLen + JSON {meta, buffers:[{name,dtype,length}]} (space-
// padded to a 4-byte multiple so payloads stay aligned) + concatenated payloads.
export function encodeBinaryFrame(
  meta: Record<string, unknown>,
  buffers: Array<{ name: string; data: BinBuffer }>,
): Uint8Array {
  const descs = buffers.map(b => ({
    name: b.name,
    dtype: b.data instanceof Float32Array ? 'f32' : b.data instanceof Float64Array ? 'f64' : 'u32',
    length: b.data.length,
  }));
  let header = new TextEncoder().encode(JSON.stringify({ meta, buffers: descs }));
  const pad = (4 - (header.length % 4)) % 4;  // pad with spaces to a 4-byte multiple
  if (pad !== 0) header = concatBytes([header, new Uint8Array(pad).fill(0x20)]);

  const head = new Uint8Array(8 + header.length);
  head.set(new TextEncoder().encode(BIN_FRAME_MAGIC), 0);
  new DataView(head.buffer).setUint32(4, header.length, true);
  head.set(header, 8);

  const parts: Uint8Array[] = [head];
  for (const b of buffers) {
    parts.push(new Uint8Array(b.data.buffer, b.data.byteOffset, b.data.byteLength));
  }
  return concatBytes(parts);
}

// Normalize a Uint8Array (possibly a view into a larger buffer) to a tight
// ArrayBuffer suitable as a fetch body.
function toRequestBody(b: ArrayBuffer | Uint8Array): ArrayBuffer {
  if (b instanceof ArrayBuffer) return b;
  return b.byteOffset === 0 && b.byteLength === b.buffer.byteLength
    ? (b.buffer as ArrayBuffer)
    : b.slice().buffer;
}

// Reporter for per-stage progress streamed ahead of the PHB1 frame as PHP1
// markers (see _bin_frame_streaming_response in backend-api/main.py).
export type BinaryFrameProgress = (progress: number | null, message: string) => void;

// The backend's notice while a tool waits for open3d to finish its first import
// (backend-api/open3d_warmup.py LOADING_MESSAGE). Panels that normally show
// their own phase label instead of the backend's still surface this one, since
// it can hold the bar for 4-14 s right after the backend starts.
export function isOpen3dLoadingMessage(message: string | null | undefined): boolean {
  return !!message && message.startsWith('Loading Open3D');
}

// Cancellation + progress plumbing for a point-cloud import. Importing a
// multi-GB scan is a minute-scale operation the user must be able to abort, and
// the abort has to be REAL: `cancelRun(runId)` tells the backend to stop and
// free its memory (killing the PotreeConverter child), while `signal` tears down
// the fetch. See `cancelImport` in App.tsx for the ordering.
export interface ImportProgressOptions {
  signal?: AbortSignal;
  // Per-stage progress streamed as PHP1 markers ("Building octree…", 0.62).
  onProgress?: BinaryFrameProgress;
  // Fires once with the backend run id, which is what /api/cancel/{id} targets.
  onRunId?: (runId: string) => void;
}

// Thrown when the backend reports a canceled run (a terminal PHP1 `canceled`
// marker) instead of a frame. Callers catch this to treat the cancel as a
// no-op-success (UI returns to idle) rather than surfacing an error toast.
export class ScanCanceledError extends Error {
  constructor() {
    super('Operation canceled');
    this.name = 'ScanCanceledError';
  }
}

// POST a JSON request and decode a PHB1 binary-frame response. Mirrors the JSON
// fetch helpers (10-min timeout, forwards an external abort signal).
//
// When `onProgress` is supplied the body is read incrementally: leading PHP1
// progress markers are parsed and reported as they arrive (and the timeout is
// refreshed on each chunk so an actively-streaming long compute isn't aborted),
// then the buffered PHB1 frame is decoded. Without `onProgress` the original
// one-shot arrayBuffer() path is used unchanged.
export async function fetchBinaryFrame(
  path: string,
  request: unknown,
  signal?: AbortSignal,
  timeoutMs = 600000,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
  // When supplied, sent as the raw (octet-stream) body instead of `request`
  // as JSON, as in fetchJsonWithProgress.
  binaryBody?: ArrayBuffer | Uint8Array,
): Promise<BinaryFrame> {
  const baseUrl = getBackendUrl();
  const controller = new AbortController();
  let timeoutId = abortOnTimeout(controller, timeoutMs, path);
  const refreshTimeout = () => {
    clearTimeout(timeoutId);
    timeoutId = abortOnTimeout(controller, timeoutMs, path);
  };
  linkAbort(signal, controller);
  try {
    const response = await fetch(`${baseUrl}${path}`, {
      method: 'POST',
      headers: { 'Content-Type': binaryBody ? 'application/octet-stream' : 'application/json' },
      body: binaryBody ? toRequestBody(binaryBody) : JSON.stringify(request),
      signal: controller.signal,
    });
    if (!response.ok) {
      clearTimeout(timeoutId);
      const errorData = await response.json().catch(() => ({}));
      throw new Error(
        formatBackendDetail(errorData.detail)
          || `HTTP ${response.status}: ${response.statusText}`,
      );
    }
    if (!onProgress || !response.body) {
      clearTimeout(timeoutId);
      const buf = await response.arrayBuffer();
      throwIfTerminalMarker(new Uint8Array(buf));
      return decodeBinaryFrame(buf);
    }

    // Streaming path: accumulate bytes, draining leading PHP1 markers as they
    // arrive, then decode the PHB1 frame from the full buffer.
    const reader = response.body.getReader();
    let full: Uint8Array;
    try {
      full = await drainMarkerStream(reader, refreshTimeout, (m) => {
        if (m.runId && onRunId) onRunId(m.runId);
        // A `canceled` marker means the backend aborted and freed its memory;
        // there is no frame to decode. Surface it as a typed abort so callers
        // can distinguish a user cancel from a real failure.
        if (m.canceled) throw new ScanCanceledError();
        // An `error` marker means the worker raised after the 200 was already
        // committed. Throw the backend's own message rather than falling
        // through to decode a frame that was never written.
        if (m.error) throw new Error(m.error);
        onProgress(m.progress, m.message);
      });
    } finally {
      reader.cancel().catch(() => {});
      clearTimeout(timeoutId);
    }
    // concatBytes returns a fresh, exactly-sized buffer: decode it in place.
    return decodeBinaryFrame(full.byteOffset === 0 && full.byteLength === full.buffer.byteLength
      ? full.buffer as ArrayBuffer
      : full.slice().buffer);
  } catch (error) {
    clearTimeout(timeoutId);
    throw error;
  }
}

function concatBytes(parts: Uint8Array[]): Uint8Array {
  let total = 0;
  for (const p of parts) total += p.byteLength;
  const out = new Uint8Array(total);
  let o = 0;
  for (const p of parts) {
    out.set(p, o);
    o += p.byteLength;
  }
  return out;
}

// POST a JSON request to an endpoint whose body is leading PHP1 progress markers
// followed by a JSON payload (see _bin_frame_streaming_response in
// backend-api/main.py). The body is read incrementally: leading markers are
// parsed and reported via `onProgress` as they arrive (refreshing the abort
// timeout each chunk so an actively-streaming long compute isn't aborted), then
// the trailing JSON is parsed. Mirrors fetchBinaryFrame but returns parsed JSON
// instead of decoding a PHB1 frame. Always strips leading markers, so it works
// whether or not the caller supplies `onProgress`.
export async function fetchJsonWithProgress<T>(
  path: string,
  request: unknown,
  signal?: AbortSignal,
  timeoutMs = 600000,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
  // When supplied, the request is sent as a raw binary body (octet-stream)
  // instead of JSON — e.g. a PHB1 frame carrying a large mesh. `request` is then
  // ignored for the body (still used by callers for logging). The response is
  // drained identically (leading PHP1 markers + JSON tail).
  binaryBody?: ArrayBuffer | Uint8Array,
): Promise<T> {
  const baseUrl = getBackendUrl();
  const controller = new AbortController();
  let timeoutId = abortOnTimeout(controller, timeoutMs, path);
  const refreshTimeout = () => {
    clearTimeout(timeoutId);
    timeoutId = abortOnTimeout(controller, timeoutMs, path);
  };
  linkAbort(signal, controller);
  try {
    const response = await fetch(`${baseUrl}${path}`, {
      method: 'POST',
      headers: { 'Content-Type': binaryBody ? 'application/octet-stream' : 'application/json' },
      body: binaryBody ? toRequestBody(binaryBody) : JSON.stringify(request),
      signal: controller.signal,
    });
    if (!response.ok) {
      clearTimeout(timeoutId);
      const errorData = await response.json().catch(() => ({}));
      const detail = errorData?.detail;
      // A 409 carrying a structured `cost_warning` is a CONFIRMATION prompt,
      // not a failure (same contract as postSegment): surface it typed so the
      // caller can ask and resend with `acknowledge_cost`. `status` rides along
      // for callers that branch on the code.
      if (response.status === 409 && detail && typeof detail === 'object'
          && (detail as { cost_warning?: TreeCostWarning }).cost_warning) {
        throw Object.assign(
          new CostWarningError((detail as { cost_warning: TreeCostWarning }).cost_warning),
          { status: response.status },
        );
      }
      if (response.status === 409 && detail && typeof detail === 'object'
          && (detail as { code?: string }).code === 'files_exist') {
        const d = detail as { existing_files?: string[]; message?: string };
        throw new FilesExistError(d.existing_files ?? [], d.message);
      }
      // `status` lets a caller tell a refusal it can route around (a 409) from
      // a real failure without matching on the message text. An object detail
      // is unwrapped to its message rather than stringified to [object Object].
      throw Object.assign(
        new Error(
          (typeof detail === 'string' ? detail : (detail as { message?: string } | undefined)?.message)
          || `HTTP ${response.status}: ${response.statusText}`,
        ),
        { status: response.status },
      );
    }
    if (!response.body) {
      // No streaming body available — strip any leading markers/whitespace from
      // the buffered bytes, then parse the JSON tail.
      clearTimeout(timeoutId);
      const all = new Uint8Array(await response.arrayBuffer());
      throwIfTerminalMarker(all);
      const { consumed } = parseProgressMarkers(all, 0);
      return JSON.parse(new TextDecoder().decode(all.subarray(consumed))) as T;
    }

    // Streaming path: accumulate bytes, draining leading PHP1 markers as they
    // arrive; whatever remains after the leading markers is the JSON payload.
    const reader = response.body.getReader();
    let tail: Uint8Array;
    try {
      tail = await drainMarkerStream(reader, refreshTimeout, (m) => {
        if (m.runId && onRunId) onRunId(m.runId);
        if (m.canceled) throw new ScanCanceledError();
        if (m.error) throw new Error(m.error);
        if (onProgress) onProgress(m.progress, m.message);
      });
    } finally {
      reader.cancel().catch(() => {});
      clearTimeout(timeoutId);
    }
    return JSON.parse(new TextDecoder().decode(tail)) as T;
  } catch (error) {
    clearTimeout(timeoutId);
    throw error;
  }
}

/**
 * Import a LAS or LAZ file via the backend.
 * Uses laspy with lazrs for LAZ decompression.
 */
export async function importPointCloudLasLaz(
  file: File
): Promise<ImportPointCloudByPathResult> {
  const baseUrl = getBackendUrl();
  console.log('LAS/LAZ import - file:', file.name, 'size:', file.size);

  // Use AbortController for timeout
  const controller = new AbortController();
  const timeoutId = abortOnTimeout(controller, 120000, '/api/pointcloud/import'); // 2 minutes

  try {
    const formData = new FormData();
    formData.append('file', file);

    const response = await keepaliveFetch(`${baseUrl}/api/pointcloud/import`, {
      method: 'POST',
      body: formData,
      signal: controller.signal,
    }, { controller, timeoutId, timeoutMs: 120000, endpoint: '/api/pointcloud/import' });

    clearTimeout(timeoutId);

    if (!response.ok) {
      // Success is an octet-stream PHX1 frame; errors are JSON {detail}.
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }

    // The endpoint now streams the packed binary (PHX1) frame, decoded into
    // Float32Array views — no JSON point list, no V8 string-size ceiling.
    const buf = await response.arrayBuffer();
    return decodePointCloudBinary(buf);
  } catch (error) {
    clearTimeout(timeoutId);
    console.error('LAS/LAZ import failed:', error);
    throw error;
  }
}

// ==================== ALIGNMENT DISTANCE API ====================

export interface AlignmentDistanceRequest {
  points?: number[];      // Flattened [x, y, z, ...] — omit when `source` is set
  source?: BackendPointSource;  // octree-backed clouds read from disk
  // JSON fields; the app sends these as a PHB1 frame instead (MeshToCloudBuffers).
  mesh_vertices?: number[];  // Flattened [x, y, z, ...] mesh vertices
  mesh_indices?: number[];   // Triangle indices [i, j, k, ...]
}

/**
 * A cloud-to-mesh request's big arrays, sent as a PHB1 frame rather than JSON
 * numbers. The mesh can be a full-resolution Helios triangulation, and as JSON
 * one past ~11.7 M triangles is a body V8 refuses to build (536,870,888 chars).
 * The vertices are float32 RELATIVE to `meshVertexOrigin` (the mesh's own frame
 * offset, lib/meshFrame.ts), which the backend adds back in double precision:
 * float32 world coordinates of a georeferenced mesh snap to 0.5 m.
 */
export interface MeshToCloudBuffers {
  meshVertices: Float32Array;
  meshVertexOrigin: [number, number, number];
  meshIndices: Uint32Array;
  /** A flat cloud's inline hit points (float32 already). Omit for a `source`. */
  points?: Float32Array;
}

function meshToCloudFrame(request: object, buffers: MeshToCloudBuffers): Uint8Array {
  return encodeBinaryFrame(
    { ...(request as Record<string, unknown>), mesh_vertex_origin: buffers.meshVertexOrigin },
    [
      { name: 'mesh_vertices', data: buffers.meshVertices },
      { name: 'mesh_indices', data: buffers.meshIndices },
      ...(buffers.points ? [{ name: 'points', data: buffers.points }] : []),
    ],
  );
}

export interface AlignmentDistanceResponse {
  success: boolean;
  error?: string;
  mean_distance?: number;
  rmse?: number;
  std_deviation?: number;
  min_distance?: number;
  max_distance?: number;
  median_distance?: number;
  percentile_90?: number;
  percentile_95?: number;
  percentile_99?: number;
  points_within_1mm?: number;   // % of points within 0.1% of the bbox diagonal (field name is historical)
  points_within_5mm?: number;   // % of points within 0.5% of the bbox diagonal (field name is historical)
  points_within_10mm?: number;  // % of points within 1% of the bbox diagonal (field name is historical)
  point_count?: number;
}

/**
 * Compute alignment distance statistics.
 *
 * Calculates how well a point cloud fits a mesh by computing
 * the distance from each point to the nearest mesh surface.
 * Uses Open3D's RaycastingScene for efficient distance queries.
 */
export async function computeAlignmentDistance(
  request: AlignmentDistanceRequest,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
  buffers?: MeshToCloudBuffers | null,
): Promise<AlignmentDistanceResponse> {
  // The response streams PHP1 progress markers ahead of the JSON result so the
  // renderer shows a cancelable pill; fetchJsonWithProgress owns its own
  // per-chunk-refreshed timeout. See computeLAD for the template.
  try {
    return await fetchJsonWithProgress<AlignmentDistanceResponse>(
      '/api/c2m/distance', request, signal, 120000, onProgress, onRunId,
      buffers ? meshToCloudFrame(request, buffers) : undefined);
  } catch (error) {
    console.error('Alignment distance computation failed:', error);
    throw error;
  }
}

// ==================== ICP REGISTRATION (SNAP TO FIT) API ====================

export interface ICPRegistrationRequest {
  points?: number[];         // Flattened [x, y, z, ...] (TARGET - stays fixed); omit when `source` is set
  source?: BackendPointSource;  // octree-backed TARGET cloud read from disk
  // JSON fields; the app sends these as a PHB1 frame instead (MeshToCloudBuffers).
  mesh_vertices?: number[];  // Flattened [x, y, z, ...] mesh vertices (SOURCE - to be moved)
  mesh_indices?: number[];   // Triangle indices [i, j, k, ...]
  max_correspondence_distance?: number;  // Optional max correspondence distance
  max_iterations?: number;   // Optional max iterations (default 50)
}

export interface ICPRegistrationResponse {
  success: boolean;
  error?: string;
  translation?: number[];         // [dx, dy, dz] translation to apply to mesh
  transformation_matrix?: number[]; // Full 4x4 transformation matrix (row-major)
  fitness?: number;               // Fitness score (0-1, higher is better)
  rmse?: number;                  // RMSE after alignment
  // RMSE as a fraction of the cloud's robust extent. Prefer this over `fitness`
  // when judging a result: fitness is the FRACTION of points that found a
  // correspondence within max_correspondence_distance, so it pins to 1.0 for a
  // badly wrong alignment whenever that distance is generous.
  rmse_ratio?: number;
  // Set when the fit converged but looks untrustworthy — show it instead of a
  // "Fitness: 100%" success message.
  quality_warning?: string | null;
}

/**
 * Perform ICP (Iterative Closest Point) registration to align a mesh to a point cloud.
 *
 * The point cloud is the TARGET (stays fixed), the mesh is the SOURCE (will be transformed).
 * Returns the transformation needed to "snap" the mesh to the cloud.
 * Uses Open3D's point-to-plane ICP for robust registration.
 */
export async function icpRegisterMeshToCloud(
  request: ICPRegistrationRequest,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
  buffers?: MeshToCloudBuffers | null,
): Promise<ICPRegistrationResponse> {
  // Streams PHP1 progress markers ahead of the JSON result (cancelable pill).
  try {
    return await fetchJsonWithProgress<ICPRegistrationResponse>(
      '/api/c2m/icp-register', request, signal, 120000, onProgress, onRunId,
      buffers ? meshToCloudFrame(request, buffers) : undefined);
  } catch (error) {
    console.error('ICP registration failed:', error);
    throw error;
  }
}

// ==================== CLOUD-TO-CLOUD ICP REGISTRATION API ====================

export interface CloudToCloudICPRequest {
  // Each side is flat inline points OR an octree source descriptor, resolved
  // independently so a flat and an octree cloud can be mixed. Either side may
  // be octree-backed: a flat source is baked renderer-side, while an octree
  // source is transformed on its backend session and the octree rebuilt.
  target_points?: number[];     // Flattened [x, y, z, ...] target (stays fixed); omit when target_source is set
  source_points?: number[];     // Flattened [x, y, z, ...] source (to be moved); omit when source_source is set
  target_source?: BackendPointSource;  // octree-backed target read from disk
  source_source?: BackendPointSource;  // octree-backed source read from disk
  /** How far the starting pose may be wrong, in meters — it sizes the FIRST
   *  rung of the backend's multi-scale ladder, not the precision of the fit,
   *  which comes from the rungs below it. Omit: derived from the cloud. */
  max_correspondence_distance?: number;
  /** Per LEVEL of that ladder, not per run. Omit — the backend's defaults are
   *  what these tools are measured with. */
  max_iterations?: number;
  /**
   * Optional starting pose as a row-major flat 4x4 (16 numbers) — the same
   * layout `transformation_matrix` comes back in. Pass the result of
   * `globalRegisterCloudToCloud` here to refine a coarse alignment instead of
   * starting from the clouds' current positions, which is the default. (Only when
   * nothing overlaps there does the backend try matched centers, with a warning.)
   */
  init_transform?: number[];
}

/**
 * Perform ICP (Iterative Closest Point) registration to align one point cloud to another.
 *
 * The target cloud stays fixed, the source cloud will be transformed.
 * Returns the transformation needed to align the source to the target.
 */
export async function icpRegisterCloudToCloud(
  request: CloudToCloudICPRequest,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
): Promise<ICPRegistrationResponse> {
  console.log('Cloud-to-cloud ICP - target:', request.target_points ? `${request.target_points.length / 3} pts` : `source:${request.target_source?.source_path}`, 'source:', request.source_points ? `${request.source_points.length / 3} pts` : `source:${request.source_source?.source_path}`);
  // Streams PHP1 progress markers ahead of the JSON result (cancelable pill).
  try {
    return await fetchJsonWithProgress<ICPRegistrationResponse>(
      '/api/c2c/icp-register', request, signal, 120000, onProgress, onRunId);
  } catch (error) {
    console.error('Cloud-to-cloud ICP registration failed:', error);
    throw error;
  }
}

// ==================== GLOBAL (COARSE) REGISTRATION API ====================

/** Which per-plant landmark each cloud is reduced to before matching. */
export type AnchorMethod = 'crown' | 'trunk' | 'chm';
export type GlobalEstimator = 'correlation' | 'ransac_fpfh' | 'fgr';

/** What kind of scene this is. Not a preset: `urban` selects a structurally
 *  different algorithm (surface matching) because built scenes have no
 *  per-plant landmark to find. */
export type SceneType = 'agriculture' | 'natural' | 'urban';

export interface GlobalRegisterRequest {
  scene_type?: SceneType;
  /** Set after the user has dismissed a scene-type mismatch prompt, so the same
   *  warning cannot block them twice. */
  scene_type_confirmed?: boolean;
  target_points?: number[];
  source_points?: number[];
  target_source?: BackendPointSource;
  source_source?: BackendPointSource;
  anchor_method?: AnchorMethod;
  estimator?: GlobalEstimator;
  voxel_size?: number;
  refine_icp?: boolean;
  /** Scanner heading in degrees, when known (GNSS/IMU/compass). Constrains the
   *  coarse yaw search, and when present the backend prefers plain ICP
   *  refinement over a global search — measured as substantially more accurate
   *  on GNSS-seeded data. Omit when no heading is available. */
  yaw_prior_deg?: number | null;
  yaw_search_deg?: number;
  prefer_refine_with_prior?: boolean;
  confidence_threshold?: number;
}

export interface GlobalRegisterResponse extends ICPRegistrationResponse {
  /** False when the result should not be trusted without review — too few
   *  anchors were found, or the coarse match scored below threshold. A matrix
   *  is still returned; this flags that it may be wrong. */
  confident?: boolean;
  anchor_method_used?: AnchorMethod;
  num_anchors_target?: number;
  num_anchors_source?: number;
  /** Score of the coarse stage alone, before ICP refinement. */
  coarse_fitness?: number;
  /** Which algorithm actually ran: per-plant landmarks, or raw surface
   *  matching when too few plants were found. Never left implicit — a user
   *  judging a result needs to know which method produced it. */
  match_path?: 'pose-prior-refine' | 'raster-correlation' | 'plant-landmarks' | 'raw-surface';
  /** True when a rival pose scored nearly as well as the winner, i.e. the
   *  scene is too symmetric to tell them apart. This is the one failure a
   *  residual check cannot see: a 180°-flipped orchard is a genuinely good
   *  fit to the wrong answer. */
  ambiguous?: boolean;
  /** How far the winning pose beat the runner-up (0-1). */
  match_margin?: number | null;
  /** The heading prior actually used, if any. */
  yaw_prior_used?: number | null;
  /** True when a heading prior was sent but its clamped search gave an
   *  unconfident fit, and the unconstrained search was returned instead. */
  heading_prior_rejected?: boolean;
  /** The scene type the run actually used. */
  scene_type_used?: SceneType;
  /** A weak scene-type disagreement — worth showing, never worth blocking. */
  scene_advisory?: string | null;

  // --- Set INSTEAD of a result when the scene looks nothing like the chosen
  // type. The run stops before the expensive stage so the user can confirm or
  // switch; re-send with `scene_type_confirmed` to proceed regardless.
  needs_scene_confirmation?: boolean;
  observed_scene_type?: SceneType;
  chosen_scene_type?: SceneType;
  scene_message?: string;
  scene_planarity?: number | null;
}

/**
 * Coarse (global) cloud-to-cloud registration.
 *
 * Unlike `icpRegisterCloudToCloud`, this does NOT require the clouds to start
 * near each other: both are reduced to sparse per-plant anchors, those are
 * matched, and the winner is refined with the same point-to-plane ICP. Use it
 * when two scans are arbitrarily rotated/offset; use plain ICP to polish a pair
 * that is already roughly aligned.
 *
 * Longer timeout than plain ICP: the anchor stage may run ground/tree
 * segmentation over both clouds before any matching happens.
 */
/** Register a SET of scans together, cross-checked by loop closure.
 *
 *  Prefer this over repeated `globalRegisterCloudToCloud` calls whenever three
 *  or more overlapping scans are available. Pairwise registration cannot tell a
 *  correct pose from a wrong-but-well-fitting one on a repetitive planting — a
 *  row-shifted alignment lands plant on plant and scores BETTER on residual.
 *  Composing poses around a closed loop of scans exposes that: the error does
 *  not cancel around the cycle. */
export interface MultiScanRegisterRequest {
  scans?: BackendPointSource[];
  scan_points?: number[][];
  /** Index of the scan the others are registered onto; it does not move. */
  reference?: number;
  scene_type?: SceneType;
  scene_type_confirmed?: boolean;
  /** Try several matching settings and keep whichever yields a self-consistent
   *  set of alignments. The right setting differs by scene and cannot be picked
   *  from any single pair. */
  select_variant?: boolean;
  refine_icp?: boolean;
}

export interface MultiScanLoop {
  scans: number[];
  translation_error: number;
  rotation_error: number;
  closed: boolean;
}

export interface MultiScanRegisterResponse {
  success: boolean;
  error?: string;
  reference?: number;
  /** Scan index (as a string key) -> row-major 4x4. Scans that could not be
   *  placed consistently are ABSENT here and listed in `unresolved_scans`. */
  transformation_matrices?: Record<string, number[]>;
  unresolved_scans?: number[];
  /** Scan index (string key) -> the chain of scans it was placed through,
   *  reference first. Longer than two when its direct pair with the reference
   *  failed loop closure and it was reached through a neighbor instead. */
  placement_paths?: Record<string, number[]>;
  loops?: MultiScanLoop[];
  loops_checked?: boolean;
  loops_consistent?: boolean;
  loops_localized?: boolean;
  suspect_pairs?: number[][];
  variant?: { cell: number | null; mode: string; worst_loop: number | null; tried?: unknown[] };
  /** False when there was no cycle to check (fewer than three scans), so the
   *  result carries exactly the trust of a pairwise one. */
  validated?: boolean;
}

export async function multiScanRegister(
  request: MultiScanRegisterRequest,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
): Promise<MultiScanRegisterResponse> {
  console.log('Multi-scan registration -', (request.scans?.length ?? request.scan_points?.length ?? 0), 'scans');
  // Every pair is registered, so this is markedly slower than a single pair.
  try {
    return await fetchJsonWithProgress<MultiScanRegisterResponse>(
      '/api/multi/register', request, signal, 1800000, onProgress, onRunId);
  } catch (error) {
    console.error('Multi-scan registration failed:', error);
    throw error;
  }
}

export async function globalRegisterCloudToCloud(
  request: GlobalRegisterRequest,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
): Promise<GlobalRegisterResponse> {
  console.log('Global registration - anchor method:', request.anchor_method ?? 'crown',
    'estimator:', request.estimator ?? 'ransac_fpfh');
  // Streams PHP1 progress markers ahead of the JSON result (cancelable pill).
  try {
    return await fetchJsonWithProgress<GlobalRegisterResponse>(
      '/api/c2c/global-register', request, signal, 300000, onProgress, onRunId);
  } catch (error) {
    console.error('Global registration failed:', error);
    throw error;
  }
}

// ==================== MESH-TO-MESH ICP REGISTRATION API ====================

export interface MeshToMeshICPRequest {
  target_vertices: number[];   // Flattened [x, y, z, ...] target mesh vertices (stays fixed)
  target_indices: number[];    // Target triangle indices [i, j, k, ...]
  source_vertices: number[];   // Flattened [x, y, z, ...] source mesh vertices (to be moved)
  source_indices: number[];    // Source triangle indices [i, j, k, ...]
  max_correspondence_distance?: number;  // Optional max correspondence distance
  max_iterations?: number;     // Optional max iterations (default 100)
}

/**
 * Perform ICP (Iterative Closest Point) registration to align one mesh to another.
 *
 * Both meshes are sampled to point clouds, then ICP is performed.
 * The target mesh stays fixed, the source mesh will be transformed.
 * Returns the transformation needed to align the source to the target.
 */
/** The two meshes as typed arrays, for the binary transport. */
export interface MeshToMeshBuffers {
  targetVertices: Float32Array;
  targetIndices: Uint32Array;
  sourceVertices: Float32Array;
  sourceIndices: Uint32Array;
}

export async function icpRegisterMeshToMesh(
  request: Omit<MeshToMeshICPRequest, 'target_vertices' | 'target_indices'
    | 'source_vertices' | 'source_indices'> & Partial<MeshToMeshICPRequest>,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
  // Send the meshes as a PHB1 frame instead of inside `request`. The mesh picker
  // offers Helios triangulations, which run to millions of triangles, and four
  // such arrays as JSON numbers exceed V8's max string length — the request died
  // in JSON.stringify before it was sent.
  meshes?: MeshToMeshBuffers | null,
): Promise<ICPRegistrationResponse> {
  // Streams PHP1 progress markers ahead of the JSON result (cancelable pill).
  // 3-minute timeout (mesh sampling + ICP); fetchJsonWithProgress refreshes it
  // per streamed chunk so an actively-progressing run is never aborted.
  try {
    if (meshes) {
      console.log('Mesh-to-mesh ICP (binary) - target vertices:',
        meshes.targetVertices.length / 3, 'source vertices:', meshes.sourceVertices.length / 3);
      const frame = encodeBinaryFrame(request as unknown as Record<string, unknown>, [
        { name: 'target_vertices', data: meshes.targetVertices },
        { name: 'target_indices', data: meshes.targetIndices },
        { name: 'source_vertices', data: meshes.sourceVertices },
        { name: 'source_indices', data: meshes.sourceIndices },
      ]);
      return await fetchJsonWithProgress<ICPRegistrationResponse>(
        '/api/m2m/icp-register', request, signal, 180000, onProgress, onRunId, frame);
    }
    return await fetchJsonWithProgress<ICPRegistrationResponse>(
      '/api/m2m/icp-register', request, signal, 180000, onProgress, onRunId);
  } catch (error) {
    console.error('Mesh-to-mesh ICP registration failed:', error);
    throw error;
  }
}

// ==================== POINT CLOUD → OCTREE PIPELINE (0.3.0) ====================

export interface OctreeAttribute {
  name: string;
  size: number;
  type: string;
  num_elements: number;
  // Per-attribute value range from PotreeConverter's metadata. Present
  // when the converter knows the actual extrema for the attribute (true
  // for the standard LAS schema fields: intensity, gpsTime, RGB,
  // classification, etc.); absent otherwise.
  min?: number[];
  max?: number[];
  // Human-readable display name for an imported extra-dimension scalar
  // (e.g. attribute name 'Reflectance_dB' → label 'Reflectance [dB]').
  // Present only for carried extra dims; absent for builtin LAS attributes.
  label?: string;
}

export interface OctreeMetadata {
  cache_id: string;
  cache_dir: string;
  cached: boolean;
  version: string;
  point_count: number;
  spacing: number;
  scale: [number, number, number];
  offset: [number, number, number];
  // `bounds` is PotreeConverter's cube-padded octree extent (used internally
  // by the loader for LOD math). `tight_bounds` is the actual data extent —
  // what the UI should use for camera framing and the crop box.
  bounds: { min: [number, number, number]; max: [number, number, number] };
  tight_bounds: { min: [number, number, number]; max: [number, number, number] };
  attributes: OctreeAttribute[];
  // Exact distinct integer values per scalar slug, over the points that
  // actually survive (alive and not sky/miss). Categorical class lists MUST come
  // from this rather than an attribute's [min,max]: a range cannot express gaps
  // (keeping Trees 1 and 3 reads as [1,3], resurrecting Tree 2) and its floor is
  // not the lowest surviving class (keeping only Tree 3 reads as [3,3], which a
  // 0..max enumeration still turns into Unassigned/Tree 1/Tree 2/Tree 3).
  // Absent on octree metadata not produced from a live session.
  observed_classes?: Record<string, number[]>;
}

/**
 * Crop region accepted by the cloud-session filter/split/extract ops. Either an
 * axis-aligned box or a
 * screen-space polygon with frozen camera matrices (so the backend can
 * reproject the source points without needing a live camera).
 */
export type CropOctreeRegion =
  | {
      kind: 'box';
      min: [number, number, number];
      max: [number, number, number];
      invert?: boolean;
    }
  | {
      kind: 'polygon';
      points: Array<[number, number]>;       // canvas-pixel coordinates
      projection: number[];                  // 16-element column-major matrix
      view: number[];                        // 16-element column-major matrix
      canvas: { width: number; height: number };
      invert?: boolean;
    }
  | {
      // Erase brush: the union of screen-space square stamps under one frozen
      // camera (same projection/view/canvas as a polygon crop). A point is
      // "inside" the region if its pixel falls within ANY square; erase sends
      // invert=true to keep the complement. Because the test is purely 2D, a
      // square removes points at every depth behind it — an infinite extrusion
      // through the cloud. `centers` are [px, py] pixel positions, `halfSizes`
      // are the squares' half-extents in pixels.
      kind: 'squares_union';
      centers: Array<[number, number]>;
      // snake_case to match the backend field forwarded verbatim to the session op.
      half_sizes: number[];
      projection: number[];                  // 16-element column-major matrix
      view: number[];                        // 16-element column-major matrix
      canvas: { width: number; height: number };
      invert?: boolean;
    };

/**
 * Keep only points whose imported scalar attribute `slug` matches. Continuous
 * fields use the inclusive range [min, max]; categorical fields (ground_class /
 * tree_instance) set `values` to keep points whose value rounds to one of the
 * listed class ids (an OR within the field — `min`/`max` are ignored). `slug` is
 * the on-disk extra-dimension name — the same key used in
 * `OctreeRef.attributeRanges` and the value (after the `scalar:` prefix) the
 * filter panel's field dropdown emits for octrees.
 */
export interface ScalarFilter {
  slug: string;
  min: number;
  max: number;
  // Categorical membership: when set, keep iff round(value) is in this set.
  values?: number[];
}

// ==================== MUTABLE CLOUD SESSIONS (Family-1) ====================
//
// A cloud session holds the imported cloud's positions in RAM on the backend
// as the mutable source of truth. Deletions are an instant per-point mask
// (delete_region) mirrored on the GPU by the renderer's clip-volume stack; the
// Potree octree is a derived cache rebuilt only on bake. Downstream ops read
// the masked array via PointSource.session_id (see buildPointSource).

/** Metadata returned by the cloud-session endpoints — octree metadata plus the
 * session id and current point count. `cache_id` is the derived octree the
 * renderer streams; it changes on bake. */
export interface CloudSessionMetadata extends OctreeMetadata {
  session_id: string;
  point_count: number;
  // The CloudCompare-style global shift [x, y, z] that was applied at import
  // (SUBTRACTED from every point, so world = stored + world_shift). null when no
  // shift was applied. The renderer persists it on the cloud's OctreeRef for
  // world-coord readouts/provenance; the backend restores world coords on read.
  world_shift?: [number, number, number] | null;
  // The unit the SOURCE file was in, and the factor applied to reach meters.
  // Provenance only — every position in the session is already meters. A scale
  // of exactly 1 means "known meters"; null/absent means the scan predates
  // units or nothing was asked.
  source_units?: string | null;
  source_unit_scale?: number | null;
  // Sky/miss points (laser pulses that returned nothing) are kept in the
  // session for LAD but NOT in the octree (their ~20 km coords would poison the
  // bounding box). `has_misses` lets the renderer offer a "Show misses" toggle;
  // `scan_origin` (when the source carried it, e.g. an E57 pose) seeds the
  // scan's params.origin and the miss-overlay relocation.
  has_misses?: boolean;
  miss_count?: number;
  miss_slug?: string;
  scan_origin?: [number, number, number];
  // sha1 of the projected-miss octree the backend built alongside the hits
  // octree (null when the scan has no placeable misses). The renderer streams it
  // via app://octree/<id>/ with MissOctree, gated behind "Show misses".
  miss_octree_cache_id?: string | null;
  // Full scan-pattern parameters recovered from the source file (E57 pose +
  // angular sweep + grid resolution; PCD VIEWPOINT origin). Present only when
  // the format carried them; each field is independently optional. The renderer
  // turns this into a Scan's ScanParameters at import (XML-parity), filling any
  // missing field from the defaults. Angles are in degrees, origin in meters.
  scan_params?: ScanParamsFromFile;
  // Outlier-resistant ground level (a low Z percentile), in the same frame as
  // `tight_bounds` — i.e. post-world_shift. Computed once at import, where the
  // full point array is already in RAM.
  //
  // Use this, NOT `tight_bounds.min.z`, wherever "the ground" is meant: the raw
  // minimum is defined by a single point, so one erroneous low return (multipath,
  // a bird, a scanner artifact) sinks it arbitrarily far. null when the backend
  // could not compute one (empty/degenerate cloud) — fall back to the min then.
  ground_z?: number | null;
  // Outlier-resistant per-axis extent [dx, dy, dz] (see `_robust_extent` in
  // main.py). The viewer scales the camera's zoom limits from it so a handful of
  // stray returns hundreds of meters out can't make the scene un-navigable.
  // Cannot be derived from `tight_bounds`: rejecting the tail needs the points,
  // which only exist backend-side at import. null on a degenerate cloud.
  robust_extent?: [number, number, number] | null;
  // The percentile box `robust_extent` was measured across. Its CENTER is the
  // content's center — unlike `tight_bounds`', which far outliers drag into
  // empty space. null on a degenerate cloud.
  robust_bounds?: { min: [number, number, number]; max: [number, number, number] } | null;
  // Outlier-resistant [lo, hi] per attribute slug (see `_robust_attribute_ranges`
  // in main.py) — the colorbar's domain, as opposed to the absolute extrema the
  // octree metadata carries. Keyed by slug, degenerate columns omitted, `{}` when
  // nothing qualified. Includes categorical slugs: the backend cannot tell them
  // apart, so the renderer gates on its own classification registries.
  robust_attribute_ranges?: Record<string, [number, number]> | null;
  // Median 3D nearest-neighbor spacing (see `_regime_point_spacing` in
  // main.py). The ground tool switches CSF recipe on it — airborne and
  // close-range clouds want opposite cloth resolutions. Measured at import
  // because an octree cloud holds no positions renderer-side. null/0 when it
  // could not be measured; callers then take the close-range path.
  point_spacing?: number | null;
}

// The wire shape of the backend `scan_params` dict. Canonically defined in
// scanParameters.ts (alongside the converter that turns it into ScanParameters)
// and re-exported here so backendApi consumers get it without a second import.
export type { ScanParamsFromFile } from '../lib/scanParameters';

/** Result of a Backfill Misses call. `backfilled` is how many sky/miss points
 * were recovered and persisted in the session; `already_had_misses` is true when
 * the scan already retained real misses (nothing to do). `error` is present (with
 * the other fields zeroed) when reconstruction failed — e.g. a grid too sparse to
 * gap-fill — so the caller surfaces it as a toast rather than treating it as a
 * success. */
export interface BackfillMissesResult {
  backfilled: number;
  miss_count: number;
  has_misses: boolean;
  scan_origin: [number, number, number];
  already_had_misses: boolean;
  error?: string;
  // sha1 of the rebuilt projected-miss octree (the newly recovered misses stream
  // in via MissOctree once the cloud's OctreeRef adopts it). Absent on the
  // no-op/error paths, where the existing miss octree is unchanged.
  miss_octree_cache_id?: string | null;
  // How many cropped/erased hits were fed back to the gapfill. The reconstruction
  // is a property of the INSTRUMENT, so it runs over the scan as measured: a
  // pulse whose only return was cropped away would otherwise be reconstructed as
  // a sky miss — a fully transmitted beam — when it was actually extinguished at
  // the deleted hit. 0 on an uncropped cloud.
  restored_deleted_hits?: number;
  // Data-quality notes about the scan's pulse columns (rounded GPS time, lost
  // return numbers) — the misses were still reconstructed, but may be misplaced.
  warnings?: string[];
}

/** The angular raster of the scan being backfilled, forwarded to the backend so
 * the C++ gapfiller reconstructs misses over the scan's REAL grid (Ntheta/Nphi)
 * and sweep (theta/phi range) — not a point-count estimate. Mirrors the
 * LAD-relevant subset of the scan params (see buildLADRequest). When omitted the
 * backend falls back to its estimate, which silently mismatches the true grid and
 * over-fills misses (e.g. a full-360° ring of sky points). `beam_*` are only sent
 * for multi-return scans. */
export interface BackfillMissesRaster {
  n_theta?: number;
  n_phi?: number;
  theta_min?: number;        // degrees
  theta_max?: number;
  phi_min?: number;
  phi_max?: number;
  // Static head tilt / heading (degrees). Used only when the returns are placed
  // on this raster by direction (no usable timestamp, no row/column indices).
  tilt_roll_deg?: number;
  tilt_pitch_deg?: number;
  azimuth_offset_deg?: number;
  beam_exit_diameter?: number;  // meters (multi-return only)
  beam_divergence?: number;     // milliradians (multi-return only)
}

/**
 * Explicitly recover a session's sky/miss points (beams that returned nothing)
 * and persist them in the backend session, so they can be visualized via the
 * misses overlay and consumed by LAD (which no longer gapfills silently).
 *
 * `origin` is the scanner position (per-beam miss directions are reconstructed
 * from it). `raster` is the scan's angular grid/sweep — ALWAYS forward it when
 * the scan has params; without it the backend estimates the grid from point
 * count and assumes a full 0–180°/0–360° sweep, which mismatches the real
 * scanner and fabricates misses outside the scan pattern. `trajectory` (the
 * backend `PoseStream` wire shape, built via poseStreamToWire()) marks a
 * moving-platform scan, which the backend refuses. Eligible when the scan carries a per-pulse timestamp
 * and/or scan-grid row/column indices, or -- a static raster scan -- `raster`
 * declares its angular grid (returns are then placed on it by direction); the
 * backend 400s otherwise.
 *
 * The backend streams PHP1 progress markers ahead of the JSON tail (the build +
 * gapfill is slow for a dense scan), so this takes an optional `onProgress`
 * callback and an `AbortSignal` for cancellation — mirroring `computeLAD`.
 */
export async function backfillMisses(
  sessionId: string,
  origin: [number, number, number],
  raster?: BackfillMissesRaster,
  trajectory?: unknown,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  // Whether `origin` is a REAL scanner position. A scan with no recorded
  // position has no meaningful apex, and the backend refuses rather than
  // reconstructing misses from a placeholder — see the endpoint's guard and
  // `isBackfillEligible`. Defaults true so existing callers are unchanged.
  originKnown: boolean = true,
): Promise<BackfillMissesResult> {
  return await fetchJsonWithProgress<BackfillMissesResult>(
    `/api/cloud/session/${sessionId}/backfill-misses`,
    { origin, origin_known: originKnown, ...(raster ?? {}), trajectory },
    signal,
    600000,
    onProgress,
  );
}

/** Result of a delete_region / reset_edits call — counts only (no rebuild). */
export interface CloudSessionEditResult {
  session_id: string;
  deleted_count: number;
  // Deleted rows the renderer's current point count still includes: the
  // cumulative `deleted_count` minus the rows the last installed octree build
  // already left out. This, not `deleted_count`, is `pendingDeletedCount`.
  pending_deleted_count?: number;
  remaining_count: number;
  total_count: number;
  // True when this crop invalidated a SEPARATELY backfilled-miss buffer (it was
  // gap-filled against the pre-crop hits, so its ratio no longer matches). The
  // misses are kept; the renderer warns the user to re-run Backfill Misses.
  backfilled_misses_stale?: boolean;
}

/** Result of a bake — fresh octree metadata for the survivor set. `baked` is
 * false when there were no pending deletions (the octree is unchanged). */
export interface CloudSessionBakeResult extends OctreeMetadata {
  session_id: string;
  point_count: number;
  baked: boolean;
  // sha1 of the miss octree rebuilt from the baked survivors (null when no misses
  // survive). The renderer adopts it onto the cloud's OctreeRef so the miss shell
  // tracks the baked cloud.
  miss_octree_cache_id?: string | null;
  // Non-fatal advisories from the operation (e.g. wood/leaf connectivity warning
  // that the base looks like un-removed ground). Surfaced as a warning toast.
  warnings?: string[];
  // Tree segmentation only: number of distinct trees found (max tree id; 0 =
  // ground/miss). Drives the "split into one cloud per tree" fan-out.
  num_trees?: number;
  // Tree segmentation only: set when an instance holds several trunks, i.e.
  // trees were probably fused into one and `num_trees` is too low. Surfaced as
  // a warning toast — it is the only signal that a plausible count is wrong.
  fusion_warning?: string | null;
  // Segment Trees / Wood-Leaf: true when the cloud has never been through
  // Ground Segmentation (no ground_class column). A reminder, not a detection.
  ground_warning?: boolean;
  // Segment Trees: how the run was tiled (backend-api/tiled_trees.py), when
  // it was. `trees_truncated` > 0 means some trees may have been cut off by a
  // tile's buffer and the buffer should be widened.
  tiling?: {
    tiled: boolean; tiles_run?: number; trees_kept?: number; trees_truncated?: number;
    buffer_m?: number; tile_m?: number; workers?: number;
  } | null;
  // /bake only: how many delete snapshots survived the bake. Normally 0 — bake
  // clears the undo history — but a delete that lands after the compaction
  // starts a fresh one. The renderer's `pendingDeletes` stack indexes that same
  // history for `reset_edits`, so it truncates to this length instead of
  // assuming the bake absorbed everything.
  deleted_history_len?: number;
  // /bake only: what `pendingDeletedCount` becomes once this octree is
  // installed. 0 unless an edit raced the build.
  pending_deleted_count?: number;
}

/**
 * Load a source cloud into an in-RAM backend session and build its first
 * (derived) octree for the editable octree flow:
 * the returned `cache_id` streams to the GPU, but edits and
 * downstream ops route through `session_id`. The wizard `columnPlan` is honored
 * once here and carried for the life of the session (no re-auto-detect on edit).
 */
export async function createCloudSession(
  filePath: string,
  asciiFormat?: string | null,
  columnPlan?: ColumnPlan | null,
  worldShift?: [number, number, number] | null,
  // Far-field distance (m) for miss auto-detection's distance fallback. Sourced
  // from AppSettings.missDistanceThreshold by the importer; null → backend's
  // 1001 m default. Only used when the scan has no is_miss/target_index signal.
  missDistanceThreshold?: number | null,
  // Scanner head position [x, y, z] in true-world coords, when known — e.g. the
  // <origin> of an imported Helios scan XML bundle. Lets the backend reproject
  // sky/miss points onto the thin display shell (the miss octree) instead of
  // leaving them at far-field, matching a fresh synthetic scan. null when the
  // source carries no scanner geometry.
  origin?: [number, number, number] | null,
  // Abort the import. Pair with `cancelRun(runId)` so the backend stops and
  // frees its memory rather than finishing the work into the void.
  signal?: AbortSignal,
  // Per-stage progress from the endpoint's PHP1 markers.
  onProgress?: BinaryFrameProgress,
  // Receives the backend run id (first marker) — the /api/cancel/{id} target.
  onRunId?: (runId: string) => void,
  // Scalar slugs the wizard's Import checkboxes excluded. Only meaningful for
  // in-file formats (LAS/LAZ/PLY/PCD/E57/PTX) — an ASCII skip travels inside
  // `columnPlan` as role 'skip' and never reaches here.
  droppedSlugs?: string[] | null,
  // Role reassignments from the wizard, `{source_slug: role}`. Only the columns
  // the user actually changed; an in-file format's auto-detection is otherwise
  // untouched. Empty/undefined → the previous behavior exactly.
  roleOverrides?: Record<string, string> | null,
  // The length unit the SOURCE file's coordinates are in, from the wizard.
  // The backend SCALES positions to meters by this at import — before the world
  // shift and before the intermediate LAS write — so it is a scale factor, not
  // a label. undefined/null/'m' means no scaling, which is exactly what every
  // import did before units existed.
  sourceUnits?: string | null,
  // `{source_slug: label}` — in-file scalar columns the user renamed in the
  // wizard. Display-only: the slug stays the file's own.
  scalarLabels?: Record<string, string> | null,
): Promise<CloudSessionMetadata> {
  try {
    // The endpoint streams PHP1 progress markers ahead of its JSON tail, so it
    // needs the streaming reader. That also replaces the old hand-rolled 300 s
    // timeout: fetchJsonWithProgress refreshes its timeout on every chunk, so a
    // legitimately slow (but actively streaming) import is no longer aborted
    // mid-flight the way a >5 min import used to be.
    const meta = await fetchJsonWithProgress<CloudSessionMetadata & { error?: string }>(
      '/api/cloud/session/create',
      {
        source_path: filePath,
        ascii_format: asciiFormat ?? null,
        column_plan: columnPlan ? columnPlanToPayload(columnPlan) : null,
        world_shift: worldShift ?? null,
        miss_distance_threshold: missDistanceThreshold ?? null,
        origin: origin ?? null,
        drop_slugs: droppedSlugs?.length ? droppedSlugs : null,
        role_overrides: roleOverrides && Object.keys(roleOverrides).length
          ? roleOverrides : null,
        source_units: sourceUnits ?? null,
        scalar_labels: scalarLabels && Object.keys(scalarLabels).length
          ? scalarLabels : null,
      },
      signal,
      600000,
      onProgress,
      onRunId,
    );
    // Failures raised after the response opened can't be an HTTP error status —
    // the backend reports them in the JSON tail instead (a truncated body would
    // otherwise surface as "Unexpected end of JSON input").
    if (meta.error) throw new Error(meta.error);
    return meta;
  } catch (error) {
    // A cancel is not a failure: rethrow it untouched so callers can identify it
    // by type. describeBackendError would mangle it into a generic backend
    // error and every cancel would raise an error toast.
    if (error instanceof ScanCanceledError) throw error;
    console.error('create_cloud_session failed:', error);
    throw describeBackendError(error, 'Import');
  }
}

/** One scan position of a multi-scan source, as returned by createCloudSessions. */
export interface CloudScanPosition {
  /** Index within the file (0-based). */
  scan_index: number;
  /** Display name — the file stem, suffixed with the position for multi-scan files. */
  name: string;
  /** Present unless this position failed; absent alongside `error`. */
  session?: CloudSessionMetadata;
  /** Why this one position failed. Its siblings still imported. */
  error?: string;
}

export interface CloudScanPositions {
  scans: CloudScanPosition[];
  scan_count: number;
}

/**
 * Import a source as one session PER SCAN POSITION.
 *
 * The plural sibling of {@link createCloudSession}. A multi-scan E57 or
 * multi-block PTX holds several genuinely separate acquisitions, and a scan is
 * defined by its pose — merging them leaves one origin standing in for all of
 * them, which breaks the LAD inversion (it takes a single scanner origin), puts
 * the sky/miss display shell around the wrong center, and makes the per-scan
 * row/column rasters collide.
 *
 * Every other format comes back as a one-element list, so callers have a single
 * shape to handle rather than branching on the extension.
 */
export async function createCloudSessions(
  filePath: string,
  asciiFormat?: string | null,
  columnPlan?: ColumnPlan | null,
  worldShift?: [number, number, number] | null,
  missDistanceThreshold?: number | null,
  origin?: [number, number, number] | null,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
  // See createCloudSession: in-file formats only; ASCII skips ride the plan.
  droppedSlugs?: string[] | null,
  // See createCloudSession: the SOURCE unit the backend scales positions by at
  // create. Every position in a multi-scan file shares it — they come from one
  // file, so one declared unit.
  sourceUnits?: string | null,
  // See createCloudSession. Both apply to every position: they come from one
  // file, so one schema. Before these were threaded, the wizard computed them
  // and every octree import (which comes through here) silently dropped them.
  roleOverrides?: Record<string, string> | null,
  scalarLabels?: Record<string, string> | null,
): Promise<CloudScanPosition[]> {
  try {
    const res = await fetchJsonWithProgress<CloudScanPositions & { error?: string }>(
      '/api/cloud/session/create-multi',
      {
        source_path: filePath,
        ascii_format: asciiFormat ?? null,
        column_plan: columnPlan ? columnPlanToPayload(columnPlan) : null,
        world_shift: worldShift ?? null,
        miss_distance_threshold: missDistanceThreshold ?? null,
        origin: origin ?? null,
        drop_slugs: droppedSlugs?.length ? droppedSlugs : null,
        source_units: sourceUnits ?? null,
        role_overrides: roleOverrides && Object.keys(roleOverrides).length
          ? roleOverrides : null,
        scalar_labels: scalarLabels && Object.keys(scalarLabels).length
          ? scalarLabels : null,
      },
      signal,
      600000,
      onProgress,
      onRunId,
    );
    if (res.error) throw new Error(res.error);
    return res.scans ?? [];
  } catch (error) {
    if (error instanceof ScanCanceledError) throw error;
    console.error('create_multi_cloud_session failed:', error);
    throw describeBackendError(error, 'Import');
  }
}

/**
 * Mark points inside `region` as deleted on a cloud session. Instant — sets the
 * in-RAM mask and records the region for bake replay; does NOT rebuild the
 * octree. The renderer mirrors the deletion on the GPU clip-volume stack so the
 * viewport updates immediately. Returns counts only.
 */
export async function deleteCloudRegion(
  sessionId: string,
  region: CropOctreeRegion,
): Promise<CloudSessionEditResult> {
  const baseUrl = getBackendUrl();
  try {
    const response = await fetch(
      `${baseUrl}/api/cloud/session/${sessionId}/delete_region`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ region }),
      },
    );
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }
    return (await response.json()) as CloudSessionEditResult;
  } catch (error) {
    console.error('delete_cloud_region failed:', error);
    throw error;
  }
}

/** What `/resample` should keep: a random fraction, or one point per voxel. */
export type ResampleSpec =
  | { mode: 'random'; fraction: number; seed?: number }
  | { mode: 'voxel'; voxel_size: number };

export interface SessionResampleResult {
  session_id: string;
  /** Surviving hit points before / after the resample (misses never change). */
  hits_before: number;
  hits_after: number;
  committed: boolean;
  remaining_count?: number;
  pending_deleted_count?: number;
  total_count?: number;
}

/**
 * Thin a cloud session: mark the points a resample drops as deleted. Instant —
 * mask only; the caller bakes to rebuild the octree. `dryRun` reports the
 * before/after counts without changing anything (the panel's estimate).
 */
export async function sessionResample(
  sessionId: string,
  spec: ResampleSpec,
  dryRun = false,
): Promise<SessionResampleResult> {
  const baseUrl = getBackendUrl();
  const response = await fetch(`${baseUrl}/api/cloud/session/${sessionId}/resample`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...spec, dry_run: dryRun }),
  });
  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
  }
  return (await response.json()) as SessionResampleResult;
}

/**
 * Undo: restore the deleted mask to an earlier snapshot, keeping the first
 * `editCount` committed deletes and discarding the rest. Omit `editCount` to
 * clear all deletions. Returns counts only — no rebuild.
 */
export async function resetCloudEdits(
  sessionId: string,
  editCount?: number,
): Promise<CloudSessionEditResult> {
  const baseUrl = getBackendUrl();
  try {
    const response = await fetch(
      `${baseUrl}/api/cloud/session/${sessionId}/reset_edits`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ edit_count: editCount ?? null }),
      },
    );
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }
    return (await response.json()) as CloudSessionEditResult;
  } catch (error) {
    console.error('reset_cloud_edits failed:', error);
    throw error;
  }
}

/** One replayable label edit. Mirrors LabelStroke in backend-api/main.py. */
export interface LabelStrokeRequest {
  region: CropOctreeRegion;
  to_class: number;
  /** Omit for "any visible" — no class gate. */
  from_classes?: number[];
  /** Hidden and locked classes: never repainted, whatever the From gate says. */
  exclude_classes?: number[];
  /** Cross-section the stroke was drawn in; ANDed with `region`. */
  slab?: CropOctreeRegion;
  /** Front-surface limit (lib/frontSurface), ANDed with `region`. */
  depth_limit?: DepthLimit;
  /** Limiting box, ANDed with `region`. */
  limit_box?: CropOctreeRegion;
  /** Pre-label: per-point class from another column (see LabelStroke.fromColumn). */
  from_column?: { slug: string; map?: Record<string, number> };
  stroke_id: string;
}

export interface LabelStrokeResult {
  stroke_id: string;
  selected_count: number;
  changed_count: number;
}

export interface LabelRegionResult {
  session_id: string;
  slug: string;
  created_column: boolean;
  applied: LabelStrokeResult[];
  /** value -> count, over EDITABLE points only (no deleted rows, no misses). */
  class_counts: Record<string, number>;
  value_range: [number, number];
  /** Surviving history length — the renderer trims its stroke list to match. */
  label_edit_count: number;
}

/**
 * Repaint points. Instant: mutates the in-RAM label column with NO octree
 * rebuild, so the viewport relies on the renderer's client-side label overlay
 * until an explicit commit.
 *
 * Strokes are applied IN ORDER and atomically, so a whole brush drag goes in
 * one call rather than one request per stamp.
 */
export async function labelCloudRegion(
  sessionId: string,
  strokes: LabelStrokeRequest[],
  slug?: string,
  label?: string,
): Promise<LabelRegionResult> {
  const baseUrl = getBackendUrl();
  try {
    const response = await fetch(
      `${baseUrl}/api/cloud/session/${sessionId}/label_region`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ strokes, ...(slug ? { slug } : {}), ...(label ? { label } : {}) }),
      },
    );
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }
    return (await response.json()) as LabelRegionResult;
  } catch (error) {
    console.error('label_cloud_region failed:', error);
    throw error;
  }
}

/** One place where a column's unlabeled points gather (session frame). */
export interface UnlabeledCluster {
  count: number;
  center: [number, number, number];
  min: [number, number, number];
  max: [number, number, number];
}

/**
 * Where the column's still-unlabeled points are: connected groups on a coarse
 * grid, largest first, for the label tool to step the camera through.
 */
export async function getUnlabeledClusters(
  sessionId: string, slug?: string,
): Promise<{ total: number; estimated?: boolean; clusters: UnlabeledCluster[] }> {
  const q = slug ? `?slug=${encodeURIComponent(slug)}` : '';
  const response = await fetch(
    `${getBackendUrl()}/api/cloud/session/${sessionId}/unlabeled_clusters${q}`);
  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
  }
  return response.json();
}

/** How many points carry `value` in column `slug`, and their bounds (session
 *  coordinates) — for framing an instance. */
export async function getLabelExtent(
  sessionId: string, slug: string, value: number,
): Promise<{ count: number; min: [number, number, number]; max: [number, number, number] }> {
  const q = `?slug=${encodeURIComponent(slug)}&value=${value}`;
  const response = await fetch(`${getBackendUrl()}/api/cloud/session/${sessionId}/label_extent${q}`);
  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
  }
  return response.json();
}

/**
 * The label tool's click-to-pick: the piece of the cloud at `seed` (session
 * coordinates), as a `voxel_set` region ready to send as a label stroke.
 * `size` null = automatic; the reply carries the size used.
 */
export async function segmentPick(
  sessionId: string,
  body: { seed: [number, number, number]; mode: 'pieces' | 'connected'; size?: number | null; grow?: boolean },
): Promise<{ size: number; segments: number; region: VoxelSetRegion; voxels: number; points: number }> {
  const response = await fetch(`${getBackendUrl()}/api/cloud/session/${sessionId}/segment_pick`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...body, size: body.size ?? null }),
  });
  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
  }
  return response.json();
}

/**
 * Read the current per-class counts without changing anything. Used to populate
 * the class list the moment the labeling tool opens — the renderer cannot
 * derive these itself because they exclude deleted rows and sky/miss points.
 */
export async function getCloudLabelSummary(
  sessionId: string,
  slug?: string,
): Promise<Omit<LabelRegionResult, 'created_column' | 'applied'>> {
  const baseUrl = getBackendUrl();
  const q = slug ? `?slug=${encodeURIComponent(slug)}` : '';
  try {
    const response = await fetch(
      `${baseUrl}/api/cloud/session/${sessionId}/label_summary${q}`,
    );
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }
    return await response.json();
  } catch (error) {
    console.error('get_cloud_label_summary failed:', error);
    throw error;
  }
}

/**
 * Undo: roll the label column back, keeping the first `editCount` edits. Omit
 * to clear all labeling on the slug. No rebuild.
 */
export async function resetCloudLabelEdits(
  sessionId: string,
  editCount?: number,
  slug?: string,
  // Preferred for a GLOBAL undo: the stroke ids still surviving in the renderer,
  // NEWEST FIRST. The session keeps up to the first one it recognizes.
  //
  // A count cannot express this: the renderer's list counts user gestures while
  // the backend history counts recorded changes, and a gesture that painted
  // nothing is never recorded, so the two legitimately diverge. The stroke id is
  // the join key between them. An empty list means keep nothing. Takes
  // precedence over `editCount` server-side.
  undoAfterStrokeIds?: string[],
): Promise<Omit<LabelRegionResult, 'created_column' | 'applied'>> {
  const baseUrl = getBackendUrl();
  try {
    const response = await fetch(
      `${baseUrl}/api/cloud/session/${sessionId}/reset_label_edits`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          ...(editCount === undefined ? {} : { edit_count: editCount }),
          ...(slug ? { slug } : {}),
          ...(undoAfterStrokeIds === undefined
            ? {} : { undo_after_stroke_ids: undoAfterStrokeIds }),
        }),
      },
    );
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }
    return await response.json();
  } catch (error) {
    console.error('reset_cloud_label_edits failed:', error);
    throw error;
  }
}

/**
 * Bake the label column into the octree so it colors without the client-side
 * overlay. One PotreeConverter run — the slow step.
 *
 * DISPLAY ONLY: every backend op reads the in-RAM arrays, so split / filter /
 * extract / LAS export already see fresh labels with no commit. Do not call
 * this defensively before those.
 */
export async function commitCloudLabels(
  sessionId: string,
  slug?: string,
  options?: {
    // Cancelable like bake: the refresh queue's Cancel aborts the fetch and
    // POSTs /api/cancel/{run_id}, which kills the PotreeConverter child.
    signal?: AbortSignal;
    onRunId?: (runId: string) => void;
  },
): Promise<OctreeMetadata & { slug: string; class_counts: Record<string, number> }> {
  try {
    return await fetchJsonWithProgress(
      `/api/cloud/session/${sessionId}/commit_labels`,
      slug ? { slug } : {},
      options?.signal,
      600000,
      undefined,
      options?.onRunId,
    );
  } catch (error) {
    console.error('commit_cloud_labels failed:', error);
    throw error;
  }
}

/**
 * Permanently apply deletions: rebuild the octree from the survivors (one
 * PotreeConverter run) and clear the mask. The deliberately-slow step. Returns
 * the new octree metadata; `baked === false` when there were no deletions.
 *
 * `compact: false` is the background display refresh: the octree is rebuilt
 * the same way, but the deleted rows stay in the session under the mask. LAD
 * restores the deleted hits outside its voxel grid from those rows, so only an
 * explicit "Apply deletions" may remove them.
 */
export async function bakeCloudSession(
  sessionId: string,
  options?: {
    compact?: boolean;
    signal?: AbortSignal;
    // PotreeConverter progress for a status pill. Bake is the deliberately-slow
    // step (a full octree rebuild), so the caller needs one.
    onProgress?: BinaryFrameProgress;
    onRunId?: (runId: string) => void;
  },
): Promise<CloudSessionBakeResult> {
  try {
    return await fetchJsonWithProgress<CloudSessionBakeResult>(
      `/api/cloud/session/${sessionId}/bake${options?.compact === false ? '?compact=false' : ''}`,
      {},
      options?.signal,
      600000,
      options?.onProgress,
      options?.onRunId,
    );
  } catch (error) {
    console.error('bake_cloud_session failed:', error);
    throw error;
  }
}

/**
 * Apply a spatial + scalar filter to a session by deleting the excluded points
 * (operates on the in-RAM arrays; no source file read). `rebuild` true rebuilds
 * the octree from the survivors and returns its metadata.
 */
export async function sessionFilter(
  sessionId: string,
  options: {
    region?: CropOctreeRegion | null;
    scalarFilters?: ScalarFilter[] | null;
    rebuild?: boolean;
    // Applying a filter reconverts the octree — a minute-scale job on a large
    // plot — so the caller needs a status pill and a REAL cancel. `onRunId`
    // surfaces the backend run id so the pill can POST /api/cancel/{run_id},
    // which hard-kills the PotreeConverter child; aborting the signal alone
    // would only detach this fetch and leave the work running.
    signal?: AbortSignal;
    onProgress?: BinaryFrameProgress;
    onRunId?: (runId: string) => void;
  },
): Promise<CloudSessionBakeResult & { rebuilt: boolean; remaining_count?: number; deleted_count?: number; total_count?: number }> {
  try {
    // With `rebuild: false` the response carries the counts only
    // (`remaining_count` / `deleted_count` / `total_count`, `rebuilt: false`)
    // and no octree fields — the caller keeps drawing through its mask and
    // hands the rebuild to the background refresh queue.
    return await fetchJsonWithProgress<CloudSessionBakeResult & { rebuilt: boolean; remaining_count?: number; deleted_count?: number; total_count?: number }>(
      `/api/cloud/session/${sessionId}/filter`,
      {
        region: options.region ?? null,
        scalar_filters: options.scalarFilters ?? null,
        rebuild: options.rebuild ?? true,
      },
      options.signal,
      600000,
      options.onProgress,
      options.onRunId,
    );
  } catch (error) {
    console.error('session_filter failed:', error);
    throw error;
  }
}

export type SessionTransformResult = CloudSessionBakeResult & {
  octree_posed?: boolean;
  // Outlier-resistant ground level of the MOVED surviving hits (see
  // `_robust_ground_z` in main.py), in the session's stored frame — the same
  // frame and meaning as the import-time `ground_z`. Recomputed because a flip
  // cannot be carried through the matrix: the old ground point ends up on top.
  // null on a degenerate cloud; absent from a backend that predates it, in which
  // case callers fall back to `transformGroundZ`.
  ground_z?: number | null;
};

/**
 * Apply a rigid 4x4 transform (ROW-MAJOR, world-frame — the layout an ICP
 * registration returns) to a session's geometry in place. Moves an octree-backed
 * cloud whose points live in the backend session, not in the renderer's (empty)
 * in-RAM array — used by the Transformation tool and by cloud-to-cloud ICP.
 *
 * `octreeMode`:
 *   'rebuild' — return a CURRENT octree. A rotation reconverts (~83 s on a
 *            10 M-point scan); a translation takes the in-place rewrite.
 *   'pose'    — leave the octree ALONE: the geometry still moves
 *            (so every compute path is correct at once) and the existing octree is
 *            returned with `octree_posed: true`, for the renderer to pose.
 *
 * The backend decides which happened — it already classifies the matrix, and a
 * second epsilon on this side is how the two drift apart.
 */
export async function sessionTransform(
  sessionId: string,
  matrix: number[],
  octreeMode: 'rebuild' | 'pose' = 'rebuild',
): Promise<SessionTransformResult> {
  try {
    return await fetchJsonWithProgress<SessionTransformResult>(
      `/api/cloud/session/${sessionId}/transform?keepalive=1`,
      { matrix, octree_mode: octreeMode }, undefined, SESSION_OP_IDLE_TIMEOUT_MS);
  } catch (error) {
    console.error('session_transform failed:', error);
    throw error;
  }
}

/**
 * Rebuild a session's octree(s) from its CURRENT geometry, discharging a deferred
 * transform so the renderer can drop its stored pose.
 *
 * Called before any operation that ships a SCREEN-SPACE region (lasso crop, erase,
 * label brush): those freeze a camera looking at the posed octree and the backend
 * replays it against session positions, so the two frames have to agree first.
 * Compute and export never need this — they read the session arrays directly.
 *
 * Slow by nature (a full PotreeConverter run), hence the long timeout.
 */
export async function rebuildSessionOctree(
  sessionId: string,
): Promise<CloudSessionBakeResult & { octree_posed?: boolean }> {
  try {
    return await fetchJsonWithProgress<CloudSessionBakeResult & { octree_posed?: boolean }>(
      `/api/cloud/session/${sessionId}/rebuild_octree?keepalive=1`,
      {}, undefined, SESSION_OP_IDLE_TIMEOUT_MS);
  } catch (error) {
    console.error('rebuild_octree failed:', error);
    throw error;
  }
}

/** Result of a session split: the kept side (this session) + an optional new
 * leftover session, both with fresh octree metadata. Built entirely from the
 * in-RAM arrays (no source file read). */
export interface CloudSessionSplitResult {
  session_id: string;
  kept: OctreeMetadata & { point_count: number; cache_id: string };
  leftover: (OctreeMetadata & { session_id: string; point_count: number; cache_id: string }) | null;
}

/**
 * Split a session by a spatial+scalar filter: keep the passing points on this
 * session, move the excluded points to a NEW leftover session. Both octrees are
 * rebuilt from the in-RAM arrays — no source file read.
 */
export async function sessionSplit(
  sessionId: string,
  options: {
    region?: CropOctreeRegion | null;
    scalarFilters?: ScalarFilter[] | null;
    // A split builds an octree for EACH side, so it is one of the crop paths
    // that still costs real time. Chained onto the timeout controller so the
    // crop pill's Cancel abandons the run instead of only the loop after it.
    signal?: AbortSignal;
  },
): Promise<CloudSessionSplitResult> {
  try {
    return await fetchJsonWithProgress<CloudSessionSplitResult>(
      `/api/cloud/session/${sessionId}/split?keepalive=1`,
      { region: options.region ?? null, scalar_filters: options.scalarFilters ?? null },
      options.signal, SESSION_OP_IDLE_TIMEOUT_MS);
  } catch (error) {
    console.error('session_split failed:', error);
    throw error;
  }
}

/** Extract the filter-selected points into a NEW child session, leaving the
 * parent unchanged. Built from the in-RAM arrays — no source file read. Returns
 * the child's octree metadata, or null `extracted` when the selection is empty. */
export async function sessionExtract(
  sessionId: string,
  options: {
    region?: CropOctreeRegion | null;
    scalarFilters?: ScalarFilter[] | null;
    // See sessionSplit: extract builds the child's octree, so a retained crop
    // over several scans is cancelable through this.
    signal?: AbortSignal;
  },
): Promise<{ session_id: string; extracted: (OctreeMetadata & { session_id: string; point_count: number; cache_id: string }) | null }> {
  try {
    return await fetchJsonWithProgress(
      `/api/cloud/session/${sessionId}/extract?keepalive=1`,
      { region: options.region ?? null, scalar_filters: options.scalarFilters ?? null },
      options.signal, SESSION_OP_IDLE_TIMEOUT_MS);
  } catch (error) {
    console.error('session_extract failed:', error);
    throw error;
  }
}

/** One column's values in session ROW order — what the octree overlay looks
 * tile rows up in (see octreeOverlayColumns.ts). `token` must still be the
 * column's current one: a stale token rejects with `status` 409, and a session
 * that is gone with 404, either of which the caller answers by rebuilding. */
export async function fetchSessionColumn(
  sessionId: string, slug: string, token: string,
): Promise<ArrayLike<number>> {
  const url = `${getBackendUrl()}/api/cloud/session/${sessionId}/column/${encodeURIComponent(slug)}`
    + `?token=${encodeURIComponent(token)}`;
  const response = await fetch(url);
  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw Object.assign(
      new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`),
      { status: response.status },
    );
  }
  const buf = await response.arrayBuffer();
  switch (response.headers.get('X-Column-Dtype')) {
    case 'uint8': return new Uint8Array(buf);
    case 'int8': return new Int8Array(buf);
    case 'uint16': return new Uint16Array(buf);
    case 'int16': return new Int16Array(buf);
    case 'uint32': return new Uint32Array(buf);
    case 'int32': return new Int32Array(buf);
    default: return new Float32Array(buf);
  }
}

/** Several columns' values at a tile's rows (see octreeOverlayColumns.ts):
 * float32, one block of `rows.length` per slug, in `slugs` order. Rejects
 * with `status` 409 (a column changed) or 404 (session or column gone). */
export async function fetchSessionColumnRows(
  sessionId: string, slugs: string[], tokens: string[], rows: Uint32Array,
): Promise<Float32Array> {
  const q = `slugs=${encodeURIComponent(slugs.join(','))}&tokens=${encodeURIComponent(tokens.join(','))}`;
  const response = await fetch(`${getBackendUrl()}/api/cloud/session/${sessionId}/column_rows?${q}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/octet-stream' },
    body: rows,
  });
  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw Object.assign(
      new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`),
      { status: response.status },
    );
  }
  return new Float32Array(await response.arrayBuffer());
}

/** Metadata for one child session produced by {@link sessionExtractByColumn}. */
export type SessionExtractChild = OctreeMetadata & {
  value: number;         // the distinct column value this child was sliced for (e.g. tree id)
  session_id: string;
  point_count: number;
  cache_id: string;
  // True when the child has no octree of its own and `cache_id` is the PARENT's:
  // the caller must mask it to `value` (see `buildChildren`).
  drawn_from_parent?: boolean;
};

/** Split a categorical column into ONE child session per distinct value (parent
 * untouched) in a SINGLE backend call — the server slices every subset under one
 * lock and builds their octrees concurrently. This is the batch form of
 * {@link sessionExtract}: for a per-tree split of ~100 trees it replaces ~100
 * serial round-trips (one octree build each) with one call whose builds run in
 * parallel. `excludeValues` defaults to [0] (ground/miss/unassigned).
 * `includeMisses` duplicates the parent's sky/miss points onto every child, the
 * way single-shot {@link sessionExtract} always does — needed for a two-way
 * ground/plant split (LAD's transmission denominator), deliberately off for a
 * per-tree split where it would copy the miss shell onto every tree. */
export async function sessionExtractByColumn(
  sessionId: string,
  slug: string,
  options?: {
    excludeValues?: number[];
    includeMisses?: boolean;
    // Rebuild the PARENT's octree in the same concurrent pool as the children.
    // Pairs with `defer_octree` on the segmentation call, so the parent's
    // rebuild — the biggest single cost of classify-then-split — overlaps the
    // children's instead of running alone to completion first.
    rebuildParent?: boolean;
    // false: build no child octrees; each child comes back `drawn_from_parent`,
    // pointing at the parent's octree, and the caller masks it to its class
    // until an edit builds it its own. Needs the parent's octree current and
    // carrying `slug` — when it isn't, the backend refuses (409) and this falls
    // back to building the children, so the caller never has to care.
    buildChildren?: boolean;
    signal?: AbortSignal;
    // Per-child build progress ("Building 7 of 42 clouds…"). The split is a
    // minute-scale op on a large plot, so the caller needs a status pill.
    onProgress?: BinaryFrameProgress;
    onRunId?: (runId: string) => void;
  },
): Promise<{ session_id: string; children: SessionExtractChild[]; parent?: OctreeMetadata & { session_id: string; point_count: number; cache_id: string } }> {
  type Result = { session_id: string; children: SessionExtractChild[];
    parent?: OctreeMetadata & { session_id: string; point_count: number; cache_id: string };
    error?: string };
  const call = (buildChildren: boolean) => fetchJsonWithProgress<Result>(
    `/api/cloud/session/${sessionId}/extract_by_column`,
    { slug, exclude_values: options?.excludeValues ?? null,
      include_misses: options?.includeMisses ?? false,
      rebuild_parent: options?.rebuildParent ?? false,
      build_children: buildChildren },
    options?.signal,
    600000,
    options?.onProgress,
    options?.onRunId,
  );
  try {
    const wantBuild = options?.buildChildren ?? true;
    let result: Result;
    try {
      result = await call(wantBuild);
    } catch (err) {
      if (wantBuild || (err as { status?: number }).status !== 409) throw err;
      result = await call(true);
    }
    // A build that failed mid-stream reports in the JSON tail (the response is
    // already a 200 by then), so surface it as a real error rather than
    // silently returning zero children.
    if (result.error) throw new Error(result.error);
    return result;
  } catch (error) {
    console.error('session_extract_by_column failed:', error);
    throw error;
  }
}

/** Copy a session's surviving points into a NEW independent session (parent
 * untouched) and build its octree. The keep-everything case of extract — a pure
 * array copy, no source file read, so wizard customizations are preserved.
 * Returns the copy's octree metadata. */
export async function duplicateCloudSession(
  sessionId: string,
): Promise<{ session_id: string; duplicate: (OctreeMetadata & { session_id: string; point_count: number; cache_id: string }) | null }> {
  try {
    return await fetchJsonWithProgress(
      `/api/cloud/session/${sessionId}/duplicate?keepalive=1`,
      {}, undefined, SESSION_OP_IDLE_TIMEOUT_MS);
  } catch (error) {
    console.error('duplicate_cloud_session failed:', error);
    throw error;
  }
}

/** Concatenate the surviving points of >=2 cloud sessions into one NEW session
 * and build its octree (the "Stitch Clouds" merge). Reconciles differing global
 * shifts and unions scalar extra-dim columns server-side — no source file read,
 * and (critically) no reliance on the renderer's flat `positions`, which is empty
 * for octree-backed clouds. Returns the merged octree metadata.
 *
 * Streams PHP1 progress ahead of its JSON tail and is cancelable (`signal` +
 * `onRunId` → POST /api/cancel/{runId}). The deadline is an IDLE deadline:
 * fetchJsonWithProgress refreshes it on every chunk and the backend sends a
 * keepalive at least every 5 s, so a merge that is still working is never cut
 * off. It used to be a fixed 5 minutes for the whole request, which issue #7's
 * 354 M-point stitch (9.3 min) could not meet — the backend finished a result
 * the renderer had already thrown away.
 *
 * Throws CostWarningError when the backend wants confirmation first; resend
 * with `acknowledgeCost`. */
export async function sessionMerge(
  sessionIds: string[],
  options?: {
    includeMisses?: boolean;
    acknowledgeCost?: boolean;
    signal?: AbortSignal;
    onProgress?: BinaryFrameProgress;
    onRunId?: (runId: string) => void;
  },
): Promise<{ merged: OctreeMetadata & { session_id: string; point_count: number; cache_id: string; world_shift?: [number, number, number] | null; source_units?: string | null; source_unit_scale?: number | null; has_misses?: boolean; miss_octree_cache_id?: string | null }; warnings?: string[] }> {
  try {
    return await fetchJsonWithProgress(
      '/api/cloud/session/merge',
      {
        session_ids: sessionIds,
        include_misses: options?.includeMisses ?? true,
        acknowledge_cost: options?.acknowledgeCost ?? false,
      },
      options?.signal,
      600000,
      options?.onProgress,
      options?.onRunId,
    );
  } catch (error) {
    // A confirmation prompt and a user cancel are not failures to describe.
    if (error instanceof CostWarningError || error instanceof ScanCanceledError) throw error;
    if (options?.signal?.aborted) throw error;
    console.error('session_merge failed:', error);
    throw describeBackendError(error, 'Stitch');
  }
}

/** Run CSF ground segmentation on the session's in-RAM points, append a
 * `ground_class` column, and rebuild the octree from the arrays (no file read). */
export async function sessionSegmentGround(
  sessionId: string,
  // `acknowledge_cost` confirms a run the backend answered 409 with a cost
  // advisory for (a `CostWarningError` on the first attempt).
  params: { cloth_resolution?: number; rigidness?: number; class_threshold?: number; iterations?: number; slope_smooth?: boolean; auto_class_threshold?: boolean; defer_octree?: boolean; acknowledge_cost?: boolean },
  signal?: AbortSignal,
): Promise<CloudSessionBakeResult & { class_threshold_used?: number; class_threshold_method?: string; octree_deferred?: boolean }> {
  return postSegment<CloudSessionBakeResult & { class_threshold_used?: number; class_threshold_method?: string; octree_deferred?: boolean }>(
    `/api/cloud/session/${sessionId}/segment_ground`, params, signal);
}

/** Run wood/leaf segmentation on the session's in-RAM points, append a
 * `wood_class` column (1=wood, 2=leaf), and rebuild the octree from the arrays
 * (no file read). Pass segment_wood tuning params. */
export async function sessionSegmentWood(
  sessionId: string,
  params: { k_min?: number; k_max?: number; k_step?: number; wood_bias?: number; reg_k?: number; reg_iters?: number; min_speckle?: number; voxel_size?: number; method?: WoodSegMethod; backbone_support?: number; model_id?: string; reflectance_weight_max?: number; scalar_slug?: string; defer_octree?: boolean },
  signal?: AbortSignal,
): Promise<CloudSessionBakeResult & { octree_deferred?: boolean }> {
  return postSegment<CloudSessionBakeResult & { octree_deferred?: boolean }>(`/api/cloud/session/${sessionId}/segment_wood`, params, signal, 600000);
}

/** Plant organs on the session's in-RAM HIT points: appends `plant_organ` and
 * `leaflet_id` columns and rebuilds the octree from the arrays (no file read). */
export async function sessionSegmentOrgans(
  sessionId: string,
  params: { units?: OrganUnits; model_id?: string },
  signal?: AbortSignal,
): Promise<CloudSessionBakeResult & OrganSegmentationCounts> {
  return postSegment<CloudSessionBakeResult & OrganSegmentationCounts>(
    `/api/cloud/session/${sessionId}/segment_organs`, params, signal, 600000);
}

/** Estimate per-point normals on the session's in-RAM points, append the
 * `nx`/`ny`/`nz`/`curvature`/`verticality` columns, and rebuild the octree from
 * the arrays (no file read).
 *
 * 10-minute deadline: the compute runs ~0.45 M pts/s tiled across a spawn pool
 * (measured on 12 cores), so a 100 M-point cloud is a few minutes of estimation
 * plus a multi-minute octree rebuild — unless `defer_octree` hands that rebuild
 * to the background queue, which the caller does above 5 M points. */
export async function sessionComputeNormals(
  sessionId: string,
  // `acknowledge_cost` confirms a run the backend answered 409 with a cost
  // advisory for (a `CostWarningError` on the first attempt).
  params: { k?: number; radius?: number | null; orientation?: string; viewpoint?: number[] | null; defer_octree?: boolean; acknowledge_cost?: boolean },
  signal?: AbortSignal,
): Promise<CloudSessionBakeResult & { analyzed_points?: number; columns?: string[]; orientation?: string; orientation_source?: string; k_used?: number; tiled?: boolean; workers?: number; octree_deferred?: boolean }> {
  return postSegment<CloudSessionBakeResult & { analyzed_points?: number; columns?: string[]; orientation?: string; orientation_source?: string; k_used?: number; tiled?: boolean; workers?: number; octree_deferred?: boolean }>(
    `/api/cloud/session/${sessionId}/compute_normals`, params, signal, 600000);
}

/** Whether a session carries normals and whether they predate a later edit.
 * Cheap (two dict lookups on the backend), so the panel can call it on open. */
export async function sessionNormalsStatus(
  sessionId: string,
  signal?: AbortSignal,
): Promise<{ session_id: string; has_normals: boolean; columns: string[]; stale: boolean }> {
  const response = await fetch(
    `${getBackendUrl()}/api/cloud/session/${sessionId}/normals_status`, { signal });
  if (!response.ok) throw new Error(`HTTP ${response.status}: ${response.statusText}`);
  return await response.json();
}

// ── Scalar fields: arithmetic, statistics, management ───────────────────────

/** One entry of the cloud's scalar-field vocabulary. */
export interface ScalarFieldInfo {
  slug: string;
  label: string;
  /** `extra` — a real per-point column. `builtin` — x/y/z/intensity, readable
   *  in an expression but not a row that can be renamed or deleted. */
  kind: 'extra' | 'builtin';
  /** False for built-ins and for columns other tools read by name (is_miss,
   *  the class columns, the normals contract). Drives the ⋮ menu. */
  editable: boolean;
  reserved: boolean;
  /** The formula this field was derived from, when the calculator made it. */
  expression?: string | null;
}

/** Summary statistics + histogram for one field, measured over the points that
 *  are alive AND real returns — the same mask the colorbar uses. */
export interface ScalarFieldStats {
  count: number;
  finite_count: number;
  nan_count: number;
  inf_count: number;
  min?: number;
  max?: number;
  mean?: number;
  std?: number;
  median?: number;
  p1?: number;
  p5?: number;
  p25?: number;
  p75?: number;
  p95?: number;
  p99?: number;
  histogram?: {
    bin_edges: number[];
    counts: number[];
    below_count: number;
    above_count: number;
    degenerate: boolean;
  };
}

export interface ScalarFieldListResult {
  session_id: string;
  fields: ScalarFieldInfo[];
  point_count: number;
  /** Alive AND a real return — what the statistics are measured over. */
  visible_count: number;
  functions: string[];
  aggregates: string[];
  constants: string[];
}

/** The cloud's scalar-field vocabulary + the expression grammar it accepts.
 *  Metadata only, so the panel can call it on open and after every mutation. */
export async function listScalarFields(
  sessionId: string,
  signal?: AbortSignal,
): Promise<ScalarFieldListResult> {
  const response = await fetch(
    `${getBackendUrl()}/api/cloud/session/${sessionId}/scalar_fields`, { signal });
  if (!response.ok) throw new Error(`HTTP ${response.status}: ${response.statusText}`);
  return await response.json();
}

/** Pooled statistics for one field across several clouds.

 *  ONE distribution over the concatenation, not N side-by-side summaries. Each
 *  cloud is masked by its own alive-and-real-return rule BEFORE the pooling, so
 *  sky/miss points can never set the percentiles.
 *
 *  Coordinates (`x`/`y`/`z`) are refused with a 400 when more than one cloud is
 *  passed: every cloud stores them in its own frame, so pooling them would
 *  average positions that are not in the same frame. */
export interface ScalarFieldAggregateStatsResult {
  session_ids: string[];
  slug: string;
  /** The label of the first cloud that carries the field. */
  label: string;
  stats: ScalarFieldStats;
  /** Per-cloud surviving count and that cloud's own label for the field. */
  sources: Array<{ session_id: string; count: number; label: string }>;
  /** Clouds that turned out not to carry the field at all. */
  missing_session_ids: string[];
}

export async function scalarFieldStatsMulti(
  sessionIds: string[],
  slug: string,
  signal?: AbortSignal,
): Promise<ScalarFieldAggregateStatsResult> {
  const response = await fetch(`${getBackendUrl()}/api/cloud/scalar_fields/stats`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ session_ids: sessionIds, slug }),
    signal,
  });
  if (!response.ok) {
    // The 400s here are explanatory (the coordinate-frame refusal names why),
    // so surface the detail rather than a bare status line.
    let detail = '';
    try { detail = (await response.json())?.detail ?? ''; } catch { /* non-JSON body */ }
    throw new Error(detail || `HTTP ${response.status}: ${response.statusText}`);
  }
  return await response.json();
}

/** Statistics + histogram for one field. */
export async function scalarFieldStats(
  sessionId: string,
  slug: string,
  signal?: AbortSignal,
): Promise<{ session_id: string; slug: string; label: string; stats: ScalarFieldStats }> {
  const response = await fetch(
    `${getBackendUrl()}/api/cloud/session/${sessionId}/scalar_fields/`
    + `${encodeURIComponent(slug)}/stats`, { signal });
  if (!response.ok) throw new Error(`HTTP ${response.status}: ${response.statusText}`);
  return await response.json();
}

/** A 400 from the calculator, carrying the offset of the offending token so the
 *  panel can point at it instead of just printing the message. */
export class ExpressionError extends Error {
  readonly col?: number;
  constructor(message: string, col?: number) {
    super(message);
    this.name = 'ExpressionError';
    this.col = col;
  }
}

export interface ScalarFieldComputeResult extends Partial<CloudSessionBakeResult> {
  session_id: string;
  slug: string;
  label: string;
  expression: string;
  stats: ScalarFieldStats;
  nan_count: number;
  inf_count: number;
  octree_deferred?: boolean;
}

/**
 * Evaluate an expression into a new per-point column, then rebuild the octree.
 *
 * The backend is the only thing that ever parses or runs an expression; a 400
 * comes back as an `ExpressionError` with a column offset, and a 409 as the
 * usual `CostWarningError` the caller retries with `acknowledge_cost`.
 */
export async function computeScalarField(
  sessionId: string,
  params: {
    expression: string;
    slug: string;
    label?: string;
    overwrite?: boolean;
    defer_octree?: boolean;
    acknowledge_cost?: boolean;
  },
  signal?: AbortSignal,
): Promise<ScalarFieldComputeResult> {
  // Deliberately NOT `postSegment`. That helper flattens an error body to its
  // message string, which is right for every other tool but loses the `col`
  // offset this endpoint returns — and the offset is the difference between
  // "invalid syntax" and underlining the token the user mistyped. The 409
  // cost-warning branch is reproduced so the CostWarningError contract is
  // identical to every other compute tool's.
  const controller = new AbortController();
  const timeoutId = abortOnTimeout(controller, 600000,
    `/api/cloud/session/${sessionId}/scalar_fields/compute`);
  const onExternalAbort = () => controller.abort();
  if (signal) {
    if (signal.aborted) controller.abort();
    else signal.addEventListener('abort', onExternalAbort, { once: true });
  }
  try {
    const response = await keepaliveFetch(
      `${getBackendUrl()}/api/cloud/session/${sessionId}/scalar_fields/compute`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(params),
        signal: controller.signal,
      }, { controller, timeoutId, timeoutMs: 600000, endpoint: `/api/cloud/session/${sessionId}/scalar_fields/compute` });
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      const detail = errorData?.detail;
      if (response.status === 409 && detail && typeof detail === 'object'
          && (detail as { cost_warning?: TreeCostWarning }).cost_warning) {
        throw new CostWarningError((detail as { cost_warning: TreeCostWarning }).cost_warning);
      }
      // The parser answers {message, col}; a naming rejection answers a bare
      // string. Both are user-facing as written.
      if (detail && typeof detail === 'object' && 'message' in detail) {
        const d = detail as { message: string; col?: number };
        throw new ExpressionError(d.message, d.col ?? undefined);
      }
      throw new ExpressionError(
        typeof detail === 'string' ? detail
          : `HTTP ${response.status}: ${response.statusText}`);
    }
    return await response.json();
  } finally {
    clearTimeout(timeoutId);
    if (signal) signal.removeEventListener('abort', onExternalAbort);
  }
}

export interface ScalarFieldManageResult {
  session_id: string;
  action: 'rename' | 'delete' | 'duplicate';
  slug: string;
  previous_slug?: string;
  duplicated_from?: string;
  label?: string;
  deleted?: boolean;
  fields: ScalarFieldInfo[];
  octree_deferred?: boolean;
  /** A rename/delete relabeled the existing octree instead of reconverting it,
   *  so `cache_id` is ready now even when `defer_octree` was requested. */
  octree_relabeled?: boolean;
  cache_id?: string;
  cache_dir?: string;
}

/** Rename, delete or duplicate a scalar field. A rename/delete relabels the
 *  octree in place (instant); a duplicate rebuilds it, or defers when asked.
 *  Refuses the reserved columns other tools read by name. */
export async function manageScalarField(
  sessionId: string,
  params: {
    action: 'rename' | 'delete' | 'duplicate';
    slug: string;
    new_slug?: string;
    new_label?: string;
    defer_octree?: boolean;
  },
  signal?: AbortSignal,
): Promise<ScalarFieldManageResult> {
  return postSegment<ScalarFieldManageResult>(
    `/api/cloud/session/${sessionId}/scalar_fields/manage`, params, signal, 600000);
}

/** Run TreeIso on the session's in-RAM points, append a `tree_instance` column,
 * and rebuild the octree from the arrays (no file read). Pass TreeIso tuning. */
export async function sessionSegmentTrees(
  sessionId: string,
  // `acknowledge_cost` (boolean) confirms an expensive run after the backend
  // answered 409 with a cost advisory — hence the boolean in the index signature.
  params: { [k: string]: number | number[][] | boolean | string | undefined; seed_points?: number[][]; acknowledge_cost?: boolean; tiling?: 'auto' | 'on' | 'off'; tile_buffer_m?: number },
  signal?: AbortSignal,
): Promise<CloudSessionBakeResult> {
  return postSegment<CloudSessionBakeResult>(`/api/cloud/session/${sessionId}/segment_trees`, params, signal, 600000);
}

export interface DetectedStem {
  x: number; y: number; z: number;   // the session's stored frame, z at 1.3 m above ground
  radius_m: number;
  n_inliers: number;
  arc_coverage: number;
}

/** Automatic trunk seeds from the breast-height layer (backend-api/stem_seeds.py).
 * Needs the height_above_ground column; a 400 names what to run first. */
export async function detectStems(
  sessionId: string, request: { band_min_m?: number; band_max_m?: number; max_diameter_m?: number } = {},
): Promise<{ seeds: DetectedStem[]; layer_points: number }> {
  return fetchJsonWithProgress(
    `/api/cloud/session/${sessionId}/detect_stems?keepalive=1`,
    request, undefined, SESSION_OP_IDLE_TIMEOUT_MS);
}

/**
 * Free a cloud session's in-RAM arrays. Called when the user removes a cloud
 * from the scene. Best-effort: never throws (a failed cleanup must not block
 * the UI removal).
 */
export async function deleteCloudSession(sessionId: string): Promise<void> {
  const baseUrl = getBackendUrl();
  try {
    await fetch(`${baseUrl}/api/cloud/session/${sessionId}`, { method: 'DELETE' });
  } catch (error) {
    console.warn('delete_cloud_session failed (ignored):', error);
  }
}

// ==================== QSM (Quantitative Structure Model) API ====================

/**
 * Build a true QSM from a dormant-tree point cloud: connected cylinders with
 * radii + topology, continuous shoots classified by SHOOT RANK (trunk=0,
 * scaffolds=1, ...). Send inline `points` for flat clouds or a `source` for
 * octree-backed clouds. `twig_radius_mm` anchors the radius taper at the tips
 * (per-species; orchard cultivars are user-supplied).
 */
export interface QSMBuildRequest {
  points?: number[][];          // [[x, y, z], ...] — omit when `source` is set
  source?: BackendPointSource;  // octree-backed clouds read from disk
  // Aggregate build: several pre-registered scans fused into ONE QSM. Each is
  // read and concatenated server-side (the only way to fuse octree clouds,
  // whose display positions are empty client-side). Takes precedence over
  // points/source.
  sources?: BackendPointSource[];
  // When `points` concatenates several flat clouds in a fused build: how many
  // points belong to each, in order, and their names. The backend uses them to
  // refuse a fusion that leaves one of the clouds unconnected (separate trees).
  point_part_sizes?: number[];
  point_part_names?: string[];
  twig_radius_mm?: number;      // tip radius anchor, default 1.5 mm
  w_growthlength?: number;      // continuation weights; default (1, 0, 0)
  w_area?: number;
  w_colinear?: number;
  // Axis termination: let a shoot END at a codominant fork, so a headed tree's
  // trunk stops at the head instead of being traced up one scaffold.
  axis_termination?: boolean;   // default true
  fork_symmetry?: number;       // aRchi sibling-radius test r2/r1; default 0.75
  // Input thinning, applied by the backend after merging sources and inline
  // points (qsm/thin.py): at most max_points by a seeded uniform subsample.
  // Omit for the shared default (60 000); null = every point.
  max_points?: number | null;
  thin_seed?: number;           // default 0
}

export interface QSMCylinder {
  cyl_id: number;
  start: [number, number, number];
  end: [number, number, number];
  radius: number;               // meters
  parent_id: number;            // cyl_id of parent, or -1
  shoot_id: number;
  rank: number;                 // shoot rank with axis continuation (trunk = 0)
  surf_cov: number | null;      // surface coverage [0,1]; low => one-sided
  mad: number | null;           // mean abs point-to-surface distance, meters
}

export interface QSMShoot {
  shoot_id: number;
  rank: number;
  cylinder_ids: number[];       // ordered base->tip
  parent_shoot_id: number;
  parent_cyl_id: number;
  child_shoot_ids: number[];
}

export interface QSMRankMetrics {
  rank: number;
  n_shoots: number;
  total_length_m: number;
  mean_shoot_length_m: number;
  woody_volume_m3: number;
  mean_diameter_mm: number;
  mean_branch_angle_deg: number | null;
}

/** Box-counting dimension of the QSM's woody surface (backend qsm/fractal.py). */
export interface QSMFractalMetrics {
  dimension: number;
  r_squared: number;
  local_slope_min: number;
  local_slope_max: number;
  box_sizes_m: number[];   // largest -> smallest, halving each step
  box_counts: number[];    // occupied boxes per size
}

export interface QSMMetrics {
  tcsa_m2: number;
  trunk_diameter_mm: number;
  tree_height_m: number;
  n_scaffolds: number;
  n_shoots_total: number;
  max_rank: number;
  total_woody_volume_m3: number;
  stem_volume_m3: number;
  branch_volume_m3: number;
  total_length_m: number;
  canopy_width_m: number;
  canopy_height_m: number;
  per_rank: QSMRankMetrics[];
  // Null when the model spans too few scales to fit (or predates the metric).
  fractal?: QSMFractalMetrics | null;
}

export interface QSMBuildResponse {
  success: boolean;
  cylinders: QSMCylinder[];
  shoots: QSMShoot[];
  metrics: QSMMetrics | null;
  n_cylinders: number;
  n_shoots: number;
  points_used: number;
  points_read?: number;         // before thinning
  thin_method?: string | null;  // 'random' or 'none'
  thin_seed?: number | null;
  error?: string;
}

export async function buildQSM(
  request: QSMBuildRequest,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
): Promise<QSMBuildResponse> {
  // The QSM pipeline (skeleton → segments → IRLS cylinder fit → radius correction
  // → metrics) is heavier than skeleton extraction, so the endpoint streams
  // per-stage PHP1 progress markers ahead of the JSON result (like triangulation /
  // backfill). fetchJsonWithProgress drains the markers (firing onProgress) and
  // parses the trailing JSON, and owns the 5-minute abort/timeout — otherwise a
  // large/pathological cloud leaves the UI stuck in qsmInProgress with no recovery.
  return await fetchJsonWithProgress<QSMBuildResponse>(
    '/api/qsm/build',
    request,
    signal,
    300000, // 5 minutes
    onProgress,
  );
}

/**
 * Import a QSM from a per-cylinder CSV on disk — the inverse of the CSV export in
 * lib/qsmExport.ts. The backend parses the table and recomputes the metrics (which
 * aren't in the file but are a pure function of the model), returning the same
 * QSMBuildResponse shape /api/qsm/build does, so a re-imported QSM needs no
 * separate data path in the renderer.
 *
 * Not streamed: parsing a cylinder table is milliseconds, unlike a QSM build.
 */
export async function importQSMCsv(filePath: string): Promise<QSMBuildResponse> {
  const baseUrl = getBackendUrl();
  const controller = new AbortController();
  const timeoutId = abortOnTimeout(controller, 120000, '/api/qsm/import');
  try {
    const response = await keepaliveFetch(`${baseUrl}/api/qsm/import`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: filePath }),
      signal: controller.signal,
    }, { controller, timeoutId, timeoutMs: 120000, endpoint: '/api/qsm/import' });
    clearTimeout(timeoutId);
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }
    return await response.json();
  } catch (error) {
    clearTimeout(timeoutId);
    console.error('QSM CSV import failed:', error);
    throw error;
  }
}

// ==================== CROWN FITTING ====================

// Per-crown metrics computed by /api/fit/crown. Coordinates are WORLD-frame
// (the renderer re-applies the source cloud's worldShift like other meshes).
export interface CrownMetrics {
  tree_height_m: number;      // crown top minus the ground baseline
  crown_volume_m3: number;
  crown_center: [number, number, number];
  crown_dims_m: [number, number, number];  // world-axis-aligned width/depth/height
  crown_base_z: number;
  crown_top_z: number;
  surface_area_m2: number;
  num_points_used: number;
  // Mesh size. Fixed for the parametric shapes; data-dependent for an alpha hull,
  // where it's the only honest measure of how big the exported mesh is.
  num_vertices?: number;
  num_triangles?: number;
}

/**
 * The parameters that DEFINE a fitted crown — what it takes to rebuild the solid,
 * as opposed to the summary statistics in CrownMetrics. Keys are shape-dependent:
 *
 * - ellipsoid / prism: `a_m`/`b_m`/`c_m`, the semi-extent along x/y/z (the
 *   ellipsoid's semi-axes, the prism's half-extents) — the same meaning in both.
 * - cone: `base_radius_m` + `height_m`.
 * - alpha: `alpha_m` (auto-grown unless the user overrode it, hence `alpha_auto`)
 *   and `watertight`. A concave hull has NO analytic parameters, so these describe
 *   the fit but can't reproduce it — the mesh has to travel with the table.
 *
 * The shape's center is deliberately absent: for all three parametric shapes it is
 * exactly `metrics.crown_center` (the fitted mesh's AABB center).
 *
 * Optional so a backend that predates it degrades to blank columns, not a crash.
 */
export interface CrownFitParams {
  a_m?: number;
  b_m?: number;
  c_m?: number;
  base_radius_m?: number;
  height_m?: number;
  alpha_m?: number;
  alpha_auto?: boolean;
  watertight?: boolean;
}

export interface CrownFitCrown {
  tree_instance_id: number;   // 0 when the whole cloud was treated as one tree
  shape: string;              // 'ellipsoid' | 'prism' | 'cone' | 'alpha'
  vertices: number[];         // flat xyz
  triangles: number[];        // flat indices
  normals: number[];          // flat per-vertex xyz
  metrics: CrownMetrics;
  params?: CrownFitParams;    // shape-dependent; see CrownFitParams
}

export interface CrownFitRequest {
  source: BackendPointSource;
  shape: string;              // 'ellipsoid' | 'prism' | 'cone' | 'alpha'
  strictness: number;         // 0..1 fuzzy trim
  use_leaf_only: boolean;
  tree_instance_ids?: number[] | null;
  ground_baseline: 'ground_class' | 'min_z';
  alpha?: number | null;
}

export interface CrownFitResponse {
  success: boolean;
  crowns: CrownFitCrown[];
  warnings: string[];
  error?: string;
}

// Fit crown shapes + metrics for one scan's points (one crown per tree). The
// endpoint streams PHP1 progress markers then a JSON tail; fetchJsonWithProgress
// drains the markers (firing onProgress + onRunId) and parses the JSON, owning
// the abort/timeout so a heavy alpha fit can't wedge the UI.
export async function fitCrown(
  request: CrownFitRequest,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
): Promise<CrownFitResponse> {
  return await fetchJsonWithProgress<CrownFitResponse>(
    '/api/fit/crown',
    request,
    signal,
    300000, // 5 minutes
    onProgress,
    onRunId,
  );
}

// ==================== TREE INVENTORY ====================
// One row per segmented tree plus its stem curve, from
// POST /api/cloud/session/{id}/tree_inventory. Method and sources:
// docs/docs/concepts/tree-inventory.md. Coordinates are WORLD-frame (the
// session's world shift added back); a value that could not be measured is
// null, never NaN.

export interface TreeInventoryDbh {
  diameter_m: number;
  center: [number, number, number];
  rms_m: number;
  arc_coverage: number;
  max_gap_deg: number;
  n_points: number;
  n_inliers: number;
  slice_thickness_m: number;
  method: 'ransac' | 'hough';
  axial_m: number;
  flags: string[];
}

export interface TreeInventoryTree {
  tree_id: number;
  n_points: number;
  bbox_min?: [number, number, number];
  bbox_max?: [number, number, number];
  ground_source?: 'height_above_ground' | 'ground_class' | 'tree_min_z';
  ground_z?: number;
  stem_base?: [number, number, number];
  stem_axis?: [number, number, number];
  breast_height_ref_z?: number;
  lean_deg?: number;
  lean_azimuth_deg?: number | null;
  dbh_m?: number | null;
  dbh?: TreeInventoryDbh | null;
  height_m?: number;
  n_crown_points?: number;
  crown_base_height_m?: number | null;
  crown_projected_area_m2?: number | null;
  crown_diameter_mean_m?: number | null;
  crown_diameter_equiv_m?: number | null;
  crown_max_width_m?: number | null;
  crown_perp_width_m?: number | null;
  crown_offset_m?: number | null;
  crown_offset_azimuth_deg?: number | null;
  crown_ellipse_eccentricity?: number | null;
  crown_volume_voxel_m3?: number | null;
  crown_hull_xy?: [number, number][] | null;
  basal_area_m2?: number | null;
  slenderness?: number | null;
  // Competition (stand_metrics.competition), filled in by the stand pass.
  hegyi_index?: number | null;
  n_competitors?: number;
  crown_overlap_m2?: number;
  crown_overlap_fraction?: number | null;
  /** The competition search circle reaches past the plot boundary. */
  edge?: boolean;
  flags: string[];
}

/** Stand-level geometry from the inventory run (backend-api/stand_metrics.py). */
export interface TreeInventoryStand {
  plot_polygon: [number, number][] | null;
  plot_area_m2: number | null;
  plot_source: 'ground_class' | 'all_points' | 'none';
  crown_union_area_m2: number;
  crown_area_sum_m2: number;
  competition_radius_m: number;
}

export interface StemCurveRow {
  tree_id: number;
  axial_m: number;
  height_m: number;
  x: number;
  y: number;
  z: number;
  diameter_m: number;
  rms_m: number;
  arc_coverage: number;
  n_points: number;
  ok: boolean;
}

export interface TreeInventoryRequest {
  breast_height_m: number;
  fit_method: 'ransac' | 'hough';
  slice_thickness_m?: number | null;
  inlier_distance_m?: number | null;
  stem_curve_step_m?: number | null;
  voxel_size_m?: number | null;
  crown_gap_m?: number | null;
  tree_ids?: number[] | null;
  min_points?: number;
  competition_radius_m?: number;
}

export interface TreeInventoryResponse {
  success: boolean;
  trees: TreeInventoryTree[];
  stem_curve: StemCurveRow[];
  warnings: string[];
  params?: Record<string, unknown>;
  ground_sources?: Record<string, number>;
  stand?: TreeInventoryStand | null;
  error?: string | null;
}

// ---- Batch QSM over tree_instance ----

export interface TreeQSMRequest {
  tree_ids?: number[] | null;
  max_points_per_tree?: number;
  wood_only?: boolean;
  include_models?: boolean;
  twig_radius_mm?: number;
  fork_symmetry?: number;
}

export interface TreeQSMResult {
  tree_id: number;
  success: boolean;
  error?: string | null;
  points_in_tree: number;
  points_used: number;
  thin_method: string;  // 'random' (seeded uniform subsample) or 'none'
  wood_only: boolean;
  n_cylinders: number;
  n_shoots: number;
  metrics: QSMMetrics | null;
  cylinders?: QSMCylinder[];
  shoots?: QSMShoot[];
}

export interface TreeQSMResponse {
  success: boolean;
  results: TreeQSMResult[];
  warnings: string[];
  error?: string | null;
}

// One QSM per segmented tree of a session cloud. Streams per-tree progress
// then a JSON tail; cancelable via the run id or by aborting the fetch.
export async function buildTreeQSMs(
  sessionId: string,
  request: TreeQSMRequest,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
): Promise<TreeQSMResponse> {
  return await fetchJsonWithProgress<TreeQSMResponse>(
    `/api/cloud/session/${sessionId}/tree_qsm`,
    request,
    signal,
    3600000, // an hour: every tree is a full QSM build
    onProgress,
    onRunId,
  );
}

// Streams per-tree PHP1 progress then a JSON tail; cancelable via the run id
// (/api/cancel/{run_id}) or by aborting the fetch.
export async function runTreeInventory(
  sessionId: string,
  request: TreeInventoryRequest,
  signal?: AbortSignal,
  onProgress?: BinaryFrameProgress,
  onRunId?: (runId: string) => void,
): Promise<TreeInventoryResponse> {
  return await fetchJsonWithProgress<TreeInventoryResponse>(
    `/api/cloud/session/${sessionId}/tree_inventory`,
    request,
    signal,
    1800000, // 30 minutes: a large plot is thousands of trees
    onProgress,
    onRunId,
  );
}

// ==================== PROJECT FILE (.phyto) ====================
// docs/docs/developers/architecture/project-file.md. The scene document is an
// opaque blob to the backend (lib/projectDocument.ts owns its format): it is
// uploaded before a save and downloaded after an open, by token, so the save
// and open requests themselves are plain JSON with streamed progress.

export async function uploadProjectScene(bytes: Uint8Array): Promise<string> {
  const response = await fetch(`${getBackendUrl()}/api/project/scene`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/octet-stream' },
    body: bytes,
  });
  if (!response.ok) throw new Error(`Could not stage the scene (HTTP ${response.status}).`);
  return (await response.json()).token as string;
}

export async function downloadProjectScene(token: string, signal?: AbortSignal): Promise<ArrayBuffer> {
  const response = await fetch(`${getBackendUrl()}/api/project/scene/${token}`, { signal });
  if (!response.ok) throw new Error(`Could not read the project's scene (HTTP ${response.status}).`);
  return await response.arrayBuffer();
}

export interface ProjectSaveResult {
  success: boolean; path?: string; bytes?: number; error?: string;
  // Session ids the backend no longer had (their clouds are left out).
  missing_sessions?: string[];
  // 'missing_sessions_would_overwrite': nothing was written, because replacing
  // the existing file would lose `missing_sessions`.
  code?: string;
}
export interface ProjectOpenResult {
  success: boolean; scene_token?: string; session_map?: Record<string, string>;
  // Saved octree cache id -> the id it was rebuilt under (octrees a project
  // leaves out because the session regenerates them).
  octree_map?: Record<string, string>;
  // Non-fatal problems, e.g. a display octree that could not be rebuilt.
  warnings?: string[];
  app_version?: string; error?: string;
}

export async function saveProject(
  request: { path: string; scene_token: string; session_ids: string[]; octree_ids: string[]; replace_with_missing?: boolean },
  signal?: AbortSignal, onProgress?: BinaryFrameProgress, onRunId?: (runId: string) => void,
): Promise<ProjectSaveResult> {
  return await fetchJsonWithProgress<ProjectSaveResult>('/api/project/save', request, signal, 3600000, onProgress, onRunId);
}

export async function openProject(
  path: string, signal?: AbortSignal, onProgress?: BinaryFrameProgress, onRunId?: (runId: string) => void,
): Promise<ProjectOpenResult> {
  return await fetchJsonWithProgress<ProjectOpenResult>('/api/project/open', { path }, signal, 3600000, onProgress, onRunId);
}

// ==================== QSM LEAF RECONSTRUCTION (Phase 1) ====================
// Procedurally add leaves to a built QSM. The response mirrors the plant/mesh
// shape (PlantMeshResponseLike) so plantResponseToMeshData() consumes it and
// TexturedPlantMesh renders the leaves with alpha-cutout textures.

// Curated tree-leaf subset of the Helios plantarchitecture textures, surfaced in
// the Add Leaves picker. Authoritative list comes from GET /api/qsm/leaf-textures;
// this is the fallback / default ordering. (No annual-crop leaves.)
export const CURATED_LEAF_TEXTURES: string[] = [
  'AlmondLeaf.png',
  'AppleLeaf.png',
  'WalnutLeaf.png',
  'PistachioLeaf.png',
  'OliveLeaf_upper.png',
  'GrapeLeaf.png',
  'RedbudLeaf.png',
];

export interface QSMPhyllotaxisResponse {
  success: boolean;
  angle_deg: number;
  pattern: string;            // opposite | spiral | decussate | alternate
  leaves_per_node: number;
  confidence: number;         // [0,1]; 0 when no multi-child parent exists
  n_parents_sampled: number;
  error?: string;
}

export interface QSMLeavesRequest {
  cylinders: QSMCylinder[];   // round-tripped from the QSMEntry
  shoots: QSMShoot[];
  leaf_spacing: number;       // m between nodes along a shoot
  leaf_pitch_deg: number;     // leaf angle from the shoot axis
  leaf_size_m: number;        // leaf length
  phyllotaxis_deg: number;    // azimuth increment between nodes
  leaves_per_node: number;
  builtin_texture_name?: string;  // e.g. "AlmondLeaf.png"
  texture_path?: string;          // uploaded PNG path
  obj_path?: string;              // uploaded OBJ path
  max_leaves?: number;
}

// Mirrors PlantMeshResponseLike (+ leaf_count/success/error) so it flows straight
// into plantResponseToMeshData().
export interface QSMLeavesResponse {
  success: boolean;
  vertices: number[][];
  indices: number[][];
  normals?: number[][] | null;
  uv_coordinates?: number[][] | null;
  materials?: { name: string; color?: number[]; texture_name?: string; has_alpha: boolean }[] | null;
  material_groups?: { material_name: string; triangle_indices: number[] }[] | null;
  textures?: Record<string, string> | null;
  vertex_count: number;
  triangle_count: number;
  leaf_count: number;
  error?: string;
}

export async function detectPhyllotaxis(
  cylinders: QSMCylinder[],
  shoots: QSMShoot[],
): Promise<QSMPhyllotaxisResponse> {
  const baseUrl = getBackendUrl();
  const controller = new AbortController();
  const timeoutId = abortOnTimeout(controller, 60000, '/api/qsm/phyllotaxis'); // 1 minute
  try {
    const response = await keepaliveFetch(`${baseUrl}/api/qsm/phyllotaxis`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ cylinders, shoots }),
      signal: controller.signal,
    }, { controller, timeoutId, timeoutMs: 60000, endpoint: '/api/qsm/phyllotaxis' });
    clearTimeout(timeoutId);
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }
    return await response.json();
  } catch (error) {
    clearTimeout(timeoutId);
    console.error('Phyllotaxis detection failed:', error);
    throw error;
  }
}

export async function addQSMLeaves(request: QSMLeavesRequest): Promise<QSMLeavesResponse> {
  const baseUrl = getBackendUrl();
  const controller = new AbortController();
  const timeoutId = abortOnTimeout(controller, 300000, '/api/qsm/leaves'); // 5 minutes
  try {
    const response = await keepaliveFetch(`${baseUrl}/api/qsm/leaves`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(request),
      signal: controller.signal,
    }, { controller, timeoutId, timeoutMs: 300000, endpoint: '/api/qsm/leaves' });
    clearTimeout(timeoutId);
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }
    return await response.json();
  } catch (error) {
    clearTimeout(timeoutId);
    console.error('Add QSM leaves request failed:', error);
    throw error;
  }
}

export async function getLeafTextures(): Promise<string[]> {
  const baseUrl = getBackendUrl();
  try {
    const response = await fetch(`${baseUrl}/api/qsm/leaf-textures`);
    if (!response.ok) return CURATED_LEAF_TEXTURES;
    const body = await response.json();
    return Array.isArray(body.textures) && body.textures.length ? body.textures : CURATED_LEAF_TEXTURES;
  } catch {
    return CURATED_LEAF_TEXTURES;
  }
}

// ==================== QSM BARK TEXTURES ====================
// Bark images for the QSM viewer's "Color by > Texture" mode. The renderer can't
// read the PyInstaller bundle directly, so the backend resolves and base64s them.
// Authoritative list comes from GET /api/qsm/bark-textures; this is the fallback.
export const CURATED_BARK_TEXTURES: string[] = [
  'AlmondBark.jpg',
  'AppleBark.jpg',
  'GrapeBark.jpg',
  'OliveBark.jpg',
  'WesternRedbudBark.jpg',
];

export interface QSMBarkTextureResponse {
  success: boolean;
  name?: string;
  data_base64?: string;
  mime?: string;
  error?: string;
}

export async function getBarkTextures(): Promise<string[]> {
  const baseUrl = getBackendUrl();
  try {
    const response = await fetch(`${baseUrl}/api/qsm/bark-textures`);
    if (!response.ok) return CURATED_BARK_TEXTURES;
    const body = await response.json();
    return Array.isArray(body.textures) && body.textures.length ? body.textures : CURATED_BARK_TEXTURES;
  } catch {
    return CURATED_BARK_TEXTURES;
  }
}

/** Fetch one bark image as base64, from the builtin library or an uploaded path. */
export async function getBarkTexture(
  source: { builtinName: string } | { texturePath: string }
): Promise<QSMBarkTextureResponse> {
  const baseUrl = getBackendUrl();
  const body =
    'builtinName' in source
      ? { builtin_name: source.builtinName }
      : { texture_path: source.texturePath };
  try {
    const response = await fetch(`${baseUrl}/api/qsm/bark-texture`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!response.ok) {
      return { success: false, error: `HTTP ${response.status}: ${response.statusText}` };
    }
    return await response.json();
  } catch (error) {
    return { success: false, error: error instanceof Error ? error.message : String(error) };
  }
}

// ==================== QSM LEAF-ANGLE ADJUSTMENT (Phase 2) ====================
// Rotate a QSM's procedurally-placed leaves so each voxel cell's leaf-angle
// distribution matches a target measured from a leaf-on Helios triangulation.

export interface QSMGrid {
  center: [number, number, number];
  size: [number, number, number];
  nx: number;
  ny: number;
  nz: number;
}

// A leaf-on Helios triangulation overlapping the QSM (flat arrays from MeshData).
export interface QSMTriangulationInput {
  vertices: number[];            // flat x,y,z
  indices: number[];             // flat triangle vertex indices
  triangle_cell_ids: number[];   // per-triangle grid cell (-1/0xffffffff = outside)
  triangle_scan_ids?: number[];  // per-triangle source scan (azimuth orientation)
  scan_origins?: number[];       // flat per-scan x,y,z origins
  grid: QSMGrid;
}

// A precomputed per-cell target (escape hatch; the backend normally fits these).
export interface QSMCellTarget {
  cell_id: number;
  beta_mu: number;
  beta_nu: number;
  ecc: number;
  phi0_deg: number;
  n_measured?: number;
}

// Extends the Phase-1 leaf request (so leaves regenerate identically) with the
// measured-distribution inputs. Exactly one of triangulation / cell_targets.
export interface QSMAdjustLeafAnglesRequest extends QSMLeavesRequest {
  triangulation?: QSMTriangulationInput;
  cell_targets?: QSMCellTarget[];
  grid?: QSMGrid;       // required when using cell_targets
  seed?: number;
  max_cell_leaves?: number;
}

/** The triangulation's big arrays, kept as typed arrays all the way to the wire. */
export interface LeafAngleTriangulationBuffers {
  vertices: Float32Array;       // flat x,y,z
  indices: Uint32Array;         // flat triangle vertex indices
  cellIds: Uint32Array;         // per-triangle cell, 0xffffffff = outside
  scanIds?: Uint32Array | null; // per-triangle source scan
  scanOrigins?: Float32Array | null;
  grid: QSMGrid;
}

export async function adjustQSMLeafAngles(
  request: QSMAdjustLeafAnglesRequest,
  // Send the mesh as a PHB1 binary frame instead of inside `request`.
  //
  // The mesh here is a full-resolution Helios triangulation — the tool only
  // offers those — and the backend's own cap calls 12M triangles "a
  // full-resolution tree". Flattening that to JSON numbers is a body around a
  // gigabyte, at or past V8's max string length, so the renderer threw in
  // JSON.stringify before the request was ever sent. Raw buffers make it
  // ~200 MB. Same transport the LAD reuse-mesh path already uses.
  triangulation?: LeafAngleTriangulationBuffers | null,
): Promise<QSMLeavesResponse> {
  const baseUrl = getBackendUrl();
  const controller = new AbortController();
  const timeoutId = abortOnTimeout(controller, 300000, '/api/qsm/adjust-leaf-angles'); // 5 minutes
  try {
    let body: BodyInit;
    let contentType: string;
    if (triangulation) {
      const buffers: Array<{ name: string; data: Float32Array | Uint32Array }> = [
        { name: 'tin_vertices', data: triangulation.vertices },
        { name: 'tin_indices', data: triangulation.indices },
        { name: 'tin_cell_ids', data: triangulation.cellIds },
      ];
      if (triangulation.scanIds) buffers.push({ name: 'tin_scan_ids', data: triangulation.scanIds });
      if (triangulation.scanOrigins) {
        buffers.push({ name: 'tin_scan_origins', data: triangulation.scanOrigins });
      }
      // `grid` rides in the header under its own key; the backend reassembles
      // the QSMTriangulationInput from the buffers plus this.
      const meta = { ...request, grid_for_triangulation: triangulation.grid };
      delete (meta as Record<string, unknown>).triangulation;
      body = toRequestBody(encodeBinaryFrame(meta as unknown as Record<string, unknown>, buffers));
      contentType = 'application/octet-stream';
    } else {
      body = JSON.stringify(request);
      contentType = 'application/json';
    }
    const response = await keepaliveFetch(`${baseUrl}/api/qsm/adjust-leaf-angles`, {
      method: 'POST',
      headers: { 'Content-Type': contentType },
      body,
      signal: controller.signal,
    }, { controller, timeoutId, timeoutMs: 300000, endpoint: '/api/qsm/adjust-leaf-angles' });
    clearTimeout(timeoutId);
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || `HTTP ${response.status}: ${response.statusText}`);
    }
    return await response.json();
  } catch (error) {
    clearTimeout(timeoutId);
    console.error('Adjust QSM leaf angles request failed:', error);
    throw error;
  }
}

