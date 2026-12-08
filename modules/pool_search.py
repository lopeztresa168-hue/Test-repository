#!/usr/bin/env python3
"""
pool_search.py - build the best portfolio out of a large pool of strategy files (e.g. 150 strategies x 6 tf = 900 files)

CANDIDATE = (file, coin, direction, session).  Each file is split into candidates:
    coins in the file x BUY/SELL (as found in trades) x sessions {all, asia, london, ny, overlap}
A candidate exists only if it has at least --min-trades trades (default 5).

STEP 1  select the portfolio on the WHOLE period, with NO market filter applied.
        forward selection (add the best candidate until gain < --min-gain), then refinement passes
        (remove / replace members until nothing improves).  Objective: monthly Sortino (or Sharpe).
        Constraints: one candidate per (file, coin, direction); at most --max-per-file candidates per file.
STEP 2  take the final portfolio and apply each market filter to ALL its trades, report each result and name the best:
            none  - no filter
            both  - drop trade if BTC 30d return > +30%  OR  coin 30d return > +25%   (previous-day close, no look-ahead)
            btc   - drop trade only if BTC 30d return > +30%
            coin  - drop trade only if the coin's 30d return > +25%
        (a trade whose price data is missing is kept)

Data rules: AES-256-CBC (key = scrypt(password,'salt',32), IV = first 16 bytes), duplicate rows per (symbol, entryTime) dropped,
session by ENTRY hour in UTC (start <= h < end), pnl = profitPercent + FEE (default 0 = no fee; positive adds, negative subtracts), monthly sum by EXIT month.

MODES (--mode)
  all     (default) everything in one process, exactly as before. Local use / small pools.
            python pool_search.py --password PASS --data POOL_DIR --regime market_regime.json --fee 0 --out pool_results
  plan    INCREMENTAL / QUEUED pipeline, step 1: look at a git checkout of the data repo (git ls-tree only, blobs are not
          needed), compare every source file (aggregated/<STRAT>/<STRAT>_trades.enc, by git blob sha) with the per-file
          caches extracted on disk in <repo>/pool_candidates/ (from the encrypted archive pool_cache/, see modules/pool_cache.sh), and write the work queue:  chunk_<i>.json + plan.json  into --queue-dir.
          A cache is up to date when its NAME matches  <strategy>__<source-sha12>__<params-key>.npz.enc ; so a changed /
          new source file, or a change of fee / min-trades / start / end / regime file, makes it pending again.
            python pool_search.py --mode plan --repo-dir REPO --regime market_regime.json --queue-dir Q --chunk-size 10
  build   step 2 (run in parallel, one process per chunk): build the candidate cache of the files listed in one chunk json.
            python pool_search.py --mode build --password PASS --data ROOT --manifest Q/chunk_3.json --cache-dir OUT
          ROOT/<item.path> must exist (item.path = aggregated/<STRAT>/<STRAT>_trades.enc). Files that fail are NOT cached
          (so they are retried by the next plan); they are listed in OUT/_failed_<manifest>.json.
  search  step 3: when all caches exist, load them and run STEP 1 + STEP 2 above (same results as --mode all).
            python pool_search.py --mode search --password PASS --repo-dir REPO --regime market_regime.json --out pool_results
          Up to --max-missing-pct % of the files may be missing (failed files); more than that exits with code 3.

  polish  (flag, with --mode search or all) improve the portfolio that was already found instead of searching from scratch:
            python pool_search.py --mode search --polish --objective sortino --tune-weights --password PASS --repo-dir REPO --regime market_regime.json --out pool_polish
          starts from selected.csv of the LAST polish result (analysis_results/pool_search_polished.tar.gz.enc in REPO), or - if there is none yet -
          of the main search result, or --polish-from FILE; then add / remove / replace passes with --objective (+ --time-budget restarts);
          the result is never worse than the start under that objective. Writes polish_changes.csv next to the usual files.

POOL_DIR: any folder tree; every *.enc found recursively is one strategy file (name = parent folder, else file name).
OBJECTIVE 'lev' (leverage-aware, needs the daily series stored in the caches = CACHE_VERSION 2):
        leverage = min(LEV_CAP, LEV_K / max monthly depth), where the monthly depth of a month is the lowest point of the running sum
        of closed trades (portfolio as a whole, ordered by exit day) measured from the first day of that month, and max monthly depth is the
        worst month.  score = leverage * sum_m f(profit_m)  with f(p) = min(p, LEV_CLIP * median(profit_m)) for p >= 0 and LEV_LOSS_W * p for p < 0
        (profit above 2x the median month does not count -> profit must be spread over the months; a losing month costs 3x).
        --lev-k 90 --lev-cap 100 --lev-clip 2 --lev-loss-weight 3.   Only the 'none' filter has a leverage score.
OBJECTIVE 'combo' = green + lev in ONE score (needs the daily series of CACHE_VERSION 2).  Three parts, multiplied:
        score = W^p  x  S  x  (leverage x total profit)
          W = share of profitable months (p = --combo-win-pow, default 2)      -> more winning months
          S = min(1, CAP / best_month_share)  (CAP = --max-month-share)         -> profit spread over the months
          leverage x total = min(LEV_CAP, LEV_K / worst monthly depth) x total  -> big profit with small depth
        with 100% winning months and a spread-out profit, W = S = 1 and the score is exactly leverage x total.
OBJECTIVE 'mm' = the money management IS the score (daily series, no cache change).  The 'lev' part  90 / depth  is replaced by the
        real sizing rule of modules/money_management.py:
            dd     = worst PEAK-TO-TROUGH of the running sum of the whole portfolio (no monthly reset, ALL months together) x MM_DD_FIX
                     (daily netting under-states the trade-by-trade drawdown by up to ~8%, so it is scaled by 1.1)
            size N = MM_SAFETY x MM_LOSS / (dd/100)      (USDT per trade; so that the drawdown of the own money stays below MM_LOSS)
            profit = total x N / 100  =  MM_SAFETY x MM_LOSS x total / dd       (dollars over the whole history at that size)
            score  = W^p x S x min(1, N / MM_MIN_SIZE) x profit
                     W, S as in 'combo' (share of profitable months, spread of the profit); the last factor punishes a size < MM_MIN_SIZE USDT per trade.
        Every trade pays an extra MM_STRESS % (default 0.01, the data is already net of the 0.1% fee) so a basket that only lives on the cost is not chosen.
        --mm-loss 90 --mm-safety 0.8 --mm-stress 0.01 --mm-dd-fix 1.1 --mm-min-size 100
CANDIDATE POOL (--unit full|strat|strat_coin|strat_sess, --coins BTC,ETH,..): a coarser candidate = a whole strategy (all coins / sessions), a strategy on one coin,
        or a strategy in one session; with --coins one separate basket per coin.  The caches are the same, the fine candidates are only added up (see unit_pools).
REGIME (--regime-mode same|bull|bear, with --wf-end): the basket is formed only on the history months of one market regime (BTC close vs its MA200 at the end of the month before).
BASELINE (--baseline random|all): no search at all - a random basket of the same shape / every candidate with weight 1 - the control group for the walk-forward test.
WALK-FORWARD CHAIN (--chain FIRST:LAST): like --wf-end for every month in turn, but the basket of a month is the basket of the month before, improved (see run_chain).
WALK-FORWARD TEST (--wf-end YYYY-MM): the search sees ONLY the history up to that month (months and days after it are cut off the caches that are
        already built - no new cache is built, so 100 of these runs share one cache).  Used to test the METHOD without look-ahead: for the month
        after --wf-end, a basket is searched from scratch on the past only and traded for that month (modules/wf_eval.py does the trading part).
        A candidate must have >= --min-trades distinct exit-days INSIDE the cut history (a lower bound of its trades; the full-history count of the
        cache would peek into the future).  Combine with --time-budget, --polish (a tag without a saved result starts with a normal search), --tag.
Options: --max-members 25 --min-gain 0.01 --min-trades 5 --max-per-file 3 --objective green|sortino|sharpe --max-month-share 0.25
         --tune-weights --jobs 8 --start 2018-01 --end 2026-05 --rebuild
"""
import argparse, glob, hashlib, io, json, os, pickle, re, subprocess, sys, tarfile, time
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache
import numpy as np
import pandas as pd
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

SESSIONS = {'all': (0, 24), 'asia': (0, 9), 'london': (8, 17), 'ny': (13, 22), 'overlap': (13, 17)}
FILTERS = ['none', 'both', 'btc', 'coin']
LEV_K, LEV_CAP, LEV_LOSS_W, LEV_CLIP = 90.0, 100.0, 3.0, 2.0     # objective 'lev' (overridden by --lev-* in main)
COMBO_WIN_POW = 2.0
LEV_OBJ = ('lev', 'combo', 'mm')
MM_LOSS, MM_SAFETY, MM_STRESS, MM_DD_FIX, MM_MIN_SIZE = 90.0, 0.8, 0.01, 1.1, 100.0   # objective 'mm' (overridden by --mm-* in main)
DAY_STARTS = None                                                # first daily column of every month (set in main)


def day_axis(month_index):
    """daily axis of the caches: day0, number of days, index of the first day of each month"""
    day0 = month_index[0].start_time.normalize()
    td = (month_index[-1].end_time.normalize() - day0).days + 1
    starts = np.array([(p.start_time.normalize() - day0).days for p in month_index])
    return day0, td, starts


def series_key(a):
    return 'day' if a.objective in LEV_OBJ else 'none'
CACHE_VERSION = 2                      # bump when the candidate-building logic changes -> all caches become stale
CACHE_DIR_IN_REPO = 'pool_candidates'
_CACHE_RE = re.compile(r'^(?P<name>.+)__(?P<sha>[0-9a-f]{12})__(?P<pk>[0-9a-f]{8})[.]npz[.]enc$')
SOURCE_DIR_IN_REPO = 'aggregated'


# ---------------------------------------------------------------- crypto / loading
@lru_cache(maxsize=4)
def _key(password):
    return hashlib.scrypt(password.encode(), salt=b'salt', n=16384, r=8, p=1, dklen=32, maxmem=64 * 1024 * 1024)


def _dec_bytes(d, password):
    c = Cipher(algorithms.AES(_key(password)), modes.CBC(d[:16])).decryptor()
    p = c.update(d[16:]) + c.finalize()
    return p[:-p[-1]]


def _enc_bytes(data, password):
    iv = os.urandom(16)
    pad = 16 - len(data) % 16
    c = Cipher(algorithms.AES(_key(password)), modes.CBC(iv)).encryptor()
    return iv + c.update(data + bytes([pad]) * pad) + c.finalize()


def _dec(path, password):
    with open(path, 'rb') as f:
        return json.loads(_dec_bytes(f.read(), password))


