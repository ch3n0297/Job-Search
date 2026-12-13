"""e2e 測試共用的假資料與操作小工具（test_flow.py 與 test_layout.py 共用）。"""

import json
import socket
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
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


JOB_PHRASE = "Build robots with Python and ROS"
FILLER = " ".join(["Own the control software for our warehouse fleet."] * 5)
JOB_DESCRIPTION = f"{JOB_PHRASE}. {FILLER}"  # 讀得到的內文要有 200 個以上的字母或數字
HOSTILE_SALARY = "$" + "9" * 400


def _posting_data(description: object) -> dict[str, object]:
    return {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": "Robotics Engineer",
        "hiringOrganization": {"@type": "Organization", "name": "Acme Robotics"},
        "description": description,
    }


def _ld_block(text: str) -> str:
    return f'<script type="application/ld+json">{text}</script>'


def _job_page(
    head: str = "", script: str = "", title: str = "Acme Robotics careers", body: str = ""
) -> bytes:
    top = f"<html><head><title>{title}</title>{head}</head>"
    return f"{top}<body><p>Loading</p>{body}{script}</body></html>".encode()


SIMILAR_PHRASE = "Sell widgets to retail customers"
SIMILAR_DESCRIPTION = f"{SIMILAR_PHRASE}. {FILLER}"
CHECK_SENTENCE = "Please enable JavaScript and cookies to continue"
_LONG_TEXT = " ".join(["We design, build and ship friendly robots for warehouses."] * 5)
# 兩段都超過 200 個字母：擋住它們的必須是「不用 itemprop 退路」，不是字數門檻
ORG_PHRASE = f"Acme Robotics builds robots since 2010. {_LONG_TEXT}"
CHECK_PHRASE = f"Checking your browser before accessing example.com. {_LONG_TEXT}"
FOOTER = (
    '<footer itemscope itemtype="https://schema.org/Organization">'
    f'<p itemprop="description">{ORG_PHRASE}</p></footer>'
)
BUSY_SCRIPT = "<script>setTimeout(function () { for (;;) {} }, 300)</script>"
REDIRECT_TO_LATE = '<script>setTimeout(function () { location.replace("/late"); }, 1000)</script>'


def _insert_after_one_second() -> str:
    data = json.dumps(_posting_data(JOB_DESCRIPTION))
    return (
        "<script>setTimeout(function () {"
        "var s = document.createElement('script');"
        "s.type = 'application/ld+json';"
        f"s.textContent = {json.dumps(data)};"
        "document.head.appendChild(s);"
        "}, 1000);</script>"
    )


def _swap_placeholder_later() -> str:
    """1.2 秒後，把頁面上佔位的 JSON-LD 內容換成真的內文。"""
    data = json.dumps(_posting_data(JOB_DESCRIPTION))
    return (
        "<script>setTimeout(function () {"
        "var s = document.querySelector('script[type=\"application/ld+json\"]');"
        f"s.textContent = {json.dumps(data)};"
        "}, 1200);</script>"
    )


def _real_posting() -> str:
    return _ld_block(json.dumps(_posting_data(JOB_DESCRIPTION)))


def job_site_pages() -> dict[str, bytes]:
    """假職缺網站的每一頁：路徑 -> 內容。"""
    hostile = _posting_data(f"{HOSTILE_SALARY} - {HOSTILE_SALARY}")
    placeholder = _ld_block(json.dumps(_posting_data("TBD")))
    return {
        "/late": _job_page(script=_insert_after_one_second()),
        # 正常的職缺頁剛好含檢查頁的片語或標題：照樣讀得到
        "/phrase-noscript": _job_page(
            head=f"<noscript>{CHECK_SENTENCE}</noscript>" + _real_posting()
        ),
        "/phrase-title": _job_page(head=_real_posting(), title="Security Check"),
        # 佔位的內文（TBD）不算，等換成真的才算
        "/tbd-later": _job_page(head=placeholder, script=_swap_placeholder_later()),
        "/tbd-only": _job_page(head=placeholder),
        # 頁面載入不完，內文卻已經在頁面上
        "/hang-script": _job_page(head=_real_posting() + '<script src="/silent"></script>'),
        "/check": _job_page(script=REDIRECT_TO_LATE, title="Just a moment..."),
        "/check-text": _job_page(
            body=f'<div itemprop="description">{CHECK_PHRASE}</div>',
            script=REDIRECT_TO_LATE,
            title="Just a moment...",
        ),
        "/check-only": _job_page(
            body=f'<div itemprop="description">{CHECK_PHRASE}</div>', title="Just a moment..."
        ),
        "/footer": _job_page(body=FOOTER, script=_insert_after_one_second()),
        "/org-only": _job_page(body=FOOTER),
        "/similar": _job_page(
            head=_ld_block(json.dumps(_posting_data(SIMILAR_DESCRIPTION))) + _real_posting()
        ),
        "/busy": _job_page(script=BUSY_SCRIPT),
        "/never": _job_page(),
        "/hostile": _job_page(head=_ld_block(json.dumps(hostile))),
        "/tricky/deep": _job_page(head=_ld_block("[" * 50_000 + "]" * 50_000)),
        "/tricky/notjson": _job_page(head=_ld_block("{this is not json")),
        "/tricky/number": _job_page(head=_ld_block(json.dumps(_posting_data(12345)))),
        "/tricky/null": _job_page(head=_ld_block(json.dumps(_posting_data(None)))),
        "/tricky/big": _job_page(head=_ld_block(json.dumps(_posting_data("x" * 2_000_000)))),
    }


class JobSiteServer:
    """假職缺網站（只聽 127.0.0.1）：每一頁的行為見 job_site_pages；/silent 收了連線不回應。"""

    def __init__(self) -> None:
        pages = job_site_pages()
        self._stopping = threading.Event()
        stopping = self._stopping
        stream_first_chunk = (
            f"<html><head><title>Acme Robotics careers</title>{_real_posting()}</head><body>"
        ).encode()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/silent":
                    stopping.wait(120)
                    return
                if self.path == "/stream":  # 內文先送出去，回應卻一直不結束
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(stream_first_chunk)
                    self.wfile.flush()
                    stopping.wait(120)
                    return
                body = pages.get(self.path)
                self.send_response(200 if body is not None else 404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                body = body if body is not None else b"<html><body>not found</body></html>"
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self._httpd.server_port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        self._httpd.shutdown()
        self._httpd.server_close()


def call_in_thread[T](task: Callable[[], T], limit: float = 60.0) -> T:
    """另開執行緒跑 task（同步的 Playwright 不能和測試自己的 Playwright 共用執行緒）；
    等不到結果就讓測試失敗，不掛住。"""
    box: list[T] = []
    errors: list[BaseException] = []

    def work() -> None:
        try:
            box.append(task())
        except BaseException as exc:  # 交回測試執行緒再丟
            errors.append(exc)

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(limit)
    assert not worker.is_alive(), f"{limit} 秒內沒有結束"
    if errors:
        raise errors[0]
    return box[0]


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
