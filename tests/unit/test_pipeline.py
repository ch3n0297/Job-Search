import re
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from jobapply import match, pipeline
from jobapply.discover import Listing, to_job
from jobapply.jobs import JobSourceError
from jobapply.llm import FakeLLM, LLMError, demo_llm
from jobapply.match import Rating, RatingBatch
from jobapply.models import Application, Company, Job, MatchScore, ResumeOutline, RunState
from jobapply.pipeline import MAX_TAILOR, run_once
from jobapply.store import Store
from jobapply.tailor import Proposal

RESUME = """# Jane Doe

jane@example.com

## Experience

### Acme Corp

- Built a dashboard using React.
- Maintained internal services with Python.
- Wrote documentation for new hires.
"""
SETTINGS = {"california": True, "remote": True, "sponsorship": False}
NOW = "2026-12-09T10:00:00"


def make_job(job_id: str, title: str = "", **overrides: object) -> Job:
    fields: dict[str, object] = {
        "id": job_id,
        "source": "greenhouse",
        "company": "Acme",
        "title": title or f"Engineer {job_id}",
        "location": "San Francisco, CA",
        "description": "We use python every day.",
    }
    return Job.model_validate(fields | overrides)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store(tmp_path / "db.sqlite")
    s.save_company(Company(source="greenhouse", board="acme", name="Acme Robotics"))
    s.save_resume(RESUME)
    s.save_outline(ResumeOutline(skills=["python"], target_roles=["engineer"]))
    yield s
    s.close()


def screener_giving(scores: dict[str, tuple[int, int, int]]) -> FakeLLM:
    """照 job_id 給固定的三個分數；沒列的職缺不回。"""

    def rate(system: str, user: str) -> RatingBatch:
        asked = re.findall(r"^--- job_id: (.+)$", user, re.MULTILINE)
        return RatingBatch(
            ratings=[
                Rating(
                    job_id=job_id,
                    skills=scores[job_id][0],
                    level=scores[job_id][1],
                    domain=scores[job_id][2],
                    reason=f"reason of {job_id}",
                    gap=f"gap of {job_id}",
                )
                for job_id in asked
                if job_id in scores
            ]
        )

    return FakeLLM({RatingBatch: rate})


def fetching(*jobs: Job) -> Callable[[str, str], list[Job]]:
    return lambda source, board: list(jobs)


def go(store: Store, fetcher, screener: FakeLLM, **overrides) -> tuple[RunState, list[RunState]]:
    seen: list[RunState] = []
    options = {
        "writer": demo_llm(),
        "screener": screener,
        "fetcher": fetcher,
        "settings": SETTINGS,
        "now": lambda: NOW,
        "report": seen.append,
    } | overrides
    return run_once(store, **options), seen


# 分數（技能, 資歷, 領域）：前面的總分高。通過的條件是每項至少 2 而且總分至少 8。
PASSING = [(5, 5, 5), (5, 5, 4), (5, 5, 3), (5, 5, 2), (5, 4, 2), (5, 3, 2), (5, 2, 2), (4, 3, 2)]
BLOCKED = (5, 5, 1)


def test_tailors_only_the_five_best_passing_jobs(store: Store) -> None:
    jobs = [make_job(f"j{n}") for n in range(8)]
    scores = {job.id: PASSING[n] for n, job in enumerate(jobs)}

    state, _ = go(store, fetching(*jobs), screener_giving(scores))

    applications = store.list_applications()
    assert state.status == "done"
    assert state.passed == 8
    assert len(applications) == MAX_TAILOR == 5
    assert {a.job_id for a in applications} == {"j0", "j1", "j2", "j3", "j4"}
    assert [store.get_application(i).job_id for i in state.tailored] == [
        "j0",
        "j1",
        "j2",
        "j3",
        "j4",
    ]
    assert {a.status for a in applications} == {"tailored"}


def test_jobs_without_content_are_stored_but_never_sent_to_the_model(store: Store) -> None:
    listed = Listing(
        company="Acme Robotics",
        title="Listed Only Engineer",
        url="https://acme.wd1.myworkdayjobs.com/en-US/careers/job/Irvine/Engineer_R1",
        locations=["San Francisco, CA"],
        list_name="simplify-new-grad",
    )
    asked: list[str] = []

    def rate(system: str, user: str) -> RatingBatch:
        asked.extend(re.findall(r"^--- job_id: (.+)$", user, re.MULTILINE))
        return RatingBatch(ratings=[])

    state, _ = go(
        store,
        fetching(make_job("j1")),
        FakeLLM({RatingBatch: rate}),
        lister=lambda: ([listed], []),
    )

    stored = {job.id: job for job in store.list_jobs()}
    assert to_job(listed).id in stored
    assert asked == ["j1"]
    assert state.fetched == 2
    assert state.candidates == 1


