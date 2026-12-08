#!/usr/bin/env python3
"""
cleanup_old_consensus.py - removes the results / markers of the OLD (look-ahead) consensus matrices from the third repo through the GitHub API
(ONE commit, no clone needed).  DRY RUN by default.

    export GITHUB_TOKEN=...        # classic token with 'repo' scope - NEVER write it into the file
    python tools/cleanup_old_consensus.py            # only lists what would be deleted
    python tools/cleanup_old_consensus.py --apply    # deletes (one commit)

Deleted:
  analysis_results/pool_matrix/<tag>.tar.gz.enc   if the tag contains c2x6 or c3x12 but NOT cc2x6 / cc3x12   (the new causal consensus keeps its results)
  walkforward_done/<name>.json, walkforward_failed/<name>.json   for  consensus_AD consensus3_AD combo_D_1 .. combo_D_5
NOTHING else is touched - in particular never the 'aggregated/' folder (a safety check refuses it).
"""
import json, os, re, sys, time, urllib.error, urllib.request

OWNER  = "Amir9287171"
REPO   = "now-test-repo"
BRANCH = "main"
API    = "https://api.github.com"

OLD_NAMES = ["consensus_AD", "consensus3_AD"] + [f"combo_D_{i}" for i in range(1, 6)]


def should_delete(path):
    if path.startswith("aggregated/"):
        return False
    m = re.fullmatch(r"analysis_results/pool_matrix/([^/]+)\.tar\.gz\.enc", path)
    if m:
        tag = m.group(1)
        return bool(re.search(r"c(2x6|3x12)", tag)) and not re.search(r"cc(2x6|3x12)", tag)
    return any(path in (f"walkforward_done/{n}.json", f"walkforward_failed/{n}.json") for n in OLD_NAMES)


def call(token, method, url, body=None, retry=True):
    for attempt in range(5 if retry else 1):
        req = urllib.request.Request(API + url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            if retry and e.code in (500, 502, 503, 504) and attempt < 4:
                time.sleep(3 * (attempt + 1))
                continue
            if not retry:
                raise RuntimeError(f"HTTP {e.code}")
            sys.exit(f"HTTP {e.code} on {method} {url}: {e.read()[:300]!r}")


def list_dir(token, root_tree_sha, path):
    """blobs directly inside <path> (a non-recursive walk down the tree: the huge 'aggregated' folder is never read) -> [full paths]"""
    sha = root_tree_sha
    for seg in path.split("/"):
        t = call(token, "GET", f"/repos/{OWNER}/{REPO}/git/trees/{sha}")
        nxt = [e for e in t["tree"] if e["path"] == seg and e["type"] == "tree"]
        if not nxt:
            return []
        sha = nxt[0]["sha"]
    t = call(token, "GET", f"/repos/{OWNER}/{REPO}/git/trees/{sha}")
    if t.get("truncated"):
        sys.exit(f"{path}: too many entries for one API call")
    return [f"{path}/{e['path']}" for e in t["tree"] if e["type"] == "blob"]


def main():
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        sys.exit("GITHUB_TOKEN is not set (export GITHUB_TOKEN=...; do not write it into the script)")
    apply = "--apply" in sys.argv
    ref = call(token, "GET", f"/repos/{OWNER}/{REPO}/git/ref/heads/{BRANCH}")
    head = ref["object"]["sha"]
    commit = call(token, "GET", f"/repos/{OWNER}/{REPO}/git/commits/{head}")
    victims = sorted(p for d in ("analysis_results/pool_matrix", "walkforward_done", "walkforward_failed")
                     for p in list_dir(token, commit["tree"]["sha"], d) if should_delete(p))
    assert not any(p.startswith("aggregated/") for p in victims)
    print(f"files to delete: {len(victims)}")
    for p in victims[:60]:
        print("  ", p)
    if len(victims) > 60:
        print(f"   ... (+{len(victims) - 60} more)")
    if not apply:
        print("(dry run - nothing deleted; add --apply)")
        return
    if not victims:
        return
    # in small batches (one big tree request times out on a large repository); every batch is its own commit, a re-run continues with what is left
    done, size = 0, 40
    while done < len(victims):
        batch = victims[done:done + size]
        head = call(token, "GET", f"/repos/{OWNER}/{REPO}/git/ref/heads/{BRANCH}")["object"]["sha"]
        base = call(token, "GET", f"/repos/{OWNER}/{REPO}/git/commits/{head}")["tree"]["sha"]
        try:
            new_tree = call(token, "POST", f"/repos/{OWNER}/{REPO}/git/trees",
                            {"base_tree": base, "tree": [{"path": p, "mode": "100644", "type": "blob", "sha": None} for p in batch]}, retry=False)
            new_commit = call(token, "POST", f"/repos/{OWNER}/{REPO}/git/commits",
                              {"message": f"remove old look-ahead consensus results ({done + 1}-{done + len(batch)} of {len(victims)})", "tree": new_tree["sha"], "parents": [head]})
            call(token, "PATCH", f"/repos/{OWNER}/{REPO}/git/refs/heads/{BRANCH}", {"sha": new_commit["sha"]})
        except RuntimeError as e:
            if size > 5:
                size = max(5, size // 2)
                print(f"batch failed ({e}); trying batches of {size}")
                continue
            sys.exit(f"batch failed even with {size} files: {e}")
        done += len(batch)
        print(f"deleted {done}/{len(victims)}", flush=True)
    print("done")


if __name__ == "__main__":
    main()
