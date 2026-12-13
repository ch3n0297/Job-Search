import contextlib
import inspect
import itertools
import json
import re
import threading
from collections.abc import Callable, Iterator
from datetime import datetime
from html import unescape
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import Error as PlaywrightError
from pypdf import PdfWriter

from jobapply import fill as fill_mod
from jobapply import jobs as job_rules
from jobapply import pageread, pipeline, resume_import
from jobapply.discover import Listing, to_job
from jobapply.fill import FillAction, FillReport, Profile
from jobapply.jobs import JobSourceError
from jobapply.llm import FakeLLM, LLMError, demo_llm
from jobapply.match import RatingBatch
from jobapply.models import Application, Company, Edit, Job, MatchScore, ResumeOutline, RunState
from jobapply.outline import ResumeFacts
from jobapply.pagefetch import PageContent
from jobapply.store import Store
from jobapply.tailor import Proposal, StructureError
from jobapply.web import app as web_app
from jobapply.web.app import create_app

RESUME = """# Jane Doe

jane@example.com

## Experience

### Acme Corp

- Built a dashboard using React.
- Maintained internal services with Python.
- Wrote documentation for new hires.
"""
POSTING = "We need an engineer who knows React and Python."
SEED = [
    Company(source="greenhouse", board="acme", name="Acme Robotics"),
    Company(source="lever", board="beta", name="Beta Labs"),
]
LAST_FETCH = {
    "california": True,
    "remote": True,
    "sponsorship": False,
    "keyword": "",
    "at": "2020-01-01T08:30:00",
}


def write_pdf(path: Path, pages: int) -> None:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=72, height=72)
    with path.open("wb") as handle:
        writer.write(handle)


class Recorder:
    """假的 pdf_renderer 與 filler：記下收到的東西。"""

    def __init__(self) -> None:
        self.html: str | None = None
        self.filled: list[tuple[str, Profile, str | None]] = []
        self.report = FillReport()
        self.fill_error: Exception | None = None
        self.renders = 0
        self.pdf_pages: int | None = None  # 設了就寫出真的 PDF，否則寫出不是 PDF 的假檔

    def pdf_renderer(self, html: str, path: Path) -> Path:
        self.html = html
        self.renders += 1
        if self.pdf_pages is None:
            Path(path).write_bytes(b"%PDF-fake")
        else:
            write_pdf(Path(path), self.pdf_pages)
        return Path(path)

    def filler(self, url: str, profile: Profile, pdf_path: str | None) -> FillReport:
        if self.fill_error:
            raise self.fill_error
        self.filled.append((url, profile, pdf_path))
        return self.report


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store(tmp_path / "db.sqlite")
    yield s
    s.close()


@pytest.fixture
def rec() -> Recorder:
    return Recorder()


def make_client(
    store: Store, tmp_path: Path, rec: Recorder, llm=None, fetcher=None, **options
) -> TestClient:
    kwargs = {"fetcher": fetcher} if fetcher else {}
    app = create_app(
        store,
        llm or demo_llm(),
        tmp_path / "data",
        pdf_renderer=rec.pdf_renderer,
        filler=rec.filler,
        **kwargs,
        **({"seed": SEED} | options),
    )
    return TestClient(app)


@pytest.fixture
def client(store: Store, tmp_path: Path, rec: Recorder) -> TestClient:
    return make_client(store, tmp_path, rec)


def boxes_of(html: str) -> dict[str, str]:
    return {
        name: re.search(rf'<input type="checkbox" name="{name}"[^>]*>', html)[0]
        for name in ("california", "remote", "sponsorship")
    }


def test_jobs_form_defaults_to_needing_sponsorship(client: TestClient) -> None:
    boxes = boxes_of(client.get("/jobs").text)
    assert "checked" in boxes["california"]
    assert "checked" in boxes["remote"]
    assert "checked" in boxes["sponsorship"]


