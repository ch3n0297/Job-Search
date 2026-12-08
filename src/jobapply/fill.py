"""申請表填寫：只填不送。這個檔不含任何送出表單的動作，送出鍵留給使用者。"""

import contextlib
import re
import secrets
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field as dc_field
from typing import Literal

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Frame,
    Page,
    Playwright,
    Route,
    sync_playwright,
)
from playwright.sync_api import Error as PlaywrightError
from pydantic import BaseModel


class Profile(BaseModel):
    first_name: str = ""
    last_name: str = ""
    email: str = ""
    phone: str = ""
    linkedin: str = ""
    github: str = ""
    website: str = ""
    location: str = ""


class FieldInfo(BaseModel):
    selector: str
    tag: str
    type: str = ""
    name: str = ""
    label: str = ""
    placeholder: str = ""
    visible: bool = True
    editable: bool = True


class FillAction(BaseModel):
    selector: str
    kind: Literal["text", "file"]
    value: str
    label: str


class FillReport(BaseModel):
    filled: list[FillAction] = []
    skipped: list[str] = []
    blocked_requests: list[str] = []
    released: bool = False
    submitted: Literal[False] = False
    screenshot: str | None = None


_UNTOUCHED_TYPES = {"submit", "button", "hidden", "checkbox", "radio", "password"}
_TEXT_INPUT_TYPES = {"", "text", "email", "tel", "url", "search"}
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_ACTION_TIMEOUT_MS = 3000
_MAX_LABEL_WORDS = 5
_MAX_TEXTAREA_WORDS = 3
_BANNER_TEXT = (
    "履歷小幫手已填好欄位，還沒有送出任何東西。"
    "請檢查內容；確認後按「解除保護」，再自己按網站的送出鍵。"
)
_RELEASED_TEXT = "保護已解除。請確認履歷檔有附上（沒有的話自己重新選一次），再按網站的送出鍵。"
_RELEASED_BANNER_MS = 6000
_MAX_FILE_LABEL_WORDS = 6
_FILE_EXCLUDED_WORDS = {
    "cover", "letter", "transcript", "portfolio", "autofill", "parse", "import",
}  # fmt: skip

_EXCLUDED_WORDS = {
    "emergency", "reference", "references", "referee", "referrer", "referral", "manager",
    "supervisor", "recruiter", "company", "employer", "school", "university", "spouse",
    "parent", "guardian", "previous", "former", "user", "username",
    "signature", "sign", "hear", "heard", "desired", "relocate", "relocation",
    "describe", "why", "how", "what",
}  # fmt: skip

# (資料, 關鍵詞組, 取值)；詞組是連續的詞
_KINDS: list[tuple[str, tuple[str, ...], Callable[[Profile], str]]] = [
    ("first", ("first name", "given name", "firstname"), lambda p: p.first_name),
    ("last", ("last name", "family name", "surname", "lastname"), lambda p: p.last_name),
    (
        "full",
        ("full name", "fullname", "your name", "legal name", "name"),
        lambda p: f"{p.first_name} {p.last_name}".strip(),
    ),
    ("email", ("email", "e mail"), lambda p: p.email),
    ("phone", ("phone", "mobile", "telephone", "tel", "cell"), lambda p: p.phone),
    ("linkedin", ("linkedin",), lambda p: p.linkedin),
    ("github", ("github",), lambda p: p.github),
    ("website", ("website", "portfolio", "homepage"), lambda p: p.website),
    ("location", ("location", "city"), lambda p: p.location),
]

_DISCOVER_JS = """
() => Array.from(document.querySelectorAll("input, textarea, select")).map((el, i) => {
  el.setAttribute("data-jobapply-idx", String(i));
  const labelText = Array.from(el.labels || []).map((l) => l.textContent.trim()).join(" ");
  const rect = el.getBoundingClientRect();
  const style = getComputedStyle(el);
  const hasBox = el.offsetParent !== null || style.position === "fixed";
  const visible = hasBox && rect.width > 0 && rect.height > 0
    && style.visibility !== "hidden"
    && rect.right + window.scrollX > 0 && rect.bottom + window.scrollY > 0;
  return {
    selector: `[data-jobapply-idx="${i}"]`,
    tag: el.tagName.toLowerCase(),
    type: (el.getAttribute("type") || "").toLowerCase(),
    name: el.getAttribute("name") || "",
    label: labelText || el.getAttribute("aria-label") || "",
    placeholder: el.getAttribute("placeholder") || "",
    visible: visible,
    editable: !el.disabled && !el.readOnly,
  };
})
"""

_CLEAR_IDX_JS = """
() => document.querySelectorAll("[data-jobapply-idx]").forEach(
  (el) => el.removeAttribute("data-jobapply-idx")
)
"""

