import pytest

from jobapply.guard import COMMON_WORDS, check, new_words, tokens

BASE = (
    "Built a dashboard using React and PostgreSQL. "
    "Reduced processing time by approximately 50%. Wrote Python services."
)


def joined(items: list[str]) -> str:
    return "\n".join(items)


def test_invented_number_is_violation() -> None:
    result = check(BASE, "Reduced time by approximately 50%.", "Reduced time by 70%.")
    assert "70%" in joined(result.violations)


def test_invented_number_at_sentence_start_is_violation() -> None:
    result = check(BASE, "Built a dashboard.", "2025 dashboard built.")
    assert "2025" in joined(result.violations)


def test_existing_number_is_fine() -> None:
    result = check(BASE, "Reduced time.", "Reduced time by approximately 50%.")
    assert result.violations == []


def test_invented_proper_noun_is_violation() -> None:
    result = check(BASE, "Built a dashboard.", "Built a dashboard on Kubernetes.")
    assert "Kubernetes" in joined(result.violations)


def test_common_sentence_initial_verb_is_allowed_silently() -> None:
    result = check(BASE, "Built a dashboard.", "Developed a dashboard.")
    assert result.violations == []
    assert result.warnings == []


def test_common_verb_after_period_is_allowed() -> None:
    result = check(BASE, "Built a dashboard.", "Built a dashboard. Led the team.")
    assert result.violations == []
    assert result.warnings == []


def test_sentence_initial_unlisted_word_is_violation_with_hint() -> None:
    result = check(BASE, "Built a dashboard.", "Spearheadedx a dashboard.")
    assert "Spearheadedx" in joined(result.violations)
    assert "一般動詞" in joined(result.violations)


def test_sentence_initial_proper_noun_has_no_verb_hint() -> None:
    result = check(BASE, "Built a dashboard.", "FastAPI dashboard.")
    assert "一般動詞" not in joined(result.violations)


def test_common_words_is_large_and_lowercase() -> None:
    assert len(COMMON_WORDS) >= 200
    assert all(w == w.lower() for w in COMMON_WORDS)


def test_tokens_strip_trailing_punctuation_and_keep_case() -> None:
    found = tokens("Built Next.js, and FastAPI. It's")
    assert found == ["Built", "Next.js", "and", "FastAPI", "It's"]


def test_known_forms_possessive_plural_and_compound() -> None:
    base = "Built dashboard at Acme using React and Python."
    assert check(base, "x", "Built Acme's dashboards at Acme.").violations == []
    assert check(base, "x", "Built React-based Python/React tools.").violations == []
    assert check(base, "x", "Built Kubernetes-based tools.").violations != []


def test_number_core_ignores_suffix_and_unit_words() -> None:
    base = "Reduced time by approximately 50% and $207K costs, 99.9% uptime."
    assert check(base, "x", "Reduced time by 50 percent.").violations == []
    assert check(base, "x", "Reduced $207 per hour.").violations == []
    assert "70%" in joined(check(base, "x", "Reduced time by 70%.").violations)
    assert "99.8%" in joined(check(base, "x", "Reached 99.8% uptime.").violations)


def test_number_words_are_violations_unless_in_base() -> None:
    result = check(BASE, "Built a dashboard.", "Led five engineers.")
    assert "five" in joined(result.violations)
    assert check("Led five engineers.", "x", "Led five engineers.").violations == []


def test_structure_violations() -> None:
    assert "換行" in joined(check(BASE, "Built a dashboard.", "Built.\n\n## Experience").violations)
    assert "#" in joined(check(BASE, "Built a dashboard.", "  # Built a dashboard.").violations)
    assert "非 ASCII" in joined(check(BASE, "Built a dashboard.", "Cut time by ４０%.").violations)


def test_hard_and_soft_dedupe_are_independent() -> None:
    result = check(
        BASE,
        "Built a dashboard.",
        "Built microservices and microservices. Redis, Redis.",
        job_text="microservices redis",
    )
    assert joined(result.warnings).count("microservices") == 1
    assert joined(result.violations).count("Redis") == 1


def test_warning_does_not_hide_later_violation_for_same_token() -> None:
    result = check(
        BASE,
        "Built a dashboard.",
        "Built redis dashboards. Built Redis.",
        job_text="redis",
    )
    assert "redis" in joined(result.warnings)
    assert "Redis" in joined(result.violations)


def test_mid_sentence_capitalised_word_is_violation() -> None:
    result = check(BASE, "Built a dashboard.", "Built a dashboard, Developed well.")
    assert "Developed" in joined(result.violations)


def test_sentence_initial_proper_noun_is_violation() -> None:
    result = check(BASE, "Built a dashboard.", "FastAPI services built.")
    assert "FastAPI" in joined(result.violations)
    assert "FastAPI" not in joined(result.warnings)


def test_sentence_initial_token_with_digit_is_violation() -> None:
    result = check(BASE, "Built a dashboard.", "K8s dashboard built.")
    assert "K8s" in joined(result.violations)


def test_case_insensitive_match() -> None:
    result = check(BASE, "Built a dashboard.", "Built a dashboard on Postgresql.")
    assert result.violations == []
    assert result.warnings == []


def test_job_keyword_is_warning() -> None:
    result = check(
        BASE,
        "Built a dashboard.",
        "Built a dashboard with microservices.",
        job_text="We run microservices at scale.",
    )
    assert result.violations == []
    assert "microservices" in joined(result.warnings)


def test_job_keyword_not_flagged_without_job_text_or_when_in_before_or_short() -> None:
    after = "Built a dashboard with microservices and api."
    assert check(BASE, "Built a dashboard.", after).warnings == []
    job = "microservices api"
    assert check(BASE, "microservices dashboard", after, job_text=job).warnings == []
    result = check(BASE, "Built a dashboard.", after, job_text=job)
    assert joined(result.warnings).count("microservices") == 1
    assert "api" not in joined(result.warnings)


