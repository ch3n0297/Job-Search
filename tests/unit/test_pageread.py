"""pageread：只看不動、讀得到、逾時、關視窗、出錯都收成欄位。

等待的那一段（wait_for_content、read_in_page）吃一個 page 物件，這裡用會記下所有被呼叫方法名的
假 page 跑；開瀏覽器的部分（read_in_browser、read_page）只測不需要網站的幾條，
對本機假網站的在 tests/e2e/test_read_content.py。
"""

import json
import re
import socket
from multiprocessing import Pipe
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from jobapply import pageread
from jobapply.pagefetch import PageContent

ALLOWED_CALLS = {"goto", "content", "is_closed", "wait_for_timeout", "close"}
FORBIDDEN_SOURCE = [
    ".click(",
    ".fill(",
    ".type(",
    ".press(",
    ".evaluate(",
    ".route(",
    "add_init_script",
    "set_extra_http_headers",
    "add_cookies",
    "user_agent",
]
SOURCE = Path(pageread.__file__).read_text(encoding="utf-8")
LEAD = "Build robots with Python and ROS"
PHRASE = LEAD + ". " + " ".join(["Own the control software for our warehouse fleet."] * 5)
LONG_TEXT = " ".join(["We design, build and ship friendly robots for warehouses."] * 5)
ORG = f"Acme Robotics builds robots since 2010. {LONG_TEXT}"  # 超過 200 個字母的公司簡介
CHECK_TEXT = f"Checking your browser before accessing example.com. {LONG_TEXT}"
CHECK_SENTENCE = "Please enable JavaScript and cookies to continue"
FILLER = "\N{HANGUL FILLER}"  # 是字母，但看起來是空白
CHECK_META = f'<meta name="description" content="{CHECK_SENTENCE}">'
EMPTY = "<html><head><title>Acme Robotics</title></head><body>loading</body></html>"
TIMEOUT_NOTE = re.compile(r"開了頁面，等了 \d+(\.\d+)? 秒沒有出現職缺內文")
CLOSED_NOTE = "視窗關掉了，還沒讀到內文"
URL = "https://example.com/jobs/1"


def posting(
    description: str = PHRASE,
    title: str = "Acme Robotics",
    head: str = "",
    body: str = "Acme Robotics",
) -> str:
    data = {"@type": "JobPosting", "title": "Robotics Engineer", "description": description}
    return (
        f"<html><head><title>{title}</title>{head}"
        f'<script type="application/ld+json">{json.dumps(data)}</script>'
        f"</head><body>{body}</body></html>"
    )


def postings(*descriptions: str) -> str:
    """頁面上依序有好幾個 JobPosting 的 JSON-LD。"""
    blocks = "".join(
        '<script type="application/ld+json">'
        + json.dumps({"@type": "JobPosting", "title": "Engineer", "description": text})
        + "</script>"
        for text in descriptions
    )
    return f"<html><head><title>Acme Robotics</title>{blocks}</head><body>Acme</body></html>"


def blurb_page(title: str = "Acme Robotics", extra: str = "") -> str:
    """只有公司簡介（Organization 的 itemprop="description"）的頁面。"""
    return (
        f"<html><head><title>{title}</title></head><body>{extra}"
        f'<footer><p itemprop="description">{ORG}</p></footer></body></html>'
    )


