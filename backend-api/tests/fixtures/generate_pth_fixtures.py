"""Regenerate the committed PyTorch `.pth` fixtures. Needs torch, so run it by hand
with the backend venv (the backend itself never imports torch to read them):

    backend-api/venv/bin/python backend-api/tests/fixtures/generate_pth_fixtures.py

Writes:
  tests/e2e/fixtures/tiny.pth
      The same 60-point cylinder as tiny.xyz/tiny.ply/tiny.pcd, in Pointcept's
      layout: coord, color (0..1 float), normal, segment (int64, with -1 =
      ignore), instance (int64), strength (float), scene_id (str).
  backend-api/tests/fixtures/pth/views.pth
      Tensors that are VIEWS, not fresh contiguous storage, so the reader's
      offset/stride handling is exercised: coord is a transposed (3,N) tensor
      in float64 with a 4th column, `label` is a slice starting at element 5
      of a shared storage, plus bfloat16 and bool fields and a plain numpy
      array saved inside the pickle.
  backend-api/tests/fixtures/pth/checkpoint.pth
      A model state_dict: tensors, but no point cloud.
"""

from collections import OrderedDict
from pathlib import Path

import numpy as np
import torch

ROOT = Path(__file__).resolve().parents[3]


def cylinder():
    rows = [ln.split() for ln in (ROOT / "tests/e2e/fixtures/tiny.xyz").read_text().splitlines()
            if ln.strip() and not ln.startswith("#")]
    return np.array(rows, dtype=np.float32)


def main():
    xyz = cylinder()
    n = len(xyz)
    assert n == 60
    theta = np.arctan2(xyz[:, 1], xyz[:, 0])
    normal = np.stack([np.cos(theta), np.sin(theta), np.zeros(n)], axis=1).astype(np.float32)
    color = np.stack([np.linspace(0, 1, n), np.full(n, 0.5), np.linspace(1, 0, n)],
                     axis=1).astype(np.float32)
    segment = (np.arange(n) % 3).astype(np.int64)
    segment[:4] = -1                                   # Pointcept's ignore index
    instance = (np.arange(n) // 20).astype(np.int64)   # 0, 1, 2
    strength = np.linspace(0.0, 100.0, n).astype(np.float32)
    torch.save({
        "coord": torch.from_numpy(xyz),
        "color": torch.from_numpy(color),
        "normal": torch.from_numpy(normal),
        "segment": torch.from_numpy(segment),
        "instance": torch.from_numpy(instance),
        "strength": torch.from_numpy(strength),
        "scene_id": "tiny",
    }, ROOT / "tests/e2e/fixtures/tiny.pth")

    out = ROOT / "backend-api/tests/fixtures/pth"
    out.mkdir(parents=True, exist_ok=True)
    m = 8
    coord_t = torch.arange(4 * m, dtype=torch.float64).reshape(4, m) / 4.0   # (4, m)
    shared = torch.arange(m + 10, dtype=torch.int64) * 7
    torch.save({
        "coord": coord_t.T,                       # (m, 4), stride (1, m)
        "label": shared[5:5 + m],                  # storage offset 5
        "half": torch.linspace(0, 1, m, dtype=torch.bfloat16),
        "mask": torch.arange(m) % 2 == 0,
        "feat": np.arange(m * 2, dtype=np.float32).reshape(m, 2),  # numpy in the pickle
        "grid": torch.zeros(3, 3),                # not per-point: skipped
    }, out / "views.pth")

    torch.save(OrderedDict([("encoder.weight", torch.randn(4, 3)),
                            ("encoder.bias", torch.zeros(4))]), out / "checkpoint.pth")


if __name__ == "__main__":
    main()
