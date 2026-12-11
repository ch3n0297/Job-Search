"""職缺來源：抓取三種公開看板、轉成 Job，並做加州篩選、薪資與簽證擷取。"""

import hashlib
import html
import re
from collections.abc import Callable
from html.parser import HTMLParser
from typing import Any, Literal

import httpx
from pydantic import ValidationError

from jobapply.models import Job

_TIMEOUT = 20.0

_ENDPOINTS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true",
    "lever": "https://api.lever.co/v0/postings/{board}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{board}?includeCompensation=true",
}

_CA_CITIES = re.compile(
    r"California|San Francisco|Bay Area|Los Angeles|San Diego|San Jose|Palo Alto"
    r"|Mountain View|Sunnyvale|Santa Clara|Oakland|Menlo Park|Cupertino"
    r"|Redwood City|Irvine|Santa Monica|Berkeley|Foster City",
    re.IGNORECASE,
)
_CA_ABBR = re.compile(r"\bCA\b")
_US_MARKERS = re.compile(r"\bUS\b|\bUSA\b|United States|North America", re.IGNORECASE)
_FOREIGN = re.compile(
    r"Canada|Mexico|Brazil|Argentina|Colombia|United Kingdom|\bUK\b|England|Ireland"
    r"|Germany|France|Spain|Portugal|Italy|Netherlands|Poland|Sweden|Norway|Denmark"
    r"|Switzerland|Europe|EMEA|India|Singapore|Japan|Korea|China|Australia"
    r"|New Zealand|Israel|APAC|LATAM",
    re.IGNORECASE,
)

_BLOCK_TAGS = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr"}

_NUM = r"(\d[\d,]*(?:\.\d+)?)"
_SALARY = re.compile(
    rf"\$\s*{_NUM}([kK])?\s*(?:–|—|-|to)\s*\$?\s*{_NUM}([kK])?",
)
_HOURLY = re.compile(r"\s*(?:USD\s*)?(?:per\s+hour|/\s*hr|/\s*hour|an\s+hour|hourly)", re.I)

_NO_SPONSOR = (
    "unable to sponsor",
    "not able to sponsor",
    "cannot sponsor",
    "can't sponsor",
    "do not sponsor",
    "does not sponsor",
    "no visa sponsorship",
    "not offer visa sponsorship",
    "without sponsorship",
    "sponsorship is not available",
)
_YES_SPONSOR = (
    "visa sponsorship available",
    "we sponsor",
    "will sponsor",
    "do sponsor",
    "sponsorship is available",
    "offer visa sponsorship",
    "provide visa sponsorship",
)


class JobSourceError(Exception):
    """職缺來源回了非 200 的狀態。"""


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _html_to_text(markup: str) -> str:
    parser = _TextExtractor()
    parser.feed(markup)
    parser.close()
    lines = (line.strip() for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line)


def extract_salary(text: str) -> tuple[int | None, int | None, str]:
    match = _SALARY.search(text)
    if match is None or _HOURLY.match(text, match.end()):
        return None, None, ""
    low, low_k, high, high_k = match.groups()
    return _amount(low, low_k), _amount(high, high_k), match.group(0)


def _amount(number: str, k: str | None) -> int:
    value = float(number.replace(",", ""))
    return int(value * 1000) if k and value < 1000 else int(value)


def detect_sponsorship(text: str) -> Literal["yes", "no", "unknown"]:
    lowered = text.lower()
    if any(phrase in lowered for phrase in _NO_SPONSOR):
        return "no"
    if any(phrase in lowered for phrase in _YES_SPONSOR):
        return "yes"
    return "unknown"


def is_california(job: Job) -> bool:
    location = job.location
    if _CA_CITIES.search(location):
        return True
    return "canada" not in location.lower() and _CA_ABBR.search(location) is not None


def is_us_remote(job: Job) -> bool:
    if not (job.remote or "remote" in job.location.lower()):
        return False
    if _US_MARKERS.search(job.location):
        return True
    return _FOREIGN.search(job.location) is None


def filter_jobs(
    jobs: list[Job],
    *,
    california: bool = True,
    include_remote: bool = True,
    need_sponsorship: bool = False,
    keyword: str = "",
) -> list[Job]:
    kept = jobs
    if california:
        kept = [j for j in kept if is_california(j) or (include_remote and is_us_remote(j))]
    if need_sponsorship:
        kept = [j for j in kept if j.sponsorship != "no"]
    if keyword:
        kept = [j for j in kept if keyword.lower() in j.title.lower()]
    return kept


