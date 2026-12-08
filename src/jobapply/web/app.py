"""本機 Web 服務：把匯入、職缺、修改確認、PDF、填表接成五個步驟。

路由一律是一般的 def，讓 FastAPI 放到執行緒池跑；同步的 Playwright 不能在事件迴圈裡執行。
"""

import re
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from playwright.sync_api import Error as PlaywrightError
from pypdf.errors import PyPdfError
from starlette.exceptions import HTTPException as StarletteHTTPException

from jobapply import fill as fill_mod
from jobapply import guard, jobs, render, resume_import, tailor
from jobapply.boards import DEFAULT_BOARDS, parse_boards
from jobapply.fill import FillReport, Profile
from jobapply.llm import LLM, LLMError
from jobapply.models import Application, Edit, Job
from jobapply.resume_md import facts_text, parse
from jobapply.store import Store

_HERE = Path(__file__).parent
_STATUSES = ("pending", "accepted", "rejected")
_PROGRESS = {
    "draft": "草稿",
    "tailored": "已提出修改，等你確認",
    "rendered": "PDF 已產生",
    "filled": "申請表已填好",
}
_STEP_LABELS = ["公版履歷", "職缺", "確認修改", "產生 PDF", "填申請表"]
_NEED_RESUME = "請先在步驟一存好公版履歷"
_HARD_VIOLATION = "這條修改加進了你履歷裡沒有的內容，不能接受"

Fetcher = Callable[[str, str], list[Job]]
PdfRenderer = Callable[[str, Path], Path]
Filler = Callable[[str, Profile, str | None], FillReport]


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


def _safe_next(target: str) -> str:
    """只接受本站內的路徑，避免被拿來轉到別的網站。"""
    return target if target.startswith("/") and not target.startswith("//") else "/"