def _name(path):
    parent = os.path.basename(os.path.dirname(path))
    base = re.sub(r'_trades\.enc$|\.enc$', '', os.path.basename(path))
    return parent if parent and parent != '.' else base


def _safe(name):
    return re.sub(r'[^a-zA-Z0-9._-]', '_', name)


def load_returns(regime_path):
    r = pd.DataFrame(json.load(open(regime_path))['regimes'])
    r['d'] = pd.to_datetime(r.as_of_date)
    px = {c.replace('USDT', ''): g.set_index('d').close for c, g in r.groupby('coin')}
    return {c: s / s.shift(30) - 1 for c, s in px.items()}


def _one_file_raw(args):
    """-> list of (key, {filter: monthly array float32}, n_trades_unfiltered).  Raises on any problem."""
    path, password, fee, ret, month_index, min_trades = args
    j = _dec(path, password)
    t = pd.DataFrame(j['trades'] if isinstance(j, dict) else j)
    if t.empty:
        return []
    t = t.drop_duplicates(['symbol', 'entryTime'], keep='first')
    t['coin'] = t.symbol.str.replace('-1m', '', regex=False).str.replace('USDT', '', regex=False)
    et = pd.to_datetime(t.entryTime, utc=True)
    xm = pd.to_datetime(t.exitTime, utc=True).dt.tz_localize(None).dt.to_period('M')
    day = et.dt.tz_localize(None).dt.normalize() - pd.Timedelta(days=1)
    btc = ret['BTC'].reindex(day).values
    cr = np.full(len(t), np.nan)
    for c in t.coin.unique():
        if c in ret:
            m = (t.coin == c).values
            cr[m] = ret[c].reindex(day[m]).values
    t['pnl'] = t.profitPercent.values + fee
    t['h'] = et.dt.hour.values
    t['xm'] = xm.values
    day0, td, _ = day_axis(month_index)
    t['xpos'] = (pd.to_datetime(t.exitTime, utc=True).dt.tz_localize(None).dt.normalize() - day0).dt.days.values
    t['keep_none'] = True
    t['keep_both'] = ~((btc > .30) | (cr > .25))      # NaN comparisons are False -> trade kept
    t['keep_btc'] = ~(btc > .30)
    t['keep_coin'] = ~(cr > .25)
    out = []
    name = _name(path)
    for (coin, typ), g in t.groupby(['coin', 'type']):
        for sname, (a, b) in SESSIONS.items():
            s = g[(g.h >= a) & (g.h < b)]
            if len(s) < min_trades:
                continue
            series = {}
            for f in FILTERS:
                sf = s[s['keep_' + f]]
                series[f] = sf.groupby('xm').pnl.sum().reindex(month_index, fill_value=0.0).values.astype(np.float32)
            xp = s.xpos.values
            okp = (xp >= 0) & (xp < td)
            series['day'] = np.bincount(xp[okp], weights=s.pnl.values[okp], minlength=td).astype(np.float32)   # pnl per EXIT day ('none' filter)
            out.append(((name, str(coin), str(typ), sname), series, len(s)))
    return out


def _one_file(args):
    try:
        return _one_file_raw(args)
    except Exception as e:
        print(f'  ! {args[0]}: {e}', file=sys.stderr)
        return []


def build_candidates(a, month_index):
    ret = load_returns(a.regime)
    files = sorted(glob.glob(os.path.join(a.data, '**', '*.enc'), recursive=True))
    print(f'{len(files)} files found, building candidates with {a.jobs} jobs ...')
    jobs = [(f, a.password, a.fee, ret, month_index, a.min_trades) for f in files]
    keys, ns = [], []
    mats = {f: [] for f in FILTERS + ['day']}
    with ProcessPoolExecutor(a.jobs) as ex:
        for k, res in enumerate(ex.map(_one_file, jobs, chunksize=4), 1):
            for key, series, n in res:
                keys.append(key); ns.append(n)
                for f in FILTERS + ['day']:
                    mats[f].append(series[f])
            if k % 50 == 0:
                print(f'  {k}/{len(files)} files, {len(keys)} candidates')
    return keys, {f: np.vstack(v) for f, v in mats.items()}, np.array(ns)


# ---------------------------------------------------------------- objective & search
CAP = 0.25                              # green objective: best month should be <= CAP of the total profit (soft penalty)


def lev_detail(P):
    """P: (n, Td) portfolio DAILY pnl (by exit day) -> dict of (n,) arrays: depth (>=0), lev, total, monthly profit (n, T), monthly depth (n, T)"""
    st = DAY_STARTS
    C = np.cumsum(P, axis=1)
    prev = np.concatenate([np.zeros((P.shape[0], 1)), C], axis=1)[:, st]
    lens = np.diff(np.append(st, P.shape[1]))
    mdep = np.minimum(np.minimum.reduceat(C - np.repeat(prev, lens, axis=1), st, axis=1), 0.0)
    pm = np.add.reduceat(P, st, axis=1)
    depth = -mdep.min(1)
    lev = np.minimum(LEV_CAP, LEV_K / np.maximum(depth, 1e-9))
    return dict(depth=depth, lev=lev, total=pm.sum(1), pm=pm, mdep=mdep)


def lev_score(P):
    d = lev_detail(P)
    pm = d['pm']
    cap = LEV_CLIP * np.maximum(np.median(pm, axis=1), 1e-9)
    mon = np.where(pm >= 0, np.minimum(pm, cap[:, None]), LEV_LOSS_W * pm).sum(1)
    return np.where(d['total'] > 0, np.maximum(d['lev'] * mon, -8.0), -9.0)


def combo_parts(P):
    """P: (n, Td) daily series -> dict with the 3 parts of the 'combo' score (arrays of shape (n,))"""
    d = lev_detail(P)
    pm = d['pm']
    tot = d['total']
    share = np.where(tot > 0, pm.max(1) / np.where(tot > 0, tot, 1), 1.0)
    d['W'] = (pm > 0).sum(1) / pm.shape[1]
    d['S'] = np.minimum(1.0, CAP / np.maximum(share, 1e-9))
    d['share'] = share
    d['score'] = np.where(tot > 0, np.maximum((d['W'] ** COMBO_WIN_POW) * d['S'] * d['lev'] * tot, -8.0), -9.0)
    return d


def mm_parts(P):
    """objective 'mm'.  P: (n, Td) daily series (stress already subtracted, see apply_mm_stress) -> dict of (n,) arrays: dd (peak-to-trough, whole history),
    size (USDT per trade), profit (USDT at that size), W, S, share, total, score"""
    d = lev_detail(P)                                   # pm (monthly profit), total
    C = np.cumsum(P, axis=1)
    peak = np.maximum.accumulate(np.maximum(C, 0.0), axis=1)
    dd = np.maximum((peak - C).max(1) * MM_DD_FIX, 1e-9)
    tot = d['total']
    pm = d['pm']
    d['dd'] = dd
    d['size'] = 100.0 * MM_SAFETY * MM_LOSS / dd
    d['profit'] = MM_SAFETY * MM_LOSS * tot / dd
    share = np.where(tot > 0, pm.max(1) / np.where(tot > 0, tot, 1), 1.0)
    d['W'] = (pm > 0).sum(1) / pm.shape[1]
    d['S'] = np.minimum(1.0, CAP / np.maximum(share, 1e-9))
    d['share'] = share
    d['vol'] = np.minimum(1.0, d['size'] / MM_MIN_SIZE)
    d['score'] = np.where(tot > 0, np.maximum((d['W'] ** COMBO_WIN_POW) * d['S'] * d['vol'] * d['profit'], -8.0), -9.0)
    return d


def apply_mm_stress(CF, ns, a):
    """objective 'mm': every trade pays MM_STRESS % extra.  The caches only hold the daily sums, so the cost of a candidate (trades x MM_STRESS) is spread
    evenly over the days; the total is exact, the drawdown is hardly touched.  The weight of a member multiplies it later, like the pnl itself."""
    if a.objective == 'mm' and MM_STRESS > 0:
        Td = CF['day'].shape[1]
        CF['day'] = (CF['day'].astype(np.float64) - (MM_STRESS * np.asarray(ns, dtype=np.float64) / Td)[:, None]).astype(np.float32)
    return CF


def score_rows(P, objective):
    """P: (n, T) portfolio monthly series (objective 'lev': (n, Td) DAILY series) -> (n,) scores"""
    if objective == 'lev':
        return lev_score(P)
    if objective == 'combo':
        return combo_parts(P)['score']
    if objective == 'mm':
        return mm_parts(P)['score']
    mean = P.mean(1)
    if objective == 'sharpe':
        sd = P.std(1)
        return np.where(sd > 0, mean / np.where(sd > 0, sd, 1), -9)
    dd = np.sqrt((np.minimum(P, 0) ** 2).mean(1))
    sortino = np.where(dd > 0, mean / np.where(dd > 0, dd, 1), np.where(mean > 0, 50, -9))
    if objective == 'sortino':
        return sortino
    # 'green': (profitable months - losing months), months with no trades (0) are neutral.
    #   - soft penalty when the best month carries more than CAP of the total profit (spread of profit)
    #   - total <= 0 gets the maximum penalty
    #   - Sortino only breaks ties (tanh-squashed, < 0.5)
    T = P.shape[1]
    pos = (P > 0).sum(1)
    neg = (P < 0).sum(1)
    tot = P.sum(1)
    share = np.where(tot > 0, P.max(1) / np.where(tot > 0, tot, 1), 1.0)
    pen = np.where(tot > 0, np.maximum(0.0, share - CAP), 1.0) * T
    tie = 0.4 * np.tanh(np.clip(sortino, -9, 50) / 10.0)
    return (pos - neg) + 2 * T - pen + tie


