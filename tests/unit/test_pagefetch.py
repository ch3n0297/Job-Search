import json
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.robotparser import RobotFileParser

import httpx
import pytest

from jobapply import pagefetch
from jobapply.models import Job
from jobapply.pagefetch import (
    USER_AGENT,
    Blocked,
    FillSummary,
    PageContent,
    PoliteClient,
    extract_posting,
    fill_missing,
)
from jobapply.store import Store

# --- extract_posting ---


def ld_page(*blocks: str, script_type: str = "application/ld+json") -> str:
    scripts = "".join(f'<script type="{script_type}">{block}</script>' for block in blocks)
    return f"<html><head>{scripts}</head><body><p>Hello</p></body></html>"


def posting(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": "Robotics Engineer",
        "description": "<p>Build robots</p><ul><li>Weld</li><li>Test</li></ul>",
        "datePosted": "2026-12-01T08:00:00Z",
        "validThrough": "2027-01-31",
        "hiringOrganization": {"@type": "Organization", "name": "Acme Robotics"},
        "jobLocation": {
            "@type": "Place",
            "address": {
                "addressLocality": "San Jose",
                "addressRegion": "CA",
                "addressCountry": "US",
            },
        },
    }
    data.update(overrides)
    return data


OBJECT_PAGE = ld_page(json.dumps(posting()))
GRAPH_PAGE = ld_page(json.dumps({"@graph": [{"@type": "WebSite"}, posting()]}))
MICRODATA_PAGE = (
    "<html><body><h1>Robotics Engineer</h1>"
    '<div itemprop="description"><p>Build robots</p><p>Test them</p></div></body></html>'
)


def test_extract_posting_reads_jsonld_object() -> None:
    result = extract_posting(OBJECT_PAGE)
    assert result == PageContent(
        description="Build robots\nWeld\nTest",
        title="Robotics Engineer",
        company="Acme Robotics",
        location="San Jose, CA, US",
        posted_at="2026-12-01",
        valid_through="2027-01-31",
    )


def test_extract_posting_reads_graph() -> None:
    result = extract_posting(GRAPH_PAGE)
    assert result is not None
    assert result.title == "Robotics Engineer"
    assert "Build robots" in result.description


def test_extract_posting_reads_array() -> None:
    result = extract_posting(ld_page("[]", json.dumps([{"@type": "WebSite"}, posting()])))
    assert result is not None
    assert result.company == "Acme Robotics"


def test_extract_posting_microdata_uses_first_description_only() -> None:
    page = (
        '<meta itemprop="description" content="skip me">'
        '<div itemprop="description">First<br>line<br/>two</div>'
        '<div itemprop="description">Second</div>'
    )
    result = extract_posting(page)
    assert result is not None
    assert "Second" not in result.description
    assert "First" in result.description


def test_extract_posting_type_may_be_a_list() -> None:
    result = extract_posting(ld_page(json.dumps(posting(**{"@type": ["Thing", "JobPosting"]}))))
    assert result is not None
    assert result.title == "Robotics Engineer"


def test_extract_posting_script_type_is_case_insensitive_and_may_have_charset() -> None:
    page = ld_page(json.dumps(posting()), script_type="Application/LD+JSON; charset=utf-8")
    assert extract_posting(page) is not None


def test_extract_posting_unescapes_escaped_html() -> None:
    page = ld_page(json.dumps(posting(description="&lt;p&gt;Build robots&lt;/p&gt;")))
    result = extract_posting(page)
    assert result is not None
    assert result.description == "Build robots"
    assert "<" not in result.description
    assert "&lt;" not in result.description


def test_extract_posting_skips_broken_block_before_good_one() -> None:
    page = ld_page("{not json", json.dumps(posting()))
    result = extract_posting(page)
    assert result is not None
    assert "Build robots" in result.description


def test_extract_posting_skips_posting_with_empty_description() -> None:
    empty = json.dumps(posting(description="<p> </p>"))
    page = ld_page(empty, json.dumps(posting(title="Second")))
    result = extract_posting(page)
    assert result is not None
    assert result.title == "Second"


def test_extract_posting_joins_locations() -> None:
    places = [
        {"address": {"addressLocality": "San Jose", "addressRegion": "CA"}},
        {"address": {"addressLocality": "Austin", "addressCountry": {"name": "United States"}}},
    ]
    result = extract_posting(ld_page(json.dumps(posting(jobLocation=places))))
    assert result is not None
    assert result.location == "San Jose, CA; Austin, United States"


def test_extract_posting_company_may_be_a_string() -> None:
    result = extract_posting(ld_page(json.dumps(posting(hiringOrganization="Acme Robotics"))))
    assert result is not None
    assert result.company == "Acme Robotics"


def test_extract_posting_ignores_dates_that_are_not_iso() -> None:
    page = ld_page(json.dumps(posting(datePosted="Dec 1, 2026", validThrough="soon")))
    result = extract_posting(page)
    assert result is not None
    assert result.posted_at == ""
    assert result.valid_through == ""


def test_extract_posting_falls_back_to_microdata() -> None:
    result = extract_posting(MICRODATA_PAGE)
    assert result is not None
    assert result.description == "Build robots\nTest them"
    assert result.title == ""
    assert result.company == ""


def test_extract_posting_falls_back_when_jsonld_is_not_a_posting() -> None:
    page = MICRODATA_PAGE.replace("<body>", "<body>" + ld_page(json.dumps({"@type": "WebSite"})))
    result = extract_posting(page)
    assert result is not None
    assert "Build robots" in result.description


def test_extract_posting_returns_none_without_posting() -> None:
    assert extract_posting("<html><body><p>Nothing here</p></body></html>") is None
    assert extract_posting("") is None
    assert extract_posting('<div itemprop="description">  </div>') is None


@pytest.mark.parametrize("markup", [OBJECT_PAGE, GRAPH_PAGE, MICRODATA_PAGE])
def test_extract_posting_never_raises_on_any_prefix(markup: str) -> None:
    for i in range(len(markup) + 1):
        result = extract_posting(markup[:i])
        assert result is None or result.description.strip() != ""
    assert extract_posting(markup) is not None


@pytest.mark.parametrize(
    "block",
    [
        "{broken",
        json.dumps(posting(**{"@type": 7})),
        json.dumps(posting(description=None)),
        json.dumps(posting(description=5)),
        json.dumps(posting(description=["a", "b"])),
        json.dumps("x"),
    ],
)
def test_extract_posting_bad_shapes_give_none(block: str) -> None:
    assert extract_posting(ld_page(block)) is None


@pytest.mark.parametrize(
    ("overrides", "emptied"),
    [
        ({"jobLocation": "San Jose"}, ["location"]),
        ({"hiringOrganization": None}, ["company"]),
        ({"jobLocation": [None, 3, {"address": "x"}]}, ["location"]),
        (
            {"title": None, "datePosted": 5, "validThrough": None},
            ["title", "posted_at", "valid_through"],
        ),
        ({"title": 7, "hiringOrganization": {"name": 3}}, ["title", "company"]),
    ],
)
def test_extract_posting_bad_optional_fields_become_empty(
    overrides: dict[str, object], emptied: list[str]
) -> None:
    result = extract_posting(ld_page(json.dumps(posting(**overrides))))
    assert result is not None
    assert "Build robots" in result.description
    for field in emptied:
        assert getattr(result, field) == "", field


