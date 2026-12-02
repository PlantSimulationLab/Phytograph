"""Read point clouds saved with PyTorch's ``torch.save`` (``.pth``) WITHOUT torch.

Point-cloud deep-learning pipelines (Pointcept / Point Transformer and the
datasets prepared for them) store one scene per ``.pth`` file: a dict of
per-point tensors such as ``coord`` (N,3), ``color`` (N,3), ``normal`` (N,3)
and integer label vectors (``segment``, ``instance``, ...).

Two constraints shape this module:

* **torch cannot be imported here.** The backend process holds libhelios, and
  torch's OpenMP runtime cannot share a process with it on macOS (see the
  Testing section of CLAUDE.md). So the archive is decoded by hand.
* **A ``.pth`` is a pickle, and unpickling executes code.** ``torch.load`` on
  an untrusted file is arbitrary code execution. `_RestrictedUnpickler` resolves
  only the handful of globals a tensor dict needs and returns inert stand-ins
  for them; any other global (``os.system``, ``builtins.eval``, a model class)
  raises `PthError` before anything is called.

The on-disk format (torch >= 1.6, the default since 2020) is a ZIP archive::

    <prefix>/data.pkl        pickle of the saved object (tensors are persistent ids)
    <prefix>/byteorder       "little" | "big" (absent in older files: little)
    <prefix>/data/<key>      one raw storage per key, normally ZIP_STORED

``<prefix>`` is the file's name at SAVE time, not its current name, so members
are found by suffix. The legacy (pre-1.6) non-zip format is refused with a
message that says how to re-save it.

Parsing ``data.pkl`` reads only the pickle (a few hundred bytes for a scene
dict); storage bytes are read on demand by `read_tensor`.
"""

from __future__ import annotations

import collections
import pickle
import zipfile
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

import numpy as np


class PthError(ValueError):
    """The file is not a readable point-cloud ``.pth``; the message says why."""


# Legacy typed-storage class names torch.save writes into persistent ids, and the
# element type of each (byte order applied separately). Every torch release that
# writes the zip format still names storages this way.
_STORAGE_DTYPES: Dict[str, str] = {
    "DoubleStorage": "f8",
    "FloatStorage": "f4",
    "HalfStorage": "f2",
    "LongStorage": "i8",
    "IntStorage": "i4",
    "ShortStorage": "i2",
    "CharStorage": "i1",
    "ByteStorage": "u1",
    "BoolStorage": "b1",
}
# BFloat16 has no numpy dtype; widened to float32 on read (bit-exact: bfloat16 is
# the top half of a float32).
_BFLOAT16 = "BFloat16Storage"


@dataclass(frozen=True)
class _StorageType:
    name: str


@dataclass(frozen=True)
class StorageRef:
    key: str          # member name under <prefix>/data/
    dtype: str        # numpy kind+size ("f4", "i8", ...) or "bf16"
    numel: int


@dataclass(frozen=True)
class TensorRef:
    """A tensor in the archive, not yet read: where its bytes are and its view."""
    storage: StorageRef
    offset: int                 # in ELEMENTS
    shape: Tuple[int, ...]
    stride: Tuple[int, ...]     # in ELEMENTS

    @property
    def dtype(self) -> np.dtype:
        return np.dtype("f4") if self.storage.dtype == "bf16" else np.dtype(self.storage.dtype)


def _rebuild_tensor_v2(storage, storage_offset, size, stride, *_rest):
    if not isinstance(storage, StorageRef):
        raise PthError("malformed tensor record in data.pkl")
    try:
        offset = int(storage_offset)
        shape = tuple(int(s) for s in size)
        strides = tuple(int(s) for s in stride)
    except (TypeError, ValueError):
        raise PthError("malformed tensor record in data.pkl") from None
    # `read_tensor` views raw bytes with as_strided, which does no bounds
    # checking of its own: a negative offset/stride or a rank mismatch would read
    # outside the buffer. torch never writes those, so refuse them outright.
    if offset < 0 or any(s < 0 for s in shape) or any(s < 0 for s in strides) \
            or len(shape) != len(strides) or storage.numel < 0:
        raise PthError("malformed tensor record in data.pkl (negative or mismatched view)")
    return TensorRef(storage, offset, shape, strides)


# numpy arrays pickled INTO data.pkl (torch.save of a dict of np.ndarray, which
# some Pointcept-style preprocessing scripts do). These constructors only build
# arrays and dtypes from bytes; an object-dtype payload can only contain objects
# that themselves passed `find_class`.
def _latin1_encode(obj, encoding="utf-8", *_rest):
    if not isinstance(obj, str) or str(encoding).lower().replace("-", "") not in ("latin1", "utf8"):
        raise PthError("refusing _codecs.encode with anything but a latin-1/utf-8 string")
    return obj.encode(encoding)


