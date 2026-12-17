"""e2e：版面守衛。每一頁在四種寬度下，不橫向超出視窗，也沒有被擠成直排的按鈕。

資料全是假的：長一點的職稱、公司名與地點，讓窄欄位的問題量得出來。
"""

import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, expect

from jobapply import render
from jobapply.llm import demo_llm
from jobapply.models import Company, Job
from jobapply.store import Store
from jobapply.web.app import create_app

from .helpers import RESUME, fill_headless, render_sample_pdf, serve

WIDTHS = [700, 1024, 1440, 1920]
HEIGHT = 900

LONG_COMPANIES = {
    "northwind": "Northwind Traders International Holdings",
    "contoso": "Contoso Advanced Manufacturing Partners",
    "fabrikam": "Fabrikam Consolidated Software Services",
}
LONG_LOCATION = "San Francisco Bay Area, California, USA"
LONG_REASON = (
    "履歷裡的 React 與 Python 專案經驗和職缺要求直接對得上，近兩年也帶過三人小組，"
    "做過資料管線與後端服務的效能調校，部署到雲端並維運過，"
    "職缺提到的測試與持續整合流程也都有實際做過，整體符合度很高。"
)
LONG_GAP = (
    "職缺希望有大型分散式系統的設計經驗，履歷只寫到單一服務的規模；"
    "也提到需要帶領跨部門專案與撰寫對外技術文件，這兩項履歷沒有明確的例子，"
    "面試前最好補上具體的數字與成果說明。"
)
LONG_BEFORE = (
    "Built and maintained a customer facing dashboard with React, handling filtering, sorting "
    "and exporting of large tables, and worked with the backend team on pagination, caching "
    "and error handling so that the page stayed responsive for accounts with many thousands "
    "of records, "
    "https://example.com/a/very/long/path/that/could/push/the/layout/wider/than/it/should "
    "while also writing tests and documentation for every release."
)
LONG_AFTER = (
    "Built and maintained a customer facing analytics dashboard with React and Python, handling "
    "filtering, sorting and exporting of large tables, and worked with the backend team on "
    "pagination, caching and error handling so that the page stayed responsive for accounts "
    "with many thousands of records, "
    "https://example.com/a/very/long/path/that/could/push/the/layout/wider/than/it/should "
    "while also writing tests and documentation for every release."
)
LONG_SALARY = "USD 150,000 - 210,000 per year plus equity, annual bonus and relocation support"
LONG_ERROR_TEXT = (
    "連線逾時：第一次請求沒有在時限內回應，重試兩次後仍然失敗，伺服器最後回傳的內容是"
    "一段很長的說明，包含錯誤代碼與建議的處理方式，請稍後再試或確認徵才系統的代號是否正確。"
)
LONG_ERROR_URL = (
    "https://boards-api.example.com/v1/boards/" + "a-very-long-board-name-" * 8 + "jobs"
)
LONG_TITLES = [
    "Backend Platform Reliability Engineer Group",
    "Distributed Systems Software Engineer Pro",
]

OVERFLOW_JS = """() => ({
    scroll: document.documentElement.scrollWidth,
    inner: window.innerWidth,
})"""

NARROW_BUTTONS_JS = """() => {
    const found = [];
    const selector = "button, a.button, a.btn, [role=button]";
    for (const el of document.querySelectorAll(selector)) {
        const text = el.innerText.trim();
        const rect = el.getBoundingClientRect();
        if (rect.width === 0 || rect.height === 0) continue;  // 收合的 details 裡看不見
        if ([...text].length < 2) continue;
        if (rect.width < rect.height) {
            found.push(`${text}（寬 ${rect.width}px、高 ${rect.height}px）`);
        }
    }
    return found;
}"""


def overflow_problem(page: Page) -> str | None:
    """規則 A：頁面不能橫向超出視窗。"""
    size = page.evaluate(OVERFLOW_JS)
    if size["scroll"] > size["inner"]:
        return f"scrollWidth {size['scroll']} > {size['inner']}"
    return None