@pytest.mark.parametrize(
    "block",
    ["[" * 1500 + "]" * 1500, '{"@graph":' * 1500 + "{}" + "}" * 1500],
)
def test_extract_posting_deeply_nested_jsonld_gives_none(block: str) -> None:
    assert extract_posting(ld_page(block)) is None


def test_extract_posting_walks_deep_graph_without_recursing() -> None:
    depth = 1000
    deep: dict[str, object] = posting()
    for _ in range(depth):
        deep = {"@graph": [deep]}
    page = ld_page(json.dumps(deep))
    result = extract_posting(page)
    assert result is not None
    assert result.title == "Robotics Engineer"


@pytest.mark.parametrize(
    "kind", ["schema:JobPosting", "http://schema.org/JobPosting", "https://schema.org/JobPosting"]
)
def test_extract_posting_accepts_prefixed_job_posting_type(kind: str) -> None:
    for value in (kind, ["Thing", kind]):
        result = extract_posting(ld_page(json.dumps(posting(**{"@type": value}))))
        assert result is not None, value
        assert result.title == "Robotics Engineer"


@pytest.mark.parametrize("kind", ["NotAJobPosting", "JobPostingX", "schema:JobPostings"])
def test_extract_posting_rejects_look_alike_types(kind: str) -> None:
    assert extract_posting(ld_page(json.dumps(posting(**{"@type": kind})))) is None


def test_extract_posting_microdata_ignores_unrelated_unclosed_tags() -> None:
    page = '<div itemprop="description"><p>Build<p>Test</div><footer>Cookie policy</footer>'
    result = extract_posting(page)
    assert result is not None
    assert "Test" in result.description
    assert "Cookie policy" not in result.description


def test_extract_posting_microdata_ignores_stray_closing_tags() -> None:
    result = extract_posting('<div itemprop="description">Build</span> robots</div>')
    assert result is not None
    assert "robots" in result.description


def test_extract_posting_microdata_counts_nested_same_name_tags() -> None:
    page = '<div itemprop="description"><div>Build</div> robots</div><p>Footer</p>'
    result = extract_posting(page)
    assert result is not None
    assert "robots" in result.description
    assert "Footer" not in result.description


# --- PoliteClient ---


class Site:
    """MockTransport 後面的假網站：記下每個請求，並依路徑回應。"""

    def __init__(
        self,
        pages: dict[str, httpx.Response | Exception] | None = None,
        robots: str | int | Exception | httpx.Response = 404,
    ) -> None:
        self.pages = pages or {}
        self.robots = robots
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/robots.txt":
            if isinstance(self.robots, Exception):
                raise self.robots
            if isinstance(self.robots, httpx.Response):
                return self.robots
            if isinstance(self.robots, int):
                return httpx.Response(self.robots)
            return httpx.Response(200, text=self.robots)
        default = httpx.Response(200, text="<p>ok</p>")
        outcome = self.pages.get(str(request.url), self.pages.get(request.url.path, default))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def urls(self) -> list[str]:
        return [str(r.url) for r in self.requests]

    def count(self, prefix: str) -> int:
        return sum(url.startswith(prefix) for url in self.urls())


OPENED_CLIENTS: list[httpx.Client] = []


@pytest.fixture(autouse=True)
def close_opened_clients() -> Iterator[None]:
    yield
    while OPENED_CLIENTS:
        OPENED_CLIENTS.pop().close()


def polite(site: Site, *, follow_redirects: bool = False) -> tuple[PoliteClient, list[float]]:
    sleeps: list[float] = []
    http = httpx.Client(transport=httpx.MockTransport(site), follow_redirects=follow_redirects)
    OPENED_CLIENTS.append(http)
    client = PoliteClient(http, sleep=sleeps.append, clock=lambda: 0.0)
    return client, sleeps


def redirect(location: str | None, status: int = 302) -> httpx.Response:
    headers = {"Location": location} if location else {}
    return httpx.Response(status, headers=headers)


def test_polite_reads_robots_first_then_page() -> None:
    site = Site()
    client, _ = polite(site)
    response = client.get("https://example.com/jobs/1")
    assert response.status_code == 200
    assert site.urls() == ["https://example.com/robots.txt", "https://example.com/jobs/1"]


def test_polite_reads_robots_once_per_host() -> None:
    site = Site()
    client, _ = polite(site)
    client.get("https://example.com/jobs/1")
    client.get("https://example.com/jobs/2")
    assert site.urls().count("https://example.com/robots.txt") == 1


def test_polite_waits_min_interval_between_requests_on_same_host() -> None:
    site = Site()
    client, sleeps = polite(site)
    client.get("https://example.com/jobs/1")
    client.get("https://example.com/jobs/2")
    assert 2.0 in sleeps
    assert len(sleeps) == 2


def test_polite_does_not_wait_before_the_first_request_to_a_host() -> None:
    site = Site()
    client, sleeps = polite(site)
    client.disallowed("https://example.com/jobs/1")
    assert sleeps == []


def test_polite_waits_only_the_remaining_time() -> None:
    now = [0.0]
    sleeps: list[float] = []
    http = httpx.Client(transport=httpx.MockTransport(Site()))
    OPENED_CLIENTS.append(http)
    client = PoliteClient(http, sleep=sleeps.append, clock=lambda: now[0])
    client.get("https://example.com/jobs/1")
    sleeps.clear()
    now[0] = 1.5
    client.get("https://example.com/jobs/2")
    assert sleeps == [pytest.approx(0.5)]
    sleeps.clear()
    now[0] = 10.0
    client.get("https://example.com/jobs/3")
    assert sleeps == []


def test_polite_uses_robots_crawl_delay_when_larger() -> None:
    site = Site(robots="User-agent: *\nCrawl-delay: 5\n")
    client, sleeps = polite(site)
    client.get("https://example.com/jobs/1")
    assert 5.0 in sleeps
    assert 2.0 not in sleeps


def test_polite_caps_wait_at_max_interval() -> None:
    site = Site(robots="User-agent: *\nCrawl-delay: 600\n")
    client, sleeps = polite(site)
    client.get("https://example.com/jobs/1")
    assert 30.0 in sleeps
    assert max(sleeps) == 30.0


def test_polite_hosts_do_not_slow_each_other() -> None:
    site = Site()
    client, sleeps = polite(site)
    client.get("https://a.example.com/jobs/1")
    client.get("https://b.example.com/jobs/1")
    assert sleeps == [2.0, 2.0]


def test_polite_host_is_case_insensitive() -> None:
    site = Site()
    client, sleeps = polite(site)
    client.get("https://Example.COM/jobs/1")
    client.get("https://example.com/jobs/2")
    assert site.urls().count("https://example.com/robots.txt") == 1
    assert sleeps == [2.0, 2.0]


