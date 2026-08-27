import argparse
import hashlib
import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse

from url_discovery_bench.snapshot import fetch_live, write_snapshot


LINK_RE = re.compile(r"\]\(([^)]+)\)")


def body_text(body: object) -> str:
    if isinstance(body, str):
        return body
    if isinstance(body, bytes):
        return body.decode("utf-8", "replace")
    raise TypeError(f"unsupported response body: {type(body).__name__}")


def normalize_path(raw_url: str, site: dict) -> Optional[str]:
    root_url = site["target"] + site["basePath"] + "/"
    parsed = urlparse(urljoin(root_url, raw_url.strip()))
    allowed_hosts = {
        urlparse(origin).netloc for origin in [site["target"], *site["rewriteOrigins"]]
    }
    if parsed.netloc and parsed.netloc not in allowed_hosts:
        return None
    return parsed.path.rstrip("/") or "/"


def expected_paths(task: dict, site: dict) -> list[str]:
    expected = task.get("expected")
    values = expected if isinstance(expected, list) else [expected]
    paths = []
    for value in values:
        if not isinstance(value, str):
            continue
        path = normalize_path(value, site)
        if path:
            paths.append(path.removesuffix(".md"))
    return paths


def response_sha256(metadata: dict, path: str) -> Optional[str]:
    for response in metadata.get("responses", []):
        if response.get("path") == path:
            value = response.get("sha256")
            return value if isinstance(value, str) else None
    return None


def response_row(metadata: dict, path: str) -> Optional[dict]:
    for response in metadata.get("responses", []):
        if response.get("path") == path:
            return response
    return None


def normalized_headers(headers: Optional[dict]) -> dict:
    return {key.lower(): value for key, value in (headers or {}).items()}


def git_commit() -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30
    )
    return result.stdout.strip() or "unknown"


def git_dirty() -> bool:
    result = subprocess.run(
        ["git", "status", "--porcelain"], capture_output=True, text=True, timeout=30
    )
    return bool(result.stdout.strip())


