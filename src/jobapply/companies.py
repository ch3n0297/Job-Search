"""公司名單：專案附的種子名單，以及從公司表平行抓職缺。"""

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from jobapply import jobs
from jobapply.models import Company, Job
from jobapply.store import Store

Fetcher = Callable[[str, str], list[Job]]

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


def fetch_all(
    store: Store, fetcher: Fetcher, now: Callable[[], str], *, workers: int = 8
) -> tuple[list[Job], list[str]]:
    """平行抓所有啟用的公司；職缺與失敗清單的順序照 list_companies，不照誰先回來。"""
    targets = store.list_companies(enabled_only=True)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = list(pool.map(lambda c: _fetch_one(store, fetcher, now, c), targets))
    found = [job for batch, _ in outcomes for job in batch]
    failures = [reason for _, reason in outcomes if reason is not None]
    return found, failures
