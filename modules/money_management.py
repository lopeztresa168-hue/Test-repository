#!/usr/bin/env python3
"""
money_management.py - for a finished portfolio (selected.csv of pool_search) find the money-management rules FROM THE HISTORICAL TRADES.

FIXED by the user (arguments, defaults):
    --capital 200        starting account (USDT); the user never risks more own money
    --max-loss 90        mental maximum drawdown (USDT) of the own money - a TARGET for the sizing, never a stop
    --withdraw-frac 0.5  every period half of the new profit (above the previous high) is withdrawn, the other half stays in the account
    stage 2              when the account reaches 2 x capital, the starting capital is withdrawn once (guarantee); from then on the
                         account is pure profit and is traded with a bigger size (factor c2), the half-profit withdrawal goes on

FOUND by this module (everything is searched on the history of THIS portfolio, so it differs per portfolio):
    N1      stage-1 size of one trade (notional, USDT):   N1 = dd-safety x max-loss / (worst historical drawdown of the portfolio per 1 USDT of size,
            measured with an extra cost of --stress-cost % per trade) -> the drawdown of the own money stays below max-loss even if the real
            costs are a bit higher than in the backtest.  (depth = peak-to-trough of the running sum of CLOSED trades, trade by trade, no netting)
    K       maximum number of simultaneous positions: the smallest K that keeps >= --retain of the profit and does not make the drawdown worse
            (it is NOT a margin limit: with exchange leverage the margin is small)
    L       exchange leverage: the smallest leverage that gives the margin for K positions (K x N / L <= --margin-frac x capital) while the
            liquidation distance (100/L - maintenance %) is still beyond the final loss of all but --liq-tol % of the trades
    day     the day of the month (1..28) to settle (withdraw): the day with the smallest 95th-percentile drawdown of the following period
    c2      stage-2 size factor: size of a trade = c2 x account; the biggest factor that never wipes the account and never ends below the starting wealth
            when the real extra cost is 2x the stress cost (best 10th percentile of the wealth with the stress cost)

KNOWN LIMIT: the trade files only have entry/exit times, not the price path inside a trade, so liquidation by an intra-trade dip
cannot be tested.  The module only checks the FINAL result of each trade against the liquidation distance and writes a warning.

USAGE (the workflow calls it after the portfolio search; paths of the encrypted trade files are aggregated/<STRAT>/<STRAT>_trades.enc):
    python modules/money_management.py --selected pool_results/selected.csv --data TRADES_DIR --password PASS --out pool_results
outputs (in --out):  mm_params.json  mm_summary.txt  mm_grid.csv  mm_days.csv  mm_monthly.csv
"""
import argparse, glob, heapq, json, math, os, sys
import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pool_search import _dec, _name, SESSIONS            # same decryption / naming / sessions as the search

LEV_GRID = [100, 75, 50, 40, 30, 25, 20, 15, 10, 5, 3, 2, 1]
K_GRID = list(range(1, 31)) + [40, 60, 100, 1000]


# ---------------------------------------------------------------- loading
def load_trades(sel, data, password, fee, start, end):
    """-> DataFrame of every trade of every member: en, ex (UTC, naive), pnl (weighted %), r (unweighted %), w, m (member index).
    Same rules as the candidate cache: duplicates (symbol, entryTime) dropped, session by ENTRY hour, pnl = profitPercent + fee."""
    files = {_name(p): p for p in glob.glob(os.path.join(data, '**', '*.enc'), recursive=True)}
    miss = sorted(set(sel.file) - set(files))
    raw = {}
    for f in sorted(set(sel.file) & set(files)):
        j = _dec(files[f], password)
        t = pd.DataFrame(j['trades'] if isinstance(j, dict) else j)
        t = t.drop_duplicates(['symbol', 'entryTime'], keep='first')
        t['coin'] = t.symbol.str.replace('-1m', '', regex=False).str.replace('USDT', '', regex=False)
        t['en'] = pd.to_datetime(t.entryTime, utc=True).dt.tz_localize(None)
        t['ex'] = pd.to_datetime(t.exitTime, utc=True).dt.tz_localize(None)
        raw[f] = t[['coin', 'type', 'en', 'ex', 'profitPercent']].copy()
    t0 = pd.Period(start, 'M').start_time
    t1 = pd.Period(end, 'M').end_time
    parts = []
    for i, r in enumerate(sel.itertuples()):
        if r.file not in raw:
            continue
        t = raw[r.file]
        if str(r.coin) != '*':                       # '*' = every coin / both directions (coarse candidates of pool_search --unit)
            t = t[t.coin == str(r.coin)]
        if str(r.direction) != '*':
            t = t[t.type == r.direction]
        a, b = SESSIONS[r.session]
        t = t[(t.en.dt.hour >= a) & (t.en.dt.hour < b)]
        t = t[(t.ex >= t0) & (t.ex <= t1)]
        w = float(getattr(r, 'weight', 1.0))
        parts.append(pd.DataFrame({'en': t.en.values, 'ex': t.ex.values, 'r': t.profitPercent.values + fee, 'w': w, 'm': i, 'coin': t.coin.values, 'dir': t.type.values}))
    if not parts:   # no member file could be loaded (e.g. downloads failed) -> empty frame, main() reports 'too few trades'
        parts = [pd.DataFrame({'en': pd.to_datetime([]), 'ex': pd.to_datetime([]), 'r': [], 'w': [], 'm': [], 'coin': [], 'dir': []})]
    T = pd.concat(parts, ignore_index=True)
    T['pnl'] = T.r * T.w
    T = T.sort_values(['en', 'ex']).reset_index(drop=True)
    return T, miss


