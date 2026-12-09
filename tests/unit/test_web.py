import json
import re
from collections.abc import Iterator
from datetime import datetime
from html import unescape
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import Error as PlaywrightError
from pypdf import PdfWriter

from jobapply import fill as fill_mod
from jobapply import resume_import
from jobapply.fill import FillAction, FillReport, Profile
from jobapply.jobs import JobSourceError
from jobapply.llm import FakeLLM, LLMError, demo_llm
from jobapply.models import Application, Edit, Job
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


def test_refresh_without_a_previous_fetch_is_an_error(store: Store, tmp_path: Path, rec: Recorder):
    calls: list[tuple[str, str]] = []

    def fetcher(source: str, board: str) -> list[Job]:
        calls.append((source, board))
        return []

    client = make_client(store, tmp_path, rec, fetcher=fetcher)
    page = client.get("/jobs").text
    assert "還沒有從看板找過職缺。" in page
    assert "更新職缺" not in page
    assert "上次更新" not in page
    response = client.post("/jobs/refresh")
    assert response.status_code == 400
    assert "還沒有從看板找過職缺，請先用「從看板找」。" in response.text
    assert calls == []
    assert store.get_meta("last_fetch") is None


def test_fetch_records_settings_and_refresh_reuses_them(
    store: Store, tmp_path: Path, rec: Recorder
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

    client = make_client(store, tmp_path, rec, fetcher=fetcher)
    client.post(
        "/jobs/fetch",
        data={"boards": "lever:zoox\ngreenhouse:good", "california": "on", "keyword": " eng "},
    )
    saved = json.loads(store.get_meta("last_fetch") or "null")
    at = saved.pop("at")
    assert saved == {
        "boards": "lever:zoox\ngreenhouse:good",
        "california": True,
        "remote": False,
        "sponsorship": False,
        "keyword": " eng ",
    }
    assert datetime.fromisoformat(at).isoformat(timespec="seconds") == at
    assert calls == [("lever", "zoox"), ("greenhouse", "good")]

    store.set_meta("last_fetch", json.dumps({**saved, "at": "2020-01-01T08:30:00"}))
    page = client.get("/jobs").text
    assert "上次更新：2020-01-01 08:30:00" in page
    assert 'action="/jobs/refresh"' in page
    assert "更新職缺" in page
    assert "lever:zoox" in page
    assert 'name="keyword" value=" eng "' in page
    assert re.search(r'<input type="checkbox" name="california"[^>]*checked', page)
    assert not re.search(r'<input type="checkbox" name="remote"[^>]*checked', page)

    calls.clear()
    refreshed = client.post("/jobs/refresh")
    assert refreshed.status_code == 200
    assert calls == [("lever", "zoox"), ("greenhouse", "good")]
    assert "這次從看板讀到 4 則，符合條件並存下 2 則" in refreshed.text
    assert "上次更新：2020-01-01" not in refreshed.text
    assert json.loads(store.get_meta("last_fetch") or "null")["at"] != "2020-01-01T08:30:00"
    assert len(store.list_jobs()) == 2


def test_failed_fetch_does_not_replace_the_last_settings(
    store: Store, tmp_path: Path, rec: Recorder
) -> None:
    client = make_client(store, tmp_path, rec, fetcher=lambda source, board: [])
    client.post("/jobs/fetch", data={"boards": "# 只有註解"})
    assert store.get_meta("last_fetch") is None
    client.post("/jobs/fetch", data={"boards": "lever:zoox"})
    before = store.get_meta("last_fetch")
    assert before is not None
    client.post("/jobs/fetch", data={"boards": "# 只有註解"})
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


def test_import_records_the_source_pdf_and_serves_it(
    client: TestClient, store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_pdf(monkeypatch, "Jane Doe\nBuilt dashboards")
    page = import_pdf(client, "my cv.pdf", b"%PDF-1.4 original")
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
    import_pdf(client)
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
    page = import_pdf(client, "<b>x</b>.pdf").text
    assert "<b>x</b>.pdf" not in page
    assert "&lt;b&gt;x&lt;/b&gt;.pdf" in page
    link = re.search(r'<a [^>]*href="/resume/source.pdf"[^>]*>', page)
    assert link and 'target="_blank"' in link[0] and "noopener" in link[0]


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