def search(C, keys, a, init=None, init_w=None, X=None, kick=0, rng=None, rand_top=30, t_end=None):
    """init: indices of an existing portfolio to continue from (polish); init_w: {index: weight} of those members.
    Members keep their weight, newly added / replacing candidates get weight 1.0. The result is never worse than init.
    t_end: epoch seconds. When it passes, the search stops at once and returns the best portfolio found so far (every step only ever
    improves the score, so a portfolio cut short is valid and the next polish round simply continues from it)."""
    X = C.astype(np.float64) if X is None else X
    n = len(keys)
    fk = np.array([hash(k[:3]) for k in keys])          # (file, coin, direction)
    fl = np.array([hash(k[0]) for k in keys])           # file
    wt = {i: float((init_w or {}).get(i, 1.0)) for i in (init or [])}
    sel = list(init or [])
    cur = sum((X[i] * wt[i] for i in sel), np.zeros(X.shape[1]))
    best = score_rows(cur[None, :], a.objective)[0] if sel else -9
    verbose = rng is None                                # only the main search logs progress (not the random restarts)
    t0 = time.time()

    def expired():
        return t_end is not None and time.time() >= t_end

    def allowed(excl=None):
        ok = np.ones(n, bool)
        chosen = [i for i in sel if i != excl]
        if chosen:
            ok &= ~np.isin(fk, fk[chosen])
            cnt = pd.Series(fl[chosen]).value_counts()
            full = cnt[cnt >= a.max_per_file].index.values
            ok &= ~np.isin(fl, full)
        return ok

    def scores(base, ok):
        sc = np.full(n, -9.0)
        idx = np.where(ok)[0]
        step_n = 600 if a.objective in LEV_OBJ else 4000
        for s in range(0, len(idx), step_n):
            ch = idx[s:s + step_n]
            sc[ch] = score_rows(base[None, :] + X[ch], a.objective)
        return sc

    step = 0
    while len(sel) < a.max_members:                       # forward selection
        if expired():
            if verbose:
                print(f'  time budget reached during forward selection: {len(sel)} members, score {best:.4f} '
                      f'- the next round continues from here', flush=True)
            return sel, wt
        sc = scores(cur, allowed())
        if kick and step < kick and rng is not None:      # randomized start (multi-start): pick among the top candidates
            top = np.argsort(sc)[-rand_top:]
            top = top[sc[top] > -9]
            if len(top) == 0:
                break
            j = int(rng.choice(top))
        else:
            j = int(np.argmax(sc))
            if sc[j] < best + a.min_gain:
                break
        step += 1
        sel.append(j); wt[j] = 1.0; cur = cur + X[j]; best = sc[j]
        if verbose and len(sel) % 10 == 0:
            print(f'  forward: {len(sel)}/{a.max_members} members, score {best:.4f}, {int(time.time() - t0)}s', flush=True)

    # refinement: remove / replace. One cyclic pass over the members; a change does NOT restart the pass from member 0
    # (that made every improvement cost a whole new pass and starved the later members); it stops after a full pass without any change.
    # start of the pass: rotated by --seed (every round of a repeating polish has another seed), so when the budget is shorter than one full pass
    # the rounds still cover all members instead of re-checking the first ones every time
    pos = int(np.random.default_rng(a.seed).integers(len(sel))) if (sel and verbose and a.seed) else 0
    idle = 0
    while sel and idle < len(sel):
        if expired():
            if verbose:
                print(f'  time budget reached during refinement: {len(sel)} members, score {best:.4f} '
                      f'- the next round continues from here', flush=True)
            break
        pos %= len(sel)
        i = sel[pos]
        base = cur - X[i] * wt[i]
        sc = scores(base, allowed(excl=i))
        j = int(np.argmax(sc))
        rem = score_rows(base[None, :], a.objective)[0] if len(sel) > 1 else -9
        if rem >= best + 1e-9 and rem >= sc[j]:            # removing is better
            sel.pop(pos); wt.pop(i, None); cur = base; best = rem; idle = 0
            continue                                       # the next member slid into this position
        if j != i and sc[j] > best + 1e-6:                 # replacing is better
            wt.pop(i, None); wt[j] = 1.0; sel[pos] = j; cur = base + X[j]; best = sc[j]; idle = 0
        else:
            idle += 1
        pos += 1
    return sel, wt


