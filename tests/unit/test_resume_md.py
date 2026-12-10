import pytest

from jobapply.resume_md import facts_text, has_content, parse, plain_text, render, replace, targets

SAMPLE = """# Jane Doe

+1 555 0100 | jane@example.com | github.com/janedoe

## Summary

Full-stack engineer with experience delivering AI applications.

## Experience

### Acme Robotics | Jan 2024 - Present

Senior Engineer

- Built a dashboard using React and FastAPI.
- Reduced processing time by approximately 50%.

## Technical Skills

Languages: Python, TypeScript, SQL
"""

MESSY = """# John Roe
roe@example.com
x.example.com

## Projects
Intro line
- Loose bullet that
  continues here
  and here
- Second loose bullet
Trailing note

### Side Project | 2023

Solo
- Item bullet
  wrapped
Another line
## Empty
"""


def test_parse_sample_ids_and_fields() -> None:
    resume = parse(SAMPLE)
    assert resume.name == "Jane Doe"
    assert resume.contact == ["+1 555 0100 | jane@example.com | github.com/janedoe"]
    assert [s.id for s in resume.sections] == ["s1", "s2", "s3"]
    assert resume.sections[0].title == "Summary"
    item = resume.sections[1].items[0]
    assert item.id == "s2.i1"
    assert item.heading == "Acme Robotics | Jan 2024 - Present"
    assert item.lines == ["Senior Engineer"]
    assert [b.id for b in item.bullets] == ["s2.i1.b1", "s2.i1.b2"]
    assert resume.sections[2].lines == ["Languages: Python, TypeScript, SQL"]


def test_targets_ids_and_exclusions() -> None:
    assert targets(parse(SAMPLE)) == {
        "s1.l1": "Full-stack engineer with experience delivering AI applications.",
        "s2.i1.l1": "Senior Engineer",
        "s2.i1.b1": "Built a dashboard using React and FastAPI.",
        "s2.i1.b2": "Reduced processing time by approximately 50%.",
        "s3.l1": "Languages: Python, TypeScript, SQL",
    }


def test_roundtrip_canonical_is_verbatim() -> None:
    assert render(parse(SAMPLE)) == SAMPLE


def test_roundtrip_messy_input_is_stable() -> None:
    first = parse(MESSY)
    assert parse(render(first)) == first


def test_continuation_and_implicit_item() -> None:
    section = parse(MESSY).sections[0]
    assert section.lines == ["Intro line"]
    implicit = section.items[0]
    assert implicit.id == "s1.i1"
    assert implicit.heading == ""
    assert implicit.bullets[0].text == "Loose bullet that continues here and here"
    assert implicit.lines == []
    note = section.items[1]
    assert (note.id, note.heading, note.lines, note.bullets) == ("s1.i2", "", ["Trailing note"], [])
    side = section.items[2]
    assert side.id == "s1.i3"
    assert side.bullets[0].text == "Item bullet wrapped"
    assert side.lines == ["Solo"]
    tail = section.items[3]
    assert (tail.id, tail.heading, tail.lines) == ("s1.i4", "", ["Another line"])
    assert render(parse(MESSY)).count("### ") == 1


INTERLEAVED = """# A

## Experience

### Acme | 2020 - 2024

Senior Engineer

- Led platform team.

Engineer

- Built billing.
"""

SECTION_INTERLEAVED = "# A\n\n## S\n\n- a\n\nnote\n\n- b\n"


def test_interleaved_lines_and_bullets_roundtrip_verbatim() -> None:
    assert render(parse(INTERLEAVED)) == INTERLEAVED
    assert render(parse(SECTION_INTERLEAVED)) == SECTION_INTERLEAVED


def test_interleaved_line_opens_new_empty_heading_item() -> None:
    items = parse(INTERLEAVED).sections[0].items
    assert [i.id for i in items] == ["s1.i1", "s1.i2"]
    assert items[1].heading == ""
    assert items[1].lines == ["Engineer"]
    assert [b.text for b in items[1].bullets] == ["Built billing."]
    assert parse(render(parse(INTERLEAVED))) == parse(INTERLEAVED)


