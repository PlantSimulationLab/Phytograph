# Python scripting client

`python/phytograph` is a pure-Python client (httpx + numpy) for the backend. A
script runs the same backend the app ships, as a private child process, and
drives it over loopback HTTP. The user-facing guide is
[Scripting with Python](../../guide/scripting.md).

```
user script ── phytograph ──HTTP + token──▶ phytograph_backend (headless child)
                 Backend     launch / attach, version check, lifetime
                 _transport  PHP1/PHB1 streams, cancel, 409 cost gate, progress
                 Cloud       a handle on one CloudSession (session_id)
```

## Why a client and not an importable library

The compute stack (open3d, pyhelios with its native `libhelios`, torch) is hard
to install, and on macOS torch and libhelios can't share a process (see
*Testing* in `CLAUDE.md`). The PyInstaller bundle already solves all of that. A
client that launches the bundle needs nothing in the user's environment beyond
httpx and numpy.

## Design rules

- **Session paths only.** `Cloud` wraps a backend `CloudSession`. Every tool
  reads through `_read_points_from_source(include_misses=False)`, so the rule
  that sky/miss points are excluded holds automatically. The client never sends
  inline points, so it has no `collectHitPoints` twin to keep in sync.
- **World coordinates at the API.** The session stores positions with
  `world_shift` subtracted.
    - `/arrays`, export and `transform` are already in world coordinates.
    - Regions act on stored positions, so `Cloud._session_region` subtracts the
      shift before sending a box.
- **No octree work the script can't see.** `filter` sends `rebuild: false`, and
  `transform` sends `octree_mode: "none"`, a mode added for the client that moves
  the geometry and leaves the octree stale. `"pose"` would not be enough: it
  needs a current octree, so after a `filter(rebuild=false)` it falls back to a
  full PotreeConverter reconvert. Session create, `extract` and `split` still
  build octrees, because they are part of those code paths.
- **Imports go through `create-multi`.** A multi-scan E57 or multi-block PTX
  becomes one cloud per position, as in the app. `open()` refuses to merge them
  silently; `open(scan_index=i)` uses the singular `create` for one position.
- **Intensity is 0–1 at the API.** The session stores it at LAS uint16 scale,
  `/arrays` returns 0–1, and `Cloud` multiplies a `where={"intensity": ...}`
  range by 65535 before sending it. `_session_scalar_column` resolves
  `intensity` (on its own field, not in `extras`), so filters can use it.
- **Same identity as the renderer.** A `Cloud` is a `session_id`, which is the
  same key the renderer keeps in `scan.data.octree.sessionId`. That shared key
  is what will let a future in-app console pass clouds between the UI and code.

## Backend endpoints added for it

| Endpoint | Purpose |
|---|---|
| `GET /api/cloud/session/{id}/info` | Row, live and hit counts, `world_shift`, and the readable columns (the extras plus `intensity` and `timestamp`). The renderer gets these from the create response; a client holding only an id needs a way to ask. |
| `GET /api/cloud/session/{id}/arrays` | Live points as `.npz`: `positions` in float64 world coordinates, colors, intensity, and each extra column in its stored dtype. It goes through `_read_points_and_extras`, so deletions, miss exclusion and lockstep filtering of columns behave as they do for compute. It uses `.npz` because PHB1 only carries f32/u32. |

| `POST /api/cloud/session/{id}/set_column` | A script's own per-point array written onto an existing session (`Cloud.set_column`): one value per live hit in `/arrays` order, 0 on deleted and miss rows, the array's type declared so float64 survives. Before it a script could only make a new cloud with `from_numpy`, losing the scanner pose and the undo history. |
| `scanner_origin` in `/info` | The scanner's world position, kept current by transforms; `Cloud.scanner_origin` and `Scan.from_cloud` read it so a registered scan's LAD geometry follows it. |

The first two are pinned by `backend-api/tests/test_session_arrays.py`; `set_column` by
`python/tests/test_plot_products.py`.

## Launch, auth, and lifetime

- **Port.** `_ports.py` probes the `script` band (5000–9999) of `PORT_BANDS` in
  `scripts/free-port.mjs` and never binds `:0`. `scripts/free-port.test.mjs`
  reads the Python file and asserts that the two copies of the band agree.
- **Auth.** The client mints its own `PHYTOGRAPH_BACKEND_TOKEN` and sends it as
  `X-Phytograph-Token` on every request, so a script's backend is guarded
  exactly like the app's.
