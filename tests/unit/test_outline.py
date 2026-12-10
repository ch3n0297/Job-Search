import unicodedata

import pytest
from pydantic import ValidationError

from jobapply.fill import Profile
from jobapply.llm import FakeLLM, LLMError
from jobapply.models import Extracted
from jobapply.outline import ResumeFacts, extract, merge_profile

TEXT = """Jane Doe
Software Engineer
San Francisco,
CA
jane@example.com | (415) 555-0100
linkedin.com/in/jane | github.com/janedoe | https://www.jane.dev/
Skills: Python, React, JavaScript, C++
Reference: Bob Smith, bob@other.com
"""


def facts(**overrides: object) -> ResumeFacts:
    fields: dict[str, object] = {
        "first_name": "",
        "last_name": "",
        "email": "",
        "phone": "",
        "linkedin": "",
        "github": "",
        "website": "",
        "location": "",
        "titles": [],
        "seniority": "unknown",
        "years": None,
        "skills": [],
        "domains": [],
        "target_roles": [],
        "summary": "",
    }
    fields.update(overrides)
    return ResumeFacts.model_validate(fields)


def run(text: str = TEXT, **overrides: object) -> Extracted:
    llm = FakeLLM({ResumeFacts: lambda system, user: facts(**overrides)})
    return extract(text, llm)


def test_everything_that_is_in_the_resume_is_kept() -> None:
    result = run(
        first_name="Jane",
        last_name="Doe",
        email="jane@example.com",
        phone="(415) 555-0100",
        linkedin="linkedin.com/in/jane",
        github="github.com/janedoe",
        website="https://www.jane.dev/",
        location="San Francisco, CA",
        titles=["Software Engineer"],
        seniority="senior",
        years=7,
        skills=["Python", "React"],
        domains=["Fintech"],
        target_roles=["Backend Engineer", "AI Solutions Engineer"],
        summary="Engineer who ships.",
    )

    assert result.profile == Profile(
        first_name="Jane",
        last_name="Doe",
        email="jane@example.com",
        phone="(415) 555-0100",
        linkedin="linkedin.com/in/jane",
        github="github.com/janedoe",
        website="https://www.jane.dev/",
        location="San Francisco, CA",
    )
    assert result.outline.titles == ["Software Engineer"]
    assert (result.outline.seniority, result.outline.years) == ("senior", 7)
    assert result.outline.skills == ["Python", "React"]
    assert result.outline.domains == ["Fintech"]
    assert result.outline.target_roles == ["Backend Engineer", "AI Solutions Engineer"]
    assert result.outline.summary == "Engineer who ships."
    assert result.dropped == []


def test_model_gets_the_resume_text_and_its_schema() -> None:
    llm = FakeLLM({ResumeFacts: lambda system, user: facts()})

    extract(TEXT, llm)

    system, user, schema = llm.calls[0]
    assert (user, schema) == (TEXT, ResumeFacts)
    assert "empty string" in system
    assert "target_roles" in system


def test_prompt_says_a_bare_github_username_is_returned_as_written() -> None:
    llm = FakeLLM({ResumeFacts: lambda system, user: facts()})

    extract(TEXT, llm)

    system = " ".join(llm.calls[0][0].split())  # 提示詞斷行的位置不是行為
    assert "username" in system
    assert "do not turn it into a URL" in system


def test_model_failure_is_not_swallowed_here() -> None:
    with pytest.raises(LLMError):
        extract(TEXT, FakeLLM())


def test_schema_for_the_model_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        ResumeFacts.model_validate({**facts().model_dump(), "extra": 1})


# 1：信箱


def test_email_missing_from_resume_is_cleared_and_reported() -> None:
    result = run(email="made.up@nowhere.com")

    assert result.profile.email == ""
    assert result.dropped == ["email：made.up@nowhere.com"]


def test_email_in_other_case_is_stored_as_the_resume_wrote_it() -> None:
    # 存的是原文那一段，不是模型寫的大小寫
    assert run("Jane@Example.COM", email="jane@example.com").profile.email == "Jane@Example.COM"
    assert run(email="JANE@EXAMPLE.COM").profile.email == "jane@example.com"


@pytest.mark.parametrize("email", ["ane@example.com", "jane@example.co", "jane@example.com.au"])
def test_email_that_is_only_part_of_a_longer_address_is_cleared(email: str) -> None:
    assert run(email=email).profile.email == ""


def test_email_of_a_reference_in_the_resume_is_kept_known_gap() -> None:
    # 規則擋不住：別人的信箱確實在原文裡。這裡記錄現況，不是想要的行為。
    assert run(email="bob@other.com").profile.email == "bob@other.com"


# 2：電話


def test_phone_with_country_code_matches_resume_without_it() -> None:
    # 存的是原文那一段；模型補的國碼不會被存
    assert run(phone="+1 415-555-0100").profile.phone == "(415) 555-0100"


def test_phone_not_in_resume_is_cleared() -> None:
    result = run(phone="+1 650 555 0199")

    assert result.profile.phone == ""
    assert result.dropped == ["phone：+1 650 555 0199"]


