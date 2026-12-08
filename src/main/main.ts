import { app, BrowserWindow, dialog, ipcMain, screen } from 'electron';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { startBackend, stopBackend, setBackendWindowGetter, setBackendFailedHandler, getBackendPort } from './backend.js';
import { getBackendToken } from './backendToken.js';
import { writeConnectionFile, removeConnectionFile } from './connectionFile.js';
import { registerIpc } from './ipc.js';
import { authorizeOpenPaths, extractFilePathsFromArgv } from './openPaths.js';
import { installApplicationMenu, applyMenuState } from './menu.js';
import { setupAutoUpdater, setInstallConfirm, setInstallAborted } from './updater.js';
import { detectPendingMacInstall } from './pendingMacUpdate.js';
import { readFileSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import { homedir } from 'node:os';
import { IPC, type FileDropPayload, type MenuStatePayload, type SceneDirtyPayload } from '../shared/ipc.js';
import { setSceneDirty, resetSceneDirty, shouldAllowClose, currentSceneDirty } from './quitConfirm.js';
import { RENDERER_DEV_PORT, EXPECTED_BACKEND_VERSION } from '../shared/constants.js';
import { registerOctreeSchemeAsPrivileged, registerOctreeProtocol } from './octreeProtocol.js';
import { initLogging, getLogDir, getLogSessionTag, setFatalErrorHandler, log } from './logger.js';
import { installCrashHandlers, showBackendFailedDialog, showFatalMainErrorDialog } from './crashDialog.js';
import { installRendererDiagnostics } from './rendererDiagnostics.js';
import {
  initCrashReporter,
  checkPreviousSession,
  markSessionStarted,
  clearCleanShutdownMarker,
  installCleanShutdownSignals,
} from './postMortem.js';

// Configure the unified session log before anything else logs. This also patches
// the main-process console.* onto the file transport, so every console.log below
// is persisted, and installs the uncaught-exception handler.
initLogging();
// Tell the spawned Python sidecar where to write its own rotating log file, so
// it lands next to the electron-log file and can be concatenated on export.
process.env.PHYTOGRAPH_LOG_DIR = getLogDir();
// And which session it belongs to, so the sidecar names its file
// phytograph-backend-<tag>.log — matching this launch's main-<tag>.log so an
// exported bug report pairs one main + one backend file per session.
process.env.PHYTOGRAPH_LOG_SESSION = getLogSessionTag();

// Arm native crash capture as early as possible — Crashpad runs in a separate
// OS process and captures a minidump even if the MAIN process dies natively
// (segfault/OOM), which no in-process handler can survive. Local-only (no
// upload); surfaced on the next launch by checkPreviousSession(). Must precede
// app.whenReady() so it's armed before anything can crash.
initCrashReporter();

// Ctrl+C in the dev terminal (SIGINT) and OS-requested quit (SIGTERM) don't run
// app's 'before-quit', so without this the clean-shutdown marker would survive
// and the NEXT launch would wrongly report a crash. Treat both as intentional:
// clear the marker + stop the backend, then exit 0. (SIGKILL / native crashes
// stay uncatchable and correctly trip the post-mortem path.)
// The backend's address and token for `phytograph.Backend.attach_app()` (see
// connectionFile.ts): published once the backend is up, withdrawn wherever the
// backend is stopped, so a script never finds a file pointing at a dead port.
function publishConnectionFile(): void {
  try {
    writeConnectionFile(app.getPath('userData'), {
      port: getBackendPort(),
      token: getBackendToken(),
      pid: process.pid,
      version: EXPECTED_BACKEND_VERSION,
    });
  } catch (e) {
    console.warn('[main] could not write the backend connection file:', e);
  }
}

function shutdownBackend(): void {
  try {
    removeConnectionFile(app.getPath('userData'));
  } catch {
    // Never let cleanup throw: stopping the backend matters more.
  }
  stopBackend();
}

installCleanShutdownSignals(shutdownBackend);

// Last-resort reaper. The two fatal-error paths (crashDialog's
// showFatalMainErrorDialog and logger's fallback) call process.exit(1) directly,
// which runs NEITHER 'before-quit' NOR the signal handlers above — so the
// sidecar was orphaned on every uncaught main-process exception. It is spawned
// `detached` on POSIX (its own process group, so we can kill the whole tree), so
// it does not die with its parent and nothing else ever reaps it: an orphan
// holds its port, its file handles and, with a cloud loaded, multiple GB of RAM.
// 'exit' only admits synchronous work — stopBackend() is synchronous by design
// (see its comment about the signal path). Safe to run twice: it no-ops once the
// child handle is cleared.
process.on('exit', () => {
  try {
    shutdownBackend();
  } catch {
    // Never let cleanup throw out of an exit handler.
  }
});

// Must run before app.whenReady(). `protocol.registerSchemesAsPrivileged` is
// a once-per-process call that has to be made while the protocol module is
// still configurable. Late registration is a silent no-op.
registerOctreeSchemeAsPrivileged();

const __dirname = dirname(fileURLToPath(import.meta.url));

// Cap the initial window on very large monitors so the app doesn't open at 5K.
// Matches the HeliosGUI reference (Dropbox/HeliosGUI_mockup/heliosgui-desktop/electron/main.ts).
const MAX_W = 1920;
const MAX_H = 1080;

// Resolve the BrowserWindow icon. macOS ignores this (Dock uses .icns from the
// app bundle), so we only really care about Windows (.ico) and Linux (.png).
// In dev, build/ lives at the repo root, one level above the compiled dist-main/.
// In packaged builds, build/icon.{png,ico} is shipped via extraResources to
// process.resourcesPath/build/.
function resolveIconPath(): string {
  const file = process.platform === 'win32' ? 'icon.ico' : 'icon.png';
  return app.isPackaged
    ? join(process.resourcesPath, 'build', file)
    : join(__dirname, '../build', file);
}

const isDev = !app.isPackaged;
// PHYTOGRAPH_E2E=1 is set by the Playwright launcher (tests/e2e/helpers/launchApp.ts):
//   - window starts hidden, unfocusable, off the taskbar/Window menu
//   - app registers as a macOS "accessory" (no Dock tile, no menu bar, no
//     foreground activation), so it never steals focus between specs
//   - devtools are suppressed even though Electron sees `isDev=true`
//   - app.quit() is invoked on window-all-closed even on darwin, so each
//     spec's app.close() actually exits the process and doesn't race the
//     next spec's launch
// PHYTOGRAPH_DEVTOOLS=1 is the opt-in to get the detached devtools window back
//   during `npm run dev`. It's a no-op under E2E.
const isE2E = process.env.PHYTOGRAPH_E2E === '1';
const wantDevTools = process.env.PHYTOGRAPH_DEVTOOLS === '1' && !isE2E;

// Demote to a background app: 'accessory' = no Dock, no menu bar, no Cmd-Tab,
// no automatic activation. Renderer windows can still be created and driven by
// Playwright over CDP.
//
// This runs at module top-level (before app.whenReady()) to demote as early as
// JS can, but it CANNOT prevent the Dock icon from appearing in the first
// place: Electron creates NSApp in PreBrowserMain(), well before
// PostEarlyInitialization() loads this file, so the process is already a
// registered foreground app by line 1 — hence the icon that flashes and
// vanishes. The real fix is LSUIElement=1 in the running bundle's Info.plist,
// which AppKit reads before any JS exists; E2E gets that from the patched
// bundle clone built by scripts/headless-electron.mjs.
//
// So keep this as the fallback, not the primary mechanism — it's what still
// applies on non-macOS, and whenever the clone is unavailable.
// Refs: https://www.electronjs.org/docs/latest/api/app#appsetactivationpolicypolicy-macos
//       https://github.com/electron/electron/issues/21970
//       https://github.com/electron/electron/issues/422 (LSUIElement is the only cure)
if (isE2E && process.platform === 'darwin') {
  app.setActivationPolicy('accessory');
}

// In dev, the running binary is node_modules/electron/dist/Electron.app, whose
// Info.plist labels the macOS menu bar "Electron" and ships the generic
// Electron .icns. Override both so dev runs feel like the real app — packaged
// builds already get this right via electron-builder's productName + icon.
// (Skip under E2E: tests assume an inert chrome.)
if (!isE2E) {
  app.setName('Phytograph');
}

let mainWindow: BrowserWindow | null = null;

// ── OS "Open With" / file-association handling ─────────────────────────────
// The OS can hand us files three ways: macOS fires 'open-file'; Windows/Linux
// pass paths in argv on a cold launch, and deliver a second launch's argv to
// the already-running first instance via 'second-instance'. All funnel into
// handleOpenPaths(), which queues anything that arrives before the renderer is
// ready (the window/backend take ~10-20s) and flushes on IPC.RendererReady.

// A launch during a macOS update install must get out of the way. After
// "Restart now" the app is gone for ~30-90 s while ShipIt verifies and swaps the
// bundle, and ShipIt CANCELS the update if any instance is running when it goes
// to swap — so clicking the Dock icon in that window used to relaunch the old
// version, cancel the update, and re-offer it (see pendingMacUpdate.ts). Quit
// before the backend or a window exists; ShipIt reopens the app when it's done.
// The notice closes itself: a dialog left open would keep this instance alive
// and cancel the update exactly as before.
const PENDING_UPDATE_NOTICE_MS = 3000;
let exitingForPendingUpdate = false;
if (!isE2E && app.isPackaged && process.platform === 'darwin') {
  let result;
  try {
    result = detectPendingMacInstall({
      homeDir: homedir(),
      bundleId: 'com.phytograph.app',
      currentVersion: app.getVersion(),
      probe: {
        readFile: (p) => {
          try {
            return readFileSync(p, 'utf8');
          } catch {
            return null;
          }
        },
        launchctlList: (label) => {
          const r = spawnSync('/bin/launchctl', ['list', label], { encoding: 'utf8', timeout: 2000 });
          return r.status === 0 ? r.stdout : null;
        },
      },
    });
  } catch (err) {
    result = { pending: false, reason: `probe failed: ${String(err)}` };
  }
  if (result.pending) {
    exitingForPendingUpdate = true;
    log.warn(`[updater] ${result.reason}; this launch exits so the install can finish.`);
    const version = 'updateVersion' in result && result.updateVersion ? ` v${result.updateVersion}` : '';
    void app.whenReady().then(async () => {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), PENDING_UPDATE_NOTICE_MS);
      try {
        await dialog.showMessageBox({
          type: 'info',
          buttons: ['OK'],
          title: 'Update in progress',
          message: `Phytograph${version} is still being installed.`,
          detail: 'It will reopen on its own when the update finishes.',
          signal: ctrl.signal,
        });
      } catch {
        // Aborted by the timer, or no dialog could be shown: exit either way.
      }
      clearTimeout(timer);
      app.exit(0);
    });
  }
}

