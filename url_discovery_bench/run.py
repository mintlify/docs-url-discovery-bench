import argparse
import hashlib
import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from .grade import grade
from .proxy import INDEX_BUNDLE_VARIANTS, MODES, ProxyConfig, start_proxy
from .report import print_report
from .runners import RUNNERS, AgentRunOpts
from .snapshot import read_snapshot

_write_lock = threading.Lock()


def build_prompt(docs_url: str, question: str) -> str:
    host = "/".join(docs_url.split("/")[:3])
    return (
        f"A documentation site is hosted at {docs_url}\n\n"
        f"Question: {question}\n\n"
        f"Find the specific documentation page on this site that answers the question. "
        f"Explore the site by fetching pages with curl (e.g. `curl -s <url>`). "
        f"Only fetch URLs on {host} - do not access any other host, and do not answer "
        f"from prior knowledge without verifying by fetching.\n\n"
        f"When you have found the page, reply with its URL on the final line in exactly this form:\n"
        f"ANSWER: <url>"
    )


def cli_version(binary: str) -> str:
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30)
        return out.stdout.strip() or out.stderr.strip() or "unknown"
    except Exception:
        return "unknown"


def git_commit() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30
        )
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def git_dirty() -> bool:
    try:
        out = subprocess.run(
            ["git", "status", "--porcelain"], capture_output=True, text=True, timeout=30
        )
        return bool(out.stdout.strip())
    except Exception:
        return True


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validate_index_bundle(
    bundle_root: Path,
    site: dict,
    variant: str,
    snapshot_id: str,
    dataset_sha256: str,
    benchmark_commit: str,
) -> None:
    bundle_dir = bundle_root / site["name"] / variant
    metadata_path = bundle_dir / "metadata.json"
    if not metadata_path.exists():
        raise SystemExit(f"missing index bundle metadata: {metadata_path}")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    expected_metadata = {
        "site": site["name"],
        "variant": variant,
        "snapshotId": snapshot_id,
        "datasetSha256": dataset_sha256,
        "benchmarkCommit": benchmark_commit,
        "benchmarkDirty": False,
        "expectedFeatureFlagState": "disabled" if variant == "v1" else "enabled",
    }
    mismatches = [
        key
        for key, expected in expected_metadata.items()
        if metadata.get(key) != expected
    ]
    if mismatches:
        joined = ", ".join(mismatches)
        raise SystemExit(f"index bundle metadata mismatch ({joined}): {metadata_path}")
    if metadata.get("validationErrors"):
        raise SystemExit(f"index bundle has validation errors: {metadata_path}")
    if not metadata.get("responses"):
        raise SystemExit(f"index bundle has no captured responses: {metadata_path}")

    for response in metadata["responses"]:
        path = response.get("path")
        if not isinstance(path, str):
            raise SystemExit(f"index bundle response has no path: {metadata_path}")
        snapshot = read_snapshot(str(bundle_dir), "md", path)
        if not snapshot or snapshot.status != 200:
            raise SystemExit(f"index bundle response is missing or invalid: {path}")
        raw = snapshot.body.encode("utf-8") if isinstance(snapshot.body, str) else snapshot.body
        actual_sha256 = hashlib.sha256(raw).hexdigest()
        if actual_sha256 != response.get("sha256"):
            raise SystemExit(f"index bundle response hash mismatch: {path}")


