"""Launching (or attaching to) a Phytograph backend.

A script never imports the compute stack (open3d, pyhelios, torch). It runs the
same backend the desktop app runs — the PyInstaller bundle inside an installed
Phytograph, or a dev checkout's ``backend-api`` venv — as a private child
process, and talks to it over HTTP on loopback with a per-launch token.
"""
from __future__ import annotations

import math
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import httpx

from . import _ports
from ._tools import checked_tool
from ._transport import ProgressFn, Transport
from ._version import EXPECTED_BACKEND_VERSION
from .errors import BackendNotFound, BackendStartError, PhytographError, VersionMismatch

if TYPE_CHECKING:  # pragma: no cover
    from .results import (DEM, QSM, Grid, LADResult, LeafMesh, Mesh, MultiRegistration,
                          Registration, Scan, Trajectory)

PathLike = Union[str, "os.PathLike[str]"]

_EXE_NAME = "phytograph_backend.exe" if sys.platform == "win32" else "phytograph_backend"


# --------------------------------------------------------------------------
# Locating a backend
# --------------------------------------------------------------------------
def _repo_root() -> Optional[Path]:
    """The checkout this package lives in, when it is run from one (an editable
    install or ``PYTHONPATH=python``). ``python/phytograph/backend.py`` →
    repo root two levels up, recognised by ``backend-api/backend_wrapper.py``."""
    root = Path(__file__).resolve().parents[2]
    return root if (root / "backend-api" / "backend_wrapper.py").is_file() else None


def _dev_python(root: Path) -> Optional[Path]:
    venv = root / "backend-api" / "venv"
    for cand in (venv / "bin" / "python", venv / "Scripts" / "python.exe"):
        if cand.is_file():
            return cand
    return None


def _installed_app_candidates() -> List[Path]:
    """Where an installed Phytograph keeps its bundled backend. Mirrors
    ``resourcesRoot()`` in ``src/main/backend.ts``: ``<resourcesPath>/resources``."""
    home = Path.home()
    rel = Path("resources") / "phytograph_backend" / _EXE_NAME
    if sys.platform == "darwin":
        apps = [Path("/Applications/Phytograph.app"), home / "Applications" / "Phytograph.app"]
        return [a / "Contents" / "Resources" / rel for a in apps]
    if sys.platform == "win32":
        bases = [os.environ.get("LOCALAPPDATA", ""), os.environ.get("PROGRAMFILES", "")]
        return [Path(b) / "Programs" / "Phytograph" / "resources" / rel for b in bases if b] + \
               [Path(b) / "Phytograph" / "resources" / rel for b in bases if b]
    # Linux ships an AppImage, whose files exist only while it is mounted; an
    # extracted one (``--appimage-extract`` → squashfs-root) or a .deb works.
    return [Path("/opt/Phytograph/resources") / rel,
            home / "squashfs-root" / "resources" / rel]


_STAMP_FILE = "phytograph_backend_version.txt"   # written by scripts/build-backend.mjs


def _bundle_version(exe: Path) -> Optional[str]:
    """The version a PyInstaller bundle was built as, from the stamp beside it."""
    try:
        return (exe.parent / _STAMP_FILE).read_text().strip() or None
    except OSError:
        return None


def _bundle_command(exe: Path, description: str):
    # resources = <...>/resources, the parent of phytograph_backend/
    return [str(exe)], exe.parent, exe.resolve().parents[1], description


def _resolve_command(source: str, executable: Optional[PathLike],
                     progress: Optional[ProgressFn] = None, offline: Optional[bool] = None):
    """(argv, cwd, resources_dir, description) for the backend to launch.

    Order: an explicit executable; a dev checkout's venv (when this package
    lives in one); an installed app OF THIS VERSION; a previously downloaded
    backend; and finally a download of the one matching this package."""
    from . import _download

    exe = executable or os.environ.get("PHYTOGRAPH_BACKEND_EXE")
    if exe:
        p = Path(exe).expanduser()
        if not p.is_file():
            raise BackendNotFound(f"Backend executable not found: {p}")
        if p.suffix == ".py":  # a backend_wrapper.py in some checkout
            root = p.resolve().parents[1]
            py = _dev_python(root) or Path(sys.executable)
            return [str(py), str(p)], p.parent, root / "resources", f"{p} (via {py})"
        return _bundle_command(p, str(p))

    if source in ("auto", "dev"):
        root = _repo_root()
        py = _dev_python(root) if root else None
        if root and py:
            wrapper = root / "backend-api" / "backend_wrapper.py"
            return [str(py), str(wrapper)], wrapper.parent, root / "resources", f"dev checkout {root}"
        if source == "dev":
            raise BackendNotFound("source='dev' needs a checkout with backend-api/venv "
                                  "(see CLAUDE.md 'Setup').")

    other_versions = []
    if source in ("auto", "app"):
        for cand in _installed_app_candidates():
            if not cand.is_file():
                continue
            v = _bundle_version(cand)
            # An app of another version would be refused at /version anyway;
            # skip it here so a matching download can be used instead.
            if v is None or v == EXPECTED_BACKEND_VERSION:
                return _bundle_command(cand, f"installed app {cand}")
            other_versions.append(f"{cand} is {v}")
        if source == "app":
            raise BackendNotFound(
                f"No installed Phytograph app of version {EXPECTED_BACKEND_VERSION} was found"
                + (f" ({'; '.join(other_versions)})" if other_versions else "") + ".")

    # "auto" and "download": a cached download, else fetch it now.
    exe_path = _download.install(progress=progress, offline=offline)
    return _bundle_command(exe_path, f"downloaded backend {exe_path.parents[2]}")


# --------------------------------------------------------------------------
# The Backend handle
# --------------------------------------------------------------------------
# Meters per unit, as the backend's `_UNIT_TO_METERS` (pinned equal by
# backend-api/tests/test_scripting_client_routes.py). A preview suggests its shift
# in the FILE's units; the shift is applied to coordinates already in meters.
UNIT_TO_METERS = {"m": 1.0, "km": 1000.0, "cm": 0.01, "mm": 0.001, "ft": 0.3048,
                  "ftUS": 1200.0 / 3937.0, "in": 0.0254}
# Coordinates beyond this (m) get an automatic shift, as the backend's
# `_SHIFT_SUGGEST_THRESHOLD` decides for the app's import preview.
SHIFT_THRESHOLD_M = 1.0e4
# A later cloud reuses the first cloud's shift when its own would land within this
# distance (m): one site, one frame, as the app shares a batch's shift.
SITE_RADIUS_M = 5000.0


APP_CONNECTION_FILE = "backend-connection.json"


def _app_user_data_dir() -> Path:
    """The desktop app's user-data folder (Electron's ``userData`` for the installed
    app), where it keeps its settings and, while open, its backend connection file.
    ``PHYTOGRAPH_APP_USER_DATA`` points elsewhere, e.g. at a dev profile."""
    env = os.environ.get("PHYTOGRAPH_APP_USER_DATA")
    if env:
        return Path(env).expanduser()
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "phytograph"


def _app_rivlib_path() -> Optional[str]:
    """The RiVLib folder chosen in the desktop app's Settings (``settings.rivlibPath``
    in its electron-store file), or None. Read-only; a missing, unreadable or stale
    setting is None rather than an error, and the backend then reports what is missing."""
    import json as _json
    try:
        doc = _json.loads((_app_user_data_dir() / "phytograph-store.json").read_text())
        p = (doc.get("settings") or {}).get("rivlibPath")
    except (OSError, ValueError, AttributeError):
        return None
    return p if isinstance(p, str) and p and Path(p).is_dir() else None


def _pid_alive(pid: int) -> bool:
    """Whether a process with this id exists (best effort; True when unsure)."""
    if sys.platform == "win32":
        return True     # no cheap portable check; a dead app fails at the health probe
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True     # exists but owned by someone else
    return True