// Single-instance lock: the user's chosen behavior is "import into the existing
// window" rather than spawning a second app (each would launch its own Python
// backend). Skipped under E2E — the Playwright suite launches several apps that
// all run `electron .` from the same userData dir, so a lock would make every
// app after the first quit immediately and break the suite.
if (!isE2E && !exitingForPendingUpdate) {
  const gotLock = app.requestSingleInstanceLock();
  if (!gotLock) {
    // Another Phytograph instance already owns the lock (both share the same
    // userData dir). It will receive our argv via 'second-instance' and import
    // any files we were launched with, so quitting here is the intended
    // behavior for a genuine double-launch. But the most common way to hit
    // this is *accidental*: running `npm run dev` while the installed
    // /Applications/Phytograph.app (or another dev instance) is still open —
    // in which case the dev instance quits before showing a window, which
    // looks like an opaque crash. Explain it loudly before exiting so the
    // developer knows exactly what happened and how to fix it, instead of
    // staring at a terminal that just stopped.
    const other = app.isPackaged ? 'another Phytograph instance' : 'the installed Phytograph.app (or another dev instance)';
    const msg =
      `Phytograph is already running — ${other} owns the single-instance lock, ` +
      `so this instance is exiting without opening a window.\n\n` +
      `Both share the same userData directory, so only one can run at a time. ` +
      `To launch this one, quit the other instance first:\n` +
      `  • Quit Phytograph from the menu / Dock, or\n` +
      `  • pkill -f '/Applications/Phytograph.app/Contents/MacOS/Phytograph'\n` +
      `then relaunch.`;
    // initLogging() already ran at module load, and it routes console.* through
    // electron-log — so this one line is visible in the `npm run dev` terminal
    // AND written to the main log file. An explicit warn adds a clean structured
    // entry at the right level.
    console.error(`\n[phytograph] ${msg}\n`);
    log.warn(`Single-instance lock not acquired: ${msg}`);
    app.quit();
  }
}