_NUMPY_GLOBALS: Optional[Dict[Tuple[str, str], Any]] = None


def _numpy_globals() -> Dict[Tuple[str, str], Any]:
    global _NUMPY_GLOBALS
    if _NUMPY_GLOBALS is not None:
        return _NUMPY_GLOBALS
    try:
        from numpy._core import multiarray as _ma  # numpy >= 2
    except ImportError:  # numpy 1.x
        from numpy.core import multiarray as _ma
    allowed = {
        ("numpy", "ndarray"): np.ndarray,
        ("numpy", "dtype"): np.dtype,
        # Protocol-2 pickles spell a bytes payload as _codecs.encode(str, 'latin1').
        ("_codecs", "encode"): _latin1_encode,
    }
    for mod in ("numpy.core.multiarray", "numpy._core.multiarray"):
        allowed[(mod, "_reconstruct")] = _ma._reconstruct
        allowed[(mod, "scalar")] = _ma.scalar
    _NUMPY_GLOBALS = allowed
    return allowed


class _RestrictedUnpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str):  # noqa: D401 - pickle API
        if module == "torch._utils" and name == "_rebuild_tensor_v2":
            return _rebuild_tensor_v2
        if module == "torch" and (name in _STORAGE_DTYPES or name == _BFLOAT16):
            return _StorageType(name)
        if module == "collections" and name == "OrderedDict":
            return collections.OrderedDict
        fn = _numpy_globals().get((module, name))
        if fn is not None:
            return fn
        raise PthError(
            f"refusing to load {module}.{name} from the pickle: only tensors, "
            "numpy arrays and plain containers are read from a .pth (it is not "
            "executed). Is this a model checkpoint rather than a point cloud?")

    def persistent_load(self, pid):
        # ('storage', <StorageType>, key, location, numel)
        if not (isinstance(pid, tuple) and len(pid) >= 5 and pid[0] == "storage"
                and isinstance(pid[1], _StorageType)):
            raise PthError(f"unsupported persistent record in data.pkl: {pid!r:.80}")
        st = pid[1].name
        dtype = "bf16" if st == _BFLOAT16 else _STORAGE_DTYPES[st]
        return StorageRef(str(pid[2]), dtype, int(pid[4]))


def _member(names, suffix: str) -> Optional[str]:
    hits = [n for n in names if n == suffix or n.endswith("/" + suffix)]
    # The archive's own record is the shallowest one (a member can't be nested
    # deeper by a well-formed writer, but don't let a stray file win).
    return min(hits, key=lambda n: n.count("/")) if hits else None


class PthArchive:
    """An open ``.pth`` archive: the unpickled object plus lazy tensor reads."""

    def __init__(self, path: str):
        self.path = str(path)
        if not zipfile.is_zipfile(self.path):
            with open(self.path, "rb") as f:
                head = f.read(2)
            if head[:1] == b"\x80":
                raise PthError(
                    "this .pth uses PyTorch's legacy (pre-1.6) serialization, which "
                    "Phytograph does not read. Re-save it with a current PyTorch: "
                    "torch.save(torch.load(path), path)")
            raise PthError("not a PyTorch archive (a .pth written by torch.save is a "
                           "zip file). Python's site-packages .pth path files are not "
                           "point clouds.")
        self._zip = zipfile.ZipFile(self.path)
        names = self._zip.namelist()
        pkl = _member(names, "data.pkl")
        if pkl is None:
            raise PthError("zip archive has no data.pkl; not written by torch.save")
        self._prefix = pkl[: -len("data.pkl")]
        bo = _member(names, "byteorder")
        order = self._zip.read(bo).decode("ascii", "replace").strip() if bo else "little"
        self._endian = ">" if order == "big" else "<"
        try:
            self.obj = _RestrictedUnpickler(
                _BytesReader(self._zip.read(pkl)), encoding="latin1").load()
        except PthError:
            raise
        except Exception as e:  # truncated / corrupt pickle
            raise PthError(f"could not parse data.pkl ({e})") from e

    def close(self) -> None:
        self._zip.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _storage_array(self, ref: StorageRef, count: Optional[int] = None) -> np.ndarray:
        name = f"{self._prefix}data/{ref.key}"
        try:
            info = self._zip.getinfo(name)
        except KeyError:
            raise PthError(f"storage {ref.key} is missing from the archive") from None
        if ref.dtype == "bf16":
            item, dt = 2, np.dtype(self._endian + "u2")
        else:
            dt = np.dtype(ref.dtype).newbyteorder(self._endian) if np.dtype(ref.dtype).itemsize > 1 \
                else np.dtype(ref.dtype)
            item = dt.itemsize
        n = ref.numel if count is None else min(ref.numel, count)
        if info.file_size < ref.numel * item:
            raise PthError(f"storage {ref.key} is truncated")
        with self._zip.open(info) as f:
            buf = f.read(n * item)
        arr = np.frombuffer(buf, dtype=dt, count=n)
        if ref.dtype == "bf16":
            arr = (arr.astype(np.uint32) << 16).view(np.float32)
        return arr.astype(arr.dtype.newbyteorder("="), copy=False)

    def read_tensor(self, t: TensorRef, rows: Optional[int] = None) -> np.ndarray:
        """Materialize `t` as a C-contiguous native-endian array. `rows` reads only
        the leading rows (preview); the full storage is read otherwise."""
        shape = t.shape
        if rows is not None and shape:
            shape = (min(shape[0], rows),) + shape[1:]
        if not shape:
            need = t.offset + 1
        elif 0 in shape:
            return np.empty(shape, dtype=t.dtype)
        else:
            need = t.offset + 1 + sum((s - 1) * st for s, st in zip(shape, t.stride))
        base = self._storage_array(t.storage, count=need)
        if base.shape[0] < need:
            raise PthError(f"tensor view runs past its storage ({t.storage.key})")
        item = base.dtype.itemsize
        view = np.lib.stride_tricks.as_strided(
            base[t.offset:], shape=shape, strides=tuple(s * item for s in t.stride),
            writeable=False)
        return np.ascontiguousarray(view)