@pytest.mark.parametrize("status", [403, 429])
def test_polite_blocked_status_stops_all_requests_to_host(status: int) -> None:
    site = Site(pages={"/jobs/1": httpx.Response(status)})
    client, _ = polite(site)
    with pytest.raises(Blocked) as info:
        client.get("https://example.com/jobs/1")
    assert "example.com" in str(info.value)
    assert str(status) in str(info.value)
    sent = len(site.requests)
    with pytest.raises(Blocked):
        client.get("https://example.com/jobs/2")
    assert len(site.requests) == sent


def test_polite_block_does_not_affect_other_hosts() -> None:
    site = Site(pages={"/jobs/1": httpx.Response(429)})
    client, _ = polite(site)
    with pytest.raises(Blocked):
        client.get("https://example.com/jobs/1")
    assert client.get("https://other.example.org/jobs/2").status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        "<h1>Enable JavaScript and cookies to continue</h1>",
        "<title>Just a moment...</title>",
        "<head><TITLE lang='en'>Access Denied</TITLE></head>",
        "<title>  Attention Required! | Cloudflare </title>",
        "<title>Security Check</title>",
        "<title>CAPTCHA</title>",
        "<title>Robot Check</title>",
        "<title>Are you a robot?</title>",
        "<title>Pardon Our Interruption</title>",
        "<title>Access to this page has been denied.</title>",
        "<title>\nAccess   Denied\n</title>",
        "<title>Just a moment&hellip;</title>",
        "<title>Just a moment…</title>",
        "<title>Just a moment&#8230;</title>",
    ],
)
def test_polite_blocked_by_body_even_when_status_is_200(body: str) -> None:
    site = Site(pages={"/jobs/1": httpx.Response(200, text=body)})
    client, _ = polite(site)
    with pytest.raises(Blocked):
        client.get("https://example.com/jobs/1")
    sent = len(site.requests)
    with pytest.raises(Blocked):
        client.get("https://example.com/jobs/2")
    assert len(site.requests) == sent


@pytest.mark.parametrize(
    "body",
    [
        "<head><title>Robotics Engineer</title>"
        '<script src="https://www.google.com/recaptcha/api.js"></script></head>'
        "<p>Robotics Engineer</p>",
        "<p>Please solve this CAPTCHA. Access Denied for guests.</p>",
        "<title>Robotics Engineer</title><p>Just a moment of your time</p>",
        "<title>Security Checkpoint Officer - Acme Robotics</title>",
        "<title>CAPTCHA Platform Engineer</title>",
        "<title>Access Denied Systems Engineer</title>",
        "<title>Please complete the CAPTCHA</title>",
    ],
)
def test_polite_page_that_merely_mentions_captcha_is_not_blocked(body: str) -> None:
    site = Site(pages={"/jobs/1": httpx.Response(200, text=body)})
    client, _ = polite(site)
    assert client.get("https://example.com/jobs/1").status_code == 200
    assert client.get("https://example.com/jobs/2").status_code == 200


def test_polite_only_looks_at_start_of_body_for_block_markers() -> None:
    padding = "x" * 4000
    for body in (
        padding + " enable javascript and cookies to continue",
        padding + "<title>Access Denied</title>",
    ):
        site = Site(pages={"/jobs/1": httpx.Response(200, text=body)})
        client, _ = polite(site)
        assert client.get("https://example.com/jobs/1").status_code == 200


@pytest.mark.parametrize(
    "tail",
    ["Enable JavaScript and cookies to continue", "<title>Just a moment...</title>"],
)
def test_polite_block_marker_near_the_scan_limit_still_counts(tail: str) -> None:
    site = Site(pages={"/jobs/1": httpx.Response(200, text="x" * 3900 + tail)})
    client, _ = polite(site)
    with pytest.raises(Blocked):
        client.get("https://example.com/jobs/1")


SCAN_TAILS = ["enable javascript and cookies to continue", "<title>Just a moment</title>"]


@pytest.mark.parametrize("tail", SCAN_TAILS)
def test_polite_block_marker_ending_at_char_4000_counts(tail: str) -> None:
    body = "x" * (4000 - len(tail)) + tail
    assert len(body) == 4000
    site = Site(pages={"/jobs/1": httpx.Response(200, text=body)})
    client, _ = polite(site)
    with pytest.raises(Blocked):
        client.get("https://example.com/jobs/1")


@pytest.mark.parametrize("tail", SCAN_TAILS)
def test_polite_block_marker_ending_at_char_4001_does_not_count(tail: str) -> None:
    body = "x" * (4001 - len(tail)) + tail
    assert len(body) == 4001
    site = Site(pages={"/jobs/1": httpx.Response(200, text=body)})
    client, _ = polite(site)
    assert client.get("https://example.com/jobs/1").status_code == 200


@pytest.mark.parametrize("tail", SCAN_TAILS)
def test_polite_block_marker_starting_at_char_4001_does_not_count(tail: str) -> None:
    site = Site(pages={"/jobs/1": httpx.Response(200, text="x" * 4000 + tail)})
    client, _ = polite(site)
    assert client.get("https://example.com/jobs/1").status_code == 200


@pytest.mark.parametrize("status", [404, 500])
def test_polite_other_statuses_are_returned_and_do_not_block(status: int) -> None:
    site = Site(pages={"/jobs/1": httpx.Response(status, text="gone")})
    client, _ = polite(site)
    assert client.get("https://example.com/jobs/1").status_code == status
    sent = len(site.requests)
    assert client.get("https://example.com/jobs/2").status_code == 200
    assert len(site.requests) == sent + 1


def test_polite_http_error_propagates_and_does_not_block() -> None:
    site = Site(pages={"/jobs/1": httpx.ConnectError("down")})
    client, _ = polite(site)
    with pytest.raises(httpx.ConnectError):
        client.get("https://example.com/jobs/1")
    assert client.get("https://example.com/jobs/2").status_code == 200


@pytest.mark.parametrize("robots", [500, httpx.ConnectError("down")])
def test_polite_unreadable_robots_means_no_rules(robots: int | Exception) -> None:
    site = Site(robots=robots)
    client, _ = polite(site)
    assert client.get("https://example.com/jobs/1").status_code == 200
    assert client.get("https://example.com/jobs/2").status_code == 200
    assert client.disallowed("https://example.com/jobs/3") is False


def test_polite_sends_honest_user_agent_on_every_request() -> None:
    site = Site()
    client, _ = polite(site)
    client.get("https://example.com/jobs/1")
    client.get("https://other.example.org/jobs/2")
    assert len(site.requests) == 4
    assert all(r.headers["user-agent"] == USER_AGENT for r in site.requests)


def test_user_agent_has_no_contact_details_or_browser_imitation() -> None:
    assert "@" not in USER_AGENT
    assert "Mozilla" not in USER_AGENT
    assert "http" not in USER_AGENT


