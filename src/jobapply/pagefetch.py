"""讀單則職缺頁：取出頁面裡的結構化職缺內文，並以守規矩的方式連線。"""

import html
import json
import re
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from html.parser import HTMLParser
from itertools import zip_longest
from typing import Any, NoReturn
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from pydantic import BaseModel

from jobapply.ats import classify
from jobapply.jobs import _html_to_text, detect_sponsorship, extract_salary
from jobapply.models import Job
from jobapply.store import Store

USER_AGENT = "jobapply/0.1 (local personal job-search tool)"

_LD_TYPE = "application/ld+json"
_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}  # fmt: skip
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_BLOCK_STATUSES = (403, 429)
_BLOCK_PHRASE = "enable javascript and cookies to continue"
_BLOCK_TITLES = frozenset({
    "just a moment", "attention required! | cloudflare", "access denied", "security check",
    "captcha", "robot check", "are you a robot?", "pardon our interruption",
    "access to this page has been denied",
})  # fmt: skip
_BLOCK_SCAN_CHARS = 4000
_READABLE_CLASSES = frozenset({"L", "N"})  # Unicode 類別的第一個字母：字母、數字
_LOOKS_BLANK = frozenset(  # 字母，但看起來像空白的填充字
    "\N{HANGUL FILLER}\N{HANGUL CHOSEONG FILLER}\N{HANGUL JUNGSEONG FILLER}"
    "\N{HALFWIDTH HANGUL FILLER}"
)
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
_MAX_REDIRECTS = 5
LATER_PREFIX = "稍後再試"  # 429 的職缺備註開頭；CLI 靠它認出「稍後再試」的職缺
_OLD_429_NOTE_SUFFIX = "：429"  # 舊版把 429 記成 blocked 時，備註的結尾
SHARED_INTERVALS = {"myworkdayjobs.com": 30.0, "myworkdaysite.com": 30.0}


class PageContent(BaseModel):
    description: str
    title: str = ""
    company: str = ""
    location: str = ""
    posted_at: str = ""
    valid_through: str = ""


class _PageScanner(HTMLParser):
    """一次掃過頁面：收集 JSON-LD 區塊，以及第一個 itemprop="description" 裡的標記。"""

    def __init__(self) -> None:
        super().__init__()
        self.blocks: list[str] = []
        self.pieces: list[str] = []
        self._in_ld = False
        self._tag = ""
        self._depth = 0
        self._done = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        script_type = (attributes.get("type") or "").split(";")[0].strip().lower()
        if tag == "script" and script_type == _LD_TYPE:
            self._in_ld = True
            self.blocks.append("")
        if self._depth:
            self.pieces.append(self.get_starttag_text() or "")
            self._depth += tag == self._tag
        elif (
            not self._done
            and tag not in _VOID_TAGS
            and "description" in (attributes.get("itemprop") or "").split()
        ):
            self._tag = tag
            self._depth = 1

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_ld = False
        if self._depth:
            self._depth -= tag == self._tag
            if self._depth:
                self.pieces.append(f"</{tag}>")
            else:
                self._done = True

    def handle_data(self, data: str) -> None:
        if self._in_ld:
            self.blocks[-1] += data
        elif self._depth:
            self.pieces.append(html.escape(data, quote=False))


def _nodes(data: Any) -> Iterator[dict[str, Any]]:
    pending = [data]
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(reversed(item))
        elif isinstance(item, dict):
            yield item
            pending.append(item.get("@graph"))


def _is_posting(node: dict[str, Any]) -> bool:
    kind = node.get("@type")
    kinds = kind if isinstance(kind, list) else [kind]
    return any(
        isinstance(k, str) and (k == "JobPosting" or k.endswith(("/JobPosting", ":JobPosting")))
        for k in kinds
    )


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _name(value: Any) -> str:
    return _text(value.get("name") if isinstance(value, dict) else value)


def _place(item: Any) -> str:
    address = item.get("address") if isinstance(item, dict) else None
    if not isinstance(address, dict):
        return ""
    parts = (
        _text(address.get("addressLocality")),
        _text(address.get("addressRegion")),
        _name(address.get("addressCountry")),
    )
    return ", ".join(part for part in parts if part)


