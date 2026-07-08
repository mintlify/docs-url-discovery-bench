import json
import re
import sys
from pathlib import Path

import requests


def main() -> None:
    if len(sys.argv) < 2:
        print("usage: python -m url_discovery_bench.validate dataset/<file>.json", file=sys.stderr)
        sys.exit(1)
    dataset = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))

    hard_failures = 0
    warnings = 0

    for site in dataset["sites"]:
        llms_url = site["target"] + site["basePath"] + "/llms.txt"
        try:
            llms_res = requests.get(llms_url, allow_redirects=True, timeout=20)
        except Exception as e:
            print(f"FAIL {site['name']}: llms.txt fetch error {str(e)[:80]}")
            hard_failures += 1
            continue
        llms_ct = llms_res.headers.get("content-type", "")
        if not llms_res.ok or "html" in llms_ct:
            print(f"FAIL {site['name']}: llms.txt {llms_res.status_code} {llms_ct} at {llms_url}")
            hard_failures += 1
            continue
        llms_txt = llms_res.text

        ids = set()
        for task in site["tasks"]:
            if task["id"] in ids:
                print(f"FAIL {site['name']}/{task['id']}: duplicate id")
                hard_failures += 1
            ids.add(task["id"])

            exp = task.get("expected")
            if exp is None or (isinstance(exp, list) and not exp):
                print(f"skip {site['name']}/{task['id']}: no expected path (efficiency-only task)")
                continue
            expected = exp if isinstance(exp, list) else [exp]

            for path in expected:
                res = requests.get(site["target"] + path, headers={"accept": "text/markdown"},
                                   allow_redirects=True, timeout=20)
                ct = res.headers.get("content-type", "")
                if not res.ok or "markdown" not in ct:
                    print(f"FAIL {site['name']}/{task['id']}: {path} -> {res.status_code} {ct}")
                    hard_failures += 1

            primary = re.sub(r"\.md$", "", expected[0])
            if primary not in llms_txt:
                print(f"WARN {site['name']}/{task['id']}: {primary} not listed in llms.txt")
                warnings += 1

            slug_words = [w for w in re.sub(r"\.md$", "", expected[0].split("/")[-1]).split("-") if len(w) > 4]
            q = task["question"].lower()
            leaked = [w for w in slug_words if w in q]
            if slug_words and len(leaked) == len(slug_words):
                print(f"WARN {site['name']}/{task['id']}: question contains all slug words ({', '.join(leaked)})")
                warnings += 1
        print(f"ok {site['name']}: {len(site['tasks'])} tasks checked")

    print(f"\n{hard_failures} failures, {warnings} warnings")
    sys.exit(1 if hard_failures else 0)


if __name__ == "__main__":
    main()
