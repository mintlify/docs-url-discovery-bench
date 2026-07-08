import sys
from concurrent.futures import ThreadPoolExecutor

import requests


def probe(base: str) -> None:
    try:
        md = requests.get(base, headers={"accept": "text/markdown"}, allow_redirects=True, timeout=10)
        md_ct = md.headers.get("content-type", "")
        llms = requests.get(base + "/llms.txt", allow_redirects=True, timeout=10)
        llms_ct = llms.headers.get("content-type", "")
        negotiates = "markdown" in md_ct
        has_index = llms.ok and "html" not in llms_ct
        verdict = "PASS" if (negotiates and has_index) else "fail"
        print(f"{verdict} {base} | md: {md.status_code} {md_ct.split(';')[0]} | "
              f"llms.txt: {llms.status_code} {llms_ct.split(';')[0]}")
    except Exception as err:
        print(f"fail {base} | {str(err)[:80]}")


def main() -> None:
    candidates = sys.argv[1:]
    if not candidates:
        print("usage: python -m url_discovery_bench.probe <origin[basePath]> ... "
              "e.g. https://docs.example.com https://example.com/docs", file=sys.stderr)
        sys.exit(1)
    with ThreadPoolExecutor(max_workers=len(candidates)) as pool:
        list(pool.map(probe, candidates))


if __name__ == "__main__":
    main()
