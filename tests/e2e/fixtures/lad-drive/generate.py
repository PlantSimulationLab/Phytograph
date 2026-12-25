"""A rotating scanner driven under a canopy of known leaf area, for backfill-moving.spec.ts:
z = 2 to 3, LAD 2, spherical leaves (G = 0.5), ground at z = 0. Pulses that reach the sky are
not in the file. Run from this folder."""
import numpy as np

rng, rate, turns, seconds = np.random.default_rng(0), 10_000, 40, 3.0
n = int(rate * seconds)
t = np.arange(n) / rate
o = np.column_stack([-1.5 + t, 0 * t, 0 * t + 1.0])
a = 2 * np.pi * turns * t
d = np.column_stack([0 * a, np.cos(a), np.sin(a)])
with np.errstate(divide="ignore"):
    d[np.abs(d[:, 2]) < 1e-9, 2] = 0         # level beams return nothing
    enter, leave, ground = 1 / d[:, 2], 2 / d[:, 2], -1 / d[:, 2]
leaf = enter + rng.exponential(1 / (2 * 0.5), n)
r = np.where(d[:, 2] > 0, np.where(leaf < leave, leaf, np.inf), ground)
keep = r < 40
xyz = o + d * np.where(keep, r, 0)[:, None]
with open("drive.xyz", "w") as f:
    for (x, y, z), s in zip(xyz[keep], t[keep]):
        f.write(f"{x:.4f} {y:.4f} {z:.4f} {s:.4f}\n")
print(n, "pulses,", int(keep.sum()), "returns,", int((~keep & (d[:, 2] > 1e-9)).sum()), "to the sky")
