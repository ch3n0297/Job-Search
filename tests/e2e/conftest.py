"""e2e 共用的 fixture：本機 Web 服務、假申請表、瀏覽器與分頁。"""

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, sync_playwright

from jobapply import render
from jobapply.llm import demo_llm
from jobapply.store import Store
from jobapply.web.app import create_app

from .helpers import ApplyFormServer, RunningApp, company, fake_fetcher, fill_headless, serve


def no_reader(url: str) -> dict[str, str]:
    """預設的假 reader：不開任何瀏覽器。要真的讀頁面的測試用 start_app(reader=...) 覆蓋。"""
    return {"content_status": "no_data", "content_note": "測試沒有注入 reader"}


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
            "seed": [company("acme")],
            "reader": no_reader,
        } | overrides
        app = create_app(store, options.pop("llm"), tmp_path / f"data{n}", **options)
        live = serve(app)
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
    # 導覽不擋住其他測試；沙盒 iframe 讀 localStorage 會丟錯，所以要包起來
    context.add_init_script("try { localStorage.setItem('guide-seen', '1'); } catch (e) {}")
    tab = context.new_page()
    tab.set_default_timeout(60_000)
    yield tab
    context.close()
