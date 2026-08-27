"""Evaluate the ENG-10772 paired md-link-v1 versus md-link-v2 launch gates."""

import argparse
import hashlib
import json
import statistics
from collections import defaultdict
from pathlib import Path


ARMS = ("md-link-v1", "md-link-v2")
PRIMARY_AGENTS = ("claude", "codex")


def load_rows(path: Path) -> tuple[list[dict], list[dict]]:
    rows = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return (
        [row for row in rows if not row.get("error")],
        [row for row in rows if row.get("error")],
    )


def accuracy(rows: list[dict]) -> float:
    graded = [row for row in rows if row.get("correct") in (True, False)]
    if not graded:
        return 0.0
    return sum(1 for row in graded if row["correct"]) / len(graded)


def mean(rows: list[dict], key: str) -> float:
    if not rows:
        return 0.0
    return sum(float(row.get(key) or 0) for row in rows) / len(rows)


def median(rows: list[dict], key: str) -> float:
    if not rows:
        return 0.0
    return statistics.median(float(row.get(key) or 0) for row in rows)


def ratio(value: float, baseline: float) -> float:
    if baseline == 0:
        return 1.0 if value == 0 else float("inf")
    return value / baseline


def summarize(rows: list[dict]) -> dict:
    return {
        "attempts": len(rows),
        "accuracy": accuracy(rows),
        "notFoundPerTask": mean(rows, "notFound"),
        "medianFetches": median(rows, "fetches"),
        "medianInputTokens": median(rows, "inputTokens"),
        "medianWallTimeMs": median(rows, "durationMs"),
        "generatedScopeFetchesPerTask": mean(rows, "generatedScopeFetches"),
    }


def coverage_errors(
    valid_rows: list[dict],
    failed_rows: list[dict],
    tasks: list[tuple[str, str, str]],
    expected_attempts: int,
) -> list[str]:
    cells = defaultdict(int)
    for row in [*valid_rows, *failed_rows]:
        if row.get("arm") not in ARMS:
            continue
        if not row.get("error"):
            cells[(row["site"], row["task"], row["agent"], row["arm"])] += 1

    errors = []
    for site, task, visibility in sorted(tasks):
        if visibility == "missing":
            errors.append(f"{site}/{task} has no legacyVisibility")
        for agent in PRIMARY_AGENTS:
            for arm in ARMS:
                count = cells[(site, task, agent, arm)]
                if count != expected_attempts:
                    errors.append(
                        f"{site}/{task}/{agent}/{arm} has {count} valid attempts; "
                        f"expected {expected_attempts}"
                    )
    return errors


def selected_tasks(dataset: dict, job_metadata: dict) -> list[tuple[str, str, str]]:
    selected_sites = set(job_metadata.get("selectedSites", []))
    selected_task_filter = job_metadata.get("selectedTasks") or ""
    selected_task_ids = set(selected_task_filter.split(",")) if selected_task_filter else set()
    tasks = []
    for site in dataset.get("sites", []):
        if selected_sites and site.get("name") not in selected_sites:
            continue
        for task in site.get("tasks", []):
            if selected_task_ids and task.get("id") not in selected_task_ids:
                continue
            visibility = task.get("legacyVisibility", "missing")
            tasks.append((site["name"], task["id"], visibility))
    return tasks


def metadata_errors(rows: list[dict], dataset_sha256: str) -> list[str]:
    errors = []
    required = (
        "benchmarkCommit",
        "datasetSha256",
        "snapshotId",
        "indexBundleSha256",
        "pageSnapshotSha256",
        "model",
        "cliVersion",
    )
    for key in required:
        if any(not row.get(key) or row.get(key) == "unknown" for row in rows):
            errors.append(f"one or more valid attempts are missing {key}")
    if any("benchmarkDirty" not in row for row in rows):
        errors.append("one or more valid attempts are missing benchmarkDirty")
    for key in ("benchmarkCommit", "datasetSha256", "snapshotId"):
        values = {row.get(key) for row in rows if row.get(key)}
        if len(values) > 1:
            errors.append(f"valid attempts contain multiple {key} values")
    if any(row.get("snapshotMode") != "replay" for row in rows):
        errors.append("one or more valid attempts did not use snapshot replay mode")
    if any(row.get("datasetSha256") != dataset_sha256 for row in rows):
        errors.append("one or more valid attempts do not match the analyzed dataset")
    for key_fields, value_field in (
        (("site", "arm"), "indexBundleSha256"),
        (("site",), "pageSnapshotSha256"),
        (("agent",), "model"),
        (("agent",), "cliVersion"),
    ):
        grouped_values = defaultdict(set)
        for row in rows:
            group = tuple(row.get(key) for key in key_fields)
            grouped_values[group].add(row.get(value_field))
        if any(len(values) > 1 for values in grouped_values.values()):
            errors.append(f"valid attempts contain inconsistent {value_field} values")
    return errors


