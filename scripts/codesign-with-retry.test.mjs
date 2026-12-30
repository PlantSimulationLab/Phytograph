// The retry must fire on an Apple timestamp outage, in either of the wordings
// codesign uses for it, and never on a verdict about the binary or identity.
import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import { spawnSync } from 'node:child_process';
import { chmodSync, existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const SCRIPT = join(dirname(fileURLToPath(import.meta.url)), 'codesign-with-retry.sh');

let dir;
beforeEach(() => { dir = mkdtempSync(join(tmpdir(), 'codesign-retry-')); });
afterEach(() => { rmSync(dir, { recursive: true, force: true }); });

const executable = (name, body) => {
  writeFileSync(join(dir, name), `#!/bin/sh\n${body}\n`);
  chmodSync(join(dir, name), 0o755);
};

/** Run the script with a codesign that fails `failures` times with `message`. */
function sign(message, failures) {
  const count = join(dir, 'count');
  executable('sleep', 'exit 0');
  executable('codesign', [
    'case "$1" in -d*) echo "Timestamp=Dec 29, 2026" >&2; exit 0;; esac',
    `n=$(cat "${count}" 2>/dev/null || echo 0); n=$((n + 1)); echo $n > "${count}"`,
    `if [ $n -le ${failures} ]; then echo "bin: ${message}" >&2; exit 1; fi`,
  ].join('\n'));
  writeFileSync(join(dir, 'bin'), '');
  const r = spawnSync('bash', [SCRIPT, 'x.entitlements', 'identity', join(dir, 'bin')], {
    encoding: 'utf8', env: { ...process.env, PATH: `${dir}:${process.env.PATH}` },
  });
  return { status: r.status, attempts: existsSync(count) ? Number(readFileSync(count, 'utf8')) : 0 };
}

describe.skipIf(process.platform === 'win32')('codesign-with-retry', () => {
  it.each([
    'The timestamp service is not available.',
    'A timestamp was expected but was not found.',
  ])('retries an outage: %s', (message) => {
    expect(sign(message, 2)).toEqual({ status: 0, attempts: 3 });
  });

  it('gives up after three attempts', () => {
    expect(sign('A timestamp was expected but was not found.', 99)).toEqual({ status: 1, attempts: 3 });
  });

  it.each([
    'no identity found',
    'code object is not signed at all',
  ])('does not retry a verdict: %s', (message) => {
    expect(sign(message, 99)).toEqual({ status: 1, attempts: 1 });
  });
});
