// Is macOS's updater (Squirrel.Mac's ShipIt) installing an update into this app
// right now? Electron-free so it can be unit-tested.
//
// After "Restart now", the app quits and ShipIt takes over: it verifies the
// downloaded bundle's signature (26-95 s measured on our ~1 GB bundle), and only
// then swaps it into place. Just before the swap it counts running instances of
// the app and, if there are any, gives up:
//
//   Aborting update attempt because there are 1 running instances of the target app
//   Installation cancelled: ... "App Still Running Error"
//
// So a user who gets impatient during that half minute and clicks the Dock icon
// launches the OLD version, which cancels the update; the old version then finds
// the update again and asks them to go through it all a second time. That
// happened (ShipIt_stderr.log, 2026-12-08). The fix is for a launch that finds an
// install in progress to get out of the way: ShipIt reopens the app itself.
//
// The relaunch ShipIt does once it is done must NOT read as pending, or the
// updated app would quit itself. The install ShipIt is still alive for a few
// milliseconds after it launches the new version, so "ShipIt is running" alone is
// not enough: the update bundle must also hold a version different from ours.
// After a successful install we ARE that version (and the bundle is gone).
//
// Every uncertain case answers "not pending": wrongly quitting is far worse than
// wrongly staying, which only costs a retry of the update.

export interface PendingInstallProbe {
  /** Contents of a file, or null if it can't be read. */
  readFile(path: string): string | null;
  /** stdout of `launchctl list <label>`, or null if the job isn't loaded. */
  launchctlList(label: string): string | null;
}

export interface PendingInstall {
  pending: boolean;
  /** Why, for the log. */
  reason: string;
  /** The version being installed, when known. */
  updateVersion?: string;
}

export function shipItStatePath(homeDir: string, bundleId: string): string {
  return `${homeDir}/Library/Caches/${bundleId}.ShipIt/ShipItState.plist`;
}

/** CFBundleShortVersionString from an XML Info.plist (what electron-builder writes). */
export function bundleVersionFromInfoPlist(xml: string): string | null {
  const m = /<key>CFBundleShortVersionString<\/key>\s*<string>([^<]+)<\/string>/.exec(xml);
  return m ? m[1].trim() : null;
}

/** True when `launchctl list <label>` shows the job with a live process. */
export function launchctlShowsRunning(output: string): boolean {
  return /"PID"\s*=\s*\d+\s*;/.test(output);
}

export function detectPendingMacInstall(opts: {
  homeDir: string;
  bundleId: string;
  currentVersion: string;
  probe: PendingInstallProbe;
}): PendingInstall {
  const { homeDir, bundleId, currentVersion, probe } = opts;

  const stateText = probe.readFile(shipItStatePath(homeDir, bundleId));
  if (stateText == null) return { pending: false, reason: 'no ShipIt state file' };

  let updateBundleURL: unknown;
  try {
    updateBundleURL = (JSON.parse(stateText) as { updateBundleURL?: unknown }).updateBundleURL;
  } catch {
    return { pending: false, reason: 'ShipIt state file is not JSON' };
  }
  if (typeof updateBundleURL !== 'string' || !updateBundleURL.startsWith('file://')) {
    return { pending: false, reason: 'ShipIt state names no update bundle' };
  }

  let bundlePath: string;
  try {
    bundlePath = decodeURIComponent(new URL(updateBundleURL).pathname).replace(/\/$/, '');
  } catch {
    return { pending: false, reason: 'update bundle URL does not parse' };
  }
  const infoPlist = probe.readFile(`${bundlePath}/Contents/Info.plist`);
  if (infoPlist == null) return { pending: false, reason: 'update bundle is gone' };
  const updateVersion = bundleVersionFromInfoPlist(infoPlist);
  if (!updateVersion) return { pending: false, reason: 'update bundle has no version' };
  if (updateVersion === currentVersion) {
    return { pending: false, reason: `already running the update (v${updateVersion})`, updateVersion };
  }

  const job = probe.launchctlList(`${bundleId}.ShipIt`);
  if (job == null || !launchctlShowsRunning(job)) {
    return { pending: false, reason: `v${updateVersion} is staged but ShipIt is not running`, updateVersion };
  }
  return { pending: true, reason: `ShipIt is installing v${updateVersion}`, updateVersion };
}
