"""e2e：亮暗開關與頁首外框。"""

from collections.abc import Callable
from urllib.parse import urlparse

from playwright.sync_api import Browser, Page, expect

BACKGROUND_JS = "() => getComputedStyle(document.body).backgroundColor"
SWITCH = "button[role=switch]"
SEEN_GUIDE = "try { localStorage.setItem('guide-seen', '1'); } catch (error) {}"  # 導覽不擋住


def lightness(color: str) -> float:
    """ "rgb(r, g, b)" 或 "oklch(L ...)" 這類寫法的亮度，0 到 1。"""
    values = color[color.index("(") + 1 : color.index(")")].replace("/", " ").replace(",", " ")
    numbers = [float(part.rstrip("%")) for part in values.split()[:3]]
    if color.startswith("oklch"):
        return numbers[0] / 100 if "%" in values.split()[0] else numbers[0]
    if color.startswith("oklab") or color.startswith("lab"):
        return numbers[0] / 100
    return sum(numbers) / (3 * 255)


def background(page: Page) -> float:
    return lightness(page.evaluate(BACKGROUND_JS))


def test_follows_the_system_when_nothing_is_remembered(
    start_app: Callable[..., str], browser: Browser
) -> None:
    url = start_app()
    results = {}
    for scheme in ("light", "dark"):
        context = browser.new_context(color_scheme=scheme)
        context.add_init_script(SEEN_GUIDE)
        page = context.new_page()
        page.goto(url)
        results[scheme] = (background(page), page.locator("html").get_attribute("data-theme"))
        context.close()
    assert results["light"][0] > 0.7
    assert results["dark"][0] < 0.4
    assert results["light"][1] is None
    assert results["dark"][1] is None


def test_switch_changes_theme_and_remembers_it(start_app: Callable[..., str], page: Page) -> None:
    page.goto(start_app())
    toggle = page.locator(SWITCH)
    light = background(page)
    expect(toggle).to_have_attribute("aria-checked", "false")
    expect(toggle).to_have_attribute("aria-label", "切換成暗色")

    toggle.click()
    expect(page.locator("html")).to_have_attribute("data-theme", "dim")
    expect(toggle).to_have_attribute("aria-checked", "true")
    expect(toggle).to_have_attribute("aria-label", "切換成亮色")
    page.wait_for_timeout(500)
    assert background(page) < light

    page.reload()
    expect(page.locator("html")).to_have_attribute("data-theme", "dim")
    expect(page.locator(SWITCH)).to_have_attribute("aria-checked", "true")

    page.locator(SWITCH).click()
    expect(page.locator("html")).to_have_attribute("data-theme", "silk")
    expect(page.locator(SWITCH)).to_have_attribute("aria-checked", "false")


def test_dark_system_can_be_switched_to_light(
    start_app: Callable[..., str], browser: Browser
) -> None:
    context = browser.new_context(color_scheme="dark")
    context.add_init_script(SEEN_GUIDE)
    page = context.new_page()
    page.goto(start_app())
    expect(page.locator(SWITCH)).to_have_attribute("aria-checked", "true")
    page.locator(SWITCH).click()
    expect(page.locator("html")).to_have_attribute("data-theme", "silk")
    page.wait_for_timeout(500)
    assert background(page) > 0.7
    context.close()


def test_page_only_loads_from_its_own_origin(start_app: Callable[..., str], page: Page) -> None:
    url = start_app()
    hosts: set[str] = set()
    page.on("request", lambda request: hosts.add(urlparse(request.url).netloc))
    page.goto(url)
    page.wait_for_load_state("networkidle")
    assert hosts == {urlparse(url).netloc}


def test_header_fits_at_700_wide_without_scrolling_sideways(
    start_app: Callable[..., str], page: Page
) -> None:
    page.set_viewport_size({"width": 700, "height": 900})
    page.goto(start_app())
    size = page.evaluate(
        "() => ({scroll: document.documentElement.scrollWidth, inner: window.innerWidth})"
    )
    assert size["scroll"] <= size["inner"]
    for locator in (
        page.locator("a.brand"),
        page.locator(SWITCH),
        page.locator("ol.steps li").last,
    ):
        box = locator.bounding_box()
        assert box is not None
        assert box["x"] >= 0
        assert box["x"] + box["width"] <= 700
    expect(page.locator("ol.steps li")).to_have_count(5)
