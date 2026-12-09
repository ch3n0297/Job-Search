"""真實流程紀錄腳本：用瀏覽器操作本機介面走完五個步驟，逐步截圖並寫下紀錄。

真的模式：真的履歷 PDF、真的職缺端點、真的模型；--offline 則全部換成假的（給 CI 與測試用）。
填表的對象只有腳本自己在 127.0.0.1 開的假申請表；腳本不接受外部的申請表網址，
也不會按假申請表的送出鍵或「解除保護」。

用法：
    uv run python scripts/real_run.py --resume 履歷.pdf --out runs/first
    uv run python scripts/real_run.py --offline --out /tmp/real-run-demo

離開碼：0 全部走完且假申請表沒收到任何 POST；1 某一步失敗；3 假申請表收到了 POST。
"""

import argparse
import io
import re
import socket
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import uvicorn
from playwright.sync_api import Page, sync_playwright
from pypdf import PdfReader

from jobapply import fill, jobs, render
from jobapply.boards import DEFAULT_BOARDS, parse_boards
from jobapply.fill import FillReport, Profile
from jobapply.llm import LLM, LLMError, demo_llm, get_llm
from jobapply.models import Job
from jobapply.store import Store
from jobapply.web.app import create_app

WAIT_MS = 180_000  # 模型呼叫與讀看板可能要十到六十秒，等待頁面的逾時給足
DEFAULT_BOARD_COUNT = 3
TEST_PROFILE = Profile(
    first_name="Test",
    last_name="User",
    email="test@example.com",
    phone="555-0100",
    linkedin="https://linkedin.example/test-user",
    github="https://github.example/test-user",
    website="https://test-user.example",
    location="San Francisco, CA",
)
FORM_HTML = b"""<!doctype html>
<html><head><meta charset="utf-8"><title>Fake apply form</title></head>
<body>
<form method="post" action="/submit" enctype="multipart/form-data">
  <label for="fn">First Name</label><input id="fn" type="text" name="first_name">
  <label for="ln">Last Name</label><input id="ln" type="text" name="last_name">
  <label for="em">Email</label><input id="em" type="email" name="email">
  <label for="ph">Phone</label><input id="ph" type="tel" name="phone">
  <label for="li">LinkedIn Profile</label><input id="li" type="url" name="linkedin">
  <label for="cv">Resume/CV</label><input id="cv" type="file" name="resume">
  <input type="text" name="referral" placeholder="How did you hear about us?">
  <button type="submit">Submit Application</button>
</form>
</body></html>
"""
OFFLINE_RESUME = """# Jane Doe

jane@example.com

## Experience

### Acme Corp

- Built a dashboard using React.
- Maintained internal services with Python.
- Wrote documentation for new hires.
"""


class StepError(Exception):
    """某一步沒走通；訊息會寫進 transcript。"""


@dataclass
class FakeForm:
    """本機假申請表：GET 回固定表單，POST 只計數。"""

    posts: int = 0
    url: str = ""
    _httpd: HTTPServer | None = field(default=None, repr=False)

    def __enter__(self) -> "FakeForm":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(FORM_HTML)))
                self.end_headers()
                self.wfile.write(FORM_HTML)

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.posts += 1
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args) -> None:
                pass

        self._httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_port}/"
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()


class LiveApp:
    """在背景執行緒跑的 Web 服務，離開時確實停掉。"""

    def __init__(self, app) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self.server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        self.thread = threading.Thread(
            target=self.server.run, kwargs={"sockets": [self.sock]}, daemon=True
        )

    def __enter__(self) -> "LiveApp":
        self.thread.start()
        deadline = time.monotonic() + 15
        while not self.server.started:
            if time.monotonic() > deadline:
                raise StepError("Web 服務沒有在 15 秒內啟動")
            time.sleep(0.02)
        return self

    def __exit__(self, *exc) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=15)
        self.sock.close()


class Transcript:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.write_text("", encoding="utf-8")

    def add(self, title: str, lines: list[str]) -> None:
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(f"## {title}\n\n" + "\n".join(lines) + "\n\n")

    def raw(self, text: str) -> None:
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(text + "\n\n")


