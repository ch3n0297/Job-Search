"""e2e：真的瀏覽器操作真的本機 Web 服務，從貼履歷走到填申請表。

模型是示範用的假後端、職缺來源是假的；PDF 與填表用真的。
填表的對象只有這裡自己開的假申請表，測試不按它的送出鍵。
"""

import io
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import uvicorn
from playwright.sync_api import Browser, Page, expect, sync_playwright
from pypdf import PdfReader

from jobapply import fill, render
from jobapply.fill import FillReport, Profile
from jobapply.jobs import JobSourceError
from jobapply.llm import FakeLLM, demo_llm
from jobapply.models import Company, Job
from jobapply.store import Store
from jobapply.web.app import create_app

FORM = (Path(__file__).resolve().parent.parent / "fixtures" / "apply_form.html").read_bytes()

RESUME = """# Jane Doe

jane@example.com

## Experience

### Acme Corp

- Built a dashboard using React.
- Maintained internal services with Python.
- Wrote documentation for new hires.
"""
POSTING = "We need an engineer who knows React and Python."


def make_job(board: str, title: str) -> Job:
    return Job(
        id=f"greenhouse:{board}:{title}",
        source="greenhouse",
        company=board.capitalize(),
        title=title,
        location="San Francisco, CA",
        url=f"https://example.com/{board}/{title}",
        description="We build things.",
    )


def company(board: str) -> Company:
    return Company(source="greenhouse", board=board, name=board.capitalize())


def fake_fetcher(source: str, board: str) -> list[Job]:
    return [make_job(board, "Backend Engineer"), make_job(board, "Designer")]


def fill_headless(url: str, profile: Profile, pdf_path: str | None) -> FillReport:
    return fill.fill(url, profile, pdf_path, headless=True)


class ApplyFormServer:
    """假申請表：GET 回固定表單，POST 只計數。"""

    def __init__(self) -> None:
        self.posts = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(FORM)))
                self.end_headers()
                self.wfile.write(FORM)

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.posts += 1
                body = b"<html><body>received</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        self._httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_port}/"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class GatedLLM:
    """每次呼叫先等閘門打開，再交給示範用的假後端。"""

    name = "gated"

    def __init__(self, gate: threading.Event) -> None:
        self.gate = gate
        self.inner: FakeLLM = demo_llm()

    def complete(self, system, user, schema):
        assert self.gate.wait(30), "測試沒有打開閘門"
        return self.inner.complete(system, user, schema)


class RunningApp:
    def __init__(self, server: uvicorn.Server, thread: threading.Thread, sock: socket.socket):
        self.server = server
        self.thread = thread
        self.sock = sock
        self.url = f"http://127.0.0.1:{sock.getsockname()[1]}"

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=15)
        self.sock.close()


@pytest.fixture
def start_app(tmp_path: Path) -> Iterator[Callable[..., str]]:
    """啟動一個本機 Web 服務，回傳它的網址；結束時確實停掉。可用關鍵字覆蓋注入的東西。"""
    running: list[RunningApp] = []
    stores: list[Store] = []

    def start(**overrides) -> str:
        n = len(running)
        store = Store(tmp_path / f"db{n}.sqlite")
        stores.append(store)
        options = {
            "llm": demo_llm(),
            "fetcher": fake_fetcher,
            "pdf_renderer": render.to_pdf,
            "filler": fill_headless,
            "seed": [company("acme")],
        } | overrides
        app = create_app(store, options.pop("llm"), tmp_path / f"data{n}", **options)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 15
        while not server.started:
            assert time.monotonic() < deadline, "Web 服務沒有在 15 秒內啟動"
            time.sleep(0.02)
        live = RunningApp(server, thread, sock)
        running.append(live)
        return live.url

    yield start
    for live in running:
        live.stop()
    for store in stores:
        store.close()


@pytest.fixture
def apply_form() -> Iterator[ApplyFormServer]:
    server = ApplyFormServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with sync_playwright() as pw:
        chromium = pw.chromium.launch(headless=True)
        yield chromium
        chromium.close()


@pytest.fixture
def page(browser: Browser) -> Iterator[Page]:
    context = browser.new_context()
    tab = context.new_page()
    tab.set_default_timeout(60_000)
    yield tab
    context.close()


