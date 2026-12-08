"""事實守衛：改寫不能加進公版履歷沒有的數字或專有名詞。只做字串比對。"""

import re

from pydantic import BaseModel

_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9+#./%$'’-]*")
_VERB_SHAPE = re.compile(r"[A-Z][a-z]+")
_NUMBER_CORE = re.compile(r"\d+(?:\.\d+)?(?:[kmbx](?![A-Za-z]))?", re.IGNORECASE)
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
_FOLD = re.compile(r"(.+?)-?fold")
_DIGITS = re.compile(r"\d[\d.]*")
_SEPARATORS = re.compile(r"[-/]")
_SENTENCE_END = ".!?:;"

COMMON_WORDS = frozenset(
    re.findall(
        r"[a-z]+",
        """
    a an the and or but with using for to by on at as in of from into across while after before
    during through over under between within i we this that these those built developed led
    designed implemented created delivered improved reduced increased automated maintained managed
    coordinated established strengthened eliminated configured deployed integrated optimized
    launched migrated refactored tested wrote authored collaborated supported contributed drove
    owned shipped architected engineered analyzed evaluated researched presented mentored trained
    organized planned streamlined accelerated enabled ensured achieved applied adapted combined
    connected converted defined documented enhanced executed expanded facilitated focused
    generated handled identified introduced monitored operated performed prepared produced
    provided resolved reviewed scaled secured served simplified standardized translated updated
    upgraded utilized validated worked leading building developing designing implementing
    delivering improving reducing managing working successfully additionally also currently
    previously responsible experienced skilled proficient
    administered advised assembled assessed assisted audited balanced boosted briefed cleaned
    coached collected compiled completed composed conducted consolidated constructed consulted
    controlled cultivated customized debugged decreased demonstrated diagnosed directed discovered
    distributed drafted edited educated enforced enriched estimated extended fixed formulated
    founded gathered guided helped hired improved initiated inspected installed instituted
    instructed investigated iterated judged kept lectured maximized measured merged minimized
    modeled modernized negotiated oversaw partnered piloted prioritized processed programmed
    promoted prototyped published queried rebuilt recommended reconciled recorded recruited
    redesigned reengineered refined reorganized replaced reported restructured revamped revised
    rewrote scheduled scripted selected set settled shaped shared simulated sold solved sourced
    spearheaded staffed stabilized started structured studied summarized supervised surveyed
    sustained synthesized taught tracked transformed troubleshot tuned unified unlocked wired
    writing leading driving owning shipping creating analyzing testing supporting mentoring
    collaborating contributing maintaining automating configuring deploying integrating
    optimizing launching migrating refactoring evaluating researching presenting training
    organizing planning streamlining accelerating enabling ensuring achieving applying
    combining connecting converting documenting enhancing executing expanding facilitating
    generating handling identifying introducing monitoring operating performing preparing
    producing providing resolving reviewing scaling securing serving simplifying standardizing
    translating updating upgrading utilizing validating
    both each every other such their its our your his her they it he she you who which what
    where when how not no only so than then thus via per within without across along around
    including based toward towards despite until since because
    """,
    )
)

NUMBER_WORDS = frozenset(
    re.findall(
        r"[a-z]+",
        """
    zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen
    sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety
    hundred hundreds thousand thousands million millions billion billions dozen dozens half double
    doubled triple tripled quadruple quadrupled twice thrice halved halving doubling doubles
    tripling triples quadrupling
    """,
    )
)


class GuardResult(BaseModel):
    violations: list[str] = []  # 硬違規：這條修改不能接受
    warnings: list[str] = []  # 軟提醒：可以接受，但要讓使用者看到


def _strip_thousands(text: str) -> str:
    return _THOUSANDS.sub("", text)


def _spans(text: str) -> list[tuple[int, str]]:
    return [(m.start(), m.group().rstrip(".,'’")) for m in _TOKEN.finditer(text)]


def _positioned(text: str) -> list[tuple[str, bool]]:
    """回傳 (token 原樣, 是否在句首)。"""
    result = []
    for start, token in _spans(text):
        before = text[:start].rstrip()
        result.append((token, not result or before[-1] in _SENTENCE_END))
    return result


def tokens(text: str) -> list[str]:
    return [token for token, _ in _positioned(text)]


def _words(text: str) -> set[str]:
    return {token.lower() for token in tokens(text)}


def _fragments(text: str) -> list[tuple[int, str]]:
    """連續的非 ASCII 字母片段，回傳 (位置, 片段)。"""
    found: list[tuple[int, str]] = []
    for index, ch in enumerate(text):
        if ch.isalpha() and not ch.isascii():
            if found and found[-1][0] + len(found[-1][1]) == index:
                found[-1] = (found[-1][0], found[-1][1] + ch)
            else:
                found.append((index, ch))
    return found


def _number_cores(token: str) -> set[str]:
    return {core.lower() for core in _NUMBER_CORE.findall(token)}


def _base_cores(base_text: str) -> set[str]:
    cores = {c for t in tokens(base_text) for c in _number_cores(t)}
    return cores | {c.rstrip("kmbx") for c in cores}


