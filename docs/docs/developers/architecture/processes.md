# Processes & IPC

Three processes, three boundaries:

## Renderer (`src/renderer/`)

React + Vite, **no Node access**. Talks to:

- Python over HTTP to `127.0.0.1:<backend-port>/api/*`
- The OS via `window.electronAPI` (exposed by the preload script)

The port is **dynamic per app instance** — the renderer does not hardcode it.
`initBackendUrl()` in `src/renderer/utils/backendApi.ts` runs from
`src/renderer/main.tsx` before the first render: it fetches the real port from
the main process over the `backend.getInfo` IPC and caches it, so the
synchronous `getBackendUrl()` callers get the right base URL. To point at a
different backend, set `PHYTOGRAPH_BACKEND_PORT` rather than editing code.

## Main (`src/main/`)

Electron lifecycle, written as ESM. Responsibilities:

| File | Responsibility |
|---|---|
| `main.ts` | `BrowserWindow` creation, app lifecycle |
| `backend.ts` | Spawns and supervises the Python sidecar |
| `ipc.ts` | `ipcMain` handlers for dialog, fs, persistent store, logs |
| `updater.ts` | `electron-updater` wiring |
| `logger.ts` | Central `electron-log` config; unified session log file |

## Backend (`backend-api/main.py`)

A **single ~23,000-line FastAPI file** containing all endpoints:
`/api/fit`, `/api/triangulate`, `/api/plant/*`, `/api/c2m/*`,
`/api/skeleton/extract`, and more.

`backend_wrapper.py` is the PyInstaller entrypoint.

!!! tip "Grep for routes"
    When grepping for routes, use `^@app\.` to find them quickly in
    `backend-api/main.py`.

## The IPC bridge is intentionally narrow

Only these surfaces are exposed to the renderer:

- `dialog` (open/save file dialogs)
- `fs` (filesystem ops the renderer can't do over HTTP — **restricted to
  user-selected paths**, see *Filesystem access* below)
- `store` (persistent settings via `electron-store`)
- `backend.getInfo` (version + port reporting)
- `shell.openExternal` (open https/mailto URLs)
- `logs` (forward renderer logs, get the log path, export a combined log file)
- `webUtils.getPathForFile` (drag-and-drop path resolution)
- `onBackendStatus` (one-way main → renderer push of backend crash/restart status)
- `onUpdaterStatus` (one-way main → renderer push of auto-update download
  progress, rendered as a `StatusPill`)
- `onOpenFiles` / `notifyRendererReady` (OS "Open With" / file-association
  support — main pushes the paths the OS handed Phytograph; the renderer
  acknowledges readiness so main can flush paths queued during cold start)

**Anything compute-heavy goes over HTTP, not IPC.** This keeps the
Electron main process responsive and lets the backend be developed and
tested as a normal HTTP server.

## Backend supervision & recovery

`backend.ts` doesn't just spawn the sidecar — it keeps it alive:

- **Crash → respawn.** If the Python process dies and we didn't ask it to
  (a native open3d/PyHelios crash, an OOM kill), the supervisor respawns it
  on the **same port** with a capped backoff (3 attempts: 500 ms → 2 s → 5 s).
  Spawn *failures* take the same path — both the async `'error'` event
  (EACCES, missing dyld) and a synchronous `spawn()` throw (EBADARCH `-86`,
  a wrong-architecture binary) — so a backend that can't even start still
  ends in the `failed` dialog rather than a windowless, dialogless app.
  The same port matters because the renderer fetches the backend URL once at
  startup (`initBackendUrl`) and never re-fetches it. On a healthy respawn
  the attempt counter resets; on exhaustion the supervisor gives up.
- **Status push.** Each transition is pushed to the renderer over the
  `backend:status` channel (`restarting` / `ready` / `failed`). `App.tsx`
  toasts these — notably, after a `ready` it tells the user to **re-import**,
  because the sidecar holds imported clouds and plant sessions in RAM and a
  crash loses them.
- **Clean shutdown.** `stopBackend()` sends SIGTERM, then escalates to
  SIGKILL after 3 s if the process is still alive, so a sidecar stuck in a
  long native call can't orphan and hold its port/RAM.
