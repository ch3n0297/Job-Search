from typing import Any

import httpx
import pytest

from jobapply import discover
from jobapply.discover import (
    Listing,
    canonical_url,
    fetch_listings,
    parse_simplify,
    to_job,
)
from jobapply.jobs import filter_jobs


def row(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "company_name": "Acme Robotics",
        "title": "Software Engineer, New Grad",
        "url": "https://jobs.example.com/acme/123?utm_source=Simplify&ref=Simplify",
        "locations": ["Irvine, CA", "Remote in USA"],
        "date_posted": 1796956201,
        "active": True,
        "is_visible": True,
        "category": "Software",
        "sponsorship": "Other",
    }
    fields.update(overrides)
    return fields


def other_row() -> dict[str, Any]:
    return row(title="Data Engineer, New Grad", url="https://jobs.example.com/acme/456")


def listing(**overrides: Any) -> Listing:
    fields: dict[str, Any] = {
        "company": "Acme Robotics",
        "title": "Software Engineer, New Grad",
        "url": "https://jobs.example.com/acme/123",
        "list_name": "simplify-new-grad",
    }
    fields.update(overrides)
    return Listing.model_validate(fields)


# canonical_url


def test_canonical_url_keeps_gh_jid_and_drops_tracking() -> None:
    url = "https://jobs.example.com/acme?gh_jid=123&utm_source=x"
    assert canonical_url(url) == "https://jobs.example.com/acme?gh_jid=123"


def test_canonical_url_drops_utm_and_ref_in_any_case_and_keeps_order() -> None:
    url = "https://jobs.example.com/a?b=2&UTM_Medium=m&Ref=r&a=1&utm_x=1&c=3"
    assert canonical_url(url) == "https://jobs.example.com/a?b=2&a=1&c=3"


def test_canonical_url_drops_question_mark_when_no_params_left() -> None:
    url = "https://jobs.example.com/a?utm_source=x&ref=y"
    assert canonical_url(url) == "https://jobs.example.com/a"


def test_canonical_url_strips_whitespace_and_fragment() -> None:
    assert canonical_url("  https://jobs.example.com/a?x=1#apply \n") == (
        "https://jobs.example.com/a?x=1"
    )


@pytest.mark.parametrize("url", ["", "not a url", "http://[bad"])
def test_canonical_url_returns_invalid_input_unchanged(url: str) -> None:
    assert canonical_url(url) == url


# parse_simplify


def test_parse_simplify_reads_two_open_rows() -> None:
    result = parse_simplify([row(), other_row()])
    assert len(result) == 2


def test_parse_simplify_maps_fields() -> None:
    (result,) = parse_simplify([row()])
    assert result == Listing(
        company="Acme Robotics",
        title="Software Engineer, New Grad",
        url="https://jobs.example.com/acme/123",
        locations=["Irvine, CA", "Remote in USA"],
        posted_at="2026-12-11",
        category="Software",
        sponsorship="unknown",
        list_name="simplify-new-grad",
    )


def test_parse_simplify_skips_inactive_and_hidden_rows() -> None:
    rows = [
        row(url="https://jobs.example.com/acme/1"),
        row(url="https://jobs.example.com/acme/2", active=False),
        row(url="https://jobs.example.com/acme/3", is_visible=False),
        row(url="https://jobs.example.com/acme/4", active=None),
    ]
    assert [r.url for r in parse_simplify(rows)] == ["https://jobs.example.com/acme/1"]


def test_parse_simplify_treats_missing_is_visible_as_visible() -> None:
    visible = row()
    del visible["is_visible"]
    assert len(parse_simplify([visible])) == 1


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Offers Sponsorship", "yes"),
        ("Does Not Offer Sponsorship", "no"),
        ("U.S. Citizenship is Required", "no"),
        ("Other", "unknown"),
        ("", "unknown"),
        (None, "unknown"),
    ],
)
def test_parse_simplify_maps_sponsorship(raw: Any, expected: str) -> None:
    (result,) = parse_simplify([row(sponsorship=raw)])
    assert result.sponsorship == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0, "1970-01-01"),
        (1796956201, "2026-12-11"),
        ("soon", ""),
        (None, ""),
        (True, ""),
        (1e30, ""),
    ],
)
def test_parse_simplify_converts_epoch_to_utc_date(raw: Any, expected: str) -> None:
    (result,) = parse_simplify([row(date_posted=raw)])
    assert result.posted_at == expected


@pytest.mark.parametrize(
    "bad",
    [
        "a string",
        42,
        None,
        [],
        row(url=None),
        {k: v for k, v in row().items() if k != "url"},
        {k: v for k, v in row().items() if k != "title"},
        {k: v for k, v in row().items() if k != "company_name"},
        row(locations="Irvine, CA"),
        row(locations=None),
        row(title=7),
        row(company_name=["Acme"]),
    ],
)
def test_parse_simplify_skips_bad_row_between_good_ones(bad: Any) -> None:
    first = row(url="https://jobs.example.com/acme/1")
    last = row(url="https://jobs.example.com/acme/2")
    result = parse_simplify([first, bad, last])
    assert [r.url for r in result] == [
        "https://jobs.example.com/acme/1",
        "https://jobs.example.com/acme/2",
    ]


