"""e2e 測試共用的假資料與操作小工具（test_flow.py 與 test_layout.py 共用）。"""

import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import uvicorn
from playwright.sync_api import Page, expect

from jobapply import fill, render
from jobapply.fill import FillReport, Profile
from jobapply.models import Company, Job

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


def serve(app) -> RunningApp:
    """在本機空的埠上啟動一個 ASGI 服務，等它起來才回傳。"""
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
    return RunningApp(server, thread, sock)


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


def render_sample_pdf(path: Path) -> Path:
    """測試自己的 Playwright 佔著這個執行緒的事件迴圈，所以另開執行緒產 PDF。"""
    result: list[Path] = []
    worker = threading.Thread(
        target=lambda: result.append(render.to_pdf(render.to_html(RESUME), path))
    )
    worker.start()
    worker.join()
    return result[0]