class Runaway(BaseException):
    """被測的等待迴圈停不下來時，由假 page 丟出，不讓測試掛住。"""


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class FakePage:
    """記下所有被呼叫的方法名；wait_for_timeout 讓假時鐘前進，所以測試不用真的等。"""

    def __init__(
        self,
        contents: list[str | Exception],
        clock: Clock,
        closes_after: int | None = None,
        goto_error: Exception | None = None,
        goto_takes: float = 0.0,
        wait_error: Exception | None = None,
    ) -> None:
        self.calls: list[str] = []
        self._wait_error = wait_error
        self.goto_kwargs: dict[str, Any] = {}
        self._contents = list(contents)
        self._clock = clock
        self._closes_after = closes_after
        self._goto_error = goto_error
        self._goto_takes = goto_takes
        self._checks = 0

    def goto(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append("goto")
        self.goto_kwargs = kwargs
        self._clock.now += self._goto_takes
        if self._goto_error is not None:
            raise self._goto_error

    def content(self) -> str:
        self.calls.append("content")
        item = self._contents.pop(0) if len(self._contents) > 1 else self._contents[0]
        if isinstance(item, Exception):
            raise item
        return item

    def is_closed(self) -> bool:
        self.calls.append("is_closed")
        self._checks += 1
        if self._checks > 5000:
            raise Runaway("等待迴圈沒有結束")
        return self._closes_after is not None and self._checks > self._closes_after

    def wait_for_timeout(self, milliseconds: float) -> None:
        self.calls.append("wait_for_timeout")
        if self._wait_error is not None:  # 驅動斷線：時鐘不會前進
            raise self._wait_error
        self._clock.now += milliseconds / 1000

    def close(self) -> None:
        self.calls.append("close")

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)

        def method(*args: Any, **kwargs: Any) -> None:
            self.calls.append(name)

        return method


def run(
    contents: list[str | Exception],
    *,
    closes_after: int | None = None,
    timeout: float = 3.0,
    poll: float = 0.5,
    wait_error: Exception | None = None,
) -> tuple[PageContent | dict[str, Any], FakePage]:
    clock = Clock()
    page = FakePage(contents, clock, closes_after, wait_error=wait_error)
    result = pageread.wait_for_content(page, timeout=timeout, poll=poll, clock=clock)
    return result, page


def run_page(
    contents: list[str | Exception],
    *,
    closes_after: int | None = None,
    goto_error: Exception | None = None,
    goto_takes: float = 0.0,
    timeout: float = 3.0,
    poll: float = 0.5,
) -> tuple[PageContent | dict[str, Any], FakePage]:
    clock = Clock()
    page = FakePage(contents, clock, closes_after, goto_error, goto_takes)
    result = pageread.read_in_page(page, URL, timeout=timeout, poll=poll, clock=clock)
    return result, page


def test_reads_the_posting_once_it_shows_up() -> None:
    result, page = run([EMPTY, EMPTY, posting()])
    assert isinstance(result, PageContent)
    assert PHRASE in result.description
    assert page.calls.count("content") == 3


def test_reads_the_posting_after_a_page_swap_that_threw() -> None:
    result, _ = run([RuntimeError("Execution context was destroyed"), posting()])
    assert isinstance(result, PageContent)
    assert PHRASE in result.description


def test_a_page_that_never_has_content_times_out() -> None:
    result, page = run([EMPTY], timeout=3.0, poll=0.5)
    assert isinstance(result, dict)
    assert result["content_status"] == "no_data"
    assert TIMEOUT_NOTE.fullmatch(result["content_note"]), result
    assert page.calls.count("content") <= 3.0 / 0.5 + 2


def test_a_page_whose_html_always_throws_times_out_instead_of_failing() -> None:
    result, _ = run([RuntimeError("navigating")], timeout=2.0, poll=0.5)
    assert isinstance(result, dict)
    assert result["content_status"] == "no_data"
    assert TIMEOUT_NOTE.fullmatch(result["content_note"]), result


def test_a_closed_window_stops_the_wait() -> None:
    result, page = run([EMPTY], closes_after=2, timeout=60.0, poll=0.5)
    assert result == {"content_status": "no_data", "content_note": CLOSED_NOTE}
    assert page.calls.count("wait_for_timeout") <= 3


def test_a_window_closed_from_the_start_is_not_read() -> None:
    result, page = run([posting()], closes_after=0)
    assert result == {"content_status": "no_data", "content_note": CLOSED_NOTE}
    assert "content" not in page.calls


def test_a_driver_that_lost_its_connection_ends_the_wait_in_a_few_laps() -> None:
    broken = RuntimeError("Connection closed")
    result, page = run([broken], wait_error=broken, timeout=60.0, poll=0.5)  # 假時鐘不會前進
    assert result == {"content_status": "error", "content_note": "頁面讀取失敗：RuntimeError"}
    assert page.calls.count("is_closed") <= 4


def test_a_wait_that_fails_because_the_window_was_closed_is_the_closed_window() -> None:
    error = PlaywrightError("Target page, context or browser has been closed")
    result, _ = run([EMPTY], wait_error=error, closes_after=1, timeout=60.0, poll=0.5)
    assert result == {"content_status": "no_data", "content_note": CLOSED_NOTE}


