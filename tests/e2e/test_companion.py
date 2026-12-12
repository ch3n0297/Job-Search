"""e2e：第一次打開的導覽與小夥伴的語錄。

資料全是假的；模型是示範用的假後端。文字清單從頁面的 window.Companion 讀，不在測試裡再抄一份。
"""

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, expect

from jobapply import render
from jobapply.llm import demo_llm
from jobapply.models import Application, Company, Job
from jobapply.store import Store
from jobapply.web.app import create_app

from .helpers import RESUME, fill_headless, render_sample_pdf, serve

NOON = datetime(2026, 6, 1, 12, 0)
BUBBLE = "#pet .pet-bubble"
FORBIDDEN = ["女朋友", "女友", "男朋友", "男友", "老婆", "老公", "情人", "寶貝", "親愛的"]
# 履歷頁的預覽 iframe 是沙盒，讀 localStorage 會丟錯，所以要包起來
SEEN_GUIDE = "try { localStorage.setItem('guide-seen', '1'); } catch (error) {}"


def dialog_of(page: Page):
    return page.get_by_role("dialog", name="使用說明")


def companion(page: Page) -> dict:
    return page.evaluate("() => window.Companion")


def filled(text: str, nick: str) -> str:
    return text.replace("{nick}", nick)


def said(page: Page) -> str:
    bubble = page.locator(BUBBLE)
    expect(bubble).to_be_visible()
    return bubble.inner_text()


def open_fresh(browser: Browser, url: str, width: int = 1440) -> tuple[Page, Callable[[], None]]:
    """全新的瀏覽器分頁（沒看過導覽）；回傳分頁和關掉它的函式。"""
    context = browser.new_context(viewport={"width": width, "height": 800})
    page = context.new_page()
    page.set_default_timeout(30_000)
    page.goto(url)
    return page, context.close


def test_first_visit_shows_the_guide_and_remembers_it_was_closed(
    start_app: Callable[..., str], browser: Browser
) -> None:
    page, close = open_fresh(browser, start_app())
    try:
        dialog = dialog_of(page)
        expect(dialog.locator("h2")).to_have_text("嗨 涵涵，我是丞丞")
        data = companion(page)
        nick = data["NICK"]
        assert nick == "涵涵"
        for index, entry in enumerate(data["GUIDE"]):
            expect(dialog.locator("h2")).to_have_text(filled(entry["title"], nick))
            badge = dialog.locator(".badge")
            if 0 < index < len(data["GUIDE"]) - 1:
                expect(badge).to_have_text(f"{index}/5")
            else:
                expect(badge).to_be_hidden()
            if index == 0:
                expect(dialog.get_by_role("button", name="上一步")).to_be_hidden()
                dialog.get_by_role("button", name="帶我看一遍").click()
            elif index < len(data["GUIDE"]) - 1:
                dialog.get_by_role("button", name="下一步", exact=True).click()
        expect(dialog.get_by_text("— 丞丞")).to_be_visible()
        dialog.get_by_role("button", name="開始吧").click()
        expect(dialog).to_be_hidden()
        page.reload()
        expect(dialog_of(page)).to_be_hidden()
        page.get_by_role("button", name="使用說明").click()
        expect(dialog_of(page).locator("h2")).to_have_text("嗨 涵涵，我是丞丞")
    finally:
        close()


@pytest.mark.parametrize("how", ["escape", "outside", "x"])
def test_guide_closes_and_stays_closed(
    start_app: Callable[..., str], browser: Browser, how: str
) -> None:
    page, close = open_fresh(browser, start_app())
    try:
        expect(dialog_of(page)).to_be_visible()
        if how == "escape":
            page.keyboard.press("Escape")
        elif how == "outside":
            page.mouse.click(3, 3)
        else:
            dialog_of(page).get_by_role("button", name="關閉").click()
        expect(dialog_of(page)).to_be_hidden()
        assert page.evaluate("() => localStorage.getItem('guide-seen')") == "1"
        page.reload()
        expect(dialog_of(page)).to_be_hidden()
    finally:
        close()


def test_guide_has_no_input_fields(start_app: Callable[..., str], browser: Browser) -> None:
    page, close = open_fresh(browser, start_app())
    try:
        expect(dialog_of(page)).to_be_visible()
        assert dialog_of(page).locator("input, textarea, select").count() == 0
    finally:
        close()


