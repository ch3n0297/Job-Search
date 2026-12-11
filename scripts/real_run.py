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
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Literal

import uvicorn
from playwright.sync_api import Locator, Page, sync_playwright
from pypdf import PdfReader

from jobapply import companies, fill, jobs, pipeline, render
from jobapply.fill import FillReport, Profile
from jobapply.llm import LLM, LLMError, demo_llm, get_llm
from jobapply.models import Company, Job
from jobapply.store import Store
from jobapply.web.app import create_app

WAIT_MS = 180_000  # 模型呼叫與讀職缺可能要十到六十秒，等待頁面的逾時給足
WIDE_WIDTH = 1100  # 平常的視窗寬度
NARROW_WIDTH = 700  # 介面最窄支援的寬度；每步另拍一張
VIEWPORT_HEIGHT = 900
# 預設只抓這三家；都要在種子名單裡
DEFAULT_COMPANIES = [("ashby", "baseten"), ("ashby", "replit"), ("ashby", "modal")]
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
    parser.add_argument("--boards", help="只抓這幾家，例如 ashby:replit,greenhouse:vercel")
    parser.add_argument("--all", action="store_true", help="抓完整的種子名單")
    parser.add_argument("--offline", action="store_true", help="全部用假的，不連網路")
    parser.add_argument("--headed", action="store_true", help="開有畫面的瀏覽器")
    args = parser.parse_args(argv)
    if not args.offline and args.resume is None:
        parser.error("沒有 --offline 時一定要給 --resume（履歷 PDF 的路徑）")
    if args.resume is not None and not args.resume.is_file():
        parser.error(f"找不到履歷檔：{args.resume}")
    if args.all and args.boards:
        parser.error("--all 和 --boards 只能擇一")
    return args


def boards_to_companies(text: str) -> list[Company]:
    """「來源:代號,來源:代號」轉成公司；名稱用代號首字大寫。"""
    found = []
    for item in text.split(","):
        source, sep, board = item.strip().partition(":")
        if not sep:
            raise ValueError(f"格式不對（要 來源:代號）：{item!r}")
        row = {"source": source, "board": board, "name": board.capitalize()}
        found.append(Company.model_validate(row))
    return found


def companies_from(args: argparse.Namespace) -> list[Company]:
    seed = companies.load_seed()
    if args.all:
        return seed
    if args.boards:
        return boards_to_companies(args.boards)
    by_key = {(c.source, c.board): c for c in seed}
    return [by_key[key] for key in DEFAULT_COMPANIES]


def offline_fetcher(source: str, board: str) -> list[Job]:
    """每個看板兩則技能相符的，兩則職稱帶 engineer 但內容不相干的（粗篩留下、打分擋掉）。"""

    def job(title: str, description: str) -> Job:
        return Job(
            id=f"{source}:{board}:{title}",
            source="greenhouse",
            company=board.capitalize(),
            title=title,
            location="San Francisco, CA",
            url=f"https://example.com/{board}/{title}",
            description=description,
        )

    fits = "We build things with React and Python."
    return [
        job("Product Designer", fits),
        job("Backend Engineer", fits),
        job("Field Engineer", "Repair cooling equipment at customer sites."),
        job("Support Engineer", "Answer phone calls from retail customers."),
    ]


def render_in_thread(markdown: str, path: Path) -> Path:
    """Playwright 的同步 API 不能和另一個同步 Playwright 同在一個執行緒，所以另開執行緒產 PDF。"""
    result: list[Path] = []
    worker = threading.Thread(
        target=lambda: result.append(render.to_pdf(render.to_html(markdown), path))
    )
    worker.start()
    worker.join()
    return result[0]


class FetchClock:
    """記下所有抓取呼叫從第一個開始到最後一個結束的時間。"""

    def __init__(self, fetcher: Callable[[str, str], list[Job]]) -> None:
        self._fetcher = fetcher
        self._lock = threading.Lock()
        self._first: float | None = None
        self._last: float | None = None

    def __call__(self, source: str, board: str) -> list[Job]:
        with self._lock:
            if self._first is None:
                self._first = time.monotonic()
        try:
            return self._fetcher(source, board)
        finally:
            with self._lock:
                self._last = time.monotonic()

    def seconds(self) -> float:
        with self._lock:
            return 0.0 if self._first is None or self._last is None else self._last - self._first


