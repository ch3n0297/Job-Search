"""e2e：清單頁「開頁面讀內文」與「自己貼內文」。

職缺網址全指向本機的假職缺網站（127.0.0.1）。每個會按按鈕的測試都注入 headless 的 reader，
不會真的開出看得見的視窗。會讓頁面卡住的測試，收尾一定強制清掉這次測試開的瀏覽器程序。
"""

import contextlib
import os
import re
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Browser, Page, expect

from jobapply import pageread, render
from jobapply.llm import demo_llm
from jobapply.models import Job
from jobapply.pagefetch import PageContent
from jobapply.store import Store
from jobapply.web.app import create_app

from .helpers import (
    CHECK_PHRASE,
    JOB_PHRASE,
    ORG_PHRASE,
    SIMILAR_PHRASE,
    JobSiteServer,
    call_in_thread,
    company,
    fake_fetcher,
    fill_headless,
    serve,
)
from .test_layout import layout_problems

READ_BUTTON = "開頁面讀內文"
TAILOR_BUTTON = "針對這則改履歷"
PASTE_SUMMARY = "自己貼內文"
FIX_SUMMARY = "內文不對？改貼"
TIMEOUT_NOTE = re.compile(r"開了頁面，等了 \d+(\.\d+)? 秒沒有出現職缺內文")
PASTED = "Maintain the robot fleet and write ROS tooling."
STEP = 10_000
SETTLE = 25_000
HARD_LIMIT_SLACK = 15  # read_page(timeout=T) 對任何頁面都在 T + 這個秒數內回來


def reader_patient(url: str) -> PageContent | dict[str, Any]:
    return pageread.read_page(url, headless=True, timeout=6, poll=0.2)


def reader_short(url: str) -> PageContent | dict[str, Any]:
    return pageread.read_page(url, headless=True, timeout=2, poll=0.2)


def read_in_thread(url: str, timeout: float) -> PageContent | dict[str, Any]:
    return call_in_thread(
        lambda: pageread.read_page(url, headless=True, timeout=timeout, poll=0.2), limit=40
    )


def browse_in_thread(url: str, timeout: float) -> PageContent | dict[str, Any]:
    """直接在這個程序裡開瀏覽器讀（不經子程序），讓測試能用 monkeypatch 動 Playwright。"""
    return call_in_thread(
        lambda: pageread.read_in_browser(url, headless=True, timeout=timeout, poll=0.2), limit=40
    )