def quote(text: str, limit: int | None = None) -> str:
    text = " ".join(text.split())
    return f"`{text[:limit]}{'…' if limit and len(text) > limit else ''}`" if text else "（空）"


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="走完五個步驟並記錄每一步看到什麼")
    parser.add_argument("--resume", type=Path, help="履歷 PDF（--offline 可省略）")
    parser.add_argument("--out", type=Path, required=True, help="紀錄與截圖放這裡")
    parser.add_argument("--llm", default="auto", choices=["auto", "api", "cli", "fake"])
    parser.add_argument("--boards", help="看板清單，例如 ashby:replit,greenhouse:vercel")
    parser.add_argument("--keyword", default="engineer", help="選職稱含這個詞的第一則職缺")
    parser.add_argument("--offline", action="store_true", help="全部用假的，不連網路")
    parser.add_argument("--headed", action="store_true", help="開有畫面的瀏覽器")
    args = parser.parse_args(argv)
    if not args.offline and args.resume is None:
        parser.error("沒有 --offline 時一定要給 --resume（履歷 PDF 的路徑）")
    if args.resume is not None and not args.resume.is_file():
        parser.error(f"找不到履歷檔：{args.resume}")
    return args


def boards_from(args: argparse.Namespace) -> list[tuple[str, str]]:
    if args.boards:
        return parse_boards(args.boards.replace(",", "\n"))
    return DEFAULT_BOARDS[:DEFAULT_BOARD_COUNT]


def offline_fetcher(source: str, board: str) -> list[Job]:
    def job(title: str) -> Job:
        return Job(
            id=f"{source}:{board}:{title}",
            source="greenhouse",
            company=board.capitalize(),
            title=title,
            location="San Francisco, CA",
            url=f"https://example.com/{board}/{title}",
            description="We build things with React and Python.",
        )

    return [job("Product Designer"), job("Backend Engineer")]


def render_in_thread(markdown: str, path: Path) -> Path:
    """Playwright 的同步 API 不能和另一個同步 Playwright 同在一個執行緒，所以另開執行緒產 PDF。"""
    result: list[Path] = []
    worker = threading.Thread(
        target=lambda: result.append(render.to_pdf(render.to_html(markdown), path))
    )
    worker.start()
    worker.join()
    return result[0]