def create_app(
    store: Store,
    llm: LLM,
    data_dir: Path,
    *,
    fetcher: Fetcher = jobs.fetch,
    pdf_renderer: PdfRenderer = render.to_pdf,
    filler: Filler | None = None,
) -> FastAPI:
    run_filler = filler or default_filler
    app = FastAPI(title="履歷小幫手")
    app.state.reports = {}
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
            done[5] = application.status == "filled"
        links = {1: "/resume", 2: "/jobs", 3: base and f"{base}#edits"}
        links |= {4: base and f"{base}#pdf", 5: base and f"{base}#fill"}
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

    def home_page(request: Request, error: str | None = None, status: int = 200) -> Response:
        resume = store.get_resume()
        saved_jobs = store.list_jobs()
        by_id = {job.id: job for job in saved_jobs}
        rows = []
        for item in store.list_applications():
            job = by_id.get(item.job_id) or store.get_job(item.job_id)
            title = f"{job.company}：{job.title}" if job else "（這則職缺已經不在了）"
            rows.append({"id": item.id, "title": title, "progress": _PROGRESS[item.status]})
        if resume is None:
            step = {"label": "第一步：匯入公版履歷", "href": "/resume"}
        elif rows:
            step = {"label": "繼續最近一份申請", "href": f"/applications/{rows[0]['id']}"}
        else:
            step = {"label": "下一步：找一則職缺", "href": "/jobs"}
        context = {
            "error": error,
            "has_resume": resume is not None,
            "job_count": len(saved_jobs),
            "applications": rows,
            "next_step": step,
        }
        return show(request, "home.html", 0, context, status)

    def resume_page(
        request: Request,
        markdown: str | None = None,
        imported: resume_import.ImportResult | None = None,
        notice: str | None = None,
        error: str | None = None,
        status: int = 200,
    ) -> Response:
        context = {
            "error": error,
            "notice": notice,
            "markdown": store.get_resume() or "" if markdown is None else markdown,
            "imported": imported,
            "has_resume": store.get_resume() is not None,
        }
        return show(request, "resume.html", 1, context, status)

    def jobs_page(
        request: Request,
        fetch_result: dict[str, Any] | None = None,
        form: dict[str, Any] | None = None,
        error: str | None = None,
        status: int = 200,
    ) -> Response:
        defaults = {
            "boards": "\n".join(f"{source}:{board}" for source, board in DEFAULT_BOARDS),
            "california": True,
            "remote": True,
            "sponsorship": False,
            "keyword": "",
            "company": "",
            "title": "",
            "url": "",
            "text": "",
        }
        context = {
            "error": error,
            "fetch_result": fetch_result,
            "form": defaults | (form or {}),
            "jobs": store.list_jobs(),
            "has_resume": store.get_resume() is not None,
        }
        return show(request, "jobs.html", 2, context, status)

    def application_page(
        request: Request, item: Application, error: str | None = None, status: int = 200
    ) -> Response:
        job = store.get_job(item.job_id)
        base_text = facts_text(store.get_resume() or "")
        cards = [
            {
                "edit": edit,
                "new_words": guard.new_words(base_text, edit.after) if edit.op == "rewrite" else [],
            }
            for edit in item.edits
        ]
        summary = _summary(item.edits)
        current = 3
        if summary["pending"] == 0:
            current = 5 if item.pdf_path else 4
        context = {
            "error": error,
            "application": item,
            "job": job,
            "cards": cards,
            "summary": summary,
            "has_pdf": item.pdf_path is not None,
            "profile": store.get_profile(),
            "report": app.state.reports.get(item.id),
            "default_url": (job.apply_url or job.url) if job else "",
        }
        return show(request, "application.html", current, context, status)

    def error_page(request: Request, exc: Exception) -> Response:
        message, status = _describe(exc)
        extra = exc.extra if isinstance(exc, UserError) else {}
        path = (exc.back if isinstance(exc, UserError) else None) or request.url.path
        found = re.match(r"/applications/([^/]+)", path)
        if path.startswith("/resume"):
            return resume_page(request, extra.get("markdown"), error=message, status=status)
        if path.startswith("/jobs") or path == "/applications":
            return jobs_page(request, form=extra, error=message, status=status)
        item = store.get_application(found[1]) if found else None
        if item is not None:
            return application_page(request, item, error=message, status=status)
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
        if item.status in ("rendered", "filled"):
            update |= {"status": "tailored", "pdf_path": None}
        store.save_application(item.model_copy(update=update))

    @app.get("/")
    def home(request: Request) -> Response:
        return home_page(request)

    @app.get("/resume")
    def resume_form(request: Request, saved: int = 0) -> Response:
        return resume_page(request, notice="已儲存公版履歷。" if saved else None)

    @app.post("/resume/import")
    def resume_import_pdf(request: Request, file: Annotated[UploadFile, File()]) -> Response:
        data = file.file.read()
        if not data.startswith(b"%PDF"):
            raise UserError("上傳的不是 PDF 檔案，請選一個 .pdf 檔。")
        uploads = data_dir / "uploads"
        uploads.mkdir(parents=True, exist_ok=True)
        path = uploads / f"{uuid.uuid4().hex[:12]}.pdf"
        path.write_bytes(data)
        result = resume_import.to_markdown(resume_import.pdf_text(path), llm)
        return resume_page(request, markdown=result.markdown, imported=result)

    @app.post("/resume")
    def resume_save(markdown: Annotated[str, Form()]) -> Response:
        markdown = markdown.replace("\r\n", "\n")
        if not parse(markdown).name.strip():
            raise UserError(
                "第一行要寫姓名（格式：# 你的姓名），公版履歷沒有存起來。", markdown=markdown
            )
        store.save_resume(markdown)
        return redirect("/resume?saved=1")

    @app.get("/jobs")
    def jobs_form(request: Request) -> Response:
        return jobs_page(request)

    @app.post("/jobs/fetch")
    def jobs_fetch(
        request: Request,
        boards: Annotated[str, Form()] = "",
        california: Annotated[bool, Form()] = False,
        remote: Annotated[bool, Form()] = False,
        sponsorship: Annotated[bool, Form()] = False,
        keyword: Annotated[str, Form()] = "",
    ) -> Response:
        form = {
            "boards": boards,
            "california": california,
            "remote": remote,
            "sponsorship": sponsorship,
            "keyword": keyword,
        }
        pairs = parse_boards(boards)
        if not pairs:
            raise UserError("請至少填一個看板，格式是「來源:代號」，如 greenhouse:vercel。", **form)
        found: list[Job] = []
        failures: list[tuple[str, str]] = []
        for source, board in pairs:
            try:
                found.extend(fetcher(source, board))
            except (jobs.JobSourceError, ValueError, httpx.HTTPError) as exc:
                failures.append((f"{source}:{board}", str(exc) or type(exc).__name__))
        kept = jobs.filter_jobs(
            found,
            california=california,
            include_remote=remote,
            need_sponsorship=sponsorship,
            keyword=keyword.strip(),
        )
        saved = store.upsert_jobs(kept)
        result = {"saved": saved, "fetched": len(found), "failures": failures}
        return jobs_page(request, fetch_result=result, form=form)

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
    def application_view(request: Request, app_id: str) -> Response:
        return application_page(request, get_application(app_id))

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
        return redirect(f"/applications/{app_id}#edit-{edit_id}")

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
        return redirect(f"/applications/{app_id}#edits")

    @app.post("/applications/{app_id}/render")
    def application_render(app_id: str) -> Response:
        item = get_application(app_id)
        resume = store.get_resume()
        if resume is None:
            raise UserError(_NEED_RESUME + "。")
        markdown = tailor.apply(resume, item.edits)
        folder = data_dir / "applications" / item.id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "resume.md").write_text(markdown, encoding="utf-8")
        pdf = pdf_renderer(render.to_html(markdown), folder / "resume.pdf")
        store.save_application(item.model_copy(update={"status": "rendered", "pdf_path": str(pdf)}))
        return redirect(f"/applications/{app_id}#pdf")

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
        app.state.reports[item.id] = report
        store.save_application(item.model_copy(update={"status": "filled"}))
        return redirect(f"/applications/{app_id}#fill")

    return app