def test_a_parser_that_blows_up_counts_as_not_read_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(markup: str) -> list[PageContent]:
        raise RuntimeError("parser")

    monkeypatch.setattr(pageread, "extract_job_postings", boom)
    result, _ = run([posting()], timeout=2.0, poll=0.5)
    assert isinstance(result, dict)
    assert result["content_status"] == "no_data"
    assert TIMEOUT_NOTE.fullmatch(result["content_note"]), result


def test_html_over_five_million_characters_is_not_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    parsed: list[int] = []

    def spy(markup: str) -> list[PageContent]:
        parsed.append(len(markup))
        return []

    monkeypatch.setattr(pageread, "extract_job_postings", spy)
    result, _ = run(["x" * 5_000_001], timeout=1.0, poll=0.5)
    assert parsed == []
    assert isinstance(result, dict)
    assert result["content_status"] == "no_data"
    assert TIMEOUT_NOTE.fullmatch(result["content_note"]), result


# ---- 檢查頁、公司簡介不算職缺內文 ----


def test_a_check_page_with_a_description_blurb_is_not_the_posting() -> None:
    check = blurb_page(title="Just a moment...").replace(ORG, CHECK_TEXT)
    result, _ = run([check, check, posting()])
    assert isinstance(result, PageContent)
    assert PHRASE in result.description
    assert "Checking your browser" not in result.description


def test_a_long_check_page_text_alone_times_out() -> None:
    check = blurb_page(title="Just a moment...").replace(ORG, CHECK_TEXT)
    result, _ = run([check], timeout=2.0, poll=0.5)
    assert isinstance(result, dict)
    assert result["content_status"] == "no_data"
    assert TIMEOUT_NOTE.fullmatch(result["content_note"]), result


def test_a_check_page_with_a_short_posting_is_not_read() -> None:
    result, _ = run([posting(description="Checking...", title="Just a moment..."), posting()])
    assert isinstance(result, PageContent)
    assert result.description == PHRASE


@pytest.mark.parametrize(
    "extras",
    [
        pytest.param({"head": f"<noscript>{CHECK_SENTENCE}</noscript>"}, id="noscript"),
        pytest.param({"body": f"<p>{CHECK_SENTENCE}</p><p>Acme</p>"}, id="paragraph"),
        pytest.param({"head": CHECK_META}, id="meta"),
        pytest.param({"title": "Captcha"}, id="title-captcha"),
        pytest.param({"title": "Security Check"}, id="title-security-check"),
        pytest.param({"title": "Access Denied"}, id="title-access-denied"),
        pytest.param({"title": "Robot Check"}, id="title-robot-check"),
    ],
)
def test_an_ordinary_posting_that_mentions_a_check_phrase_is_still_read(
    extras: dict[str, str],
) -> None:
    result, _ = run([posting(**extras)])
    assert isinstance(result, PageContent)
    assert result.description == PHRASE


# ---- 什麼才算讀到：字母或數字至少 200 個 ----


def test_a_placeholder_description_is_replaced_by_the_real_one() -> None:
    result, page = run([posting("TBD"), posting("TBD"), posting()])
    assert isinstance(result, PageContent)
    assert result.description == PHRASE
    assert page.calls.count("content") == 3


@pytest.mark.parametrize("description", ["TBD", "a" * 199, "a" * 150 + "!" * 100, FILLER * 300])
def test_a_description_with_fewer_than_200_letters_or_digits_times_out(description: str) -> None:
    result, _ = run([posting(description)], timeout=2.0, poll=0.5)
    assert isinstance(result, dict)
    assert result["content_status"] == "no_data"
    assert TIMEOUT_NOTE.fullmatch(result["content_note"]), result


@pytest.mark.parametrize("description", ["a" * 200, "9" * 200, "職" * 200, "a" * 100 + "9" * 100])
def test_a_description_with_200_letters_or_digits_is_read(description: str) -> None:
    result, _ = run([posting(description)])
    assert isinstance(result, PageContent)
    assert result.description == description