- **Private cache.** Each launch gets its own temp directory for the log and the
  octree cache (`PHYTOGRAPH_OCTREE_CACHE_ROOT`), deleted by `close()`. It must
  not share the app's cache: eviction pins only the evicting process's live
  sessions, so a batch script could evict the octree of a cloud edited in the
  running app, which is the only copy of those edits.
- **Lifetime.** The client sets `PHYTOGRAPH_EXIT_WITH_PARENT=1` and holds the
  child's stdin pipe. `close()` closes the pipe, which shuts the child down
  cleanly. If the script dies, the OS closes the pipe, which has the same
  effect. The child gets its own process group, so a forced kill takes down the
  whole tree.
- **Version.** The client checks `/version` against `EXPECTED_BACKEND_VERSION`
  in `python/phytograph/_version.py` and raises `VersionMismatch` if they
  differ. See [Version lock](version-lock.md).

### Attaching to the running app

`Backend.attach_app()` drives the open app's backend instead of starting one, for callers
whose own process tree is denied things the app's is not. Two cases:
- **Online-only cloud-drive files.** Seen from a Claude Code session on macOS: reading Box
  placeholders fails with `EDEADLK`, the errno for a process that has dataless-file
  materialization disabled, which its children inherit.
- **Docker's socket in a sandbox.** A sandboxed agent's commands are refused Docker's socket
  unless the sandbox allows it, so there is no RIEGL reader on macOS.

(The same session's "Docker not responding" turned out to be Docker Desktop's engine not
running, not a sandbox: check that first.)

- **The file:** while open, the app writes `backend-connection.json` (`port`, `url`,
  `token`, `pid`, `version`) to its `userData` folder: `src/main/connectionFile.ts`, called
  from `main.ts` once the backend is up and on the restart path.
- **Lifetime:** it is written atomically and owner-only (0600), and removed wherever the
  backend is stopped (quit, signals, exit), only if the pid in it is still this process's.
  The client refuses a file whose pid is gone.
- **Isolation:** dev and E2E launches pass their own `--user-data-dir`, so they never touch
  the installed app's file; `PHYTOGRAPH_APP_USER_DATA` points the client at one of theirs.
- **The trade-off:** this widens who holds the per-launch token from "the app's window" to
  "any process running as the user", the user's choice when the feature was added
  (2026-11-28). Such a process can already read and write every file the backend can. The
  Host/Origin checks still stop web pages, and other accounts cannot read the file.
- **Tests:** `src/main/connectionFile.test.ts`, `python/tests/test_attach_app.py` and
  `tests/e2e/backend-connection-file.spec.ts`.

## Wire format

`phytograph/_frames.py` is the one Python decoder for PHP1 markers and PHB1
frames. `backend-api/tests/binframe.py` delegates to it. It raises on a
malformed marker rather than skipping it, since a skipped marker could be the
terminal error. On Ctrl-C, `_transport.post_stream` posts
`/api/cancel/{run_id}` and closes the stream, and the backend treats either one
as a cancel. Synchronous POSTs (`extract`, `transform`) can't be canceled; they
have no client-side read timeout, because a client that gave up would leave the
backend to commit the edit anyway, and a retry would apply it twice. A 409 `cost_warning` is re-sent
with `acknowledge_cost: true` unless the backend was created with
`confirm_costly=False`.

Every POST response passes through `_transport._warned`, which raises one
Python warning per warning field it carries. The fields, and the class each one
raises, are listed once in `advisories.RESPONSE_FIELDS` (`warning`, `warnings`,
`advisories`, `quality_warning`, `fusion_warning`, `ground_warning`,
`scene_advisory`, `grid_warning` with its `grid_message`). These are the fields
the renderer turns into warning toasts. GETs are skipped, since a read would
repeat a tool's warning every time it is called. So is `/api/pointcloud/preview`
(`_NOT_TOASTS`): its warnings are notes about the file, which the import panel
shows inline, and `open()` previews every file it imports. `advisories.warn` attributes
the warning to the first frame outside the package, which is the line of the
caller's script. Recipes record the same fields from each step's response
under the same codes. `recipes._absorb` drops a captured warning whose message
the record already holds, so each event is recorded once. A new response field
that the renderer shows as a toast belongs in `RESPONSE_FIELDS`, with a code in
`ADVISORIES`. Toasts the renderer computes from numbers (tile truncation,
triangulation downsampling, the Lmax separation estimate) have no Python
counterpart yet.

## Tests