def test_unticking_sponsorship_is_remembered_by_the_jobs_form(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(store, tmp_path, rec, fetcher=lambda source, board: [])
    client.post("/jobs/fetch", data={"california": "on"})
    boxes = boxes_of(client.get("/jobs").text)
    assert "checked" in boxes["california"]
    assert "checked" not in boxes["remote"]
    assert "checked" not in boxes["sponsorship"]


def listed(title: str = "Listed Only Engineer", **overrides: object) -> Listing:
    fields = {
        "company": "Acme Robotics",
        "title": title,
        "url": "https://acme.wd1.myworkdayjobs.com/en-US/careers/job/Irvine/Engineer_R1",
        "locations": ["San Francisco, CA"],
        "list_name": "simplify-new-grad",
    }
    return Listing.model_validate(fields | overrides)


def test_fetch_shows_jobs_that_only_have_a_link(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(
        store,
        tmp_path,
        rec,
        fetcher=lambda source, board: [],
        lister=lambda: ([listed()], []),
    )

    page = client.post("/jobs/fetch", data={"california": "on", "remote": "on"})

    assert "Listed Only Engineer" in page.text
    assert "還沒有內文" in page.text
    assert [job.source for job in store.list_jobs()] == ["list"]


def test_refresh_reads_the_list_again(store: Store, tmp_path: Path, rec: Recorder) -> None:
    client = make_client(
        store,
        tmp_path,
        rec,
        fetcher=lambda source, board: [],
        lister=lambda: ([listed()], []),
    )
    store.set_meta("last_fetch", json.dumps(LAST_FETCH))

    page = client.post("/jobs/refresh")

    assert "Listed Only Engineer" in page.text
    assert len(store.list_jobs()) == 1


def test_job_without_content_has_no_tailor_button_but_keeps_the_link(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(store, tmp_path, rec)
    store.upsert_jobs([to_job(listed()), make_job_with_content()])

    page = client.get("/jobs").text

    rows = re.findall(r"<tr class=\"align-top\">.*?</tr>", page, re.S)
    (bare_row,) = [row for row in rows if "Listed Only Engineer" in row]
    (full_row,) = [row for row in rows if "Engineer With Content" in row]
    assert "還沒有內文" in bare_row
    assert 'action="/applications"' not in bare_row
    assert 'href="https://acme.wd1.myworkdayjobs.com' in bare_row
    assert "還沒有內文" not in full_row
    assert 'action="/applications"' in full_row


def make_job_with_content() -> Job:
    return Job(
        id="g1",
        source="greenhouse",
        company="Acme",
        title="Engineer With Content",
        description=POSTING,
        url="https://boards.greenhouse.io/acme/jobs/1",
    )


@pytest.mark.parametrize(
    ("status", "text"),
    [("blocked", "內文被網站擋下"), ("no_data", "讀不到內文"), ("error", "讀不到內文")],
)
def test_job_without_content_says_why(
    client: TestClient, store: Store, status: str, text: str
) -> None:
    store.upsert_jobs([to_job(listed()).model_copy(update={"content_status": status})])

    assert text in client.get("/jobs").text


def test_run_reads_the_list_too(store: Store, tmp_path: Path, rec: Recorder) -> None:
    store.save_resume(RESUME)
    store.save_outline(ResumeOutline(skills=["python"], target_roles=["engineer"]))
    client = make_client(
        store,
        tmp_path,
        rec,
        fetcher=lambda source, board: [],
        lister=lambda: ([listed()], []),
        spawn=lambda task: task(),
    )

    client.post("/run")

    assert [job.source for job in store.list_jobs()] == ["list"]


def make_application(client: TestClient, store: Store, title: str = "Engineer") -> str:
    """存履歷、貼職缺、針對它建申請，回傳申請 id。"""
    store.save_resume(RESUME)
    client.post("/jobs/manual", data={"company": "Acme", "title": title, "text": POSTING})
    job = store.list_jobs()[-1]
    response = client.post("/applications", data={"job_id": job.id})
    assert response.status_code == 200
    return store.list_applications()[0].id


def decided_application(client: TestClient, store: Store) -> str:
    """每一條能接受的修改都已決定（e1、e3 接受；e2 有違規，不能接受），可以產生 PDF。"""
    app_id = make_application(client, store)
    client.post(f"/applications/{app_id}/accept-clean")
    return app_id


def rendered_application(client: TestClient, store: Store) -> str:
    app_id = decided_application(client, store)
    client.post(f"/applications/{app_id}/render")
    return app_id


def checks_of(html: str) -> dict[str, str]:
    """小 checkpoint 清單：key -> data-state。"""
    return dict(re.findall(r'<li data-check="([^"]+)" data-state="([^"]+)"', html))


def check_text(html: str, key: str) -> str:
    """某個小 checkpoint 整個 <li> 的文字（去掉標籤、空白壓成一格）。"""
    found = re.search(rf'<li data-check="{key}"[^>]*>(.*?)</li>', html, re.S)
    assert found, f"找不到小 checkpoint：{key}"
    return " ".join(re.sub(r"<[^>]+>", " ", unescape(found[1])).split())


def sections_of(html: str) -> set[str]:
    return set(re.findall(r'<section id="(edits|pdf|fill)"', html))


def put_source_pdf(store: Store, tmp_path: Path, pages: int | None) -> None:
    """放一份公版原始 PDF；pages 是 None 時放一個讀不出來的檔。"""
    uploads = tmp_path / "data" / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    path = uploads / "source.pdf"
    if pages is None:
        path.write_bytes(b"%PDF-not-really")
    else:
        write_pdf(path, pages)
    store.set_meta("resume_source_pdf", str(path))


def test_full_flow(client: TestClient, store: Store, tmp_path: Path, rec: Recorder) -> None:
    saved = client.post("/resume", data={"markdown": RESUME})
    assert saved.status_code == 200
    assert "已儲存公版履歷" in saved.text
    assert store.get_resume() == RESUME

    client.post("/jobs/manual", data={"company": "Acme", "title": "Engineer", "text": POSTING})
    job = store.list_jobs()[0]
    created = client.post("/applications", data={"job_id": job.id})
    assert "共 3 條修改" in created.text
    app_id = store.list_applications()[0].id
    assert [e.id for e in store.list_applications()[0].edits] == ["e1", "e2", "e3"]

    client.post(f"/applications/{app_id}/edits/e1", data={"status": "accepted"})
    client.post(f"/applications/{app_id}/edits/e3", data={"status": "rejected"})
    statuses = [e.status for e in store.get_application(app_id).edits]
    assert statuses == ["accepted", "pending", "rejected"]

    page = client.post(f"/applications/{app_id}/render")
    assert page.status_code == 200
    assert rec.html is not None
    assert "Successfully built a dashboard using React." in rec.html
    assert "Kubernetes" not in rec.html
    assert "Wrote documentation for new hires." in rec.html
    folder = tmp_path / "data" / "applications" / app_id
    assert "Successfully built" in (folder / "resume.md").read_text(encoding="utf-8")
    after_render = store.get_application(app_id)
    assert after_render.status == "rendered"
    assert after_render.pdf_path == str(folder / "resume.pdf")

    pdf = client.get(f"/applications/{app_id}/resume.pdf")
    assert pdf.status_code == 200
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.headers["content-disposition"].startswith("inline")

    client.post(
        "/profile",
        data={"first_name": "Jane", "email": "j@example.com", "next": f"/applications/{app_id}"},
    )
    rec.report = FillReport(
        filled=[FillAction(selector="#a", kind="text", value="Jane", label="First name")],
        skipped=["Cover letter"],
        released=False,
    )
    done = client.post(f"/applications/{app_id}/fill", data={"url": "https://example.com/apply"})
    assert rec.filled == [
        (
            "https://example.com/apply",
            Profile(first_name="Jane", email="j@example.com"),
            str(folder / "resume.pdf"),
        )
    ]
    assert store.get_application(app_id).status == "filled"
    assert "First name" in done.text
    assert "Cover letter" in done.text
    assert "你沒有解除保護，這次沒有送出任何東西" in done.text


def test_released_report_is_shown(client: TestClient, store: Store, rec: Recorder) -> None:
    app_id = rendered_application(client, store)
    rec.report = FillReport(released=True)
    page = client.post(f"/applications/{app_id}/fill", data={"url": "https://example.com"})
    assert "你已經解除保護" in page.text


def test_untrusted_text_is_escaped(client: TestClient, store: Store) -> None:
    store.save_resume(RESUME)
    client.post(
        "/jobs/manual",
        data={"company": "Acme", "title": "<script>alert(1)</script>", "text": POSTING},
    )
    page = client.get("/jobs")
    assert "<script>alert" not in page.text
    assert "&lt;script&gt;alert(1)" in page.text

    job = store.list_jobs()[0]
    detail = client.post("/applications", data={"job_id": job.id})
    assert "<script>alert" not in detail.text


def test_rewrite_card_marks_changed_words(client: TestClient, store: Store) -> None:
    app_id = make_application(client, store)
    page = client.get(f"/applications/{app_id}")
    card = re.search(r'<article class="edit pending[^>]*id="edit-e1".*?</article>', page.text, re.S)
    assert card
    assert 'class="diff-add"' in card[0]
    assert 'class="diff-del"' in card[0]


def test_diff_marks_escape_untrusted_words(client: TestClient, store: Store) -> None:
    app_id = make_application(client, store)
    item = store.get_application(app_id)
    assert item is not None
    edits = [
        e.model_copy(update={"before": "<script>alert(1)</script> x", "after": "<b>y</b> x"})
        if e.id == "e1"
        else e
        for e in item.edits
    ]
    store.save_application(item.model_copy(update={"edits": edits}))
    page = client.get(f"/applications/{app_id}")
    assert "<script>alert" not in page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text


def test_model_reason_is_escaped(store: Store, tmp_path: Path, rec: Recorder) -> None:
    def propose(system: str, user: str) -> Proposal:
        from jobapply.tailor import ProposedEdit

        return Proposal(
            edits=[
                ProposedEdit(
                    target_id=_first_bullet(user),
                    op="hide",
                    after="",
                    reason="<img src=x onerror=alert(1)>",
                )
            ]
        )

    client = make_client(store, tmp_path, rec, llm=FakeLLM({Proposal: propose}))
    app_id = make_application(client, store)
    page = client.get(f"/applications/{app_id}")
    assert "<img src=x" not in page.text
    assert "&lt;img src=x" in page.text


def _first_bullet(user: str) -> str:
    listing = user.rpartition("TARGETS:\n")[2]
    return next(line.split("\t")[0] for line in listing.splitlines() if ".b" in line)


def test_blocked_requests_are_shown_in_yellow_block(
    client: TestClient, store: Store, rec: Recorder
) -> None:
    app_id = rendered_application(client, store)
    rec.report = FillReport(blocked_requests=["POST https://evil.example/submit"])
    page = client.post(f"/applications/{app_id}/fill", data={"url": "https://example.com"})
    assert "填寫期間網站想送出下面這些請求，工具擋下來了" in page.text
    assert "POST https://evil.example/submit" in page.text
    assert "banner warn" in page.text


def test_hard_violation_cannot_be_accepted(client: TestClient, store: Store) -> None:
    app_id = make_application(client, store)
    assert store.get_application(app_id).edits[1].violations
    response = client.post(f"/applications/{app_id}/edits/e2", data={"status": "accepted"})
    assert response.status_code == 400
    assert "不能接受" in response.text
    assert store.get_application(app_id).edits[1].status == "pending"
    page = client.get(f"/applications/{app_id}")
    assert "disabled" in page.text
    assert "加進了你履歷裡沒有的內容" in page.text


def test_accept_clean_skips_hard_violations(client: TestClient, store: Store) -> None:
    app_id = make_application(client, store)
    client.post(f"/applications/{app_id}/accept-clean")
    statuses = [e.status for e in store.get_application(app_id).edits]
    assert statuses == ["accepted", "pending", "accepted"]


def test_edit_status_can_go_back_to_pending(client: TestClient, store: Store) -> None:
    app_id = make_application(client, store)
    client.post(f"/applications/{app_id}/edits/e1", data={"status": "rejected"})
    client.post(f"/applications/{app_id}/edits/e1", data={"status": "pending"})
    assert store.get_application(app_id).edits[0].status == "pending"


def test_edit_status_errors(client: TestClient, store: Store) -> None:
    app_id = make_application(client, store)
    unknown = client.post(f"/applications/{app_id}/edits/e99", data={"status": "accepted"})
    assert unknown.status_code == 404
    assert "找不到這條修改" in unknown.text
    bad = client.post(f"/applications/{app_id}/edits/e1", data={"status": "maybe"})
    assert bad.status_code == 400
    assert "不認得的狀態" in bad.text
    missing = client.post("/applications/nope/edits/e1", data={"status": "accepted"})
    assert missing.status_code == 404


def test_changing_edits_after_render_drops_the_old_pdf(
    client: TestClient, store: Store, rec: Recorder
) -> None:
    app_id = rendered_application(client, store)
    client.post(f"/applications/{app_id}/edits/e1", data={"status": "rejected"})
    item = store.get_application(app_id)
    assert (item.status, item.pdf_path) == ("tailored", None)
    assert client.get(f"/applications/{app_id}/resume.pdf").status_code == 404


def test_new_words_line_lists_what_the_rewrite_adds(client: TestClient, store: Store) -> None:
    app_id = make_application(client, store)
    page = client.get(f"/applications/{app_id}")
    assert "這條改寫新增的詞：" in page.text
    assert "Kubernetes" in page.text
    assert "模型的說明：" in page.text
    assert "這一條會從這份履歷拿掉" in page.text
    assert "共 3 條修改：已接受 0、已拒絕 0、待確認 2、不能接受 1" in page.text


def test_empty_edit_list_message(store: Store, tmp_path: Path, rec: Recorder) -> None:
    client = make_client(
        store, tmp_path, rec, llm=FakeLLM({Proposal: lambda s, u: Proposal(edits=[])})
    )
    app_id = make_application(client, store)
    page = client.get(f"/applications/{app_id}?step=3")
    assert "模型認為這份履歷不用為這則職缺修改" in page.text
    assert checks_of(client.get(f"/applications/{app_id}?step=4").text)["decided"] == "done"
    client.post(f"/applications/{app_id}/render")
    assert rec.html is not None


def test_fetch_keeps_other_companies_when_one_fails(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    seed = [
        Company(source="greenhouse", board="good", name="Good Co"),
        Company(source="greenhouse", board="broken", name="Broken Co"),
    ]

    def fetcher(source: str, board: str) -> list[Job]:
        if board == "broken":
            raise JobSourceError("greenhouse:broken 回應 HTTP 404")
        return [
            Job(
                id=f"{source}:{board}:1",
                source="greenhouse",
                company="Good",
                title="Engineer",
                location="San Francisco, CA",
            )
        ]

    client = make_client(store, tmp_path, rec, fetcher=fetcher, seed=seed)
    page = client.post("/jobs/fetch", data={"california": "on", "keyword": "eng"})
    assert [job.id for job in store.list_jobs()] == ["greenhouse:good:1"]
    assert "Broken Co（greenhouse:broken）" in page.text
    assert "HTTP 404" in page.text
    assert "存下 1 則" in page.text
    assert ">Good<" in page.text


def test_fetch_survives_network_errors(store: Store, tmp_path: Path, rec: Recorder) -> None:
    def fetcher(source: str, board: str) -> list[Job]:
        raise httpx.ConnectError("連不上")

    seed = [Company(source="lever", board="zoox", name="Zoox")]
    client = make_client(store, tmp_path, rec, fetcher=fetcher, seed=seed)
    page = client.post("/jobs/fetch")
    assert page.status_code == 200
    assert "Zoox（lever:zoox）：連不上" in page.text


def one_job_each(calls: list[tuple[str, str]]) -> Callable[[str, str], list[Job]]:
    def fetcher(source: str, board: str) -> list[Job]:
        calls.append((source, board))
        return [
            Job(
                id=f"{source}:{board}:1",
                source="greenhouse",
                company=board.title(),
                title="Engineer",
                location="San Francisco, CA",
            )
        ]

    return fetcher


def test_app_seeds_the_company_table_only_once(store: Store, tmp_path: Path, rec: Recorder) -> None:
    make_client(store, tmp_path, rec, seed=SEED)
    assert [c.board for c in store.list_companies()] == ["acme", "beta"]

    store.set_company_enabled("greenhouse", "acme", False)
    make_client(store, tmp_path, rec, seed=SEED)

    enabled = {c.board: c.enabled for c in store.list_companies()}
    assert enabled == {"acme": False, "beta": True}


def test_jobs_fetch_reads_only_the_enabled_companies(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    calls: list[tuple[str, str]] = []
    client = make_client(store, tmp_path, rec, fetcher=one_job_each(calls), seed=SEED)
    store.set_company_enabled("lever", "beta", False)

    page = client.post("/jobs/fetch", data={"california": "on"})

    assert page.status_code == 200
    assert calls == [("greenhouse", "acme")]
    assert [job.id for job in store.list_jobs()] == ["greenhouse:acme:1"]
    assert "存下 1 則" in page.text
    assert "boards" not in json.loads(store.get_meta("last_fetch") or "{}")


def test_jobs_fetch_reports_the_failed_companies(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    def fetcher(source: str, board: str) -> list[Job]:
        if board == "beta":
            raise JobSourceError("lever:beta 回應 HTTP 404")
        return []

    client = make_client(store, tmp_path, rec, fetcher=fetcher, seed=SEED)

    page = client.post("/jobs/fetch", data={"california": "on"})

    assert page.status_code == 200
    assert "這幾家公司失敗了" in page.text
    assert "Beta Labs" in page.text
    assert "HTTP 404" in page.text


def test_jobs_fetch_without_enabled_companies_is_an_error(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    calls: list[tuple[str, str]] = []
    client = make_client(store, tmp_path, rec, fetcher=one_job_each(calls), seed=SEED)
    for company in SEED:
        store.set_company_enabled(company.source, company.board, False)

    response = client.post("/jobs/fetch", data={"california": "on"})

    assert response.status_code == 400
    assert "沒有啟用的公司。" in response.text
    assert calls == []


def test_refresh_without_a_previous_fetch_uses_the_default_conditions(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    calls: list[tuple[str, str]] = []
    client = make_client(store, tmp_path, rec, fetcher=one_job_each(calls), seed=SEED)
    assert store.get_meta("last_fetch") is None
    assert "上次更新" not in client.get("/jobs").text

    response = client.post("/jobs/refresh")

    assert response.status_code == 200
    assert sorted(calls) == [("greenhouse", "acme"), ("lever", "beta")]
    assert "存下 2 則" in response.text
    assert len(store.list_jobs()) == 2


def test_old_last_fetch_with_boards_is_ignored(store: Store, tmp_path: Path, rec: Recorder) -> None:
    calls: list[tuple[str, str]] = []
    client = make_client(store, tmp_path, rec, fetcher=one_job_each(calls), seed=SEED)
    old = LAST_FETCH | {"boards": "greenhouse:old\nlever:gone"}
    store.set_meta("last_fetch", json.dumps(old))

    assert client.get("/jobs").status_code == 200
    refreshed = client.post("/jobs/refresh")

    assert refreshed.status_code == 200
    assert sorted(calls) == [("greenhouse", "acme"), ("lever", "beta")]
    assert "boards" not in json.loads(store.get_meta("last_fetch") or "{}")


def test_one_click_run_updates_the_last_fetched_time_from_the_company_table(
    store: Store, tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_app, "_now", lambda: "2026-12-10T09:30:00")
    client = make_client(
        store,
        tmp_path,
        rec,
        fetcher=lambda source, board: [],
        seed=SEED,
        spawn=lambda task: task(),
    )
    store.save_resume(RESUME)
    store.save_outline(ResumeOutline(skills=["python"], target_roles=["engineer"]))

    client.post("/run")

    assert "上次更新：2026-12-10 09:30:00" in client.get("/jobs").text


def test_jobs_page_defaults_and_table(client: TestClient, store: Store) -> None:
    page = client.get("/jobs")
    assert "從公司名單找" in page.text
    assert "會從名單裡啟用的 2 家公司抓" in page.text
    assert 'name="boards"' not in page.text
    assert "針對這則改履歷" not in page.text
    client.post(
        "/jobs/manual",
        data={
            "company": "Acme",
            "title": "Engineer",
            "text": POSTING,
            "url": "https://acme.example/1",
        },
    )
    page = client.get("/jobs")
    assert "針對這則改履歷" in page.text
    assert 'href="https://acme.example/1"' in page.text


def listed_job(
    title: str,
    company: str = "Acme",
    location: str = "",
    remote: bool = False,
    sponsorship: str = "unknown",
) -> Job:
    return Job(
        id=f"manual:{company}:{title}",
        source="manual",
        company=company,
        title=title,
        location=location,
        remote=remote,
        sponsorship=sponsorship,
    )


def numbered_jobs(count: int, company: str = "Acme") -> list[Job]:
    return [listed_job(f"Role-{n:03d}", company=company) for n in range(1, count + 1)]


def pager_href(html: str, label: str) -> dict[str, list[str]] | None:
    """分頁連結的查詢字串；沒有連結（不能點的文字）就回 None。"""
    found = re.search(rf'<a [^>]*href="([^"]*)"[^>]*>{label}</a>', html)
    if found is None:
        return None
    return parse_qs(urlparse(unescape(found[1])).query)


def test_query_matches_company_title_and_location_ignoring_case(
    client: TestClient, store: Store
) -> None:
    store.upsert_jobs(
        [
            listed_job("Backend", company="Acme", location="Berlin"),
            listed_job("Designer", company="Globex", location="Paris"),
        ]
    )
    by_location = client.get("/jobs", params={"q": "BERLIN"}).text
    assert "Backend" in by_location
    assert "Designer" not in by_location
    by_company = client.get("/jobs", params={"q": "globex"}).text
    assert "Designer" in by_company
    assert "Backend" not in by_company
    by_title = client.get("/jobs", params={"q": "  DESIGN  "}).text
    assert "Designer" in by_title
    assert "Backend" not in by_title


def test_company_sponsorship_and_remote_filters_combine(client: TestClient, store: Store) -> None:
    store.upsert_jobs(
        [
            listed_job("Alpha", "Acme", remote=True, sponsorship="yes"),
            listed_job("Bravo", "Acme", remote=False, sponsorship="no"),
            listed_job("Charlie", "Globex", remote=True, sponsorship="yes"),
            listed_job("Delta", "Globex", remote=False, sponsorship="unknown"),
        ]
    )

    def shown(**params: str) -> set[str]:
        text = client.get("/jobs", params=params).text
        return {name for name in ("Alpha", "Bravo", "Charlie", "Delta") if name in text}

    assert shown(company="Acme") == {"Alpha", "Bravo"}
    assert shown(company="Acm") == set()
    assert shown(sponsorship="yes") == {"Alpha", "Charlie"}
    assert shown(sponsorship="no") == {"Bravo"}
    assert shown(sponsorship="unknown") == {"Delta"}
    assert shown(remote="1") == {"Alpha", "Charlie"}
    assert shown(company="Globex", sponsorship="yes", remote="1") == {"Charlie"}
    assert shown(company="Acme", sponsorship="yes", remote="1") == {"Alpha"}
    assert shown(q="a", company="Globex", remote="1") == {"Charlie"}


def test_unknown_sponsorship_value_is_ignored(client: TestClient, store: Store) -> None:
    store.upsert_jobs([listed_job("Alpha", sponsorship="yes"), listed_job("Bravo")])
    page = client.get("/jobs", params={"sponsorship": "maybe"})
    assert page.status_code == 200
    assert "Alpha" in page.text
    assert "Bravo" in page.text
    assert "符合條件 2 則" in page.text


def test_jobs_are_paged_twenty_at_a_time(client: TestClient, store: Store) -> None:
    store.upsert_jobs(numbered_jobs(45))
    first = client.get("/jobs").text
    assert "已存的職缺（共 45 則）" in first
    assert "符合條件 45 則，第 1／3 頁" in first
    assert "Role-001" in first
    assert "Role-020" in first
    assert "Role-021" not in first
    second = client.get("/jobs", params={"page": "2"}).text
    assert "Role-020" not in second
    assert "Role-021" in second
    assert "Role-040" in second
    assert "Role-041" not in second
    third = client.get("/jobs", params={"page": "3"}).text
    assert "Role-041" in third
    assert "Role-045" in third
    assert "第 3／3 頁" in third


def test_invalid_page_is_clamped_not_an_error(client: TestClient, store: Store) -> None:
    store.upsert_jobs(numbered_jobs(45))
    for value in ("0", "-5", "abc", ""):
        page = client.get("/jobs", params={"page": value})
        assert page.status_code == 200
        assert "第 1／3 頁" in page.text
        assert "Role-001" in page.text
    beyond = client.get("/jobs", params={"page": "999"})
    assert beyond.status_code == 200
    assert "第 3／3 頁" in beyond.text
    assert "Role-041" in beyond.text
    assert "Role-001" not in beyond.text


def test_pager_links_keep_the_filters(client: TestClient, store: Store) -> None:
    store.upsert_jobs(numbered_jobs(45, company="R&D Lab"))
    first = client.get("/jobs", params={"q": "r&d", "remote": "", "page": "1"}).text
    assert pager_href(first, "上一頁") is None
    assert "<span" in first and "上一頁</span>" in first
    assert pager_href(first, "下一頁") == {"q": ["r&d"], "page": ["2"]}
    middle = client.get("/jobs", params={"q": "r&d", "page": "2"}).text
    assert pager_href(middle, "上一頁") == {"q": ["r&d"], "page": ["1"]}
    assert pager_href(middle, "下一頁") == {"q": ["r&d"], "page": ["3"]}
    last = client.get("/jobs", params={"q": "r&d", "company": "R&D Lab", "page": "3"}).text
    assert pager_href(last, "下一頁") is None
    assert "下一頁</span>" in last
    assert pager_href(last, "上一頁") == {"q": ["r&d"], "company": ["R&D Lab"], "page": ["2"]}


def test_single_page_has_no_pager(client: TestClient, store: Store) -> None:
    store.upsert_jobs(numbered_jobs(3))
    page = client.get("/jobs").text
    assert "第 1／1 頁" in page
    assert "下一頁" not in page


def test_filter_without_results_differs_from_no_jobs(client: TestClient, store: Store) -> None:
    empty = client.get("/jobs").text
    assert "還沒有職缺。" in empty
    assert "沒有符合條件的職缺。" not in empty
    store.upsert_jobs([listed_job("Alpha")])
    none = client.get("/jobs", params={"q": "zzz"}).text
    assert "沒有符合條件的職缺。" in none
    assert "還沒有職缺。" not in none
    assert 'href="/jobs">清除條件</a>' in none
    assert "符合條件 0 則，第 1／1 頁" in none


def test_filter_form_shows_current_conditions_and_sorted_companies(
    client: TestClient, store: Store
) -> None:
    store.upsert_jobs(
        [
            listed_job("One", company="Globex"),
            listed_job("Two", company="Acme"),
            listed_job("Three", company="Globex"),
        ]
    )
    page = client.get(
        "/jobs", params={"q": "on", "company": "Globex", "sponsorship": "yes", "remote": "1"}
    ).text
    assert 'method="get" action="/jobs"' in page
    assert 'name="q" value="on"' in page
    assert re.findall(r'<option value="([^"]*)"', page.split('name="company"')[-1])[:3] == [
        "",
        "Acme",
        "Globex",
    ]
    assert '<option value="Globex" selected>' in page
    assert '<option value="yes" selected>' in page
    assert re.search(r'<input type="checkbox" name="remote" value="1"[^>]*checked', page)
    assert "全部公司" in page
    plain = client.get("/jobs").text
    assert '<option value="Globex" selected>' not in plain


def test_company_option_is_escaped(client: TestClient, store: Store) -> None:
    store.upsert_jobs([listed_job("Alpha", company="<script>alert(2)</script>")])
    page = client.get("/jobs").text
    assert "<script>alert" not in page
    assert '<option value="&lt;script&gt;alert(2)&lt;/script&gt;"' in page


def test_fetch_records_settings_and_refresh_reuses_them(
    store: Store, tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str]] = []

    def fetcher(source: str, board: str) -> list[Job]:
        calls.append((source, board))
        return [
            Job(
                id=f"{source}:{board}:ca",
                source="greenhouse",
                company=board,
                title="Eng in CA",
                location="San Francisco, CA",
            ),
            Job(id=f"{source}:{board}:ny", source="greenhouse", company=board, title="Eng in NY"),
        ]

    seed = [
        Company(source="lever", board="zoox", name="Zoox"),
        Company(source="greenhouse", board="good", name="Good Co"),
    ]
    client = make_client(store, tmp_path, rec, fetcher=fetcher, seed=seed)
    assert "上次更新" not in client.get("/jobs").text
    monkeypatch.setattr(web_app, "_now", lambda: "2020-01-01T08:30:00")
    client.post("/jobs/fetch", data={"california": "on", "keyword": " eng "})
    assert json.loads(store.get_meta("last_fetch") or "null") == {
        "california": True,
        "remote": False,
        "sponsorship": False,
        "keyword": " eng ",
        "at": "2020-01-01T08:30:00",
    }
    assert sorted(calls) == [("greenhouse", "good"), ("lever", "zoox")]

    page = client.get("/jobs").text
    assert "上次更新：2020-01-01 08:30:00" in page
    assert 'action="/jobs/refresh"' in page
    assert "更新職缺" in page
    assert 'name="keyword" value=" eng "' in page
    assert re.search(r'<input type="checkbox" name="california"[^>]*checked', page)
    assert not re.search(r'<input type="checkbox" name="remote"[^>]*checked', page)

    calls.clear()
    monkeypatch.setattr(web_app, "_now", lambda: "2020-01-02T09:00:00")
    refreshed = client.post("/jobs/refresh")
    assert refreshed.status_code == 200
    assert sorted(calls) == [("greenhouse", "good"), ("lever", "zoox")]
    assert "這次從公司名單讀到 4 則，符合條件並存下 2 則" in refreshed.text
    assert "上次更新：2020-01-02 09:00:00" in refreshed.text
    assert json.loads(store.get_meta("last_fetch") or "null")["at"] == "2020-01-02T09:00:00"
    assert len(store.list_jobs()) == 2


def test_failed_fetch_does_not_replace_the_last_settings(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(store, tmp_path, rec, fetcher=lambda source, board: [])
    for company in SEED:
        store.set_company_enabled(company.source, company.board, False)
    client.post("/jobs/fetch", data={"california": "on"})
    assert store.get_meta("last_fetch") is None
    store.set_company_enabled("lever", "beta", True)
    client.post("/jobs/fetch", data={"california": "on"})
    before = store.get_meta("last_fetch")
    assert before is not None
    store.set_company_enabled("lever", "beta", False)
    client.post("/jobs/fetch", data={"remote": "on"})
    assert store.get_meta("last_fetch") == before


def test_manual_job_without_text_is_rejected(client: TestClient) -> None:
    response = client.post("/jobs/manual", data={"company": "Acme", "title": "", "text": "  "})
    assert response.status_code == 400
    assert "職缺文字不能是空的" in response.text
    assert 'value="Acme"' in response.text


def test_unsafe_job_url_is_not_linked(client: TestClient) -> None:
    client.post("/jobs/manual", data={"text": POSTING, "url": "javascript:alert(1)"})
    assert "javascript:alert" not in client.get("/jobs").text


def test_application_needs_resume(client: TestClient, store: Store) -> None:
    client.post("/jobs/manual", data={"company": "Acme", "text": POSTING})
    job = store.list_jobs()[0]
    response = client.post("/applications", data={"job_id": job.id})
    assert response.status_code == 400
    assert "請先在步驟一存好公版履歷" in response.text
    assert "<h1>步驟一：公版履歷</h1>" in response.text
    assert store.list_applications() == []


def test_fill_needs_pdf(client: TestClient, store: Store, rec: Recorder) -> None:
    app_id = make_application(client, store)
    response = client.post(f"/applications/{app_id}/fill", data={"url": "https://example.com"})
    assert response.status_code == 400
    assert "請先產生 PDF" in response.text
    assert rec.filled == []
    assert store.get_application(app_id).status == "tailored"


# 清單頁的資歷與地區條件。title 當成唯一鍵：每則職缺的 id 都由它組成。
LEVELS = ("", "all", "intern", "entry", "unmarked", "senior")
REGIONS = ("", "oc", "la", "ca", "remote")
REGION_RANK = ("oc", "la", "ca", "remote", "other")
SENIOR = "Senior Software Engineer"


def classified(
    title: str,
    location: str = "San Francisco, CA",
    description: str = "",
    company: str = "Acme",
    remote: bool = False,
) -> Job:
    return Job(
        id=f"cls:{title}",
        source="manual",
        company=company,
        title=title,
        location=location,
        description=description,
        remote=remote,
    )


def mixed_jobs() -> list[Job]:
    return [
        classified(SENIOR, "Irvine, CA"),
        classified("Software Engineer", "San Francisco, CA"),
        classified("New Grad Software Engineer", "Irvine, CA", company="Acme Robotics"),
        classified("Software Intern", "Los Angeles, CA", company="Acme Robotics"),
        classified("Data Analyst", "Austin, TX", "Requires 5 years of experience in SQL."),
        classified("Staff Engineer", "Remote - US", company="Acme Robotics", remote=True),
        classified("Support Specialist", "Remote - US", remote=True),
        classified("Junior Developer", "Berlin, Germany"),
    ]


NOT_SENIOR = {
    "Software Engineer",
    "New Grad Software Engineer",
    "Software Intern",
    "Support Specialist",
    "Junior Developer",
}
EVERYTHING = NOT_SENIOR | {SENIOR, "Data Analyst", "Staff Engineer"}


def shown_titles(html: str) -> list[str]:
    found = re.findall(r'<td class="wrap-anywhere font-medium">\s*<div>(.*?)</div>', html, re.S)
    return [unescape(title) for title in found]


def matched_count(html: str) -> int:
    found = re.search(r"符合條件 (\d+) 則", html)
    assert found, "找不到「符合條件 N 則」"
    return int(found[1])


def hidden_count(html: str) -> int:
    """提示「另有 M 則資深職缺沒顯示」的 M；沒有提示就是 0。"""
    found = re.search(r"另有 (\d+) 則資深職缺沒顯示", html)
    return int(found[1]) if found else 0


def show_all_href(html: str) -> dict[str, list[str]] | None:
    found = re.search(r'<a [^>]*href="([^"]*)"[^>]*>顯示全部</a>', html)
    if found is None:
        return None
    return parse_qs(urlparse(unescape(found[1])).query)


def select_block(html: str, name: str) -> str:
    found = re.search(rf'<select[^>]*name="{name}".*?</select>', html, re.S)
    assert found, f"找不到下拉：{name}"
    return found[0]


def meets(job: Job, level: str, region: str, company: str, remote: str) -> bool:
    if level == "":
        level_ok = not job_rules.is_experienced(job)
    else:
        level_ok = level == "all" or job_rules.job_level(job) == level
    return (
        level_ok
        and (not region or job_rules.region(job) == region)
        and (not company or job.company == company)
        and (not remote or job.remote)
    )


def in_region_order(store: Store, keep: Callable[[Job], bool]) -> list[str]:
    """篩完、依 oc → la → ca → remote → other 排好；同一區照 store.list_jobs() 的先後。"""
    kept = [job for job in store.list_jobs() if keep(job)]
    return [job.title for rank in REGION_RANK for job in kept if job_rules.region(job) == rank]


def spread_jobs(count: int) -> list[Job]:
    places = ["Irvine, CA", "Los Angeles, CA", "San Francisco, CA", "Remote - US", "Berlin, DE"]
    return [
        classified(
            f"{'Senior ' if n % 7 == 0 else ''}Role-{n:03d}",
            places[n % 5],
            remote=places[n % 5] == "Remote - US",
        )
        for n in range(1, count + 1)
    ]


def every_page_titles(client: TestClient, **params: str) -> list[str]:
    first = client.get("/jobs", params=params).text
    pages = int(re.search(r"第 1／(\d+) 頁", first)[1])
    titles = shown_titles(first)
    for number in range(2, pages + 1):
        titles += shown_titles(client.get("/jobs", params=params | {"page": str(number)}).text)
    return titles


def test_default_list_hides_senior_titles_and_long_experience_but_total_stays(
    client: TestClient, store: Store
) -> None:
    store.upsert_jobs(mixed_jobs())

    page = client.get("/jobs").text

    assert set(shown_titles(page)) == NOT_SENIOR
    assert SENIOR not in page
    assert "Staff Engineer" not in page
    assert "Data Analyst" not in page
    assert "已存的職缺（共 8 則）" in page
    assert matched_count(page) == 5


@pytest.mark.parametrize(
    ("level", "expected"),
    [
        ("all", EVERYTHING),
        ("intern", {"Software Intern"}),
        ("entry", {"New Grad Software Engineer", "Junior Developer"}),
        ("unmarked", {"Software Engineer", "Data Analyst", "Support Specialist"}),
        ("senior", {SENIOR, "Staff Engineer"}),
    ],
)
def test_level_picks_exactly_that_level_without_the_default_exclusion(
    client: TestClient, store: Store, level: str, expected: set[str]
) -> None:
    store.upsert_jobs(mixed_jobs())

    titles = shown_titles(client.get("/jobs", params={"level": level}).text)

    assert set(titles) == expected
    assert len(titles) == len(expected)


@pytest.mark.parametrize(
    ("region", "level", "expected"),
    [
        ("oc", "all", {SENIOR, "New Grad Software Engineer"}),
        ("la", "all", {"Software Intern"}),
        ("ca", "all", {"Software Engineer"}),
        ("remote", "all", {"Staff Engineer", "Support Specialist"}),
        ("oc", "", {"New Grad Software Engineer"}),
        ("remote", "", {"Support Specialist"}),
        ("remote", "senior", {"Staff Engineer"}),
        ("la", "senior", set()),
    ],
)
def test_region_filter_works_alone_and_with_level(
    client: TestClient, store: Store, region: str, level: str, expected: set[str]
) -> None:
    store.upsert_jobs(mixed_jobs())

    titles = shown_titles(client.get("/jobs", params={"region": region, "level": level}).text)

    assert set(titles) == expected


def test_remote_checkbox_and_region_remote_are_two_separate_conditions(
    client: TestClient, store: Store
) -> None:
    store.upsert_jobs(mixed_jobs() + [classified("Remote Helper", "Remote - US")])

    def shown(**params: str) -> set[str]:
        return set(shown_titles(client.get("/jobs", params=params | {"level": "all"}).text))

    assert shown(region="remote") == {"Staff Engineer", "Support Specialist", "Remote Helper"}
    assert shown(region="remote", remote="1") == {"Staff Engineer", "Support Specialist"}
    assert shown(region="oc", remote="1") == set()
    assert shown(remote="1") == {"Staff Engineer", "Support Specialist"}


BAD_VALUES = [
    "xyz",
    "x" * 5000,
    "<script>alert(1)</script>",
    "\x00",
    "%00",
    "Привет",
]


@pytest.mark.parametrize("name", ["level", "region"])
@pytest.mark.parametrize("value", BAD_VALUES)
def test_unrecognised_level_or_region_acts_like_empty_and_is_not_echoed(
    client: TestClient, store: Store, name: str, value: str
) -> None:
    store.upsert_jobs(mixed_jobs())

    page = client.get("/jobs", params={name: value})

    assert page.status_code == 200
    assert set(shown_titles(page.text)) == NOT_SENIOR
    assert SENIOR not in page.text
    assert matched_count(page.text) == 5
    assert value not in page.text
    assert value not in unescape(page.text)
    assert value not in client.get("/jobs", params={name: value, "page": "2"}).text


def test_empty_level_and_region_are_the_defaults(client: TestClient, store: Store) -> None:
    store.upsert_jobs(mixed_jobs())

    page = client.get("/jobs", params={"level": "", "region": ""})

    assert page.status_code == 200
    assert set(shown_titles(page.text)) == NOT_SENIOR


def test_region_order_puts_orange_county_first_whatever_the_stored_order(
    client: TestClient, store: Store
) -> None:
    store.upsert_jobs(mixed_jobs())

    assert shown_titles(client.get("/jobs").text) == [
        "New Grad Software Engineer",
        "Software Intern",
        "Software Engineer",
        "Support Specialist",
        "Junior Developer",
    ]
    assert shown_titles(client.get("/jobs", params={"level": "all", "region": "ca"}).text) == [
        "Software Engineer"
    ]


@pytest.mark.parametrize("irvine_first", [True, False])
def test_irvine_sorts_ahead_of_san_francisco_in_either_stored_order(
    client: TestClient, store: Store, irvine_first: bool
) -> None:
    pair = [
        classified("Irvine Engineer", "Irvine, CA"),
        classified("Bay Engineer", "San Francisco, CA"),
    ]
    store.upsert_jobs(pair if irvine_first else pair[::-1])

    assert shown_titles(client.get("/jobs").text) == ["Irvine Engineer", "Bay Engineer"]


@pytest.mark.parametrize("alphabetical_first", [True, False])
def test_sort_keeps_the_stored_order_inside_one_region(
    client: TestClient, store: Store, alphabetical_first: bool
) -> None:
    pair = [
        classified("Alpha Engineer", "Irvine, CA"),
        classified("Zulu Engineer", "Irvine, CA"),
    ]
    store.upsert_jobs(pair if alphabetical_first else pair[::-1])
    stored = [job.title for job in store.list_jobs()]

    assert shown_titles(client.get("/jobs").text) == stored


def test_every_condition_combination_shows_only_matching_jobs_in_region_order(
    client: TestClient, store: Store
) -> None:
    store.upsert_jobs(mixed_jobs())
    by_title = {job.title: job for job in mixed_jobs()}
    combos = itertools.product(LEVELS, REGIONS, ("", "Acme", "Acme Robotics"), ("", "1"))

    for level, region, company, remote in combos:
        params = {"level": level, "region": region, "company": company, "remote": remote}
        page = client.get("/jobs", params=params)
        titles = shown_titles(page.text)
        assert page.status_code == 200, params
        for title in titles:
            assert meets(by_title[title], level, region, company, remote), (params, title)
        args = (level, region, company, remote)
        expected = in_region_order(store, lambda job, a=args: meets(job, *a))
        assert titles == expected, params
        assert matched_count(page.text) == len(expected), params


def test_level_all_without_other_conditions_loses_nothing(client: TestClient, store: Store) -> None:
    store.upsert_jobs(
        spread_jobs(45) + [classified("Berlin Role", "Berlin, Germany"), classified("No Place", "")]
    )

    page = client.get("/jobs", params={"level": "all"}).text

    assert matched_count(page) == 47
    assert "已存的職缺（共 47 則）" in page
    assert len(every_page_titles(client, level="all")) == 47


def test_default_count_plus_hidden_count_is_the_level_all_count(
    client: TestClient, store: Store
) -> None:
    store.upsert_jobs(mixed_jobs() + spread_jobs(45))
    cases = [
        {},
        {"company": "Acme"},
        {"company": "Acme Robotics"},
        {"region": "oc"},
        {"region": "remote"},
        {"remote": "1"},
        {"q": "engineer"},
        {"company": "Acme", "region": "oc", "q": "e"},
    ]

    for params in cases:
        default = client.get("/jobs", params=params).text
        everything = client.get("/jobs", params=params | {"level": "all"}).text
        assert matched_count(default) + hidden_count(default) == matched_count(everything), params


def test_hidden_count_only_counts_jobs_hidden_for_being_senior(
    client: TestClient, store: Store
) -> None:
    store.upsert_jobs(mixed_jobs())

    plain = client.get("/jobs").text
    by_company = client.get("/jobs", params={"company": "Acme"}).text

    assert "另有 3 則資深職缺沒顯示" in plain
    assert "另有 2 則資深職缺沒顯示" in by_company
    assert "另有 0 則" not in client.get("/jobs", params={"region": "la"}).text


def test_hidden_note_is_absent_when_nothing_was_hidden_or_level_is_chosen(
    client: TestClient, store: Store
) -> None:
    store.upsert_jobs(mixed_jobs())

    for params in ({"level": "all"}, {"level": "senior"}, {"level": "entry"}, {"region": "la"}):
        page = client.get("/jobs", params=params).text
        assert "資深職缺沒顯示" not in page, params
        assert show_all_href(page) is None, params
    assert "資深職缺沒顯示" not in client.get("/jobs", params={"q": "zzz"}).text
    assert "顯示全部" in client.get("/jobs").text


def test_hidden_note_follows_the_matched_line_and_links_to_level_all(
    client: TestClient, store: Store
) -> None:
    store.upsert_jobs(mixed_jobs() + spread_jobs(150))

    page = client.get(
        "/jobs", params={"q": "e", "company": "Acme", "region": "oc", "remote": "", "page": "2"}
    ).text

    assert re.search(r"符合條件 \d+ 則，第 \d+／\d+ 頁.*?另有 \d+ 則資深職缺沒顯示", page, re.S)
    link = show_all_href(page)
    assert link is not None
    assert link["level"] == ["all"]
    assert link["q"] == ["e"]
    assert link["company"] == ["Acme"]
    assert link["region"] == ["oc"]
    assert "remote" not in link
    assert link.get("page", ["1"]) == ["1"]


def test_pager_links_carry_level_and_region(client: TestClient, store: Store) -> None:
    store.upsert_jobs(spread_jobs(150))  # 每一區 30 則，其中 4 則資深

    everything = client.get("/jobs", params={"level": "all", "page": "1"}).text
    assert pager_href(everything, "下一頁") == {"level": ["all"], "page": ["2"]}
    middle = client.get("/jobs", params={"level": "all", "page": "2"}).text
    assert pager_href(middle, "上一頁") == {"level": ["all"], "page": ["1"]}
    assert pager_href(middle, "下一頁") == {"level": ["all"], "page": ["3"]}
    regional = client.get("/jobs", params={"region": "ca", "level": "all"}).text
    assert pager_href(regional, "下一頁") == {"region": ["ca"], "level": ["all"], "page": ["2"]}
    default_region = client.get("/jobs", params={"region": "ca"}).text
    assert pager_href(default_region, "下一頁") == {"region": ["ca"], "page": ["2"]}
    default = client.get("/jobs").text
    assert pager_href(default, "下一頁") == {"page": ["2"]}
    unmarked = client.get("/jobs", params={"level": "unmarked"}).text
    assert pager_href(unmarked, "下一頁") == {"level": ["unmarked"], "page": ["2"]}


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"level": "all"},
        {"level": "unmarked"},
        {"region": "la"},
        {"level": "all", "region": "ca"},
    ],
)
def test_walking_every_page_gives_the_full_sorted_list_without_repeats(
    client: TestClient, store: Store, params: dict[str, str]
) -> None:
    store.upsert_jobs(spread_jobs(70))
    level, region = params.get("level", ""), params.get("region", "")

    walked = every_page_titles(client, **params)

    assert walked == in_region_order(store, lambda job: meets(job, level, region, "", ""))
    assert len(walked) == len(set(walked))
    assert len(walked) > 20 or region


def test_filter_form_has_level_and_region_dropdowns(client: TestClient, store: Store) -> None:
    store.upsert_jobs(mixed_jobs())

    page = client.get("/jobs").text

    level = select_block(page, "level")
    assert re.findall(r'<option value="([^"]*)"', level) == [
        "",
        "all",
        "intern",
        "entry",
        "unmarked",
        "senior",
    ]
    for text in ("不含資深（預設）", "全部", "實習", "新鮮人", "沒標資歷", "資深"):
        assert f">{text}<" in level
    assert re.search(r'<option value=""[^>]*selected', level)
    region = select_block(page, "region")
    assert re.findall(r'<option value="([^"]*)"', region) == ["", "oc", "la", "ca", "remote"]
    for text in ("全部地區", "橘郡（爾灣附近）", "洛杉磯一帶", "加州其他地方", "美國遠端"):
        assert f">{text}<" in region
    assert re.search(r'<option value=""[^>]*selected', region)


def test_filter_form_selects_the_current_level_and_region(client: TestClient, store: Store) -> None:
    store.upsert_jobs(mixed_jobs())

    page = client.get("/jobs", params={"level": "senior", "region": "oc"}).text

    assert re.search(r'<option value="senior"[^>]*selected', select_block(page, "level"))
    assert not re.search(r'<option value=""[^>]*selected', select_block(page, "level"))
    assert re.search(r'<option value="oc"[^>]*selected', select_block(page, "region"))
    junk = client.get("/jobs", params={"level": "xyz", "region": "xyz"}).text
    assert re.search(r'<option value=""[^>]*selected', select_block(junk, "level"))
    assert re.search(r'<option value=""[^>]*selected', select_block(junk, "region"))


def test_clear_conditions_goes_back_to_the_plain_jobs_page(
    client: TestClient, store: Store
) -> None:
    store.upsert_jobs(mixed_jobs())

    page = client.get("/jobs", params={"level": "all", "region": "oc"}).text

    assert 'href="/jobs">清除條件</a>' in page


def test_new_content_changes_the_level_on_the_next_request(
    client: TestClient, store: Store
) -> None:
    bare = classified("Software Engineer", "Irvine, CA")
    store.upsert_jobs([bare])
    assert shown_titles(client.get("/jobs").text) == ["Software Engineer"]

    store.upsert_jobs(
        [bare.model_copy(update={"description": "You have 5 years of experience in Python."})]
    )

    assert len(store.list_jobs()) == 1
    assert shown_titles(client.get("/jobs").text) == []
    assert shown_titles(client.get("/jobs", params={"level": "all"}).text) == ["Software Engineer"]
    assert hidden_count(client.get("/jobs").text) == 1


def test_render_needs_resume(client: TestClient, store: Store) -> None:
    app_id = make_application(client, store)
    store.save_resume("# someone")
    store._conn.execute("DELETE FROM resume")
    response = client.post(f"/applications/{app_id}/render")
    assert response.status_code == 400
    assert "請先在步驟一存好公版履歷" in response.text


def test_resume_save_requires_a_name(client: TestClient, store: Store) -> None:
    response = client.post("/resume", data={"markdown": "## 沒有姓名\n\n- x"})
    assert response.status_code == 400
    assert "第一行要寫姓名" in response.text
    assert "## 沒有姓名" in response.text
    assert store.get_resume() is None


def test_resume_save_normalises_line_endings(client: TestClient, store: Store) -> None:
    client.post("/resume", data={"markdown": "# Jane\r\n\r\n## Summary\r\n"})
    assert store.get_resume() == "# Jane\n\n## Summary\n"


def test_resume_page_shows_saved_resume(client: TestClient, store: Store) -> None:
    store.save_resume(RESUME)
    page = client.get("/resume")
    assert "Built a dashboard using React." in page.text
    assert "下一步：找職缺" in page.text


class FakePage:
    def __init__(self, text: str) -> None:
        self.text = text

    def extract_text(self) -> str:
        return self.text


def patch_pdf(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    class Reader:
        def __init__(self, path: object) -> None:
            self.pages = [FakePage(text)]

    monkeypatch.setattr(resume_import, "PdfReader", Reader)


def test_import_pdf_fills_editor_without_saving(
    client: TestClient, store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_pdf(monkeypatch, "Jane Doe\nBuilt dashboards")
    response = client.post(
        "/resume/import", files={"file": ("cv.pdf", b"%PDF-1.4 fake", "application/pdf")}
    )
    assert response.status_code == 200
    assert "# Jane Doe" in response.text
    assert "還沒有儲存" in response.text
    assert "整理後多出來的詞" in response.text
    assert store.get_resume() is None
    assert len(list((tmp_path / "data" / "uploads").glob("*.pdf"))) == 1


def test_import_pdf_without_differences(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_pdf(monkeypatch, "# Jane\n\n## Summary\n\nBuilt it")
    response = client.post(
        "/resume/import", files={"file": ("cv.pdf", b"%PDF-1.4 fake", "application/pdf")}
    )
    assert "和原文比對沒有發現差異" in response.text


def test_import_rejects_non_pdf(client: TestClient, tmp_path: Path) -> None:
    response = client.post("/resume/import", files={"file": ("cv.txt", b"hello", "text/plain")})
    assert response.status_code == 400
    assert "上傳的不是 PDF" in response.text
    assert not (tmp_path / "data" / "uploads").exists()


def test_import_broken_pdf(client: TestClient) -> None:
    response = client.post("/resume/import", files={"file": ("cv.pdf", b"%PDF-1.4 broken", "x")})
    assert response.status_code == 400
    assert "這個 PDF 讀不出來" in response.text


def test_import_scanned_pdf_is_a_value_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_pdf(monkeypatch, "  ")
    response = client.post("/resume/import", files={"file": ("cv.pdf", b"%PDF-1.4 x", "x")})
    assert response.status_code == 400
    assert "輸入不對" in response.text
    assert "掃描檔" in response.text


def import_pdf(client: TestClient, name: str = "cv.pdf", data: bytes = b"%PDF-1.4 fake"):
    return client.post("/resume/import", files={"file": (name, data, "application/pdf")})


def import_id_of(html: str) -> str:
    found = re.search(r'name="import_id" value="([0-9a-f]+)"', html)
    assert found, "匯入頁沒有帶 import_id"
    return found[1]


def form_values(html: str) -> dict[str, str]:
    """頁面上基本資料輸入框現在的值。"""
    return {
        name: unescape(value)
        for name, value in re.findall(r'<input type="text" name="(\w+)" value="([^"]*)"', html)
    }


def confirm(client: TestClient, imported_html: str, markdown: str = "# Jane Doe", **changes: str):
    """照匯入頁的表單送出：Markdown、import_id、基本資料輸入框現在的值，可以改幾欄。"""
    data = {
        "markdown": markdown,
        "import_id": import_id_of(imported_html),
        **form_values(imported_html),
        **changes,
    }
    return client.post("/resume", data=data)


def test_import_records_the_source_pdf_and_serves_it(
    client: TestClient, store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_pdf(monkeypatch, "Jane Doe\nBuilt dashboards")
    imported = import_pdf(client, "my cv.pdf", b"%PDF-1.4 original")
    assert store.get_meta("resume_source_pdf") is None  # 還沒按儲存，來源檔不記
    page = confirm(client, imported.text)
    saved = Path(store.get_meta("resume_source_pdf") or "")
    assert saved.parent == (tmp_path / "data" / "uploads").resolve()
    assert saved.read_bytes() == b"%PDF-1.4 original"
    assert store.get_meta("resume_source_name") == "my cv.pdf"
    assert "開啟上次上傳的原始 PDF（my cv.pdf）" in page.text

    source = client.get("/resume/source.pdf")
    assert source.status_code == 200
    assert source.content == b"%PDF-1.4 original"
    assert source.headers["content-type"] == "application/pdf"
    assert source.headers["cache-control"] == "no-store"
    assert source.headers["content-disposition"] == 'inline; filename="resume-source.pdf"'


def test_failed_import_keeps_the_previous_source_pdf(
    store: Store, tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Broken:
        name = "broken"

        def complete(self, system, user, schema):
            raise LLMError("額度用完")

    patch_pdf(monkeypatch, "Jane Doe\nBuilt dashboards")
    client = make_client(store, tmp_path, rec, llm=Broken())
    failed = import_pdf(client)
    assert failed.status_code == 502
    assert store.get_meta("resume_source_pdf") is None
    assert store.get_meta("resume_source_name") is None

    store.set_meta("resume_source_pdf", "old.pdf")
    store.set_meta("resume_source_name", "old-name.pdf")
    assert import_pdf(client).status_code == 502
    assert store.get_meta("resume_source_pdf") == "old.pdf"
    assert store.get_meta("resume_source_name") == "old-name.pdf"


def test_source_pdf_without_record_is_404(client: TestClient) -> None:
    response = client.get("/resume/source.pdf")
    assert response.status_code == 404
    assert "還沒有上傳過履歷 PDF。" in response.text


def test_source_pdf_outside_uploads_is_404(
    client: TestClient, store: Store, tmp_path: Path
) -> None:
    outside = tmp_path / "secret.pdf"
    outside.write_bytes(b"%PDF-secret")
    store.set_meta("resume_source_pdf", str(outside))
    response = client.get("/resume/source.pdf")
    assert response.status_code == 404
    assert "還沒有上傳過履歷 PDF。" in response.text
    assert b"secret" not in response.content


def test_source_pdf_that_was_deleted_is_404_not_500(
    client: TestClient, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_pdf(monkeypatch, "Jane Doe\nBuilt dashboards")
    confirm(client, import_pdf(client).text)
    Path(store.get_meta("resume_source_pdf") or "").unlink()
    response = client.get("/resume/source.pdf")
    assert response.status_code == 404
    assert "還沒有上傳過履歷 PDF。" in response.text
    assert "開啟上次上傳的原始 PDF" not in client.get("/resume").text


def test_resume_page_escapes_the_source_file_name(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_pdf(monkeypatch, "Jane Doe\nBuilt dashboards")
    page = client.get("/resume").text
    assert "開啟上次上傳的原始 PDF" not in page
    page = confirm(client, import_pdf(client, "<b>x</b>.pdf").text).text
    assert "<b>x</b>.pdf" not in page
    assert "&lt;b&gt;x&lt;/b&gt;.pdf" in page
    link = re.search(r'<a [^>]*href="/resume/source.pdf"[^>]*>', page)
    assert link and 'target="_blank"' in link[0] and "noopener" in link[0]


def facts_llm(**overrides: object) -> FakeLLM:
    """匯入用的假模型：Markdown 固定，抽取回 overrides 指定的值。"""
    fields: dict[str, object] = {
        "first_name": "",
        "last_name": "",
        "email": "",
        "phone": "",
        "linkedin": "",
        "github": "",
        "website": "",
        "location": "",
        "titles": [],
        "seniority": "unknown",
        "years": None,
        "skills": [],
        "domains": [],
        "target_roles": [],
        "summary": "",
    }
    fields.update(overrides)
    return FakeLLM(
        {
            resume_import.MarkdownDoc: lambda s, u: resume_import.MarkdownDoc(
                markdown="# Jane Doe"
            ),
            ResumeFacts: lambda s, u: ResumeFacts.model_validate(fields),
        }
    )


CONTACT_RESUME = "Jane Doe\njane@example.com | (415) 555-0100\nBuilt things with Python and React."


JANE = Profile(first_name="Jane", last_name="Doe", email="jane@example.com", phone="(415) 555-0100")


def test_import_shows_editable_profile_fields_without_saving_anything(
    client: TestClient, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_pdf(monkeypatch, CONTACT_RESUME)
    page = import_pdf(client).text

    assert store.get_profile() == Profile()
    assert store.get_outline() is None
    assert store.get_resume() is None
    assert store.get_meta("resume_source_pdf") is None
    assert form_values(page) == JANE.model_dump()
    assert "請確認基本資料（之後會填進申請表）" in page
    assert "這些是從履歷自動抽出來的，請看一眼有沒有抽錯" in page
    assert "履歷輪廓" in page
    assert "Python、React" in page
    assert "適合投的職務" in page
    assert "沒有採用" not in page
    assert "沒能自動抽出基本資料" not in page


def test_import_page_has_profile_and_markdown_in_one_form_posting_to_resume(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_pdf(monkeypatch, CONTACT_RESUME)
    page = import_pdf(client).text

    form = re.search(r'<form method="post" action="/resume">(.*?)</form>', page, re.S)
    assert form is not None
    inside = form[1]
    assert 'name="import_id"' in inside
    assert 'name="email"' in inside
    assert '<textarea name="markdown"' in inside
    assert "儲存公版履歷" in inside
    assert 'action="/profile"' not in page


def test_saving_after_an_import_applies_the_confirmed_profile_and_the_outline(
    client: TestClient, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_pdf(monkeypatch, CONTACT_RESUME)

    confirm(client, import_pdf(client).text)

    assert store.get_profile() == JANE
    outline = store.get_outline()
    assert outline is not None
    assert outline.skills == ["Python", "React"]
    assert store.get_pending() is None
    saved = client.get("/resume").text
    assert 'name="email" value="jane@example.com"' in saved
    assert 'name="first_name" value="Jane"' in saved
    assert "Python、React" in saved
    assert "適合投的職務" in saved


def test_the_phone_changed_on_the_import_page_is_what_gets_saved(
    client: TestClient, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.save_profile(Profile(phone="02-1111-2222"))
    patch_pdf(monkeypatch, CONTACT_RESUME)
    imported = import_pdf(client).text
    assert form_values(imported)["phone"] == "02-1111-2222"  # 已存的值優先成為預設值

    page = confirm(client, imported, phone=" 0912-345-678 ", location="Taipei")

    assert page.status_code == 200
    assert store.get_profile() == JANE.model_copy(
        update={"phone": "0912-345-678", "location": "Taipei"}
    )  # 人改過的值直接存，頭尾空白去掉，不再和已存的值合併


def test_a_field_emptied_on_the_import_page_is_saved_empty(
    client: TestClient, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.save_profile(Profile(email="me@a.com"))
    patch_pdf(monkeypatch, CONTACT_RESUME)

    confirm(client, import_pdf(client).text, email="")

    assert store.get_profile().email == ""
    assert store.get_profile().first_name == "Jane"


def test_saving_twice_after_one_import_applies_it_only_once(
    client: TestClient, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_pdf(monkeypatch, CONTACT_RESUME)
    imported = import_pdf(client).text
    confirm(client, imported)
    store.clear_outline()

    confirm(client, imported, "# Jane Doe\n\nedited", first_name="Janet", email="")

    assert store.get_outline() is None  # 同一個 import_id 用過就失效，輪廓沒有被再套用
    assert store.get_profile() == JANE.model_copy(update={"first_name": "Janet", "email": ""})


def test_saving_without_an_import_leaves_profile_and_outline_alone(
    client: TestClient, store: Store
) -> None:
    store.save_profile(Profile(email="me@a.com"))
    store.save_outline(ResumeOutline(titles=["Old Title"]))

    assert client.post("/resume", data={"markdown": "# Jane Doe"}).status_code == 200

    assert store.get_profile() == Profile(email="me@a.com")
    assert store.get_outline() == ResumeOutline(titles=["Old Title"])


def test_a_save_rejected_for_a_missing_name_stores_nothing_and_keeps_what_was_typed(
    client: TestClient, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_pdf(monkeypatch, CONTACT_RESUME)
    imported = import_pdf(client).text

    rejected = confirm(client, imported, "## no name", phone="0912-345-678")

    assert rejected.status_code == 400
    assert store.get_profile() == Profile()
    assert store.get_outline() is None
    assert store.get_resume() is None
    assert form_values(rejected.text)["phone"] == "0912-345-678"  # 使用者剛才填的值還在
    assert form_values(rejected.text)["email"] == "jane@example.com"
    assert "## no name" in rejected.text

    assert store.get_pending() is not None
    saved = confirm(client, rejected.text)  # 錯誤頁的輸入框與 import_id 都還在，補好姓名再送
    assert saved.status_code == 200
    assert store.get_profile().phone == "0912-345-678"
    assert store.get_outline() is not None


def test_import_page_prefills_with_saved_values_over_extracted_ones(
    client: TestClient, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.save_profile(Profile(email="me@a.com"))
    patch_pdf(monkeypatch, CONTACT_RESUME)

    page = import_pdf(client).text

    assert form_values(page)["email"] == "me@a.com"
    assert form_values(page)["first_name"] == "Jane"
    assert store.get_profile() == Profile(email="me@a.com")


# 匯入識別值：輪廓與來源 PDF 只在「儲存的是這一次匯入」時才換


def save_plain(client: TestClient, markdown: str = "# Jane Doe\n\nedited"):
    """從一般的履歷頁儲存：只送 Markdown。"""
    return client.post("/resume", data={"markdown": markdown})


class SwitchLLM:
    """換掉 inner，同一個服務就能連續匯入兩份不同的履歷。"""

    name = "switch"

    def __init__(self, inner: FakeLLM) -> None:
        self.inner = inner

    def complete(self, system, user, schema):
        return self.inner.complete(system, user, schema)


@pytest.fixture
def switch() -> SwitchLLM:
    return SwitchLLM(facts_llm())


@pytest.fixture
def ab_client(store: Store, tmp_path: Path, rec: Recorder, switch: SwitchLLM) -> TestClient:
    return make_client(store, tmp_path, rec, llm=switch)


def import_a(client: TestClient, switch: SwitchLLM, monkeypatch: pytest.MonkeyPatch) -> str:
    patch_pdf(monkeypatch, "Ann Lee\nann@example.com\nBuilt things with Go.")
    switch.inner = facts_llm(
        first_name="Ann", last_name="Lee", email="ann@example.com", skills=["Go"]
    )
    return import_pdf(client, "a.pdf").text


def import_b(client: TestClient, switch: SwitchLLM, monkeypatch: pytest.MonkeyPatch) -> str:
    patch_pdf(monkeypatch, "Bob Ray\nbob@example.com\nBuilt things with Rust.")
    switch.inner = facts_llm(
        first_name="Bob", last_name="Ray", email="bob@example.com", skills=["Rust"]
    )
    return import_pdf(client, "b.pdf").text


def test_importing_b_without_saving_leaves_a_alone_even_when_a_plain_page_saves(
    ab_client: TestClient, store: Store, switch: SwitchLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    confirm(ab_client, import_a(ab_client, switch, monkeypatch))
    outline_a, profile_a = store.get_outline(), store.get_profile()
    source_a = store.get_meta("resume_source_pdf")
    assert outline_a is not None and outline_a.skills == ["Go"]

    import_b(ab_client, switch, monkeypatch)
    ab_client.get("/resume")
    saved = save_plain(ab_client)

    assert saved.status_code == 200
    assert store.get_outline() == outline_a
    assert store.get_profile() == profile_a
    assert store.get_meta("resume_source_name") == "a.pdf"
    assert store.get_meta("resume_source_pdf") == source_a
    assert store.get_resume() == "# Jane Doe\n\nedited"


def failing_imports(
    monkeypatch: pytest.MonkeyPatch, switch: SwitchLLM
) -> dict[str, Callable[[TestClient], httpx.Response]]:
    def not_a_pdf(client: TestClient) -> httpx.Response:
        return client.post("/resume/import", files={"file": ("b.txt", b"hello", "text/plain")})

    def scanned(client: TestClient) -> httpx.Response:
        patch_pdf(monkeypatch, "  ")  # pdf_text 丟 ValueError
        return import_pdf(client, "b.pdf")

    def markdown_fails(client: TestClient) -> httpx.Response:
        patch_pdf(monkeypatch, "Bob Ray\nbob@example.com")
        switch.inner = FakeLLM()  # to_markdown 丟 LLMError
        return import_pdf(client, "b.pdf")

    return {"not-a-pdf": not_a_pdf, "scanned": scanned, "markdown-fails": markdown_fails}


@pytest.mark.parametrize("failure", ["not-a-pdf", "scanned", "markdown-fails"])
def test_a_failed_import_after_an_unsaved_one_leaves_nothing_to_apply(
    ab_client: TestClient,
    store: Store,
    switch: SwitchLLM,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    page_a = import_a(ab_client, switch, monkeypatch)

    failed = failing_imports(monkeypatch, switch)[failure](ab_client)

    assert failed.status_code >= 400
    assert store.get_pending() is None
    assert save_plain(ab_client).status_code == 200  # 從一般履歷頁儲存
    assert store.get_outline() is None
    assert store.get_profile() == Profile()
    confirm(ab_client, page_a)  # A 那一頁的表單（A 的 import_id）也套用不了
    assert store.get_outline() is None
    assert store.get_meta("resume_source_pdf") is None
    assert store.get_meta("resume_source_name") is None


def test_the_source_file_changes_only_when_b_itself_is_saved(
    ab_client: TestClient, store: Store, switch: SwitchLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    confirm(ab_client, import_a(ab_client, switch, monkeypatch))
    source_a = store.get_meta("resume_source_pdf")
    assert store.get_meta("resume_source_name") == "a.pdf"

    page_b = import_b(ab_client, switch, monkeypatch)
    assert store.get_meta("resume_source_name") == "a.pdf"  # 匯入 B 還沒儲存，仍是 A 的
    assert store.get_meta("resume_source_pdf") == source_a

    confirm(ab_client, page_b)
    assert store.get_meta("resume_source_name") == "b.pdf"
    assert store.get_meta("resume_source_pdf") not in (None, source_a)
    outline = store.get_outline()
    assert outline is not None and outline.skills == ["Rust"]


def test_saving_from_the_page_of_an_earlier_import_does_not_apply_its_outline(
    ab_client: TestClient, store: Store, switch: SwitchLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    page_a = import_a(ab_client, switch, monkeypatch)
    page_b = import_b(ab_client, switch, monkeypatch)

    confirm(ab_client, page_a)  # A 那一頁的 import_id 已經被 B 的匯入取代

    assert store.get_outline() is None
    assert store.get_meta("resume_source_name") is None
    pending = store.get_pending()
    assert pending is not None and pending.import_id == import_id_of(page_b)  # 暫存也沒動

    confirm(ab_client, page_b)
    outline = store.get_outline()
    assert outline is not None and outline.skills == ["Rust"]
    assert store.get_meta("resume_source_name") == "b.pdf"


def test_importing_a_then_b_then_saving_applies_only_b(
    ab_client: TestClient, store: Store, switch: SwitchLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    import_a(ab_client, switch, monkeypatch)
    page_b = import_b(ab_client, switch, monkeypatch)

    confirm(ab_client, page_b)

    outline = store.get_outline()
    assert outline is not None and outline.skills == ["Rust"]
    assert store.get_profile().first_name == "Bob"
    assert store.get_meta("resume_source_name") == "b.pdf"


def test_import_lists_values_that_are_not_in_the_resume(
    store: Store, tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = facts_llm(first_name="Jane", email="evil@x.com", skills=["Python", "Rust"])
    client = make_client(store, tmp_path, rec, llm=llm)
    patch_pdf(monkeypatch, "Jane Doe\nPython")

    page = import_pdf(client).text

    assert (
        "以下的值沒有採用（在履歷原文找不到，或不是完整的信箱、電話、網址）；需要的話請在下面自己填："
        in page
    )
    assert "email：evil@x.com" in page
    assert "skills：Rust" in page
    assert "以下的值是補出來的" not in page  # 沒有補任何值就不顯示那個橫幅
    confirm(client, page)
    assert store.get_profile() == Profile(first_name="Jane")
    outline = store.get_outline()
    assert outline is not None and outline.skills == ["Python"]
    assert "沒有採用" not in client.get("/resume").text


def test_import_shows_a_github_url_completed_from_a_bare_handle_for_confirmation(
    store: Store, tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = facts_llm(first_name="Jane", github="j4ne0297")
    client = make_client(store, tmp_path, rec, llm=llm)
    patch_pdf(monkeypatch, "Jane Doe\njane@example.com | j4ne0297\nPython")

    page = import_pdf(client).text

    assert "以下的值是補出來的，請確認對不對：" in unescape(page)
    assert "github：j4ne0297 → https://github.com/j4ne0297" in unescape(page)
    assert form_values(page)["github"] == "https://github.com/j4ne0297"
    confirm(client, page)
    assert store.get_profile().github == "https://github.com/j4ne0297"
    assert "以下的值是補出來的" not in client.get("/resume").text


COMPLETED_LINE = "github：j4ne0297 → https://github.com/j4ne0297"
COMPLETED_BANNER = "以下的值是補出來的，請確認對不對："
GITHUB_RESUME = "Jane Doe\njane@example.com | j4ne0297\nPython"


def github_client(
    store: Store,
    tmp_path: Path,
    rec: Recorder,
    monkeypatch: pytest.MonkeyPatch,
    **overrides: object,
) -> TestClient:
    llm = facts_llm(first_name="Jane", github="j4ne0297", **overrides)
    patch_pdf(monkeypatch, GITHUB_RESUME)
    return make_client(store, tmp_path, rec, llm=llm)


def test_rejected_save_redraws_the_completed_notice_while_the_input_is_still_the_completed_value(
    store: Store, tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = github_client(store, tmp_path, rec, monkeypatch)
    page = import_pdf(client).text

    rejected = confirm(client, page, markdown="沒有姓名的內容")

    assert rejected.status_code == 400
    assert COMPLETED_BANNER in unescape(rejected.text)
    assert COMPLETED_LINE in unescape(rejected.text)
    assert form_values(rejected.text)["github"] == "https://github.com/j4ne0297"


def test_the_last_page_before_saving_still_has_the_completed_notice(
    store: Store, tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = github_client(store, tmp_path, rec, monkeypatch)
    first = confirm(client, import_pdf(client).text, markdown="沒有姓名的內容")
    second = confirm(client, first.text, markdown="還是沒有姓名")

    assert second.status_code == 400
    assert COMPLETED_LINE in unescape(second.text)

    saved = confirm(client, second.text)
    assert store.get_profile().github == "https://github.com/j4ne0297"
    assert COMPLETED_BANNER not in unescape(saved.text)


def test_completed_notice_is_not_shown_when_the_input_holds_the_saved_github(
    store: Store, tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.save_profile(Profile(github="https://github.com/old-me"))
    client = github_client(store, tmp_path, rec, monkeypatch)

    page = import_pdf(client).text

    assert form_values(page)["github"] == "https://github.com/old-me"
    assert COMPLETED_BANNER not in unescape(page)
    assert COMPLETED_LINE not in unescape(page)


def test_rejected_save_with_a_changed_github_does_not_show_the_completed_notice(
    store: Store, tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = github_client(store, tmp_path, rec, monkeypatch)
    page = import_pdf(client).text

    rejected = confirm(
        client, page, markdown="沒有姓名的內容", github="https://github.com/someone-else"
    )

    assert form_values(rejected.text)["github"] == "https://github.com/someone-else"
    assert COMPLETED_BANNER not in unescape(rejected.text)
    assert COMPLETED_LINE not in unescape(rejected.text)


def test_rejected_save_keeps_the_dropped_list(
    store: Store, tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = facts_llm(first_name="Jane", email="evil@x.com", skills=["Python", "Rust"])
    client = make_client(store, tmp_path, rec, llm=llm)
    patch_pdf(monkeypatch, "Jane Doe\nPython")
    page = import_pdf(client).text

    rejected = confirm(client, page, markdown="沒有姓名的內容")

    assert "以下的值沒有採用" in rejected.text
    assert "email：evil@x.com" in rejected.text
    assert "skills：Rust" in rejected.text


def test_notices_of_an_earlier_import_do_not_show_on_the_redraw_of_a_stale_import_id(
    store: Store, tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = github_client(store, tmp_path, rec, monkeypatch, email="evil@x.com")
    page_a = import_pdf(client).text
    import_pdf(client)  # 第二次匯入換掉暫存

    rejected = confirm(client, page_a, markdown="沒有姓名的內容")

    assert COMPLETED_BANNER not in unescape(rejected.text)
    assert "以下的值沒有採用" not in rejected.text
    assert COMPLETED_BANNER not in unescape(client.get("/resume").text)


def test_import_survives_a_failed_extraction(
    store: Store, tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.save_profile(Profile(email="me@a.com"))
    only_markdown = FakeLLM(
        {resume_import.MarkdownDoc: lambda s, u: resume_import.MarkdownDoc(markdown="# Jane Doe")}
    )
    client = make_client(store, tmp_path, rec, llm=only_markdown)
    patch_pdf(monkeypatch, CONTACT_RESUME)

    response = import_pdf(client)

    assert response.status_code == 200
    assert "# Jane Doe" in response.text
    assert "沒能自動抽出基本資料；請在下面自己填，再按「儲存公版履歷」" in response.text
    assert form_values(response.text)["email"] == "me@a.com"  # 抽不到也照樣有輸入框，帶已存的值
    assert store.get_outline() is None
    assert store.get_profile() == Profile(email="me@a.com")
    assert store.get_meta("resume_source_pdf") is None  # 還沒儲存
    confirm(client, response.text, phone="0912-345-678")
    assert store.get_profile() == Profile(email="me@a.com", phone="0912-345-678")
    assert store.get_meta("resume_source_pdf") is not None
    assert "沒能自動抽出基本資料" not in client.get("/resume").text


def test_resume_page_without_outline_shows_only_the_profile_form(client: TestClient) -> None:
    page = client.get("/resume").text

    assert 'action="/profile"' in page
    assert 'name="next" value="/resume"' in page
    assert "履歷輪廓" not in page


def test_profile_form_on_resume_page_saves_and_returns_there(
    client: TestClient, store: Store
) -> None:
    page = client.post("/profile", data={"first_name": "Ada", "next": "/resume"})

    assert page.status_code == 200
    assert str(page.url).endswith("/resume")
    assert store.get_profile() == Profile(first_name="Ada")
    assert 'name="first_name" value="Ada"' in page.text


def test_import_page_has_no_form_posting_to_profile_but_the_saved_page_does(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_pdf(monkeypatch, CONTACT_RESUME)

    imported = import_pdf(client).text
    saved = client.get("/resume").text

    assert 'action="/profile"' not in imported
    assert 'name="import_id"' in imported
    assert 'action="/profile"' in saved
    assert 'name="import_id"' not in saved
    assert "請確認基本資料" not in saved


def test_failed_extraction_clears_the_outline_of_the_previous_resume(
    store: Store, tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.save_outline(ResumeOutline(titles=["Old Title"]))
    store.save_profile(Profile(email="me@a.com"))
    only_markdown = FakeLLM(
        {resume_import.MarkdownDoc: lambda s, u: resume_import.MarkdownDoc(markdown="# Jane Doe")}
    )
    client = make_client(store, tmp_path, rec, llm=only_markdown)
    patch_pdf(monkeypatch, CONTACT_RESUME)

    page = import_pdf(client).text

    assert "Old Title" not in page  # 匯入頁不顯示舊履歷的輪廓
    assert store.get_outline() == ResumeOutline(titles=["Old Title"])  # 還沒按儲存，不動

    confirm(client, page)

    assert store.get_outline() is None
    assert store.get_profile() == Profile(email="me@a.com")
    assert store.get_pending() is None


def test_outline_and_dropped_values_are_escaped(
    store: Store, tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = facts_llm(
        location='"><script>alert(7)</script>',
        skills=["<script>alert(3)</script>", "<script>alert(4)</script>"],
        titles=["<script>alert(8)</script>"],
        target_roles=["<script>alert(6)</script>"],
        summary="<script>alert(5)</script>",
    )
    client = make_client(store, tmp_path, rec, llm=llm)
    lines = [
        '"><script>alert(7)</script>',
        "<script>alert(3)</script>",
        "<script>alert(8)</script>",
    ]
    patch_pdf(monkeypatch, "\n".join(["Jane Doe", *lines]))

    imported = import_pdf(client).text
    confirm(client, imported)
    for page in (imported, client.get("/resume").text):
        assert "<script>alert" not in page
        for number in (3, 5, 6, 7, 8):
            assert f"&lt;script&gt;alert({number})" in page
    assert "skills：&lt;script&gt;alert(4)" in import_pdf(client).text


def test_resume_preview_renders_the_saved_resume(client: TestClient, store: Store) -> None:
    store.save_resume(RESUME)
    response = client.get("/resume/preview")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "Jane Doe" in response.text
    assert "Built a dashboard using React." in response.text
    assert (
        response.headers["content-security-policy"]
        == "default-src 'none'; style-src 'unsafe-inline'"
    )
    assert response.headers["cache-control"] == "no-store"


def test_resume_preview_without_resume_is_404(client: TestClient) -> None:
    response = client.get("/resume/preview")
    assert response.status_code == 404
    assert "還沒有儲存公版履歷。" in response.text


def test_resume_preview_does_not_turn_inline_html_into_tags(
    client: TestClient, store: Store
) -> None:
    store.save_resume("# Jane Doe\n\n- <script>alert(1)</script>\n")
    response = client.get("/resume/preview")
    assert response.status_code == 200
    assert "<script>alert" not in response.text


def test_resume_page_shows_preview_dropzone_and_file_location(
    client: TestClient, store: Store, tmp_path: Path
) -> None:
    empty = client.get("/resume").text
    assert 'src="/resume/preview"' not in empty
    assert "排版預覽" not in empty
    store.save_resume(RESUME)
    page = client.get("/resume").text
    iframe = re.search(r"<iframe [^>]*>", page)
    assert iframe and 'src="/resume/preview"' in iframe[0]
    assert "sandbox" in iframe[0] and 'class="preview"' in iframe[0]
    assert "改了上面的文字要先儲存才會更新" in page
    for text in (empty, page):
        assert "data-dropzone" in text
        assert "把履歷 PDF 拖到這裡，或按一下選擇檔案" in text
        assert "data-dropzone-name" in text
        assert 'accept="application/pdf,.pdf"' in text
        assert str((tmp_path / "data").resolve()) in text
        assert "uploads/" in text and "applications/" in text and "jobapply.db" in text


def test_llm_failure_banner(store: Store, tmp_path: Path, rec: Recorder) -> None:
    class Broken:
        name = "broken"

        def complete(self, system, user, schema):
            raise LLMError("額度用完")

    client = make_client(store, tmp_path, rec, llm=Broken())
    store.save_resume(RESUME)
    client.post("/jobs/manual", data={"text": POSTING})
    job = store.list_jobs()[0]
    response = client.post("/applications", data={"job_id": job.id})
    assert response.status_code == 502
    assert "模型呼叫失敗：額度用完" in response.text
    assert store.list_applications() == []


def test_stale_edit_banner(client: TestClient, store: Store) -> None:
    app_id = decided_application(client, store)
    store.save_resume(RESUME.replace("Built a dashboard", "Made a dashboard"))
    response = client.post(f"/applications/{app_id}/render")
    assert response.status_code == 409
    assert "公版履歷在提案之後被改過，請回到職缺頁重新產生修改" in response.text


def test_structure_error_banner(
    client: TestClient, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 守衛已經擋掉會改變結構的改寫，所以直接讓 apply 丟出 StructureError
    def broken_apply(resume_md: str, edits: list[Edit]) -> str:
        raise StructureError("套用後節點序列和預期不符")

    app_id = decided_application(client, store)
    monkeypatch.setattr(web_app.tailor, "apply", broken_apply)
    response = client.post(f"/applications/{app_id}/render")
    assert response.status_code == 409
    assert "這組修改會改變履歷的段落結構，請拒絕有問題的那一條" in response.text


def test_value_error_from_filler_banner(client: TestClient, store: Store, rec: Recorder) -> None:
    app_id = rendered_application(client, store)
    rec.fill_error = ValueError("只接受 http 或 https 網址：ftp://x")
    response = client.post(f"/applications/{app_id}/fill", data={"url": "ftp://x"})
    assert response.status_code == 400
    assert "輸入不對：只接受 http 或 https 網址" in response.text
    assert store.get_application(app_id).status == "rendered"


def test_browser_error_banner(client: TestClient, store: Store, rec: Recorder) -> None:
    app_id = rendered_application(client, store)
    rec.fill_error = PlaywrightError("net::ERR_NAME_NOT_RESOLVED")
    response = client.post(f"/applications/{app_id}/fill", data={"url": "https://nope.invalid"})
    assert response.status_code == 502
    assert "瀏覽器操作失敗" in response.text


def test_not_found_pages_use_the_same_layout(client: TestClient) -> None:
    for method, path, message in [
        ("get", "/nowhere", "找不到這個頁面"),
        ("get", "/applications/nope", "找不到這份申請"),
        ("get", "/applications/nope/resume.pdf", "找不到這份申請"),
        ("post", "/applications", "表單內容不完整"),
        ("put", "/resume", "不支援這個操作"),
    ]:
        response = getattr(client, method)(path) if method != "put" else client.put(path)
        assert response.status_code != 500
        assert message in response.text
        assert "履歷小幫手" in response.text
    unknown_job = client.post("/applications", data={"job_id": "nope"})
    assert unknown_job.status_code == 404
    assert "找不到這則職缺" in unknown_job.text


def test_pdf_not_rendered_yet_is_404(client: TestClient, store: Store) -> None:
    app_id = make_application(client, store)
    response = client.get(f"/applications/{app_id}/resume.pdf")
    assert response.status_code == 404
    assert "還沒有產生 PDF" in response.text


def test_home_next_step_for_each_state(client: TestClient, store: Store) -> None:
    empty = client.get("/")
    assert 'href="/resume">第一步' in empty.text

    store.save_resume(RESUME)
    with_resume = client.get("/")
    assert 'href="/jobs">下一步：找一則職缺' in with_resume.text
    assert "公版履歷：已儲存" in with_resume.text

    app_id = make_application(client, store)
    with_app = client.get("/")
    assert f'href="/applications/{app_id}">繼續最近一份申請' in with_app.text
    assert "已提出修改，等你確認" in with_app.text
    assert "Acme：Engineer" in with_app.text


def test_home_handles_application_whose_job_is_gone(client: TestClient, store: Store) -> None:
    app_id = make_application(client, store)
    store._conn.execute("DELETE FROM jobs")
    assert "這則職缺已經不在了" in client.get("/").text
    assert client.get(f"/applications/{app_id}").status_code == 200


def test_step_bar_marks_progress(client: TestClient, store: Store) -> None:
    app_id = make_application(client, store)
    page = client.get(f"/applications/{app_id}")
    assert 'class="current done"' not in page.text
    assert "<b>✓</b> 公版履歷" in page.text
    assert "<b>✓</b> 職缺" in page.text
    assert f'href="/applications/{app_id}?step=4"' in page.text
    assert "#pdf" not in page.text


def test_profile_redirects_and_ignores_foreign_targets(client: TestClient, store: Store) -> None:
    ok = client.post(
        "/profile", data={"first_name": " Jane ", "next": "/jobs"}, follow_redirects=False
    )
    assert (ok.status_code, ok.headers["location"]) == (303, "/jobs")
    assert store.get_profile().first_name == "Jane"
    for target in ("https://evil.example", "//evil.example"):
        response = client.post("/profile", data={"next": target}, follow_redirects=False)
        assert response.headers["location"] == "/"


def test_posts_redirect_with_303(client: TestClient, store: Store) -> None:
    saved = client.post("/resume", data={"markdown": RESUME}, follow_redirects=False)
    assert saved.status_code == 303
    pasted = client.post("/jobs/manual", data={"text": POSTING}, follow_redirects=False)
    assert pasted.status_code == 303
    job = store.list_jobs()[0]
    created = client.post("/applications", data={"job_id": job.id}, follow_redirects=False)
    assert created.status_code == 303
    assert created.headers["location"] == f"/applications/{store.list_applications()[0].id}"


def test_static_files_are_served_locally(client: TestClient) -> None:
    assert client.get("/static/app.css").status_code == 200
    script = client.get("/static/app.js")
    assert "busyText" in script.text
    page = client.get("/")
    assert "http://" not in page.text and "https://" not in page.text


def test_busy_forms_are_marked(client: TestClient, store: Store) -> None:
    assert "data-busy-text" in client.get("/resume").text
    store.save_resume(RESUME)
    client.post("/jobs/manual", data={"text": POSTING})
    assert "處理中，大約需要十到三十秒" in client.get("/jobs").text


def test_step_five_explains_protection(client: TestClient, store: Store) -> None:
    app_id = make_application(client, store)
    page = client.get(f"/applications/{app_id}?step=5")
    assert "工具不會替你送出申請" in page.text
    assert "解除保護" in page.text


def test_wait_until_closed_waits_for_page_close() -> None:
    calls = []

    class Page:
        def wait_for_event(self, event: str, timeout: int) -> None:
            calls.append((event, timeout))

    web_app.wait_until_closed(Page())
    assert calls == [("close", 0)]


def test_default_filler_opens_a_visible_browser_and_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}

    def fake_fill(url, profile, pdf_path, **kwargs):
        seen.update(url=url, profile=profile, pdf_path=pdf_path, **kwargs)
        return FillReport()

    monkeypatch.setattr(fill_mod, "fill", fake_fill)
    report = web_app.default_filler("https://example.com", Profile(), "a.pdf")
    assert report == FillReport()
    assert seen["headless"] is False
    assert seen["on_ready"] is web_app.wait_until_closed
    assert seen["pdf_path"] == "a.pdf"


# ---- 清單頁：開頁面讀內文、自己貼內文 ----

READ_URL = "https://example.com/acme/robotics"
PAGE_TEXT = "Build robots with Python and ROS"
TOO_LONG = 200_001


def bare_job(job_id: str = "greenhouse:acme:1", **fields) -> Job:
    base = {
        "id": job_id,
        "source": "greenhouse",
        "company": "Acme Robotics",
        "title": "Robotics Engineer",
        "location": "Irvine, CA",
        "url": READ_URL,
        "description": "",
    }
    return Job(**(base | fields))


class StubReader:
    """假的 reader：記下被叫了幾次；有 error 就丟出去，否則回 result。"""

    def __init__(
        self, result: PageContent | dict | None = None, error: Exception | None = None
    ) -> None:
        self.result = result if result is not None else PageContent(description=PAGE_TEXT)
        self.error = error
        self.urls: list[str] = []

    def __call__(self, url: str) -> PageContent | dict:
        self.urls.append(url)
        if self.error:
            raise self.error
        return self.result


def reading_client(store: Store, tmp_path: Path, rec: Recorder, reader) -> TestClient:
    return make_client(store, tmp_path, rec, reader=reader)


def post_read(client: TestClient, job_id: str, next_path: str = "/jobs", follow: bool = False):
    data = {"job_id": job_id, "next": next_path}
    return client.post("/jobs/read", data=data, follow_redirects=follow)


def post_content(client: TestClient, job_id: str, text: str, next_path: str = "/jobs"):
    data = {"job_id": job_id, "text": text, "next": next_path}
    return client.post("/jobs/content", data=data, follow_redirects=False)


def test_default_reader_opens_a_visible_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[tuple, dict]] = []
    answer = PageContent(description=PAGE_TEXT)

    def fake_read(*args, **kwargs):
        seen.append((args, kwargs))
        return answer

    monkeypatch.setattr(pageread, "read_page", fake_read)
    assert web_app.default_reader(READ_URL) == answer
    assert seen == [((READ_URL,), {})]


def test_reading_a_page_stores_the_content_and_goes_back_to_the_list(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    store.upsert_jobs([bare_job()])
    reader = StubReader()
    client = reading_client(store, tmp_path, rec, reader)

    response = post_read(client, "greenhouse:acme:1", "/jobs?region=oc&page=2")

    assert location(response) == "/jobs?region=oc&page=2"
    assert reader.urls == [READ_URL]
    saved = store.get_job("greenhouse:acme:1")
    assert saved.description == PAGE_TEXT
    assert saved.content_status == "ok"
    assert saved.content_note == "從頁面讀到"


def test_a_page_that_gave_nothing_is_recorded_as_such(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    store.upsert_jobs([bare_job()])
    nothing = {"content_status": "no_data", "content_note": "視窗關掉了，還沒讀到內文"}
    client = reading_client(store, tmp_path, rec, StubReader(nothing))

    assert post_read(client, "greenhouse:acme:1").status_code == 303

    saved = store.get_job("greenhouse:acme:1")
    assert (saved.description, saved.content_status) == ("", "no_data")
    assert saved.content_note == "視窗關掉了，還沒讀到內文"


def test_reading_an_unknown_job_is_a_404(store: Store, tmp_path: Path, rec: Recorder) -> None:
    reader = StubReader()
    client = reading_client(store, tmp_path, rec, reader)

    response = post_read(client, "nobody", follow=True)

    assert response.status_code == 404
    assert "找不到這則職缺" in response.text
    assert reader.urls == []


def test_a_job_that_already_has_content_does_not_open_a_window(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    store.upsert_jobs([bare_job(description="Already here")])
    reader = StubReader()
    client = reading_client(store, tmp_path, rec, reader)

    response = post_read(client, "greenhouse:acme:1", "/jobs?level=all")

    assert location(response) == "/jobs?level=all"
    assert reader.urls == []
    assert store.get_job("greenhouse:acme:1").description == "Already here"


@pytest.mark.parametrize("url", ["", "ftp://example.com/1", "javascript:alert(1)", "example.com"])
def test_a_job_without_an_openable_link_asks_for_a_paste(
    store: Store, tmp_path: Path, rec: Recorder, url: str
) -> None:
    store.upsert_jobs([bare_job(url=url)])
    reader = StubReader()
    client = reading_client(store, tmp_path, rec, reader)

    response = post_read(client, "greenhouse:acme:1")

    assert response.status_code == 400
    assert "這則職缺沒有可以開的連結，請自己貼內文" in response.text
    assert reader.urls == []


def test_a_reader_that_throws_becomes_an_error_on_that_job(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    store.upsert_jobs([bare_job()])
    client = reading_client(store, tmp_path, rec, StubReader(error=RuntimeError("boom")))

    response = post_read(client, "greenhouse:acme:1")

    assert location(response) == "/jobs"
    saved = store.get_job("greenhouse:acme:1")
    assert saved.content_status == "error"
    assert saved.content_note == "頁面讀取失敗：RuntimeError"


@pytest.mark.parametrize(
    "content",
    [
        PageContent(description="$" + "9" * 400 + " - $" + "9" * 400),
        PageContent(description="\ud800"),
    ],
    ids=["salary-range", "lone-surrogate"],
)
def test_hostile_content_from_the_reader_is_stored_as_an_error(
    store: Store, tmp_path: Path, rec: Recorder, content: PageContent
) -> None:
    store.upsert_jobs([bare_job()])
    client = reading_client(store, tmp_path, rec, StubReader(content))

    response = post_read(client, "greenhouse:acme:1")

    assert location(response) == "/jobs"
    saved = store.get_job("greenhouse:acme:1")
    assert saved.description == ""
    assert saved.content_status == "error"


def test_the_window_lock_allows_one_reader_at_a_time(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    store.upsert_jobs([bare_job("a:1"), bare_job("a:2")])
    entered, release = threading.Event(), threading.Event()
    urls: list[str] = []

    def slow(url: str) -> PageContent:
        urls.append(url)
        entered.set()
        release.wait(10)
        return PageContent(description=PAGE_TEXT)

    client = reading_client(store, tmp_path, rec, slow)
    first: dict[str, object] = {}

    def run_first() -> None:
        first["response"] = post_read(client, "a:1")

    worker = threading.Thread(target=run_first)
    worker.start()
    try:
        assert entered.wait(5), "第一個 reader 沒有被叫到"
        second = post_read(client, "a:2")
        assert second.status_code == 409
        assert "已經有一個讀內文的視窗開著，等它結束或把它關掉再試" in second.text
        assert len(urls) == 1
    finally:
        release.set()
        worker.join(10)
    assert first["response"].status_code == 303
    assert store.get_job("a:2").description == ""


def test_the_lock_is_released_after_a_failed_read(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    store.upsert_jobs([bare_job("a:1"), bare_job("a:2")])
    outcomes = [RuntimeError("boom"), PageContent(description=PAGE_TEXT)]

    def reader(url: str) -> PageContent:
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    client = reading_client(store, tmp_path, rec, reader)

    assert post_read(client, "a:1").status_code == 303
    assert post_read(client, "a:2").status_code == 303
    assert store.get_job("a:2").description == PAGE_TEXT


class Aborted(BaseException):
    """不是 Exception 的中斷（像 KeyboardInterrupt）：路由的 except 接不住，只剩 finally。"""


def test_the_lock_is_released_even_when_the_reader_is_aborted(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    store.upsert_jobs([bare_job("a:1"), bare_job("a:2")])
    outcomes: list[BaseException | PageContent] = [Aborted(), PageContent(description=PAGE_TEXT)]

    def reader(url: str) -> PageContent:
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    client = reading_client(store, tmp_path, rec, reader)

    with pytest.raises(Aborted):
        post_read(client, "a:1")
    second = post_read(client, "a:2")

    assert second.status_code == 303
    assert store.get_job("a:2").description == PAGE_TEXT


def test_content_saved_while_the_window_was_open_is_not_overwritten(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    job = bare_job()
    store.upsert_jobs([job])

    def reader(url: str) -> PageContent:
        store.upsert_jobs([job.model_copy(update={"description": "Pasted meanwhile"})])
        return PageContent(description=PAGE_TEXT)

    client = reading_client(store, tmp_path, rec, reader)

    assert post_read(client, job.id).status_code == 303
    assert store.get_job(job.id).description == "Pasted meanwhile"


@pytest.mark.parametrize("target", ["//evil.example.com", "https://evil.example.com", "jobs"])
def test_read_and_paste_only_go_back_to_this_site(
    store: Store, tmp_path: Path, rec: Recorder, target: str
) -> None:
    store.upsert_jobs([bare_job("a:1"), bare_job("a:2")])
    client = reading_client(store, tmp_path, rec, StubReader())

    assert location(post_read(client, "a:1", target)) == "/"
    assert location(post_content(client, "a:2", PAGE_TEXT, target)) == "/"


def test_pasted_content_is_stored_trimmed(store: Store, tmp_path: Path, rec: Recorder) -> None:
    store.upsert_jobs([bare_job()])
    client = reading_client(store, tmp_path, rec, StubReader())

    response = post_content(client, "greenhouse:acme:1", f"  {PAGE_TEXT}\n\n", "/jobs?level=all")

    assert location(response) == "/jobs?level=all"
    saved = store.get_job("greenhouse:acme:1")
    assert saved.description == PAGE_TEXT
    assert saved.content_status == "ok"
    assert saved.content_note == "自己貼的"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   \n\t ",
        "\N{ZERO WIDTH SPACE}",
        "\N{ZERO WIDTH SPACE}\N{ZERO WIDTH SPACE}\n\N{WORD JOINER}",
        "\N{ZERO WIDTH NO-BREAK SPACE}",
        "\N{NO-BREAK SPACE}\N{IDEOGRAPHIC SPACE}",
    ],
)
def test_pasted_content_with_nothing_visible_is_refused(
    store: Store, tmp_path: Path, rec: Recorder, text: str
) -> None:
    store.upsert_jobs([bare_job()])
    client = reading_client(store, tmp_path, rec, StubReader())

    response = client.post(
        "/jobs/content", data={"job_id": "greenhouse:acme:1", "text": text, "next": "/jobs"}
    )

    assert response.status_code == 400
    assert "內文是空的" in response.text
    assert store.get_job("greenhouse:acme:1").description == ""


def test_an_invisible_character_between_visible_ones_is_kept(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    store.upsert_jobs([bare_job()])
    client = reading_client(store, tmp_path, rec, StubReader())

    text = "a\N{ZERO WIDTH SPACE}b"

    assert post_content(client, "greenhouse:acme:1", text).status_code == 303
    assert store.get_job("greenhouse:acme:1").description == text


def test_pasted_content_has_a_size_limit(store: Store, tmp_path: Path, rec: Recorder) -> None:
    store.upsert_jobs([bare_job("a:1"), bare_job("a:2")])
    client = reading_client(store, tmp_path, rec, StubReader())

    allowed = post_content(client, "a:1", "x" * (TOO_LONG - 1))
    refused = client.post(
        "/jobs/content", data={"job_id": "a:2", "text": "x" * TOO_LONG, "next": "/jobs"}
    )

    assert allowed.status_code == 303
    assert len(store.get_job("a:1").description) == TOO_LONG - 1
    assert refused.status_code == 400
    assert "內文太長了，請只貼職缺說明的部分" in refused.text
    assert store.get_job("a:2").description == ""


def test_pasting_into_a_job_that_has_company_content_or_does_not_exist_is_refused(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    store.upsert_jobs([bare_job(description="Already here", content_status="ok")])
    client = reading_client(store, tmp_path, rec, StubReader())

    has_content = post_content(client, "greenhouse:acme:1", "New text")
    unknown = post_content(client, "nobody", "New text")

    assert has_content.status_code == 400
    assert "這則職缺已經有內文了" in has_content.text
    assert store.get_job("greenhouse:acme:1").description == "Already here"
    assert unknown.status_code == 404
    assert "找不到這則職缺" in unknown.text


@pytest.mark.parametrize("source", ["從頁面讀到", "自己貼的"])
def test_content_marked_as_read_or_pasted_can_be_replaced_by_a_paste(
    store: Store, tmp_path: Path, rec: Recorder, source: str
) -> None:
    store.upsert_jobs(
        [bare_job(description="Wrong posting", content_status="ok", content_note=source)]
    )
    client = reading_client(store, tmp_path, rec, StubReader())

    response = post_content(client, "greenhouse:acme:1", "  The right posting\n")

    assert response.status_code == 303
    saved = store.get_job("greenhouse:acme:1")
    assert (saved.description, saved.content_note) == ("The right posting", "自己貼的")


def test_content_from_the_company_system_cannot_be_replaced_by_a_paste(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    store.upsert_jobs([bare_job(description="From the ATS", content_status="", content_note="")])
    client = reading_client(store, tmp_path, rec, StubReader())

    response = post_content(client, "greenhouse:acme:1", "Something else")

    assert response.status_code == 400
    assert store.get_job("greenhouse:acme:1").description == "From the ATS"


def test_reading_never_opens_a_window_for_a_job_with_marked_content(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    job = bare_job(description="Wrong", content_status="ok", content_note="從頁面讀到")
    store.upsert_jobs([job])
    reader = StubReader()
    client = reading_client(store, tmp_path, rec, reader)

    assert post_read(client, job.id).status_code == 303
    assert reader.urls == []
    assert store.get_job(job.id).description == "Wrong"


def test_content_that_cannot_be_stored_is_refused_and_the_text_is_kept(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    store.upsert_jobs([bare_job()])
    client = reading_client(store, tmp_path, rec, StubReader())
    salary = "$" + "9" * 400 + " - $" + "9" * 400

    response = post_content(client, "greenhouse:acme:1", salary)

    assert response.status_code == 400
    assert "這段內文存不下來，請只貼職缺說明的文字" in response.text
    saved = store.get_job("greenhouse:acme:1")
    assert (saved.description, saved.content_status) == ("", "")
    assert re.search(r"<details[^>]*\bopen\b", response.text)
    kept = r'<textarea[^>]*name="text"[^>]*>\s*\$9{400} - \$9{400}\s*</textarea>'
    assert re.search(kept, response.text)


LONG_TEXT = " ".join(["Own the control software for our warehouse fleet."] * 5)


def read_then_paste(
    store: Store, tmp_path: Path, rec: Recorder, read_text: str, pasted: str
) -> Job:
    """先由瀏覽器讀進一段內文，再被她改貼成另一段；回傳改貼後存下來的職缺。"""
    store.upsert_jobs([bare_job()])
    reader = StubReader(PageContent(description=read_text))
    client = reading_client(store, tmp_path, rec, reader)
    assert post_read(client, "greenhouse:acme:1").status_code == 303
    assert store.get_job("greenhouse:acme:1").content_note == "從頁面讀到"
    assert post_content(client, "greenhouse:acme:1", pasted).status_code == 303
    saved = store.get_job("greenhouse:acme:1")
    assert saved is not None
    return saved


def test_pasting_over_read_content_redoes_the_sponsorship_and_clears_the_old_salary(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    old = f"We are unable to sponsor visas. {LONG_TEXT} Pay: $120,000 - $150,000."
    store.upsert_jobs([bare_job()])
    client = reading_client(store, tmp_path, rec, StubReader(PageContent(description=old)))
    post_read(client, "greenhouse:acme:1")
    before = store.get_job("greenhouse:acme:1")
    assert (before.sponsorship, before.salary_min, before.salary_max) == ("no", 120000, 150000)

    post_content(client, "greenhouse:acme:1", "We sponsor H-1B visas.")

    saved = store.get_job("greenhouse:acme:1")
    assert saved.sponsorship == "yes"
    assert (saved.salary_min, saved.salary_max, saved.salary_text) == (None, None, "")


def test_pasting_text_whose_salary_is_unusable_still_clears_the_old_salary(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    old = f"{LONG_TEXT} Pay: $120,000 - $150,000."

    saved = read_then_paste(store, tmp_path, rec, old, "Pay: $200,000 - $100,000.")

    assert (saved.salary_min, saved.salary_max, saved.salary_text) == (None, None, "")


def test_pasting_keeps_a_sponsorship_that_the_listing_gave(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    store.upsert_jobs(
        [
            bare_job(
                description="Plain text with nothing about visas",
                content_status="ok",
                content_note="從頁面讀到",
                sponsorship="no",
            )
        ]
    )
    client = reading_client(store, tmp_path, rec, StubReader())

    post_content(client, "greenhouse:acme:1", "We sponsor H-1B visas.")

    assert store.get_job("greenhouse:acme:1").sponsorship == "no"


@pytest.mark.parametrize(
    "outcome",
    [
        {"content_status": "ok", "description": "hello", "id": "other-id"},
        {"content_status": "no_data", "content_note": "x", "id": "other-id"},
        {"content_status": "no_data", "content_note": "x", "description": "hello"},
        {"content_status": "ok", "content_note": ""},
        {"content_status": "blocked", "content_note": "x"},
        {"content_status": "later", "content_note": "x"},
        {"content_status": "no_data"},
        {"content_note": "x"},
        {"content_status": "no_data", "content_note": 5},
        {"content_status": ["no_data"], "content_note": "x"},
        {},
        None,
        "no_data",
        ["no_data", "x"],
        5,
    ],
)
def test_a_reader_answer_of_the_wrong_shape_is_an_error_and_changes_nothing_else(
    store: Store, tmp_path: Path, rec: Recorder, outcome: object
) -> None:
    store.upsert_jobs([bare_job("a:1"), bare_job("a:2")])
    ids = {job.id for job in store.list_jobs()}
    client = reading_client(store, tmp_path, rec, lambda url: outcome)

    assert post_read(client, "a:1").status_code == 303

    assert {job.id for job in store.list_jobs()} == ids
    saved = store.get_job("a:1")
    assert (saved.description, saved.content_status) == ("", "error")
    assert saved.content_note == "頁面讀取失敗：回傳的形狀不對"
    assert store.get_job("a:2").content_status == ""


def test_a_row_without_content_offers_reading_and_pasting(client: TestClient, store: Store) -> None:
    store.upsert_jobs([bare_job()])

    html = client.get("/jobs").text

    assert "開頁面讀內文" in html
    assert 'action="/jobs/read"' in html
    assert "自己貼內文" in html
    assert 'action="/jobs/content"' in html
    assert hidden_values(html, "job_id") == ["greenhouse:acme:1", "greenhouse:acme:1"]
    assert re.search(r'<textarea[^>]*name="text"[^>]*aria-label="[^"]+"', html)
    assert "存內文" in html
    assert "針對這則改履歷" not in html
    assert "內文不對" not in html


def test_a_row_with_content_looks_as_before(client: TestClient, store: Store) -> None:
    store.upsert_jobs([bare_job(description=PAGE_TEXT, content_status="ok")])

    html = client.get("/jobs").text

    assert "針對這則改履歷" in html
    assert "開頁面讀內文" not in html
    assert "自己貼內文" not in html
    assert "內文不對" not in html
    assert "內文：" not in html


@pytest.mark.parametrize("source", ["從頁面讀到", "自己貼的"])
def test_a_row_with_read_or_pasted_content_says_where_it_came_from_and_can_be_corrected(
    client: TestClient, store: Store, source: str
) -> None:
    store.upsert_jobs([bare_job(description=PAGE_TEXT, content_status="ok", content_note=source)])

    html = client.get("/jobs").text

    assert f"內文：{source}" in html
    assert "內文不對？改貼" in html
    assert 'action="/jobs/content"' in html
    assert hidden_values(html, "job_id").count("greenhouse:acme:1") == 2  # 改履歷與改貼
    assert "針對這則改履歷" in html
    assert "開頁面讀內文" not in html


def test_a_row_without_a_link_can_only_be_pasted(client: TestClient, store: Store) -> None:
    store.upsert_jobs([bare_job(url="")])

    html = client.get("/jobs").text

    assert "開頁面讀內文" not in html
    assert "自己貼內文" in html


def test_the_waiting_hint_matches_how_long_the_default_reader_can_really_take(
    client: TestClient, store: Store
) -> None:
    store.upsert_jobs([bare_job()])
    default_wait = inspect.signature(pageread.read_page).parameters["timeout"].default
    worst_case = default_wait + pageread.HARD_GRACE + pageread.EXIT_WAIT

    html = client.get("/jobs").text

    assert default_wait == 180
    assert worst_case > 180  # 含硬上限的寬限，超過三分鐘了，提示就不能寫「最多三分鐘」
    assert worst_case <= 210
    assert "最多等三分鐘" not in html
    assert "最多等約三分半" in html


def test_the_forms_carry_the_current_list_path_and_query(client: TestClient, store: Store) -> None:
    store.upsert_jobs([bare_job()])

    html = client.get("/jobs?region=oc&level=all&junk=1").text

    assert next_values(html).count("/jobs?level=all&region=oc") == 2, next_values(html)


def hidden_values(html: str, name: str) -> list[str]:
    tags = re.findall(rf'<input[^>]*name="{name}"[^>]*>', html)
    return [unescape(re.search(r'value="([^"]*)"', tag)[1]) for tag in tags]


def next_values(html: str) -> list[str]:
    return hidden_values(html, "next")


OC_LIST = "/jobs?region=oc&page=2"
OC_TITLES = re.compile(r"Engineer \d\d")


def oc_jobs(store: Store, count: int = 25) -> None:
    """橘郡的職缺（沒有內文）：每頁 20 則，所以 region=oc 會有第 2 頁。"""
    store.upsert_jobs(
        [
            bare_job(f"oc:{n:02d}", title=f"Engineer {n:02d}", location="Irvine, CA")
            for n in range(count)
        ]
    )


def test_the_forms_keep_the_filters_and_the_page_number(client: TestClient, store: Store) -> None:
    oc_jobs(store)

    html = client.get("/jobs?region=oc&level=all&page=2").text

    values = next_values(html)
    assert len(values) == 10  # 第 2 頁 5 則，每則兩個表單
    assert set(values) == {"/jobs?level=all&region=oc&page=2"}


def test_refusals_redraw_the_list_the_user_was_on(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    oc_jobs(store)
    entered, release = threading.Event(), threading.Event()

    def slow(url: str) -> PageContent:
        entered.set()
        release.wait(10)
        return PageContent(description=PAGE_TEXT)

    client = reading_client(store, tmp_path, rec, slow)
    expected = client.get(OC_LIST)
    worker = threading.Thread(target=lambda: post_read(client, "oc:00"))
    worker.start()
    try:
        assert entered.wait(5), "第一個 reader 沒有被叫到"
        busy = post_read(client, "oc:21", OC_LIST)
    finally:
        release.set()
        worker.join(10)
    empty = post_content(client, "oc:21", " ", OC_LIST)
    for failed, status in ((busy, 409), (empty, 400)):
        assert failed.status_code == status
        assert OC_TITLES.findall(failed.text) == OC_TITLES.findall(expected.text)
        assert set(next_values(failed.text)) == {OC_LIST}


@pytest.mark.parametrize(
    "target",
    [
        "/jobs/read",
        "/jobs/read?region=oc&page=2",
        "//evil.example.com/jobs",
        "//evil.example.com/jobs?region=oc&page=2",
        "https://evil.example.com/jobs?region=oc&page=2",
        "/jobsx?region=oc&page=2",
        "/applications?region=oc&page=2",
    ],
)
def test_refusals_only_go_back_to_a_list_page(
    store: Store, tmp_path: Path, rec: Recorder, target: str
) -> None:
    oc_jobs(store)
    client = reading_client(store, tmp_path, rec, StubReader())
    plain = client.get("/jobs")

    failed = post_content(client, "oc:21", " ", target)

    assert failed.status_code == 400
    assert OC_TITLES.findall(failed.text) == OC_TITLES.findall(plain.text)
    assert set(next_values(failed.text)) == {"/jobs"}


def test_an_unknown_job_redraws_the_list_the_user_was_on(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    oc_jobs(store)
    client = reading_client(store, tmp_path, rec, StubReader())

    failed = post_read(client, "nobody", OC_LIST)

    assert failed.status_code == 404
    assert set(next_values(failed.text)) == {OC_LIST}


HOSTILE_IDS = [
    "lever:acme:1/../fetch?",
    "a/../manual?",
    "x#y",
    "a b",
    "%2e%2e/%2e%2e",
    '"><script>',
    "a\\b",
]
FIXED_ACTIONS = {
    "/jobs",
    "/jobs/fetch",
    "/jobs/refresh",
    "/jobs/manual",
    "/jobs/read",
    "/jobs/content",
    "/applications",
}


def test_form_actions_never_contain_a_job_id_and_the_hidden_field_names_the_right_job(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    urls = {job_id: f"https://example.com/j/{n}" for n, job_id in enumerate(HOSTILE_IDS)}
    store.upsert_jobs([bare_job(job_id, url=url) for job_id, url in urls.items()])
    marked = bare_job("m/../fetch?", description=PAGE_TEXT, content_status="ok")
    store.upsert_jobs([marked.model_copy(update={"content_note": "從頁面讀到"})])
    reader = StubReader()
    client = reading_client(store, tmp_path, rec, reader)

    html = client.get("/jobs").text

    found = re.findall(r'<form[^>]*\baction="([^"]*)"', html)
    actions = {urlsplit(urljoin("http://127.0.0.1/jobs", unescape(action))) for action in found}
    assert {a.netloc for a in actions} == {"127.0.0.1"}
    landed = {(a.path, a.query, a.fragment) for a in actions}  # 查詢字串與錨點也不能是 id 帶來的
    assert landed <= {(path, "", "") for path in FIXED_ACTIONS}, sorted(landed)
    sent = hidden_values(html, "job_id")
    assert set(HOSTILE_IDS) <= set(sent)
    for job_id in HOSTILE_IDS:
        assert post_read(client, job_id).status_code == 303
        assert store.get_job(job_id).description == PAGE_TEXT
    assert reader.urls == [urls[job_id] for job_id in HOSTILE_IDS]


def test_the_content_note_is_shown_next_to_the_status_and_escaped(
    client: TestClient, store: Store
) -> None:
    note = "<script>alert(1)</script>"
    store.upsert_jobs([bare_job(content_status="no_data", content_note=note)])

    html = client.get("/jobs").text

    assert "讀不到內文" in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert note not in html


# ---- 一次一個大步驟 ----


def nav_links(html: str) -> dict[str, str]:
    """區塊底下的「上一步」「下一步」連結：文字 -> href。"""
    found = re.findall(r'<a [^>]*href="([^"]+)"[^>]*>(上一步|下一步)</a>', html)
    return {label: unescape(href) for href, label in found}


def test_step_query_shows_only_the_chosen_section(client: TestClient, store: Store) -> None:
    app_id = rendered_application(client, store)
    for step, section in {"3": "edits", "4": "pdf", "5": "fill"}.items():
        html = client.get(f"/applications/{app_id}?step={step}").text
        assert sections_of(html) == {section}
        assert "Acme：Engineer" in html


def test_invalid_step_falls_back_to_the_default_step(client: TestClient, store: Store) -> None:
    app_id = make_application(client, store)
    for value in ("9", "abc", "", "0", "-3"):
        page = client.get(f"/applications/{app_id}", params={"step": value})
        assert page.status_code == 200
        assert sections_of(page.text) == {"edits"}
    assert sections_of(client.get(f"/applications/{app_id}?step=5").text) == {"fill"}

    client.post(f"/applications/{app_id}/accept-clean")
    assert sections_of(client.get(f"/applications/{app_id}").text) == {"pdf"}
    assert sections_of(client.get(f"/applications/{app_id}?step=x").text) == {"pdf"}

    client.post(f"/applications/{app_id}/render")
    assert sections_of(client.get(f"/applications/{app_id}").text) == {"fill"}
    for value in ("9", "abc"):
        page = client.get(f"/applications/{app_id}", params={"step": value})
        assert page.status_code == 200
        assert sections_of(page.text) == {"fill"}
    assert sections_of(client.get(f"/applications/{app_id}?step=3").text) == {"edits"}


def test_step_bar_links_and_current_follow_the_chosen_step(
    client: TestClient, store: Store
) -> None:
    app_id = rendered_application(client, store)
    for step in (3, 4, 5):
        html = client.get(f"/applications/{app_id}?step={step}").text
        for number in (3, 4, 5):
            assert f'href="/applications/{app_id}?step={number}"' in html
        current = re.findall(r'<li class="current[^"]*">\s*<a href="([^"]*)">', html)
        assert current == [f"/applications/{app_id}?step={step}"]
    assert "#edits" not in html and "#fill" not in html


def test_each_big_step_links_to_its_neighbours(client: TestClient, store: Store) -> None:
    app_id = rendered_application(client, store)
    base = f"/applications/{app_id}"
    assert nav_links(client.get(f"{base}?step=3").text) == {"下一步": f"{base}?step=4"}
    assert nav_links(client.get(f"{base}?step=4").text) == {
        "上一步": f"{base}?step=3",
        "下一步": f"{base}?step=5",
    }
    assert nav_links(client.get(f"{base}?step=5").text) == {"上一步": f"{base}?step=4"}


def location(response) -> str:
    assert response.status_code == 303
    return response.headers["location"]


def test_actions_redirect_to_the_step_they_belong_to(
    client: TestClient, store: Store, rec: Recorder
) -> None:
    app_id = make_application(client, store)
    base = f"/applications/{app_id}"

    def post(path: str, **data: str):
        return client.post(base + path, data=data, follow_redirects=False)

    assert location(post("/edits/e1", status="accepted")) == f"{base}?step=3#edit-e1"
    assert location(post("/edits/e1", status="rejected")) == f"{base}?step=3#edit-e1"
    assert location(post("/edits/e1", status="pending")) == f"{base}?step=3#edit-e1"
    assert location(post("/accept-clean")) == f"{base}?step=3"
    assert location(post("/render")) == f"{base}?step=4"
    assert location(post("/fill", url="https://example.com")) == f"{base}?step=5"
    assert location(post("/submitted", done="1")) == f"{base}?step=5"
    assert location(post("/submitted", done="0")) == f"{base}?step=5"


def test_profile_form_returns_to_step_five(client: TestClient, store: Store) -> None:
    app_id = rendered_application(client, store)
    html = client.get(f"/applications/{app_id}?step=5").text
    target = re.search(r'<input type="hidden" name="next" value="([^"]*)"', html)
    assert target and unescape(target[1]) == f"/applications/{app_id}?step=5"
    saved = client.post(
        "/profile", data={"first_name": "Jane", "next": unescape(target[1])}, follow_redirects=False
    )
    assert location(saved) == f"/applications/{app_id}?step=5"


def test_errors_show_the_step_where_they_happened(
    client: TestClient, store: Store, rec: Recorder
) -> None:
    app_id = make_application(client, store)
    refused = client.post(f"/applications/{app_id}/render")
    assert refused.status_code == 400
    assert sections_of(refused.text) == {"pdf"}
    bad_status = client.post(f"/applications/{app_id}/edits/e1", data={"status": "maybe"})
    assert bad_status.status_code == 400
    assert sections_of(bad_status.text) == {"edits"}

    no_pdf = client.post(f"/applications/{app_id}/fill", data={"url": "https://example.com"})
    assert no_pdf.status_code == 400
    assert sections_of(no_pdf.text) == {"fill"}
    early = client.post(f"/applications/{app_id}/submitted", data={"done": "1"})
    assert early.status_code == 400
    assert sections_of(early.text) == {"fill"}

    client.post(f"/applications/{app_id}/accept-clean")
    client.post(f"/applications/{app_id}/render")
    rec.fill_error = ValueError("只接受 http 或 https 網址：ftp://x")
    failed = client.post(f"/applications/{app_id}/fill", data={"url": "ftp://x"})
    assert sections_of(failed.text) == {"fill"}
    default = client.post(f"/applications/{app_id}/edits/e1", data={"status": "maybe"})
    assert sections_of(default.text) == {"fill"}


# ---- 步驟四的小 checkpoint ----


def test_render_is_refused_while_edits_are_undecided(
    client: TestClient, store: Store, rec: Recorder
) -> None:
    app_id = make_application(client, store)
    refused = client.post(f"/applications/{app_id}/render")
    assert refused.status_code == 400
    assert "還有待確認的修改，請先在步驟三決定。" in refused.text
    assert rec.renders == 0
    assert store.get_application(app_id).pdf_path is None

    page = client.get(f"/applications/{app_id}?step=4").text
    assert re.search(r"<button[^>]*\bdisabled\b[^>]*>\s*產生 PDF\s*</button>", page)
    assert "先決定每一條修改" in page

    client.post(f"/applications/{app_id}/accept-clean")
    ready = client.get(f"/applications/{app_id}?step=4").text
    assert not re.search(r"<button[^>]*\bdisabled\b", ready)
    assert "先決定每一條修改" not in ready
    assert client.post(f"/applications/{app_id}/render").status_code == 200
    assert rec.renders == 1


def test_step_four_checks_before_and_after_rendering(
    client: TestClient, store: Store, rec: Recorder
) -> None:
    rec.pdf_pages = 1
    app_id = make_application(client, store)
    base = f"/applications/{app_id}"
    fresh = client.get(f"{base}?step=4").text
    assert checks_of(fresh) == {
        "decided": "current",
        "applied": "todo",
        "rendered": "todo",
        "pages": "todo",
        "preview": "todo",
    }
    assert "還有 2 條待確認" in check_text(fresh, "decided")
    assert f'href="{base}?step=3"' in re.search(r'<li data-check="decided".*?</li>', fresh, re.S)[0]
    assert "完成 0／5" in fresh

    client.post(f"{base}/edits/e1", data={"status": "accepted"})
    client.post(f"{base}/edits/e3", data={"status": "rejected"})
    decided = client.get(f"{base}?step=4").text
    assert checks_of(decided)["decided"] == "done"
    assert checks_of(decided)["applied"] == "current"
    assert check_text(decided, "decided").endswith("已接受 1 條、已拒絕 1 條、不能接受 1 條")
    assert "完成 1／5" in decided

    client.post(f"{base}/render")
    done = client.get(f"{base}?step=4").text
    assert set(checks_of(done).values()) == {"done"}
    assert list(checks_of(done)) == ["decided", "applied", "rendered", "pages", "preview"]
    assert check_text(done, "applied").endswith("套用了 1 條修改")
    assert "完成 5／5" in done
    assert store.get_application(app_id).pdf_pages == 1


def test_step_four_shows_preview_and_download_only_with_a_pdf(
    client: TestClient, store: Store
) -> None:
    app_id = decided_application(client, store)
    before = client.get(f"/applications/{app_id}?step=4").text
    assert "<iframe" not in before
    assert "下載 PDF" not in before

    client.post(f"/applications/{app_id}/render")
    after = client.get(f"/applications/{app_id}?step=4").text
    assert f'src="/applications/{app_id}/resume.pdf"' in after
    link = re.search(r"<a [^>]*>下載 PDF</a>", after)
    assert link and f'href="/applications/{app_id}/resume.pdf"' in link[0]
    assert "download" in link[0]
    assert "重新產生 PDF" in after


@pytest.mark.parametrize(
    ("source", "output", "state", "detail"),
    [
        (1, 2, "warn", "產出 2 頁，公版只有 1 頁。可以回步驟三少接受幾條修改，再重新產生。"),
        (1, 1, "done", "產出 1 頁，和公版一樣"),
        (2, 1, "done", "產出 1 頁，公版 2 頁"),
        ("none", 2, "done", "產出 2 頁"),
        ("broken", 2, "done", "產出 2 頁"),
    ],
)
def test_page_count_check_compares_with_the_source_pdf(
    client: TestClient,
    store: Store,
    tmp_path: Path,
    rec: Recorder,
    source: int | str,
    output: int,
    state: str,
    detail: str,
) -> None:
    if source != "none":
        put_source_pdf(store, tmp_path, None if source == "broken" else int(source))
    rec.pdf_pages = output
    app_id = rendered_application(client, store)
    html = client.get(f"/applications/{app_id}?step=4").text
    assert checks_of(html)["pages"] == state
    assert check_text(html, "pages").endswith(detail)
    assert store.get_application(app_id).pdf_pages == output


def test_unreadable_output_pdf_does_not_break_rendering(
    client: TestClient, store: Store, rec: Recorder
) -> None:
    app_id = decided_application(client, store)
    response = client.post(f"/applications/{app_id}/render", follow_redirects=False)
    assert response.status_code == 303
    item = store.get_application(app_id)
    assert (item.status, item.pdf_pages) == ("rendered", None)
    assert item.pdf_path is not None
    html = client.get(f"/applications/{app_id}?step=4").text
    assert checks_of(html)["pages"] == "warn"
    assert check_text(html, "pages").endswith("讀不出頁數，請自己打開預覽確認。")
    assert checks_of(html)["rendered"] == "done"


# ---- 步驟五的小 checkpoint ----


def fill_report(file: bool = True, released: bool = False) -> FillReport:
    filled = [FillAction(selector="#a", kind="text", value="Jane", label="First name")]
    if file:
        filled.append(FillAction(selector="#cv", kind="file", value="resume.pdf", label="Resume"))
    return FillReport(filled=filled, skipped=["Cover letter"], released=released)


def save_profile(client: TestClient, **fields: str) -> None:
    client.post("/profile", data=fields)


def step5(client: TestClient, app_id: str) -> str:
    return client.get(f"/applications/{app_id}?step=5").text


def test_profile_check_lists_what_is_missing(client: TestClient, store: Store) -> None:
    app_id = rendered_application(client, store)
    html = step5(client, app_id)
    assert checks_of(html) == {
        "profile": "current",
        "opened": "todo",
        "resume": "todo",
        "released": "todo",
        "submitted": "todo",
    }
    assert check_text(html, "profile").endswith("還缺：名、姓、Email")
    assert "完成 0／5" in html

    save_profile(client, first_name="Jane", email="j@example.com")
    partial = step5(client, app_id)
    assert checks_of(partial)["profile"] == "current"
    assert check_text(partial, "profile").endswith("還缺：姓")

    save_profile(client, first_name="Jane", last_name="Doe", email="j@example.com")
    full = step5(client, app_id)
    assert checks_of(full)["profile"] == "done"
    assert "還缺" not in full
    assert checks_of(full)["opened"] == "current"
    assert "完成 1／5" in full


def test_filled_but_not_released_waits_at_the_release_check(
    client: TestClient, store: Store, rec: Recorder
) -> None:
    app_id = rendered_application(client, store)
    save_profile(client, first_name="Jane", last_name="Doe", email="j@example.com")
    rec.report = fill_report(file=True, released=False)
    client.post(f"/applications/{app_id}/fill", data={"url": "https://example.com"})
    html = step5(client, app_id)
    assert checks_of(html) == {
        "profile": "done",
        "opened": "done",
        "resume": "done",
        "released": "current",
        "submitted": "todo",
    }
    assert check_text(html, "opened").endswith("填了 2 個欄位，跳過 1 個")
    assert check_text(html, "released").endswith("這次沒有解除保護，沒有送出任何東西。")
    assert "完成 3／5" in html


def test_released_check_is_done_only_when_the_user_released(
    client: TestClient, store: Store, rec: Recorder
) -> None:
    app_id = rendered_application(client, store)
    save_profile(client, first_name="Jane", last_name="Doe", email="j@example.com")
    rec.report = fill_report(released=True)
    client.post(f"/applications/{app_id}/fill", data={"url": "https://example.com"})
    html = step5(client, app_id)
    assert checks_of(html)["released"] == "done"
    assert checks_of(html)["submitted"] == "current"
    assert "這次沒有解除保護" not in html


def test_missing_resume_attachment_is_a_warning(
    client: TestClient, store: Store, rec: Recorder
) -> None:
    app_id = rendered_application(client, store)
    rec.report = fill_report(file=False)
    client.post(f"/applications/{app_id}/fill", data={"url": "https://example.com"})
    html = step5(client, app_id)
    assert checks_of(html)["resume"] == "warn"
    assert check_text(html, "resume").endswith("沒有附上履歷檔，請在視窗裡自己選一次。")
    assert "!" in check_text(html, "resume")
    assert checks_of(html)["opened"] == "done"
    assert "完成 2／5" in html


def test_submitted_check_shows_when_the_user_marked_it(client: TestClient, store: Store) -> None:
    app_id = rendered_application(client, store)
    item = store.get_application(app_id)
    store.save_application(
        item.model_copy(update={"status": "submitted", "submitted_at": "2026-12-09T10:30:00"})
    )
    html = step5(client, app_id)
    assert checks_of(html)["submitted"] == "done"
    assert check_text(html, "submitted").endswith("已在 2026-12-09 10:30:00 標記投遞")
    assert "✓" in check_text(html, "submitted")
    assert "取消已投遞的標記" in html
    assert "我已經送出，標記為已投遞" not in html


def test_step_five_keeps_the_forms_and_explains_what_the_mark_means(
    client: TestClient, store: Store
) -> None:
    app_id = decided_application(client, store)
    html = step5(client, app_id)
    assert "先完成步驟四產生 PDF" in html
    assert re.search(r"<button[^>]*\bdisabled\b[^>]*>\s*我已經送出，標記為已投遞", html)
    assert "工具不會替你送出，也看不到你有沒有送出；這個標記只是你自己的紀錄。" in html
    assert "你的基本資料" in html and "申請頁網址" in html

    client.post(f"/applications/{app_id}/render")
    ready = step5(client, app_id)
    assert "先完成步驟四產生 PDF" not in ready
    assert not re.search(r"<button[^>]*\bdisabled\b", ready)
    assert "我已經送出，標記為已投遞" in ready
    assert "重新啟動後不會保留" not in ready


def test_fill_result_is_saved_with_the_application(
    client: TestClient, store: Store, tmp_path: Path, rec: Recorder
) -> None:
    app_id = rendered_application(client, store)
    rec.report = fill_report()
    client.post(f"/applications/{app_id}/fill", data={"url": "https://example.com"})
    item = store.get_application(app_id)
    assert item.status == "filled"
    assert item.fill_report == rec.report.model_dump()

    restarted = make_client(store, tmp_path, Recorder())
    html = step5(restarted, app_id)
    assert "填了 2 個欄位" in html
    assert "Cover letter" in html
    assert checks_of(html)["opened"] == "done"


def test_filling_again_does_not_undo_the_submitted_mark(
    client: TestClient, store: Store, rec: Recorder
) -> None:
    app_id = rendered_application(client, store)
    client.post(f"/applications/{app_id}/submitted", data={"done": "1"})
    rec.report = fill_report()
    client.post(f"/applications/{app_id}/fill", data={"url": "https://example.com"})
    item = store.get_application(app_id)
    assert item.status == "submitted"
    assert item.submitted_at is not None
    assert item.fill_report is not None


def test_changing_edits_clears_the_fill_result_and_page_count(
    client: TestClient, store: Store, rec: Recorder
) -> None:
    rec.pdf_pages = 1
    app_id = rendered_application(client, store)
    rec.report = fill_report()
    client.post(f"/applications/{app_id}/fill", data={"url": "https://example.com"})
    before = store.get_application(app_id)
    assert before.fill_report is not None and before.pdf_pages == 1

    client.post(f"/applications/{app_id}/edits/e1", data={"status": "rejected"})
    item = store.get_application(app_id)
    assert item.fill_report is None
    assert item.pdf_pages is None
    assert item.pdf_path is None
    assert item.status == "tailored"


def test_changing_edits_keeps_the_submitted_mark(
    client: TestClient, store: Store, rec: Recorder
) -> None:
    rec.pdf_pages = 1
    app_id = rendered_application(client, store)
    rec.report = fill_report()
    client.post(f"/applications/{app_id}/fill", data={"url": "https://example.com"})
    client.post(f"/applications/{app_id}/submitted", data={"done": "1"})
    marked = store.get_application(app_id).submitted_at
    assert marked is not None

    client.post(f"/applications/{app_id}/edits/e1", data={"status": "rejected"})
    item = store.get_application(app_id)
    assert item.submitted_at == marked
    assert item.status == "submitted"
    assert (item.pdf_path, item.pdf_pages, item.fill_report) == (None, None, None)

    client.post(f"/applications/{app_id}/render")
    again = store.get_application(app_id)
    assert again.status == "submitted"
    assert again.pdf_pages == 1


# ---- 標記已投遞 ----


def test_mark_submitted_records_the_time_and_status(client: TestClient, store: Store) -> None:
    app_id = rendered_application(client, store)
    response = client.post(
        f"/applications/{app_id}/submitted", data={"done": "1"}, follow_redirects=False
    )
    assert location(response) == f"/applications/{app_id}?step=5"
    item = store.get_application(app_id)
    assert item.status == "submitted"
    assert item.submitted_at is not None
    assert datetime.fromisoformat(item.submitted_at).isoformat(timespec="seconds") == (
        item.submitted_at
    )


def test_mark_submitted_needs_a_pdf(client: TestClient, store: Store) -> None:
    app_id = make_application(client, store)
    response = client.post(f"/applications/{app_id}/submitted", data={"done": "1"})
    assert response.status_code == 400
    assert "請先產生 PDF，再標記已投遞。" in response.text
    item = store.get_application(app_id)
    assert item.submitted_at is None
    assert item.status == "tailored"


def test_submitting_an_unknown_application_is_404(client: TestClient) -> None:
    missing = client.post("/applications/nope/submitted", data={"done": "1"})
    assert missing.status_code == 404


def test_submitted_form_rejects_unknown_values(client: TestClient, store: Store) -> None:
    app_id = rendered_application(client, store)
    for value in ("2", "yes", ""):
        response = client.post(f"/applications/{app_id}/submitted", data={"done": value})
        assert response.status_code == 400
        assert store.get_application(app_id).submitted_at is None


def test_cancelling_the_mark_goes_back_to_the_right_status(
    client: TestClient, store: Store, rec: Recorder
) -> None:
    app_id = rendered_application(client, store)
    base = f"/applications/{app_id}"

    client.post(f"{base}/submitted", data={"done": "1"})
    client.post(f"{base}/submitted", data={"done": "0"})
    item = store.get_application(app_id)
    assert (item.status, item.submitted_at) == ("rendered", None)

    rec.report = fill_report()
    client.post(f"{base}/fill", data={"url": "https://example.com"})
    client.post(f"{base}/submitted", data={"done": "1"})
    client.post(f"{base}/submitted", data={"done": "0"})
    item = store.get_application(app_id)
    assert (item.status, item.submitted_at) == ("filled", None)

    client.post(f"{base}/submitted", data={"done": "1"})
    client.post(f"{base}/edits/e1", data={"status": "rejected"})
    client.post(f"{base}/submitted", data={"done": "0"})
    item = store.get_application(app_id)
    assert (item.status, item.submitted_at) == ("tailored", None)


def test_home_lists_submitted_applications_with_the_date(client: TestClient, store: Store) -> None:
    app_id = rendered_application(client, store)
    item = store.get_application(app_id)
    store.save_application(
        item.model_copy(update={"status": "submitted", "submitted_at": "2026-12-09T10:30:00"})
    )
    assert "已投遞（2026-12-09）" in client.get("/").text
    assert "PDF 已產生" not in client.get("/").text
    bar = step5(client, app_id)
    assert "<b>✓</b> 填申請表" in bar


def test_step_bar_marks_step_five_done_once_filled(
    client: TestClient, store: Store, rec: Recorder
) -> None:
    app_id = rendered_application(client, store)
    assert "<b>✓</b> 填申請表" not in step5(client, app_id)
    client.post(f"/applications/{app_id}/fill", data={"url": "https://example.com"})
    assert "<b>✓</b> 填申請表" in step5(client, app_id)


def test_fill_result_text_from_the_site_is_escaped(
    client: TestClient, store: Store, rec: Recorder
) -> None:
    app_id = rendered_application(client, store)
    rec.report = FillReport(
        filled=[
            FillAction(selector="#a", kind="text", value="x", label="<script>alert(3)</script>")
        ],
        skipped=["<i>skipped</i>"],
        blocked_requests=["POST <b>https://evil.example</b>"],
    )
    html = client.post(f"/applications/{app_id}/fill", data={"url": "https://example.com"}).text
    assert "<script>alert(3)" not in html
    assert "&lt;script&gt;alert(3)" in html
    assert "<i>skipped" not in html and "&lt;i&gt;skipped" in html
    assert "<b>https://evil" not in html and "&lt;b&gt;https://evil" in html


def test_application_model_round_trips_through_the_store(store: Store) -> None:
    item = Application(
        id="a1",
        job_id="j1",
        status="submitted",
        pdf_pages=2,
        fill_report=FillReport(released=True).model_dump(),
        submitted_at="2026-12-09T10:30:00",
        created_at="2026-12-09T00:00:00",
    )
    store.save_application(item)
    assert store.get_application("a1") == item


# ---- 跑一輪 ----

RUN_OUTLINE = ResumeOutline(skills=["Python", "React"], target_roles=["Engineer"])


def run_job(job_id: str, title: str, description: str, **overrides: object) -> Job:
    fields: dict[str, object] = {
        "id": job_id,
        "source": "greenhouse",
        "company": "Acme",
        "title": title,
        "location": "San Francisco, CA",
        "url": f"https://example.com/{job_id}",
        "description": description,
    }
    return Job.model_validate(fields | overrides)


FITS = "We build with React and Python."
RUN_JOBS = [
    run_job("fit1", "Backend Engineer", FITS),
    run_job("fit2", "Platform Engineer", FITS),
    run_job("miss1", "Field Engineer", "Repair cooling equipment."),
    run_job("miss2", "Support Engineer", "Answer phone calls."),
    run_job("miss3", "Sales Engineer", "Visit customers."),
]


def run_fetcher(source: str, board: str) -> list[Job]:
    """只讓 baseten 有職缺，數字才好算。"""
    return list(RUN_JOBS) if board == "baseten" else []


def inline(task: Callable[[], None]) -> None:
    task()


def ready_store(store: Store) -> Store:
    store.save_resume(RESUME)
    store.save_outline(RUN_OUTLINE)
    return store


def run_client(store: Store, tmp_path: Path, rec: Recorder, **options) -> TestClient:
    baseten = Company(source="ashby", board="baseten", name="Baseten")
    options = {"fetcher": run_fetcher, "spawn": inline, "seed": [baseten]} | options
    return make_client(ready_store(store), tmp_path, rec, **options)


def blocked_block(html: str) -> str:
    found = re.search(r'<details id="blocked">(.*?)</details>', html, re.S)
    assert found, "結果頁沒有「看被擋掉的」"
    return found[1]


def test_home_offers_the_run_button_only_with_resume_and_outline(
    client: TestClient, store: Store
) -> None:
    assert "找適合我的職缺" not in client.get("/").text
    store.save_resume(RESUME)
    assert "找適合我的職缺" not in client.get("/").text

    store.save_outline(RUN_OUTLINE)
    home = client.get("/").text
    assert re.search(r'<form method="post" action="/run">\s*<button[^>]*>找適合我的職缺', home)
    assert "看上一輪的結果" not in home


def test_run_shows_passed_jobs_blocked_jobs_and_review_links(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = run_client(store, tmp_path, rec)

    page = client.post("/run")

    assert page.status_code == 200
    assert str(page.url).endswith("/run")
    stats = dict(
        re.findall(
            r'data-stat="(\w+)".*?<div class="stat-value[^"]*">\s*(\d+)\s*</div>',
            page.text,
            re.S,
        )
    )
    assert 'id="run-done"' in page.text
    assert stats == {"fetched": "5", "candidates": "5", "shortlisted": "5", "passed": "2"}
    assert "通過的職缺（2 則）" in page.text
    apps = {a.job_id: a.id for a in store.list_applications()}
    assert set(apps) == {"fit1", "fit2"}
    for job_id in apps:
        assert f'href="/applications/{apps[job_id]}"' in page.text
    assert page.text.count("審查修改") == 2
    assert "技能 4・資歷 4・領域 3" in page.text
    assert "示範：職缺文字提到履歷的 2 項技能。" in page.text
    assert "不會自動接受任何修改" in page.text

    blocked = blocked_block(page.text)
    matches = store.list_matches()
    not_passed = [m for m in matches if not m.passed]
    assert len(not_passed) == 3
    assert "看被擋掉的（3 則）" in blocked
    assert blocked.count('name="job_id"') == 3
    assert blocked.count("針對這則改履歷") == 3
    for title in ("Field Engineer", "Support Engineer", "Sales Engineer"):
        assert title in blocked
    assert "示範：職缺文字沒有提到履歷的任何技能。" in blocked
    assert '<a href="/jobs">職缺清單</a>' in page.text


def test_blocked_job_can_be_tailored_by_hand(store: Store, tmp_path: Path, rec: Recorder) -> None:
    client = run_client(store, tmp_path, rec)
    client.post("/run")

    created = client.post("/applications", data={"job_id": "miss1"})

    assert created.status_code == 200
    assert {a.job_id for a in store.list_applications()} == {"fit1", "fit2", "miss1"}


def test_passed_job_with_an_application_links_to_review_and_one_without_gets_a_button(
    client: TestClient, store: Store
) -> None:
    store.upsert_jobs(RUN_JOBS[:2])
    store.save_matches(
        [
            MatchScore(job_id=job_id, skills=4, level=4, domain=3, passed=True)
            for job_id in ("fit1", "fit2")
        ]
    )
    store.save_application(
        Application(id="a1", job_id="fit1", status="tailored", created_at="2026-12-09T10:00:00")
    )
    pipeline.save_state(store, RunState(status="done", passed=2))

    page = client.get("/run").text

    assert 'href="/applications/a1"' in page
    assert page.count("審查修改") == 1
    assert 'name="job_id" value="fit2"' in page
    assert 'name="job_id" value="fit1"' not in page


def test_a_run_never_accepts_edits_or_renders_a_pdf(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = run_client(store, tmp_path, rec)
    client.post("/run")

    applications = store.list_applications()
    edits = [edit for item in applications for edit in item.edits]
    assert len(applications) == 2
    assert {edit.status for edit in edits} == {"pending"}
    assert {item.pdf_path for item in applications} == {None}
    assert rec.renders == 0
    assert rec.filled == []


def test_run_uses_the_screening_model_for_scoring_and_the_writing_model_for_proposals(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    writer, screener = demo_llm(), demo_llm()
    client = run_client(store, tmp_path, rec, llm=writer, screen_llm=screener)

    client.post("/run")

    assert {call[2] for call in screener.calls} == {RatingBatch}
    assert {call[2] for call in writer.calls} == {Proposal}


def test_screen_model_defaults_to_the_main_model(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    llm = demo_llm()
    client = run_client(store, tmp_path, rec, llm=llm)

    client.post("/run")

    assert RatingBatch in {call[2] for call in llm.calls}


def test_run_without_resume_or_outline_goes_back_to_the_resume_page(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    spawned: list[object] = []
    client = make_client(store, tmp_path, rec, spawn=spawned.append)

    nothing = client.post("/run")
    store.save_resume(RESUME)
    no_outline = client.post("/run")

    for refused in (nothing, no_outline):
        assert refused.status_code == 400
        assert "請先上傳並儲存公版履歷" in refused.text
        assert "步驟一：公版履歷" in refused.text
    assert spawned == []
    assert pipeline.load_state(store).status == "idle"


def test_background_crash_leaves_a_failed_state_with_the_message(
    store: Store, tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*args, **kwargs):
        raise RuntimeError("boom")

    def thread_dies_quietly(task: Callable[[], None]) -> None:
        with contextlib.suppress(Exception):  # 真的執行緒出錯只會自己結束，不會通知請求
            task()

    monkeypatch.setattr(pipeline, "run_once", explode)
    client = run_client(store, tmp_path, rec, spawn=thread_dies_quietly)

    page = client.post("/run")

    assert pipeline.load_state(store).status == "failed"
    assert "執行中發生錯誤：boom" in page.text
    assert "再試一次" in page.text
    assert '<meta http-equiv="refresh"' not in page.text


def test_second_run_is_not_started_while_one_is_running(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    spawned: list[object] = []
    client = run_client(store, tmp_path, rec, spawn=spawned.append)
    pipeline.save_state(store, RunState(status="running", stage="正在打分（共 4 則）"))

    response = client.post("/run", follow_redirects=False)

    assert (response.status_code, response.headers["location"]) == (303, "/run")
    assert spawned == []


def test_run_starts_in_the_background_and_the_page_refreshes_itself(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    spawned: list[Callable[[], None]] = []
    client = run_client(store, tmp_path, rec, spawn=spawned.append)

    response = client.post("/run", follow_redirects=False)
    waiting = client.get("/run").text

    assert (response.status_code, response.headers["location"]) == (303, "/run")
    assert len(spawned) == 1
    assert pipeline.load_state(store).status == "running"
    assert '<meta http-equiv="refresh" content="2">' in waiting
    assert "script" not in waiting.split("<main>")[1]

    spawned[0]()
    finished = client.get("/run").text
    assert pipeline.load_state(store).status == "done"
    assert '<meta http-equiv="refresh"' not in finished
    assert "通過的職缺" in finished


def test_running_page_shows_the_stage_and_the_numbers_known_so_far(
    client: TestClient, store: Store
) -> None:
    state = RunState(status="running", stage="正在打分（共 4 則）", fetched=12, candidates=9)
    pipeline.save_state(store, state)

    page = client.get("/run").text

    assert "正在打分（共 4 則）" in page
    assert "公司名單抓回 12 則" in page
    assert "符合條件 9 則" in page


def test_a_running_state_left_by_a_closed_program_is_marked_failed_on_start(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    pipeline.save_state(store, RunState(status="running", stage="正在打分", fetched=3))

    client = make_client(store, tmp_path, rec)

    state = pipeline.load_state(store)
    assert state.status == "failed"
    assert state.error == "上次執行被中斷，請再按一次"
    assert state.fetched == 3
    page = client.get("/run").text
    assert "上次執行被中斷，請再按一次" in page
    assert "再試一次" in page


def test_a_finished_state_is_left_alone_on_start(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    done = RunState(status="done", passed=2)
    pipeline.save_state(store, done)

    make_client(store, tmp_path, rec)

    assert pipeline.load_state(store) == done


def test_failed_run_shows_the_reason_and_a_retry_button(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = run_client(store, tmp_path, rec, fetcher=lambda source, board: [])

    page = client.post("/run")

    assert "沒有符合條件的職缺" in page.text
    assert re.search(r'<form method="post" action="/run">\s*<button[^>]*>再試一次', page.text)


def test_idle_run_page_explains_and_offers_the_start_button(client: TestClient) -> None:
    page = client.get("/run").text

    assert "依序從公司名單抓職缺、粗篩、請模型打分" in page
    assert re.search(r'<form method="post" action="/run">\s*<button[^>]*>找適合我的職缺', page)


def test_home_links_to_the_last_round_once_it_is_done(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = run_client(store, tmp_path, rec)

    client.post("/run")

    assert 'href="/run">看上一輪的結果' in client.get("/").text


def test_run_without_a_last_fetch_asks_for_sponsorship(
    store: Store, tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict] = []

    def capture(store, **kwargs):
        seen.append(kwargs["settings"])
        return RunState(status="done")

    monkeypatch.setattr(pipeline, "run_once", capture)
    client = run_client(store, tmp_path, rec)

    client.post("/run")

    assert seen == [{"california": True, "remote": True, "sponsorship": True}]


def test_run_reuses_the_settings_of_the_last_fetch_including_an_unticked_box(
    store: Store, tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict] = []
    monkeypatch.setattr(
        pipeline, "run_once", lambda store, **kwargs: seen.append(kwargs["settings"])
    )
    client = run_client(store, tmp_path, rec)
    client.post("/jobs/fetch", data={"california": "on", "remote": "on", "keyword": "x"})

    client.post("/run")

    assert seen == [{"california": True, "remote": True, "sponsorship": False}]


def test_texts_from_jobs_and_the_model_are_escaped_on_the_run_page(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    risky = run_job("evil", "<script>alert(1)</script> Engineer", FITS, company="<b>Evil</b>")
    client = run_client(store, tmp_path, rec, fetcher=lambda source, board: [risky])
    client.post("/run")
    store.save_matches(
        [
            m.model_copy(update={"reason": "<img src=x onerror=alert(2)>", "gap": "<i>gap</i>"})
            for m in store.list_matches()
        ]
    )

    page = client.get("/run").text

    assert "<script>alert(1)" not in page
    assert "&lt;script&gt;alert(1)" in page
    assert "<b>Evil" not in page and "&lt;b&gt;Evil" in page
    assert "<img src=x" not in page and "&lt;img src=x" in page
    assert "<i>gap" not in page and "&lt;i&gt;gap" in page


# ---- 公司名單頁、更新職缺、過期提醒 ----

NOW = "2026-12-10T10:00:00"
SAME_CODE = [
    Company(source="greenhouse", board="acme", name="Acme Robotics"),
    Company(source="lever", board="acme", name="Acme Robotics"),
]
TAGGED = [
    Company(source="greenhouse", board="acme", name="Acme Robotics", tags=["ai"]),
    Company(source="lever", board="beta", name="Beta Labs", tags=["ai"]),
    Company(source="ashby", board="gamma", name="Gamma Works"),
]


def companies_table(html: str) -> str:
    found = re.search(r'<table class="companies[^"]*">(.*?)</table>', html, re.S)
    assert found, "公司名單頁沒有 table.companies"
    return found[1]


def listed_codes(html: str) -> set[str]:
    """公司名單表格裡列出的「來源:代號」。"""
    return set(re.findall(r"(?:greenhouse|lever|ashby):[A-Za-z0-9._-]+", companies_table(html)))


def enabled_codes(store: Store) -> set[str]:
    return {f"{c.source}:{c.board}" for c in store.list_companies() if c.enabled}


def mark_fetched(store: Store, at: str) -> None:
    for company in store.list_companies():
        store.record_fetch(company.source, company.board, at=at, job_count=1)


def test_companies_page_lists_every_company_with_the_enabled_count(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(store, tmp_path, rec, seed=TAGGED)
    store.set_company_enabled("ashby", "gamma", False)

    page = client.get("/companies")

    assert page.status_code == 200
    assert "啟用 2 家／共 3 家" in page.text
    assert listed_codes(page.text) == {"greenhouse:acme", "lever:beta", "ashby:gamma"}
    assert "還沒抓過" in page.text


def test_companies_page_shows_the_last_fetch_result(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(store, tmp_path, rec)
    store.record_fetch("greenhouse", "acme", at="2026-12-09T08:15:00", job_count=7)
    store.record_fetch("lever", "beta", at="2026-12-09T08:15:00", error="lever:beta 回應 HTTP 404")

    table = companies_table(client.get("/companies").text)

    assert "2026-12-09 08:15:00" in table
    assert ">7<" in table.replace(" ", "").replace("\n", "")
    assert "lever:beta 回應 HTTP 404" in table


def test_search_ignores_case_and_covers_name_code_and_tags(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    seed = [
        Company(source="greenhouse", board="alpha1", name="Nimbus Cloud"),
        Company(source="lever", board="bravo2", name="Other Co"),
        Company(source="ashby", board="charlie3", name="Third Co", tags=["Fintech"]),
    ]
    client = make_client(store, tmp_path, rec, seed=seed)

    def found(q: str) -> set[str]:
        return listed_codes(client.get("/companies", params={"q": q}).text)

    assert found("NIMBUS") == {"greenhouse:alpha1"}
    assert found("BRAVO2") == {"lever:bravo2"}
    assert found("fintech") == {"ashby:charlie3"}
    assert found("FinTech") == {"ashby:charlie3"}


def test_only_filter_lists_just_the_enabled_or_the_disabled(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(store, tmp_path, rec)
    store.set_company_enabled("lever", "beta", False)

    disabled = client.get("/companies", params={"only": "disabled"}).text
    enabled = client.get("/companies", params={"only": "enabled"}).text

    assert listed_codes(disabled) == {"lever:beta"}
    assert listed_codes(enabled) == {"greenhouse:acme"}
    assert listed_codes(client.get("/companies").text) == {"greenhouse:acme", "lever:beta"}


def test_toggle_disables_only_the_named_company_even_with_the_same_code(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(store, tmp_path, rec, seed=SAME_CODE)

    response = client.post(
        "/companies/toggle",
        data={"source": "greenhouse", "board": "acme", "enabled": "0", "q": "", "only": ""},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert enabled_codes(store) == {"lever:acme"}
    client.post(
        "/companies/toggle",
        data={"source": "greenhouse", "board": "acme", "enabled": "1", "q": "", "only": ""},
    )
    assert enabled_codes(store) == {"greenhouse:acme", "lever:acme"}


def test_toggle_goes_back_to_the_list_keeping_the_search(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(store, tmp_path, rec)

    response = client.post(
        "/companies/toggle",
        data={
            "source": "lever",
            "board": "beta",
            "enabled": "0",
            "q": "labs",
            "only": "enabled",
        },
        follow_redirects=False,
    )

    target = urlparse(response.headers["location"])
    assert target.path == "/companies"
    assert parse_qs(target.query) == {"q": ["labs"], "only": ["enabled"]}


def test_toggle_of_an_unknown_company_is_a_user_error(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(store, tmp_path, rec)

    response = client.post(
        "/companies/toggle", data={"source": "lever", "board": "nobody", "enabled": "0"}
    )

    assert response.status_code == 400
    assert enabled_codes(store) == {"greenhouse:acme", "lever:beta"}


def test_a_disabled_company_is_not_fetched_by_the_next_refresh(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    calls: list[tuple[str, str]] = []
    client = make_client(store, tmp_path, rec, fetcher=one_job_each(calls))
    client.post("/companies/toggle", data={"source": "lever", "board": "beta", "enabled": "0"})

    client.post("/jobs/refresh")

    assert calls == [("greenhouse", "acme")]


def test_bulk_changes_only_the_companies_the_search_finds(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(store, tmp_path, rec, seed=TAGGED)
    assert "把這 2 家全部停用" in client.get("/companies", params={"q": "ai"}).text

    response = client.post(
        "/companies/bulk",
        data={"q": "ai", "only": "", "enabled": "0"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert enabled_codes(store) == {"ashby:gamma"}
    assert "把這 2 家全部啟用" in client.get("/companies", params={"q": "ai"}).text


def test_bulk_without_conditions_changes_every_company(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(store, tmp_path, rec, seed=TAGGED)
    assert "把這 3 家全部停用" in client.get("/companies").text

    client.post("/companies/bulk", data={"q": "", "only": "", "enabled": "0"})

    assert enabled_codes(store) == set()
    assert "啟用 0 家／共 3 家" in client.get("/companies").text
    client.post("/companies/bulk", data={"q": "", "only": "", "enabled": "1"})
    assert len(enabled_codes(store)) == 3


def test_add_company_saves_it_and_goes_to_the_list_filtered_by_its_code(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(store, tmp_path, rec)

    response = client.post(
        "/companies",
        data={"source": "ashby", "board": "newco", "name": "New Co", "tags": "ai, robotics"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    target = urlparse(response.headers["location"])
    assert (target.path, parse_qs(target.query)) == ("/companies", {"q": ["newco"]})
    added = next(c for c in store.list_companies() if c.board == "newco")
    assert (added.source, added.name, added.tags, added.enabled) == (
        "ashby",
        "New Co",
        ["ai", "robotics"],
        True,
    )


def test_add_company_without_a_name_uses_the_capitalised_code(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(store, tmp_path, rec)

    client.post("/companies", data={"source": "lever", "board": "newco", "name": "  ", "tags": ""})

    added = next(c for c in store.list_companies() if c.board == "newco")
    assert (added.name, added.tags) == ("Newco", [])


@pytest.mark.parametrize(
    ("source", "board"),
    [("greenhouse", "a/b"), ("greenhouse", "a b"), ("workday", "okay")],
)
def test_add_company_rejects_a_bad_code_or_source(
    store: Store, tmp_path: Path, rec: Recorder, source: str, board: str
) -> None:
    client = make_client(store, tmp_path, rec)

    response = client.post(
        "/companies", data={"source": source, "board": board, "name": "Odd", "tags": ""}
    )

    assert response.status_code == 400
    assert len(store.list_companies()) == 2
    assert "英數" in response.text
    assert f'value="{board}"' in response.text
    assert 'value="Odd"' in response.text


def test_adding_an_existing_company_renames_it_but_keeps_the_fetch_record(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(store, tmp_path, rec)
    store.record_fetch("greenhouse", "acme", at="2026-12-09T08:15:00", job_count=7)

    client.post(
        "/companies",
        data={"source": "greenhouse", "board": "acme", "name": "Acme Renamed", "tags": "x"},
    )

    acme = next(c for c in store.list_companies() if c.board == "acme")
    assert (acme.name, acme.tags) == ("Acme Renamed", ["x"])
    assert (acme.fetched_at, acme.job_count) == ("2026-12-09T08:15:00", 7)
    assert len(store.list_companies()) == 2


def test_adding_a_disabled_company_enables_it_again(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(store, tmp_path, rec)
    store.set_company_enabled("greenhouse", "acme", False)

    client.post(
        "/companies",
        data={"source": "greenhouse", "board": "acme", "name": "Acme Robotics", "tags": ""},
    )

    assert enabled_codes(store) == {"greenhouse:acme", "lever:beta"}


def test_company_names_are_escaped_on_the_companies_page(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(store, tmp_path, rec)

    page = client.post(
        "/companies",
        data={"source": "greenhouse", "board": "evil", "name": "<b>x</b>", "tags": ""},
    )

    assert page.status_code == 200
    assert "&lt;b&gt;" in page.text
    assert "<b>x</b>" not in page.text


def test_stale_means_never_updated_or_more_than_a_day_old() -> None:
    stale = web_app._stale

    assert stale(None, NOW) is True
    assert stale("2026-12-09T09:00:00", NOW) is True  # 25 小時前
    assert stale("2026-12-09T10:00:00", NOW) is False  # 剛好 24 小時
    assert stale("2026-12-10T09:00:00", NOW) is False  # 1 小時前


@pytest.mark.parametrize("path", ["/", "/jobs", "/run"])
def test_stale_reminder_shows_only_when_the_jobs_are_old(
    store: Store, tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setattr(web_app, "_now", lambda: NOW)
    client = make_client(store, tmp_path, rec)
    pipeline.save_state(store, RunState(status="done"))

    never = client.get(path).text
    mark_fetched(store, "2026-12-09T09:00:00")
    old = client.get(path).text
    mark_fetched(store, "2026-12-10T09:00:00")
    fresh = client.get(path).text

    assert 'id="stale"' in never
    assert 'id="stale"' in old
    assert 'id="stale"' not in fresh
    assert "職缺資料超過一天沒更新" in never


def test_home_shows_the_company_count_and_a_link_to_manage_them(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(store, tmp_path, rec)
    store.set_company_enabled("lever", "beta", False)

    home = client.get("/").text

    assert "公司名單：啟用 1 家／共 2 家" in home
    assert re.search(r'<a [^>]*href="/companies"[^>]*>管理公司名單</a>', home)


def test_jobs_page_links_to_the_companies_page_and_warns_while_busy(
    client: TestClient,
) -> None:
    page = client.get("/jobs").text

    assert re.search(r'<a [^>]*href="/companies"[^>]*>管理公司名單</a>', page)
    assert "處理中，公司多的時候可能要一兩分鐘" in page


@pytest.mark.parametrize("with_resume", [False, True])
def test_home_refresh_button_fetches_and_then_shows_the_update_time(
    store: Store, tmp_path: Path, rec: Recorder, with_resume: bool
) -> None:
    calls: list[tuple[str, str]] = []
    client = make_client(store, tmp_path, rec, fetcher=one_job_each(calls))
    if with_resume:
        store.save_resume(RESUME)
        store.save_outline(RUN_OUTLINE)

    before = client.get("/").text
    assert re.search(r'<form method="post" action="/jobs/refresh"[^>]*data-busy-text="', before)
    assert "更新職缺" in before
    assert "職缺還沒更新過" in before
    assert "上次更新：" not in before
    assert "處理中，公司多的時候可能要一兩分鐘" in before

    client.post("/jobs/refresh")

    assert sorted(calls) == [("greenhouse", "acme"), ("lever", "beta")]
    after = client.get("/").text
    assert "上次更新：" in after
    assert "職缺還沒更新過" not in after
