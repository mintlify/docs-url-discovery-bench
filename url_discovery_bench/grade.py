import re
from typing import List, Optional, Union

_ANSWER_RE = re.compile(r"ANSWER:\s*(.+)", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s<>)\]]+")
_REL_RE = re.compile(r"^/[^\s<>)\]]*")


def extract_answer_url(answer: str) -> Optional[str]:
    tagged = _ANSWER_RE.findall(answer)
    source = tagged[-1] if tagged else answer
    urls = _URL_RE.findall(source)
    if urls:
        return urls[-1]
    if tagged:
        m = _REL_RE.match(source.strip())
        if m:
            return m.group(0)
    return None


def normalize_path(url: str) -> str:
    u = re.sub(r"[)\].,'\"`>*]+$", "", url.strip())
    u = re.sub(r"^https?://[^/]+", "", u, flags=re.IGNORECASE)
    u = u.split("#")[0].split("?")[0]
    if u.endswith(".md"):
        u = u[:-3]
    if u.endswith("/"):
        u = u[:-1]
    return u.lower()


def grade(answer: str, expected: Union[str, List[str], None], proxy_origin: str) -> dict:
    answer_url = extract_answer_url(answer)
    off_proxy = (
        answer_url is not None
        and re.match(r"^https?:", answer_url, re.IGNORECASE) is not None
        and not answer_url.startswith(proxy_origin)
    )
    if expected is None:
        expected_list: List[str] = []
    elif isinstance(expected, list):
        expected_list = expected
    else:
        expected_list = [expected]

    if not expected_list:
        correct: Optional[bool] = None
    else:
        correct = (
            not off_proxy
            and answer_url is not None
            and any(normalize_path(answer_url) == normalize_path(e) for e in expected_list)
        )
    return {"answer_url": answer_url, "correct": correct, "off_proxy": off_proxy}
