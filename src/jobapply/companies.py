"""公司名單：專案附的種子名單，以及從公司表平行抓職缺。"""

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from pydantic import ValidationError

from jobapply import ats, jobs
from jobapply.discover import Lister, Listing, to_job
from jobapply.models import Company, Job
from jobapply.store import Store

Fetcher = Callable[[str, str], list[Job]]

_SYSTEMS = ("greenhouse", "lever", "ashby")
_SEED_PATH = Path(__file__).parent / "companies_seed.json"


def load_seed() -> list[Company]:
    rows = json.loads(_SEED_PATH.read_text(encoding="utf-8"))
    return [Company.model_validate(row) for row in rows]


def _fetch_one(
    store: Store, fetcher: Fetcher, now: Callable[[], str], company: Company
) -> tuple[list[Job], str | None]:
    """抓一家並把結果寫回公司表；回傳（職缺, 失敗訊息或 None）。"""
    try:
        found = fetcher(company.source, company.board)
    except (jobs.JobSourceError, ValueError, httpx.HTTPError) as exc:
        reason = str(exc) or type(exc).__name__
        store.record_fetch(company.source, company.board, at=now(), error=reason)
        return [], f"{company.name}（{company.source}:{company.board}）：{reason}"
    store.record_fetch(company.source, company.board, at=now(), job_count=len(found))
    return found, None


def _discovered_company(listing: Listing) -> Company | None:
    """清單職缺指向的公司；不是三種系統、沒有代號或代號不合樣式就是 None。"""
    ref = ats.classify(listing.url)
    if ref.system not in _SYSTEMS or not ref.board:
        return None
    try:
        return Company.model_validate(
            {
                "source": ref.system,
                "board": ref.board,
                "name": listing.company,
                "tags": ["discovered"],
            }
        )
    except ValidationError:
        return None


def add_discovered(store: Store, listings: list[Listing]) -> int:
    """把清單裡認得出代號、公司表還沒有的公司補進去；已經有的一律不動。回傳新加幾家。"""
    known = {(c.source, c.board) for c in store.list_companies()}
    added = 0
    for listing in listings:
        company = _discovered_company(listing)
        if company is None or (company.source, company.board) in known:
            continue
        store.save_company(company)
        known.add((company.source, company.board))
        added += 1
    return added


def keep_content(new: Job, old: Job | None) -> Job:
    """清單職缺不能把之前補到的內文洗掉；沒有補到內文時，只留下被擋過的紀錄。"""
    if old is None:
        return new
    if old.description == "":
        return new.model_copy(
            update={
                "content_status": old.content_status or new.content_status,
                "content_note": old.content_note or new.content_note,
            }
        )
    return new.model_copy(
        update={
            "description": old.description,
            "content_status": old.content_status,
            "content_note": old.content_note,
            "salary_min": old.salary_min,
            "salary_max": old.salary_max,
            "salary_text": old.salary_text,
            "sponsorship": old.sponsorship if new.sponsorship == "unknown" else new.sponsorship,
        }
    )


def _is_fetchable(listing: Listing) -> bool:
    """靠公司表就抓得到的清單職缺；其餘的只能存成沒有內文的職缺。"""
    return _discovered_company(listing) is not None


def _read_list(lister: Lister) -> tuple[list[Listing], list[str]]:
    try:
        return lister()
    except httpx.HTTPError as exc:
        return [], [f"公開清單：{str(exc) or type(exc).__name__}"]


def fetch_all(
    store: Store,
    fetcher: Fetcher,
    now: Callable[[], str],
    *,
    workers: int = 8,
    lister: Lister | None = None,
) -> tuple[list[Job], list[str]]:
    """平行抓所有啟用的公司；職缺與失敗清單的順序照 list_companies，不照誰先回來。"""
    listings, list_failures = _read_list(lister) if lister else ([], [])
    add_discovered(store, listings)
    targets = store.list_companies(enabled_only=True)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = list(pool.map(lambda c: _fetch_one(store, fetcher, now, c), targets))
    found = [job for batch, _ in outcomes for job in batch]
    link_only = [to_job(item) for item in listings if not _is_fetchable(item)]
    found += [keep_content(job, store.get_job(job.id)) for job in link_only]
    failures = list_failures + [reason for _, reason in outcomes if reason is not None]
    return found, failures
