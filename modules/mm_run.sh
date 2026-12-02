#!/usr/bin/env bash
# mm_run.sh <results-dir>
# Money-management step that runs AFTER pool_search: gets the raw trade files of the selected members
# (aggregated/<STRAT>/<STRAT>_trades.enc) and runs modules/money_management.py on <results-dir>/selected.csv.
# It writes mm_params.json, mm_summary.txt, mm_*.csv into <results-dir>.  A failure here NEVER fails the job (always exit 0).
#
# Trade files come from the light clone of the third repo that the job already made (default /tmp/third_repo, blob:none + sparse):
# the member folders are added to the sparse set, so git fetches ALL needed blobs in a few batched requests (no REST API, no rate limit).
# Only files still missing afterwards fall back to the GitHub contents API (low parallelism, jittered backoff, real error is logged).
#
# env: GH_TOKEN, THIRD_REPO, RESULTS_PASSWORD  (required)
#      MM_CLONE_DIR (default /tmp/third_repo)
#      MM_END (walk-forward: size from the training history only; wins over POOL_END)
#      POOL_FEE, POOL_END                       (the same values the search used; optional)
#      MM_CAPITAL (default 200), MM_MAX_LOSS (default 90), MM_WITHDRAW_FRAC (default 0.5)   (GitHub repository variables, optional)
set +e
OUT="${1:-/tmp/pool_results}"
SEL="$OUT/selected.csv"
SRC="${MM_SRC_DIR:-/tmp/mm_src}"
CLONE="${MM_CLONE_DIR:-/tmp/third_repo}"
HERE="$(cd "$(dirname "$0")" && pwd)"

if [ ! -s "$SEL" ]; then echo "⚠️ mm: $SEL not found - skipped"; exit 0; fi
if [ -z "$GH_TOKEN" ] || [ -z "$THIRD_REPO" ] || [ -z "$RESULTS_PASSWORD" ]; then echo "⚠️ mm: missing GH_TOKEN / THIRD_REPO / RESULTS_PASSWORD - skipped"; exit 0; fi

mkdir -p "$SRC"
# unique file names = first column of selected.csv (names have no commas)
tail -n +2 "$SEL" | cut -d, -f1 | sort -u > /tmp/mm_files.txt
echo "📥 mm: need $(wc -l < /tmp/mm_files.txt) trade files of the members"

# ---- 1) from the existing clone (git protocol, batched) ----
if [ -d "$CLONE/.git" ]; then
  rm -f /tmp/mm_batch_*
  split -l 100 /tmp/mm_files.txt /tmp/mm_batch_
  for B in /tmp/mm_batch_*; do
    sed 's#^#aggregated/#' "$B" | git -C "$CLONE" sparse-checkout add --stdin >/dev/null 2>/tmp/mm_git.err \
      || { echo "⚠️ mm: git sparse-checkout add failed: $(head -c 300 /tmp/mm_git.err)"; }
  done
  rm -f /tmp/mm_batch_*
  while IFS= read -r F; do
    P="aggregated/$F/${F}_trades.enc"
    if [ -s "$CLONE/$P" ]; then mkdir -p "$SRC/$(dirname "$P")"; cp -f "$CLONE/$P" "$SRC/$P"; fi
  done < /tmp/mm_files.txt
  echo "✅ mm: $(find "$SRC" -name '*.enc' | wc -l) files from the git clone"
else
  echo "⚠️ mm: no git clone at $CLONE - using the API for everything"
fi

# ---- 2) fallback: only what is still missing, via the contents API ----
: > /tmp/mm_missing.txt
while IFS= read -r F; do
  [ -s "$SRC/aggregated/$F/${F}_trades.enc" ] || echo "$F" >> /tmp/mm_missing.txt
done < /tmp/mm_files.txt

if [ -s /tmp/mm_missing.txt ]; then
  echo "↩️ mm: $(wc -l < /tmp/mm_missing.txt) files missing - API fallback"
  dl() {
    F="$1"; P="aggregated/$F/${F}_trades.enc"; DEST="$SRC/$P"
    mkdir -p "$(dirname "$DEST")"
    ERR=""
    for attempt in 1 2 3 4; do
      RESP=$(gh api "repos/$THIRD_REPO/contents/$P" -q '.download_url' 2>&1); RC=$?
      if [ $RC -eq 0 ] && [ -n "$RESP" ] && [ "$RESP" != "null" ] \
         && /usr/bin/curl -sSL --fail -o "$DEST" "$RESP" 2>/dev/null && [ -s "$DEST" ]; then return 0; fi
      ERR="$(echo "$RESP" | head -c 160 | tr '\n' ' ')"
      rm -f "$DEST"; sleep $(( attempt * 4 + RANDOM % 5 ))
    done
    echo "⚠️ mm: download failed: $P :: $ERR"
    return 0
  }
  export -f dl
  export SRC THIRD_REPO GH_TOKEN
  xargs -P 3 -I{} bash -c 'dl "$1"' _ {} < /tmp/mm_missing.txt
fi
echo "✅ mm: total $(find "$SRC" -name '*.enc' | wc -l) / $(wc -l < /tmp/mm_files.txt) files ready"

MMARGS=(--password "$RESULTS_PASSWORD" --data "$SRC"
      --capital "${MM_CAPITAL:-200}" --max-loss "${MM_MAX_LOSS:-90}" --withdraw-frac "${MM_WITHDRAW_FRAC:-0.5}")   # no --allow-missing: a basket with missing members must NOT produce mm_params (wrong leverage/size)
if [ -n "$POOL_FEE" ]; then MMARGS+=(--fee "$POOL_FEE"); fi
END_M="${MM_END:-$POOL_END}"   # walk-forward: the last training month wins
if [ -n "$END_M" ]; then MMARGS+=(--end "$END_M"); fi
# chain (pool_search --chain): the money management of every month is done by wf_eval.py (each month is sized with the history before it)
if ls "$OUT"/chain/*/selected.csv >/dev/null 2>&1; then echo "ℹ️ mm: chain - the sizing is done per month by wf_eval.py"; exit 0; fi
# per-coin pools (pool_search --coins): one basket in <out>/pool_<COIN>/selected.csv each -> money management for every one of them
if ls "$OUT"/pool_*/selected.csv >/dev/null 2>&1; then
  for S in "$OUT"/pool_*/selected.csv; do
    D="$(dirname "$S")"
    echo "== mm: $(basename "$D") =="
    python -u "$HERE/money_management.py" --selected "$S" --out "$D" "${MMARGS[@]}" 2>&1 | tee "$D/mm_run.log"
    if [ "${PIPESTATUS[0]}" -ne 0 ]; then echo "⚠️ mm: money_management failed for $D (the search results are not affected)"; fi
  done
else
  python -u "$HERE/money_management.py" --selected "$SEL" --out "$OUT" "${MMARGS[@]}" 2>&1 | tee "$OUT/mm_run.log"
  if [ "${PIPESTATUS[0]}" -ne 0 ]; then echo "⚠️ mm: money_management failed (the search results are not affected)"; fi
fi
exit 0
