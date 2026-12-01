#!/usr/bin/env python3
"""
wf_eval.py - the TRADING half of the walk-forward test.

pool_search.py --wf-end YYYY-MM found a basket from scratch using ONLY the history up to that month.  This script trades that basket in the NEXT month
(the test month) and writes what would have happened - using nothing that was unknown when the basket was chosen:

  * only trades ENTERED inside the test month are traded (the basket was chosen before the month started); their profit is booked when they close,
    even if that is after the month ended
  * the size per trade and the position cap come from modules/money_management.py run on the training history only (mm_params.json of this run);
    without it (too little history in the first months) only the size-free numbers (percent of the trade size) are written
  * nothing is stopped: it is a test of the method

USAGE (the workflow runs it after the search and the money-management step):
    python modules/wf_eval.py --selected pool_results/selected.csv --data /tmp/mm_src --password PASS --wf-end 2023-04 --out pool_results
output: wf_result.json, wf_result.csv (one row) in --out
columns: test_month, train_end, members, trades, win_pct, pct_weighted (sum of weighted pnl in percent of the size), size_usdt, k_cap, profit_usdt,
         dd_usdt (worst peak-to-trough inside the month, at that size), train_months, missing_files
"""
import argparse, json, os, sys
import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from money_management import load_trades, cap_mask, unit_dd


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--selected', required=True)
    ap.add_argument('--data', required=True)
    ap.add_argument('--password', required=True)
    ap.add_argument('--wf-end', required=True, help='last month of the training history (YYYY-MM); the test month is the next one')
    ap.add_argument('--out', default='.')
    ap.add_argument('--fee', type=float, default=0.0)
    ap.add_argument('--start', default='2018-01')
    ap.add_argument('--mm-params', default='', help='mm_params.json of the training run (default: <out>/mm_params.json)')
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    train_end = pd.Period(a.wf_end, 'M')
    test = train_end + 1
    m0, m1 = test.start_time, (test + 1).start_time
    sel = pd.read_csv(a.selected)
    T, miss = load_trades(sel, a.data, a.password, a.fee, a.start, '2035-12')     # no upper cut: a trade entered in the test month may close later
    T = T[(T.en >= m0) & (T.en < m1)].sort_values(['en', 'ex']).reset_index(drop=True)

    mp_path = a.mm_params or os.path.join(a.out, 'mm_params.json')
    mp = json.load(open(mp_path)) if os.path.isfile(mp_path) else {}
    size, kcap = mp.get('size_stage1'), mp.get('max_positions')
    if len(T):
        if kcap:
            T = T[cap_mask(T.en.values.astype('datetime64[s]').astype(np.int64), T.ex.values.astype('datetime64[s]').astype(np.int64), int(kcap))]
        T = T.sort_values(['ex', 'en'])
    pn = T.pnl.values.astype(float)
    row = dict(test_month=str(test), train_end=str(train_end), members=int(len(sel)), trades=int(len(T)),
               win_pct=round(float((T.r > 0).mean() * 100), 1) if len(T) else None,
               pct_weighted=round(float(pn.sum()), 3), size_usdt=size, k_cap=kcap,
               profit_usdt=round(float(pn.sum()) * size / 100.0, 2) if size else None,
               dd_usdt=round(unit_dd(pn) * size, 2) if (size and len(T)) else None,
               train_months=int(mp.get('months', 0)) or None, missing_files=len(miss))
    pd.DataFrame([row]).to_csv(os.path.join(a.out, 'wf_result.csv'), index=False)
    json.dump(row, open(os.path.join(a.out, 'wf_result.json'), 'w'), ensure_ascii=False, indent=1)
    print(f"== walk-forward {row['test_month']} (basket from history up to {row['train_end']}) ==")
    print(f"   members {row['members']} | trades {row['trades']} | win {row['win_pct']}% | profit {row['pct_weighted']:.2f}% of the size"
          + (f" = {row['profit_usdt']:.1f} USDT at size {size:g} (cap {kcap} positions), worst intra-month drawdown {row['dd_usdt']} USDT" if size else ' (no sizing: too little training history)'))
    if miss:
        print(f"   WARNING: {len(miss)} member files missing: {miss[:5]}")


if __name__ == '__main__':
    main()