def test_filler_characters_do_not_count_towards_the_200() -> None:
    result, _ = run([posting("a" * 199 + FILLER * 50)], timeout=2.0, poll=0.5)
    assert isinstance(result, dict)
    assert result["content_status"] == "no_data"


def test_a_company_blurb_before_the_posting_shows_up_is_not_taken() -> None:
    result, _ = run([blurb_page(), blurb_page(), posting()])
    assert isinstance(result, PageContent)
    assert result.description == PHRASE


def test_a_page_with_only_a_company_blurb_times_out() -> None:
    result, _ = run([blurb_page()], timeout=2.0, poll=0.5)
    assert isinstance(result, dict)
    assert result["content_status"] == "no_data"
    assert TIMEOUT_NOTE.fullmatch(result["content_note"]), result


# ---- 頁面上有好幾個 JobPosting：取第一個夠長的 ----


def test_a_short_first_posting_does_not_hide_the_long_one_after_it() -> None:
    result, _ = run([postings("Short teaser", PHRASE)])
    assert isinstance(result, PageContent)
    assert result.description == PHRASE


def test_with_two_long_postings_the_first_is_read() -> None:
    other = "Sell widgets to retail customers. " + LONG_TEXT
    result, _ = run([postings(PHRASE, other)])
    assert isinstance(result, PageContent)
    assert result.description == PHRASE


def test_postings_that_are_all_short_time_out() -> None:
    result, _ = run([postings("Short teaser", "TBD", "a" * 199)], timeout=2.0, poll=0.5)
    assert isinstance(result, dict)
    assert result["content_status"] == "no_data"
    assert TIMEOUT_NOTE.fullmatch(result["content_note"]), result


@pytest.mark.parametrize(
    "description",
    [
        "\N{ZERO WIDTH SPACE}",
        "\N{ZERO WIDTH SPACE}\N{ZERO WIDTH SPACE}\n\N{WORD JOINER}",
        "\N{ZERO WIDTH NO-BREAK SPACE}",
        "&#8203;",
    ],
)
def test_a_posting_with_nothing_visible_is_not_read(description: str) -> None:
    result, _ = run([posting(description=description)], timeout=2.0, poll=0.5)
    assert isinstance(result, dict)
    assert result["content_status"] == "no_data"


# ---- 前往頁面：算在期限裡、視窗被關掉 ----


def test_goto_is_given_the_deadline_and_waits_only_for_the_response_to_start() -> None:
    _, page = run_page([posting()], timeout=3.0)
    assert page.goto_kwargs["wait_until"] == "commit"
    assert 0 < page.goto_kwargs["timeout"] <= 3000


def test_the_time_goto_takes_counts_against_the_wait() -> None:
    result, page = run_page([EMPTY], goto_takes=2.0, timeout=3.0, poll=0.5)
    assert isinstance(result, dict)
    assert TIMEOUT_NOTE.fullmatch(result["content_note"]), result
    assert "3 秒" in result["content_note"]
    assert page.calls.count("wait_for_timeout") <= 2


def test_a_goto_that_times_out_is_a_timeout_not_an_error() -> None:
    error = PlaywrightTimeoutError("Timeout 3000ms exceeded")
    result, page = run_page([posting()], goto_error=error, timeout=3.0)
    assert isinstance(result, dict)
    assert result["content_status"] == "no_data"
    assert "3 秒" in result["content_note"]
    assert "content" not in page.calls


def test_a_window_closed_while_the_page_was_loading_is_not_an_error() -> None:
    error = PlaywrightError("Target page, context or browser has been closed")
    result, _ = run_page([posting()], goto_error=error, closes_after=0)
    assert result == {"content_status": "no_data", "content_note": CLOSED_NOTE}


def test_a_goto_that_fails_with_the_window_open_is_left_to_the_caller() -> None:
    error = PlaywrightError("net::ERR_CONNECTION_REFUSED")
    with pytest.raises(PlaywrightError):
        run_page([posting()], goto_error=error)