def narrow_button_problems(page: Page) -> list[str]:
    """規則 B：看得見的按鈕（文字 2 字以上）不能比它的高度還窄。"""
    return page.evaluate(NARROW_BUTTONS_JS)


def layout_problems(page: Page) -> list[str]:
    problems = []
    if (overflow := overflow_problem(page)) is not None:
        problems.append(f"規則 A 超出：{overflow}")
    for found, count in Counter(narrow_button_problems(page)).items():
        problems.append(f"規則 B 直排按鈕：{found} x{count}")
    return problems


# ---- 規則自測 ----


def sample(page: Page, body: str) -> None:
    page.set_viewport_size({"width": 700, "height": HEIGHT})
    page.set_content(f"<html><body>{body}</body></html>")


def test_rule_a_catches_a_page_wider_than_the_window(page: Page) -> None:
    sample(page, '<div style="width: 2000px">wide</div>')
    problem = overflow_problem(page)
    assert problem is not None
    assert "> 700" in problem


def test_rule_a_accepts_a_full_width_block(page: Page) -> None:
    sample(page, '<div style="width: 100%">fits</div>')
    assert overflow_problem(page) is None


def test_rule_b_catches_a_button_squeezed_into_a_column(page: Page) -> None:
    sample(page, '<button style="width: 30px; word-break: break-all">審查修改</button>')
    problems = narrow_button_problems(page)
    assert len(problems) == 1
    assert "審查修改" in problems[0]


def test_rule_b_catches_a_daisyui_link_button_squeezed_into_a_column(page: Page) -> None:
    sample(
        page,
        '<a class="btn" style="display: inline-block; width: 30px; '
        'word-break: break-all">審查修改</a>',
    )
    problems = narrow_button_problems(page)
    assert len(problems) == 1
    assert "審查修改" in problems[0]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("<button>審查修改</button>", id="normal-button"),
        pytest.param('<button style="width: 10px">✓</button>', id="one-character-button"),
        pytest.param(
            '<details><summary>更多</summary><button style="width: 30px; '
            'word-break: break-all">審查修改</button></details>',
            id="button-in-closed-details",
        ),
    ],
)
def test_rule_b_accepts_buttons_that_are_fine(page: Page, body: str) -> None:
    sample(page, body)
    assert narrow_button_problems(page) == []


# ---- 帶到有資料的狀態 ----


def long_fetcher(source: str, board: str) -> list[Job]:
    jobs = []
    for title in LONG_TITLES:
        jobs.append(
            Job(
                id=f"{source}:{board}:{title}",
                source=source,
                company=LONG_COMPANIES[board],
                title=title,
                location=LONG_LOCATION,
                salary_text=LONG_SALARY,
                url=f"https://example.com/{board}/{title}",
                description="We build things with React and Python.",
            )
        )
    return jobs


