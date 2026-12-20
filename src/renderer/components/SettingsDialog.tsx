import { useState, useEffect, useCallback, useRef } from 'react';
import { parseDisplayPointBudgetDraft } from '../lib/displayPointBudget';
import { X, Settings as SettingsIcon } from 'lucide-react';
import { DebouncedNumberInput } from './DebouncedNumberInput';
import { RieglStatusBadge } from './RieglStatusBadge';
import {
  buildRieglImage,
  describeBackendError,
  getMemoryBudget,
  type MemoryBudgetInfo,
  type RieglStatus,
} from '../utils/backendApi';
import { getSettings, updateSettings, type AppSettings } from '../lib/store';
import { MIN_MEMORY_BUDGET_MB } from '../../shared/constants';
import { POINT_CLOUD_FORMATS, MESH_FORMATS, SKELETON_FORMATS } from '../lib/pointCloudParsers';

/** Bytes as GB for the memory readout, matching the MB field's units. */
function formatGb(bytes: number): string {
  const gb = bytes / 1024 ** 3;
  return `${gb >= 10 ? Math.round(gb) : Math.round(gb * 10) / 10} GB`;
}

/** Why a memory budget is too small to use, or null. The value is usually meant as GB. */
function memoryBudgetProblem(mb: number | null | undefined): string | null {
  if (mb == null || mb >= MIN_MEMORY_BUDGET_MB) return null;
  return `${mb} MB is ignored: the minimum is ${MIN_MEMORY_BUDGET_MB} MB. For ${mb} GB, enter ${mb * 1024}.`;
}

interface SettingsDialogProps {
  isOpen: boolean;
  onClose: () => void;
}

