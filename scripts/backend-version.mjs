// Shared helpers for the backend version-lock contract (see CLAUDE.md).
//
// Three declarations must move together — `BACKEND_VERSION` in
// backend-api/main.py, `EXPECTED_BACKEND_VERSION` in src/shared/constants.ts,
// and `version` in package.json — and the PyInstaller bundle in
// resources/phytograph_backend/ is a fourth, *build-time* copy of the first.
//
// That fourth one is the trap. It only changes when someone runs
// `npm run build:backend`, so editing main.py's version (or pulling a commit
// that did) silently leaves a stale bundle on disk. The app then refuses to talk
// to it: `useBackendReady` requires an exact version match, so the splash never
// clears and EVERY E2E spec fails ~30s in, at whatever locator it happened to be
// waiting on. Nothing in that failure names the real cause.
//
// So the build stamps the version it produced into the bundle directory, and
// callers compare that stamp against the source of truth BEFORE launching
// anything. Reading a file costs nothing and the diagnosis is exact.

import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs';
import { dirname, join, relative, resolve, sep as pathSep } from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const root = resolve(__dirname, '..');

// Written by scripts/build-backend.mjs into the bundle dir at build time.
export const BACKEND_STAMP_FILE = 'phytograph_backend_version.txt';

// Second stamp: a hash of the Python sources the bundle was built FROM.
//
// The version stamp alone has a blind spot, and it is the common case rather
// than an exotic one. `BACKEND_VERSION` only moves when a change requires a new
// packaged build, so the overwhelming majority of backend edits — bug fixes,
// new filtering, anything that doesn't break the renderer contract — leave it
// untouched. The stamp then still matches, `check:backend` reports OK, and E2E
// launches a bundle compiled from *older Python* while reporting green. That is
// worse than the stale-version hang it was written to catch: a hang is loud,
// this silently tests code that is not the code under review.
//
// Observed exactly that way: a bundle built 2026-08-22 sailed through
// `check:backend` against sources edited 2026-08-23, and would have run the
// whole E2E suite without exercising a single one of the day's backend changes.
//
// "Sources" means every input that lands in the bundle, not only Python: the
// backend .py tree AND PyHelios (its submodule pins plus the compiled
// libhelios). See PYHELIOS_SUBMODULES below for why a submodule bump was
// invisible here until it wasn't.
export const BACKEND_SOURCE_HASH_FILE = 'phytograph_backend_sources.sha256';
// Third stamp: the compiled libhelios that went into the bundle. Kept apart
// from the sources digest so a checkout that has not compiled the lib (every
// CI E2E shard) can still verify the sources, and only a checkout that HAS one
// compares it. See the note at the end of hashBackendSources().
export const BACKEND_LIBHELIOS_HASH_FILE = 'phytograph_backend_libhelios.sha256';

// Directories whose .py files are compiled INTO the bundle. `research/`,
// `tools/`, `scripts/` and `tests/` are dev-only and deliberately excluded — a
// change there cannot affect the shipped binary, and hashing them would demand
// pointless 10-minute rebuilds.
// The walk is NOT recursive, so every bundled subpackage must be listed; a
// new one left out here (as ml/ nearly was) is invisible to the check.
export const BUNDLED_SOURCE_DIRS = [
  '', 'qsm', 'qsm/validation', 'vendor/treeiso', 'ml', 'ml/data', 'ml/models',
];