# ---- 操作步驟的小工具 ----


def done_steps(page: Page) -> list[str]:
    """步驟列上已完成的步驟名稱。"""
    texts = page.locator(".steps li.done").all_inner_texts()
    return [text.split(maxsplit=1)[1] for text in texts]


def save_resume(page: Page, base: str, markdown: str = RESUME) -> None:
    page.goto(f"{base}/resume")
    page.locator("textarea[name=markdown]").fill(markdown)
    page.get_by_role("button", name="儲存公版履歷").click()
    expect(page.get_by_text("已儲存公版履歷。")).to_be_visible()


def paste_job(page: Page, base: str, company: str = "Acme", title: str = "Engineer") -> None:
    page.goto(f"{base}/jobs")
    page.locator("form[action='/jobs/manual']").get_by_label("公司").fill(company)
    page.get_by_label("職稱", exact=True).fill(title)
    page.get_by_label("職缺內文").fill(POSTING)
    page.get_by_role("button", name="存下這則職缺").click()
    expect(page.get_by_role("cell", name=title, exact=True)).to_be_visible()


def open_application(page: Page, base: str) -> str:
    """存履歷、貼職缺、針對它建申請；回傳申請 id。"""
    save_resume(page, base)
    paste_job(page, base)
    page.get_by_role("button", name="針對這則改履歷").click()
    expect(page.get_by_text("共 3 條修改")).to_be_visible()
    return page.url.rsplit("/", 1)[1].split("#")[0]


def edit_card(page: Page, edit_id: str):
    return page.locator(f"#edit-{edit_id}")


def render_sample_pdf(path: Path) -> Path:
    """測試自己的 Playwright 佔著這個執行緒的事件迴圈，所以另開執行緒產 PDF。"""
    result: list[Path] = []
    worker = threading.Thread(
        target=lambda: result.append(render.to_pdf(render.to_html(RESUME), path))
    )
    worker.start()
    worker.join()
    return result[0]


def pdf_text(page: Page, base: str, app_id: str) -> str:
    response = page.request.get(f"{base}/applications/{app_id}/resume.pdf")
    assert response.status == 200
    reader = PdfReader(io.BytesIO(response.body()))
    return " ".join(" ".join(p.extract_text() for p in reader.pages).split())


# ---- 測試 ----