// App-wide preferences, persisted via electron-store (src/renderer/lib/store.ts).
// Replaces the old full-page Settings "view" that had no way out and exposed no
// real settings. These are genuinely global (not per-cloud) defaults; per-session
// overrides still live in the viewer's Display panel.
//
// Opened from the app/File menu (⌘,/Ctrl+,). Closes on X or Esc — never on a backdrop click (see modalBackdrop.test.ts).
export function SettingsDialog({ isOpen, onClose }: SettingsDialogProps) {
  const [settings, setSettings] = useState<AppSettings | null>(null);
  const [appVersion, setAppVersion] = useState<string | null>(null);
  // What the backend's memory budget actually resolved to. Fetched per open
  // (it moves with the machine's free memory) and null while in flight or if
  // the backend is unreachable — the readout is then simply omitted rather
  // than showing a wrong number.
  const [memory, setMemory] = useState<MemoryBudgetInfo | null>(null);

  // Load persisted settings + the real app version each time the dialog opens, so
  // it always reflects what's on disk (another surface could have changed it).
  useEffect(() => {
    if (!isOpen) return;
    let canceled = false;
    getSettings()
      .then((s) => {
        if (!canceled) setSettings(s);
      })
      .catch(() => {});
    void window.electronAPI?.backend
      ?.getInfo()
      .then((i) => {
        if (!canceled) setAppVersion(i.appVersion);
      })
      .catch(() => {});
    setMemory(null);
    getMemoryBudget()
      .then((m) => {
        if (!canceled) setMemory(m);
      })
      .catch(() => {});
    return () => {
      canceled = true;
    };
  }, [isOpen]);

  // Optimistically update local state and persist. Each control commits its own
  // field so the dialog has no separate "Save" step. Persists are CHAINED:
  // `updateSettings` is a read-modify-write over IPC, so two quick commits
  // (a blur and a click on the same gesture) could otherwise interleave and
  // the second overwrite the first; and the chain is what `close` waits on.
  const persistRef = useRef<Promise<unknown>>(Promise.resolve());
  const patch = useCallback((updates: Partial<AppSettings>) => {
    setSettings((prev) => (prev ? { ...prev, ...updates } : prev));
    persistRef.current = persistRef.current
      .then(() => updateSettings(updates))
      .catch(() => {});
  }, []);

  // Closing bumps the app's settings epoch, on which the viewer RE-READS the
  // store. A text field commits on blur, and the blur that a click on Done
  // causes lands a few microtasks before the click itself — so with a
  // fire-and-forget persist the viewer's re-read raced the write and came
  // back with the OLD value (observed: the display point budget staying at
  // the default until the dialog was opened and closed a second time).
  // Every close path therefore waits for the last persist to land first.
  const close = useCallback(() => {
    void persistRef.current.then(() => onClose());
  }, [onClose]);

  // Esc closes. Capture at document level so it works regardless of focus.
  useEffect(() => {
    if (!isOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        close();
      }
    };
    document.addEventListener('keydown', onKey, true);
    return () => document.removeEventListener('keydown', onKey, true);
  }, [isOpen, close]);

  // The memory-budget field is optional (blank = use Helios's default), so it's a
  // raw text draft rather than a DebouncedNumberInput. Seed the draft from the
  // loaded value; commit on blur/Enter, mapping blank or non-positive -> null.
  const [budgetDraft, setBudgetDraft] = useState('');
  useEffect(() => {
    setBudgetDraft(
      settings?.syntheticScanMemoryBudgetMb != null
        ? String(settings.syntheticScanMemoryBudgetMb)
        : '',
    );
  }, [settings?.syntheticScanMemoryBudgetMb]);
  const commitBudget = useCallback(() => {
    const trimmed = budgetDraft.trim();
    if (trimmed === '') {
      patch({ syntheticScanMemoryBudgetMb: null });
      return;
    }
    const n = parseInt(trimmed, 10);
    // Reject non-finite / non-positive: snap back to the persisted value.
    patch({ syntheticScanMemoryBudgetMb: Number.isFinite(n) && n > 0 ? n : null });
  }, [budgetDraft, patch]);

  // Backend memory budget: same optional-number shape as the scan budget above.
  // Blank = automatic (half of physical RAM, decided by the backend at start).
  const [memoryBudgetDraft, setMemoryBudgetDraft] = useState('');
  const [memoryBudgetError, setMemoryBudgetError] = useState<string | null>(null);
  useEffect(() => {
    // A value saved before the minimum existed is still on disk: say it is unused.
    setMemoryBudgetError(memoryBudgetProblem(settings?.memoryBudgetMb));
    setMemoryBudgetDraft(
      settings?.memoryBudgetMb != null ? String(settings.memoryBudgetMb) : '',
    );
  }, [settings?.memoryBudgetMb]);
  const commitMemoryBudget = useCallback(() => {
    const trimmed = memoryBudgetDraft.trim();
    setMemoryBudgetError(null);
    if (trimmed === '') {
      patch({ memoryBudgetMb: null });
      return;
    }
    const n = parseInt(trimmed, 10);
    if (n > 0 && n < MIN_MEMORY_BUDGET_MB) {
      setMemoryBudgetError(memoryBudgetProblem(n));  // not saved; the draft stays to correct
      return;
    }
    patch({ memoryBudgetMb: Number.isFinite(n) && n > 0 ? n : null });
  }, [memoryBudgetDraft, patch]);

  // Display point budget (millions of points): blank = the default 2 M.
  const [pointBudgetDraft, setPointBudgetDraft] = useState('');
  useEffect(() => {
    setPointBudgetDraft(
      settings?.displayPointBudgetM != null ? String(settings.displayPointBudgetM) : '',
    );
  }, [settings?.displayPointBudgetM]);
  const commitPointBudget = useCallback(() => {
    patch({ displayPointBudgetM: parseDisplayPointBudgetDraft(pointBudgetDraft) });
  }, [pointBudgetDraft, patch]);

  // RiVLib is picked as a DIRECTORY (it's a folder of bin/include/lib), which
  // the dialog IPC already supports and which also allowlists the path for fs
  // access. Bumping `rieglRefresh` re-probes the badge immediately, so the user
  // sees the result of their choice without reopening the dialog.
  const [rieglRefresh, setRieglRefresh] = useState(0);

  const chooseRivlib = useCallback(async () => {
    const picked = await window.electronAPI?.dialog.open({
      directory: true,
      title: 'Select the RiVLib folder',
    });
    if (typeof picked !== 'string' || !picked) return; // canceled
    patch({ rivlibPath: picked });
    setRieglRefresh((n) => n + 1);
  }, [patch]);

  const clearRivlib = useCallback(() => {
    patch({ rivlibPath: null });
    setRieglRefresh((n) => n + 1);
  }, [patch]);

  // The image can only ever be built locally — publishing one would mean
  // redistributing RiVLib, which its license forbids. Without this button a
  // fresh machine reaches "image not built" with no in-app way forward.
  const [rieglStatus, setRieglStatus] = useState<RieglStatus | null>(null);
  // Null while the first probe is in flight, and while it is we say nothing
  // platform-specific rather than guessing wrong for a second.
  const rieglRuntime = rieglStatus?.runtime ?? null;
  // 'native' covers Windows AND Linux, and almost nothing they need is the
  // same: a different RiVLib download, a different conventional folder, a
  // different compiler, a different library filename. Taken from the backend's
  // status rather than process.platform, because the backend is the single
  // authority on which host every RIEGL probe answered for.
  const rieglHostOs = rieglStatus?.hostOs ?? null;
  const rieglNativeLinux = rieglRuntime === 'native' && rieglHostOs === 'linux';
  const [buildingImage, setBuildingImage] = useState(false);
  const [buildError, setBuildError] = useState<string | null>(null);

  const buildRieglImageNow = useCallback(async () => {
    if (!settings?.rivlibPath) return;
    setBuildingImage(true);
    setBuildError(null);
    try {
      await buildRieglImage(settings.rivlibPath);
      setRieglRefresh((n) => n + 1); // re-probe so the badge flips to ready
    } catch (err) {
      setBuildError(describeBackendError(err, 'Building the RIEGL image').message);
    } finally {
      setBuildingImage(false);
    }
  }, [settings?.rivlibPath]);

  // Offer the build only when it's the ONE thing still missing: Docker up and
  // RiVLib valid, but no image. Any other gap has its own remedy, and building
  // would either fail or succeed without making the feature available.
  const canBuildImage =
    !!rieglStatus &&
    rieglStatus.platformSupported &&
    // Docker only. A native runtime has no image to build — the reader ships
    // inside the backend bundle — so offering the button there would promise a
    // fix for a problem that does not exist.
    rieglStatus.runtime === 'docker' &&
    rieglStatus.dockerPresent &&
    rieglStatus.rivlibValid &&
    // Missing OR out of date. Before the staleness probe existed this read
    // `!imageBuilt` alone, which hid the button in exactly the state whose
    // error message told the user to press it: an image built by an older
    // Phytograph still counts as "built".
    (!rieglStatus.imageBuilt || rieglStatus.imageStale);

  if (!isOpen) return null;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center" onKeyDown={(e) => e.stopPropagation()}>
      <div className="absolute inset-0 bg-black/60 backdrop-blur-sm" />

      <div
        data-testid="settings-dialog"
        className="relative bg-neutral-800 rounded-xl shadow-2xl border border-neutral-700 w-full max-w-lg mx-4 max-h-[85vh] flex flex-col overflow-hidden"
      >
        <div className="flex items-center justify-between px-4 py-3 border-b border-neutral-700 bg-neutral-800/90">
          <div className="flex items-center gap-2 text-sm font-medium text-neutral-200">
            <SettingsIcon className="w-4 h-4 text-neutral-400" />
            Settings
          </div>
          <button
            data-testid="settings-dialog-close"
            onClick={close}
            className="p-1 rounded hover:bg-neutral-700 transition-colors"
          >
            <X className="w-4 h-4 text-neutral-400" />
          </button>
        </div>

        <div className="px-5 py-4 overflow-y-auto space-y-6">
          {/* Display */}
          <section>
            <h3 className="text-xs font-semibold uppercase tracking-wide text-neutral-500 mb-3">Display</h3>

            <div className="space-y-4">
              <div className="flex items-center justify-between gap-4">
                <div>
                  <label className="block text-sm text-neutral-200">Default background</label>
                  <p className="text-[11px] text-neutral-500">Viewer canvas color on launch.</p>
                </div>
                <div className="flex rounded-md overflow-hidden border border-neutral-600">
                  {(['black', 'white'] as const).map((c) => (
                    <button
                      key={c}
                      data-testid={`settings-bg-${c}`}
                      onClick={() => patch({ defaultBackgroundColor: c })}
                      className={`px-3 py-1.5 text-xs capitalize transition-colors ${
                        settings?.defaultBackgroundColor === c
                          ? 'bg-neutral-600 text-white'
                          : 'bg-neutral-700 text-neutral-300 hover:bg-neutral-600/60'
                      }`}
                    >
                      {c}
                    </button>
                  ))}
                </div>
              </div>

              <div className="flex items-center justify-between gap-4">
                <div>
                  <label className="block text-sm text-neutral-200">Default point size</label>
                  <p className="text-[11px] text-neutral-500">Render size for newly-loaded clouds.</p>
                </div>
                <DebouncedNumberInput
                  data-testid="settings-default-point-size"
                  min={0.1}
                  max={20}
                  step={0.5}
                  value={settings?.defaultPointSize ?? 1}
                  onCommit={(v) => patch({ defaultPointSize: v })}
                  className="w-24 bg-neutral-700 text-neutral-200 text-sm rounded px-2 py-1.5 border border-neutral-600"
                />
              </div>

              <div className="flex items-center justify-between gap-4">
                <div>
                  <label className="block text-sm text-neutral-200">Scan marker size</label>
                  <p className="text-[11px] text-neutral-500">Scale factor for scan-position model markers (1 = real-world size).</p>
                </div>
                <DebouncedNumberInput
                  data-testid="settings-scan-marker-scale"
                  min={0.1}
                  max={20}
                  step={0.25}
                  value={settings?.scanMarkerScale ?? 1}
                  onCommit={(v) => patch({ scanMarkerScale: v })}
                  className="w-24 bg-neutral-700 text-neutral-200 text-sm rounded px-2 py-1.5 border border-neutral-600"
                />
              </div>
            </div>
          </section>

          {/* Performance */}
          <section>
            <h3 className="text-xs font-semibold uppercase tracking-wide text-neutral-500 mb-3">Performance</h3>
            <div className="flex items-start justify-between gap-4">
              <div className="flex-1">
                <label className="block text-sm text-neutral-200">Triangulate max points</label>
                <p className="text-[11px] text-neutral-500 leading-snug">
                  Streamed (octree) clouds are downsampled to this many points before triangulation to bound
                  memory. You'll be warned when a cloud is downsampled.
                </p>
              </div>
              <DebouncedNumberInput
                data-testid="settings-triangulate-max-points"
                min={1000}
                step={100000}
                parse={(s) => parseInt(s, 10)}
                value={settings?.triangulateMaxPoints ?? 5_000_000}
                onCommit={(v) => patch({ triangulateMaxPoints: v })}
                className="w-32 bg-neutral-700 text-neutral-200 text-sm rounded px-2 py-1.5 border border-neutral-600"
              />
            </div>
            <div className="flex items-start justify-between gap-4 mt-4">
              <div className="flex-1">
                <label className="block text-sm text-neutral-200">Miss detection distance (m)</label>
                <p className="text-[11px] text-neutral-500 leading-snug">
                  Fallback for tagging sky/miss points in scans that carry no <code>is_miss</code> column and no
                  <code> target_index</code> sentinel: points farther than this from the scanner are treated as
                  misses and excluded from the view. Defaults to Helios's 1001&nbsp;m placeholder distance.
                </p>
              </div>
              <DebouncedNumberInput
                data-testid="settings-miss-distance"
                min={1}
                max={100000}
                step={10}
                value={settings?.missDistanceThreshold ?? 1001}
                onCommit={(v) => patch({ missDistanceThreshold: v })}
                className="w-32 bg-neutral-700 text-neutral-200 text-sm rounded px-2 py-1.5 border border-neutral-600"
              />
            </div>
            <div className="flex items-start justify-between gap-4 mt-4">
              <div className="flex-1">
                <label className="block text-sm text-neutral-200">Synthetic scan memory budget (MB)</label>
                <p className="text-[11px] text-neutral-500 leading-snug">
                  Soft cap on the ray-tracing scratch buffers during a synthetic scan. Lower it to reduce peak
                  RAM on very large scans &mdash; the beam fan-out is chunked to stay near this budget, with
                  identical results. Leave blank to use Helios's automatic default (&asymp;4&nbsp;GiB on this
                  build). Never exceeds the overall memory budget below, whichever is lower.
                </p>
              </div>
              {/* Optional field: blank => null => Helios default. DebouncedNumberInput
                  can't represent "cleared" (it only commits finite parses), so per
                  the CLAUDE.md guidance this is a raw text input over a string draft
                  parsed at commit, mapping empty -> null. */}
              <input
                type="text"
                inputMode="numeric"
                data-testid="settings-synthetic-scan-memory-budget"
                placeholder="default"
                value={budgetDraft}
                onChange={(e) => setBudgetDraft(e.target.value)}
                onBlur={commitBudget}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') (e.target as HTMLInputElement).blur();
                }}
                className="w-32 bg-neutral-700 text-neutral-200 text-sm rounded px-2 py-1.5 border border-neutral-600"
              />
            </div>
            <div className="flex items-start justify-between gap-4 mt-4">
              <div className="flex-1">
                <label className="block text-sm text-neutral-200">Memory budget (MB)</label>
                <p className="text-[11px] text-neutral-500 leading-snug">
                  How much RAM the backend plans large point-cloud work against: how many heavy operations
                  run at once, when a cloud is kept on disk instead of in memory, and when a run is expensive
                  enough to ask before starting. Leave blank for automatic (half of this machine&rsquo;s RAM).
                  Takes effect the next time Phytograph starts.
                </p>
                {memory && (
                  <p
                    className="text-[11px] text-neutral-400 leading-snug mt-1"
                    data-testid="settings-memory-budget-detected"
                  >
                    {memory.source === 'env' ? 'Using ' : 'Auto: using '}
                    <span className="text-neutral-200">{formatGb(memory.budgetBytes)}</span>
                    {memory.source === 'fraction' && memory.physicalBytes > 0 && (
                      <> of {formatGb(memory.physicalBytes)} detected</>
                    )}
                    {memory.source === 'env' && <> (set here)</>}
                    {memory.admissionBytes > 0 && memory.admissionBytes < memory.budgetBytes && (
                      <>
                        {' '}&middot; {formatGb(memory.admissionBytes)} available for new work right
                        now, limited by free memory
                      </>
                    )}
                    {!memory.psutil && <> &middot; RAM could not be measured directly</>}
                  </p>
                )}
                {memoryBudgetError && (
                  <p
                    role="alert"
                    className="text-[11px] text-red-400 leading-snug mt-1"
                    data-testid="settings-memory-budget-error"
                  >
                    {memoryBudgetError}
                  </p>
                )}
              </div>
              <input
                type="text"
                inputMode="numeric"
                data-testid="settings-memory-budget"
                placeholder="auto"
                value={memoryBudgetDraft}
                onChange={(e) => setMemoryBudgetDraft(e.target.value)}
                onBlur={commitMemoryBudget}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') (e.target as HTMLInputElement).blur();
                }}
                className="w-32 bg-neutral-700 text-neutral-200 text-sm rounded px-2 py-1.5 border border-neutral-600"
              />
            </div>
            <div className="flex items-start justify-between gap-4 mt-4">
              <div className="flex-1">
                <label className="block text-sm text-neutral-200">Display point budget (million points)</label>
                <p className="text-[11px] text-neutral-500 leading-snug">
                  How many points of a streamed cloud are drawn at once, across the whole scene. More shows
                  finer detail on a large cloud at the cost of GPU memory and frame rate: 2 suits a laptop,
                  a discrete GPU handles 8&ndash;10, and a machine that struggles wants 1. Leave blank for
                  the default (2). Applies as soon as the dialog closes.
                </p>
              </div>
              <input
                type="text"
                inputMode="decimal"
                data-testid="settings-point-budget"
                placeholder="2"
                value={pointBudgetDraft}
                onChange={(e) => setPointBudgetDraft(e.target.value)}
                onBlur={commitPointBudget}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') (e.target as HTMLInputElement).blur();
                }}
                className="w-32 bg-neutral-700 text-neutral-200 text-sm rounded px-2 py-1.5 border border-neutral-600"
              />
            </div>
            <div className="flex items-start justify-between gap-4 mt-4">
              <div className="flex-1">
                <div className="flex items-center gap-2">
                  <label className="block text-sm text-neutral-200">RIEGL RiVLib folder</label>
                  <RieglStatusBadge
                    rivlibPath={settings?.rivlibPath ?? null}
                    refreshKey={rieglRefresh}
                    onStatus={setRieglStatus}
                  />
                </div>
                <p className="text-[11px] text-neutral-500 leading-snug">
                  Needed to import RIEGL raw scanner projects (<code>.riproject</code>,{' '}
                  <code>.PROJ</code>). RiVLib is proprietary and cannot be shipped with Phytograph
                  &mdash; download it from RIEGL's members area and select the extracted folder (the
                  one containing <code>bin/</code>, <code>include/</code>, <code>lib/</code>).
                  Nothing is copied; the folder is read directly.
                  {rieglNativeLinux ? (
                    <>
                      {' '}Get <strong>Part 1</strong> for <code>x86_64-linux-gcc9</code> &mdash; it
                      loads on any host with glibc 2.17 or newer, so it is the safe choice; a build
                      for a newer gcc works only if this machine's <code>libstdc++</code> is at
                      least that new. Extracting it to{' '}
                      <code>~/.local/share/Phytograph/rivlib</code> means you can skip choosing a
                      folder entirely &mdash; Phytograph looks there on its own. No Docker needed.
                    </>
                  ) : rieglRuntime === 'native' ? (
                    <>
                      {' '}Get the <code>x86_64-windows</code> build. Extracting it to{' '}
                      <code>%LOCALAPPDATA%\Phytograph\rivlib</code> means you can skip choosing a
                      folder entirely &mdash; Phytograph looks there on its own. No Docker needed.
                    </>
                  ) : rieglRuntime === 'docker' ? (
                    <>
                      {' '}Get <strong>Part 1</strong> for <code>x86_64-linux-gcc9</code> &mdash; the
                      Linux build is the one that matters, because RiVLib has no macOS build and
                      runs inside a container here, and no other gcc version will load. Requires
                      Docker.
                    </>
                  ) : null}
                </p>
                {settings?.rivlibPath && (
                  <p
                    data-testid="settings-rivlib-path"
                    className="text-[11px] text-neutral-400 mt-1 break-all font-mono"
                  >
                    {settings.rivlibPath}
                  </p>
                )}
                {/* Setup has several independent prerequisites and the badge can
                    only report one bit. Show them as a checklist so a failure
                    names WHICH step is unmet: a wrong RiVLib folder and an
                    unbuilt image otherwise look identical (both read
                    "unavailable", and a bad folder also hides the Build button
                    below, since building without RiVLib would succeed and still
                    leave the feature off).

                    Also shown when the feature IS available but sky shots are
                    not, which only happens natively. That state is easy to miss
                    precisely because import works: the scans come in, and only
                    Leaf Area Density later fails for want of a shell nobody was
                    told was absent. */}
                {rieglStatus && rieglStatus.platformSupported &&
                  (!rieglStatus.available || !rieglStatus.missesAvailable) && (
                  <ul
                    data-testid="settings-riegl-checklist"
                    className="mt-2 space-y-0.5 text-[11px]"
                  >
                    {(
                      rieglStatus.runtime === 'native'
                        ? ([
                            // `available` rather than `rivlibValid`: a folder can
                            // hold the right filename and still be unusable — a
                            // 32-bit build, or a download that stopped early —
                            // and the reason carries which.
                            ['rivlib', rieglStatus.available, 'RiVLib folder',
                             !settings?.rivlibPath
                               ? (rieglNativeLinux
                                   ? 'Not set — choose the extracted x86_64-linux-gcc9 folder'
                                   : 'Not set — choose the extracted x86_64-windows folder')
                               : rieglStatus.rivlibValid
                                 ? rieglStatus.reason
                                 : (rieglNativeLinux
                                     ? 'No lib/libscanifc.so here — pick the extracted folder'
                                     : 'No lib\\scanifc-mt-s.dll here — pick the extracted folder')],
                            // Keyed on missesAvailable, NOT toolchainPresent. On
                            // Windows a compiler is necessary but not sufficient,
                            // since the shim also needs a static library a
                            // runtime-only download leaves out; keying on the
                            // compiler put a tick here while sky shots were
                            // unavailable. On Linux it IS sufficient (the class
                            // is inside libscanifc.so), but the same key stays
                            // right there and keeps this one row honest on both.
                            ['toolchain', rieglStatus.missesAvailable,
                             'No-return (sky) shots',
                             rieglStatus.toolchainPresent
                               ? rieglStatus.reason
                               : rieglNativeLinux
                                 ? 'Needs a C++ compiler (sudo apt install g++, or '
                                   + 'sudo dnf install gcc-c++). Scans import without one, '
                                   + 'but with no sky shell — Leaf Area Density needs it'
                                 : 'Needs the free Visual Studio Build Tools with the "Desktop '
                                   + 'development with C++" workload. Scans import without them, '
                                   + 'but with no sky shell — Leaf Area Density needs it'],
                          ] as const)
                        : ([
                            // "Start Docker Desktop" is only right when a
                            // daemon is actually stopped. When the CLI itself
                            // cannot be found, Docker is often already running
                            // and starting it again changes nothing — say what
                            // is really missing instead.
                            ['docker', rieglStatus.dockerPresent, 'Docker running',
                             rieglStatus.dockerState === 'no_cli'
                               ? 'The docker command was not found — install Docker '
                                 + "Desktop, or enable its CLI tools if it's already installed"
                               : 'Start Docker Desktop'],
                            ['rivlib', rieglStatus.rivlibValid, 'RiVLib folder',
                             settings?.rivlibPath
                               ? 'No lib/libscanifc.so here — pick the extracted folder'
                               : 'Not set — choose the extracted Part 1 / x86_64-linux-gcc9 folder'],
                            ['image',
                             rieglStatus.imageBuilt && !rieglStatus.imageStale,
                             'Reader image up to date',
                             rieglStatus.imageStale
                               ? 'Built by an older version — your next import updates it automatically'
                               : rieglStatus.dockerPresent && rieglStatus.rivlibValid
                                 ? 'Use the button below'
                                 : 'Needs the steps above first'],
                          ] as const)
                    ).map(([key, ok, label, hint]) => (
                      <li
                        key={key}
                        data-testid={`settings-riegl-check-${key}`}
                        data-ok={ok ? 'true' : 'false'}
                        className="flex items-start gap-1.5"
                      >
                        <span className={ok ? 'text-green-400' : 'text-amber-400'}>
                          {ok ? '✓' : '✗'}
                        </span>
                        <span className={ok ? 'text-neutral-400' : 'text-neutral-300'}>
                          {label}
                          {!ok && <span className="text-neutral-500"> — {hint}</span>}
                        </span>
                      </li>
                    ))}
                  </ul>
                )}
                {canBuildImage && (
                  <button
                    data-testid="settings-riegl-build-image"
                    onClick={buildRieglImageNow}
                    disabled={buildingImage}
                    className="mt-2 px-3 py-1.5 text-xs rounded bg-blue-600/80 text-white border border-blue-500/50 hover:bg-blue-600 disabled:opacity-60 disabled:cursor-not-allowed"
                  >
                    {buildingImage
                      ? rieglStatus?.imageStale
                        ? 'Updating image…'
                        : 'Building image… (first run pulls a base image)'
                      : rieglStatus?.imageStale
                        ? 'Rebuild reader image'
                        : 'Build reader image'}
                  </button>
                )}
                {buildError && (
                  <p
                    data-testid="settings-riegl-build-error"
                    className="text-[11px] text-red-400 mt-1"
                  >
                    {buildError}
                  </p>
                )}
              </div>
              <div className="flex flex-col gap-1">
                <button
                  data-testid="settings-rivlib-choose"
                  onClick={chooseRivlib}
                  className="px-3 py-1.5 text-sm rounded bg-neutral-700 text-neutral-200 border border-neutral-600 hover:bg-neutral-600"
                >
                  Choose…
                </button>
                {settings?.rivlibPath && (
                  <button
                    data-testid="settings-rivlib-clear"
                    onClick={clearRivlib}
                    className="px-3 py-1 text-[11px] rounded text-neutral-400 hover:text-neutral-200"
                  >
                    Clear
                  </button>
                )}
              </div>
            </div>
          </section>

          {/* Supported formats (reference) */}
          <section>
            <h3 className="text-xs font-semibold uppercase tracking-wide text-neutral-500 mb-3">Supported formats</h3>
            <div className="space-y-3">
              <FormatGroup title="Point Clouds" accent="text-blue-400" badge="bg-blue-500/15 text-blue-300" formats={POINT_CLOUD_FORMATS} />
              <FormatGroup title="Meshes" accent="text-green-400" badge="bg-green-500/15 text-green-300" formats={MESH_FORMATS} />
              <FormatGroup title="Skeletons" accent="text-amber-400" badge="bg-amber-500/15 text-amber-300" formats={SKELETON_FORMATS} />
            </div>
          </section>
        </div>

        <div className="px-5 py-2.5 border-t border-neutral-700 flex items-center justify-between bg-neutral-800/90">
          <span className="text-[11px] text-neutral-500">
            Phytograph{appVersion ? ` ${appVersion}` : ''}
          </span>
          <button
            data-testid="settings-dialog-done"
            onClick={close}
            className="px-4 py-1.5 text-sm bg-neutral-700 hover:bg-neutral-600 text-neutral-100 rounded-md transition-colors"
          >
            Done
          </button>
        </div>
      </div>
    </div>
  );
}

function FormatGroup({
  title,
  accent,
  badge,
  formats,
}: {
  title: string;
  accent: string;
  badge: string;
  formats: readonly { ext: string; desc: string }[];
}) {
  return (
    <div>
      <h4 className={`text-xs font-medium mb-1.5 ${accent}`}>{title}</h4>
      <div className="grid grid-cols-2 gap-x-4 gap-y-1">
        {formats.map((f) => (
          <div key={f.ext} className="flex items-start gap-2 text-xs">
            <span className={`font-mono px-1.5 py-0.5 rounded ${badge}`}>{f.ext}</span>
            <span className="text-neutral-400">{f.desc}</span>
          </div>
        ))}
      </div>
    </div>
  );
}