Run them with `npm run test:python`. They use a real backend launched from
`backend-api/venv`, with no mocks. In CI, `PHYTOGRAPH_BACKEND_EXE` points at
`backend_wrapper.py`, so the runner's Python serves it.

## Analysis tools (Phase 2)

`Cloud` wraps the session tool endpoints (`compute_normals`, `segment_ground`,
`dem`, `denoise`, `detect_stems`, `segment_trees`, `segment_wood`,
`segment_organs`, `tree_inventory`, `tree_qsm`) and the `PointSource` ones
(`/api/qsm/build`, `/api/skeleton/extract`, `/api/triangulate`, `/api/fit/crown`,
`/api/c2c/{icp,global}-register`). `Backend.lad` wraps `/api/lad/compute` with a
`session_id` per scan. Result types live in `phytograph/results.py`.

- **One definition of the seeded defaults.** The panels seed CSF, DEM and
  TreeIso parameters from the hits-only extent in TypeScript. The scripting
  client gets them from `GET /api/cloud/session/{id}/defaults`, which runs
  `backend-api/param_defaults.py` on the session's current live hits. Both
  implementations are pinned to `src/shared/parameterDefaults.contract.json`
  (`parameterDefaults.contract.test.ts` and `test_param_defaults.py`), so neither
  can drift without failing its own test. The renderer still computes its own;
  moving it onto the endpoint is optional.
- **Frames.** Most results are already in world coordinates: DEM
  (`world_shift` is in its meta and the client adds it), inventory, QSM,
  skeleton, mesh and crown. `detect_stems` returns seeds in the **stored**
  frame, and `segment_trees` reads `seed_points` in that frame too, so `Cloud`
  converts in both directions. `test_every_tool_reports_world_coordinates_under_a_large_shift`
  runs the whole pipeline with and without a 4,000 km shift and compares the
  results.
    - **LAD is all stored frame.** `/api/lad/compute` inverts each session's
      stored positions and takes the scan origins, grid and DEM as given, then
      reports cell centers, `grid_center` and `bounds` in that frame (the
      renderer subtracts `worldShift` before sending). `Backend.lad` therefore
      subtracts the scans' shift going out and adds it back coming in, and
      refuses scans stored under different shifts, since one origin frame and
      one grid cannot serve both. It once sent world values unchanged: a
      shifted cloud failed with "No triangles generated".
      `test_lad_gives_the_same_answer_under_a_world_shift` pins it.
- **Units are the app's.** `open()`/`open_scans()` default to
  `source_units="auto"`, which reads `detected_units` from
  `/api/pointcloud/preview` (the declared unit of a LAS/LAZ CRS, or meters by
  spec) and passes it to create, exactly what the import wizard seeds. Create
  itself never detects, so before this a feet LAS came in 3.28x too large. The
  client resolves `"auto"` itself rather than adding it to the create request so
  that it works against an engine already released.
- **Thinning is the app's.** `qsm`, `skeleton` and `triangulate` take
  `max_points`, sent as `source.max_points` (a backend row stride, what the app
  sends). `test_every_point_source_field_is_exposed_or_excluded` pins every
  nested `PointSource` field, which excluding `source` wholesale had hidden.
- **No display work.** `segment_ground`, `compute_normals` and `segment_wood`
  send `defer_octree: true`.
- **Ctrl-C.** The killable tools (ground, normals, trees, wood, organs,
  denoise) run in a `seg_worker` that `_run_killable` SIGKILLs when the client
  disconnects. A real SIGINT interrupts the client's blocking read and drops the
  connection; the backend then logs a 499 and writes nothing.
  `_thread.interrupt_main` does *not* reproduce this, because it can't interrupt
  a blocking socket read, so the test sends SIGINT.

## Explicit signatures, and guidance for agents

Agents (and people) learn the API from `help()`. So every tool spells its
parameters out, with units, defaults and the direction to move them, instead of
taking `**params`.

- **Silent drops are the reason.** The backend's request models ignore keys they
  don't know, so a misspelled keyword used to run on the default without a
  word. `phytograph/_tools.py:checked_tool` makes an unknown keyword a
  `TypeError` that lists the valid ones. With a per-method table it also makes a
  keyword the chosen `method` ignores a `ValueError`.
- **Pinned against the models.**
  `backend-api/tests/test_scripting_client_signatures.py` imports `main` and
  checks four things for each tool: every keyword is a model field; every
  concrete default equals the model's (`None` means "the backend or the extent
  decides"); every model field is exposed or excluded with a reason; and every
  keyword is in the docstring. Adding a field to a request model therefore
  fails that test until the client exposes it or says why not.