def capture_site(
    site: dict,
    variant: str,
    output_dir: Path,
    snapshot_id: str,
    dataset_sha256: str,
    benchmark_commit: str,
    benchmark_dirty: bool,
) -> None:
    root_path = site.get("classificationRoot", site["basePath"] + "/llms.txt")
    entrypoints = site.get("indexEntrypoints", [root_path])
    scope_prefix = site["basePath"] + "/_llms/"
    bundle_dir = output_dir / snapshot_id / site["name"] / variant
    queue = list(entrypoints)
    seen = set()
    response_rows = []
    root_pages = set()
    all_pages = set()
    child_scopes = set()

    probe_path = expected_paths(site["tasks"][0], site)[0]
    probe_response = fetch_live(site["target"], "html", probe_path)
    if probe_response.status != 200:
        raise RuntimeError(f"{site['name']} source probe returned {probe_response.status}")
    probe_text = body_text(probe_response.body)
    probe_headers = normalized_headers(probe_response.headers)
    probe_sha256 = hashlib.sha256(probe_text.encode("utf-8")).hexdigest()
    probe_revision_parts = []
    if probe_headers.get("x-version"):
        probe_revision_parts.append(f"x-version:{probe_headers['x-version']}")
    if probe_headers.get("etag"):
        probe_revision_parts.append(f"etag:{probe_headers['etag']}")
    probe_revision_parts.append(f"sha256:{probe_sha256}")
    probe_revision = "|".join(probe_revision_parts)
    source_probe = {
        "path": probe_path,
        "sourceVersion": probe_headers.get("x-version"),
        "etag": probe_headers.get("etag"),
        "sha256": probe_sha256,
        "revisionIdentity": probe_revision,
    }

    while queue:
        path = queue.pop(0)
        if path in seen:
            continue
        seen.add(path)
        response = fetch_live(site["target"], "md", path)
        if response.status != 200:
            raise RuntimeError(f"{site['name']} {path} returned {response.status}")
        text = body_text(response.body)
        response_headers = normalized_headers(response.headers)
        write_snapshot(str(bundle_dir), "md", path, response)
        response_rows.append(
            {
                "path": path,
                "contentType": response.content_type,
                "bytes": len(text.encode("utf-8")),
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "sourceVersion": response_headers.get("x-version"),
                "clientVersion": response_headers.get("x-mintlify-client-version"),
                "etag": response_headers.get("etag"),
            }
        )

        for raw_link in LINK_RE.findall(text):
            linked_path = normalize_path(raw_link, site)
            if not linked_path:
                continue
            if linked_path in entrypoints:
                if linked_path not in seen:
                    queue.append(linked_path)
                continue
            normalized = linked_path.removesuffix(".md")
            if linked_path.startswith(scope_prefix) and linked_path.endswith(".md"):
                child_scopes.add(linked_path)
                if linked_path not in seen:
                    queue.append(linked_path)
                continue
            all_pages.add(normalized)
            if path == root_path:
                root_pages.add(normalized)

    task_reachability = {}
    validation_errors = []
    for task in site["tasks"]:
        expected = expected_paths(task, site)
        root_reachable = any(path in root_pages for path in expected)
        tree_reachable = any(path in all_pages for path in expected)
        task_reachability[task["id"]] = {
            "legacyVisibility": task.get("legacyVisibility"),
            "rootReachable": root_reachable,
            "treeReachable": tree_reachable,
        }
        visibility = task.get("legacyVisibility")
        if variant == "v1" and visibility == "visible" and not root_reachable:
            validation_errors.append(f"{task['id']} is declared visible but is absent from v1")
        if variant == "v1" and visibility == "omitted" and root_reachable:
            validation_errors.append(f"{task['id']} is declared omitted but is present in v1")
        if variant == "v2" and expected and not tree_reachable:
            validation_errors.append(f"{task['id']} is not reachable through the v2 tree")

    has_omitted_tasks = any(
        task.get("legacyVisibility") == "omitted" for task in site["tasks"]
    )
    if variant == "v2" and has_omitted_tasks and not child_scopes:
        validation_errors.append("v2 captured no generated child scopes for an omitted-page site")
    if variant == "v2":
        v1_metadata_path = output_dir / snapshot_id / site["name"] / "v1" / "metadata.json"
        if not v1_metadata_path.exists():
            validation_errors.append("v2 capture requires a paired v1 capture first")
        else:
            v1_metadata = json.loads(v1_metadata_path.read_text(encoding="utf-8"))
            v1_root = response_row(v1_metadata, root_path)
            v2_root = response_row({"responses": response_rows}, root_path)
            v1_version = v1_root.get("sourceVersion") if v1_root else None
            v2_version = v2_root.get("sourceVersion") if v2_root else None
            if v1_version and v2_version and v1_version != v2_version:
                validation_errors.append(
                    f"source deployment changed between v1 and v2: "
                    f"{v1_version} != {v2_version}"
                )
            v1_probe_revision = v1_metadata.get("sourceProbe", {}).get(
                "revisionIdentity"
            )
            if v1_probe_revision != probe_revision:
                validation_errors.append(
                    f"source probe changed between v1 and v2: "
                    f"{v1_probe_revision} != {probe_revision}"
                )
    if variant == "v2" and site.get("evaluationRole") == "regression-baseline":
        v1_metadata_path = output_dir / snapshot_id / site["name"] / "v1" / "metadata.json"
        if not v1_metadata_path.exists():
            validation_errors.append("regression baseline requires a v1 capture first")
        else:
            v1_metadata = json.loads(v1_metadata_path.read_text(encoding="utf-8"))
            v1_root_sha256 = response_sha256(v1_metadata, root_path)
            v2_root_sha256 = response_sha256({"responses": response_rows}, root_path)
            if not v1_root_sha256 or not v2_root_sha256:
                validation_errors.append("regression baseline is missing a captured root")
            elif v1_root_sha256 != v2_root_sha256:
                validation_errors.append("v2 root is not byte-equivalent to v1")

    metadata = {
        "schemaVersion": 1,
        "capturedAt": datetime.now(timezone.utc).isoformat(),
        "snapshotId": snapshot_id,
        "datasetSha256": dataset_sha256,
        "benchmarkCommit": benchmark_commit,
        "benchmarkDirty": benchmark_dirty,
        "expectedFeatureFlagState": "disabled" if variant == "v1" else "enabled",
        "sourceProbe": source_probe,
        "site": site["name"],
        "target": site["target"],
        "basePath": site["basePath"],
        "variant": variant,
        "rootPath": root_path,
        "indexEntrypoints": entrypoints,
        "responses": response_rows,
        "childScopes": sorted(child_scopes),
        "advertisedPages": sorted(all_pages),
        "taskReachability": task_reachability,
        "validationErrors": validation_errors,
    }
    metadata_path = bundle_dir / "metadata.json"
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.write_text(
        json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    if validation_errors:
        details = "; ".join(validation_errors)
        raise RuntimeError(f"{site['name']} {variant} validation failed: {details}")
    print(
        f"{site['name']} {variant}: {len(response_rows)} indexes, "
        f"{len(child_scopes)} child scopes, {len(all_pages)} advertised pages"
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="capture-indexes.py")
    parser.add_argument("--dataset", default="dataset/llms-v2.json")
    parser.add_argument("--variant", choices=["v1", "v2"], required=True)
    parser.add_argument("--snapshot-id", required=True)
    parser.add_argument("--output-dir", default="index-bundles")
    parser.add_argument("--sites")
    args = parser.parse_args()

    dataset_path = Path(args.dataset)
    dataset_bytes = dataset_path.read_bytes()
    dataset = json.loads(dataset_bytes)
    dataset_sha256 = hashlib.sha256(dataset_bytes).hexdigest()
    benchmark_commit = git_commit()
    benchmark_dirty = git_dirty()
    if benchmark_commit == "unknown" or benchmark_dirty:
        raise SystemExit("index capture requires a clean, committed benchmark worktree")
    sites = dataset["sites"]
    if args.sites:
        wanted = set(args.sites.split(","))
        sites = [site for site in sites if site["name"] in wanted]
    if not sites:
        raise SystemExit("no sites selected")

    failures = []
    for site in sites:
        try:
            capture_site(
                site,
                args.variant,
                Path(args.output_dir),
                args.snapshot_id,
                dataset_sha256,
                benchmark_commit,
                benchmark_dirty,
            )
        except Exception as error:
            failures.append(f"{site['name']}: {error}")
            print(f"FAIL {site['name']}: {error}")
    if failures:
        raise SystemExit("\n".join(failures))


if __name__ == "__main__":
    main()