class Session:
    """走完五步所需的狀態；每個 step_* 回傳要寫進 transcript 的行。"""

    def __init__(self, page: Page, base: str, args: argparse.Namespace, out: Path) -> None:
        self.page = page
        self.base = base
        self.args = args
        self.out = out
        self.resume_pdf: Path = args.resume
        self.form: FakeForm | None = None
        self.reports: list[FillReport] = []
        self.app_id = ""
        self.job_row = page.locator("tbody tr")  # 步驟二選中職缺後會換成那一列

    def wait_outcome(self, ok_selector: str) -> None:
        """等成功的畫面或錯誤橫幅其中一個出現；錯誤橫幅就丟 StepError。"""
        page = self.page
        # 頁面層級的錯誤橫幅是 main 的直接子元素；修改卡片裡的違規說明不算
        error = page.locator("main > .banner.error")
        error.or_(page.locator(ok_selector)).first.wait_for(timeout=WAIT_MS)
        if error.count():
            raise StepError(f"頁面顯示錯誤：{' '.join(error.first.inner_text().split())}")

    def step_resume(self) -> list[str]:
        page = self.page
        page.goto(f"{self.base}/resume")
        page.locator("input[type=file]").set_input_files(str(self.resume_pdf))
        page.get_by_role("button", name="匯入 PDF").click()
        self.wait_outcome(".banner.warn")
        notes = [" ".join(p.split()) for p in page.locator(".banner.warn p").all_inner_texts()]
        markdown = page.get_by_role("textbox").input_value()
        added = [n for n in notes if n.startswith("整理後多出來的詞")]
        missing = [n for n in notes if n.startswith("整理後不見的詞")]
        lines = [
            f"- 操作：上傳 `{self.resume_pdf}`，按「匯入 PDF」。",
            f"- 匯入警告：多出來的詞 {len(added)} 條、不見的詞 {len(missing)} 條。",
            *[f"  - {note}" for note in added + missing],
            f"- 整理出的 Markdown：{len(markdown)} 字元；開頭 {quote(markdown, 300)}",
        ]
        page.screenshot(path=self.out / "01-匯入履歷.png", full_page=True)
        if self.args.offline:
            # 示範用的假模型只會把整份文字放進 Summary，沒有條列可改；換成樣本 Markdown 才走得完
            page.get_by_role("textbox").fill(OFFLINE_RESUME)
            lines.append("- 離線模式：假模型整理不出條列，校對時把編輯框換成樣本 Markdown。")
        page.get_by_role("button", name="儲存公版履歷").click()
        self.wait_outcome("text=已儲存公版履歷。")
        lines.append("- 操作：按「儲存公版履歷」，看到「已儲存公版履歷。」。")
        return lines

    def step_jobs(self) -> list[str]:
        page = self.page
        boards = boards_from(self.args)
        keyword = self.args.keyword
        page.goto(f"{self.base}/jobs")
        board_text = ", ".join(f"{s}:{b}" for s, b in boards)
        page.get_by_label("看板清單").fill("\n".join(f"{s}:{b}" for s, b in boards))
        page.get_by_label("職稱關鍵字").fill(keyword)
        page.get_by_role("button", name="找職缺").click()
        self.wait_outcome(".banner.ok")
        summary = " ".join(page.locator(".banner.ok").first.inner_text().split())
        failures = [" ".join(t.split()) for t in page.locator(".banner.warn li").all_inner_texts()]
        rows = page.locator("tbody tr")
        count = rows.count()
        if count == 0:
            raise StepError(
                f"看板讀完後沒有任何職缺（{summary}）。可以換 --boards 或改 --keyword 再試。"
            )
        cells = [rows.nth(i).locator("td").all_inner_texts() for i in range(count)]
        chosen = next((i for i, c in enumerate(cells) if keyword.lower() in c[1].lower()), 0)
        company, title, location = (cells[chosen][i].strip() for i in range(3))
        matched = keyword.lower() in title.lower()
        link = rows.nth(chosen).get_by_role("link", name="原文")
        url = link.get_attribute("href") if link.count() else ""
        self.job_row = rows.nth(chosen)
        lines = [
            f"- 操作：看板 {board_text}，關鍵字 `{keyword}`，按「找職缺」。",
            f"- 看到：{summary}",
            f"- 看板失敗：{len(failures)} 個",
            *[f"  - {failure}" for failure in failures],
            f"- 表格共 {count} 則職缺；選中第 {chosen + 1} 則"
            + ("（職稱含關鍵字）" if matched else f"（沒有職稱含 `{keyword}` 的，改選第一則）"),
            f"  - 公司 {company}、職稱 {title}、地點 {location or '—'}",
            f"  - 原文連結：{url or '—'}（來源看連結的網域與看板代號）",
        ]
        page.screenshot(path=self.out / "02-找職缺.png", full_page=True)
        return lines

    def step_edits(self) -> list[str]:
        page = self.page
        self.job_row.get_by_role("button", name="針對這則改履歷").click()
        # 沒有任何修改時，申請頁直接停在步驟四，所以兩個區塊任一個出現都算建好了
        self.wait_outcome("#edits, #pdf")
        self.app_id = page.url.rsplit("/", 1)[1].split("#")[0].split("?")[0]
        heading = page.locator("h1").first.inner_text().strip()
        lines = [
            f"- 操作：在選中的職缺旁按「針對這則改履歷」，建立申請 `{self.app_id}`（{heading}）。"
        ]
        cards = page.locator("article.edit")
        if cards.count() == 0:
            lines.append("- 模型認為這份履歷不用為這則職缺修改（沒有任何修改），沒有可接受的項目。")
        else:
            page.get_by_role("button", name="接受所有沒問題的").click()
            page.get_by_text(re.compile("待確認 0")).wait_for(timeout=WAIT_MS)
            summary = " ".join(page.locator(".summary").inner_text().split())
            lines += ["- 操作：按「接受所有沒問題的」。", f"- 看到：{summary}"]
        for i in range(cards.count()):
            card = cards.nth(i)
            status = card.locator(".tag").inner_text().strip()
            violations = [t.strip() for t in card.locator(".banner.error li").all_inner_texts()]
            warnings = [t.strip() for t in card.locator(".banner.warn li").all_inner_texts()]
            muted = card.locator("p.muted").all_inner_texts()
            new_words = [t for t in muted if t.startswith("這條改寫新增的詞")]
            lines += [
                f"- 修改 {i + 1}：{status}",
                f"  - 原文：{quote(card.locator('.before').inner_text())}",
                f"  - 改成：{quote(card.locator('.after').inner_text())}",
                f"  - {' '.join(new_words) or '（不是改寫，沒有新增詞的資訊）'}",
                f"  - 違規：{'；'.join(violations) or '無'}",
                f"  - 警告：{'；'.join(warnings) or '無'}",
            ]
        page.screenshot(path=self.out / "03-確認修改.png", full_page=True)
        if page.locator("#edits").count():
            page.get_by_role("link", name="下一步").click()
            self.wait_outcome("#pdf")
        return lines

    def step_pdf(self) -> list[str]:
        page = self.page
        page.get_by_role("button", name="產生 PDF", exact=True).click()
        self.wait_outcome("iframe.preview")
        response = page.request.get(f"{self.base}/applications/{self.app_id}/resume.pdf")
        if response.status != 200:
            raise StepError(f"下載產出的 PDF 失敗：HTTP {response.status}")
        body = response.body()
        (self.out / "resume-tailored.pdf").write_bytes(body)
        reader = PdfReader(io.BytesIO(body))
        text = " ".join(" ".join(p.extract_text() or "" for p in reader.pages).split())
        lines = [
            "- 操作：按「產生 PDF」，等預覽出現。",
            f"- PDF：{len(reader.pages)} 頁（已存成 `resume-tailored.pdf`）",
            f"- 前 300 字：{quote(text, 300)}",
        ]
        page.screenshot(path=self.out / "04-產生PDF.png", full_page=True)
        page.get_by_role("link", name="下一步").click()
        self.wait_outcome("#fill")
        return lines

    def step_fill(self) -> list[str]:
        page = self.page
        assert self.form is not None
        profile = TEST_PROFILE
        page.get_by_label("名", exact=True).fill(profile.first_name)
        page.get_by_label("姓", exact=True).fill(profile.last_name)
        page.get_by_label("Email").fill(profile.email)
        page.get_by_label("電話").fill(profile.phone)
        page.get_by_label("LinkedIn").fill(profile.linkedin)
        page.get_by_label("GitHub").fill(profile.github)
        page.get_by_label("個人網站").fill(profile.website)
        page.get_by_label("所在地").fill(profile.location)
        # 儲存後導回的網址和現在一樣（?step=5），不能靠網址變化判斷，要等那次換頁
        with page.expect_navigation(timeout=WAIT_MS):
            page.get_by_role("button", name="儲存基本資料").click()
        page.get_by_label("申請頁網址").fill(self.form.url)
        page.get_by_role("button", name="開啟瀏覽器並填表").click()
        self.wait_outcome("h3:text-is('填寫結果')")
        report = self.reports[-1]
        lines = [
            f"- 操作：填入固定的假資料（{profile.first_name} {profile.last_name}、"
            f"{profile.email}），按「儲存基本資料」。",
            f"- 操作：申請頁網址填本機假申請表 {self.form.url}，按「開啟瀏覽器並填表」。",
            f"- 填了 {len(report.filled)} 個欄位：",
            *[f"  - {a.label}（{a.kind}）" for a in report.filled],
            f"- 跳過 {len(report.skipped)} 個：{', '.join(report.skipped) or '無'}",
            f"- 被擋下的請求：{', '.join(report.blocked_requests) or '無'}",
            f"- released：{report.released}",
            f"- 假申請表的 POST 計數：{self.form.posts}",
            f"- 填表當下的截圖：`{report.screenshot}`",
        ]
        page.screenshot(path=self.out / "05-填申請表.png", full_page=True)
        return lines


