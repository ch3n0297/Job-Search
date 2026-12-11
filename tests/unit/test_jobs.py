import hashlib
from pathlib import Path

import httpx
import pytest

from jobapply.jobs import (
    JobSourceError,
    detect_sponsorship,
    extract_salary,
    fetch,
    filter_jobs,
    from_text,
    is_california,
    is_us_remote,
)
from jobapply.models import Job

FIXTURES = Path(__file__).parent.parent / "fixtures"


def client_for(source: str, status: int = 200) -> httpx.Client:
    body = (FIXTURES / f"{source}.json").read_text(encoding="utf-8")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(status, content=body, headers={"content-type": "application/json"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    client.seen = seen  # type: ignore[attr-defined]
    return client


def job(location: str = "", remote: bool = False, **kw: object) -> Job:
    fields: dict[str, object] = {"id": "x", "source": "manual", "company": "C", "title": "T"}
    fields.update(kw)
    return Job(location=location, remote=remote, **fields)  # type: ignore[arg-type]


def by_title(jobs: list[Job]) -> dict[str, Job]:
    return {j.title: j for j in jobs}


# --- fetch ---


def test_fetch_greenhouse() -> None:
    client = client_for("greenhouse")
    jobs = fetch("greenhouse", "acme", client)
    assert client.seen == ["https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true"]  # type: ignore[attr-defined]
    assert [j.title for j in jobs] == ["Backend Engineer", "Support Engineer", "Data Engineer"]
    be = jobs[0]
    assert be.id == "greenhouse:acme:101"
    assert be.source == "greenhouse"
    assert be.company == "Acme Robotics"
    assert be.location == "San Francisco, CA | Seattle, WA"
    assert be.url == be.apply_url == "https://job-boards.greenhouse.io/acme/jobs/101"
    assert "<" not in be.description
    assert "About Acme\nWe build robots." in be.description
    assert "Python\nGo" in be.description
    assert (be.salary_min, be.salary_max) == (150000, 200000)
    assert be.salary_text == "$150,000 - $200,000"
    assert be.sponsorship == "no"
    assert jobs[2].remote is True
    assert jobs[2].sponsorship == "yes"
    assert (jobs[2].salary_min, jobs[2].salary_max) == (120000, 160000)


def test_fetch_lever() -> None:
    jobs = fetch("lever", "widget", client_for("lever"))
    assert [j.title for j in jobs] == ["Platform Engineer", "Account Executive", "Designer"]
    pe = jobs[0]
    assert pe.id == "lever:widget:aaa-111"
    assert pe.company == "Widget"
    assert pe.location == "Palo Alto, CA"
    assert pe.url == "https://jobs.lever.co/widget/aaa-111"
    assert pe.apply_url == "https://jobs.lever.co/widget/aaa-111/apply"
    assert pe.description == (
        "Build the platform.\nSalary $207K – $285K.\n"
        "Responsibilities\nShip code\nReview code\n"
        "We cannot sponsor work visas."
    )
    assert (pe.salary_min, pe.salary_max) == (207000, 285000)
    assert pe.sponsorship == "no"
    assert pe.remote is False
    assert jobs[2].remote is True
    assert jobs[1].salary_min is None


def test_fetch_ashby() -> None:
    jobs = fetch("ashby", "gizmo", client_for("ashby"))
    assert [j.title for j in jobs] == [
        "Technical Program Manager",
        "Sales Lead",
        "Support Engineer",
        "Intern",
    ]
    tpm, sales, support, intern = jobs
    assert tpm.id == "ashby:gizmo:id-1"
    assert tpm.company == "Gizmo"
    assert tpm.location == "San Francisco, California"
    assert (tpm.salary_min, tpm.salary_max) == (207000, 285000)
    assert tpm.salary_text == "$207K – $285K • Offers Equity"
    assert tpm.apply_url.endswith("/application")
    assert sales.location == "Berlin"
    assert sales.salary_min is None
    assert sales.sponsorship == "yes"
    assert support.remote is True
    assert (support.salary_min, support.salary_max) == (150000, 200000)
    assert intern.salary_min is None
    assert intern.salary_text == ""


def test_fetch_unknown_source() -> None:
    with pytest.raises(ValueError, match="linkedin"):
        fetch("linkedin", "x", client_for("lever"))


def test_fetch_non_200_raises_job_source_error() -> None:
    with pytest.raises(JobSourceError, match=r"lever.*widget.*404"):
        fetch("lever", "widget", client_for("lever", status=404))


@pytest.mark.parametrize("source", ["greenhouse", "lever", "ashby"])
def test_fetch_skips_posting_without_title(source: str) -> None:
    titles = [j.title for j in fetch(source, "b", client_for(source))]
    assert titles  # 其他職缺照常回來
    assert all(titles)


def client_with(source: str, items: list[dict[str, object]]) -> httpx.Client:
    body = items if source == "lever" else {"jobs": items}
    return httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)))


