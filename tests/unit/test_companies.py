import threading
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from jobapply import companies
from jobapply.discover import Listing, to_job
from jobapply.jobs import JobSourceError
from jobapply.models import Company, Job
from jobapply.store import Store

NOW = "2026-12-10T09:00:00"
WAIT = 5  # 秒；只是讓壞掉的實作逾時而紅，不是靠它等


def test_seed_list_is_usable() -> None:
    from jobapply.companies import load_seed

    seed = load_seed()

    keys = [(c.source, c.board) for c in seed]
    assert len(seed) >= 200
    assert len(keys) == len(set(keys))
    assert ("ashby", "baseten") in keys
    assert all(c.enabled for c in seed)


# 名稱的順序就是 list_companies 的順序：Acme、Beta、Cobalt
ACME = Company(source="greenhouse", board="acme", name="Acme Robotics")
BETA = Company(source="lever", board="beta", name="Beta Labs")
COBALT = Company(source="ashby", board="cobalt", name="Cobalt Co")


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store(tmp_path / "db.sqlite")
    for company in (ACME, BETA, COBALT):
        s.save_company(company)
    yield s
    s.close()


def job_of(board: str, n: int = 1) -> Job:
    return Job(
        id=f"{board}:{n}",
        source="greenhouse",
        company=board.title(),
        title=f"Engineer {n}",
        location="San Francisco, CA",
    )


def now() -> str:
    return NOW


def company_row(store: Store, board: str) -> Company:
    return next(c for c in store.list_companies() if c.board == board)


def test_fetch_all_reads_only_enabled_companies(store: Store) -> None:
    store.set_company_enabled("lever", "beta", False)
    asked: list[tuple[str, str]] = []

    def fetcher(source: str, board: str) -> list[Job]:
        asked.append((source, board))
        return [job_of(board)]

    found, failures = companies.fetch_all(store, fetcher, now)

    assert sorted(asked) == [("ashby", "cobalt"), ("greenhouse", "acme")]
    assert [job.id for job in found] == ["acme:1", "cobalt:1"]
    assert failures == []


def test_one_failing_company_does_not_stop_the_others(store: Store) -> None:
    def fetcher(source: str, board: str) -> list[Job]:
        if board == "beta":
            raise JobSourceError("lever:beta 回應 HTTP 500")
        return [job_of(board)]

    found, failures = companies.fetch_all(store, fetcher, now)

    assert [job.id for job in found] == ["acme:1", "cobalt:1"]
    assert failures == ["Beta Labs（lever:beta）：lever:beta 回應 HTTP 500"]


def test_failure_without_a_message_names_the_exception_class(store: Store) -> None:
    def fetcher(source: str, board: str) -> list[Job]:
        if board == "acme":
            raise JobSourceError("")
        return []

    _, failures = companies.fetch_all(store, fetcher, now)

    assert failures == ["Acme Robotics（greenhouse:acme）：JobSourceError"]


def test_exceptions_other_than_fetch_errors_propagate(store: Store) -> None:
    def fetcher(source: str, board: str) -> list[Job]:
        raise RuntimeError("bug")

    with pytest.raises(RuntimeError, match="bug"):
        companies.fetch_all(store, fetcher, now)


def test_success_writes_back_time_and_the_count_of_that_company(store: Store) -> None:
    counts = {"acme": 2, "beta": 0, "cobalt": 3}

    def fetcher(source: str, board: str) -> list[Job]:
        return [job_of(board, n) for n in range(counts[board])]

    companies.fetch_all(store, fetcher, now)

    for board, count in counts.items():
        row = company_row(store, board)
        assert (row.fetched_at, row.job_count, row.last_error) == (NOW, count, "")


def test_failure_writes_back_the_reason_and_keeps_the_last_success(store: Store) -> None:
    companies.fetch_all(store, lambda source, board: [job_of(board)], lambda: "2026-12-01T08:00:00")

    def fetcher(source: str, board: str) -> list[Job]:
        if board == "beta":
            raise JobSourceError("HTTP 503")
        return []

    companies.fetch_all(store, fetcher, now)

    failed = company_row(store, "beta")
    assert failed.last_error == "HTTP 503"
    assert failed.fetched_at == "2026-12-01T08:00:00"
    assert failed.job_count == 1
    ok = company_row(store, "acme")
    assert (ok.fetched_at, ok.job_count, ok.last_error) == (NOW, 0, "")


def test_results_follow_the_list_order_not_the_finishing_order(store: Store) -> None:
    second_done = threading.Event()

    def fetcher(source: str, board: str) -> list[Job]:
        if board == "acme":
            assert second_done.wait(WAIT)  # 第一家最慢：等第二家先回來
        if board == "beta":
            second_done.set()
        return [job_of(board)]

    found, _ = companies.fetch_all(store, fetcher, now)

    assert [job.id for job in found] == ["acme:1", "beta:1", "cobalt:1"]


