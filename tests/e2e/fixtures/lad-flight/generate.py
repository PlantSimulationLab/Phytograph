"""A drone pass over a canopy of known leaf area, for lad-flight.spec.ts: z = 0 to 1, LAD 2,
spherical leaves (G = 0.5), two rays a pulse, no sky/miss points. The ground is 0.3 m below
the canopy: on the face of the voxel around it, its returns would count as leaves. Run from
this folder."""
import numpy as np

rng, n = np.random.default_rng(0), 9000
t = np.arange(n) / n
o = np.column_stack([-1 + 2 * t, 0 * t, 0 * t + 5.0])
a = np.radians(rng.uniform(-9, 9, n))
d = np.column_stack([0 * a, np.sin(a), -np.cos(a)])
hit = np.sort(4 / np.cos(a)[:, None] + rng.exponential(1 / (2 * 0.5), (n, 2)), axis=1)
bottom, ground = 5 / np.cos(a), 5.3 / np.cos(a)
with open("flight.xyz", "w") as f:
    for k in range(n):
        ranges = [r for r in hit[k] if r < bottom[k]]
        ranges += [ground[k]] if len(ranges) < 2 else []
        for i, r in enumerate(ranges):
            x, y, z = o[k] + d[k] * r
            f.write(f"{x:.4f} {y:.4f} {z:.4f} {t[k]:.8f} {i + 1} {len(ranges)}\n")
