#!/usr/bin/env python3
"""Temporal holdout: does the Omega signal computed on reviews UP TO time T predict
the leaver warmth of reviews written AFTER T, better than raw rating at T does?

This separates warmth-as-ingredient from warmth-as-target in TIME, breaking the
circularity: we're now asking whether the early signal FORECASTS future alumni
sentiment — a falsifiable, out-of-sample claim, and the exact claim a job-seeker needs.

Signals computed on the EARLY window (reviews with date <= T):
  - raw_avg_early     : plain mean ratingOverall (the baseline to beat)
  - leaver_gap_early  : current-mean minus leaver-mean (higher = warmer leavers... we store
                        leaver_avg_early directly since that's what we forecast)
  - perk_only_early   : perk-only share of 4-5* pros (the codeable proxy)
TARGET on the LATE window (date > T):
  - leaver_avg_late   : mean ratingOverall of people who had left, in post-T reviews

Predict leaver_avg_late from each early signal; compare correlations.
"""
import json, glob, re, statistics as st
from datetime import date

CUTOFF = date(2024, 1, 1)          # split point; ~2.5 yrs of "future" after it
MIN_EARLY = 40                      # need a real early window
MIN_LATE_LEAVERS = 8               # need enough post-T leavers to have a stable target

PERK = re.compile(r'\b(pay|salary|compensation|benefit|benefits|pto|vacation|'
                  r'time off|free food|snack|lunch|flexible|flexibility|remote|'
                  r'work from home|wfh|easy|relaxed|balance|perks?|hours|401k)\b', re.I)
SUBSTANCE = re.compile(r'\b(mission|impact|purpose|meaning|learn|growth|grow|challeng|'
                       r'team|people|culture|colleague|smart|talented|product|customer|'
                       r'leadership|manager|mentor|autonomy|ownership|interesting|'
                       r'passionate|values|innovat)\b', re.I)

def parse_d(s):
    try: return date.fromisoformat(s[:10])
    except Exception: return None

def perk_only_pct(revs):
    """% of 4-5* reviews whose pros mention a perk and NO substance."""
    hi=[r for r in revs if (r.get('ratingOverall') or 0)>=4 and (r.get('pros') or '').strip()]
    if len(hi)<10: return None
    po=sum(1 for r in hi if PERK.search(r['pros']) and not SUBSTANCE.search(r['pros']))
    return 100*po/len(hi)

def leaver_avg(revs):
    x=[r['ratingOverall'] for r in revs if r.get('isCurrentJob') is False and r.get('ratingOverall')]
    return (sum(x)/len(x), len(x)) if x else (None,0)

rows=[]
for f in glob.glob('data/reviews/employer-*.json'):
    try: d=json.load(open(f))
    except Exception: continue
    revs=[r for r in (d.get('reviews') or []) if parse_d(r.get('date'))]
    if not revs: continue
    early=[r for r in revs if parse_d(r['date'])<=CUTOFF]
    late =[r for r in revs if parse_d(r['date'])> CUTOFF]
    if len(early)<MIN_EARLY: continue
    la_late,n_late=leaver_avg(late)
    if n_late<MIN_LATE_LEAVERS: continue

    raw_avg_early=st.mean(r['ratingOverall'] for r in early if r.get('ratingOverall'))
    la_early,_=leaver_avg(early)
    po_early=perk_only_pct(early)
    if la_early is None or po_early is None: continue

    rows.append(dict(name=d.get('company',{}).get('name') or f.split('/')[-1],
                     raw_avg_early=raw_avg_early, leaver_avg_early=la_early,
                     perk_only_early=po_early, leaver_avg_late=la_late, n_late=n_late))

def pear(a,b):
    n=len(a); ma=sum(a)/n; mb=sum(b)/n
    num=sum((x-ma)*(y-mb) for x,y in zip(a,b))
    da=(sum((x-ma)**2 for x in a))**.5; db=(sum((y-mb)**2 for y in b))**.5
    return num/(da*db) if da and db else float('nan')

y=[r['leaver_avg_late'] for r in rows]
print(f"companies with usable early+late windows: {len(rows)}  (cutoff {CUTOFF})")
print(f"\nPredicting POST-{CUTOFF.year} leaver warmth from PRE-{CUTOFF.year} signals:")
for k,label in [('raw_avg_early','raw rating (baseline)'),
                ('leaver_avg_early','early leaver warmth'),
                ('perk_only_early','early perk-honesty')]:
    x=[r[k] for r in rows]
    print(f"  {label:<26} r = {pear(x,y):+.3f}")

# combined: does early-warmth + perk beat raw alone? simple 2-var standardized combo
def z(v):
    m=st.mean(v); s=st.pstdev(v) or 1
    return [(x-m)/s for x in v]
zw=z([r['leaver_avg_early'] for r in rows])
zp=z([r['perk_only_early'] for r in rows])
combo=[0.7*a+0.3*b for a,b in zip(zw,zp)]   # warmth-led, perk-assisted (Omega-shaped)
print(f"\n  Omega-shaped combo (0.7*warmth+0.3*perk)  r = {pear(combo,y):+.3f}")
print(f"  raw rating alone                          r = {pear([r['raw_avg_early'] for r in rows],y):+.3f}")