@pytest.fixture(scope="module")
def site(browser: Browser, tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, str]]:
    """起一個有資料的服務，回傳每一頁的路徑。"""
    root: Path = tmp_path_factory.mktemp("layout")
    store = Store(root / "db.sqlite")
    seed = [
        Company(source="greenhouse", board=board, name=name)
        for board, name in LONG_COMPANIES.items()
    ]
    app = create_app(
        store,
        demo_llm(),
        root / "data",
        fetcher=long_fetcher,
        pdf_renderer=render.to_pdf,
        filler=fill_headless,
        seed=seed,
    )
    live = serve(app)
    context = browser.new_context(viewport={"width": 1440, "height": HEIGHT})
    # 導覽不擋住這些測試；沙盒 iframe 讀 localStorage 會丟錯，所以要包起來
    context.add_init_script("try { localStorage.setItem('guide-seen', '1'); } catch (e) {}")
    page = context.new_page()
    page.set_default_timeout(60_000)
    try:
        base = live.url
        # 履歷輪廓與基本資料是匯入 PDF 時抽出來的；匯入後把內文換成有條列的版本再存
        sample = render_sample_pdf(root / "sample.pdf")
        page.goto(f"{base}/resume")
        page.locator("input[type=file]").set_input_files(str(sample))
        page.get_by_role("button", name="匯入 PDF").click()
        expect(page.get_by_text("這份 Markdown 還沒有儲存")).to_be_visible()
        page.locator("textarea[name=markdown]").fill(RESUME)
        page.get_by_role("button", name="儲存公版履歷").click()
        expect(page.get_by_text("已儲存公版履歷。")).to_be_visible()

        page.goto(base)
        page.get_by_role("button", name="找適合我的職缺").click()
        expect(page.get_by_role("heading", name=re.compile("通過的職缺（"))).to_be_visible()
        run_path = page.url.removeprefix(base)
        # 示範模型的理由與落差很短，換成約 200 字的，才量得出長文字撐壞版面
        store.save_matches(
            [
                m.model_copy(update={"reason": LONG_REASON, "gap": LONG_GAP})
                for m in store.list_matches()
            ]
        )
        page.get_by_role("link", name="審查修改").first.click()
        expect(page.get_by_text("共 3 條修改")).to_be_visible()
        app_id = page.url.rsplit("/", 1)[1].split("#")[0].split("?")[0]
        application = f"/applications/{app_id}"
        # 步驟三的原文與改寫換成各約 300 字元的，並排對照才量得出長文字撐壞版面
        item = store.get_application(app_id)
        assert item is not None
        store.save_application(
            item.model_copy(
                update={
                    "edits": [
                        e.model_copy(update={"before": LONG_BEFORE, "after": LONG_AFTER})
                        if e.op == "rewrite"
                        else e
                        for e in item.edits
                    ]
                }
            )
        )
        # 公司名單：兩家有很長的失敗原因（一段文字、一個沒有空白的網址），一家停用
        store.record_fetch("greenhouse", "northwind", at="x", error=LONG_ERROR_TEXT)
        store.record_fetch("greenhouse", "contoso", at="x", error=f"HTTP 500 {LONG_ERROR_URL}")
        store.set_company_enabled("greenhouse", "fabrikam", False)
        yield {
            "home": "/",
            "resume": "/resume",
            "jobs": "/jobs",
            "companies": "/companies",
            "run": run_path,
            "step3": f"{application}?step=3",
            "step4": f"{application}?step=4",
            "step5": f"{application}?step=5",
            "base": base,
        }
    finally:
        context.close()
        live.stop()
        store.close()


PAGES = ["home", "resume", "jobs", "companies", "run", "step3", "step4", "step5"]


@pytest.mark.parametrize(
    "name, width",
    [pytest.param(n, w, id=f"{n}-{w}") for n in PAGES for w in WIDTHS],
)
def test_page_fits_the_window_without_squeezed_buttons(
    site: dict[str, str], page: Page, name: str, width: int
) -> None:
    page.set_viewport_size({"width": width, "height": HEIGHT})
    response = page.goto(site["base"] + site[name])
    assert response is not None
    assert response.status == 200, f"{name} 回應 {response.status}"
    problems = layout_problems(page)
    assert not problems, f"{name} 在 {width} 寬：" + "；".join(problems)


@pytest.mark.parametrize("width, side_by_side", [(1100, True), (700, False)])
def test_resume_profile_name_fields_follow_the_width(
    site: dict[str, str], page: Page, width: int, side_by_side: bool
) -> None:
    page.set_viewport_size({"width": width, "height": HEIGHT})
    page.goto(site["base"] + site["resume"])
    first = page.locator("input[name=first_name]").bounding_box()
    last = page.locator("input[name=last_name]").bounding_box()
    assert first is not None and last is not None
    if side_by_side:
        assert first["y"] == last["y"], f"{width} 寬：名與姓沒有並排 {first} {last}"
        assert first["x"] < last["x"]
    else:
        assert last["y"] > first["y"], f"{width} 寬：名與姓沒有上下排 {first} {last}"


