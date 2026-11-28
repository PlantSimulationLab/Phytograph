// The running app's backend address and token, published for the Python package.
//
// `phytograph.Backend.attach_app()` lets a script or an agent drive the backend of
// the app that is open on the screen, rather than starting a second backend of
// its own. That matters when the caller runs where a backend cannot do
// everything: a sandboxed agent's processes may be refused Docker's socket (so
// no RIEGL reader) or online-only cloud-drive files, while the app's own backend
// is not.
//
// The file holds the per-launch token (backendToken.ts), so it is written owner-only
// (0600) and atomically, into the app's userData folder. Anything running as this
// user can read it, which is the trade the user chose: such a process can
// already read and write every file the backend can. The backend's Host/Origin
// checks still refuse web pages, and other accounts cannot read the file.
//
// Each launch's own userData keeps instances apart: `npm run dev` and every E2E
// launch pass their own --user-data-dir, so none of them overwrite the installed
// app's file. Removal on quit checks the pid, so a second instance that wrote
// later is not erased by the first one quitting. Deliberately electron-free so it
// is unit-testable.
import { chmodSync, mkdirSync, readFileSync, renameSync, unlinkSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

export const CONNECTION_FILE_NAME = 'backend-connection.json';

export interface ConnectionInfo {
  port: number;
  token: string;
  /** The app's main process, so a reader can tell a stale file from a live one. */
  pid: number;
  version: string;
}

export function connectionFilePath(userDataDir: string): string {
  return join(userDataDir, CONNECTION_FILE_NAME);
}

/** Write (or replace) the connection file, owner-only and atomically. Returns its path. */
export function writeConnectionFile(userDataDir: string, info: ConnectionInfo): string {
  mkdirSync(userDataDir, { recursive: true });
  const path = connectionFilePath(userDataDir);
  const tmp = `${path}.${process.pid}.tmp`;
  const doc = { ...info, url: `http://127.0.0.1:${info.port}`, written_at: new Date().toISOString() };
  writeFileSync(tmp, JSON.stringify(doc, null, 2), { mode: 0o600 });
  // The mode applies only when the file is created; chmod covers a tmp left by a crash.
  try {
    chmodSync(tmp, 0o600);
  } catch {
    // Windows has no POSIX modes; the userData folder is per-user there.
  }
  renameSync(tmp, path);
  return path;
}

/** Remove the connection file if it is still this process's. Returns whether it removed it. */
export function removeConnectionFile(userDataDir: string, pid: number = process.pid): boolean {
  const path = connectionFilePath(userDataDir);
  try {
    const doc = JSON.parse(readFileSync(path, 'utf8')) as { pid?: unknown };
    if (doc.pid !== pid) return false;
    unlinkSync(path);
    return true;
  } catch {
    return false;
  }
}
