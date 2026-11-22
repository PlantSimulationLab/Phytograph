import { spawn } from 'node:child_process';
import { describe, expect, it } from 'vitest';
import { groupHasLiveMembers, liveGroupMembers, waitForGroupExitSync } from './processGroupExit';

const posix = process.platform !== 'win32';

describe('liveGroupMembers', () => {
  it('lists the running members of one group and skips zombies', () => {
    const ps = [
      '  101   100 S',
      '  100   100 Z',   // the exited, unreaped group leader
      '  102   100 R+',
      '  200   200 S',   // another group
      'garbage line',
    ].join('\n');
    expect(liveGroupMembers(ps, 100)).toEqual([101, 102]);
    expect(liveGroupMembers('  100   100 Z+\n', 100)).toEqual([]);
    expect(liveGroupMembers('', 100)).toEqual([]);
  });
});

describe.runIf(posix)('waitForGroupExitSync (real processes)', () => {
  it('sees a group exit while the event loop is blocked, though its leader is an unreaped zombie', () => {
    // A detached child leads its own group and exits after 0.2 s. The wait
    // below blocks Node's event loop, so Node cannot reap it: the leader stays
    // a zombie, which the old `kill(pid, 0)` probe counted as alive for the
    // whole timeout (issue #10).
    const child = spawn('sh', ['-c', 'sleep 0.2'], { detached: true, stdio: 'ignore' });
    const pid = child.pid!;
    const t0 = Date.now();
    const exited = waitForGroupExitSync(pid, 3_000);
    const ms = Date.now() - t0;
    expect(exited).toBe(true);
    expect(ms).toBeLessThan(1_500);
    // Still unreaped: the probe the old code used would say "alive".
    let zombieAnswers = true;
    try { process.kill(pid, 0); } catch { zombieAnswers = false; }
    expect(zombieAnswers).toBe(true);
  });

  it('times out on a group that is still running, and covers its forked children', () => {
    // The leader forks a grandchild into the same group (like the PyInstaller
    // bootloader and its Python server) and both keep running.
    const child = spawn('sh', ['-c', 'sleep 30 & wait'], { detached: true, stdio: 'ignore' });
    const pid = child.pid!;
    try {
      expect(groupHasLiveMembers(pid)).toBe(true);
      expect(waitForGroupExitSync(pid, 300)).toBe(false);
    } finally {
      process.kill(-pid, 'SIGKILL');
    }
  });
});