def pids_mentioning(marker: str) -> set[int]:
    """命令列裡有 marker 的程序。瀏覽器的 --user-data-dir 會放在 TMPDIR 底下。"""
    listing = subprocess.run(
        ["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, check=True
    ).stdout
    found = set()
    for line in listing.splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid.isdigit() and marker in command:
            found.add(int(pid))
    return found


def wait_until(condition: Callable[[], bool], seconds: float = 8.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.2)
    return condition()


def test_the_process_listing_is_asked_not_to_truncate_command_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Linux 的 ps 會把命令列截短，截掉 --user-data-dir 就認不出瀏覽器；要帶 ww。"""
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="42 browser --user-data-dir=/x\n")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert pids_mentioning("/x") == {42}
    assert any("ww" in arg for arg in calls[0]), f"ps 的參數裡沒有 ww：{calls[0]}"


@pytest.fixture
def leftovers(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[], set[int]]]:
    """這次測試開出來、還活著的瀏覽器程序；不管成敗，收尾都強制清掉。

    這次測試的 TMPDIR 指到自己專屬的資料夾，瀏覽器的使用者資料夾就會放在裡面，
    用它認人，不會碰到別的測試（或同時在跑的別個 pytest）開的瀏覽器。
    """
    mine = tmp_path_factory.mktemp("browser-tmp")
    monkeypatch.setenv("TMPDIR", str(mine))

    def alive() -> set[int]:
        return pids_mentioning(str(mine))

    yield alive
    for pid in alive():
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


class SpyContext:
    """包住 multiprocessing 的 context，記下 read_page 開出來的子程序。"""

    def __init__(self, real: Any, seen: list[Any]) -> None:
        self._real = real
        self.seen = seen

    def Pipe(self, *args: Any, **kwargs: Any) -> Any:  # 名字照 multiprocessing 的 context
        return self._real.Pipe(*args, **kwargs)

    def Process(self, *args: Any, **kwargs: Any) -> Any:
        process = self._real.Process(*args, **kwargs)
        self.seen.append(process)
        return process


@pytest.fixture
def children(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    seen: list[Any] = []
    real = getattr(pageread, "_context", None)
    if real is not None:
        monkeypatch.setattr(pageread, "_context", SpyContext(real, seen))
    yield seen
    for process in seen:  # 不管成敗都不留子程序
        with contextlib.suppress(Exception):
            if process.is_alive():
                process.kill()


@pytest.fixture
def site() -> Iterator[JobSiteServer]:
    server = JobSiteServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture
def start_lab(
    tmp_path: Path, site: JobSiteServer
) -> Iterator[Callable[[dict[str, str], Callable[[str], Any]], str]]:
    """起一個服務，裡面是沒有內文的職缺：{職稱: 假網站上的路徑}；回傳服務的網址。"""
    stops: list[Callable[[], None]] = []

    def start(postings: dict[str, str], reader: Callable[[str], Any]) -> str:
        store = Store(tmp_path / "lab.sqlite")
        store.upsert_jobs(
            [
                Job(
                    id=f"greenhouse:acme:{title}",
                    source="greenhouse",
                    company="Acme Robotics",
                    title=title,
                    location="San Francisco, CA",
                    url=f"{site.base}{path}",
                    description="",
                )
                for title, path in postings.items()
            ]
        )
        app = create_app(
            store,
            demo_llm(),
            tmp_path / "data",
            fetcher=fake_fetcher,
            pdf_renderer=render.to_pdf,
            filler=fill_headless,
            seed=[company("acme")],
            reader=reader,
        )
        live = serve(app)
        stops.extend([live.stop, store.close])
        return live.url

    yield start
    for stop in stops:
        stop()


def stored(tmp_path: Path, title: str) -> Job:
    """另開一條連線，看服務存下來的那則職缺。"""
    store = Store(tmp_path / "lab.sqlite")
    try:
        job = store.get_job(f"greenhouse:acme:{title}")
    finally:
        store.close()
    assert job is not None
    return job


def row_of(page: Page, title: str):
    return page.locator("tr", has_text=title)


def open_jobs(page: Page, base: str, query: str = "") -> None:
    page.set_default_timeout(STEP)
    page.goto(f"{base}/jobs{query}")


@pytest.mark.parametrize("path", ["/late", "/check", "/check-text", "/footer"])
def test_a_posting_that_shows_up_later_is_read_and_the_row_can_be_tailored(
    page: Page, start_lab, path: str
) -> None:
    base = start_lab({"Robotics Engineer": path}, reader_patient)
    open_jobs(page, base)
    row = row_of(page, "Robotics Engineer")
    row.get_by_role("button", name=READ_BUTTON).click()
    expect(row.get_by_role("button", name=TAILOR_BUTTON)).to_be_visible(timeout=SETTLE)
    expect(row.get_by_role("button", name=READ_BUTTON)).to_have_count(0)


def test_a_page_without_content_is_noted_and_can_be_pasted_by_hand(
    page: Page, start_lab, tmp_path: Path
) -> None:
    base = start_lab({"Never Engineer": "/never"}, reader_short)
    open_jobs(page, base)
    row = row_of(page, "Never Engineer")
    row.get_by_role("button", name=READ_BUTTON).click()
    expect(row.get_by_text("讀不到內文")).to_be_visible(timeout=SETTLE)
    expect(row.get_by_text("沒有出現職缺內文")).to_be_visible()
    row.get_by_text(PASTE_SUMMARY).click()
    row.locator("textarea[name=text]").fill(PASTED)
    row.get_by_role("button", name="存內文").click()
    expect(row.get_by_role("button", name=TAILOR_BUTTON)).to_be_visible()
    expect(row.get_by_role("button", name=READ_BUTTON)).to_have_count(0)
    assert stored(tmp_path, "Never Engineer").content_note == "自己貼的"


def test_a_hostile_salary_range_does_not_break_the_page(page: Page, start_lab) -> None:
    base = start_lab({"Hostile Engineer": "/hostile"}, reader_patient)
    open_jobs(page, base)
    row = row_of(page, "Hostile Engineer")
    row.get_by_role("button", name=READ_BUTTON).click()
    expect(row.get_by_text("讀不到內文")).to_be_visible(timeout=SETTLE)
    expect(page.get_by_role("heading", name=re.compile("已存的職缺"))).to_be_visible()


def test_reading_returns_to_the_same_filtered_list(page: Page, start_lab) -> None:
    base = start_lab({"Query Engineer": "/late"}, reader_patient)
    open_jobs(page, base, "?level=all")
    row = row_of(page, "Query Engineer")
    row.get_by_role("button", name=READ_BUTTON).click()
    expect(row.get_by_role("button", name=TAILOR_BUTTON)).to_be_visible(timeout=SETTLE)
    assert page.url == f"{base}/jobs?level=all"


def test_a_wrong_posting_can_be_corrected_by_pasting(page: Page, start_lab, tmp_path: Path) -> None:
    base = start_lab({"Similar Engineer": "/similar"}, reader_patient)
    open_jobs(page, base)
    row = row_of(page, "Similar Engineer")
    row.get_by_role("button", name=READ_BUTTON).click()
    expect(row.get_by_text("內文：從頁面讀到")).to_be_visible(timeout=SETTLE)
    assert SIMILAR_PHRASE in stored(tmp_path, "Similar Engineer").description
    row.get_by_text(FIX_SUMMARY).click()
    row.locator("textarea[name=text]").fill(PASTED)
    row.get_by_role("button", name="存內文").click()
    expect(row.get_by_text("內文：自己貼的")).to_be_visible()
    expect(row.get_by_text("內文：從頁面讀到")).to_have_count(0)
    saved = stored(tmp_path, "Similar Engineer")
    assert (saved.description, saved.content_note) == (PASTED, "自己貼的")


def test_the_default_reader_of_the_test_server_never_opens_a_window(
    page: Page, start_app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []

    def spy(url: str, **kwargs: Any) -> dict[str, str]:
        opened.append(url)
        return {"content_status": "error", "content_note": "不該被叫到"}

    monkeypatch.setattr(pageread, "read_page", spy)
    base = start_app()
    store = Store(tmp_path / "db0.sqlite")
    store.upsert_jobs(
        [
            Job(
                id="greenhouse:acme:bare",
                source="greenhouse",
                company="Acme Robotics",
                title="Bare Engineer",
                location="Irvine, CA",
                url="http://127.0.0.1:9/never-opened",
                description="",
            )
        ]
    )
    store.close()
    open_jobs(page, base)
    row = row_of(page, "Bare Engineer")
    row.get_by_role("button", name=READ_BUTTON).click()
    expect(row.get_by_text("測試沒有注入 reader")).to_be_visible()
    assert opened == []


@pytest.mark.parametrize("width", [700, 1100, 1440])
def test_a_row_without_content_fits_the_window(page: Page, start_lab, width: int) -> None:
    base = start_lab({"Layout Engineer": "/never"}, reader_short)
    open_jobs(page, base)
    page.set_viewport_size({"width": width, "height": 900})
    row = row_of(page, "Layout Engineer")
    expect(row.get_by_role("button", name=READ_BUTTON)).to_be_visible()
    assert layout_problems(page) == [], f"{width} 寬"
    row.get_by_text(PASTE_SUMMARY).click()
    expect(row.locator("textarea[name=text]")).to_be_visible()
    assert layout_problems(page) == [], f"{width} 寬，展開自己貼內文之後"


@pytest.mark.parametrize("width", [700, 1440])
def test_a_row_with_a_read_posting_fits_the_window_too(page: Page, start_lab, width: int) -> None:
    base = start_lab({"Layout Engineer": "/late"}, reader_patient)
    open_jobs(page, base)
    row = row_of(page, "Layout Engineer")
    row.get_by_role("button", name=READ_BUTTON).click()
    expect(row.get_by_text("內文：從頁面讀到")).to_be_visible(timeout=SETTLE)
    page.set_viewport_size({"width": width, "height": 900})
    assert layout_problems(page) == [], f"{width} 寬"
    row.get_by_text(FIX_SUMMARY).click()
    expect(row.locator("textarea[name=text]")).to_be_visible()
    assert layout_problems(page) == [], f"{width} 寬，展開改貼之後"


# ---- 直接對假網站跑 read_page ----


@pytest.fixture
def closes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """記下 Browser.close 被呼叫幾次。"""
    seen: list[int] = []
    original = Browser.close

    def counting(self: Browser, *args: Any, **kwargs: Any) -> None:
        seen.append(1)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Browser, "close", counting)
    return seen


@pytest.mark.parametrize("path", ["/late", "/check"])
def test_read_page_reads_a_posting_that_shows_up_late(site: JobSiteServer, path: str) -> None:
    result = read_in_thread(f"{site.base}{path}", timeout=8)
    assert isinstance(result, PageContent), result
    assert JOB_PHRASE in result.description


@pytest.mark.parametrize("path", ["/phrase-noscript", "/phrase-title"])
def test_read_page_reads_an_ordinary_posting_that_mentions_a_check_phrase(
    site: JobSiteServer, path: str
) -> None:
    result = read_in_thread(f"{site.base}{path}", timeout=8)
    assert isinstance(result, PageContent), result
    assert JOB_PHRASE in result.description


def test_read_page_waits_for_the_real_description_to_replace_a_placeholder(
    site: JobSiteServer,
) -> None:
    result = read_in_thread(f"{site.base}/tbd-later", timeout=8)
    assert isinstance(result, PageContent), result
    assert JOB_PHRASE in result.description


def test_a_placeholder_description_alone_times_out(site: JobSiteServer) -> None:
    result = read_in_thread(f"{site.base}/tbd-only", timeout=2)
    assert isinstance(result, dict), result
    assert result["content_status"] == "no_data"
    assert TIMEOUT_NOTE.fullmatch(result["content_note"]), result


@pytest.mark.parametrize("path", ["/hang-script", "/stream"])
def test_read_page_reads_a_posting_from_a_page_that_never_finishes_loading(
    site: JobSiteServer, path: str
) -> None:
    started = time.monotonic()
    result = read_in_thread(f"{site.base}{path}", timeout=4)
    assert isinstance(result, PageContent), result
    assert JOB_PHRASE in result.description
    assert time.monotonic() - started < 4 + HARD_LIMIT_SLACK


@pytest.mark.parametrize(
    "path, wrong",
    [("/check-text", CHECK_PHRASE), ("/footer", ORG_PHRASE)],
    ids=["check-page-with-itemprop", "footer-organization"],
)
def test_read_page_never_takes_a_check_page_or_a_company_blurb_for_the_posting(
    site: JobSiteServer, path: str, wrong: str
) -> None:
    result = read_in_thread(f"{site.base}{path}", timeout=8)
    assert isinstance(result, PageContent), result
    assert JOB_PHRASE in result.description
    assert wrong not in result.description


@pytest.mark.parametrize("path", ["/org-only", "/check-only"])
def test_a_page_with_only_a_long_blurb_or_check_text_times_out(
    site: JobSiteServer, path: str
) -> None:
    result = read_in_thread(f"{site.base}{path}", timeout=2)
    assert isinstance(result, dict), result
    assert result["content_status"] == "no_data"
    assert TIMEOUT_NOTE.fullmatch(result["content_note"]), result


def test_browsing_reads_a_posting_and_closes_the_browser(
    site: JobSiteServer, closes: list[int]
) -> None:
    result = browse_in_thread(f"{site.base}/late", timeout=8)
    assert isinstance(result, PageContent), result
    assert JOB_PHRASE in result.description
    assert closes, "讀完沒有關瀏覽器"


def test_browsing_gives_up_on_time_and_closes_the_browser(
    site: JobSiteServer, closes: list[int]
) -> None:
    started = time.monotonic()
    result = browse_in_thread(f"{site.base}/never", timeout=2)
    assert time.monotonic() - started < 2 + 5
    assert isinstance(result, dict), result
    assert result["content_status"] == "no_data"
    assert TIMEOUT_NOTE.fullmatch(result["content_note"]), result
    assert closes, "逾時後沒有關瀏覽器"


def test_read_page_gives_up_on_time(site: JobSiteServer) -> None:
    started = time.monotonic()
    result = read_in_thread(f"{site.base}/never", timeout=2)
    assert time.monotonic() - started < 2 + HARD_LIMIT_SLACK
    assert isinstance(result, dict), result
    assert result["content_status"] == "no_data"
    assert TIMEOUT_NOTE.fullmatch(result["content_note"]), result


@pytest.mark.parametrize("name", ["deep", "notjson", "number", "null"])
def test_read_page_treats_tricky_json_ld_as_no_content(site: JobSiteServer, name: str) -> None:
    result = read_in_thread(f"{site.base}/tricky/{name}", timeout=2)
    assert isinstance(result, dict), result
    assert result["content_status"] == "no_data"
    assert TIMEOUT_NOTE.fullmatch(result["content_note"]), result


def test_read_page_reads_a_two_megabyte_description(site: JobSiteServer) -> None:
    result = read_in_thread(f"{site.base}/tricky/big", timeout=8)
    assert isinstance(result, PageContent), result
    assert len(result.description) > 1_000_000


def test_browsing_survives_the_html_getter_throwing(
    site: JobSiteServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self: Page) -> str:
        raise RuntimeError("navigating")

    monkeypatch.setattr(Page, "content", boom)
    result = browse_in_thread(f"{site.base}/late", timeout=2)
    assert isinstance(result, dict), result
    assert result["content_status"] == "no_data"
    assert TIMEOUT_NOTE.fullmatch(result["content_note"]), result


# ---- 整段讀取有硬上限，不受頁面影響 ----


def test_the_leftover_check_can_see_a_browser_that_is_open(
    site: JobSiteServer, leftovers: Callable[[], set[int]]
) -> None:
    """守門的守門：偵測殘留程序的辦法要真的看得到開著的瀏覽器，否則上面的檢查什麼都證明不了。"""
    outcome: list[Any] = []
    worker = threading.Thread(
        target=lambda: outcome.append(
            pageread.read_in_browser(f"{site.base}/never", headless=True, timeout=4, poll=0.2)
        )
    )
    worker.start()
    try:
        assert wait_until(lambda: bool(leftovers()), 10), "開著瀏覽器卻偵測不到"
    finally:
        worker.join(30)
    assert outcome, "讀取沒有結束"
    assert wait_until(lambda: not leftovers()), "讀完之後瀏覽器還在"


@pytest.mark.parametrize(
    "path, slack",
    [
        pytest.param("/busy", HARD_LIMIT_SLACK, id="busy"),
        # 不回應的伺服器：前往頁面的等待算在期限裡，所以不必等到硬上限（timeout + 10 秒）
        pytest.param("/silent", 8, id="silent"),
    ],
)
def test_read_page_comes_back_in_time_and_leaves_no_browser_behind(
    site: JobSiteServer, children: list[Any], leftovers, path: str, slack: float
) -> None:
    started = time.monotonic()
    result = call_in_thread(
        lambda: pageread.read_page(f"{site.base}{path}", headless=True, timeout=2, poll=0.2),
        limit=45,
    )
    elapsed = time.monotonic() - started
    assert elapsed < 2 + slack, f"{path} 花了 {elapsed:.1f} 秒"
    assert isinstance(result, dict), result
    assert result["content_status"] in ("no_data", "error"), result
    assert wait_until(lambda: not leftovers()), f"還有殘留的瀏覽器程序：{sorted(leftovers())}"
    assert children, "沒有開出子程序"
    assert all(not child.is_alive() for child in children)


def test_a_page_that_freezes_the_browser_does_not_keep_the_window_lock(
    page: Page, start_lab, leftovers
) -> None:
    base = start_lab({"Busy One": "/busy", "Busy Two": "/busy"}, reader_short)
    open_jobs(page, base)
    page.set_default_timeout(40_000)
    first = row_of(page, "Busy One")
    first.get_by_role("button", name=READ_BUTTON).click()
    expect(first.get_by_text("讀不到內文")).to_be_visible(timeout=40_000)
    second = row_of(page, "Busy Two")
    second.get_by_role("button", name=READ_BUTTON).click()
    expect(second.get_by_text("讀不到內文")).to_be_visible(timeout=40_000)
    expect(page.get_by_text("已經有一個讀內文的視窗開著")).to_have_count(0)
    assert wait_until(lambda: not leftovers()), f"還有殘留的瀏覽器程序：{sorted(leftovers())}"