def test_failures_follow_the_list_order_not_the_finishing_order(store: Store) -> None:
    second_done = threading.Event()

    def fetcher(source: str, board: str) -> list[Job]:
        if board == "acme":
            assert second_done.wait(WAIT)
            raise JobSourceError("slow")
        if board == "beta":
            second_done.set()
            raise JobSourceError("fast")
        return []

    _, failures = companies.fetch_all(store, fetcher, now)

    assert failures == [
        "Acme Robotics（greenhouse:acme）：slow",
        "Beta Labs（lever:beta）：fast",
    ]


def test_companies_are_fetched_in_parallel(store: Store) -> None:
    both_inside = threading.Barrier(2, timeout=WAIT)  # 循序抓的話，第一家永遠等不到第二家
    store.set_company_enabled("ashby", "cobalt", False)

    def fetcher(source: str, board: str) -> list[Job]:
        both_inside.wait()
        return [job_of(board)]

    found, failures = companies.fetch_all(store, fetcher, now, workers=2)

    assert [job.id for job in found] == ["acme:1", "beta:1"]
    assert failures == []


# 公開清單

GREENHOUSE_URL = "https://boards.greenhouse.io/acme/jobs/1"
WORKDAY_URL = "https://acme.wd1.myworkdayjobs.com/en-US/careers/job/Irvine/Engineer_R1"


def listing_of(url: str, **overrides: str) -> Listing:
    fields = {
        "company": "Acme Robotics",
        "title": "Software Engineer, New Grad",
        "url": url,
        "list_name": "simplify-new-grad",
    }
    return Listing.model_validate(fields | overrides)


def listing_jobs(found: list[Job]) -> list[Job]:
    return [job for job in found if job.source == "list"]


@pytest.fixture
def bare(tmp_path: Path) -> Iterator[Store]:
    """沒有任何公司的資料庫：公司都要靠清單補進來。"""
    s = Store(tmp_path / "bare.sqlite")
    yield s
    s.close()