# ---------------------------------------------------------------- basic measures
def unit_dd(pn):
    """worst peak-to-trough of the running sum of pn (pnl % in exit order, start counts as a peak) as a FRACTION of the trade size"""
    if len(pn) == 0:
        return 0.0
    e = np.concatenate([[0.0], np.cumsum(pn)])
    return float((np.maximum.accumulate(e) - e).max()) / 100.0


def cap_mask(en, ex, K):
    """greedy: a trade is skipped when K positions are already open at its entry (en sorted)"""
    if K >= len(en):
        return np.ones(len(en), bool)
    h, ok = [], np.zeros(len(en), bool)
    for i in range(len(en)):
        while h and h[0] <= en[i]:
            heapq.heappop(h)
        if len(h) < K:
            ok[i] = True
            heapq.heappush(h, ex[i])
    return ok


def concurrency(en, ex):
    """number of open positions at every entry (a position is open while entry <= t < exit; the trade itself is counted) -> array"""
    se, sx = np.sort(en), np.sort(ex)
    n_en = np.searchsorted(se, en, 'right')
    n_ex = np.searchsorted(sx, en, 'right')
    return (n_en - n_ex + (ex <= en)).astype(float)


class Book:
    """the trades of one K (greedy cap) in EXIT order, with the raw and the stress pnl"""
    def __init__(self, T, K, stress):
        """pn = pnl - stress x weight  (stress = extra cost in percent of the size per trade)"""
        m = cap_mask(T.en.values.astype('datetime64[s]').astype(np.int64), T.ex.values.astype('datetime64[s]').astype(np.int64), K)
        t = T[m].sort_values(['ex', 'en'])
        self.K = K
        self.ex = t.ex.values.astype('datetime64[s]')
        self.pn = (t.pnl - stress * t.w).values.astype(float)
        self.n = len(t)


# ---------------------------------------------------------------- the account simulation
def simulate(books, t_start, n_per, cap, n1, c2, wd, k_fn, stage_mult=2.0):
    """n_per consecutive periods from t_start (a period = from the settlement day of a month to the same day of the next, 00:00 UTC).
    books = {K: Book} of ONE cost level.  Stage 1: fixed size n1.  When the account >= stage_mult x cap the cap is withdrawn once -> stage 2:
    size = c2 x account.  At the end of every period half of the profit above the previous high is withdrawn.  No stop of any kind.
    Returns dict(net, W, E, stage, dd1, dd, ruin, rows)"""
    E, W, hwm, stage = float(cap), 0.0, float(cap), 1
    peak, dd1, dd, ruin, rows = float(cap), 0.0, 0.0, False, []
    for p in range(n_per):
        a = t_start + pd.DateOffset(months=p)
        b = t_start + pd.DateOffset(months=p + 1)
        N = n1 if stage == 1 else c2 * E
        bk = books[k_fn(stage)]
        i0 = np.searchsorted(bk.ex, np.datetime64(a, 's'), 'left')
        i1 = np.searchsorted(bk.ex, np.datetime64(b, 's'), 'left')
        e0 = E
        if i1 > i0 and E > 0:
            path = E + N * np.cumsum(bk.pn[i0:i1]) / 100.0
            if path.min() <= 0:
                j = int(np.argmax(path <= 0))
                path = path[:j + 1]
                path[-1] = 0.0
                ruin = True
            tot = path + W
            pk = np.maximum(peak, np.maximum.accumulate(tot))
            d = pk - tot
            dd = max(dd, float(d.max()))
            if stage == 1:
                dd1 = max(dd1, float(d.max()))
            peak = float(pk[-1])
            E = float(path[-1])
        wd_now = 0.0
        if E > hwm:
            wd_now = wd * (E - hwm)
            W += wd_now
            E -= wd_now
            hwm = E
        if stage == 1 and E >= stage_mult * cap:
            W += cap
            wd_now += cap
            E -= cap
            hwm = E
            stage = 2
        rows.append((a, N, stage, E - e0 + wd_now, wd_now, E, W + E - cap))
        if ruin:
            break
    return dict(net=W + E - cap, W=W, E=E, stage=stage, dd1=dd1, dd=dd, ruin=ruin, rows=rows)