def test_home_lists_applications_with_wide_open_buttons_at_700(
    site: dict[str, str], page: Page
) -> None:
    page.set_viewport_size({"width": 700, "height": HEIGHT})
    page.goto(site["base"])
    links = page.get_by_role("link", name="開啟")
    assert links.count() > 0, "案例裡沒有申請紀錄，量不到「開啟」"
    for index in range(links.count()):
        box = links.nth(index).bounding_box()
        assert box is not None
        assert box["width"] > box["height"], f"「開啟」寬 {box['width']}、高 {box['height']}"


@pytest.mark.parametrize("width, side_by_side", [(1100, True), (700, False)])
def test_jobs_page_cards_follow_the_width(
    site: dict[str, str], page: Page, width: int, side_by_side: bool
) -> None:
    page.set_viewport_size({"width": width, "height": HEIGHT})
    page.goto(site["base"] + site["jobs"])
    fetch = page.locator("form[action='/jobs/fetch']").bounding_box()
    manual = page.locator("form[action='/jobs/manual']").bounding_box()
    assert fetch is not None and manual is not None
    if side_by_side:
        assert fetch["y"] < manual["y"] + manual["height"], f"{width} 寬：兩張卡沒有並排"
        assert manual["y"] < fetch["y"] + fetch["height"], f"{width} 寬：兩張卡沒有並排"
        assert fetch["x"] < manual["x"]
    else:
        assert manual["y"] >= fetch["y"] + fetch["height"], f"{width} 寬：兩張卡沒有上下排"


@pytest.mark.parametrize("name", ["jobs", "companies"])
def test_list_tables_fit_without_a_scroll_container_at_700(
    site: dict[str, str], page: Page, name: str
) -> None:
    page.set_viewport_size({"width": 700, "height": HEIGHT})
    page.goto(site["base"] + site[name])
    table = page.locator("table").first.bounding_box()
    assert table is not None
    assert table["x"] >= 0 and table["x"] + table["width"] <= 700, f"{name} 表格超出 {table}"


STICKY_JS = """() => {
    const header = document.querySelector("body > header").getBoundingClientRect();
    const bar = document.querySelector(".edits-bar").getBoundingClientRect();
    // 第二張卡的「接受」因為有違規是停用的，停用的按鈕不接收點擊，改量同一排的「拒絕」
    const buttons = [...document.querySelectorAll("#edit-e2 button")];
    const names = ["接受", "拒絕"];
    const accept = buttons.find((b) => !b.disabled && names.includes(b.innerText.trim()));
    const rect = accept.getBoundingClientRect();
    const x = rect.left + rect.width / 2;
    const y = rect.top + rect.height / 2;
    const top = document.elementsFromPoint(x, y)[0];
    return {
        headerBottom: header.bottom,
        barTop: bar.top,
        buttonTop: rect.top,
        barBottom: bar.bottom,
        topIsButton: top === accept,
    };
}"""


@pytest.mark.parametrize("width", WIDTHS)
def test_sticky_progress_bar_does_not_cover_the_card_buttons(
    site: dict[str, str], page: Page, width: int
) -> None:
    page.set_viewport_size({"width": width, "height": HEIGHT})
    page.goto(site["base"] + site["step3"])
    page.evaluate("() => document.querySelector('#edit-e2').scrollIntoView()")
    found = page.evaluate(STICKY_JS)
    assert found["barTop"] >= found["headerBottom"], f"{width} 寬：進度列被頁首蓋住 {found}"
    assert found["topIsButton"], f"{width} 寬：「接受」按鈕被別的元素蓋住 {found}"
    assert found["buttonTop"] >= found["barBottom"], f"{width} 寬：按鈕在進度列後面 {found}"


@pytest.mark.parametrize("width", WIDTHS)
def test_run_page_with_an_expanded_row_still_fits(
    site: dict[str, str], page: Page, width: int
) -> None:
    page.set_viewport_size({"width": width, "height": HEIGHT})
    page.goto(site["base"] + site["run"])
    first = page.locator("#passed .match").first
    first.locator(".match-toggle").click()
    expect(first.locator(".match-detail")).to_be_visible()
    problems = layout_problems(page)
    assert not problems, f"展開一列後，run 在 {width} 寬：" + "；".join(problems)
