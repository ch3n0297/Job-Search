"""本機 Web 服務：把匯入、職缺、修改確認、PDF、填表接成五個步驟。

路由一律是一般的 def，讓 FastAPI 放到執行緒池跑；同步的 Playwright 不能在事件迴圈裡執行。
"""

import hashlib
import json
import re
import threading
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from playwright.sync_api import Error as PlaywrightError
from pypdf import PdfReader
from pypdf.errors import PyPdfError
from starlette.exceptions import HTTPException as StarletteHTTPException

from jobapply import companies as company_list
from jobapply import fill as fill_mod
from jobapply import (
    guard,
    jobs,
    match,
    outline,
    pagefetch,
    pageread,
    pipeline,
    render,
    resume_import,
    tailor,
)
from jobapply.companies import Fetcher
from jobapply.discover import Lister
from jobapply.fill import FillReport, Profile
from jobapply.llm import LLM, LLMError
from jobapply.models import Application, Company, Edit, Job, Pending, RunState
from jobapply.pagefetch import PageContent
from jobapply.resume_md import facts_text, parse
from jobapply.store import Store
from jobapply.web.worddiff import word_diff

_HERE = Path(__file__).parent
_PAGE_SIZE = 20
_SPONSORSHIPS = ("yes", "no", "unknown")
_LEVELS = ("all", "intern", "entry", "unmarked", "senior")
_REGIONS = ("oc", "la", "ca", "remote")
_REGION_RANK = {"oc": 0, "la": 1, "ca": 2, "remote": 3, "other": 4}
_FETCH_KEYS = ("california", "remote", "sponsorship", "keyword")
_RUN_KEYS = ("california", "remote", "sponsorship")
_FETCH_DEFAULTS: dict[str, Any] = {
    "california": True,
    "remote": True,
    "sponsorship": True,
    "keyword": "",
}
_STATUSES = ("pending", "accepted", "rejected")
_PROGRESS = {
    "draft": "草稿",
    "tailored": "已提出修改，等你確認",
    "rendered": "PDF 已產生",
    "filled": "申請表已填好",
    "submitted": "已投遞",
}
_MAX_PASTE_CHARS = 200_000
_FROM_PAGE = "從頁面讀到"  # 內文是瀏覽器讀到的（可能讀錯，所以允許改貼）
_PASTED = "自己貼的"
_CORRECTABLE = (_FROM_PAGE, _PASTED)
_BIG_STEPS = (3, 4, 5)
_STEP_LABELS = ["公版履歷", "職缺", "確認修改", "產生 PDF", "填申請表"]
_NEED_RESUME = "請先在步驟一存好公版履歷"
_STALE_TEXT = "職缺資料超過一天沒更新（或還沒更新過），挑職缺改履歷之前建議先按『更新職缺』。"
_BAD_COMPANY = "公司代號只能用英數、點、底線、連字號，來源要是 greenhouse、lever、ashby 其中一個。"
_HARD_VIOLATION = "這條修改加進了你履歷裡沒有的內容，不能接受"

PdfRenderer = Callable[[str, Path], Path]
Filler = Callable[[str, Profile, str | None], FillReport]
Spawn = Callable[[Callable[[], None]], None]
Reader = Callable[[str], PageContent | dict[str, Any]]