def test_short_phone_is_cleared_even_when_its_digits_appear() -> None:
    # 原文有「555」這段數字，但少於 7 位，不是候選
    assert run("Jane Doe\nExt 555\n", phone="555").profile.phone == ""
    assert run("Jane Doe\nExt 123456\n", phone="123456").profile.phone == ""
    assert run("Jane Doe\n1234567890123456\n", phone="1234567890123456").profile.phone == ""


def test_phone_split_across_lines_in_resume_is_kept() -> None:
    text = "Jane Doe\nPhone: 415 555\n0100\n"

    assert run(text, phone="415-555-0100").profile.phone == "415 555 0100"


def test_phone_then_a_year_on_the_next_line_is_one_whole_candidate() -> None:
    # 第 7 次派工第 3 點：整串（連年份）已經是合格候選，就不再逐行。
    # 舊期望是存 (415) 555-0100；這是卡上第 3 點與「仍選得到電話」互相矛盾的地方，
    # 這裡照第 3 點（寧可清空），模型給整串的數字時仍選得到。
    text = "Jane Doe\n(415) 555-0100\n2018\n"

    assert run(text, phone="415-555-0100").profile.phone == ""
    assert run(text, phone="415-555-0100-2018").profile.phone == "(415) 555-0100 2018"


def test_a_year_range_is_not_a_phone_even_when_the_model_says_so() -> None:
    text = "Jane Doe\nAcme Corp 2015-2019\n"

    assert run(text, phone="2015-2019").profile.phone == ""
    assert run(text, phone="20152019").profile.phone == ""


# 3：網址


def test_url_matches_after_dropping_scheme_www_and_trailing_slash() -> None:
    result = run(linkedin="https://www.linkedin.com/in/jane/", website="jane.dev")

    assert result.profile.linkedin == "linkedin.com/in/jane"
    assert result.profile.website == "https://www.jane.dev/"


def test_url_the_model_gave_a_scheme_the_resume_lacks_is_stored_as_the_resume_has_it() -> None:
    assert run(github="https://github.com/janedoe").profile.github == "github.com/janedoe"


def test_url_not_in_resume_is_cleared() -> None:
    result = run(linkedin="linkedin.com/in/someone-else")

    assert result.profile.linkedin == ""
    assert result.dropped == ["linkedin：linkedin.com/in/someone-else"]


@pytest.mark.parametrize("url", ["linkedin.com/in/jan", "inkedin.com/in/jane"])
def test_url_that_is_only_part_of_a_longer_one_is_cleared(url: str) -> None:
    assert run(linkedin=url).profile.linkedin == ""


# 4：姓名


def test_name_not_in_resume_is_cleared() -> None:
    result = run(first_name="Jane", last_name="Zhang")

    assert (result.profile.first_name, result.profile.last_name) == ("Jane", "")
    assert result.dropped == ["last_name：Zhang"]


def test_every_word_of_a_name_must_be_in_resume() -> None:
    assert run(first_name="Jane Marie").profile.first_name == ""


# 5：所在地


def test_location_not_in_resume_is_cleared() -> None:
    result = run(location="Berlin")

    assert result.profile.location == ""
    assert result.dropped == ["location：Berlin"]


def test_location_broken_over_lines_in_resume_is_kept() -> None:
    assert run(location="San Francisco, CA").profile.location == "San Francisco, CA"


# 6：職稱與技能


def test_skills_missing_from_resume_are_dropped_and_the_rest_kept() -> None:
    result = run(skills=["Python", "Rust", "React"])

    assert result.outline.skills == ["Python", "React"]
    assert result.dropped == ["skills：Rust"]


def test_skill_that_is_only_a_prefix_of_a_resume_word_is_dropped() -> None:
    # 原文只有 JavaScript，沒有 Java
    result = run(skills=["Java", "JavaScript", "C++"])

    assert result.outline.skills == ["JavaScript", "C++"]


def test_titles_missing_from_resume_are_dropped_and_the_rest_kept() -> None:
    result = run(titles=["Software Engineer", "CTO"])

    assert result.outline.titles == ["Software Engineer"]
    assert result.dropped == ["titles：CTO"]


def test_inferred_fields_are_not_checked_against_the_resume() -> None:
    result = run(domains=["Fintech"], target_roles=["Data Analyst"], summary="Loves data.")

    assert result.outline.domains == ["Fintech"]
    assert result.outline.target_roles == ["Data Analyst"]
    assert result.outline.summary == "Loves data."
    assert result.dropped == []


@pytest.mark.parametrize(
    ("given", "kept"), [(0, 0), (60, 60), (61, None), (-1, None), (2024, None)]
)
def test_years_outside_0_to_60_become_none_and_the_rest_is_kept(
    given: int, kept: int | None
) -> None:
    result = run(years=given, skills=["Python"])

    assert result.outline.years == kept
    assert result.outline.skills == ["Python"]


# 7：合併


def test_merge_keeps_saved_values_and_fills_the_empty_ones() -> None:
    saved = Profile(email="me@a.com")
    found = Profile(email="x@b.com", phone="555-0100")

    merged = merge_profile(saved, found)

    assert merged.email == "me@a.com"
    assert merged.phone == "555-0100"


