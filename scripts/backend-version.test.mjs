// The bundle staleness check must catch sources that drift WITHOUT a version bump.
//
// `BACKEND_VERSION` only moves when a change breaks the renderer contract, so
// the majority of backend edits leave it untouched. A version-only stamp then
// reports a days-old bundle as current: `check:backend` prints a tick, E2E
// launches happily, and the whole suite exercises Python that is not the Python
// under review — passing green while proving nothing.
//
// That is strictly worse than the stale-VERSION hang the stamp was written to
// catch, because a hang is loud and this is silent. It was observed exactly
// that way: a bundle built 2026-08-22 sailed through the check against sources
// edited 2026-08-23.
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { spawnSync } from 'node:child_process';
import {
  appendFileSync, copyFileSync, mkdirSync, mkdtempSync, readdirSync, readFileSync,
  renameSync, rmSync, writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';

import {
  BUNDLED_EXTRA_DIRS, BUNDLED_EXTRA_SOURCES, BUNDLED_SOURCE_DIRS, LIBHELIOS_NAME,
  hashBackendSources, hashLibhelios, pyheliosSubmoduleRevisions,
} from './backend-version.mjs';

// Everything that edits, edits a COPY of the bundle's inputs. These tests used to edit the
// checkout itself and put it back, while other suites and sessions were using it. Checking
// pyhelios/ out to its parent commit and back left its C++ newer than libhelios, so the next
// backends to start rebuilt it, collided, and failed 46 tests of another suite.
let tree;
const at = (...parts) => join(tree, ...parts);

function git(cwd, ...args) {
  // A git hook running the suite sets GIT_DIR, which would aim this at the real repository.
  const env = Object.fromEntries(Object.entries(process.env).filter(([k]) => !k.startsWith('GIT_')));
  const r = spawnSync('git', ['-c', 'user.name=test', '-c', 'user.email=test@example.invalid',
    '-c', 'commit.gpgsign=false', ...args], { cwd, env, encoding: 'utf8' });
  if (r.status !== 0) throw new Error(`git ${args.join(' ')}: ${r.stderr}`);
}

beforeAll(() => {
  tree = mkdtempSync(join(tmpdir(), 'phytograph-backend-version-'));
  const copy = (rel) => {
    mkdirSync(dirname(at(rel)), { recursive: true });
    copyFileSync(join(process.cwd(), rel), at(rel));
  };
  for (const dir of [...BUNDLED_SOURCE_DIRS.map((d) => join('backend-api', d)), ...BUNDLED_EXTRA_DIRS]) {
    for (const name of readdirSync(join(process.cwd(), dir))) {
      if (name.endsWith('.py')) copy(join(dir, name));
    }
  }
  BUNDLED_EXTRA_SOURCES.forEach(copy);
  mkdirSync(at('backend-api', 'research'));
  mkdirSync(at('pyhelios', 'pyhelios_build', 'build', 'lib'), { recursive: true });
  writeFileSync(at('pyhelios', 'pyhelios_build', 'build', 'lib', LIBHELIOS_NAME), 'compiled');
  mkdirSync(at('pyhelios', 'helios-core'));
  for (const sub of [at('pyhelios'), at('pyhelios', 'helios-core')]) {
    git(sub, 'init', '--quiet');
    git(sub, 'commit', '--quiet', '--allow-empty', '-m', 'pinned');
  }
});

afterAll(() => {
  if (tree) rmSync(tree, { recursive: true, force: true });
});

/** The digest before and after `edit`. */
function digests(edit) {
  const before = hashBackendSources(tree);
  edit();
  return [before, hashBackendSources(tree)];
}

describe('hashBackendSources', () => {
  it('changes when a bundled source is edited without a version bump', () => {
    // The blind spot itself: BACKEND_VERSION is untouched by this edit.
    const [before, after] = digests(() => appendFileSync(at('backend-api', 'main.py'), '\n# probe\n'));
    expect(after).not.toBe(before);
  });

  it('changes when a source file is ADDED, and back when it is deleted', () => {
    const probe = at('backend-api', 'zz_hash_probe.py');
    const [before, after] = digests(() => writeFileSync(probe, '# probe\n'));
    expect(after).not.toBe(before);
    rmSync(probe);
    expect(hashBackendSources(tree)).toBe(before);
  });

  it('changes when a source file is RENAMED but its content is identical', () => {
    // The property that hashing contents ALONE cannot provide: the bytes in the
    // bundle are unchanged, only the module name is, and PyInstaller would
    // produce a different bundle. A content-only digest passes this silently,
    // which is why the path goes into the hash too.
    const a = at('backend-api', 'zz_probe_a.py');
    writeFileSync(a, '# identical body\n');
    const [before, after] = digests(() => renameSync(a, at('backend-api', 'zz_probe_b.py')));
    expect(after).not.toBe(before);
  });

  it('changes when a RIEGL reader source is edited', () => {
    // These live OUTSIDE backend-api/, in the Docker build context, where the directory
    // walk cannot see them. A native runtime compiles rxp_reader.py into the bundle, and
    // rxp_shim.cpp and rxpshim.def ship as bundle DATA, compiled on the user's machine on
    // first use: a stale one would surface as a missing ctypes symbol, not as staleness.
    expect(BUNDLED_EXTRA_SOURCES).toHaveLength(3);
    for (const rel of BUNDLED_EXTRA_SOURCES) {
      const [before, after] = digests(() => appendFileSync(at(rel), '\n; probe\n'));
      expect(after, rel).not.toBe(before);
    }
  });

  it('ignores dev-only trees that never enter the bundle', () => {
    // research/ and tools/ are not compiled in, so hashing them would force
    // pointless 10-minute rebuilds for changes that cannot affect the binary.
    const [before, after] = digests(
      () => writeFileSync(at('backend-api', 'research', 'zz_hash_probe.py'), '# probe\n'));
    expect(after).toBe(before);
  });

  it('gives the checkout one stable full sha256', () => {
    expect(hashBackendSources()).toMatch(/^[0-9a-f]{64}$/);
    expect(hashBackendSources()).toBe(hashBackendSources());
  });
});

// PyHelios is the THIRD input to the bundle (`--collect-all pyhelios` pulls in
// the submodule's package and the compiled libhelios), and it was invisible to
// the hash above until 2026-09: pyhelios/ is a sibling of backend-api/, so the
// directory walk never reached it, and the walk filters to `.py`, so the native
// library could not have been hashed even if it had.
//
// The real miss: bumping the submodule to PyHelios v0.1.31 / helios-core
// v1.3.84 and rebuilding libhelios moved neither BACKEND_VERSION nor any
// backend-api/*.py, so `check:backend` printed a tick against a bundle that
// still held the PREVIOUS PyHelios — the exact silent-green failure this file
// exists to prevent, through a path it wasn't watching.
describe('hashBackendSources — PyHelios inputs', () => {
  it('tracks the compiled libhelios in its OWN digest, not in the sources digest', () => {
    // The lib catches what the submodule pins cannot: editing the Helios C++ in
    // place and recompiling (main.py does this automatically when the lib is
    // stale) leaves both pins untouched while changing the shipped native code.
    //
    // But it must stay OUT of hashBackendSources(). The first version folded it
    // in, and the first CI run failed every E2E shard at check:backend on an
    // identical commit: the `prepare` job compiles libhelios and stamps the
    // bundle, the shards restore that bundle from cache and never compile, so
    // "sources + lib" could not agree between the two machines. The sources
    // digest has to be a function of the CHECKOUT alone; the lib is compared
    // separately, and only by a checkout that has one.
    const lib = at('pyhelios', 'pyhelios_build', 'build', 'lib', LIBHELIOS_NAME);
    const libBefore = hashLibhelios(tree);
    expect(libBefore).toMatch(/^[0-9a-f]{64}$/);
    const [before, after] = digests(() => appendFileSync(lib, 'again'));
    expect(hashLibhelios(tree)).not.toBe(libBefore);
    expect(after).toBe(before);
    rmSync(lib);
    expect(hashLibhelios(tree)).toBeNull();
    expect(hashBackendSources(tree)).toBe(before);
  });

  it('reports a 40-hex commit for each initialized submodule', () => {
    // `git rev-parse` rather than reading .git/HEAD, so a branch (symbolic
    // ref), a detached HEAD (raw SHA), and packed refs all resolve.
    for (const revs of [pyheliosSubmoduleRevisions(), pyheliosSubmoduleRevisions(tree)]) {
      expect(revs).toHaveLength(2);
      expect(revs[0]).toMatch(/^pyhelios=([0-9a-f]{40}|absent)$/);
      expect(revs[1]).toMatch(/^pyhelios\/helios-core=([0-9a-f]{40}|absent)$/);
    }
    expect(pyheliosSubmoduleRevisions(tree).join()).not.toContain('absent');
  });

  it('changes when a submodule pin moves', () => {
    // The bump case itself, driven through REAL git state rather than a
    // reconstructed string — a test that rebuilt the digest by hand would pass
    // even if hashBackendSources() ignored the revisions entirely.
    for (const sub of [at('pyhelios'), at('pyhelios', 'helios-core')]) {
      const [before, after] = digests(
        () => git(sub, 'commit', '--quiet', '--allow-empty', '-m', 'bumped'));
      expect(after, sub).not.toBe(before);
    }
  });
});

// The workflows restore the PyInstaller bundle from a cache keyed on
// hashFiles(...), and then check:backend recomputes the sources digest. A digest
// input the key leaves out turns every commit touching only that input into a
// red CI run (the cache hands back the previous bundle and the check rejects
// it), and in release.yml, which has no such check after a restore, into a
// stale shipped binary. python/phytograph and backend-api/ml were both missing
// from all three keys until a client-only commit failed CI's prepare job.
describe('backend cache keys cover every bundle-digest input', () => {
  const inputDirs = [
    ...BUNDLED_SOURCE_DIRS.map((d) => (d ? `backend-api/${d}` : 'backend-api')),
    ...BUNDLED_EXTRA_DIRS,
  ];
  const keyGlobs = (file) => {
    const yml = readFileSync(join(process.cwd(), '.github', 'workflows', file), 'utf8');
    const line = yml.split('\n').find((l) => /backend-\$\{\{ runner\.os \}\}/.test(l) && l.includes('hashFiles('));
    expect(line, `${file}: no backend cache key with hashFiles(...)`).toBeTruthy();
    return [...line.match(/hashFiles\(([^)]*)\)/)[1].matchAll(/'([^']+)'/g)].map((m) => m[1]);
  };
  const covers = (globs, dir) => globs.some((g) =>
    g === `${dir}/*.py` || (g.endsWith('/**/*.py') && (dir + '/').startsWith(g.slice(0, -'**/*.py'.length))));

  for (const file of ['ci.yml', 'platform.yml', 'release.yml']) {
    it(`${file} hashes every bundled source directory and file`, () => {
      const globs = keyGlobs(file);
      for (const dir of inputDirs) expect(covers(globs, dir), `${file} key misses ${dir}/*.py`).toBe(true);
      for (const f of BUNDLED_EXTRA_SOURCES) expect(globs, `${file} key misses ${f}`).toContain(f);
    });
  }
});
