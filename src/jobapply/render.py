"""履歷 Markdown 轉排好版的 HTML，再用 Chromium 印成 A4 PDF。"""

from html import escape
from pathlib import Path

from markdown_it import MarkdownIt
from markdown_it.token import Token
from playwright.sync_api import sync_playwright

_DATE_SEPARATOR = " | "

_STYLE = """
@page { size: A4; margin: 10mm 12mm; }
body {
  font-family: -apple-system, "Helvetica Neue", Arial, sans-serif;
  font-size: 9pt;
  line-height: 1.2;
  color: #000;
}
h1 { text-align: center; font-size: 15pt; margin: 0; }
h1 + p { text-align: center; margin: 0 0 2pt; }
h2 {
  text-transform: uppercase;
  font-size: 10pt;
  border-bottom: 1px solid #000;
  margin: 4pt 0 1pt;
}
h3 {
  display: flex;
  justify-content: space-between;
  font-size: 9.5pt;
  margin: 2pt 0 0;
}
h3 .date { font-weight: normal; }
p { margin: 1pt 0; }
ul { margin: 1pt 0; padding-left: 14pt; }
li { margin: 0; }
"""


def _wrap_date(md: MarkdownIt, token: Token) -> None:
    what, sep, date = token.content.rpartition(_DATE_SEPARATOR)
    if not sep:
        return
    html = (
        f'<span class="what">{md.renderInline(what)}</span>'
        f'<span class="date">{md.renderInline(date)}</span>'
    )
    token.children = [Token("html_inline", "", 0, content=html)]


def _title(tokens: list[Token]) -> str:
    for i, token in enumerate(tokens):
        if token.type == "heading_open" and token.tag == "h1":
            return tokens[i + 1].content
    return ""


def to_html(md: str) -> str:
    parser = MarkdownIt("commonmark", {"html": False})
    tokens = parser.parse(md)
    for i, token in enumerate(tokens):
        if token.type == "heading_open" and token.tag == "h3":
            _wrap_date(parser, tokens[i + 1])
    body = parser.renderer.render(tokens, parser.options, {})
    return (
        "<!doctype html>\n"
        '<html><head><meta charset="utf-8">'
        f"<title>{escape(_title(tokens))}</title>"
        f"<style>{_STYLE}</style></head>\n"
        f"<body>\n{body}</body></html>\n"
    )


def to_pdf(html: str, path: str | Path) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            page = browser.new_page()
            page.set_content(html)
            page.pdf(path=str(out), format="A4", print_background=True)
        finally:
            browser.close()
    return out
