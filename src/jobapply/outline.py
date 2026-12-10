"""履歷輪廓：請模型從履歷文字抽出基本資料與輪廓，原文找不到的值一律丟掉。

存進基本資料的永遠是原文裡的那一段，不是模型寫的字串：程式先從原文找候選，
模型的值只用來選候選（或在原文裡定位那一段）。
"""

import re
import unicodedata
from collections.abc import Callable
from functools import partial
from itertools import pairwise
from typing import Literal

from pydantic import BaseModel, ConfigDict

from jobapply.fill import Profile
from jobapply.llm import LLM
from jobapply.models import Extracted, ResumeOutline

SYSTEM = """\
You read the text of a resume and extract the person's contact details and a short outline.

Contact details (first_name, last_name, email, phone, linkedin, github, website, location):
- Copy them exactly as they appear in the resume text. Never guess, complete or invent one.
- github: a resume often shows only the GitHub username, with no URL and no label, next to the
  email and phone in the contact line. Return that username exactly as written; do not turn it
  into a URL.
- If a detail is not in the resume, return an empty string for it.
- Use the candidate's own details, not those of references or other people.

Outline:
- titles: job titles the person has held, as written in the resume.
- seniority: one of intern, junior, mid, senior, lead, unknown.
- years: years of professional experience, or null if you cannot tell.
- skills: tools, languages and technologies, as written in the resume.
- domains: industries or problem areas the person has worked in.
- target_roles: 5 to 10 roles this resume is a good fit for. Include adjacent roles, for example
  roles whose title is not "engineer" but whose work needs someone who can use AI tools or
  understands models.
- summary: two or three sentences describing the person.
"""

_LIMIT = 200
_SUMMARY_LIMIT = 600
_MAX_ITEMS = 30
_MAX_YEARS = 60
_SHOWN = 60  # 頁面上列出被丟掉的值時，最多顯示幾個字
_PHONE_DIGITS = range(7, 16)  # 電話候選的數字位數：7 到 15
_COUNTRY_CODE_DIGITS = range(1, 4)  # 模型補的國碼：1 到 3 位

# 信箱與網址的候選由「切段、剝外層、整段完全符合」產生；電話的候選是整串電話字元。
# 候選都是原文裡連續的一段；模型的值只用來「選」候選，存下來的永遠是候選。
_EMAIL = re.compile(
    r"[A-Za-z0-9._%+'\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.(?:[a-z]{2,}|[A-Z]{2,})"
)
_PHONE_RUN = re.compile(r"[0-9().+\-\t ]+(?:\n[0-9().+\-\t ]+)*")
_PHONE_CHARS = re.compile(r"[0-9\s().+\-]+")
_YEAR = re.compile(r"(?:19|20)[0-9]{2}")
_URL = re.compile(
    r"(?:https?://)?(?:[A-Za-z0-9\-]+\.)+[A-Za-z]{2,}(?::[0-9]+)?(?:/\S*)?", re.IGNORECASE
)
_HANDLE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")  # GitHub 帳號的格式
_GITHUB_PREFIX = re.compile(r"(?:https?://)?(?:www\.)?github\.com/", re.IGNORECASE)
_GITHUB = "https://github.com/"
_LABEL = re.compile(r"[A-Za-z-]+:(?!//)")  # mailto:、E-mail:、GitHub:；https:// 不是標籤
_END_PUNCT = ".,;:!?"
_OUTER = (
    ("(", ")"),
    ("[", "]"),
    ("{", "}"),
    ("<", ">"),
    ('"', '"'),
    ("'", "'"),
    ("`", "`"),
    ("**", "**"),
    ("__", "__"),
)
_PHONE_SIDE = ":,;|"  # 電話直接貼著的字元，除了行首行尾、空白、中日韓文字之外只准這些