def _plural_forms(token: str, key: str) -> list[str]:
    forms = []
    if token.endswith("s"):
        forms.append(key[:-1])
    if token.endswith("es"):
        forms.append(key[:-2])
    return [form for form in forms if len(form) >= 3]


def _is_known(token: str, words: set[str]) -> bool:
    key = token.lower()
    forms = [key, *_plural_forms(token, key)]
    for suffix in ("'s", "’s"):
        if key.endswith(suffix):
            forms.append(key[: -len(suffix)])
    if any(form in words for form in forms):
        return True
    if "-" in token or "/" in token:
        parts = [p for p in _SEPARATORS.split(token) if p]
        return all(
            _is_known(p, words) or (p.isascii() and p.isalpha() and p.islower()) for p in parts
        )
    return False


def _is_number_word(token: str, base: set[str]) -> bool:
    low = token.lower()
    fold = _FOLD.fullmatch(low)
    if fold and low not in base:
        prefix = fold.group(1)
        if prefix in NUMBER_WORDS or _DIGITS.fullmatch(prefix):
            return True
    parts = [p for p in _SEPARATORS.split(low) if p]
    return any(p in NUMBER_WORDS and not _is_known(p, base) for p in parts)


def _structure_violations(after: str) -> list[str]:
    found = []
    if after and after.splitlines() != [after]:
        found.append("改寫後的文字含換行，不能接受")
    if after.lstrip().startswith("#"):
        found.append("改寫後的文字以 # 開頭，不能接受")
    if any(ch.isdigit() and not ch.isascii() for ch in after):
        found.append("改寫後的文字含非 ASCII 數字（例如全形數字），不能接受")
    return found


def _token_violation(
    token: str, at_start: bool, base: set[str], base_cores: set[str]
) -> str | None:
    if _number_cores(token) - base_cores:
        return f"新增了公版履歷沒有的數字：{token}"
    if _is_number_word(token, base):
        return f"新增了公版履歷沒有的數量詞：{token}"
    if token == "I" or not any(c.isupper() for c in token) or _is_known(token, base):
        return None
    verb_shaped = bool(_VERB_SHAPE.fullmatch(token))
    if at_start and verb_shaped and token.lower() in COMMON_WORDS:
        return None
    message = f"新增了公版履歷沒有的專有名詞：{token}"
    if at_start and verb_shaped:
        message += "。如果它只是一般動詞，請拒絕這條修改"
    return message


def check(base_text: str, before: str, after: str, job_text: str = "") -> GuardResult:
    base_text = _strip_thousands(base_text)
    base = _words(base_text)
    base_cores = _base_cores(base_text)
    result = GuardResult(violations=_structure_violations(after))
    hard: set[str] = set()
    after_tokens = _positioned(_strip_thousands(after))

    for token, at_start in after_tokens:
        message = _token_violation(token, at_start, base, base_cores)
        if message and token.lower() not in hard:
            hard.add(token.lower())
            result.violations.append(message)

    for _, fragment in _fragments(after):
        if fragment not in base_text and fragment not in hard:
            hard.add(fragment)
            result.violations.append(f"新增了公版履歷沒有的非 ASCII 字母：{fragment}")

    if job_text:
        result.warnings = _keyword_warnings([t for t, _ in after_tokens], before, job_text, base)

    if len(after) > len(before) * 1.6 + 40:
        result.violations.append(f"改寫後長度（{len(after)}）超出原文（{len(before)}）太多")
    return result


def _split_words(text: str) -> set[str]:
    """詞集；用 -、/ 連起來的詞也拆成各段。"""
    words = _words(text)
    return words | {p for w in words for p in _SEPARATORS.split(w) if p}


def _keyword_warnings(
    after_tokens: list[str], before: str, job_text: str, base: set[str]
) -> list[str]:
    earlier = _split_words(before)
    job = _split_words(job_text)
    seen: set[str] = set()
    warnings = []
    for token in after_tokens:
        for candidate in [token, *(p for p in _SEPARATORS.split(token) if p and p != token)]:
            key = candidate.lower()
            if (
                len(key) >= 4
                and key not in seen
                and key in job
                and key not in earlier
                and not _is_known(candidate, base)
            ):
                seen.add(key)
                warnings.append(f"新增了職缺裡的關鍵字，公版履歷沒有：{candidate}")
    return warnings


def new_words(base_text: str, after: str) -> list[str]:
    """after 裡所有公版沒有的詞（不套白名單），照出現順序、去重複、保留大小寫。"""
    base_text = _strip_thousands(base_text)
    after = _strip_thousands(after)
    base = _words(base_text)
    base_cores = _base_cores(base_text)
    found: list[tuple[int, str]] = []
    for start, token in _spans(after):
        cores = _number_cores(token)
        if (cores - base_cores) if cores else (token.lower() not in base):
            found.append((start, token))
    found.extend((start, frag) for start, frag in _fragments(after) if frag not in base_text)
    result: list[str] = []
    seen: set[str] = set()
    for _, word in sorted(found):
        if word.lower() not in seen:
            seen.add(word.lower())
            result.append(word)
    return result