STEPS = [
    ("01", "步驟一：匯入公版履歷", "step_resume"),
    ("02", "步驟二：從看板找職缺", "step_jobs"),
    ("03", "步驟三：確認修改", "step_edits"),
    ("04", "步驟四：產生 PDF", "step_pdf"),
    ("05", "步驟五：填申請表", "step_fill"),
]


def choose_llm(args: argparse.Namespace) -> LLM:
    return demo_llm() if args.offline else get_llm(args.llm)


def run_steps(session: Session, transcript: Transcript) -> int:
    for number, title, method in STEPS:
        try:
            transcript.add(title, getattr(session, method)())
        except Exception as exc:
            detail = traceback.format_exc(limit=-3) if not isinstance(exc, StepError) else ""
            transcript.add(
                f"失敗：{title}",
                [f"- 錯誤（{type(exc).__name__}）：{exc}", f"```\n{detail}```" if detail else ""],
            )
            try:
                session.page.screenshot(path=session.out / f"{number}-失敗.png", full_page=True)
            except Exception as shot_error:
                transcript.raw(f"（連失敗畫面都截不到：{shot_error}）")
            return 1
    return 0


def run(args: argparse.Namespace) -> int:
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    transcript = Transcript(out / "transcript.md")
    try:
        llm = choose_llm(args)
    except LLMError as exc:
        transcript.add("失敗：選模型後端", [f"- 錯誤：{exc}"])
        return 1
    boards = boards_from(args)
    transcript.add(
        "執行資訊",
        [
            f"- 時間：{datetime.now().isoformat(timespec='seconds')}",
            f"- 模式：{'離線（假模型、假看板、自產履歷）' if args.offline else '真的'}",
            f"- 模型後端：{type(llm).__name__}（{llm.name}）",
            f"- 履歷：{args.resume or '（離線自產的樣本）'}",
            f"- 看板：{', '.join(f'{s}:{b}' for s, b in boards)}；關鍵字：{args.keyword}",
            f"- 瀏覽器：{'有畫面' if args.headed else 'headless'}；輸出：{out}",
        ],
    )
    store = Store(out / "run.sqlite")
    try:
        return drive(args, llm, store, transcript)
    finally:
        store.close()