let pendingOpenPaths: string[] = [];
let rendererReady = false;

// Set once the user has approved discarding the session, so the single gesture
// "Cmd+Q with work open" prompts once rather than twice — 'before-quit' asks,
// then Electron closes the window, which would otherwise ask again in the
// window's own 'close' handler. Never cleared: it only becomes true on a quit
// that is already proceeding.
let quitConfirmed = false;

// The quit confirmation is a NATIVE modal, which under E2E has no driver to
// dismiss it — a previous beforeunload-based attempt hung Playwright's teardown
// for the full 180 s timeout. So it is suppressed whenever isE2E, EXCEPT when a
// spec opts in with PHYTOGRAPH_E2E_QUIT_CONFIRM, which arms the real handlers
// and answers them from this env var instead of opening a dialog:
//   'cancel'  → decline the close (the window must survive)
//   'discard' → accept it
// That lets a spec exercise the genuine 'close'/'before-quit' code path — the
// thing worth testing — with no modal in sight.
const e2eQuitAnswer = process.env.PHYTOGRAPH_E2E_QUIT_CONFIRM;
const quitConfirmArmed = !isE2E || !!e2eQuitAnswer;

/** Counts confirmations shown, so an E2E can assert the prompt actually fired
 *  rather than inferring it from the close being canceled. */
