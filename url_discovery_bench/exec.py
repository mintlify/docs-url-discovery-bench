import json
import os
import signal
import subprocess
from dataclasses import dataclass
from typing import List


@dataclass
class ExecResult:
    stdout: str
    stderr: str
    code: int
    timed_out: bool


def exec_cmd(bin: str, args: List[str], cwd: str, timeout_ms: int) -> ExecResult:
    proc = subprocess.Popen(
        [bin, *args],
        cwd=cwd,
        env=os.environ,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout_ms / 1000)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            proc.kill()
        stdout, stderr = proc.communicate()
    return ExecResult(stdout=stdout or "", stderr=stderr or "", code=proc.returncode, timed_out=timed_out)


def parse_json_lines(stdout: str) -> List[dict]:
    out = []
    for line in stdout.split("\n"):
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out