def _location(value: Any) -> str:
    places = (_place(item) for item in (value if isinstance(value, list) else [value]))
    return "; ".join(place for place in places if place)


def _date(value: Any) -> str:
    text = _text(value)[:10]
    return text if _ISO_DATE.fullmatch(text) else ""


def has_visible_text(text: str) -> bool:
    """至少有一個字母或數字（Unicode 類別 L*、N*），而且不是看起來像空白的填充字。"""
    return any(
        unicodedata.category(char)[0] in _READABLE_CLASSES and char not in _LOOKS_BLANK
        for char in text
    )


def _from_node(node: dict[str, Any]) -> PageContent | None:
    raw = node.get("description")
    description = _html_to_text(html.unescape(raw)) if isinstance(raw, str) else ""
    if not has_visible_text(description):
        return None
    return PageContent(
        description=description,
        title=_text(node.get("title")),
        company=_name(node.get("hiringOrganization")),
        location=_location(node.get("jobLocation")),
        posted_at=_date(node.get("datePosted")),
        valid_through=_date(node.get("validThrough")),
    )


def _parse_block(block: str) -> Any:
    try:
        return json.loads(block)
    except (ValueError, RecursionError):
        return None


def _postings_from(scanner: _PageScanner) -> Iterator[PageContent]:
    for block in scanner.blocks:
        for node in _nodes(_parse_block(block)):
            if _is_posting(node) and (content := _from_node(node)) is not None:
                yield content


def _scan(markup: str) -> _PageScanner:
    scanner = _PageScanner()
    scanner.feed(markup)
    scanner.close()
    return scanner


def extract_job_postings(markup: str) -> list[PageContent]:
    """JSON-LD 裡所有的 JobPosting，照頁面順序；沒有 itemprop="description" 的退路。"""
    return list(_postings_from(_scan(markup)))


def extract_job_posting(markup: str) -> PageContent | None:
    """頁面上第一個 JobPosting。"""
    return next(_postings_from(_scan(markup)), None)


def extract_posting(markup: str) -> PageContent | None:
    scanner = _scan(markup)
    if (content := next(_postings_from(scanner), None)) is not None:
        return content
    description = _html_to_text("".join(scanner.pieces))
    return PageContent(description=description) if has_visible_text(description) else None


class Blocked(Exception):
    """這個網站擋下了請求；訊息寫原因。"""


class RetryLater(Blocked):
    """網站要我們稍後再試（429）；同一輪不再碰那個主機，下次執行會再試。"""