def table(rows):
    d = pd.DataFrame(rows, columns=['period_start', 'size', 'stage', 'profit', 'withdrawn', 'account', 'net_wealth'])
    d[['size', 'profit', 'withdrawn', 'account', 'net_wealth']] = d[['size', 'profit', 'withdrawn', 'account', 'net_wealth']].round(2)
    return d


# ---------------------------------------------------------------- main search
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--selected', required=True, help='selected.csv of pool_search (file, coin, direction, session, weight)')
    ap.add_argument('--data', required=True, help='folder tree with the encrypted trade files of the members')
    ap.add_argument('--password', required=True)
    ap.add_argument('--out', default='mm_results')
    ap.add_argument('--fee', type=float, default=0.0, help='same as pool_search --fee (0 = the files are already net of fees)')
    ap.add_argument('--start', default='2018-01')
    ap.add_argument('--end', default='2026-05')
    ap.add_argument('--capital', type=float, default=200.0)
    ap.add_argument('--max-loss', type=float, default=90.0, help='target max drawdown of the own money (USDT), not a stop')
    ap.add_argument('--withdraw-frac', type=float, default=0.5)
    ap.add_argument('--stage-mult', type=float, default=2.0, help='account/capital that triggers the one-time withdrawal of the capital')
    ap.add_argument('--dd-safety', type=float, default=0.8, help='the stressed historical drawdown may use this share of max-loss')
    ap.add_argument('--stress-cost', type=float, default=0.01, help='extra cost per trade (percent of the size, x member weight) used to stress the history')
    ap.add_argument('--retain', type=float, default=0.99, help='K: share of the profit that must stay')
    ap.add_argument('--liq-tol', type=float, default=1.0, help='leverage: max %% of trades whose FINAL loss is beyond the liquidation distance')
    ap.add_argument('--maint', type=float, default=0.5, help='maintenance margin + fee that eats into the liquidation distance (percent)')
    ap.add_argument('--max-lev', type=float, default=100.0)
    ap.add_argument('--margin-frac', type=float, default=0.8, help='share of the account that may be used as margin')
    ap.add_argument('--c2-grid', default='1,1.5,2,2.5,3,4')
    ap.add_argument('--window-months', type=int, default=36)
    ap.add_argument('--window-step', type=int, default=3)
    ap.add_argument('--round', type=float, default=10.0, help='the size is rounded DOWN to a multiple of this (USDT)')
    ap.add_argument('--allow-missing', action='store_true', help='go on when some member files are not found')
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    log = []

    def say(s=''):
        print(s)
        log.append(s)

    sel = pd.read_csv(a.selected)
    T, miss = load_trades(sel, a.data, a.password, a.fee, a.start, a.end)
    if miss:
        print(f'WARNING: {len(miss)} member files not found: {miss[:10]}', file=sys.stderr)
        if not a.allow_missing:
            sys.exit(3)
    if len(T) < 50:
        print('ERROR: too few trades', file=sys.stderr)
        sys.exit(4)
    months = pd.period_range(a.start, a.end, freq='M')
    warn = ['شکست خوردنِ وسط معامله با لیکوئید (افت قیمت داخل معامله) قابل آزمون نیست چون فایل‌ها مسیر قیمت ندارند؛ فقط نتیجه‌ی نهایی هر معامله با فاصله‌ی لیکوئید مقایسه شد',
            'همه‌ی اعداد درون‌نمونه‌اند (سبد روی همین داده انتخاب شده)']
    en_i = T.en.values.astype('datetime64[s]').astype(np.int64)
    ex_i = T.ex.values.astype('datetime64[s]').astype(np.int64)

    # cost levels: 0 (backtest), 1x, 2x, 3x of the stress cost
    LV = {'raw': 0.0, 's1': a.stress_cost, 's2': 2 * a.stress_cost, 's3': 3 * a.stress_cost}
    BK = {k: {} for k in LV}
    def bk(K, lv='s1'):
        if K not in BK[lv]:
            BK[lv][K] = Book(T, K, LV[lv])
        return BK[lv][K]

    # ---- 1. concurrency & K
    conc = concurrency(en_i, ex_i)
    unc = bk(1000)
    tot_unc, dd_unc = unc.pn.sum(), unit_dd(unc.pn)
    rows, K_data = [], None
    for K in K_GRID:
        b = bk(K)
        rows.append(dict(K=K, trades=b.n, profit_stress=round(b.pn.sum(), 1), profit_raw=round(bk(K, 'raw').pn.sum(), 1),
                         retained=round(b.pn.sum() / tot_unc, 4) if tot_unc else np.nan, dd_unit_pct=round(100 * unit_dd(b.pn), 2)))
        if K_data is None and tot_unc > 0 and b.pn.sum() >= a.retain * tot_unc and unit_dd(b.pn) <= 1.02 * dd_unc:
            K_data = K
    if K_data is None:
        K_data = max(int(conc.max()), 1)
    kt = pd.DataFrame(rows)

    # ---- 2. stage-1 size from the drawdown
    dd_stress = unit_dd(bk(K_data).pn)
    dd_raw = unit_dd(bk(K_data, 'raw').pn)
    if dd_stress <= 0:
        print('ERROR: no drawdown in the history - cannot size', file=sys.stderr)
        sys.exit(5)
    n1 = a.dd_safety * a.max_loss / dd_stress
    n1 = max(a.round, math.floor(n1 / a.round) * a.round)
    if n1 < 100:
        warn.append(f'حجم مرحله‌ی اول {n1:g} کمتر از 100 USDT است (حجم دلخواه شما حداقل 100 بود)')

    # ---- 3. leverage: final-loss distribution and margin of K positions
    r = T.r.values
    lev_rows = []
    for L in LEV_GRID:
        dist = 100.0 / L - a.maint
        nb = int((r < -dist).sum()) if dist > 0 else len(r)
        lev_rows.append(dict(L=L, liq_dist_pct=round(dist, 2), trades_beyond=nb, pct_trades_beyond=round(100.0 * nb / len(r), 2)))
    lv = pd.DataFrame(lev_rows)
    ok_liq = [x for x in lv.itertuples() if x.L <= a.max_lev and x.pct_trades_beyond <= a.liq_tol]
    L_liq_max = max(x.L for x in ok_liq) if ok_liq else 1
    need = K_data * n1 / (a.margin_frac * a.capital)
    cand = [x.L for x in ok_liq if x.L >= need]
    if cand:
        L, K = min(cand), K_data
    else:
        L = L_liq_max
        K = max(1, min(K_data, int(a.margin_frac * a.capital * L / n1)))
        warn.append(f'مارجین {K_data} پوزیشن اهرم {need:.0f}x می‌خواهد که از حد لیکوئید ({L_liq_max}x) بیشتر است: حداکثر پوزیشن به {K} کم شد')

    # ---- 4. settlement day
    b1 = bk(K)
    drows = []
    for d in range(1, 29):
        dds, prof = [], []
        for m in months[:-1]:
            t0 = pd.Timestamp(year=m.year, month=m.month, day=d)
            t1 = t0 + pd.DateOffset(months=1)
            i0, i1 = np.searchsorted(b1.ex, np.datetime64(t0, 's')), np.searchsorted(b1.ex, np.datetime64(t1, 's'))
            seg = b1.pn[i0:i1]
            dds.append(unit_dd(seg) * n1)
            prof.append(seg.sum() * n1 / 100)
        dds = np.array(dds)
        drows.append(dict(day=d, dd_mean=round(dds.mean(), 2), dd_p95=round(float(np.percentile(dds, 95)), 2), dd_max=round(dds.max(), 2), profit_mean=round(float(np.mean(prof)), 2)))
    dday = pd.DataFrame(drows)
    best_day = int(dday.sort_values(['dd_p95', 'dd_mean']).iloc[0].day)

    # ---- 5. stage-2 factor c2
    c2s = [float(x) for x in a.c2_grid.split(',')]
    H = a.window_months if len(months) >= a.window_months + 12 else max(12, len(months) // 2)
    first = pd.Timestamp(year=months[0].year, month=months[0].month, day=best_day)
    def kfn(c2):
        k2 = max(1, min(K_data, int(a.margin_frac * L / c2)))
        return lambda stage: K if stage == 1 else k2
    grid = []
    for c2 in c2s:
        kf = kfn(c2)
        for lv_name in LV:
            for kk in (kf(1), kf(2)):
                bk(kk, lv_name)
            res = [simulate(BK[lv_name], first + pd.DateOffset(months=s0), H, a.capital, n1, c2, a.withdraw_frac, kf, a.stage_mult)
                   for s0 in range(0, len(months) - H, a.window_step)]
            net = np.array([x['net'] for x in res])
            grid.append(dict(c2=c2, k_stage2=kf(2), level=lv_name, cost_pct=LV[lv_name], windows=len(res), net_p10=round(float(np.percentile(net, 10)), 0),
                             net_median=round(float(np.median(net)), 0), net_min=round(float(net.min()), 0), ruin=int(sum(x['ruin'] for x in res)),
                             reached_stage2=int(sum(x['stage'] == 2 for x in res)), dd1_max=round(max(x['dd1'] for x in res), 1),
                             withdrawn_median=round(float(np.median([x['W'] for x in res])), 0)))
    G = pd.DataFrame(grid)
    # c2: the biggest factor that (a) never wipes the account and (b) never ends below the starting wealth when the real extra cost is 2x the stress cost;
    # among those, the best 10th percentile of the wealth with the stress cost.  (Stage 2 is house money: only the survival in the bad world limits it.)
    S2 = G[(G.level == 's2') & (G.ruin == 0) & (G.net_min > 0)]
    S1 = G[G.level == 's1'].set_index('c2')
    if len(S2):
        c2 = float(S1.loc[list(S2.c2)].net_p10.idxmax())
    else:
        c2 = min(c2s)
        warn.append('با هزینه‌ی اضافه ۲× در همه‌ی ضریب‌های مرحله‌ی دوم ضرر یا ورشکستگی دیده شد؛ کمترین ضریب انتخاب شد')
    kf = kfn(c2)
    K2 = kf(2)
    chosen = G[G.c2 == c2].set_index('level')

    # ---- 6. outputs: first 36 periods under the chosen rules, first-year picture
    first_rows = {}
    for lv_name in ('raw', 's1'):
        first_rows[lv_name] = simulate(BK[lv_name], first, min(36, len(months) - 1), a.capital, n1, c2, a.withdraw_frac, kf, a.stage_mult)
    mon = table(first_rows['raw']['rows']).merge(
        table(first_rows['s1']['rows'])[['period_start', 'size', 'profit', 'account', 'net_wealth']].rename(columns=lambda c: c if c == 'period_start' else c + '_stress'),
        on='period_start')
    mon.to_csv(os.path.join(a.out, 'mm_monthly.csv'), index=False)
    G.to_csv(os.path.join(a.out, 'mm_grid.csv'), index=False)
    dday.to_csv(os.path.join(a.out, 'mm_days.csv'), index=False)
    kt.to_csv(os.path.join(a.out, 'mm_k.csv'), index=False)
    lv.to_csv(os.path.join(a.out, 'mm_leverage.csv'), index=False)
    y1 = {}
    for lv_name in ('raw', 's1', 's2'):
        v = np.array([simulate(BK[lv_name], first + pd.DateOffset(months=s0), 12, a.capital, n1, c2, a.withdraw_frac, kf, a.stage_mult)['net']
                      for s0 in range(0, len(months) - 12, a.window_step)])
        y1[lv_name] = dict(p10=round(float(np.percentile(v, 10)), 0), median=round(float(np.median(v)), 0), min=round(float(v.min()), 0), starts=len(v))

    params = dict(capital=a.capital, max_loss=a.max_loss, withdraw_frac=a.withdraw_frac, stage_mult=a.stage_mult,
                  size_stage1=n1, max_positions=K, max_positions_stage2=K2, leverage=L, settle_day=best_day, stage2_factor=c2,
                  members=int(len(sel)), trades=int(len(T)), months=int(len(months)),
                  hist_dd_unit_pct=round(100 * dd_raw, 2), stress_dd_unit_pct=round(100 * dd_stress, 2),
                  hist_dd_usdt_at_n1=round(dd_raw * n1, 1), stress_dd_usdt_at_n1=round(dd_stress * n1, 1),
                  open_positions_median=float(np.median(conc)), open_positions_p99=float(np.percentile(conc, 99)), open_positions_max=int(conc.max()),
                  margin_per_position=round(n1 / L, 2), margin_at_k_usdt=round(K * n1 / L, 1),
                  first_year_net=y1, window_months=H, window_net_by_cost={k: dict(p10=float(chosen.loc[k, 'net_p10']), median=float(chosen.loc[k, 'net_median']), min=float(chosen.loc[k, 'net_min'])) for k in LV},
                  warnings=warn)
    json.dump(params, open(os.path.join(a.out, 'mm_params.json'), 'w'), indent=1, ensure_ascii=False)

    say('== مدیریت سرمایه‌ی این سبد (از روی داده‌های تاریخی) ==')
    say(f"سرمایه {a.capital:g} | سقف افت ذهنی {a.max_loss:g} (هدف، نه توقف) | اعضا {len(sel)} | معاملات {len(T)} | ماه‌ها {len(months)}")
    say(f"حجم هر معامله در مرحله‌ی اول: {n1:g} USDT  (بدترین افت تاریخی {100*dd_raw:.2f}% حجم = {dd_raw*n1:.1f} USDT؛ با هزینه‌ی اضافه {a.stress_cost}% = {dd_stress*n1:.1f} USDT)")
    say(f"اهرم صرافی: {L:g}x | مارجین هر پوزیشن {n1/L:.2f} USDT | مارجین {K} پوزیشن {K*n1/L:.1f} USDT (از {a.capital:g})")
    say(f"حداکثر پوزیشن همزمان: {K} (کوچک‌ترین عددی که ≥{a.retain*100:g}% سود را نگه می‌دارد؛ تعداد باز در تاریخ: میانه {np.median(conc):.0f}، صدک ۹۹ {np.percentile(conc,99):.0f}، حداکثر {int(conc.max())})")
    say(f"روز تصفیه‌ی هر ماه: {best_day} (صدک ۹۵ افت دوره {dday[dday.day==best_day].dd_p95.iloc[0]} USDT؛ بدترین روز {dday.dd_p95.max()})")
    say(f"مرحله‌ی دوم (حساب به {a.stage_mult:g}x سرمایه رسید و سرمایه برداشته شد): حجم هر معامله = {c2:g} × موجودی حساب، حداکثر {K2} پوزیشن، برداشت نصف سود ادامه دارد")
    say(f"سال اول، سود خالص (بعد از برداشت‌ها، {y1['raw']['starts']} تاریخ شروع): بدون هزینه‌ی اضافه میانه {y1['raw']['median']:.0f} (کمترین {y1['raw']['min']:.0f}) | هزینه‌ی اضافه {a.stress_cost}%: میانه {y1['s1']['median']:.0f}، صدک ۱۰ {y1['s1']['p10']:.0f} | ×۲: میانه {y1['s2']['median']:.0f}، کمترین {y1['s2']['min']:.0f}")
    say(f"بدترین افت مرحله‌ی اول در همه‌ی شروع‌ها: بدون هزینه‌ی اضافه {chosen.loc['raw','dd1_max']} | هزینه‌ی اضافه {a.stress_cost}%: {chosen.loc['s1','dd1_max']} | ×۲: {chosen.loc['s2','dd1_max']} | ×۳: {chosen.loc['s3','dd1_max']} USDT (سقف هدف {a.max_loss:g})")
    for w in warn:
        say('هشدار: ' + w)
    open(os.path.join(a.out, 'mm_summary.txt'), 'w', encoding='utf-8').write('\n'.join(log) + '\n')


if __name__ == '__main__':
    main()