def gh_item(id_: int, **kw: object) -> dict[str, object]:
    item: dict[str, object] = {
        "id": id_,
        "title": f"T{id_}",
        "company_name": "Acme",
        "location": {"name": "Remote"},
        "absolute_url": f"https://e.com/{id_}",
        "content": "body",
    }
    item.update(kw)
    return item


def lever_item(id_: str, **kw: object) -> dict[str, object]:
    item: dict[str, object] = {
        "id": id_,
        "text": f"T{id_}",
        "categories": {"location": "Palo Alto, CA"},
        "hostedUrl": "https://e.com/h",
        "applyUrl": "https://e.com/a",
        "descriptionPlain": "desc",
        "additionalPlain": "more",
        "workplaceType": "onsite",
        "lists": [{"text": "Resp", "content": "<li>Ship</li>"}],
    }
    item.update(kw)
    return item


def ashby_item(id_: str, **kw: object) -> dict[str, object]:
    item: dict[str, object] = {
        "id": id_,
        "title": f"T{id_}",
        "location": "Berlin",
        "jobUrl": "https://e.com/j",
        "applyUrl": "https://e.com/a",
        "descriptionPlain": "desc",
        "isRemote": False,
    }
    item.update(kw)
    return item


@pytest.mark.parametrize("location", [{"name": None}, None], ids=["name-null", "location-null"])
def test_fetch_greenhouse_null_location_keeps_posting(location: object) -> None:
    items = [gh_item(1, location=location), gh_item(2)]
    jobs = fetch("greenhouse", "acme", client_with("greenhouse", items))
    assert [j.title for j in jobs] == ["T1", "T2"]
    assert jobs[0].location == ""
    assert jobs[0].remote is False


def test_fetch_greenhouse_null_content_and_url() -> None:
    items = [gh_item(1, content=None, absolute_url=None)]
    jobs = fetch("greenhouse", "acme", client_with("greenhouse", items))
    assert len(jobs) == 1
    assert jobs[0].description == ""
    assert jobs[0].url == ""


@pytest.mark.parametrize(
    "override",
    [
        {"categories": {"location": None}},
        {"workplaceType": None},
        {"hostedUrl": None},
        {"applyUrl": None},
        {"descriptionPlain": None},
        {"additionalPlain": None},
        {"lists": [{"text": None, "content": "<li>Ship</li>"}]},
        {"lists": [{"text": "Resp", "content": None}]},
    ],
    ids=[
        "location",
        "workplaceType",
        "hostedUrl",
        "applyUrl",
        "descriptionPlain",
        "additionalPlain",
        "lists-text",
        "lists-content",
    ],
)
def test_fetch_lever_null_optional_field_keeps_posting(override: dict[str, object]) -> None:
    jobs = fetch("lever", "widget", client_with("lever", [lever_item("a", **override)]))
    assert [j.title for j in jobs] == ["Ta"]