// The THIRD input to the bundle, and the one this hash was originally blind to:
// PyHelios. `--collect-all pyhelios` pulls the submodule's Python package AND
// the compiled `libhelios` into resources/phytograph_backend/, but pyhelios/ is
// a SIBLING of backend-api/, so the walk above never visits it — and it filters
// to `.py`, so the native library could not be hashed even if it did.
//
// That is not a hypothetical gap. Bumping the submodule to PyHelios v0.1.31
// (helios-core v1.3.84) and rebuilding libhelios changed neither
// BACKEND_VERSION nor any backend-api/*.py, so `check:backend` printed a tick
// while the bundle still contained the PREVIOUS PyHelios and its old dylib —
// exactly the silent-green failure the source hash exists to prevent, arriving
// through a path it wasn't watching. A submodule bump is precisely when you
// most want the warning, since the payload is a native library no Python hash
// can see.
//
// Hashing the submodule's whole source tree would be wrong: it contains
// pyhelios_build/ (a multi-GB CMake tree that changes on every compile) and
// helios-core's own vendored libraries, so the digest would churn constantly
// and cost seconds. Two precise signals cost microseconds instead:
//
//   1. The two submodule commit SHAs, read from .git — these move if and only
//      if the pinned PyHelios / helios-core source moves.
//   2. The compiled libhelios's own content hash — this catches a LOCAL
//      recompile (editing the Helios C++ and restarting, which the backend does
//      automatically) that leaves both SHAs untouched.
//
// Together they cover "the pin moved" and "the same pin was rebuilt", which are
// the only two ways the bundled native code can diverge from the tree.
const PYHELIOS_SUBMODULES = ['pyhelios', 'pyhelios/helios-core'];
export const LIBHELIOS_NAME =
  process.platform === 'win32' ? 'libhelios.dll'
    : process.platform === 'darwin' ? 'libhelios.dylib'
      : 'libhelios.so';

// Bundled sources that do NOT live under backend-api/. The RIEGL reader sits in
// the Docker build context (it is also what `docker build` ships), but on a
// native runtime it is compiled into the bundle and executed as a child of the
// backend — so an edit to it changes the shipped binary exactly like an edit to
// main.py does.
//
// This has to be here or the hash has a hole in precisely the shape this check
// exists to catch: the stamp would still match after a reader change, E2E would
// print a tick, and the suite would pass having exercised a bundle built from
// older code. The .cpp/.def are included because they ship as data and define
// the miss-recovery DLL built on the user's machine.
//
// Paths are relative to the repo root, and hashed under that spelling.
export const BUNDLED_EXTRA_SOURCES = [
  'docker/riegl/rxp_reader.py',
  'docker/riegl/rxp_shim.cpp',
  'docker/riegl/rxpshim.def',
];

// Bundled Python packages that live outside backend-api/, walked like
// BUNDLED_SOURCE_DIRS (non-recursive, .py only). The scripting client runs
// inside the engine in one-shot mode (backend-api/oneshot.py).
export const BUNDLED_EXTRA_DIRS = ['python/phytograph'];

export function backendBundleDir() {
  return join(root, 'resources', 'phytograph_backend');
}

/** `BACKEND_VERSION` as declared in backend-api/main.py — the source of truth. */
export function readBackendVersionFromSource() {
  const mainPy = join(root, 'backend-api', 'main.py');
  const m = readFileSync(mainPy, 'utf8').match(/^BACKEND_VERSION\s*=\s*["']([^"']+)["']/m);
  if (!m) throw new Error(`Could not find BACKEND_VERSION in ${mainPy}`);
  return m[1];
}

/** `EXPECTED_BACKEND_VERSION` as declared in src/shared/constants.ts. */
export function readExpectedBackendVersion() {
  const constants = join(root, 'src', 'shared', 'constants.ts');
  const m = readFileSync(constants, 'utf8')
    .match(/EXPECTED_BACKEND_VERSION\s*=\s*["']([^"']+)["']/);
  if (!m) throw new Error(`Could not find EXPECTED_BACKEND_VERSION in ${constants}`);
  return m[1];
}

/**
 * The checked-out commit of each PyHelios submodule, as `path=sha` lines.
 *
 * Uses `git rev-parse HEAD` rather than reading .git/HEAD directly: a submodule
 * may be on a branch (a symbolic ref), detached (a raw SHA), or have its refs
 * packed, and git resolves all three. A submodule that isn't initialized, or a
 * tree with no git at all (an unpacked source tarball), yields 'absent' — a
 * stable value, so the digest stays deterministic instead of throwing.
 *
 * `tree` is the checkout to read, here and below: the tests pass a copy they can edit.
 */