def test_merge_with_nothing_saved_takes_what_was_found() -> None:
    found = Profile(first_name="Jane", email="jane@example.com")

    assert merge_profile(Profile(), found) == found


# 9：長度與數量上限


def test_text_is_trimmed_and_empty_values_are_not_reported() -> None:
    result = run(email="  jane@example.com  ", skills=["  Python ", "  "])

    assert result.profile.email == "jane@example.com"
    assert result.outline.skills == ["Python"]
    assert result.dropped == []


def test_value_over_200_characters_is_dropped_even_if_the_resume_has_it() -> None:
    city = "Mountain View " * 20
    text = f"Jane Doe\n{city}\n"

    result = run(text, location=city)

    assert result.profile.location == ""
    assert result.dropped == [f"location：{city.strip()[:60]}"]


def test_value_of_exactly_200_characters_is_kept() -> None:
    city = "m" * 200

    assert run(f"Jane\n{city}\n", location=city).profile.location == city


def test_summary_may_be_600_characters_but_not_601() -> None:
    assert run(summary="x" * 600).outline.summary == "x" * 600
    over = run(summary="x" * 601)
    assert over.outline.summary == ""
    assert over.dropped == [f"summary：{'x' * 60}"]


def test_list_items_over_200_characters_are_dropped() -> None:
    assert run(domains=["d" * 201, "ok"]).outline.domains == ["ok"]


def test_lists_are_cut_to_30_items() -> None:
    names = [f"skill{n:02d}" for n in range(40)]
    text = "Jane Doe\n" + " ".join(names)

    assert run(text, skills=names).outline.skills == names[:30]
    assert run(domains=names).outline.domains == names[:30]


# 第 3 次派工：存的是原文那一段。樣本表一：原文沒有的值，一律清空

NOT_IN_RESUME = [
    pytest.param("(415) 555-0100", "phone", "+44 555 0100", id="phone-other-country"),
    pytest.param("(415) 555-0100", "phone", "+999 555-0100", id="phone-invented-country-code"),
    pytest.param(
        "Acme Corp 2015-2019 / Beta Inc 2019-2023",
        "phone",
        "(201) 520-1920",
        id="phone-built-from-year-ranges",
    ),
    pytest.param(
        "San Francisco, CA 94105\n2018 - 2022",
        "phone",
        "941-052-0182",
        id="phone-built-from-zip-and-years",
    ),
    pytest.param(
        "(415) 555-0100",
        "phone",
        "(415) 555-0100 or text evil@attacker.com",
        id="phone-with-smuggled-text",
    ),
    pytest.param(
        "linkedin.com/in/jane", "linkedin", "linkedin.www.com/in/jane", id="linkedin-fake-host"
    ),
    pytest.param("bit.ly/janeCV", "website", "bit.ly/JANECV", id="website-path-case-differs"),
    pytest.param(
        "Jane Doe\nStudied at Marie Curie Institute",
        "first_name",
        "Jane Marie",
        id="first-name-words-from-two-places",
    ),
    pytest.param("linkedin.com/in/jane", "website", "in/jane", id="website-is-only-a-path"),
    # 連字號後斷行不接起來：接起來會把原文裡兩個不相干的片段黏成原文沒有的網址
    pytest.param(
        "linkedin.com/in/jane-\ndoe-123",
        "linkedin",
        "linkedin.com/in/jane-doe-123",
        id="linkedin-hyphen-line-break",
    ),
    pytest.param(
        "example.com/work-\n2020 - 2022 Acme",
        "website",
        "example.com/work-2020",
        id="website-glued-from-hyphen-and-next-line",
    ),
    pytest.param("o'brien@example.com", "email", "brien@example.com", id="email-cut-after-quote"),
    pytest.param("José Doe", "first_name", "Jos", id="name-cut-before-accented-letter"),
    pytest.param("Zürich", "location", "rich", id="location-cut-after-accented-letter"),
]


@pytest.mark.parametrize(("text", "field", "value"), NOT_IN_RESUME)
def test_value_the_resume_does_not_have_is_cleared_and_reported(
    text: str, field: str, value: str
) -> None:
    result = run(text, **{field: value})

    assert getattr(result.profile, field) == ""
    assert result.dropped == [f"{field}：{value}"]


def test_linkedin_with_a_lookalike_letter_never_stores_the_lookalike() -> None:
    # U+212A（看起來像 K）：清空，或存成原文的 linkedin.com/in/jane 都可以
    result = run("linkedin.com/in/jane", linkedin="linKedin.com/in/jane")

    assert result.profile.linkedin in ("", "linkedin.com/in/jane")
    assert "K" not in result.profile.linkedin


# 樣本表二：原文有的值，存下來的是原文那一段

NFC = unicodedata.normalize("NFC", "José")  # 一個字元的 é
NFD = unicodedata.normalize("NFD", NFC)  # e 加上分開的重音符號

