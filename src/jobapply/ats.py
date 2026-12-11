"""從職缺連結辨認徵才系統，並取出之後向該系統要資料所需的代號。"""

import re
from urllib.parse import parse_qs, unquote, urlsplit

from pydantic import BaseModel


class AtsRef(BaseModel):
    system: str  # 認不出來是 "unknown"
    host: str = ""  # 小寫主機名
    board: str = ""  # 公司代號（Workday 是 tenant）
    site: str = ""  # Workday 的 site、Oracle 的 siteNumber
    job_id: str = ""


_GREENHOUSE_HOSTS = {
    "boards.greenhouse.io",
    "job-boards.greenhouse.io",
    "boards.eu.greenhouse.io",
    "job-boards.eu.greenhouse.io",
}
_LEVER_HOSTS = {"jobs.lever.co", "jobs.eu.lever.co"}
_ASHBY_HOSTS = {"jobs.ashbyhq.com"}
_WORKDAY_JOBS_HOST = re.compile(r"^([^.]+)\.wd\d+\.myworkdayjobs\.com$")
_WORKDAY_SITE_HOST = re.compile(r"^wd\d+\.myworkdaysite\.com$")
_LOCALE = re.compile(r"^[a-z]{2}-[a-z]{2}$", re.IGNORECASE)
_ORACLE_PATH = re.compile(r"/sites/([^/]+)(?:/job/([^/]+))?")

# 只認主機：主機名含其中一個字串就回對應的系統
_HOST_ONLY = (
    ("icims", ("icims.com",)),
    ("smartrecruiters", ("smartrecruiters.com",)),
    ("jobvite", ("jobvite.com",)),
    ("workable", ("workable.com",)),
    ("taleo", ("taleo.net",)),
    ("successfactors", ("successfactors", "jobs.sap.com")),
    ("eightfold", ("eightfold.ai",)),
    ("bamboohr", ("bamboohr.com",)),
    ("rippling", ("rippling.com",)),
    ("ukg", ("ultipro.com", "ukg.com")),
    ("jazzhr", ("applytojob.com",)),
    ("pinpoint", ("pinpointhq.com",)),
    ("avature", ("avature.net",)),
    ("paylocity", ("paylocity.com",)),
    ("breezy", ("breezy.hr",)),
    ("teamtailor", ("teamtailor.com",)),
)


def _at(segs: list[str], i: int) -> str:
    return segs[i] if len(segs) > i else ""


def _greenhouse(host: str, segs: list[str], query: dict[str, list[str]]) -> AtsRef:
    if segs[:2] == ["embed", "job_app"]:
        board = _at(query.get("for", []), 0)
        job_id = _at(query.get("token", []), 0)
    else:
        board = _at(segs, 0)
        job_id = _at(segs, 2) if _at(segs, 1) == "jobs" else ""
    return AtsRef(system="greenhouse", host=host, board=board, job_id=job_id)


def _workday(host: str, segs: list[str]) -> AtsRef:
    if segs and _LOCALE.match(segs[0]):
        segs = segs[1:]
    if _WORKDAY_SITE_HOST.match(host):
        tenant = _at(segs, 1) if _at(segs, 0) == "recruiting" else ""
        rest = segs[2:]
    else:
        tenant = host.split(".")[0]
        rest = segs
    job_id = rest[-1].rsplit("_", 1)[-1] if _at(rest, 1) == "job" and len(rest) > 2 else ""
    return AtsRef(system="workday", host=host, board=tenant, site=_at(rest, 0), job_id=job_id)


def _oracle(host: str, path: str) -> AtsRef:
    m = _ORACLE_PATH.search(path)
    site, job_id = (m.group(1), m.group(2) or "") if m else ("", "")
    return AtsRef(system="oracle", host=host, site=site, job_id=job_id)


def classify(url: str) -> AtsRef:
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return AtsRef(system="unknown", host="")
    segs = [s for s in parts.path.split("/") if s]
    query = parse_qs(parts.query)

    if host in _GREENHOUSE_HOSTS:
        return _greenhouse(host, segs, query)
    if host in _LEVER_HOSTS:
        return AtsRef(system="lever", host=host, board=_at(segs, 0), job_id=_at(segs, 1))
    if host in _ASHBY_HOSTS:
        return AtsRef(system="ashby", host=host, board=unquote(_at(segs, 0)), job_id=_at(segs, 1))
    if _WORKDAY_JOBS_HOST.match(host) or _WORKDAY_SITE_HOST.match(host):
        return _workday(host, segs)
    if host.endswith("oraclecloud.com"):
        return _oracle(host, parts.path)
    if "gh_jid" in query:
        return AtsRef(system="greenhouse", host=host, job_id=query["gh_jid"][0])
    for system, needles in _HOST_ONLY:
        if any(n in host for n in needles):
            return AtsRef(system=system, host=host)
    return AtsRef(system="unknown", host=host)