def test_polite_disallowed_follows_robots() -> None:
    site = Site(robots="User-agent: *\nDisallow: /private\n")
    client, _ = polite(site)
    assert client.disallowed("https://example.com/private/1") is True
    assert client.disallowed("https://example.com/jobs/1") is False


def test_polite_get_still_fetches_disallowed_url() -> None:
    site = Site(robots="User-agent: *\nDisallow: /private\n")
    client, _ = polite(site)
    assert client.get("https://example.com/private/1").status_code == 200
    assert site.urls()[-1] == "https://example.com/private/1"


def test_polite_disallowed_reads_robots_once_and_keeps_interval() -> None:
    site = Site(robots="User-agent: *\nDisallow: /private\n")
    client, sleeps = polite(site)
    client.disallowed("https://example.com/jobs/1")
    client.get("https://example.com/jobs/1")
    assert site.urls().count("https://example.com/robots.txt") == 1
    assert sleeps == [2.0]


# --- PoliteClient: redirects ---

A_PAGE = "https://a.example.com/jobs/1"
B_PAGE = "https://b.example.com/x"


@pytest.mark.parametrize("follow_redirects", [False, True])
def test_polite_redirect_goes_through_the_full_routine_for_each_hop(
    follow_redirects: bool,
) -> None:
    site = Site(pages={A_PAGE: redirect(B_PAGE), B_PAGE: httpx.Response(200, text="landed")})
    client, _ = polite(site, follow_redirects=follow_redirects)
    response = client.get(A_PAGE)
    assert response.status_code == 200
    assert response.text == "landed"
    urls = site.urls()
    assert urls.index("https://b.example.com/robots.txt") < urls.index(B_PAGE)
    assert urls == [
        "https://a.example.com/robots.txt",
        A_PAGE,
        "https://b.example.com/robots.txt",
        B_PAGE,
    ]
    assert all(r.headers["user-agent"] == USER_AGENT for r in site.requests)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_polite_follows_every_redirect_status(status: int) -> None:
    site = Site(pages={A_PAGE: redirect(B_PAGE, status)})
    client, _ = polite(site)
    assert client.get(A_PAGE).status_code == 200
    assert B_PAGE in site.urls()


@pytest.mark.parametrize("status", [300, 304, 305])
def test_polite_does_not_follow_other_3xx(status: int) -> None:
    site = Site(pages={A_PAGE: redirect(B_PAGE, status)})
    client, _ = polite(site)
    assert client.get(A_PAGE).status_code == status
    assert B_PAGE not in site.urls()


def test_polite_resolves_relative_location_against_current_url() -> None:
    site = Site(pages={A_PAGE: redirect("/jobs/9")})
    client, _ = polite(site)
    assert client.get(A_PAGE).status_code == 200
    assert site.urls()[-1] == "https://a.example.com/jobs/9"


def test_polite_redirect_without_location_is_returned_as_is() -> None:
    site = Site(pages={A_PAGE: redirect(None)})
    client, _ = polite(site)
    assert client.get(A_PAGE).status_code == 302
    assert site.count("https://a.example.com/jobs") == 1


def test_polite_blocked_after_redirect_is_recorded_on_the_host_that_blocked() -> None:
    site = Site(pages={A_PAGE: redirect(B_PAGE), B_PAGE: httpx.Response(429)})
    client, _ = polite(site)
    with pytest.raises(Blocked) as info:
        client.get(A_PAGE)
    assert "b.example.com" in str(info.value)
    sent = len(site.requests)
    with pytest.raises(Blocked):
        client.get("https://b.example.com/y")
    assert len(site.requests) == sent
    assert client.get("https://a.example.com/jobs/2").status_code == 200
    assert len(site.requests) == sent + 1


def test_polite_redirect_into_a_blocked_host_sends_nothing_there() -> None:
    site = Site(pages={A_PAGE: redirect(B_PAGE), B_PAGE: httpx.Response(429)})
    client, _ = polite(site)
    with pytest.raises(Blocked):
        client.get(B_PAGE)
    sent = site.count("https://b.example.com")
    with pytest.raises(Blocked):
        client.get(A_PAGE)
    assert site.count("https://b.example.com") == sent


def test_polite_redirect_loop_stops_after_five_hops() -> None:
    site = Site(pages={A_PAGE: redirect(A_PAGE)})
    client, _ = polite(site)
    assert client.get(A_PAGE).status_code == 302
    assert site.count(A_PAGE) == 6


@pytest.mark.parametrize(
    "location",
    [
        "file:///etc/hosts",
        "ws://a.example.com/x",
    ],
)
def test_polite_unusable_location_is_treated_as_no_location(location: str) -> None:
    site = Site(pages={A_PAGE: redirect(location)})
    client, _ = polite(site)
    assert client.get(A_PAGE).status_code == 302
    assert site.urls() == ["https://a.example.com/robots.txt", A_PAGE]


@pytest.mark.parametrize(
    "location", ["http://a.example.com:abc/", "mailto:jobs@example.com", "javascript:alert(1)"]
)
def test_polite_location_httpx_cannot_parse_raises_http_error_and_sends_nothing_there(
    location: str,
) -> None:
    site = Site(pages={A_PAGE: redirect(location)})
    client, _ = polite(site)
    with pytest.raises(httpx.HTTPError):
        client.get(A_PAGE)
    assert site.urls() == ["https://a.example.com/robots.txt", A_PAGE]


def html_page(charset: str) -> httpx.Response:
    return httpx.Response(
        200, content=b"<p>ok</p>", headers={"Content-Type": f"text/html; charset={charset}"}
    )


def robots_text(body: str, charset: str = "utf-8") -> httpx.Response:
    return httpx.Response(
        200, content=body.encode(), headers={"Content-Type": f"text/plain; charset={charset}"}
    )


def explode(*args: object, **kwargs: object) -> None:
    raise RuntimeError("沒想到的例外")


def patch_robots_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RobotFileParser, "parse", explode)


def patch_block_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pagefetch, "_block_reason", explode)


