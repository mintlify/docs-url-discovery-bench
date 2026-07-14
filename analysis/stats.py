import json
import sys
from collections import defaultdict

import numpy as np
from scipy import stats

ARMS = ["html", "md", "md-link", "md-inline"]
CONTRASTS = [("html", "md-link"), ("md", "md-link"), ("html", "md-inline")]
GROUP_KEY = "agent"  # flipped to "model" by --by-model


def load(paths):
    rows = []
    for path in paths:
        rows += [json.loads(line) for line in open(path) if line.strip()]
    return [r for r in rows if not r.get("error")]


def aggregate(ok):
    groups = defaultdict(list)
    for r in ok:
        groups[(r[GROUP_KEY], r["arm"])].append(r)
    print("=" * 78)
    print("Per agent / format")
    print("=" * 78)
    print(f"{'agent/arm':20} {'n':>4} {'acc %':>7} {'404s/task':>10} {'fetches':>9} {'tok(k)':>8}")
    for agent in sorted({a for a, _ in groups}):
        for arm in ARMS:
            rs = groups.get((agent, arm))
            if not rs:
                continue
            n = len(rs)
            graded = [r for r in rs if r.get("correct") in (True, False)]
            acc = f"{100 * np.mean([r['correct'] for r in graded]):.1f}" if graded else "n/a"
            nf = np.mean([r["notFound"] for r in rs])
            fetches = np.mean([r["fetches"] for r in rs])
            tok = np.mean([r.get("inputTokens", 0) for r in rs]) / 1000
            print(f"{agent + '/' + arm:20} {n:>4} {acc:>7} {nf:>10.2f} {fetches:>9.1f} {tok:>8.0f}")
    print()


def site_means(ok, group, arm, metric):
    by_site = defaultdict(list)
    for r in ok:
        if r[GROUP_KEY] == group and r["arm"] == arm:
            by_site[r["site"]].append(r[metric])
    return {s: float(np.mean(v)) for s, v in by_site.items()}


def paired(ok, group, a, b, metric):
    ma, mb = site_means(ok, group, a, metric), site_means(ok, group, b, metric)
    sites = [s for s in ma if s in mb]
    x = np.array([ma[s] for s in sites])
    y = np.array([mb[s] for s in sites])
    d = x - y
    _, t_p = stats.ttest_rel(x, y)
    try:
        method = "approx" if (d == 0).any() else "exact"
        _, w_p = stats.wilcoxon(x, y, zero_method="pratt", method=method)
    except ValueError:
        w_p = float("nan")
    return len(sites), d.mean(), int((d > 0).sum()), w_p, t_p


def significance(ok, metric):
    label = {"notFound": "404s/task", "fetches": "fetches/task"}[metric]
    print("=" * 78)
    print(f"Significance — {label} (site-clustered, paired across sites)")
    print("=" * 78)
    print(f"{GROUP_KEY:12} {'contrast':22} {'Δ/task':>8} {'improved':>10} {'wilcoxon p':>12} {'paired-t p':>12}")
    for group in sorted({r[GROUP_KEY] for r in ok}):
        for a, b in CONTRASTS:
            n, delta, improved, w_p, t_p = paired(ok, group, a, b, metric)
            print(f"{group:12} {a + ' -> ' + b:22} {delta:>8.2f} {str(improved) + '/' + str(n):>10} {w_p:>12.1e} {t_p:>12.1e}")
    print()


def main():
    global GROUP_KEY
    args = [a for a in sys.argv[1:] if a != "--by-model"]
    if "--by-model" in sys.argv:
        GROUP_KEY = "model"
    paths = args or ["data/full/results.jsonl"]
    ok = load(paths)
    print(f"\nLoaded {len(ok)} valid attempts from {', '.join(paths)} (grouped by {GROUP_KEY})\n")
    aggregate(ok)
    significance(ok, "notFound")
    significance(ok, "fetches")


if __name__ == "__main__":
    main()
