import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from jobapply import companies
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
