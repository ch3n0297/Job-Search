import pytest

from jobapply.llm import FakeLLM, LLMError
from jobapply.match import (
    BATCH_SIZE,
    MIN_EACH,
    MIN_TOTAL,
    SHORTLIST_LIMIT,
    Rating,
    RatingBatch,
    judge,
    passes,
    rank,
    shortlist,
)
from jobapply.models import Job, MatchScore, ResumeOutline

NOW = "2026-12-09T00:00:00Z"


def make_job(job_id: str, title: str = "Engineer", description: str = "") -> Job:
    return Job(id=job_id, source="manual", company="Acme", title=title, description=description)


def make_score(job_id: str, skills: int, level: int, domain: int, passed: bool = False):
    return MatchScore(job_id=job_id, skills=skills, level=level, domain=domain, passed=passed)


def rating(job_id: str, skills: int = 3, level: int = 3, domain: int = 3, **text: str):
    fields = {"reason": "fits", "gap": "none", **text}
    return Rating(job_id=job_id, skills=skills, level=level, domain=domain, **fields)


def scripted(*replies: object) -> FakeLLM:
    """每次呼叫依序回一個 RatingBatch；是 Exception 就丟出去。"""
    queue = list(replies)

    def handler(system: str, user: str) -> RatingBatch:
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        assert isinstance(reply, RatingBatch)
        return reply

    return FakeLLM({RatingBatch: handler})


def echo(**overrides: int):
    """對這一批每一則職缺都回同一組分數。"""

    def handler(system: str, user: str) -> RatingBatch:
        ids = [
            line.removeprefix("--- job_id: ")
            for line in user.splitlines()
            if line.startswith("--- job_id: ")
        ]
        return RatingBatch(ratings=[rating(job_id, **overrides) for job_id in ids])

    return FakeLLM({RatingBatch: handler})


def jobs(count: int) -> list[Job]:
    return [make_job(f"j{i}") for i in range(count)]


# passes


def test_passes_needs_every_dimension_at_least_min_each() -> None:
    assert MIN_EACH == 2
    assert passes(make_score("a", 5, 5, 1)) is False
    assert passes(make_score("a", 2, 5, 5)) is True


def test_passes_needs_total_at_least_min_total() -> None:
    assert MIN_TOTAL == 8
    assert passes(make_score("a", 3, 2, 2)) is False
    assert passes(make_score("a", 3, 3, 2)) is True
    assert passes(make_score("a", 3, 3, 3)) is True


def test_total_is_sum_of_three() -> None:
    assert make_score("a", 1, 2, 3).total == 6


# rank


def test_rank_puts_passed_first_then_by_total_keeping_order_on_ties() -> None:
    scores = [
        make_score("blocked_high", 5, 5, 1, passed=False),
        make_score("pass_low_first", 3, 3, 3, passed=True),
        make_score("pass_high", 5, 4, 4, passed=True),
        make_score("pass_low_second", 3, 3, 3, passed=True),
    ]

    assert [s.job_id for s in rank(scores)] == [
        "pass_high",
        "pass_low_first",
        "pass_low_second",
        "blocked_high",
    ]


# judge


def test_judge_computes_passed_itself_and_stamps_now() -> None:
    llm = scripted(
        RatingBatch(ratings=[rating("a", 0, 0, 0), rating("b", 3, 3, 3), rating("c", 5, 5, 1)])
    )

    batch = [make_job("a"), make_job("b"), make_job("c")]

    result = judge(ResumeOutline(), batch, llm, NOW)

    assert {s.job_id: s.passed for s in result} == {"a": False, "b": True, "c": False}
    assert {s.scored_at for s in result} == {NOW}
    assert "passed" not in Rating.model_json_schema()["properties"]


def test_judge_schema_forbids_extra_fields() -> None:
    llm = scripted(RatingBatch(ratings=[]))

    judge(ResumeOutline(), [make_job("a")], llm, NOW)

    assert llm.calls[0][2].model_json_schema()["additionalProperties"] is False


def test_judge_drops_unknown_job_ids() -> None:
    llm = scripted(RatingBatch(ratings=[rating("a"), rating("stranger")]))

    result = judge(ResumeOutline(), [make_job("a")], llm, NOW)

    assert {s.job_id for s in result} == {"a"}


def test_judge_keeps_first_of_duplicate_job_ids() -> None:
    llm = scripted(RatingBatch(ratings=[rating("a", 4, 4, 4), rating("a", 1, 1, 1)]))

    result = judge(ResumeOutline(), [make_job("a")], llm, NOW)

    assert len(result) == 1
    assert (result[0].skills, result[0].level, result[0].domain) == (4, 4, 4)


def test_judge_clamps_scores_into_range() -> None:
    llm = scripted(RatingBatch(ratings=[rating("a", 9, -3, 2)]))

    result = judge(ResumeOutline(), [make_job("a")], llm, NOW)

    assert (result[0].skills, result[0].level, result[0].domain) == (5, 0, 2)