@pytest.mark.parametrize("rows", [None, {"a": 1}, "text", 5])
def test_parse_simplify_returns_empty_when_rows_is_not_a_list(rows: Any) -> None:
    assert parse_simplify(rows) == []


def test_parse_simplify_keeps_only_first_of_duplicate_urls() -> None:
    first = row(title="First")
    second = row(title="Second", url="https://jobs.example.com/acme/123?utm_campaign=z")
    result = parse_simplify([first, second])
    assert [r.title for r in result] == ["First"]


# to_job


def test_to_job_maps_fields() -> None:
    job = to_job(
        listing(locations=["Irvine, CA", "Austin, TX"], sponsorship="no", posted_at="2026-12-11")
    )
    assert (job.source, job.company, job.title) == (
        "list",
        "Acme Robotics",
        "Software Engineer, New Grad",
    )
    assert (job.url, job.apply_url) == ("https://jobs.example.com/acme/123",) * 2
    assert job.location == "Irvine, CA; Austin, TX"
    assert (job.sponsorship, job.posted_at, job.description) == ("no", "2026-12-11", "")
    assert job.remote is False
    assert job.id.startswith("list-") and len(job.id) == len("list-") + 16


def test_to_job_marks_remote_in_any_location_case_insensitively() -> None:
    assert to_job(listing(locations=["Irvine, CA", "REMOTE in USA"])).remote is True


def test_list_job_with_several_places_stays_under_the_california_filter() -> None:
    job = to_job(listing(locations=["Irvine, CA", "Austin, TX"]))
    elsewhere = to_job(listing(locations=["Austin, TX", "Boston, MA"]))

    kept = filter_jobs([job, elsewhere], california=True, include_remote=False)

    assert job.location == "Irvine, CA; Austin, TX"
    assert kept == [job]


def test_to_job_id_is_same_with_or_without_tracking_params() -> None:
    (plain,) = parse_simplify([row(url="https://jobs.example.com/acme/123")])
    (tracked,) = parse_simplify([row(url="https://jobs.example.com/acme/123?utm_source=x")])
    assert to_job(plain).id == to_job(tracked).id


def test_to_job_id_differs_for_different_urls() -> None:
    other = listing(url="https://jobs.example.com/acme/456")
    assert to_job(listing()).id != to_job(other).id


# fetch_listings


def make_client(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_fetch_listings_reads_simplify_list() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "raw.githubusercontent.com"
        return httpx.Response(200, json=[row(), other_row()])

    listings, failures = fetch_listings(make_client(handler))

    assert len(listings) == 2
    assert failures == []


def test_fetch_listings_one_failing_list_does_not_stop_the_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        discover,
        "LISTS",
        [
            ("broken", "https://lists.example.com/broken.json", parse_simplify),
            ("good", "https://lists.example.com/good.json", parse_simplify),
        ],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/broken.json":
            return httpx.Response(500)
        return httpx.Response(200, json=[row()])

    listings, failures = fetch_listings(make_client(handler))

    assert len(listings) == 1
    assert len(failures) == 1
    assert failures[0].startswith("broken：")


def test_fetch_listings_reports_network_error_and_bad_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        discover,
        "LISTS",
        [
            ("down", "https://lists.example.com/down.json", parse_simplify),
            ("garbled", "https://lists.example.com/garbled.json", parse_simplify),
            ("good", "https://lists.example.com/good.json", parse_simplify),
        ],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/down.json":
            raise httpx.ConnectError("no route", request=request)
        if request.url.path == "/garbled.json":
            return httpx.Response(200, content=b"<html>not json")
        return httpx.Response(200, json=[row()])

    listings, failures = fetch_listings(make_client(handler))

    assert len(listings) == 1
    assert [f.split("：")[0] for f in failures] == ["down", "garbled"]


def test_fetch_listings_dedupes_across_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        discover,
        "LISTS",
        [
            ("one", "https://lists.example.com/one.json", parse_simplify),
            ("two", "https://lists.example.com/two.json", parse_simplify),
        ],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[row(), other_row()])

    listings, failures = fetch_listings(make_client(handler))

    assert len(listings) == 2
    assert failures == []


# default_lister


def test_default_lister_reads_through_a_redirect_following_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Client] = []
    found = [listing()]

    def fake_fetch(client: httpx.Client) -> tuple[list[Listing], list[str]]:
        seen.append(client)
        return found, ["x：HTTP 500"]

    monkeypatch.setattr(discover, "fetch_listings", fake_fetch)

    result = discover.default_lister()

    assert result == (found, ["x：HTTP 500"])
    assert len(seen) == 1
    assert seen[0].follow_redirects is True
    assert seen[0].timeout == httpx.Timeout(90.0)


# list download timeout


def test_list_timeout_is_ninety_seconds() -> None:
    assert getattr(discover, "LIST_TIMEOUT", None) == 90.0


def test_fetch_listings_sends_each_request_with_the_ninety_second_timeout() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.extensions["timeout"]))
        return httpx.Response(200, json=[row()])

    fetch_listings(make_client(handler))

    assert seen
    assert all(
        timeout == {"connect": 90.0, "read": 90.0, "write": 90.0, "pool": 90.0} for timeout in seen
    )