class ResumeFacts(BaseModel):
    """給模型的 schema。"""

    model_config = ConfigDict(extra="forbid")

    first_name: str
    last_name: str
    email: str
    phone: str
    linkedin: str
    github: str
    website: str
    location: str
    titles: list[str]
    seniority: Literal["intern", "junior", "mid", "senior", "lead", "unknown"]
    years: int | None
    skills: list[str]
    domains: list[str]
    target_roles: list[str]
    summary: str


Pick = Callable[[str], str | None]  # 模型的值 -> 原文裡的那一段；找不到是 None

_DASHES = dict.fromkeys([0x2010, *range(0x2012, 0x2016), 0x2212], "-")  # 各種破折號 -> -
_QUOTES = dict.fromkeys([0x2018, 0x2019], "'")  # 彎的單引號 -> '
_CJK_NAMES = ("CJK", "HIRAGANA", "KATAKANA", "HANGUL", "BOPOMOFO")


def _nfkc(text: str) -> str:
    """NFKC、破折號與彎單引號統一；原文與模型的值都先走這一步再比對。"""
    text = unicodedata.normalize("NFKC", text).replace("\r", "")
    return text.translate(_DASHES | _QUOTES)


def _flat(text: str) -> str:
    """正規化之後，空白（含換行）壓成一格、去頭尾空白。"""
    return " ".join(_nfkc(text).split())


def _word_char(char: str) -> bool:
    """字母或數字，但中日韓文字不算：它們本來就不用空白分詞。"""
    return char.isalnum() and not unicodedata.name(char, "").startswith(_CJK_NAMES)


def _cjk_like(char: str) -> bool:
    """中日韓文字，加上中日韓標點（U+3000 到 U+303F）。"""
    return unicodedata.name(char, "").startswith(_CJK_NAMES) or "　" <= char <= "〿"


def _peel(segment: str) -> str:
    """剝外層，重複到不能再剝：結尾的句尾標點、成對的外包符號、開頭的「標籤:」。"""
    while True:
        peeled = segment.rstrip(_END_PUNCT)
        for opener, closer in _OUTER:
            if (
                len(peeled) > len(opener) + len(closer)
                and peeled.startswith(opener)
                and peeled.endswith(closer)
            ):
                peeled = peeled[len(opener) : -len(closer)]
                break
        if (label := _LABEL.match(peeled)) and label.end() < len(peeled):
            peeled = peeled[label.end() :]
        if peeled == segment:
            return peeled
        segment = peeled


def _segments(raw: str) -> list[str]:
    """先正規化，再以空白與中日韓文字切段，每段剝掉外層。

    貼在中日韓文字後面的句尾標點（全形標點正規化後的樣子）跟著中日韓文字一起當分隔。
    """
    text = _nfkc(raw)
    cut = "".join(
        " "
        if char.isspace()
        or _cjk_like(char)
        or (char in _END_PUNCT and index and _cjk_like(text[index - 1]))
        else char
        for index, char in enumerate(text)
    )
    return [_peel(segment) for segment in cut.split()]


def _digits(text: str) -> str:
    return re.sub(r"[^0-9]", "", text)


def _is_phone(candidate: str) -> bool:
    groups = re.findall(r"[0-9]+", candidate)
    years = [_YEAR.fullmatch(group) is not None for group in groups]
    return len(_digits(candidate)) in _PHONE_DIGITS and not any(a and b for a, b in pairwise(years))


def _phone_side_ok(char: str) -> bool:
    return not char or char.isspace() or _cjk_like(char) or char in _PHONE_SIDE


def _wrapped(text: str, start: int, end: int) -> bool:
    """成對的外包符號包著，而且外包符號的外側也合規。"""
    return any(
        text[max(0, start - len(opener)) : start] == opener
        and text.startswith(closer, end)
        and _phone_side_ok(text[start - len(opener) - 1] if start > len(opener) else "")
        and _phone_side_ok(text[end + len(closer) : end + len(closer) + 1])
        for opener, closer in _OUTER
    )


