"""Can two coarser builds of a scan predict a denser build's resolved length?

The check on unresolved_wood.py's length extrapolation that needs no ground
truth, so it runs on real scans: fit L(n) = L_inf n / (n + n0) through two point
budgets and compare its value at the full point count with the build there.
Reads out/unresolved/measure.json (synthetic) and out/demol/v4 (Demol lengths
only, never the harvest volumes).

    cd research/qsm_benchmark && ../../venv/bin/python length_self_prediction.py
"""
import json
import os
from pathlib import Path

import numpy as np

os.chdir(Path(__file__).resolve().parent)
def hyp(n1,l1,n2,l2):
    a=(1/l1-1/l2)/(1/n1-1/n2); c=1/l2-a/n2
    return lambda n: 1/(c+a/n) if c+a/n>0 else np.inf
def show(name, P):
    P=[p for p in P if all(np.isfinite(p))]
    e=np.array([p[0]/p[1]-1 for p in P]); g=np.array([p[2]/p[1]-1 for p in P]); u=np.array([p[3] for p in P])
    print(f"{name:34s} n={len(P):2d}  points/m at middle budget {np.median(u):4.0f}  predicted vs built at dense: median {np.median(e):+.0%} (10-90 {np.percentile(e,10):+.0%} to {np.percentile(e,90):+.0%})   no extrapolation {np.median(g):+.0%}")
R=json.load(open('out/unresolved/measure.json')); by={(r['tree'],r['scan'],r['budget']):r for r in R}
for s in ('hi','lo','hinoisy'):
    P=[]
    for (t,sc,b) in by:
        if sc==s and b=='f1' and (t,s,'r30') in by and (t,s,'r60') in by and by[(t,s,'f1')]['n']>=1.8*60000:
            a,m,d=by[(t,s,'r30')],by[(t,s,'r60')],by[(t,s,'f1')]
            P.append((hyp(a['n'],a['L_rec'],m['n'],m['L_rec'])(d['n']),d['L_rec'],m['L_rec'],m['n']/m['L_rec']))
    show('synthetic '+s,P)
D={}
for cfg in ('n30','app','n120','n250','full'):
    for p in Path(f'out/demol/v4/{cfg}').glob('*.json'):
        d=json.loads(p.read_text())
        if d['success']: D[(d['tree'],cfg)]=(d['n_points_used'],d['metrics']['total_length_m'])
for site in ('FEXC','FSYL','LXDC','PSYLA','PSYLB'):
    for a,m in (('n30','app'),('app','n120')):
        P=[]
        for t in sorted({k[0] for k in D if k[0].rstrip('0123456789')==site}):
            if all((t,c) in D for c in (a,m,'full')) and D[(t,'full')][0]>1.4*D[(t,m)][0] and D[(t,m)][0]>1.3*D[(t,a)][0]:
                A,M,F=D[(t,a)],D[(t,m)],D[(t,'full')]
                P.append((hyp(*A,*M)(F[0]),F[1],M[1],M[0]/M[1]))
        if P: show(f'Demol {site} {a}+{m} -> full',P)
w=[(60000,103.96),(250000,124.2),(756891,148.3)]
print(f"walnut (real): 60k+250k predicts {hyp(*w[0],*w[1])(w[2][0]):.0f} m at 757k, built 148 m")
full={}
for (t,c),(n,L) in D.items():
    if c=='full': full.setdefault(t.rstrip('0123456789'),[]).append(n/L)
print("Demol points/m with every point:", {k: round(float(np.median(v))) for k,v in full.items()})