def validate_page_snapshots(
    snapshot_root: Path,
    site: dict,
    snapshot_id: str,
    dataset_sha256: str,
) -> str:
    site_dir = snapshot_root / site["name"]
    metadata_path = site_dir / "metadata.json"
    if not metadata_path.exists():
        raise SystemExit(f"missing page snapshot metadata: {metadata_path}")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    expected_metadata = {
        "site": site["name"],
        "snapshotId": snapshot_id,
        "datasetSha256": dataset_sha256,
    }
    mismatches = [
        key
        for key, expected in expected_metadata.items()
        if metadata.get(key) != expected
    ]
    if mismatches:
        joined = ", ".join(mismatches)
        raise SystemExit(f"page snapshot metadata mismatch ({joined}): {metadata_path}")
    if metadata.get("validationErrors"):
        raise SystemExit(f"page snapshots have validation errors: {metadata_path}")
    if not metadata.get("responses"):
        raise SystemExit(f"page snapshot manifest has no responses: {metadata_path}")

    for response in metadata["responses"]:
        relative = Path(response.get("file", ""))
        if not relative.parts or relative.is_absolute() or ".." in relative.parts:
            raise SystemExit(f"page snapshot manifest has an invalid file: {metadata_path}")
        path = site_dir / relative
        if not path.exists() or sha256_file(path) != response.get("sha256"):
            raise SystemExit(f"page snapshot hash mismatch: {path}")
    return sha256_file(metadata_path)


