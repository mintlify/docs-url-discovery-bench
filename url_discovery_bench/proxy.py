import json
import re
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import List, Optional

from .snapshot import Upstream, fetch_live, read_snapshot, write_snapshot

MODES = ["html", "md", "md-link", "md-inline", "md-link-v1", "md-link-v2"]

INDEX_BUNDLE_VARIANTS = {
    "md-link-v1": "v1",
    "md-link-v2": "v2",
}

LLMS_PATH = re.compile(r"/llms(-full)?\.txt(\?.*)?$")


@dataclass
class ProxyConfig:
    target: str
    base_path: str
    mode: str
    log_file: str
    rewrite_origins: List[str]
    snapshot_mode: str = "live"
    snapshot_dir: Optional[str] = None
    index_bundle_dir: Optional[str] = None


@dataclass
class Payload:
    status: int
    content_type: str
    body: bytes
    location: Optional[str] = None
    snapshot_miss: bool = False


def _blocked(mode: str, path: str) -> bool:
    bare = path.split("?")[0]
    if mode in ("html", "md") and LLMS_PATH.search(bare):
        return True
    if mode == "html" and bare.endswith(".md"):
        return True
    return False


def _strip_doc_index(md: str) -> str:
    lines = md.split("\n")
    i = 0
    while i < len(lines) and lines[i].strip() == "":
        i += 1
    if not (i < len(lines) and lines[i].startswith(">") and "Documentation Index" in lines[i]):
        return md
    while i < len(lines) and lines[i].startswith(">"):
        i += 1
    while i < len(lines) and lines[i].strip() == "":
        i += 1
    return "\n".join(lines[i:])


def _inline_doc_index(md: str, llms_txt: Optional[str]) -> str:
    if not llms_txt:
        return md
    return f"## Documentation Index\n\n{llms_txt}\n\n---\n\n{md}"


def _fetch_upstream(config: ProxyConfig, path: str) -> Upstream:
    bundle_variant = INDEX_BUNDLE_VARIANTS.get(config.mode)
    bare = path.split("?")[0]
    root_path = config.base_path + "/llms.txt"
    is_index_path = (
        bare == root_path
        or bool(LLMS_PATH.search(bare))
        or ("/_llms/" in bare and bare.endswith(".md"))
    )
    if bundle_variant:
        if not config.index_bundle_dir:
            raise RuntimeError(f"{config.mode} requires an index bundle directory")
        bundle_dir = str(Path(config.index_bundle_dir) / bundle_variant)
        snap = read_snapshot(bundle_dir, "md", path)
        if snap:
            return snap
        if is_index_path:
            return Upstream(status=404, content_type="text/plain", body="Not Found")

    variant = "html" if config.mode == "html" else "md"
    if config.snapshot_mode == "replay":
        snap = read_snapshot(config.snapshot_dir, variant, path)
        if snap:
            return snap
        bare = path.split("?")[0]
        if len(bare) > 1 and bare.endswith("/"):
            alt = bare[:-1]
            if read_snapshot(config.snapshot_dir, variant, alt):
                return Upstream(status=308, content_type="text/plain", body="",
                                location=config.target + alt)
        return Upstream(status=404, content_type="text/plain", body="Not Found", snapshot_miss=True)
    up = fetch_live(config.target, variant, path)
    if config.snapshot_mode == "record" and "?" not in path:
        write_snapshot(config.snapshot_dir, variant, path, up)
    return up


def _is_text_ct(ct: str) -> bool:
    return ("text/" in ct) or ("json" in ct) or ("xml" in ct)


def _handle(config: ProxyConfig, llms_txt: Optional[str], path: str, proxy_origin: str) -> Payload:
    if _blocked(config.mode, path):
        return Payload(status=404, content_type="text/plain", body=b"Not Found")
    upstream = _fetch_upstream(config, path)
    if 300 <= upstream.status < 400:
        location = upstream.location or ""
        for o in config.rewrite_origins:
            location = location.replace(o, proxy_origin)
        return Payload(status=upstream.status, content_type="text/plain", body=b"", location=location)
    if isinstance(upstream.body, bytes) and not _is_text_ct(upstream.content_type):
        return Payload(status=upstream.status, content_type=upstream.content_type,
                       body=upstream.body, snapshot_miss=upstream.snapshot_miss)
    text = upstream.body if isinstance(upstream.body, str) else upstream.body.decode("utf-8", "replace")
    if upstream.status < 400 and "markdown" in upstream.content_type:
        if config.mode == "md":
            text = _strip_doc_index(text)
        if config.mode == "md-inline" and not LLMS_PATH.search(path):
            text = _inline_doc_index(_strip_doc_index(text), llms_txt)
    for o in config.rewrite_origins:
        text = text.replace(o, proxy_origin)
    return Payload(status=upstream.status, content_type=upstream.content_type,
                   body=text.encode("utf-8"), snapshot_miss=upstream.snapshot_miss)


def _fetch_llms_txt(config: ProxyConfig) -> str:
    path = config.base_path + "/llms.txt"
    up = _fetch_upstream(config, path)
    if up.status != 200:
        raise RuntimeError(f"failed to fetch {config.target}{path}: {up.status}")
    return up.body if isinstance(up.body, str) else up.body.decode("utf-8", "replace")


@dataclass
class ProxyHandle:
    origin: str
    port: int
    _server: ThreadingHTTPServer
    _thread: threading.Thread

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


def start_proxy(config: ProxyConfig) -> ProxyHandle:
    Path(config.log_file).parent.mkdir(parents=True, exist_ok=True)
    llms_txt = _fetch_llms_txt(config) if config.mode == "md-inline" else None
    log_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            path = self.path or "/"
            try:
                out = _handle(config, llms_txt, path, self.server.origin)
                entry = {"t": int(time.time() * 1000), "mode": config.mode,
                         "path": path, "status": out.status}
                if out.snapshot_miss:
                    entry["snapshotMiss"] = True
                with log_lock:
                    with open(config.log_file, "a", encoding="utf-8") as f:
                        f.write(json.dumps(entry) + "\n")
                self.send_response(out.status)
                self.send_header("content-type", out.content_type)
                if out.location:
                    self.send_header("location", out.location)
                self.send_header("content-length", str(len(out.body)))
                self.end_headers()
                self.wfile.write(out.body)
            except Exception as err:
                with log_lock:
                    with open(config.log_file, "a", encoding="utf-8") as f:
                        f.write(json.dumps({"t": int(time.time() * 1000), "mode": config.mode,
                                            "path": path, "status": 502}) + "\n")
                body = str(err).encode("utf-8")
                self.send_response(502)
                self.send_header("content-type", "text/plain")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    server.origin = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return ProxyHandle(origin=server.origin, port=port, _server=server, _thread=thread)