@pytest.mark.parametrize("field", ["location", "descriptionPlain", "jobUrl", "applyUrl"])
def test_fetch_ashby_null_optional_field_keeps_posting(field: str) -> None:
    jobs = fetch("ashby", "gizmo", client_with("ashby", [ashby_item("a", **{field: None})]))
    assert [j.title for j in jobs] == ["Ta"]


@pytest.mark.parametrize(
    ("source", "bad", "good"),
    [
        ("greenhouse", gh_item(1, title=None), gh_item(2)),
        ("lever", lever_item("a", text=None), lever_item("b")),
        ("ashby", ashby_item("a", title=None), ashby_item("b")),
    ],
)
def test_fetch_skips_posting_with_null_title(
    source: str, bad: dict[str, object], good: dict[str, object]
) -> None:
    jobs = fetch(source, "b", client_with(source, [bad, good]))
    assert len(jobs) == 1
    assert jobs[0].title in {"T2", "Tb"}


@pytest.mark.parametrize(
    ("source", "make", "good_id"),
    [("greenhouse", gh_item, 2), ("lever", lever_item, "b"), ("ashby", ashby_item, "b")],
)
@pytest.mark.parametrize("missing", [False, True], ids=["id-null", "id-missing"])
def test_fetch_skips_posting_with_null_or_missing_id(
    source: str, make: object, good_id: object, missing: bool
) -> None:
    bad = make("a" if source != "greenhouse" else 1)  # type: ignore[operator]
    if missing:
        del bad["id"]
    else:
        bad["id"] = None
    good = make(good_id)  # type: ignore[operator]
    jobs = fetch(source, "b", client_with(source, [bad, good]))
    assert len(jobs) == 1
    assert "None" not in jobs[0].id


def test_fetch_without_client_opens_and_closes_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    body = (FIXTURES / "lever.json").read_text(encoding="utf-8")
    real = httpx.Client
    made: list[httpx.Client] = []

    def factory() -> httpx.Client:
        c = real(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body)))
        made.append(c)
        return c

    monkeypatch.setattr(httpx, "Client", factory)
    assert len(fetch("lever", "widget")) == 3
    assert made[0].is_closed


# --- from_text ---


def test_from_text_defaults() -> None:
    text = "\n\n  Staff Engineer  \nPay $120k-$160k. Visa sponsorship available."
    j = from_text(text)
    assert j.source == "manual"
    assert j.title == "Staff Engineer"
    assert j.company == "（未填公司）"
    assert j.id == "manual:" + hashlib.sha1(text.encode()).hexdigest()[:12]
    assert (j.salary_min, j.salary_max) == (120000, 160000)
    assert j.sponsorship == "yes"
    assert j.description == text


def test_from_text_given_fields_and_long_first_line() -> None:
    j = from_text("x" * 200, url="https://e.com/j", company="Acme", title="Boss")
    assert (j.title, j.company, j.url, j.apply_url) == (
        "Boss",
        "Acme",
        "https://e.com/j",
        "https://e.com/j",
    )
    assert len(from_text("y" * 200).title) == 120


def test_from_text_blank_raises() -> None:
    with pytest.raises(ValueError):
        from_text("  \n ")


# --- is_california / is_us_remote ---


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("San Francisco, CA | Seattle, WA", True),
        ("Sunnyvale", True),
        ("south san francisco", True),
        ("Los Angeles", True),
        ("California, USA", True),
        ("Austin, TX or CA", True),
        ("Toronto, Canada", False),
        ("New York, NY", False),
        ("Chicago, IL", False),
        ("", False),
    ],
)
def test_is_california(location: str, expected: bool) -> None:
    assert is_california(job(location)) is expected


def test_is_california_canada_excludes_ca_abbreviation() -> None:
    assert is_california(job("Toronto, CA, Canada")) is False
    assert is_california(job("Vancouver, Canada, San Francisco")) is True


