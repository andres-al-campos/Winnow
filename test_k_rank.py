#!/usr/bin/env python3
from src.batch import score_one, _read_score_cache, _attach_surplus_warmth, _attach_liveness, _attach_omega
import glob
from pathlib import Path
import scipy.stats as stats

cache = _read_score_cache()
rows = []
for eid, entry in list(cache.items())[:50]:
    if entry.get('analysis') and entry.get('name'):
        files = glob.glob(f'data/reviews/employer-{eid}-*.json')
        if not files:
            files = glob.glob(f'data/reviews/employer-{eid}.json')
        if files:
            r = score_one(Path(files[0]))
            if r:
                rows.append(r)

import src.batch as batch_module

ranks = {}
for k in [15, 20, 25]:
    batch_module._SURPLUS_SHRINK_K = k
    test_rows = [r.copy() for r in rows]
    batch_module._attach_surplus_warmth(test_rows)
    batch_module._attach_liveness(test_rows)
    batch_module._attach_omega(test_rows)
    sorted_rows = sorted([r for r in test_rows if r.get('omega')], key=lambda x: x['omega'], reverse=True)
    ranks[k] = {r['name']: i for i, r in enumerate(sorted_rows)}

common = set(ranks[15].keys()) & set(ranks[20].keys()) & set(ranks[25].keys())
r15 = [ranks[15][n] for n in common]
r20 = [ranks[20][n] for n in common]
r25 = [ranks[25][n] for n in common]

print('Common companies: %d' % len(common))
print('k=15 vs k=20: spearman=%.4f' % stats.spearmanr(r15, r20)[0])
print('k=15 vs k=25: spearman=%.4f' % stats.spearmanr(r15, r25)[0])
print('k=20 vs k=25: spearman=%.4f' % stats.spearmanr(r20, r25)[0])

for N in [20, 50, 100]:
    top15 = set(list(ranks[15].keys())[:N])
    top20 = set(list(ranks[20].keys())[:N])
    top25 = set(list(ranks[25].keys())[:N])
    print('Top %d overlap 15vs20: %d/%d' % (N, len(top15 & top20), N))
    print('Top %d overlap 15vs25: %d/%d' % (N, len(top15 & top25), N))
    print('Top %d overlap 20vs25: %d/%d' % (N, len(top20 & top25), N))

batch_module._SURPLUS_SHRINK_K = 15