let quitConfirmShown = 0;

/** The native confirmation, injected into shouldAllowClose so the decision
 *  logic stays testable without opening a real dialog. Synchronous because
 *  'close'/'before-quit' must call preventDefault() during the callback. */
/** "Save Project…" in the quit confirmation: the close is canceled and the
 *  renderer runs File → Save Project (the same command as the menu item). */
function saveProjectFromQuit(): void {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send(IPC.MenuCommand, { kind: 'save-project' });
  }
}

function showQuitConfirm(opts: Parameters<Parameters<typeof shouldAllowClose>[0]>[0]): number {
  quitConfirmShown++;
  // Readable from Playwright's app.evaluate (which runs in main), so a spec can
  // assert the prompt actually fired instead of inferring it from the outcome.
  (globalThis as Record<string, unknown>).__quitConfirmShown = quitConfirmShown;
  if (e2eQuitAnswer) return e2eQuitAnswer === 'discard' ? 1 : 0;
  const win = mainWindow && !mainWindow.isDestroyed() ? mainWindow : undefined;
  return win ? dialog.showMessageBoxSync(win, opts) : dialog.showMessageBoxSync(opts);
}

function handleOpenPaths(paths: string[]): void {
  // Keeps only importable paths AND registers each with the fs allowlist — a
  // file the OS handed us is user-selected, just via the shell instead of our
  // own dialog. Without that the renderer's fs:readBinary is denied and the
  // import fails with "... is not a user-selected path".
  const importable = authorizeOpenPaths(paths);
  if (importable.length === 0) return;
  // `isDestroyed()` as well as the null check: a closed-but-not-yet-collected
  // BrowserWindow is truthy, and every call on it throws.
  if (rendererReady && mainWindow && !mainWindow.isDestroyed()) {
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.focus();
    mainWindow.webContents.send(IPC.OpenFiles, { paths: importable });
  } else {
    // Window/backend not up yet — queue; flushed on IPC.RendererReady.
    pendingOpenPaths.push(...importable);
  }
}

// macOS delivers file-association opens here. Register at top level (not inside
// whenReady) because on a cold launch macOS can fire this before the app is
// ready; queuing handles that. e.preventDefault() tells Electron we handled it.
app.on('open-file', (e, path) => {
  e.preventDefault();
  handleOpenPaths([path]);
});

