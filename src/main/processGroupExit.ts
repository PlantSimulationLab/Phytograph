/**
 * Synchronously wait for a POSIX process GROUP to exit (issue #10).
 *
 * stopBackend() SIGTERMs the backend's process group and then waits,
 * synchronously, before escalating to SIGKILL. That wait has to be
 * synchronous (the signal-shutdown path calls process.exit right after it), so
 * it blocks Node's event loop, and Node reaps an exited child only on that
 * loop. The old wait polled `process.kill(childPid, 0)`, which also succeeds on
 * a zombie: the backend exited on the SIGTERM in about 0.1-0.3 s (measured, and
 * the supervisor's own "Backend exited (signal=SIGTERM)" said so), but its
 * unreaped zombie answered the probe for the full 1.5 s grace. Every close
 * on macOS and Linux then waited 1.5 s, logged "did not exit on SIGTERM within
 * grace", and SIGKILLed a group that was already dead (473 of 473 local
 * sessions; essentially every CI session).
 *
 * This asks `ps` for the group's members instead and counts one as gone when
 * it is a zombie. It also covers the whole group (the PyInstaller bootloader
 * AND the Python server it forks), where the old probe looked only at the
 * bootloader. Kept free of `electron` imports so it is unit-testable.
 */
import { spawnSync } from 'node:child_process';

/**
 * From `ps -A -o pid=,pgid=,stat=` output: the pids in process group `pgid`
 * that are still running (not zombies, whose state starts with "Z").
 */
export function liveGroupMembers(psOutput: string, pgid: number): number[] {
  const live: number[] = [];
  for (const line of psOutput.split('\n')) {
    const m = line.trim().match(/^(\d+)\s+(\d+)\s+(\S+)/);
    if (!m || Number(m[2]) !== pgid) continue;
    if (m[3].startsWith('Z')) continue;
    live.push(Number(m[1]));
  }
  return live;
}

/**
 * true if process group `pgid` has a member that is still running. If `ps`
 * cannot be run it falls back to `kill(-pgid, 0)`, which counts a zombie as
 * alive: the old behavior, so a missing `ps` costs time but never wrongly
 * skips the SIGKILL.
 */
export function groupHasLiveMembers(pgid: number): boolean {
  const ps = spawnSync('ps', ['-A', '-o', 'pid=,pgid=,stat='], { encoding: 'utf8', timeout: 2_000 });
  if (ps.status === 0 && typeof ps.stdout === 'string') {
    return liveGroupMembers(ps.stdout, pgid).length > 0;
  }
  try {
    process.kill(-pgid, 0);
    return true;
  } catch {
    return false;
  }
}

function sleepSync(ms: number): void {
  try {
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
  } catch { /* fall through: the caller tolerates a shorter wait */ }
}

/**
 * Block up to `timeoutMs` for every running member of group `pgid` to exit.
 * Returns true once none is left, false on timeout. `stepMs` paces the polls.
 */
export function waitForGroupExitSync(pgid: number, timeoutMs: number, stepMs = 50): boolean {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    if (!groupHasLiveMembers(pgid)) return true;
    if (Date.now() >= deadline) return false;
    sleepSync(Math.min(stepMs, Math.max(0, deadline - Date.now())));
  }
}
