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


def trade_filters(T, a, m0, m1):
    """TRADING-time filters of the walk-forward test (the basket itself is not changed).  All of them use only what was known before the test month / before the entry:
      --dyn N          a member is switched OFF for the test month unless its own weighted result over the N months before it is positive (trades closed before the month)
      --consensus C/H  CAUSAL: a trade is taken only if >= C DIFFERENT members of the basket entered the same coin in the same direction in the H hours up to and including
                       its own entry (itself counted) - i.e. the consensus already existed at the moment of entry; later signals are never used
      --trade-regime with|bull|bear   BTC close vs MA200 on the day BEFORE the entry: with = longs only in a bull market and shorts only in a bear market,
                                      bull / bear = every trade only in that regime
    -> (T of the test month, info)"""
    info = dict(trades_before_filters=int(((T.en >= m0) & (T.en < m1)).sum()))
    if a.dyn:
        lo = m0 - pd.DateOffset(months=a.dyn)
        tr = T[(T.ex >= lo) & (T.ex < m0)].groupby('m').pnl.sum()
        T = T[T.m.isin(set(tr[tr > 0].index))]
        info['dyn_members_on'] = int(len(tr[tr > 0]))
    if a.dyn_coin:
        lo = m0 - pd.DateOffset(months=a.dyn_coin)
        tr = T[(T.ex >= lo) & (T.ex < m0)].groupby('coin').pnl.sum()
        T = T[T.coin.isin(set(tr[tr > 0].index))]
        info['dyn_coins_on'] = int(len(tr[tr > 0]))
    if a.calendar_drop:     # the K worst (weekday x 4-hour block) entry slots on the history before the month are not traded
        slot = lambda d: d.en.dt.dayofweek * 6 + d.en.dt.hour // 4
        tr = T[T.ex < m0]
        g = tr.groupby(slot(tr)).pnl.agg(['mean', 'count'])
        g = g[g['count'] >= 30]
        worst = set(g.sort_values('mean').index[:a.calendar_drop])
        T = T[~slot(T).isin(worst)]
        info['calendar_slots_dropped'] = len(worst)
    if a.member_win:     # only members whose win rate on the history before the test month is >= W percent (min 20 trades)
        tr = T[T.ex < m0].groupby('m').r.agg(lambda x: (x > 0).mean() * 100)
        cnt = T[T.ex < m0].groupby('m').r.size()
        T = T[T.m.isin(set(tr[(tr >= a.member_win) & (cnt >= 20)].index))]
        info['win_members_on'] = int(((tr >= a.member_win) & (cnt >= 20)).sum())
    if a.calendar_keep:     # the opposite of --calendar-drop: ONLY the K best weekday x 4-hour entry slots of the history before the month
        slot = lambda d: d.en.dt.dayofweek * 6 + d.en.dt.hour // 4
        tr = T[T.ex < m0]
        g = tr.groupby(slot(tr)).pnl.agg(['mean', 'count'])
        g = g[g['count'] >= 30]
        T = T[slot(T).isin(set(g.sort_values('mean', ascending=False).index[:a.calendar_keep]))]
        info['calendar_slots_kept'] = int(min(a.calendar_keep, len(g)))
    if a.dyn_top:     # only the K members with the best mean result per trade on the history before the test month (min 20 trades)
        tr = T[T.ex < m0].groupby('m').pnl.agg(['mean', 'count'])
        tr = tr[tr['count'] >= 20].sort_values('mean', ascending=False)
        T = T[T.m.isin(set(tr.index[:a.dyn_top]))]
        info['top_members'] = int(min(a.dyn_top, len(tr)))
    if a.dir_pick:     # only the direction(s) (BUY / SELL) whose mean result on the history before the test month is positive
        tr = T[T.ex < m0].groupby('dir').pnl.mean()
        T = T[T.dir.isin(set(tr[tr > 0].index))]
        info['dirs_on'] = ','.join(sorted(tr[tr > 0].index))
    if a.coin_top:     # only the K coins with the best mean result per trade on the history before the test month (min 20 trades)
        tr = T[T.ex < m0].groupby('coin').pnl.agg(['mean', 'count'])
        tr = tr[tr['count'] >= 20].sort_values('mean', ascending=False)
        T = T[T.coin.isin(set(tr.index[:a.coin_top]))]
        info['top_coins'] = int(min(a.coin_top, len(tr)))
    if a.cooloff:     # a member's trade is skipped if its last N trades CLOSED before this entry were all losses
        keep = pd.Series(True, index=T.index)
        for _, g in T.groupby('m'):
            ex = np.sort(g.ex.values.astype('datetime64[s]').astype(np.int64))
            loss = (g.sort_values('ex').pnl.values < 0).astype(int)
            cs = np.concatenate([[0], np.cumsum(loss)])
            k = np.searchsorted(ex, g.en.values.astype('datetime64[s]').astype(np.int64), 'right')
            bad = (k >= a.cooloff) & ((cs[k] - cs[np.clip(k - a.cooloff, 0, None)]) == a.cooloff)
            keep[g.index] = ~bad
        T = T[keep]
    if a.consensus:
        C, H = a.consensus.split('/')
        C, Hs = int(C), float(H) * 3600.0
        Hd = pd.Timedelta(seconds=Hs)
        W = T[(T.en >= m0 - Hd) & (T.en < m1)]
        ok = pd.Series(False, index=W.index)
        for _, g in W.groupby(['coin', 'dir']):
            en = g.en.values.astype('datetime64[s]').astype(np.int64)
            mm = g.m.values
            flags = [len(np.unique(mm[(en <= e) & (en >= e - Hs)])) >= C for e in en]
            ok[g.index] = flags
        T = W[ok]
    T = T[(T.en >= m0) & (T.en < m1)]
    if a.weekend_off and len(T):     # no entries on Saturday / Sunday
        T = T[T.en.dt.dayofweek < 5]
    if a.min_gap and len(T):     # per coin: a new entry only >= H hours after the previous TAKEN entry of that coin
        keep = pd.Series(False, index=T.index)
        for _, g in T.sort_values('en').groupby('coin'):
            last, ok = None, []
            for e in g.en.values.astype('datetime64[s]').astype(np.int64):
                if last is None or e - last >= a.min_gap * 3600:
                    ok.append(True); last = e
                else:
                    ok.append(False)
            keep[g.sort_values('en').index] = ok
        T = T[keep]
    if (a.global_cool or a.day_stop) and len(T):     # sequential, exact: only trades that were really TAKEN and already closed count
        N, Hc = (int(x) for x in a.global_cool.split('/')) if a.global_cool else (0, 0)
        g = T.sort_values(['en', 'ex'])
        en_s = g.en.values.astype('datetime64[s]').astype(np.int64)
        ex_s = g.ex.values.astype('datetime64[s]').astype(np.int64)
        pn_s = g.pnl.values.astype(float)
        day_s = en_s // 86400
        tk_ex, tk_pn, ok = [], [], np.zeros(len(g), bool)
        for i in range(len(g)):
            e = en_s[i]
            cl = [(x, p) for x, p in zip(tk_ex, tk_pn) if x <= e]
            block = False
            if N and len(cl) >= N:
                last = sorted(cl)[-N:]
                if all(p < 0 for _, p in last) and e - last[-1][0] < Hc * 3600:
                    block = True
            if a.day_stop and not block:
                if sum(p for x, p in cl if x // 86400 == day_s[i]) <= -a.day_stop:
                    block = True
            if not block:
                ok[i] = True; tk_ex.append(ex_s[i]); tk_pn.append(pn_s[i])
        T = g[ok]
    if a.month_stop and len(T):     # circuit breaker: once the CLOSED trades of this month sum to <= -X percent, no new entry until the month ends
        g = T.sort_values('ex')
        cs = np.cumsum(g.pnl.values.astype(float))
        hit = np.where(cs <= -a.month_stop)[0]
        if len(hit):
            T = T[T.en < g.ex.values[hit[0]]]
            info['month_stopped'] = 1
    if a.trade_regime and len(T):
        from pool_search import btc_bull_state
        s = btc_bull_state(a.regime).dropna()
        pos = s.index.searchsorted(T.en.dt.normalize().values, side='left') - 1
        bull = np.where(pos >= 0, s.values[np.clip(pos, 0, None)], np.nan)
        lng = (T.dir.values == 'BUY')
        keep = {'with': ((bull == 1) & lng) | ((bull == 0) & ~lng), 'bull': bull == 1, 'bear': bull == 0}[a.trade_regime]
        T = T[keep]
    return T, info


def eval_one(sel, a, out, tag='', j=0):
    """trade ONE basket (DataFrame sel) in the test month; mm_params.json of the same folder gives the size -> dict (one row)"""
    train_end = pd.Period(a.wf_end, 'M')
    test = train_end + 1 + j        # j > 0: --hold, the same basket is kept for several months
    m0, m1 = test.start_time, (test + 1).start_time
    T, miss = load_trades(sel, a.data, a.password, a.fee, a.start, '2035-12')     # no upper cut: a trade entered in the test month may close later
    dp = os.path.join(out, 'dropped_coins.json')     # pool_search --drop-worst-coins: those coins are not traded
    if os.path.isfile(dp):
        T = T[~T.coin.isin(json.load(open(dp)))]
    T, finfo = trade_filters(T, a, m0, m1)
    T = T.sort_values(['en', 'ex']).reset_index(drop=True)
    if a.max_open and len(T):     # explicit cap on simultaneous positions (smaller than the sizing cap)
        T = T[cap_mask(T.en.values.astype('datetime64[s]').astype(np.int64), T.ex.values.astype('datetime64[s]').astype(np.int64), int(a.max_open))]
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
    row.update(finfo)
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
    ap.add_argument('--consensus', default='', help='C/H (causal): trade only when >= C different members entered the same coin+direction in the H hours up to this entry')
    ap.add_argument('--dyn', type=int, default=0, help='N: a member trades only if its own result over the N months before the test month is positive')
    ap.add_argument('--dyn-coin', type=int, default=0, help='N: a coin is traded only if the basket made money on it over the N months before the test month')
    ap.add_argument('--calendar-drop', type=int, default=0, help='K: leave out the K worst weekday x 4-hour entry slots of the history before the test month')
    ap.add_argument('--cooloff', type=int, default=0, help='N: skip a member trade when its last N closed trades were all losses')
    ap.add_argument('--member-win', type=float, default=0.0, help='W: only members with a win rate >= W percent on the history before the test month')
    ap.add_argument('--calendar-keep', type=int, default=0, help='K: ONLY the K best weekday x 4-hour entry slots of the history')
    ap.add_argument('--global-cool', default='', help='N/H: after N consecutive losing closed trades (whole basket) no new entry for H hours')
    ap.add_argument('--day-stop', type=float, default=0.0, help='X: no new entry for the rest of the day once the closed trades of that day sum to <= -X percent')
    ap.add_argument('--dyn-top', type=int, default=0, help='K: only the K best members (mean percent per trade on the history before the test month)')
    ap.add_argument('--weekend-off', type=int, default=0, choices=[0, 1], help='1: no entries on Saturday/Sunday')
    ap.add_argument('--min-gap', type=float, default=0.0, help='H: per coin at least H hours between two taken entries')
    ap.add_argument('--dir-pick', type=int, default=0, choices=[0, 1], help='1: only the direction (BUY/SELL) that was positive on the history before the test month')
    ap.add_argument('--coin-top', type=int, default=0, help='K: only the K coins with the best mean percent per trade on the history before the test month')
    ap.add_argument('--month-stop', type=float, default=0.0, help='X: stop new entries for the rest of the month once closed trades of the month sum to <= -X percent')
    ap.add_argument('--max-open', type=int, default=0, help='N: at most N positions open at the same time')
    ap.add_argument('--trade-regime', default='', choices=['', 'with', 'bull', 'bear'], help='BTC vs MA200 filter on every trade (needs --regime)')
    ap.add_argument('--regime', default='', help='market_regime.json (for --trade-regime)')
    ap.add_argument('--hold', type=int, default=1, help='re-selection every N months: the basket is traded N months in a row (one row per month)')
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
            rows.append(eval_one(pd.read_csv(p), a, d, M))     # (--hold is not used in a chain)
        pd.DataFrame(rows).to_csv(os.path.join(a.out, 'wf_result.csv'), index=False)
        json.dump(rows, open(os.path.join(a.out, 'wf_result.json'), 'w'), ensure_ascii=False, indent=1)
        s_ = [r['profit_usdt'] for r in rows if r['profit_usdt'] is not None]
        print(f"== chain: {len(rows)} months, {len(s_)} with a size, profit {sum(s_):.1f} USDT, positive months {sum(1 for x in s_ if x > 0)}/{len(s_)} ==")
        return
    if not a.selected or not a.wf_end:
        ap.error('--selected and --wf-end are needed (except for a chain folder)')
    pools = sorted(glob.glob(os.path.join(a.out, 'pool_*', 'selected.csv')))
    if pools:      # per-coin baskets (pool_search --coins): every basket is traded and sized on its own; the 'ALL' row is their sum
        rows = [eval_one(pd.read_csv(p), a, os.path.dirname(p), os.path.basename(os.path.dirname(p))[5:]) for p in pools]     # (--hold is not used with --coins)
        tot = dict(pool='ALL', test_month=rows[0]['test_month'], train_end=rows[0]['train_end'], members=sum(r['members'] for r in rows),
                   trades=sum(r['trades'] for r in rows), pct_weighted=round(sum(r['pct_weighted'] for r in rows), 3),
                   profit_usdt=round(sum(r['profit_usdt'] for r in rows if r['profit_usdt'] is not None), 2) if any(r['profit_usdt'] is not None for r in rows) else None)
        rows.append(tot)
        print(f"== all pools: profit {tot['profit_usdt']} USDT (pools with a size) / {tot['pct_weighted']:.2f}% of the sizes added ==")
    else:
        sel_ = pd.read_csv(a.selected)
        rows = [eval_one(sel_, a, a.out, '', j) for j in range(max(1, a.hold))]     # --hold N: the same basket is traded N months in a row
    pd.DataFrame(rows).to_csv(os.path.join(a.out, 'wf_result.csv'), index=False)
    json.dump(rows if (pools or a.hold > 1) else rows[0], open(os.path.join(a.out, 'wf_result.json'), 'w'), ensure_ascii=False, indent=1)


if __name__ == '__main__':
    main()
