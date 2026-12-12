"""職缺來源：抓取三種公開看板、轉成 Job，並做加州篩選、薪資與簽證擷取。"""

import hashlib
import html
import re
from collections.abc import Callable
from functools import lru_cache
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

_LEVEL_INTERN = re.compile(r"\b(?:intern|internship|co-op|coop)\b", re.I)
_LEVEL_ENTRY = re.compile(
    r"\b(?:new\s+grad(?:uate)?|university\s+grad(?:uate)?|college\s+grad(?:uate)?"
    r"|early\s+career|entry[\s-]level|campus|rotational)\b",
    re.I,
)
_LEVEL_SENIOR = re.compile(
    r"\b(?:senior|sr|principal|lead|manager|director|head\s+of|vp|vice\s+president"
    r"|architect|distinguished|fellow|chief)\b"
    r"|\bstaff\s+(?:\w+\s+){0,2}?(?:engineer|scientist|developer|designer|researcher)\b"
    r"|\b(?:ii|iii|iv|v|[2-9])\W*$",
    re.I,
)
_LEVEL_ENTRY_WEAK = re.compile(
    r"\b(?:junior|jr|associate|graduate|apprentice)\b|\b[i1]\W*$",
    re.I,
)

_MAX_YEARS = 20
_EXPERIENCED_YEARS = 3
_YEARS = re.compile(
    r"(?<![\d,.])(\d{1,3})(?:\s*[-–]\s*\d{1,3})?\s*\+?\s*(?:years?|yrs?)\b"
    r"[^.\n]{0,40}?\bexperience",
    re.I,
)

_OC_NAMES = (
    "Irvine|Costa Mesa|Newport Beach|Santa Ana|Anaheim|Tustin|Lake Forest|Aliso Viejo"
    "|Huntington Beach|Fullerton|Mission Viejo|Laguna (?:Beach|Hills|Niguel)|Brea|Cypress"
    "|Foothill Ranch|Orange County|Garden Grove|Buena Park|Fountain Valley|San Clemente"
    "|Rancho Santa Margarita"
)
_LA_NAMES = (
    "Los Angeles|Long Beach|Santa Monica|Culver City|El Segundo|Pasadena|Burbank|Glendale"
    "|Torrance|Playa Vista|Venice|Hawthorne|Redondo Beach|Manhattan Beach|Inglewood|Irwindale"
    "|Carson|Downey|Cerritos|West Hollywood|Beverly Hills|Woodland Hills|Chatsworth|Van Nuys"
)
_OC_CITIES = re.compile(
    rf"\b(?:{_OC_NAMES.replace(' ', '[ ]+')}|Orange(?=\s*,\s*(?:CA|California)\b))\b", re.I
)
_LA_CITIES = re.compile(rf"\b(?:{_LA_NAMES.replace(' ', '[ ]+')})\b", re.I)
_US_STATES = (
    "Alabama|Alaska|Arizona|Arkansas|Colorado|Connecticut|Delaware|Florida|Georgia|Hawaii"
    "|Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts"
    "|Michigan|Minnesota|Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire"
    "|New Jersey|New Mexico|New York|North Carolina|North Dakota|Ohio|Oklahoma|Oregon"
    "|Pennsylvania|Rhode Island|South Carolina|South Dakota|Tennessee|Texas|Utah|Vermont"
    "|Virginia|Washington|West Virginia|Wisconsin|Wyoming"
)
# 城市名後面接的是加州以外的州（縮寫要大寫）或國家，這個城市就不在加州
_OTHER_STATE = re.compile(
    rf"\s*,\s*(?:(?-i:(?!CA\b)[A-Z]{{2}}\b)|{_US_STATES}|{_FOREIGN.pattern})", re.I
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


def job_level(job: Job) -> Literal["intern", "entry", "senior", "unmarked"]:
    title = job.title
    if _LEVEL_INTERN.search(title):
        return "intern"
    if _LEVEL_ENTRY.search(title):
        return "entry"
    if _LEVEL_SENIOR.search(title):
        return "senior"
    if _LEVEL_ENTRY_WEAK.search(title):
        return "entry"
    return "unmarked"


def min_years(job: Job) -> int | None:
    found = [int(m.group(1)) for m in _YEARS.finditer(job.description)]
    return min((n for n in found if n <= _MAX_YEARS), default=None)


def _city_in(pattern: re.Pattern[str], location: str) -> bool:
    """有沒有一個城市名，後面沒有明確接著加州以外的州或國家。"""
    return any(not _OTHER_STATE.match(location, m.end()) for m in pattern.finditer(location))


@lru_cache(maxsize=256)
def _zone(location: str) -> Literal["oc", "la", ""]:
    if _city_in(_OC_CITIES, location):
        return "oc"
    if _city_in(_LA_CITIES, location):
        return "la"
    return ""


def region(job: Job) -> Literal["oc", "la", "ca", "remote", "other"]:
    zone = _zone(job.location)
    if zone:
        return zone
    if is_california(job):
        return "ca"
    return "remote" if is_us_remote(job) else "other"


def is_experienced(job: Job) -> bool:
    level = job_level(job)
    if level == "senior":
        return True
    years = min_years(job)
    return level == "unmarked" and years is not None and years >= _EXPERIENCED_YEARS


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
