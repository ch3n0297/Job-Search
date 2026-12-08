import re
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import Error as PlaywrightError

from jobapply import fill as fill_mod
from jobapply import resume_import
from jobapply.fill import FillAction, FillReport, Profile
from jobapply.jobs import JobSourceError
from jobapply.llm import FakeLLM, LLMError, demo_llm
from jobapply.models import Edit, Job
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


class Recorder:
    """假的 pdf_renderer 與 filler：記下收到的東西。"""

    def __init__(self) -> None:
        self.html: str | None = None
        self.filled: list[tuple[str, Profile, str | None]] = []
        self.report = FillReport()
        self.fill_error: Exception | None = None

    def pdf_renderer(self, html: str, path: Path) -> Path:
        self.html = html
        Path(path).write_bytes(b"%PDF-fake")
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


def make_client(store: Store, tmp_path: Path, rec: Recorder, llm=None, fetcher=None) -> TestClient:
    kwargs = {"fetcher": fetcher} if fetcher else {}
    app = create_app(
        store,
        llm or demo_llm(),
        tmp_path / "data",
        pdf_renderer=rec.pdf_renderer,
        filler=rec.filler,
        **kwargs,
    )
    return TestClient(app)


@pytest.fixture
def client(store: Store, tmp_path: Path, rec: Recorder) -> TestClient:
    return make_client(store, tmp_path, rec)


def test_jobs_form_defaults_do_not_require_sponsorship(client: TestClient) -> None:
    html = client.get("/jobs").text
    boxes = {
        name: re.search(rf'<input type="checkbox" name="{name}"[^>]*>', html)[0]
        for name in ("california", "remote", "sponsorship")
    }
    assert "checked" in boxes["california"]
    assert "checked" in boxes["remote"]
    assert "checked" not in boxes["sponsorship"]


def make_application(client: TestClient, store: Store, title: str = "Engineer") -> str:
    """存履歷、貼職缺、針對它建申請，回傳申請 id。"""
    store.save_resume(RESUME)
    client.post("/jobs/manual", data={"company": "Acme", "title": title, "text": POSTING})
    job = store.list_jobs()[-1]
    response = client.post("/applications", data={"job_id": job.id})
    assert response.status_code == 200
    return store.list_applications()[0].id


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
    app_id = make_application(client, store)
    client.post(f"/applications/{app_id}/render")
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
    app_id = make_application(client, store)
    client.post(f"/applications/{app_id}/render")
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
    app_id = make_application(client, store)
    client.post(f"/applications/{app_id}/render")
    client.post(f"/applications/{app_id}/edits/e1", data={"status": "accepted"})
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
    page = client.get(f"/applications/{app_id}")
    assert "模型認為這份履歷不用為這則職缺修改" in page.text
    client.post(f"/applications/{app_id}/render")
    assert rec.html is not None


def test_fetch_keeps_other_boards_when_one_fails(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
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

    client = make_client(store, tmp_path, rec, fetcher=fetcher)
    page = client.post(
        "/jobs/fetch",
        data={"boards": "greenhouse:good\ngreenhouse:broken", "california": "on", "keyword": "eng"},
    )
    assert [job.id for job in store.list_jobs()] == ["greenhouse:good:1"]
    assert "greenhouse:broken" in page.text
    assert "HTTP 404" in page.text
    assert "存下 1 則" in page.text
    assert ">Good<" in page.text


def test_fetch_survives_network_errors(store: Store, tmp_path: Path, rec: Recorder) -> None:
    def fetcher(source: str, board: str) -> list[Job]:
        raise httpx.ConnectError("連不上")

    client = make_client(store, tmp_path, rec, fetcher=fetcher)
    page = client.post("/jobs/fetch", data={"boards": "lever:zoox"})
    assert page.status_code == 200
    assert "lever:zoox：連不上" in page.text


def test_fetch_form_errors(client: TestClient) -> None:
    bad = client.post("/jobs/fetch", data={"boards": "no-colon-here"})
    assert bad.status_code == 400
    assert "第 1 行格式不對" in bad.text
    empty = client.post("/jobs/fetch", data={"boards": "# 只有註解"})
    assert empty.status_code == 400
    assert "請至少填一個看板" in empty.text


def test_jobs_page_defaults_and_table(client: TestClient, store: Store) -> None:
    page = client.get("/jobs")
    assert "ashby:baseten" in page.text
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
    app_id = make_application(client, store)
    client.post(f"/applications/{app_id}/edits/e1", data={"status": "accepted"})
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

    app_id = make_application(client, store)
    monkeypatch.setattr(web_app.tailor, "apply", broken_apply)
    response = client.post(f"/applications/{app_id}/render")
    assert response.status_code == 409
    assert "這組修改會改變履歷的段落結構，請拒絕有問題的那一條" in response.text


def test_value_error_from_filler_banner(client: TestClient, store: Store, rec: Recorder) -> None:
    app_id = make_application(client, store)
    client.post(f"/applications/{app_id}/render")
    rec.fill_error = ValueError("只接受 http 或 https 網址：ftp://x")
    response = client.post(f"/applications/{app_id}/fill", data={"url": "ftp://x"})
    assert response.status_code == 400
    assert "輸入不對：只接受 http 或 https 網址" in response.text
    assert store.get_application(app_id).status == "rendered"


def test_browser_error_banner(client: TestClient, store: Store, rec: Recorder) -> None:
    app_id = make_application(client, store)
    client.post(f"/applications/{app_id}/render")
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
    assert f'href="/applications/{app_id}#pdf"' in page.text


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
    page = client.get(f"/applications/{app_id}")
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
