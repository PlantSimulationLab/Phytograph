/**
 * The Settings "Memory budget (MB)" value reaches the backend as
 * PHYTOGRAPH_MEMORY_BUDGET_BYTES at spawn — the only way the setting has any
 * effect, since the child's environment is fixed at spawn (memory_budget.py
 * re-reads the var per call, but nothing mutates a running child's env).
 *
 * Source-level, like the octree-cache-root chokepoint test: backend.ts imports
 * electron and cannot be loaded in vitest, and the failure this guards against
 * is silent (a setting the user can edit that changes nothing).
 */
import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { MIN_MEMORY_BUDGET_MB } from '../shared/constants';

const codeOnly = (src: string): string =>
  src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');

const backendSrc = codeOnly(readFileSync(resolve(__dirname, 'backend.ts'), 'utf8'));
const devSrc = codeOnly(
  readFileSync(resolve(__dirname, '..', '..', 'scripts', 'dev.mjs'), 'utf8'),
);

describe('memory budget setting → backend env', () => {
  it('spreads memoryBudgetEnv() into the spawn env after process.env', () => {
    const env = backendSrc.match(/env:\s*\{([\s\S]*?)\},/);
    expect(env).not.toBeNull();
    const body = env![1];
    expect(body).toMatch(/\.\.\.process\.env/);
    expect(body).toMatch(/\.\.\.memoryBudgetEnv\(\)/);
    // The explicit env var must win over the setting: process.env first.
    expect(body.indexOf('...process.env')).toBeLessThan(body.indexOf('...memoryBudgetEnv()'));
  });

  it('reads the renderer store key and converts MB to bytes', () => {
    expect(backendSrc).toMatch(/store\.get\(\s*['"]settings['"]\s*\)/);
    expect(backendSrc).toMatch(/memoryBudgetMb/);
    expect(backendSrc).toMatch(/PHYTOGRAPH_MEMORY_BUDGET_BYTES:\s*String\(Math\.round\(mb \* 1024 \* 1024\)\)/);
  });

  it('defers to an explicit PHYTOGRAPH_MEMORY_BUDGET_BYTES from the shell', () => {
    expect(backendSrc).toMatch(/if \(process\.env\.PHYTOGRAPH_MEMORY_BUDGET_BYTES\) return \{\};/);
  });
});

/**
 * The dev loop is a SEPARATE spawn path and it was missing this entirely.
 *
 * `scripts/dev.mjs` runs uvicorn itself and sets PHYTOGRAPH_DEV_BACKEND=1, which
 * makes the Electron supervisor stand down (`backend.ts`) — so `spawnChild` and
 * therefore `memoryBudgetEnv()` never run, and the uvicorn env was the only one
 * that mattered. The setting was silently inert for the whole hot-reload
 * workflow: the dev backend always ran on auto, and a developer could not test a
 * pinned budget through the UI at all.
 *
 * Source-level for the same reason as the tests above: the failure is a setting
 * that changes nothing, which no passing dev session would reveal.
 */
describe('memory budget setting → dev uvicorn env', () => {
  it('threads the budget into the uvicorn spawn env', () => {
    const uvicornEnv = devSrc.match(/env:\s*\{[^}]*PHYTOGRAPH_OCTREE_CACHE_ROOT[^}]*\}/);
    expect(uvicornEnv, 'the uvicorn spawn env literal').not.toBeNull();
    expect(uvicornEnv![0]).toMatch(/\.\.\.devMemoryBudgetEnv\(\)/);
  });

  it('reads memoryBudgetMb from the dev profile store and converts MB to bytes', () => {
    expect(devSrc).toMatch(/function devMemoryBudgetEnv\(\)/);
    expect(devSrc).toMatch(/phytograph-store\.json/);
    expect(devSrc).toMatch(/memoryBudgetMb/);
    expect(devSrc).toMatch(
      /PHYTOGRAPH_MEMORY_BUDGET_BYTES:\s*String\(Math\.round\(mb \* 1024 \* 1024\)\)/,
    );
  });

  it('defers to an explicit PHYTOGRAPH_MEMORY_BUDGET_BYTES from the shell', () => {
    expect(devSrc).toMatch(/if \(process\.env\.PHYTOGRAPH_MEMORY_BUDGET_BYTES\) return \{\};/);
  });
});

/**
 * macOS libmalloc keeps freed large blocks cached, dirty, in the process; the
 * backend sat on GBs of freed arrays (`footprint` reports them as MALLOC_LARGE
 * dirty, 0 reclaimable). Both backend spawn paths turn the cache off. Silent if
 * dropped: everything still works, it just holds memory it no longer uses.
 */
describe('backend spawn env disables the macOS large-allocation cache', () => {
  it('packaged / electron . path', () => {
    const env = backendSrc.match(/env:\s*\{([\s\S]*?)\},/);
    expect(env![1]).toMatch(/MallocLargeCache:\s*process\.env\.MallocLargeCache \?\? '0'/);
  });

  it('dev uvicorn path', () => {
    const uvicornEnv = devSrc.match(/env:\s*\{[^}]*PHYTOGRAPH_OCTREE_CACHE_ROOT[^}]*\}/);
    expect(uvicornEnv![0]).toMatch(/MallocLargeCache:\s*process\.env\.MallocLargeCache \?\? '0'/);
  });
});

/**
 * A budget under the minimum is gigabytes typed into a megabytes field (issue #11 ran at
 * 15 MB). Settings refuses new ones, but one already on disk only stops mattering if both
 * spawn paths ignore it. dev.mjs cannot import the TypeScript constant, so its copy is
 * pinned here.
 */
describe('a stored memory budget below the minimum is ignored', () => {
  it.each([['backend.ts', backendSrc], ['dev.mjs', devSrc]])('%s', (_name, src) => {
    expect(src).toMatch(/if \(mb < MIN_MEMORY_BUDGET_MB\) \{\s*console\.warn\([^;]*;\s*return \{\};/);
  });

  it('dev.mjs uses the same minimum', () => {
    expect(devSrc).toMatch(new RegExp(`const MIN_MEMORY_BUDGET_MB = ${MIN_MEMORY_BUDGET_MB};`));
  });
});