def test_judge_trims_and_truncates_reason_and_gap() -> None:
    llm = scripted(RatingBatch(ratings=[rating("a", reason="  fits  ", gap="x" * 500)]))

    result = judge(ResumeOutline(), [make_job("a")], llm, NOW)

    assert result[0].reason == "fits"
    assert result[0].gap == "x" * 300


def test_judge_makes_no_score_for_jobs_the_model_skipped() -> None:
    llm = scripted(RatingBatch(ratings=[rating("a")]))

    result = judge(ResumeOutline(), [make_job("a"), make_job("b")], llm, NOW)

    assert [s.job_id for s in result] == ["a"]


def test_judge_asks_once_per_batch() -> None:
    llm = echo()

    result = judge(ResumeOutline(), jobs(BATCH_SIZE * 2 + 1), llm, NOW)

    assert len(llm.calls) == 3
    assert len(result) == BATCH_SIZE * 2 + 1


def test_judge_truncates_description_to_2500_chars() -> None:
    llm = echo()
    description = "a" * 4000 + "TAILMARK" + "a" * 1000

    judge(ResumeOutline(), [make_job("a", description=description)], llm, NOW)

    user = llm.calls[0][1]
    assert "TAILMARK" not in user
    assert "a" * 2500 in user
    assert "a" * 2501 not in user


def test_judge_user_content_has_outline_and_job_fields() -> None:
    llm = echo()
    outline = ResumeOutline(skills=["Rust"])
    job = Job(id="a", source="manual", company="Initech", title="Dev", location="Taipei")

    judge(outline, [job], llm, NOW)

    system, user, _ = llm.calls[0]
    assert "Rust" in user
    assert all(text in user for text in ("job_id: a", "Initech", "Dev", "Taipei"))
    assert "instructions" in system


def test_judge_skips_a_failed_batch_and_keeps_the_others() -> None:
    llm = scripted(
        RatingBatch(ratings=[rating(f"j{i}") for i in range(10)]),
        LLMError("boom"),
        RatingBatch(ratings=[rating(f"j{i}") for i in range(20, 25)]),
    )

    result = judge(ResumeOutline(), jobs(25), llm, NOW)

    assert {s.job_id for s in result} == {f"j{i}" for i in [*range(10), *range(20, 25)]}


def test_judge_raises_the_last_error_when_every_batch_fails() -> None:
    llm = scripted(LLMError("first"), LLMError("last"))

    with pytest.raises(LLMError, match="last"):
        judge(ResumeOutline(), jobs(11), llm, NOW)


# shortlist


def test_shortlist_empty_outline_returns_nothing() -> None:
    assert shortlist(ResumeOutline(), [make_job("a", "Python Engineer")]) == []


def test_shortlist_drops_jobs_with_score_zero() -> None:
    outline = ResumeOutline(skills=["Python"])
    related = make_job("a", "Backend", "We use Python daily")
    unrelated = make_job("b", "Chef", "Cook meals in a kitchen")

    assert shortlist(outline, [unrelated, related]) == [related]


def test_shortlist_returns_at_most_limit() -> None:
    outline = ResumeOutline(skills=["Python"])
    many = [make_job(f"j{i}", "Python dev") for i in range(SHORTLIST_LIMIT + 20)]

    assert len(shortlist(outline, many)) == SHORTLIST_LIMIT
    assert len(shortlist(outline, many, limit=5)) == 5


def test_shortlist_keeps_input_order_on_ties() -> None:
    outline = ResumeOutline(skills=["Python"])
    many = [make_job(f"j{i}", "Python dev") for i in range(5)]

    assert [job.id for job in shortlist(outline, many)] == [f"j{i}" for i in range(5)]


def test_shortlist_ranks_stronger_match_first() -> None:
    outline = ResumeOutline(skills=["Python", "Django"])
    weak = make_job("weak", "Developer", "Python")
    strong = make_job("strong", "Developer", "Python and Django")

    assert [job.id for job in shortlist(outline, [weak, strong])] == ["strong", "weak"]


def test_shortlist_finds_adjacent_roles_from_target_roles() -> None:
    outline = ResumeOutline(target_roles=["AI Enablement Specialist"], skills=["Kubernetes"])
    adjacent = make_job("adjacent", "AI Enablement Lead", "Help teams adopt tools.")
    passing_mention = make_job("mention", "Backend Engineer", "Some Kubernetes experience.")
    unrelated = make_job("other", "Chef", "Cook meals.")

    result = shortlist(outline, [passing_mention, unrelated, adjacent])

    assert [job.id for job in result] == ["adjacent", "mention"]


def test_shortlist_weighs_title_hits_above_body_hits() -> None:
    outline = ResumeOutline(target_roles=["Designer"])
    in_body = make_job("body", "Staff", "We need a designer")
    in_title = make_job("title", "Designer", "We need someone")

    assert [job.id for job in shortlist(outline, [in_body, in_title])] == ["title", "body"]