def main() -> None:
    parser = argparse.ArgumentParser(prog="analysis/llms-v2.py")
    parser.add_argument("results", help="paired job results.jsonl")
    parser.add_argument("--dataset")
    parser.add_argument("--expected-attempts", type=int, default=3)
    parser.add_argument("--json-out")
    args = parser.parse_args()

    results_path = Path(args.results)
    job_metadata_path = results_path.parent / "metadata.json"
    if not job_metadata_path.exists():
        raise SystemExit(f"missing job metadata: {job_metadata_path}")
    job_metadata = json.loads(job_metadata_path.read_text(encoding="utf-8"))
    dataset_path = Path(args.dataset or job_metadata.get("dataset", ""))
    if not dataset_path.exists():
        raise SystemExit(f"missing dataset: {dataset_path}")
    dataset_bytes = dataset_path.read_bytes()
    dataset = json.loads(dataset_bytes)
    dataset_sha256 = hashlib.sha256(dataset_bytes).hexdigest()

    ok, failed = load_rows(results_path)
    paired = [row for row in ok if row.get("arm") in ARMS]
    paired_failures = [row for row in failed if row.get("arm") in ARMS]
    expected_tasks = selected_tasks(dataset, job_metadata)
    coverage = coverage_errors(
        paired,
        paired_failures,
        expected_tasks,
        args.expected_attempts,
    )
    if not expected_tasks:
        coverage.append("job selection resolves to no dataset tasks")
    metadata = metadata_errors(paired, dataset_sha256)
    grouped = {}
    for subset in ("overall", "visible", "omitted"):
        subset_rows = paired if subset == "overall" else [
            row for row in paired if row.get("legacyVisibility") == subset
        ]
        grouped[subset] = {
            arm: summarize([row for row in subset_rows if row["arm"] == arm])
            for arm in ARMS
        }

    v1 = grouped["overall"]["md-link-v1"]
    v2 = grouped["overall"]["md-link-v2"]
    omitted_v1 = grouped["omitted"]["md-link-v1"]
    omitted_v2 = grouped["omitted"]["md-link-v2"]
    gates = {
        "coverageComplete": not coverage,
        "noFailedAttempts": not paired_failures,
        "metadataPinned": not metadata,
        "benchmarkClean": bool(paired)
        and all(row.get("benchmarkDirty") is False for row in paired),
        "noSnapshotMisses": bool(paired)
        and all((row.get("snapshotMisses") or 0) == 0 for row in paired),
        "noUnauditedFetches": bool(paired)
        and all((row.get("unauditedFetches") or 0) == 0 for row in paired),
        "noOffProxyAnswers": bool(paired)
        and all(row.get("offProxy") is False for row in paired),
        "omittedAccuracyImproves": (
            omitted_v2["attempts"] > 0 and omitted_v2["accuracy"] > omitted_v1["accuracy"]
        ),
        "overallAccuracyWithinTwoPoints": v2["accuracy"] >= v1["accuracy"] - 0.02,
        "notFoundIncreaseWithinPointOne": (
            v2["notFoundPerTask"] <= v1["notFoundPerTask"] + 0.1
        ),
        "medianFetchesWithinTenPercent": (
            ratio(v2["medianFetches"], v1["medianFetches"]) <= 1.1
        ),
        "medianInputTokensWithinTenPercent": (
            ratio(v2["medianInputTokens"], v1["medianInputTokens"]) <= 1.1
        ),
        "medianWallTimeWithinTenPercent": (
            ratio(v2["medianWallTimeMs"], v1["medianWallTimeMs"]) <= 1.1
        ),
    }
    decision = "ENABLE" if all(gates.values()) else "HOLD"
    report = {
        "decision": decision,
        "gates": gates,
        "coverageErrors": coverage,
        "metadataErrors": metadata,
        "failedAttempts": len(failed),
        "subsets": grouped,
    }

    print(f"decision: {decision}")
    for name, passed in gates.items():
        print(f"{'PASS' if passed else 'FAIL'} {name}")
    for subset in ("overall", "visible", "omitted"):
        print(f"\n{subset}")
        for arm in ARMS:
            values = grouped[subset][arm]
            print(
                f"  {arm}: n={values['attempts']} acc={values['accuracy'] * 100:.1f}% "
                f"404={values['notFoundPerTask']:.2f} fetch-med={values['medianFetches']:.1f} "
                f"tok-med={values['medianInputTokens']:.0f} "
                f"sec-med={values['medianWallTimeMs'] / 1000:.1f} "
                f"scope-fetch={values['generatedScopeFetchesPerTask']:.2f}"
            )
    if coverage:
        print("\ncoverage errors")
        for error in coverage:
            print(f"  {error}")
    if metadata:
        print("\nmetadata errors")
        for error in metadata:
            print(f"  {error}")
    if failed:
        print(f"\n{len(failed)} failed or contaminated rows remain visible in the raw results")

    if args.json_out:
        output = Path(args.json_out)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