def test_full_flow_from_pasted_resume_to_filled_form(
    start_app: Callable[..., str], apply_form: ApplyFormServer, page: Page
) -> None:
    base = start_app()

    page.goto(base)
    expect(page.get_by_text("公版履歷：還沒有")).to_be_visible()
    page.get_by_role("link", name="第一步：匯入公版履歷").click()
    page.locator("textarea[name=markdown]").fill(RESUME)
    page.get_by_role("button", name="儲存公版履歷").click()
    expect(page.get_by_text("已儲存公版履歷。")).to_be_visible()
    assert done_steps(page) == ["公版履歷"]

    page.get_by_role("link", name="下一步：找職缺").click()
    paste_job(page, base)
    assert done_steps(page) == ["公版履歷", "職缺"]
    page.goto(base)
    expect(page.get_by_text("已存職缺：1 則")).to_be_visible()

    page.goto(f"{base}/jobs")
    page.get_by_role("button", name="針對這則改履歷").click()
    expect(page.get_by_role("heading", name="Acme：Engineer")).to_be_visible()
    expect(page.get_by_text("共 3 條修改")).to_be_visible()
    app_id = page.url.rsplit("/", 1)[1]
    assert done_steps(page) == ["公版履歷", "職缺"]

    edit_card(page, "e1").get_by_role("button", name="接受", exact=True).click()
    edit_card(page, "e2").get_by_role("button", name="拒絕").click()
    page.get_by_role("button", name="接受所有沒問題的").click()
    expect(edit_card(page, "e1").locator(".tag")).to_have_text("已接受")
    expect(edit_card(page, "e2").locator(".tag")).to_have_text("已拒絕")
    expect(edit_card(page, "e3").locator(".tag")).to_have_text("已接受")
    assert done_steps(page) == ["公版履歷", "職缺", "確認修改"]

    page.get_by_role("link", name="下一步", exact=True).click()
    expect(page.get_by_role("heading", name=re.compile("步驟四"))).to_be_visible()
    expect(page.locator("#edits")).to_have_count(0)
    states = page.locator("[data-check]")
    assert states.evaluate_all("els => els.map(e => e.dataset.state)") == [
        "done",
        "current",
        "todo",
        "todo",
        "todo",
    ]
    page.get_by_role("button", name="產生 PDF", exact=True).click()
    expect(page.get_by_title("履歷預覽")).to_be_attached()
    assert states.evaluate_all("els => els.map(e => e.dataset.state)") == ["done"] * 5
    expect(page.get_by_role("link", name="下載 PDF")).to_be_visible()
    assert done_steps(page) == ["公版履歷", "職缺", "確認修改", "產生 PDF"]
    text = pdf_text(page, base, app_id)
    assert "Successfully built a dashboard using React." in text
    assert "Maintained internal services with Python." in text
    assert "Wrote documentation for new hires." not in text
    assert "Kubernetes" not in text
    assert "Jane Doe" in text
    page.goto(base)
    expect(page.get_by_role("cell", name="PDF 已產生")).to_be_visible()

    page.goto(f"{base}/applications/{app_id}?step=4")
    page.get_by_role("link", name="下一步", exact=True).click()
    expect(page.get_by_role("heading", name=re.compile("步驟五"))).to_be_visible()
    expect(page.locator("#pdf")).to_have_count(0)
    page.get_by_label("名", exact=True).fill("Jane")
    page.get_by_label("姓", exact=True).fill("Doe")
    page.get_by_label("Email").fill("jane@example.com")
    page.get_by_label("電話").fill("555-0100")
    page.get_by_label("LinkedIn").fill("https://linkedin.example/jane")
    page.get_by_role("button", name="儲存基本資料").click()
    expect(page.get_by_label("Email")).to_have_value("jane@example.com")

    page.get_by_label("申請頁網址").fill(apply_form.url)
    page.get_by_role("button", name="開啟瀏覽器並填表").click()
    expect(page.get_by_role("heading", name="填寫結果")).to_be_visible()
    expect(page.get_by_text("你沒有解除保護，這次沒有送出任何東西")).to_be_visible()
    filled = page.locator("#fill .card li").all_inner_texts()
    assert "First Name" in filled
    assert "Email" in filled
    assert "Resume/CV（履歷檔）" in filled
    assert apply_form.posts == 0
    assert done_steps(page) == ["公版履歷", "職缺", "確認修改", "產生 PDF", "填申請表"]
    checks = page.locator("[data-check]")
    assert dict(checks.evaluate_all("els => els.map(e => [e.dataset.check, e.dataset.state])")) == {
        "profile": "done",
        "opened": "done",
        "resume": "done",
        "released": "current",
        "submitted": "todo",
    }
    page.goto(base)
    expect(page.get_by_role("cell", name="申請表已填好")).to_be_visible()
    assert apply_form.posts == 0

    page.goto(f"{base}/applications/{app_id}?step=5")
    page.get_by_role("button", name="我已經送出，標記為已投遞").click()
    expect(page.get_by_role("button", name="取消已投遞的標記")).to_be_visible()
    expect(page.locator("[data-check=submitted]")).to_have_attribute("data-state", "done")
    page.goto(base)
    expect(
        page.get_by_role("cell", name=re.compile(r"^已投遞（\d{4}-\d{2}-\d{2}）$"))
    ).to_be_visible()
    assert apply_form.posts == 0


def test_violating_edit_cannot_be_accepted(start_app: Callable[..., str], page: Page) -> None:
    base = start_app()
    app_id = open_application(page, base)

    card = edit_card(page, "e2")
    expect(card.locator(".banner.error")).to_be_visible()
    expect(card.get_by_text("這條修改加進了你履歷裡沒有的內容，不能接受")).to_be_visible()
    expect(card.get_by_role("button", name="接受", exact=True)).to_be_disabled()
    expect(page.get_by_text("不能接受 1")).to_be_visible()

    response = page.request.post(
        f"{base}/applications/{app_id}/edits/e2", form={"status": "accepted"}
    )
    assert response.status == 400

    page.get_by_role("button", name="接受所有沒問題的").click()
    expect(edit_card(page, "e1").locator(".tag")).to_have_text("已接受")
    expect(edit_card(page, "e2").locator(".tag")).to_have_text("待確認")

    page.get_by_role("link", name="下一步", exact=True).click()
    page.get_by_role("button", name="產生 PDF", exact=True).click()
    expect(page.get_by_title("履歷預覽")).to_be_attached()
    text = pdf_text(page, base, app_id)
    assert "Successfully built a dashboard using React." in text
    assert "Kubernetes" not in text
    assert "99.9" not in text