# 裝上防護與提示列；這個文件已經裝過就什麼都不做。只有可信的點擊才解除
_GUARD_JS = """
({name, bannerText, releasedText, releasedMs}) => {
  if (window.__jobapplyGuard) return false;
  const root = document.documentElement;
  if (!root) return false;
  if (window.__jobapplyCleanup) window.__jobapplyCleanup();
  const originalPadding = root.style.paddingTop;

  const banner = document.createElement("div");
  banner.setAttribute("data-jobapply-banner", "");
  banner.style.cssText = "position:fixed;top:0;left:0;right:0;z-index:2147483647;"
    + "background:#fff3cd;color:#000;padding:8px 12px;font:14px sans-serif;"
    + "border-bottom:2px solid #c90;";
  const text = document.createElement("span");
  text.textContent = bannerText;
  const button = document.createElement("button");
  button.type = "button";
  button.setAttribute("data-jobapply-release", "");
  button.textContent = "解除保護";
  button.style.marginLeft = "12px";
  banner.append(text, button);
  root.appendChild(banner);
  root.style.paddingTop = banner.offsetHeight + "px";

  const guard = {
    onSubmit: (e) => {
      e.preventDefault();
      e.stopImmediatePropagation();
    },
    originalSubmit: HTMLFormElement.prototype.submit,
  };
  window.__jobapplyGuard = guard;
  document.addEventListener("submit", guard.onSubmit, true);
  HTMLFormElement.prototype.submit = function () {};

  // 提示列被網站移掉就補回去（同一個節點，按鈕的監聽器仍然有效）
  const observer = new MutationObserver(() => {
    if (!banner.isConnected) root.appendChild(banner);
  });
  observer.observe(root, {childList: true});

  button.addEventListener("click", (e) => {
    if (!e.isTrusted) return;
    observer.disconnect();
    document.removeEventListener("submit", guard.onSubmit, true);
    HTMLFormElement.prototype.submit = guard.originalSubmit;
    delete window.__jobapplyGuard;
    banner.textContent = releasedText;
    const timer = setTimeout(() => window.__jobapplyCleanup(), releasedMs);
    window.__jobapplyCleanup = () => {
      clearTimeout(timer);
      banner.remove();
      root.style.paddingTop = originalPadding;
      delete window.__jobapplyCleanup;
    };
    window[name]();
  });
  return true;
}
"""


@dataclass
class _Guard:
    """一個頁面上的送出防護狀態；防護只有使用者按「解除保護」才會拿掉。"""

    name: str = dc_field(default_factory=lambda: f"jobapplyRelease{secrets.token_hex(8)}")
    blocked: list[str] = dc_field(default_factory=list)
    released: bool = False
    context: BrowserContext | None = None
    handler: Callable[[Route], None] | None = None


_GUARDS: "weakref.WeakKeyDictionary[Page, _Guard]" = weakref.WeakKeyDictionary()


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _has_phrase(tokens: list[str], phrase: str) -> bool:
    words = phrase.split()
    if words == ["name"]:
        return tokens == words
    return any(tokens[i : i + len(words)] == words for i in range(len(tokens) - len(words) + 1))


def _is_excluded(words: set[str]) -> bool:
    return bool(
        _EXCLUDED_WORDS & words or {"country", "code"} <= words or {"preferred", "name"} <= words
    )


def _wants_resume_upload(tokens: list[str]) -> bool:
    words = set(tokens)
    return (
        len(tokens) <= _MAX_FILE_LABEL_WORDS
        and bool({"resume", "cv"} & words)
        and not _is_excluded(words)
        and not _FILE_EXCLUDED_WORDS & words
    )


def _match_text(profile: Profile, tokens: list[str], is_textarea: bool) -> str | None:
    if len(tokens) > (_MAX_TEXTAREA_WORDS if is_textarea else _MAX_LABEL_WORDS):
        return None
    if _is_excluded(set(tokens)):
        return None
    hits = {
        kind: getter(profile)
        for kind, phrases, getter in _KINDS
        if any(_has_phrase(tokens, phrase) for phrase in phrases)
    }
    return next(iter(hits.values())) if len(hits) == 1 else None


def _plan_field(profile: Profile, field: FieldInfo, pdf_path: str | None) -> FillAction | str:
    shown = field.label or field.placeholder or field.name
    if not field.editable:
        return shown
    tokens = _tokens(field.label or field.name or field.placeholder)
    if field.type == "file":
        if pdf_path and _wants_resume_upload(tokens):
            return FillAction(selector=field.selector, kind="file", value=pdf_path, label=shown)
        return shown
    is_textarea = field.tag == "textarea"
    is_text = is_textarea or (field.tag == "input" and field.type in _TEXT_INPUT_TYPES)
    value = _match_text(profile, tokens, is_textarea) if is_text else None
    if value:
        return FillAction(selector=field.selector, kind="text", value=value, label=shown)
    return shown


def plan(
    profile: Profile, fields: list[FieldInfo], pdf_path: str | None
) -> tuple[list[FillAction], list[str]]:
    actions: list[FillAction] = []
    skipped: list[str] = []
    for field in fields:
        # 自訂上傳元件常把 file 欄位藏起來；set_input_files 不需要它看得見
        hidden = not field.visible and field.type != "file"
        if field.type in _UNTOUCHED_TYPES or hidden:
            continue
        result = _plan_field(profile, field, pdf_path)
        if isinstance(result, FillAction):
            actions.append(result)
        else:
            skipped.append(result)
    return actions, skipped


