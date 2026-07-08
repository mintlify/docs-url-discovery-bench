import re
from typing import List

FETCH_BINS = re.compile(r"^(curl|wget|aria2c|xh|http|https)$")
URL_RE = re.compile(r"https?://([^\s/\"'<>)\]]+)", re.IGNORECASE)
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
SKIP = {"env", "do", "then", "else", "elif", "if", "while", "until", "exec",
        "command", "time", "nohup", "sudo", "nice", "timeout"}


def _is_local_host(host_port: str) -> bool:
    host = host_port.split(":")[0].lower()
    return host in ("127.0.0.1", "localhost", "0.0.0.0")


def _fetch_segments(command: str) -> List[str]:
    segments = re.split(r"\|\||&&|;|\||\n", command)
    out = []
    for seg in segments:
        seg = seg.strip()
        words = seg.split()
        i = 0
        while i < len(words) and (_ASSIGN.match(words[i]) or words[i] in SKIP):
            i += 1
        bin = (words[i] if i < len(words) else "").split("/")[-1]
        if FETCH_BINS.match(bin):
            out.append(seg)
    return out


def external_urls(command: str) -> List[str]:
    hits = []
    for seg in _fetch_segments(command):
        for m in URL_RE.finditer(seg):
            if not _is_local_host(m.group(1)):
                hits.append(m.group(0))
    return hits


def unaudited_fetches(command: str) -> int:
    count = 0
    for seg in _fetch_segments(command):
        has_literal_url = URL_RE.search(seg) is not None
        if not has_literal_url and "$" in seg:
            count += 1
    return count


def audit_commands(commands: List[str]) -> dict:
    all_hits = [u for c in commands for u in external_urls(c)]
    return {
        "external_fetches": len(all_hits),
        "samples": all_hits[:5],
        "unaudited": sum(unaudited_fetches(c) for c in commands),
    }