def _inside_address(text: str, start: int, end: int) -> bool:
    """數字串所在的空白分段（以空白切）含 @ 或 /，就是信箱或網址的一部分。"""
    left = max(text.rfind(" ", 0, start), text.rfind("\n", 0, start), text.rfind("\t", 0, start))
    right = min((i for i in (text.find(c, end) for c in " \n\t") if i >= 0), default=len(text))
    return any(char in text[left + 1 : right] for char in "@/")


def _phone_part(text: str, start: int, end: int) -> str | None:
    """text[start:end] 是一串電話字元；去掉頭尾空白與頭尾的 .，直接貼著的字元合規才是候選。"""
    run = text[start:end]
    start += len(run) - len(run.lstrip(" \t"))
    end -= len(run) - len(run.rstrip(" \t"))
    body = text[start:end].strip(". \t")
    before = text[start - 1] if start else ""
    after = text[end] if end < len(text) else ""
    # Tel.+1 415 ...：開頭的 . 是標籤的句點（緊接在行首或空白之後的一串字母），後面接著國碼的 +
    dotted = (
        text[start : start + 1] == "."
        and body.startswith("+")
        and re.search(r"(?:^|\s)[A-Za-z]+$", text[:start]) is not None
    )
    sides_ok = (_phone_side_ok(before) or dotted) and _phone_side_ok(after)
    if _inside_address(text, start, end) or not (sides_ok or _wrapped(text, start, end)):
        return None
    candidate = _flat(body)
    return candidate if _is_phone(candidate) else None


def _phone_candidates(text: str) -> list[str]:
    """一行裡最長的一串電話字元；被一個換行切開的算同一支，整串不合格才各自把每一行當候選。"""
    found: list[str] = []
    for match in _PHONE_RUN.finditer(text):
        if whole := _phone_part(text, *match.span()):
            found.append(whole)
            continue
        offset = match.start()
        lines = (
            (offset + line.start(), offset + line.end())
            for line in re.finditer(r"[^\n]+", match.group())
        )
        found += [part for span in lines if (part := _phone_part(text, *span))]
    return list(dict.fromkeys(found))


def _url_key(url: str) -> str:
    """去掉開頭的 http(s)://、開頭的 www.、結尾的 /；網域不分大小寫，路徑分。"""
    url = re.sub(r"^https?://", "", url, flags=re.IGNORECASE)
    url = re.sub(r"^www\.", "", url, flags=re.IGNORECASE).rstrip("/")
    domain, slash, path = url.partition("/")
    return domain.lower() + slash + path


def _site(key: str) -> str:
    host = key.partition("/")[0].partition(":")[0]
    for site in ("linkedin", "github"):
        if host == f"{site}.com" or host.endswith(f".{site}.com"):
            return site
    return "website"


class _Resume:
    """履歷原文，和從裡面找出來的候選。"""

    def __init__(self, raw: str) -> None:
        text = _nfkc(raw)
        self.flat = _flat(text)
        segments = _segments(raw)
        self.emails = list(dict.fromkeys(seg for seg in segments if _EMAIL.fullmatch(seg)))
        self.phones = _phone_candidates(text)
        self.urls = list(dict.fromkeys(seg for seg in segments if _URL.fullmatch(seg)))
        bare = (seg.removeprefix("@") for seg in segments)
        self.handles = list(
            dict.fromkeys(
                seg for seg in bare if _HANDLE.fullmatch(seg) and re.search(r"[A-Za-z]", seg)
            )
        )

    def email(self, value: str) -> str | None:
        wanted = _flat(value).lower()
        return next((email for email in self.emails if email.lower() == wanted), None)

    def phone(self, value: str) -> str | None:
        value = _flat(value)
        if not _PHONE_CHARS.fullmatch(value):  # 夾帶別的字：不選任何候選
            return None
        digits = _digits(value)
        for candidate in self.phones:
            own = _digits(candidate)
            extra = len(digits) - len(own)
            if digits == own or (
                value.startswith("+") and digits.endswith(own) and extra in _COUNTRY_CODE_DIGITS
            ):
                return candidate
        return None

    def url(self, site: str, value: str) -> str | None:
        wanted = _url_key(_flat(value))
        for candidate in self.urls:
            key = _url_key(candidate)
            if key == wanted and _site(key) == site:
                return candidate
        return None

    def handle(self, value: str) -> str | None:
        """模型的值去掉開頭的 @（或 github.com/ 前綴與結尾的 /）後，選相等的帳號候選。"""
        wanted = _flat(value)
        if wanted.startswith("@"):
            wanted = wanted[1:]
        elif prefix := _GITHUB_PREFIX.match(wanted):
            wanted = wanted[prefix.end() :].removesuffix("/")
        return next((own for own in self.handles if own.lower() == wanted.lower()), None)

    def span(self, value: str) -> str | None:
        """value 在原文裡連續出現的那一段（不分大小寫）。

        字母數字（中日韓文字除外）黏著字母數字，才算黏著別的字。
        """
        wanted = _flat(value)
        if not wanted:
            return None
        for match in re.finditer(f"(?=({re.escape(wanted)}))", self.flat, re.IGNORECASE):
            start, end = match.span(1)
            before = self.flat[start - 1] if start else ""
            after = self.flat[end] if end < len(self.flat) else ""
            if (_word_char(wanted[0]) and _word_char(before)) or (
                _word_char(wanted[-1]) and _word_char(after)
            ):
                continue
            return self.flat[start:end]
        return None