- **Dies with the app, however the app dies.** `stopBackend()` is JavaScript,
  and none of it runs on SIGKILL, Force Quit, an OOM kill or a native crash —
  the detached sidecar used to survive those holding every session in RAM, on
  a port the next launch never looks at. So the supervisor spawns it with a
  stdin **pipe** it never writes and `PHYTOGRAPH_EXIT_WITH_PARENT=1`; the OS
  closes that pipe whenever the app process ends, and
  `backend-api/parent_watchdog.py` reads it to EOF, kills the segmentation
  workers itself (uvicorn re-raises SIGTERM after its shutdown, and that
  default action skips atexit, so the usual reaper would never run), raises
  SIGTERM for uvicorn's normal shutdown, and exits outright after 15 s if that
  stalls. A pipe rather than polling the
  parent PID: no PID-reuse blind spot, nothing per-platform, and in the
  packaged app the backend's parent is the PyInstaller bootloader, not
  Electron. A standalone or dev launch doesn't set the variable.
  **On Windows the pipe is polled (`PeekNamedPipe`), never read.** A pending
  synchronous read on a pipe serializes every other query on it, so anything
  that asks about stdin waits as long as the app lives. Both of these did:
  the killable segmentation worker (the same binary, which stats an inherited
  stdin at startup, so every ground segmentation hung), and the backend
  itself, loading scipy's Fortran fitpack for `griddata`, whose runtime probes
  the standard handles (so every DEM hung at 15%). Every child also gets
  `stdin=subprocess.DEVNULL`. `backend-api/tests/test_parent_watchdog.py`
  checks both: the Windows path never reads, and every spawn in `main.py`
  passes stdin.

## Octree cache location (cross-process contract)

Cached Potree octrees are written by one process and read by another, so the
two must resolve the same directory:

- The **backend writes** them — `_octree_cache_root()` in
  `backend-api/main.py`.
- The **main process reads** them back out through the `app://octree/...`
  protocol handler — `resolveOctreeCacheRoot()` in
  `src/main/octreeCacheRoot.ts`.

| Platform | Cache root |
| --- | --- |
| macOS | `~/Library/Caches/Phytograph/octrees` |
| Windows | `%LOCALAPPDATA%\Phytograph\cache\octrees` |
| Linux | `$XDG_CACHE_HOME/Phytograph/octrees` (or `~/.cache/...`) |

`PHYTOGRAPH_OCTREE_CACHE_ROOT` overrides all of it, and the supervisor **pins
its own resolved value into the sidecar's spawn environment**
(`spawnChild` in `src/main/backend.ts`). That pin is what actually guarantees
agreement at runtime; the Python fallback above only applies to a standalone
`backend_wrapper.py` launch. `scripts/dev.mjs` and the E2E launcher set the
same variable to per-session temp dirs.

Anything else that imports `main` in-process must pin it too, because unpinned
it falls through to the table above, which is the desktop app's own cache. Its
octrees then push that cache over its cap, and a trim it runs protects only its
own sessions, so it can evict the octree of a cloud the app has open and edited.
`backend-api/tests/conftest.py` pins a throwaway root for the whole pytest suite.
Research harnesses call `pin_octree_cache()` from
`backend-api/research/research_env.py` at the top of the module, enforced by
`tests/test_research_harness_isolation.py`.

!!! warning "Never derive this from `app.getPath('userData')`"

    That's what shipped, and it broke every import on Windows (issue #4).
    `userData` is `%APPDATA%` — the **Roaming** profile — while the backend
    writes to `%LOCALAPPDATA%`. The renderer fetched an octree that was never
    at that path, the handler returned a plain-text 404, and potree-core's
    `JSON.parse` failed on the body, so the cloud silently never rendered.
    Linux diverged the same way (`~/.config` vs `~/.cache`). macOS agreed
    only by accident — `app.getName()` returns `phytograph` while the backend
    hardcodes `Phytograph`, and the default APFS volume is case-insensitive
    — which is precisely why the dev loop and E2E never caught it.

    A multi-gigabyte regenerable cache also does not belong in a roaming
    profile, which is why the fix moved the reader to the backend's location
    rather than the reverse.

!!! warning "Never put it under `<userData>` on macOS either"

    The macOS row used to read
    `~/Library/Application Support/Phytograph/cache/octrees`, and that is a
    *different* bug with the same shape. `<userData>/Cache` is **Chromium's**
    HTTP cache, and the default APFS volume is case-insensitive — so `cache`
    and `Cache` were one and the same directory. Chromium empties that
    directory when it initializes its disk cache, which means **every app
    launch deleted the entire octree cache**, and a second concurrent instance
    (a dev or E2E app running alongside the packaged one) deleted it out from
    under the running app mid-session.

    Most of the time this was invisible — a missing octree is rebuilt from the
    source file on demand. It surfaced only for a cloud **edited since import**,
    whose cached octree is the *only* copy of those edits: recovery correctly
    refuses to rebuild from source (that would silently undo the edits), so the
    user got *"Edited point cloud unavailable"* and lost the work.

    macOS now mirrors Linux and uses the OS cache directory. Nothing needed
    migrating, because the old location could not survive a single relaunch.

The layout is pinned from both sides against a single written contract,
`src/shared/octreeCacheRoot.contract.json` — `src/main/octreeCacheRoot.test.ts`
(Vitest) and `backend-api/tests/test_octree_cache_root.py` (pytest) each assert
their own implementation against it, and a source-level chokepoint test asserts
the supervisor still passes the environment pin. Change one implementation
without the other and its test fails.

## Electron profile isolation (dev / E2E vs the desktop app)

`electron .` derives `app.getPath('userData')` from the app **name** — the same
name the installed `Phytograph.app` uses. So `npm run dev`, every E2E launch, and
the user's desktop app all resolved to one directory
(`~/Library/Application Support/phytograph`).

