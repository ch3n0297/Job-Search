from contextlib import contextmanager

import pytest
from pypdf import PdfReader

from jobapply import render
from jobapply.render import to_html, to_pdf

SAMPLE = """# Jane Doe

+1 555 0100 | jane@example.com | github.com/janedoe

## Experience

### Acme Robotics | Jan 2024 - Present

Senior Engineer

- Built a dashboard using React and FastAPI.

## Technical Skills

Languages: Python, TypeScript, SQL
"""


def test_html_has_name_heading_and_date_span():
    html = to_html(SAMPLE)
    assert html.startswith("<!doctype html>")
    assert '<meta charset="utf-8">' in html
    assert "<title>Jane Doe</title>" in html
    assert "<h2>Experience</h2>" in html
    assert '<span class="what">Acme Robotics</span>' in html
    assert '<span class="date">Jan 2024 - Present</span>' in html


def test_h3_without_pipe_has_no_date_span():
    html = to_html("# A\n\n### Plain Heading\n")
    assert "<h3>Plain Heading</h3>" in html
    assert 'class="date"' not in html.split("</style>")[1]


def test_resume_html_is_escaped():
    html = to_html("# A\n\n<script>alert(1)</script>\n\n### <b>x</b> | <i>y</i>\n")
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "<b>" not in html
    assert "&lt;i&gt;y&lt;/i&gt;" in html


def test_title_is_escaped_and_missing_title_is_empty():
    assert "<title>A &amp; B</title>" in to_html("# A & B\n")
    assert "<title></title>" in to_html("just text\n")


def test_pdf_is_one_page_with_text(tmp_path):
    out = to_pdf(to_html(SAMPLE), tmp_path / "resume.pdf")
    reader = PdfReader(out)
    text = reader.pages[0].extract_text()
    assert len(reader.pages) == 1
    assert "Jane Doe" in text
    assert "Built a dashboard using React and FastAPI." in text


_BULLET = (
    "Designed and shipped the {0} service with Python and PostgreSQL, "
    "cutting median latency by forty percent and mentoring two junior "
    "engineers through reviews and pairing sessions every week."
)


def _full_resume(rounds: int = 1) -> str:
    lines = ["# Jane Doe", "", "+1 555 0100 | jane@example.com | github.com/janedoe", ""]
    n = 0
    for section in range(7):
        lines += [f"## Section {section}", ""]
        for _ in range(rounds):
            for item in range(2 if section < 3 else 1):
                lines += [f"### Company {section}-{item} | Jan 2020 - Dec 2023", ""]
                for _ in range(3 if section == 0 else 2):
                    n += 1
                    lines.append("- " + _BULLET.format(f"module{n:03d}"))
                lines.append("")
    lines.append("Last line marker ZZZ-END")
    return "\n".join(lines) + "\n"


def test_full_resume_sample_is_big_enough():
    md = _full_resume()
    bullets = [line for line in md.splitlines() if line.startswith("- ")]
    assert len(md) >= 4600
    assert len(bullets) >= 22
    assert all(150 <= len(b) - 2 <= 200 for b in bullets)
    assert md.count("\n### ") >= 10
    assert md.count("\n## ") == 7


def test_full_one_page_resume_stays_on_one_page(tmp_path):
    out = to_pdf(to_html(_full_resume()), tmp_path / "full.pdf")
    reader = PdfReader(out)
    assert len(reader.pages) == 1
    assert "ZZZ-END" in reader.pages[0].extract_text()


def test_doubled_resume_overflows_without_losing_text(tmp_path):
    md = _full_resume(rounds=2)
    assert len(md) >= 9000
    out = to_pdf(to_html(md), tmp_path / "double.pdf")
    reader = PdfReader(out)
    assert len(reader.pages) > 1
    text = "".join(page.extract_text() for page in reader.pages)
    assert "ZZZ-END" in text


def test_pdf_creates_missing_parent_folder(tmp_path):
    out = to_pdf("<p>hi</p>", tmp_path / "a" / "b" / "r.pdf")
    assert out.exists()
    assert out.parent == tmp_path / "a" / "b"


def test_pdf_closes_browser_when_printing_fails(monkeypatch, tmp_path):
    closed = []

    class FakePage:
        def set_content(self, html):
            pass

        def pdf(self, **kwargs):
            raise RuntimeError("print failed")

    class FakeBrowser:
        def new_page(self):
            return FakePage()

        def close(self):
            closed.append(True)

    class FakeChromium:
        def launch(self):
            return FakeBrowser()

    class FakePlaywright:
        chromium = FakeChromium()

    @contextmanager
    def fake_sync_playwright():
        yield FakePlaywright()

    monkeypatch.setattr(render, "sync_playwright", fake_sync_playwright)
    with pytest.raises(RuntimeError, match="print failed"):
        to_pdf("<p>x</p>", tmp_path / "r.pdf")
    assert closed == [True]
