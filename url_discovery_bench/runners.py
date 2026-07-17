import shutil
import tempfile
import time
from dataclasses import dataclass
from typing import Optional

from .audit import audit_commands
from .exec import exec_cmd, parse_json_lines


@dataclass
class AgentRunOpts:
    timeout_ms: int
    model: Optional[str] = None
    max_turns: Optional[int] = None
    transcript_file: Optional[str] = None
    allowed_tools: Optional[str] = None
    network_access: bool = True


@dataclass
class AgentResult:
    answer: str
    input_tokens: int
    output_tokens: int
    turns: int
    duration_ms: int
    model: str
    external_fetches: int
    external_samples: list
    unaudited_fetches: int
    cost_usd: Optional[float] = None
    commands: list[str] = None


def run_claude(prompt: str, opts: AgentRunOpts) -> AgentResult:
    cwd = tempfile.mkdtemp(prefix="udb-")
    args = [
        "-p", prompt,
        "--output-format", "stream-json",
        "--verbose",
        "--allowedTools", opts.allowed_tools or "Bash(curl:*)",
        "--disallowedTools", "WebFetch,WebSearch,Task,Read,Write,Edit,Glob,Grep,NotebookEdit,TodoWrite",
        "--strict-mcp-config", "--mcp-config", "{}",
    ]
    if opts.max_turns:
        args += ["--max-turns", str(opts.max_turns)]
    if opts.model:
        args += ["--model", opts.model]
    try:
        r = exec_cmd("claude", args, cwd, opts.timeout_ms)
        if opts.transcript_file:
            with open(opts.transcript_file, "w", encoding="utf-8") as f:
                f.write(r.stdout)
        if r.timed_out:
            raise RuntimeError(f"agent timed out after {opts.timeout_ms}ms")
        events = parse_json_lines(r.stdout)
        result = next((e for e in events if e.get("type") == "result"), None)
        if result is None:
            raise RuntimeError(f"no result event (exit {r.code}): {r.stderr[:500]}")
        if result.get("is_error") or result.get("api_error_status"):
            raise RuntimeError(f"api error {result.get('api_error_status')}: {str(result.get('result',''))[:200]}")
        usage = result.get("usage") or {}
        commands = []
        for e in events:
            if e.get("type") != "assistant":
                continue
            for block in (e.get("message") or {}).get("content", []) or []:
                if block.get("type") == "tool_use" and block.get("name") == "Bash":
                    commands.append(str((block.get("input") or {}).get("command", "")))
        audit = audit_commands(commands)
        init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), None)
        return AgentResult(
            answer=result.get("result", "") or "",
            input_tokens=(usage.get("input_tokens", 0)
                          + usage.get("cache_read_input_tokens", 0)
                          + usage.get("cache_creation_input_tokens", 0)),
            output_tokens=usage.get("output_tokens", 0),
            turns=result.get("num_turns", 0),
            duration_ms=result.get("duration_ms", 0),
            cost_usd=result.get("total_cost_usd"),
            model=(init or {}).get("model") or opts.model or "cli-default",
            external_fetches=audit["external_fetches"],
            external_samples=audit["samples"],
            unaudited_fetches=audit["unaudited"],
            commands=commands,
        )
    finally:
        shutil.rmtree(cwd, ignore_errors=True)


def run_codex(prompt: str, opts: AgentRunOpts) -> AgentResult:
    cwd = tempfile.mkdtemp(prefix="udb-")
    args = [
        "exec", "--json", "--ephemeral", "--ignore-user-config",
        "--skip-git-repo-check", "--sandbox", "workspace-write",
        "-c", f"sandbox_workspace_write.network_access={'true' if opts.network_access else 'false'}",
        "-c", 'approval_policy="never"',
    ]
    if opts.model:
        args += ["--model", opts.model]
    args.append(prompt)

    started = time.time()
    try:
        r = exec_cmd("codex", args, cwd, opts.timeout_ms)
        if opts.transcript_file:
            with open(opts.transcript_file, "w", encoding="utf-8") as f:
                f.write(r.stdout)
        if r.timed_out:
            raise RuntimeError(f"agent timed out after {opts.timeout_ms}ms")
        events = parse_json_lines(r.stdout)
        messages = [e for e in events
                    if e.get("type") == "item.completed" and (e.get("item") or {}).get("type") == "agent_message"]
        if not messages:
            raise RuntimeError(f"no agent_message event (exit {r.code}): {r.stderr[:500]}")
        commands = [e for e in events
                    if e.get("type") == "item.completed" and (e.get("item") or {}).get("type") == "command_execution"]
        usages = [e.get("usage") or {} for e in events if e.get("type") == "turn.completed"]
        audit = audit_commands([str((e.get("item") or {}).get("command", "")) for e in commands])
        return AgentResult(
            answer=(messages[-1].get("item") or {}).get("text", "") or "",
            input_tokens=sum(u.get("input_tokens", 0) for u in usages),
            output_tokens=sum(u.get("output_tokens", 0) for u in usages),
            turns=len(commands) + len(messages),
            duration_ms=int((time.time() - started) * 1000),
            model=opts.model or "cli-default",
            external_fetches=audit["external_fetches"],
            external_samples=audit["samples"],
            unaudited_fetches=audit["unaudited"],
            commands=[str((e.get("item") or {}).get("command", "")) for e in commands],
        )
    finally:
        shutil.rmtree(cwd, ignore_errors=True)


RUNNERS = {"claude": run_claude, "codex": run_codex}
