#!/usr/bin/env python3
"""
make_wf_matrix.py - write pool_matrix.json for the WALK-FORWARD test (one matrix config per test month).

For every month M from the 2nd month of the data to the last one a config is written whose basket is searched on the history up to M-1
(wf_end = M-1), from scratch, with the time budget given.  Nothing else is needed: the number of configs follows from the data months.

    python modules/make_wf_matrix.py --base 200,7,5 > pool_matrix.json
    --base MEMBERS,PER_FILE,MIN_TRADES   (repeat it for more settings; one workflow run holds at most 256 configs = 2 settings of 100 months)
    --unit strat|strat_coin|strat_sess [--coins BTC,ETH,..]   what a candidate is (see pool_search.py unit_pools)
    --first 2018-02 --last 2026-05  (test months)   --time-budget 30   --objective combo
tag = <code><MEMBERS>_<PER_FILE>_<MIN_TRADES>_<YYYYMM>   (the test month)
"""
import argparse, json
import pandas as pd

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument('--base', action='append', required=True, help='MEMBERS,PER_FILE,MIN_TRADES')
ap.add_argument('--first', default='2018-02', help='first TEST month (the history before it is the first training set)')
ap.add_argument('--last', default='2026-05', help='last TEST month')
ap.add_argument('--time-budget', type=float, default=30)
ap.add_argument('--objective', default='combo')
ap.add_argument('--no-tune-weights', action='store_true')
ap.add_argument('--unit', default='full', choices=['full', 'strat', 'strat_coin', 'strat_sess'], help='what a candidate is (pool_search --unit)')
ap.add_argument('--coins', default='', help='one separate basket per coin, e.g. BTC,ETH,SOL,XRP,PAXG (with --unit strat or strat_sess)')
ap.add_argument('--chain', type=int, default=0, help='CHAIN: every month starts from the basket of the month before. N = number of segments the months are split into (one matrix config per segment, they run in parallel; each segment starts from scratch); --time-budget is then PER MONTH')
ap.add_argument('--baseline', default='', choices=['', 'random', 'all'], help='control group without any search (pool_search --baseline); use --time-budget 0')
ap.add_argument('--regime-mode', default='', choices=['', 'same', 'bull', 'bear'], help='basket formed only on the history months of one BTC regime (pool_search --regime-mode)')
ap.add_argument('--code', default='', help='tag prefix letters (default derived from unit / coins)')
a = ap.parse_args()
code = a.code or {'full': 'wf', 'strat': 'wa', 'strat_coin': 'wd', 'strat_sess': 'wc'}[a.unit] + ('k' if a.coins else '')
cfgs, n = [], 0
if a.regime_mode:
    code = code + 'r' + a.regime_mode[0]
if a.baseline:
    code = (a.code or {'full': 'wf', 'strat': 'wa', 'strat_coin': 'wd', 'strat_sess': 'wc'}[a.unit]).replace('w', 'wb', 1) + a.baseline[0]
if a.chain:
    code = a.code or {'full': 'wf', 'strat': 'wa', 'strat_coin': 'wd', 'strat_sess': 'wc'}[a.unit] + 'n'
for b in a.base:
    m, f, t = (int(x) for x in b.split(','))
    if a.chain:
        ms = list(pd.period_range(a.first, a.last, freq='M'))
        size = -(-len(ms) // a.chain)
        for k in range(0, len(ms), size):
            seg = ms[k:k + size]
            cfgs.append(dict(tag=f'{code}{m}_{f}_{t}_s{k // size + 1}', max_members=m, max_per_file=f, min_trades=t, chain=f'{seg[0]}:{seg[-1]}', seed=n, unit=a.unit, coins=''))
            n += 1
        continue
    for test in pd.period_range(a.first, a.last, freq='M'):
        cfgs.append(dict(tag=f'{code}{m}_{f}_{t}_{test.strftime("%Y%m")}', max_members=m, max_per_file=f, min_trades=t,
                         wf_end=str(test - 1), seed=n, unit=a.unit, coins=a.coins, baseline=a.baseline, regime_mode=a.regime_mode))
        n += 1
out = {'defaults': {'objective': a.objective, 'fee': 0, 'tune_weights': not a.no_tune_weights, 'polish': True, 'end': '',
                    'time_budget': a.time_budget, 'seed': 0, 'repeat': False, 'repeat_hours': 0},
       'configs': cfgs}
print(json.dumps(out, indent=1, ensure_ascii=False))