class PoliteClient:
    """轉址由它自己跟；傳進來的 httpx.Client 上設的預設標頭與認證會被帶到轉址後的主機，
    所以不要在上面設。"""

    def __init__(
        self,
        client: httpx.Client,
        *,
        min_interval: float = 2.0,
        max_interval: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        shared_intervals: Mapping[str, float] | None = None,
    ) -> None:
        self._client = client
        self._min_interval = min_interval
        self._max_interval = max_interval
        self._sleep = sleep
        self._clock = clock
        self._shared = dict(SHARED_INTERVALS if shared_intervals is None else shared_intervals)
        self._robots: dict[str, RobotFileParser | None] = {}
        self._crawl_delay: dict[str, float] = {}
        self._last_request: dict[str, float] = {}  # 鍵是主機，或共用組的名字
        self._blocked: dict[str, tuple[type[Blocked], str]] = {}

    def get(self, url: str, *, accept: str | None = None) -> httpx.Response:
        current = _checked_url(url)  # 呼叫的人給的壞連結，在邊界之外照舊丟 InvalidURL
        for _ in range(_MAX_REDIRECTS + 1):
            try:
                response = self._get_once(current, accept)
                target = _redirect_target(current, response)
            except (Blocked, httpx.HTTPError):
                raise
            except Exception as exc:  # 遠端內容觸發的任何沒想到的例外，在這裡一次收斂
                raise httpx.RemoteProtocolError(
                    f"讀不了 {_site(current)} 的回應：{type(exc).__name__}"
                ) from exc
            if target is None:
                break
            current = target
        return response

    def disallowed(self, url: str) -> bool:
        rules = self._rules(_checked_url(url))
        try:
            return rules is not None and not rules.can_fetch(USER_AGENT, url)
        except Exception:  # robots 的內容讓查詢壞掉，就當作沒有規則
            return False

    def _get_once(self, url: httpx.URL, accept: str | None = None) -> httpx.Response:
        site = _site(url)
        self._rules(url)
        response = self._send(site, url, accept)
        reason = _block_reason(response)
        if reason:
            self._block(site, reason, RetryLater if response.status_code == 429 else Blocked)
        return response

    def _block(self, site: str, reason: str, kind: type[Blocked] = Blocked) -> NoReturn:
        self._blocked[site] = (kind, f"{site}：{reason}")
        raise kind(self._blocked[site][1])

    def _group(self, url: httpx.URL) -> str | None:
        host = url.host.rstrip(".")
        return next((key for key in self._shared if host == key or host.endswith(f".{key}")), None)

    def _interval(self, site: str, group: str | None) -> float:
        crawl_delay = self._crawl_delay.get(site, 0)
        if group is not None:  # 我們自己選的下限，不受 max_interval 封頂
            return float(max(self._shared[group], min(crawl_delay, self._max_interval)))
        return float(min(max(self._min_interval, crawl_delay), self._max_interval))

    def _send(self, site: str, url: httpx.URL, accept: str | None = None) -> httpx.Response:
        group = self._group(url)
        key = site if group is None else group
        last = self._last_request.get(key)
        if last is not None:
            interval = self._interval(site, group)
            wait = min(interval, interval - (self._clock() - last))
            if wait > 0:
                self._sleep(wait)
        headers = {"User-Agent": USER_AGENT}
        if accept is not None:
            headers["Accept"] = accept
        self._client.cookies.clear()  # 不帶、不累積 cookie：不管呼叫端給的 client 是什麼樣子
        request = self._client.build_request("GET", url, headers=headers)
        if request.headers.get("cookie") == self._client.headers.get("cookie"):
            request.headers.pop("cookie", None)  # 呼叫端 client 預設標頭裡的 Cookie 不帶
        try:
            return self._client.send(request, follow_redirects=False)
        finally:
            self._client.cookies.clear()
            self._last_request[key] = self._clock()

    def _rules(self, url: httpx.URL) -> RobotFileParser | None:
        """回傳這個主機的 robots 規則；None 代表沒有規則。結果（含「沒有規則」）只讀一次。"""
        site = _site(url)
        if site in self._blocked:
            kind, message = self._blocked[site]
            raise kind(message)
        if site not in self._robots:
            robots_url = url.copy_with(path="/robots.txt", query=None, fragment=None)
            try:
                self._robots[site] = self._read_robots(site, robots_url)
            except Blocked:
                raise
            except Exception:  # 抓不到、讀不懂、解析壞掉：一律當作沒有規則
                self._robots[site] = None
        return self._robots[site]

    def _read_robots(self, site: str, robots_url: httpx.URL) -> RobotFileParser | None:
        response = self._send(site, robots_url)
        if response.status_code == 429:
            self._block(site, "429", RetryLater)
        if response.status_code != 200:
            return None
        parser = RobotFileParser()
        parser.parse(response.text.splitlines())
        self._crawl_delay[site] = parser.crawl_delay(USER_AGENT) or 0
        return parser


def _checked_url(url: str) -> httpx.URL:
    """邊界：呼叫端給的連結。不是 http(s)、沒有主機名、主機名解析不了，一律是 InvalidURL。"""
    try:
        parsed = httpx.URL(url)
        usable = parsed.scheme in ("http", "https") and parsed.host != ""
    except Exception as exc:  # httpx 與 idna 對壞主機名丟的例外型別不一，這裡一次收斂
        raise httpx.InvalidURL("連結的主機名解析不了") from exc
    if not usable:
        raise httpx.InvalidURL("連結不是有主機名的 http(s) 連結")
    return parsed