GUARD_URLS = ["https://a.example.com/jobs/1", "https://a.example.com/jobs/2"]
# 每個情境：(假網站, 第一次 get 是否該丟 Blocked, 要先動手腳的 monkeypatch)
Patch = Callable[[pytest.MonkeyPatch], None] | None
GuardCase = tuple[Callable[[], Site], bool, Patch]
BLOCK_TITLE_PAGE = "<title>Just a moment...</title>"
GUARD_CASES: dict[str, GuardCase] = {
    "429": (
        lambda: Site(pages={"/jobs/1": httpx.Response(429), "/jobs/2": httpx.Response(429)}),
        True,
        None,
    ),
    "403": (
        lambda: Site(pages={"/jobs/1": httpx.Response(403), "/jobs/2": httpx.Response(403)}),
        True,
        None,
    ),
    "robots-429": (lambda: Site(robots=429), True, None),
    "block-title": (
        lambda: Site(pages={"/jobs/1": httpx.Response(200, text=BLOCK_TITLE_PAGE)}),
        True,
        None,
    ),
    "bad-location": (
        lambda: Site(pages={"/jobs/1": redirect("http://a.example.com:abc/")}),
        False,
        None,
    ),
    "non-http-location": (
        lambda: Site(pages={"/jobs/1": redirect("mailto:jobs@example.com")}),
        False,
        None,
    ),
    "empty-host-location": (lambda: Site(pages={"/jobs/1": redirect("http:///x")}), False, None),
    "self-redirect": (lambda: Site(pages={"/jobs/1": redirect(GUARD_URLS[0])}), False, None),
    "read-timeout": (lambda: Site(pages={"/jobs/1": httpx.ReadTimeout("slow")}), False, None),
    "page-charset-rot13": (lambda: Site(pages={"/jobs/1": html_page("rot13")}), False, None),
    "page-charset-base64": (lambda: Site(pages={"/jobs/1": html_page("base64")}), False, None),
    "page-charset-hex": (lambda: Site(pages={"/jobs/1": html_page("hex")}), False, None),
    "robots-charset-rot13": (
        lambda: Site(robots=robots_text("User-agent: *\nDisallow: /x\n", "rot13")),
        False,
        None,
    ),
    "robots-crawl-delay-superscript": (
        lambda: Site(robots=robots_text("User-agent: *\nCrawl-delay: ²\n")),
        False,
        None,
    ),
    "robots-request-rate-superscript": (
        lambda: Site(robots=robots_text("User-agent: *\nRequest-rate: ²/1\n")),
        False,
        None,
    ),
    "robots-bad-disallow": (
        lambda: Site(robots=robots_text("User-agent: *\nDisallow: //[\n")),
        False,
        None,
    ),
    "robots-redirect-mailto": (
        lambda: Site(robots=redirect("mailto:jobs@example.com")),
        False,
        None,
    ),
    "robots-parse-raises": (lambda: Site(robots="User-agent: *\n"), False, patch_robots_parse),
    "block-check-raises": (lambda: Site(), False, patch_block_check),
}