function createWindow(): void {
  // E2E tests assume a known, stable 1200x800 window. The display-aware sizing
  // below would otherwise make pixel coordinates depend on the test machine's
  // monitor — that's not acceptable for the Playwright suite.
  let winWidth = 1200;
  let winHeight = 800;
  let shouldMaximize = false;
  if (!isE2E) {
    const { width: screenW, height: screenH } = screen.getPrimaryDisplay().workAreaSize;
    if (screenW <= MAX_W && screenH <= MAX_H) {
      winWidth = screenW;
      winHeight = screenH;
      shouldMaximize = true;
    } else {
      winWidth = Math.min(screenW, MAX_W);
      winHeight = Math.min(screenH, MAX_H);
    }
  }

  // The left toolbar column (View / Snap / Create / Tools cards) must render
  // uncropped at the minimum window height: below that it scroll-crops its
  // lower cards, which reads as broken.
  //
  // The budget is: 49px top bar + 16px top pad + the column's own content +
  // 64px bottom reserve, plus the window FRAME on the OUTER height.
  // The column's content tracks the tool count, so THIS NUMBER MOVES WHENEVER
  // A TOOL IS ADDED — it was 800 for the 24 tools of the original fix, then
  // 703px of cards for 26 (Label Points, Cross-section), and Compute Normals +
  // Scalar Fields took it to 29 tools and 739px measured; Segment Plant Organs
  // and Tree Inventory then took it to 775px. window-resize.spec.ts
  // asserts the invariant, so it fails loudly rather than silently cropping —
  // and it did: both tools shipped without this number moving with them.
  //
  // The frame term is PER-PLATFORM, and hardcoding macOS's 28px title bar
  // silently under-budgeted Windows, where the title bar plus resize borders
  // come to ~39px. minHeight is an OUTER constraint, so the same 860 delivered
  // 832px of content on macOS but only 821 on Windows — 11px short, which is
  // exactly the crop the platform E2E job caught (clientHeight 692 against a
  // 703px column). macOS never saw it because 860 happens to be sufficient
  // there. Measure the frame instead of assuming it: the difference between
  // the outer and content heights is the real chrome on whatever platform this
  // is running on, so the content budget is honored everywhere.
  //
  // Capped to the display's work area so small screens (e.g. 1366x768
  // laptops) still get a window that fits on screen; the column falls back to
  // scrolling there.
  //
  // Note the E2E launch size above (1200x800) is now BELOW this minimum, and
  // deliberately so: Electron honors an explicit initial size, so the suite
  // still gets its stable 1200x800 and the pixel-coordinate specs are
  // unaffected. Only an explicit resize clamps to minHeight — which is exactly
  // what window-resize.spec.ts exercises.
  // The CONTENT the column needs: 775px of cards + 49 top bar + 16 pad + 64
  // bottom reserve. The frame is added after the window exists and can be
  // measured (see below) — it cannot be known before construction.
  const MIN_CONTENT_HEIGHT = 775 + 49 + 16 + 64;
  const workAreaHeight = screen.getPrimaryDisplay().workAreaSize.height;
  const minHeight = Math.min(MIN_CONTENT_HEIGHT + 28, workAreaHeight);

  mainWindow = new BrowserWindow({
    title: 'Phytograph',
    width: winWidth,
    height: winHeight,
    minWidth: 900,
    minHeight,
    center: true,
    icon: resolveIconPath(),
    // E2E invisibility stack:
    //   show:false        — never display the window
    //   skipTaskbar:true  — also keeps it out of the macOS Window menu
    // We intentionally LEAVE focusable at its default `true`. Setting
    // focusable:false on macOS interferes with Playwright's CDP click
    // delivery (the renderer never receives the synthetic events), so the
    // app.setActivationPolicy('accessory') call above is doing the
    // heavy lifting for focus-stealing prevention instead.
    // Except on the Linux CI runner, where a never-shown window gets ~1 frame
    // a second: every Playwright click waited ~2 s for frames. Showing it on
    // the (virtual, unseen) xvfb display cut the E2E suite's summed test time
    // from 134 to 96 min. Disabling backgroundThrottling instead changed
    // nothing (143 vs 142 min) — it is compositing, not throttling. NOT on
    // Windows: a shown window on its service-session desktop failed 18 of 85
    // platform specs (backend never ready, clicks timing out). macOS windows
    // were never throttled, and a local run must not pop windows on screen.
    show: !isE2E || (!!process.env.CI && process.platform === 'linux'),
    skipTaskbar: isE2E,
    webPreferences: {
      preload: join(__dirname, '../dist-preload/preload.mjs'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
    },
  });

  // Re-derive minHeight from the frame this platform ACTUALLY draws. The value
  // passed to the constructor had to guess (28px, macOS's title bar), and that
  // guess under-budgets Windows by ~11px — enough to scroll-crop the toolbar
  // column's lowest card at the minimum height. getBounds() minus
  // getContentBounds() is the real chrome, whatever it is here.
  //
  // Only ever RAISE it. setMinimumSize is an explicit resize, and the E2E
  // launch size (1200x800) sits deliberately BELOW this minimum — see the note
  // above: the suite relies on Electron honoring the initial size so pixel
  // coordinates stay stable. Lowering the minimum is never needed (the guess is
  // only ever too small, never too large), but the call itself would drag the
  // 800px-high E2E window up to the new floor and shift every pixel coordinate
  // under it. That is what broke ground-outliers and grid-snap-roundtrip on
  // Linux, where the measured frame is ~0 and the correction went 860 -> 832.
  {
    const frame = mainWindow.getBounds().height - mainWindow.getContentBounds().height;
    const corrected = Math.min(MIN_CONTENT_HEIGHT + Math.max(0, frame), workAreaHeight);
    if (corrected > minHeight) mainWindow.setMinimumSize(900, corrected);
  }

  if (shouldMaximize) mainWindow.maximize();

  // Before the load starts, so a page that fails to load is logged. Only logs,
  // so E2E gets it too; the crash lines come from installCrashHandlers below
  // except under E2E, where that is skipped. See rendererDiagnostics.ts.
  installRendererDiagnostics(mainWindow.webContents, app, log, { logCrashes: isE2E });

  // Under E2E, the Vite dev server isn't running — load the prebuilt
  // renderer from dist-renderer just like production would. (npm run
  // build is a prereq for the E2E suite; see CLAUDE.md.)
  if (isDev && !isE2E) {
    // scripts/dev.mjs picks a free renderer port per session and passes it via
    // PHYTOGRAPH_RENDERER_PORT; fall back to the constant for a bare electron run.
    const rendererPort = Number(process.env.PHYTOGRAPH_RENDERER_PORT) || RENDERER_DEV_PORT;
    mainWindow.loadURL(`http://localhost:${rendererPort}`);
    if (wantDevTools) mainWindow.webContents.openDevTools({ mode: 'detach' });
  } else {
    mainWindow.loadFile(join(__dirname, '../dist-renderer/index.html'));
  }

  // Insurance: if anything tries to open devtools under E2E, slam it shut.
  if (isE2E) {
    mainWindow.webContents.on('devtools-opened', () => {
      mainWindow?.webContents.closeDevTools();
    });
  }

  // Forward file-drop events into the renderer via the same IPC channel name
  // that preload exposes for subscription.
  mainWindow.webContents.on('will-navigate', (event) => event.preventDefault());

  // Surface hard crashes (native renderer/GPU death that React's ErrorBoundary
  // can't catch) as a native dialog that points at the RIGHT log and can reload
  // the renderer in place — the backend (and its in-RAM data) survives a
  // renderer crash, so a reload can recover the session. Suppressed under E2E,
  // where a native modal would hang the Playwright driver. See crashDialog.ts.
  if (!isE2E) installCrashHandlers(mainWindow, reloadRenderer);

  // Drop the reference when the window goes away. The app quits once its last
  // window closes (see 'window-all-closed'), but that teardown is async, so
  // "closed but still running" is a real if brief state — and a destroyed
  // BrowserWindow is still TRUTHY. Without this, `rendererReady && mainWindow` passed and the next
  // `mainWindow.isMinimized()` threw "Object has been destroyed", which the
  // fatal handler turned into a crash dialog + process.exit(1) — triggered by
  // something as ordinary as double-clicking a .las in Finder. Clearing
  // `rendererReady` too routes those opens back through `pendingOpenPaths`, so
  // they are flushed when a window next reports ready.
  // Closing the window destroys the whole session (nothing is auto-persisted),
  // so confirm first when the scene holds anything. This covers the window's
  // own close affordances — the X button, Cmd+W — while 'before-quit' below
  // covers Cmd+Q / the app menu / the Dock. Both are needed: Cmd+Q runs
  // 'before-quit' before any window 'close', while closing the window reaches
  // 'before-quit' only afterwards, via 'window-all-closed' -> app.quit().
  //
  // Suppressed under E2E, where a native modal has no driver to dismiss it and
  // would hang every spec's teardown at app.close(). Same reasoning as the
  // crash dialogs above.
  if (quitConfirmArmed) {
    mainWindow.on('close', (event) => {
      // quitConfirmed: 'before-quit' may have already asked. Don't ask twice
      // for one user gesture.
      if (quitConfirmed) return;
      if (shouldAllowClose(showQuitConfirm, saveProjectFromQuit)) {
        // Closing the last window calls app.quit(), which fires 'before-quit'
        // — latch so that doesn't ask a second time for this one gesture.
        quitConfirmed = true;
        return;
      }
      event.preventDefault();
    });
  }

  mainWindow.on('closed', () => {
    mainWindow = null;
    rendererReady = false;
    // The scene died with the window; a later quit has nothing to warn about.
    resetSceneDirty();
    (globalThis as Record<string, unknown>).__sceneDirty = currentSceneDirty();
  });
}

/**
 * Recover the renderer after a crash. If the window is still alive (e.g. backend
 * 'failed', or a renderer crash that left the BrowserWindow intact) reload it;
 * otherwise recreate it. The backend is left running — startBackend() already
 * reuses a healthy sidecar on the same port, so a reload re-runs the renderer's
 * initBackendUrl() against the existing (or respawning) backend.
 */
function reloadRenderer(): void {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.reload();
  } else {
    createWindow();
  }
}