def test_find_jobs_from_companies_lists_failed_companies(
    start_app: Callable[..., str], page: Page
) -> None:
    def flaky(source: str, board: str) -> list[Job]:
        if board == "broken":
            raise JobSourceError(f"{source}:{board} 回應 HTTP 500")
        return fake_fetcher(source, board)

    seed = [company("acme"), company("broken"), company("beta")]
    base = start_app(fetcher=flaky, seed=seed)
    page.goto(f"{base}/jobs")
    expect(page.get_by_text("會從名單裡啟用的 3 家公司抓")).to_be_visible()
    page.get_by_role("button", name="找職缺").click()

    expect(page.get_by_text("這次從公司名單讀到 4 則")).to_be_visible()
    expect(page.get_by_text("這幾家公司失敗了")).to_be_visible()
    failure = "Broken（greenhouse:broken）：greenhouse:broken 回應 HTTP 500"
    expect(page.get_by_text(failure)).to_be_visible()
    rows = page.locator("tbody tr").all_inner_texts()
    assert len(rows) == 4
    assert any("Acme" in row and "Backend Engineer" in row for row in rows)
    assert any("Beta" in row and "Designer" in row for row in rows)
    assert not any("Broken" in row for row in rows)


def test_filter_page_and_refresh_saved_jobs(start_app: Callable[..., str], page: Page) -> None:
    calls: list[str] = []

    def many_jobs(source: str, board: str) -> list[Job]:
        calls.append(board)
        if board == "beta":
            return [make_job("beta", "Zeta Designer")]
        extra = 1 if calls.count("acme") > 1 else 0  # 第二次更新時，看板上多了一則
        return [make_job("acme", f"Role-{n:02d}") for n in range(1, 26 + extra)]

    base = start_app(fetcher=many_jobs, seed=[company("acme"), company("beta")])
    page.goto(f"{base}/jobs")
    expect(page.get_by_text("上次更新：")).to_have_count(0)

    page.get_by_role("button", name="找職缺").click()
    expect(page.get_by_text("這次從公司名單讀到 26 則")).to_be_visible()
    expect(page.get_by_text("符合條件 26 則，第 1／2 頁")).to_be_visible()
    expect(page.get_by_text("上次更新：")).to_be_visible()
    assert page.locator("tbody tr").count() == 20
    expect(page.get_by_role("link", name="上一頁")).to_have_count(0)
    expect(page.get_by_text("上一頁")).to_be_visible()

    page.get_by_role("link", name="下一頁").click()
    expect(page.get_by_text("符合條件 26 則，第 2／2 頁")).to_be_visible()
    assert page.locator("tbody tr").count() == 6
    page.get_by_role("link", name="上一頁").click()
    expect(page.get_by_text("第 1／2 頁")).to_be_visible()

    filters = page.locator("form[action='/jobs'][method=get]")
    filters.get_by_label("查詢").fill("zeta")
    filters.get_by_role("button", name="套用").click()
    expect(page.get_by_text("符合條件 1 則，第 1／1 頁")).to_be_visible()
    assert "Zeta Designer" in page.locator("tbody tr").all_inner_texts()[0]
    expect(filters.get_by_label("查詢")).to_have_value("zeta")

    page.get_by_role("link", name="清除條件").click()
    expect(page.get_by_text("符合條件 26 則，第 1／2 頁")).to_be_visible()
    filters.get_by_label("公司").select_option(label="Beta")
    filters.get_by_role("button", name="套用").click()
    expect(page.get_by_text("符合條件 1 則，第 1／1 頁")).to_be_visible()
    filters.get_by_label("查詢").fill("nothing-like-this")
    filters.get_by_role("button", name="套用").click()
    expect(page.get_by_text("沒有符合條件的職缺。")).to_be_visible()

    page.get_by_role("link", name="清除條件").first.click()
    expect(page.get_by_text("符合條件 26 則，第 1／2 頁")).to_be_visible()
    page.get_by_role("button", name="更新職缺").click()
    expect(page.get_by_text("這次從公司名單讀到 27 則")).to_be_visible()
    expect(page.get_by_text("符合條件 27 則，第 1／2 頁")).to_be_visible()
    assert sorted(calls) == ["acme", "acme", "beta", "beta"]


