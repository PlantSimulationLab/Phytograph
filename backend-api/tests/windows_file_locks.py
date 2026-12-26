"""Windows's rule for memory-mapped files, enforced on any OS.

Windows refuses to replace or delete a file while a memory map of it is alive.
macOS and Linux allow both, so code that breaks the rule passes every test here
and fails only on a user's PC. On Windows itself this changes nothing: the real
rule is already in force.
"""
import gc
import os
import sys
from pathlib import Path

import numpy as np


def _mapped(path) -> bool:
    target = os.path.realpath(path)
    gc.collect()
    return any(type(o) is np.memmap and o.filename and os.path.realpath(o.filename) == target
               for o in gc.get_objects())


def enforce(monkeypatch) -> None:
    if sys.platform == "win32":
        return
    real_replace, real_unlink = os.replace, Path.unlink

    def replace(src, dst, **kw):
        if os.path.exists(dst) and _mapped(dst):
            raise PermissionError(13, "Access is denied", str(dst))
        return real_replace(src, dst, **kw)

    def unlink(self, *a, **kw):
        if self.suffix == ".npy" and _mapped(self):
            raise PermissionError(13, "The process cannot access the file", str(self))
        return real_unlink(self, *a, **kw)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(Path, "unlink", unlink)
