"""開一個瀏覽器視窗到職缺頁，等職缺內文出現就讀進來。只看不動：不對頁面做任何操作。

頁面上若有檢查，由使用者自己在視窗裡通過；這裡只定時看一眼目前頁面的 HTML。

真正開瀏覽器的那一段在子程序裡跑（child_main）。頁面的腳本可以卡死瀏覽器，卡到連 page.content()
都不回來，所以整段讀取的硬上限由主程序執行：到期限就終止子程序和它底下的瀏覽器，回逾時。
"""

import contextlib
import json
import multiprocessing
import os
import signal
import subprocess
import time
from collections.abc import Callable
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from typing import Any

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from jobapply.pagefetch import PageContent, extract_job_postings, has_visible_text

HARD_GRACE = 10.0  # 硬上限 = timeout + 這個秒數：給子程序啟動、自己收尾的時間
EXIT_WAIT = 3.0  # 收到結果之後，等子程序自己結束的秒數；不結束就終止
MIN_LETTERS = 200  # 內文的字母或數字要有這麼多，才算「職缺內文出現了」
_MAX_HTML_CHARS = 5_000_000
_MAX_REPLY_BYTES = 64_000_000
_CLOSED = {"content_status": "no_data", "content_note": "視窗關掉了，還沒讀到內文"}
_CONTENT_FIELDS = frozenset(PageContent.model_fields)
_STATUS_FIELDS = frozenset({"content_status", "content_note"})
_NO_CONTENT_STATUSES = ("no_data", "error")
_context = multiprocessing.get_context("spawn")


def _timed_out(timeout: float) -> dict[str, Any]:
    note = f"開了頁面，等了 {timeout:g} 秒沒有出現職缺內文"
    return {"content_status": "no_data", "content_note": note}


def _failed(reason: str) -> dict[str, Any]:
    return {"content_status": "error", "content_note": f"頁面讀取失敗：{reason}"}


def _enough_text(description: str) -> bool:
    """字母或數字（填充字不算）有 MIN_LETTERS 個以上；數到夠就停，不必走完整段內文。"""
    count = 0
    for char in description:
        count += has_visible_text(char)
        if count >= MIN_LETTERS:
            return True
    return False


def _look(page: Any) -> PageContent | None:
    """看一眼目前的頁面；換頁中取不到 HTML、HTML 太大、解析出任何問題，都算還沒讀到。

    讀到的唯一條件：頁面上有 JobPosting，內文有 MIN_LETTERS 個以上的字母或數字；有好幾個時取
    第一個夠長的。檢查頁、佔位的 TBD 都湊不到這麼多；不另外列「檢查頁的樣子」，免得正常職缺頁
    含了那些字就被誤擋。
    """
    try:
        markup = page.content()
        if len(markup) > _MAX_HTML_CHARS:
            return None
        return next(
            (item for item in extract_job_postings(markup) if _enough_text(item.description)),
            None,
        )
    except Exception:
        return None


def _wait(
    page: Any, deadline: float, timeout: float, poll: float, clock: Callable[[], float]
) -> PageContent | dict[str, Any]:
    while True:
        if page.is_closed():
            return dict(_CLOSED)
        content = _look(page)
        if content is not None:
            return content
        if clock() >= deadline:
            return _timed_out(timeout)
        try:
            page.wait_for_timeout(poll * 1000)
        except Exception as exc:  # 驅動斷線或視窗被關掉：不能吞掉繼續轉，否則會空轉到期限
            return dict(_CLOSED) if page.is_closed() else _failed(type(exc).__name__)


def wait_for_content(
    page: Any,
    *,
    timeout: float,
    poll: float,
    clock: Callable[[], float] = time.monotonic,
) -> PageContent | dict[str, Any]:
    """每隔 poll 秒看一次 page 目前的 HTML；讀到內文就回 PageContent，否則回要寫進職缺的欄位。"""
    return _wait(page, clock() + timeout, timeout, poll, clock)


def read_in_page(
    page: Any,
    url: str,
    *,
    timeout: float,
    poll: float,
    clock: Callable[[], float] = time.monotonic,
) -> PageContent | dict[str, Any]:
    """前往 url、再等內文出現；前往頁面花的時間也算在 timeout 裡。"""
    deadline = clock() + timeout
    try:
        # 只等到開始收到回應：頁面載入不完（卡住的外部腳本、一直不結束的回應）也要照樣看
        page.goto(url, wait_until="commit", timeout=max(timeout * 1000, 1.0))
    except PlaywrightTimeoutError:
        return _timed_out(timeout)
    except PlaywrightError:
        if page.is_closed():  # 頁面還沒載完，她就把視窗關了
            return dict(_CLOSED)
        raise
    return _wait(page, deadline, timeout, poll, clock)


