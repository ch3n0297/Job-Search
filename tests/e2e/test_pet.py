"""e2e：小夥伴。站在卡片上緣、不擋字、換立足點用跳的、睡著不動、依情境換動作。

資料全是假的；模型是示範用的假後端。
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, expect

from jobapply import render
from jobapply.llm import demo_llm
from jobapply.models import Application, Company, Job
from jobapply.store import Store
from jobapply.web.app import create_app

from .helpers import RESUME, fill_headless, render_sample_pdf, serve

WIDTHS = [700, 1440]
HEIGHT = 600
# 導覽不擋住這些測試；履歷頁的預覽 iframe 是沙盒，讀 localStorage 會丟錯，所以要包起來
SEEN_GUIDE = "try { localStorage.setItem('guide-seen', '1'); } catch (error) {}"

# 量測：小夥伴現在的模式、腳有沒有踩在某個立足點的上緣、身體有沒有和看得見的文字相交
MEASURE_JS = """() => {
    const p = document.getElementById('pet'), s = document.getElementById('pet-svg');
    const x = +p.dataset.x, y = +p.dataset.y, feet = y + 36;
    const tops = [...document.querySelectorAll('[data-plat]')].filter((n) => n.offsetParent)
        .map((n) => Math.round(n.getBoundingClientRect().top));
    const grounded = tops.some((t) => Math.abs(feet - 3 - t) <= 2)
        || Math.abs(feet - innerHeight) <= 2;
    let hit = 0;
    const body = {l: x + 2, r: x + 54, t: y + 2, b: y + 30};
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const range = document.createRange();
    let node;
    while ((node = walker.nextNode())) {
        if (!node.nodeValue.trim()) continue;
        const parent = node.parentElement;
        if (parent.closest('#pet,script,style')) continue;
        range.selectNodeContents(node);
        for (const r of range.getClientRects()) {
            if (r.width && r.height && r.left < body.r && r.right > body.l
                && r.top < body.b && r.bottom > body.t) {
                const top = document.elementsFromPoint(
                    Math.max(r.left, body.l) + 1, Math.max(r.top, body.t) + 1,
                ).find((z) => !z.closest('#pet'));
                if (top && (parent.contains(top) || top === parent)) { hit++; break; }
            }
        }
    }
    return {mode: p.dataset.mode, on: p.dataset.on, x, feet, grounded, hit,
            act: s.dataset.act, frame: s.dataset.frame};
}"""

# 記下整個過程裡看過的模式（跳得很快，用取樣會漏掉）
RECORD_MODES_JS = """() => {
    window.__modes = new Set();
    const pet = document.getElementById('pet');
    const note = () => window.__modes.add(pet.dataset.mode);
    note();
    new MutationObserver(note).observe(pet, {attributes: true, attributeFilter: ['data-mode']});
}"""

SCROLL_TO_BUTTON_JS = """(id) => {
    const card = document.getElementById(id);
    const button = [...card.querySelectorAll('button')]
        .find((b) => !b.disabled && ['接受', '拒絕'].includes(b.innerText.trim()));
    button.scrollIntoView({block: 'center'});
}"""

TOP_AT_BUTTON_JS = """(id) => {
    const card = document.getElementById(id);
    const button = [...card.querySelectorAll('button')]
        .find((b) => !b.disabled && ['接受', '拒絕'].includes(b.innerText.trim()));
    const r = button.getBoundingClientRect();
    const top = document.elementsFromPoint(r.left + r.width / 2, r.top + r.height / 2)[0];
    return !!top.closest('#pet');
}"""

BUBBLE_BOX_JS = """() => {
    const r = document.querySelector('#pet .pet-bubble').getBoundingClientRect();
    return {left: r.left, right: r.right, top: r.top, bottom: r.bottom,
            width: innerWidth, height: innerHeight};
}"""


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
    root: Path = tmp_path_factory.mktemp("pet")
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
    context = browser.new_context(viewport={"width": 1440, "height": HEIGHT})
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


def measure(page: Page) -> dict:
    return page.evaluate(MEASURE_JS)


def assert_standing_ok(sample: dict, where: str) -> None:
    if sample["mode"] == "jump":
        return
    assert sample["grounded"], f"{where}：腳沒有踩在立足點上 {sample}"
    assert sample["hit"] == 0, f"{where}：擋到字 {sample}"


def open_page(page: Page, url: str, width: int) -> None:
    page.set_viewport_size({"width": width, "height": HEIGHT})
    page.goto(url)
    expect(page.locator("#pet")).to_be_visible()
    page.evaluate(RECORD_MODES_JS)


def scroll_positions(page: Page) -> list[int]:
    total = page.evaluate("() => document.documentElement.scrollHeight - innerHeight")
    steps = list(range(0, max(total, 0) + 1, 120))
    return steps + steps[::-1]


@pytest.fixture(params=["run", "step3"])
def where(request: pytest.FixtureRequest, site: Site) -> str:
    return site.base + getattr(site, request.param)


@pytest.mark.parametrize("width", WIDTHS)
def test_stands_on_a_platform_without_covering_text(
    site: Site, page: Page, where: str, width: int
) -> None:
    open_page(page, where, width)
    for index in range(20):
        assert_standing_ok(measure(page), f"{where} {width} 寬 靜止第 {index} 次")
        page.wait_for_timeout(100)


@pytest.mark.parametrize("width", WIDTHS)
def test_scrolling_never_floats_it(site: Site, page: Page, where: str, width: int) -> None:
    open_page(page, where, width)
    page.wait_for_timeout(800)
    for position in scroll_positions(page):
        page.evaluate("(y) => window.scrollTo(0, y)", position)
        for index in range(6):
            page.wait_for_timeout(80)
            assert_standing_ok(measure(page), f"{where} {width} 寬 捲到 {position} 第 {index} 次")
    page.wait_for_timeout(1500)
    assert_standing_ok(measure(page), f"{where} {width} 寬 捲完之後")
    assert "jump" in page.evaluate("() => [...window.__modes]"), "整個過程沒有跳過"


def test_hidden_below_700_wide(site: Site, page: Page) -> None:
    page.set_viewport_size({"width": 699, "height": HEIGHT})
    page.goto(site.base)
    expect(page.locator("#pet")).to_be_hidden()


def test_falls_asleep_and_stays_put_until_something_happens(site: Site, page: Page) -> None:
    page.goto(f"{site.base}/?pet-sleep=1500")
    page.wait_for_timeout(2500)
    expect(page.locator("#pet-svg")).to_have_attribute("data-act", "sleep")
    xs, modes = set(), set()
    for _ in range(20):
        sample = measure(page)
        xs.add(sample["x"])
        modes.add(sample["mode"])
        page.wait_for_timeout(100)
    assert len(xs) == 1, f"睡著時還在動 {xs}"
    assert modes == {"stand"}
    page.mouse.move(300, 300)
    page.mouse.move(320, 310)
    expect(page.locator("#pet-svg")).not_to_have_attribute("data-act", "sleep")


def test_run_page_reads_a_book_then_pushes_glasses_when_a_row_is_open(
    site: Site, page: Page
) -> None:
    page.goto(site.base + site.run)
    svg = page.locator("#pet-svg")
    expect(svg).to_have_attribute("data-act", "book")
    toggle = page.locator("#passed .match-toggle").first
    toggle.click()
    expect(svg).to_have_attribute("data-act", "glasses")
    toggle.click()
    expect(svg).to_have_attribute("data-act", "book")


def test_review_page_reads_the_paper_or_points_at_a_warning(site: Site, page: Page) -> None:
    page.goto(site.base + site.step3)
    warned = page.evaluate(
        """() => {
            const card = document.querySelector('[data-pet=todo]');
            return !!card.querySelector('.banner.warn, .banner.error');
        }"""
    )
    expect(page.locator("#pet-svg")).to_have_attribute("data-act", "point" if warned else "paper")


def test_review_page_cheers_when_everything_is_decided(site: Site, page: Page) -> None:
    with edits_set_to(site, "rejected"):
        page.goto(site.base + site.step3)
        expect(page.locator("#pet-svg")).to_have_attribute("data-act", "cheer")


def test_accepting_an_edit_shows_a_short_yes(site: Site, page: Page) -> None:
    with edits_set_to(site, None):
        page.goto(site.base + site.step3)
        page.locator("#edit-e1").get_by_role("button", name="接受", exact=True).click()
        expect(page.locator("#edit-e1 .tag")).to_have_text("已接受")
        svg = page.locator("#pet-svg")
        expect(svg).to_have_attribute("data-act", "yes")
        expect(svg).not_to_have_attribute("data-act", "yes", timeout=5_000)


def test_rejecting_an_edit_shows_a_short_no(site: Site, page: Page) -> None:
    with edits_set_to(site, None):
        page.goto(site.base + site.step3)
        page.locator("#edit-e1").get_by_role("button", name="拒絕").click()
        expect(page.locator("#edit-e1 .tag")).to_have_text("已拒絕")
        expect(page.locator("#pet-svg")).to_have_attribute("data-act", "no")


def test_busy_form_makes_it_think(site: Site, page: Page) -> None:
    page.goto(f"{site.base}/jobs")
    page.evaluate(
        "() => document.querySelector('form[data-busy-text]').addEventListener("
        "'submit', (event) => event.preventDefault())"
    )
    page.get_by_role("button", name="找職缺").click()
    expect(page.locator("#pet-svg")).to_have_attribute("data-act", "think")


@pytest.mark.parametrize("width", WIDTHS)
def test_clicking_it_says_something_inside_the_window(site: Site, page: Page, width: int) -> None:
    open_page(page, site.base, width)
    page.wait_for_timeout(1500)
    page.locator("#pet button").click()
    bubble = page.locator("#pet .pet-bubble")
    expect(bubble).to_be_visible()
    data = page.evaluate("() => window.Companion")
    lines = data["LINES"]["chat"] + data["LINES"]["night"]
    allowed = [t.replace("{nick}", data["NICK"]) for t in lines]
    expect(bubble).to_have_text(re.compile("|".join(re.escape(t) for t in allowed)))
    expect(bubble).to_have_attribute("role", "status")
    box = page.evaluate(BUBBLE_BOX_JS)
    assert box["left"] >= 0 and box["right"] <= box["width"], f"左右超出視窗 {box}"
    assert box["top"] >= 0 and box["bottom"] <= box["height"], f"上下超出視窗 {box}"


def test_bubble_does_not_take_clicks(site: Site, page: Page) -> None:
    open_page(page, site.base, 1440)
    page.evaluate("() => window.Pet.say('測試', 5000)")
    bubble = page.locator("#pet .pet-bubble")
    expect(bubble).to_be_visible()
    hit = page.evaluate(
        """() => {
            const bubble = document.querySelector('#pet .pet-bubble');
            const r = bubble.getBoundingClientRect();
            return document.elementsFromPoint(r.left + r.width / 2, r.top + r.height / 2)
                .some((n) => n === bubble || bubble.contains(n));
        }"""
    )
    assert not hit, "泡泡接收點擊，會擋住底下的按鈕"


def test_pet_body_still_takes_clicks(site: Site, page: Page) -> None:
    open_page(page, site.base, 1440)
    page.wait_for_timeout(500)
    ok = page.evaluate(
        """() => {
            const button = document.querySelector('#pet button');
            const r = button.getBoundingClientRect();
            const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
            return top === button || button.contains(top);
        }"""
    )
    assert ok, "小夥伴本體點不到"


def test_reduced_motion_keeps_it_on_the_header_perch(site: Site, browser: Browser) -> None:
    context = browser.new_context(reduced_motion="reduce", viewport={"width": 1440, "height": 600})
    context.add_init_script(SEEN_GUIDE)
    page = context.new_page()
    try:
        page.goto(site.base + site.step3)
        expect(page.locator("#pet")).to_be_visible()
        page.wait_for_timeout(500)
        first = measure(page)
        assert first["on"] == "perch"
        page.wait_for_timeout(2000)
        second = measure(page)
        assert (second["x"], second["mode"], second["on"]) == (first["x"], "stand", "perch")
    finally:
        context.close()


def test_does_not_cover_the_edit_buttons_at_700(site: Site, page: Page) -> None:
    open_page(page, site.base + site.step3, 700)
    for card_id in page.eval_on_selector_all(".edit", "(cards) => cards.map((c) => c.id)"):
        page.evaluate(SCROLL_TO_BUTTON_JS, card_id)
        for _ in range(8):  # 捲過去之後小夥伴可能還在跳，連續取樣直到穩定都沒蓋住
            page.wait_for_timeout(150)
        for _ in range(10):
            assert not page.evaluate(TOP_AT_BUTTON_JS, card_id), f"小夥伴蓋住 {card_id} 的按鈕"
            page.wait_for_timeout(100)


@pytest.mark.parametrize(
    "path",
    ["/", "/resume", "/jobs", "/companies", "RUN", "STEP3", "/applications/{id}?step=4"],
)
def test_every_page_loads_without_script_errors(site: Site, page: Page, path: str) -> None:
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    url = {"RUN": site.run, "STEP3": site.step3}.get(path, path).replace("{id}", site.app_id)
    page.goto(site.base + url)
    expect(page.locator("#pet")).to_be_visible()
    page.wait_for_timeout(1500)
    assert errors == []
