"""Run URL-discovery questions against a local docfs mount.

This is deliberately separate from ``run.py``: docfs gives agents files rather
than HTTP URLs, so HTTP fetch and 404 metrics do not apply. Results instead
record shell-command count and the docfs cache bytes/pages fetched per attempt.
"""

import argparse
import json
import os
import re
import subprocess
import threading
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from .grade import grade
from .runners import AgentRunOpts, RUNNERS


_write_lock = threading.Lock()
_DOMAIN_STATUS = re.compile(r"^\s*(\S+)\s+(\d+) pages\s+(\d+) bytes cached$")
_FILESYSTEM_TOOLS = ",".join([
    "Bash(ls:*)", "Bash(find:*)", "Bash(rg:*)", "Bash(grep:*)", "Bash(cat:*)",
    "Bash(sed:*)", "Bash(head:*)", "Bash(tail:*)", "Bash(wc:*)", "Bash(pwd)",
])


def build_prompt(source: Path, base_path: str, question: str) -> str:
    root = source / base_path.lstrip("/")
    url_prefix = base_path or "/"
    return (
        f"A documentation site is available locally at {root}.\n\n"
        f"Question: {question}\n\n"
        "Find the specific documentation page that answers the question. Explore only "
        "the local documentation directory with shell commands; do not use the network, "
        "curl, or prior knowledge. The files are Markdown and their paths map to the "
        "site's URL paths.\n\n"
        f"When you have found the page, reply with its documentation-site-relative path "
        f"on the final line. Include the site's URL prefix {url_prefix!r}, even though "
        "the local directory starts after that prefix; omit the .md suffix:\n"
        "ANSWER: /path/to/page"
    )


def docfs_command(docfs_bin: str, cache_home: str, *args: str) -> str:
    env = os.environ.copy()
    env["XDG_CACHE_HOME"] = cache_home
    result = subprocess.run(
        [docfs_bin, *args], env=env, capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout).strip())
    return result.stdout


def evict_and_status(docfs_bin: str, cache_home: str, domain: str) -> dict:
    docfs_command(docfs_bin, cache_home, "evict", domain)
    status = docfs_command(docfs_bin, cache_home, "status")
    for line in status.splitlines():
        match = _DOMAIN_STATUS.match(line)
        if match and match.group(1) == domain:
            return {"pagesCached": int(match.group(2)), "cacheBytes": int(match.group(3))}
    return {"pagesCached": 0, "cacheBytes": 0}