- **The skill is the one source of guidance.** It is
  `phytograph/.agents/skills/phytograph/SKILL.md` plus `references/`, and it
  ships in the wheel. The `.agents/skills/` folder inside the package is the
  [Library Skills](https://library-skills.io/) convention (FastAPI and
  Streamlit use it too), so that tool finds it in a user's environment.
  `pg.skills_dir()` is the one resolver; nothing else spells the path.
  Everything else derives from it:
    - `python -m phytograph agent-files` writes it into a user's project as
      `AGENTS.md`, in `_agent_files.py`, following the same marker-line rule as
      Helios's `generate_agent_files.cmake`;
    - `skills install` copies it;
    - the Claude Code plugin (`python/claude-plugin/`, listed in
      `.claude-plugin/marketplace.json`) only points at the installed copy;
    - `docs/hooks/llms_txt.py` puts it in `llms-full.txt`;
    - the package points at it on its own (`_agent_files.startup_hint` and
      `error_hint`): `pg.Backend()` prints its path once per project (the
      nearest folder up holding `.git` or `pyproject.toml`, stamped under
      the backend cache's `agent-hints/`) when no folder from the working
      directory up holds an agent file that mentions phytograph or an
      installed `phytograph` skill, and a 400/422 refusal ends with it. That is the only route that reaches an agent
      before anyone has run a command.
- **Docs and skill stay honest.** `python/tests/_snippets.py` binds every call
  written in the skill, its references, the root `AGENTS.md` and the scripting
  guide against the real signature (`test_skill.py`, `test_docs_scripting.py`).

## Arrays in, and the shipped wheel (Phase 3)

- **`POST /api/cloud/session/create-from-arrays`** takes an `.npz` body and
  builds the session directly (`_session_from_arrays`), the same way
  `_create_lidar_scan_session` builds a synthetic scan's. Colors and intensity
  arrive 0–1 and are stored at LAS uint16 scale. `timestamp` is kept as float64
  on its own field. Every other member becomes a column, and `is_miss` marks
  misses just as on an import. No octree is built. The handler is `async` only
  to read the body; the decode and build run in the threadpool.
  `Backend.from_numpy` is the client side.
- **The wheel ships inside the app.** `python/build_wheel.py` builds a
  `py3-none-any` wheel with the standard library only, with no setuptools or
  `build/` directory. Entries are sorted with fixed timestamps, so builds are
  byte-for-byte reproducible. `scripts/build-python-wheel.mjs` runs it from
  `npm run build` (and so from every `npm run package*` and the release
  workflow) into `resources/python/`, and `extraResources` packages
  `python/*.whl`. The script **fails the build** if it can't produce exactly
  one wheel, because an `extraResources` glob that matches nothing ships nothing
  and says nothing. `scripts/smoke-packaged-app.mjs` checks the packaged bundle
  for `phytograph-<version>-py3-none-any.whl`. `python/tests/test_wheel.py`
  pip-installs a fresh build into a temporary directory and imports it from
  there.

## `pip install phytograph` alone (no app)

Each release publishes a **headless backend archive** per platform:
`phytograph-backend-<version>-{macos-arm64,macos-x64,linux-x64}.tar.gz` and
`…-windows-x64.zip`, about 400 MB each, plus `<asset>.sha256`. The archive holds
exactly what the app ships under its resources folder, minus Electron:
`resources/{phytograph_backend,potree_converter,ml_models}` and `docker/riegl`.
It uses the app's layout so `PHYTOGRAPH_RESOURCES` and the backend's
"one level up" lookups resolve as they do in a packaged app.

- **One definition.** `phytograph/_download.py` owns the asset name, the
  layout and `SUPPORTED`. `python/pack_backend.py` imports it, and a test checks
  `SUPPORTED` against the release matrix.
- **Packed from signed bytes.** The release `build` job runs "Package headless
  backend" after the macOS codesign steps and the Windows native-library
  signing, then uploads the archive after "Build & publish app". A test pins
  that ordering. The packer refuses a bundle whose version stamp differs from
  the package version. It filters **nothing**: an early "skip `build/` dirs"
  rule dropped `_internal/pyhelios/assets/build`, and the extracted backend died
  at startup. Only the real-bundle test caught it.
- **Integrity.** `build-python-wheel` runs only when every platform's build
  succeeded. It embeds all four digests in the wheel
  (`phytograph/_backend_manifest.json`, `--require-all-platforms`), so a PyPI
  install pins the exact archive bytes. A wheel without that manifest (a source
  checkout, or the app-shipped wheel) uses the release's `.sha256`, or a
  `.sha256` copied beside an archive for an offline install. Nothing is
  extracted before it is verified.
- **Safe extraction.** `_safe_extract` refuses absolute paths, `..`, hard links
  and devices. It allows symlinks only when they resolve inside the install,
  because PyInstaller's macOS bundle has 33 relative dylib links. The install is
  staged in the cache directory and renamed into place, with a `.complete`
  marker.
- **Resolution order** (`_resolve_command`): explicit executable, then dev
  checkout, then an installed app *whose `phytograph_backend_version.txt`
  matches*, then the download cache, then a download. An app of another version
  is passed over rather than launched only to fail the version check.
- **Linux floor.** `LINUX_GLIBC_FLOOR` equals `GLIBC_FLOOR` in
  `scripts/glibc-floor.mjs` (pinned by a test). It is checked before a download
  that could never run.
- **Retention.** `scripts/prune-release-assets.mjs` prunes the archives along
  with the installers (newest two releases), by decision: a pinned older client
  gets a message saying to upgrade or to point at an app of its version. The
  `.sha256` files and the wheel are tiny and are kept.
- **PyPI.** The `publish-pypi` job uses Trusted Publishing (no stored token).
  It was set up on 2026-11-02 as a *pending* publisher, because the project
  did not exist on PyPI yet. It is registered on the **account's**
  Publishing page (https://pypi.org/manage/account/publishing/, GitHub tab),
  not under a project: PyPI Project Name `phytograph`, Owner
  `PlantSimulationLab`, Repository name `Phytograph`, Workflow name
  `release.yml` (the file name only), Environment name `pypi`. A pending
  publisher does not reserve the name. The first successful publish turns it
  into the project's trusted publisher, which is then managed under the
  project's Settings → Publishing. Renaming the workflow file or the
  environment breaks publishing until the publisher is updated to match.
  GitHub creates the `pypi` environment on the job's first run; add required
  reviewers there to approve each publish.

Tests: `python/tests/test_download.py` serves a fake release over local HTTP
(`PHYTOGRAPH_BACKEND_URL`). Its archive is in the real format, with a shell stub
that starts the dev backend. The tests cover download, verification,
tampering, an embedded digest overriding the server, 404 messages, offline
`--archive`, unsafe entries and version-gated app lookup. To run the shipped
PyInstaller bundle from the cache, set `PHYTOGRAPH_TEST_REAL_ARCHIVE=1`
(`test_real_bundle_archive`): it packs about 1 GB, so it is opt-in. Run it
after touching the packer or the bundle layout.

## Covering every workflow

The goal is that every workflow the app offers runs from `import phytograph`.
`backend-api/tests/test_scripting_client_routes.py` keeps that honest: every
backend route is called by the client, listed in `PLANNED` (with its phase), or
listed in `EXCLUDED` (with the reason a script never needs it). A new endpoint
fails the test until someone decides which, and a client call to a route that
does not exist fails it too.

A wrapper is done when:

- it has an explicit signature, pinned against its request model by
  `test_scripting_client_signatures.py` (nested `PointSource` fields included);
- a test against the real backend checks a concrete result, not just that it
  ran;
- if it takes or returns a coordinate, a test runs it through
  `in_both_frames` (`python/tests/conftest.py`) and compares the unshifted and
  shifted answers. The backend stores positions with `world_shift` subtracted,
  and several endpoints take or return that stored frame;
- the scripting guide and the agent skill describe it;
- its route has left `PLANNED`, and whether `python -m phytograph run` exposes
  it is decided.

**Defaults.** A wrapper keeps its request model's defaults, which the signature
test enforces. Where the app's panel uses another value, the recipe uses the
app's, and the skill's "Where the API's defaults are not the app's" table says
so.

**Where logic lives.** When a workflow step exists only in the renderer, a
computed number moves to the backend so there is one definition. A file writer
is ported to Python and pinned to a contract JSON that Vitest and pytest both
assert, as `QSM.to_treeqsm_csv` is (`src/shared/qsmTreeqsmCsv.contract.json`).

## Not yet

- **An older-glibc Linux build** (manylinux-style), so HPC systems on RHEL/Rocky
  8–9 or Ubuntu 22.04 can run the downloaded backend.
- **`.phyto` read/write.** `scene.bin` is built only by the renderer.
- **The in-app console.**