def test_render_item_lines_are_kept() -> None:
    assert "Senior Engineer" in render(parse(SAMPLE))


def test_blank_line_ends_continuation() -> None:
    resume = parse("# A\n\n## S\n\n- one\n\n  two\n")
    assert resume.sections[0].items[0].bullets[0].text == "one"
    assert resume.sections[0].items[0].lines == []
    assert resume.sections[0].items[1].lines == ["two"]


def test_replace_text_does_not_mutate_original() -> None:
    resume = parse(SAMPLE)
    new = replace(resume, "s2.i1.b1", "Built a dashboard.")
    assert targets(new)["s2.i1.b1"] == "Built a dashboard."
    assert targets(resume)["s2.i1.b1"].startswith("Built a dashboard using")
    assert "- Built a dashboard.\n" in render(new)


def test_replace_section_and_item_line() -> None:
    new = replace(parse(SAMPLE), "s1.l1", "Short.")
    new = replace(new, "s2.i1.l1", "Lead")
    assert new.sections[0].lines == ["Short."]
    assert new.sections[1].items[0].lines == ["Lead"]


def test_hide_bullet_removes_only_that_node() -> None:
    resume = parse(SAMPLE)
    before = targets(resume)
    after = targets(replace(resume, "s2.i1.b1", None))
    assert len(after) == len(before) - 1
    assert "s2.i1.b1" not in after
    assert after == {k: v for k, v in before.items() if k != "s2.i1.b1"}


def test_hide_line_keeps_other_line_ids() -> None:
    resume = parse("# A\n\n## S\n\none\n\ntwo\n\nthree\n")
    new = replace(resume, "s1.l2", None)
    assert targets(new) == {"s1.l1": "one", "s1.l3": "three"}
    assert render(new) == "# A\n\n## S\n\none\n\nthree\n"
    new = replace(parse(SAMPLE), "s2.i1.l1", None)
    assert "Senior Engineer" not in render(new)


def test_replace_unknown_id_raises() -> None:
    with pytest.raises(KeyError):
        replace(parse(SAMPLE), "s9.b9", "x")
    with pytest.raises(KeyError):
        replace(replace(parse(SAMPLE), "s1.l1", None), "s1.l1", "x")


def test_plain_text_strips_markers() -> None:
    text = plain_text(SAMPLE)
    assert "#" not in text
    assert not any(line.startswith("- ") for line in text.splitlines())
    assert "Built a dashboard using React and FastAPI." in text
    assert text.startswith("Jane Doe\n")


def test_facts_text_drops_name_and_contact_only() -> None:
    text = facts_text(SAMPLE)
    assert "Jane Doe" not in text
    assert "555" not in text
    assert "Acme Robotics | Jan 2024 - Present" in text
    assert "Built a dashboard using React and FastAPI." in text
    assert "555 0100" in plain_text(SAMPLE)


def test_contact_style_lines_before_first_section() -> None:
    resume = parse("no name line\n- dash\n## S\n")
    assert resume.name == ""
    assert resume.contact == ["no name line", "- dash"]
    assert parse(render(resume)) == resume


@pytest.mark.parametrize(
    ("md", "expected"),
    [
        ("# A\n\n## S\n", False),
        ("# A\n\n## S\n\nline\n", True),
        ("# A\n\n## S\n\n### Heading\n", True),
        ("# A\n\n## S\n\n- bullet\n", True),
        ("# A\n\n## S\n\n- b\n\nlater line\n", True),
    ],
    ids=["empty", "line", "item-heading", "bullet", "item-line"],
)
def test_has_content(md: str, expected: bool) -> None:
    assert has_content(parse(md).sections[0]) is expected


def test_has_content_ignores_placeholder_blank_lines() -> None:
    hidden = replace(parse("# A\n\n## S\n\none\n\ntwo\n"), "s1.l1", None)
    assert has_content(hidden.sections[0])
    hidden = replace(hidden, "s1.l2", None)
    assert hidden.sections[0].lines == ["", ""]
    assert not has_content(hidden.sections[0])


def test_empty_heading_item_renders_without_marker() -> None:
    out = render(parse("# A\n\n## S\n\n- x\n"))
    assert out == "# A\n\n## S\n\n- x\n"
