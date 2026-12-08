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
ap.add_argument('--wf-window', type=int, default=0, help='rolling window of N months for the search (pool_search --wf-window)')
ap.add_argument('--inner-val', type=float, default=0.0, help='inner validation fraction, e.g. 0.33 (pool_search --inner-val)')
ap.add_argument('--chain-stable', default='', help='K/N stability filter in a chain, e.g. 3/4')
ap.add_argument('--hold', type=int, default=1, help='re-selection every N months: configs only every N-th test month, the basket is traded N months')
ap.add_argument('--fee', type=float, default=0.0, help='added back to every trade (0.1 = the 0.1%% fee of the files is taken out = GROSS result; 0.05 = half of it)')
ap.add_argument('--consensus', default='', help='C/H, trade-time filter (wf_eval --consensus)')
ap.add_argument('--dyn', type=int, default=0, help='N months, dynamic members (wf_eval --dyn)')
ap.add_argument('--trade-regime', default='', choices=['', 'with', 'bull', 'bear'], help='BTC MA200 filter at trade time (wf_eval --trade-regime)')
ap.add_argument('--min-edge', type=float, default=0.0, help='minimum mean percent per trade of a candidate (pool_search --min-edge)')
ap.add_argument('--drop-worst-coins', type=int, default=0, help='pool_search --drop-worst-coins')
ap.add_argument('--min-pos-months', type=float, default=0.0, help='pool_search --min-pos-months')
ap.add_argument('--dyn-coin', type=int, default=0)
ap.add_argument('--calendar-drop', type=int, default=0)
ap.add_argument('--cooloff', type=int, default=0)
ap.add_argument('--dir-pick', type=int, default=0)
ap.add_argument('--dyn-top', type=int, default=0)
ap.add_argument('--member-win', type=float, default=0.0)
ap.add_argument('--calendar-keep', type=int, default=0)
ap.add_argument('--global-cool', default='')
ap.add_argument('--day-stop', type=float, default=0.0)
ap.add_argument('--weekend-off', type=int, default=0)
ap.add_argument('--min-gap', type=float, default=0.0)
ap.add_argument('--coin-top', type=int, default=0)
ap.add_argument('--month-stop', type=float, default=0.0)
ap.add_argument('--max-open', type=int, default=0)
ap.add_argument('--bagging', type=int, default=0, help='pool_search --bagging')
ap.add_argument('--bag-frac', type=float, default=0.8)
ap.add_argument('--code', default='', help='tag prefix letters (default derived from unit / coins)')
a = ap.parse_args()
code = a.code or {'full': 'wf', 'strat': 'wa', 'strat_coin': 'wd', 'strat_sess': 'wc'}[a.unit] + ('k' if a.coins else '')
cfgs, n = [], 0
OBJ = {'combo': '', 'green': 'g', 'sortino': 's', 'sharpe': 'h', 'lev': 'l', 'mm': 'm'}
if a.regime_mode:
    code = code + 'r' + a.regime_mode[0]
if a.baseline:
    code = (a.code or {'full': 'wf', 'strat': 'wa', 'strat_coin': 'wd', 'strat_sess': 'wc'}[a.unit]).replace('w', 'wb', 1) + a.baseline[0]
if a.chain:
    code = a.code or {'full': 'wf', 'strat': 'wa', 'strat_coin': 'wd', 'strat_sess': 'wc'}[a.unit] + 'n'
if a.wf_window:
    code += f'w{a.wf_window}'
if a.inner_val:
    code += 'v'
if a.chain_stable:
    code += 'q'
if a.hold > 1:
    code += f'h{a.hold}'
if a.min_edge:
    code += f'e{round(a.min_edge * 100):03d}'
if a.drop_worst_coins:
    code += f'x{a.drop_worst_coins}'
if a.min_pos_months:
    code += f'p{round(a.min_pos_months * 100)}'