/**
 * Recovery for the backend-'failed' case: the supervisor gave up restarting the
 * sidecar, so a bare renderer reload wouldn't bring compute back. Re-arm and
 * restart the backend, then reload the renderer (which re-runs initBackendUrl
 * against the freshly spawned sidecar on the same port).
 */
async function restartBackendAndReload(): Promise<void> {
  try {
    await startBackend();
    publishConnectionFile();
  } catch (e) {
    console.error('[main] backend restart after failure threw:', e);
  }
  reloadRenderer();
}

app.whenReady().then(async () => {
  // Leave everything to ShipIt: no backend, no window (see exitingForPendingUpdate).
  if (exitingForPendingUpdate) return;
  // Override the dev Dock icon (node_modules/electron ships generic Electron
  // artwork). icon-dock.png pads the logo into a 1024x1024 canvas at the
  // ~80% safe-area size macOS expects, so it doesn't appear oversized next
  // to system apps. On packaged builds the .icns from the bundle wins;
  // calling setIcon there is harmless.
  if (!isE2E && process.platform === 'darwin' && app.dock) {
    const iconPath = app.isPackaged
      ? join(process.resourcesPath, 'build', 'icon-dock.png')
      : join(__dirname, '../build/icon-dock.png');
    app.dock.setIcon(iconPath);
  }

  registerIpc();
  registerOctreeProtocol();
  installApplicationMenu(() => mainWindow);

  setBackendWindowGetter(() => mainWindow);
  // When the sidecar exhausts its restart budget, the renderer already gets a
  // toast (App.tsx); also pop the native crash dialog so the user gets the
  // log/report/reload actions, not just a dismissable toast. Suppressed under
  // E2E (a native modal would hang the Playwright driver).
  if (!isE2E) {
    setBackendFailedHandler((cause) => showBackendFailedDialog(restartBackendAndReload, cause));
  }

  // Kick off the backend's (slow, ~10-20s cold) start NOW, before the synchronous
  // post-mortem dialog below — otherwise that modal blocks the event loop and the
  // sidecar doesn't even begin spawning until the user dismisses it. We await the
  // promise after the dialog so startup still completes before the window opens.
  const backendStarting = startBackend();

  // Post-mortem: detect whether the PREVIOUS session crashed (a native main-
  // process death no live handler can catch) and, if so, surface a recovery
  // dialog. MUST run before markSessionStarted() — it reads the old marker — and
  // is skipped under E2E (a native modal would hang Playwright). Then mark THIS
  // session as running; the marker is cleared on a clean quit (before-quit).
  if (!isE2E) checkPreviousSession();
  markSessionStarted();

  // Bridge: main can broadcast file-drop events to the focused window.
  // (No-op placeholder for now; native drag/drop happens in the renderer.)
  ipcMain.on('__file-drop-broadcast', (_e, payload: FileDropPayload) => {
    mainWindow?.webContents.send(IPC.FileDropEvent, payload);
  });

  // OS "Open With": the renderer signals it has mounted and can receive imports.
  // Mark ready and flush any paths the OS handed us before the window was up.
  ipcMain.on(IPC.RendererReady, () => {
    rendererReady = true;
    if (pendingOpenPaths.length > 0 && mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send(IPC.OpenFiles, { paths: pendingOpenPaths });
      pendingOpenPaths = [];
    }
  });

  // Menu items whose enabled state depends on the scene (e.g. Reset
  // Registration, dead unless something has actually been registered). The
  // native menu is built here and cannot see renderer state, so the renderer
  // pushes it.
  ipcMain.on(IPC.MenuState, (_e, payload: MenuStatePayload) => {
    applyMenuState(payload);
  });

  // Whether closing right now would discard work. Nothing in a session is
  // auto-persisted, so this is "the scene holds something", not a modified
  // flag — see quitConfirm.ts.
  ipcMain.on(IPC.SceneDirty, (_e, payload: SceneDirtyPayload) => {
    setSceneDirty(payload);
    // Readable from Playwright's app.evaluate (which runs in main), for the
    // same reason as __quitConfirmShown above. The renderer pushes this from a
    // useEffect, which runs AFTER React has committed the DOM and then travels
    // async IPC — so a spec that waits on a DOM row has NOT waited for main to
    // know the scene is dirty. It normally wins by microseconds and loses under
    // CI load, which closed a "dirty" scene with no prompt at all.
    (globalThis as Record<string, unknown>).__sceneDirty = currentSceneDirty();
  });

  // Windows/Linux: a second launch (e.g. double-clicking a file while the app is
  // already running) delivers its argv here, to the first instance. Focus the
  // existing window and import. (Never fires under the E2E no-lock path.)
  app.on('second-instance', (_e, argv) => {
    handleOpenPaths(extractFilePathsFromArgv(argv));
  });

  // Windows/Linux cold launch: file paths arrive in this process's argv. macOS
  // uses 'open-file' instead, so this is a no-op there. Gate on isPackaged so a
  // dev `electron .` run doesn't misread its own entry-script path as a file.
  if (app.isPackaged) {
    handleOpenPaths(extractFilePathsFromArgv(process.argv));
  }

  // Give the supervisor a way to reach the renderer with crash/restart status.
  // (Safe to set before the window exists: emitBackendStatus no-ops on null.)
  // A fatal uncaught exception in main can only show a dialog while the process
  // is still alive — so register the handler now (after app.whenReady, since
  // dialog.showMessageBoxSync needs the app ready). A crash before this point
  // falls back to logger.ts's plain log+exit. Suppressed under E2E (a native
  // modal would hang the Playwright driver).
  if (!isE2E) setFatalErrorHandler(showFatalMainErrorDialog);

  // The window must open even when backend startup fails — a dead backend
  // surfaces through the renderer's status UI and the supervisor's failure
  // dialog, both of which need a window to be useful. Before this guard, a
  // rejection here (Intel Macs + the v0.50.0 x64 dmg's arm64 backend: spawn
  // threw EBADARCH synchronously) died as an unhandled rejection BEFORE
  // createWindow(), leaving the app in the Dock with no window at all.
  try {
    await backendStarting;
    publishConnectionFile();
  } catch (e) {
    console.error('[main] backend startup threw; opening the window anyway:', e);
  }
  createWindow();
  setupAutoUpdater(() => mainWindow);
  // The updater asks about unsaved work BEFORE it installs, because
  // `quitAndInstall()` installs first and quits second — a veto raised by the
  // quit would arrive after the AppImage had already been replaced (and would
  // latch `quitAndInstallCalled`, so the update could never be retried).
  //
  // Answering here also means the user is asked exactly ONCE: approving the
  // discard latches `quitConfirmed`, so 'before-quit' does not ask again about
  // the quit the updater is about to perform.
  setInstallConfirm(() => {
    if (!quitConfirmArmed || quitConfirmed) return true;
    if (!shouldAllowClose(showQuitConfirm, saveProjectFromQuit)) return false;
    quitConfirmed = true;
    return true;
  });
  // The install that answer was for failed and the app is still running: the
  // discard approval no longer applies, so the next close must ask again.
  setInstallAborted(() => {
    quitConfirmed = false;
  });
});