class Asked:
    """假的 fetcher：記下被問過哪些（來源, 代號）。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, source: str, board: str) -> list[Job]:
        self.calls.append((source, board))
        return [job_of(board)]


def lister_of(*listings: Listing, failures: list[str] | None = None):
    return lambda: (list(listings), failures or [])


def test_listed_greenhouse_company_is_added_and_then_fetched(bare: Store) -> None:
    asked = Asked()

    found, failures = companies.fetch_all(
        bare, asked, now, lister=lister_of(listing_of(GREENHOUSE_URL))
    )

    assert [(c.source, c.board) for c in bare.list_companies()] == [("greenhouse", "acme")]
    row = company_row(bare, "acme")
    assert (row.name, row.tags, row.enabled) == ("Acme Robotics", ["discovered"], True)
    assert asked.calls == [("greenhouse", "acme")]
    assert [job.id for job in found if job.source != "list"] == ["acme:1"]
    assert failures == []


def test_listed_company_is_not_stored_again_as_a_list_job(bare: Store) -> None:
    found, _ = companies.fetch_all(bare, Asked(), now, lister=lister_of(listing_of(GREENHOUSE_URL)))

    assert listing_jobs(found) == []


def test_other_systems_become_list_jobs_without_content(bare: Store) -> None:
    found, _ = companies.fetch_all(bare, Asked(), now, lister=lister_of(listing_of(WORKDAY_URL)))

    (job,) = listing_jobs(found)
    assert (job.url, job.description, job.company) == (WORKDAY_URL, "", "Acme Robotics")
    assert bare.list_companies() == []


def test_own_domain_with_gh_jid_becomes_a_list_job(bare: Store) -> None:
    url = "https://jobs.example.com/careers?gh_jid=77"

    found, _ = companies.fetch_all(bare, Asked(), now, lister=lister_of(listing_of(url)))

    assert [job.url for job in listing_jobs(found)] == [url]
    assert bare.list_companies() == []


def test_unusable_board_name_does_not_raise_and_becomes_a_list_job(bare: Store) -> None:
    url = "https://jobs.ashbyhq.com/Acme%20Robotics/abc"

    found, failures = companies.fetch_all(bare, Asked(), now, lister=lister_of(listing_of(url)))

    assert bare.list_companies() == []
    assert [job.url for job in listing_jobs(found)] == [url]
    assert failures == []


def test_disabled_company_stays_disabled_and_is_not_fetched(bare: Store) -> None:
    bare.save_company(Company(source="lever", board="acme", name="Mine", enabled=False))
    asked = Asked()

    companies.fetch_all(
        bare, asked, now, lister=lister_of(listing_of("https://jobs.lever.co/acme/abc"))
    )

    row = company_row(bare, "acme")
    assert (row.enabled, row.name) == (False, "Mine")
    assert asked.calls == []


def test_add_discovered_counts_new_companies_once_per_batch(bare: Store) -> None:
    bare.save_company(Company(source="lever", board="old", name="Old Co"))
    batch = [
        listing_of(GREENHOUSE_URL),
        listing_of("https://boards.greenhouse.io/acme/jobs/2", title="Other"),
        listing_of("https://jobs.lever.co/old/x"),
        listing_of("https://jobs.ashbyhq.com/zed/y", company="Zed Co"),
        listing_of(WORKDAY_URL),
    ]

    added = companies.add_discovered(bare, batch)

    assert added == 2
    assert sorted((c.source, c.board) for c in bare.list_companies()) == [
        ("ashby", "zed"),
        ("greenhouse", "acme"),
        ("lever", "old"),
    ]
    assert companies.add_discovered(bare, batch) == 0


def old_list_job(**overrides: object) -> Job:
    return to_job(listing_of(WORKDAY_URL)).model_copy(update=overrides)


def test_refetch_keeps_content_found_earlier(bare: Store) -> None:
    bare.upsert_jobs(
        [
            old_list_job(
                description="Build robots",
                content_status="ok",
                salary_min=100,
                salary_max=120,
                salary_text="$100-120",
                sponsorship="yes",
            )
        ]
    )

    found, _ = companies.fetch_all(bare, Asked(), now, lister=lister_of(listing_of(WORKDAY_URL)))

    (job,) = listing_jobs(found)
    assert job.description == "Build robots"
    assert (job.content_status, job.salary_min, job.salary_max) == ("ok", 100, 120)
    assert (job.salary_text, job.sponsorship) == ("$100-120", "yes")


def test_refetch_keeps_the_record_of_being_blocked(bare: Store) -> None:
    bare.upsert_jobs([old_list_job(content_status="blocked", content_note="HTTP 403")])

    found, _ = companies.fetch_all(bare, Asked(), now, lister=lister_of(listing_of(WORKDAY_URL)))

    (job,) = listing_jobs(found)
    assert (job.description, job.content_status, job.content_note) == ("", "blocked", "HTTP 403")


def test_keep_content_without_an_old_job_returns_the_new_one() -> None:
    new = to_job(listing_of(WORKDAY_URL))

    assert companies.keep_content(new, None) == new


def test_keep_content_prefers_the_new_sponsorship_when_it_is_known() -> None:
    new = to_job(listing_of(WORKDAY_URL, sponsorship="no"))
    old = old_list_job(description="Build robots", sponsorship="yes")

    assert companies.keep_content(new, old).sponsorship == "no"


def test_keep_content_fills_an_unknown_sponsorship_from_the_old_job() -> None:
    new = to_job(listing_of(WORKDAY_URL))
    old = old_list_job(description="Build robots", sponsorship="yes", content_status="ok")

    kept = companies.keep_content(new, old)

    assert kept.sponsorship == "yes"
    assert (kept.description, kept.content_status) == ("Build robots", "ok")


def test_failing_list_does_not_stop_the_company_fetch(store: Store) -> None:
    def lister() -> tuple[list[Listing], list[str]]:
        raise httpx.ConnectError("no route")

    found, failures = companies.fetch_all(store, Asked(), now, lister=lister)

    assert [job.id for job in found] == ["acme:1", "beta:1", "cobalt:1"]
    assert len(failures) == 1
    assert failures[0].startswith("公開清單：")


def test_list_failures_come_first_and_list_jobs_come_last(store: Store) -> None:
    def fetcher(source: str, board: str) -> list[Job]:
        if board == "beta":
            raise JobSourceError("HTTP 503")
        return [job_of(board)]

    found, failures = companies.fetch_all(
        store, fetcher, now, lister=lister_of(listing_of(WORKDAY_URL), failures=["x：HTTP 500"])
    )

    assert [job.id for job in found][:2] == ["acme:1", "cobalt:1"]
    assert found[-1].source == "list"
    assert len(found) == 3
    assert failures == ["x：HTTP 500", "Beta Labs（lever:beta）：HTTP 503"]


def test_without_a_lister_no_list_jobs_are_added(bare: Store) -> None:
    found, failures = companies.fetch_all(bare, Asked(), now)

    assert (found, failures) == ([], [])
    assert bare.list_companies() == []