class _Filter:
    """把模型給的值整理乾淨；過長或對不上原文的丟掉並記下來，留下的是原文那一段。"""

    def __init__(self) -> None:
        self.dropped: list[str] = []
        self.completed: list[str] = []

    def github(self, source: _Resume) -> Pick:
        """網址候選優先；沒有才用帳號候選補成網址，並記下補了什麼。"""

        def pick(value: str) -> str | None:
            if url := source.url("github", value):
                return url
            if handle := source.handle(value):
                self.completed.append(f"github：{handle} → {_GITHUB}{handle}")
                return _GITHUB + handle
            return None

        return pick

    def value(self, field: str, raw: str, pick: Pick | None = None, limit: int = _LIMIT) -> str:
        value = raw.strip()
        if not value:
            return ""
        picked = None if len(value) > limit else (pick(value) if pick else value)
        if picked is None:
            self.dropped.append(f"{field}：{value[:_SHOWN]}")
            return ""
        return picked

    def items(self, field: str, raws: list[str], pick: Pick | None = None) -> list[str]:
        kept = [value for raw in raws if (value := self.value(field, raw, pick))]
        return kept[:_MAX_ITEMS]


def extract(resume_text: str, llm: LLM) -> Extracted:
    facts = llm.complete(SYSTEM, resume_text, ResumeFacts)
    source = _Resume(resume_text)
    keep = _Filter()
    picks: dict[str, Pick] = {
        "first_name": source.span,
        "last_name": source.span,
        "email": source.email,
        "phone": source.phone,
        "linkedin": partial(source.url, "linkedin"),
        "github": keep.github(source),
        "website": partial(source.url, "website"),
        "location": source.span,
    }
    profile = Profile(
        **{name: keep.value(name, getattr(facts, name), pick) for name, pick in picks.items()}
    )
    outline = ResumeOutline(
        titles=keep.items("titles", facts.titles, source.span),
        seniority=facts.seniority,
        years=facts.years if facts.years is not None and 0 <= facts.years <= _MAX_YEARS else None,
        skills=keep.items("skills", facts.skills, source.span),
        domains=keep.items("domains", facts.domains),
        target_roles=keep.items("target_roles", facts.target_roles),
        summary=keep.value("summary", facts.summary, limit=_SUMMARY_LIMIT),
    )
    return Extracted(
        profile=profile, outline=outline, dropped=keep.dropped, completed=keep.completed
    )


def merge_profile(saved: Profile, found: Profile) -> Profile:
    """已存、不是空的欄位保留；空的欄位才用抽到的。"""
    return Profile(
        **{name: getattr(saved, name) or getattr(found, name) for name in Profile.model_fields}
    )