def read_in_browser(
    url: str, *, headless: bool, timeout: float, poll: float
) -> PageContent | dict[str, Any]:
    """在這個程序裡開瀏覽器讀一頁（子程序跑的就是它）；出任何錯都收成狀態欄位。"""
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=headless)
            try:
                page = browser.new_context(service_workers="block").new_page()
                return read_in_page(page, url, timeout=timeout, poll=poll)
            finally:
                browser.close()
    except Exception as exc:  # 邊界：瀏覽器與外來頁面的任何問題，都只算這一則讀不到
        return _failed(type(exc).__name__)


def child_main(conn: Connection, url: str, headless: bool, timeout: float, poll: float) -> None:
    """子程序的進入點：讀一頁，把結果以 JSON 送回主程序（不用 pickle）。"""
    result = read_in_browser(url, headless=headless, timeout=timeout, poll=poll)
    fields = result.model_dump() if isinstance(result, PageContent) else result
    with contextlib.suppress(OSError):  # 主程序已經不等了
        conn.send_bytes(json.dumps(fields).encode())


def parse_reply(raw: bytes) -> PageContent | dict[str, Any]:
    """邊界：子程序送回來的東西。只接受 PageContent 的欄位，或兩個狀態欄位；其他一律當出錯。"""
    try:
        data = json.loads(raw.decode())
        if not isinstance(data, dict):
            raise TypeError("不是物件")
        keys = set(data)
        if "description" in keys and keys <= _CONTENT_FIELDS:
            return PageContent.model_validate(data, strict=True)
        status, note = data.get("content_status"), data.get("content_note")
        if keys == _STATUS_FIELDS and status in _NO_CONTENT_STATUSES and isinstance(note, str):
            return {"content_status": status, "content_note": note}
        raise ValueError("欄位不對")
    except Exception as exc:  # 壞掉的回覆不能拖垮呼叫端
        return _failed(f"回覆不對（{type(exc).__name__}）")


def _descendants(root: int) -> set[int]:
    """root 底下所有的子孫程序（用 ps 的 ppid 一層層找；瀏覽器與驅動都在這棵樹裡）。"""
    try:
        listing = subprocess.run(
            ["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, timeout=10, check=False
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    children: dict[int, list[int]] = {}
    for line in listing.splitlines():
        parts = line.split()
        if len(parts) == 2 and all(part.isdigit() for part in parts):
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found: set[int] = set()
    pending = [root]
    while pending:
        for child in children.get(pending.pop(), []):
            if child not in found:
                found.add(child)
                pending.append(child)
    return found


def _kill_tree(process: BaseProcess) -> None:
    """強制結束子程序與它底下的所有程序。瀏覽器是被驅動程式開的，驅動一被強殺就沒人收它，
    所以要在殺之前先把整棵樹找出來。"""
    pids = _descendants(process.pid) if process.pid is not None else set()
    process.kill()
    for pid in pids:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def _finish(process: BaseProcess) -> None:
    if process.pid is None:  # 根本沒啟動
        return
    process.join(EXIT_WAIT)
    if process.is_alive():
        _kill_tree(process)
        process.join(EXIT_WAIT)


def _read_in_child(
    url: str, headless: bool, timeout: float, poll: float
) -> PageContent | dict[str, Any]:
    receiver, sender = _context.Pipe(duplex=False)
    process = _context.Process(
        target=child_main, args=(sender, url, headless, timeout, poll), daemon=True
    )
    try:
        process.start()
        sender.close()  # 這一端只留給子程序；子程序死掉，這邊才會收到 EOF
        if not receiver.poll(timeout + HARD_GRACE):
            _kill_tree(process)
            return _timed_out(timeout)
        return parse_reply(receiver.recv_bytes(_MAX_REPLY_BYTES))
    finally:
        _finish(process)
        receiver.close()
        sender.close()


def read_page(
    url: str, *, headless: bool = False, timeout: float = 180.0, poll: float = 1.0
) -> PageContent | dict[str, Any]:
    """開瀏覽器到 url，等職缺內文出現；回 PageContent，或要寫進職缺的狀態欄位。

    讀的是視窗裡當時顯示的那一頁：使用者在視窗裡點到別的職缺，讀到的就是別的職缺（已知限制）。
    不管頁面怎麼卡，timeout 加 HARD_GRACE 秒之內一定回來，而且開出來的瀏覽器已經結束。
    已知限制：頁面跳出的對話框（alert、confirm、beforeunload）瀏覽器驅動會自動關掉。
    """
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"只接受 http 或 https 網址：{url}")
    try:
        return _read_in_child(url, headless, timeout, poll)
    except Exception as exc:  # 邊界：開不了子程序、管線壞掉等，都只算這一則讀不到
        return _failed(type(exc).__name__)