!!! danger "A dev or test launch could corrupt a live desktop session"

    Two things in that directory must not be shared:

    - **`phytograph-store.json`** — the user's real preferences (theme, point
      size, class palettes, rivlib path, synthetic-scan defaults). Any spec or
      dev session that changed a setting through the UI overwrote them for good.
    - **Chromium's profile**, including `<userData>/Cache`, which Chromium
      **empties** when it initializes its disk cache. Every dev/E2E launch wiped
      whatever the running desktop app had there — and since the octree cache
      used to live at `<userData>/cache/octrees` (the same directory on a
      case-insensitive volume), starting a dev session destroyed a live desktop
      session's octrees *while it was open*.

Both are fixed by passing Chromium's `--user-data-dir` at spawn, with
deliberately opposite lifetimes:

| | Directory | Why |
| --- | --- | --- |
| E2E (`launchApp.ts`) | fresh `mkdtemp` per launch, removed in `close()` | specs must not inherit each other's settings; the suite runs 2 workers |
| Dev (`scripts/dev.mjs`) | stable `devStateRoot('userdata')` | dev settings should survive a restart. Override with `PHYTOGRAPH_DEV_USER_DATA_DIR` |
| Docs capture (`capture-screenshots.mjs`) | stable `devStateRoot('screenshots')` | repeat captures reuse one profile; it also drives a visible window on the developer's own machine |

A fresh profile makes every E2E launch a "first run" (`ipc.ts` probes for the
store file), which only changes splash wording — no spec asserts on it.

**"Stable" has to mean the directory survives, not just the path string.** The
dev profile used to be `tmpdir()/phytograph-dev-userdata`, which reads as stable
and is not: temp gets reaped (macOS empties `/tmp` on boot and runs
`/usr/libexec/tmp_cleaner` nightly from a launchd daemon; `systemd-tmpfiles`
does the same on Linux), and a developer who exports `TMPDIR=/tmp/$USER` has no
per-user `/var/folders` protection at all. The profile therefore evaporated
every day or two, taking `phytograph-store.json` with it.

