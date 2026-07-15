#!/usr/bin/env python3
"""Monte Carlo over Omega's component weights, scored by OUT-OF-SAMPLE predictive power.

Question: how much does Omega's ability to forecast future leaver warmth depend on the
specific hand-picked weights (0.55 warmth / -0.22 perk / 0.23 negpos)? If thousands of
random weightings all predict about equally well, the exact blend doesn't matter (robust,
and the hand-tuning isn't a hidden degree of freedom that's doing the work). If predictive
power swings hard with the weights, they're load-bearing and worth worrying about.

Setup (same temporal spine as temporal_holdout.py): compute each component from PRE-cutoff
reviews, build Omega = w_w*z(warmth) + w_p*z(perk) + w_n*z(negpos), and score that composite
by its correlation with POST-cutoff leaver warmth. Sweep the weights."""
import json, glob, re, statistics as st, random
from datetime import date
random.seed(11)

CUTOFF=date(2024,1,1); MIN_EARLY=40; MIN_LATE=8
PERK=re.compile(r'\b(pay|salary|compensation|benefit|benefits|pto|vacation|time off|free food|snack|lunch|flexible|flexibility|remote|work from home|wfh|easy|relaxed|balance|perks?|hours|401k)\b',re.I)
SUB=re.compile(r'\b(mission|impact|purpose|meaning|learn|growth|grow|challeng|team|people|culture|colleague|smart|talented|product|customer|leadership|manager|mentor|autonomy|ownership|interesting|passionate|values|innovat)\b',re.I)
def pd(s):
    try: return date.fromisoformat(s[:10])
    except: return None
def po(revs):
    hi=[r for r in revs if (r.get('ratingOverall') or 0)>=4 and (r.get('pros') or '').strip()]
    if len(hi)<10: return None
    return 100*sum(1 for r in hi if PERK.search(r['pros']) and not SUB.search(r['pros']))/len(hi)
def la(revs):
    x=[r['ratingOverall'] for r in revs if r.get('isCurrentJob') is False and r.get('ratingOverall')]
    return sum(x)/len(x) if x else None
def negpos(revs):
    pos=[len((r.get('pros') or '')+(r.get('cons') or '')) for r in revs if (r.get('ratingOverall') or 0)>=4]
    neg=[len((r.get('pros') or '')+(r.get('cons') or '')) for r in revs if (r.get('ratingOverall') or 0)<=2]
    if len(pos)<10 or len(neg)<10: return None
    mp=st.mean(pos); return (st.mean(neg)/mp) if mp else None

rows=[]
for f in glob.glob('data/reviews/employer-*.json'):
    try: d=json.load(open(f))
    except: continue
    revs=[r for r in (d.get('reviews') or []) if pd(r.get('date'))]
    early=[r for r in revs if pd(r['date'])<=CUTOFF]; late=[r for r in revs if pd(r['date'])>CUTOFF]
    if len(early)<MIN_EARLY: continue
    late_leavers=[r for r in late if r.get('isCurrentJob') is False and r.get('ratingOverall')]
    if len(late_leavers)<MIN_LATE: continue
    w=la(early); p=po(early); n=negpos(early); ll=la(late)
    if None in (w,p,ll): continue
    rows.append(dict(w=w,p=p,n=n,target=ll))

# fill missing negpos with the mean (z=0, exactly how Omega treats ungated rows)
nvals=[r['n'] for r in rows if r['n'] is not None]
nmean=st.mean(nvals)
for r in rows:
    if r['n'] is None: r['n']=nmean

def z(v):
    m=st.mean(v); s=st.pstdev(v) or 1; return [(x-m)/s for x in v]
zw=z([r['w'] for r in rows]); zp=z([r['p'] for r in rows]); zn=z([r['n'] for r in rows])
y=[r['target'] for r in rows]
def pear(a,b):
    n=len(a);ma=sum(a)/n;mb=sum(b)/n
    num=sum((x-ma)*(yy-mb) for x,yy in zip(a,b))
    da=(sum((x-ma)**2 for x in a))**.5;db=(sum((yy-mb)**2 for yy in b))**.5
    return num/(da*db) if da and db else 0.0
def score(ww,wp,wn):
    comp=[ww*a+wp*b+wn*c for a,b,c in zip(zw,zp,zn)]
    return pear(comp,y)

print(f"n companies (early+late): {len(rows)}")
# individual axes' out-of-sample power
print(f"  warmth alone:  {pear(zw,y):+.3f}")
print(f"  perk alone:    {pear(zp,y):+.3f}")
print(f"  negpos alone:  {pear(zn,y):+.3f}")
# the pinned Omega weights (normalized signs: perk is negative in Omega)
print(f"\npinned Omega (0.55,-0.22,0.23): {score(0.55,-0.22,0.23):+.3f}")

# ---- Monte Carlo: random weights on the simplex-ish cube ----
best=(-9,None); worst=(9,None); scores=[]
for _ in range(20000):
    ww=random.uniform(0,1); wp=random.uniform(-1,1); wn=random.uniform(-1,1)
    s=score(ww,wp,wn); scores.append(s)
    if s>best[0]: best=(s,(ww,wp,wn))
    if s<worst[0]: worst=(s,(ww,wp,wn))
scores.sort()
print(f"\n20k random weightings — out-of-sample r distribution:")
print(f"  min {scores[0]:+.3f}  p5 {scores[len(scores)//20]:+.3f}  median {scores[len(scores)//2]:+.3f}  p95 {scores[19*len(scores)//20]:+.3f}  max {scores[-1]:+.3f}")
bw=best[1]; print(f"  best r={best[0]:+.3f} at warmth={bw[0]:.2f} perk={bw[1]:+.2f} negpos={bw[2]:+.2f}")

# how does the pinned score rank among the positive-warmth-weight universe?
posw=[score(random.uniform(0,1),random.uniform(-.6,.2),random.uniform(-.2,.6)) for _ in range(5000)]
pinned=score(0.55,-0.22,0.23)
pct=100*sum(1 for s in posw if s<=pinned)/len(posw)
print(f"\n  pinned Omega beats {pct:.0f}% of 'sensible-sign' random weightings")
print(f"  (warmth>=0, perk<=0.2, negpos>=-0.2 — the sign priors baked into Omega)")