@pytest.mark.parametrize("case", GUARD_CASES.values(), ids=GUARD_CASES.keys())
def test_polite_remote_responses_only_raise_blocked_or_http_errors(
    case: GuardCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_site, expect_blocked, patch = case
    if patch is not None:
        patch(monkeypatch)
    site = make_site()
    client, _ = polite(site)
    calls: list[Callable[[], object]] = [
        lambda: client.get(GUARD_URLS[0]),
        lambda: client.get(GUARD_URLS[1]),
        lambda: client.disallowed(GUARD_URLS[0]),
    ]
    sent_when_blocked: int | None = None
    for index, call in enumerate(calls):
        try:
            call()
        except Blocked:
            if sent_when_blocked is None:
                sent_when_blocked = len(site.requests)
        except httpx.HTTPError:
            assert index != 0 or not expect_blocked
        else:
            assert index != 0 or not expect_blocked
        if index == 0:
            assert (sent_when_blocked is not None) == expect_blocked
        if sent_when_blocked is not None:
            assert len(site.requests) == sent_when_blocked


ROBOTS_CASES: dict[str, tuple[Callable[[], Site], Patch]] = {
    "charset-rot13": (
        lambda: Site(robots=robots_text("User-agent: *\nDisallow: /x\n", "rot13")),
        None,
    ),
    "crawl-delay-superscript": (
        lambda: Site(robots=robots_text("User-agent: *\nCrawl-delay: ²\n")),
        None,
    ),
    "request-rate-superscript": (
        lambda: Site(robots=robots_text("User-agent: *\nRequest-rate: ²/1\n")),
        None,
    ),
    "bad-disallow": (lambda: Site(robots=robots_text("User-agent: *\nDisallow: //[\n")), None),
    "redirect-mailto": (lambda: Site(robots=redirect("mailto:jobs@example.com")), None),
    "parse-raises": (lambda: Site(robots="User-agent: *\n"), patch_robots_parse),
}


@pytest.mark.parametrize("case", ROBOTS_CASES.values(), ids=ROBOTS_CASES.keys())
def test_polite_broken_robots_means_no_rules_and_is_asked_only_once(
    case: tuple[Callable[[], Site], Patch],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_site, patch = case
    if patch is not None:
        patch(monkeypatch)
    site = make_site()
    client, _ = polite(site)
    assert client.get(GUARD_URLS[0]).status_code == 200
    assert client.get(GUARD_URLS[1]).status_code == 200
    assert client.disallowed(GUARD_URLS[0]) is False
    assert site.urls().count("https://a.example.com/robots.txt") == 1
    assert site.count("https://a.example.com/jobs") == 2


def test_polite_robots_query_that_raises_means_no_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RobotFileParser, "can_fetch", explode)
    client, _ = polite(Site(robots="User-agent: *\nDisallow: /private\n"))
    assert client.disallowed("https://example.com/private/1") is False


@pytest.mark.parametrize("location", ["http:///x", "http:/x"])
def test_polite_location_without_a_host_is_treated_as_no_location(location: str) -> None:
    site = Site(pages={A_PAGE: redirect(location)})
    client, _ = polite(site)
    assert client.get(A_PAGE).status_code == 302
    assert site.urls() == ["https://a.example.com/robots.txt", A_PAGE]


def test_polite_unexpected_error_while_reading_the_page_becomes_an_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_block_check(monkeypatch)
    site = Site()
    client, _ = polite(site)
    with pytest.raises(httpx.HTTPError) as info:
        client.get(A_PAGE)
    assert "RuntimeError" in str(info.value)
    assert "a.example.com" in str(info.value)


def test_polite_undecodable_page_becomes_an_http_error() -> None:
    site = Site(pages={A_PAGE: html_page("rot13")})
    client, _ = polite(site)
    with pytest.raises(httpx.HTTPError):
        client.get(A_PAGE)
    assert client.get("https://a.example.com/jobs/2").status_code == 200


def test_polite_keyboard_interrupt_is_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(pagefetch, "_block_reason", interrupt)
    client, _ = polite(Site())
    with pytest.raises(KeyboardInterrupt):
        client.get(A_PAGE)


def test_polite_keyboard_interrupt_while_parsing_robots_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def interrupt(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(RobotFileParser, "parse", interrupt)
    client, _ = polite(Site(robots="User-agent: *\n"))
    with pytest.raises(KeyboardInterrupt):
        client.get(A_PAGE)


def test_polite_redirect_hops_keep_the_interval_per_host() -> None:
    site = Site(pages={A_PAGE: redirect(A_PAGE)})
    client, sleeps = polite(site)
    client.get(A_PAGE)
    assert sleeps == [2.0] * 6


# --- PoliteClient: robots ---


def test_polite_robots_429_blocks_the_host_before_any_page_request() -> None:
    site = Site(robots=429)
    client, _ = polite(site)
    with pytest.raises(Blocked) as info:
        client.get("https://example.com/jobs/1")
    assert "429" in str(info.value)
    assert site.count("https://example.com/jobs") == 0
    with pytest.raises(Blocked):
        client.get("https://example.com/jobs/2")
    assert site.urls() == ["https://example.com/robots.txt"]


def test_polite_robots_429_also_blocks_disallowed_check() -> None:
    client, _ = polite(Site(robots=429))
    with pytest.raises(Blocked):
        client.disallowed("https://example.com/jobs/1")


def test_polite_blocked_host_is_not_asked_again_by_disallowed() -> None:
    site = Site(robots=429)
    client, _ = polite(site)
    with pytest.raises(Blocked):
        client.get("https://example.com/jobs/1")
    with pytest.raises(Blocked):
        client.disallowed("https://example.com/jobs/2")
    assert site.urls() == ["https://example.com/robots.txt"]


@pytest.mark.parametrize("robots", [403, 404, 500, 302])
def test_polite_robots_other_failures_mean_no_rules(robots: int) -> None:
    site = Site(robots=robots)
    client, _ = polite(site)
    assert client.get("https://example.com/jobs/1").status_code == 200
    assert site.count("https://example.com/jobs") == 1


def test_polite_robots_redirect_is_not_followed() -> None:
    evil = "https://evil.example.org/robots.txt"
    site = Site(robots=redirect(evil), pages={evil: httpx.Response(200, text="Disallow: /")})
    client, _ = polite(site, follow_redirects=True)
    assert client.disallowed("https://example.com/jobs/1") is False
    assert site.urls() == ["https://example.com/robots.txt"]


# --- PoliteClient: timing ---


def test_polite_never_sleeps_longer_than_the_interval_when_clock_jumps_back() -> None:
    readings = iter([100.0, 0.0])
    sleeps: list[float] = []
    http = httpx.Client(transport=httpx.MockTransport(Site()))
    OPENED_CLIENTS.append(http)
    client = PoliteClient(http, sleep=sleeps.append, clock=lambda: next(readings, 0.0))
    client.get("https://example.com/jobs/1")
    assert sleeps
    assert max(sleeps) <= 2.0


def test_polite_interval_counts_from_when_the_response_came_back() -> None:
    now = [0.0]
    site = Site()
    sleeps: list[float] = []

    def slow(request: httpx.Request) -> httpx.Response:
        now[0] = 20.0
        return site(request)

    http = httpx.Client(transport=httpx.MockTransport(slow))
    OPENED_CLIENTS.append(http)
    client = PoliteClient(http, sleep=sleeps.append, clock=lambda: now[0])
    client.get("https://example.com/jobs/1")
    assert sleeps == [2.0]


# --- PoliteClient: URL handling ---


def test_polite_robots_url_keeps_the_port_and_drops_path_and_query() -> None:
    site = Site()
    client, _ = polite(site)
    client.get("http://example.com:8080/jobs/1?ref=a#top")
    assert site.urls()[0] == "http://example.com:8080/robots.txt"


def test_polite_ipv6_literal_host_works() -> None:
    site = Site()
    client, _ = polite(site)
    assert client.get("http://[::1]:8080/jobs/1").status_code == 200
    assert site.urls()[0] == "http://[::1]:8080/robots.txt"


def test_polite_hosts_on_different_ports_are_separate() -> None:
    site = Site(pages={"http://example.com:8080/jobs/1": httpx.Response(429)})
    client, _ = polite(site)
    with pytest.raises(Blocked):
        client.get("http://example.com:8080/jobs/1")
    assert client.get("http://example.com:9090/jobs/1").status_code == 200
    assert client.get("http://example.com/jobs/1").status_code == 200


def test_polite_unparseable_url_raises_invalid_url() -> None:
    client, _ = polite(Site())
    with pytest.raises(httpx.InvalidURL):
        client.get("http://example.com:abc/jobs/1")


# --- fill_missing ---

A1 = "https://a.example.com/jobs/1"
A2 = "https://a.example.com/jobs/2"
A3 = "https://a.example.com/jobs/3"
B1 = "https://b.example.com/jobs/1"
B2 = "https://b.example.com/jobs/2"
C1 = "https://c.example.com/jobs/1"
D1 = "https://d.example.com/jobs/1"


def page_with(description: str, **overrides: object) -> httpx.Response:
    markup = ld_page(json.dumps(posting(description=f"<p>{description}</p>", **overrides)))
    return httpx.Response(200, text=markup)


def listed(job_id: str, url: str, **fields: object) -> Job:
    values: dict[str, object] = {
        "id": job_id,
        "source": "list",
        "company": "Acme Robotics",
        "title": "Robotics Engineer",
        "url": url,
    }
    values.update(fields)
    return Job.model_validate(values)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    opened = Store(tmp_path / "jobapply.db")
    yield opened
    opened.close()


def seed(store: Store, *jobs: Job) -> None:
    store.upsert_jobs(list(jobs))


def run(
    store: Store,
    site: Site,
    *,
    limit: int | None = None,
    retry: bool = False,
    progress: Callable[[Job], None] | None = None,
) -> FillSummary:
    client, _ = polite(site)
    return fill_missing(store, client, limit=limit, retry=retry, progress=progress)


def stored(store: Store, job_id: str) -> Job:
    found = store.get_job(job_id)
    assert found is not None
    return found


def page_requests(site: Site) -> list[str]:
    return [url for url in site.urls() if not url.endswith("/robots.txt")]


def test_fill_writes_the_page_content_back_to_the_job(store: Store) -> None:
    seed(store, listed("j1", A1))
    site = Site(pages={A1: page_with("Build robots")})
    summary = run(store, site)
    job = stored(store, "j1")
    assert job.description == "Build robots"
    assert job.content_status == "ok"
    assert job.content_note == ""
    assert job.posted_at == "2026-12-01"
    assert job.location == "San Jose, CA, US"
    assert summary == FillSummary(tried=1, ok=1)


def test_fill_never_touches_a_job_that_already_has_a_description(store: Store) -> None:
    seed(store, listed("j1", A1, description="Original"))
    site = Site(pages={A1: page_with("Something else")})
    summary = run(store, site, retry=True)
    assert stored(store, "j1").description == "Original"
    assert stored(store, "j1").content_status == ""
    assert site.count(A1) == 0
    assert summary == FillSummary()


def test_fill_keeps_the_trusted_fields_from_the_list(store: Store) -> None:
    seed(store, listed("j1", A1))
    site = Site(pages={A1: page_with("Build robots", title="Other Role", hiringOrganization="X")})
    run(store, site)
    job = stored(store, "j1")
    assert job.description == "Build robots"
    assert (job.title, job.company, job.url, job.id, job.source) == (
        "Robotics Engineer",
        "Acme Robotics",
        A1,
        "j1",
        "list",
    )


@pytest.mark.parametrize("known", ["yes", "no"])
def test_fill_keeps_a_sponsorship_the_list_already_gave(store: Store, known: str) -> None:
    other = "yes" if known == "no" else "no"
    text = "visa sponsorship available" if other == "yes" else "unable to sponsor"
    seed(store, listed("j1", A1, sponsorship=known))
    run(store, Site(pages={A1: page_with(f"Build robots. We are {text}.")}))
    assert stored(store, "j1").sponsorship == known


def test_fill_reads_salary_and_sponsorship_from_the_new_description(store: Store) -> None:
    seed(store, listed("j1", A1))
    body = "Pay is $120,000 - $150,000 a year. We are unable to sponsor visas."
    run(store, Site(pages={A1: page_with(body)}))
    job = stored(store, "j1")
    assert (job.salary_min, job.salary_max) == (120000, 150000)
    assert job.salary_text == "$120,000 - $150,000"
    assert job.sponsorship == "no"


def test_fill_keeps_location_and_date_the_list_already_gave(store: Store) -> None:
    seed(store, listed("j1", A1, location="Remote, US", posted_at="2026-01-05"))
    run(store, Site(pages={A1: page_with("Build robots")}))
    job = stored(store, "j1")
    assert job.location == "Remote, US"
    assert job.posted_at == "2026-01-05"
    assert job.description == "Build robots"


def test_fill_blocked_host_is_asked_once_and_the_rest_are_marked_blocked(store: Store) -> None:
    seed(store, listed("j1", A1), listed("j2", A2), listed("j3", A3))
    site = Site(pages={A1: httpx.Response(429)})
    summary = run(store, site)
    assert summary == FillSummary(tried=3, blocked=3)
    assert site.count("https://a.example.com/jobs") == 1
    for job_id in ("j1", "j2", "j3"):
        job = stored(store, job_id)
        assert job.content_status == "blocked"
        assert "a.example.com" in job.content_note
        assert job.description == ""


def test_fill_one_failure_does_not_stop_the_batch(store: Store) -> None:
    seed(store, listed("j1", A1), listed("j2", B1), listed("j3", C1), listed("j4", D1))
    site = Site(
        pages={
            A1: httpx.ConnectError("down"),
            B1: httpx.Response(500),
            C1: httpx.Response(200, text="<p>nothing</p>"),
            D1: page_with("Build robots"),
        }
    )
    summary = run(store, site)
    assert summary == FillSummary(tried=4, ok=1, no_data=1, blocked=0, error=2)
    assert stored(store, "j1").content_note == "ConnectError"
    assert stored(store, "j2").content_note == "HTTP 500"
    assert stored(store, "j3").content_status == "no_data"
    assert stored(store, "j3").content_note == "頁面沒有結構化的職缺內文"
    assert stored(store, "j4").description == "Build robots"


def test_fill_a_redirect_that_never_lands_is_an_error(store: Store) -> None:
    seed(store, listed("j1", A1))
    run(store, Site(pages={A1: redirect(None)}))
    job = stored(store, "j1")
    assert (job.content_status, job.content_note) == ("error", "HTTP 302")


def test_fill_saves_each_job_before_moving_on(store: Store, tmp_path: Path) -> None:
    seed(store, listed("j1", A1), listed("j2", B1))
    site = Site(pages={A1: page_with("Build robots"), B1: page_with("Weld parts")})
    calls: list[str] = []

    def interrupt(job: Job) -> None:
        calls.append(job.id)
        if len(calls) == 2:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run(store, site, progress=interrupt)
    reopened = Store(tmp_path / "jobapply.db")
    try:
        assert stored(reopened, "j1").description == "Build robots"
        assert stored(reopened, "j2").content_status == "ok"
    finally:
        reopened.close()


def test_fill_unexpected_remote_failure_is_recorded_and_the_batch_continues(
    store: Store,
) -> None:
    seed(store, listed("j1", A1), listed("j2", B1), listed("j3", C1))
    site = Site(
        pages={
            A1: page_with("Build robots"),
            B1: RuntimeError("boom"),
            C1: page_with("Weld parts"),
        }
    )
    summary = run(store, site)
    assert summary == FillSummary(tried=3, ok=2, error=1)
    assert stored(store, "j1").content_status == "ok"
    assert stored(store, "j2").content_status == "error"
    assert stored(store, "j2").content_note == "RemoteProtocolError"
    assert stored(store, "j3").content_status == "ok"


def test_fill_errors_on_our_own_side_propagate_but_earlier_work_is_kept(store: Store) -> None:
    seed(store, listed("j1", A1), listed("j2", B1))
    site = Site(pages={A1: page_with("Build robots"), B1: page_with("Weld parts")})
    calls: list[str] = []

    def explode_on_second(job: Job) -> None:
        calls.append(job.id)
        if len(calls) == 2:
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        run(store, site, progress=explode_on_second)
    assert stored(store, "j1").description == "Build robots"
    assert stored(store, "j2").description == "Weld parts"
    assert stored(store, "j2").content_status == "ok"


def test_fill_calls_progress_with_each_updated_job(store: Store) -> None:
    seed(store, listed("j1", A1), listed("j2", B1))
    site = Site(pages={A1: page_with("Build robots"), B1: httpx.Response(500)})
    seen: list[tuple[str, str]] = []
    run(store, site, progress=lambda job: seen.append((job.id, job.content_status)))
    assert seen == [("j1", "ok"), ("j2", "error")]


def test_fill_skips_jobs_already_tried_unless_retrying(store: Store) -> None:
    seed(store, listed("j1", A1))
    site = Site(pages={A1: httpx.Response(200, text="<p>nothing</p>")})
    client, _ = polite(site)
    assert fill_missing(store, client) == FillSummary(tried=1, no_data=1)
    sent = len(site.requests)
    assert fill_missing(store, client) == FillSummary()
    assert len(site.requests) == sent
    assert fill_missing(store, client, retry=True) == FillSummary(tried=1, no_data=1)
    assert len(site.requests) == sent + 1


@pytest.mark.parametrize("status", ["no_data", "blocked", "error"])
def test_fill_retry_covers_every_failed_status(store: Store, status: str) -> None:
    seed(store, listed("j1", A1, content_status=status, content_note="old"))
    assert run(store, Site(pages={A1: page_with("Build robots")})) == FillSummary()
    summary = run(store, Site(pages={A1: page_with("Build robots")}), retry=True)
    assert summary == FillSummary(tried=1, ok=1)
    job = stored(store, "j1")
    assert (job.content_status, job.content_note) == ("ok", "")


def test_fill_takes_one_job_per_host_in_turn(store: Store) -> None:
    seed(store, listed("b1", B1), listed("a2", A2), listed("b2", B2), listed("a1", A1))
    site = Site()
    run(store, site)
    assert page_requests(site) == [A1, B1, A2, B2]


def test_fill_rotation_sorts_hosts_by_name_not_by_job_id(store: Store) -> None:
    seed(store, listed("m1", B1), listed("z1", A1), listed("m2", B2), listed("z2", A2))
    site = Site()
    run(store, site)
    assert page_requests(site) == [A1, B1, A2, B2]


def test_fill_negative_limit_is_refused_and_sends_nothing(store: Store) -> None:
    seed(store, listed("j1", A1), listed("j2", B1))
    site = Site()
    with pytest.raises(ValueError, match="limit 不能是負數"):
        run(store, site, limit=-1)
    assert site.requests == []
    assert stored(store, "j1").content_status == ""


def test_fill_limit_zero_processes_nothing(store: Store) -> None:
    seed(store, listed("j1", A1))
    site = Site()
    assert run(store, site, limit=0) == FillSummary()
    assert site.requests == []


class Meddling(Site):
    """職缺頁請求進來時，先讓另一個人動手改資料庫，再照常回應。"""

    def __init__(self, pages: dict[str, httpx.Response], meddle: Callable[[], None]) -> None:
        super().__init__(pages=pages)
        self.meddle = meddle

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != "/robots.txt":
            self.meddle()
        return super().__call__(request)


def test_fill_keeps_changes_someone_else_saved_while_the_page_was_loading(
    store: Store, tmp_path: Path
) -> None:
    seed(store, listed("j1", A1))

    def meddle() -> None:
        other = Store(tmp_path / "jobapply.db")
        try:
            job = stored(other, "j1")
            other.upsert_jobs([job.model_copy(update={"title": "Renamed", "sponsorship": "yes"})])
        finally:
            other.close()

    site = Meddling({A1: page_with("Build robots. We are unable to sponsor visas.")}, meddle)
    summary = run(store, site)
    job = stored(store, "j1")
    assert job.title == "Renamed"
    assert job.sponsorship == "yes"
    assert job.description == "Build robots. We are unable to sponsor visas."
    assert job.content_status == "ok"
    assert summary == FillSummary(tried=1, ok=1)


def test_fill_does_not_overwrite_a_description_saved_while_the_page_was_loading(
    store: Store, tmp_path: Path
) -> None:
    seed(store, listed("j1", A1), listed("j2", B1))

    def meddle() -> None:
        other = Store(tmp_path / "jobapply.db")
        try:
            job = stored(other, "j1")
            other.upsert_jobs([job.model_copy(update={"description": "Theirs"})])
        finally:
            other.close()

    seen: list[Job] = []
    site = Meddling({A1: page_with("Build robots"), B1: page_with("Weld parts")}, meddle)
    summary = run(store, site, progress=seen.append)
    job = stored(store, "j1")
    assert job.description == "Theirs"
    assert job.content_status == ""
    assert getattr(summary, "skipped", None) == 1
    assert summary.tried == 2
    assert (summary.ok, summary.no_data, summary.blocked, summary.error) == (1, 0, 0, 0)
    assert stored(store, "j2").description == "Weld parts"
    assert [item.id for item in seen] == ["j2"]


def test_fill_skips_a_job_that_is_gone_when_the_page_comes_back(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(store, listed("j1", A1), listed("j2", B1))
    real_get = store.get_job

    def get_job(job_id: str) -> Job | None:
        return None if job_id == "j1" else real_get(job_id)

    monkeypatch.setattr(store, "get_job", get_job)
    seen: list[Job] = []
    site = Site(pages={A1: page_with("Build robots"), B1: page_with("Weld parts")})
    summary = run(store, site, progress=seen.append)
    assert getattr(summary, "skipped", None) == 1
    assert summary.tried == 2
    assert (summary.ok, summary.no_data, summary.blocked, summary.error) == (1, 0, 0, 0)
    first = next(job for job in store.list_jobs() if job.id == "j1")
    assert (first.description, first.content_status) == ("", "")
    assert [item.id for item in seen] == ["j2"]


def test_fill_extractor_failure_is_recorded_and_the_batch_continues(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = pagefetch.extract_posting

    def flaky(markup: str) -> PageContent | None:
        if "Boom" in markup:
            raise AssertionError("解析壞了")
        return real(markup)

    monkeypatch.setattr(pagefetch, "extract_posting", flaky)
    seed(store, listed("j1", A1), listed("j2", B1), listed("j3", C1))
    site = Site(
        pages={A1: page_with("Build robots"), B1: page_with("Boom"), C1: page_with("Weld parts")}
    )
    summary = run(store, site)
    assert summary == FillSummary(tried=3, ok=2, error=1)
    job = stored(store, "j2")
    assert (job.content_status, job.content_note) == ("error", "內文解析失敗：AssertionError")
    assert job.description == ""
    assert stored(store, "j3").description == "Weld parts"


def test_fill_keyboard_interrupt_in_the_extractor_is_not_swallowed(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupt(markup: str) -> PageContent | None:
        raise KeyboardInterrupt

    monkeypatch.setattr(pagefetch, "extract_posting", interrupt)
    seed(store, listed("j1", A1))
    with pytest.raises(KeyboardInterrupt):
        run(store, Site(pages={A1: page_with("Build robots")}))


def test_fill_limit_stops_after_that_many_jobs(store: Store) -> None:
    urls = [f"https://a.example.com/jobs/{n}" for n in range(1, 6)]
    seed(store, *(listed(f"j{n}", url) for n, url in enumerate(urls, start=1)))
    site = Site(pages={url: page_with("Build robots") for url in urls})
    summary = run(store, site, limit=2)
    assert summary == FillSummary(tried=2, ok=2)
    assert [stored(store, f"j{n}").content_status for n in range(1, 6)] == [
        "ok",
        "ok",
        "",
        "",
        "",
    ]


def test_fill_a_strange_link_is_an_error_and_the_next_job_still_runs(store: Store) -> None:
    bad = "http://example.com:abc/jobs/1"
    seed(store, listed("j1", A1), listed("j2", bad), listed("j3", C1))
    site = Site(pages={A1: page_with("Build robots"), C1: page_with("Weld parts")})
    summary = run(store, site)
    assert summary == FillSummary(tried=3, ok=2, error=1)
    assert stored(store, "j2").content_status == "error"
    assert stored(store, "j2").content_note == "InvalidURL"
    assert stored(store, "j3").description == "Weld parts"


def test_fill_ignores_links_that_are_not_http(store: Store) -> None:
    seed(store, listed("j1", "mailto:jobs@example.com"), listed("j2", ""))
    site = Site()
    assert run(store, site) == FillSummary()
    assert site.requests == []
    assert stored(store, "j1").content_status == ""
    assert stored(store, "j2").content_status == ""


def test_fill_an_upside_down_salary_range_is_not_written_and_does_not_stop_the_batch(
    store: Store,
) -> None:
    seed(store, listed("j1", A1), listed("j2", B1, salary_text="old"), listed("j3", C1))
    site = Site(
        pages={
            A1: page_with("Build robots"),
            B1: page_with("Pays $150,000 - $120,000 a year"),
            C1: page_with("Weld parts"),
        }
    )
    assert run(store, site) == FillSummary(tried=3, ok=3)
    job = stored(store, "j2")
    assert job.description == "Pays $150,000 - $120,000 a year"
    assert job.content_status == "ok"
    assert (job.salary_min, job.salary_max, job.salary_text) == (None, None, "old")
    assert stored(store, "j3").description == "Weld parts"