export function pyheliosSubmoduleRevisions(tree = root) {
  return PYHELIOS_SUBMODULES.map((rel) => {
    const dir = join(tree, ...rel.split('/'));
    if (!existsSync(dir)) return `${rel}=absent`;
    const r = spawnSync('git', ['rev-parse', 'HEAD'], {
      cwd: dir, encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'],
    });
    const sha = r.status === 0 ? r.stdout.trim() : '';
    return `${rel}=${/^[0-9a-f]{40}$/.test(sha) ? sha : 'absent'}`;
  });
}

/**
 * SHA-256 of the compiled libhelios, or null when it hasn't been built yet.
 *
 * Catches the case the commit SHAs cannot: editing the Helios C++ in place and
 * recompiling (which `backend-api/main.py` does automatically on startup when
 * the lib is stale) leaves both submodule pointers untouched while changing the
 * native code the bundle ships.
 */
export function hashLibhelios(tree = root) {
  const lib = join(tree, 'pyhelios', 'pyhelios_build', 'build', 'lib', LIBHELIOS_NAME);
  if (!existsSync(lib)) return null;
  return createHash('sha256').update(readFileSync(lib)).digest('hex');
}

/**
 * SHA-256 over every input that lands in the bundle: the bundled Python sources
 * (plus their paths), the PyHelios submodule pins, and the compiled libhelios.
 *
 * Path-sensitive on purpose: hashing contents alone would miss a file being
 * added, deleted, or renamed, which changes the bundle just as surely as an
 * edit. Sorted with a fixed separator so the digest is stable across platforms
 * and filesystem enumeration order.
 *
 * Reads ~2 MB of text, hashes one dylib, and runs two `git rev-parse` calls —
 * tens of milliseconds, the whole point being that it costs nothing next to a
 * 10-minute rebuild.
 */
export function hashBackendSources(tree = root) {
  const backendDir = join(tree, 'backend-api');
  // [label, absolutePath]. The label is what gets hashed alongside the bytes,
  // so it must be stable across platforms and independent of where the repo
  // lives. Files under backend-api/ keep their historical backend-relative
  // spelling, so this change does not invalidate every existing stamp.
  const files = [];
  for (const rel of BUNDLED_SOURCE_DIRS) {
    const dir = rel ? join(backendDir, ...rel.split('/')) : backendDir;
    if (!existsSync(dir)) continue;
    for (const name of readdirSync(dir)) {
      if (!name.endsWith('.py')) continue;
      const full = join(dir, name);
      if (!statSync(full).isFile()) continue;
      files.push([relative(backendDir, full).split(pathSep).join('/'), full]);
    }
  }
  for (const rel of BUNDLED_EXTRA_DIRS) {
    const dir = join(tree, ...rel.split('/'));
    if (!existsSync(dir)) continue;
    for (const name of readdirSync(dir)) {
      if (!name.endsWith('.py')) continue;
      const full = join(dir, name);
      if (statSync(full).isFile()) files.push([`${rel}/${name}`, full]);
    }
  }
  for (const rel of BUNDLED_EXTRA_SOURCES) {
    const full = join(tree, ...rel.split('/'));
    if (!existsSync(full) || !statSync(full).isFile()) continue;
    files.push([rel, full]);
  }
  // Normalize separators so a Windows build and a macOS build of identical
  // sources produce identical digests.
  files.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
  const h = createHash('sha256');
  for (const [label, full] of files) {
    h.update(label);
    h.update('\0');
    h.update(readFileSync(full));
    h.update('\0');
  }

  // PyHelios's contribution (see PYHELIOS_SUBMODULES above). Namespaced and
  // appended rather than mixed into the file loop, so a submodule bump reads as
  // a distinct input and can never collide with a backend-api path.
  for (const rev of pyheliosSubmoduleRevisions(tree)) {
    h.update('pyhelios-rev:');
    h.update(rev);
    h.update('\0');
  }
  // The compiled libhelios is deliberately NOT part of this digest. It is
  // compared separately by `checkBackendBundle` (see BACKEND_LIBHELIOS_HASH_FILE)
  // because it is a build ARTIFACT, not a source: the machine that built the
  // bundle has one, and a machine that merely restored the bundle may not. In
  // CI the `prepare` job compiles libhelios and stamps the bundle, while the
  // E2E shards restore that bundle from cache and never compile — so a digest
  // that included the lib could never agree between the two, and the first CI
  // run of this check failed every shard at `check:backend` on an identical
  // commit. Sources and pins are the same on every checkout of a commit; the
  // lib is not.

  return h.digest('hex');
}