class Session:
    """走完五步所需的狀態；每個 step_* 回傳要寫進 transcript 的行。"""

    def __init__(
        self, page: Page, base: str, args: argparse.Namespace, out: Path, clock: FetchClock
    ) -> None:
        self.page = page
        self.base = base
        self.args = args
        self.out = out
        self.clock = clock
        self.resume_pdf: Path = args.resume
        self.form: FakeForm | None = None
        self.reports: list[FillReport] = []
        self.app_id = ""
        self.store: Store | None = None

    def wait_outcome(self, ok_selector: str) -> None:
        """等成功的畫面或錯誤橫幅其中一個出現；錯誤橫幅就丟 StepError。"""
        page = self.page
        # 頁面層級的錯誤橫幅是 main 的直接子元素；修改卡片裡的違規說明不算
        error = page.locator("main > .banner.error")
        error.or_(page.locator(ok_selector)).first.wait_for(timeout=WAIT_MS)
        if error.count():
            raise StepError(f"頁面顯示錯誤：{' '.join(error.first.inner_text().split())}")

    def shoot(self, name: str, lines: list[str]) -> None:
        """存一張 1100 寬的整頁截圖，再存一張 700 寬的；700 寬時橫向超出就記在 lines。"""
        page = self.page
        page.screenshot(path=self.out / f"{name}.png", full_page=True)
        page.set_viewport_size({"width": NARROW_WIDTH, "height": VIEWPORT_HEIGHT})
        try:
            page.wait_for_timeout(300)  # 等版面重排穩定
            page.screenshot(path=self.out / f"{name}-700.png", full_page=True)
            width = page.evaluate("document.documentElement.scrollWidth")
            if width > NARROW_WIDTH:
                lines.append(f"- 700 寬時頁面橫向超出：{width}")
        finally:
            page.set_viewport_size({"width": WIDE_WIDTH, "height": VIEWPORT_HEIGHT})

    def step_resume(self) -> list[str]:
        page = self.page
        page.goto(f"{self.base}/resume")
        page.locator("input[type=file]").set_input_files(str(self.resume_pdf))
        page.get_by_role("button", name="匯入 PDF").click()
        self.wait_outcome(".banner.warn")
        notes = [" ".join(p.split()) for p in page.locator(".banner.warn p").all_inner_texts()]
        markdown = page.locator("textarea[name=markdown]").input_value()
        added = [n for n in notes if n.startswith("整理後多出來的詞")]
        missing = [n for n in notes if n.startswith("整理後不見的詞")]
        lines = [
            f"- 操作：上傳 `{self.resume_pdf}`，按「匯入 PDF」。",
            f"- 匯入警告：多出來的詞 {len(added)} 條、不見的詞 {len(missing)} 條。",
            *[f"  - {note}" for note in added + missing],
            f"- 整理出的 Markdown：{len(markdown)} 字元；開頭 {quote(markdown, 300)}",
        ]
        self.shoot("01-匯入履歷", lines)
        if self.args.offline:
            # 示範用的假模型只會把整份文字放進 Summary，沒有條列可改；換成樣本 Markdown 才走得完
            page.locator("textarea[name=markdown]").fill(OFFLINE_RESUME)
            lines.append("- 離線模式：假模型整理不出條列，校對時把編輯框換成樣本 Markdown。")
        page.get_by_role("button", name="儲存公版履歷").click()
        self.wait_outcome("text=已儲存公版履歷。")
        lines.append("- 操作：按「儲存公版履歷」，看到「已儲存公版履歷。」。")
        return lines

    def describe_rows(self, rows: Locator) -> list[str]:
        """結果頁清單的每一列：公司與地點、職稱、分數、理由、落差。"""
        lines = []
        for i in range(rows.count()):
            row = rows.nth(i)
            # 收合的面板 inner_text 是空的，所以全部用 text_content
            fields = [
                (row.locator(sel).text_content() or "").removeprefix("・")
                for sel in (
                    ".match-meta",
                    ".match-title",
                    ".match-scores",
                    ".match-reason p",
                    ".match-gap p",
                )
            ]
            lines.append(f"  - {' ／ '.join(' '.join(field.split()) for field in fields)}")
        return lines

    def step_run(self) -> list[str]:
        page = self.page
        assert self.store is not None
        page.goto(self.base)
        page.get_by_role("button", name="找適合我的職缺").click()
        self.wait_outcome("#run-done")  # 執行中的頁面每兩秒自己重新整理
        state = pipeline.load_state(self.store)
        rows = self.store.list_companies(enabled_only=True)
        failed = [row for row in rows if row.last_error]
        passed = page.locator("#passed .match")
        blocked = page.locator("#blocked .match")
        lines = [
            "- 操作：回首頁按「找適合我的職缺」（用公司名單裡啟用的公司），等結果頁出現。",
            f"- 抓了 {len(rows)} 家公司、{len(failed)} 家失敗，"
            f"抓取花了 {self.clock.seconds():.1f} 秒",
            f"- 公司名單抓回 {state.fetched} 則、符合地點與簽證條件 {state.candidates} 則、"
            f"進粗篩 {state.shortlisted} 則",
            f"- 模型打分 {state.scored} 則、通過 {state.passed} 則、"
            f"新建修改提案 {len(state.tailored)} 份",
            f"- 失敗：{len(state.failures)} 件",
            *[f"  - {failure}" for failure in state.failures],
            f"- 結果頁通過的清單 {passed.count()} 列：",
            *self.describe_rows(passed),
        ]
        self.shoot("02-通過的清單", lines)
        page.locator("#blocked summary").click()
        lines += [f"- 展開「看被擋掉的」：{blocked.count()} 列：", *self.describe_rows(blocked)]
        self.shoot("02-被擋掉的", lines)
        if passed.count() == 0:
            raise StepError("這一輪沒有職缺通過，沒有可審查的修改。可以換 --boards 再試。")
        return lines

    def step_edits(self) -> list[str]:
        page = self.page
        page.locator("#passed").get_by_role("link", name="審查修改").first.click()
        # 沒有任何修改時，申請頁直接停在步驟四，所以兩個區塊任一個出現都算建好了
        self.wait_outcome("#edits, #pdf")
        self.app_id = page.url.rsplit("/", 1)[1].split("#")[0].split("?")[0]
        heading = page.locator("h1").first.inner_text().strip()
        lines = [f"- 操作：在結果頁第一則按「審查修改」，打開申請 `{self.app_id}`（{heading}）。"]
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
        self.shoot("03-確認修改", lines)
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
        self.shoot("04-產生PDF", lines)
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
        self.shoot("05-填申請表", lines)
        return lines