@pytest.mark.parametrize("width", [700, 1440])
def test_guide_fits_inside_the_window(
    start_app: Callable[..., str], browser: Browser, width: int
) -> None:
    page, close = open_fresh(browser, start_app(), width)
    try:
        dialog = dialog_of(page)
        expect(dialog).to_be_visible()
        count = len(companion(page)["GUIDE"])
        for index in range(count):
            card = dialog.locator(".card")
            box = card.bounding_box()
            assert box is not None
            fits_across = box["x"] >= 0 and box["x"] + box["width"] <= width
            fits_down = box["y"] >= 0 and box["y"] + box["height"] <= 800
            assert fits_across and fits_down, f"第 {index} 頁超出視窗 {box}"
            size = page.evaluate(
                "() => ({scroll: document.documentElement.scrollWidth, inner: innerWidth})"
            )
            assert size["scroll"] <= size["inner"]
            if index < count - 1:
                dialog.get_by_role("button", name=re.compile("下一步|帶我看一遍")).click()
    finally:
        close()


def test_texts_do_not_name_a_relationship(page: Page, start_app: Callable[..., str]) -> None:
    page.goto(start_app())
    data = companion(page)
    texts = [data["NICK"], data["SIGN"]]
    for entry in data["GUIDE"]:
        texts += [entry["title"], *entry["body"]]
    for value in data["LINES"].values():
        texts += [value] if isinstance(value, str) else value
    for text in texts:
        for word in FORBIDDEN:
            assert word not in text, f"{word!r} 出現在 {text!r}"


def test_clicking_the_pet_chats_without_repeating(
    page: Page, start_app: Callable[..., str]
) -> None:
    page.clock.set_fixed_time(NOON)
    page.goto(start_app())
    data = companion(page)
    allowed = {filled(t, data["NICK"]) for t in data["LINES"]["chat"] + data["LINES"]["night"]}
    previous = ""
    for _ in range(6):
        # 小夥伴本體不接收滑鼠，用座標點它當下的中心
        x, y = page.evaluate(
            "() => { const r = document.querySelector('#pet button').getBoundingClientRect();"
            " return [r.left + r.width / 2, r.top + r.height / 2]; }"
        )
        page.mouse.click(x, y)
        text = said(page)
        assert text in allowed, text
        assert text != previous
        previous = text


@dataclass
class Site:
    base: str
    store: Store
    run: str
    step3: str
    app_id: str


@pytest.fixture(scope="module")
def site(browser: Browser, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Site]:
    """起一個有一輪結果與一份待確認申請的服務。"""
    root: Path = tmp_path_factory.mktemp("companion")
    store = Store(root / "db.sqlite")

    def fetcher(source: str, board: str) -> list[Job]:
        return [
            Job(
                id=f"{source}:{board}:{title}",
                source=source,
                company=board.capitalize(),
                title=title,
                location="San Francisco, CA",
                url=f"https://example.com/{board}/{title}",
                description="We build things with React and Python.",
            )
            for title in ("Backend Engineer", "Platform Engineer")
        ]

    app = create_app(
        store,
        demo_llm(),
        root / "data",
        fetcher=fetcher,
        pdf_renderer=render.to_pdf,
        filler=fill_headless,
        seed=[Company(source="greenhouse", board="acme", name="Acme")],
    )
    live = serve(app)
    context = browser.new_context(viewport={"width": 1440, "height": 800})
    context.add_init_script(SEEN_GUIDE)
    page = context.new_page()
    page.set_default_timeout(60_000)
    try:
        sample = render_sample_pdf(root / "sample.pdf")
        page.goto(f"{live.url}/resume")
        page.locator("input[type=file]").set_input_files(str(sample))
        page.get_by_role("button", name="匯入 PDF").click()
        expect(page.get_by_text("這份 Markdown 還沒有儲存")).to_be_visible()
        page.locator("textarea[name=markdown]").fill(RESUME)
        page.get_by_role("button", name="儲存公版履歷").click()
        expect(page.get_by_text("已儲存公版履歷。")).to_be_visible()
        page.goto(live.url)
        page.get_by_role("button", name="找適合我的職缺").click()
        expect(page.get_by_role("heading", name=re.compile("通過的職缺（"))).to_be_visible()
        run = page.url.removeprefix(live.url)
        page.get_by_role("link", name="審查修改").first.click()
        expect(page.get_by_text("共 3 條修改")).to_be_visible()
        app_id = page.url.rsplit("/", 1)[1].split("#")[0].split("?")[0]
        yield Site(live.url, store, run, f"/applications/{app_id}?step=3", app_id)
    finally:
        context.close()
        live.stop()
        store.close()