/**
 * The libhelios digest recorded at build time, or null when the bundle predates
 * that stamp or was built on a tree with no compiled lib.
 */
export function readBundleLibheliosHash() {
  const f = join(backendBundleDir(), BACKEND_LIBHELIOS_HASH_FILE);
  if (!existsSync(f)) return null;
  const v = readFileSync(f, 'utf8').trim();
  return /^[0-9a-f]{64}$/.test(v) ? v : null;
}

/**
 * The source digest recorded at build time, or null when the bundle predates
 * source hashing. Null is "unknown", not "mismatch" — same treatment as an
 * unstamped version.
 */
export function readBundleSourceHash() {
  const f = join(backendBundleDir(), BACKEND_SOURCE_HASH_FILE);
  if (!existsSync(f)) return null;
  const v = readFileSync(f, 'utf8').trim();
  return v.length > 0 ? v : null;
}

/**
 * The version the bundle on disk was built from, or null when it carries no
 * stamp. A missing stamp means the bundle predates stamping (or was built by
 * another tool) — treat it as unknown, not as a mismatch, and let the caller
 * decide. Bundles built before this change are the only source of nulls, and
 * one `npm run build:backend` clears that for good.
 */
export function readBundleStamp() {
  const stamp = join(backendBundleDir(), BACKEND_STAMP_FILE);
  if (!existsSync(stamp)) return null;
  const v = readFileSync(stamp, 'utf8').trim();
  return v.length > 0 ? v : null;
}

/**
 * Check the built bundle against the source of truth without launching anything.
 *
 * Returns `{ ok, reason, message }`. `ok: false` always carries a `message`
 * naming the exact mismatch and the one command that fixes it. `reason` is
 * machine-readable: 'missing-bundle' | 'stale-bundle' | 'stale-sources' |
 * 'version-lock' | 'unstamped' | 'unhashed'.
 */
