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
import { describe, expect, it } from 'vitest';
import { spawnSync } from 'node:child_process';
import { readFileSync, writeFileSync, unlinkSync, existsSync } from 'node:fs';
import { join } from 'node:path';

import {
  BUNDLED_EXTRA_DIRS, BUNDLED_EXTRA_SOURCES, BUNDLED_SOURCE_DIRS,
  hashBackendSources, hashLibhelios, pyheliosSubmoduleRevisions,
} from './backend-version.mjs';

const MAIN_PY = join(process.cwd(), 'backend-api', 'main.py');

describe('hashBackendSources', () => {
  it('changes when a bundled source is edited without a version bump', () => {
    // The blind spot itself: BACKEND_VERSION is untouched by this edit.
    const before = hashBackendSources();
    const orig = readFileSync(MAIN_PY);
    try {
      writeFileSync(MAIN_PY, Buffer.concat([orig, Buffer.from('\n# probe\n')]));
      expect(hashBackendSources()).not.toBe(before);
    } finally {
      writeFileSync(MAIN_PY, orig);
    }
    expect(hashBackendSources()).toBe(before);
  });

  it('changes when a source file is ADDED', () => {
    const before = hashBackendSources();
    const probe = join(process.cwd(), 'backend-api', 'zz_hash_probe.py');
    expect(existsSync(probe)).toBe(false);
    try {
      writeFileSync(probe, '# probe\n');
      expect(hashBackendSources()).not.toBe(before);
    } finally {
      if (existsSync(probe)) unlinkSync(probe);
    }
    expect(hashBackendSources()).toBe(before);
  });

  it('changes when a source file is RENAMED but its content is identical', () => {
    // The property that hashing contents ALONE cannot provide: the bytes in the
    // bundle are unchanged, only the module name is, and PyInstaller would
    // produce a different bundle. A content-only digest passes this silently,
    // which is why the path goes into the hash too.
    const before = hashBackendSources();
    const a = join(process.cwd(), 'backend-api', 'zz_probe_a.py');
    const b = join(process.cwd(), 'backend-api', 'zz_probe_b.py');
    const body = '# identical body\n';
    try {
      writeFileSync(a, body);
      const withA = hashBackendSources();
      unlinkSync(a);
      writeFileSync(b, body);
      const withB = hashBackendSources();
      expect(withB).not.toBe(withA);
    } finally {
      for (const f of [a, b]) if (existsSync(f)) unlinkSync(f);
    }
    expect(hashBackendSources()).toBe(before);
  });

  it('changes when the RIEGL reader is edited', () => {
    // The reader lives OUTSIDE backend-api/, in the Docker build context, but a
    // native runtime compiles it into the bundle and runs it as a child of the
    // backend — so an edit changes the shipped binary exactly like an edit to
    // main.py does.
    //
    // It is called out separately because the directory walk above cannot see
    // it, and the hole would be the precise shape this whole check exists to
    // close: the stamp still matching after a reader change, `check:backend`
    // printing a tick, and E2E passing against a bundle built from older code.
    const reader = join(process.cwd(), 'docker', 'riegl', 'rxp_reader.py');
    const before = hashBackendSources();
    const orig = readFileSync(reader);
    try {
      writeFileSync(reader, Buffer.concat([orig, Buffer.from('\n# probe\n')]));
      expect(hashBackendSources()).not.toBe(before);
    } finally {
      writeFileSync(reader, orig);
    }
    expect(hashBackendSources()).toBe(before);
  });

  it('changes when the miss-recovery shim sources are edited', () => {
    // rxp_shim.cpp and rxpshim.def ship as bundle DATA and are compiled on the
    // user's machine on first use. A stale bundle would hand them an older
    // shim source than the reader expects, and the mismatch would surface as a
    // missing ctypes symbol rather than as a staleness message.
    for (const name of ['rxp_shim.cpp', 'rxpshim.def']) {
      const f = join(process.cwd(), 'docker', 'riegl', name);
      const before = hashBackendSources();
      const orig = readFileSync(f);
      try {
        writeFileSync(f, Buffer.concat([orig, Buffer.from('\n; probe\n')]));
        expect(hashBackendSources(), name).not.toBe(before);
      } finally {
        writeFileSync(f, orig);
      }
      expect(hashBackendSources(), name).toBe(before);
    }
  });

  it('ignores dev-only trees that never enter the bundle', () => {
    // research/ and tools/ are not compiled in, so hashing them would force
    // pointless 10-minute rebuilds for changes that cannot affect the binary.
    const before = hashBackendSources();
    const probe = join(process.cwd(), 'backend-api', 'research', 'zz_hash_probe.py');
    try {
      writeFileSync(probe, '# probe\n');
      expect(hashBackendSources()).toBe(before);
    } finally {
      if (existsSync(probe)) unlinkSync(probe);
    }
  });

  it('is stable across repeated calls', () => {
    expect(hashBackendSources()).toBe(hashBackendSources());
  });

  it('returns a full sha256 hex digest', () => {
    expect(hashBackendSources()).toMatch(/^[0-9a-f]{64}$/);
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
  const LIB = join(
    process.cwd(), 'pyhelios', 'pyhelios_build', 'build', 'lib',
    process.platform === 'win32' ? 'libhelios.dll'
      : process.platform === 'darwin' ? 'libhelios.dylib' : 'libhelios.so',
  );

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
    if (!existsSync(LIB)) {
      // A tree that has never run build-pyhelios has nothing to perturb; the
      // no-lib branch is exactly the CI-shard case, covered by the stability
      // test below (the digest must not depend on the lib's absence either).
      expect(hashLibhelios()).toBeNull();
      return;
    }
    const sourcesBefore = hashBackendSources();
    const libBefore = hashLibhelios();
    expect(libBefore).toMatch(/^[0-9a-f]{64}$/);
    const orig = readFileSync(LIB);
    try {
      writeFileSync(LIB, Buffer.concat([orig, Buffer.from([0])]));
      expect(hashLibhelios()).not.toBe(libBefore);
      expect(hashBackendSources()).toBe(sourcesBefore);
    } finally {
      writeFileSync(LIB, orig);
    }
    // Restored byte-for-byte, so the lib digest must return to its original value.
    expect(hashLibhelios()).toBe(libBefore);
  });

  it('reports a 40-hex commit for each initialized submodule', () => {
    // `git rev-parse` rather than reading .git/HEAD, so a branch (symbolic
    // ref), a detached HEAD (raw SHA), and packed refs all resolve.
    const revs = pyheliosSubmoduleRevisions();
    expect(revs).toHaveLength(2);
    expect(revs[0]).toMatch(/^pyhelios=([0-9a-f]{40}|absent)$/);
    expect(revs[1]).toMatch(/^pyhelios\/helios-core=([0-9a-f]{40}|absent)$/);
  });

  it('changes when the submodule pin moves', () => {
    // The bump case itself, driven through the REAL git state rather than a
    // reconstructed string — a test that rebuilt the digest by hand would pass
    // even if hashBackendSources() ignored the revisions entirely.
    //
    // `git checkout` on the submodule's PARENT commit moves HEAD without
    // touching backend-api/ at all, which is precisely the shape that used to
    // slip through. Restored in `finally`, and the digest must come back.
    const sub = join(process.cwd(), 'pyhelios');
    if (!existsSync(sub)) return; // submodule not initialized

    const head = spawnSync('git', ['rev-parse', 'HEAD'], {
      cwd: sub, encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'],
    });
    const parent = spawnSync('git', ['rev-parse', 'HEAD~1'], {
      cwd: sub, encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'],
    });
    if (head.status !== 0 || parent.status !== 0) return; // shallow / no history

    // Remember how to get back: a branch name if we're on one, else the SHA.
    const branch = spawnSync('git', ['symbolic-ref', '--quiet', '--short', 'HEAD'], {
      cwd: sub, encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'],
    });
    const restoreTo = branch.status === 0 ? branch.stdout.trim() : head.stdout.trim();

    const before = hashBackendSources();
    try {
      const co = spawnSync('git', ['checkout', '--quiet', parent.stdout.trim()], {
        cwd: sub, encoding: 'utf8', stdio: ['ignore', 'ignore', 'ignore'],
      });
      if (co.status !== 0) return; // dirty tree — don't fight it, just skip
      expect(hashBackendSources()).not.toBe(before);
    } finally {
      spawnSync('git', ['checkout', '--quiet', restoreTo], {
        cwd: sub, encoding: 'utf8', stdio: ['ignore', 'ignore', 'ignore'],
      });
    }
    expect(hashBackendSources()).toBe(before);
  });

  it('is deterministic — the same tree hashes identically', () => {
    expect(hashBackendSources()).toBe(hashBackendSources());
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