Nothing errored, which is why it lasted — the only symptoms were preferences
that silently reverted (the RiVLib path most visibly, since it is re-entered by
hand) and a splash reading *"starting for the first time"* on a machine that had
run dev for months, because `isFirstRun` probes for the store file in exactly
that directory. It now resolves under the **OS cache dir**, mirroring the
platform conventions in `src/main/octreeCacheRoot.ts`: durable, per-user,
outside the packaged app's profile, and never inside a directory Chromium
manages (`<userData>/Cache` is Chromium's own, and it empties it on startup).

That resolver is `scripts/dev-state-root.mjs`, and it is **shared, not copied**.
Both the dev session (profile + octree cache) and the docs screenshot capture
use it, so there is exactly one per-OS definition to get right — a path computed
twice and validated only on the OS where the two happen to agree is precisely
what shipped the octree-cache divergence described above. The capture script had
independently grown the same `tmpdir()` flaw, which is why its profile is pinned
by the guard test too.

`scripts/user-data-isolation.test.mjs` guards both at the source, because
dropping either switch reopens the collision **silently**: E2E on the shared
profile still passes every assertion, and the damage lands on whatever the
developer happens to have open.

## Octree cache eviction (and what must never be evicted)

The on-disk cache is trimmed to `PHYTOGRAPH_OCTREE_CACHE_MAX_BYTES` (default
20 GB) by `_evict_octree_cache`, oldest access time first. Callers pass `keep`
so a conversion never drops the dir it just wrote.

!!! danger "An edited cloud's octree is not a cache"

    A cloud's source file is read exactly **once**, at import. Every edit after
    that — bake, crop, erase, filter, split, segment — mutates the in-RAM
    session arrays, and nothing ever rewrites the file. The cloud has
    **diverged**, and octree recovery (`handleOctreeMissing`) correctly refuses
    to rebuild it from that stale file, because doing so would silently restore
    deleted points and undo baked transforms. The flag is set when the edit
    COMMITS, including edits that leave the octree alone until later (an erase
    or a label stroke before "Apply", deferred normals or scalar fields): see
    `handleMarkScanEdited` in `App.tsx`. Waiting for the next octree rebuild
    left a window in which recovery restored every erased point.

    So for a diverged cloud, deleting the octree dir is not reclaiming a cache —
    it is deleting rendered work that exists nowhere else. `keep` never covered
    this: it only names the dirs the *current* operation wrote, so baking cloud B
    was free to evict edited cloud A's octree sitting beside it in the scene.

    `_evict_octree_cache` now pins the octrees (hits **and** miss shell) of every
    live cloud session, snapshotted by `_live_session_octree_ids()` under
    `_cloud_session_lock` and released before the filesystem walk. The deliberate
    consequence: when the pinned set alone exceeds the cap, the cache stays over
    it and logs a warning. Overshooting a cap on regenerable disk is
    recoverable; deleting the only copy of an edit is not.

    One pin is not obvious from `octree_cache_id` alone. An unbaked edit
    (`delete_region`, `reset_edits`) clears that field — the cached octree no
    longer describes the session's points — but the renderer does **not** stop
    drawing it: it keeps streaming from that directory and hides the deleted
    points with a clip volume or a per-tile mask, which is what makes an applied
    delete instant. So the directory on screen was unpinned for exactly as long
    as the rebuild took. `_mark_octree_stale_locked` carries the old id into
    `CloudSession.rendered_octree_cache_id` and `_live_session_octree_ids()`
    pins that too. Crop now leans on this window deliberately (its rebuild runs
    in the background), so the pin is load-bearing rather than theoretical.

    Recovery closes the other half. A diverged cloud whose octree goes missing is
    rebuilt from its **session** (`POST /api/cloud/session/{id}/rebuild_octree`,
    which reconverts from the in-RAM arrays and reads no file). Only when there
    is no live session left does the user see *"Edited point cloud
    unavailable"* — and that remains a genuine dead end, so the session bound
    below is what ultimately limits how long an edited cloud survives.

## In-RAM session eviction

A cloud session (`CloudSession`) or plant session (`PlantSession`) is the
**source of truth in RAM** — a cloud session is ~30–60 bytes/point; a plant
session pins a live PyHelios context. They were previously reclaimed only by
an explicit `DELETE`, so a renderer reload/crash that never issued one leaked
them until the backend died.

`backend-api/main.py` now bounds them lazily (no background thread), mirroring
the LRU-by-timestamp policy of the on-disk `_evict_octree_cache`:

- Every session read/mutate bumps `last_accessed`; every create
  opportunistically sweeps (`_sweep_cloud_sessions` / `_sweep_plant_sessions`).
- A sweep drops sessions idle past `PHYTOGRAPH_SESSION_IDLE_TTL_SECONDS`
  (default 30 min), then evicts least-recently-accessed survivors down to
  `PHYTOGRAPH_MAX_CLOUD_SESSIONS` / `PHYTOGRAPH_MAX_PLANT_SESSIONS` (default 8
  each). Evicted plant sessions get their PyHelios context torn down.
- **The cloud count cap counts sessions that hold RAM.** A store-backed
  session (a large cloud whose columns are memory-mapped files) is page cache
  plus a small object, so it does not take a slot; those have their own cap,
  `PHYTOGRAPH_MAX_STORE_BACKED_SESSIONS` (default 64). Counting them made a
  scene of 26 large scans under a cap of 7 spill and restore 10-12 clouds on
  every multi-cloud step.
- **An evicted CLOUD session is written to disk, not dropped.**
  `_sweep_cloud_sessions` pickles it under `<octree root>/.sessions/<pid>-<nonce>/`
  and `_get_cloud_session` reads it back on demand. RAM is capped exactly as
  before; what changes is that a cache miss costs a disk read rather than the
  cloud.

    Before this, the cap silently bounded what the user could *do*: the 9th
    import made the 1st cloud's session unreachable, so every compute, export and
    ICP on it answered `404: Cloud session not found` with no way back — while the
    cloud sat there in the scene still rendering from its octree. One field log
    showed 77 creates producing 39 evictions in a two-hour session.

    Five things follow from the spill being the cloud rather than a cache,
    each pinned in `backend-api/tests/test_session_spill.py`:

    - Every session read goes through `_get_cloud_session` /
      `_peek_cloud_session`. A direct `_cloud_sessions.get` cannot see a spilled
      session, and several callers degrade *silently* on a miss.
    - **The directory is per backend process** (`<pid>-<nonce>`, inside the
      octree root so it inherits that root's per-launch isolation), and startup
      reaps only the dirs whose pid is dead. A first cut used one shared dir and
      wiped it at startup — so a second app instance, a parallel E2E worker, or
      a dev session beside the packaged app deleted the *other* process's
      clouds mid-session, the failure the spill exists to end.
    - **A session held by an in-flight request is pinned** and never evicted.
      A handler fetches its session once and holds it for the whole request,
      but `last_accessed` is stamped only at that fetch; without the pin, a
      create batch beside a long edit would pickle the cloud *while the handler
      was writing its arrays* and later restore that torn, pre-edit snapshot
      over the user's work. Pins ride a `ContextVar` installed by the
      `SessionPinScope` middleware (and by `_run_pinned` for executor threads,
      which do not inherit contextvars and can outlive a canceled request).
      The pin must exist *before* the lookup: `_get_cloud_session` pins first
      (a restore sweeps before returning, and an unpinned just-restored
      session was spilled straight back out from under its caller), and the
      sweep reads the pin set under `_cloud_session_lock`, so a request either
      shows up as pinned or claims its session back mid-spill. Resident count can therefore exceed the cap by one request's working
      set, which is unavoidable and logged.
    - A spilled session still pins its octree ids in `_live_session_octree_ids`
      — out of RAM is not out of the scene.
    - A spill that fails to write (a full disk) keeps the session in memory,
      since that object is then the only copy, and is retried after two minutes.
      It also invalidates any earlier spill for that id: a pre-edit snapshot
      served back would silently undo the user's work.

    Two costs to know about. A sweep writes its evictions synchronously inside
    whichever request triggered it, and `extract_by_column` inserts every child
    without sweeping, so a 20-class split followed by any create can block that
    create while ~13 sessions are written out. And restoring N > cap sessions in
    one request (LAD over many scans) evicts and rewrites the surplus once the
    request ends, even though nothing changed — a "clean since restore" flag
    would avoid the rewrite and is the next improvement here. The directory is
    held under `PHYTOGRAPH_SESSION_SPILL_MAX_BYTES` (default 64 GB); a trimmed
    spill *is* the old failure, so trimming is last and logs loudly.
    Large sessions (above `_session_store_min_points()`, ~10 % of the memory
    budget) do not pickle their arrays at all: they live in a memory-mapped
    columnar store from import, and a spill is a write-back of whatever is
    not a map yet plus a small pickle of the scalar fields. The sweep also
    evicts on memory pressure, not only on count and idle time. See
    [Large clouds](large-clouds.md#store-backed-sessions-memory-mapped-columns).
- The per-session undo stack (`deleted_history`, one index delta per erase —
  the points that step newly deleted, not a full mask) has no step limit: its
  total is bounded by one index per point.

The limits are environment-overridable.

## Backend request guard

The backend can read and overwrite any path the user can, and binding
`127.0.0.1` does not limit who can send it a request. `LocalRequestGuard`
(`backend-api/main.py`) refuses a request unless all of these hold:

- **Host** is a loopback name. A web page that rebinds its domain to `127.0.0.1`
  is same-origin with the backend, so CORS never applies, but its domain is
  still in Host.
- **Origin**, when sent, is the renderer's own: `file://`, `app://localhost`, or
  the dev server's port from `PHYTOGRAPH_RENDERER_PORT`. CORS alone only hides
  the response from a foreign page; it does not stop the request from running.
- **`X-Phytograph-Token`** matches the per-launch `PHYTOGRAPH_BACKEND_TOKEN`
  (`src/main/backendToken.ts`). This covers everything else on the machine, such
  as another account's process. `/health` and `/version` are exempt so launch
  probes work, and a standalone `backend_wrapper.py` has no token to check.

The renderer gets the token from `backend.getInfo`. `backendApi.ts` shadows
`fetch` at module scope, so every request it makes carries it.

## Filesystem access (allowlist)

The `fs` bridge enforces "user-selected paths only" — it isn't a blanket
filesystem API. `src/main/fsAllowlist.ts` records every path the user actually
chose and the handlers reject anything else, so a renderer compromise can't read
`~/.ssh/id_rsa` or overwrite arbitrary files:

- An open/save **dialog** result is allowlisted when it's returned.
- A **drag-drop / `<input type=file>`** path is allowlisted by preload right
  after `webUtils.getPathForFile` resolves it (one-way `fs:allowPath` IPC).
  That IPC accepts whatever path the renderer names, so its grant is
  **read-only** (`allowPath(p, 'reportedFile')`).
- **Reads** are permitted for an explicitly-selected file *and its direct
  siblings* (companion-file allowance — selecting `scene.xml` lets the
  scan-import resolver find `scene.xyz` next to it). **Writes** are permitted to
  a file a dialog returned, to the siblings of a **save** target, and to direct
  children of a chosen export directory, never to the siblings of a file that
  was only opened or dropped (they used to be writable too). Neither recurses
  into subdirectories. `logs:export` follows the same write rule.
- `shell:openExternal` opens only `https:` and `mailto:` URLs
  (`src/main/externalUrl.ts`); any other scheme can open local files or run
  protocol handlers.

File → Import reads only the first 64 KB of each picked file
(`fs.readBinary(path, maxBytes)`, `src/main/readFileHead.ts`): every
path-backed import is read by path in the backend, and the renderer only sniffs
a header (a PLY's face count, a CSV's QSM columns). The import handlers get a
header-only `File`; the few imports that parse in the renderer (skeletons, STL
and other local mesh formats, the no-backend mesh fallback) fetch the rest
through `wholeFile` (`lib/headerOnlyFile.ts`). A whole-file read here held a
copy of every selected file for the whole import, and Node's `readFile` refuses
files over 2 GiB, so large scans failed to import from the menu.

## Custom protocols & data transport

Heavy data never crosses IPC as JSON:

- **Octree streaming.** `octreeProtocol.ts` serves Potree files over
  `app://octree/<sha1>/<file>`. `octree.bin` is hundreds of MB and potree-core
  fetches it in `Range` chunks, so the handler **streams** each range with
  `fs.createReadStream` → a web `ReadableStream` rather than reading it into a
  Buffer — no main-process memory spike, no event-loop block. `metadata.json`
  stays a small buffered read (it needs an inf/nan→null rewrite).
    - **One frame update for every octree.** potree's point budget and its node
      LRU are both global to the shared `Potree` manager, so
      `updatePointClouds` must be called **once per frame with the full array
      of visible octrees** — never once per cloud. Cloud components
      (`OctreePointCloud`, `MissOctree`) register with the frame registry in
      `viewer/potreeManager.ts`; the single `PotreeFrameDriver` inside the
      Canvas drives them together. Updating clouds individually makes each one
      claim the entire budget (N× the intended resident points) and makes each
      call's `lru.freeMemory()` evict whichever cloud was touched least
      recently — so with several scans loaded the clouds visibly flicker in and
      out every frame, worst during crop preview where the reduced budget puts
      demand above the `2 × pointBudget` eviction threshold.
    - **Coverage-preserving point size.** When the budget cuts the LOD short,
      one side of a node boundary is drawn a level coarser (~4× fewer points),
      which reads as a hard rectangle with fixed-size points.
      `viewer/renderers/octreeCoverageFill.ts` rides potree's ADAPTIVE
      per-point LOD walk but replaces its sizing: a point whose octant has
      children the budget cut grows by √((P + C) / P) (its node's points vs.
      its children's), so coverage, not gaplessness, stays continuous; a point
      at full detail draws at exactly the user's pixel size. Children potree
      skipped for projecting under `minNodePixelSize` don't count — the texture
      builder re-runs that test, since the shader can't tell the two apart and
      filling them enlarged nearly every point in every view. The grown size is
      also capped at the projected sample gap of the drawn node (root spacing /
      2^depth), i.e. at most gap-free tiling: on oversampled data the missing
      points stack in pixels already lit, and the uncapped √k painted solid
      patches that persisted wherever the cloud exceeded the budget. Potree's own adaptive
      size (sized from octree spacing) was tried and made the boundary worse —
      real scans aren't gap-free at full detail. It also replaces potree's
      visibility-texture builder, which throws past 2048 visible nodes.
- **Binary point-cloud frames.** Point-cloud import and compute responses use a
  packed binary layout (`PHX1` for import via `_pack_pointcloud_response`; `PHB1`
  for array responses) decoded straight into `Float32Array` views, bypassing
  V8's ~512 MB max-string ceiling. LAS/LAZ import (both `import_by_path` and the
  no-path multipart fallback) and text export (`_format_points_as_text`, now
  vectorized via `np.savetxt`) all go through these fast paths instead of
  per-point JSON / f-string loops.

## Compute caps

Several backend endpoints fail fast past a point cap instead of hanging on a
pathological cloud — `_WOOD_SEGMENT_MAX_POINTS` and `_SKELETON_MAX_POINTS`
(`PHYTOGRAPH_SKELETON_MAX_POINTS`, default 3 M; the skeleton neighbor graph is
built with a single batched KD-tree query rather than a per-point Python loop).
All are environment-overridable.

**Tree segmentation warns on voxels; it does not cap points.** TreeIso
voxel-decimates *first*, then runs cut-pursuit and its O(nGroups²) merge over the
decimated cloud only — so raw input size is the wrong cost proxy. A 13 M-point
cloud that collapses to ~600 k voxels is well inside TreeIso's intended regime,
while a 2.6 M-point ALS tile at the paper's 5 cm voxel decimates to 2.6 M nodes
(a 99 % no-op) and runs for 15–20 min.

The expensive case is a **confirmation prompt, not a refusal** — a user willing
to wait must always be able to run it, and Cancel works mid-run:

- `_treeiso_cost_warning` returns an advisory when the **exact** post-decimation
  voxel count (`_count_treeiso_nodes`, at the same auto-scaled voxel size the
  worker will use) exceeds `_TREEISO_MAX_NODES`
  (`PHYTOGRAPH_TREEISO_MAX_NODES`, default 2 M). It is exact rather than
  modeled: a `(res/spacing)³` density estimate ranged from 0.1× to 49× the true
  count depending on cloud shape.
- The inline endpoint returns `success: false` with a `cost_warning` (and **no**
  `error`); the session endpoint raises **409** with
  `{"cost_warning": …, "message": …}` — 409 so the renderer can distinguish
  "needs confirmation" from a genuine bad request. `CostWarningError` in
  `backendApi.ts` carries it to the panel, which shows an amber advisory and
  turns the run button into **Segment Anyway**.
- The retry sets `acknowledge_cost: true` and the run proceeds unconditionally.
  Non-UI callers (scripts, the eval harness) can set it up-front.
- `_TREEISO_MAX_POINTS` (`PHYTOGRAPH_TREEISO_MAX_POINTS`, default 50 M) is the
  only hard stop left — a loose backstop for the full-N work preceding
  decimation.

`_auto_treeiso_decimation` picks that voxel size from measured median spacing,
then *verifies* against the exact count and keeps coarsening until it is under
its ~1 M node target — the cube-law guess alone under-shoots at scale (a 13.5 M
plot landed on 4.3 M voxels), so most large clouds never trigger the advisory at
all.

## Sky/miss exclusion is a chokepoint, not a per-tool duty

A sky/miss point (`is_miss != 0`) is a ray that hit nothing, projected **~1 km
out** along the beam. On a real terrestrial scan they are routinely the
*majority* of the file — a measured vineyard scan is 21.06 M points, 61 % misses,
with the returns inside ±490 m and the miss shell reaching ±20 km.

Every tool that grids, triangulates, builds a KD-tree, or runs CSF over a cloud
scales off that cloud's extent, so leaving misses in inflates it ~1000× and the
algorithm **hangs rather than errors**. Where the extent only feeds a threshold
(cloud-to-mesh coverage, ICP pre-alignment) the failure is quieter and worse: a
confident wrong answer. Measured on that scan, misses inflated the robust
diagonal 2,192× (29 m → 64 km), so a 5 % correspondence distance became 3,210 m
instead of 1.47 m and the centroid sat 5 km out in Z.

Two payload shapes reach a compute endpoint, and only one was ever protected:

- **`source`** (session/octree clouds) — filtered **server-side** by
  `_read_points_from_source(include_misses=False)`, which honors the flag on
  both the session branch and the file-path branch (`_file_miss_mask` probes the
  file's own `is_miss` LAS extra-dim / ASCII column).
- **inline `points`** — passed through **verbatim**. The renderer is the only
  defense.

Filtering inline payloads used to be each call site's own job, which made it
something every new tool had to *remember* — and it was repeatedly forgotten. An
audit found eight tools shipping raw positions, six of them the unfiltered twin
of a correctly-filtered sibling in the same file (ground-seg vs tree-seg, QSM vs
skeleton, c2m vs c2c ICP, wood-aggregate vs wood-per-scan).

So the filter now lives at the chokepoint. `buildPointSource` calls
`collectHitPoints` once and returns `{ kind: 'inline', hits, data }`; `hits` is
the input for every compute path, and the payload type makes it **required**, so
a new call site cannot omit it without a compile error. Two rules follow:

- **Decimating? Use `collectHitPointsCapped`** — it filters *then* strides. The
  reverse order spends the budget on the miss shell: a 60 k budget over that
  61 %-miss scan kept ~37 k misses and thinned the actual tree to ~23 k.
- **Writing per-point results back? Use `scatterToFullLength`** — the backend
  labels the *hit subset*, so its result is shorter than `pointCount`. Writing it
  directly mislabels every point after the first miss.

`data` (misses included) stays available for the two paths that legitimately
need them: **export**, where a miss is real recorded information and dropping it
would break round-trip fidelity, and **LAD**, which needs misses as the
Beer's-law transmission denominator and reads them on its own path. Reach for it
only there, and say why at the site.

As defense in depth the inline branches of `/api/c2m/distance`,
`/api/c2m/icp`, `/api/triangulate/check-spacing` and the Helios triangulation
points-mode fallback also run `_drop_far_outliers`, which detects the *gap*
between the cloud and its shell rather than a multiple of the spread — a
percentile-based rule fails once misses are the majority, because they define the
percentile themselves.

Three further paths were **latent**: reachable, but protected only by a
coincidence of the current UI rather than by anything in the code. They are fixed
at the source rather than left to the coincidence:

- **`/api/triangulate/check-spacing`** — `_resolve_scan_positions` now excludes
  misses on all three of its branches (session `extras`, inline, file flags). A
  miss's nearest neighbor is another distant miss, so misses don't widen the
  spacing distribution, they *define* it: measured median nearest-neighbor
  distance was 35.65 m with misses versus 0.0143 m without, a ~2,500× error that
  inverts the bridging verdict. The caller's grid crop removed them incidentally
  and today's renderer always sends a grid — but the no-grid branch ("measure the
  whole cloud") had no protection, and the endpoint takes any client's request.
- **Helios triangulation, ASCII file-path branch** — the *binary* sub-branch
  decoded through `_read_points_from_source` and dropped misses; the ASCII `else`
  beside it did neither, streaming every row into the auto-grid bbox and handing
  the raw file to Helios. `_ascii_hits_only_copy` now rewrites the file with miss
  rows removed, **preserving every column** — a scan format may declare
  multi-return columns (`target_index`/`target_count`/`timestamp`) that the
  reconstruction consumes, so re-encoding to bare x-y-z would silently drop them.
  A file that declares no `is_miss` column is passed through untouched.
- **Flat-cloud parameter seeding** — CSF cloth resolution and DEM cell size are
  absolute distances seeded from "how big is this scene", and were reading
  `bounds.size`, which one ~1 km miss defines single-handedly. Use
  `extentForParameterSeeding()`, which prefers the backend's `robustExtent`
  (1st–99th percentile span) and otherwise computes a hits-only extent.
  `robustExtent` is only populated on session/octree clouds, so **flat clouds
  were the ones actually exposed** — the raw fallback gave defaults ~1000× too
  coarse: not a crash, just silently useless numbers.

The crop box is deliberately **not** filtered: it is an interactive box the user
drags, and it must enclose everything visible — including misses, or you could
never crop them away.

## Logging

All three processes feed **one log file per app session** owned by the main
process via [`electron-log`](https://github.com/megahertz/electron-log)
(configured in `src/main/logger.ts`):

| OS | Log directory |
|---|---|
| macOS | `~/Library/Logs/phytograph/` |
| Windows | `%APPDATA%\phytograph\logs\` |
| Linux | `~/.config/phytograph/logs/` |

Lowercase: electron-log derives the directory from the app name, and
`app.getName()` returns `phytograph` even though `main.ts` calls
`app.setName('Phytograph')` — Electron does not recompute cached paths after
`setName`. The octree cache below is a *different* directory that genuinely is
capitalized, because the backend hardcodes it. Only Linux shows the difference.

Each launch writes to its own `main-<timestamp>-pid<n>.log` (via the file
transport's `resolvePathFn`), so a bug report carries just that session instead
of weeks of interleaved runs. On startup `initLogging()` prunes all but the 10
newest sessions (skipped under E2E, where many app instances share the dir).
A single very long session still rotates at 5 MB into `…​.old.log`.

Each line is scope-tagged by origin:

- **`[main]`** — main-process `console.*` (patched onto the file transport in
  `logger.ts`), plus an `uncaughtException`/`unhandledRejection` handler.
- **`[backend]`** — the Python sidecar's stdout/stderr, teed line-by-line into
  the file by `backend.ts` (the passthrough to the terminal is kept too). The
  backend **also** writes its own `phytograph-backend-<session>.log` in the same
  directory (`backend_wrapper.py` adds a `RotatingFileHandler` at
  `PHYTOGRAPH_LOG_DIR`, which `main.ts` sets to the log dir; the `<session>` tag
  comes from `PHYTOGRAPH_LOG_SESSION`, matching the main file's tag so the pair
  is exported together). `main.py` registers an `@app.exception_handler` that
  logs unhandled 500s structurally.
- **`[renderer]`** — `console.error`/`console.warn` and `ErrorBoundary` catches,
  forwarded over the `log:write` IPC channel (`src/renderer/lib/logger.ts`).
- **`[updater]`** — auto-update events.

The feedback dialog's **Attach session logs** option calls `logs:export`, which
assembles the electron-log file + the backend's own file into one text file the
user saves and drags into a bug report (`copySessionLogTo` in `logger.ts`).

## Port wiring

**Ports are chosen at runtime, not fixed.** The constants in
`src/shared/constants.ts` are only *fallback defaults* for a bare
`electron .` or a standalone `backend_wrapper.py` launch:

| Constant | Fallback |
|---|---|
| `RENDERER_DEV_PORT` (Vite dev server) | **1427** |
| `BACKEND_PORT_PROD` (backend) | **8008** |

Whoever owns the instance picks the real port, so concurrent app instances,
a `npm run dev` session, and parallel E2E runs never collide:

- **`npm run dev`** — `scripts/dev.mjs` calls `findFreePort()` for
  both the backend and Vite, passes the backend port to `uvicorn --port` and to
  Electron via `PHYTOGRAPH_BACKEND_PORT`, and the renderer port via
  `PHYTOGRAPH_RENDERER_PORT`. It also sets `PHYTOGRAPH_DEV_BACKEND=1`, which
  makes the Electron supervisor stand down instead of spawning its own bundle —
  so in dev, **uvicorn** serves requests, not the PyInstaller sidecar.
- **Packaged app** — `resolvePort()` in `src/main/backend.ts` picks a free port
  (or honors `PHYTOGRAPH_BACKEND_PORT` if pinned) and spawns the bundled backend
  with it.
- **E2E** — `tests/e2e/helpers/launchApp.ts` picks a free port per launch and
  pins it via `PHYTOGRAPH_BACKEND_PORT`.

All three choose through one helper, `scripts/free-port.mjs`, which probes
random ports in a band per owner and never binds `:0`:

| Owner | Band |
|---|---|
| Packaged app | 10000–14999 |
| `npm run dev` (backend + Vite) | 15000–19999 |
| E2E | 20000–31999, one 1000-port slice per Playwright worker |

A `:0` port comes from the OS *ephemeral* range, which is also where outgoing
connections get their local port. A localhost connection opened between the
probe closing and the server binding can be handed that exact port and hold it,
so the bind fails with "address already in use". The supervisor respawns on the
same port (the renderer has already cached it), so the backend would never come
up. The bands sit below every ephemeral range (Linux 32768+, macOS and Windows
49152+), where the OS never hands out a connection's port, and never overlap.

The renderer learns the port over the `backend.getInfo` IPC (see above), which
returns `getBackendPort()` from the main process.
