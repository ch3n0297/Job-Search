"""跑一輪：從公司表抓職缺、粗篩、模型打分，對通過而且分數最高的幾則產生修改提案。

只產生待審查的提案，不接受任何修改、不產生 PDF、不填表。
"""

import uuid
from collections.abc import Callable
from typing import Any

from jobapply import companies, jobs, match, tailor
from jobapply.companies import Fetcher
from jobapply.discover import Lister
from jobapply.llm import LLM, LLMError
from jobapply.models import Application, RunState
from jobapply.store import Store

MAX_TAILOR = 5
LAST_RUN = "last_run"
NEED_RESUME = "請先上傳並儲存公版履歷"
NO_COMPANIES = "沒有啟用的公司"
NO_CANDIDATES = "沒有符合條件的職缺"


def load_state(store: Store) -> RunState:
    raw = store.get_meta(LAST_RUN)
    return RunState() if raw is None else RunState.model_validate_json(raw)


def save_state(store: Store, state: RunState) -> None:
    store.set_meta(LAST_RUN, state.model_dump_json())


def run_once(
    store: Store,
    *,
    writer: LLM,
    screener: LLM,
    fetcher: Fetcher,
    settings: dict[str, Any],
    now: Callable[[], str],
    report: Callable[[RunState], None],
    lister: Lister | None = None,
) -> RunState:
    """一輪的狀態每換一個階段就存進 meta 並呼叫 report；結束時一定是 done 或 failed。"""
    state = RunState(status="running", started_at=now())
    failures: list[str] = []

    def update(**changes: Any) -> RunState:
        nonlocal state
        state = state.model_copy(update=changes | {"failures": list(failures)})
        save_state(store, state)
        report(state)
        return state

    def fail(error: str) -> RunState:
        return update(status="failed", error=error, finished_at=now())

    resume, outline = store.get_resume(), store.get_outline()
    if resume is None or outline is None:
        return fail(NEED_RESUME)

    enabled = store.list_companies(enabled_only=True)
    if not enabled:
        return fail(NO_COMPANIES)

    update(stage=f"正在抓職缺（共 {len(enabled)} 家公司）")
    found, fetch_failures = companies.fetch_all(store, fetcher, now, lister=lister)
    failures.extend(fetch_failures)
    conditions = {
        "california": settings["california"],
        "include_remote": settings["remote"],
        "need_sponsorship": settings["sponsorship"],
    }  # 不用職稱關鍵字：它會把相鄰職務濾掉
    store.upsert_jobs(jobs.filter_jobs(found, **conditions))
    with_content = [job for job in store.list_jobs() if job.description]
    candidates = [
        job for job in jobs.filter_jobs(with_content, **conditions) if not jobs.is_experienced(job)
    ]
    update(stage="正在粗篩", fetched=len(found), candidates=len(candidates))
    if not candidates:
        reasons = "；".join(failures)
        return fail(f"{NO_CANDIDATES}（{reasons}）" if reasons else NO_CANDIDATES)

    shortlisted = match.shortlist(outline, candidates)
    update(stage=f"正在打分（共 {len(shortlisted)} 則）", shortlisted=len(shortlisted))
    try:
        scores = match.judge(outline, shortlisted, screener, now())
    except LLMError as exc:
        return fail(f"打分失敗：{exc}")
    store.clear_matches()
    store.save_matches(scores)
    ranked = match.rank(scores)
    update(stage="正在產生修改提案", scored=len(scores), passed=sum(s.passed for s in ranked))

    has_application = {item.job_id for item in store.list_applications()}
    wanted = [s for s in ranked if s.passed and s.job_id not in has_application][:MAX_TAILOR]
    by_id = {job.id: job for job in shortlisted}
    created: list[str] = []
    for score in wanted:
        job = by_id[score.job_id]
        try:
            edits = tailor.propose(resume, job, writer)
        except LLMError as exc:
            failures.append(f"{job.company}：{job.title}：{exc}")
            continue
        item = Application(
            id=uuid.uuid4().hex[:12],
            job_id=job.id,
            status="tailored",
            edits=edits,
            created_at=now(),
        )
        store.save_application(item)
        created.append(item.id)
        update(tailored=list(created))
    return update(status="done", stage="完成", finished_at=now())
