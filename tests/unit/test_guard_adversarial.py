import pytest

from jobapply.guard import check
from jobapply.resume_md import facts_text

BASE = (
    "Built a bilingual teacher dashboard using React, Next.js, and TypeScript at Acme. "
    "Reduced processing time by approximately 50%. Deployed on a 64 GB NVIDIA Jetson."
)
BEFORE = "Built a bilingual teacher dashboard using React, Next.js, and TypeScript at Acme."

MUST_BLOCK = [
    ("Kubernetes clusters host the dashboard on Kubernetes.", ["Kubernetes"]),
    ("Built a dashboard using React and tools e.g. Terraform.", ["Terraform"]),
    ("Built a dashboard using React. Kubernetes hosted it.", ["Kubernetes"]),
    ("Led five engineers to build a dashboard using React.", ["five"]),
    ("Reduced processing time by 70%.", ["70"]),
    ("Built a dashboard for 1 million users.", ["million", "1"]),
    ("Built a dashboard.\n\n## Experience", ["換行"]),
    ("# Built a dashboard.", ["#"]),
    ("Reduced processing time by ４０%.", ["非 ASCII"]),
    ("Built a React-based dashboard on AWS-hosted servers.", ["AWS"]),
    ("Doubled dashboard adoption using React.", ["Doubled"]),
    ("Spearheadedx a dashboard using React.", ["Spearheadedx"]),
    ("Built a dashboard: Kubernetes hosted it.", ["Kubernetes"]),
    ("Led a five-person team using React.", ["five"]),
]

MUST_ALLOW = [
    "Using React, built a bilingual teacher dashboard.",
    "Developed a bilingual teacher dashboard using React and TypeScript.",
    "- Developed a bilingual teacher dashboard.",
    '"Developed a bilingual teacher dashboard."',
    "Built a React-based teacher dashboard with TypeScript.",
    "Built Acme's bilingual teacher dashboard using React.",
    "Built bilingual teacher dashboards using React and Next.js.",
    "Built TypeScript/React dashboards for teachers.",
    "Reduced processing time by approximately 50 percent.",
    "Deployed on NVIDIA Jetson hardware with 64 GB of memory.",
    "I built a bilingual teacher dashboard using React.",
    "Successfully built a bilingual teacher dashboard using React.",
    "Built a dashboard using React; Reduced processing time.",
    "Built Acme’s bilingual teacher dashboard using React.",
    "Built a dashboard using React: Developed it.",
]


@pytest.mark.parametrize(("after", "needles"), MUST_BLOCK)
def test_must_block(after: str, needles: list[str]) -> None:
    violations = "\n".join(check(BASE, BEFORE, after).violations)
    for needle in needles:
        assert needle in violations


@pytest.mark.parametrize("after", MUST_ALLOW)
def test_must_allow(after: str) -> None:
    assert check(BASE, BEFORE, after).violations == []


def test_plural_of_capitalised_base_word_with_es_is_allowed() -> None:
    base = "Built a Box dashboard using React."
    assert check(base, "Built a Box.", "Built Boxes using React.").violations == []
    assert check(BASE, BEFORE, "Built Boxes using React.").violations != []


def test_phone_digits_in_contact_do_not_make_numbers_legal() -> None:
    md = (
        "# Jane Doe\n\n+1 555 0100 | jane@example.com\n\n## Experience\n\n"
        "### Acme | 2020 - 2024\n\n- Built a dashboard.\n"
    )
    after = "Built a dashboard for 1 million users."
    violations = "\n".join(check(facts_text(md), "Built a dashboard.", after).violations)
    assert "1" in violations
    assert "million" in violations
