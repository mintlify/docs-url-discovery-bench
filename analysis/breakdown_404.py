"""Classify every 404 in a job's proxy logs by what the agent was asking for.

Splits the suffix-only "probe" heuristic used in RESULTS.md into honest buckets
by checking whether the requested page actually exists on the site:

  llms-txt        request for /llms.txt or /llms-full.txt
  md-real-page    .md request whose base path exists (pure format friction)
  md-wrong-page   .md request whose base path does not exist (a wrong guess)
  wrong-page      non-probe request for a path that does not exist
  real-page-404   non-probe 404 on a path that exists (proxy/upstream artifact)

Usage:
  python analysis/breakdown_404.py jobs/full dataset/full.json
  python analysis/breakdown_404.py jobs/full dataset/full.json --inventory inv.json
  python analysis/breakdown_404.py jobs/full dataset/full.json --per-agent

The page inventory (which paths exist per site) is built by fetching each
site's llms.txt and sitemap.xml, mirroring snapshot_crawl. Pass --inventory
with a JSON file mapping site name -> [paths] to skip the network (e.g. built
from snapshots, or to freeze the inventory for reproducibility). With
--dump-inventory FILE the fetched inventory is written out for reuse.
"""
import argparse
import collections
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from url_discovery_bench.proxy import LLMS_PATH  # noqa: E402
from url_discovery_bench.snapshot_crawl import fetch_text, to_path  # noqa: E402

ARMS = ("html", "md", "md-link", "md-inline")
AGENTS = ("claude", "codex")
SLUG_RE = re.compile(r"^(?P<prefix>.+)-(?P<arm>html|md|md-link|md-inline)-"
                     r"(?P<agent>claude|codex)-(?P<n>\d+)\.jsonl$")
CATEGORIES = ("llms-txt", "md-real-page", "md-wrong-page", "wrong-page", "real-page-404")


def canon(path: str) -> str:
    bare = path.split("?")[0].split("#")[0]
    if len(bare) > 1 and bare.endswith("/"):
        bare = bare[:-1]
    return bare


def build_inventory(site: dict) -> set:
    """Every existing page path for a site, from llms.txt + sitemap.xml."""
    paths = set()
    llms = fetch_text(site["target"], "md", site["basePath"] + "/llms.txt")
    if llms:
        for m in re.finditer(r"\]\(([^)]+)\)", llms):
            p = to_path(m.group(1))
            if p:
                paths.add(canon(re.sub(r"\.md$", "", p)))
    sitemap = fetch_text(site["target"], "html", site["basePath"] + "/sitemap.xml")
    if sitemap:
        for m in re.finditer(r"<loc>([^<]+)</loc>", sitemap):
            p = urlparse(m.group(1)).path
            paths.add(canon(re.sub(r"\.md$", "", p)))
    return paths


def classify(path: str, inventory: set) -> str:
    bare = canon(path)
    if LLMS_PATH.search(bare):
        return "llms-txt"
    if bare.endswith(".md"):
        base = canon(bare[: -len(".md")])
        return "md-real-page" if base in inventory else "md-wrong-page"
    return "real-page-404" if bare in inventory else "wrong-page"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("job_dir", help="job directory containing logs/*.jsonl")
    ap.add_argument("dataset", help="dataset JSON with site targets/basePaths")
    ap.add_argument("--inventory", help="JSON file: site name -> [existing paths]")
    ap.add_argument("--dump-inventory", help="write the fetched inventory here")
    ap.add_argument("--per-agent", action="store_true", help="split rows by agent")
    args = ap.parse_args()

    sites = {s["name"]: s for s in json.loads(Path(args.dataset).read_text())["sites"]}
    log_dir = Path(args.job_dir) / "logs"
    log_files = sorted(log_dir.glob("*.jsonl"))
    if not log_files:
        sys.exit(f"no log files in {log_dir}")

    if args.inventory:
        inv = {k: set(v) for k, v in json.loads(Path(args.inventory).read_text()).items()}
    else:
        inv = {}
        for name, site in sites.items():
            inv[name] = build_inventory(site)
            print(f"inventory {name}: {len(inv[name])} pages", file=sys.stderr)
    if args.dump_inventory:
        Path(args.dump_inventory).write_text(
            json.dumps({k: sorted(v) for k, v in inv.items()}, indent=1))

    # site names may contain '-', so match filenames by longest site prefix
    site_names = sorted(sites, key=len, reverse=True)
    counts = collections.Counter()
    unmatched = []
    for f in log_files:
        m = SLUG_RE.match(f.name)
        site = m and next((s for s in site_names
                           if m.group("prefix") == s or m.group("prefix").startswith(s + "-")), None)
        if not (m and site):
            unmatched.append(f.name)
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            e = json.loads(line)
            if e.get("status") != 404:
                continue
            cat = classify(e["path"], inv[site])
            counts[(m.group("arm"), m.group("agent"), cat)] += 1
    if unmatched:
        print(f"WARNING: {len(unmatched)} log files did not match any site "
              f"(e.g. {unmatched[0]})", file=sys.stderr)

    groups = [(a, g) for a in ARMS for g in AGENTS] if args.per_agent else ARMS
    header = ["arm"] + (["agent"] if args.per_agent else []) + list(CATEGORIES) + ["total"]
    print("| " + " | ".join(header) + " |")
    print("|" + "|".join([" --- "] * len(header)) + "|")
    for g in groups:
        arm, agent = g if args.per_agent else (g, None)
        agents = [agent] if agent else list(AGENTS)
        row = {c: sum(counts[(arm, a, c)] for a in agents) for c in CATEGORIES}
        total = sum(row.values())
        cells = [arm] + ([agent] if agent else [])
        for c in CATEGORIES:
            pct = f" ({100 * row[c] / total:.0f}%)" if total else ""
            cells.append(f"{row[c]}{pct}")
        cells.append(str(total))
        print("| " + " | ".join(cells) + " |")


if __name__ == "__main__":
    main()