class UserError(Exception):
    """要顯示在頁面橫幅上的錯誤；extra 是重畫頁面時要保留的輸入。"""

    def __init__(
        self, message: str, status: int = 400, back: str | None = None, **extra: Any
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.back = back  # 要在哪個頁面顯示；None 就是目前請求的頁面
        self.extra = extra


def wait_until_closed(page: Any) -> None:
    """停在使用者面前，直到他自己關掉分頁。"""
    page.wait_for_event("close", timeout=0)


def default_filler(url: str, profile: Profile, pdf_path: str | None) -> FillReport:
    return fill_mod.fill(url, profile, pdf_path, headless=False, on_ready=wait_until_closed)


def default_reader(url: str) -> PageContent | dict[str, Any]:
    return pageread.read_page(url)


def spawn_thread(task: Callable[[], None]) -> None:
    """一輪要跑幾十秒，開一條 daemon 執行緒去跑，請求馬上回應。"""
    threading.Thread(target=task, daemon=True).start()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _stale(last: str | None, now: str) -> bool:
    """職缺從沒更新過、或上次更新比現在早超過 24 小時（剛好 24 小時不算）。"""
    if last is None:
        return True
    return datetime.fromisoformat(now) - datetime.fromisoformat(last) > timedelta(hours=24)


def _filter_companies(companies: list[Company], q: str, only: str) -> list[Company]:
    """關鍵字不分大小寫，比對名稱、代號、標籤任一；only 是 enabled／disabled，其他值當作沒填。"""
    needle = q.strip().lower()
    return [
        c
        for c in companies
        if (not needle or any(needle in f.lower() for f in (c.name, c.board, *c.tags)))
        and (only != "enabled" or c.enabled)
        and (only != "disabled" or not c.enabled)
    ]


def _companies_url(q: str, only: str) -> str:
    kept = {key: value for key, value in (("q", q), ("only", only)) if value}
    return "/companies?" + urlencode(kept) if kept else "/companies"


def _describe(exc: Exception) -> tuple[str, int]:
    """例外 -> (橫幅上的一句話, 回應碼)。StructureError 是 ValueError 的子類別，要先判斷。"""
    if isinstance(exc, UserError):
        return exc.message, exc.status
    if isinstance(exc, LLMError):
        return f"模型呼叫失敗：{exc}", 502
    if isinstance(exc, tailor.StaleEditError):
        return "公版履歷在提案之後被改過，請回到職缺頁重新產生修改。", 409
    if isinstance(exc, tailor.StructureError):
        return "這組修改會改變履歷的段落結構，請拒絕有問題的那一條。", 409
    if isinstance(exc, PyPdfError):
        return "這個 PDF 讀不出來，請換一個檔案。", 400
    if isinstance(exc, PlaywrightError):
        return f"瀏覽器操作失敗：{exc}", 502
    if isinstance(exc, RequestValidationError):
        return "表單內容不完整，請回上一頁重填。", 400
    if isinstance(exc, StarletteHTTPException):
        text = "找不到這個頁面。" if exc.status_code == 404 else "不支援這個操作。"
        return text, exc.status_code
    return f"輸入不對：{exc}", 400


def _summary(edits: list[Edit]) -> dict[str, int]:
    return {
        "total": len(edits),
        "accepted": sum(e.status == "accepted" for e in edits),
        "rejected": sum(e.status == "rejected" for e in edits),
        "pending": sum(e.status == "pending" and not e.violations for e in edits),
        "blocked": sum(e.status == "pending" and bool(e.violations) for e in edits),
    }


def _error_step(path: str) -> int | None:
    """出錯時要顯示哪個大步驟；None 就照預設規則。"""
    if path.endswith("/render"):
        return 4
    return 5 if path.endswith(("/fill", "/submitted")) else None


def _pdf_pages(path: Path) -> int | None:
    """PDF 的頁數；讀不出來就是 None。"""
    try:
        return len(PdfReader(path).pages)
    except (PyPdfError, OSError):
        return None


def _check(key: str, label: str, state: str, detail: str = "") -> dict[str, str]:
    return {"key": key, "label": label, "state": state, "detail": detail}


def _sequence(checks: list[dict[str, str]]) -> list[dict[str, str]]:
    """第一個還沒完成的（todo）是 current；做完的（done、warn）維持原樣。"""
    first = next((c for c in checks if c["state"] == "todo"), None)
    return [c | {"state": "current"} if c is first else c for c in checks]


def _progress_text(checks: list[dict[str, str]]) -> str:
    finished = sum(c["state"] in ("done", "warn") for c in checks)
    return f"完成 {finished}／{len(checks)}"


def _pages_check(has_pdf: bool, pages: int | None, source_pages: int | None) -> dict[str, str]:
    label = "檢查頁數"
    if not has_pdf:
        return _check("pages", label, "todo")
    if pages is None:
        return _check("pages", label, "warn", "讀不出頁數，請自己打開預覽確認。")
    if source_pages is None:
        return _check("pages", label, "done", f"產出 {pages} 頁")
    if pages > source_pages:
        detail = (
            f"產出 {pages} 頁，公版只有 {source_pages} 頁。可以回步驟三少接受幾條修改，再重新產生。"
        )
        return _check("pages", label, "warn", detail)
    if pages == source_pages:
        return _check("pages", label, "done", f"產出 {pages} 頁，和公版一樣")
    return _check("pages", label, "done", f"產出 {pages} 頁，公版 {source_pages} 頁")


def render_checks(item: Application, source_pages: int | None) -> list[dict[str, str]]:
    """步驟四的小 checkpoint。"""
    summary = _summary(item.edits)
    has_pdf = item.pdf_path is not None
    if summary["pending"]:
        decided = _check(
            "decided", "每條修改都已決定", "todo", f"還有 {summary['pending']} 條待確認"
        )
    else:
        detail = (
            f"已接受 {summary['accepted']} 條、已拒絕 {summary['rejected']} 條、"
            f"不能接受 {summary['blocked']} 條"
        )
        decided = _check("decided", "每條修改都已決定", "done", detail)
    done_if_pdf = "done" if has_pdf else "todo"
    return _sequence(
        [
            decided,
            _check(
                "applied",
                "套用修改並檢查履歷結構",
                done_if_pdf,
                f"套用了 {summary['accepted']} 條修改" if has_pdf else "",
            ),
            _check("rendered", "排版成 PDF", done_if_pdf),
            _pages_check(has_pdf, item.pdf_pages, source_pages),
            _check("preview", "預覽與下載", done_if_pdf),
        ]
    )


def fill_checks(
    item: Application, profile: Profile, report: FillReport | None
) -> list[dict[str, str]]:
    """步驟五的小 checkpoint。"""
    names = {"first_name": "名", "last_name": "姓", "email": "Email"}
    missing = [label for field, label in names.items() if not getattr(profile, field)]
    profile_check = (
        _check("profile", "基本資料", "todo", "還缺：" + "、".join(missing))
        if missing
        else _check("profile", "基本資料", "done")
    )
    opened = _check("opened", "開啟申請頁並填欄位", "todo")
    resume = _check("resume", "附上履歷", "todo")
    released = _check("released", "你檢查內容並解除保護", "todo")
    if report is not None:
        opened = _check(
            "opened",
            opened["label"],
            "done",
            f"填了 {len(report.filled)} 個欄位，跳過 {len(report.skipped)} 個",
        )
        attached = any(action.kind == "file" for action in report.filled)
        resume = _check(
            "resume",
            resume["label"],
            "done" if attached else "warn",
            "" if attached else "沒有附上履歷檔，請在視窗裡自己選一次。",
        )
        if report.released:
            released = _check("released", released["label"], "done")
        else:
            released["detail"] = "這次沒有解除保護，沒有送出任何東西。"
    if item.submitted_at:
        stamp = item.submitted_at.replace("T", " ")
        submitted = _check("submitted", "你送出後標記已投遞", "done", f"已在 {stamp} 標記投遞")
    else:
        submitted = _check("submitted", "你送出後標記已投遞", "todo")
    return _sequence([profile_check, opened, resume, released, submitted])


_classes: dict[tuple[str, str, bool, bytes], tuple[str, str, bool]] = {}
_CLASS_LIMIT = 200_000


def _classify(job: Job) -> tuple[str, str, bool]:
    """(資歷, 地區, 是否資深)。結果只跟職稱、地點、remote、內文有關，鍵含內文的雜湊。"""
    digest = hashlib.blake2b(job.description.encode(), digest_size=16).digest()
    key = (job.title, job.location, job.remote, digest)
    found = _classes.get(key)
    if found is None:
        if len(_classes) >= _CLASS_LIMIT:
            _classes.clear()
        found = (jobs.job_level(job), jobs.region(job), jobs.is_experienced(job))
        _classes[key] = found
    return found


def _level_ok(level: str, kind: tuple[str, str, bool]) -> bool:
    if level == "all":
        return True
    return kind[0] == level if level else not kind[2]


def _filter_jobs(
    jobs: list[Job],
    q: str,
    company: str,
    sponsorship: str,
    remote: bool,
    level: str = "",
    region: str = "",
) -> list[Job]:
    """關鍵字不分大小寫，比對公司、職稱、地點任一；其餘條件空字串或 False 就是沒填。

    level 空字串是不含資深，all 才是全部；結果依地區排序，同一區維持原本的先後。
    """
    needle = q.strip().lower()
    kept = []
    for job in jobs:
        if (
            (not needle or any(needle in f.lower() for f in (job.company, job.title, job.location)))
            and (not company or job.company == company)
            and (not sponsorship or job.sponsorship == sponsorship)
            and (not remote or job.remote)
        ):
            kind = _classify(job)
            if _level_ok(level, kind) and (not region or kind[1] == region):
                kept.append((_REGION_RANK[kind[1]], job))
    kept.sort(key=lambda pair: pair[0])
    return [job for _, job in kept]


def _paginate[T](items: list[T], page: int, size: int) -> tuple[list[T], int, int]:
    """回傳 (這一頁的項目, 夾到合法範圍的頁碼, 總頁數)；沒有項目時也算一頁。"""
    pages = max(1, -(-len(items) // size))
    page = min(max(page, 1), pages)
    return items[(page - 1) * size : page * size], page, pages


def _page_number(text: str) -> int:
    try:
        return int(text)
    except ValueError:
        return 1


def _in_input(completed: str, profile: Profile) -> bool:
    """「欄位：原文 → 存下的值」這一筆，欄位的輸入框現在是不是正好就是存下的值。"""
    field, _, rest = completed.partition("：")
    stored = rest.rpartition(" → ")[2]
    return getattr(profile, field, None) == stored


def _safe_next(target: str) -> str:
    """只接受本站內的路徑，避免被拿來轉到別的網站。"""
    return target if target.startswith("/") and not target.startswith("//") else "/"


def _list_path(target: str) -> str:
    """要回到的清單頁：本站路徑，而且是 /jobs 或 /jobs?…；其他一律當作 /jobs。"""
    safe = _safe_next(target)
    return safe if safe == "/jobs" or safe.startswith("/jobs?") else "/jobs"


def _list_options(path: str) -> dict[str, Any]:
    """清單頁網址（/jobs?…）上的篩選與頁碼，轉成 jobs_page 的參數。"""
    query = {key: values[0] for key, values in parse_qs(urlsplit(path).query).items()}
    return {
        "q": query.get("q", ""),
        "company": query.get("company", ""),
        "sponsorship": query.get("sponsorship", ""),
        "remote": query.get("remote") == "1",
        "level": query.get("level", ""),
        "region": query.get("region", ""),
        "page": _page_number(query.get("page", "")),
    }


def _read_failed(reason: str) -> dict[str, str]:
    return {"content_status": "error", "content_note": f"頁面讀取失敗：{reason}"}


def _reader_answer(answer: object) -> PageContent | dict[str, Any]:
    """邊界：reader 只准回 PageContent，或剛好兩個鍵（content_status、content_note）的 dict，
    狀態是 no_data 或 error、備註是字串。其他的（多了 id、description 的 dict 等）一律當出錯。"""
    if isinstance(answer, PageContent):
        return answer
    if (
        isinstance(answer, dict)
        and set(answer) == {"content_status", "content_note"}
        and answer["content_status"] in ("no_data", "error")
        and isinstance(answer["content_note"], str)
    ):
        return dict(answer)
    return _read_failed("回傳的形狀不對")


def _without_old_derived(job: Job) -> Job:
    """改貼之前，把從舊內文推出來的欄位清掉，讓新內文重算：薪資一律清空；簽證贊助只在
    它正好等於舊內文推出來的值時才設回 unknown（否則是清單給的，保留）。"""
    if not job.description:
        return job
    cleared: dict[str, Any] = {"salary_min": None, "salary_max": None, "salary_text": ""}
    if job.sponsorship == jobs.detect_sponsorship(job.description):
        cleared["sponsorship"] = "unknown"
    return job.model_copy(update=cleared)


def _refuse(message: str, next_path: str, status: int = 400, **extra: Any) -> UserError:
    """讀內文、貼內文被拒絕：錯誤頁要重畫她原本在看的那一頁清單。"""
    return UserError(message, status, here=_list_path(next_path), **extra)


def create_app(
    store: Store,
    llm: LLM,
    data_dir: Path,
    *,
    fetcher: Fetcher = jobs.fetch,
    pdf_renderer: PdfRenderer = render.to_pdf,
    filler: Filler | None = None,
    screen_llm: LLM | None = None,
    spawn: Spawn = spawn_thread,
    seed: list[Company] | None = None,
    lister: Lister | None = None,
    reader: Reader | None = None,
) -> FastAPI:
    store.seed_companies(company_list.load_seed() if seed is None else seed)
    run_filler = filler or default_filler
    screener = screen_llm or llm
    run_lock = threading.Lock()
    read_lock = threading.Lock()
    run_reader = reader or default_reader
    interrupted = pipeline.load_state(store)
    if interrupted.status == "running":  # 上次程式被關掉，這一輪不會再有人收尾
        failed = interrupted.model_copy(
            update={"status": "failed", "error": "上次執行被中斷，請再按一次"}
        )
        pipeline.save_state(store, failed)
    app = FastAPI(title="履歷小幫手")
    app.mount("/static", StaticFiles(directory=_HERE / "static"), name="static")
    templates = Jinja2Templates(directory=_HERE / "templates")

    def show(
        request: Request, name: str, current: int, context: dict[str, Any], status: int = 200
    ) -> Response:
        return templates.TemplateResponse(
            request,
            name,
            {"current": current, "steps": _steps(current, context.get("application")), **context},
            status_code=status,
        )

    def _steps(current: int, application: Application | None) -> list[dict[str, Any]]:
        done = {1: store.get_resume() is not None, 2: bool(store.list_jobs())}
        base = f"/applications/{application.id}" if application else None
        if application:
            done[3] = not any(e.status == "pending" and not e.violations for e in application.edits)
            done[4] = application.pdf_path is not None
            done[5] = application.status in ("filled", "submitted")
        links = {1: "/resume", 2: "/jobs"}
        links |= {n: base and f"{base}?step={n}" for n in _BIG_STEPS}
        return [
            {
                "number": n,
                "label": label,
                "href": links[n],
                "done": done.get(n, False),
                "current": n == current,
            }
            for n, label in enumerate(_STEP_LABELS, 1)
        ]

    def freshness() -> dict[str, Any]:
        """首頁、職缺頁、結果頁共用：職缺上次更新的時間，和要不要提醒先更新。"""
        last = store.last_fetched_at()
        return {
            "last_fetch_at": (last or "").replace("T", " ") or None,
            "stale_text": _STALE_TEXT if _stale(last, _now()) else None,
        }

    def companies_page(
        request: Request,
        q: str = "",
        only: str = "",
        form: dict[str, Any] | None = None,
        error: str | None = None,
        status: int = 200,
    ) -> Response:
        everyone = store.list_companies()
        shown = _filter_companies(everyone, q, only)
        context = {
            "error": error,
            "companies": shown,
            "enabled_count": sum(c.enabled for c in everyone),
            "total": len(everyone),
            "q": q.strip(),
            "only": only if only in ("enabled", "disabled") else "",
            "form": {"source": "greenhouse", "board": "", "name": "", "tags": ""} | (form or {}),
        }
        return show(request, "companies.html", 0, context, status)

    def home_page(request: Request, error: str | None = None, status: int = 200) -> Response:
        resume = store.get_resume()
        saved_jobs = store.list_jobs()
        by_id = {job.id: job for job in saved_jobs}
        rows = []
        for item in store.list_applications():
            job = by_id.get(item.job_id) or store.get_job(item.job_id)
            title = f"{job.company}：{job.title}" if job else "（這則職缺已經不在了）"
            progress = _PROGRESS[item.status]
            if item.submitted_at:
                progress = f"{progress}（{item.submitted_at[:10]}）"
            rows.append({"id": item.id, "title": title, "progress": progress})
        run_status = pipeline.load_state(store).status
        run_link = {"done": "看上一輪的結果", "running": "看這一輪的進度"}.get(run_status)
        if resume is None:
            step = {"label": "第一步：匯入公版履歷", "href": "/resume"}
        elif rows:
            step = {"label": "繼續最近一份申請", "href": f"/applications/{rows[0]['id']}"}
        else:
            step = {"label": "下一步：找一則職缺", "href": "/jobs"}
        companies = store.list_companies()
        context = freshness() | {
            "error": error,
            "enabled_count": sum(c.enabled for c in companies),
            "company_total": len(companies),
            "has_resume": resume is not None,
            "job_count": len(saved_jobs),
            "applications": rows,
            "next_step": step,
            "can_run": resume is not None and store.get_outline() is not None,
            "run_link": run_link,
        }
        return show(request, "home.html", 0, context, status)

    def run_page(request: Request) -> Response:
        state = pipeline.load_state(store)
        by_id = {job.id: job for job in store.list_jobs()}
        applications = {item.job_id: item.id for item in reversed(store.list_applications())}
        rows = [
            {
                "job": by_id[score.job_id],
                "score": score,
                "application": applications.get(score.job_id),
            }
            for score in match.rank(store.list_matches())
            if state.status == "done" and score.job_id in by_id
        ]
        context = freshness() | {
            "state": state,
            "passed": [row for row in rows if row["score"].passed],
            "blocked": [row for row in rows if not row["score"].passed],
        }
        return show(request, "run.html", 0, context)

    def source_pdf() -> Path | None:
        """記下的原始 PDF；沒有紀錄、檔案不見、或不在 uploads 底下都是 None。"""
        raw = store.get_meta("resume_source_pdf")
        if raw is None:
            return None
        path = Path(raw).resolve()
        inside = path.is_relative_to((data_dir / "uploads").resolve())
        return path if inside and path.is_file() else None

    def resume_page(
        request: Request,
        markdown: str | None = None,
        imported: resume_import.ImportResult | None = None,
        import_id: str | None = None,
        profile: Profile | None = None,
        notice: str | None = None,
        error: str | None = None,
        status: int = 200,
    ) -> Response:
        """有 import_id 是匯入頁：基本資料與 Markdown 在同一個表單，輪廓只顯示這次匯入的。

        沒有採用與補出來的值都跟著這次匯入的暫存走；補出來的值只在輸入框還是那個值時才顯示。
        """
        pending = store.get_pending() if import_id else None
        mine = pending if pending and pending.import_id == import_id else None
        shown = profile or store.get_profile()
        context = {
            "error": error,
            "notice": notice,
            "markdown": store.get_resume() or "" if markdown is None else markdown,
            "imported": imported,
            "import_id": import_id,
            "profile": shown,
            "outline": (mine.outline if mine else None) if import_id else store.get_outline(),
            "dropped": mine.dropped if mine else [],
            "completed": [
                item for item in (mine.completed if mine else []) if _in_input(item, shown)
            ],
            "extract_failed": mine is not None and mine.outline is None,
            "has_resume": store.get_resume() is not None,
            "source_name": (
                store.get_meta("resume_source_name") or "resume.pdf" if source_pdf() else None
            ),
            "data_dir": data_dir.resolve(),
        }
        return show(request, "resume.html", 1, context, status)

    def load_last_fetch() -> dict[str, Any] | None:
        raw = store.get_meta("last_fetch")
        return None if raw is None else json.loads(raw)

    def jobs_page(
        request: Request,
        fetch_result: dict[str, Any] | None = None,
        form: dict[str, Any] | None = None,
        error: str | None = None,
        status: int = 200,
        q: str = "",
        company: str = "",
        sponsorship: str = "",
        remote: bool = False,
        level: str = "",
        region: str = "",
        page: int = 1,
    ) -> Response:
        defaults = _FETCH_DEFAULTS | {
            "company": "",
            "title": "",
            "url": "",
            "text": "",
        }
        last = load_last_fetch()
        previous = {key: last[key] for key in _FETCH_KEYS} if last else {}
        saved_jobs = store.list_jobs()
        sponsorship = sponsorship if sponsorship in _SPONSORSHIPS else ""
        level = level if level in _LEVELS else ""
        region = region if region in _REGIONS else ""
        matched = _filter_jobs(saved_jobs, q, company, sponsorship, remote, level, region)
        hidden = 0
        if not level:
            everything = _filter_jobs(saved_jobs, q, company, sponsorship, remote, "all", region)
            hidden = len(everything) - len(matched)
        rows, page, pages = _paginate(matched, page, _PAGE_SIZE)
        filters = {"q": q.strip(), "company": company, "sponsorship": sponsorship}
        filters |= {"remote": "1" if remote else "", "level": level, "region": region}

        def page_href(number: int, **changes: str | int) -> str:
            kept = {key: value for key, value in filters.items() if value}
            return "/jobs?" + urlencode(kept | {"page": number} | changes)

        here_query = {key: value for key, value in filters.items() if value}
        here_query |= {"page": page} if page > 1 else {}
        context = freshness() | {
            "here": "/jobs?" + urlencode(here_query) if here_query else "/jobs",
            "error": error,
            "fetch_result": fetch_result,
            "form": defaults | previous | (form or {}),
            "jobs": rows,
            "total": len(saved_jobs),
            "matched": len(matched),
            "hidden": hidden,
            "show_all_href": page_href(1, level="all"),
            "companies": sorted({job.company for job in saved_jobs}),
            "filters": filters,
            "page": page,
            "pages": pages,
            "prev_href": page_href(page - 1) if page > 1 else None,
            "next_href": page_href(page + 1) if page < pages else None,
            "company_count": len(store.list_companies(enabled_only=True)),
            "has_resume": store.get_resume() is not None,
            "correctable": _CORRECTABLE,
        }
        return show(request, "jobs.html", 2, context, status)

    def application_page(
        request: Request,
        item: Application,
        error: str | None = None,
        status: int = 200,
        step: int | None = None,
    ) -> Response:
        job = store.get_job(item.job_id)
        base_text = facts_text(store.get_resume() or "")
        cards = [
            {
                "edit": edit,
                "new_words": guard.new_words(base_text, edit.after) if edit.op == "rewrite" else [],
                "diff": word_diff(edit.before, edit.after) if edit.op == "rewrite" else None,
            }
            for edit in item.edits
        ]
        summary = _summary(item.edits)
        current = 3
        if summary["pending"] == 0:
            current = 5 if item.pdf_path else 4
        current = step or current
        source = source_pdf()
        profile = store.get_profile()
        report = FillReport.model_validate(item.fill_report) if item.fill_report else None
        step4 = render_checks(item, _pdf_pages(source) if source else None)
        step5 = fill_checks(item, profile, report)
        context = {
            "error": error,
            "application": item,
            "job": job,
            "cards": cards,
            "summary": summary,
            "has_pdf": item.pdf_path is not None,
            "can_render": summary["pending"] == 0,
            "profile": profile,
            "report": report,
            "default_url": (job.apply_url or job.url) if job else "",
            "render_checks": step4,
            "render_progress": _progress_text(step4),
            "fill_checks": step5,
            "fill_progress": _progress_text(step5),
        }
        return show(request, "application.html", current, context, status)

    def error_page(request: Request, exc: Exception) -> Response:
        message, status = _describe(exc)
        extra = exc.extra if isinstance(exc, UserError) else {}
        path = (exc.back if isinstance(exc, UserError) else None) or request.url.path
        found = re.match(r"/applications/([^/]+)", path)
        if path.startswith("/resume"):
            return resume_page(
                request,
                extra.get("markdown"),
                import_id=extra.get("import_id"),
                profile=extra.get("profile"),
                error=message,
                status=status,
            )
        if path.startswith("/companies"):
            kept = {key: extra.pop(key, "") for key in ("q", "only")}
            return companies_page(request, **kept, form=extra, error=message, status=status)
        if path.startswith("/jobs") or path == "/applications":
            options = _list_options(extra.pop("here", "/jobs"))
            return jobs_page(request, form=extra, error=message, status=status, **options)
        item = store.get_application(found[1]) if found else None
        if item is not None:
            step = _error_step(path)
            return application_page(request, item, error=message, status=status, step=step)
        return home_page(request, error=message, status=status)

    for kind in (
        UserError,
        LLMError,
        tailor.StaleEditError,
        ValueError,
        PyPdfError,
        PlaywrightError,
        RequestValidationError,
        StarletteHTTPException,
    ):
        app.add_exception_handler(kind, error_page)

    def get_application(app_id: str) -> Application:
        item = store.get_application(app_id)
        if item is None:
            raise UserError("找不到這份申請。", 404)
        return item

    def redirect(url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303)

    def change_edits(item: Application, edits: list[Edit]) -> None:
        """改了修改清單，已產生的 PDF 就過期了：退回「待產生」。"""
        update: dict[str, Any] = {"edits": edits}
        if item.status in ("rendered", "filled", "submitted"):
            update |= {"pdf_path": None, "pdf_pages": None, "fill_report": None}
            if item.status != "submitted":  # 已投遞的標記是使用者自己的紀錄，不退回
                update["status"] = "tailored"
        store.save_application(item.model_copy(update=update))

    @app.get("/")
    def home(request: Request) -> Response:
        return home_page(request)

    @app.get("/resume")
    def resume_form(request: Request, saved: int = 0) -> Response:
        return resume_page(request, notice="已儲存公版履歷。" if saved else None)

    @app.post("/resume/import")
    def resume_import_pdf(request: Request, file: Annotated[UploadFile, File()]) -> Response:
        store.clear_pending()  # 上一次匯入的暫存不能留到這一次（這次不管哪一步失敗都一樣）
        data = file.file.read()
        if not data.startswith(b"%PDF"):
            raise UserError("上傳的不是 PDF 檔案，請選一個 .pdf 檔。")
        uploads = data_dir / "uploads"
        uploads.mkdir(parents=True, exist_ok=True)
        path = uploads / f"{uuid.uuid4().hex[:12]}.pdf"
        path.write_bytes(data)
        text = resume_import.pdf_text(path)
        result = resume_import.to_markdown(text, llm)
        try:
            extracted = outline.extract(text, llm)
        except LLMError:  # 抽不出基本資料不影響匯入；頁面會提示自己填
            extracted = None
        # 輪廓與來源檔先暫存，按「儲存公版履歷」、而且表單帶的 import_id 對得上才生效；
        # 抽取失敗也記下來，儲存時才知道要清掉舊輪廓
        import_id = uuid.uuid4().hex
        store.save_pending(
            Pending(
                import_id=import_id,
                outline=extracted.outline if extracted else None,
                source_pdf=str(path),
                source_name=file.filename or "resume.pdf",
                dropped=extracted.dropped if extracted else [],
                completed=extracted.completed if extracted else [],
            )
        )
        found = extracted.profile if extracted else Profile()
        return resume_page(
            request,
            markdown=result.markdown,
            imported=result,
            import_id=import_id,
            profile=outline.merge_profile(store.get_profile(), found),
        )

    @app.get("/resume/source.pdf")
    def resume_source() -> Response:
        path = source_pdf()
        if path is None:
            raise UserError("還沒有上傳過履歷 PDF。", 404)
        return FileResponse(
            path,
            media_type="application/pdf",
            headers={
                "Cache-Control": "no-store",
                "Content-Disposition": 'inline; filename="resume-source.pdf"',
            },
        )

    @app.get("/resume/preview")
    def resume_preview() -> Response:
        resume = store.get_resume()
        if resume is None:
            raise UserError("還沒有儲存公版履歷。", 404)
        return HTMLResponse(
            render.to_html(resume),
            headers={
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
                "Cache-Control": "no-store",
            },
        )

    @app.post("/resume")
    def resume_save(
        markdown: Annotated[str, Form()],
        import_id: Annotated[str, Form()] = "",
        first_name: Annotated[str | None, Form()] = None,
        last_name: Annotated[str | None, Form()] = None,
        email: Annotated[str | None, Form()] = None,
        phone: Annotated[str | None, Form()] = None,
        linkedin: Annotated[str | None, Form()] = None,
        github: Annotated[str | None, Form()] = None,
        website: Annotated[str | None, Form()] = None,
        location: Annotated[str | None, Form()] = None,
    ) -> Response:
        markdown = markdown.replace("\r\n", "\n")
        fields = {
            "first_name": first_name,
            "last_name": last_name,
            "email": email,
            "phone": phone,
            "linkedin": linkedin,
            "github": github,
            "website": website,
            "location": location,
        }
        # 匯入頁的表單才帶基本資料：人確認過的值，直接存；一般的履歷頁不帶，基本資料不動
        confirmed = (
            Profile(**{key: (value or "").strip() for key, value in fields.items()})
            if any(value is not None for value in fields.values())
            else None
        )
        if not parse(markdown).name.strip():
            raise UserError(
                "第一行要寫姓名（格式：# 你的姓名），公版履歷沒有存起來。",
                markdown=markdown,
                import_id=import_id or None,
                profile=confirmed,
            )
        store.save_resume(markdown)
        if confirmed is not None:
            store.save_profile(confirmed)
        pending = store.get_pending()
        if import_id and pending is not None and pending.import_id == import_id:
            if pending.outline is None:
                store.clear_outline()  # 抽取失敗：舊履歷的輪廓不能留在新履歷旁邊
            else:
                store.save_outline(pending.outline)
            store.set_meta("resume_source_pdf", pending.source_pdf)
            store.set_meta("resume_source_name", pending.source_name)
            store.clear_pending()
        return redirect("/resume?saved=1")

    @app.get("/companies")
    def companies_view(request: Request, q: str = "", only: str = "") -> Response:
        return companies_page(request, q=q, only=only)

    @app.post("/companies/toggle")
    def company_toggle(
        source: Annotated[str, Form()],
        board: Annotated[str, Form()],
        enabled: Annotated[Literal["0", "1"], Form()],
        q: Annotated[str, Form()] = "",
        only: Annotated[str, Form()] = "",
    ) -> Response:
        if not store.set_company_enabled(source, board, enabled == "1"):
            raise UserError("找不到這家公司。", q=q, only=only)
        return redirect(_companies_url(q, only))

    @app.post("/companies/bulk")
    def company_bulk(
        enabled: Annotated[Literal["0", "1"], Form()],
        q: Annotated[str, Form()] = "",
        only: Annotated[str, Form()] = "",
    ) -> Response:
        for company in _filter_companies(store.list_companies(), q, only):
            store.set_company_enabled(company.source, company.board, enabled == "1")
        return redirect(_companies_url(q, only))

    @app.post("/companies")
    def company_add(
        source: Annotated[str, Form()],
        board: Annotated[str, Form()],
        name: Annotated[str, Form()] = "",
        tags: Annotated[str, Form()] = "",
    ) -> Response:
        fields = {"source": source, "board": board, "name": name, "tags": tags}
        code = board.strip()
        try:
            company = Company.model_validate(
                {
                    "source": source,
                    "board": code,
                    "name": name.strip() or code[:1].upper() + code[1:],
                    "tags": [tag.strip() for tag in tags.split(",") if tag.strip()],
                }
            )
        except ValueError as exc:
            raise UserError(_BAD_COMPANY, **fields) from exc
        store.save_company(company)
        return redirect(_companies_url(company.board, ""))

    @app.get("/jobs")
    def jobs_form(
        request: Request,
        q: str = "",
        company: str = "",
        sponsorship: str = "",
        remote: str = "",
        level: str = "",
        region: str = "",
        page: str = "",
    ) -> Response:
        return jobs_page(
            request,
            q=q,
            company=company,
            sponsorship=sponsorship,
            remote=remote == "1",
            level=level,
            region=region,
            page=_page_number(page),
        )

    def fetch_and_save(form: dict[str, Any]) -> dict[str, Any]:
        """照這組條件從公司表裡啟用的公司抓職缺、存下符合的，並記下條件與時間給「更新職缺」用。"""
        if not store.list_companies(enabled_only=True):
            raise UserError("沒有啟用的公司。", **form)
        found, failures = company_list.fetch_all(store, fetcher, _now, lister=lister)
        kept = jobs.filter_jobs(
            found,
            california=form["california"],
            include_remote=form["remote"],
            need_sponsorship=form["sponsorship"],
            keyword=form["keyword"].strip(),
        )
        saved = store.upsert_jobs(kept)
        store.set_meta("last_fetch", json.dumps(form | {"at": _now()}))
        return {"saved": saved, "fetched": len(found), "failures": failures}

    @app.post("/jobs/fetch")
    def jobs_fetch(
        request: Request,
        california: Annotated[bool, Form()] = False,
        remote: Annotated[bool, Form()] = False,
        sponsorship: Annotated[bool, Form()] = False,
        keyword: Annotated[str, Form()] = "",
    ) -> Response:
        form = {
            "california": california,
            "remote": remote,
            "sponsorship": sponsorship,
            "keyword": keyword,
        }
        return jobs_page(request, fetch_result=fetch_and_save(form), form=form)

    @app.post("/jobs/refresh")
    def jobs_refresh(request: Request) -> Response:
        last = load_last_fetch() or _FETCH_DEFAULTS
        form = {key: last[key] for key in _FETCH_KEYS}
        return jobs_page(request, fetch_result=fetch_and_save(form), form=form)

    @app.post("/jobs/manual")
    def jobs_manual(
        text: Annotated[str, Form()] = "",
        company: Annotated[str, Form()] = "",
        title: Annotated[str, Form()] = "",
        url: Annotated[str, Form()] = "",
    ) -> Response:
        fields = {"company": company, "title": title, "url": url, "text": text}
        try:
            job = jobs.from_text(
                text, url=url.strip(), company=company.strip(), title=title.strip()
            )
        except ValueError as exc:
            raise UserError(str(exc), **fields) from exc
        store.upsert_jobs([job])
        return redirect("/jobs")

    def read_outcome(url: str) -> PageContent | dict[str, Any]:
        try:
            return _reader_answer(run_reader(url))
        except Exception as exc:  # 邊界：讀頁面出任何錯，都只算這一則讀不到
            return _read_failed(type(exc).__name__)

    def marked(job: Job, note: str) -> Job:
        """存成功（ok）的內文，備註記來源，之後她才知道要不要更正。"""
        return job.model_copy(update={"content_note": note}) if job.content_status == "ok" else job

    @app.post("/jobs/read")
    def job_read(job_id: Annotated[str, Form()], next: Annotated[str, Form()] = "/") -> Response:
        job = store.get_job(job_id)
        if job is None:
            raise _refuse("找不到這則職缺", next, 404)
        if job.description:
            return redirect(_safe_next(next))
        if not job.url.startswith(("http://", "https://")):
            raise _refuse("這則職缺沒有可以開的連結，請自己貼內文", next)
        if not read_lock.acquire(blocking=False):
            raise _refuse("已經有一個讀內文的視窗開著，等它結束或把它關掉再試", next, 409)
        try:
            outcome = read_outcome(job.url)
        finally:
            read_lock.release()
        latest = store.get_job(job_id)  # 等頁面的這段時間，別處可能已經更新過
        if latest is not None and not latest.description:
            updated = pagefetch.apply_content(latest, outcome)
            store.upsert_jobs([marked(updated, _FROM_PAGE)])
        return redirect(_safe_next(next))

    @app.post("/jobs/content")
    def job_content(
        job_id: Annotated[str, Form()],
        text: Annotated[str, Form()] = "",
        next: Annotated[str, Form()] = "/",
    ) -> Response:
        job = store.get_job(job_id)
        if job is None:
            raise _refuse("找不到這則職缺", next, 404)
        if job.description and job.content_note not in _CORRECTABLE:
            raise _refuse("這則職缺已經有內文了", next)
        kept = {"paste_id": job_id, "paste_text": text}  # 讓她改完再送，不用重貼
        body = text.strip()
        if not pagefetch.has_visible_text(body):
            raise _refuse("內文是空的", next, **kept)
        if len(body) > _MAX_PASTE_CHARS:
            raise _refuse("內文太長了，請只貼職缺說明的部分", next, **kept)
        updated = pagefetch.apply_content(_without_old_derived(job), PageContent(description=body))
        if updated.content_status != "ok":
            raise _refuse("這段內文存不下來，請只貼職缺說明的文字", next, **kept)
        store.upsert_jobs([marked(updated, _PASTED)])
        return redirect(_safe_next(next))

    def run_settings() -> dict[str, Any]:
        chosen = load_last_fetch() or _FETCH_DEFAULTS
        return {key: chosen[key] for key in _RUN_KEYS}

    def run_in_background(settings: dict[str, Any]) -> None:
        try:
            pipeline.run_once(
                store,
                writer=llm,
                screener=screener,
                fetcher=fetcher,
                settings=settings,
                now=_now,
                report=lambda state: None,  # 每個階段 run_once 已經存進 meta
                lister=lister,
            )
        except Exception as exc:  # 不管出什麼錯，狀態都不能停在 running
            crashed = pipeline.load_state(store).model_copy(
                update={
                    "status": "failed",
                    "error": f"執行中發生錯誤：{exc}",
                    "finished_at": _now(),
                }
            )
            pipeline.save_state(store, crashed)

    @app.post("/run")
    def run_start() -> Response:
        if store.get_resume() is None or store.get_outline() is None:
            raise UserError(pipeline.NEED_RESUME + "。", back="/resume")
        with run_lock:  # 檢查與標記要一起做，兩個請求同時進來也只開一輪
            if pipeline.load_state(store).status == "running":
                return redirect("/run")
            started = RunState(status="running", stage="準備中", started_at=_now())
            pipeline.save_state(store, started)
        settings = run_settings()
        spawn(lambda: run_in_background(settings))
        return redirect("/run")

    @app.get("/run")
    def run_view(request: Request) -> Response:
        return run_page(request)

    @app.post("/applications")
    def application_create(job_id: Annotated[str, Form()]) -> Response:
        job = store.get_job(job_id)
        if job is None:
            raise UserError("找不到這則職缺。", 404)
        resume = store.get_resume()
        if resume is None:
            raise UserError(_NEED_RESUME + "，再回來針對職缺改履歷。", back="/resume")
        edits = tailor.propose(resume, job, llm)
        item = Application(
            id=uuid.uuid4().hex[:12],
            job_id=job.id,
            status="tailored",
            edits=edits,
            created_at=datetime.now().isoformat(timespec="seconds"),
        )
        store.save_application(item)
        return redirect(f"/applications/{item.id}")

    @app.get("/applications/{app_id}")
    def application_view(request: Request, app_id: str, step: str = "") -> Response:
        chosen = int(step) if step in ("3", "4", "5") else None
        return application_page(request, get_application(app_id), step=chosen)

    @app.post("/applications/{app_id}/edits/{edit_id}")
    def edit_status(app_id: str, edit_id: str, status: Annotated[str, Form()]) -> Response:
        item = get_application(app_id)
        target = next((e for e in item.edits if e.id == edit_id), None)
        if target is None:
            raise UserError("找不到這條修改。", 404)
        if status not in _STATUSES:
            raise UserError("不認得的狀態。")
        if status == "accepted" and target.violations:
            raise UserError(_HARD_VIOLATION + "。")
        changed = target.model_copy(update={"status": status})
        change_edits(item, [changed if e is target else e for e in item.edits])
        return redirect(f"/applications/{app_id}?step=3#edit-{edit_id}")

    @app.post("/applications/{app_id}/accept-clean")
    def accept_clean(app_id: str) -> Response:
        item = get_application(app_id)
        change_edits(
            item,
            [
                e.model_copy(update={"status": "accepted"})
                if e.status == "pending" and not e.violations
                else e
                for e in item.edits
            ],
        )
        return redirect(f"/applications/{app_id}?step=3")

    @app.post("/applications/{app_id}/render")
    def application_render(app_id: str) -> Response:
        item = get_application(app_id)
        resume = store.get_resume()
        if resume is None:
            raise UserError(_NEED_RESUME + "。")
        if _summary(item.edits)["pending"]:
            raise UserError("還有待確認的修改，請先在步驟三決定。")
        markdown = tailor.apply(resume, item.edits)
        folder = data_dir / "applications" / item.id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "resume.md").write_text(markdown, encoding="utf-8")
        pdf = pdf_renderer(render.to_html(markdown), folder / "resume.pdf")
        update = {"pdf_path": str(pdf), "pdf_pages": _pdf_pages(pdf)}
        if item.status != "submitted":
            update["status"] = "rendered"
        store.save_application(item.model_copy(update=update))
        return redirect(f"/applications/{app_id}?step=4")

    @app.get("/applications/{app_id}/resume.pdf")
    def application_pdf(app_id: str) -> Response:
        item = get_application(app_id)
        if item.pdf_path is None or not Path(item.pdf_path).is_file():
            raise UserError("還沒有產生 PDF。", 404)
        return FileResponse(
            item.pdf_path,
            media_type="application/pdf",
            headers={
                "Cache-Control": "no-store",
                "Content-Disposition": 'inline; filename="resume.pdf"',
            },
        )

    @app.post("/profile")
    def profile_save(
        first_name: Annotated[str, Form()] = "",
        last_name: Annotated[str, Form()] = "",
        email: Annotated[str, Form()] = "",
        phone: Annotated[str, Form()] = "",
        linkedin: Annotated[str, Form()] = "",
        github: Annotated[str, Form()] = "",
        website: Annotated[str, Form()] = "",
        location: Annotated[str, Form()] = "",
        next: Annotated[str, Form()] = "/",
    ) -> Response:
        fields = {
            "first_name": first_name,
            "last_name": last_name,
            "email": email,
            "phone": phone,
            "linkedin": linkedin,
            "github": github,
            "website": website,
            "location": location,
        }
        store.save_profile(Profile(**{key: value.strip() for key, value in fields.items()}))
        return redirect(_safe_next(next))

    @app.post("/applications/{app_id}/fill")
    def application_fill(app_id: str, url: Annotated[str, Form()] = "") -> Response:
        item = get_application(app_id)
        if item.pdf_path is None or not Path(item.pdf_path).is_file():
            raise UserError("請先產生 PDF，再填申請表。")
        report = run_filler(url.strip(), store.get_profile(), item.pdf_path)
        update: dict[str, Any] = {"fill_report": report.model_dump()}
        if item.status != "submitted":
            update["status"] = "filled"
        store.save_application(item.model_copy(update=update))
        return redirect(f"/applications/{app_id}?step=5")

    @app.post("/applications/{app_id}/submitted")
    def application_submitted(app_id: str, done: Annotated[Literal["0", "1"], Form()]) -> Response:
        item = get_application(app_id)
        if done == "1":
            if item.pdf_path is None:
                raise UserError("請先產生 PDF，再標記已投遞。")
            at = datetime.now().isoformat(timespec="seconds")
            update: dict[str, Any] = {"status": "submitted", "submitted_at": at}
        else:
            back = "filled" if item.fill_report else "rendered" if item.pdf_path else "tailored"
            update = {"status": back, "submitted_at": None}
        store.save_application(item.model_copy(update=update))
        return redirect(f"/applications/{app_id}?step=5")

    return app