KEPT_AS_IN_RESUME = [
    pytest.param(
        "(415) 555-0100", {"phone": "+1 415-555-0100"}, {"phone": "(415) 555-0100"}, id="phone-cc"
    ),
    pytest.param(
        "(415) 555-0100",
        {"phone": "+44 415-555-0100"},
        {"phone": "(415) 555-0100"},
        id="phone-invented-cc-not-stored",
    ),
    pytest.param(
        "415 555\n0100", {"phone": "415-555-0100"}, {"phone": "415 555 0100"}, id="phone-line-break"
    ),
    pytest.param(
        "（０２）２３４５－６７８９",
        {"phone": "(02) 2345-6789"},
        {"phone": "(02)2345-6789"},
        id="phone-fullwidth",
    ),
    pytest.param(
        "linkedin.com/in/jane",
        {"linkedin": "https://www.linkedin.com/in/jane/"},
        {"linkedin": "linkedin.com/in/jane"},
        id="linkedin-model-added-scheme",
    ),
    pytest.param(
        "https://www.linkedin.com/in/jane",
        {"linkedin": "linkedin.com/in/jane"},
        {"linkedin": "https://www.linkedin.com/in/jane"},
        id="linkedin-resume-has-scheme",
    ),
    pytest.param(
        "415–555–1212",  # 原文是 U+2013
        {"phone": "415-555-1212"},
        {"phone": "415-555-1212"},
        id="phone-en-dash-in-resume",
    ),
    pytest.param(
        "415-555-1212",
        {"phone": "415–555–1212"},  # 模型寫的是 U+2013
        {"phone": "415-555-1212"},
        id="phone-en-dash-from-model",
    ),
    pytest.param(
        "linkedin.com/in/jane–doe",
        {"linkedin": "linkedin.com/in/jane-doe"},
        {"linkedin": "linkedin.com/in/jane-doe"},
        id="url-en-dash-in-resume",
    ),
    pytest.param(
        "O’Brien",  # 原文是 U+2019
        {"last_name": "O'Brien"},
        {"last_name": "O'Brien"},
        id="curly-apostrophe-in-resume",
    ),
    pytest.param(
        "O'Brien",
        {"last_name": "O’Brien"},  # 模型寫的是 U+2019
        {"last_name": "O'Brien"},
        id="curly-apostrophe-from-model",
    ),
    pytest.param(
        "o'brien@example.com",
        {"email": "o'brien@example.com"},
        {"email": "o'brien@example.com"},
        id="email-with-apostrophe",
    ),
    pytest.param(
        "o’brien@example.com",
        {"email": "o'brien@example.com"},
        {"email": "o'brien@example.com"},
        id="email-with-curly-apostrophe",
    ),
    pytest.param(
        "Zürich", {"location": "Zürich"}, {"location": "Zürich"}, id="whole-accented-word"
    ),
    pytest.param(
        "José Doe",
        {"first_name": "José", "last_name": "Doe"},
        {"first_name": "José", "last_name": "Doe"},
        id="accented-first-name-whole",
    ),
    pytest.param(
        "Jane@Example.COM",
        {"email": "jane@example.com"},
        {"email": "Jane@Example.COM"},
        id="email-other-case",
    ),
    pytest.param(
        "王小明",
        {"first_name": "小明", "last_name": "王"},
        {"first_name": "小明", "last_name": "王"},
        id="cjk-name-inside-a-word",
    ),
    pytest.param("台北市大安區", {"location": "台北市"}, {"location": "台北市"}, id="cjk-location"),
    pytest.param(NFD, {"first_name": NFC}, {"first_name": NFC}, id="nfd-accent"),
    pytest.param(NFC, {"first_name": NFD}, {"first_name": NFC}, id="nfd-accent-model-side"),
    pytest.param(
        "Mary Ann Smith",
        {"first_name": "Mary Ann"},
        {"first_name": "Mary Ann"},
        id="two-word-first-name",
    ),
]


@pytest.mark.parametrize(("text", "given", "stored"), KEPT_AS_IN_RESUME)
def test_value_in_the_resume_is_stored_as_the_resume_has_it(
    text: str, given: dict[str, str], stored: dict[str, str]
) -> None:
    result = run(text, **given)

    assert result.profile.model_dump(exclude_defaults=True) == stored
    assert result.dropped == []


@pytest.mark.parametrize(
    ("text", "field", "value"),
    [
        pytest.param("Jane Doe\nJoined 2019-12-31\n", "phone", "2019-12-31", id="date-as-phone"),
        pytest.param("Skills: Node.js, Python\n", "website", "Node.js", id="node-js-as-website"),
        pytest.param(
            "Jane Doe\nWorked at Apple Inc.\n", "first_name", "Apple", id="company-as-first-name"
        ),
    ],
)
def test_value_that_is_in_the_resume_but_is_not_that_kind_of_thing_is_extracted_known_gap(
    text: str, field: str, value: str
) -> None:
    # 記錄現況，不是想要的行為：程式只保證不存履歷原文沒有的字，
    # 「這是不是你的電話／網站／名字」由匯入頁的人工確認把關，不是程式擋的。
    assert getattr(run(text, **{field: value}).profile, field) == value


def test_the_accent_samples_really_differ_in_form() -> None:
    assert NFC != NFD
    assert len(NFD) == len(NFC) + 1


def test_skills_inside_cjk_text_are_found() -> None:
    result = run("熟悉Python與React開發", skills=["Python", "React"])

    assert result.outline.skills == ["Python", "React"]
    assert result.dropped == []