def discover(page: Page) -> list[FieldInfo]:
    return [FieldInfo(**raw) for raw in page.evaluate(_DISCOVER_JS)]


def _perform(page: Page, action: FillAction) -> None:
    if action.kind == "file":
        page.set_input_files(action.selector, action.value, timeout=_ACTION_TIMEOUT_MS)
    else:
        page.fill(action.selector, action.value, timeout=_ACTION_TIMEOUT_MS)


def _perform_all(page: Page, actions: list[FillAction]) -> tuple[list[FillAction], list[str]]:
    done: list[FillAction] = []
    failed: list[str] = []
    for action in actions:
        try:
            _perform(page, action)
        except PlaywrightError as exc:
            reason = (str(exc).splitlines() or [""])[0][:80]
            failed.append(f"{action.label}: {reason}")
        else:
            done.append(action)
    return done, failed


def _write_blocker(guard: _Guard) -> Callable[[Route], None]:
    def handler(route: Route) -> None:
        method = route.request.method
        if method in _SAFE_METHODS:
            route.continue_()
            return
        # 網址的查詢字串與片段可能帶憑證，不記
        url = route.request.url.split("#")[0].split("?")[0]
        guard.blocked.append(f"{method} {url}")
        if route.request.is_navigation_request():
            route.abort("aborted")
        else:
            route.abort()

    return handler


def _on_release(guard: _Guard) -> None:
    """頁面上的按鈕被使用者按下後，由頁面通知到這裡：拿掉 context 的 route。"""
    guard.released = True
    if guard.context and guard.handler:
        with contextlib.suppress(PlaywrightError):
            guard.context.unroute("**/*", guard.handler)


def _guard_document(page: Page, guard: _Guard) -> None:
    page.evaluate(
        _GUARD_JS,
        {
            "name": guard.name,
            "bannerText": _BANNER_TEXT,
            "releasedText": _RELEASED_TEXT,
            "releasedMs": _RELEASED_BANNER_MS,
        },
    )


def _reguard_new_document(page: Page, guard: _Guard, frame: Frame) -> None:
    if frame != page.main_frame or guard.released:
        return
    with contextlib.suppress(PlaywrightError):
        _guard_document(page, guard)


def _arm(page: Page, guard: _Guard) -> None:
    guard.released = False
    guard.handler = _write_blocker(guard)
    page.context.route("**/*", guard.handler)
    _guard_document(page, guard)


def _ensure_guard(page: Page) -> None:
    """第一次在這個頁面上裝防護；使用者解除之後再次填寫時重新裝上。"""
    guard = _GUARDS.get(page)
    if guard is None:
        guard = _Guard(context=page.context)
        page.expose_function(guard.name, lambda: _on_release(guard))
        page.on("framenavigated", lambda frame: _reguard_new_document(page, guard, frame))
        _GUARDS[page] = guard
        _arm(page, guard)
    elif guard.released:
        _arm(page, guard)


def _clear_markers(page: Page) -> None:
    with contextlib.suppress(PlaywrightError):
        page.evaluate(_CLEAR_IDX_JS)


def _snapshot(
    page: Page, filled: list[FillAction], skipped: list[str], screenshot: str | None
) -> FillReport:
    guard = _GUARDS[page]
    return FillReport(
        filled=filled,
        skipped=skipped,
        blocked_requests=list(guard.blocked),
        released=guard.released,
        screenshot=screenshot,
    )


def fill_page(
    page: Page,
    profile: Profile,
    pdf_path: str | None,
    *,
    during: Callable[[Page], object] | None = None,
    screenshot: str | None = None,
) -> FillReport:
    _ensure_guard(page)
    try:
        actions, skipped = plan(profile, discover(page), pdf_path)
        done, failed = _perform_all(page, actions)
        if during:
            during(page)
        if screenshot:
            page.screenshot(path=screenshot, full_page=True)
    finally:
        _clear_markers(page)
    return _snapshot(page, done, skipped + failed, screenshot)


def fill(
    url: str,
    profile: Profile,
    pdf_path: str | None,
    *,
    headless: bool = False,
    on_ready: Callable[[Page], object] | None = None,
    screenshot: str | None = None,
) -> FillReport:
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"只接受 http 或 https 網址：{url}")
    with sync_playwright() as pw:
        return _run(pw, url, profile, pdf_path, headless, on_ready, screenshot)


def _run(
    pw: Playwright,
    url: str,
    profile: Profile,
    pdf_path: str | None,
    headless: bool,
    on_ready: Callable[[Page], object] | None,
    screenshot: str | None,
) -> FillReport:
    browser: Browser = pw.chromium.launch(headless=headless)
    try:
        page = browser.new_context(service_workers="block").new_page()
        page.goto(url)
        report = fill_page(page, profile, pdf_path, screenshot=screenshot)
        if on_ready:
            on_ready(page)
        # 回報要反映 on_ready 結束時的狀態（期間擋下的請求、使用者是否按了解除）
        return _snapshot(page, report.filled, report.skipped, report.screenshot)
    finally:
        browser.close()
