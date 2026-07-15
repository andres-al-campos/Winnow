#!/usr/bin/env python3
"""Temporal holdout, done properly: FIXED non-overlapping past/future windows, current
(half-lit) month dropped, and tested against MULTIPLE targets (not just the one we fed in).

The v1 flaw (caught by the user): "post-cutoff" was everything from T to today — a 2.5-year
blob that overlaps the recent past, which inflates the correlation, and it included the
half-lit current month. Fix: a PAST window predicts a DISJOINT FUTURE window, with a gap.

Windows (anchored to the latest FULL month, dropping the current partial month):
  FUTURE = [now-6mo, now-0mo)   ... the 6 full months we're forecasting
  (gap)                          ... optional buffer, set GAP_MO
  PAST   = [now-18mo, now-6mo)   ... the 12 months we compute signals from
Nothing overlaps. We predict warmth AND perk-honesty AND raw rating in the FUTURE window,
each from PAST-window signals, to see which signals forecast which futures."""
import json, glob, re, statistics as st
from datetime import date

def month_floor(y,m):
    return date(y,m,1)
# latest full month = June 2026 (July is partial). Anchor everything to that.
ANCHOR = date(2026,7,1)          # exclusive upper bound = start of the partial month
def add_mo(d, k):
    m = d.month - 1 + k; y = d.year + m//12; return date(y, m%12 + 1, 1)
FUT_LO = add_mo(ANCHOR,-6);  FUT_HI = ANCHOR             # last 6 full months
GAP_MO = 0
PAST_HI = add_mo(FUT_LO,-GAP_MO); PAST_LO = add_mo(PAST_HI,-12)   # 12 months before that
print(f"PAST  window: [{PAST_LO} .. {PAST_HI})   (12 mo)")
print(f"FUT   window: [{FUT_LO} .. {FUT_HI})   (6 full mo, partial month dropped)")
print(f"gap: {GAP_MO} mo\n")

PERK=re.compile(r'\b(pay|salary|compensation|benefit|benefits|pto|vacation|time off|free food|snack|lunch|flexible|flexibility|remote|work from home|wfh|easy|relaxed|balance|perks?|hours|401k)\b',re.I)
SUB=re.compile(r'\b(mission|impact|purpose|meaning|learn|growth|grow|challeng|team|people|culture|colleague|smart|talented|product|customer|leadership|manager|mentor|autonomy|ownership|interesting|passionate|values|innovat)\b',re.I)
def pd(s):
    try: return date.fromisoformat(s[:10])
    except: return None
def inw(d,lo,hi): return lo<=d<hi
def po(revs):
    hi=[r for r in revs if (r.get('ratingOverall') or 0)>=4 and (r.get('pros') or '').strip()]
    return 100*sum(1 for r in hi if PERK.search(r['pros']) and not SUB.search(r['pros']))/len(hi) if len(hi)>=8 else None
def la(revs):
    x=[r['ratingOverall'] for r in revs if r.get('isCurrentJob') is False and r.get('ratingOverall')]
    return sum(x)/len(x) if len(x)>=5 else None
def avg(revs):
    x=[r['ratingOverall'] for r in revs if r.get('ratingOverall')]
    return sum(x)/len(x) if x else None

rows=[]
for f in glob.glob('data/reviews/employer-*.json'):
    try: d=json.load(open(f))
    except: continue
    revs=[r for r in (d.get('reviews') or []) if pd(r.get('date'))]
    past=[r for r in revs if inw(pd(r['date']),PAST_LO,PAST_HI)]
    fut =[r for r in revs if inw(pd(r['date']),FUT_LO,FUT_HI)]
    if len(past)<15 or len(fut)<10: continue
    pw=la(past); pp=po(past); pa=avg(past)
    fw=la(fut); fp=po(fut); fa=avg(fut)
    if None in (pw,pp,pa): continue
    rows.append(dict(past_warm=pw,past_perk=pp,past_avg=pa,fut_warm=fw,fut_perk=fp,fut_avg=fa))

def pear(a,b):
    pairs=[(x,y) for x,y in zip(a,b) if x is not None and y is not None]
    if len(pairs)<10: return None,len(pairs)
    a=[x for x,_ in pairs]; b=[y for _,y in pairs]; n=len(a)
    ma=sum(a)/n; mb=sum(b)/n
    num=sum((x-ma)*(y-mb) for x,y in zip(a,b))
    da=(sum((x-ma)**2 for x in a))**.5; db=(sum((y-mb)**2 for y in b))**.5
    return (num/(da*db) if da and db else None), n

print(f"companies with both disjoint windows: {len(rows)}\n")
print("PAST signal  ->  FUTURE target      r        (n)")
for ps,pl in [('past_avg','raw rating'),('past_warm','leaver warmth'),('past_perk','perk-honesty')]:
    for fs,fl in [('fut_warm','future warmth'),('fut_perk','future perk-honesty'),('fut_avg','future raw rating')]:
        r,n=pear([x[ps] for x in rows],[x[fs] for x in rows])
        rr=f"{r:+.3f}" if r is not None else "  n/a"
        print(f"  {pl:<13} -> {fl:<20} {rr}   ({n})")
    print()