STEPS = [
    ("01", "步驟一：匯入公版履歷", "step_resume"),
    ("02", "步驟二：找適合我的職缺", "step_run"),
    ("03", "步驟三：確認修改", "step_edits"),
    ("04", "步驟四：產生 PDF", "step_pdf"),
    ("05", "步驟五：填申請表", "step_fill"),
]


def choose_llm(args: argparse.Namespace, role: Literal["write", "screen"] = "write") -> LLM:
    return demo_llm() if args.offline else get_llm(args.llm, role)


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
        screen_llm = choose_llm(args, "screen")
    except LLMError as exc:
        transcript.add("失敗：選模型後端", [f"- 錯誤：{exc}"])
        return 1
    try:
        seed = companies_from(args)
    except ValueError as exc:
        transcript.add("失敗：公司名單", [f"- 錯誤：{exc}"])
        return 1
    transcript.add(
        "執行資訊",
        [
            f"- 時間：{datetime.now().isoformat(timespec='seconds')}",
            f"- 模式：{'離線（假模型、假看板、自產履歷）' if args.offline else '真的'}",
            f"- 模型後端：{type(llm).__name__}（{llm.name}）",
            f"- 打分的模型：{type(screen_llm).__name__}（{screen_llm.name}）",
            f"- 履歷：{args.resume or '（離線自產的樣本）'}",
            f"- 公司名單：{len(seed)} 家（{', '.join(f'{c.source}:{c.board}' for c in seed[:10])}"
            f"{'…' if len(seed) > 10 else ''}）",
            f"- 瀏覽器：{'有畫面' if args.headed else 'headless'}；輸出：{out}",
        ],
    )
    store = Store(out / "run.sqlite")
    try:
        return drive(args, (llm, screen_llm), store, transcript, seed)
    finally:
        store.close()


def drive(
    args: argparse.Namespace,
    llms: tuple[LLM, LLM],
    store: Store,
    transcript: Transcript,
    seed: list[Company],
) -> int:
    out: Path = args.out
    reports: list[FillReport] = []

    def filler(url: str, profile: Profile, pdf_path: str | None) -> FillReport:
        shot = str(out / "05-fake-form.png")
        report = fill.fill(url, profile, pdf_path, headless=not args.headed, screenshot=shot)
        reports.append(report)
        return report

    clock = FetchClock(offline_fetcher if args.offline else jobs.fetch)
    llm, screen_llm = llms
    app = create_app(
        store, llm, out / "data", fetcher=clock, filler=filler, screen_llm=screen_llm, seed=seed
    )
    with FakeForm() as form, LiveApp(app) as live, sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not args.headed)
        try:
            context = browser.new_context(viewport={"width": WIDE_WIDTH, "height": VIEWPORT_HEIGHT})
            # 導覽不擋住流程；沙盒 iframe 讀 localStorage 會丟錯，所以要包起來
            context.add_init_script("try { localStorage.setItem('guide-seen', '1'); } catch (e) {}")
            page = context.new_page()
            page.set_default_timeout(30_000)
            session = Session(page, live.url, args, out, clock)
            session.form = form
            session.reports = reports
            session.store = store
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