@pytest.mark.parametrize(
    ("location", "remote", "expected"),
    [
        ("Remote", False, True),
        ("Remote - US", False, True),
        ("Remote, United States", False, True),
        ("Remote (North America)", False, True),
        ("Remote - Canada or US", False, True),
        ("Remote - Germany", False, False),
        ("Remote, Canada", False, False),
        ("Berlin, Germany", True, False),
        ("New York", True, True),
        ("New York", False, False),
    ],
)
def test_is_us_remote(location: str, remote: bool, expected: bool) -> None:
    assert is_us_remote(job(location, remote)) is expected


# --- extract_salary ---


@pytest.mark.parametrize(
    ("text", "low", "high", "raw"),
    [
        ("Pay $207K – $285K • Equity", 207000, 285000, "$207K – $285K"),
        ("$150,000 - $200,000", 150000, 200000, "$150,000 - $200,000"),
        ("$150,000 to $200,000 USD", 150000, 200000, "$150,000 to $200,000"),
        ("$120k-$160k", 120000, 160000, "$120k-$160k"),
        ("$100,000 — $130,000", 100000, 130000, "$100,000 — $130,000"),
        ("$90K-$100K then $1 - $2", 90000, 100000, "$90K-$100K"),
        ("$1,500.50 - $2,000", 1500, 2000, "$1,500.50 - $2,000"),
    ],
)
def test_extract_salary_found(text: str, low: int, high: int, raw: str) -> None:
    assert extract_salary(text) == (low, high, raw)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "competitive pay",
        "$45 - $60 per hour",
        "$45 - $60/hr",
        "$45-$60 an hour",
        "$30 - $40 hourly",
    ],
)
def test_extract_salary_not_found(text: str) -> None:
    assert extract_salary(text) == (None, None, "")


# --- detect_sponsorship ---


@pytest.mark.parametrize(
    "phrase",
    [
        "unable to sponsor",
        "not able to sponsor",
        "cannot sponsor",
        "can't sponsor",
        "do not sponsor",
        "does not sponsor",
        "no visa sponsorship",
        "not offer visa sponsorship",
        "without sponsorship",
        "sponsorship is not available",
    ],
)
def test_detect_sponsorship_no(phrase: str) -> None:
    assert detect_sponsorship(f"Note: We are {phrase.upper()} now.") == "no"


@pytest.mark.parametrize(
    "phrase",
    [
        "visa sponsorship available",
        "we sponsor",
        "will sponsor",
        "do sponsor",
        "sponsorship is available",
        "offer visa sponsorship",
        "provide visa sponsorship",
    ],
)
def test_detect_sponsorship_yes(phrase: str) -> None:
    assert detect_sponsorship(f"Good news: {phrase.title()}.") == "yes"


def test_detect_sponsorship_no_wins_and_unknown() -> None:
    assert detect_sponsorship("We will sponsor some, but we cannot sponsor this role") == "no"
    assert detect_sponsorship("Great team") == "unknown"


# --- filter_jobs ---


def test_filter_jobs() -> None:
    ca = job("San Francisco, CA", id="ca", title="Backend Engineer")
    ny = job("New York, NY", id="ny", title="Backend Engineer")
    rem = job("Remote - US", True, id="rem", title="Designer")
    foreign = job("Remote - Germany", True, id="de", title="Designer")
    nosp = job("Oakland, CA", id="nosp", title="Designer", sponsorship="no")
    jobs = [ca, ny, rem, foreign, nosp]

    ids = lambda js: [j.id for j in js]  # noqa: E731
    assert ids(filter_jobs(jobs)) == ["ca", "rem", "nosp"]
    assert ids(filter_jobs(jobs, include_remote=False)) == ["ca", "nosp"]
    assert ids(filter_jobs(jobs, california=False)) == ["ca", "ny", "rem", "de", "nosp"]
    assert ids(filter_jobs(jobs, need_sponsorship=True)) == ["ca", "rem"]
    assert ids(filter_jobs(jobs, keyword="BACKEND")) == ["ca"]
