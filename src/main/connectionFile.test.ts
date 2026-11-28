import { mkdtempSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import {
  CONNECTION_FILE_NAME,
  connectionFilePath,
  removeConnectionFile,
  writeConnectionFile,
} from './connectionFile';

const here = dirname(fileURLToPath(import.meta.url));

describe('backend connection file', () => {
  let dir: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'phyto-conn-'));
  });
  afterEach(() => {
    rmSync(dir, { recursive: true, force: true });
  });

  const info = { port: 12345, token: 'a'.repeat(64), pid: 4242, version: '9.9.9' };

  it('writes what a client needs to attach, and nothing is left beside it', () => {
    const path = writeConnectionFile(dir, info);
    expect(path).toBe(join(dir, CONNECTION_FILE_NAME));
    const doc = JSON.parse(readFileSync(path, 'utf8'));
    expect(doc).toMatchObject({ ...info, url: 'http://127.0.0.1:12345' });
    expect(typeof doc.written_at).toBe('string');
    expect(readdirSync(dir)).toEqual([CONNECTION_FILE_NAME]); // the atomic tmp was renamed away
  });

  it.skipIf(process.platform === 'win32')('is readable by its owner only (it holds the token)', () => {
    const path = writeConnectionFile(dir, info);
    expect(statSync(path).mode & 0o777).toBe(0o600);
  });

  it('replaces an earlier file and keeps it owner-only', () => {
    writeFileSync(connectionFilePath(dir), '{"pid": 1}', { mode: 0o644 });
    writeConnectionFile(dir, info);
    expect(JSON.parse(readFileSync(connectionFilePath(dir), 'utf8')).pid).toBe(4242);
    if (process.platform !== 'win32') expect(statSync(connectionFilePath(dir)).mode & 0o777).toBe(0o600);
  });

  it('removes the file only for the process that wrote it', () => {
    writeConnectionFile(dir, info);
    // Another instance quitting must not erase the file this one published.
    expect(removeConnectionFile(dir, 999)).toBe(false);
    expect(readdirSync(dir)).toEqual([CONNECTION_FILE_NAME]);
    expect(removeConnectionFile(dir, 4242)).toBe(true);
    expect(readdirSync(dir)).toEqual([]);
    expect(removeConnectionFile(dir, 4242)).toBe(false); // nothing left: not an error
  });

  it('main publishes the file once the backend is up and withdraws it wherever the backend stops', () => {
    // Dropping either half fails silently: a missing file just means attach_app()
    // cannot find the app, and a file left behind points a script at a dead port.
    const src = readFileSync(join(here, 'main.ts'), 'utf8');
    const publishes = src.match(/publishConnectionFile\(\);/g) ?? [];
    expect(publishes.length).toBeGreaterThanOrEqual(2); // first start and the restart path
    expect(src).toMatch(/installCleanShutdownSignals\(shutdownBackend\)/);
    expect(src).toMatch(/process\.on\('exit'[\s\S]{0,80}shutdownBackend\(\)/);
    expect(src).toMatch(/app\.on\('before-quit'[\s\S]*?shutdownBackend\(\);/);
    expect(src).toMatch(/function shutdownBackend\(\)[\s\S]{0,200}removeConnectionFile\(/);
  });
});