def _build(fields: dict[str, Any]) -> Job:
    """補上薪資與簽證判斷後建立 Job；已有結構化薪資的不覆蓋。"""
    description = fields.get("description", "")
    if fields.get("salary_min") is None and fields.get("salary_max") is None:
        low, high, text = extract_salary(description)
        fields.update(salary_min=low, salary_max=high, salary_text=text)
    return Job(sponsorship=detect_sponsorship(description), **fields)


def _required_id(item: dict[str, Any]) -> Any:
    """id 缺少或是 null 時丟 KeyError，讓 fetch 跳過這一則。"""
    value = item["id"]
    if value is None:
        raise KeyError("id")
    return value


def _greenhouse_job(item: dict[str, Any], board: str) -> Job:
    location = (item.get("location") or {}).get("name") or ""
    url = item.get("absolute_url") or ""
    return _build(
        {
            "id": f"greenhouse:{board}:{_required_id(item)}",
            "source": "greenhouse",
            "company": item["company_name"],
            "title": item["title"],
            "location": location,
            "url": url,
            "apply_url": url,
            "description": _html_to_text(html.unescape(item.get("content") or "")),
            "remote": "remote" in location.lower(),
        }
    )


def _lever_job(item: dict[str, Any], board: str) -> Job:
    parts = [item.get("descriptionPlain") or ""]
    for block in item.get("lists") or []:
        parts.append(block.get("text") or "")
        parts.append(_html_to_text(block.get("content") or ""))
    parts.append(item.get("additionalPlain") or "")
    return _build(
        {
            "id": f"lever:{board}:{_required_id(item)}",
            "source": "lever",
            "company": board.capitalize(),
            "title": item["text"],
            "location": (item.get("categories") or {}).get("location") or "",
            "url": item.get("hostedUrl") or "",
            "apply_url": item.get("applyUrl") or "",
            "description": "\n".join(p for p in parts if p),
            "remote": (item.get("workplaceType") or "").lower() == "remote",
        }
    )


def _ashby_salary(compensation: dict[str, Any] | None) -> tuple[int | None, int | None, str]:
    if not compensation:
        return None, None, ""
    for tier in compensation.get("compensationTiers") or []:
        for part in tier.get("components") or []:
            if part.get("compensationType") == "Salary":
                summary = compensation.get("compensationTierSummary") or ""
                return part.get("minValue"), part.get("maxValue"), summary
    return None, None, ""


def _ashby_job(item: dict[str, Any], board: str) -> Job:
    location = item.get("location") or ""
    postal = (item.get("address") or {}).get("postalAddress") or {}
    if postal.get("addressRegion"):
        location = f"{location}, {postal['addressRegion']}"
    low, high, text = _ashby_salary(item.get("compensation"))
    return _build(
        {
            "id": f"ashby:{board}:{_required_id(item)}",
            "source": "ashby",
            "company": board.capitalize(),
            "title": item["title"],
            "location": location,
            "url": item.get("jobUrl") or "",
            "apply_url": item.get("applyUrl") or "",
            "description": item.get("descriptionPlain") or "",
            "remote": bool(item.get("isRemote")),
            "salary_min": low,
            "salary_max": high,
            "salary_text": text,
        }
    )


_PARSERS: dict[str, Callable[[dict[str, Any], str], Job]] = {
    "greenhouse": _greenhouse_job,
    "lever": _lever_job,
    "ashby": _ashby_job,
}


def fetch(source: str, board: str, client: httpx.Client | None = None) -> list[Job]:
    if source not in _ENDPOINTS:
        raise ValueError(f"不支援的職缺來源：{source!r}")
    url = _ENDPOINTS[source].format(board=board)
    http = client or httpx.Client()
    try:
        response = http.get(url, timeout=_TIMEOUT)
    finally:
        if client is None:
            http.close()
    if response.status_code != 200:
        raise JobSourceError(f"{source}:{board} 回應 HTTP {response.status_code}")
    data = response.json()
    items = data if source == "lever" else data["jobs"]
    jobs: list[Job] = []
    for item in items:
        try:
            jobs.append(_PARSERS[source](item, board))
        except (KeyError, TypeError, ValidationError):
            continue
    return jobs


def from_text(text: str, url: str = "", company: str = "", title: str = "") -> Job:
    if not text.strip():
        raise ValueError("職缺文字不能是空的")
    first_line = next(line.strip() for line in text.splitlines() if line.strip())
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
    return _build(
        {
            "id": f"manual:{digest}",
            "source": "manual",
            "company": company or "（未填公司）",
            "title": title or first_line[:120],
            "url": url,
            "apply_url": url,
            "description": text,
        }
    )