@contextmanager
def edits_set_to(site: Site, status: str | None) -> Iterator[Application]:
    """暫時把申請的每一條修改改成某個狀態（None 就不改）；離開時還原。"""
    item = site.store.get_application(site.app_id)
    assert item is not None
    if status is not None:
        decided = [e.model_copy(update={"status": status}) for e in item.edits]
        site.store.save_application(item.model_copy(update={"edits": decided}))
    try:
        yield item
    finally:
        site.store.save_application(item)


def test_accepting_and_rejecting_are_answered_on_the_next_page(site: Site, page: Page) -> None:
    with edits_set_to(site, None):
        page.goto(site.base + site.step3)
        page.locator("#edit-e1").get_by_role("button", name="接受", exact=True).click()
        expect(page.locator("#edit-e1 .tag")).to_have_text("已接受")
        expect(page.locator(BUBBLE)).to_have_text("收到，這條會改。")
        page.locator("#edit-e1").get_by_role("button", name="改回待確認").click()
        expect(page.locator("#edit-e1 .tag")).to_have_text("待確認")
        expect(page.locator(BUBBLE)).to_have_text("改回待確認了。")
        page.locator("#edit-e1").get_by_role("button", name="拒絕").click()
        expect(page.locator("#edit-e1 .tag")).to_have_text("已拒絕")
        reject = companion(page)["LINES"]["reject"]
        assert said(page) in reject


def test_accept_all_and_done_are_spoken(site: Site, page: Page) -> None:
    with edits_set_to(site, None):
        page.goto(site.base + site.step3)
        page.get_by_role("button", name="接受所有沒問題的").click()
        expect(page.locator(BUBBLE)).to_have_text("全部收下！")
    with edits_set_to(site, "rejected"):
        page.goto(site.base + site.step3)
        data = companion(page)
        done = {filled(t, data["NICK"]) for t in data["LINES"]["done"]}
        assert said(page) in done


def test_pending_edits_are_counted(site: Site, page: Page) -> None:
    with edits_set_to(site, None) as item:
        page.goto(site.base + site.step3)
        pending = sum(1 for e in item.edits if e.status == "pending")
        expect(page.locator(BUBBLE)).to_have_text(
            f"還有 {pending} 條等你決定。黃色標籤是公版履歷沒有的詞，那幾條看仔細一點。"
        )


def test_result_page_reports_its_numbers_and_blocked_is_comforted(site: Site, page: Page) -> None:
    page.goto(site.base + site.run)
    shortlisted = page.locator("[data-stat=shortlisted] .stat-value").inner_text().strip()
    passed = page.locator("[data-stat=passed] .stat-value").inner_text().strip()
    expect(page.locator(BUBBLE)).to_have_text(
        f"涵涵，我看完 {shortlisted} 則了，有 {passed} 則適合你。從分數最高的開始看吧！"
    )
    page.locator("#blocked summary").click()
    expect(page.locator(BUBBLE)).to_have_text(companion(page)["LINES"]["blocked"][0])


def test_error_page_says_bug_line(page: Page, start_app: Callable[..., str]) -> None:
    page.goto(start_app() + "/applications/nope")
    expect(page.locator("main .banner.error")).to_be_visible()
    bug = companion(page)["LINES"]["bug"]
    assert said(page) in bug


def test_idle_chat_comes_by_itself(page: Page, start_app: Callable[..., str]) -> None:
    page.goto(start_app() + "/?pet-chat=1500")
    data = companion(page)
    allowed = {filled(t, data["NICK"]) for t in data["LINES"]["chat"] + data["LINES"]["night"]}
    expect(page.locator(BUBBLE)).to_be_visible(timeout=3_000)
    assert said(page) in allowed


def test_pet_is_quiet_while_the_guide_is_open(
    start_app: Callable[..., str], browser: Browser
) -> None:
    page, close = open_fresh(browser, start_app() + "/?pet-chat=800")
    try:
        expect(dialog_of(page)).to_be_visible()
        page.wait_for_timeout(2_000)
        expect(page.locator(BUBBLE)).to_be_hidden()
    finally:
        close()