def search_multi(C, keys, a, init=None, init_w=None):
    """search() with a wall-clock budget of --time-budget minutes that covers EVERYTHING (the first local search and the restarts).
    - the first search() continues from init (polish) or starts from scratch; if the budget ends before it converges, the portfolio found so
      far is returned (always valid, never worse than init) and the next polish round continues from it - this is how a big portfolio is
      built incrementally over several short runs;
    - if the first search converges early, the remaining time is used for iterated local search: drop a few random members, force 1-3 random
      picks from the top candidates, re-run forward selection + refinement, keep the result only if it beats the best so far.
    --time-budget 0 = no limit (old behaviour: run the first search to its end, no restarts)."""
    X = C.astype(np.float64)
    t_end = time.time() + a.time_budget * 60 if a.time_budget > 0 else None
    sel, wt = search(C, keys, a, init, init_w, X=X, t_end=t_end)
    if t_end is None:
        return sel, wt
    if time.time() >= t_end:
        print(f'multi-start: the {a.time_budget:g} min budget ended inside the first search (portfolio not yet at a local optimum; '
              f'it is saved and the next round continues)', flush=True)
        return sel, wt
    rng = np.random.default_rng(a.seed)

    def val(s, w):
        return float(score_rows(sum(X[i] * w[i] for i in s)[None, :], a.objective)[0])

    best_sel, best_w, best_s = list(sel), dict(wt), val(sel, wt)
    print(f'multi-start: first local optimum {best_s:.4f} ({len(best_sel)} members), searching {int(t_end - time.time())}s more for better ...', flush=True)
    it = fails = 0
    while time.time() < t_end:
        it += 1
        kmax = max(1, min(len(best_sel) - 1, 3 + fails // 5))        # perturbation grows when stuck
        k = int(rng.integers(1, kmax + 1)) if len(best_sel) > 1 else 0
        order = [int(i) for i in rng.permutation(best_sel)]
        keep = order[k:]
        s2, w2 = search(C, keys, a, init=keep or None, init_w={i: best_w[i] for i in keep}, X=X,
                        kick=int(rng.integers(1, 4)), rng=rng, rand_top=int(rng.choice([10, 30, 100])), t_end=t_end)
        v = val(s2, w2)
        if v > best_s + 1e-9:
            best_sel, best_w, best_s, fails = s2, w2, v, 0
            print(f'  [{it}] improved -> {v:.4f} ({len(s2)} members, {max(0, int(t_end - time.time()))}s left)', flush=True)
        else:
            fails += 1
    print(f'multi-start done: {it} restarts, best {best_s:.4f}', flush=True)
    return best_sel, best_w


def tune_weights(C, sel, a, grid=(0.5, 1.0, 1.5), w0=None):
    w = {i: float((w0 or {}).get(i, 1.0)) for i in sel}
    X = C.astype(np.float64)
    cur = sum(X[i] * w[i] for i in sel)
    best = score_rows(cur[None, :], a.objective)[0]
    imp = True
    while imp:
        imp = False
        for i in sel:
            for g in grid:
                if g == w[i]:
                    continue
                c2 = cur + X[i] * (g - w[i])
                s = score_rows(c2[None, :], a.objective)[0]
                if s > best + 1e-6:
                    best, cur, w[i], imp = s, c2, g, True
    return w


def describe(p):
    c = p.cumsum()
    return dict(months=len(p), win_pct=round(float((p > 0).mean() * 100), 1), losing_months=int((p <= 0).sum()),
                total=round(float(p.sum()), 1), mean=round(float(p.mean()), 2), median=round(float(np.median(p)), 2),
                worst=round(float(p.min()), 2), best=round(float(p.max()), 1),
                max_dd=round(float((c - np.maximum.accumulate(c)).min()), 1),
                sortino=round(float(score_rows(p[None, :], 'sortino')[0]), 2))


def report(keys, CF, ns, a, idx, sel=None, w=None):
    """STEP 1 (selection, no filter) + STEP 2 (filters on the final portfolio) + write csv files.
    sel / w given -> the portfolio is already decided (polish mode), only the report is produced."""
    if sel is None:
        sel, _ = search_multi(CF[series_key(a)], keys, a)
        w = tune_weights(CF[series_key(a)], sel, a) if a.tune_weights else {i: 1.0 for i in sel}
    rows = []
    for i in sel:
        s = CF['none'][i].astype(np.float64)
        rows.append(dict(file=keys[i][0], coin=keys[i][1], direction=keys[i][2], session=keys[i][3], weight=w[i],
                         trades=int(ns[i]), alone_total=round(float(s.sum()), 1),
                         alone_win_pct=round(float((s > 0).mean() * 100), 1), alone_worst=round(float(s.min()), 2)))
    sd = pd.DataFrame(rows)
    sd.to_csv(os.path.join(a.out, 'selected.csv'), index=False)
    print(f'\n== selected portfolio ({len(sel)} members, whole period, no filter) ==')
    print(sd.to_string(index=False))

    print('\n== filters applied to the final portfolio ==')
    res, series = [], {}
    for f in FILTERS:
        P = sum(CF[f][i].astype(np.float64) * w[i] for i in sel)
        series[f] = P
        d = describe(P); d['filter'] = f
        if a.objective in LEV_OBJ:
            d['score'] = round(float(score_rows(sum(CF['day'][i].astype(np.float64) * w[i] for i in sel)[None, :], a.objective)[0]), 2) if f == 'none' else np.nan
        else:
            d['score'] = round(float(score_rows(P[None, :], a.objective)[0]), 2)
        d['best_month_share'] = round(float(P.max() / P.sum()), 2) if P.sum() > 0 else None
        res.append(d)
    R = pd.DataFrame(res).set_index('filter')
    print(R.to_string())
    best_f = R.score.idxmax()
    if a.objective in LEV_OBJ:
        D = lev_detail(sum(CF['day'][i].astype(np.float64) * w[i] for i in sel)[None, :])
        dep, lev, tot = float(D['depth'][0]), float(D['lev'][0]), float(D['total'][0])
        print(f"\n== leverage metric (no filter, daily series) ==\n   max monthly depth {-dep:.2f} | leverage = min({LEV_CAP:g}, {LEV_K:g}/depth) = {lev:.2f} | total profit {tot:.1f} | total x leverage {tot * lev:.0f}")
        md = pd.DataFrame({'profit': D['pm'][0], 'depth': D['mdep'][0]}, index=idx.astype(str))
        md.index.name = 'month'
        md.round(3).to_csv(os.path.join(a.out, 'monthly_depth.csv'))
        if a.objective == 'combo':
            Q = combo_parts(sum(CF['day'][i].astype(np.float64) * w[i] for i in sel)[None, :])
            print(f"   COMBO parts: W (profitable months) {Q['W'][0]*100:.1f}%  ^{COMBO_WIN_POW:g} = {Q['W'][0]**COMBO_WIN_POW:.3f} | "
                  f"S (spread; best month {Q['share'][0]*100:.1f}% of total, cap {CAP*100:.0f}%) = {Q['S'][0]:.3f} | leverage x total = {tot * lev:.0f}"
                  f"  ->  score {Q['score'][0]:.0f}")
        if a.objective == 'mm':
            Q = mm_parts(sum(CF['day'][i].astype(np.float64) * w[i] for i in sel)[None, :])
            print(f"   MM parts: peak-to-trough drawdown (whole history, x{MM_DD_FIX:g}, extra cost {MM_STRESS:g}%/trade) {Q['dd'][0]:.2f} points | size per trade = "
                  f"{MM_SAFETY:g} x {MM_LOSS:g} / dd = {Q['size'][0]:.0f} USDT | profit at that size {Q['profit'][0]:.0f} USDT | W (profitable months) {Q['W'][0]*100:.1f}% ^{COMBO_WIN_POW:g} = "
                  f"{Q['W'][0]**COMBO_WIN_POW:.3f} | S (best month {Q['share'][0]*100:.1f}% of total, cap {CAP*100:.0f}%) = {Q['S'][0]:.3f} | size factor {Q['vol'][0]:.2f}  ->  score {Q['score'][0]:.0f}")
        print(f"   months with depth < -1: {(md.depth < -1).sum()} | < -5: {(md.depth < -5).sum()} | worst month profit {md.profit.min():.2f}")
    R.to_csv(os.path.join(a.out, 'filters_compare.csv'))
    pd.DataFrame({f: series[f] for f in FILTERS}, index=idx.astype(str)).to_csv(os.path.join(a.out, 'portfolio_monthly_by_filter.csv'))
    print(f"\nBEST FILTER: {best_f}   (highest score; win% {R.loc[best_f, 'win_pct']}, total {R.loc[best_f, 'total']}, "
          f"worst month {R.loc[best_f, 'worst']})")
    print({'none': 'no filter', 'both': 'drop if BTC 30d > +30% or coin 30d > +25%', 'btc': 'drop if BTC 30d > +30%',
           'coin': 'drop if coin 30d > +25%'}[best_f])
    P = series[best_f]
    yy = pd.Series(P, index=idx).groupby(idx.year).agg(total='sum', win_pct=lambda x: (x > 0).mean() * 100).round(1)
    print(yy.T.to_string())
    print(f'\nfiles written to {a.out}/')


# ---------------------------------------------------------------- polish: improve an already found portfolio
SEED_IN_REPO = os.path.join('analysis_results', 'pool_search_results.tar.gz.enc')
POLISHED_IN_REPO = os.path.join('analysis_results', 'pool_search_polished.tar.gz.enc')   # written by every polish run
TAG_DIR_IN_REPO = os.path.join('analysis_results', 'pool_matrix')                         # one result file per matrix config (--tag)


def tag_result_path(tag):
    """result archive of one matrix config: analysis_results/pool_matrix/<tag>.tar.gz.enc (written by the workflow, read here by polish)"""
    return os.path.join(TAG_DIR_IN_REPO, f'{_safe(tag)}.tar.gz.enc')


def load_seed(a):
    """selected.csv of the portfolio to continue from: --polish-from (a csv file), else the result of the previous polish run
    (analysis_results/pool_search_polished.tar.gz.enc), else the main search result (analysis_results/pool_search_results.tar.gz.enc).
    So every polish run continues where the last polish run stopped."""
    if a.polish_from:
        return pd.read_csv(a.polish_from)
    p = os.path.join(a.repo_dir, SEED_IN_REPO)
    q = os.path.join(a.repo_dir, POLISHED_IN_REPO)
    t = os.path.join(a.repo_dir, tag_result_path(a.tag)) if a.tag else None
    if t and os.path.isfile(t):                           # matrix config: continue from ITS OWN previous result
        p = t
        print(f'polish: continuing from the previous result of tag "{a.tag}" ({tag_result_path(a.tag)})', flush=True)
    elif os.path.isfile(q):
        p = q
        print('polish: continuing from the previous polish result (pool_search_polished.tar.gz.enc)', flush=True)
    elif os.path.isfile(p):
        print('polish: no previous polish result yet - starting from the main search result (pool_search_results.tar.gz.enc)', flush=True)
    if not os.path.isfile(p):
        sys.exit(f'polish: no saved portfolio found ({p}); pass --polish-from selected.csv or run the search first')
    with open(p, 'rb') as f:
        raw = _dec_bytes(f.read(), a.password)
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:gz') as tf:
        m = next((x for x in tf.getmembers() if os.path.basename(x.name) == 'selected.csv'), None)
        if m is None:
            sys.exit('polish: selected.csv is not inside the saved results archive')
        return pd.read_csv(io.BytesIO(tf.extractfile(m).read()))


def tag_first_round(a):
    """matrix config (--tag) with --polish whose own result archive does not exist yet -> True (the first round must be a normal search,
    otherwise polish would start from an unrelated global portfolio)"""
    return bool(a.tag) and bool(a.repo_dir) and not os.path.isfile(os.path.join(a.repo_dir, tag_result_path(a.tag)))


def polish_mode(a, keys, CF, ns, idx):
    seed = load_seed(a)
    pos = {k: i for i, k in enumerate(keys)}
    init, w0, lost = [], {}, []
    for r in seed.itertuples(index=False):
        k = (str(r.file), str(r.coin), str(r.direction), str(r.session))
        if k in pos and pos[k] not in init:
            init.append(pos[k]); w0[pos[k]] = float(getattr(r, 'weight', 1.0))
        else:
            lost.append(k)
    print(f'polish: saved portfolio has {len(seed)} members, {len(init)} found among the candidates')
    if lost:
        print(f'  ! {len(lost)} members no longer exist as candidates (data / params changed) and are dropped: ' + '; '.join('/'.join(k) for k in lost[:10]))
    if not init:
        sys.exit('polish: none of the saved members exist among the candidates')
    X = CF[series_key(a)].astype(np.float64)
    before = sum(X[i] * w0[i] for i in init)
    s0 = float(score_rows(before[None, :], a.objective)[0])
    sel, w = search_multi(CF[series_key(a)], keys, a, init=init, init_w=w0)
    if a.tune_weights:
        w = tune_weights(CF[series_key(a)], sel, a, w0=w)
    after = sum(X[i] * w[i] for i in sel)
    s1 = float(score_rows(after[None, :], a.objective)[0])
    print(f'\n== polish ({a.objective}): score {s0:.3f} -> {s1:.3f}   ({len(init)} -> {len(sel)} members) ==')
    ch = []
    for i in init:
        if i not in sel:
            ch.append(dict(change='removed', file=keys[i][0], coin=keys[i][1], direction=keys[i][2], session=keys[i][3], weight=w0[i]))
        elif abs(w[i] - w0[i]) > 1e-9:
            ch.append(dict(change='weight', file=keys[i][0], coin=keys[i][1], direction=keys[i][2], session=keys[i][3], weight=w[i]))
    for i in sel:
        if i not in init:
            ch.append(dict(change='added', file=keys[i][0], coin=keys[i][1], direction=keys[i][2], session=keys[i][3], weight=w[i]))
    os.makedirs(a.out, exist_ok=True)
    cd = pd.DataFrame(ch, columns=['change', 'file', 'coin', 'direction', 'session', 'weight'])
    cd.to_csv(os.path.join(a.out, 'polish_changes.csv'), index=False)
    print(cd.to_string(index=False) if len(cd) else 'no change: the saved portfolio is already a local optimum for this objective')
    report(keys, CF, ns, a, idx, sel=sel, w=w)


# ---------------------------------------------------------------- incremental pipeline: plan
def params_key(a):
    """Changes whenever a cached candidate would come out different (fee / min-trades / period / regime data / logic)."""
    with open(a.regime, 'rb') as f:
        rh = hashlib.sha256(f.read()).hexdigest()
    s = f'v{CACHE_VERSION}|fee={a.fee:.8f}|min={a.min_trades}|{a.start}|{a.end}|{rh}'
    return hashlib.sha256(s.encode()).hexdigest()[:8]


def _git_ls(repo, sub):
    """[(blob_sha, path)] of every file under <sub>/ at HEAD. Needs only tree objects (works on --filter=blob:none clones)."""
    out = subprocess.run(['git', '-C', repo, 'ls-tree', '-r', '-z', 'HEAD', '--', sub],
                         capture_output=True, check=True).stdout.decode('utf-8', 'surrogateescape')
    rows = []
    for rec in out.split('\0'):
        if not rec:
            continue
        meta, path = rec.split('\t', 1)
        rows.append((meta.split()[2], path))
    return rows


def make_plan(a):
    pk = params_key(a)
    sources, seen = [], set()
    for sha, path in sorted(_git_ls(a.repo_dir, SOURCE_DIR_IN_REPO), key=lambda r: r[1]):
        if not path.endswith('.enc'):
            continue
        name = _name(path)
        if name in seen:                                   # two .enc in one folder -> keep names unique
            name = f'{name}~{re.sub(r"[.]enc$", "", os.path.basename(path))}'
        seen.add(name)
        sources.append(dict(name=name, path=path, sha=sha, cache=f'{_safe(name)}__{sha[:12]}__{pk}.npz.enc'))
    # کش‌ها از روی دیسک خوانده می‌شوند (آرشیو pool_cache/ قبلاً با modules/pool_cache.sh در <repo>/pool_candidates باز شده)
    cdir = os.path.join(a.repo_dir, CACHE_DIR_IN_REPO)
    present = {f: f'{CACHE_DIR_IN_REPO}/{f}' for f in (os.listdir(cdir) if os.path.isdir(cdir) else [])}
    expected = {s['cache'] for s in sources}
    pending = [s for s in sources if s['cache'] not in present]
    # کش‌های ترکیب‌های دیگر fee/min_trades/end (params-key متفاوت) تا وقتی sha منبعشان هنوز درست است «کهنه» نیستند؛
    # ماتریکس چند ترکیب را هم‌زمان لازم دارد و ساخت کش یک ترکیب نباید کش ترکیب‌های دیگر را پاک کند.
    # فقط کش‌هایی که منبعشان عوض/حذف شده، یا فایل نامعتبر، یا بیش از سقف --keep-keys ترکیب باشند حذف می‌شوند
    # (حذف اشتباه بی‌خطر است: pool-prebuild همان ترکیب را خودکار دوباره می‌سازد).
    sha_of = {_safe(s['name']): s['sha'][:12] for s in sources}
    stale, other = [], {}
    for b, p in present.items():
        if not b.endswith('.npz.enc') or b in expected:
            continue
        m = _CACHE_RE.match(b)
        if m and m['pk'] != pk and sha_of.get(m['name']) == m['sha']:
            other.setdefault(m['pk'], []).append(p)
        else:
            stale.append(p)
    keep = set(sorted(other, key=lambda k: (-len(other[k]), k))[:max(0, getattr(a, 'keep_keys', 16) - 1)])
    for k, files in other.items():
        if k not in keep:
            stale += files
    stale = sorted(stale)
    return dict(params_key=pk, sources=sources, pending=pending, stale=stale, cached=len(sources) - len(pending))


def plan_mode(a):
    pl = make_plan(a)
    os.makedirs(a.queue_dir, exist_ok=True)
    run = pl['pending'][:a.max_files]
    n_chunks = (len(run) + a.chunk_size - 1) // a.chunk_size
    for i in range(n_chunks):
        json.dump(run[i * a.chunk_size:(i + 1) * a.chunk_size], open(os.path.join(a.queue_dir, f'chunk_{i}.json'), 'w'))
    summary = dict(params_key=pl['params_key'], sources=len(pl['sources']), cached=pl['cached'],
                   pending_total=len(pl['pending']), run_files=len(run), chunk_count=n_chunks,
                   pending_names=[s['name'] for s in pl['pending']], stale=pl['stale'])
    json.dump(summary, open(os.path.join(a.queue_dir, 'plan.json'), 'w'))
    print(f"plan: params_key={pl['params_key']}  sources={len(pl['sources'])}  cached={pl['cached']}  "
          f"pending={len(pl['pending'])}  this run={len(run)} files in {n_chunks} chunks  stale caches={len(pl['stale'])}")


# ---------------------------------------------------------------- incremental pipeline: build
def _build_one(args):
    item, local, password, fee, ret, month_index, min_trades, pk, cache_dir = args
    try:
        res = _one_file_raw((local, password, fee, ret, month_index, min_trades))
    except Exception as e:
        print(f"  ! {item['name']}: {e}", file=sys.stderr)
        return item['name'], f'error: {e}', 0
    T = len(month_index)
    td = day_axis(month_index)[1]
    arrays = {f: (np.vstack([r[1][f] for r in res]) if res else np.zeros((0, td if f == 'day' else T), np.float32)) for f in FILTERS + ['day']}
    meta = dict(name=item['name'], src_sha=item['sha'], params_key=pk, months=T, candidates=len(res), version=CACHE_VERSION)
    buf = io.BytesIO()
    np.savez_compressed(buf, keys=np.array([json.dumps(list(r[0])) for r in res], dtype='U'),
                        ns=np.array([r[2] for r in res], dtype=np.int64), meta=np.array(json.dumps(meta)), **arrays)
    with open(os.path.join(cache_dir, item['cache']), 'wb') as f:
        f.write(_enc_bytes(buf.getvalue(), password))
    return item['name'], 'ok', len(res)


def build_mode(a, idx):
    manifest = json.load(open(a.manifest))
    pk = params_key(a)
    os.makedirs(a.cache_dir, exist_ok=True)
    ret = load_returns(a.regime)
    jobs, failed = [], []
    for it in manifest:
        if it['cache'].split('__')[-1] != f'{pk}.npz.enc':
            sys.exit(f"manifest item {it['name']} was planned with a different params key than the current arguments")
        local = os.path.join(a.data, it['path'])
        if os.path.isfile(local):
            jobs.append((it, local, a.password, a.fee, ret, idx, a.min_trades, pk, a.cache_dir))
        else:
            print(f"  ! {it['name']}: source file missing ({local})", file=sys.stderr)
            failed.append(it['name'])
    with ProcessPoolExecutor(a.jobs) as ex:
        for name, status, n in ex.map(_build_one, jobs):
            print(f'  {name}: {status} ({n} candidates)')
            if status != 'ok':
                failed.append(name)
    tag = os.path.splitext(os.path.basename(a.manifest))[0]
    json.dump(sorted(failed), open(os.path.join(a.cache_dir, f'_failed_{tag}.json'), 'w'))
    print(f'build: {len(manifest) - len(failed)} ok, {len(failed)} failed')


# ---------------------------------------------------------------- incremental pipeline: search
def only_strategies(keys, CF, ns, a):
    """--only-strategies FILE: the candidate pool is limited to the strategies named in FILE (one name per line, '#' comments and blank lines ignored; commas also split;
    the usual suffixes _trades / .enc / .json are tolerated).  Everything else is never a candidate.  The caches are not touched.  -> keys, CF, ns"""
    path = getattr(a, 'only_strategies', '')
    if not path:
        return keys, CF, ns
    names = set()
    for line in open(path, encoding='utf-8'):
        line = line.split('#', 1)[0]
        for t in line.replace(';', ',').split(','):
            t = t.strip().strip('"\'')
            for suf in ('.enc', '.json', '_trades'):
                if t.endswith(suf):
                    t = t[:-len(suf)]
            if t:
                names.add(t)
    have = {k[0] for k in keys}
    keep = np.array([k[0] in names for k in keys])
    missing = sorted(names - have)
    print(f'only-strategies {path}: {len(names)} names, {len(names) - len(missing)} found in the data; {int(keep.sum())} of {len(keys)} candidates stay'
          + (f'; NOT FOUND: {", ".join(missing[:15])}' + (' ...' if len(missing) > 15 else '') if missing else ''), flush=True)
    if not keep.any():
        sys.exit('only-strategies: none of the listed strategies exists in the candidate data')
    os.makedirs(a.out, exist_ok=True)
    json.dump(dict(file=path, listed=len(names), found=len(names) - len(missing), missing=missing), open(os.path.join(a.out, 'only_strategies.json'), 'w'))
    return [k for k, ok in zip(keys, keep) if ok], {f: v[keep] for f, v in CF.items()}, np.asarray(ns)[keep]


def wf_slice(keys, CF, ns, idx, a):
    """--wf-end: cut months and days after the month a.wf_end off the candidate matrices (see docstring).  Returns keys, CF, ns, idx."""
    global DAY_STARTS
    if not getattr(a, 'wf_end', ''):
        return keys, CF, ns, idx
    E = pd.Period(a.wf_end, 'M')
    k = int((idx <= E).sum())
    if k < 1:
        sys.exit(f'--wf-end {a.wf_end} is before the first month of the data ({idx[0]})')
    if k >= len(idx):
        print(f'wf: --wf-end {a.wf_end} is the last month of the data - nothing is cut', flush=True)
        return keys, CF, ns, idx
    cut = int(DAY_STARTS[k])                                  # number of days in the months before month k
    CF = {f: (v[:, :cut] if f == 'day' else v[:, :k]) for f, v in CF.items()}
    idx = idx[:k]
    DAY_STARTS = DAY_STARTS[:k]
    nz = (CF['day'] != 0).sum(1)
    keep = nz >= max(1, a.min_trades)
    print(f'wf: history cut at {a.wf_end} ({k} months, {cut} days); candidates with >= {max(1, a.min_trades)} exit-days inside it: {int(keep.sum())} of {len(keys)}', flush=True)
    if keep.sum() == 0:
        sys.exit('wf: no candidate has enough trades inside the cut history')
    keys = [kk for kk, ok in zip(keys, keep) if ok]
    CF = {f: v[keep] for f, v in CF.items()}
    return keys, CF, nz[keep].astype(np.int64), idx


# ---------------------------------------------------------------- candidate POOL definition (--unit / --coins)
UNITS = ('full', 'strat', 'strat_coin', 'strat_sess')


def unit_pools(keys, CF, ns, a):
    """_unit_pools + --min-edge: only candidates whose mean result per trade (net, in percent, on the history the search sees) is >= a.min_edge stay in a pool"""
    nd = int(getattr(a, 'drop_worst_coins', 0) or 0)
    if nd > 0:     # leak-free coin filter: the nd coins with the lowest mean result per trade ON THE HISTORY THE SEARCH SEES are left out (wf_eval reads dropped_coins.json)
        ns_ = np.asarray(ns)
        base_ = np.array([k[3] == 'all' for k in keys])
        base_ = base_ if base_.any() else np.ones(len(keys), bool)
        coin_ = np.array([k[1] for k in keys])
        tot = {c: (CF['none'][base_ & (coin_ == c)].sum(), max(1, ns_[base_ & (coin_ == c)].sum())) for c in sorted(set(coin_[base_]))}
        mean = {c: t / n for c, (t, n) in tot.items()}
        worst = sorted(mean, key=mean.get)[:nd]
        print(f'drop-worst-coins {nd}: ' + ', '.join(f'{c} {mean[c]:.3f}' for c in sorted(mean, key=mean.get)) + f'  -> dropped {worst}', flush=True)
        os.makedirs(a.out, exist_ok=True)
        json.dump(worst, open(os.path.join(a.out, 'dropped_coins.json'), 'w'))
        kp = np.array([c not in worst for c in coin_])
        keys, ns = [k for k, ok in zip(keys, kp) if ok], ns_[kp]
        CF = {f: v[kp] for f, v in CF.items()}
    pools = _unit_pools(keys, CF, ns, a)
    E = float(getattr(a, 'min_edge', 0) or 0)
    PM = float(getattr(a, 'min_pos_months', 0) or 0)
    if E <= 0 and PM <= 0:
        return pools
    out = []
    for name, k, C, n in pools:
        n = np.asarray(n)
        edge = C['none'].sum(1).astype(np.float64) / np.maximum(n, 1)
        keep = edge >= E
        if PM > 0:     # consistency: share of the months with a result that were positive
            mm_ = C['none']
            keep &= ((mm_ > 0).sum(1) / np.maximum((mm_ != 0).sum(1), 1)) >= PM
        print(f'min-edge {E}: pool "{name or "all"}": {int(keep.sum())} of {len(k)} candidates have a mean result per trade >= {E}%', flush=True)
        if keep.sum() == 0:
            print('min-edge: no candidate passes - the best one by edge is kept so that a basket exists (flagged in edge.json)', flush=True)
            keep = edge >= edge.max()
            json.dump(dict(none_passed=True, best_edge=float(edge.max())), open(os.path.join(a.out, 'edge.json'), 'w'))
        out.append((name, [kk for kk, ok in zip(k, keep) if ok], {f: v[keep] for f, v in C.items()}, n[keep]))
    return out


def _unit_pools(keys, CF, ns, a):
    """--unit changes ONLY what a candidate (a member of a basket) is; the search itself is unchanged.  The caches are not rebuilt: the monthly and daily
    series are sums, so coarser candidates are made here by adding the fine ones.
        full        strategy x coin x direction x session   (the usual pool; this function does nothing)
        strat       one candidate per strategy file: all coins, both directions, all hours   (key: file,*,*,all)
        strat_coin  one candidate per strategy x coin: both directions, all hours   (key: file,coin,*,all)
        strat_sess  one candidate per strategy x session: all coins, both directions   (key: file,*,*,session)
    --coins BTC,ETH,..  (with strat or strat_sess): ONE SEPARATE POOL (and basket) per coin; every pool only holds that coin's trades.
    strat / strat_coin are built from the session 'all' pieces (they already hold every hour; adding the other sessions too would count a trade twice).
    A piece exists only if it had >= --min-trades trades, so a merged candidate can miss a few thin pieces (this is the same rule as for the full pool).
    -> list of (pool name or '', keys, CF, ns)"""
    if a.unit == 'full':
        return [('', keys, CF, ns)]
    coins = [c for c in a.coins.split(',') if c]
    if coins and a.unit not in ('strat', 'strat_sess'):
        sys.exit('--coins needs --unit strat or strat_sess')
    sess = np.array([k[3] for k in keys])
    coin_of = np.array([k[1] for k in keys])

    def one(mask, name):
        sel = np.where(mask)[0]
        if len(sel) == 0:
            return None
        ids, gk = {}, []
        for i in sel:
            f, c, _, s_ = keys[i]
            cc = name if name else ('*' if a.unit in ('strat', 'strat_sess') else c)
            g = (f, cc, '*', s_ if a.unit == 'strat_sess' else 'all')
            gk.append(ids.setdefault(g, len(ids)))
        gid = np.array(gk)
        order = np.argsort(gid, kind='stable')
        starts = np.flatnonzero(np.r_[True, np.diff(gid[order]) != 0])
        nk = [None] * len(ids)
        for g, j in ids.items():
            nk[j] = g
        newCF = {f: np.add.reduceat(v[sel][order], starts, axis=0) for f, v in CF.items()}
        nn = np.add.reduceat(np.asarray(ns)[sel][order], starts).astype(np.int64)
        keep = nn >= max(1, a.min_trades)
        return [k for k, ok in zip(nk, keep) if ok], {f: v[keep] for f, v in newCF.items()}, nn[keep]

    base = np.ones(len(keys), bool) if a.unit == 'strat_sess' else (sess == 'all')
    out = []
    for c in (coins or ['']):
        r = one(base & ((coin_of == c) if c else True), c)
        if r is None or len(r[0]) == 0:
            print(f'unit {a.unit}: pool "{c or "all coins"}" has no candidates - skipped', flush=True)
            continue
        print(f'unit {a.unit}: pool "{c or "all coins"}": {len(r[0])} candidates (from {int((base & ((coin_of == c) if c else True)).sum())} fine ones)', flush=True)
        out.append((c, *r))
    if not out:
        sys.exit('no candidates in any pool')
    return out


def baseline_pick(keys, a):
    """--baseline: NO search, the control group of the walk-forward test.  random = a random basket of the same shape as the searched one (--max-members members,
    at most --max-per-file per file, one candidate per file/coin/direction, drawn with --seed), all = every candidate; weights 1.  -> (sel, w)"""
    n = len(keys)
    if a.baseline == 'all':
        sel = list(range(n))
    else:
        rng = np.random.default_rng(a.seed)
        sel, cnt, used = [], {}, set()
        for i in rng.permutation(n):
            f, fk = keys[i][0], keys[i][:3]
            if cnt.get(f, 0) >= a.max_per_file or fk in used:
                continue
            cnt[f] = cnt.get(f, 0) + 1; used.add(fk); sel.append(int(i))
            if len(sel) >= a.max_members:
                break
    print(f'baseline {a.baseline}: {len(sel)} of {n} candidates, no search', flush=True)
    return sel, {i: 1.0 for i in sel}


# ---------------------------------------------------------------- market regime in the formation of the basket (--regime-mode)
def btc_bull_state(regime_path):
    """BTC regime by date: True = close above its 200-day average (bull), False = below (bear); NaN while the average does not exist yet"""
    r = pd.DataFrame(json.load(open(regime_path))['regimes'])
    b = r[r.coin == 'BTCUSDT'].copy()
    b['d'] = pd.to_datetime(b.as_of_date)
    b = b.sort_values('d').set_index('d')
    st = (b.close > b.ma200).astype(float)
    st[b.ma200.isna()] = np.nan
    return st


def regime_of_months(regime_path, months):
    """regime of every month = state of BTC (close vs MA200) on the LAST DAY BEFORE the month starts (known before any trade of the month) -> list of 'bull' / 'bear' / None"""
    st = btc_bull_state(regime_path)
    out = []
    for m in months:
        x = st.loc[:(m - 1).end_time.normalize()].dropna()
        out.append(None if len(x) == 0 else ('bull' if x.iloc[-1] > 0 else 'bear'))
    return out


def regime_slice(keys, CF, ns, idx, a):
    """--regime-mode same|bull|bear (needs --wf-end): the basket of the test month is formed ONLY on the history months of one regime:
    same = the regime of the test month (known at the end of the month before), bull / bear = that regime whatever the test month is.
    The monthly and the daily series are cut to those months (the drawdown / months-share / spread of the objective are then those of that regime).
    Fewer than REGIME_MIN_MONTHS months of that regime in the history -> the whole history is used (flagged in regime.json).  The size per trade (money
    management) is still taken from the whole history - that is the conservative choice."""
    global DAY_STARTS
    if not a.regime_mode:
        return keys, CF, ns, idx
    if not a.wf_end:
        sys.exit('--regime-mode needs --wf-end')
    test = idx[-1] + 1
    regs = regime_of_months(a.regime, list(idx) + [test])
    test_reg = regs[-1]
    target = a.regime_mode if a.regime_mode in ('bull', 'bear') else test_reg
    sel = [i for i in range(len(idx)) if regs[i] is not None and regs[i] == target]
    fb = target is None or len(sel) < REGIME_MIN_MONTHS
    info = dict(test_month=str(test), regime_test=test_reg, regime_train=target, train_months_regime=len(sel), history_months=len(idx), fallback_all_history=bool(fb))
    print(f'regime: test month {test} is {test_reg}; basket formed on {len(sel)} of {len(idx)} history months of regime {target}' + ('  -> TOO FEW, whole history used' if fb else ''), flush=True)
    os.makedirs(a.out, exist_ok=True)
    json.dump(info, open(os.path.join(a.out, 'regime.json'), 'w'))
    if fb:
        return keys, CF, ns, idx
    ends = np.append(DAY_STARTS, CF['day'].shape[1])
    cols = np.concatenate([np.arange(ends[i], ends[i + 1]) for i in sel])
    lens = np.array([ends[i + 1] - ends[i] for i in sel])
    CF = {f: (v[:, cols] if f == 'day' else v[:, sel]) for f, v in CF.items()}
    DAY_STARTS = np.concatenate([[0], np.cumsum(lens)[:-1]]).astype(DAY_STARTS.dtype)
    nz = (CF['day'] != 0).sum(1)
    keep = nz >= max(1, a.min_trades)
    if not keep.any():
        sys.exit('regime: no candidate has enough trades in the months of that regime')
    return [k for k, ok in zip(keys, keep) if ok], {f: v[keep] for f, v in CF.items()}, nz[keep].astype(np.int64), idx[sel]


REGIME_MIN_MONTHS = 12


def take_months(CF, sel):
    """columns of the months `sel` (indices, ascending) of every matrix; returns (CF2, DAY_STARTS2) - DAY_STARTS itself is NOT changed"""
    ends = np.append(DAY_STARTS, CF['day'].shape[1])
    cols = np.concatenate([np.arange(ends[i], ends[i + 1]) for i in sel])
    lens = np.array([ends[i + 1] - ends[i] for i in sel])
    CF2 = {f: (v[:, cols] if f == 'day' else v[:, sel]) for f, v in CF.items()}
    return CF2, np.concatenate([[0], np.cumsum(lens)[:-1]]).astype(DAY_STARTS.dtype)


def window_slice(keys, CF, ns, idx, a):
    """--wf-window N: only the last N months of the (already cut) history are used for the search (ROLLING window instead of the expanding one)."""
    global DAY_STARTS
    N = int(getattr(a, 'wf_window', 0) or 0)
    if N <= 0 or len(idx) <= N:
        return keys, CF, ns, idx
    sel = list(range(len(idx) - N, len(idx)))
    CF, DAY_STARTS = take_months(CF, sel)
    nz = (CF['day'] != 0).sum(1)
    keep = nz >= max(1, a.min_trades)
    print(f'window: last {N} months ({idx[sel[0]]}..{idx[-1]}); candidates with >= {max(1, a.min_trades)} exit-days inside it: {int(keep.sum())} of {len(keys)}', flush=True)
    if not keep.any():
        sys.exit('window: no candidate has enough trades inside the window')
    return [k for k, ok in zip(keys, keep) if ok], {f: v[keep] for f, v in CF.items()}, nz[keep].astype(np.int64), idx[sel]


def bag_select(keys, CF, ns, a, idx):
    """--bagging K: K independent searches, each on a random --bag-frac of the history MONTHS (so they really differ), each with 1/K of the time budget.
    A candidate stays in the basket only if it was chosen in at least half of the K searches; its weight is the mean of the tuned weights it got.
    Members that only one lucky search found are dropped.  The result is reported on the whole history.  Returns (sel, w) or None (history too short)."""
    global DAY_STARTS
    L = len(idx)
    K = int(a.bagging)
    m = max(12, int(L * a.bag_frac))
    if L < 24:
        print(f'bagging: only {L} months - too short, normal search', flush=True)
        return None
    save, budget, seed0 = DAY_STARTS, a.time_budget, a.seed
    cnt, wsum, runs = {}, {}, []
    try:
        for b in range(K):
            rng = np.random.default_rng(seed0 * 1000 + b + 1)
            cols = sorted(int(x) for x in rng.choice(L, size=m, replace=False))
            DAY_STARTS = save
            CFb, DAY_STARTS = take_months(CF, cols)
            X = CFb[series_key(a)]
            a.time_budget, a.seed = budget / K, seed0 + b
            sel, _ = search_multi(X, keys, a)
            w = tune_weights(X, sel, a) if a.tune_weights else {i: 1.0 for i in sel}
            runs.append(len(sel))
            for i in sel:
                cnt[i] = cnt.get(i, 0) + 1
                wsum[i] = wsum.get(i, 0.0) + w[i]
            print(f'bagging {b + 1}/{K}: {len(sel)} members on {m} of {L} months', flush=True)
    finally:
        DAY_STARTS, a.time_budget, a.seed = save, budget, seed0
    need = -(-K // 2)
    keep = [i for i, c in sorted(cnt.items(), key=lambda t: -t[1]) if c >= need]
    if not keep:
        keep = [i for i, c in sorted(cnt.items(), key=lambda t: -t[1])][:max(1, int(np.mean(runs)) // 2)]
    print(f'bagging: {len(cnt)} different candidates chosen, {len(keep)} in >= {need} of {K} searches -> basket', flush=True)
    json.dump(dict(bags=K, frac=a.bag_frac, sizes=runs, distinct=len(cnt), kept=len(keep)), open(os.path.join(a.out, 'bagging.json'), 'w'))
    return keep, {i: wsum[i] / cnt[i] for i in keep}


def inner_validate(keys, CF, ns, a, idx):
    """--inner-val F: the basket is SEARCHED on the first (1-F) of the months only; members whose own (weighted) result on the last F of the months is not
    positive are dropped.  Returns (sel, w) for report() on the whole history.  Nothing is dropped if that would empty the basket."""
    global DAY_STARTS
    L = len(idx)
    k = int(L * (1 - a.inner_val))
    if k < 12 or L - k < 3:
        print(f'inner-val: only {L} months - too short, normal search', flush=True)
        return None
    save = DAY_STARTS
    try:
        CFt, DAY_STARTS = take_months(CF, list(range(k)))
        X = CFt[series_key(a)]
        sel, _ = search_multi(X, keys, a)
        w = tune_weights(X, sel, a) if a.tune_weights else {i: 1.0 for i in sel}
    finally:
        DAY_STARTS = save
    val = {i: float(CF['none'][i][k:].astype(np.float64).sum()) * w[i] for i in sel}
    keep = [i for i in sel if val[i] > 0]
    print(f'inner-val: searched on {k} months, validated on the last {L - k}: {len(keep)} of {len(sel)} members survive', flush=True)
    json.dump(dict(train_months=k, val_months=L - k, searched=len(sel), kept=len(keep)), open(os.path.join(a.out, 'innerval.json'), 'w'))
    if not keep:
        keep = sel
    return keep, {i: w[i] for i in keep}


def run_pools(keys, CF, ns, idx, a):
    """build the pool(s) of --unit / --coins and search + report them.  One pool -> exactly the old behaviour (polish allowed).
    Several pools (--coins) -> one basket per coin in <out>/pool_<COIN>/, plus a combined selected.csv (column 'pool') / filters_compare.csv / portfolio_monthly_by_filter.csv
    in <out> (the sum of the coin baskets, every one traded with the same size).  The time budget is shared equally."""
    pools = unit_pools(keys, CF, ns, a)
    if len(pools) == 1 and pools[0][0] == '':
        _, k, C, n = pools[0]
        C = apply_mm_stress(C, n, a)
        if a.baseline:
            sel, w = baseline_pick(k, a)
            return report(k, C, np.array(n), a, idx, sel=sel, w=w)
        if a.bagging and not a.polish and not a.baseline:
            bg = bag_select(k, C, n, a, idx)
            if bg:
                return report(k, C, np.array(n), a, idx, sel=bg[0], w=bg[1])
        if a.inner_val and not a.polish:
            iv = inner_validate(k, C, n, a, idx)
            if iv:
                return report(k, C, np.array(n), a, idx, sel=iv[0], w=iv[1])
        if a.polish and tag_first_round(a):
            print(f'tag "{a.tag}" has no result yet: this first round is a normal search from scratch, the next rounds polish it', flush=True)
            a.polish = False
        if a.polish:
            return polish_mode(a, k, C, np.array(n), idx)
        return report(k, C, np.array(n), a, idx)
    if a.polish:
        print('per-coin pools: --polish is ignored (every pool is searched from scratch)', flush=True)
        a.polish = False
    out0, budget = a.out, a.time_budget
    sels, comps, monthly = [], [], None
    for name, k, C, n in pools:
        a.out = os.path.join(out0, f'pool_{name}')
        a.time_budget = budget / len(pools)
        os.makedirs(a.out, exist_ok=True)
        print(f'\n######## pool {name} ({len(k)} candidates) ########', flush=True)
        C = apply_mm_stress(C, n, a)
        if a.baseline:
            sel, w = baseline_pick(k, a)
            report(k, C, np.array(n), a, idx, sel=sel, w=w)
        else:
            report(k, C, np.array(n), a, idx)
        sd = pd.read_csv(os.path.join(a.out, 'selected.csv')); sd['pool'] = name; sels.append(sd)   # 'pool' LAST: mm_run.sh takes the file names from the first column
        fc = pd.read_csv(os.path.join(a.out, 'filters_compare.csv')); fc['pool'] = name; comps.append(fc)
        pm = pd.read_csv(os.path.join(a.out, 'portfolio_monthly_by_filter.csv'), index_col=0)
        monthly = pm if monthly is None else monthly.add(pm, fill_value=0.0)
    a.out, a.time_budget = out0, budget
    pd.concat(sels).to_csv(os.path.join(out0, 'selected.csv'), index=False)
    pd.concat(comps).to_csv(os.path.join(out0, 'filters_compare.csv'), index=False)
    monthly.to_csv(os.path.join(out0, 'portfolio_monthly_by_filter.csv'))
    print(f'\n== all pools together: {len(pd.concat(sels))} members in {len(pools)} baskets; monthly total {monthly["none"].sum():.1f}')


# ---------------------------------------------------------------- CHAIN: every month starts from the basket of the month before
CHAIN_FIRST_X = 6        # the first month of a chain is searched from scratch with this multiple of the monthly time budget


def selected_frame(keys, CF, ns, sel, w):
    rows = []
    for i in sel:
        s_ = CF['none'][i].astype(np.float64)
        rows.append(dict(file=keys[i][0], coin=keys[i][1], direction=keys[i][2], session=keys[i][3], weight=w[i], trades=int(ns[i]),
                         alone_total=round(float(s_.sum()), 1), alone_win_pct=round(float((s_ > 0).mean() * 100), 1), alone_worst=round(float(s_.min()), 2)))
    return pd.DataFrame(rows)


def run_chain(keys, CF, ns, idx, a):
    """--chain FIRST:LAST (test months, YYYY-MM:YYYY-MM).  For every test month M in turn: the history is cut at M-1 (as --wf-end), and the basket is the basket of
    the month before IMPROVED on the longer history (the same search, started from those members and weights = polish; never worse than the start under the
    objective of the new history).  The first month of the chain is searched from scratch (CHAIN_FIRST_X x the monthly --time-budget).  --time-budget is PER MONTH.
    Writes <out>/chain/<M>/selected.csv for every month (modules/wf_eval.py then sizes and trades each one in its month), and in <out> the union of all members
    as selected.csv (column 'month' last; mm_run.sh downloads the trade files from it) + a summary."""
    global DAY_STARTS
    if a.coins:
        sys.exit('--chain does not work with --coins')
    f0, f1 = a.chain.split(':')
    months = pd.period_range(f0, f1, freq='M')
    full_days, full_idx, budget, seed0, out0 = DAY_STARTS, idx, a.time_budget, a.seed, a.out
    a.polish = False
    prev, rows, allsel, hist = None, [], [], []
    stK, stN = (int(x) for x in a.chain_stable.split('/')) if a.chain_stable else (0, 0)
    for n_m, M in enumerate(months):
        a.wf_end = str(M - 1)
        DAY_STARTS = full_days
        k_, C_, n_, i_ = wf_slice(keys, dict(CF), np.asarray(ns), full_idx, a)
        k_, C_, n_, _ = window_slice(k_, C_, n_, i_, a)
        _, k2, C2, n2 = unit_pools(k_, C_, n_, a)[0]
        C2 = apply_mm_stress(C2, n2, a)
        a.time_budget = budget * (CHAIN_FIRST_X if prev is None else 1)
        a.seed = seed0 + n_m
        pos = {k: i for i, k in enumerate(k2)}
        init = [pos[k] for k in prev if k in pos] if prev else []
        w0 = {pos[k]: w for k, w in prev.items() if k in pos} if prev else {}
        print(f'\n######## chain month {M}: history up to {M - 1}, start from {len(init)} members of the month before ########', flush=True)
        X = C2[series_key(a)]
        s0 = float(score_rows(sum(X[i].astype(np.float64) * w0[i] for i in init)[None, :], a.objective)[0]) if init else None
        sel, w = search_multi(X, k2, a, init=init or None, init_w=w0 or None)
        if a.tune_weights:
            w = tune_weights(X, sel, a, w0=w)
        s1 = float(score_rows(sum(X[i].astype(np.float64) * w[i] for i in sel)[None, :], a.objective)[0])
        if stN:     # stability filter: a member must be in >= K of the last N searched baskets (this one included); the first months keep everything
            cur = {k2[i] for i in sel}
            if len(hist) >= stN - 1:
                st = [i for i in sel if 1 + sum(1 for h in hist[-(stN - 1):] if k2[i] in h) >= stK] if stN > 1 else sel
                if st:
                    sel = st
            hist.append(cur)
        kept = len(set(init) & set(sel))
        print(f'== chain {M}: score {s0 if s0 is None else round(s0, 1)} -> {s1:.1f} | {len(sel)} members, {kept} kept from the month before ==', flush=True)
        d = os.path.join(out0, 'chain', str(M))
        os.makedirs(d, exist_ok=True)
        sf = selected_frame(k2, C2, n2, sel, w)
        sf.to_csv(os.path.join(d, 'selected.csv'), index=False)
        allsel.append(sf.assign(month=str(M)))
        rows.append(dict(month=str(M), members=len(sel), kept_from_previous=kept, score_start=s0, score_end=round(s1, 1)))
        prev = {k2[i]: w[i] for i in sel}
    a.time_budget, a.seed, a.out, DAY_STARTS = budget, seed0, out0, full_days
    U = pd.concat(allsel)
    U.to_csv(os.path.join(out0, 'selected.csv'), index=False)
    S = pd.DataFrame(rows)
    for f in ('filters_compare.csv', 'portfolio_monthly_by_filter.csv', 'chain_summary.csv'):
        S.to_csv(os.path.join(out0, f), index=False)
    print(f"\n== chain done: {len(S)} months, mean kept from the month before {S.kept_from_previous.mean():.1f} of {S.members.mean():.0f} members ==")


def search_mode(a, idx):
    pl = make_plan(a)
    keys, ns, mats, missing = [], [], {f: [] for f in FILTERS + ['day']}, []
    td = day_axis(idx)[1]
    for s in pl['sources']:
        p = os.path.join(a.repo_dir, CACHE_DIR_IN_REPO, s['cache'])
        if not os.path.isfile(p):
            missing.append(s['name'])
            continue
        with open(p, 'rb') as f:
            z = np.load(io.BytesIO(_dec_bytes(f.read(), a.password)), allow_pickle=False)
        if z['none'].shape[1] != len(idx) or 'day' not in z.files or z['day'].shape[1] != td:
            missing.append(s['name'])
            continue
        keys += [tuple(json.loads(k)) for k in z['keys']]
        ns += [int(x) for x in z['ns']]
        for fl in FILTERS + ['day']:
            mats[fl].append(z[fl])
    n_src = len(pl['sources'])
    pct = 100.0 * len(missing) / max(1, n_src)
    print(f'caches loaded: {n_src - len(missing)}/{n_src} source files, {len(keys)} candidates, {len(idx)} months')
    if missing:
        print(f'WARNING: {len(missing)} files have no cache ({pct:.1f}%): ' + ', '.join(missing[:50]) + (' ...' if len(missing) > 50 else ''))
    os.makedirs(a.out, exist_ok=True)
    json.dump(dict(sources=n_src, used=n_src - len(missing), missing=missing, candidates=len(keys), params_key=pl['params_key']),
              open(os.path.join(a.out, 'coverage.json'), 'w'), indent=1)
    if pct > a.max_missing_pct:
        print(f'ERROR: more than {a.max_missing_pct}% of the files are missing - refusing to build a portfolio', file=sys.stderr)
        sys.exit(3)
    if not keys:
        print('ERROR: no candidates at all', file=sys.stderr)
        sys.exit(4)
    keys, CF, ns = only_strategies(keys, {f: np.vstack(v) for f, v in mats.items()}, np.array(ns), a)
    if a.chain:
        return run_chain(keys, CF, ns, idx, a)
    keys, CF, ns, idx = wf_slice(keys, CF, ns, idx, a)
    keys, CF, ns, idx = window_slice(keys, CF, ns, idx, a)
    keys, CF, ns, idx = regime_slice(keys, CF, ns, idx, a)
    run_pools(keys, CF, ns, idx, a)


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--mode', choices=['all', 'plan', 'build', 'search'], default='all')
    ap.add_argument('--password')
    ap.add_argument('--data', help='all: folder tree of *.enc ; build: root so that <data>/<item.path> exists')
    ap.add_argument('--regime')
    ap.add_argument('--fee', type=float, default=0.0)
    ap.add_argument('--out', default='pool_results')
    ap.add_argument('--start', default='2018-01')
    ap.add_argument('--end', default='2026-05')
    ap.add_argument('--jobs', type=int, default=max(1, (os.cpu_count() or 2) - 1))
    ap.add_argument('--min-trades', type=int, default=5, help='min trades for a candidate to exist')
    ap.add_argument('--max-members', type=int, default=25)
    ap.add_argument('--max-per-file', type=int, default=3)
    ap.add_argument('--min-gain', type=float, default=0.01, help='stop adding when objective gain is below this')
    ap.add_argument('--objective', choices=['green', 'sortino', 'sharpe', 'lev', 'combo', 'mm'], default='green',
                    help='green = profitable months - losing months, with a profit-spread penalty (see --max-month-share); '
                         'lev = leverage (LEV_K / worst monthly depth) x spread-aware profit; '
                         'combo = green + lev: (winning months)^p x (profit spread) x (leverage x total profit) (see docstring)')
    ap.add_argument('--combo-win-pow', type=float, default=2.0, help='combo: exponent p of the profitable-months share W')
    ap.add_argument('--mm-loss', type=float, default=90.0, help='mm: target max drawdown of the own money (USDT)')
    ap.add_argument('--mm-safety', type=float, default=0.8, help='mm: the drawdown may use this share of --mm-loss')
    ap.add_argument('--mm-stress', type=float, default=0.01, help='mm: extra cost per trade in percent (the data is already net of the 0.1%% fee)')
    ap.add_argument('--mm-dd-fix', type=float, default=1.1, help='mm: factor on the daily-netted drawdown (daily netting hides up to ~8%% of the trade-by-trade drawdown)')
    ap.add_argument('--mm-min-size', type=float, default=100.0, help='mm: wanted minimum size per trade (USDT); smaller sizes are punished')
    ap.add_argument('--lev-k', type=float, default=90.0, help='lev: leverage = lev-k / max monthly depth')
    ap.add_argument('--lev-cap', type=float, default=100.0, help='lev: maximum leverage')
    ap.add_argument('--lev-clip', type=float, default=2.0, help='lev: monthly profit above (lev-clip x median month) does not count')
    ap.add_argument('--lev-loss-weight', type=float, default=3.0, help='lev: a losing month counts this many times')
    ap.add_argument('--max-month-share', type=float, default=0.25,
                    help='green objective: best month should not exceed this share of the total profit')
    ap.add_argument('--time-budget', type=float, default=0.0,
                    help='wall-clock budget in minutes for the whole search (first local search + randomized restarts); when it ends the best portfolio so far is returned '
                         'and the next polish round continues from it; 0 = no limit')
    ap.add_argument('--unit', choices=list(UNITS), default='full', help='what one candidate is: full (strategy x coin x direction x session) | strat | strat_coin | strat_sess; see unit_pools')
    ap.add_argument('--coins', default='', help='with --unit strat|strat_sess: comma list of coins; one separate pool and basket per coin')
    ap.add_argument('--baseline', choices=['', 'random', 'all'], default='', help='control group: NO search; random = random basket of the same shape (--seed), all = every candidate; weights 1')
    ap.add_argument('--regime-mode', choices=['', 'same', 'bull', 'bear'], default='', help='basket formed only on the history months of one BTC regime (close vs MA200): same = regime of the test month; needs --wf-end')
    ap.add_argument('--only-strategies', default='', help='file with strategy names (one per line): the candidate pool is limited to them')
    ap.add_argument('--bagging', type=int, default=0, help='K independent searches on random subsets of the history months; only candidates chosen in at least half of them stay')
    ap.add_argument('--bag-frac', type=float, default=0.8, help='share of the history months every bagging search sees')
    ap.add_argument('--drop-worst-coins', type=int, default=0, help='leave out the N coins with the lowest mean result per trade on the history the search sees')
    ap.add_argument('--min-pos-months', type=float, default=0.0, help='only candidates that were positive in at least this share of their active months (e.g. 0.55)')
    ap.add_argument('--min-edge', type=float, default=0.0, help='only candidates with a mean result per trade >= this (percent, net, on the history the search sees) are allowed; e.g. 0.1')
    ap.add_argument('--wf-window', type=int, default=0, help='rolling window: only the last N months of the history (after --wf-end) are used by the search')
    ap.add_argument('--inner-val', type=float, default=0.0, help='search on the first (1-F) of the months, keep only members that are positive on the last F (e.g. 0.33)')
    ap.add_argument('--chain-stable', default='', help='K/N: in --chain a member stays only if it was in >= K of the last N searched baskets (e.g. 3/4)')
    ap.add_argument('--chain', default='', help='walk-forward CHAIN FIRST:LAST (YYYY-MM:YYYY-MM): month after month, every basket starts from the basket of the month before; --time-budget is per month')
    ap.add_argument('--wf-end', default='', help='walk-forward test: the search sees only the history up to this month (YYYY-MM); see docstring')
    ap.add_argument('--seed', type=int, default=0, help='random seed of the restarts')
    ap.add_argument('--tune-weights', action='store_true')
    ap.add_argument('--rebuild', action='store_true')
    ap.add_argument('--polish', action='store_true',
                    help='search/all: do not search from scratch; start from the portfolio already found (selected.csv) and keep improving it '
                         'with --objective (add / remove / replace, never worse than the start); with --tune-weights the weights are tuned from the saved ones')
    ap.add_argument('--tag', default='', help='matrix config name: polish continues from analysis_results/pool_matrix/<tag>.tar.gz.enc '
                                             '(falls back to the polished / main result when that does not exist yet)')
    ap.add_argument('--polish-from', help='polish: selected.csv to start from (default: analysis_results/pool_search_polished.tar.gz.enc if present, else pool_search_results.tar.gz.enc, in --repo-dir; mode all needs this)')
    ap.add_argument('--repo-dir', help='plan/search: git checkout of the data repo (aggregated/ + pool_candidates/)')
    ap.add_argument('--queue-dir', default='pool_queue', help='plan: where chunk_<i>.json and plan.json are written')
    ap.add_argument('--chunk-size', type=int, default=10, help='plan: files per chunk')
    ap.add_argument('--max-files', type=int, default=1000, help='plan: max files queued in one run')
    ap.add_argument('--manifest', help='build: one chunk json written by plan')
    ap.add_argument('--cache-dir', default='pool_cache', help='build: where the per-file caches are written')
    ap.add_argument('--keep-keys', type=int, default=16, help='plan: how many fee/min-trades/end combinations (params keys) may stay cached side by side')
    ap.add_argument('--max-missing-pct', type=float, default=5.0, help='search: tolerated share of files without cache')
    a = ap.parse_args()
    global CAP, LEV_K, LEV_CAP, LEV_CLIP, LEV_LOSS_W, COMBO_WIN_POW, DAY_STARTS, MM_LOSS, MM_SAFETY, MM_STRESS, MM_DD_FIX, MM_MIN_SIZE
    MM_LOSS, MM_SAFETY, MM_STRESS, MM_DD_FIX, MM_MIN_SIZE = a.mm_loss, a.mm_safety, a.mm_stress, a.mm_dd_fix, a.mm_min_size
    CAP = a.max_month_share
    LEV_K, LEV_CAP, LEV_CLIP, LEV_LOSS_W = a.lev_k, a.lev_cap, a.lev_clip, a.lev_loss_weight
    COMBO_WIN_POW = a.combo_win_pow

    need = {'all': ['password', 'data', 'regime'], 'plan': ['repo_dir', 'regime'],
            'build': ['password', 'data', 'regime', 'manifest'], 'search': ['password', 'repo_dir', 'regime']}[a.mode]
    miss = [n for n in need if not getattr(a, n)]
    if a.polish and a.mode == 'all' and not a.polish_from:
        miss.append('polish_from')
    if a.polish and a.mode in ('plan', 'build'):
        ap.error('--polish works with --mode search or all')
    if miss:
        ap.error(f'--mode {a.mode} needs ' + ', '.join('--' + n.replace('_', '-') for n in miss))
    idx = pd.period_range(a.start, a.end, freq='M')
    DAY_STARTS = day_axis(idx)[2]

    if a.mode == 'plan':
        return plan_mode(a)
    if a.mode == 'build':
        return build_mode(a, idx)
    if a.mode == 'search':
        return search_mode(a, idx)

    os.makedirs(a.out, exist_ok=True)
    cache = os.path.join(a.out, f'candidates_fee{a.fee}_min{a.min_trades}.pkl')
    if os.path.exists(cache) and not a.rebuild:
        keys, CF, ns = pickle.load(open(cache, 'rb'))
        print(f'loaded {len(keys)} cached candidates ({cache})')
    else:
        keys, CF, ns = build_candidates(a, idx)
        pickle.dump((keys, CF, ns), open(cache, 'wb'))
    print(f'{len(keys)} candidates, {CF["none"].shape[1]} months')
    keys, CF, ns = only_strategies(keys, dict(CF), np.asarray(ns), a)
    if a.chain:
        return run_chain(keys, CF, ns, idx, a)
    keys, CF, ns, idx = wf_slice(keys, CF, ns, idx, a)
    keys, CF, ns, idx = window_slice(keys, CF, ns, idx, a)
    keys, CF, ns, idx = regime_slice(keys, CF, ns, idx, a)
    run_pools(keys, CF, ns, idx, a)


if __name__ == '__main__':
    main()