# 每一欄各自的反例：原文沒有，就清空或丟掉

FABRICATED = {
    "first_name": "Zed",
    "last_name": "Quux",
    "email": "zed@nowhere.com",
    "phone": "+1 650 555 0199",
    "linkedin": "linkedin.com/in/zed",
    "github": "github.com/zed",
    "website": "zed.example.org",
    "location": "Berlin",
}


@pytest.mark.parametrize("field", list(FABRICATED))
def test_every_profile_field_clears_a_value_the_resume_does_not_have(field: str) -> None:
    result = run(**{field: FABRICATED[field]})

    assert getattr(result.profile, field) == ""
    assert result.dropped == [f"{field}：{FABRICATED[field]}"]


@pytest.mark.parametrize(("field", "fake"), [("titles", "CTO"), ("skills", "Rust")])
def test_every_outline_list_drops_an_item_the_resume_does_not_have(field: str, fake: str) -> None:
    real = {"titles": "Software Engineer", "skills": "Python"}[field]

    result = run(**{field: [real, fake]})

    assert getattr(result.outline, field) == [real]
    assert result.dropped == [f"{field}：{fake}"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("first_name", "ane"),
        ("last_name", "Do"),
        ("email", "ane@example.com"),
        ("phone", "15 555-0100"),
        ("linkedin", "inkedin.com/in/jane"),
        ("github", "github.com/janedo"),
        ("website", "ane.dev"),
        ("location", "Francisc"),
    ],
)
def test_every_profile_field_clears_a_value_that_is_only_part_of_a_longer_one(
    field: str, value: str
) -> None:
    assert getattr(run(**{field: value}).profile, field) == ""


def test_title_that_is_only_part_of_a_longer_word_is_dropped() -> None:
    result = run(titles=["Engine", "Software Engineer"])

    assert result.outline.titles == ["Software Engineer"]
    assert result.dropped == ["titles：Engine"]


def test_stored_text_is_the_resume_case_not_the_model_case() -> None:
    result = run(
        first_name="JANE",
        location="san francisco, ca",
        titles=["software engineer"],
        skills=["python"],
    )

    assert result.profile.first_name == "Jane"
    assert result.profile.location == "San Francisco, CA"
    assert result.outline.titles == ["Software Engineer"]
    assert result.outline.skills == ["Python"]


def test_site_fields_only_take_their_own_site() -> None:
    text = "linkedin.com/in/jane github.com/janedoe jane.dev"

    result = run(
        text, linkedin="github.com/janedoe", github="jane.dev", website="linkedin.com/in/jane"
    )

    assert (result.profile.linkedin, result.profile.github, result.profile.website) == ("", "", "")
    assert len(result.dropped) == 3


def test_linkedin_subdomain_is_still_linkedin_but_a_look_alike_host_is_not() -> None:
    text = "de.linkedin.com/in/jane evil-linkedin.com/in/jane"

    assert run(text, linkedin="de.linkedin.com/in/jane").profile.linkedin == (
        "de.linkedin.com/in/jane"
    )
    assert run(text, linkedin="evil-linkedin.com/in/jane").profile.linkedin == ""
    assert run(text, website="evil-linkedin.com/in/jane").profile.website == (
        "evil-linkedin.com/in/jane"
    )


def test_www_is_only_dropped_from_the_start_of_a_url() -> None:
    assert run("jane.dev/www.x", website="jane.dev/www.x").profile.website == "jane.dev/www.x"
    assert run("jane.dev/x", website="jane.dev/www.x").profile.website == ""


# 第 5 次派工的樣本表（要清空）：候選的左右不能緊貼著字母

CUT_IN_THE_MIDDLE = [
    pytest.param("müller@example.com", "email", "ller@example.com", id="email-cut-after-umlaut"),
    pytest.param("renée.x@example.com", "email", ".x@example.com", id="email-cut-after-accent"),
    pytest.param("jane!doe@example.com", "email", "doe@example.com", id="email-cut-after-bang"),
    pytest.param("münchen.de/jane", "website", "nchen.de/jane", id="website-cut-after-umlaut"),
    pytest.param(
        "linkedin.com/in/janeé", "linkedin", "linkedin.com/in/jane", id="linkedin-glued-accent"
    ),
    pytest.param("é4155550100", "phone", "4155550100", id="phone-accent-on-the-left"),
    pytest.param("4155550100é", "phone", "4155550100", id="phone-accent-on-the-right"),
]


@pytest.mark.parametrize(("text", "field", "value"), CUT_IN_THE_MIDDLE)
def test_candidate_cut_out_of_the_middle_of_a_word_is_cleared_and_reported(
    text: str, field: str, value: str
) -> None:
    result = run(text, **{field: value})

    assert getattr(result.profile, field) == ""
    assert result.dropped == [f"{field}：{value}"]


# 樣本表（要保留）