def main() -> None:
    ap = argparse.ArgumentParser(prog="url_discovery_bench.docfs_run")
    ap.add_argument("--dataset", default="dataset/full.json")
    ap.add_argument("--agents", default="claude,codex")
    ap.add_argument("--attempts", type=int, default=1)
    ap.add_argument("--tasks")
    ap.add_argument("--sites")
    ap.add_argument("--claude-model", default="claude-sonnet-5")
    ap.add_argument("--codex-model", default="gpt-5.5")
    ap.add_argument("--job")
    ap.add_argument("--max-turns", type=int)
    ap.add_argument("--timeout-min", type=int, default=8)
    ap.add_argument("--docfs-bin", required=True)
    ap.add_argument("--mount-path", required=True)
    ap.add_argument("--cache-home", required=True)
    args = ap.parse_args()

    dataset = json.loads(Path(args.dataset).read_text(encoding="utf-8"))
    sites = dataset["sites"]
    if args.sites:
        wanted = set(args.sites.split(","))
        sites = [s for s in sites if s["name"] in wanted]
    if args.tasks:
        wanted = set(args.tasks.split(","))
        for site in sites:
            site["tasks"] = [task for task in site["tasks"] if task["id"] in wanted]

    agents = args.agents.split(",")
    for agent in agents:
        if agent not in RUNNERS:
            raise SystemExit(f"unknown agent {agent}")

    mount_path = Path(args.mount_path)
    if not mount_path.is_dir():
        raise SystemExit(f"docfs mount is not available at {mount_path}")

    job_name = args.job or datetime.now().strftime("docfs-%Y-%m-%dT%H-%M-%S")
    job_dir = Path("jobs") / job_name
    (job_dir / "transcripts").mkdir(parents=True, exist_ok=True)
    results_file = job_dir / "results.jsonl"

    queue = [
        {"site": site, "task": task, "agent": agent, "attempt": attempt}
        for site in sites
        for task in site["tasks"]
        for agent in agents
        for attempt in range(1, args.attempts + 1)
    ]
    done = set()
    if results_file.exists():
        for line in results_file.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                if not row.get("error"):
                    done.add(f"{row['site']}|{row['task']}|{row['agent']}|{row['attempt']}")

    def key_of(item: dict) -> str:
        return f"{item['site']['name']}|{item['task']['id']}|{item['agent']}|{item['attempt']}"

    pending = [item for item in queue if key_of(item) not in done]
    print(f"job {job_name}: {len(pending)} docfs attempts to run ({len(done)} already done)")

    def append_row(row: dict) -> None:
        with _write_lock:
            with open(results_file, "a", encoding="utf-8") as output:
                output.write(json.dumps(row) + "\n")

    # A shared mount/cache must be cold per attempt, so keep attempts serial.
    for item in pending:
        site, task = item["site"], item["task"]
        domain = urlparse(site["target"]).netloc
        slug = f"{site['name']}-{task['id']}-docfs-{item['agent']}-{item['attempt']}"
        try:
            evict_and_status(args.docfs_bin, args.cache_home, domain)
            prompt = build_prompt(mount_path / domain, site["basePath"], task["question"])
            result = RUNNERS[item["agent"]](prompt, AgentRunOpts(
                model=args.claude_model if item["agent"] == "claude" else args.codex_model,
                max_turns=args.max_turns,
                timeout_ms=args.timeout_min * 60_000,
                transcript_file=str(job_dir / "transcripts" / f"{slug}.jsonl"),
                allowed_tools=_FILESYSTEM_TOOLS,
                network_access=False,
            ))
            metrics = docfs_command(args.docfs_bin, args.cache_home, "status")
            cache = {"pagesCached": 0, "cacheBytes": 0}
            for line in metrics.splitlines():
                match = _DOMAIN_STATUS.match(line)
                if match and match.group(1) == domain:
                    cache = {"pagesCached": int(match.group(2)), "cacheBytes": int(match.group(3))}
                    break
            graded = grade(result.answer, task.get("expected"), "http://docfs.local")
            row = {
                "site": site["name"], "task": task["id"], "arm": "docfs",
                "agent": item["agent"], "attempt": item["attempt"], "correct": graded["correct"],
                "answerUrl": graded["answer_url"], "model": result.model,
                "expected": task.get("expected"), "shellCommands": len(result.commands or []),
                "pagesCached": cache["pagesCached"], "cacheBytes": cache["cacheBytes"],
                "inputTokens": result.input_tokens, "outputTokens": result.output_tokens,
                "durationMs": result.duration_ms, "costUsd": result.cost_usd,
                "externalFetches": result.external_fetches,
            }
            append_row(row)
            verdict = "PASS" if graded["correct"] else "FAIL"
            print(f"{verdict} {slug} commands={row['shellCommands']} pages={row['pagesCached']}")
        except Exception as err:
            append_row({"site": site["name"], "task": task["id"], "arm": "docfs",
                        "agent": item["agent"], "attempt": item["attempt"], "error": str(err)})
            print(f"ERROR {slug}: {str(err)[:200]}")

    rows = [json.loads(line) for line in results_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    groups = {}
    for row in rows:
        if not row.get("error"):
            groups.setdefault(row["agent"], []).append(row)
    print("agent | n | accuracy % | shell commands | pages cached | cache MiB | input tok (k) | sec")
    print("-+-" * 8)
    for agent, group in sorted(groups.items()):
        graded = [row for row in group if row.get("correct") is not None]
        accuracy = 100 * sum(row["correct"] for row in graded) / len(graded) if graded else None
        average = lambda field: sum(row[field] for row in group) / len(group)
        print(f"{agent} | {len(group)} | {accuracy:.1f} | {average('shellCommands'):.1f} | "
              f"{average('pagesCached'):.1f} | {average('cacheBytes') / 1024 / 1024:.1f} | "
              f"{average('inputTokens') / 1000:.1f} | {average('durationMs') / 1000:.1f}")


if __name__ == "__main__":
    main()
