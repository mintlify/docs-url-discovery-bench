import argparse
import hashlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from .snapshot import fetch_live, has_snapshot, read_snapshot, write_snapshot

SKIP_EXT = re.compile(r"\.(png|jpe?g|gif|svg|ico|woff2?|ttf|css|js|mp4|webp|pdf)(\?|$)", re.IGNORECASE)


def to_path(url: str) -> Optional[str]:
    u = url.strip()
    if u.startswith("http://") or u.startswith("https://"):
        try:
            u = urlparse(u).path
        except Exception:
            return None
    if not u.startswith("/"):
        return None
    if SKIP_EXT.search(u):
        return None
    return u.split("?")[0].split("#")[0]


def fetch_text(target: str, variant: str, path: str) -> Optional[str]:
    try:
        up = fetch_live(target, variant, path)
        if up.status != 200:
            return None
        return up.body if isinstance(up.body, str) else up.body.decode("utf-8", "replace")
    except Exception:
        return None


def crawl_one(site: dict, snap_dir: str, variant: str, path: str) -> str:
    if has_snapshot(str(Path(snap_dir) / site["name"]), variant, path):
        return "skip"
    for attempt in range(3):
        try:
            up = fetch_live(site["target"], variant, path)
            write_snapshot(str(Path(snap_dir) / site["name"]), variant, path, up)
            return "ok"
        except Exception:
            time.sleep(1 * (attempt + 1))
    print(f"  ERR {site['name']} {variant} {path}")
    return "err"


def expected_paths(site: dict) -> list[str]:
    paths = []
    for task in site["tasks"]:
        expected = task.get("expected")
        values = expected if isinstance(expected, list) else [expected]
        for value in values:
            if not isinstance(value, str):
                continue
            path = to_path(value)
            if path:
                paths.append(path)
    return paths


def write_manifest(
    site: dict,
    snap_dir: Path,
    snapshot_id: str,
    dataset_sha256: str,
    crawl_errors: int,
) -> None:
    site_dir = snap_dir / site["name"]
    responses = []
    for path in sorted(site_dir.glob("*/*.json")):
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        responses.append(
            {
                "file": str(path.relative_to(site_dir)),
                "path": snapshot.get("path"),
                "status": snapshot.get("status"),
                "contentType": snapshot.get("contentType"),
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        )

    validation_errors = []
    if crawl_errors:
        validation_errors.append(f"{crawl_errors} requests failed without a snapshot")
    for expected in expected_paths(site):
        candidates = [expected]
        if not expected.endswith(".md"):
            candidates.append(expected + ".md")
        found = False
        for candidate in candidates:
            snapshot = read_snapshot(str(site_dir), "md", candidate)
            if (
                snapshot
                and snapshot.status == 200
                and "markdown" in snapshot.content_type
            ):
                found = True
                break
        if not found:
            validation_errors.append(f"expected page has no 200 Markdown snapshot: {expected}")

    metadata = {
        "schemaVersion": 1,
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "snapshotId": snapshot_id,
        "datasetSha256": dataset_sha256,
        "site": site["name"],
        "target": site["target"],
        "responses": responses,
        "validationErrors": validation_errors,
    }
    metadata_path = site_dir / "metadata.json"
    metadata_path.write_text(
        json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    if validation_errors:
        details = "; ".join(validation_errors)
        raise RuntimeError(f"{site['name']} snapshot validation failed: {details}")


def main() -> None:
    ap = argparse.ArgumentParser(prog="url_discovery_bench.snapshot_crawl")
    ap.add_argument("--dataset", default="dataset/full.json")
    ap.add_argument("--dir", default="snapshots")
    ap.add_argument("--snapshot-id")
    ap.add_argument("--sites")
    ap.add_argument("--concurrency", type=int, default=10)
    args = ap.parse_args()

    dataset_path = Path(args.dataset)
    dataset_bytes = dataset_path.read_bytes()
    dataset = json.loads(dataset_bytes)
    dataset_sha256 = hashlib.sha256(dataset_bytes).hexdigest()
    snapshot_id = args.snapshot_id or Path(args.dir).name
    sites = dataset["sites"]
    if args.sites:
        wanted = set(args.sites.split(","))
        sites = [s for s in sites if s["name"] in wanted]

    for site in sites:
        llms_path = site["basePath"] + "/llms.txt"
        llms_txt = fetch_text(site["target"], "md", llms_path)
        if not llms_txt:
            print(f"SKIP {site['name']}: no llms.txt")
            continue

        canonical = {site["basePath"] or "/", "/"}
        for m in re.finditer(r"\]\(([^)]+)\)", llms_txt):
            p = to_path(m.group(1))
            if p:
                canonical.add(p[:-3] if p.endswith(".md") else p)
        sitemap = fetch_text(site["target"], "html", site["basePath"] + "/sitemap.xml")
        if sitemap:
            for m in re.finditer(r"<loc>([^<]+)</loc>", sitemap):
                p = to_path(m.group(1))
                if p:
                    canonical.add(p)
        for task in site["tasks"]:
            expected = task.get("expected")
            values = expected if isinstance(expected, list) else [expected]
            for value in values:
                if not isinstance(value, str):
                    continue
                p = to_path(value)
                if p:
                    canonical.add(p)

        work = [
            ("md", llms_path),
            ("md", site["basePath"] + "/llms-full.txt"),
            ("md", site["basePath"] + "/sitemap.xml"),
            ("html", site["basePath"] + "/sitemap.xml"),
            ("md", "/robots.txt"),
            ("html", "/robots.txt"),
        ]
        for p in canonical:
            work.append(("html", p))
            work.append(("md", p))
            if not p.endswith(".md") and not re.search(r"\.(txt|xml|json)$", p):
                work.append(("md", p + ".md"))

        print(f"{site['name']}: {len(canonical)} pages, {len(work)} fetches")
        stats = {"ok": 0, "skip": 0, "err": 0}

        def do(item):
            variant, path = item
            return crawl_one(site, args.dir, variant, path)

        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            for r in pool.map(do, work):
                stats[r] += 1
        print(
            f"  {site['name']} done: {stats['ok']} fetched, "
            f"{stats['skip']} cached, {stats['err']} errors"
        )
        write_manifest(
            site,
            Path(args.dir),
            snapshot_id,
            dataset_sha256,
            stats["err"],
        )
    print("crawl complete")


if __name__ == "__main__":
    main()
