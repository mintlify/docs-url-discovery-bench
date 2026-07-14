"""Per-model, per-arm table across every model in the study.

Reads the committed core run (data/full/results.jsonl — claude-sonnet-5 + gpt-5.5,
record mode) and the replication runs (data/multimodel/*.jsonl — claude-opus-4-8,
claude-fable-5, gpt-5.6-sol, replay mode) and prints one block per model.

    python analysis/multimodel.py

404-adj subtracts snapshotMisses (replay-only artifact: a path the agent reached that
the frozen snapshot never captured, which returns a synthetic 404) so the number
reflects genuine navigation/negotiation 404s only.
"""

import glob
import json
import os
from collections import defaultdict

ARMS = ["html", "md", "md-link", "md-inline"]
LABEL = {
    "claude-fable-5": "Fable 5",
    "claude-opus-4-8": "Opus 4.8",
    "claude-sonnet-5": "Sonnet 5",
    "gpt-5.5": "GPT-5.5",
    "gpt-5.6-sol": "GPT-5.6",
}
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load():
    files = [os.path.join(ROOT, "data/full/results.jsonl")]
    files += sorted(glob.glob(os.path.join(ROOT, "data/multimodel/*.jsonl")))
    groups = defaultdict(list)
    for path in files:
        if not os.path.exists(path):
            continue
        for line in open(path, encoding="utf-8"):
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("error"):
                continue
            groups[(r.get("model", "?"), r["arm"])].append(r)
    return groups


def mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def main():
    g = load()
    models = sorted({m for (m, _) in g}, key=lambda m: LABEL.get(m, m))
    for m in models:
        n = sum(len(g[(m, a)]) for a in ARMS if (m, a) in g)
        print(f"\n=== {LABEL.get(m, m)} ({m}, n={n}) ===")
        print(f"{'arm':<11}{'acc%':>7}{'404-adj':>9}{'tok(k)':>8}{'fetch':>7}")
        for arm in ARMS:
            rs = g.get((m, arm))
            if not rs:
                continue
            graded = [r for r in rs if r.get("correct") in (True, False)]
            acc = 100 * sum(1 for r in graded if r["correct"]) / len(graded) if graded else float("nan")
            nf = mean([r["notFound"] for r in rs])
            sm = mean([r.get("snapshotMisses") or 0 for r in rs])
            tok = mean([(r.get("inputTokens") or 0) / 1000 for r in rs])
            fetch = mean([r["fetches"] for r in rs])
            print(f"{arm:<11}{acc:>7.1f}{nf - sm:>9.2f}{tok:>8.0f}{fetch:>7.1f}")


if __name__ == "__main__":
    main()