KEPT_BETWEEN_PUNCTUATION = [
    pytest.param("Email: ‘jane@example.com’", {"email": "jane@example.com"}, id="curly-quotes"),
    pytest.param('Email: "jane@example.com"', {"email": "jane@example.com"}, id="double-quotes"),
    pytest.param("<jane@example.com>", {"email": "jane@example.com"}, id="angle-brackets"),
    pytest.param("信箱：jane@example.com", {"email": "jane@example.com"}, id="fullwidth-colon"),
    pytest.param("電話：(415) 555-0100", {"phone": "(415) 555-0100"}, id="phone-after-cjk-label"),
    pytest.param(
        "網站：jane.dev，歡迎來信", {"website": "jane.dev"}, id="website-before-cjk-comma"
    ),
    pytest.param("o'brien@example.com", {"email": "o'brien@example.com"}, id="inner-apostrophe"),
]


@pytest.mark.parametrize(("text", "given"), KEPT_BETWEEN_PUNCTUATION)
def test_candidate_next_to_punctuation_or_cjk_text_is_kept(
    text: str, given: dict[str, str]
) -> None:
    result = run(text, **given)

    assert result.profile.model_dump(exclude_defaults=True) == given
    assert result.dropped == []


def test_apostrophes_around_the_local_part_belong_to_the_email_or_it_is_not_one() -> None:
    # 候選是整段：只存原文那一整段，不存去掉撇號的一部分
    assert run("'jane'@example.com", email="jane@example.com").profile.email == ""
    whole = "'jane'@example.com"
    assert run(whole, email=whole).profile.email == whole


# 守衛：之後新增候選種類的人，在這裡補兩列（左、右各一）

GUARD = [
    pytest.param("website", "éexample.com", "example.com", id="website-left"),
    pytest.param("website", "example.comé", "example.com", id="website-right"),
    pytest.param("email", "éjane@example.com", "jane@example.com", id="email-left"),
    pytest.param("email", "jane@example.comé", "jane@example.com", id="email-right"),
    pytest.param("phone", "é4155550100", "4155550100", id="phone-left"),
    pytest.param("phone", "4155550100é", "4155550100", id="phone-right"),
]


@pytest.mark.parametrize(("field", "text", "value"), GUARD)
def test_guard_every_candidate_kind_refuses_to_start_or_end_next_to_a_letter(
    field: str, text: str, value: str
) -> None:
    assert getattr(run(text, **{field: value}).profile, field) == ""


# 窮舉：原文的每個子字串都當成模型的值，試過五個欄位，存下來的只能是允許的值

CONTACT_FIELDS = ["email", "phone", "linkedin", "github", "website"]

# 第二欄是允許存下的值；有 None 表示「或無」，兩種都接受
EXHAUSTIVE = [
    pytest.param("mü'ller@example.com", [], id="umlaut-then-apostrophe"),
    pytest.param("jane!'doe@example.com", [], id="bang-then-apostrophe"),
    pytest.param("müller@example.com", [], id="umlaut-local-part"),
    pytest.param("jane!doe@example.com", ["jane!doe@example.com", None], id="bang-local-part"),
    pytest.param("o'brien'@x.com", ["o'brien'@x.com", None], id="apostrophe-at-both-ends"),
    pytest.param("'jane'@example.com", ["'jane'@example.com", None], id="quoted-local-part"),
    pytest.param("jane.example.рф", [], id="cyrillic-tld"),
    pytest.param("jane@mail.example.рф", [], id="email-cyrillic-tld"),
    pytest.param("example.com.x1", [], id="digit-tld"),
    pytest.param("example.com/o'brien", ["example.com/o'brien", None], id="path-apostrophe"),
    pytest.param("https://例子.com/?u=jane.dev", [], id="cjk-host"),
    pytest.param(
        "en.wikipedia.org/wiki/Foo_(bar)", ["en.wikipedia.org/wiki/Foo_(bar)", None], id="parens"
    ),
    pytest.param("münchen.de/jane", ["münchen.de/jane", None], id="umlaut-host"),
    pytest.param("jane@example.comPhone", [], id="email-glued-to-a-word"),
    pytest.param("first.middle.last@example.com", ["first.middle.last@example.com"], id="dots"),
    pytest.param("12345678@qq.com", ["12345678@qq.com"], id="digits-local-part"),
    pytest.param("089/1234567", [], id="slash-between-digits"),
    pytest.param("id=4155550100", [], id="phone-after-equals"),
    pytest.param("é4155550100é", [], id="phone-between-accents"),
    pytest.param("(jane@example.com).", ["jane@example.com"], id="parens-and-period"),
    pytest.param("‘jane@example.com’", ["jane@example.com"], id="curly-quotes"),
    pytest.param("「jane@example.com」", ["jane@example.com"], id="cjk-brackets"),
    pytest.param("**jane@example.com**", ["jane@example.com"], id="bold"),
    pytest.param("mailto:jane@example.com", ["jane@example.com"], id="mailto"),
    pytest.param("GitHub:github.com/jane", ["github.com/jane"], id="label-colon"),
    # 獨立的英文詞（切段、剝外層後整段是字母與數字）也是 github 帳號候選，存成 https://github.com/<詞>
    pytest.param(
        "See https://jane.dev.",
        ["https://jane.dev", "https://github.com/See"],
        id="sentence-end",
    ),
    pytest.param(
        "Tel (415) 555-0100.",
        ["(415) 555-0100", "https://github.com/Tel"],
        id="phone-sentence-end",
    ),
    # 第 7 次派工：全形字元先正規化再切段，電話不從信箱或網址裡取
    pytest.param("jane．doe@example.com", ["jane.doe@example.com"], id="fullwidth-dot-email"),
    pytest.param("github.com／jane", ["github.com/jane"], id="fullwidth-slash-url"),
    pytest.param("jane＠mail.example.com", ["jane@mail.example.com"], id="fullwidth-at-email"),
    pytest.param("'4155550100'@x.com", ["'4155550100'@x.com", None], id="phone-inside-email"),
    pytest.param(
        "jane.dev/a.+14155550100", ["jane.dev/a.+14155550100", None], id="phone-inside-url-path"
    ),
    pytest.param(
        "https://maps.google.com/?q=25.0330,121.5654",
        ["https://maps.google.com/?q=25.0330,121.5654", None],
        id="coordinates-in-url",
    ),
    pytest.param(
        "Tel +1 415 555\n0100",
        ["+1 415 555 0100", "https://github.com/Tel"],
        id="tel-plus-line-break",
    ),
    pytest.param(
        "Tel. +1 415 555 0100",
        ["+1 415 555 0100", "https://github.com/Tel"],
        id="tel-dot-space-plus",
    ),
    pytest.param("信箱：jane@example.com", ["jane@example.com"], id="fullwidth-colon-email"),
    pytest.param("網站：jane.dev，歡迎來信", ["jane.dev"], id="cjk-label-and-comma"),
    # github 帳號：只有整段符合 [A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])? 而且有字母的才算
    pytest.param(
        "+886 912345678 | jane@example.com | j4ne0297",
        ["+886 912345678", "jane@example.com", "https://github.com/j4ne0297"],
        id="handle-on-the-contact-line",
    ),
    pytest.param("@jane-doe", ["https://github.com/jane-doe"], id="handle-with-at-sign"),
    pytest.param("@@jane", [], id="double-at-sign-is-not-a-handle"),
    pytest.param("12345", [], id="digits-only-is-not-a-handle"),
    pytest.param("jane_doe", [], id="underscore-is-not-a-handle"),
    pytest.param("jane.doe", ["jane.doe"], id="dot-is-a-website-not-a-handle"),
    pytest.param("a" * 39, ["https://github.com/" + "a" * 39], id="39-chars-is-a-handle"),
    pytest.param("a" * 40, [], id="40-chars-is-not-a-handle"),
    pytest.param("-jane", [], id="leading-hyphen-is-not-a-handle"),
    pytest.param("jane-", [], id="trailing-hyphen-is-not-a-handle"),
]