class Backend:
    """A running Phytograph backend and the entry point of the scripting API.

    ``Backend()`` launches a private headless backend and owns it: it is shut
    down by ``close()``, by leaving a ``with`` block, or — because it watches a
    stdin pipe (``PHYTOGRAPH_EXIT_WITH_PARENT``) — when the script dies however
    it dies. ``Backend.attach(url, token)`` talks to one someone else runs.

    Parameters
    ----------
    source:
        ``"auto"`` tries, in order: a dev checkout's venv (when this package
        lives in one), an installed Phytograph app of this version, a backend
        downloaded earlier, and finally downloads the matching backend (about
        400 MB, once). ``"app"``, ``"dev"`` or ``"download"`` use only that.
    executable:
        Explicit backend binary (or a ``backend_wrapper.py``); also read from
        ``PHYTOGRAPH_BACKEND_EXE``.
    progress:
        ``callback(fraction_or_None, message)`` for long runs. ``True`` prints a
        tqdm bar if tqdm is installed, else one line per message.
    confirm_costly:
        Heavy tools stop at a backend cost estimate; a script confirms them by
        default. ``False`` raises :class:`~phytograph.errors.CostWarning`.
    startup_timeout:
        Seconds to wait for ``/health``. A dev checkout may recompile
        ``libhelios`` on first start, which takes minutes.
    env:
        Extra environment for the backend (e.g. ``PHYTOGRAPH_MAX_CLOUD_SESSIONS``).
    offline:
        Never use the network: a backend that is not already installed raises
        :class:`~phytograph.errors.BackendNotFound` instead of being downloaded.
        ``None`` reads ``PHYTOGRAPH_OFFLINE``.
    threads:
        Cap on every thread pool the backend uses (OpenMP, BLAS, torch, open3d,
        its Python executors), passed as ``PHYTOGRAPH_THREADS``. ``None`` keeps
        an inherited ``PHYTOGRAPH_THREADS``, else lets each library choose.
    """

    def __init__(self, *, source: str = "auto", executable: Optional[PathLike] = None,
                 progress: Union[ProgressFn, bool, None] = None, confirm_costly: bool = True,
                 startup_timeout: float = 600.0, env: Optional[Dict[str, str]] = None,
                 threads: Optional[int] = None, offline: Optional[bool] = None,
                 _attach: Optional[Dict[str, Any]] = None):
        if source not in ("auto", "app", "dev", "download"):
            raise ValueError("source must be 'auto', 'app', 'dev' or 'download'")
        if threads is not None and (isinstance(threads, bool) or not isinstance(threads, int)
                                    or threads < 1):
            raise ValueError(f"threads must be a positive integer, got {threads!r}")
        self._proc: Optional[subprocess.Popen] = None
        self._log_path: Optional[Path] = None
        self._log_seen = 0
        self._work_dir: Optional[Path] = None
        self._command: Optional[Tuple[Sequence[str], Path]] = None
        self._identity: Optional[Dict[str, Any]] = None
        progress_fn = _progress_printer() if progress is True else (progress or None)
        self._startup_progress = progress_fn
        client = None
        if _attach is not None:
            self.url, token, self.description = _attach["url"], _attach["token"], f"attached {_attach['url']}"
            client = _attach.get("client")
            self._identity = _attach.get("identity")
        else:
            argv, cwd, resources, self.description = _resolve_command(source, executable, progress_fn, offline)
            self._command = (list(argv), Path(cwd))
            port = _ports.find_free_port()
            token = secrets.token_hex(32)
            self.url = f"http://127.0.0.1:{port}"
            extra = dict(env or {})
            if threads is not None:
                extra["PHYTOGRAPH_THREADS"] = str(threads)
            self._launch(argv, cwd, resources, port, token, extra)
        self._transport = Transport(self.url, token, progress=progress_fn,
                                    confirm_costly=confirm_costly, client=client)
        try:
            self._wait_healthy(startup_timeout if _attach is None else 10.0)
            self.version = self._check_version()
        except BaseException:
            self.close()
            raise
        if client is None:  # not the engine's one-shot mode, which runs in a confined harness
            self._show_agent_hint()

    def _show_agent_hint(self) -> None:
        """Point an agent at the version-matched skill (see _agent_files.startup_hint)."""
        from ._agent_files import startup_hint
        msg = startup_hint()
        if msg is None:
            return
        if self._startup_progress is not None:
            self._startup_progress(None, msg)
        else:
            print(msg, file=sys.stderr, flush=True)

    @property
    def identity(self) -> Optional[Dict[str, Any]]:
        """The engine build this backend runs (see :func:`phytograph.engine_identity`):
        versions, the libhelios and sources digests, submodule commits, and a
        ``key`` that changes whenever the native code does. ``None`` for an
        attached backend, whose files this process cannot see."""
        if self._identity is None and self._command is not None:
            from ._identity import identity_for_command
            self._identity = identity_for_command(*self._command)
        return self._identity

    @classmethod
    def _in_process(cls, client: Any, *, identity: Optional[Dict[str, Any]] = None,
                    **kwargs: Any) -> "Backend":
        """A backend whose app runs in THIS process, reached through ``client``
        (a starlette TestClient). Used by the engine's one-shot ``--run-recipe``
        mode; nothing is launched and no socket is opened."""
        return cls(_attach={"url": str(client.base_url).rstrip("/"), "token": None,
                            "client": client, "identity": identity}, **kwargs)

    @classmethod
    def attach_app(cls, *, user_data_dir: Optional[PathLike] = None, **kwargs: Any) -> "Backend":
        """Attach to the backend of the Phytograph app that is open on this machine,
        rather than starting one. Use it where a backend you start cannot do
        everything the app can, such as an agent sandbox that refuses Docker's socket
        (so no RIEGL reader) or online-only cloud-drive files; the app's backend runs
        outside that sandbox.

        The app writes its backend's address and token to ``backend-connection.json``
        in its user-data folder while it is open (owner-only, removed on quit).
        ``close()`` only disconnects: the app's backend keeps running. Clouds you
        open live in that backend but are not shown in the app's viewer. Your package
        version must match the app's, as for any backend.

        user_data_dir : path, optional
            The app's user-data folder. Default: ``PHYTOGRAPH_APP_USER_DATA``, else the
            installed app's (macOS ``~/Library/Application Support/phytograph``,
            Windows ``%APPDATA%\\phytograph``, Linux ``~/.config/phytograph``).
            ``npm run dev`` and E2E launches keep their own.
        **kwargs : as for :class:`Backend` (``progress``, ``confirm_costly``, ...).
        """
        import json as _json
        folder = Path(user_data_dir).expanduser() if user_data_dir is not None else _app_user_data_dir()
        path = folder / APP_CONNECTION_FILE
        try:
            doc = _json.loads(path.read_text())
        except FileNotFoundError:
            raise BackendNotFound(
                f"No running Phytograph app found: {path} does not exist. Open the app and "
                "try again. A dev or test launch keeps its own user-data folder; point "
                "user_data_dir= (or PHYTOGRAPH_APP_USER_DATA) at it.") from None
        except (OSError, ValueError) as exc:
            raise BackendNotFound(f"Could not read the app's connection file {path}: {exc}") from None
        pid = doc.get("pid")
        if isinstance(pid, int) and not _pid_alive(pid):
            raise BackendNotFound(
                f"{path} is stale: the app that wrote it (process {pid}) is no longer running. "
                "Open the app and try again.")
        url = doc.get("url") or f"http://127.0.0.1:{int(doc['port'])}"
        return cls.attach(url, doc.get("token"), **kwargs)

    @classmethod
    def attach(cls, url: str, token: Optional[str] = None, **kwargs: Any) -> "Backend":
        """Use a backend that is already running (it is NOT shut down on close).
        ``token`` is that backend's ``PHYTOGRAPH_BACKEND_TOKEN``, if it has one."""
        return cls(_attach={"url": url.rstrip("/"), "token": token}, **kwargs)

    # -- lifecycle ---------------------------------------------------------
    def _launch(self, argv: Sequence[str], cwd: Path, resources: Path, port: int,
                token: str, extra_env: Dict[str, str]) -> None:
        # One private directory per launch, removed by close(): the log, and the
        # OCTREE CACHE. The cache must not be the app's: the backend's 20 GB LRU
        # eviction pins only its OWN live sessions' octrees, so a batch script
        # sharing the app's cache root could evict the octree of a cloud the
        # user has edited in the running app — the only copy of those edits
        # (CLAUDE.md "Octree cache root"). A script never reads its octrees back.
        work = Path(tempfile.mkdtemp(prefix="phytograph-script-"))
        self._work_dir = work
        self._log_path = work / "backend.log"
        env = {**os.environ, **extra_env,
               "PHYTOGRAPH_BACKEND_PORT": str(port),
               "PHYTOGRAPH_BACKEND_TOKEN": token,
               "PHYTOGRAPH_EXIT_WITH_PARENT": "1",
               "PHYTOGRAPH_LOG_DIR": str(work),
               "PHYTOGRAPH_OCTREE_CACHE_ROOT": str(work / "octrees")}
        if resources.is_dir():
            env.setdefault("PHYTOGRAPH_RESOURCES", str(resources))
        # The parent's own dev-session pins must not leak into a private backend.
        for k in ("PHYTOGRAPH_DEV_BACKEND", "PHYTOGRAPH_RENDERER_PORT"):
            env.pop(k, None)
        log = open(self._log_path, "wb")
        try:
            self._proc = subprocess.Popen(
                list(argv) + ["--port", str(port), "--host", "127.0.0.1"],
                cwd=str(cwd), env=env, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
                # Own process group, so close() can take the whole tree down
                # (same reason as `detached` in src/main/backend.ts).
                start_new_session=(sys.platform != "win32"),
                creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0),
            )
        finally:
            log.close()

    def _log_tail(self, n: int = 40) -> str:
        if not self._log_path or not self._log_path.exists():
            return ""
        lines = self._log_path.read_text(errors="replace").splitlines()
        return "\n".join(lines[-n:])

    # Startup lines worth showing while the script waits: a dev checkout
    # recompiles libhelios when its C++ is newer than the library (minutes), and
    # the wait used to be silent - it read as a hang. Routine lines ("loaded",
    # "verified") are not relayed.
    _STARTUP_NOTICES = ("[pyhelios] native library is stale", "[pyhelios] native library not found",
                        "[pyhelios] building", "[pyhelios] build complete", "[pyhelios] FATAL",
                        "[pyhelios] STALE")

    def _relay_startup_log(self) -> None:
        """Show new startup notices from the backend log (see _STARTUP_NOTICES):
        through the progress callback when there is one, else on stderr."""
        if not self._log_path or not self._log_path.exists():
            return
        try:
            with open(self._log_path, "rb") as fh:
                fh.seek(self._log_seen)
                chunk = fh.read()
        except OSError:
            return
        # Only whole lines; a partial last line is read again next time.
        end = chunk.rfind(b"\n") + 1
        self._log_seen += end
        for raw in chunk[:end].decode("utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line.startswith(self._STARTUP_NOTICES):
                continue
            msg = f"Phytograph engine: {line}"
            if self._startup_progress is not None:
                self._startup_progress(None, msg)
            else:
                print(msg, file=sys.stderr, flush=True)

    def _wait_healthy(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        last: Optional[Exception] = None
        while time.monotonic() < deadline:
            self._relay_startup_log()
            if self._proc is not None and self._proc.poll() is not None:
                raise BackendStartError(
                    f"Backend exited with code {self._proc.returncode} during startup "
                    f"({self.description}).\n{self._log_tail()}")
            try:
                self._transport.get_json("/health")
                return
            except Exception as e:  # noqa: BLE001 — connection refused until it binds
                last = e
                time.sleep(0.25)
        raise BackendStartError(f"Backend did not answer /health within {timeout:.0f}s "
                                f"({self.description}): {last}\n{self._log_tail()}")

    def _check_version(self) -> str:
        v = self._transport.get_json("/version").get("version")
        if v != EXPECTED_BACKEND_VERSION:
            raise VersionMismatch(
                f"This phytograph package expects backend {EXPECTED_BACKEND_VERSION}, but "
                f"{self.description} is {v}. Install the package that matches your app "
                f"(pip install phytograph=={v}), or update the app.")
        return v

    def close(self, *, timeout: float = 20.0) -> None:
        """Free the backend: shut down a launched one (and delete its private
        cache and log); just disconnect from an attached one.

        Shutdown is a clean exit triggered by closing the backend's stdin (the
        parent watchdog's signal); only if that takes longer than ``timeout`` —
        longer than the watchdog's own grace period — is the tree killed."""
        t = getattr(self, "_transport", None)
        if t is not None:
            t.close()
        proc, self._proc = getattr(self, "_proc", None), None
        if proc is not None and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.close()  # EOF = the parent watchdog's shutdown signal
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_tree(proc)
        work, self._work_dir = getattr(self, "_work_dir", None), None
        if work is not None and (proc is None or proc.poll() is not None):
            shutil.rmtree(work, ignore_errors=True)

    def __enter__(self) -> "Backend":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __del__(self) -> None:
        # Best effort, and short: this can run during interpreter shutdown. The
        # stdin pipe closing with this process is the real guarantee.
        try:
            self.close(timeout=2.0)
        except Exception:  # noqa: BLE001
            pass

    def __repr__(self) -> str:
        return f"<phytograph.Backend {self.url} v{getattr(self, 'version', '?')}>"

    # -- API ---------------------------------------------------------------
    @property
    def transport(self) -> Transport:
        return self._transport

    def health(self) -> Dict[str, Any]:
        return self._transport.get_json("/health")

    _site_shift: Optional[List[float]] = None

    def _site(self, shift: Optional[Sequence[float]]) -> Optional[List[float]]:
        """The shift to store a new cloud under. The first cloud that needs one
        sets the site's; a later cloud whose own suggestion is within
        ``SITE_RADIUS_M`` of it reuses it, so clouds of one site share a frame
        (LAD needs that, and the app shares a batch's shift the same way)."""
        if shift is None:
            return None
        s = [float(shift[0]), float(shift[1]), float(shift[2])]
        site = self._site_shift
        if site is not None and abs(s[0] - site[0]) <= SITE_RADIUS_M \
                and abs(s[1] - site[1]) <= SITE_RADIUS_M:
            return list(site)
        if site is None:
            self._site_shift = s
        return s

    _IMPORT_OPTIONS = ("ascii_format", "column_plan", "drop_slugs", "role_overrides",
                       "scalar_labels", "miss_distance_threshold")

    def _create_body(self, path: PathLike, world_shift, source_units, origin,
                     options: Dict[str, Any]) -> Dict[str, Any]:
        p = Path(path).expanduser().resolve()
        body: Dict[str, Any] = {"source_path": str(p),
                                **{k: v for k, v in options.items() if v is not None}}
        if world_shift is not None:
            body["world_shift"] = list(map(float, world_shift))
        if source_units is not None:
            body["source_units"] = source_units
        if origin is not None:
            body["origin"] = list(map(float, origin))
        return body

    def _resolve_frame(self, path: PathLike, source_units: Optional[str],
                       world_shift: Any, ascii_format: Optional[str]):
        """``(source_units, world_shift)`` with ``"auto"`` resolved as the app's
        import resolves them: the unit the file declares (a LAS/LAZ CRS, or
        meters by spec), else meters; and, for coordinates past
        ``SHIFT_THRESHOLD_M``, the preview's suggested shift in meters, floored,
        x/y only (z kept, as the app's default), shared across one site."""
        if source_units != "auto" and not _is_auto(world_shift):
            return source_units, world_shift
        try:
            res = self.preview(path, ascii_format=ascii_format, max_rows=1)
        except PhytographError:
            # The import below reports an unreadable file properly; units and a
            # shift come only from formats the preview reads.
            res = {}
        if source_units == "auto":
            source_units = res.get("detected_units") or None
        if _is_auto(world_shift):
            sug = res.get("suggested_shift")
            if sug:
                f = UNIT_TO_METERS.get(source_units or "m", 1.0)
                world_shift = self._site([math.floor(sug[0] * f), math.floor(sug[1] * f), 0.0])
            else:
                world_shift = None
        return source_units, world_shift

    def preview(self, path: PathLike, *, ascii_format: Optional[str] = None,
                max_rows: int = 20) -> Dict[str, Any]:
        """Inspect a file without importing it, as the app's import options
        panel does: the detected ``columns`` and their ``roles``, the first
        rows, ``detected_units`` (with ``units_certain``: True when the format
        itself declares them), ``suggested_shift`` for large coordinates (in
        the file's own units), ``face_count`` for a PLY mesh, and warnings.
        Reads the header and ``max_rows`` rows only."""
        p = Path(path).expanduser().resolve()
        res = self._transport.post_json("/api/pointcloud/preview", {
            "file_path": str(p), "ascii_format": ascii_format, "max_rows": int(max_rows)})
        if not isinstance(res, dict):
            raise PhytographError(f"preview of {p} failed: {res}", detail=res)
        return res

    @checked_tool()
    def open_scans(self, path: PathLike, *, source_units: Optional[str] = "auto",
                   ascii_format: Optional[str] = None,
                   column_plan: Optional[Mapping[str, Any]] = None,
                   drop_slugs: Optional[Sequence[str]] = None,
                   role_overrides: Optional[Mapping[str, str]] = None,
                   scalar_labels: Optional[Mapping[str, str]] = None,
                   miss_distance_threshold: Optional[float] = None,
                   origin: Optional[Sequence[float]] = None,
                   world_shift: Union[str, Sequence[float], None] = "auto") -> List["Cloud"]:
        """Import a file as ONE CLOUD PER SCAN POSITION, as the app does. An E57
        with several scans or a PTX with several blocks gives several clouds,
        each with its own scanner pose; any other file gives a list of one.

        source_units : str, optional
            ``"auto"`` (default) uses the unit the file declares (a LAS/LAZ
            coordinate system in feet is converted to meters, as in the app); a
            file that declares none is read as meters. Pass ``"mm"``, ``"ft"``,
            ``"m"``, ... to override, e.g. for a millimeter PLY or XYZ.
        Import options (as the app's import wizard sets them):

        ascii_format : str, optional
            Column order of an ASCII file, e.g. ``"x y z intensity is_miss"``.
        column_plan : mapping, optional
            The wizard's full column plan: ``{"columns": [{"index": i, "role":
            "x"|"y"|"z"|"r"|"g"|"b"|"intensity"|"scalar"|..., "slug": ...,
            "label": ..., "categorical": bool}, ...]}``. Overrides
            ``ascii_format``; see :meth:`preview` for what was detected.
        drop_slugs : list of str, optional
            Scalar columns not to import.
        role_overrides : mapping, optional
            ``{slug: role}`` for columns the detection got wrong.
        scalar_labels : mapping, optional
            ``{slug: label}`` display names for scalar columns.
        miss_distance_threshold : float, optional
            Range (m) beyond which a return is treated as a sky/miss point,
            for files that mark misses by distance rather than a flag.
        origin : [x, y, z], optional
            The scanner position (world, meters) when the file does not carry
            it (an E57 pose wins).
        world_shift : [x, y, z], "auto" or None
            Subtracted from coordinates for storage; every API value stays in
            world coordinates. ``"auto"`` (default) does what the app's import
            does: coordinates beyond 10 km (UTM, State Plane) are shifted by the
            floor of their minimum x and y, and clouds of one site share the
            shift. This matters: Helios-based tools (LAD, leaf triangulation,
            backfill) compute in float32, which resolves only ~0.5 m at a UTM
            northing. ``None`` stores coordinates as they are.
        """
        options = dict(ascii_format=ascii_format,
                       column_plan=None if column_plan is None else dict(column_plan),
                       drop_slugs=None if drop_slugs is None else list(drop_slugs),
                       role_overrides=None if role_overrides is None else dict(role_overrides),
                       scalar_labels=None if scalar_labels is None else dict(scalar_labels),
                       miss_distance_threshold=miss_distance_threshold)
        source_units, world_shift = self._resolve_frame(path, source_units, world_shift,
                                                        ascii_format)
        body = self._create_body(path, world_shift, source_units, origin, options)
        res = self._transport.post_stream("/api/cloud/session/create-multi", body)
        return self._clouds_from_scans(res, body["source_path"])

    def _clouds_from_scans(self, res: Any, source: str) -> List["Cloud"]:
        """One :class:`Cloud` per entry of a multi-position import's ``scans``
        (``create-multi`` and RIEGL extract answer in the same shape). If any
        position failed, the ones that worked are closed and the whole import
        raises, naming each failure."""
        from .cloud import Cloud
        if not isinstance(res, dict) or res.get("error") or "scans" not in res:
            err = res.get("error") if isinstance(res, dict) else res
            raise PhytographError(f"Import of {source} failed: {err}", detail=res)
        clouds: List[Cloud] = []
        failed = []
        for entry in res["scans"]:
            sess = entry.get("session")
            if entry.get("error") or not sess:
                failed.append(f"{entry.get('name')}: {entry.get('error')}")
                continue
            clouds.append(Cloud(self, sess["session_id"], info=sess, name=entry.get("name")))
        if failed:
            for c in clouds:
                c.close()
            raise PhytographError(f"Import of {source} failed for " + "; ".join(failed), detail=res)
        return clouds

    # -- RIEGL projects (.riproject / .PROJ) -------------------------------
    @staticmethod
    def _rivlib(rivlib_path: Optional[PathLike]) -> Optional[str]:
        """The RiVLib folder to send: the argument, else ``PHYTOGRAPH_RIVLIB_PATH``
        (which the backend reads itself), else the folder chosen in the desktop
        app's Settings, so a script uses the same RiVLib as the app."""
        if rivlib_path is not None:
            return str(Path(rivlib_path).expanduser())
        if os.environ.get("PHYTOGRAPH_RIVLIB_PATH"):
            return None
        return _app_rivlib_path()

    @checked_tool()
    def riegl_status(self, *, rivlib_path: Optional[PathLike] = None) -> Dict[str, Any]:
        """Whether RIEGL import works on this machine, as the app's Settings show it.

        RIEGL's RiVLib (which only RIEGL may distribute) is the one library that
        reads ``.rxp``. On Windows and Linux the backend calls it directly; on macOS
        it runs the Linux build in Docker, in a reader image built locally from
        your RiVLib download (:meth:`build_riegl_reader`). Keys include
        ``available``, ``runtime`` (``"docker"`` or ``"native"``), ``image_built`` and
        ``reason`` (why it is unavailable); under the Docker runtime also
        ``docker_state``.

        rivlib_path : path, optional
            Your RiVLib download. Default: ``PHYTOGRAPH_RIVLIB_PATH``, then the
            folder chosen in the desktop app's Settings, then the documented
            default folder (see the import-riegl-project workflow).
        """
        rl = self._rivlib(rivlib_path)
        params = {} if rl is None else {"rivlib_path": rl}
        res = self._transport.get_json("/api/riegl/status", **params)
        if not isinstance(res, dict):
            raise PhytographError(f"RIEGL status failed: {res}", detail=res)
        return res

    @checked_tool()
    def build_riegl_reader(self, *, rivlib_path: Optional[PathLike] = None) -> Dict[str, Any]:
        """Build the RIEGL reader image (macOS, Docker). Takes a few minutes the
        first time; safe to re-run. Needs Docker running and a Linux x86_64 RiVLib
        download (``rivlib_path``, as in :meth:`riegl_status`). Not needed on
        Windows or Linux, where RiVLib runs natively."""
        body = {"rivlib_path": self._rivlib(rivlib_path)}
        res = self._transport.post_stream("/api/riegl/image/build", body)
        return res if isinstance(res, dict) else {"result": res}

    @checked_tool()
    def inspect_riegl(self, path: PathLike, *, frame: Optional[str] = None,
                      rivlib_path: Optional[PathLike] = None) -> Dict[str, Any]:
        """List a RIEGL project's scan positions without reading their points:
        each entry of ``scans`` has its ``name``, whether it carries a registration
        (``sop``) or a measured attitude (``sensor_pose``), and its GNSS offset.
        Use the names with :meth:`open_riegl`'s ``scans``."""
        p = Path(path).expanduser().resolve()
        res = self._transport.post_json("/api/riegl/project/inspect", {
            "project_path": str(p), "frame": frame, "rivlib_path": self._rivlib(rivlib_path)})
        if not isinstance(res, dict):
            raise PhytographError(f"RIEGL inspect of {p} failed: {res}", detail=res)
        return res

    @checked_tool()
    def open_riegl(self, path: PathLike, *, scans: Optional[Sequence[str]] = None,
                   frame: Optional[str] = None,
                   keep_columns: Optional[Sequence[str]] = None,
                   miss_distance_threshold: Optional[float] = None,
                   rivlib_path: Optional[PathLike] = None) -> List["Cloud"]:
        """Import a raw RIEGL project (a ``.riproject`` folder or a ``.PROJ``) as
        ONE CLOUD PER SCAN POSITION, as the app's RIEGL import does. Every RIEGL
        attribute comes along: GPS time (``timestamp``), ``target_index`` /
        ``target_count``, ``reflectance``, ``amplitude``, ``deviation``. Check
        :meth:`riegl_status` first.

        scans : list of str, optional
            Position names (``"ScanPos001"``, ...); default all. See
            :meth:`inspect_riegl`.
        frame : str, optional
            Where the points land:

            * ``"local"`` (the default): each position in its own scanner frame,
              scanner at the origin, unleveled. Raw projects carry no registration.
            * ``"sensor"``: leveled by the position's own inclinometer (plumb, so
              ground and DEM tools behave), still not aligned to the other
              positions or to north. A position with no attitude record stays
              unleveled.
            * ``"registered"``: each position's SOP applied, so a ``.PROJ``'s
              positions land aligned in the project frame. Each cloud's info says
              whether its pose was surveyed or only estimated.
        keep_columns : list of str, optional
            Keep only these scalar columns (default: all).
        miss_distance_threshold : float, optional
            Range (m) beyond which a return counts as a sky/miss point.
        rivlib_path : path, optional
            As in :meth:`riegl_status`.
        """
        p = Path(path).expanduser().resolve()
        body = {"project_path": str(p),
                "scans": None if scans is None else [str(n) for n in scans],
                "frame": frame,
                "keep_columns": None if keep_columns is None else [str(c) for c in keep_columns],
                "miss_distance_threshold": miss_distance_threshold,
                "rivlib_path": self._rivlib(rivlib_path)}
        res = self._transport.post_stream("/api/riegl/project/extract", body)
        return self._clouds_from_scans(res, str(p))

    @checked_tool()
    def open(self, path: PathLike, *, source_units: Optional[str] = "auto",
             scan_index: Optional[int] = None, ascii_format: Optional[str] = None,
             column_plan: Optional[Mapping[str, Any]] = None,
             drop_slugs: Optional[Sequence[str]] = None,
             role_overrides: Optional[Mapping[str, str]] = None,
             scalar_labels: Optional[Mapping[str, str]] = None,
             miss_distance_threshold: Optional[float] = None,
             origin: Optional[Sequence[float]] = None,
             world_shift: Union[str, Sequence[float], None] = "auto") -> "Cloud":
        """Import a point cloud file (LAS/LAZ/E57/PLY/PCD/PTX/XYZ/…) into a cloud
        session and return its :class:`Cloud`. The file is read once; every later
        operation works on the session. A misspelled option raises.

        A file holding several scan positions (multi-scan E57, multi-block PTX)
        is not merged: pass ``scan_index=i`` for one of them, or use
        :meth:`open_scans` for all.

        source_units : str, optional
            As in :meth:`open_scans`: ``"auto"`` uses the unit the file
            declares, else meters.
        scan_index : int, optional
            Which scan position of a multi-scan file.
        Import options (as the app's import wizard sets them):

        ascii_format : str, optional
            Column order of an ASCII file, e.g. ``"x y z intensity is_miss"``.
        column_plan : mapping, optional
            The wizard's full column plan: ``{"columns": [{"index": i, "role":
            "x"|"y"|"z"|"r"|"g"|"b"|"intensity"|"scalar"|..., "slug": ...,
            "label": ..., "categorical": bool}, ...]}``. Overrides
            ``ascii_format``; see :meth:`preview` for what was detected.
        drop_slugs : list of str, optional
            Scalar columns not to import.
        role_overrides : mapping, optional
            ``{slug: role}`` for columns the detection got wrong.
        scalar_labels : mapping, optional
            ``{slug: label}`` display names for scalar columns.
        miss_distance_threshold : float, optional
            Range (m) beyond which a return is treated as a sky/miss point,
            for files that mark misses by distance rather than a flag.
        origin : [x, y, z], optional
            The scanner position (world, meters) when the file does not carry
            it (an E57 pose wins).
        world_shift : [x, y, z], "auto" or None
            Subtracted from coordinates for storage; every API value stays in
            world coordinates. ``"auto"`` (default) does what the app's import
            does: coordinates beyond 10 km (UTM, State Plane) are shifted by the
            floor of their minimum x and y, and clouds of one site share the
            shift. This matters: Helios-based tools (LAD, leaf triangulation,
            backfill) compute in float32, which resolves only ~0.5 m at a UTM
            northing. ``None`` stores coordinates as they are.
        """
        from .cloud import Cloud
        options = dict(ascii_format=ascii_format,
                       column_plan=None if column_plan is None else dict(column_plan),
                       drop_slugs=None if drop_slugs is None else list(drop_slugs),
                       role_overrides=None if role_overrides is None else dict(role_overrides),
                       scalar_labels=None if scalar_labels is None else dict(scalar_labels),
                       miss_distance_threshold=miss_distance_threshold)
        source_units, world_shift = self._resolve_frame(path, source_units, world_shift,
                                                        ascii_format)
        if scan_index is None:
            clouds = self.open_scans(path, world_shift=world_shift, source_units=source_units,
                                     origin=origin, **options)
            if len(clouds) == 1:
                return clouds[0]
            names = [c.name for c in clouds]
            for c in clouds:
                c.close()
            raise PhytographError(
                f"{Path(path).name} holds {len(names)} scan positions; merging them would "
                f"put every scan under one scanner pose. Use open_scans() for all of them, "
                f"or open(..., scan_index=i) for one.", detail={"scans": names})
        body = self._create_body(path, world_shift, source_units, origin, options)
        body["scan_index"] = int(scan_index)
        info = self._transport.post_stream("/api/cloud/session/create", body)
        if not isinstance(info, dict) or info.get("error") or "session_id" not in info:
            err = info.get("error") if isinstance(info, dict) else info
            raise PhytographError(f"Import of {body['source_path']} failed: {err}", detail=info)
        return Cloud(self, info["session_id"], info=info,
                     name=f"{Path(path).stem} — scan {int(scan_index) + 1}")

    def from_numpy(self, positions: "np.ndarray", *, colors: Optional["np.ndarray"] = None,
                   intensity: Optional["np.ndarray"] = None, timestamp: Optional["np.ndarray"] = None,
                   columns: Optional[Dict[str, "np.ndarray"]] = None,
                   world_shift: Union[str, Sequence[float], None] = "auto",
                   name: Optional[str] = None) -> "Cloud":
        """A cloud from arrays already in memory — a simulation, another
        library's output, or points you edited with NumPy.

        ``positions`` is (N, 3) world coordinates. ``colors`` (N, 3) and
        ``intensity`` (N,) are 0-1 floats (uint8 / uint16 colors are rescaled); ``timestamp`` (N,) is kept at float64. ``columns`` maps names
        to (N,) per-point values — ``{"is_miss": ...}`` marks sky/miss rows as an
        imported scan's would. ``world_shift`` is subtracted for precision, as
        the import wizard's global shift; reads still return world coordinates.
        ``"auto"`` (default) shifts coordinates beyond 10 km by the floor of
        their minimum x and y, sharing one shift per site, as :meth:`open`
        does; ``None`` keeps them as they are.
        """
        import io
        import numpy as np
        from .cloud import Cloud
        members: Dict[str, np.ndarray] = {"positions": np.asarray(positions, dtype=np.float64)}
        if _is_auto(world_shift) and not (members["positions"].ndim == 2
                                          and members["positions"].shape[1] == 3):
            world_shift = None          # malformed: let the backend say why
        if _is_auto(world_shift):
            pos = members["positions"]
            miss = (columns or {}).get("is_miss")
            if miss is not None and len(np.asarray(miss)) == len(pos):
                # Hits only, as the app's import probe: a sky/miss point is
                # projected ~1 km out and would set the minimum.
                pos = pos[np.asarray(miss) == 0]
            world_shift = None
            if len(pos) and float(np.abs(pos[:, :2]).max()) > SHIFT_THRESHOLD_M:
                lo = pos[:, :2].min(axis=0)
                world_shift = self._site([math.floor(lo[0]), math.floor(lo[1]), 0.0])
        if colors is not None:
            c = np.asarray(colors)
            if c.dtype.kind in "iu":
                # 8- or 16-bit color by dtype; a generic int array by its range.
                scale = {np.dtype(np.uint8): 255.0, np.dtype(np.uint16): 65535.0}.get(
                    c.dtype, 255.0 if c.max(initial=0) <= 255 else 65535.0)
                c = c.astype(np.float64) / scale
            members["colors"] = np.asarray(c, dtype=np.float32)
        if intensity is not None:
            members["intensity"] = np.asarray(intensity, dtype=np.float32)
        if timestamp is not None:
            members["timestamp"] = np.asarray(timestamp, dtype=np.float64)
        for k, v in (columns or {}).items():
            if k in members:
                raise ValueError(f"column {k!r} clashes with a built-in member; pass it by keyword")
            members[k] = np.asarray(v)
        buf = io.BytesIO()
        np.savez(buf, **members)
        params = {}
        if world_shift is not None:
            params["world_shift"] = ",".join(repr(float(v)) for v in world_shift)
        info = self._transport.post_bytes("/api/cloud/session/create-from-arrays",
                                          buf.getvalue(), params=params)
        return Cloud(self, info["session_id"], info=info, name=name or "arrays")

    @checked_tool()
    def lad(self, scans: Sequence[Scan], grid: Grid, *, lmax: Union[float, str] = 0.1,
            max_aspect_ratio: float = 4.0, min_voxel_hits: Optional[int] = None,
            element_width: float = 0.05, gtheta: Optional[float] = None,
            gtheta_override: bool = False, gtheta_spec: Optional[Mapping[str, Any]] = None,
            gtheta_estimator: Optional[str] = None,
            occlusion_threshold_m: Optional[float] = None, fill_occluded: bool = False,
            wood_split: Optional[Mapping[str, Any]] = None, terrain_follow: bool = False,
            safety_fraction: float = 0.1, dem: Optional[DEM] = None,
            mesh: Optional["LeafMesh"] = None,
            multireturn_correction: bool = False) -> LADResult:
        """Leaf area density by Beer's-law inversion over a voxel ``grid``,
        from one or more :class:`~phytograph.results.Scan` positions.

        ``Scan.origin``, ``grid`` and ``dem`` are world coordinates, as
        everywhere in this API, and so are the cell centers returned. Every scan
        must have been imported with the same ``world_shift`` (or none).

        Unlike every other tool this one NEEDS the sky/miss points (they are the
        transmitted beams), so import scans with their misses; the API cannot
        backfill them. First-echo-only data biases LAD high. Never invert a
        leaf-only cloud: beams stopped by wood would read as transmitted.
        ``NaN`` in the result is unsolved, not zero.

        Parameters
        ----------
        lmax : float or "auto"
            Longest triangle edge (m) in the triangulation that estimates
            G(theta). ``"auto"`` does what the app does: triangulate first
            (:meth:`leaf_triangulate`), take the backend's estimate from the
            edge lengths, and invert on that filtered mesh; ``raw["lmax_used"]``
            says what it chose. When that Lmax is many times the point spacing
            the result's ``warnings`` say so (bridged triangles bias G(theta),
            usually upward in LAD): then set a number nearer the spacing
            (:meth:`check_spacing`). A number is a fixed cutoff. With more
            than 6 million returns inside the grid the backend does the same
            steps itself, without sending the mesh here, and the spacing
            check is left to you.
        max_aspect_ratio : float
            Thinnest triangle kept. Higher keeps more slivers.
        min_voxel_hits : int, optional
            Hits a voxel needs to be solved; ``None`` = 5, the app's default (the
            result then carries a warning saying so).
        element_width : float
            Vegetation element width (m) for the sampling uncertainty:
            ~0.05 broadleaf, ~0.002 conifer; <= 0 drops that term.
        gtheta : float, optional
            Mean leaf projection coefficient G(theta) in (0, 1] (0.5 =
            spherical). Always used for moving-platform scans, and for static
            scans when ``gtheta_override=True``.
        gtheta_override : bool
            Static scans skip the triangulation and use ``gtheta``.
        gtheta_spec : mapping, optional
            Wins over ``gtheta``: ``{"spatial": "constant", "spec": {"kind":
            "dewit", "dewit": "spherical"}}``, or ``"spatial": "profile"`` with
            ``"profile": [spec per z-level]``. ``kind`` is ``constant``
            (``value``), ``dewit`` or ``beta`` (``beta_mu``, ``beta_nu``).
            A distribution's G is resolved per voxel, from the beams crossing
            it weighted by their path there; cells carry it as ``gtheta``.
        gtheta_estimator : {"liad", "own_beam"}, optional
            How a triangulated G(theta) is read off the mesh. ``None`` = the
            backend default, ``"liad"``: each voxel's leaf inclination
            distribution (gap-bridging triangles dropped) turned into G for the
            beams that reach it. ``"own_beam"`` is the older per-beam average,
            which reads high (the mesh keeps mostly leaves seen face on). Both
            read high for flat-leaved canopies scanned only from the side. Cells
            then carry ``gtheta_mesh_triangles`` and ``raw["gtheta_estimate"]``
            the per-layer summary. Ignored when G(theta) is supplied.
        occlusion_threshold_m : float, optional
            Total probed path length (m) below which a voxel is flagged
            ``under_sampled``; ``None`` = 100 x the mean voxel side.
        fill_occluded : bool
            Estimate occluded voxels by kriging (flagged ``lad_filled``, never
            added to the total leaf area).
        wood_split : mapping, optional
            Which column splits leaf from wood. ``None`` (default) uses
            ``wood_class`` when the cloud has it; ``{"slug": None}`` turns the
            split off; ``{"slug": "col", "wood_values": [...], "leaf_values":
            [...]}`` uses another column.
        terrain_follow : bool
            Shift each voxel column to ride the ground surface; needs ``dem``.
        safety_fraction : float
            Clearance between the ground and the lowest voxel, as a fraction of
            one voxel's height.
        dem : DEM, optional
            A :meth:`Cloud.dem` result (``surface="dtm"``) for ``terrain_follow``
            or ``multireturn_correction``.
        mesh : LeafMesh, optional
            Reuse this triangulation (from :meth:`leaf_triangulate`, built on
            these scans) instead of triangulating again, filtered at ``lmax``
            (``"auto"`` = its estimate) and ``max_aspect_ratio``: the app's
            "reuse an existing triangulation". Static scans only.
        multireturn_correction : bool
            Correct the multi-return bias: equal weighting reads LAD high wherever
            sky lies behind the canopy (the escaped energy leaves no echo).
            First-return LAD is divided by a footprint factor kappa that the scan
            itself measures on pulses whose ray, past the grid, meets the ground
            in ``dem``. Needs static multi-return scans with misses and ``dem``
            (any DTM covering the area behind the canopy; ``terrain_follow`` not
            required). It is gathered in the same pass over the beams; the call
            takes about 1.4 times as long. ``lad`` and
            ``total_leaf_area`` stay uncorrected; the result adds
            :attr:`~phytograph.results.LADResult.lad_corrected` and
            :attr:`~phytograph.results.LADResult.correction` (kappa, its interval,
            diagnostics, totals over the voxels both resolve), or a ``reason``
            when it refuses, e.g. no ground-backed voxels, or a leaf/wood split
            (pass ``wood_split={"slug": None}`` to correct the plant area as a
            whole). It targets the
            zero-footprint (single-ray) estimate: about -8/+6% on totals and
            +-15% per height layer in simulation, the upper crown reading high.
        """
        from .results import LADResult
        if terrain_follow and dem is None:
            raise ValueError("lad(terrain_follow=True) needs dem=cloud.dem(surface='dtm')")
        if multireturn_correction and dem is None:
            raise ValueError("lad(multireturn_correction=True) needs dem=cloud.dem(surface='dtm'): "
                             "the ground that ground-backed pulses meet")
        if dem is not None and not (terrain_follow or multireturn_correction):
            raise ValueError("lad(dem=...) is used only with terrain_follow=True or "
                             "multireturn_correction=True")
        import numpy as np
        shift = self._lad_frame(scans)
        if isinstance(lmax, str) and lmax != "auto":
            raise ValueError(f"lmax must be a number of meters or 'auto', not {lmax!r}")
        auto = isinstance(lmax, str)
        entries, grid_body = [s._entry(shift) for s in scans], grid._body(shift)
        inside = False
        if mesh is None and auto:
            # Past this size the backend builds the mesh inside the run, as the app does.
            inside = self._transport.post_json(
                "/api/lad/mesh-size", {"scans": entries, "grid": grid_body})["too_large"]
            if not inside:
                mesh = self.leaf_triangulate(scans, grid)
        buffers = None
        spacing: Dict[str, Any] = {}
        if mesh is not None:
            if any(s.trajectory is not None for s in scans):
                raise ValueError("lad(mesh=...) reuses a static triangulation; a moving scan "
                                 "uses gtheta instead")
            mesh = mesh.filtered(lmax, max_aspect_ratio)
            lmax = float(mesh.raw["filter"]["lmax"])
            buffers = mesh._reuse_buffers(scans, shift)
            if auto:
                # The check the app shows beside its estimate: an Lmax many times
                # the point spacing bridges separate leaves and biases G(theta).
                spacing = self.check_spacing(scans, grid, lmax=lmax)
        body: Dict[str, Any] = {"scans": entries, "grid": grid_body}
        if inside:
            body["new_triangulation"] = {"max_aspect_ratio": max_aspect_ratio}
        body.update({k: v for k, v in dict(
            lmax=None if inside else lmax, max_aspect_ratio=max_aspect_ratio, min_voxel_hits=min_voxel_hits,
            element_width=element_width, gtheta=gtheta, gtheta_override=gtheta_override,
            gtheta_spec=None if gtheta_spec is None else dict(gtheta_spec),
            gtheta_estimator=gtheta_estimator,
            occlusion_threshold_m=occlusion_threshold_m, fill_occluded=fill_occluded,
            wood_split=None if wood_split is None else dict(wood_split),
            terrain_follow=terrain_follow, safety_fraction=safety_fraction,
            multireturn_correction=multireturn_correction).items()
            if v is not None})
        if dem is not None:
            nodata = -9999.0   # JSON carries no NaN; DemRaster's void sentinel
            # A DEM result is in world coordinates; the terrain follow compares it
            # with the scans' stored positions.
            z = np.asarray(dem.z, dtype=np.float64) - shift[2]
            origin = np.asarray(dem.origin[:2], dtype=np.float64) - shift[:2]
            body["dem"] = {"grid_z": np.where(np.isfinite(z), z, nodata).ravel().tolist(),
                           "nx": int(z.shape[1]), "ny": int(z.shape[0]),
                           "cell": float(dem.cell_size),
                           "origin": [float(v) for v in origin], "nodata": nodata}
        res = self._transport.post_stream("/api/lad/compute", body, buffers)
        if not isinstance(res, dict) or not res.get("success"):
            err = res.get("error") if isinstance(res, dict) else res
            raise PhytographError(f"LAD failed: {err}", detail=res)
        out = LADResult._from(res, shift)
        out._backend = self
        out.crs_epsg = scans[0].cloud.info(refresh=False).get("crs_epsg") if scans else None
        if spacing.get("likely_bridging") and spacing.get("message"):
            out.warnings.append(spacing["message"])
            from .advisories import BackendWarning, warn
            warn(BackendWarning, spacing["message"], "lad")
        out.raw["lmax_used"] = res["new_triangulation"]["lmax"] if inside else lmax
        return out

    @staticmethod
    def _lad_frame(scans: Sequence[Scan]) -> "np.ndarray":
        """The one ``world_shift`` every scan shares. The backend inverts each
        scan's STORED positions (world_shift subtracted) against one origin
        frame and one grid, so scans stored under different shifts would put
        their beams in different places."""
        import numpy as np
        if not scans:
            raise ValueError("lad() needs at least one Scan")
        shifts = [np.asarray(s.cloud.world_shift, dtype=np.float64) for s in scans]
        for s, sh in zip(scans[1:], shifts[1:]):
            if not np.array_equal(sh, shifts[0]):
                raise ValueError(
                    f"lad(): the scans were imported with different world_shift values "
                    f"({shifts[0].tolist()} and {sh.tolist()} on {s.cloud.name!r}). "
                    f"Open them with the same world_shift (or none) to invert them together.")
        return shifts[0]

    def merge(self, clouds: Sequence["Cloud"], *, include_misses: bool = True,
              name: Optional[str] = None) -> "Cloud":
        """Stitch: one NEW cloud of the surviving points of every cloud given
        (two or more), as the app's Stitch does. The inputs are unchanged.
        Clouds stored under different shifts are reconciled; scalar columns are
        unioned (a column some inputs lack is 0 there; normals and
        ``height_above_ground`` are left out instead). Trees and leaflets of
        clouds that were segmented separately are renumbered so they stay apart.
        Both raise a warning. Register the clouds first: they are concatenated in
        world coordinates as they stand.

        include_misses : bool
            Keep the sky/miss points, which LAD needs. Stitched clouds are
            usually for one canopy model; leave it on unless the output is only
            for geometry."""
        from .cloud import Cloud
        ids = [c.session_id for c in clouds]
        if len(ids) < 2 or len(set(ids)) != len(ids):
            raise ValueError("merge() needs two or more different clouds")
        res = self._transport.post_stream("/api/cloud/session/merge", {
            "session_ids": ids, "include_misses": bool(include_misses)})
        merged = (res or {}).get("merged") if isinstance(res, dict) else None
        if not merged:
            raise PhytographError(f"merge failed: {res}", detail=res)
        return Cloud(self, merged["session_id"], info=merged,
                     name=name or "+".join(c.name for c in clouds))

    @checked_tool()
    def register_scans(self, clouds: Sequence["Cloud"], *, reference: int = 0,
                       apply: bool = True, scene_type: str = "agriculture",
                       scene_type_confirmed: bool = False, select_variant: bool = True,
                       refine_icp: bool = True, max_points_per_scan: int = 300000,
                       density_filter: bool = False, refine_method: str = "points",
                       complete_graph: bool = False) -> "MultiRegistration":
        """Register several scans together, validated by loop closure: the
        app's Auto-Register on three or more clouds. Prefer it to chained
        :meth:`Cloud.register_to` calls whenever three or more scans overlap:
        on a repetitive planting a row-shifted pose fits as well as the right
        one pairwise, and only a closed loop exposes it.

        Parameters
        ----------
        reference : int
            Index of the cloud the others are registered onto; it does not move.
        apply : bool
            Move every placed cloud by its matrix. Unplaced ones never move.
        scene_type : {"agriculture", "natural", "urban"}
            Scene kind, as in :meth:`Cloud.register_to`.
        scene_type_confirmed : bool
            Keep ``scene_type`` even when the geometry disagrees.
        select_variant : bool
            Try several coarse settings and keep the one whose loops close.
            Off is faster but cannot recover when the default setting is wrong
            for the scene.
        refine_icp : bool
            Polish each coarse pose with ICP.
        max_points_per_scan : int
            Working points per scan (memory grows linearly with it).
        density_filter : bool
            Drop sparse voxels (sky scatter) first. Helps a scene whose scatter
            sets the extent; hurts one that registers on sparse far structure.
        refine_method : {"points", "planes"}
            Point-to-plane ICP over the clouds, or plane-to-plane over patches.
        complete_graph : bool
            Register every pair rather than a star plus a closing ring
            (quadratic in the number of scans).
        """
        from .results import MultiRegistration
        import numpy as np
        clouds = list(clouds)
        if len(clouds) < 2:
            raise ValueError("register_scans() needs two or more clouds")
        if not 0 <= reference < len(clouds):
            raise ValueError(f"reference must index the clouds (0..{len(clouds) - 1})")
        res = self._transport.post_stream("/api/multi/register", {
            "scans": [c._source() for c in clouds], "reference": int(reference),
            "scene_type": scene_type, "scene_type_confirmed": bool(scene_type_confirmed),
            "select_variant": bool(select_variant), "refine_icp": bool(refine_icp),
            "max_points_per_scan": int(max_points_per_scan),
            "density_filter": bool(density_filter), "refine_method": refine_method,
            "complete_graph": bool(complete_graph)})
        if not isinstance(res, dict) or not res.get("success"):
            err = res.get("error") if isinstance(res, dict) else res
            raise PhytographError(f"register_scans failed: {err}", detail=res)
        mats = {int(k): np.asarray(v, dtype=np.float64).reshape(4, 4)
                for k, v in (res.get("transformation_matrices") or {}).items()}
        if apply:
            for i, m in mats.items():
                if i != reference and not np.allclose(m, np.eye(4)):
                    clouds[i].transform(m)
        return MultiRegistration(
            matrices=mats, reference=int(res.get("reference", reference)),
            unresolved=[int(i) for i in res.get("unresolved_scans") or []],
            validated=bool(res.get("validated")), loops=list(res.get("loops") or []),
            suspect_pairs=[list(p) for p in res.get("suspect_pairs") or []], raw=res)

    def stats(self, clouds: Sequence["Cloud"], column: str, *,
              bins: Optional[int] = None) -> Dict[str, Any]:
        """One scalar column's statistics pooled over several clouds (one
        distribution over all of them, as the app's Scalar Fields panel shows
        for a multi-selection): count, min, max, mean, std, median,
        percentiles and a histogram, over live real returns only (no sky/miss
        points). Coordinates (``x``, ``y``, ``z``) cannot be pooled; ``intensity``
        is in 0-1, as everywhere in this API."""
        from .cloud import Cloud, rescale_stats
        res = self._transport.post_json("/api/cloud/scalar_fields/stats", {
            "session_ids": [c.session_id for c in clouds], "slug": column,
            **({} if bins is None else {"bins": int(bins)})})
        st = dict(res.get("stats") or {}) if isinstance(res, dict) else {}
        return rescale_stats(st, scale=1.0 / Cloud._INTENSITY_SCALE) if column == "intensity" else st

    def _helios_request(self, scans: Sequence[Scan], grid: Optional[Grid]) -> Dict[str, Any]:
        """``buildHeliosTriangulationRequest``: world origins and grid, wide
        open (every candidate triangle comes back), vertices relative to the
        clouds' stored frame (``frame_origin``)."""
        shift = self._lad_frame(scans)
        entries = []
        for s in scans:
            e = s._entry((0.0, 0.0, 0.0))
            e.pop("trajectory", None)
            entries.append(e)
        body: Dict[str, Any] = {"scans": entries, "lmax": 1.0e9, "max_aspect_ratio": 1.0e9,
                                "theta_min": 30.0, "theta_max": 130.0, "phi_min": 0.0,
                                "phi_max": 360.0, "frame_origin": [float(v) for v in shift]}
        if grid is not None:
            # A ground-snapped grid crops to the flat envelope of its displaced
            # columns, and the triangles are binned into the real voxels.
            body["grid"] = grid._envelope()._body((0.0, 0.0, 0.0))
            if grid.snapped:
                body["bin_grid"] = grid._body((0.0, 0.0, 0.0))
        return body

    def snap_grid(self, grid: Grid, dem: DEM, *, safety_fraction: float = 0.1) -> Grid:
        """``grid`` with each voxel column raised or lowered to ride the ground
        of ``dem`` (a ``surface="dtm"`` result), as the app's Snap to ground
        does; columns outside the DEM are dropped (``kept_columns``). LAD then
        inverts the displaced voxels, and the profile reads heights above the
        ground. ``safety_fraction`` keeps the lowest voxel that fraction of a
        voxel above the ground."""
        import numpy as np
        from .results import Grid
        nodata = -9999.0
        z = np.asarray(dem.z, dtype=np.float64)
        res = self._transport.post_json("/api/lad/snap-grid", {
            "grid": grid._body((0.0, 0.0, 0.0)), "safety_fraction": float(safety_fraction),
            "dem": {"grid_z": np.where(np.isfinite(z), z, nodata).ravel().tolist(),
                    "nx": int(z.shape[1]), "ny": int(z.shape[0]), "cell": float(dem.cell_size),
                    "origin": [float(v) for v in dem.origin[:2]], "nodata": nodata}})
        return Grid(center=list(grid.center), size=list(grid.size), n=tuple(grid.n),
                    rotation=grid.rotation, column_offsets=list(res["column_offsets"]),
                    kept_columns=list(res["kept_columns"]))

    def leaf_triangulate(self, scans: Sequence[Scan], grid: Optional[Grid] = None) -> "LeafMesh":
        """The Helios leaf triangulation the app's Triangulate (Helios) tool and
        LAD run: each scan triangulated in its own angular grid, cropped to
        ``grid`` when given, EVERY candidate triangle returned with the
        backend's Lmax estimate (``mesh.estimate``). Filter it with
        :meth:`LeafMesh.filtered` and pass it to :meth:`lad` as ``mesh=``.
        Static scans only."""
        from .results import LeafMesh
        import numpy as np
        if any(s.trajectory is not None for s in scans):
            raise ValueError("leaf_triangulate needs static scans; a moving scan has no "
                             "angular grid to triangulate in")
        shift = self._lad_frame(scans)
        meta, bufs = self._transport.post_stream("/api/triangulate/helios",
                                                 self._helios_request(scans, grid))
        if not meta.get("success"):
            raise PhytographError(f"leaf triangulation failed: {meta.get('error')}", detail=meta)
        origin = np.asarray(meta.get("vertex_origin") or [0.0, 0.0, 0.0], dtype=np.float64)
        v = bufs["vertices"].reshape(-1, 3).astype(np.float64) + origin
        return LeafMesh(vertices=v, faces=bufs["triangles"].reshape(-1, 3).astype(np.int64),
                        raw=meta, triangle_scan_ids=bufs["triangle_scan_ids"].astype(np.int64),
                        triangle_cell_ids=bufs["triangle_cell_ids"].astype(np.int64),
                        estimate=dict(meta.get("estimate") or {}),
                        cap_lmax=meta.get("cap_lmax"), cap_aspect=meta.get("cap_aspect"),
                        source_sessions=[s.cloud.session_id for s in scans],
                        world_shift=shift, grid=None if grid is None else grid._envelope(),
                        scan_origins=np.asarray([s.origin for s in scans], dtype=np.float64))

    def check_spacing(self, scans: Sequence[Scan], grid: Optional[Grid] = None, *,
                      lmax: float = 0.1) -> Dict[str, Any]:
        """Is ``lmax`` likely to bridge separate leaves? Compares it with the
        median nearest-neighbor spacing of the points inside ``grid`` (sky/miss
        points excluded): ``ratio`` = lmax / spacing, ``likely_bridging`` when
        it is large (around 3x or more). The check the app runs beside its
        Lmax estimate."""
        body = self._helios_request(scans, grid)
        body["lmax"] = float(lmax)
        res = self._transport.post_json("/api/triangulate/check-spacing", body)
        return dict(res) if isinstance(res, dict) else {}

    def read_trajectory(self, path: PathLike, *, smrmsg: Optional[PathLike] = None,
                        max_poses: int = 3000) -> "Trajectory":
        """A moving platform's trajectory, as the app's Import trajectory reads
        one: an SBET file (``.sbet`` / ``.out``, Applanix/POSPac), projected to
        UTM meters and decimated to at most ``max_poses`` poses, with
        ``smrmsg`` its accuracy companion for a quality warning
        (``raw["warnings"]``); or a text trajectory (``.csv``, ``.txt``,
        ``.tsv``, ``.traj``; see :meth:`Trajectory.from_text`). Attach the
        result to a :class:`Scan` as ``trajectory=``."""
        from .results import Trajectory
        p = Path(path).expanduser().resolve()
        if p.suffix.lower() in (".csv", ".txt", ".tsv", ".traj"):
            return Trajectory.from_text(p.read_text(encoding="utf-8", errors="replace"))
        body: Dict[str, Any] = {"path": str(p), "target_poses": int(max_poses)}
        if smrmsg is not None:
            body["smrmsg_path"] = str(Path(smrmsg).expanduser().resolve())
        res = self._transport.post_json("/api/trajectory/parse", body)
        if not isinstance(res, dict) or not res.get("poses"):
            raise PhytographError(f"trajectory {p} has no poses: {res}", detail=res)
        return Trajectory._from_wire(res)

    def export_scans(self, scans: Sequence[Scan], folder: PathLike, *,
                     format: str = "xyz", base_name: Optional[str] = None,
                     base_position: str = "prefix", write_xml: bool = False,
                     include_misses: bool = True, labels: Optional[Sequence[str]] = None,
                     overwrite: bool = True) -> List[Path]:
        """The app's scan export (File -> Export, scans): one file per scan in
        ``folder``, and with ``write_xml`` a Helios scan XML that records each
        scanner's position, angular grid and beam (``xyz`` data then, which
        PyHelios ``loadXML`` reads back). ``format`` for data-only files:
        ``las``, ``laz``, ``ply``, ``xyz``, ``csv``, ``txt``, ``obj``, ``asc``,
        ``pts``, ``pcd``, ``e57`` (scanner pose kept) or ``ptx`` (needs the
        scan's grid). Files are named ``<base>_<label>`` (``base_position``
        ``"suffix"``: ``<label>_<base>``); ``labels`` defaults to the clouds'
        names. ``include_misses`` writes the sky/miss points with an
        ``is_miss`` column. Files are written in world coordinates, and only
        once every scan has been exported. ``overwrite=False`` raises instead of
        replacing files of the same names. Returns the files written."""
        import numpy as np
        dest = Path(folder).expanduser().resolve()
        dest.mkdir(parents=True, exist_ok=True)
        entries = []
        for i, s in enumerate(scans):
            sh = s.cloud.world_shift
            e = {"label": (labels[i] if labels else s.cloud.name),
                 "origin": [float(v) for v in (np.asarray(s.origin, dtype=float) - sh)],
                 "scan_pattern": "raster", "n_theta": s.n_theta, "n_phi": s.n_phi,
                 "theta_min": float(s.theta[0]), "theta_max": float(s.theta[1]),
                 "phi_min": float(s.phi[0]), "phi_max": float(s.phi[1]),
                 "beam_exit_diameter": s.beam_exit_diameter, "beam_divergence": s.beam_divergence,
                 "scan_azimuth_offset": s.azimuth_offset_deg, "return_mode": s.return_type,
                 "session_id": s.cloud.session_id}
            entries.append({k: v for k, v in e.items() if v is not None})
        res = self._transport.post_stream("/api/scan/export-xml", {
            "scans": entries, "base_name": base_name, "base_position": base_position,
            "include_misses": bool(include_misses), "write_xml": bool(write_xml),
            "data_format": format, "dest_dir": str(dest), "overwrite": bool(overwrite)})
        if not isinstance(res, dict) or not res.get("success"):
            err = res.get("error") if isinstance(res, dict) else res
            raise PhytographError(f"scan export failed: {err}", detail=res)
        return [dest / f["name"] for f in res.get("files") or []]

    def open_mesh(self, path: PathLike, *, up: str = "Z", forward: str = "Y") -> "Mesh":
        """Import a mesh (OBJ with its MTL and textures, PLY with faces, or
        STL), as File -> Import -> Mesh does, with its materials. ``up`` and
        ``forward`` name the file's axes (``"X"``, ``"-Y"``, ...; Blender's
        convention) and rotate it onto Phytograph's +Z up / +Y forward, as the
        app's Up/Forward choice does. Coordinates come back as the file has
        them (meters)."""
        from .results import Mesh
        p = Path(path).expanduser().resolve()
        if p.suffix.lower() == ".stl":
            mesh = _read_stl(p)        # the app parses STL itself too
        else:
            meta, bufs = self._transport.post_stream("/api/mesh/import", {"path": str(p)})
            if not meta.get("success", True):
                raise PhytographError(f"mesh import of {p} failed: {meta.get('error')}",
                                      detail=meta)
            mesh = Mesh._from_textured_json({**meta, **bufs})
        rot = _mesh_axes_rotation(up, forward)
        return mesh if rot is None else mesh.transformed(rot)

    def register_mesh(self, mesh: "Mesh", target: Union["Cloud", "Mesh"], *,
                      max_correspondence_distance: Optional[float] = None,
                      max_iterations: int = 100, rmse_threshold: float = 1e-6) -> Registration:
        """Align ``mesh`` onto ``target`` (a cloud, which stays fixed: the app's
        Align Mesh to Cloud; or another mesh: Align Mesh to Mesh) by ICP, after
        moving its center onto the target's. Returns the 4x4 world matrix;
        ``mesh.transformed(reg.matrix)`` is the aligned mesh. Judge it by
        ``rmse`` against the mesh's size, not ``fitness``."""
        import numpy as np
        from .cloud import Cloud
        from .results import Registration
        buffers = [("source_vertices" if not isinstance(target, Cloud) else "mesh_vertices",
                    np.asarray(mesh.vertices, dtype=np.float64).ravel()),
                   ("source_indices" if not isinstance(target, Cloud) else "mesh_indices",
                    np.asarray(mesh.faces, dtype=np.uint32).ravel())]
        params = {"max_correspondence_distance": max_correspondence_distance,
                  "max_iterations": int(max_iterations), "rmse_threshold": float(rmse_threshold)}
        if isinstance(target, Cloud):
            res = self._transport.post_stream("/api/c2m/icp-register", {
                "source": target._source(), "mesh_vertex_origin": [0.0, 0.0, 0.0],
                **params}, buffers)
        else:
            buffers += [("target_vertices", np.asarray(target.vertices, dtype=np.float64).ravel()),
                        ("target_indices", np.asarray(target.faces, dtype=np.uint32).ravel())]
            res = self._transport.post_stream("/api/m2m/icp-register", params, buffers)
        if not isinstance(res, dict) or not res.get("success"):
            err = res.get("error") if isinstance(res, dict) else res
            raise PhytographError(f"mesh registration failed: {err}", detail=res)
        return Registration(matrix=np.asarray(res["transformation_matrix"], dtype=np.float64)
                            .reshape(4, 4), fitness=res.get("fitness"), rmse=res.get("rmse"),
                            warning=res.get("quality_warning"), raw=res)

    def ml_models(self, task: Optional[str] = None) -> List[Dict[str, Any]]:
        """The installed ML models (bundled and imported), each with its ``id``
        (what ``segment_wood(model_id=...)`` and ``segment_organs(model_id=...)``
        take), ``task`` and ``is_default``; ``task`` limits the list (e.g.
        ``"wood"``)."""
        params = {} if task is None else {"task": task}
        return list(self._transport.get_json("/api/ml/models", **params).get("models") or [])

    def ml_device(self) -> Dict[str, Any]:
        """Which device ML inference uses (``device``: ``cuda``, ``mps`` or
        ``cpu``) and its name."""
        return dict(self._transport.get_json("/api/ml/device"))

    def import_ml_model(self, path: PathLike) -> Dict[str, Any]:
        """Install a model package (a directory with ``model.json`` and
        ``weights.pt``, or its ``model.json``). The weights are checked
        against the declared architecture first, so a broken package is
        refused here rather than at first use."""
        p = Path(path).expanduser().resolve()
        return dict(self._transport.post_json("/api/ml/models/import", {"path": str(p)}))

    def delete_ml_model(self, model_id: str) -> None:
        """Remove an imported model (built-in models cannot be removed)."""
        self._transport.delete(f"/api/ml/models/{model_id}")

    def open_qsm(self, path: PathLike) -> "QSM":
        """Read a QSM back from a cylinder CSV: the file the app's File → Export
        QSM (CSV) and :meth:`QSM.to_treeqsm_csv` write, or one from another
        SimpleForest/TreeQSM-family tool (rTwig, aRchi). Gives the same
        cylinders and shoots that were exported; the metrics are not stored in
        the file and are recomputed, identically. Coordinates are as the file
        has them (world, meters)."""
        from .results import QSM
        p = Path(path).expanduser().resolve()
        res = self._transport.post_json("/api/qsm/import", {"path": str(p)})
        if not isinstance(res, dict) or not res.get("success"):
            err = res.get("error") if isinstance(res, dict) else res
            raise PhytographError(f"QSM import of {p} failed: {err}", detail=res)
        return QSM._from(res, backend=self)

    def leaf_textures(self) -> List[str]:
        """The built-in leaf images :meth:`QSM.add_leaves` accepts as
        ``builtin_texture_name``."""
        return list(self._transport.get_json("/api/qsm/leaf-textures").get("textures") or [])

    def bark_textures(self) -> List[str]:
        """The built-in bark images (the five the Helios plant library ships),
        for :meth:`QSM.to_obj`'s textured bark."""
        return list(self._transport.get_json("/api/qsm/bark-textures").get("textures") or [])

    def cloud(self, session_id: str) -> "Cloud":
        """A handle on an existing session (e.g. one the app created)."""
        from .cloud import Cloud
        return Cloud(self, session_id)


def _mesh_axes_rotation(up: str, forward: str):
    """``meshAxesRotationMatrix``: rows (forward x up, forward, up); ``None``
    for Phytograph's own +Z up / +Y forward."""
    import numpy as np
    axes = ("X", "Y", "Z", "-X", "-Y", "-Z")
    if up not in axes or forward not in axes:
        raise ValueError(f"up and forward must be one of {axes}")
    if up[-1] == forward[-1]:
        raise ValueError(f"forward ({forward}) must differ from up ({up})")
    if (up, forward) == ("Z", "Y"):
        return None

    def vec(a: str):
        v = np.zeros(3)
        v["XYZ".index(a[-1])] = -1.0 if a.startswith("-") else 1.0
        return v

    u, f = vec(up), vec(forward)
    m = np.eye(4)
    m[0, :3], m[1, :3], m[2, :3] = np.cross(f, u), f, u
    return m


def _read_stl(path: Path) -> "Mesh":
    """An STL (binary or ASCII) as a Mesh, vertices shared where they coincide."""
    import struct
    import numpy as np
    from .results import Mesh
    data = path.read_bytes()
    tris = None
    if len(data) >= 84:
        n = struct.unpack_from("<I", data, 80)[0]
        if 84 + 50 * n == len(data):
            rec = np.frombuffer(data, dtype=np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)),
                                                      ("a", "<u2")]), count=n, offset=84)
            tris = rec["v"].astype(np.float64)
    if tris is None:
        import re
        nums = re.findall(rb"vertex\s+(\S+)\s+(\S+)\s+(\S+)", data)
        if not nums or len(nums) % 3:
            raise PhytographError(f"{path.name} is not a readable STL")
        tris = np.asarray(nums, dtype=np.float64).reshape(-1, 3, 3)
    verts, inv = np.unique(tris.reshape(-1, 3), axis=0, return_inverse=True)
    return Mesh(vertices=verts, faces=inv.reshape(-1, 3).astype(np.int64), raw={"filename": path.name})


def _is_auto(v: Any) -> bool:
    return isinstance(v, str) and v == "auto"


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _progress_printer() -> ProgressFn:
    try:
        from tqdm import tqdm  # type: ignore
    except ImportError:
        last = {"msg": None}

        def _print(frac: Optional[float], msg: str) -> None:
            if msg and msg != last["msg"]:
                pct = f"{frac * 100:5.1f}% " if frac is not None else ""
                print(f"  {pct}{msg}", file=sys.stderr)
                last["msg"] = msg
        return _print

    bar = {"b": None}

    def _tqdm(frac: Optional[float], msg: str) -> None:
        if bar["b"] is None or (frac is not None and frac < bar["b"].n / 1000 - 1e-9):
            if bar["b"] is not None:
                bar["b"].close()
            bar["b"] = tqdm(total=1000, leave=False)
        b = bar["b"]
        if frac is not None:
            b.update(max(0, int(frac * 1000) - b.n))
        if msg:
            b.set_description_str(msg)
    return _tqdm