def _redirect_target(url: httpx.URL, response: httpx.Response) -> httpx.URL | None:
    location = response.headers.get("location")
    if response.status_code not in _REDIRECT_STATUSES or not location:
        return None
    target = url.join(location)
    return target if target.scheme in ("http", "https") and target.host else None


def _site(url: httpx.URL) -> str:
    """被擋紀錄與 robots 快取的鍵：主機名結尾的點不算（a.example.com. 就是 a.example.com）。"""
    host = url.host.rstrip(".")
    if ":" in host:
        host = f"[{host}]"
    return host if url.port is None else f"{host}:{url.port}"


def _check_reason(markup: str) -> str:
    """頁面開頭是檢查頁（片語或標題）時，回原因；否則回空字串。"""
    head = markup[:_BLOCK_SCAN_CHARS]
    if _BLOCK_PHRASE in head.lower():
        return _BLOCK_PHRASE
    found = _TITLE.search(head)
    title = " ".join(html.unescape(found.group(1)).lower().split()).rstrip(".…") if found else ""
    return title if title in _BLOCK_TITLES else ""


def _block_reason(response: httpx.Response) -> str:
    if response.status_code in _BLOCK_STATUSES:
        return str(response.status_code)
    media_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if media_type == "application/json":
        return ""  # JSON 是資料不是頁面，內文裡的片語不代表被擋
    return _check_reason(response.text)


class FillSummary(BaseModel):
    tried: int = 0
    ok: int = 0
    no_data: int = 0
    blocked: int = 0
    error: int = 0
    later: int = 0
    skipped: int = 0


def fill_missing(
    store: Store,
    client: PoliteClient,
    *,
    limit: int | None = None,
    retry: bool = False,
    progress: Callable[[Job], None] | None = None,
) -> FillSummary:
    if limit is not None and limit < 0:
        raise ValueError("limit 不能是負數")
    queue = _fill_order([job for job in store.list_jobs() if _wants_fill(job, retry)])
    counts: Counter[str] = Counter()
    skipped = 0
    for job in queue[:limit]:
        outcome = _fetch_outcome(client, job)
        latest = store.get_job(job.id)  # 等頁面的這段時間，別人可能已經改過或刪掉
        if latest is None or latest.description != "":
            skipped += 1
            continue
        updated = apply_content(latest, outcome)
        store.upsert_jobs([updated])
        counts[updated.content_status or "later"] += 1  # 空字串只會是「稍後再試」
        if progress is not None:
            progress(updated)
    return FillSummary(tried=sum(counts.values()) + skipped, skipped=skipped, **counts)


def apply_content(job: Job, outcome: PageContent | dict[str, Any]) -> Job:
    """邊界：遠端內容變成可以存的職缺。內容讓任何一步壞掉，就只算這一則存不下來。"""
    try:
        update = _filled(job, outcome) if isinstance(outcome, PageContent) else outcome
        updated = Job.model_validate({**job.model_dump(), **update})
        updated.model_dump_json()  # 試算：序列化不了的內容在這裡就現形
    except Exception as exc:
        note = f"內容存不下來：{type(exc).__name__}"
        return job.model_copy(update={"content_status": "error", "content_note": note})
    return updated


def _wants_fill(job: Job, retry: bool) -> bool:
    return (
        job.description == ""
        and job.url.startswith(("http://", "https://"))
        and (retry or job.content_status == "" or _blocked_by_429(job))
    )


def _blocked_by_429(job: Job) -> bool:
    """舊版把 429 記成 blocked；這一版把它們當成還沒試過。"""
    return job.content_status == "blocked" and job.content_note.endswith(_OLD_429_NOTE_SUFFIX)


def _host_of(url: str) -> str:
    try:
        return httpx.URL(url).host
    except Exception:  # 主機名解析不了的連結，idna 丟的例外不是 InvalidURL
        return ""