// Closing the last window quits the app on EVERY platform, macOS included.
// The usual macOS convention (stay alive in the Dock with no window) buys
// nothing here: the whole session — every cloud, mesh and plant — lives in the
// window and the backend's RAM, and nothing is auto-persisted, so a Dock
// reopen could only ever start a brand-new session with a freshly spawned
// backend. That is a cold launch wearing a "still running" Dock dot, which
// misled users into expecting their work back. The window's 'close' handler
// has already asked about unsaved work and latched `quitConfirmed`, so the
// 'before-quit' this triggers tears down without asking a second time.
// (Quitting here also makes Playwright's app.close() exit the process under
// E2E, which it needs — refs playwright#20016, playwright#12189.)
app.on('window-all-closed', () => {
  app.quit();
});

app.on('before-quit', (event) => {
  // Confirm BEFORE any teardown: canceling the quit must leave a fully working
  // app, and stopBackend() would have killed the sidecar that holds every cloud
  // session. Covers Cmd+Q, the app-menu Quit, and Dock → Quit — none of which
  // pass through the window's 'close' handler on macOS.
  if (quitConfirmArmed && !quitConfirmed) {
    if (!shouldAllowClose(showQuitConfirm, saveProjectFromQuit)) {
      event.preventDefault();
      return;
    }
    quitConfirmed = true;
  }
  shutdownBackend();
  // A clean quit reached this handler — remove the marker so the next launch
  // knows the session ended normally. (A crash/SIGKILL never gets here, so the
  // marker survives and checkPreviousSession() detects the unclean exit.)
  clearCleanShutdownMarker();
});