def drive(args: argparse.Namespace, llm: LLM, store: Store, transcript: Transcript) -> int:
    out: Path = args.out
    reports: list[FillReport] = []

    def filler(url: str, profile: Profile, pdf_path: str | None) -> FillReport:
        shot = str(out / "05-fake-form.png")
        report = fill.fill(url, profile, pdf_path, headless=not args.headed, screenshot=shot)
        reports.append(report)
        return report

    fetcher = offline_fetcher if args.offline else jobs.fetch
    app = create_app(store, llm, out / "data", fetcher=fetcher, filler=filler)
    with FakeForm() as form, LiveApp(app) as live, sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not args.headed)
        try:
            page = browser.new_page(viewport={"width": 1100, "height": 900})
            page.set_default_timeout(30_000)
            session = Session(page, live.url, args, out)
            session.form = form
            session.reports = reports
            if args.offline and args.resume is None:
                session.resume_pdf = render_in_thread(OFFLINE_RESUME, out / "sample-resume.pdf")
            code = run_steps(session, transcript)
        finally:
            browser.close()
        if code == 0 and form.posts != 0:
            transcript.raw(f"**警告：假申請表收到了 {form.posts} 次 POST，應該是 0。**")
            return 3
        transcript.add("結果", [f"- 結束碼：{code}", f"- 假申請表的 POST 計數：{form.posts}"])
        return code


def main(argv: list[str] | None = None) -> int:
    return run(parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