def test_disable_a_company_then_refresh_from_home_skips_it(
    start_app: Callable[..., str], page: Page
) -> None:
    calls: list[str] = []

    def recording(source: str, board: str) -> list[Job]:
        calls.append(board)
        return fake_fetcher(source, board)

    base = start_app(fetcher=recording, seed=[company("acme"), company("beta")])
    page.goto(base)
    expect(page.locator("#stale")).to_be_visible()

    page.get_by_role("link", name="管理公司名單").click()
    expect(page.locator("table.companies tbody tr")).to_have_count(2)
    search = page.locator("input[name=q]").first
    search.fill("BETA")
    search.press("Enter")
    expect(page.locator("table.companies tbody tr")).to_have_count(1)
    table = page.locator("table.companies")
    table.get_by_role("button", name="停用", exact=True).click()
    expect(table.get_by_role("button", name="啟用", exact=True)).to_be_visible()

    page.goto(base)
    expect(page.get_by_text("公司名單：啟用 1 家／共 2 家")).to_be_visible()
    page.get_by_role("button", name="更新職缺").click()
    expect(page.get_by_text("上次更新：")).to_be_visible()
    expect(page.locator("#stale")).to_have_count(0)
    assert calls == ["acme"]

    page.goto(base)
    expect(page.locator("#stale")).to_have_count(0)


def test_import_pdf_fills_editor_and_saves_resume(
    start_app: Callable[..., str], tmp_path: Path, page: Page
) -> None:
    base = start_app()
    sample = render_sample_pdf(tmp_path / "sample.pdf")

    page.goto(f"{base}/resume")
    page.locator("input[type=file]").set_input_files(str(sample))
    page.get_by_role("button", name="匯入 PDF").click()
    expect(page.get_by_text("這份 Markdown 還沒有儲存")).to_be_visible()
    editor = page.locator("textarea[name=markdown]")
    expect(editor).to_have_value(re.compile(r"^# Jane Doe"))
    assert done_steps(page) == []

    page.get_by_role("button", name="儲存公版履歷").click()
    expect(page.get_by_text("已儲存公版履歷。")).to_be_visible()
    page.get_by_role("link", name="履歷小幫手").click()
    expect(page.get_by_text("公版履歷：已儲存")).to_be_visible()


def test_import_pdf_shows_extracted_profile_and_lets_you_edit_it(
    start_app: Callable[..., str], tmp_path: Path, page: Page
) -> None:
    base = start_app()
    sample = render_sample_pdf(tmp_path / "sample.pdf")

    page.goto(f"{base}/resume")
    page.locator("input[type=file]").set_input_files(str(sample))
    page.get_by_role("button", name="匯入 PDF").click()
    expect(page.get_by_text("這份 Markdown 還沒有儲存")).to_be_visible()
    expect(page.get_by_role("heading", name="請確認基本資料（之後會填進申請表）")).to_be_visible()
    expect(page.get_by_label("Email")).to_have_value("jane@example.com")
    expect(page.get_by_label("名", exact=True)).to_have_value("Jane")
    expect(page.get_by_label("姓", exact=True)).to_have_value("Doe")
    expect(page.get_by_role("heading", name="履歷輪廓")).to_be_visible()
    expect(page.get_by_text("Python、React")).to_be_visible()

    page.get_by_label("所在地").fill("Taipei")
    page.get_by_role("button", name="儲存公版履歷").click()
    expect(page.get_by_text("已儲存公版履歷。")).to_be_visible()
    expect(page.get_by_label("所在地")).to_have_value("Taipei")
    expect(page.get_by_label("Email")).to_have_value("jane@example.com")
    expect(page.get_by_label("名", exact=True)).to_have_value("Jane")
    expect(page.get_by_role("heading", name="履歷輪廓")).to_be_visible()
    expect(page.get_by_role("button", name="儲存基本資料")).to_be_visible()


