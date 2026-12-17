import pytest
from pydantic import ValidationError

from jobapply.models import Application, Edit, Job, MatchScore, ResumeOutline, RunState


def make_job(**overrides: object) -> Job:
    fields: dict[str, object] = {
        "id": "j1",
        "source": "manual",
        "company": "Acme",
        "title": "Engineer",
    }
    fields.update(overrides)
    return Job.model_validate(fields)


def make_edit(**overrides: object) -> Edit:
    fields: dict[str, object] = {
        "id": "e1",
        "op": "rewrite",
        "target_id": "b1",
        "before": "old",
        "after": "new",
    }
    fields.update(overrides)
    return Edit.model_validate(fields)


@pytest.mark.parametrize("board", ["a/b", "a b", "", "   ", "a?b"])
def test_company_rejects_board_that_cannot_go_in_a_url(board: str) -> None:
    from jobapply.models import Company

    with pytest.raises(ValidationError):
        Company(source="greenhouse", board=board, name="Acme Robotics")


def test_company_strips_board_and_name() -> None:
    from jobapply.models import Company

    company = Company(source="lever", board=" acme.co_1-x ", name="  Acme Robotics ")

    assert (company.board, company.name) == ("acme.co_1-x", "Acme Robotics")


def test_company_rejects_blank_name_and_manual_source() -> None:
    from jobapply.models import Company

    with pytest.raises(ValidationError):
        Company(source="ashby", board="acme", name="  ")
    with pytest.raises(ValidationError):
        Company.model_validate({"source": "manual", "board": "acme", "name": "Acme"})


def test_company_defaults() -> None:
    from jobapply.models import Company

    company = Company(source="ashby", board="acme", name="Acme Robotics")

    assert (company.tags, company.enabled, company.fetched_at) == ([], True, None)
    assert (company.job_count, company.last_error) == (None, "")


def test_resume_outline_defaults_are_empty_and_unshared() -> None:
    first, second = ResumeOutline(), ResumeOutline()
    assert (first.seniority, first.years, first.summary) == ("unknown", None, "")
    first.skills.append("Python")
    assert second.skills == []


def test_resume_outline_rejects_unknown_seniority() -> None:
    with pytest.raises(ValidationError):
        ResumeOutline.model_validate({"seniority": "wizard"})


def test_match_score_defaults_and_total() -> None:
    score = MatchScore(job_id="j1", skills=1, level=2, domain=3)
    assert (score.reason, score.gap, score.passed, score.scored_at) == ("", "", False, "")
    assert score.total == 6


@pytest.mark.parametrize("field", ["skills", "level", "domain"])
@pytest.mark.parametrize("value", [-1, 6])
def test_match_score_rejects_out_of_range(field: str, value: int) -> None:
    fields = {"job_id": "j1", "skills": 0, "level": 0, "domain": 0, field: value}
    with pytest.raises(ValidationError):
        MatchScore.model_validate(fields)


def test_run_state_defaults_are_idle_and_unshared() -> None:
    first, second = RunState(), RunState()
    assert first.status == "idle"
    assert (first.stage, first.started_at, first.finished_at, first.error) == ("", "", "", "")
    assert (first.fetched, first.candidates, first.shortlisted) == (0, 0, 0)
    assert (first.scored, first.passed) == (0, 0)
    first.tailored.append("a1")
    first.failures.append("boom")
    assert (second.tailored, second.failures) == ([], [])


def test_run_state_round_trips_through_json_and_rejects_unknown_status() -> None:
    state = RunState(status="done", passed=2, tailored=["a1", "a2"], failures=["x"])
    assert RunState.model_validate_json(state.model_dump_json()) == state
    with pytest.raises(ValidationError):
        RunState.model_validate({"status": "paused"})


def test_job_defaults() -> None:
    job = make_job()
    assert job.sponsorship == "unknown"
    assert job.remote is False
    assert job.salary_min is None


def test_job_rejects_min_above_max() -> None:
    with pytest.raises(ValidationError):
        make_job(salary_min=200, salary_max=100)


def test_job_accepts_equal_and_partial_salary() -> None:
    assert make_job(salary_min=100, salary_max=100).salary_max == 100
    assert make_job(salary_min=500).salary_min == 500
    assert make_job(salary_max=100).salary_max == 100


def test_job_reads_old_json_without_discovery_fields() -> None:
    old = '{"id": "j1", "source": "greenhouse", "company": "Acme", "title": "Engineer"}'
    job = Job.model_validate_json(old)
    assert (job.posted_at, job.content_status, job.content_note) == ("", "", "")


def test_job_accepts_list_source_and_rejects_unknown_content_status() -> None:
    assert make_job(source="list", content_status="no_data").content_status == "no_data"
    with pytest.raises(ValidationError):
        make_job(content_status="maybe")


def test_job_rejects_unknown_source() -> None:
    with pytest.raises(ValidationError):
        make_job(source="linkedin")


def test_rewrite_requires_after() -> None:
    with pytest.raises(ValidationError):
        make_edit(op="rewrite", after="")


def test_hide_requires_empty_after() -> None:
    with pytest.raises(ValidationError):
        make_edit(op="hide", after="something")
    assert make_edit(op="hide", after="").after == ""


def test_violations_block_accepted() -> None:
    with pytest.raises(ValidationError):
        make_edit(violations=["invented number"], status="accepted")


def test_violations_allow_pending_and_rejected() -> None:
    assert make_edit(violations=["x"], status="pending").status == "pending"
    assert make_edit(violations=["x"], status="rejected").status == "rejected"


def test_accepted_without_violations_is_fine() -> None:
    assert make_edit(status="accepted").status == "accepted"


def test_application_defaults() -> None:
    app = Application(id="a1", job_id="j1", created_at="2026-12-09T00:00:00")
    assert app.status == "draft"
    assert app.edits == []
    assert app.pdf_path is None
    assert app.pdf_pages is None
    assert app.fill_report is None
    assert app.submitted_at is None


def test_application_reads_old_json_without_new_fields() -> None:
    old = (
        '{"id": "a1", "job_id": "j1", "status": "filled", "edits": [],'
        ' "pdf_path": "x.pdf", "created_at": "2026-12-01T00:00:00"}'
    )
    app = Application.model_validate_json(old)
    assert app.status == "filled"
    assert (app.pdf_pages, app.fill_report, app.submitted_at) == (None, None, None)


def test_application_accepts_submitted_status_and_new_fields() -> None:
    app = Application(
        id="a1",
        job_id="j1",
        status="submitted",
        pdf_pages=2,
        fill_report={"released": True},
        submitted_at="2026-12-09T10:00:00",
        created_at="2026-12-09T00:00:00",
    )
    again = Application.model_validate_json(app.model_dump_json())
    assert again == app
    assert again.fill_report == {"released": True}
