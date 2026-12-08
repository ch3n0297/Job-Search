import pytest

from jobapply import resume_import
from jobapply.llm import FakeLLM
from jobapply.resume_import import MarkdownDoc, pdf_text, to_markdown

RAW = "Jane Doe\nSummary\nBuilt a dashboard using React."
GOOD_MD = "# Jane Doe\n\n## Summary\n\n- Built a dashboard using React.\n"


def fake_for(markdown):
    return FakeLLM({MarkdownDoc: lambda system, user: MarkdownDoc(markdown=markdown)})


class FakePage:
    def __init__(self, text):
        self.text = text

    def extract_text(self):
        return self.text


def patch_pages(monkeypatch, *texts):
    class Reader:
        def __init__(self, path):
            self.pages = [FakePage(text) for text in texts]

    monkeypatch.setattr(resume_import, "PdfReader", Reader)


@pytest.fixture
def pdf(tmp_path):
    path = tmp_path / "resume.pdf"
    path.write_bytes(b"%PDF-fake")
    return path


def test_pdf_text_joins_pages_and_replaces_bullet_symbol(monkeypatch, pdf):
    patch_pages(monkeypatch, "Jane Doe\n Built it", "Page two")

    assert pdf_text(pdf) == "Jane Doe\n• Built it\nPage two"


def test_pdf_text_accepts_string_path(monkeypatch, pdf):
    patch_pages(monkeypatch, "Hello")

    assert pdf_text(str(pdf)) == "Hello"


def test_pdf_text_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        pdf_text(tmp_path / "missing.pdf")


def test_pdf_text_without_text_raises(monkeypatch, pdf):
    patch_pages(monkeypatch, "  ", None)

    with pytest.raises(ValueError, match="掃描"):
        pdf_text(pdf)


def test_to_markdown_faithful_result_has_no_warnings():
    result = to_markdown(RAW, fake_for(GOOD_MD))

    assert result.markdown == GOOD_MD
    assert result.added == []
    assert result.missing == []


def test_to_markdown_reports_added_and_missing_words():
    altered = "# Jane Doe\n\n## Summary\n\n- Built a dashboard using Kubernetes.\n"

    result = to_markdown(RAW, fake_for(altered))

    assert result.added == ["kubernetes"]
    assert result.missing == ["react"]


RAW_REPEAT = "Jane Doe\nSummary\nBuilt it.\nUsed React and Python.\nBuilt Python tools."


def test_to_markdown_counts_a_duplicated_bullet_as_added():
    bullets = [
        "Built it.",
        "Used React and Python.",
        "Used React and Python.",
        "Built Python tools.",
    ]
    md = "# Jane Doe\n\n## Summary\n\n" + "\n".join(f"- {b}" for b in bullets) + "\n"

    result = to_markdown(RAW_REPEAT, fake_for(md))

    assert result.added == ["and", "python", "react", "used"]
    assert result.missing == []


def test_to_markdown_reports_dropped_bullet_whose_words_appear_elsewhere():
    md = "# Jane Doe\n\n## Summary\n\n- Built it.\n- Built Python tools.\n"

    result = to_markdown(RAW_REPEAT, fake_for(md))

    assert result.missing == ["and", "python", "react", "used"]
    assert result.added == []


def test_to_markdown_compares_non_ascii_words():
    md = "# 王小明\n\n## Summary\n\n- 台積電\n"

    result = to_markdown("王小明\nSummary", fake_for(md))

    assert result.added == ["台積電"]
    assert result.missing == []


def test_to_markdown_reports_missing_non_ascii_words():
    result = to_markdown("王小明\n台積電", fake_for("# 王小明\n"))

    assert result.missing == ["台積電"]


def test_to_markdown_sends_full_text_and_format_instructions():
    llm = fake_for(GOOD_MD)
    long_text = RAW + "\n" + "word " * 20000

    to_markdown(long_text, llm)

    system, user, schema = llm.calls[0]
    assert user == long_text
    assert schema is MarkdownDoc
    assert "VERBATIM" in system
    assert "### Acme Robotics | Jan 2024 - Present" in system


def test_to_markdown_blank_text_raises_without_calling_model():
    llm = fake_for(GOOD_MD)

    with pytest.raises(ValueError):
        to_markdown("  \n ", llm)
    assert llm.calls == []
