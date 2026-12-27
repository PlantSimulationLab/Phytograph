import { useState, useCallback, useMemo, useRef, useEffect } from "react";
import { clearOverlayColumnCache } from './components/viewer/renderers/octreeOverlayColumns';
import { Box, FileUp, Bug, Lightbulb } from "lucide-react";
import * as THREE from 'three';
import { useDropzone } from "react-dropzone";
import { ToastContainer, showToast } from "./components/Toast";
import { splitProjectPaths } from "./lib/projectPaths";
import { BulkImportProgress, type BulkImportProgressState } from "./components/BulkImportProgress";
import type { StitchOptions } from "./components/StitchDialog";
import { resolveStitchSessions, stitchRemoveActions, StitchCanceledError, type StitchInput } from "./lib/stitchSessions";
import PointCloudViewer, { type PointCloudData, type ImportRefs } from "./components/PointCloudViewer";
import { scanDisplayName, type Scan, type ScanRegistration, createScanColorAllocator } from "./lib/scan";
import { scanParametersFromFile, applyTrajectoryToParams, type ScanParameters } from "./lib/scanParameters";
import { parsePointCloud, parsePointCloudsFromPath, parseMesh, parseSkeleton, isMeshFile, isSkeletonFile, plyHasFaces, POINT_CLOUD_FORMATS, MESH_FORMATS, SKELETON_FORMATS, OCTREE_PATH_EXTENSIONS, buildPointCloudFromOctree, type ImportProgressOptions } from "./lib/pointCloudParsers";
import { backendReady } from "./hooks/useBackendReady";
import { missingMtlMessage, type MissingMtl } from "./lib/missingMtl";
import { importTexturedMesh, importQSMCsv, type MeshImportResult, isBackendUnreachable, deleteCloudSession, deletePlantSession, sessionMerge, createCloudSession, cancelRun, ScanCanceledError, CostWarningError, type TreeCostWarning, extractRieglProject, describeBackendError, type RieglScanPosition } from "./utils/backendApi";
import { isQsmCsvFile } from "./lib/qsmImport";
import { HEADER_BYTES, headerOnlyFile, wholeFile } from "./lib/headerOnlyFile";

// All of a File's bytes, for an import that parses in the renderer. File →
// Import hands over header-only Files (lib/headerOnlyFile.ts); every other File
// passes through untouched.
const readWholeFile = (file: File): Promise<File> =>
  wholeFile(file, (path) => window.electronAPI.fs.readBinary(path));
import { isIdentityAxes, isMeshAxes, meshAxesRotationDeg, type MeshAxes } from "./lib/meshAxes";

// OCTREE_PATH_EXTENSIONS (imported above) decides whether a dropped file routes
// to the import wizard + backend Potree octree, or falls back to the in-renderer
// flat-array parsers. It is the SAME Set the parser uses — derived there from
// POINT_CLOUD_FORMATS — rather than the hand-kept copy this file used to hold.
// That copy had to "stay in step" and twice didn't: 'ptx' was added there and not
// here, and later '.ascii' was in neither. Both times the import silently fell
// through to the flat parser instead of opening the wizard — which on a multi-GB
// scan surfaces as the bogus "No data found in file", because that parser decodes
// the whole file into one string and V8 caps a string at ~512 MB.

// A user cancel is not a failure: it must never land in the per-file `errors[]`
// list or raise an error toast. Covers all three shapes the abort can take — the
// backend's terminal `canceled` marker, an already-aborted signal, and the
// DOMException fetch throws when the request is torn down mid-flight.
function isImportCancel(err: unknown, signal?: AbortSignal): boolean {
  return err instanceof ScanCanceledError
    || signal?.aborted === true
    || (err instanceof Error && err.name === 'AbortError');
}
import { useScene, sessionsHeldByScene } from "./state/sceneStore";
import { orderRemovesForUndo } from "./state/sceneActions";
import { PointCloudImportWizard, type WizardScanInput, type WizardResult } from "./components/PointCloudImportWizard";
import { FileBrowserDialog, type BrowserMenuHandler, type FileBrowserResult } from "./components/fileBrowser/FileBrowserDialog";
import { registerCategoricalSlug, registerContinuousSlug } from "./lib/classification";
import type { SceneShift } from './lib/pointCloudImportOptions';
import { parseHeliosScanXml, HeliosXmlParseError } from "./lib/heliosScanXml";
import { resolveTargets } from "./lib/bulkActions";
import { FeedbackDialog } from "./components/FeedbackDialog";
import { AboutDialog } from "./components/AboutDialog";
import { SettingsDialog } from "./components/SettingsDialog";
import {
  RieglProjectDialog,
  type RieglProjectSelection,
} from "./components/RieglProjectDialog";
import StatusPill, { StatusPillHost } from "./components/StatusPill";
import { getSettings } from "./lib/store";
import { isRieglProjectPath, parseRieglProgress } from "./lib/rieglProject";
import type { FeedbackMode } from "./lib/feedback";

import logoImage from "./assets/logo.png";

type ImportType = 'auto' | 'pointcloud' | 'mesh' | 'skeleton' | 'scanxml' | 'qsm';

// Optional overrides for an import. Menu-driven imports (which go through the
// native Electron dialog, not the renderer dropzone) pass the import type and
// resolved on-disk paths explicitly — synthetic Files built from dialog paths
// carry no webUtils path and there is no pendingImportTypeRef to read.
interface ImportOptions {
  importType?: ImportType;
  path?: string;       // single-file (handleFileUpload)
  paths?: (string | undefined)[]; // multi-file, parallel to files (handleMultipleFiles)
}

// Strip the directory and trailing extension from a file name for use as a
// default display label (e.g. "tree_scan.ply" → "tree_scan"). Falls back to the
// full name when there's no extension.
function baseNameForLabel(fileName: string): string {
  const base = fileName.split(/[\\/]/).pop() ?? fileName;
  const dot = base.lastIndexOf('.');
  return dot > 0 ? base.slice(0, dot) : base;
}

// In-RAM concatenation of genuinely FLAT clouds (real `positions`, no backend
// session — e.g. skeleton/mesh-derived overlays). Only valid when every input is
// flat; octree-backed clouds have empty `positions` and must go through the
// backend merge instead (see handleStitchScans). Returns the combined
// PointCloudData with recomputed bounds.
function stitchFlatClouds(scansToStitch: Scan[], fileName: string): PointCloudData {
  const totalPoints = scansToStitch.reduce((sum, s) => sum + (s.data?.pointCount ?? 0), 0);
  const hasColors = scansToStitch.some(s => s.data!.colors);
  const hasIntensities = scansToStitch.some(s => s.data!.intensities);

  const positions = new Float32Array(totalPoints * 3);
  const colors = hasColors ? new Float32Array(totalPoints * 3) : undefined;
  const intensities = hasIntensities ? new Float32Array(totalPoints) : undefined;

  let offset = 0;
  for (const scan of scansToStitch) {
    const data = scan.data!;
    positions.set(data.positions, offset * 3);
    if (colors) {
      if (data.colors) {
        colors.set(data.colors, offset * 3);
      } else {
        for (let i = 0; i < data.pointCount; i++) {
          colors[(offset + i) * 3] = 1;
          colors[(offset + i) * 3 + 1] = 1;
          colors[(offset + i) * 3 + 2] = 1;
        }
      }
    }
    if (intensities) {
      if (data.intensities) {
        intensities.set(data.intensities, offset);
      } else {
        for (let i = 0; i < data.pointCount; i++) intensities[offset + i] = 1;
      }
    }
    offset += data.pointCount;
  }

  const min = new THREE.Vector3(Infinity, Infinity, Infinity);
  const max = new THREE.Vector3(-Infinity, -Infinity, -Infinity);
  for (let i = 0; i < totalPoints; i++) {
    min.x = Math.min(min.x, positions[i * 3]);
    min.y = Math.min(min.y, positions[i * 3 + 1]);
    min.z = Math.min(min.z, positions[i * 3 + 2]);
    max.x = Math.max(max.x, positions[i * 3]);
    max.y = Math.max(max.y, positions[i * 3 + 1]);
    max.z = Math.max(max.z, positions[i * 3 + 2]);
  }
  const center = new THREE.Vector3().addVectors(min, max).multiplyScalar(0.5);
  const size = new THREE.Vector3().subVectors(max, min);

  return { positions, colors, intensities, pointCount: totalPoints, bounds: { min, max, center, size }, fileName };
}