SENIOR = "Senior Software Engineer"


def experienced_job(job_id: str) -> Job:
    """職稱沒標資歷，但內文要求五年經驗。"""
    return make_job(job_id, "Data Analyst", description="Requires 5 years of experience in SQL.")


def test_experienced_jobs_are_stored_but_never_shortlisted_or_scored(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs = [make_job("sr", SENIOR), experienced_job("yrs"), make_job("ok", "Software Engineer")]
    shortlisted: list[list[str]] = []
    real_shortlist = match.shortlist

    def spy(outline: ResumeOutline, candidates: list[Job]) -> list[Job]:
        shortlisted.append([job.id for job in candidates])
        return real_shortlist(outline, candidates)

    monkeypatch.setattr(match, "shortlist", spy)
    screener = screener_giving({"sr": PASSING[0], "yrs": PASSING[1], "ok": PASSING[2]})

    state, _ = go(store, fetching(*jobs), screener)

    assert shortlisted == [["ok"]]
    assert {job.id for job in store.list_jobs()} == {"sr", "yrs", "ok"}
    assert (state.fetched, state.candidates, state.shortlisted) == (3, 1, 1)
    assert [m.job_id for m in store.list_matches()] == ["ok"]
    assert {a.job_id for a in store.list_applications()} == {"ok"}
    assert state.status == "done"


def test_experienced_job_saved_earlier_is_not_a_candidate_either(store: Store) -> None:
    store.upsert_jobs([make_job("old-sr", SENIOR)])
    asked: list[str] = []

    def rate(system: str, user: str) -> RatingBatch:
        asked.extend(re.findall(r"^--- job_id: (.+)$", user, re.MULTILINE))
        return RatingBatch(ratings=[])

    state, _ = go(store, fetching(make_job("ok")), FakeLLM({RatingBatch: rate}))

    assert asked == ["ok"]
    assert state.candidates == 1
    assert {job.id for job in store.list_jobs()} == {"old-sr", "ok"}


def test_round_with_only_experienced_jobs_fails_with_no_candidates_but_still_stores_them(
    store: Store,
) -> None:
    jobs = [make_job("sr", SENIOR), experienced_job("yrs")]
    screener = screener_giving({"sr": PASSING[0], "yrs": PASSING[1]})

    state, _ = go(store, fetching(*jobs), screener)

    assert state.status == "failed"
    assert state.error.startswith(pipeline.NO_CANDIDATES)
    assert state.candidates == 0
    assert screener.calls == []
    assert {job.id for job in store.list_jobs()} == {"sr", "yrs"}


def test_run_without_a_lister_reads_no_list(store: Store) -> None:
    state, _ = go(store, fetching(make_job("j1")), screener_giving({"j1": PASSING[0]}))

    assert state.fetched == 1
    assert [job.source for job in store.list_jobs()] == ["greenhouse"]


def test_blocked_jobs_get_no_proposal(store: Store) -> None:
    jobs = [make_job(f"p{n}") for n in range(3)] + [make_job(f"b{n}") for n in range(4)]
    scores = {job.id: PASSING[n] for n, job in enumerate(jobs[:3])}
    scores |= {job.id: BLOCKED for job in jobs[3:]}

    state, _ = go(store, fetching(*jobs), screener_giving(scores))

    assert state.passed == 3
    assert state.scored == 7
    assert {a.job_id for a in store.list_applications()} == {"p0", "p1", "p2"}


def test_job_that_already_has_an_application_is_left_alone_and_takes_no_slot(
    store: Store,
) -> None:
    jobs = [make_job(f"j{n}") for n in range(6)]
    scores = {job.id: PASSING[n] for n, job in enumerate(jobs)}
    store.upsert_jobs(jobs)
    old = Application(
        id="old",
        job_id="j0",
        status="rendered",
        pdf_path="old.pdf",
        created_at="2026-12-01T00:00:00",
    )
    store.save_application(old)

    state, _ = go(store, fetching(*jobs), screener_giving(scores))

    applications = store.list_applications()
    assert len(applications) == 6
    assert sorted(a.job_id for a in applications) == [f"j{n}" for n in range(6)]
    assert len(state.tailored) == 5
    assert "old" not in state.tailored
    assert store.get_application("old") == old


def test_new_proposals_are_pending_and_have_no_pdf(store: Store) -> None:
    jobs = [make_job(f"j{n}") for n in range(3)]
    scores = {job.id: PASSING[n] for n, job in enumerate(jobs)}

    go(store, fetching(*jobs), screener_giving(scores))

    applications = store.list_applications()
    edits = [edit for item in applications for edit in item.edits]
    assert len(applications) == 3
    assert edits  # 沒有修改的話，下面的斷言什麼也沒檢查到
    assert {edit.status for edit in edits} == {"pending"}
    assert {item.pdf_path for item in applications} == {None}


def test_sponsorship_condition_reaches_the_filter(store: Store) -> None:
    no_sponsor = make_job("no", sponsorship="no")
    scores = {"no": PASSING[0]}

    needed, _ = go(
        store,
        fetching(no_sponsor),
        screener_giving(scores),
        settings=SETTINGS | {"sponsorship": True},
    )
    assert needed.status == "failed"
    assert needed.error.startswith(pipeline.NO_CANDIDATES)
    assert store.list_matches() == []

    not_needed, _ = go(store, fetching(no_sponsor), screener_giving(scores))
    assert not_needed.status == "done"
    assert [m.job_id for m in store.list_matches()] == ["no"]


def test_title_keyword_is_never_used(store: Store) -> None:
    lead = make_job("lead", "AI Enablement Specialist")
    settings = SETTINGS | {"keyword": "engineer"}

    state, _ = go(store, fetching(lead), screener_giving({"lead": PASSING[0]}), settings=settings)

    assert state.candidates == 1
    assert [m.job_id for m in store.list_matches()] == ["lead"]


def test_one_failing_company_is_recorded_and_the_rest_are_read(store: Store) -> None:
    store.save_company(Company(source="greenhouse", board="broken", name="Broken Co"))

    def flaky(source: str, board: str) -> list[Job]:
        if board == "broken":
            raise JobSourceError("greenhouse:broken 回應 HTTP 500")
        return [make_job("ok")]

    state, _ = go(store, flaky, screener_giving({"ok": PASSING[0]}))

    assert state.status == "done"
    assert len(state.failures) == 1
    assert "Broken Co（greenhouse:broken）" in state.failures[0]
    assert state.fetched == 1


def test_one_failing_proposal_does_not_stop_the_others(store: Store) -> None:
    jobs = [make_job(f"j{n}", f"Role{n}") for n in range(3)]
    scores = {job.id: PASSING[n] for n, job in enumerate(jobs)}
    inner = demo_llm()

    def propose(system: str, user: str) -> Proposal:
        if "Role1" in user:
            raise LLMError("模型逾時")
        return inner.complete(system, user, Proposal)

    writer = FakeLLM({Proposal: propose})

    state, _ = go(store, fetching(*jobs), screener_giving(scores), writer=writer)

    assert state.status == "done"
    assert {a.job_id for a in store.list_applications()} == {"j0", "j2"}
    assert len(state.tailored) == 2
    assert len(state.failures) == 1
    assert "Role1" in state.failures[0]
    assert "模型逾時" in state.failures[0]


def test_each_model_is_used_for_its_own_job(store: Store) -> None:
    jobs = [make_job("j0")]
    screener = screener_giving({"j0": PASSING[0]})
    writer = FakeLLM({Proposal: lambda system, user: demo_llm().complete(system, user, Proposal)})

    state, _ = go(store, fetching(*jobs), screener, writer=writer)

    assert state.status == "done"
    assert {call[2] for call in screener.calls} == {RatingBatch}
    assert {call[2] for call in writer.calls} == {Proposal}


def test_matches_only_reflect_the_latest_round(store: Store) -> None:
    only_first = make_job("first", sponsorship="no")
    both = make_job("both")
    scores = {"first": PASSING[0], "both": PASSING[1]}
    screener = screener_giving(scores)

    go(store, fetching(only_first, both), screener)
    assert {m.job_id for m in store.list_matches()} == {"first", "both"}

    go(
        store,
        fetching(both),
        screener,
        settings=SETTINGS | {"sponsorship": True},
    )
    assert {m.job_id for m in store.list_matches()} == {"both"}


def test_jobs_saved_earlier_are_filtered_by_the_current_conditions(store: Store) -> None:
    store.upsert_jobs([make_job("ny", location="New York, NY")])

    state, _ = go(store, fetching(make_job("sf")), screener_giving({"sf": PASSING[0]}))

    assert state.candidates == 1
    assert [m.job_id for m in store.list_matches()] == ["sf"]


def test_states_are_reported_per_stage_and_saved_as_last_run(store: Store) -> None:
    job = make_job("j0")

    state, seen = go(store, fetching(job), screener_giving({"j0": PASSING[0]}))

    assert [s.status for s in seen[:-1]] == ["running"] * (len(seen) - 1)
    assert seen[-1] == state
    assert len(seen) >= 4
    assert any("打分" in s.stage for s in seen)
    assert (state.fetched, state.candidates, state.shortlisted) == (1, 1, 1)
    assert (state.scored, state.passed, state.status) == (1, 1, "done")
    assert state.started_at == state.finished_at == NOW
    assert pipeline.load_state(store) == state


@pytest.mark.parametrize("missing", ["resume", "outline"])
def test_fails_without_resume_or_outline(tmp_path: Path, missing: str) -> None:
    fresh = Store(tmp_path / "fresh.sqlite")
    if missing == "outline":
        fresh.save_resume(RESUME)
    else:
        fresh.save_outline(ResumeOutline())
    fetched: list[str] = []

    def fetcher(source: str, board: str) -> list[Job]:
        fetched.append(board)
        return []

    state, _ = go(fresh, fetcher, screener_giving({}))
    fresh.close()

    assert state.status == "failed"
    assert state.error == "請先上傳並儲存公版履歷"
    assert fetched == []


def test_fails_when_nothing_matches_and_says_why_companies_failed(store: Store) -> None:
    def broken(source: str, board: str) -> list[Job]:
        raise JobSourceError("greenhouse:acme 回應 HTTP 500")

    state, _ = go(store, broken, screener_giving({}))

    assert state.status == "failed"
    assert state.error.startswith("沒有符合條件的職缺")
    assert "HTTP 500" in state.error
    assert len(state.failures) == 1


def test_fails_when_scoring_fails_and_keeps_the_old_matches(store: Store) -> None:
    earlier = MatchScore(job_id="earlier", skills=3, level=3, domain=3, passed=True)
    store.save_matches([earlier])
    broken = FakeLLM()  # 沒有 RatingBatch 的 handler：每次都丟 LLMError

    state, _ = go(store, fetching(make_job("j0")), broken)

    assert state.status == "failed"
    assert state.error.startswith("打分失敗")
    assert store.list_applications() == []
    assert store.list_matches() == [earlier]


def test_no_passing_job_is_still_a_finished_round(store: Store) -> None:
    state, _ = go(store, fetching(make_job("j0")), screener_giving({"j0": (0, 0, 0)}))

    assert (state.status, state.passed, state.tailored) == ("done", 0, [])
    assert store.list_applications() == []


def test_round_reads_the_enabled_companies_and_reports_how_many(store: Store) -> None:
    store.save_company(Company(source="greenhouse", board="acme", name="Acme Robotics"))
    store.save_company(Company(source="lever", board="beta", name="Beta Labs"))
    store.save_company(Company(source="ashby", board="off", name="Off Inc", enabled=False))
    asked: list[tuple[str, str]] = []

    def fetcher(source: str, board: str) -> list[Job]:
        asked.append((source, board))
        return [make_job(f"{board}-1")]

    state, seen = go(
        store,
        fetcher,
        screener_giving({"acme-1": PASSING[0], "beta-1": PASSING[1]}),
    )

    assert state.status == "done"
    assert sorted(asked) == [("greenhouse", "acme"), ("lever", "beta")]
    assert state.fetched == 2
    assert any(s.stage == "正在抓職缺（共 2 家公司）" for s in seen)
    assert store.list_companies()[0].fetched_at == NOW


def test_round_without_enabled_companies_fails_and_never_calls_the_models(
    store: Store,
) -> None:
    store.set_company_enabled("greenhouse", "acme", False)
    store.upsert_jobs([make_job("j0")])  # 以前存下的職缺：只要往下跑，模型就會被呼叫
    screener, writer = screener_giving({"j0": PASSING[0]}), demo_llm()

    state, _ = go(store, fetching(make_job("j0")), screener, writer=writer)

    assert state.status == "failed"
    assert state.error == "沒有啟用的公司"
    assert screener.calls == []
    assert writer.calls == []
    assert store.list_applications() == []


def test_new_application_is_stamped_with_the_round_time(store: Store) -> None:
    state, _ = go(store, fetching(make_job("j0")), screener_giving({"j0": PASSING[0]}))

    item = store.get_application(state.tailored[0])
    assert item is not None
    assert item.created_at == NOW