export function checkBackendBundle({ allowUnstamped = true } = {}) {
  const bundleDir = backendBundleDir();
  const binary = join(
    bundleDir,
    process.platform === 'win32' ? 'phytograph_backend.exe' : 'phytograph_backend',
  );

  if (!existsSync(binary)) {
    return {
      ok: false,
      reason: 'missing-bundle',
      message:
        `The PyInstaller backend bundle is missing (${binary}).\n` +
        `Run \`npm run build:backend\` before E2E.\n` +
        `Mocks are not allowed — see CLAUDE.md Testing rule #1.`,
    };
  }

  const source = readBackendVersionFromSource();
  const expected = readExpectedBackendVersion();

  // The version-lock trio itself is broken: main.py and constants.ts disagree,
  // so NO bundle could satisfy the renderer. Rebuilding won't help; say so
  // rather than sending someone on a 10-minute build.
  if (source !== expected) {
    return {
      ok: false,
      reason: 'version-lock',
      message:
        `Backend version-lock mismatch in the SOURCE (rebuilding will not fix this):\n` +
        `  backend-api/main.py       BACKEND_VERSION          = ${source}\n` +
        `  src/shared/constants.ts   EXPECTED_BACKEND_VERSION = ${expected}\n` +
        `These must be equal (and match package.json's version). See CLAUDE.md ` +
        `"Version-lock contract".`,
    };
  }

  const stamp = readBundleStamp();
  if (stamp === null) {
    if (allowUnstamped) return { ok: true, reason: 'unstamped', bundleVersion: null };
    return {
      ok: false,
      reason: 'unstamped',
      message:
        `The backend bundle carries no version stamp, so it can't be verified.\n` +
        `Run \`npm run build:backend\` to rebuild and stamp it.`,
    };
  }

  if (stamp !== source) {
    return {
      ok: false,
      reason: 'stale-bundle',
      bundleVersion: stamp,
      message:
        `Stale backend bundle — the app will refuse to talk to it and every E2E ` +
        `spec will hang at the backend splash.\n` +
        `  built bundle (resources/phytograph_backend) = ${stamp}\n` +
        `  source        (backend-api/main.py)         = ${source}\n` +
        `Fix: npm run build:backend`,
    };
  }

  // Versions agree — now the harder question: was this bundle built from the
  // Python that is on disk RIGHT NOW? Most backend edits don't move
  // BACKEND_VERSION, so the check above passes on a bundle that is days old.
  // Without this, E2E runs old code and reports green.
  const builtHash = readBundleSourceHash();
  if (builtHash === null) {
    if (allowUnstamped) {
      return { ok: true, reason: 'unhashed', bundleVersion: stamp, sourceHash: null };
    }
    return {
      ok: false,
      reason: 'unhashed',
      bundleVersion: stamp,
      message:
        `The backend bundle carries no source hash, so edits that don't move ` +
        `BACKEND_VERSION can't be detected.\n` +
        `Run \`npm run build:backend\` to rebuild and stamp it.`,
    };
  }

  const currentHash = hashBackendSources();
  if (builtHash !== currentHash) {
    return {
      ok: false,
      reason: 'stale-sources',
      bundleVersion: stamp,
      message:
        `Stale backend bundle — it was built from DIFFERENT sources than the ` +
        `ones on disk.\n` +
        `The version matches (${stamp}), so the app will start and E2E will look ` +
        `green — while testing the OLD backend code.\n` +
        `  bundle built from sources sha256 = ${builtHash.slice(0, 16)}…\n` +
        `  current sources                  = ${currentHash.slice(0, 16)}…\n` +
        `Covers backend-api/*.py (+ qsm, vendor/treeiso), the RIEGL reader sources ` +
        `and the PyHelios submodule pins.\n` +
        `Fix: npm run build:backend`,
    };
  }

  // The compiled libhelios, compared ONLY when this checkout has one to compare.
  // It catches what the submodule pins cannot — the Helios C++ edited in place
  // and recompiled (main.py does that automatically on startup), which changes
  // the native code the bundle ships while moving no pin and no .py. A checkout
  // with no compiled lib (a CI E2E shard restoring the bundle from cache) has
  // nothing to disagree with; the bundle's own copy is then the only one.
  const treeLib = hashLibhelios();
  const builtLib = readBundleLibheliosHash();
  if (treeLib !== null && builtLib !== null && treeLib !== builtLib) {
    return {
      ok: false,
      reason: 'stale-libhelios',
      bundleVersion: stamp,
      message:
        `Stale backend bundle — the compiled libhelios on disk is not the one ` +
        `that was bundled.\n` +
        `The Python sources and submodule pins match (${stamp}), so this is a ` +
        `recompiled Helios (an in-place C++ edit, or the automatic rebuild on ` +
        `backend startup) that never reached the bundle.\n` +
        `  bundled libhelios sha256 = ${builtLib.slice(0, 16)}…\n` +
        `  compiled libhelios       = ${treeLib.slice(0, 16)}…\n` +
        `Fix: npm run build:backend`,
    };
  }

  return { ok: true, bundleVersion: stamp, sourceHash: currentHash };
}