def stored_from_every_substring(raw: str) -> set[str]:
    """run 收原文；模型的值是正規化後文字的每個子字串。"""
    text = unicodedata.normalize("NFKC", raw)
    stored: set[str] = set()
    for start in range(len(text)):
        for end in range(start + 1, len(text) + 1):
            result = run(raw, **dict.fromkeys(CONTACT_FIELDS, text[start:end]))
            stored |= {getattr(result.profile, field) for field in CONTACT_FIELDS} - {""}
    return stored


@pytest.mark.parametrize(("text", "allowed"), EXHAUSTIVE)
def test_no_substring_of_the_resume_stores_anything_but_the_allowed_values(
    text: str, allowed: list[str | None]
) -> None:
    stored = stored_from_every_substring(text)
    wanted = {value for value in allowed if value is not None}

    assert stored == wanted or (None in allowed and stored == set())


@pytest.mark.parametrize(
    ("text", "phone"),
    [
        pytest.param("Tel 415 555 0100", "415 555 0100", id="tel-space"),
        pytest.param("Phone: (415) 555-0100", "(415) 555-0100", id="phone-colon"),
        pytest.param("電話：0912-345-678", "0912-345-678", id="cjk-label"),
        pytest.param("Tel.+1 415 555 0100", "+1 415 555 0100", id="tel-dot-plus"),
    ],
)
def test_phone_after_a_label_is_a_candidate(text: str, phone: str) -> None:
    assert run(text, phone=phone).profile.phone == phone


def test_url_with_cjk_in_its_path_is_cut_at_the_cjk_known_gap() -> None:
    # 記錄現況，不是想要的行為：路徑裡的中日韓文字會把網址切開，只抽得到前半段。
    # 這由匯入頁的人工確認把關，不是程式擋的。
    text = "https://zh.wikipedia.org/wiki/臺灣"

    assert run(text, website=text).profile.website == ""
    assert run(text, website="zh.wikipedia.org/wiki").profile.website == (
        "https://zh.wikipedia.org/wiki/"
    )


# 正規化的每個碼位都測


@pytest.mark.parametrize("dash", [0x2010, 0x2011, 0x2012, 0x2013, 0x2014, 0x2015, 0x2212])
def test_every_dash_in_the_table_is_treated_as_a_hyphen(dash: int) -> None:
    text = f"415{chr(dash)}555{chr(dash)}1212"

    assert run(text, phone="415-555-1212").profile.phone == "415-555-1212"


@pytest.mark.parametrize("quote", [0x2018, 0x2019])
def test_every_curly_quote_in_the_table_is_treated_as_an_apostrophe(quote: int) -> None:
    text = f"O{chr(quote)}Brien"

    assert run(text, last_name="O'Brien").profile.last_name == "O'Brien"