def read_proxy_log(log_file: Path) -> dict:
    if not log_file.exists():
        return {
            "fetches": 0,
            "notFound": 0,
            "snapshotMisses": 0,
            "generatedScopeFetches": 0,
        }
    entries = [
        json.loads(line)
        for line in log_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return {
        "fetches": len(entries),
        "notFound": sum(1 for e in entries if e.get("status") == 404),
        "snapshotMisses": sum(1 for e in entries if e.get("snapshotMiss")),
        "generatedScopeFetches": sum(1 for e in entries if "/_llms/" in e.get("path", "")),
    }


def main() -> None:
    ap = argparse.ArgumentParser(prog="url_discovery_bench.run")
    ap.add_argument("--dataset", default="dataset/example.json")
    ap.add_argument("--arms", default=",".join(MODES))
    ap.add_argument("--agents", default="claude,codex")
    ap.add_argument("--attempts", type=int, default=1)
    ap.add_argument("--tasks")
    ap.add_argument("--sites")
    ap.add_argument("--claude-model", default="claude-sonnet-5")
    ap.add_argument("--codex-model", default="gpt-5.5")
    ap.add_argument("--job")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--max-turns", type=int)
    ap.add_argument("--timeout-min", type=int, default=8)
    ap.add_argument("--snapshot-mode", default="live", choices=["live", "record", "replay"])
    ap.add_argument("--snapshot-dir", default="snapshots")
    ap.add_argument("--snapshot-id")
    ap.add_argument("--index-bundle-dir", default="index-bundles")
    args = ap.parse_args()

    dataset_path = Path(args.dataset)
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    dataset_sha256 = sha256_file(dataset_path)
    benchmark_commit = git_commit()
    benchmark_dirty = git_dirty()
    sites = dataset["sites"]
    if args.sites:
        wanted = set(args.sites.split(","))
        sites = [s for s in sites if s["name"] in wanted]
    if not sites:
        raise SystemExit("no sites selected")
    if args.tasks:
        wanted = set(args.tasks.split(","))
        for s in sites:
            s["tasks"] = [t for t in s["tasks"] if t["id"] in wanted]
    if not any(site["tasks"] for site in sites):
        raise SystemExit("no tasks selected")

    arms = args.arms.split(",")
    for arm in arms:
        if arm not in MODES:
            raise SystemExit(f"unknown arm {arm}")
    agents = args.agents.split(",")
    for agent in agents:
        if agent not in RUNNERS:
            raise SystemExit(f"unknown agent {agent}")
    paired_variants = {
        INDEX_BUNDLE_VARIANTS[arm]
        for arm in arms
        if arm in INDEX_BUNDLE_VARIANTS
    }
    if paired_variants:
        if args.snapshot_mode != "replay":
            raise SystemExit("paired v1/v2 arms require --snapshot-mode replay")
        if not args.snapshot_id:
            raise SystemExit("paired v1/v2 arms require --snapshot-id")
        bundle_root = Path(args.index_bundle_dir)
        snapshot_root = Path(args.snapshot_dir)
        page_snapshot_hashes = {}
        for site in sites:
            page_snapshot_hashes[site["name"]] = validate_page_snapshots(
                snapshot_root,
                site,
                args.snapshot_id,
                dataset_sha256,
            )
            for variant in paired_variants:
                validate_index_bundle(
                    bundle_root,
                    site,
                    variant,
                    args.snapshot_id,
                    dataset_sha256,
                    benchmark_commit,
                )
    else:
        page_snapshot_hashes = {}
    cli_versions = {agent: cli_version(agent) for agent in agents}
    for agent, version in cli_versions.items():
        print(f"{agent} CLI: {version}")

    job_name = args.job or datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
    job_dir = Path("jobs") / job_name
    (job_dir / "logs").mkdir(parents=True, exist_ok=True)
    (job_dir / "transcripts").mkdir(parents=True, exist_ok=True)
    results_file = job_dir / "results.jsonl"
    metadata_file = job_dir / "metadata.json"
    run_metadata = {
        "benchmarkCommit": benchmark_commit,
        "benchmarkDirty": benchmark_dirty,
        "dataset": str(dataset_path),
        "datasetSha256": dataset_sha256,
        "snapshotMode": args.snapshot_mode,
        "snapshotDir": args.snapshot_dir,
        "snapshotId": args.snapshot_id,
        "indexBundleDir": args.index_bundle_dir,
        "pageSnapshotHashes": page_snapshot_hashes,
        "arms": arms,
        "agents": agents,
        "attempts": args.attempts,
        "selectedSites": [site["name"] for site in sites],
        "selectedTasks": args.tasks,
        "models": {"claude": args.claude_model, "codex": args.codex_model},
        "cliVersions": cli_versions,
    }
    if not metadata_file.exists():
        initial_metadata = {
            "startedAt": datetime.now(timezone.utc).isoformat(),
            "command": sys.argv,
            **run_metadata,
        }
        metadata_file.write_text(
            json.dumps(initial_metadata, indent=2, sort_keys=True)
            + "\n",
            encoding="utf-8",
        )
    else:
        existing_metadata = json.loads(metadata_file.read_text(encoding="utf-8"))
        mismatches = [
            key
            for key, value in run_metadata.items()
            if existing_metadata.get(key) != value
        ]
        if mismatches:
            joined = ", ".join(mismatches)
            raise SystemExit(f"job {job_name} metadata changed ({joined}); use a new job name")

    queue = []
    for site in sites:
        for task in site["tasks"]:
            for arm in arms:
                for agent in agents:
                    for n in range(1, args.attempts + 1):
                        queue.append(
                            {
                                "site": site,
                                "task": task,
                                "arm": arm,
                                "agent": agent,
                                "n": n,
                            }
                        )

    done = set()
    if results_file.exists():
        contaminated_count = {}
        for line in results_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            key = f"{r['site']}|{r['task']}|{r['arm']}|{r['agent']}|{r['attempt']}"
            if not r.get("error"):
                done.add(key)
            if r.get("error") == "contaminated":
                contaminated_count[key] = contaminated_count.get(key, 0) + 1
                if contaminated_count[key] >= 2:
                    done.add(key)

    def key_of(a):
        return f"{a['site']['name']}|{a['task']['id']}|{a['arm']}|{a['agent']}|{a['n']}"

    pending = [a for a in queue if key_of(a) not in done]
    print(f"job {job_name}: {len(pending)} attempts to run ({len(done)} already done)")

    def append_row(row: dict) -> None:
        with _write_lock:
            with open(results_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")

    def run_attempt(a: dict) -> None:
        site, task = a["site"], a["task"]
        slug = f"{site['name']}-{task['id']}-{a['arm']}-{a['agent']}-{a['n']}"
        log_file = job_dir / "logs" / f"{slug}.jsonl"
        index_bundle_dir = Path(args.index_bundle_dir) / site["name"]
        bundle_variant = INDEX_BUNDLE_VARIANTS.get(a["arm"])
        bundle_metadata = (
            index_bundle_dir / bundle_variant / "metadata.json" if bundle_variant else None
        )
        requested_model = (
            args.claude_model if a["agent"] == "claude" else args.codex_model
        )
        base_row = {
            "site": site["name"],
            "task": task["id"],
            "arm": a["arm"],
            "agent": a["agent"],
            "attempt": a["n"],
            "model": requested_model,
            "cliVersion": cli_versions[a["agent"]],
            "expected": task.get("expected"),
            "legacyVisibility": task.get("legacyVisibility"),
            "benchmarkCommit": benchmark_commit,
            "benchmarkDirty": benchmark_dirty,
            "datasetSha256": dataset_sha256,
            "snapshotMode": args.snapshot_mode,
            "snapshotId": args.snapshot_id,
            "indexBundleSha256": (
                sha256_file(bundle_metadata)
                if bundle_metadata and bundle_metadata.exists()
                else None
            ),
            "pageSnapshotSha256": page_snapshot_hashes.get(site["name"]),
        }
        proxy = None
        try:
            log_file.unlink(missing_ok=True)
            proxy = start_proxy(
                ProxyConfig(
                    target=site["target"],
                    base_path=site["basePath"],
                    mode=a["arm"],
                    log_file=str(log_file),
                    rewrite_origins=site["rewriteOrigins"],
                    snapshot_mode=args.snapshot_mode,
                    snapshot_dir=str(Path(args.snapshot_dir) / site["name"]),
                    index_bundle_dir=str(index_bundle_dir),
                )
            )
            prompt = build_prompt(proxy.origin + site["basePath"], task["question"])
            result = RUNNERS[a["agent"]](
                prompt,
                AgentRunOpts(
                    model=requested_model,
                    max_turns=args.max_turns,
                    timeout_ms=args.timeout_min * 60_000,
                    transcript_file=str(job_dir / "transcripts" / f"{slug}.jsonl"),
                ),
            )
            if result.external_fetches > 0:
                append_row({
                    **base_row,
                    "error": "contaminated",
                    "externalSamples": result.external_samples,
                })
                print(f"CONTAMINATED {slug}: {' '.join(result.external_samples)}")
                return
            g = grade(result.answer, task.get("expected"), proxy.origin)
            log = read_proxy_log(log_file)
            append_row(
                {
                    **base_row,
                    "correct": g["correct"],
                    "offProxy": g["off_proxy"],
                    "answerUrl": g["answer_url"],
                    "model": result.model,
                    "fetches": log["fetches"],
                    "notFound": log["notFound"],
                    "turns": result.turns,
                    "inputTokens": result.input_tokens,
                    "outputTokens": result.output_tokens,
                    "durationMs": result.duration_ms,
                    "costUsd": result.cost_usd,
                    "externalFetches": result.external_fetches,
                    "unauditedFetches": result.unaudited_fetches,
                    "snapshotMisses": log["snapshotMisses"],
                    "generatedScopeFetches": log["generatedScopeFetches"],
                }
            )
            verdict = "DONE" if g["correct"] is None else "PASS" if g["correct"] else "FAIL"
            extra = (" OFF-PROXY" if g["off_proxy"] else "")
            print(
                f"{verdict} {slug} 404s={log['notFound']} "
                f"fetches={log['fetches']} turns={result.turns}{extra}"
            )
        except Exception as err:
            append_row({**base_row, "error": str(err)})
            print(f"ERROR {slug}: {str(err)[:200]}")
        finally:
            if proxy:
                proxy.close()

    if pending:
        with ThreadPoolExecutor(max_workers=min(args.concurrency, len(pending))) as pool:
            list(pool.map(run_attempt, pending))

    print_report(str(job_dir))

    finished = set()
    if results_file.exists():
        contaminated_count = {}
        for line in results_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            key = f"{r['site']}|{r['task']}|{r['arm']}|{r['agent']}|{r['attempt']}"
            if not r.get("error"):
                finished.add(key)
            if r.get("error") == "contaminated":
                contaminated_count[key] = contaminated_count.get(key, 0) + 1
                if contaminated_count[key] >= 2:
                    finished.add(key)
    incomplete = sum(1 for a in queue if key_of(a) not in finished)
    if incomplete > 0:
        print(f"{incomplete} attempts incomplete — rerun the same command to retry them")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
