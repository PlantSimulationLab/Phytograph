import { describe, it, expect } from 'vitest';
import {
  detectPendingMacInstall,
  bundleVersionFromInfoPlist,
  launchctlShowsRunning,
  shipItStatePath,
  type PendingInstallProbe,
} from './pendingMacUpdate.js';

const HOME = '/Users/u';
const ID = 'com.phytograph.app';
const UPDATE = '/Users/u/Library/Caches/com.phytograph.app.ShipIt/update.lG99v0C/Phytograph.app';

// The state file exactly as Squirrel.Mac wrote it on 2026-12-08.
const STATE = JSON.stringify({
  bundleIdentifier: ID,
  launchAfterInstallation: true,
  targetBundleURL: 'file:///Applications/Phytograph.app/',
  updateBundleURL: `file://${UPDATE}/`,
  useUpdateBundleName: true,
});

const infoPlist = (v: string) =>
  `<?xml version="1.0"?><plist version="1.0"><dict>\n` +
  `  <key>CFBundleShortVersionString</key>\n  <string>${v}</string>\n</dict></plist>`;

// `launchctl list com.phytograph.app.ShipIt`, idle (as captured) and mid-install.
const JOB_IDLE = `{\n\t"Label" = "com.phytograph.app.ShipIt";\n\t"OnDemand" = true;\n\t"LastExitStatus" = 0;\n};`;
const JOB_RUNNING = `{\n\t"Label" = "com.phytograph.app.ShipIt";\n\t"PID" = 85614;\n\t"OnDemand" = true;\n};`;

function probe(files: Record<string, string>, job: string | null): PendingInstallProbe {
  return {
    readFile: (p) => files[p] ?? null,
    launchctlList: (label) => (label === `${ID}.ShipIt` ? job : null),
  };
}

const detect = (files: Record<string, string>, job: string | null, currentVersion = '0.99.0') =>
  detectPendingMacInstall({ homeDir: HOME, bundleId: ID, currentVersion, probe: probe(files, job) });

const statePath = shipItStatePath(HOME, ID);
const staged = { [statePath]: STATE, [`${UPDATE}/Contents/Info.plist`]: infoPlist('0.100.0') };

describe('detectPendingMacInstall', () => {
  it('is pending while ShipIt installs a different version (the impatient relaunch)', () => {
    const r = detect(staged, JOB_RUNNING);
    expect(r.pending).toBe(true);
    expect(r.updateVersion).toBe('0.100.0');
  });

  it('is NOT pending for the relaunch ShipIt does after installing, though ShipIt is still alive', () => {
    expect(detect(staged, JOB_RUNNING, '0.100.0').pending).toBe(false);
  });

  it('is not pending when the update is staged but ShipIt is idle (a canceled install)', () => {
    expect(detect(staged, JOB_IDLE).pending).toBe(false);
    expect(detect(staged, null).pending).toBe(false);
  });

  it('is not pending once the update bundle is gone (installed and cleaned up)', () => {
    expect(detect({ [statePath]: STATE }, JOB_RUNNING).pending).toBe(false);
  });

  it('fails open on a missing or malformed state file', () => {
    expect(detect({}, JOB_RUNNING).pending).toBe(false);
    expect(detect({ ...staged, [statePath]: 'bplist00garbage' }, JOB_RUNNING).pending).toBe(false);
    expect(detect({ ...staged, [statePath]: '{"bundleIdentifier":"x"}' }, JOB_RUNNING).pending).toBe(false);
  });

  it('fails open when the update bundle has no readable version', () => {
    const files = { ...staged, [`${UPDATE}/Contents/Info.plist`]: '<plist><dict/></plist>' };
    expect(detect(files, JOB_RUNNING).pending).toBe(false);
  });

  it('decodes a percent-encoded bundle path', () => {
    const spaced = '/Users/a b/Library/Caches/com.phytograph.app.ShipIt/update.x/Phytograph.app';
    const files = {
      [shipItStatePath('/Users/a b', ID)]: JSON.stringify({ updateBundleURL: `file://${spaced.replace(/ /g, '%20')}/` }),
      [`${spaced}/Contents/Info.plist`]: infoPlist('0.100.0'),
    };
    const r = detectPendingMacInstall({
      homeDir: '/Users/a b',
      bundleId: ID,
      currentVersion: '0.99.0',
      probe: probe(files, JOB_RUNNING),
    });
    expect(r.pending).toBe(true);
  });
});

describe('helpers', () => {
  it('reads CFBundleShortVersionString', () => {
    expect(bundleVersionFromInfoPlist(infoPlist('1.2.3'))).toBe('1.2.3');
    expect(bundleVersionFromInfoPlist('<dict></dict>')).toBeNull();
  });

  it('reads a live PID out of launchctl list', () => {
    expect(launchctlShowsRunning(JOB_RUNNING)).toBe(true);
    expect(launchctlShowsRunning(JOB_IDLE)).toBe(false);
  });
});
