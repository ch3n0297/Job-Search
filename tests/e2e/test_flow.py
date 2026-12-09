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
from jobapply.models import Job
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
    page.get_by_role("textbox").fill(markdown)
    page.get_by_role("button", name="儲存公版履歷").click()
    expect(page.get_by_text("已儲存公版履歷。")).to_be_visible()


def paste_job(page: Page, base: str, company: str = "Acme", title: str = "Engineer") -> None:
    page.goto(f"{base}/jobs")
    page.get_by_label("公司").fill(company)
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
    page.get_by_role("textbox").fill(RESUME)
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

    page.get_by_role("button", name="產生 PDF", exact=True).click()
    expect(page.get_by_title("履歷預覽")).to_be_attached()
    assert done_steps(page) == ["公版履歷", "職缺", "確認修改", "產生 PDF"]
    text = pdf_text(page, base, app_id)
    assert "Successfully built a dashboard using React." in text
    assert "Maintained internal services with Python." in text
    assert "Wrote documentation for new hires." not in text
    assert "Kubernetes" not in text
    assert "Jane Doe" in text
    page.goto(base)
    expect(page.get_by_role("cell", name="PDF 已產生")).to_be_visible()

    page.goto(f"{base}/applications/{app_id}")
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
    page.goto(base)
    expect(page.get_by_role("cell", name="申請表已填好")).to_be_visible()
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

    page.get_by_role("button", name="產生 PDF", exact=True).click()
    expect(page.get_by_title("履歷預覽")).to_be_attached()
    text = pdf_text(page, base, app_id)
    assert "Successfully built a dashboard using React." in text
    assert "Kubernetes" not in text
    assert "99.9" not in text


def test_find_jobs_from_boards_lists_failed_boards(
    start_app: Callable[..., str], page: Page
) -> None:
    def flaky(source: str, board: str) -> list[Job]:
        if board == "broken":
            raise JobSourceError(f"{source}:{board} 回應 HTTP 500")
        return fake_fetcher(source, board)

    base = start_app(fetcher=flaky)
    page.goto(f"{base}/jobs")
    page.get_by_label("看板清單").fill("greenhouse:acme\ngreenhouse:broken\ngreenhouse:beta")
    page.get_by_role("button", name="找職缺").click()

    expect(page.get_by_text("這次從看板讀到 4 則")).to_be_visible()
    expect(page.get_by_text("這幾個看板失敗了")).to_be_visible()
    failure = "greenhouse:broken：greenhouse:broken 回應 HTTP 500"
    expect(page.get_by_text(failure)).to_be_visible()
    rows = page.locator("tbody tr").all_inner_texts()
    assert len(rows) == 4
    assert any("Acme" in row and "Backend Engineer" in row for row in rows)
    assert any("Beta" in row and "Designer" in row for row in rows)
    assert not any("Broken" in row for row in rows)


def test_import_pdf_fills_editor_and_saves_resume(
    start_app: Callable[..., str], tmp_path: Path, page: Page
) -> None:
    base = start_app()
    sample = render_sample_pdf(tmp_path / "sample.pdf")

    page.goto(f"{base}/resume")
    page.locator("input[type=file]").set_input_files(str(sample))
    page.get_by_role("button", name="匯入 PDF").click()
    expect(page.get_by_text("這份 Markdown 還沒有儲存")).to_be_visible()
    editor = page.get_by_role("textbox")
    expect(editor).to_have_value(re.compile(r"^# Jane Doe"))
    assert done_steps(page) == []

    page.get_by_role("button", name="儲存公版履歷").click()
    expect(page.get_by_text("已儲存公版履歷。")).to_be_visible()
    page.get_by_role("link", name="履歷小幫手").click()
    expect(page.get_by_text("公版履歷：已儲存")).to_be_visible()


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
    page.get_by_label("看板清單").fill("greenhouse:acme")
    watch_busy()
    page.get_by_role("button", name="找職缺").click(no_wait_after=True)
    expect(page.get_by_text("這次從看板讀到 2 則")).to_be_visible()
    assert seen and "處理中" in seen[0]

    save_resume(page, base)
    page.goto(f"{base}/jobs")
    watch_busy()
    page.get_by_role("button", name="針對這則改履歷").first.click(no_wait_after=True)
    expect(page.get_by_text("共 3 條修改")).to_be_visible()
    assert seen and "處理中" in seen[0]
