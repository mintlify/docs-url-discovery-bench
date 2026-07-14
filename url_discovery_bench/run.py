import argparse
import json
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from .grade import grade
from .proxy import MODES, ProxyConfig, start_proxy
from .report import print_report
from .runners import RUNNERS, AgentRunOpts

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


def read_proxy_log(log_file: Path) -> dict:
    if not log_file.exists():
        return {"fetches": 0, "notFound": 0, "snapshotMisses": 0}
    entries = [json.loads(l) for l in log_file.read_text(encoding="utf-8").splitlines() if l.strip()]
    return {
        "fetches": len(entries),
        "notFound": sum(1 for e in entries if e.get("status") == 404),
        "snapshotMisses": sum(1 for e in entries if e.get("snapshotMiss")),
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
    args = ap.parse_args()

    dataset = json.loads(Path(args.dataset).read_text(encoding="utf-8"))
    sites = dataset["sites"]
    if args.sites:
        wanted = set(args.sites.split(","))
        sites = [s for s in sites if s["name"] in wanted]
    if args.tasks:
        wanted = set(args.tasks.split(","))
        for s in sites:
            s["tasks"] = [t for t in s["tasks"] if t["id"] in wanted]

    arms = args.arms.split(",")
    for arm in arms:
        if arm not in MODES:
            raise SystemExit(f"unknown arm {arm}")
    agents = args.agents.split(",")
    for agent in agents:
        if agent not in RUNNERS:
            raise SystemExit(f"unknown agent {agent}")
    cli_versions = {agent: cli_version(agent) for agent in agents}
    for agent, version in cli_versions.items():
        print(f"{agent} CLI: {version}")

    job_name = args.job or datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
    job_dir = Path("jobs") / job_name
    (job_dir / "logs").mkdir(parents=True, exist_ok=True)
    (job_dir / "transcripts").mkdir(parents=True, exist_ok=True)
    results_file = job_dir / "results.jsonl"

    queue = []
    for site in sites:
        for task in site["tasks"]:
            for arm in arms:
                for agent in agents:
                    for n in range(1, args.attempts + 1):
                        queue.append({"site": site, "task": task, "arm": arm, "agent": agent, "n": n})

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
        proxy = None
        try:
            log_file.unlink(missing_ok=True)
            proxy = start_proxy(ProxyConfig(
                target=site["target"],
                base_path=site["basePath"],
                mode=a["arm"],
                log_file=str(log_file),
                rewrite_origins=site["rewriteOrigins"],
                snapshot_mode=args.snapshot_mode,
                snapshot_dir=str(Path(args.snapshot_dir) / site["name"]),
            ))
            prompt = build_prompt(proxy.origin + site["basePath"], task["question"])
            result = RUNNERS[a["agent"]](prompt, AgentRunOpts(
                model=args.claude_model if a["agent"] == "claude" else args.codex_model,
                max_turns=args.max_turns,
                timeout_ms=args.timeout_min * 60_000,
                transcript_file=str(job_dir / "transcripts" / f"{slug}.jsonl"),
            ))
            if result.external_fetches > 0:
                append_row({"site": site["name"], "task": task["id"], "arm": a["arm"],
                            "agent": a["agent"], "attempt": a["n"], "error": "contaminated",
                            "externalSamples": result.external_samples})
                print(f"CONTAMINATED {slug}: {' '.join(result.external_samples)}")
                return
            g = grade(result.answer, task.get("expected"), proxy.origin)
            log = read_proxy_log(log_file)
            append_row({
                "site": site["name"], "task": task["id"], "arm": a["arm"], "agent": a["agent"],
                "attempt": a["n"], "correct": g["correct"], "offProxy": g["off_proxy"],
                "answerUrl": g["answer_url"], "model": result.model,
                "cliVersion": cli_versions[a["agent"]], "expected": task.get("expected"),
                "fetches": log["fetches"], "notFound": log["notFound"], "turns": result.turns,
                "inputTokens": result.input_tokens, "outputTokens": result.output_tokens,
                "durationMs": result.duration_ms, "costUsd": result.cost_usd,
                "externalFetches": result.external_fetches, "unauditedFetches": result.unaudited_fetches,
                "snapshotMisses": log["snapshotMisses"],
            })
            verdict = "DONE" if g["correct"] is None else "PASS" if g["correct"] else "FAIL"
            extra = (" OFF-PROXY" if g["off_proxy"] else "")
            print(f"{verdict} {slug} 404s={log['notFound']} fetches={log['fetches']} turns={result.turns}{extra}")
        except Exception as err:
            append_row({"site": site["name"], "task": task["id"], "arm": a["arm"],
                        "agent": a["agent"], "attempt": a["n"], "error": str(err)})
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