def run_fetcher(source: str, board: str) -> list[Job]:
    """只有 baseten 這家公司有職缺：兩則符合履歷技能的、一則職稱帶 engineer 但不相干的。"""
    if board != "baseten":
        return []
    fits = "We build things with React and Python."
    return [
        make_job(board, "Backend Engineer").model_copy(update={"description": fits}),
        make_job(board, "Platform Engineer").model_copy(update={"description": fits}),
        make_job(board, "Field Engineer").model_copy(
            update={"description": "Repair cooling equipment."}
        ),
    ]


def test_find_matching_jobs_then_review_the_first_proposal(
    start_app: Callable[..., str], tmp_path: Path, page: Page
) -> None:
    base = start_app(fetcher=run_fetcher, seed=[company("baseten")])
    sample = render_sample_pdf(tmp_path / "sample.pdf")
    page.goto(f"{base}/resume")
    page.locator("input[type=file]").set_input_files(str(sample))
    page.get_by_role("button", name="匯入 PDF").click()
    expect(page.get_by_text("這份 Markdown 還沒有儲存")).to_be_visible()
    page.locator("textarea[name=markdown]").fill(RESUME)  # 示範模型整理不出條列，換成有條列的
    page.get_by_role("button", name="儲存公版履歷").click()
    expect(page.get_by_text("已儲存公版履歷。")).to_be_visible()

    page.goto(base)
    page.get_by_role("button", name="找適合我的職缺").click()

    # 背景執行中，頁面靠 <meta refresh> 自己重新整理，直到結果出現
    expect(page.get_by_role("heading", name="通過的職缺（2 則）")).to_be_visible()
    expect(page.locator("main > table.matches tbody tr")).to_have_count(2)
    expect(page.get_by_role("cell", name="Backend Engineer")).to_be_visible()
    expect(page.get_by_role("cell", name="Platform Engineer")).to_be_visible()

    expect(page.get_by_text("看被擋掉的（1 則）")).to_be_visible()
    expect(page.get_by_role("cell", name="Field Engineer")).to_be_hidden()
    page.get_by_text("看被擋掉的（1 則）").click()
    expect(page.get_by_role("cell", name="Field Engineer")).to_be_visible()
    expect(page.locator("#blocked").get_by_role("button", name="針對這則改履歷")).to_have_count(1)

    page.get_by_role("link", name="審查修改").first.click()
    expect(page.get_by_text("共 3 條修改")).to_be_visible()
    expect(edit_card(page, "e1").locator(".tag")).to_have_text("待確認")
    expect(edit_card(page, "e3").locator(".tag")).to_have_text("待確認")


class CountingLLM:
    """記下被呼叫幾次，再交給示範用的假後端。"""

    name = "counting"

    def __init__(self) -> None:
        self.calls = 0
        self.inner: FakeLLM = demo_llm()

    def complete(self, system, user, schema):
        self.calls += 1
        return self.inner.complete(system, user, schema)


DROP = """([name, type, bytes]) => {
    const transfer = new DataTransfer();
    transfer.items.add(new File([new Uint8Array(bytes)], name, { type }));
    const zone = document.querySelector("[data-dropzone]");
    for (const kind of ["dragover", "drop"]) {
        zone.dispatchEvent(new DragEvent(kind, {
            dataTransfer: transfer, bubbles: true, cancelable: true,
        }));
    }
    return document.querySelector("[data-dropzone] input[type=file]").files.length;
}"""