// `onResetScene` remounts the whole App + SceneProvider subtree (see Root in
// main.tsx) — File → New calls it for a launch-fresh reset without a window
// reload.
function App({ onResetScene }: { onResetScene: () => void }) {
  // Settings live in a modal dialog (SettingsDialog), opened from the app/File
  // menu (⌘,/Ctrl+,). The viewer is the only "page", always mounted.
  const [settingsOpen, setSettingsOpen] = useState(false);
  // Bumped each time the settings dialog closes so the always-mounted viewer can
  // re-read persisted settings (e.g. scan-marker scale) and apply them live.
  const [settingsEpoch, setSettingsEpoch] = useState(0);
  // Scans are now owned by the scene store so add/remove are undoable and the
  // stitch undo folds into the unified history (Phase D). Reads keep array
  // syntax; non-history .map mutations (visibility/label/color/params/misses)
  // keep setScans(prev => ...) via the adapter; add/remove/stitch commit
  // transactions. selectedScanIds stays local (selection is out of undo scope).
  const scene = useScene();
  const scans = scene.state.scans;
  const setScans = useCallback(
    (update: Scan[] | ((prev: Scan[]) => Scan[])) => {
      scene.dispatch({
        c: 'replaceCollection',
        apply: (s) => ({ scans: typeof update === 'function' ? (update as (p: Scan[]) => Scan[])(s.scans) : update }),
      });
    },
    [scene],
  );
  // Undoable scan add/remove. A scan's octree session is NOT freed here — both
  // actions carry `sessionId` and the store frees it only when the action is
  // EVICTED off the history tail, dropped with the redo stack, or purged by a
  // boundary, AND the scan is no longer in the scene (see freeSession wiring in
  // main.tsx / the SceneProvider). This lets undo resurrect the scan with its
  // backend session (and unbaked edits) intact.
  // `sessionId` rides on the add for the same reason it rides on the remove: so
  // the store can free the backend session once the action is unreachable. An
  // UNDONE add owns a live session that nothing on screen references — without
  // this the store's free check (which matched `remove` only) never saw it and a
  // multi-GB cloud stayed resident in the sidecar until quit. The store frees it
  // only when the scan is also absent from the scene, so an add that merely
  // scrolls off the history tail while its cloud is still displayed is untouched.
  const addScanTx = useCallback((scan: Scan, label = 'Add scan') => {
    scene.commit({ label, actions: [{
      t: 'add', kind: 'scan', id: scan.id, object: scan,
      sessionId: scan.data?.octree?.sessionId ?? null,
    }] });
  }, [scene]);
  const addScansTx = useCallback((newScans: Scan[], label = 'Add scans') => {
    if (newScans.length === 0) return;
    scene.commit({ label, actions: newScans.map(s => ({
      t: 'add' as const, kind: 'scan' as const, id: s.id, object: s,
      sessionId: s.data?.octree?.sessionId ?? null,
    })) });
  }, [scene]);
  // Remove several scans as ONE undoable step. Deleting a selection used to
  // commit one transaction per cloud, all built from the same pre-delete
  // snapshot: N undos to get them back, and stale indices that put them back
  // in the wrong places. Ordered by `orderRemovesForUndo` so undo restores the
  // original order.
  const removeScansTx = useCallback((ids: string[]) => {
    const s = scene.state;
    const actions = ids.flatMap((id) => {
      const index = s.scans.findIndex(sc => sc.id === id);
      if (index < 0) return [];
      const scan = s.scans[index];
      return [{
        t: 'remove' as const, kind: 'scan' as const, id, index, object: scan,
        editState: s.editStates.get(id),
        filters: s.cloudFilters.get(id),
        sessionId: scan.data?.octree?.sessionId ?? null,
      }];
    });
    if (actions.length === 0) return;
    scene.commit({
      label: actions.length > 1 ? `Delete ${actions.length} scans` : 'Delete scan',
      actions: orderRemovesForUndo(actions),
    });
  }, [scene]);
  const [selectedScanIds, setSelectedScanIds] = useState<Set<string>>(new Set());
  // Progress shown over the viewer while an import (drag-drop or the
  // File → Import menu) is in flight. Reuses BulkImportProgress so every
  // import pathway shows the same spinner + bar + filename modal.
  const [importProgress, setImportProgress] = useState<BulkImportProgressState | null>(null);
  // Cancellation for the in-flight import. The abort tears down the fetch; the
  // run id is what /api/cancel/{id} targets so the BACKEND actually stops (and
  // kills its PotreeConverter child) instead of finishing the work into a
  // dismissed dialog. `importCanceledRef` stops the sequential multi-file loop
  // between files — aborting one file's fetch says nothing about the next.
  const importAbortRef = useRef<AbortController | null>(null);
  const importRunIdRef = useRef<string | null>(null);
  const importCanceledRef = useRef(false);
  const cancelImport = useCallback(() => {
    importCanceledRef.current = true;
    // Order matters (mirrors cancelScan in PointCloudViewer): tell the backend to
    // stop and free its memory FIRST, then tear down the fetch. Aborting first
    // can drop the connection before the cancel POST lands; the backend's own
    // disconnect detection is the backstop either way.
    if (importRunIdRef.current) void cancelRun(importRunIdRef.current);
    importAbortRef.current?.abort();
  }, []);
  // Progress shown over the viewer while a Stitch Clouds merge runs in the
  // backend (concatenate sessions + rebuild octree). Reuses the same modal.
  const [stitchProgress, setStitchProgress] = useState<BulkImportProgressState | null>(null);
  // Cancellation for the in-flight stitch, same shape as the import's: the run
  // id is what /api/cancel/{id} targets so the backend stops (and frees the
  // half-built merge), the abort tears down the fetch.
  const stitchAbortRef = useRef<AbortController | null>(null);
  const stitchRunIdRef = useRef<string | null>(null);
  const cancelStitch = useCallback(() => {
    if (stitchRunIdRef.current) void cancelRun(stitchRunIdRef.current);
    stitchAbortRef.current?.abort();
  }, []);
  // A stitch the backend wants confirmed first (409 cost_warning): the request
  // to resend, and the estimate to show. null = no prompt open.
  const [stitchCostPrompt, setStitchCostPrompt] = useState<{
    ids: string[];
    opts: StitchOptions;
    warning: TreeCostWarning;
    // Sessions the refused attempt re-created from source files (scan id →
    // session id). The prompt owns them: a retry reuses them, Cancel frees them.
    recreated: Record<string, string>;
  } | null>(null);
  const freeStitchSessions = useCallback((recreated: Record<string, string>) => {
    for (const sid of Object.values(recreated)) void deleteCloudSession(sid).catch(() => {});
  }, []);
  // null = closed; otherwise the open feedback dialog's mode.
  const [feedbackMode, setFeedbackMode] = useState<FeedbackMode | null>(null);
  // Whether the About dialog is open (opened from the app / Help menu).
  const [aboutOpen, setAboutOpen] = useState(false);
  // Whether the "New" (reset to a fresh app) confirmation is open. File → New
  // clears everything; we confirm first because it's unrecoverable.
  const [newConfirmOpen, setNewConfirmOpen] = useState(false);
  // In-flight auto-update download, shown as a top-center StatusPill. null when
  // no download is running. `percent` is null until the first progress event.
  // `installing` flips the same pill from download progress to the indefinite
  // "Restarting…" notice shown across the close/install/relaunch gap.
  const [updateDownload, setUpdateDownload] = useState<
    { version: string; percent: number | null; installing: boolean } | null
  >(null);
  const [isDragOver, setIsDragOver] = useState(false);
  const pendingImportTypeRef = useRef<ImportType>('auto');

  // Maps a dropped File's identity → its resolved on-disk path. react-dropzone
  // re-wraps the File objects it hands to `onDrop`, which severs the binding
  // `webUtils.getPathForFile` relies on (it returns '' for the wrapped File even
  // though the raw `dataTransfer` File resolves fine). We therefore resolve the
  // path in `onDropCapture` — which sees the un-wrapped `dataTransfer.files` —
  // and look it up in `onDrop` by a name+size+lastModified composite key. This
  // is what lets a dropped point cloud take the same backend/octree import path
  // as File → Import instead of silently falling back to the in-renderer parser
  // (which can't handle large scans — the "No data found" bug).
  const droppedPathsRef = useRef<Map<string, string>>(new Map());
  // NUL separates the parts because it's the one byte that can't occur in a
  // filename, so the composite key is unambiguous. Written as a `\u0000` escape
  // rather than a literal NUL: a raw NUL in the source makes grep/ripgrep class
  // the whole file as binary and silently return no matches without `-a`.
  const fileKey = (f: File): string => `${f.name}\u0000${f.size}\u0000${f.lastModified}`;

  // Last resort for an octree-eligible drop whose on-disk path couldn't be
  // resolved (cloud-storage placeholder, drag from a non-file source): write the
  // File's bytes to a private temp file via the main process and return that
  // path, so the import still goes through the backend/octree pipeline instead
  // of silently degrading to the in-renderer flat parser (which has no LOD and
  // makes large scans slow — e.g. the crop tool freezing on a 15M-point cloud).
  // Returns undefined on failure; the caller then falls back (with a warning).
  const materializeDroppedFile = useCallback(async (file: File): Promise<string | undefined> => {
    try {
      const buf = await (await readWholeFile(file)).arrayBuffer();
      const path = await window.electronAPI?.fs?.writeTempBinary?.(file.name, buf);
      return path || undefined;
    } catch (err) {
      console.warn(`Could not stage dropped file "${file.name}" for octree import:`, err);
      return undefined;
    }
  }, []);

  // Import refs from PointCloudViewer for mesh/skeleton imports
  const importRefsRef = useRef<ImportRefs | null>(null);
  const handleImportRefsCallback = useCallback((refs: ImportRefs) => {
    importRefsRef.current = refs;
  }, []);

  // Whether the viewer holds non-scan content (meshes/skeletons). Generated
  // plants are meshes, so this — not just scans — must gate the empty-state hint.
  const [viewerHasContent, setViewerHasContent] = useState(false);

  // There is deliberately NO `beforeunload` handler here. Electron shows no
  // dialog for one: a preventDefault() silently refuses the unload, and it does
  // so AFTER main's 'before-quit' has confirmed with the user and stopped the
  // backend. A handler that vetoed on unbaked deletions therefore left the
  // window open over a dead sidecar, and every later quit was vetoed the same
  // way. Unsaved work is guarded from the main process instead (the SceneDirty
  // push below + src/main/quitConfirm.ts), where canceling leaves a working app.

  // Auto-select the current value when any numeric input gains focus so
  // the user can type to replace it. Paired with the
  // `input[type="number"]` spinner-removal CSS in App.css.
  //
  // A capture-phase document listener covers every input mounted anywhere
  // in the tree (raw `<input type="number">` plus DebouncedNumberInput,
  // which renders as text+inputMode=decimal). select() runs on the next
  // task to win the race against the click that triggered the focus —
  // calling it synchronously inside focusin lets WebKit's click handler
  // collapse the selection afterwards.
  useEffect(() => {
    const handleFocusIn = (e: FocusEvent) => {
      const target = e.target;
      if (!(target instanceof HTMLInputElement)) return;
      const t = target.type;
      const isNumeric =
        t === 'number' ||
        (t === 'text' && target.inputMode === 'decimal');
      if (!isNumeric) return;
      setTimeout(() => {
        if (document.activeElement === target) target.select();
      }, 0);
    };
    document.addEventListener('focusin', handleFocusIn);
    return () => document.removeEventListener('focusin', handleFocusIn);
  }, []);

  // The committed scan list, readable without going through a closure.
  //
  // This ref is the fix for two separately imported scans arriving the same
  // color. `scene.state` looks like a live read but is not: the context value
  // is memoised on the reducer state, so a callback sees whatever `scene`
  // existed when it was last rebuilt — and listing `scans` in the callback's
  // dependency array does not help, because the stale value is read before
  // React has re-rendered anything. Measured on two sequential File→Imports:
  // the reclaim effect saw `scene: ["#3b82f6"]` at the very moment the next
  // allocator, reading `scene.state.scans`, still saw `[]` — so it drew
  // #3b82f6 again and the scene rendered two identical swatches.
  const scansRef = useRef(scans);
  scansRef.current = scans;
  // The scene as of the latest render, for callbacks that outlive the render
  // that created them (a stitch commits minutes after it was started).
  const sceneRef = useRef(scene);
  sceneRef.current = scene;
  // Same reason, for the other colored objects imports create. Seeding from
  // scans alone gave every mesh imported one at a time the same color: none of
  // the meshes already on the scene was ever "used", so each separate import
  // restarted the palette at blue (a multi-file drop hid it, since one
  // allocator spans the whole batch).
  const meshesRef = useRef(scene.state.meshes);
  meshesRef.current = scene.state.meshes;
  const skeletonsRef = useRef(scene.state.skeletons);
  skeletonsRef.current = scene.state.skeletons;

  // A stateful color generator for ONE import, seeded from the colors of
  // every scan, mesh and skeleton on the scene at the moment of the call. Call
  // it once per import, and call the returned function once per new object —
  // several built before any is committed (a multi-block PTX, a multi-scan E57,
  // a mixed drop) is exactly what a plain "first color not on the scene"
  // cannot handle.
  const makeScanColorAllocator = useCallback(
    () => createScanColorAllocator([
      ...scansRef.current.map(s => s.color),
      ...meshesRef.current.map(m => m.color),
      ...skeletonsRef.current.map(s => s.color),
    ]),
    // No dependencies: the only thing it reads is a ref, so this identity is
    // stable and the import callbacks holding it never go stale.
    [],
  );

  // One color for ONE new object: the first palette entry not already on the
  // scene. Single-shot form of the allocator above, and only safe because the
  // callers using it commit their object before anything else asks for a
  // color. Anything creating SEVERAL objects before committing — notably a
  // multi-scan file — must hold a makeScanColorAllocator() instead, or they all
  // come out the same color.
  const getNextColor = useCallback(
    () => makeScanColorAllocator()(),
    [makeScanColorAllocator],
  );

  // Import wizard: shown for every point-cloud import that has an on-disk path.
  // We model it imperatively — openImportWizard returns a promise that resolves
  // with the user's per-scan choices (WizardResult[]) on Import, or null on
  // Cancel. The resolver is stashed in a ref so the modal's callbacks can settle
  // the promise. Meshes/skeletons never go through here.
  const [wizardInputs, setWizardInputs] = useState<WizardScanInput[] | null>(null);
  const wizardResolveRef = useRef<((r: WizardResult[] | null) => void) | null>(null);
  // Options the user already chose in the File -> Import browser, keyed by
  // path. handleMenuImport adds its entries for the duration of its import
  // only, so the wizard is skipped for exactly those files: each entry is
  // consumed when used and removed in a `finally`, so a later drag-drop of
  // the same file still gets the wizard.
  const presetWizardResultsRef = useRef<Map<string, WizardResult> | null>(null);
  // The mesh up/forward axes chosen in the browser, keyed by path, with the
  // same per-import lifetime as presetWizardResultsRef. A dropped mesh, which
  // never passed through the browser, imports as the file has it.
  const presetMeshAxesRef = useRef<Map<string, MeshAxes>>(new Map());
  const meshImportTransform = (path: string | undefined) => {
    const axes = path ? presetMeshAxesRef.current.get(path) : undefined;
    return axes && !isIdentityAxes(axes) ? { rotation: meshAxesRotationDeg(axes) } : undefined;
  };
  const openImportWizard = useCallback((inputs: WizardScanInput[]): Promise<WizardResult[] | null> => {
    const preset = presetWizardResultsRef.current;
    if (preset && inputs.length > 0 && inputs.every((i) => preset.has(i.path))) {
      const results = inputs.map((input) => {
        const r = preset.get(input.path)!;
        preset.delete(input.path);
        return { ...r, input, asciiFormat: input.asciiFormatHint ?? r.asciiFormat };
      });
      return Promise.resolve(results);
    }
    return new Promise((resolve) => {
      wizardResolveRef.current = resolve;
      setWizardInputs(inputs);
    });
  }, []);
  const settleWizard = useCallback((results: WizardResult[] | null) => {
    setWizardInputs(null);
    const resolve = wizardResolveRef.current;
    wizardResolveRef.current = null;
    resolve?.(results);
  }, []);

  // What the import options seed a new cloud's global shift from (shiftForScene).
  const sceneShifts = useMemo<SceneShift[]>(
    () => scans.map(s => s.data?.octree?.worldShift ?? null).filter((v): v is [number, number, number] => !!v),
    [scans]);

  // File -> Import browser (FileBrowserDialog): same promise-in-a-ref shape as
  // the wizard. Remembers the last folder per import type and the ten most
  // recent import folders.
  const [browserRequest, setBrowserRequest] = useState<
    { type: ImportType; initialDir: string | null; recentDirs: string[]; meshAxes?: MeshAxes } | null
  >(null);
  const browserResolveRef = useRef<((r: FileBrowserResult | null) => void) | null>(null);
  // While the browser is open, native-menu commands go to it (see
  // BrowserMenuHandler): ⌘A must select files, not every scan behind it, and
  // a second File -> Import must not replace this one's pending promise.
  const browserMenuRef = useRef<BrowserMenuHandler | null>(null);
  const browserOpenRef = useRef(false);
  browserOpenRef.current = browserRequest !== null;
  const openFileBrowser = useCallback(async (type: ImportType): Promise<FileBrowserResult | null> => {
    const store = window.electronAPI?.store;
    const [byType, recent, lastAxes] = await Promise.all([
      store?.get<Record<string, string>>('fileBrowser.lastDirByType').catch(() => undefined),
      store?.get<string[]>('fileBrowser.recentDirs').catch(() => undefined),
      store?.get<unknown>('fileBrowser.meshAxes').catch(() => undefined),
    ]);
    const recentDirs = Array.isArray(recent) ? recent.filter((d) => typeof d === 'string') : [];
    const initialDir = byType?.[type] ?? recentDirs[0] ?? null;
    return new Promise((resolve) => {
      browserResolveRef.current = resolve;
      setBrowserRequest({ type, initialDir, recentDirs, meshAxes: isMeshAxes(lastAxes) ? lastAxes : undefined });
    });
  }, []);
  const settleBrowser = useCallback((result: FileBrowserResult | null) => {
    const req = browserRequest;
    setBrowserRequest(null);
    const resolve = browserResolveRef.current;
    browserResolveRef.current = null;
    if (result && req) {
      const store = window.electronAPI?.store;
      void (async () => {
        try {
          const byType = (await store?.get<Record<string, string>>('fileBrowser.lastDirByType')) ?? {};
          await store?.set('fileBrowser.lastDirByType', { ...byType, [req.type]: result.dir });
          const recent = [result.dir, ...req.recentDirs.filter((d) => d !== result.dir)].slice(0, 10);
          await store?.set('fileBrowser.recentDirs', recent);
          // Remember the mesh axes only when a mesh was actually imported, so
          // a point-cloud import doesn't reset a Y-up habit to the default.
          if (result.meshPaths.length > 0) await store?.set('fileBrowser.meshAxes', result.meshAxes);
        } catch { /* remembering folders is a convenience */ }
      })();
    }
    resolve?.(result);
  }, [browserRequest]);

  // Build the Scans from a finished wizard result: run the real import with the
  // chosen column plan, register any categorical slugs, and return one Scan PER
  // SCAN POSITION. Shared by the single-file, multi-file, and XML import paths.
  //
  // Plural because a multi-scan source (a multi-block PTX, a multi-scan E57) is
  // decoded position by position in the backend, each with its own session,
  // octree and pose. A scan is defined by its pose, so merging positions would
  // leave one origin standing in for all of them — which breaks every
  // pose-dependent tool downstream (miss recovery, LAD, registration). Every
  // other format yields exactly one element, so callers never branch on it.
  const buildScansFromWizardResult = useCallback(async (
    result: WizardResult,
    // A GENERATOR, not a color: a multi-scan file needs a distinct color per
    // position, and only the caller knows the scene's palette cursor.
    nextColor: () => string,
    // Cancellation + per-stage progress for this one file's import. Optional so
    // callers that don't offer a cancel (none, currently) still work.
    opts?: ImportProgressOptions,
  ): Promise<Scan[]> => {
    const {
      input, asciiFormat, columnPlan, categoricalSlugs, continuousSlugs, droppedSlugs,
      roleOverrides, scalarLabels, worldShift, units,
    } = result;
    // Far-field miss-detection threshold is a user setting; thread it into the
    // import so the backend's distance fallback honors it (the primary
    // target_index==99 signal ignores it).
    const missDistanceThreshold = (await getSettings()).missDistanceThreshold;
    const positions = await parsePointCloudsFromPath(
      input.path, asciiFormat, columnPlan, categoricalSlugs, worldShift, continuousSlugs,
      missDistanceThreshold, null, opts, droppedSlugs,
      // In-file role reassignments and renames. `units` is the wizard's
      // source-unit choice, which the backend scales positions by at session
      // create.
      roleOverrides ?? null, units, scalarLabels ?? null,
    );
    for (const slug of categoricalSlugs) registerCategoricalSlug(slug);
    for (const slug of continuousSlugs) registerContinuousSlug(slug);
    // Scan params precedence: an explicit XML <scan> (input.params) wins; else,
    // if the file itself carried scan-pattern metadata (E57 pose + angular sweep
    // + grid, or a PCD VIEWPOINT origin), auto-populate from it so a lone-file
    // import creates a Scan with as much of ScanParameters filled as the format
    // recorded — fields the file omitted stay at their default. Plain formats
    // (XYZ/LAS/PLY/...) carry nothing, so params stays undefined as before.
    return positions.map(({ data, name }) => {
    const fileScanParams = data.octree?.scanParams ?? null;
    const baseParams = input.params
      ?? (fileScanParams ? scanParametersFromFile(fileScanParams) : undefined);
    // A trajectory chosen in the wizard marks this a moving-platform scan: attach
    // it to the params (creating defaults if the file carried none), which anchors
    // origin to the first pose and zeros static tilt/heading. Wins over a file's
    // own reconstructed trajectory — it's the user's explicit choice.
    //
    // KEPT IN THE WORLD FRAME, deliberately — do not re-introduce a
    // shiftPoseStream here. `params.origin` / `params.trajectory` are world-frame
    // by contract, and every consumer converts on its own: the scanner-marker
    // group renders at `-displayOffset - worldShift`, and the LAD/backfill paths
    // call `shiftPoseStream(p.trajectory, ws)` before sending to the backend.
    // Pre-shifting here made those conversions fire on already-shifted poses, so
    // a georeferenced import drew its trajectory ~4.3 million meters off-screen
    // AND handed LAD doubly-shifted per-beam origins. The bulk-import path
    // (PointCloudViewer.bulkImportScans) never shifted, which is why only
    // drag-drop/single-file imports were affected.
    const params = result.trajectory
      ? applyTrajectoryToParams(baseParams, result.trajectory)
      : baseParams;
    return {
      id: crypto.randomUUID(),
      // `name` already reads `<stem> — scan N` for a multi-scan source and the
      // bare stem for a single one, so it is the right label whenever the file
      // fanned out. An explicit wizard/XML label still wins, but only for a
      // single position — applying it to every position would give a multi-scan
      // import N identically-named scans.
      label: (positions.length === 1 ? input.label : undefined) ?? name
        ?? (data.fileName ? baseNameForLabel(data.fileName) : undefined) ?? 'Scan',
      visible: true,
      // Likewise: one explicit color can only claim a single position.
      color: (positions.length === 1 ? input.color : undefined) ?? nextColor(),
      data,
      params,
      sourcePath: input.path,
      asciiFormat,
    };
    });
  }, []);

  // Import a Helios scan XML (scans + grids) from disk, routing into the same
  // bulk-import flow the Add-Scan popup uses (PointCloudViewer owns the progress
  // modal + success/failure toasts). Needs the on-disk `path` so the XML's
  // relative <filename> references can be resolved; a path-less Blob/fixture
  // can't be resolved, so we surface a clear error instead of importing scans
  // that would all fail file resolution.
  const importScanXml = useCallback(async (file: File, path: string | undefined) => {
    if (!importRefsRef.current) {
      showToast({ title: 'Viewer not ready for scan XML import', type: 'error' });
      return;
    }
    if (!path) {
      showToast({
        title: `Can't import ${file.name}: no file path available. Scan XML must be ` +
          `opened from disk so its referenced point-cloud files can be located.`,
        type: 'error',
        duration: 0,
      });
      return;
    }
    // Parse first so XML errors surface clearly (the popup shows them inline; we
    // have no popup, so toast a persistent error). Mirrors ScanParametersPopup.
    let parsed;
    try {
      const text = await window.electronAPI.fs.readText(path);
      parsed = parseHeliosScanXml(text);
    } catch (err) {
      const msg = err instanceof HeliosXmlParseError
        ? err.message
        : err instanceof Error ? err.message : String(err);
      showToast({ title: `Import failed: ${msg}`, type: 'error', duration: 0 });
      return;
    }
    // Clear App's progress modal before handing off — bulkImportScans drives its
    // own (the same BulkImportProgress component), so they'd otherwise stack.
    setImportProgress(null);
    setSettingsOpen(false);
    await importRefsRef.current.bulkImportScans(parsed.scans, parsed.grids, path);
  }, []);

  // The worldShift an imported QSM should be placed against. Point clouds loaded
  // from projected/UTM sources are stored shifted toward the origin (for float
  // precision) and rendered in that shifted frame, while QSM cylinders are always
  // world-frame — so a QSM dropped into such a scene has to subtract the same
  // shift or it lands hundreds of kilometers away. Every shifted scan in a scene
  // shares one shift (it's per-scene georeferencing, not per-file), so the first
  // non-zero one is the scene's frame. Returns null for an unshifted scene, which
  // renders unchanged.
  const qsmWorldShiftForScene = useCallback((): [number, number, number] | null => {
    for (const scan of scans) {
      const ws = scan.data?.octree?.worldShift;
      if (ws && (ws[0] !== 0 || ws[1] !== 0 || ws[2] !== 0)) {
        return [ws[0], ws[1], ws[2]];
      }
    }
    return null;
  }, [scans]);

  // Import a QSM from a per-cylinder CSV (the inverse of the QSM CSV export).
  // The backend parses the table and recomputes the metrics, returning the same
  // shape /api/qsm/build does, so the entry we build here is indistinguishable
  // from a freshly built one — including the shoot id / rank the viewer colors by.
  // Needs an on-disk `path` because the parsing happens backend-side.
  // Returns true when a QSM was added, so the multi-file loop can count it.
  const importQsmCsv = useCallback(async (file: File, path: string | undefined): Promise<boolean> => {
    if (!importRefsRef.current) {
      showToast({ title: 'Viewer not ready for QSM import', type: 'error' });
      return false;
    }
    if (!path) {
      showToast({
        title: `Can't import ${file.name}: no file path available. A QSM CSV must be ` +
          `opened from disk.`,
        type: 'error',
        duration: 0,
      });
      return false;
    }
    try {
      const resp = await importQSMCsv(path);
      if (!resp.success) throw new Error(resp.error || 'QSM import failed');
      importRefsRef.current.importQSM({
        // No originating scan: the CSV carries absolute world-frame coordinates
        // and no provenance, so anchor to the same 'imported' sentinel meshes use
        // and show the file name instead of a source cloud's.
        sourceCloudId: 'imported',
        sourceLabel: baseNameForLabel(file.name),
        // Cylinders are world-frame, but a scene loaded from projected/UTM data
        // renders in a SHIFTED frame — so without this an imported QSM lands
        // hundreds of km from the cloud it describes. There's no source scan to
        // read the shift from, so take it from the scene the QSM is landing in.
        worldShift: qsmWorldShiftForScene(),
        cylinders: resp.cylinders,
        shoots: resp.shoots,
        metrics: resp.metrics ?? null,
        visible: true,
      });
      setSettingsOpen(false);
      showToast({
        title: `Loaded QSM with ${resp.n_cylinders.toLocaleString()} cylinders from ${file.name}`,
        type: 'success',
      });
      return true;
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      showToast({ title: `QSM import failed: ${msg}`, type: 'error', duration: 0 });
      return false;
    }
  }, [qsmWorldShiftForScene]);

  const handleFileUpload = useCallback(async (file: File, opts?: ImportOptions) => {
    setImportProgress({ current: 1, total: 1, label: `Loading ${file.name}` });

    const importType = opts?.importType ?? pendingImportTypeRef.current;
    // Menu-driven imports pass the on-disk path explicitly (resolved by the
    // native dialog) since synthetic Files have no webUtils path.
    const explicitPath = opts?.path;

    try {
      // Helios scan XML short-circuit: a forced 'scanxml' import, or an
      // auto-detected `.xml`, routes into the shared bulk-import flow (which
      // owns its own progress modal + toasts) rather than the cloud/mesh/skeleton
      // parsers. Get the on-disk path from the explicit dialog path or the
      // dropped File's webUtils path.
      const xmlExt = file.name.toLowerCase().split('.').pop() ?? '';
      if (importType === 'scanxml' || (importType === 'auto' && xmlExt === 'xml')) {
        setImportProgress(null);
        let xmlPath: string | undefined = explicitPath;
        if (!xmlPath) {
          try { xmlPath = window.electronAPI?.getPathForFile?.(file) || undefined; }
          catch { xmlPath = undefined; }
        }
        await importScanXml(file, xmlPath);
        return; // handled — the finally{} below still resets pendingImportTypeRef
      }

      // QSM CSV short-circuit. `.csv` is an ambiguous container already claimed by
      // the point-cloud path, so an auto-detected import sniffs the header (the
      // same trick .ply uses via plyHasFaces) — a cylinder table has branchID +
      // branchOrder, which no point-cloud CSV carries. A forced 'qsm' import skips
      // the sniff so a non-standard dialect can still be opened deliberately.
      const csvExt = file.name.toLowerCase().split('.').pop() ?? '';
      if (importType === 'qsm'
        || (importType === 'auto' && csvExt === 'csv' && (await isQsmCsvFile(file)))) {
        setImportProgress(null);
        let qsmPath: string | undefined = explicitPath;
        if (!qsmPath) {
          try { qsmPath = window.electronAPI?.getPathForFile?.(file) || undefined; }
          catch { qsmPath = undefined; }
        }
        await importQsmCsv(file, qsmPath);
        return; // handled — the finally{} below still resets pendingImportTypeRef
      }

      // Determine how to import based on user selection or auto-detect
      let shouldImportAsMesh = false;
      let shouldImportAsSkeleton = false;

      if (importType === 'mesh') {
        shouldImportAsMesh = true;
      } else if (importType === 'skeleton') {
        shouldImportAsSkeleton = true;
      } else if (importType === 'pointcloud') {
        // fall through to point cloud import (the implicit else branch below)
      } else {
        // Auto-detect based on file extension
        if (isMeshFile(file.name)) {
          shouldImportAsMesh = true;
        } else if (isSkeletonFile(file.name)) {
          shouldImportAsSkeleton = true;
        } else if (file.name.toLowerCase().endsWith('.ply') && (await plyHasFaces(file))) {
          // PLY is an ambiguous container: faces ⇒ polygon mesh, otherwise a
          // point cloud. Only a face-bearing PLY routes to the mesh path.
          shouldImportAsMesh = true;
        } else {
          // fall through to point cloud import
        }
      }

      if (shouldImportAsMesh) {
        // The default header and hint both talk about scans — wrong for a mesh.
        // Swap in mesh wording while keeping the same in-flight label.
        setImportProgress({
          current: 1, total: 1, label: `Loading ${file.name}`,
          title: 'Importing mesh…', hint: 'Reading mesh from disk…',
        });
        if (!importRefsRef.current) {
          showToast({ title: 'Viewer not ready for mesh import', type: 'error' });
        } else {
          // When we have an on-disk path, prefer the backend importer. For OBJ it
          // parses the sibling MTL + texture images and returns real UVs + base64
          // textures; for PLY (which has no MTL/textures) it reads ASCII *and*
          // binary geometry + per-vertex color. Fall back to the in-renderer
          // parser when there's no path, the format isn't backend-handled, or the
          // backend import fails / yields nothing usable.
          const ext = file.name.toLowerCase().split('.').pop() ?? '';
          let objPath: string | undefined = explicitPath;
          if (!objPath) {
            try {
              objPath = window.electronAPI?.getPathForFile?.(file) || undefined;
            } catch {
              objPath = undefined;
            }
          }

          let backendMesh: MeshImportResult | null = null;
          // True when the backend importer was attempted for a materials-capable
          // file (OBJ/PLY with a disk path) but the backend was UNREACHABLE, so
          // the local fallback below will produce geometry without the embedded
          // materials. A backend that answered with an error is not this case.
          let materialsDropped = false;
          if ((ext === 'obj' || ext === 'ply') && objPath) {
            try {
              const resp = await importTexturedMesh(objPath, (_p, message) => {
                if (message) {
                  setImportProgress((prev) => (prev ? { ...prev, hint: message } : prev));
                }
              });
              // The backend is the only path that applies a mesh's embedded
              // materials: MTL `Kd` → per-vertex colors and textures for OBJ,
              // and per-vertex color + binary support for PLY. The local
              // parser ignores the MTL entirely, so prefer the backend result
              // whenever it succeeds; fall back locally only on error.
              if (resp.success) backendMesh = resp;
            } catch (e) {
              // Only a genuinely unreachable backend justifies the silent local
              // fallback. If the backend answered and failed, surface THAT error:
              // swallowing it here used to report "the backend was unavailable"
              // for a backend that was up, then cascade into a second, unrelated
              // error from the local parser (binary PLY can't be parsed in-
              // renderer at all, so the fallback could never have succeeded).
              if (!isBackendUnreachable(e)) throw e;
              console.warn('Backend unreachable, falling back to local mesh parse:', e);
              materialsDropped = true;
            }
          }

          if (backendMesh) {
            importRefsRef.current.importMesh({
              sourceCloudId: 'imported',
              data: backendMesh.data,
              plantMaterials: backendMesh.plantMaterials,
              visible: true,
              color: getNextColor(),
              method: 'delaunay',
              name: baseNameForLabel(file.name),
            }, meshImportTransform(objPath));
            setSettingsOpen(false);
            const texturedLabel = backendMesh.hasTextures ? 'textured mesh' : 'mesh';
            const loadedTitle = `Loaded ${texturedLabel} with ${backendMesh.data.triangleCount.toLocaleString()} triangles from ${file.name}`;
            if (backendMesh.missingMtl.length > 0) {
              showToast({
                title: `${loadedTitle}, but its material file is missing`,
                message: missingMtlMessage([{ fileName: file.name, missingMtl: backendMesh.missingMtl }]),
                type: 'warning',
                duration: 0,
              });
            } else {
              showToast({ title: loadedTitle, type: 'success' });
            }
          } else {
            const meshData = await parseMesh(await readWholeFile(file));
            importRefsRef.current.importMesh({
              sourceCloudId: 'imported',
              data: {
                vertices: meshData.vertices,
                indices: meshData.indices,
                normals: meshData.normals,
                vertexColors: meshData.vertexColors,
                vertexCount: meshData.vertexCount,
                triangleCount: meshData.triangleCount,
                triangleGroupIds: meshData.triangleGroupIds,
                groupNames: meshData.groupNames,
              },
              visible: true,
              color: getNextColor(),
              method: 'delaunay', // Default for imported meshes
              name: baseNameForLabel(file.name),
            }, meshImportTransform(objPath));
            setSettingsOpen(false);
            if (materialsDropped) {
              showToast({
                title: `Imported geometry from ${file.name}, but couldn't load its materials — could not reach the backend. Re-import once it's running to apply colors/textures.`,
                type: 'warning',
                duration: 0,
              });
            } else {
              showToast({ title: `Loaded mesh with ${meshData.triangleCount.toLocaleString()} triangles from ${file.name}`, type: 'success' });
            }
          }
        }
      } else if (shouldImportAsSkeleton) {
        // Mesh-style header/hint; the scan wording is wrong for a skeleton too.
        setImportProgress({
          current: 1, total: 1, label: `Loading ${file.name}`,
          title: 'Importing skeleton…', hint: 'Reading skeleton from disk…',
        });
        // Parse as skeleton
        const skeletonData = await parseSkeleton(await readWholeFile(file));
        if (importRefsRef.current) {
          importRefsRef.current.importSkeleton({
            sourceCloudId: 'imported',
            data: {
              points: skeletonData.points,
              edges: skeletonData.edges,
              branchOrders: skeletonData.branchOrders,
              maxBranchOrder: skeletonData.maxBranchOrder,
              diameters: null,
              pointCount: skeletonData.pointCount,
              totalLength: skeletonData.totalLength,
            },
            visible: true,
            color: getNextColor(),
          });
          setSettingsOpen(false);
          showToast({ title: `Loaded skeleton with ${skeletonData.pointCount.toLocaleString()} nodes from ${file.name}`, type: 'success' });
        } else {
          showToast({ title: 'Viewer not ready for skeleton import', type: 'error' });
        }
      } else {
        // Parse as point cloud (default). We record the on-disk source path
        // when the file came from a native dialog/dropzone so the backend can
        // read it directly (and so the import wizard can preview it).
        let sourcePath: string | undefined = explicitPath;
        if (!sourcePath) {
          try {
            sourcePath = window.electronAPI?.getPathForFile?.(file) || undefined;
          } catch {
            sourcePath = undefined;
          }
        }

        const ext = file.name.toLowerCase().split('.').pop() ?? '';
        // Octree-eligible drop with no resolvable OS path → stage to a temp file
        // so it still takes the octree import instead of the flat fallback.
        if (!sourcePath && OCTREE_PATH_EXTENSIONS.has(ext)) {
          setImportProgress({ current: 1, total: 1, label: `Preparing ${file.name}…` });
          sourcePath = await materializeDroppedFile(file);
        }
        if (sourcePath && OCTREE_PATH_EXTENSIONS.has(ext)) {
          // Path-backed: walk the user through the import wizard (preview +
          // column mapping), then run the real import with their choices. Clear
          // the progress modal first so it doesn't sit behind the wizard.
          setImportProgress(null);
          const results = await openImportWizard([{ path: sourcePath, fileName: file.name }]);
          if (!results || results.length === 0) return; // user canceled
          importCanceledRef.current = false;
          const controller = new AbortController();
          importAbortRef.current = controller;
          setImportProgress({ current: 1, total: 1, label: `Loading ${file.name}`, fraction: null });
          let imported: Scan[];
          // ONE file, but possibly several scan positions (a multi-block PTX, a
          // multi-scan E57), and they're all built before any is committed — so
          // this needs a generator that remembers what it just handed out.
          // Created per import so a later import doesn't resume a stale cursor.
          const allocateColor = makeScanColorAllocator();
          try {
            imported = await buildScansFromWizardResult(results[0], allocateColor, {
              signal: controller.signal,
              onProgress: (fraction, message) =>
                setImportProgress(p => (p ? { ...p, fraction, hint: message || undefined } : p)),
              onRunId: (runId) => { importRunIdRef.current = runId; },
            });
          } catch (err) {
            // The user asked for this — no error toast. The modal closing (in
            // the `finally` below) is the feedback.
            if (isImportCancel(err, controller.signal)) return;
            throw err;
          }
          // One file, but possibly several scan positions out of it.
          addScansTx(imported, imported.length > 1 ? 'Import scans' : 'Import scan');
          setSelectedScanIds(new Set(imported.map(sc => sc.id)));
          setSettingsOpen(false);
          const total = imported.reduce((n, sc) => n + (sc.data?.pointCount ?? 0), 0);
          showToast({
            title: imported.length > 1
              ? `Loaded ${total.toLocaleString()} points as ${imported.length} scan positions from ${file.name}`
              : `Loaded ${total.toLocaleString()} points from ${file.name}`,
            type: 'success',
          });
        } else {
          // No on-disk path (Blob/test fixture): the wizard can't preview, so
          // fall back to the in-renderer flat parser with auto-detection.
          const data = await parsePointCloud(await readWholeFile(file));
          const newScan: Scan = {
            id: crypto.randomUUID(),
            label: data.fileName ? baseNameForLabel(data.fileName) : 'Scan',
            visible: true,
            color: getNextColor(),
            data,
            sourcePath,
          };
          addScanTx(newScan, 'Import scan');
          setSelectedScanIds(new Set([newScan.id]));
          setSettingsOpen(false);
          // For an octree-eligible file we only land here if both path
          // resolution AND temp-file staging failed — the cloud loaded, but as a
          // flat (no-LOD) cloud that will be slow on large scans. Say so instead
          // of failing silently; suggest File → Import as the reliable route.
          if (OCTREE_PATH_EXTENSIONS.has(ext)) {
            showToast({
              title: `Loaded ${data.pointCount.toLocaleString()} points from ${file.name} without LOD — ` +
                `couldn't access the file on disk, so large-scan tools (crop, filter) may be slow. ` +
                `Use File → Import to load it with full performance.`,
              type: 'warning',
              duration: 0,
            });
          } else {
            showToast({ title: `Loaded ${data.pointCount.toLocaleString()} points from ${file.name}`, type: 'success' });
          }
        }
      }
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Failed to parse file';
      showToast({ title: message, type: 'error' });
    } finally {
      setImportProgress(null);
      importAbortRef.current = null;
      importRunIdRef.current = null;
      // Reset import type to auto after import
      pendingImportTypeRef.current = 'auto';
    }
    // No `scans` dependency: color allocation now goes through
    // makeScanColorAllocator, which reads scansRef at call time. Listing it
    // would rebuild this callback (and re-subscribe the menu-command effect)
    // on every scan-list change, without making the seed any fresher — the
    // failure it used to cause is that a re-render had not happened YET.
  }, [makeScanColorAllocator, getNextColor, openImportWizard, buildScansFromWizardResult, importScanXml, importQsmCsv, materializeDroppedFile]);

  // Handle multiple files
  const handleMultipleFiles = useCallback(async (files: File[], opts?: ImportOptions) => {
    setImportProgress({ current: 0, total: files.length, label: 'Preparing…' });
    const newScans: Scan[] = [];
    const errors: string[] = [];
    // Names of OBJ/PLY files whose embedded materials were dropped because the
    // backend importer threw and the local fallback (geometry only) was used.
    const materialsDroppedFiles: string[] = [];
    const missingMtlFiles: MissingMtl[] = [];
    let meshCount = 0;
    let skeletonCount = 0;
    let qsmCount = 0;

    const importType = opts?.importType ?? pendingImportTypeRef.current;
    // Menu-driven imports supply on-disk paths parallel to `files` (resolved by
    // the native dialog); synthetic Files have no webUtils path otherwise.
    const explicitPaths = opts?.paths;

    // One color per object created by this batch — meshes and skeletons
    // included, so nothing in a mixed drop collides. The allocator accumulates
    // internally, which is what the old `scans` + `newScans` union was for; that
    // union also missed a multi-scan file's positions, since they're only pushed
    // into `newScans` once the whole file is built. It also reserves what it
    // hands out, so a SEPARATE import running concurrently skips these too.
    const getColorForFile = makeScanColorAllocator();

    // Point-cloud files with an on-disk path are collected and run through the
    // wizard together (one stepper) AFTER mesh/skeleton files import inline.
    const wizardFiles: WizardScanInput[] = [];

    for (let fileIdx = 0; fileIdx < files.length; fileIdx++) {
      const file = files[fileIdx];
      setImportProgress({ current: fileIdx + 1, total: files.length, label: `Loading ${file.name}` });
      try {
        // Helios scan XML (forced 'scanxml' or auto-detected `.xml`) is imported
        // immediately via the shared bulk-import flow, which owns its own progress
        // modal + toasts and is NOT counted in this loop's tally. A mixed drop
        // (XML + clouds) therefore shows two sequential wizards — PointCloudViewer's
        // for the XML's referenced clouds, then App's for the loose clouds below.
        const xmlExt = file.name.toLowerCase().split('.').pop() ?? '';
        if (importType === 'scanxml' || (importType === 'auto' && xmlExt === 'xml')) {
          setImportProgress(null); // hand the modal off to bulkImportScans
          let xmlPath: string | undefined = explicitPaths?.[fileIdx];
          if (!xmlPath) {
            try { xmlPath = window.electronAPI?.getPathForFile?.(file) || undefined; }
            catch { xmlPath = undefined; }
          }
          await importScanXml(file, xmlPath);
          continue;
        }

        // QSM CSV (forced 'qsm', or an auto-detected `.csv` whose header is a
        // cylinder table). Imported inline like meshes/skeletons and counted for
        // the summary toast, so it never reaches the point-cloud wizard below.
        const csvExt = file.name.toLowerCase().split('.').pop() ?? '';
        if (importType === 'qsm'
          || (importType === 'auto' && csvExt === 'csv' && (await isQsmCsvFile(file)))) {
          let qsmPath: string | undefined = explicitPaths?.[fileIdx];
          if (!qsmPath) {
            try { qsmPath = window.electronAPI?.getPathForFile?.(file) || undefined; }
            catch { qsmPath = undefined; }
          }
          if (await importQsmCsv(file, qsmPath)) qsmCount++;
          continue;
        }

        // Determine how to import based on user selection or auto-detect
        let shouldImportAsMesh = false;
        let shouldImportAsSkeleton = false;

        if (importType === 'mesh') {
          shouldImportAsMesh = true;
        } else if (importType === 'skeleton') {
          shouldImportAsSkeleton = true;
        } else if (importType === 'pointcloud') {
          // Force point cloud
        } else {
          // Auto-detect
          if (isMeshFile(file.name)) {
            shouldImportAsMesh = true;
          } else if (isSkeletonFile(file.name)) {
            shouldImportAsSkeleton = true;
          } else if (file.name.toLowerCase().endsWith('.ply') && (await plyHasFaces(file))) {
            // Face-bearing PLY ⇒ polygon mesh; vertices-only PLY stays a cloud.
            shouldImportAsMesh = true;
          }
        }

        if (shouldImportAsMesh) {
          // Now that the file's type is known, correct the header the loop set
          // generically above — "Importing scans…" is wrong for a mesh. A mixed
          // batch retitles per file as it moves through them.
          setImportProgress(p => (p ? { ...p, title: 'Importing mesh…' } : p));
          // Path-backed PLY/OBJ prefer the backend importer (binary PLY + per-vertex
          // color for PLY; MTL/textures for OBJ); everything else parses locally.
          const ext = file.name.toLowerCase().split('.').pop() ?? '';
          let meshPath: string | undefined = explicitPaths?.[fileIdx];
          if (!meshPath) {
            try {
              meshPath = window.electronAPI?.getPathForFile?.(file) || undefined;
            } catch {
              meshPath = undefined;
            }
          }

          let backendMesh: MeshImportResult | null = null;
          if ((ext === 'obj' || ext === 'ply') && meshPath) {
            try {
              const resp = await importTexturedMesh(meshPath, (_p, message) => {
                if (message) {
                  setImportProgress((prev) => (prev ? { ...prev, hint: message } : prev));
                }
              });
              // Prefer the backend result whenever it succeeds — it's the only
              // path that applies embedded materials (MTL Kd → per-vertex
              // colors, textures, binary PLY). Local parse is the fallback.
              if (resp.success) backendMesh = resp;
            } catch (e) {
              // Only an unreachable backend falls back locally; a backend that
              // answered with an error rethrows so the per-file catch reports
              // the REAL cause instead of the misleading "backend unavailable"
              // warning plus a cascaded local-parser error. See the single-file
              // path above for the full rationale.
              if (!isBackendUnreachable(e)) throw e;
              console.warn('Backend unreachable, falling back to local mesh parse:', e);
              materialsDroppedFiles.push(file.name);
            }
          }

          if (backendMesh && importRefsRef.current) {
            importRefsRef.current.importMesh({
              sourceCloudId: 'imported',
              data: backendMesh.data,
              plantMaterials: backendMesh.plantMaterials,
              visible: true,
              color: getColorForFile(),
              method: 'delaunay',
              name: baseNameForLabel(file.name),
            }, meshImportTransform(meshPath));
            meshCount++;
            if (backendMesh.missingMtl.length > 0) {
              missingMtlFiles.push({ fileName: file.name, missingMtl: backendMesh.missingMtl });
            }
          } else {
            const meshData = await parseMesh(await readWholeFile(file));
            if (importRefsRef.current) {
              importRefsRef.current.importMesh({
                sourceCloudId: 'imported',
                data: {
                  vertices: meshData.vertices,
                  indices: meshData.indices,
                  normals: meshData.normals,
                  vertexColors: meshData.vertexColors,
                  vertexCount: meshData.vertexCount,
                  triangleCount: meshData.triangleCount,
                  triangleGroupIds: meshData.triangleGroupIds,
                  groupNames: meshData.groupNames,
                },
                visible: true,
                color: getColorForFile(),
                method: 'delaunay',
                name: baseNameForLabel(file.name),
              }, meshImportTransform(meshPath));
              meshCount++;
            }
          }
        } else if (shouldImportAsSkeleton) {
          setImportProgress(p => (p ? { ...p, title: 'Importing skeleton…' } : p));
          // Parse as skeleton
          const skeletonData = await parseSkeleton(await readWholeFile(file));
          if (importRefsRef.current) {
            importRefsRef.current.importSkeleton({
              sourceCloudId: 'imported',
              data: {
                points: skeletonData.points,
                edges: skeletonData.edges,
                branchOrders: skeletonData.branchOrders,
                maxBranchOrder: skeletonData.maxBranchOrder,
                diameters: null,
                pointCount: skeletonData.pointCount,
                totalLength: skeletonData.totalLength,
              },
              visible: true,
              color: getColorForFile(),
            });
            skeletonCount++;
          }
        } else {
          // Point cloud. Resolve the on-disk path; path-backed files go to the
          // wizard (collected below), path-less Blobs/fixtures fall back to the
          // in-renderer flat parser (the wizard can't preview without a path).
          let sourcePath: string | undefined = explicitPaths?.[fileIdx];
          if (!sourcePath) {
            try {
              sourcePath = window.electronAPI?.getPathForFile?.(file) || undefined;
            } catch {
              sourcePath = undefined;
            }
          }
          const ext = file.name.toLowerCase().split('.').pop() ?? '';
          // Octree-eligible drop with no resolvable OS path → stage to a temp
          // file so it still takes the octree import instead of the flat fallback.
          if (!sourcePath && OCTREE_PATH_EXTENSIONS.has(ext)) {
            sourcePath = await materializeDroppedFile(file);
          }
          if (sourcePath && OCTREE_PATH_EXTENSIONS.has(ext)) {
            wizardFiles.push({ path: sourcePath, fileName: file.name });
          } else {
            const data = await parsePointCloud(await readWholeFile(file));
            newScans.push({
              id: crypto.randomUUID(),
              label: data.fileName ? baseNameForLabel(data.fileName) : 'Scan',
              visible: true,
              color: getColorForFile(),
              data,
              sourcePath,
            });
            // Octree-eligible but neither path resolution nor temp staging worked:
            // it loaded flat (no LOD), which is slow on large scans. Don't fail
            // silently — flag it and point at File → Import.
            if (OCTREE_PATH_EXTENSIONS.has(ext)) {
              showToast({
                title: `Loaded ${file.name} without LOD — couldn't access it on disk, so large-scan ` +
                  `tools (crop, filter) may be slow. Use File → Import to load it with full performance.`,
                type: 'warning',
                duration: 0,
              });
            }
          }
        }
      } catch (err) {
        errors.push(`${file.name}: ${err instanceof Error ? err.message : 'Failed to parse'}`);
      }
    }

    // Walk path-backed point clouds through the wizard, then import each with
    // the user's choices. Clear the progress modal so it doesn't sit behind the
    // wizard; re-show per-scan during the actual import.
    let canceledAfter = -1;   // index of the file the user canceled on, if any
    if (wizardFiles.length > 0) {
      setImportProgress(null);
      const results = await openImportWizard(wizardFiles);
      if (results) {
        importCanceledRef.current = false;
        for (let i = 0; i < results.length; i++) {
          // A cancel during file i must also stop files i+1.. — aborting one
          // fetch says nothing about the next.
          if (importCanceledRef.current) { canceledAfter = i; break; }
          // A FRESH controller per file: reusing one would leave every
          // subsequent file's fetch born already-aborted after any cancel.
          const controller = new AbortController();
          importAbortRef.current = controller;
          setImportProgress({
            current: i + 1, total: results.length,
            label: `Loading ${results[i].input.fileName}`, fraction: null,
          });
          try {
            newScans.push(...await buildScansFromWizardResult(results[i], getColorForFile, {
              signal: controller.signal,
              onProgress: (fraction, message) =>
                setImportProgress(p => (p ? { ...p, fraction, hint: message || undefined } : p)),
              onRunId: (runId) => { importRunIdRef.current = runId; },
            }));
          } catch (err) {
            if (isImportCancel(err, controller.signal)) { canceledAfter = i; break; }
            errors.push(`${results[i].input.fileName}: ${err instanceof Error ? err.message : 'Failed to import'}`);
          }
        }
      }
    }

    if (newScans.length > 0) {
      addScansTx(newScans, newScans.length > 1 ? 'Import scans' : 'Import scan');
      setSelectedScanIds(new Set(newScans.map(e => e.id)));
    }

    // qsmCount counts toward "something imported" (so a QSM-only drop isn't
    // reported as a failure) but is left out of the summary parts below, since
    // importQsmCsv already toasts each QSM with its cylinder count.
    const loadedCount = newScans.length + meshCount + skeletonCount + qsmCount;
    if (canceledAfter >= 0) {
      // Scans imported before the cancel are KEPT — they're complete and correct,
      // and their backend sessions/octrees are already built. Say so explicitly:
      // "the modal vanished and 3 of 8 scans appeared" is otherwise
      // indistinguishable from a partial failure.
      if (loadedCount > 0) setSettingsOpen(false);
      showToast({
        title: newScans.length > 0
          ? `Import canceled — kept ${newScans.length} of ${wizardFiles.length} scan(s)`
          : 'Import canceled',
        type: 'info',
      });
    } else if (loadedCount > 0) {
      setSettingsOpen(false);
      const parts = [];
      if (newScans.length > 0) parts.push(`${newScans.length} scan(s)`);
      if (meshCount > 0) parts.push(`${meshCount} mesh(es)`);
      if (skeletonCount > 0) parts.push(`${skeletonCount} skeleton(s)`);
      // Empty only when the drop was QSMs alone, which already toasted per file.
      if (parts.length > 0) {
        showToast({ title: `Loaded ${parts.join(', ')}`, type: 'success' });
      }
    }

    if (missingMtlFiles.length > 0) {
      showToast({
        title: `Imported ${missingMtlFiles.length} mesh(es) whose material file is missing`,
        message: missingMtlMessage(missingMtlFiles),
        type: 'warning',
        duration: 0,
      });
    }

    if (materialsDroppedFiles.length > 0) {
      // The geometry imported, but the backend (the only path that reads MTL
      // colors/textures and per-vertex PLY color) could not be REACHED, so these
      // came in without their materials. Only a genuine connection failure gets
      // here — a backend that answered with an error rethrows and is reported
      // with its own message. Warn so the user knows to re-import.
      showToast({
        title: `Imported ${materialsDroppedFiles.length} mesh(es) without materials — could not reach the backend. Re-import once it's running to apply colors/textures.`,
        message: materialsDroppedFiles.join('\n'),
        type: 'warning',
        duration: 0,
      });
    }

    if (errors.length > 0) {
      // Surface the actual per-file reasons, not just a count. Each entry is
      // `filename: reason` (the reason is the backend's error detail). The
      // toast body is selectable + copyable and error toasts persist, so the
      // user can read why each file failed and act on it (e.g. re-run those
      // files with a column format that matches their layout).
      showToast({
        title: `Failed to load ${errors.length} file(s)`,
        message: errors.join('\n'),
        type: 'error',
      });
    }

    setImportProgress(null);
    importAbortRef.current = null;
    importRunIdRef.current = null;
    // Reset import type to auto after import
    pendingImportTypeRef.current = 'auto';
    // No `scans` dependency — see the note on handleFileUpload above.
  }, [makeScanColorAllocator, openImportWizard, buildScansFromWizardResult, importScanXml, importQsmCsv, materializeDroppedFile]);

  // A project among files the OS or a drop handed us: open it (File → Open
  // Project with that path; it still confirms replacing the scene) and import
  // nothing, since the open replaces the scene. True when it took the files.
  const openProjectFrom = useCallback((paths: string[]): boolean => {
    const { project, skipped } = splitProjectPaths(paths);
    if (!project) return false;
    const open = (window as any).__projectCommand;
    if (typeof open !== 'function') {
      showToast({ type: 'error', title: 'Open Project Failed', message: 'The viewer is not ready yet.' });
      return true;
    }
    open('open-project', project);
    if (skipped.length) {
      showToast({ type: 'warning', title: 'Open Project',
        message: `Opening ${project.split(/[\\/]/).pop()}. ${skipped.length} other file(s) were not imported: a project replaces the scene.` });
    }
    return true;
  }, []);

  const onDrop = useCallback((acceptedFiles: File[]) => {
    setIsDragOver(false);
    // Recover the on-disk paths captured in onDropCapture (keyed by File
    // identity) — react-dropzone's re-wrapped Files can't resolve them
    // themselves. Passing an explicit path routes path-backed point clouds
    // through the backend/octree import (and the import wizard), matching
    // File → Import, instead of the in-renderer parser that chokes on large
    // scans. Files without a recovered path (e.g. test Blobs) fall back as before.
    const paths = acceptedFiles.map(f => droppedPathsRef.current.get(fileKey(f)));
    droppedPathsRef.current.clear();
    // A dropped project is opened, not imported.
    if (acceptedFiles.some(f => f.name.toLowerCase().endsWith('.phyto'))) {
      const i = acceptedFiles.findIndex(f => f.name.toLowerCase().endsWith('.phyto'));
      if (!paths[i]) {
        showToast({ type: 'error', title: 'Open Project Failed',
          message: `Could not find "${acceptedFiles[i].name}" on disk. Use File > Open Project.` });
        return;
      }
      openProjectFrom(acceptedFiles.map((f, k) => paths[k] ?? f.name));
      return;
    }
    // Drops always auto-detect. Pass it explicitly rather than trusting the
    // ref: menu imports no longer touch pendingImportTypeRef, but a canceled
    // import in older flows could leave it stale, which previously routed a
    // dropped .ply through the wrong parser ("Unsupported skeleton format").
    if (acceptedFiles.length === 1) {
      handleFileUpload(acceptedFiles[0], { importType: 'auto', path: paths[0] });
    } else if (acceptedFiles.length > 1) {
      handleMultipleFiles(acceptedFiles, { importType: 'auto', paths });
    }
  }, [handleFileUpload, handleMultipleFiles, openProjectFrom]);

  const { getRootProps, getInputProps } = useDropzone({
    onDrop,
    onDragEnter: () => setIsDragOver(true),
    onDragLeave: () => setIsDragOver(false),
    noClick: true,
    noKeyboard: true,
    multiple: true, // Allow multiple files
  });

  // Undoable remove of one or more clouds, as ONE step. The octree backend
  // sessions are NOT freed here — the store frees them when this remove is
  // evicted/purged (deferred-free), so undo can resurrect the scans with their
  // sessions + unbaked edits intact.
  const handleRemoveScans = useCallback((ids: string[]) => {
    removeScansTx(ids);
    setSelectedScanIds(prev => {
      const next = new Set(prev);
      ids.forEach(id => next.delete(id));
      return next;
    });
  }, [removeScansTx]);

  const handleToggleScanVisibility = useCallback((id: string) => {
    setScans(prev => prev.map(s =>
      s.id === id ? { ...s, visible: !s.visible } : s
    ));
  }, []);

  // Bulk show/hide for the Scans panel header. Acts on the current selection
  // when one exists, otherwise on every scan. A single press lands on a uniform
  // state: hide all targets if any is visible, else show all. See resolveTargets.
  const handleToggleScansVisibility = useCallback(() => {
    const { targetIds, nextVisible } = resolveTargets(scans, selectedScanIds);
    const target = new Set(targetIds);
    setScans(prev => prev.map(s => target.has(s.id) ? { ...s, visible: nextVisible } : s));
  }, [scans, selectedScanIds]);

  // Force a scan hidden (idempotent). Used after a QSM build so the source
  // scan's points don't obscure the newly created QSM.
  const handleHideScan = useCallback((id: string) => {
    setScans(prev => prev.map(s =>
      s.id === id ? { ...s, visible: false } : s
    ));
  }, []);

  // Toggle the sky/miss overlay for a scan. Misses are hidden by default; this
  // lets the user reveal them (in a distinct color, on the bounding sphere) to
  // verify a scan actually carries miss information for the LAD inversion.
  const handleToggleScanMisses = useCallback((id: string) => {
    setScans(prev => prev.map(s =>
      s.id === id ? { ...s, showMisses: !s.showMisses } : s
    ));
  }, []);

  // Anchor for shift+click range selection — the last scan that was clicked
  // without shift (a plain click or a ctrl/cmd toggle). Shift+click selects
  // everything between this anchor and the clicked scan, in list order.
  const lastSelectedScanIdRef = useRef<string | null>(null);

  const handleToggleScanSelection = useCallback((id: string, additive: boolean, range: boolean, allowDeselect: boolean = true) => {
    if (range && lastSelectedScanIdRef.current) {
      const anchorId = lastSelectedScanIdRef.current;
      const ids = scans.map(s => s.id);
      const anchorIdx = ids.indexOf(anchorId);
      const clickedIdx = ids.indexOf(id);
      if (anchorIdx !== -1 && clickedIdx !== -1) {
        const [lo, hi] = anchorIdx < clickedIdx ? [anchorIdx, clickedIdx] : [clickedIdx, anchorIdx];
        const rangeIds = ids.slice(lo, hi + 1);
        // Additive shift (shift+ctrl/cmd) extends the current selection;
        // plain shift replaces it with just the range.
        setSelectedScanIds(prev => new Set(additive ? [...prev, ...rangeIds] : rangeIds));
        // Anchor stays put so the range can be re-dragged from the same origin.
        return;
      }
    }

    lastSelectedScanIdRef.current = id;
    setSelectedScanIds(prev => {
      // Plain click on the row that is *already the sole selection* toggles it
      // off — clicking a scan a second time deselects it. Clicking a different
      // row replaces the selection. Ctrl/cmd-click adds/removes from the set.
      // allowDeselect is false in mixed mode (a mesh/skeleton is also selected):
      // there the click should refocus this scan and let the mesh-clear effect
      // run, rather than emptying the selection.
      const isSoleSelection = !additive && allowDeselect && prev.size === 1 && prev.has(id);
      if (isSoleSelection) {
        return new Set();
      }
      const next = new Set(additive ? prev : []);
      if (prev.has(id) && additive) {
        next.delete(id);
      } else {
        next.add(id);
      }
      return next;
    });
  }, [scans]);

  const handleSelectAll = useCallback(() => {
    setSelectedScanIds(new Set(scans.map(s => s.id)));
  }, [scans]);

  const handleDeselectAll = useCallback(() => {
    setSelectedScanIds(new Set());
  }, []);

  // Replace the selection outright. Used by tools that finish by handing the
  // user a different set of scans than they started with — a retained crop
  // selects the new "(cropped)" clouds so the hidden originals aren't left
  // selected (a hidden-but-selected cloud would be silently re-cropped by the
  // next apply, since handleApplyCrop gates on selection, not visibility).
  const handleSetScanSelection = useCallback((ids: Set<string>) => {
    setSelectedScanIds(new Set(ids));
  }, []);

  const handleUpdateScanData = useCallback((id: string, data: PointCloudData) => {
    // Replacing the in-RAM data makes any prior `sourcePath` stale: it points at
    // the file the OLD data came from, not the new `data`. Downstream ops
    // (triangulate, LAD) prefer `file_path` and would silently re-read that
    // stale file — e.g. a synthetic scan overwriting a coarse imported cloud
    // would still triangulate the coarse on-disk points. The new `data` is the
    // source of truth, so drop the path (and its column hint) and let consumers
    // send points in-RAM.
    // Same reasoning for the OCTREE's own `sourceXyzPath`: octree recovery
    // rebuilds a missing cache from that file, which after an overwrite holds
    // entirely different points. Mark the replacement as diverged so recovery
    // refuses rather than resurrecting the pre-overwrite cloud.
    const next: PointCloudData = data.octree
      ? { ...data, octree: { ...data.octree, divergedFromSource: true } }
      : data;
    setScans(prev => prev.map(s =>
      s.id === id ? { ...s, data: next, sourcePath: undefined, asciiFormat: undefined } : s
    ));
  }, []);

  // Write back an octree-cache REBUILD (PointCloudViewer's handleOctreeMissing).
  //
  // Deliberately NOT handleUpdateScanData. That helper assumes the caller is
  // replacing the cloud with different points, so it drops `sourcePath` and
  // force-sets `divergedFromSource: true`. Recovery is the opposite case: it
  // re-created the session from the scan's OWN `sourceXyzPath`, and
  // createCloudSession is deterministic, so the result still matches that file
  // exactly. Routing recovery through handleUpdateScanData made it slander its
  // own output — the rebuilt cloud came back flagged as edited, so if the load
  // failed again (e.g. the cache root was unreadable, issue #4) the next
  // recovery attempt refused with "this cloud has been edited since import"
  // about a cloud the user had only just imported and never touched.
  //
  // `divergedFromSource` is preserved rather than forced false: handleOctreeMissing
  // already refuses to rebuild a genuinely diverged cloud, so it is falsy here,
  // and preserving keeps that the caller's invariant instead of this writer's.
  const handleRebuildScanOctree = useCallback((id: string, data: PointCloudData) => {
    setScans(prev => prev.map(s => (s.id === id ? { ...s, data } : s)));
  }, []);

  // A session edit that leaves the octree alone (an erase or a label stroke,
  // before "Apply") still makes the source FILE a stale copy of the cloud. Say
  // so at once: octree recovery reads `divergedFromSource` to decide whether a
  // missing octree may be rebuilt from that file, and doing so would silently
  // bring back every erased point. Only the flag changes (functional update, so
  // a concurrent write of the cloud's data is never overwritten by a stale copy);
  // `sourcePath` goes with it, as in handleUpdateScanData.
  const handleMarkScanEdited = useCallback((id: string) => {
    setScans(prev => prev.map(s => (
      s.id === id && s.data?.octree && !s.data.octree.divergedFromSource
        ? { ...s, data: { ...s.data, octree: { ...s.data.octree, divergedFromSource: true } },
            sourcePath: undefined, asciiFormat: undefined }
        : s
    )));
  }, []);

  const handleUpdateScanParams = useCallback((id: string, params: ScanParameters | undefined) => {
    setScans(prev => prev.map(s =>
      s.id === id ? { ...s, params } : s
    ));
  }, []);

  // Record or clear a scan's Auto-Register provenance. Not routed through
  // scene.commit: the registration it describes is a baked geometry change and
  // therefore an explicit undo BOUNDARY (see sceneActions' header), so putting
  // the flag alone on the history stack would let an undo strip the badge off a
  // cloud that is still sitting in its registered pose. "Reset Registration" is
  // the reversal path, and it moves the geometry back as well as clearing this.
  const handleUpdateScanRegistration = useCallback((id: string, registration: ScanRegistration | undefined) => {
    setScans(prev => prev.map(s =>
      s.id === id ? { ...s, registration } : s
    ));
  }, []);

  const handleUpdateScanLabel = useCallback((id: string, label: string) => {
    const before = scene.state.scans.find(s => s.id === id)?.label;
    if (before === label) return;
    scene.commit({ label: 'Rename scan', actions: [{ t: 'property', kind: 'scan', id, key: 'label', before, after: label }] });
  }, [scene]);

  const handleUpdateScanColor = useCallback((id: string, color: string) => {
    const before = scene.state.scans.find(s => s.id === id)?.color;
    if (before === color) return;
    scene.commit({ label: 'Change scan color', actions: [{ t: 'property', kind: 'scan', id, key: 'color', before, after: color }] });
  }, [scene]);

  const handleAddScan = useCallback((scan: Scan) => {
    addScanTx(scan, 'Add scan');
    setSelectedScanIds(new Set([scan.id]));
  }, [addScanTx]);

  const handleAddScans = useCallback((newOnes: Scan[]) => {
    if (newOnes.length === 0) return;
    addScansTx(newOnes, newOnes.length > 1 ? 'Add scans' : 'Add scan');
    setSelectedScanIds(new Set(newOnes.map(s => s.id)));
  }, [addScansTx]);

  // ── RIEGL raw project import ────────────────────────────────────────────
  //
  // A .riproject is a DIRECTORY of scan positions, so this can't ride the
  // ordinary file-import path (which reads bytes per path). The flow is:
  //   pick directory → inspect (fast) → user selects positions → extract to LAS
  //   → import each LAS through the NORMAL cloud path → one batched add.
  //
  // Extraction is what makes this worth a bespoke flow: each position becomes
  // an ordinary LAS, so everything downstream — sessions, octrees, the viewer —
  // needs no RIEGL-specific handling at all.
  const [rieglProjectPath, setRieglProjectPath] = useState<string | null>(null);
  const [rieglRivlibPath, setRieglRivlibPath] = useState<string | null>(null);
  const rieglResolveRef = useRef<
    ((selection: RieglProjectSelection | null) => void) | null
  >(null);

  const chooseRieglScans = useCallback(
    (path: string): Promise<RieglProjectSelection | null> =>
      new Promise((resolve) => {
        rieglResolveRef.current = resolve;
        setRieglProjectPath(path);
      }),
    [],
  );

  // `presetPath` skips the picker: a dropped RIEGL project folder already knows
  // its path (see onDropCapture), and re-prompting would be absurd.
  const handleImportRieglProject = useCallback(async (presetPath?: string) => {
    const picked = presetPath ?? await window.electronAPI?.dialog.open({
      directory: true,
      title: 'Select a RIEGL project (.riproject or .PROJ)',
    });
    if (typeof picked !== 'string' || !picked) return;

    const settings = await getSettings().catch(() => null);
    const rivlibPath = settings?.rivlibPath ?? null;
    setRieglRivlibPath(rivlibPath);

    // The dialog runs the inspect itself so its own spinner covers the wait,
    // and it surfaces a 503 (Docker down / RiVLib unset) inline rather than as
    // a toast detached from the thing the user just clicked.
    const selection = await chooseRieglScans(picked);
    setRieglProjectPath(null);
    if (!selection || selection.scans.length === 0) return;
    const chosen = selection.scans;

    // Let the user pick which scalars to keep, as every other path-backed
    // import does. One wizard step covers the whole project: the reader
    // produces the same schema for every position, so per-position choices
    // would be noise. Canceling here cancels the import.
    const wizard = await openImportWizard([
      { path: picked, fileName: picked.split('/').pop() ?? 'RIEGL project' },
    ]);
    if (!wizard) return;
    // A RIEGL project is a fixed-layout format, so the choice arrives as
    // `droppedSlugs` (the wizard's Import checkboxes) rather than inside a
    // positional column plan, which is always null here. The extract endpoint
    // takes a KEEP list, so invert: everything the preview offered, minus the
    // unticked slugs. Undefined when nothing was dropped, which the backend
    // reads as "keep everything" (and it force-keeps `is_miss` regardless).
    const keepSlugs = (wizard[0]?.droppedSlugs?.length ?? 0) > 0
      ? (wizard[0]?.keptSlugs ?? [])
      : undefined;

    importCanceledRef.current = false;
    const controller = new AbortController();
    importAbortRef.current = controller;
    setImportProgress({
      current: 1,
      total: chosen.length,
      title: 'Importing RIEGL project',
      label: `Extracting ${chosen.length} scan position${chosen.length > 1 ? 's' : ''}…`,
      hint: 'Reading .rxp through RiVLib — expect tens of seconds per position.',
      fraction: null,
    });

    try {
      const project = await extractRieglProject(picked, chosen, rivlibPath, keepSlugs ?? null, {
        signal: controller.signal,
        onRunId: (id: string) => { importRunIdRef.current = id; },
        onProgress: (fraction: number | null, message: string) =>
          setImportProgress((p) => {
            if (!p) return p;
            const parsed = parseRieglProgress(message);
            return {
              ...p,
              current: parsed ? parsed.current : p.current,
              total: parsed ? parsed.total : p.total,
              label: parsed ? parsed.label : message,
              fraction,
            };
          }),
      }, selection.frame);
      if (importCanceledRef.current) return;

      // The backend already built a cloud session (and its octree) for every
      // position while streaming, so there is nothing left to import here — no
      // file to re-read, no second pass. This loop only wraps each session in a
      // Scan.
      const newScans: Scan[] = [];
      const okScans = project.scans.filter(
        (s: RieglScanPosition) => s.session && !s.error,
      );
      // One color per position. A project with more than 8 setups is ordinary,
      // so this needs the cycling allocator rather than a per-iteration union
      // (which freezes on one color once the palette is used up).
      const allocateColor = makeScanColorAllocator();
      for (const s of okScans) {
        if (importCanceledRef.current) break;
        const data = buildPointCloudFromOctree(
          s.session!,
          // Provenance: the project directory, since no per-scan file exists.
          picked,
          `${s.name}`,
          { sessionId: s.session!.session_id },
        );
        newScans.push({
          id: crypto.randomUUID(),
          label: s.name,
          visible: true,
          color: allocateColor(),
          data,
          // The scan pattern (.pat or .scn), the instrument, the origin and —
          // on a registered import — the pose decomposed into heading and tilt
          // all ride in on scan_params.
          params: s.scan_params
            ? scanParametersFromFile(s.scan_params)
            : undefined,
          sourcePath: picked,
        });
      }

      // Positions the backend could not build. A per-position failure no longer
      // aborts the run (see main.py's on_scan), so these are DROPPED from an
      // otherwise successful import — and a silently short scan list is exactly
      // the failure the user cannot diagnose. Named explicitly instead.
      const failed = project.scans.filter((s: RieglScanPosition) => s.error);

      if (newScans.length === 0 && failed.length > 0 && !importCanceledRef.current) {
        showToast({
          title: 'RIEGL import failed',
          message:
            `No scan position could be imported. ${failed[0].name}: ` +
            `${failed[0].error}`,
          type: 'error',
        });
      }

      if (newScans.length > 0 && !importCanceledRef.current) {
        handleAddScans(newScans);
        const warned = project.scans.filter((s: RieglScanPosition) => s.warning);
        // Say what actually happened. A .PROJ is routinely a MIX — some
        // positions surveyed, some falling back to a meter-level prior — so a
        // blanket "run ICP" is as unhelpful as a blanket "they're aligned".
        const placed = okScans.filter(
          (s: RieglScanPosition) => s.registration === 'registered',
        ).length;
        const unplaced = newScans.length - placed;
        const alignment =
          selection.frame === 'registered' && placed > 0
            ? unplaced > 0
              ? `${placed} placed by the project's registration; ${unplaced} from a meter-level prior — run ICP on those.`
              : 'Placed by the project\u2019s own registration — no ICP needed.'
            : 'Scans are unregistered — run ICP to align them.';
        const failedNote = failed.length
          ? ` ${failed.length} position${failed.length > 1 ? 's' : ''} failed ` +
            `and ${failed.length > 1 ? 'were' : 'was'} skipped — ` +
            `${failed[0].name}: ${failed[0].error}`
          : '';
        showToast({
          title: `Imported ${newScans.length} RIEGL scan position${newScans.length > 1 ? 's' : ''}`,
          message:
            alignment +
            (warned.length ? ` ${warned.length} had multi-return warnings.` : '') +
            failedNote,
          type: failed.length || warned.length ? 'warning' : 'success',
        });
      }
    } catch (err) {
      if (!importCanceledRef.current) {
        showToast({
          title: 'RIEGL import failed',
          message: describeBackendError(err, 'RIEGL import').message,
          type: 'error',
        });
      }
    } finally {
      setImportProgress(null);
      importAbortRef.current = null;
      importRunIdRef.current = null;
    }
    // `scans.length` used to be listed to keep the color seed fresh; the
    // allocator reads scansRef itself now, and the body has no other
    // scan-list read.
  }, [chooseRieglScans, handleAddScans, makeScanColorAllocator]);

  // Stitch multiple data-bearing scans into one. The result is data-only —
  // a merged cloud has no single defined origin, so any source params are
  // dropped. By default the sources are REMOVED from the scene and undo
  // restores them (params included) from the snapshot; with
  // `opts.retainOriginals` they stay in the scene, hidden, and undo removes
  // only the merged cloud (visibility is outside the undo model).
  //
  // The merge itself runs in the BACKEND (POST /api/cloud/session/merge): real
  // clouds are octree-backed and their points live in the backend session, NOT
  // in `data.positions` (which is an empty Float32Array — see pointCloudTypes).
  // The old renderer-side concatenation of `data.positions` therefore collapsed
  // every octree cloud to the origin (issue #3: green dot, un-framable camera).
  // The backend reads the in-RAM arrays, reconciles differing global shifts, and
  // unions scalar columns, returning a new session + octree we wrap as a Scan.
  const handleStitchScans = useCallback(async (
    ids: string[], opts?: StitchOptions,
    // Sessions an earlier attempt re-created (a cost prompt's retry), by scan id.
    reuse: Record<string, string> = {},
  ) => {
    if (ids.length < 2) return;
    // Retain mode: the sources stay in the scene (hidden) rather than being
    // removed. The backend merge already leaves the input sessions untouched,
    // so this is purely a matter of which actions the transaction carries.
    const retain = opts?.retainOriginals ?? false;

    const scansToStitch = scans.filter(s => ids.includes(s.id) && s.data);
    if (scansToStitch.length < 2) return;

    const fileNames = scansToStitch.map(s => s.data!.fileName?.replace(/\.[^.]+$/, '') || 'cloud');
    const newFileName = `${fileNames.join('_')}_stitched`;
    const newScanId = crypto.randomUUID();

    // Build the ONE unified-history transaction that removes each original scan
    // (carrying its session for deferred-free, so undo can restore it intact) and
    // adds the stitched scan. A single Cmd+Z reverses the whole stitch.
    const commitStitch = (newData: PointCloudData) => {
      const newScan: Scan = {
        id: newScanId,
        label: newFileName,
        visible: true,
        color: scansToStitch[0].color,
        data: newData,
        // No params on the merged scan — origin is no longer meaningful.
      };
      // From the LIVE scene, not the one this handler closed over minutes ago:
      // see stitchRemoveActions.
      const removeActions = retain ? [] : stitchRemoveActions(
        sceneRef.current.state, scansToStitch.map((s) => s.id));
      sceneRef.current.commit({
        label: retain
          ? `Stitch ${scansToStitch.length} scans (kept originals)`
          : `Stitch ${scansToStitch.length} scans`,
        actions: [
          ...removeActions,
          // `sessionId` rides on the add for the same reason addScanTx carries it:
          // undo pushes this transaction onto the redo stack, where the merged
          // scan is off screen but its backend session is still resident. Without
          // the id, the store's free check never sees that session and a stitch
          // that's undone and then superseded by another edit leaks it into the
          // sidecar until quit. (Deleting the merged scan normally is already
          // covered — removeScansTx reads the id off the scan itself.)
          {
            t: 'add', kind: 'scan', id: newScan.id, object: newScan,
            sessionId: newData.octree?.sessionId ?? null,
          },
        ],
      });
      // Hide the retained sources rather than removing them, so the viewport
      // looks the same as a destructive stitch. Deliberately OUTSIDE the
      // transaction: SceneAction's `property` kind covers label/color/opacity/
      // colorMode only — visibility is intentionally not undoable — and
      // extending the action model for a cosmetic flag isn't worth it. The
      // documented consequence: undoing a retained stitch removes the merged
      // cloud but leaves the originals hidden until the user unhides them.
      if (retain) for (const s of scansToStitch) handleHideScan(s.id);
      setSelectedScanIds(new Set([newScan.id]));
      showToast({
        type: 'success',
        title: 'Scans Stitched',
        message: retain
          ? `Combined ${scansToStitch.length} scans into ${newData.pointCount.toLocaleString()} points — originals kept and hidden`
          : `Combined ${scansToStitch.length} scans into ${newData.pointCount.toLocaleString()} points`,
      });
    };

    // Partition into octree/session-backed (points in the backend) vs genuinely
    // flat (real in-RAM positions, no session — synthetic overlays). A flat cloud
    // that still has a source path can be re-sessioned; one with neither can't be
    // merged server-side (there's no inline-points session-create path).
    const isOctreeBacked = (s: Scan) =>
      Boolean(s.data?.octree?.sessionId || s.data?.octree?.sourceXyzPath);
    const flatOnly = scansToStitch.filter(s => !isOctreeBacked(s));

    // All genuinely flat → the old in-RAM concatenation is correct (these clouds
    // DO carry real positions). Kept for synthetic (skeleton/mesh-derived) clouds.
    if (flatOnly.length === scansToStitch.length) {
      commitStitch(stitchFlatClouds(scansToStitch, newFileName));
      return;
    }
    // Mixed flat + octree can't be unified without an inline-session path — fail
    // loudly rather than silently drop the flat cloud or collapse it.
    if (flatOnly.length > 0) {
      showToast({
        type: 'error',
        title: 'Cannot stitch these clouds together',
        message: `${flatOnly.map(s => scanDisplayName(s)).join(', ')} ${flatOnly.length === 1 ? 'is' : 'are'} not backed by a source file, so they can't be merged with imported clouds. Export them first, then stitch.`,
        duration: 0,
      });
      return;
    }

    // All octree/session-backed → merge in the backend.
    const includeMisses = opts?.includeMisses ?? true;
    const stitchLabel = `Merging ${scansToStitch.length} clouds into one`;
    // `current: 1` of `total: 1` so the bar is driven by the backend's streamed
    // fraction (BulkImportProgress fills `current - 1 + fraction` of `total`).
    setStitchProgress({ current: 1, total: 1, label: stitchLabel, fraction: 0, hint: 'Combining points and rebuilding the octree — large scans can take a while.' });
    const abort = new AbortController();
    stitchAbortRef.current = abort;
    stitchRunIdRef.current = null;
    // Sessions re-created from source files for this stitch, by scan id. They
    // belong to no scan, so the stitch frees them itself when it ends, success
    // included (the merged cloud is its own copy). The one exception is a cost
    // prompt, which takes them over for the retry. See lib/stitchSessions.ts.
    const recreated: Record<string, string> = {};
    let handedToPrompt = false;
    try {
      // Ensure every input has a live session id. A cloud whose session was
      // evicted (backend restart / idle) but still has a source path is
      // re-created from that path (deterministic — same cache id), mirroring
      // handleOctreeMissing.
      const inputs: StitchInput[] = scansToStitch.map((s) => {
        const octree = s.data!.octree!;
        return {
          scanId: s.id,
          sessionId: octree.sessionId ?? null,
          recreate: async (signal) => {
            // No live session: the only way to get points is to re-read the
            // source file. That is only valid while the cloud still matches
            // that file — an edited cloud (baked transform, applied crop,
            // filter, split) would silently merge its PRE-EDIT geometry.
            if (octree.divergedFromSource) {
              throw new Error(
                `"${s.data!.fileName ?? s.label}" has been edited since import and its cached data ` +
                `is no longer loaded, so stitching it would use the original unedited file. ` +
                `Re-import and redo the edits, then stitch.`,
              );
            }
            const rebuilt = await createCloudSession(
              octree.sourceXyzPath,
              octree.asciiFormat ?? null,
              octree.columnPlan ?? null,
              octree.worldShift ?? null,
              // Positions 5-6 are defaults. 7 and 9 make this cancelable: the
              // signal tears down the fetch and the run id is what Cancel
              // sends to /api/cancel so the backend stops too.
              null, null, signal, undefined,
              (runId) => { stitchRunIdRef.current = runId; },
              null, null,
              // The SOURCE UNIT is part of the rebuild descriptor: this re-reads
              // the raw file, still in its original unit. Without it a feet scan
              // whose session was swept (30-min idle TTL — routine) comes back
              // 3.28x larger and is merged at that scale into a meter batch.
              octree.sourceUnits ?? null,
            );
            return rebuilt.session_id;
          },
        };
      });
      const sessionIds = await resolveStitchSessions(inputs, recreated, abort.signal, reuse);
      stitchRunIdRef.current = null;

      const { merged, warnings: stitchNotes } = await sessionMerge(sessionIds, {
        includeMisses,
        acknowledgeCost: opts?.acknowledgeCost ?? false,
        signal: abort.signal,
        onRunId: (runId) => { stitchRunIdRef.current = runId; },
        onProgress: (fraction, message) => {
          setStitchProgress((prev) => prev && {
            ...prev,
            fraction: fraction ?? prev.fraction,
            label: message ? `${stitchLabel} — ${message}` : prev.label,
          });
        },
      });

      // Wrap the merged session's octree as a PointCloudData. Carry column
      // plan / ascii / categoricals from the FIRST input for provenance; the new
      // session id routes the merged cloud's own edits. scanOrigin/scanParams are
      // intentionally dropped (a merged multi-scan cloud has no single origin).
      const firstOctree = scansToStitch[0].data!.octree!;
      const newData = buildPointCloudFromOctree(
        { ...merged, cache_dir: merged.cache_dir ?? '', cached: false },
        firstOctree.sourceXyzPath,
        newFileName,
        {
          asciiFormat: firstOctree.asciiFormat ?? null,
          columnPlan: firstOctree.columnPlan ?? null,
          categoricalAttributes: firstOctree.categoricalAttributes,
          sessionId: merged.session_id,
          worldShift: merged.world_shift ?? null,
          // The backend merges provenance by an all-must-agree rule (a mixed
          // batch reports none), so take the MERGED session's answer rather
          // than the first input's — every input is already meters, so this is
          // only about what to report.
          sourceUnits: merged.source_units ?? null,
          sourceUnitScale: merged.source_unit_scale ?? null,
          continuousAttributes: firstOctree.continuousAttributes,
          classPalettes: firstOctree.classPalettes,
        },
      );
      if (newData.octree) {
        newData.octree.hasMisses = merged.has_misses;
        newData.octree.missOctreeCacheId = merged.miss_octree_cache_id ?? null;
        // A merged cloud is many clouds' points; `sourceXyzPath` (carried from
        // the first input for provenance) does NOT describe it, so it must never
        // be rebuilt from that file.
        newData.octree.divergedFromSource = true;
      }
      commitStitch(newData);
      if (stitchNotes?.length) {
        showToast({
          type: 'info', title: 'Columns changed by the stitch',
          message: stitchNotes.join(' '), duration: 12000,
        });
      }
    } catch (err) {
      if (err instanceof CostWarningError) {
        // Not a failure: the backend wants a yes before a big merge. The
        // prompt resends the same request with acknowledgeCost, and takes over
        // the re-created sessions so the retry does not import them again.
        handedToPrompt = true;
        setStitchCostPrompt({ ids, opts: opts ?? {}, warning: err.costWarning, recreated });
      } else if (err instanceof ScanCanceledError || err instanceof StitchCanceledError
                 || abort.signal.aborted) {
        showToast({ type: 'info', title: 'Stitch canceled', message: 'The clouds were left as they were.' });
      } else {
        const msg = err instanceof Error ? err.message : 'Failed to stitch clouds';
        showToast({ type: 'error', title: 'Stitch failed', message: msg, duration: 0 });
      }
    } finally {
      if (!handedToPrompt) freeStitchSessions(recreated);
      stitchAbortRef.current = null;
      stitchRunIdRef.current = null;
      setStitchProgress(null);
    }
  }, [scans, scene, handleHideScan]);

  const handleSavePointCloud = useCallback((data: PointCloudData, fileName: string) => {
    // Convert point cloud data to XYZ format
    const lines: string[] = [];

    // Add header with column names
    let header = 'X,Y,Z';
    if (data.colors) header += ',R,G,B';
    if (data.intensities) header += ',Intensity';
    lines.push(header);

    // Add data rows
    for (let i = 0; i < data.pointCount; i++) {
      const x = data.positions[i * 3].toFixed(6);
      const y = data.positions[i * 3 + 1].toFixed(6);
      const z = data.positions[i * 3 + 2].toFixed(6);

      let line = `${x},${y},${z}`;

      if (data.colors) {
        const r = Math.round(data.colors[i * 3] * 255);
        const g = Math.round(data.colors[i * 3 + 1] * 255);
        const b = Math.round(data.colors[i * 3 + 2] * 255);
        line += `,${r},${g},${b}`;
      }

      if (data.intensities) {
        line += `,${data.intensities[i].toFixed(4)}`;
      }

      lines.push(line);
    }

    const content = lines.join('\n');
    const blob = new Blob([content], { type: 'text/csv' });
    const url = URL.createObjectURL(blob);

    const link = document.createElement('a');
    link.href = url;
    link.download = fileName;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(url);

    showToast({ title: `Saved ${data.pointCount.toLocaleString()} points to ${fileName}`, type: 'success' });
  }, []);

  // File → Import menu entry point. The renderer dropzone's open() relies on a
  // programmatic <input>.click(), which Chromium gates on a transient user
  // gesture — a native-menu → IPC callback carries none, so the picker silently
  // failed to appear (the bug this replaces). The native Electron dialog is
  // shown by the main process and needs no renderer gesture; it also returns
  // absolute paths directly, which the backend importers and wizard want. We
  // read each chosen file's bytes (fs.readBinary) into a real File so the
  // existing File-based parsers work, and thread the path through explicitly.
  // Read on-disk paths into real File objects and route them through the import
  // pipeline. Shared by the native File→Import dialog (handleMenuImport) and the
  // OS "Open With" / file-association flow (onOpenFiles). Synthetic Files carry
  // no webUtils path, so the explicit on-disk path drives the backend importers
  // + the import wizard.
  const importPathsByType = useCallback(async (paths: string[], importType: ImportType) => {
    if (paths.length === 0) return;
    setImportProgress({ current: 0, total: paths.length, label: 'Reading files…' });
    const files: File[] = [];
    const okPaths: string[] = [];
    for (const p of paths) {
      try {
        // The header only: the import reads the file by path, and only a PLY or
        // CSV sniff looks at the bytes. A whole-file read here capped imports at
        // 2 GiB and held a copy of every selected file for the whole import;
        // the few imports that parse in the renderer fetch the rest themselves
        // (readWholeFile).
        const head = await window.electronAPI.fs.readBinary(p, HEADER_BYTES);
        const name = p.split(/[\\/]/).pop() ?? 'file';
        files.push(headerOnlyFile(head, name, p));
        okPaths.push(p);
      } catch (err) {
        showToast({ title: `Failed to read ${p}: ${err instanceof Error ? err.message : err}`, type: 'error' });
      }
    }
    if (files.length === 0) {
      setImportProgress(null);
      return;
    }
    if (files.length === 1) {
      await handleFileUpload(files[0], { importType, path: okPaths[0] });
    } else {
      await handleMultipleFiles(files, { importType, paths: okPaths });
    }
  }, [handleFileUpload, handleMultipleFiles]);

  const handleMenuImport = useCallback(async (importType: ImportType) => {
    setSettingsOpen(false);
    const picked = await openFileBrowser(importType);
    if (!picked || picked.paths.length === 0) return; // user canceled
    // Merged into the shared map, and only OUR entries removed afterwards: a
    // second File -> Import can start while this one is still reading files,
    // and neither may wipe the other's options (sending already-configured
    // files to the wizard) or outlive its own import.
    const presets = presetWizardResultsRef.current ?? new Map<string, WizardResult>();
    presetWizardResultsRef.current = presets;
    for (const [path, r] of picked.wizardResults) presets.set(path, r);
    const axes = presetMeshAxesRef.current;
    for (const path of picked.meshPaths) axes.set(path, picked.meshAxes);
    try {
      await importPathsByType(picked.paths, importType);
    } finally {
      for (const [path, r] of picked.wizardResults) {
        if (presets.get(path) === r) presets.delete(path);
      }
      for (const path of picked.meshPaths) {
        if (axes.get(path) === picked.meshAxes) axes.delete(path);
      }
      if (presets.size === 0 && presetWizardResultsRef.current === presets) presetWizardResultsRef.current = null;
    }
  }, [importPathsByType, openFileBrowser]);

  // Expose mesh import to the viewer's Tools toolbar / Tools menu "Import Model"
  // command. App owns the import browser (handleMenuImport), so the viewer
  // reaches it through this global — same bridge pattern as __handleUndo.
  useEffect(() => {
    (window as any).__importMesh = () => { void handleMenuImport('mesh'); };
    return () => { delete (window as any).__importMesh; };
  }, [handleMenuImport]);

  // OS "Open With" / file-association: main hands us the paths the OS asked
  // Phytograph to open. Auto-detect each by extension (point cloud / mesh /
  // skeleton / Helios XML) and route through the same importer as a manual
  // import. Main queues paths until we report ready, and ready means the BACKEND
  // answers, not that this component mounted: a file opened by double-click on a
  // cold launch used to import ~20 s before the backend was listening, so an OBJ
  // lost its materials and anything only the backend can read failed.
  useEffect(() => {
    const unsubscribe = window.electronAPI.onOpenFiles(({ paths }) => {
      if (openProjectFrom(paths)) return;
      void importPathsByType(paths, 'auto');
    });
    let mounted = true;
    void backendReady.then(() => {
      if (mounted) window.electronAPI.notifyRendererReady();
    });
    return () => {
      mounted = false;
      unsubscribe();
    };
  }, [importPathsByType, openProjectFrom]);

  // File → New: reset to a fresh app, exactly as if it had just launched. Rather
  // than hand-reset the hundreds of useState/refs scattered across App and the
  // viewer (fragile, and prone to drift as features are added), we remount the
  // App + SceneProvider subtree via a key bump in Root (onResetScene) — React
  // tears down the old tree and mounts a fresh empty one. Unlike the old window
  // reload this stays inside the renderer: the Python sidecar and its resolved
  // port survive, and the backend splash never reappears. Before remounting we
  // still free every backend session the renderer was holding (octree clouds +
  // plant sessions), since the remount discards those scans without going
  // through the history-eviction path that normally frees their sessions, so the
  // long-lived sidecar would otherwise leak that RAM. Best-effort — each delete
  // swallows its own errors — then remount regardless.
  const handleResetToNew = useCallback(async () => {
    // Every session the scene holds, including those only undo/redo history can
    // still reach (a deleted cloud, an undone import): the reset discards that
    // history, so freeing just the clouds on screen leaked the rest.
    const held = sessionsHeldByScene(scene.state);
    const deletions: Promise<unknown>[] = [
      ...[...held.clouds].map((sid) => deleteCloudSession(sid)),
      ...[...held.plants].map((sid) => deletePlantSession(sid)),
    ];
    await Promise.allSettled(deletions);
    // Overlay columns fetched for those sessions (tens of MB each on a large
    // cloud) would otherwise outlive the scene that showed them.
    clearOverlayColumnCache();
    onResetScene();
  }, [scene, onResetScene]);

  // Tell main whether closing right now would destroy work, so the window
  // 'close' / 'before-quit' handlers can confirm first (src/main/quitConfirm.ts).
  //
  // "Dirty" is "the scene holds something that is not in a saved project": a
  // cloud is at risk from the moment it is imported, and every edit after that
  // (crop, erase, filter, bake, label) exists only in RAM until File > Save
  // Project writes it. Main cannot read any of this, hence the push. Runs on every scene change — cheap, and staleness
  // here means either a missing warning or a spurious one.
  const sceneObjectCount =
    scans.length +
    scene.state.meshes.length +
    scene.state.skeletons.length +
    scene.state.qsms.length +
    scene.state.ladResults.length;
  // Whether the scene is exactly as last saved or opened as a project. The
  // viewer decides (it owns the viewer state a project also saves) and pushes
  // it here; see `projectUnchanged` in PointCloudViewer.
  const [unchangedSinceProjectSave, setUnchangedSinceProjectSave] = useState(false);
  useEffect(() => {
    (window as any).__setProjectUnchanged = (v: boolean) => setUnchangedSinceProjectSave(!!v);
    // Opening a project reuses File → New's reset: free the old sessions and
    // remount, after which the viewer takes the opened project.
    (window as any).__resetSceneForProject = () => handleResetToNew();
    return () => {
      delete (window as any).__setProjectUnchanged;
      delete (window as any).__resetSceneForProject;
    };
  }, [handleResetToNew]);
  // Clouds whose hand labels changed since they were last exported, pushed by
  // the viewer whenever it changes (for this confirmation and File > New's).
  // Labels are on the cloud from the stroke that paints them, so what is at
  // risk on close is not "uncommitted strokes" but labels never written out.
  const [unexportedLabelClouds, setUnexportedLabelClouds] = useState(0);
  useEffect(() => {
    window.electronAPI?.setSceneDirty?.({
      dirty: sceneObjectCount > 0 && !unchangedSinceProjectSave,
      unexportedLabelClouds,
    });
  }, [sceneObjectCount, unexportedLabelClouds, unchangedSinceProjectSave]);

  // Subscribe to application-menu commands dispatched from main (src/main/menu.ts).
  // Most menu items map to existing handlers; File → Import opens the in-app
  // file browser (handleMenuImport) rather than the renderer dropzone.
  useEffect(() => {
    const unsubscribe = window.electronAPI.onMenuCommand((payload) => {
      // A project save/open is modal (see projectBusyRef in the viewer): a
      // menu edit landing mid-save would make the file disagree with itself.
      if ((window as any).__projectBusy) return;
      if (browserOpenRef.current) {
        browserMenuRef.current?.(payload.kind);
        return;
      }
      switch (payload.kind) {
        case 'new':
          setNewConfirmOpen(true);
          break;
        case 'import-auto':
          void handleMenuImport('auto');
          break;
        case 'import-point-cloud':
          void handleMenuImport('pointcloud');
          break;
        case 'import-mesh':
          void handleMenuImport('mesh');
          break;
        case 'import-skeleton':
          void handleMenuImport('skeleton');
          break;
        case 'import-scan-xml':
          void handleMenuImport('scanxml');
          break;
        case 'import-qsm':
          void handleMenuImport('qsm');
          break;
        case 'import-riegl':
          void handleImportRieglProject();
          break;
        case 'export':
          setSettingsOpen(false);
          (window as any).__openExportPanel?.();
          break;
        case 'open-project':
        case 'save-project':
        case 'save-project-as':
          setSettingsOpen(false);
          (window as any).__projectCommand?.(payload.kind);
          break;
        case 'undo':
          (window as any).__handleUndo?.();
          break;
        case 'redo':
          (window as any).__handleRedo?.();
          break;
        case 'select-all':
          handleSelectAll();
          break;
        case 'deselect-all':
          handleDeselectAll();
          break;
        case 'reset-camera':
          (window as any).__resetPointCloudCamera?.();
          break;
        case 'fit-selection':
          (window as any).__zoomToSelection?.();
          break;
        case 'snap-view':
          (window as any).__snapToView?.(payload.direction);
          break;
        case 'feedback':
          setFeedbackMode(payload.mode);
          break;
        case 'about':
          setAboutOpen(true);
          break;
        case 'nav':
          // 'options' opens the Settings modal; 'viewer' just ensures it's closed.
          setSettingsOpen(payload.target === 'options');
          break;
        case 'tool':
          // Native Tools menu → run a tool by registry id. The viewer exposes
          // __runToolCommand; ensure we're on the viewer (not Settings) first.
          setSettingsOpen(false);
          (window as any).__runToolCommand?.(payload.toolId);
          break;
      }
    });
    return unsubscribe;
  }, [handleMenuImport, handleSelectAll, handleDeselectAll]);

  // Subscribe to backend crash/restart status pushed by the supervisor
  // (src/main/backend.ts). The sidecar holds imported clouds/plant sessions in
  // RAM, so a crash loses them even though the supervisor respawns it on the
  // same port — tell the user to re-import. `onBackendStatus` may be absent in
  // older preload builds, so guard the optional call.
  useEffect(() => {
    const unsubscribe = window.electronAPI.onBackendStatus?.((payload) => {
      if (payload.status === 'restarting') {
        showToast({
          title: 'The compute backend stopped unexpectedly — restarting…',
          type: 'error',
          duration: 0,
        });
      } else if (payload.status === 'ready') {
        showToast({
          title: 'The backend restarted. Re-import your data to continue.',
          type: 'info',
          duration: 0,
        });
      } else if (payload.status === 'failed') {
        // The native crash dialog (src/main/crashDialog.ts) is the actionable
        // surface here — it offers Reload / View Logs / Report. This toast is
        // just the non-blocking breadcrumb in case the dialog was dismissed.
        showToast({
          title: 'The compute backend could not be restarted — see the dialog to reload, view logs, or report.',
          type: 'error',
          duration: 0,
        });
      }
    });
    return unsubscribe;
  }, []);

  // Subscribe to auto-updater download progress pushed by src/main/updater.ts.
  // The installer is a few hundred MB, so without this the download is a silent
  // multi-minute stretch ending in an out-of-nowhere "restart to install"
  // dialog. `onUpdaterStatus` may be absent in older preload builds, so guard.
  useEffect(() => {
    const unsubscribe = window.electronAPI.onUpdaterStatus?.((payload) => {
      if (payload.status === 'downloading') {
        setUpdateDownload({ version: payload.version, percent: payload.percent, installing: false });
      } else if (payload.status === 'installing') {
        // The app is about to close, install and relaunch — ~10s during which
        // the window freezes and then vanishes. Swap the pill to an indefinite
        // "Restarting…" so that stretch reads as work, not a hang, and tell
        // main once it's actually on screen: it blocks hard right after, so an
        // un-acked notice would never get a frame. Double rAF because a single
        // one still fires before the compositor has presented the frame.
        setUpdateDownload({ version: payload.version, percent: null, installing: true });
        requestAnimationFrame(() => {
          requestAnimationFrame(() => {
            void window.electronAPI.notifyUpdaterStatusPainted?.();
          });
        });
      } else {
        // 'downloaded' hands off to the native restart prompt; 'error' is
        // reported in the log. Either way the pill's job is done.
        setUpdateDownload(null);
      }
    });
    return unsubscribe;
  }, []);

  // Calculate total points across data-bearing scans only.
  const totalPoints = scans.reduce((sum, s) => sum + (s.data?.pointCount ?? 0), 0);

  // Empty-state hint shown over the viewer canvas when no scans are loaded
  // (fresh launch, or after the scans are removed). Faint and click-through so
  // it never blocks canvas interaction or the drag-drop overlay; the global
  // dropzone and the File → Import menu remain the actual entry points.
  const renderEmptyHint = () => (
    <div data-testid="empty-viewer-hint" className="absolute inset-0 flex items-center justify-center pointer-events-none z-10">
      <div className="text-center px-8">
        <FileUp className="w-12 h-12 mx-auto mb-4 text-neutral-600" />
        <p className="text-lg font-medium text-neutral-300 mb-2">
          Drag scan files here or use Import
        </p>
        <p className="text-neutral-500 mb-4 text-sm">multiple files supported</p>
        <div className="flex flex-wrap justify-center gap-2 max-w-xl">
          {POINT_CLOUD_FORMATS.map(f => (
            <span key={f.ext} className="px-2 py-1 bg-blue-500/10 rounded text-xs text-blue-400">
              {f.ext}
            </span>
          ))}
          {MESH_FORMATS.map(f => (
            <span key={f.ext} className="px-2 py-1 bg-green-500/10 rounded text-xs text-green-400">
              {f.ext}
            </span>
          ))}
          {SKELETON_FORMATS.map(f => (
            <span key={f.ext} className="px-2 py-1 bg-amber-500/10 rounded text-xs text-amber-400">
              {f.ext}
            </span>
          ))}
        </div>
      </div>
    </div>
  );

  // Render the 3D viewer
  const renderViewer = () => (
    <div className="flex-1 min-h-0 min-w-0 flex flex-col">
      {/* Toolbar */}
      <div className="bg-neutral-800 border-b border-neutral-700 px-4 py-2 flex items-center gap-4">
        <img src={logoImage} alt="Phytograph" className="w-6 h-6 object-contain" />
        <div className="flex items-center gap-2">
          <Box className="w-4 h-4 text-neutral-400" />
          <span className="text-sm font-medium text-neutral-200">
            {scans.length} Scan{scans.length !== 1 ? 's' : ''}
          </span>
          <span className="text-xs text-neutral-500">
            ({totalPoints.toLocaleString()} total points)
          </span>
        </div>

        <div className="flex-1" />

        <button
          data-testid="report-bug-btn"
          onClick={() => setFeedbackMode('bug')}
          title="Report a bug"
          className="px-3 py-1.5 text-sm bg-neutral-700 text-neutral-200 rounded hover:bg-neutral-600 transition-colors flex items-center gap-1"
        >
          <Bug className="w-4 h-4" />
          Report a Bug
        </button>
        <button
          data-testid="request-feature-btn"
          onClick={() => setFeedbackMode('feature')}
          title="Request a feature"
          className="px-3 py-1.5 text-sm bg-neutral-700 text-neutral-200 rounded hover:bg-neutral-600 transition-colors flex items-center gap-1"
        >
          <Lightbulb className="w-4 h-4" />
          Request a Feature
        </button>
      </div>

      {/* 3D Viewer. min-h-0/min-w-0 (here and on the ancestors up to the
          absolute inset-0 anchor) let the flex chain shrink below the canvas's
          current pixel size when the window shrinks — without them the canvas's
          intrinsic height props up every ancestor's min-content height, so the
          viewer ratchets to its largest-ever size and window shrinks crop the
          bottom overlays (axes gizmo, toolbar column) instead of reflowing. */}
      <div className="relative flex-1 min-h-0 min-w-0 flex flex-col">
        {/* One stacking column for every status pill in the app — the viewer's
            own long operations AND the update download below. They used to
            position themselves individually at top-center, so two at once
            landed on the same pixels and the shorter hid behind the longer.
            Concurrent pills are ordinary now: an applied crop hands its octree
            rebuild to a background queue and moves on to the next scan. */}
        <StatusPillHost>
        {/* Auto-update download progress. Same top-center pill the viewer's own
            long operations use, so a background download reads as "the app is
            busy with something" rather than nothing at all. Not cancelable —
            electron-updater has no cancel once downloadUpdate() is underway. */}
        {updateDownload && (
          <StatusPill
            testId={updateDownload.installing ? 'update-installing' : 'update-downloading'}
            label={
              updateDownload.installing
                ? 'Restarting to install the update…'
                : updateDownload.version
                  ? `Downloading update v${updateDownload.version}…`
                  : 'Downloading update…'
            }
            progress={updateDownload.percent != null ? updateDownload.percent / 100 : null}
          />
        )}
        <PointCloudViewer
          scans={scans}
          selectedScanIds={selectedScanIds}
          onToggleVisibility={handleToggleScanVisibility}
          onToggleScansVisibility={handleToggleScansVisibility}
          onHideScan={handleHideScan}
          onToggleMisses={handleToggleScanMisses}
          onToggleSelection={handleToggleScanSelection}
          onRemoveScans={handleRemoveScans}
          onSelectAll={handleSelectAll}
          onDeselectAll={handleDeselectAll}
          onSetScanSelection={handleSetScanSelection}
          onUpdateScanData={handleUpdateScanData}
          onRebuildScanOctree={handleRebuildScanOctree}
          onMarkScanEdited={handleMarkScanEdited}
          onUpdateScanParams={handleUpdateScanParams}
          onUpdateScanRegistration={handleUpdateScanRegistration}
          onUpdateScanLabel={handleUpdateScanLabel}
          onUpdateScanColor={handleUpdateScanColor}
          onSave={handleSavePointCloud}
          onAddScan={handleAddScan}
          onAddScans={handleAddScans}
          onStitchScans={handleStitchScans}
          importRefsCallback={handleImportRefsCallback}
          onUnexportedLabelsChange={setUnexportedLabelClouds}
          onViewerContentChange={setViewerHasContent}
          onRequestImportWizard={openImportWizard}
          onOpenSettings={() => setSettingsOpen(true)}
          settingsEpoch={settingsEpoch}
          className="flex-1"
        />
        {scans.length === 0 && !viewerHasContent && renderEmptyHint()}
        </StatusPillHost>
      </div>
    </div>
  );


  return (
    <div
      {...getRootProps()}
      // Resolve each dropped file's on-disk path from the raw `dataTransfer`
      // BEFORE react-dropzone re-wraps the File objects (the wrapped copies it
      // passes to `onDrop` return '' from webUtils.getPathForFile). Stash them by
      // identity for `onDrop` to thread through as explicit paths. Capture phase
      // so this runs before react-dropzone's own drop handler.
      onDropCapture={(e) => {
        try {
          const files = e.dataTransfer?.files ? Array.from(e.dataTransfer.files) : [];
          // A dropped RIEGL project (.riproject or .PROJ) is a DIRECTORY.
          // react-dropzone expands a folder into its contents, so by `onDrop`
          // it has already become ~100
          // .rxp/.jpg/.ppm files and the generic importer rejects every one of
          // them ("Unsupported file format: .ppm"). This capture phase sees the
          // un-expanded entry, which is the only place the folder can still be
          // recognized as a single thing.
          const rieglDir = files
            .map((f) => {
              let p: string | undefined;
              try { p = window.electronAPI?.getPathForFile?.(f) || undefined; }
              catch { p = undefined; }
              return p;
            })
            .find((p) => isRieglProjectPath(p));
          if (rieglDir) {
            e.preventDefault();
            e.stopPropagation();
            // Stopping propagation means react-dropzone never sees this drop —
            // so its `onDrop` (the ONLY place `setIsDragOver(false)` runs) never
            // fires and the "Drop to load scans" overlay stays up forever,
            // covering the dialog we just opened. Clear it ourselves.
            setIsDragOver(false);
            droppedPathsRef.current.clear();
            void handleImportRieglProject(rieglDir);
            return;
          }
          for (const f of files) {
            let p: string | undefined;
            try { p = window.electronAPI?.getPathForFile?.(f) || undefined; } catch { p = undefined; }
            if (p) droppedPathsRef.current.set(fileKey(f), p);
          }
        } catch { /* best-effort; onDrop falls back to in-renderer parse */ }
      }}
      data-testid="app-root"
      className="flex h-screen flex-col bg-slate-50 select-none"
    >
      {/* Wrap the dropzone input so we can attach data-testid without fighting react-dropzone's prop spread. */}
      <span data-testid="app-dropzone-input-wrap">
        <input {...getInputProps()} data-testid="app-dropzone-input" />
      </span>

      <div className="flex flex-1 min-h-0">

      {/* Main Content — the viewer is the only page; Settings is a modal overlay. */}
      <div className="flex-1 flex flex-col overflow-hidden relative">
        <div className="absolute inset-0 flex flex-col">
          {renderViewer()}
        </div>
      </div>

      {/* Import progress modal for imports (drag-drop or File → Import).
          Reuses the same BulkImportProgress
          component as the Helios XML and per-scan attach pathways so every
          import shows an identical modal. Cancel really stops the backend work
          (kills the PotreeConverter child) — it does not just hide the dialog. */}
      <BulkImportProgress progress={importProgress} onCancel={cancelImport} />

      <RieglProjectDialog
        projectPath={rieglProjectPath}
        rivlibPath={rieglRivlibPath}
        onResolve={(picked) => {
          setRieglProjectPath(null);
          rieglResolveRef.current?.(picked);
          rieglResolveRef.current = null;
        }}
      />

      {/* Stitch Clouds merge progress — reuses the same modal as imports, but
          with its own header (the default reads "Importing scans…"). */}
      <BulkImportProgress progress={stitchProgress} title="Stitching clouds…" onCancel={cancelStitch} />

      {/* A stitch past the cost guideline (time or memory): say what it will
          take before committing to it, and offer the smaller stitch when sky/
          miss points are a large part of it. */}
      {stitchCostPrompt && (
        <div className="fixed inset-0 z-50 flex items-center justify-center" onKeyDown={(e) => e.stopPropagation()}>
          <div className="absolute inset-0 bg-black/60 backdrop-blur-sm" />
          <div
            data-testid="stitch-cost-dialog"
            className="relative bg-neutral-800 rounded-xl shadow-2xl border border-neutral-700 w-full max-w-md mx-4 p-6"
          >
            <h2 className="text-lg font-semibold text-white mb-2">Large stitch</h2>
            <p data-testid="stitch-cost-message" className="text-sm text-neutral-300 mb-3">
              {stitchCostPrompt.warning.message}
            </p>
            <p className="text-xs text-neutral-500 mb-5">
              Stitching fewer clouds at a time, then stitching the results, keeps each step smaller.
            </p>
            <div className="flex flex-wrap justify-end gap-2">
              <button
                data-testid="stitch-cost-cancel"
                onClick={() => {
                  freeStitchSessions(stitchCostPrompt.recreated);
                  setStitchCostPrompt(null);
                }}
                className="px-4 py-2 bg-neutral-700 hover:bg-neutral-600 text-neutral-100 rounded-lg transition-colors text-sm"
              >
                Cancel
              </button>
              {(stitchCostPrompt.warning.misses ?? 0) > 0 && stitchCostPrompt.opts.includeMisses !== false && (
                <button
                  data-testid="stitch-cost-without-misses"
                  onClick={() => {
                    const { ids, opts, recreated } = stitchCostPrompt;
                    setStitchCostPrompt(null);
                    // A smaller request gets its own estimate, so it is NOT
                    // pre-acknowledged: the backend prompts again if it is
                    // still past the guideline.
                    void handleStitchScans(ids, { ...opts, includeMisses: false, acknowledgeCost: false }, recreated);
                  }}
                  className="px-4 py-2 bg-neutral-700 hover:bg-neutral-600 text-neutral-100 rounded-lg transition-colors text-sm"
                >
                  Stitch without sky/miss points
                </button>
              )}
              <button
                data-testid="stitch-cost-confirm"
                onClick={() => {
                  const { ids, opts, recreated } = stitchCostPrompt;
                  setStitchCostPrompt(null);
                  void handleStitchScans(ids, { ...opts, acknowledgeCost: true }, recreated);
                }}
                className="px-4 py-2 bg-green-600 hover:bg-green-500 text-white rounded-lg transition-colors text-sm"
              >
                Stitch anyway
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Feedback dialog — opened from the toolbar buttons or Help menu. */}
      <FeedbackDialog
        isOpen={feedbackMode !== null}
        mode={feedbackMode ?? 'bug'}
        onClose={() => setFeedbackMode(null)}
      />

      {/* About dialog — opened from the app menu (macOS) or Help menu (Win/Linux). */}
      <AboutDialog isOpen={aboutOpen} onClose={() => setAboutOpen(false)} />

      {/* "New" confirmation — File → New resets the app to a fresh, empty state
          (the same as a relaunch). Unrecoverable, so confirm first. */}
      {newConfirmOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center" onKeyDown={(e) => e.stopPropagation()}>
          <div className="absolute inset-0 bg-black/60 backdrop-blur-sm" />
          <div
            data-testid="new-confirm-dialog"
            className="relative bg-neutral-800 rounded-xl shadow-2xl border border-neutral-700 w-full max-w-sm mx-4 p-6"
          >
            <h2 className="text-lg font-semibold text-white mb-2">New project</h2>
            <p className="text-sm text-neutral-300 mb-4">
              This clears everything — all point clouds, meshes, skeletons, plant
              models, scans, and analysis results — and resets the app to a fresh
              start. This can&rsquo;t be undone.
            </p>
            {/* Hand-made labels are the one thing here that cannot be recomputed,
                so call them out specifically rather than relying on the generic
                "clears everything" line. */}
            {unexportedLabelClouds > 0 && (
              <p
                data-testid="new-confirm-label-warning"
                data-count={unexportedLabelClouds}
                className="text-sm text-amber-400 mb-6"
              >
                {unexportedLabelClouds === 1
                  ? '1 point cloud has hand labels that have not been exported.'
                  : `${unexportedLabelClouds} point clouds have hand labels that have not been exported.`}
                {' '}They will be lost — export first to keep them.
              </p>
            )}
            <div className="flex justify-end gap-2">
              <button
                data-testid="new-confirm-cancel"
                onClick={() => setNewConfirmOpen(false)}
                className="px-4 py-2 bg-neutral-700 hover:bg-neutral-600 text-neutral-100 rounded-lg transition-colors text-sm"
              >
                Cancel
              </button>
              <button
                data-testid="new-confirm-clear"
                onClick={() => { setNewConfirmOpen(false); void handleResetToNew(); }}
                className="px-4 py-2 bg-red-600 hover:bg-red-500 text-white rounded-lg transition-colors text-sm"
              >
                Clear everything
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Settings dialog — opened from the app menu (macOS) or File menu (Win/Linux) via ⌘,/Ctrl+,. */}
      <SettingsDialog
        isOpen={settingsOpen}
        onClose={() => { setSettingsOpen(false); setSettingsEpoch((n) => n + 1); }}
      />

      {/* Drag overlay */}
      {isDragOver && (
        <div className="fixed inset-0 bg-slate-500/20 backdrop-blur-sm flex items-center justify-center z-50 pointer-events-none">
          <div className="bg-white rounded-2xl p-8 shadow-2xl">
            <FileUp className="w-16 h-16 text-slate-600 mx-auto mb-4" />
            <p className="text-xl font-medium text-slate-800">Drop to load scans</p>
          </div>
        </div>
      )}

      {/* Import wizard — shown for every path-backed point-cloud import
          whose options weren't already chosen in the File -> Import browser
          (drag-drop, Open-With, Helios XML, RIEGL). Settles the pending
          openImportWizard promise on Import (results) or Cancel (null). */}
      {/* File -> Import browser. Settles openFileBrowser's promise. */}
      {browserRequest && (
        <FileBrowserDialog
          importType={browserRequest.type}
          initialDir={browserRequest.initialDir}
          recentDirs={browserRequest.recentDirs}
          initialMeshAxes={browserRequest.meshAxes}
          sceneShifts={sceneShifts}
          menuHandlerRef={browserMenuRef}
          onCancel={() => settleBrowser(null)}
          onImport={(r) => settleBrowser(r)}
        />
      )}

      {wizardInputs && (
        <PointCloudImportWizard
          inputs={wizardInputs}
          sceneShifts={sceneShifts}
          onCancel={() => settleWizard(null)}
          onComplete={(results) => settleWizard(results)}
        />
      )}

      <ToastContainer />
      </div>
    </div>
  );
}

export default App;
