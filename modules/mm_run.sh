#!/usr/bin/env bash
# mm_run.sh <results-dir>
# Money-management step that runs AFTER pool_search: downloads the raw trade files of the selected members from the data repo
# (aggregated/<STRAT>/<STRAT>_trades.enc) and runs modules/money_management.py on <results-dir>/selected.csv.
# It writes mm_params.json, mm_summary.txt, mm_*.csv into <results-dir>.  A failure here NEVER fails the job (always exit 0).
#
# env: GH_TOKEN, THIRD_REPO, RESULTS_PASSWORD  (required)
#      POOL_FEE, POOL_END                       (the same values the search used; optional)
#      MM_CAPITAL (default 200), MM_MAX_LOSS (default 90), MM_WITHDRAW_FRAC (default 0.5)   (GitHub repository variables, optional)
set +e
OUT="${1:-/tmp/pool_results}"
SEL="$OUT/selected.csv"
SRC="${MM_SRC_DIR:-/tmp/mm_src}"
HERE="$(cd "$(dirname "$0")" && pwd)"

if [ ! -s "$SEL" ]; then echo "⚠️ mm: $SEL not found - skipped"; exit 0; fi
if [ -z "$GH_TOKEN" ] || [ -z "$THIRD_REPO" ] || [ -z "$RESULTS_PASSWORD" ]; then echo "⚠️ mm: missing GH_TOKEN / THIRD_REPO / RESULTS_PASSWORD - skipped"; exit 0; fi

mkdir -p "$SRC"
# unique file names = first column of selected.csv (names have no commas)
tail -n +2 "$SEL" | cut -d, -f1 | sort -u > /tmp/mm_files.txt
echo "📥 mm: downloading $(wc -l < /tmp/mm_files.txt) trade files of the members"

dl() {
  F="$1"; P="aggregated/$F/${F}_trades.enc"; DEST="$SRC/$P"
  mkdir -p "$(dirname "$DEST")"
  for attempt in 1 2 3; do
    URL=$(gh api "repos/$THIRD_REPO/contents/$P" -q '.download_url' 2>/dev/null || echo "")
    if [ -n "$URL" ] && [ "$URL" != "null" ] && /usr/bin/curl -sSL --fail -o "$DEST" "$URL" 2>/dev/null && [ -s "$DEST" ]; then return 0; fi
    rm -f "$DEST"; sleep $((attempt * 3))
  done
  echo "⚠️ mm: download failed: $P"
  return 0
}
export -f dl
export SRC THIRD_REPO GH_TOKEN
xargs -P 8 -I{} bash -c 'dl "$1"' _ {} < /tmp/mm_files.txt
echo "✅ mm: downloaded $(find "$SRC" -name '*.enc' | wc -l) files"

ARGS=(--selected "$SEL" --data "$SRC" --password "$RESULTS_PASSWORD" --out "$OUT"
      --capital "${MM_CAPITAL:-200}" --max-loss "${MM_MAX_LOSS:-90}" --withdraw-frac "${MM_WITHDRAW_FRAC:-0.5}" --allow-missing)
if [ -n "$POOL_FEE" ]; then ARGS+=(--fee "$POOL_FEE"); fi
if [ -n "$POOL_END" ]; then ARGS+=(--end "$POOL_END"); fi
python -u "$HERE/money_management.py" "${ARGS[@]}" 2>&1 | tee "$OUT/mm_run.log"
if [ "${PIPESTATUS[0]}" -ne 0 ]; then echo "⚠️ mm: money_management failed (the search results are not affected)"; fi
exit 0