class _BytesReader:
    """Minimal file-like over bytes (pickle.Unpickler needs read/readline)."""

    def __init__(self, data: bytes):
        import io
        self._b = io.BytesIO(data)
        self.read = self._b.read
        self.readline = self._b.readline


# ---------------------------------------------------------------------------
# Locating the point cloud inside the unpickled object
# ---------------------------------------------------------------------------

# Keys, in priority order, under which point-cloud pipelines store positions.
COORD_KEYS = ("coord", "coords", "xyz", "points", "point", "pos", "positions", "vertices")
COLOR_KEYS = ("color", "colors", "rgb")
NORMAL_KEYS = ("normal", "normals")
INTENSITY_KEYS = ("strength", "intensity", "reflectance")


def _is_array(v) -> bool:
    return isinstance(v, (TensorRef, np.ndarray))


def shape_of(v) -> Tuple[int, ...]:
    return tuple(v.shape)


def dtype_of(v) -> np.dtype:
    return v.dtype if isinstance(v, (TensorRef, np.ndarray)) else np.dtype("O")


def describe(obj) -> str:
    """A short listing of what the archive holds, for error messages."""
    if isinstance(obj, dict):
        parts = []
        for k, v in list(obj.items())[:12]:
            parts.append(f"{k} {list(shape_of(v))}" if _is_array(v) else f"{k} ({type(v).__name__})")
        more = "" if len(obj) <= 12 else f", … {len(obj) - 12} more"
        return "{" + ", ".join(parts) + more + "}"
    if _is_array(obj):
        return f"a tensor of shape {list(shape_of(obj))}"
    return f"a {type(obj).__name__}"


def find_point_dict(obj) -> Dict[str, Any]:
    """The per-point arrays in `obj`, keyed by name, with the position array
    under its own key. A bare (N, >=3) tensor is treated as ``{"coord": it}``
    (columns past the third become fields). Raises PthError when `obj` holds no
    point cloud (a model checkpoint, a list, an empty dict)."""
    if _is_array(obj):
        obj = {"coord": obj}
    if not isinstance(obj, dict):
        raise PthError(f"expected a dict of per-point tensors, found {describe(obj)}")
    lower = {str(k).lower(): k for k in obj}
    for name in COORD_KEYS:
        k = lower.get(name)
        if k is None:
            continue
        v = obj[k]
        if _is_array(v) and len(shape_of(v)) == 2 and shape_of(v)[1] >= 3 \
                and dtype_of(v).kind in "fiu":
            return obj
    raise PthError(
        "no point positions found: expected an (N, 3) array under one of "
        f"{', '.join(COORD_KEYS)}. This file holds {describe(obj)}.")


def coord_key(points: Dict[str, Any]) -> str:
    lower = {str(k).lower(): k for k in points}
    for name in COORD_KEYS:
        k = lower.get(name)
        if k is not None and _is_array(points[k]) and len(shape_of(points[k])) == 2 \
                and shape_of(points[k])[1] >= 3:
            return k
    raise PthError("no point positions found")  # find_point_dict ran first


def read_array(archive: PthArchive, v, rows: Optional[int] = None) -> np.ndarray:
    if isinstance(v, TensorRef):
        return archive.read_tensor(v, rows)
    a = np.asarray(v)
    return a if rows is None else a[:rows]
