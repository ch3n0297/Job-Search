import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from jobapply.fill import Profile
from jobapply.models import Application, Edit, Job, MatchScore, Pending, ResumeOutline
from jobapply.store import Store


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store(tmp_path / "db.sqlite")
    yield s
    s.close()


def make_job(job_id: str = "j1", title: str = "Engineer") -> Job:
    return Job(id=job_id, source="greenhouse", company="Acme", title=title)


def make_app(app_id: str, created_at: str, status: str = "draft") -> Application:
    return Application.model_validate(
        {"id": app_id, "job_id": "j1", "created_at": created_at, "status": status}
    )


def make_match(job_id: str, skills: int = 3) -> MatchScore:
    return MatchScore(
        job_id=job_id, skills=skills, level=3, domain=3, reason="fits", passed=True, scored_at="t"
    )


def test_matches_saved_listed_overwritten_by_job_id_and_cleared(store: Store) -> None:
    assert store.list_matches() == []

    store.save_matches([make_match("a"), make_match("b")])
    store.save_matches([make_match("a", skills=5)])

    assert store.list_matches() == [make_match("a", skills=5), make_match("b")]

    store.clear_matches()

    assert store.list_matches() == []


def test_outline_can_be_cleared(store: Store) -> None:
    store.save_outline(ResumeOutline(titles=["Engineer"]))

    store.clear_outline()

    assert store.get_outline() is None


def test_outline_missing_then_saved_and_overwritten(store: Store) -> None:
    assert store.get_outline() is None
    store.save_outline(ResumeOutline(skills=["Python"], seniority="senior", years=7))
    assert store.get_outline() == ResumeOutline(skills=["Python"], seniority="senior", years=7)
    store.save_outline(ResumeOutline(summary="new"))
    assert store.get_outline() == ResumeOutline(summary="new")


def test_pending_import_saved_read_and_cleared(store: Store) -> None:
    assert store.get_pending() is None
    first = Pending(
        import_id="abc",
        outline=ResumeOutline(skills=["Python"]),
        source_pdf="uploads/a.pdf",
        source_name="a.pdf",
    )
    store.save_pending(first)
    assert store.get_pending() == first
    failed = Pending(import_id="def", source_pdf="uploads/b.pdf", source_name="b.pdf")  # 抽取失敗
    store.save_pending(failed)
    assert store.get_pending() == failed
    assert failed.outline is None

    store.clear_pending()

    assert store.get_pending() is None


def test_resume_missing_then_overwritten(store: Store) -> None:
    assert store.get_resume() is None
    store.save_resume("# first")
    store.save_resume("# second")
    assert store.get_resume() == "# second"


def test_profile_empty_then_saved_and_overwritten(store: Store) -> None:
    assert store.get_profile() == Profile()
    store.save_profile(Profile(first_name="Ada", email="ada@example.com"))
    store.save_profile(Profile(first_name="Grace"))
    assert store.get_profile() == Profile(first_name="Grace")


def test_store_can_be_used_from_another_thread(store: Store) -> None:
    store.save_resume("# me")
    seen: list[str | None] = []
    errors: list[Exception] = []

    def read() -> None:
        try:
            seen.append(store.get_resume())
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=read)
    worker.start()
    worker.join()
    assert errors == []
    assert seen == ["# me"]


def test_data_survives_reopen(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    first = Store(path)
    first.save_resume("# me")
    first.upsert_jobs([make_job()])
    edit = Edit(id="e1", op="hide", target_id="b1", before="x")
    first.save_application(
        Application(id="a1", job_id="j1", edits=[edit], created_at="2026-12-09T00:00:00")
    )
    first.close()

    reopened = Store(path)
    try:
        assert reopened.get_resume() == "# me"
        assert reopened.get_job("j1") == make_job()
        app = reopened.get_application("a1")
        assert app is not None
        assert app.edits == [edit]
    finally:
        reopened.close()


def test_missing_records_return_none(store: Store) -> None:
    assert store.get_job("nope") is None
    assert store.get_application("nope") is None
    assert store.list_jobs() == []
    assert store.list_applications() == []


def test_upsert_jobs_same_id_does_not_duplicate(store: Store) -> None:
    assert store.upsert_jobs([make_job("j1"), make_job("j2")]) == 2
    assert store.upsert_jobs([make_job("j1", title="Staff Engineer")]) == 1
    assert [j.id for j in store.list_jobs()] == ["j1", "j2"]
    updated = store.get_job("j1")
    assert updated is not None
    assert updated.title == "Staff Engineer"


def test_meta_missing_then_overwritten_and_kept_after_reopen(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    first = Store(path)
    assert first.get_meta("last_fetch") is None
    first.set_meta("last_fetch", "one")
    first.set_meta("last_fetch", "two")
    first.set_meta("other", "x")
    assert first.get_meta("last_fetch") == "two"
    assert first.get_meta("other") == "x"
    first.close()

    reopened = Store(path)
    try:
        assert reopened.get_meta("last_fetch") == "two"
    finally:
        reopened.close()


def test_save_application_updates_same_id(store: Store) -> None:
    store.save_application(make_app("a1", "2026-12-01"))
    store.save_application(make_app("a1", "2026-12-01", status="tailored"))
    apps = store.list_applications()
    assert len(apps) == 1
    assert apps[0].status == "tailored"


def test_list_applications_newest_first(store: Store) -> None:
    store.save_application(make_app("old", "2026-12-01"))
    store.save_application(make_app("new", "2026-12-09"))
    store.save_application(make_app("mid", "2026-12-05"))
    assert [a.id for a in store.list_applications()] == ["new", "mid", "old"]
