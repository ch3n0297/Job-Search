"""發現層：讀公開的新鮮人職缺清單，轉成只有職稱、地點、連結的職缺。"""

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ValidationError

from jobapply.models import Job

LIST_TIMEOUT = 90.0


class Listing(BaseModel):
    company: str
    title: str
    url: str  # 已正規化
    locations: list[str] = []
    posted_at: str = ""  # YYYY-MM-DD
    category: str = ""
    sponsorship: Literal["yes", "no", "unknown"] = "unknown"
    list_name: str


_SPONSORSHIP: dict[str, Literal["yes", "no"]] = {
    "Offers Sponsorship": "yes",
    "Does Not Offer Sponsorship": "no",
    "U.S. Citizenship is Required": "no",
}


def _is_tracking(param: str) -> bool:
    key = param.split("=", 1)[0].lower()
    return key.startswith("utm_") or key == "ref"


def canonical_url(url: str) -> str:
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url
    if not (parts.scheme and parts.netloc):
        return url
    kept = [p for p in parts.query.split("&") if p and not _is_tracking(p)]
    return urlunsplit(parts._replace(query="&".join(kept), fragment=""))


def _epoch_date(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return ""
    try:
        return datetime.fromtimestamp(value, UTC).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return ""


def _sponsorship(raw: Any) -> Literal["yes", "no", "unknown"]:
    if isinstance(raw, str):
        return _SPONSORSHIP.get(raw, "unknown")
    return "unknown"


def _simplify_listing(item: Any) -> Listing | None:
    if not isinstance(item, dict) or not item.get("active") or item.get("is_visible") is False:
        return None
    category = item.get("category")
    try:
        return Listing(
            company=item.get("company_name"),
            title=item.get("title"),
            url=canonical_url(item["url"]),
            locations=item.get("locations"),
            posted_at=_epoch_date(item.get("date_posted")),
            category=category if isinstance(category, str) else "",
            sponsorship=_sponsorship(item.get("sponsorship")),
            list_name="simplify-new-grad",
        )
    except (KeyError, AttributeError, ValidationError):
        return None


def parse_simplify(rows: Any) -> list[Listing]:
    if not isinstance(rows, list):
        return []
    found: dict[str, Listing] = {}
    for item in rows:
        parsed = _simplify_listing(item)
        if parsed is not None:
            found.setdefault(parsed.url, parsed)
    return list(found.values())


LISTS: list[tuple[str, str, Callable[[Any], list[Listing]]]] = [
    (
        "simplify-new-grad",
        "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions"
        "/dev/.github/scripts/listings.json",
        parse_simplify,
    ),
]


def to_job(listing: Listing) -> Job:
    digest = hashlib.sha1(listing.url.encode()).hexdigest()[:16]
    return Job(
        id=f"list-{digest}",
        source="list",
        company=listing.company,
        title=listing.title,
        location="; ".join(listing.locations),
        url=listing.url,
        apply_url=listing.url,
        description="",
        remote=any("remote" in place.lower() for place in listing.locations),
        sponsorship=listing.sponsorship,
        posted_at=listing.posted_at,
    )


def fetch_listings(client: httpx.Client) -> tuple[list[Listing], list[str]]:
    found: dict[str, Listing] = {}
    failures: list[str] = []
    for name, url, parse in LISTS:
        try:
            response = client.get(url, timeout=LIST_TIMEOUT)
            if response.status_code != 200:
                failures.append(f"{name}：HTTP {response.status_code}")
                continue
            listings = parse(response.json())
        except httpx.HTTPError as error:
            failures.append(f"{name}：{error}")
        except ValueError:
            failures.append(f"{name}：回應不是 JSON")
        else:
            for listing in listings:
                found.setdefault(listing.url, listing)
    return list(found.values()), failures


Lister = Callable[[], tuple[list[Listing], list[str]]]


def default_lister() -> tuple[list[Listing], list[str]]:
    with httpx.Client(timeout=LIST_TIMEOUT, follow_redirects=True) as client:
        return fetch_listings(client)