def _fill_order(jobs: list[Job]) -> list[Job]:
    """依主機名分組（解析不了的連結歸在空名字那組），輪流從每組各取一則。"""
    groups: dict[str, list[Job]] = {}
    for job in sorted(jobs, key=lambda item: item.id):
        groups.setdefault(_host_of(job.url), []).append(job)
    rounds = zip_longest(*(groups[host] for host in sorted(groups)))
    return [job for row in rounds for job in row if job is not None]


def _fetch_outcome(client: PoliteClient, job: Job) -> PageContent | dict[str, Any]:
    """讀職缺頁（Workday 讀它的資料端點）：讀到內文就回內文，否則回要寫進職缺的狀態欄位。"""
    endpoint = _workday_endpoint(job.url)
    try:
        if endpoint is None:
            response = client.get(job.url)
        else:
            response = client.get(endpoint, accept="application/json")
    except RetryLater as exc:  # 要放在 Blocked 前面：429 不是永久被擋
        host, _, reason = str(exc).partition("：")
        return {"content_status": "", "content_note": f"{LATER_PREFIX}：{host} {reason}"}
    except Blocked as exc:
        return {"content_status": "blocked", "content_note": str(exc)}
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        return {"content_status": "error", "content_note": type(exc).__name__}
    if response.status_code != 200:
        return {"content_status": "error", "content_note": f"HTTP {response.status_code}"}
    if endpoint is not None:
        return _workday_outcome(response)
    try:
        content = extract_posting(response.text)
    except Exception as exc:  # 外來頁面讓解析壞掉：記下來，不拖垮整批
        return {"content_status": "error", "content_note": f"內文解析失敗：{type(exc).__name__}"}
    if content is None:
        return {"content_status": "no_data", "content_note": "頁面沒有結構化的職缺內文"}
    return content


def _workday_endpoint(url: str) -> str | None:
    """Workday 職缺連結對應的資料端點；認不出來或缺資料就回 None（照舊讀職缺頁）。"""
    ref = classify(url)
    if ref.system != "workday" or not ref.board or not ref.site:
        return None
    path = urlsplit(url).path  # classify 已經用同一個函式解析過，這裡不會再丟 ValueError
    start = path.find("/job/")
    if start < 0:
        return None
    return f"https://{ref.host}/wday/cxs/{ref.board}/{ref.site}{path[start:]}"


def _workday_outcome(response: httpx.Response) -> PageContent | dict[str, Any]:
    try:  # 邊界：外來的回應讓解析出任何問題，都只算這一則讀不懂
        content = _workday_content(response)
    except Exception:
        return {"content_status": "error", "content_note": "資料端點的回應讀不懂"}
    if content is None:
        return {"content_status": "no_data", "content_note": "資料端點沒有內文"}
    return content


def _workday_content(response: httpx.Response) -> PageContent | None:
    data = json.loads(response.text)
    info = data.get("jobPostingInfo") if isinstance(data, dict) else None
    if not isinstance(info, dict):
        raise ValueError("沒有 jobPostingInfo")
    raw = info.get("jobDescription")
    description = _html_to_text(html.unescape(raw)) if isinstance(raw, str) else ""
    if not description:
        return None
    extra = info.get("additionalLocations")
    places = [info.get("location"), *(extra if isinstance(extra, list) else [])]
    return PageContent(
        description=description,
        title=_text(info.get("title")),
        location="; ".join(text for place in places if (text := _text(place))),
        posted_at=_date(info.get("startDate")),
    )


def _filled(job: Job, content: PageContent) -> dict[str, Any]:
    salary_min, salary_max, salary_text = extract_salary(content.description)
    update: dict[str, Any] = {
        "description": content.description,
        "content_status": "ok",
        "content_note": "",
    }
    if salary_min is None or salary_max is None or salary_min <= salary_max:
        update.update(salary_min=salary_min, salary_max=salary_max, salary_text=salary_text)
    if job.sponsorship == "unknown":
        update["sponsorship"] = detect_sponsorship(content.description)
    if job.posted_at == "":
        update["posted_at"] = content.posted_at
    if job.location == "":
        update["location"] = content.location
    return update
