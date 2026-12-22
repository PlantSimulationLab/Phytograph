"""Are the shoots a QSM gains from a denser cloud real? A check without ground truth.

Splits one scan into two disjoint random halves, builds a QSM from each, and
takes the wood in half A's build that the app's 60 000-point build lacks. Asks
(1) does half B's build find it again, and (2) do half B's points, which A never
saw, lie along it? Controls: thin shoots the 60k build already had; decoys (each
new shoot turned about its base); and synthetic trees, where the truth is known.
Both halves share the scan's own artifacts, so a repeat is not proof of wood.

    venv/bin/python research/qsm_benchmark/new_shoot_check.py w1|w2      (the leaf-off walnuts)
    venv/bin/python research/qsm_benchmark/new_shoot_check.py walnut_6y__hinoisy   (synthetic)
"""
import sys
from pathlib import Path

import numpy as np
from scipy.spatial import cKDTree

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[1]), str(HERE)]
from unresolved_wood import _axis_samples, _covered  # noqa: E402  (pins the octree cache)
from qsm.continuation import ContinuationOptions, choose_continuations  # noqa: E402
from qsm.cylinders import fit_qsm_cylinders  # noqa: E402
from qsm.radius import RadiusCorrectionOptions, correct_radii  # noqa: E402
from qsm.segments import SegmentOptions, segments_to_qsm  # noqa: E402
from qsm.skeleton import extract_skeleton  # noqa: E402
from qsm.thin import thin_points  # noqa: E402


def build(P):
    fit = fit_qsm_cylinders(segments_to_qsm(extract_skeleton(P), SegmentOptions()), P)
    return correct_radii(choose_continuations(fit, ContinuationOptions()), RadiusCorrectionOptions())


name, gt = sys.argv[1], None
if name in ("w1", "w2"):
    P = np.loadtxt(HERE.parents[2] / "example-datasets" / "walnut" / "leaf_off" / f"Tree_{name[1]}_Filtered_by_Dev_15.txt", delimiter=",")
else:
    from qsm.validation.gt_io import parse_ground_truth
    from run_helios import DATA
    P = np.vstack([np.loadtxt(p, usecols=(0, 1, 2)) for p in sorted(DATA.glob(f"{name}_cloud_*.xyz"))])
    gt = parse_ground_truth(DATA / f"{name.split('__')[0]}_topology.json")
m = np.random.default_rng(1).random(len(P)) < 0.5
q60, qA, qB = build(thin_points(P, 60000)), build(P[m]), build(P[~m])
A=_axis_samples(qA.cylinders); K=_axis_samples(q60.cylinders); Bx=_axis_samples(qB.cylinders)
tol=lambda s: np.maximum(0.025,1.5*s[2])
near60=_covered(A[0],A[1],tol(A),K[0],K[1]); nearB=_covered(A[0],A[1],tol(A),Bx[0],Bx[1])
sh=np.array([c.shoot_id for c in qA.cylinders])[A[3]]
held=P[~m]; T=cKDTree(held); axis=cKDTree(A[0])
rng=np.random.default_rng(0)
def score(p,d,own):
    """p,d: samples along one shoot. Held-out points in its 1.5 cm tube that are nearest to it:
    share of 1 cm stations occupied, and how line-like they are (1 = a thin line)."""
    L=len(p)*0.005; idx=np.unique(np.concatenate([np.array(x,int) for x in T.query_ball_point(p,0.015)])) if len(p) else []
    if own is not None and len(idx):
        dd,j=axis.query(held[idx]); idx=idx[sh[j]==own]
    if len(idx)<5: return 0.0,np.nan
    X=held[idx]; _,j=cKDTree(p).query(X); occ=len(np.unique(j//2))/max(1,(len(p)+1)//2)
    off=X-p[j]; off-=(off*d[j]).sum(1)[:,None]*d[j]; return occ,1e3*np.sqrt((off**2).sum(1).mean())
G={'established thin':[], 'new':[], 'decoy':[]}; rows=[]
for s in np.unique(sh):
    k=sh==s; p,d=A[0][k],A[1][k]; L=A[4][k].sum(); nw=(~near60[k]).mean(); r=A[2][k].mean()
    if r>0.01 or L<0.08: continue
    body=A[4][k].cumsum()>0.02; p,d=p[body],d[body]               # skip the base, where the parent's points are
    if len(p)<8: continue
    g='new' if nw>0.5 else 'established thin' if nw<0.2 else None
    if g is None: continue
    o,w=score(p,d,s); G[g].append((o,w,L,nearB[k].mean()))
    if g=='new':
        rows.append((s,L,o,w,nearB[k].mean()))
        # decoy: same shoot turned a random angle about its base, so it leaves the same parent another way
        a=rng.normal(size=3); a/=np.linalg.norm(a); th=rng.uniform(np.pi/3,np.pi); c0=A[0][k][0]
        Kx=np.array([[0,-a[2],a[1]],[a[2],0,-a[0]],[-a[1],a[0],0]]); Rm=np.eye(3)+np.sin(th)*Kx+(1-np.cos(th))*Kx@Kx
        o,w=score((p-c0)@Rm.T+c0,d@Rm.T,None); G['decoy'].append((o,w,L,np.nan))
print(f"{name}: new length vs 60k {A[4][~near60].sum():.1f} m of {A[4].sum():.1f}; of it found again in half B {A[4][~near60&nearB].sum()/max(A[4][~near60].sum(),1e-9):.0%}")
if gt is not None:
    g=_axis_samples(gt.cylinders); real=_covered(A[0],A[1],np.maximum(0.02,2*A[2]),g[0],g[1]); print(f"   TRUE wood among the new: {A[4][~near60&real].sum()/A[4][~near60].sum():.0%}; among new found again {A[4][~near60&real&nearB].sum()/A[4][~near60&nearB].sum():.0%}; among new NOT found again ({A[4][~near60&~nearB].sum():.1f} m) {A[4][~near60&real&~nearB].sum()/max(A[4][~near60&~nearB].sum(),1e-9):.0%}")
for g,v in G.items():
    if not v: continue
    v=np.array(v); print(f"   {g:17s} n={len(v):4d} median {100*np.median(v[:,2]):3.0f} cm | stations with held-out points: median {np.median(v[:,0]):.0%}, >=70% on {np.mean(v[:,0]>=0.7):.0%} of shoots | spread about axis {np.nanmedian(v[:,1]):.1f} mm | rebuilt in half B {np.mean(v[:,3]>0.5):.0%}" if g!='decoy' else f"   {g:17s} n={len(v):4d} median {100*np.median(v[:,2]):3.0f} cm | stations with held-out points: median {np.median(v[:,0]):.0%}, >=70% on {np.mean(v[:,0]>=0.7):.0%} of shoots")
# Could a build tell them apart by itself? Point support against repeating.
R = np.array([(o, rep > 0.5) for _, _, o, _, rep in rows])
for lab, k in (("new shoots with points on >= 70% of stations", R[:, 0] >= 0.7), ("new shoots with less", R[:, 0] < 0.7)):
    if k.any():
        print(f"   {lab}: {k.sum()}, rebuilt in half B {R[k, 1].mean():.0%}")
