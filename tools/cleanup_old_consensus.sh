#!/usr/bin/env bash
# cleanup_old_consensus.sh - removes the results / markers of the OLD (look-ahead) consensus matrices from the THIRD repo.
#   bash tools/cleanup_old_consensus.sh THIRD_REPO_URL            -> only LISTS what would be deleted (dry run)
#   bash tools/cleanup_old_consensus.sh THIRD_REPO_URL --apply    -> deletes, commits and pushes
# THIRD_REPO_URL example: https://x-access-token:TOKEN@github.com/OWNER/REPO.git   (or git@github.com:OWNER/REPO.git)
# Deleted:
#   analysis_results/pool_matrix/<tag>.tar.gz.enc   where tag contains c2x6 or c3x12 but NOT cc2x6 / cc3x12 (the new, causal consensus keeps its results)
#   walkforward_done/<name>.json and walkforward_failed/<name>.json   for: consensus_AD consensus3_AD combo_D_1 .. combo_D_5
set -euo pipefail
URL="${1:?third repo url}"; APPLY="${2:-}"
D="$(mktemp -d)"; trap 'rm -rf "$D"' EXIT
git clone -q --depth=1 "$URL" "$D/r"; cd "$D/r"
mapfile -t F < <( { ls analysis_results/pool_matrix/ 2>/dev/null | grep -E 'c(2x6|3x12)' | grep -vE 'cc(2x6|3x12)' | sed 's#^#analysis_results/pool_matrix/#'
  for n in consensus_AD consensus3_AD combo_D_1 combo_D_2 combo_D_3 combo_D_4 combo_D_5; do for d in walkforward_done walkforward_failed; do [ -f "$d/$n.json" ] && echo "$d/$n.json"; done; done; } || true )
echo "files to delete: ${#F[@]}"; printf '%s\n' "${F[@]:0:40}"; [ "${#F[@]}" -gt 40 ] && echo "... (+$(( ${#F[@]} - 40 )) more)"
if [ "$APPLY" != "--apply" ]; then echo "(dry run - nothing deleted; add --apply)"; exit 0; fi
[ "${#F[@]}" -gt 0 ] || exit 0
git rm -q -- "${F[@]}"
git -c user.name=cleanup -c user.email=cleanup@local commit -q -m "remove results/markers of the old look-ahead consensus matrices"
git push -q && echo "done"
