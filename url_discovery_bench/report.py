import json
import math
import random
import sys
from pathlib import Path
from typing import List


def _round(x: float) -> float:
    return round(x * 10) / 10


def _mean(xs: List[float]) -> float:
    return sum(xs) / len(xs)


def _mean_ci(xs: List[float]) -> str:
    if not xs:
        return "-"
    m = _mean(xs)
    if len(xs) < 8:
        return str(_round(m))
    rng = random.Random(0)  # seeded so the CI brackets are reproducible
    means = []
    n = len(xs)
    for _ in range(2000):
        s = sum(xs[rng.randrange(n)] for _ in range(n))
        means.append(s / n)
    means.sort()
    lo = means[math.floor(0.025 * len(means))]
    hi = means[math.floor(0.975 * len(means))]
    return f"{_round(m)} [{_round(lo)}, {_round(hi)}]"


def _wilson(successes: int, n: int) -> str:
    if not n:
        return "-"
    p = successes / n
    if n < 8:
        return str(_round(p * 100))
    z = 1.96
    denom = 1 + (z * z) / n
    center = (p + (z * z) / (2 * n)) / denom
    half = (z * math.sqrt((p * (1 - p)) / n + (z * z) / (4 * n * n))) / denom
    return f"{_round(p * 100)} [{_round((center - half) * 100)}, {_round((center + half) * 100)}]"


def print_report(job_dir: str) -> None:
    rows = [json.loads(l) for l in Path(job_dir, "results.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    ok = [r for r in rows if not r.get("error")]
    contaminated = sum(1 for r in rows if r.get("error") == "contaminated")
    errored = len(rows) - len(ok) - contaminated

    groups = {}
    for r in ok:
        groups.setdefault(f"{r['agent']}/{r['arm']}", []).append(r)

    table = []
    for key in sorted(groups):
        rs = groups[key]
        graded = [r for r in rs if r.get("correct") in (True, False)]
        table.append({
            "agent/arm": key,
            "n": len(rs),
            "accuracy %": _wilson(sum(1 for r in graded if r["correct"]), len(graded)) if graded else "n/a",
            "404s/task": _mean_ci([r["notFound"] for r in rs]),
            "fetches": _mean_ci([r["fetches"] for r in rs]),
            "in tok (k)": _mean_ci([(r.get("inputTokens") or 0) / 1000 for r in rs]),
            "sec": _mean_ci([(r.get("durationMs") or 0) / 1000 for r in rs]),
            "external": sum(r.get("externalFetches") or 0 for r in rs),
            "unaudited": sum(r.get("unauditedFetches") or 0 for r in rs),
            "snap miss": sum(r.get("snapshotMisses") or 0 for r in rs),
        })

    cols = ["agent/arm", "n", "accuracy %", "404s/task", "fetches", "in tok (k)", "sec",
            "external", "unaudited", "snap miss"]
    widths = {c: max(len(c), *(len(str(row[c])) for row in table)) if table else len(c) for c in cols}
    print(" | ".join(c.ljust(widths[c]) for c in cols))
    print("-+-".join("-" * widths[c] for c in cols))
    for row in table:
        print(" | ".join(str(row[c]).ljust(widths[c]) for c in cols))
    if errored:
        print(f"{errored} errored attempts excluded")
    if contaminated:
        print(f"{contaminated} CONTAMINATED attempts excluded (external fetches; retried on resume)")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: python -m url_discovery_bench.report jobs/<name>", file=sys.stderr)
        sys.exit(1)
    print_report(sys.argv[1])