if a.dyn_coin:
    code += f'k{a.dyn_coin}'
if a.calendar_drop:
    code += f'z{a.calendar_drop}'
if a.cooloff:
    code += f'o{a.cooloff}'
if a.max_open:
    code += f'u{a.max_open}'
if a.dir_pick:
    code += 'i'
if a.dyn_top:
    code += f'K{a.dyn_top}'
if a.weekend_off:
    code += 'W'
if a.member_win:
    code += f'V{a.member_win:g}'
if a.calendar_keep:
    code += f'Z{a.calendar_keep}'
if a.global_cool:
    code += 'C' + a.global_cool.replace('/', 'x')
if a.day_stop:
    code += f'D{round(a.day_stop * 10)}'
if a.min_gap:
    code += f'G{a.min_gap:g}'
if a.coin_top:
    code += f'j{a.coin_top}'
if a.month_stop:
    code += f'y{round(a.month_stop * 10)}'
if a.bagging:
    code += f'b{a.bagging}'
if a.fee:
    code += f'f{round(a.fee * 100):02d}'
if a.consensus:
    code += 'cc' + a.consensus.replace('/', 'x')     # 'cc' = CAUSAL consensus (the old symmetric one, tag 'c', looked up to H hours into the future)
if a.dyn:
    code += f'd{a.dyn}'
if a.trade_regime:
    code += 't' + a.trade_regime[0]
code += OBJ.get(a.objective, '')
extra = {k: v for k, v in dict(wf_window=a.wf_window or '', inner_val=a.inner_val or '', chain_stable=a.chain_stable, hold=a.hold if a.hold > 1 else '', consensus=a.consensus, dyn=a.dyn or '', trade_regime=a.trade_regime, min_edge=a.min_edge or '', drop_worst_coins=a.drop_worst_coins or '', bagging=a.bagging or '', bag_frac=(a.bag_frac if a.bagging and a.bag_frac != 0.8 else ''), dyn_coin=a.dyn_coin or '', calendar_drop=a.calendar_drop or '', cooloff=a.cooloff or '', max_open=a.max_open or '', dir_pick=a.dir_pick or '', dyn_top=a.dyn_top or '', member_win=a.member_win or '', calendar_keep=a.calendar_keep or '', global_cool=a.global_cool, day_stop=a.day_stop or '', weekend_off=a.weekend_off or '', min_gap=a.min_gap or '', coin_top=a.coin_top or '', month_stop=a.month_stop or '', min_pos_months=a.min_pos_months or '').items() if v != ''}
for b in a.base:
    m, f, t = (int(x) for x in b.split(','))
    if a.chain:
        ms = list(pd.period_range(a.first, a.last, freq='M'))
        size = -(-len(ms) // a.chain)
        for k in range(0, len(ms), size):
            seg = ms[k:k + size]
            cfgs.append(dict(tag=f'{code}{m}_{f}_{t}_s{k // size + 1}', max_members=m, max_per_file=f, min_trades=t, chain=f'{seg[0]}:{seg[-1]}', seed=n, unit=a.unit, coins='', **extra))
            n += 1
        continue
    for test in list(pd.period_range(a.first, a.last, freq='M'))[::max(1, a.hold)]:
        cfgs.append(dict(tag=f'{code}{m}_{f}_{t}_{test.strftime("%Y%m")}', max_members=m, max_per_file=f, min_trades=t,
                         wf_end=str(test - 1), seed=n, unit=a.unit, coins=a.coins, baseline=a.baseline, regime_mode=a.regime_mode, **extra))
        n += 1
out = {'defaults': {'objective': a.objective, 'fee': a.fee, 'tune_weights': not a.no_tune_weights, 'polish': True, 'end': '',
                    'time_budget': a.time_budget, 'seed': 0, 'repeat': False, 'repeat_hours': 0},
       'configs': cfgs}
print(json.dumps(out, indent=1, ensure_ascii=False))