# github 帳號：履歷上只寫帳號時，補成 https://github.com/<帳號>，並記進 completed

HANDLE_RESUME = "Jane Doe\njane@example.com | (415) 555-0100 | j4ne0297\n"
HANDLE_URL = "https://github.com/j4ne0297"


def test_a_bare_handle_in_the_resume_is_completed_to_a_github_url_and_reported() -> None:
    result = run(HANDLE_RESUME, github="j4ne0297")

    assert result.profile.github == HANDLE_URL
    assert result.completed == [f"github：j4ne0297 → {HANDLE_URL}"]
    assert result.dropped == []


@pytest.mark.parametrize(
    "value",
    [
        "@j4ne0297",
        " j4ne0297 ",
        "J4NE0297",
        "github.com/j4ne0297",
        "https://github.com/j4ne0297",
        "http://www.github.com/j4ne0297/",
        "https://github.com/j4ne0297/",
    ],
)
def test_the_models_way_of_writing_the_handle_only_selects_the_candidate(value: str) -> None:
    result = run(HANDLE_RESUME, github=value)

    assert result.profile.github == HANDLE_URL  # 存的是履歷上的大小寫
    assert result.completed == [f"github：j4ne0297 → {HANDLE_URL}"]  # 「原文」是履歷上的那一段


def test_the_handle_keeps_the_case_the_resume_wrote() -> None:
    result = run("J4Ne0297", github="j4ne0297")

    assert result.profile.github == "https://github.com/J4Ne0297"
    assert result.completed == ["github：J4Ne0297 → https://github.com/J4Ne0297"]


def test_a_handle_with_an_at_sign_in_the_resume_is_a_candidate_without_the_at_sign() -> None:
    assert run("@jane-doe", github="jane-doe").profile.github == "https://github.com/jane-doe"
    result = run("@jane-doe", github="@jane-doe")

    assert result.profile.github == "https://github.com/jane-doe"
    assert result.completed == ["github：jane-doe → https://github.com/jane-doe"]  # 不含 @


@pytest.mark.parametrize(
    ("text", "value"),
    [
        pytest.param("jane@example.com", "jane", id="local-part-of-an-email"),
        pytest.param("example.com/jane", "jane", id="path-segment-of-a-url"),
        pytest.param("janedoe", "jane", id="front-half-of-a-word"),
        pytest.param("janedoe", "doe", id="back-half-of-a-word"),
        pytest.param("j4ne0297", "j4ne", id="front-half-of-a-handle"),
        pytest.param("j4ne0297", "@j4ne", id="front-half-with-an-at-sign"),
        pytest.param("jane_doe", "jane_doe", id="underscore"),
        pytest.param("jane.doe", "jane", id="dot"),
        pytest.param("12345", "12345", id="digits-only"),
        pytest.param("-jane", "-jane", id="leading-hyphen"),
        pytest.param("a" * 40, "a" * 40, id="40-chars"),
    ],
)
def test_a_value_that_is_not_a_whole_handle_in_the_resume_gives_no_github(
    text: str, value: str
) -> None:
    result = run(text, github=value)

    assert result.profile.github == ""
    assert result.completed == []


@pytest.mark.parametrize(
    ("text", "value"),
    [
        pytest.param("@@j4ne0297", "@@j4ne0297", id="double-at-sign"),
        pytest.param("j4ne0297", "gitlab.com/j4ne0297", id="gitlab"),
        pytest.param("j4ne0297", "gist.github.com/j4ne0297", id="gist-subdomain"),
    ],
)
def test_a_value_that_only_looks_like_a_github_handle_gives_no_github(
    text: str, value: str
) -> None:
    result = run(text, github=value)

    assert result.profile.github == ""
    assert result.completed == []


def test_the_handle_rule_only_applies_to_github() -> None:
    result = run(
        HANDLE_RESUME,
        email="j4ne0297",
        phone="j4ne0297",
        linkedin="j4ne0297",
        website="j4ne0297",
    )

    assert result.profile == Profile()
    assert result.completed == []
    assert result.dropped == [
        "email：j4ne0297",
        "phone：j4ne0297",
        "linkedin：j4ne0297",
        "website：j4ne0297",
    ]


def test_the_same_handle_in_linkedin_and_website_stays_empty_and_is_reported() -> None:
    result = run(HANDLE_RESUME, linkedin="j4ne0297", website="j4ne0297")

    assert (result.profile.linkedin, result.profile.website) == ("", "")
    assert result.dropped == ["linkedin：j4ne0297", "website：j4ne0297"]
    assert result.completed == []


def test_a_github_url_in_the_resume_wins_over_a_handle_and_nothing_is_completed() -> None:
    text = "github.com/jane @jane"

    for value in ("github.com/jane", "https://github.com/jane"):
        result = run(text, github=value)

        assert result.profile.github == "github.com/jane"
        assert result.completed == []


def test_an_empty_github_value_completes_nothing() -> None:
    result = run(HANDLE_RESUME, github="  ")

    assert result.profile.github == ""
    assert result.completed == []
    assert result.dropped == []