@pytest.mark.parametrize(
    "contents, closes_after",
    [
        pytest.param([EMPTY, posting()], None, id="read"),
        pytest.param([EMPTY], None, id="timeout"),
        pytest.param([EMPTY], 1, id="closed"),
        pytest.param([RuntimeError("navigating")], None, id="html-throws"),
    ],
)
def test_waiting_only_looks_and_never_touches_the_page(
    contents: list[str | Exception], closes_after: int | None
) -> None:
    _, page = run_page(contents, closes_after=closes_after, timeout=2.0, poll=0.5)
    assert page.calls, "假 page 完全沒被呼叫，測試沒有意義"
    assert set(page.calls) <= ALLOWED_CALLS, sorted(set(page.calls) - ALLOWED_CALLS)


@pytest.mark.parametrize("needle", FORBIDDEN_SOURCE)
def test_the_source_never_operates_the_page(needle: str) -> None:
    assert needle not in SOURCE


# ---- 開瀏覽器：邊界 ----


@pytest.mark.parametrize(
    "url", ["", "example.com/jobs/1", "ftp://example.com/1", "javascript:alert(1)", "file:///etc"]
)
def test_a_non_http_url_is_the_callers_mistake(url: str) -> None:
    with pytest.raises(ValueError):
        pageread.read_page(url, headless=True, timeout=1, poll=0.1)


def test_a_port_nobody_listens_on_is_an_error_not_an_exception() -> None:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    result = pageread.read_page(f"http://127.0.0.1:{port}/", headless=True, timeout=2, poll=0.1)
    assert isinstance(result, dict)
    assert result["content_status"] == "error"
    assert result["content_note"].startswith("頁面讀取失敗：")


def test_a_browser_that_will_not_start_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> None:
        raise RuntimeError("no browser")

    monkeypatch.setattr(pageread, "sync_playwright", boom)
    result = pageread.read_in_browser("http://127.0.0.1:9/", headless=True, timeout=2, poll=0.1)
    assert result == {"content_status": "error", "content_note": "頁面讀取失敗：RuntimeError"}


# ---- 子程序與主程序之間：回來的東西要驗形狀 ----


def reply(value: Any) -> bytes:
    return json.dumps(value).encode()


def test_a_content_reply_becomes_page_content() -> None:
    fields = PageContent(description=PHRASE, title="Robotics Engineer", company="Acme").model_dump()
    assert pageread.parse_reply(reply(fields)) == PageContent(**fields)


@pytest.mark.parametrize("status", ["no_data", "error"])
def test_a_status_reply_is_passed_on(status: str) -> None:
    fields = {"content_status": status, "content_note": "some note"}
    assert pageread.parse_reply(reply(fields)) == fields


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"not json",
        b"\xff\xfe",
        reply([]),
        reply("text"),
        reply({}),
        reply({"description": 5}),
        reply({"description": "x", "surprise": 1}),
        reply({"description": "x", "title": None}),
        reply({"content_status": "ok", "content_note": ""}),
        reply({"content_status": "blocked", "content_note": "x"}),
        reply({"content_status": "no_data"}),
        reply({"content_status": "no_data", "content_note": 5}),
        reply({"content_status": "no_data", "content_note": "x", "description": "y"}),
    ],
)
def test_any_other_reply_counts_as_an_error(raw: bytes) -> None:
    result = pageread.parse_reply(raw)
    assert isinstance(result, dict)
    assert result["content_status"] == "error"
    assert result["content_note"].startswith("頁面讀取失敗：")


def test_the_child_sends_its_result_as_plain_json(monkeypatch: pytest.MonkeyPatch) -> None:
    answers: list[PageContent | dict[str, Any]] = [
        PageContent(description=PHRASE),
        {"content_status": "no_data", "content_note": CLOSED_NOTE},
    ]
    monkeypatch.setattr(pageread, "read_in_browser", lambda *a, **k: answers.pop(0))
    receiver, sender = Pipe(duplex=False)
    try:
        for expected in list(answers):
            pageread.child_main(sender, URL, True, 5.0, 0.5)
            assert pageread.parse_reply(receiver.recv_bytes()) == expected
    finally:
        receiver.close()
        sender.close()


def test_a_child_that_dies_without_answering_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pageread, "child_main", print)  # 什麼都不回就結束的子程序
    result = pageread.read_page(URL, headless=True, timeout=5, poll=0.1)
    assert result == {"content_status": "error", "content_note": "頁面讀取失敗：EOFError"}
