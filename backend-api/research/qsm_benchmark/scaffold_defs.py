"""Scaffold-count definitions vs input density, from stored run outputs.

For each tree and config, every rank-1 shoot is described by its base radius
(first cylinder, relative to the trunk base radius), its subtree GrowthLength
and subtree volume (relative to the whole tree). A definition counts rank-1
shoots above a relative floor; a good one gives the same count for the same
tree at every input density.
Usage: venv/bin/python research/qsm_benchmark/scaffold_defs.py [variant]
"""
import glob, json, sys
from collections import defaultdict
from pathlib import Path
import numpy as np

HERE = Path(__file__).resolve().parent
VAR = sys.argv[1] if len(sys.argv) > 1 else "v3"
CFGS = ["n30", "app", "n120", "n250", "full", "vox20"]


def rank1_features(cyl):
    c = np.asarray(cyl)
    cid = np.arange(len(c))  # cylinders stored in id order? use explicit ids below
    L = np.linalg.norm(c[:, 3:6] - c[:, 0:3], axis=1)
    r = c[:, 6]; parent = c[:, 7].astype(int); shoot = c[:, 8].astype(int); rank = c[:, 9].astype(int)
    n = len(c)
    # cylinder ids are 0..n-1 in the stored order only if contiguous; map parent ids via index of id
    # (run_demol stores cylinders in response order; parent_id refers to cyl_id = position)
    kids = defaultdict(list)
    for i in range(n):
        if 0 <= parent[i] < n:
            kids[parent[i]].append(i)
    order, st = [], [i for i in range(n) if not (0 <= parent[i] < n)]
    while st:
        x = st.pop(); order.append(x); st.extend(kids[x])
    gl = L.copy(); vol = np.pi * r ** 2 * L
    for x in reversed(order):
        for k in kids[x]:
            gl[x] += gl[k]; vol[x] += vol[k]
    roots = [i for i in range(n) if not (0 <= parent[i] < n)]
    tree_gl = sum(gl[i] for i in roots); tree_vol = sum(vol[i] for i in roots)
    trunk_r = max(r[i] for i in roots)
    feats = []
    for s in set(shoot[rank == 1]):
        idx = np.where(shoot == s)[0]
        base = idx[np.argmin([0 if not (0 <= parent[i] < n) or shoot[parent[i]] != s else 1 for i in idx])]
        # base = the shoot cylinder whose parent is in another shoot
        cand = [i for i in idx if not (0 <= parent[i] < n) or shoot[parent[i]] != s]
        base = cand[0] if cand else idx[0]
        feats.append((r[base] / trunk_r, gl[base] / tree_gl, vol[base] / tree_vol))
    return np.array(feats) if feats else np.zeros((0, 3))


DEFS = {"all rank-1": lambda f: len(f)}
for t in (0.1, 0.2, 0.3):
    DEFS[f"base r >= {t:.1f} trunk r"] = (lambda t: lambda f: int((f[:, 0] >= t).sum()))(t)
for p in (0.005, 0.01, 0.02, 0.05):
    DEFS[f"subtree GL >= {100*p:g}% tree"] = (lambda p: lambda f: int((f[:, 1] >= p).sum()))(p)
for p in (0.005, 0.01, 0.02, 0.05):
    DEFS[f"subtree vol >= {100*p:g}% tree"] = (lambda p: lambda f: int((f[:, 2] >= p).sum()))(p)

counts = defaultdict(dict)  # def -> tree -> cfg -> count
for cfg in CFGS:
    for p in glob.glob(str(HERE / f"out/demol/{VAR}/{cfg}/*.json")):
        d = json.loads(Path(p).read_text())
        if not d.get("success"):
            continue
        f = rank1_features(d["cylinders"])
        for name, fn in DEFS.items():
            counts[name].setdefault(d["tree"], {})[cfg] = fn(f)

print(f"variant {VAR}: per-tree count, median over trees; ratio = full / n30 per tree (median, IQR)")
print(f"{'definition':28s} " + " ".join(f"{c:>6s}" for c in CFGS) + "   full/n30 [IQR]    CV")
for name in DEFS:
    per = counts[name]
    trees = [t for t in per if all(c in per[t] for c in CFGS)]
    M = np.array([[per[t][c] for c in CFGS] for t in trees], float)
    med = np.median(M, axis=0)
    ratio = (M[:, CFGS.index("full")] + 1) / (M[:, CFGS.index("n30")] + 1)
    cv = np.median(M.std(axis=1) / np.maximum(M.mean(axis=1), 1e-9))
    q1, q3 = np.percentile(ratio, [25, 75])
    print(f"{name:28s} " + " ".join(f"{x:6.0f}" for x in med)
          + f"   {np.median(ratio):4.2f} [{q1:.2f}-{q3:.2f}]  {cv:.2f}")
