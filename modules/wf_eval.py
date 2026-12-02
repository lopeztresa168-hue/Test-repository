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
import argparse, glob, json, os, subprocess, sys
import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from money_management import load_trades, cap_mask, unit_dd


def eval_one(sel, a, out, tag=''):
    """trade ONE basket (DataFrame sel) in the test month; mm_params.json of the same folder gives the size -> dict (one row)"""
    train_end = pd.Period(a.wf_end, 'M')
    test = train_end + 1
    m0, m1 = test.start_time, (test + 1).start_time
    T, miss = load_trades(sel, a.data, a.password, a.fee, a.start, '2035-12')     # no upper cut: a trade entered in the test month may close later
    T = T[(T.en >= m0) & (T.en < m1)].sort_values(['en', 'ex']).reset_index(drop=True)
    mp_path = os.path.join(out, 'mm_params.json')
    mp = json.load(open(mp_path)) if os.path.isfile(mp_path) else {}
    size, kcap = mp.get('size_stage1'), mp.get('max_positions')
    if len(T):
        if kcap:
            T = T[cap_mask(T.en.values.astype('datetime64[s]').astype(np.int64), T.ex.values.astype('datetime64[s]').astype(np.int64), int(kcap))]
        T = T.sort_values(['ex', 'en'])
    pn = T.pnl.values.astype(float)
    row = dict(pool=tag, test_month=str(test), train_end=str(train_end), members=int(len(sel)), trades=int(len(T)),
               win_pct=round(float((T.r > 0).mean() * 100), 1) if len(T) else None,
               pct_weighted=round(float(pn.sum()), 3), size_usdt=size, k_cap=kcap,
               profit_usdt=round(float(pn.sum()) * size / 100.0, 2) if size else None,
               dd_usdt=round(unit_dd(pn) * size, 2) if (size and len(T)) else None,
               train_months=int(mp.get('months', 0)) or None, missing_files=len(miss))
    print(f"== walk-forward {row['test_month']} {tag} (basket from history up to {row['train_end']}) ==")
    print(f"   members {row['members']} | trades {row['trades']} | win {row['win_pct']}% | profit {row['pct_weighted']:.2f}% of the size"
          + (f" = {row['profit_usdt']:.1f} USDT at size {size:g} (cap {kcap} positions), worst intra-month drawdown {row['dd_usdt']} USDT" if size else ' (no sizing: too little training history)'))
    rp = os.path.join(out, 'regime.json')     # pool_search --regime-mode: which BTC regime the test month had and which one the basket was formed on
    if os.path.isfile(rp):
        ri = json.load(open(rp))
        row.update(regime_test=ri.get('regime_test'), regime_train=ri.get('regime_train'), regime_months=ri.get('train_months_regime'), regime_fallback=ri.get('fallback_all_history'))
    if miss:
        print(f"   WARNING: {len(miss)} member files missing: {miss[:5]}")
    return row


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--selected', default='')
    ap.add_argument('--data', required=True)
    ap.add_argument('--password', required=True)
    ap.add_argument('--wf-end', default='', help='last month of the training history (YYYY-MM); the test month is the next one')
    ap.add_argument('--out', default='.')
    ap.add_argument('--fee', type=float, default=0.0)
    ap.add_argument('--start', default='2018-01')
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    chains = sorted(glob.glob(os.path.join(a.out, 'chain', '*', 'selected.csv')))
    if chains:     # CHAIN (pool_search --chain): every month has its own basket in chain/<M>/; size it with the history before M, then trade it in M
        rows = []
        for p in chains:
            d, M = os.path.dirname(p), os.path.basename(os.path.dirname(p))
            a.wf_end = str(pd.Period(M, 'M') - 1)
            cmd = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'money_management.py'), '--selected', p, '--out', d,
                   '--data', a.data, '--password', a.password, '--fee', str(a.fee), '--end', a.wf_end, '--allow-missing',
                   '--capital', os.environ.get('MM_CAPITAL') or '200', '--max-loss', os.environ.get('MM_MAX_LOSS') or '90',
                   '--withdraw-frac', os.environ.get('MM_WITHDRAW_FRAC') or '0.5']
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode != 0:
                print(f'   mm {M}: no sizing (exit {r.returncode}: {(r.stderr or "").strip().splitlines()[-1:] })')
            rows.append(eval_one(pd.read_csv(p), a, d, M))
        pd.DataFrame(rows).to_csv(os.path.join(a.out, 'wf_result.csv'), index=False)
        json.dump(rows, open(os.path.join(a.out, 'wf_result.json'), 'w'), ensure_ascii=False, indent=1)
        s_ = [r['profit_usdt'] for r in rows if r['profit_usdt'] is not None]
        print(f"== chain: {len(rows)} months, {len(s_)} with a size, profit {sum(s_):.1f} USDT, positive months {sum(1 for x in s_ if x > 0)}/{len(s_)} ==")
        return
    if not a.selected or not a.wf_end:
        ap.error('--selected and --wf-end are needed (except for a chain folder)')
    pools = sorted(glob.glob(os.path.join(a.out, 'pool_*', 'selected.csv')))
    if pools:      # per-coin baskets (pool_search --coins): every basket is traded and sized on its own; the 'ALL' row is their sum
        rows = [eval_one(pd.read_csv(p), a, os.path.dirname(p), os.path.basename(os.path.dirname(p))[5:]) for p in pools]
        tot = dict(pool='ALL', test_month=rows[0]['test_month'], train_end=rows[0]['train_end'], members=sum(r['members'] for r in rows),
                   trades=sum(r['trades'] for r in rows), pct_weighted=round(sum(r['pct_weighted'] for r in rows), 3),
                   profit_usdt=round(sum(r['profit_usdt'] for r in rows if r['profit_usdt'] is not None), 2) if any(r['profit_usdt'] is not None for r in rows) else None)
        rows.append(tot)
        print(f"== all pools: profit {tot['profit_usdt']} USDT (pools with a size) / {tot['pct_weighted']:.2f}% of the sizes added ==")
    else:
        rows = [eval_one(pd.read_csv(a.selected), a, a.out)]
    pd.DataFrame(rows).to_csv(os.path.join(a.out, 'wf_result.csv'), index=False)
    json.dump(rows if pools else rows[0], open(os.path.join(a.out, 'wf_result.json'), 'w'), ensure_ascii=False, indent=1)


if __name__ == '__main__':
    main()
