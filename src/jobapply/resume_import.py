"""履歷匯入：PDF 抽字、用模型整理成公版 Markdown、檢查有沒有偷加或漏掉內容。"""

import re
from collections import Counter
from itertools import groupby
from pathlib import Path

from pydantic import BaseModel, ConfigDict
from pypdf import PdfReader

from jobapply.guard import tokens
from jobapply.llm import LLM
from jobapply.resume_md import plain_text

# PDF 的 bullet 符號常被抽成私用區字元
_PRIVATE_USE = re.compile("[-]")

SYSTEM = """\
You convert text extracted from a resume PDF into a fixed Markdown format.

Format:
- `# ` followed by the person's name (first line).
- Contact details on the lines after the name, before the first `## ` heading.
- `## ` starts a section (Summary, Experience, Education, Technical Skills, ...).
- `### ` starts an item inside a section; put the date after the title with ` | `,
  e.g. `### Acme Robotics | Jan 2024 - Present`.
- `- ` starts a bullet. Any other line is plain text.

Example:

# Jane Doe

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

Keep the content VERBATIM: do not rewrite, translate, add or delete anything.
Only join sentences that were broken across lines, turn bullet symbols into `- `,
and attach dates to `###` headings with ` | `.
Return the whole resume as the `markdown` field.
"""


class MarkdownDoc(BaseModel):
    """給模型的 schema。"""

    model_config = ConfigDict(extra="forbid")

    markdown: str


class ImportResult(BaseModel):
    markdown: str
    added: list[str] = []  # Markdown 裡有、原文沒有的詞
    missing: list[str] = []  # 原文有、Markdown 裡沒有的詞


def _words(text: str) -> Counter[str]:
    """詞的出現次數：守衛的切詞，加上連續的非 ASCII 文數字字元（中文等）。"""
    words = Counter(token.lower() for token in tokens(text))
    for is_word, chars in groupby(text, key=lambda ch: ch.isalnum() and not ch.isascii()):
        if is_word:
            words["".join(chars).lower()] += 1
    return words


def pdf_text(path: str | Path) -> str:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(path)
    pages = (page.extract_text() or "" for page in PdfReader(path).pages)
    text = _PRIVATE_USE.sub("•", "\n".join(pages))
    if not text.strip():
        raise ValueError("PDF 抽不出任何文字（可能是掃描檔）")
    return text


def to_markdown(text: str, llm: LLM) -> ImportResult:
    if not text.strip():
        raise ValueError("沒有可整理的履歷文字")
    markdown = llm.complete(SYSTEM, text, MarkdownDoc).markdown
    original = _words(text)
    organized = _words(plain_text(markdown))
    return ImportResult(
        markdown=markdown,
        added=sorted((organized - original).elements()),
        missing=sorted((original - organized).elements()),
    )
