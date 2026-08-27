import base64
import gzip
import hashlib
import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Union

import requests

Variant = str  # 'html' | 'md'
SnapshotMode = str  # 'live' | 'record' | 'replay'


@dataclass
class Upstream:
    status: int
    content_type: str
    body: Union[str, bytes]
    location: Optional[str] = None
    snapshot_miss: bool = False
    headers: Optional[Dict[str, str]] = None


def snapshot_file_path(dir: str, variant: Variant, path: str) -> Path:
    key = path.split("?")[0].split("#")[0]
    h = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
    return Path(dir) / variant / f"{h}.json"


def has_snapshot(dir: str, variant: Variant, path: str) -> bool:
    return snapshot_file_path(dir, variant, path).exists()


def read_snapshot(dir: str, variant: Variant, path: str) -> Optional[Upstream]:
    file = snapshot_file_path(dir, variant, path)
    if not file.exists():
        return None
    try:
        snap = json.loads(file.read_text("utf-8"))
        if snap["encoding"] == "gzip-base64":
            body = gzip.decompress(base64.b64decode(snap["body"]))
        else:
            body = snap["body"].encode("utf-8")
        return Upstream(
            status=snap["status"],
            content_type=snap["contentType"],
            location=snap.get("location"),
            body=body,
        )
    except Exception:
        return None


def write_snapshot(dir: str, variant: Variant, path: str, up: Upstream) -> None:
    file = snapshot_file_path(dir, variant, path)
    file.parent.mkdir(parents=True, exist_ok=True)
    raw = up.body.encode("utf-8") if isinstance(up.body, str) else up.body
    snap = {
        "path": path.split("?")[0].split("#")[0],
        "status": up.status,
        "contentType": up.content_type,
        "location": up.location,
        "encoding": "gzip-base64",
        "body": base64.b64encode(gzip.compress(raw)).decode("ascii"),
    }
    tmp = file.with_name(f"{file.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    tmp.write_text(json.dumps(snap))
    tmp.replace(file)


def accept_for(variant: Variant) -> str:
    return "text/html,application/xhtml+xml" if variant == "html" else "text/markdown"


def fetch_live(target: str, variant: Variant, path: str) -> Upstream:
    res = requests.get(
        target + path,
        headers={"accept": accept_for(variant), "user-agent": "url-discovery-bench/0.1"},
        allow_redirects=False,
        timeout=20,
    )
    if 300 <= res.status_code < 400:
        return Upstream(
            status=res.status_code,
            content_type="text/plain",
            body="",
            location=res.headers.get("location", ""),
            headers=dict(res.headers),
        )
    content_type = res.headers.get("content-type", "application/octet-stream")
    if not _is_text(content_type):
        return Upstream(
            status=res.status_code,
            content_type=content_type,
            body=res.content,
            headers=dict(res.headers),
        )
    return Upstream(
        status=res.status_code,
        content_type=content_type,
        body=res.text,
        headers=dict(res.headers),
    )


def _is_text(content_type: str) -> bool:
    return ("text/" in content_type) or ("json" in content_type) or ("xml" in content_type)