def test_drop_pdf_on_resume_page_then_import_and_preview(
    start_app: Callable[..., str], tmp_path: Path, page: Page
) -> None:
    llm = CountingLLM()
    base = start_app(llm=llm)
    sample = render_sample_pdf(tmp_path / "sample.pdf")
    page.goto(f"{base}/resume")
    expect(page.locator("[data-dropzone]")).to_be_visible()

    assert page.evaluate(DROP, ["notes.txt", "text/plain", list(b"hello")]) == 0
    expect(page.locator("[data-dropzone-name]")).to_have_text("只接受一個 PDF 檔。")

    files = page.evaluate(DROP, ["sample.pdf", "application/pdf", list(sample.read_bytes())])
    assert files == 1
    expect(page.locator("[data-dropzone-name]")).to_have_text("已選擇：sample.pdf")
    assert page.url == f"{base}/resume"
    assert llm.calls == 0

    page.get_by_role("button", name="匯入 PDF").click()
    expect(page.get_by_text("這份 Markdown 還沒有儲存")).to_be_visible()
    expect(page.locator("textarea[name=markdown]")).to_have_value(re.compile(r"^# Jane Doe"))
    assert llm.calls == 2  # 整理 Markdown 一次、抽基本資料一次
    expect(page.get_by_role("link", name="開啟上次上傳的原始 PDF")).to_have_count(0)  # 還沒儲存

    page.get_by_role("button", name="儲存公版履歷").click()
    expect(page.get_by_text("已儲存公版履歷。")).to_be_visible()
    expect(page.get_by_role("link", name="開啟上次上傳的原始 PDF（sample.pdf）")).to_be_visible()
    preview = page.frame_locator("iframe.preview")
    expect(preview.get_by_text("Jane Doe").first).to_be_visible()
    source = page.request.get(f"{base}/resume/source.pdf")
    assert source.status == 200
    assert source.body() == sample.read_bytes()


def test_errors_show_pages_not_server_errors(start_app: Callable[..., str], page: Page) -> None:
    base = start_app()
    paste_job(page, base)

    page.get_by_role("button", name="針對這則改履歷").click()
    expect(page.get_by_role("heading", name="步驟一：公版履歷")).to_be_visible()
    expect(page.get_by_text("請先在步驟一存好公版履歷")).to_be_visible()

    response = page.goto(f"{base}/applications/no-such-application")
    assert response is not None
    assert response.status == 404
    expect(page.get_by_text("找不到這份申請。")).to_be_visible()
    page.get_by_role("link", name="履歷小幫手").click()
    expect(page.get_by_role("heading", name="從公版履歷到填好申請表，五個步驟")).to_be_visible()


def test_slow_forms_show_busy_state(start_app: Callable[..., str], page: Page) -> None:
    # 伺服器等測試打開閘門才回應：不靠固定秒數，慢的機器上也一定看得到處理中的狀態
    gate = threading.Event()
    gate.set()

    def slow_fetcher(source: str, board: str) -> list[Job]:
        assert gate.wait(30), "測試沒有打開閘門"
        return fake_fetcher(source, board)

    base = start_app(fetcher=slow_fetcher, llm=GatedLLM(gate))

    seen: list[str] = []

    def busy_seen(text: str) -> None:
        seen.append(text)
        gate.set()

    page.expose_function("busySeen", busy_seen)

    def watch_busy() -> None:
        # 等待換頁期間，Linux 上的 Playwright 查不了舊頁面，
        # 所以由頁面在按鈕變成處理中時主動通知；收到通知才放行伺服器
        seen.clear()
        gate.clear()
        page.evaluate(
            """() => {
                const buttons = document.querySelectorAll(
                    "form[data-busy-text] button[type=submit]"
                );
                const report = () => {
                    for (const b of buttons) {
                        if (b.disabled && b.textContent.includes("處理中")) {
                            window.busySeen(b.textContent);
                        }
                    }
                };
                for (const b of buttons) {
                    new MutationObserver(report).observe(b, {
                        attributes: true, childList: true, characterData: true, subtree: true,
                    });
                }
            }"""
        )

    page.goto(f"{base}/jobs")
    watch_busy()
    page.get_by_role("button", name="找職缺").click(no_wait_after=True)
    expect(page.get_by_text("這次從公司名單讀到 2 則")).to_be_visible()
    assert seen and "處理中" in seen[0]

    save_resume(page, base)
    page.goto(f"{base}/jobs")
    watch_busy()
    page.get_by_role("button", name="針對這則改履歷").first.click(no_wait_after=True)
    expect(page.get_by_text("共 3 條修改")).to_be_visible()
    assert seen and "處理中" in seen[0]