def test_repeated_new_token_reported_once() -> None:
    result = check(BASE, "Built a dashboard.", "Built a Redis and Redis dashboard.")
    assert len(result.violations) == 1


def test_length_blowup_is_violation() -> None:
    before = "Built a small dashboard"
    result = check(BASE, before, "Built a dashboard " + "using python " * 15)
    assert "長度" in joined(result.violations)


def test_length_within_limit_is_fine() -> None:
    result = check(BASE, "Built a dashboard.", "Built a dashboard using React and Python.")
    assert result.violations == []


def test_normal_reorder_is_not_blocked() -> None:
    base = "Built a bilingual dashboard using React"
    result = check(
        base,
        "Built a bilingual dashboard using React",
        "Using React, built a bilingual dashboard",
    )
    assert result.violations == []


def test_thousands_separator_is_not_split_into_numbers() -> None:
    base = "Served 1,000 users."
    assert "1000000" in joined(check(base, "x", "Served 1,000,000 users.").violations)
    assert check(base, "x", "Served 1,000 users.").violations == []
    base = "Saved $2,500 per month."
    assert check(base, "x", "Saved $500 per month.").violations != []
    assert check(base, "x", "Saved $2,500 per month.").violations == []


def test_plural_needs_lowercase_s_and_three_letter_stem() -> None:
    base = "Built a Dashboard and a Box and a GPU cluster using React."
    assert "ATS" in joined(check(base, "x", "Built an ATS dashboard using React.").violations)
    assert "AES" in joined(check(base, "x", "Built it with AES encryption.").violations)
    assert check(base, "x", "Built Dashboards using React.").violations == []
    assert check(base, "x", "Built Boxes using React.").violations == []
    assert check(base, "x", "Built GPUs using React.").violations == []
    assert check("Built an AT tool.", "x", "Built an ATs tool.").violations != []


def test_non_ascii_letters_must_appear_in_base() -> None:
    after = "Built a dashboard using React for 台積電."
    assert "台積電" in joined(check(BASE, "x", after).violations)
    assert check(BASE + " 台積電", "x", after).violations == []
    assert "ＡＷＳ" in joined(check(BASE, "x", "Built a dashboard on ＡＷＳ.").violations)
    assert "é" in joined(check(BASE, "x", "Built a café dashboard.").violations)
    assert check(BASE + " café", "x", "Built a café dashboard.").violations == []


def test_number_units_are_part_of_the_core() -> None:
    base = "Served 10k users with $50 budget."
    assert "10m" in joined(check(base, "x", "Served 10m users.").violations)
    assert "50k" in joined(check(base, "x", "Served with $50k budget.").violations)
    assert check(base, "x", "Served 10k users.").violations == []
    assert check(base, "x", "Served 10K users.").violations == []
    assert check("Cut cost 50%.", "x", "Cut cost 50 percent.").violations == []


@pytest.mark.parametrize(
    "word", ["doubling", "halved", "tripling", "tenfold", "fivefold", "10-fold", "quadrupling"]
)
def test_number_word_variants_are_violations(word: str) -> None:
    after = f"Built a dashboard using React, {word} adoption."
    assert word in joined(check(BASE, "x", after).violations)


def test_fold_word_present_in_base_is_allowed() -> None:
    assert check("Saw tenfold growth.", "x", "Saw tenfold growth.").violations == []
    after = "Built a dashboard to unfold using React."
    assert check(BASE, after, after).violations == []


def test_job_keyword_warning_splits_compound_words() -> None:
    result = check(
        BASE,
        "Built a dashboard.",
        "Built a React-kubernetes dashboard.",
        job_text="We need kubernetes.",
    )
    assert "kubernetes" in joined(result.warnings)


@pytest.mark.parametrize("separator", [" ", "\x0b", "\x85", "\n", "\r", "\x0c"])
def test_any_line_break_character_is_violation(separator: str) -> None:
    after = f"Built a dashboard{separator}"
    assert "換行" in joined(check(BASE, "Built a dashboard.", after).violations)
    after = f"Built a{separator}dashboard."
    assert "換行" in joined(check(BASE, "Built a dashboard.", after).violations)


def test_empty_after_has_no_line_break_violation() -> None:
    assert check(BASE, "Built a dashboard.", "").violations == []


def test_new_words_lists_every_word_missing_from_base_in_order() -> None:
    base = "Built a dashboard using React."
    after = "Successfully built a scalable dashboard using React and pandas."
    assert new_words(base, after) == ["Successfully", "scalable", "and", "pandas"]
    assert new_words(base, base) == []


def test_new_words_dedupes_keeps_case_and_lists_numbers_and_fragments() -> None:
    base = "Built a dashboard 1,000 times."
    found = new_words(base, "Built Redis redis 70% and 1,000 台積電 times.")
    assert found == ["Redis", "70%", "and", "台積電"]


def test_new_words_skips_known_numbers_and_lists_each_number_once() -> None:
    base = "Reduced processing time by approximately 50%."
    after = "Reduced processing time by approximately 50% on Kubernetes with 99.9% uptime."
    assert new_words(base, after) == ["on", "Kubernetes", "with", "99.9%", "uptime"]
    assert new_words(base, "Reduced time by 50 percent.") == ["percent"]


def test_trailing_punctuation_is_stripped_from_tokens() -> None:
    result = check("Shipped Python, SQL.", "Shipped it.", "Shipped Python, SQL.")
    assert result.violations == []
    assert result.warnings == []
