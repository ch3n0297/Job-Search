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

PET_CENTER_JS = """() => {
    const r = document.querySelector('#pet button').getBoundingClientRect();
    return [r.left + r.width / 2, r.top + r.height / 2];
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


def click_pet_center(page: Page) -> None:
    """小夥伴本體不接收滑鼠，所以用座標點它當下的中心，不用 locator。"""
    x, y = page.evaluate(PET_CENTER_JS)
    page.mouse.click(x, y)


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
    click_pet_center(page)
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


@contextmanager
def still_pet_page(site: Site, browser: Browser, path: str) -> Iterator[Page]:
    """減少動態：小夥伴固定站在頁首的站台，不用靠等待去賭它在哪。"""
    context = browser.new_context(
        reduced_motion="reduce", viewport={"width": 1440, "height": HEIGHT}
    )
    context.add_init_script(SEEN_GUIDE)
    page = context.new_page()
    try:
        page.goto(site.base + path)
        expect(page.locator("#pet")).to_be_visible()
        yield page
    finally:
        context.close()


# 小夥伴本體中心點底下，有沒有可以點的元素（有的話點下去會落在那個元素上，不算點到小夥伴）
CLICKABLE_UNDER_PET_JS = """() => {
    const r = document.querySelector('#pet button').getBoundingClientRect();
    const x = r.left + r.width / 2, y = r.top + r.height / 2;
    return document.elementsFromPoint(x, y).some((n) => n.closest(
        'a[href], button, input, select, textarea, summary, label, [role=button]'));
}"""


COUNT_PET_CLICKS_JS = """() => {
    window.__petClicks = 0;
    document.addEventListener('pet:click', () => { window.__petClicks++; });
}"""


def test_clicking_the_pet_body_makes_it_speak(site: Site, browser: Browser) -> None:
    with still_pet_page(site, browser, site.step3) as page:
        assert not page.evaluate(CLICKABLE_UNDER_PET_JS), "前提不成立：小夥伴中心底下有可以點的元素"
        page.evaluate(COUNT_PET_CLICKS_JS)
        click_pet_center(page)
        expect(page.locator("#pet .pet-bubble")).to_be_visible()
        assert page.evaluate("() => window.__petClicks") == 1


def test_pet_body_never_gets_in_the_way_of_clicks(site: Site, browser: Browser) -> None:
    with still_pet_page(site, browser, site.step3) as page:
        inside = page.evaluate(
            """() => {
                const r = document.querySelector('#pet button').getBoundingClientRect();
                return document.elementsFromPoint(r.left + r.width / 2, r.top + r.height / 2)
                    .some((n) => n.closest('#pet'));
            }"""
        )
        assert not inside, "小夥伴本體接收滑鼠，會擋住底下的元素"


def test_enter_on_the_focused_pet_speaks_exactly_once(site: Site, browser: Browser) -> None:
    with still_pet_page(site, browser, site.step3) as page:
        page.evaluate(COUNT_PET_CLICKS_JS)
        page.locator("#pet button").focus()
        page.keyboard.press("Enter")
        expect(page.locator("#pet .pet-bubble")).to_be_visible()
        assert page.evaluate("() => window.__petClicks") == 1


def test_cursor_is_a_hand_only_when_the_pet_itself_is_under_it(
    site: Site, browser: Browser
) -> None:
    with still_pet_page(site, browser, site.step3) as page:
        hand = "() => document.documentElement.classList.contains('pet-hover')"
        page.mouse.move(5, 300)
        assert not page.evaluate(hand), "游標不在小夥伴身上卻變成手指"
        x, y = page.evaluate(PET_CENTER_JS)
        page.mouse.move(x, y)
        assert page.evaluate(hand), "游標在小夥伴身上卻不是手指"
        probe = page.evaluate(PROBE_OVER_PET_JS, False)
        assert probe["overlapped"], probe
        page.mouse.move(probe["x"], probe["y"])
        assert not page.evaluate(hand), "游標在重疊的按鈕上，手指不該是小夥伴造成的"


# 在小夥伴本體上放一顆 z-index 比它低的測試按鈕（留在頁面上，量完用 FINISH_PROBE_JS 拿掉），
# 等幾幀後重讀本體矩形，確認此刻確實和按鈕相交，才在相交區中心量最上層是誰；
# 不相交就依本體現在的位置重放（最多 60 次）。
# 按鈕會記下自己收到幾次 click、小夥伴發了幾次 pet:click、泡泡的字有沒有變。
PROBE_OVER_PET_JS = """async (corner) => {
    const frames = (n) => new Promise((done) => {
        const step = () => (n-- > 0 ? requestAnimationFrame(step) : done());
        step();
    });
    const body = document.querySelector('#pet button');
    const probe = document.createElement('button');
    probe.id = 'probe';
    probe.textContent = 'x';
    const bubble = document.querySelector('#pet .pet-bubble');
    window.__probe = {clicks: 0, petClicks: 0, text: bubble.textContent, hidden: bubble.hidden};
    probe.addEventListener('click', () => { window.__probe.clicks++; });
    document.addEventListener('pet:click', () => { window.__probe.petClicks++; });
    probe.style.cssText = 'position:fixed;z-index:29;margin:0;padding:0;border:0;overflow:hidden';
    document.body.append(probe);
    const place = (r) => {
        const box = corner ? {l: r.left + 4, t: r.top + 4, w: 20, h: 12}
                           : {l: r.left, t: r.top, w: r.width, h: r.height};
        Object.assign(probe.style, {left: box.l + 'px', top: box.t + 'px',
                                    width: box.w + 'px', height: box.h + 'px'});
    };
    const at = (x, y) => document.elementsFromPoint(x, y)[0];
    let result = {overlapped: false};
    for (let attempt = 1; attempt <= 60 && !result.overlapped; attempt++) {
        place(body.getBoundingClientRect());
        await frames(4);
        const a = body.getBoundingClientRect(), b = probe.getBoundingClientRect();
        const l = Math.max(a.left, b.left), r = Math.min(a.right, b.right);
        const t = Math.max(a.top, b.top), d = Math.min(a.bottom, b.bottom);
        if (r - l < 2 || d - t < 2) continue;
        const x = (l + r) / 2, y = (t + d) / 2, top = at(x, y);
        result = {overlapped: true, attempt, x, y, onProbe: top === probe,
                  top: top.id || top.tagName,
                  mode: document.getElementById('pet').dataset.mode,
                  center: [(a.left + a.right) / 2, (a.top + a.bottom) / 2]};
    }
    return result;
}"""

FINISH_PROBE_JS = """() => {
    document.getElementById('probe').remove();
    const bubble = document.querySelector('#pet .pet-bubble');
    return {clicks: window.__probe.clicks, petClicks: window.__probe.petClicks,
            bubbleChanged: bubble.textContent !== window.__probe.text
                || bubble.hidden !== window.__probe.hidden};
}"""


@pytest.mark.parametrize("corner", [False, True], ids=["whole", "corner"])
@pytest.mark.parametrize("reduced", [False, True], ids=["animated", "reduced-motion"])
def test_pet_body_lets_clicks_through_to_what_it_overlaps(
    site: Site, browser: Browser, reduced: bool, corner: bool
) -> None:
    context = browser.new_context(
        reduced_motion="reduce" if reduced else "no-preference",
        viewport={"width": 1440, "height": HEIGHT},
    )
    context.add_init_script(SEEN_GUIDE)
    page = context.new_page()
    try:
        page.goto(site.base + site.step3)
        expect(page.locator("#pet")).to_be_visible()
        result = page.evaluate(PROBE_OVER_PET_JS, corner)
        assert result["overlapped"], f"放了 60 次都沒有和小夥伴相交 {result}"
        assert result["onProbe"], f"重疊處最上層是 {result['top']}，不是按鈕 {result}"
        page.mouse.click(result["x"], result["y"])
        done = page.evaluate(FINISH_PROBE_JS)
        assert done["clicks"] == 1, f"點重疊處，按鈕沒有收到 click {done}"
        assert done["petClicks"] == 0, f"點重疊處，小夥伴發了 pet:click {done}"
        assert not done["bubbleChanged"], f"點重疊處，小夥伴卻說話了 {done}"
    finally:
        context.close()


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
