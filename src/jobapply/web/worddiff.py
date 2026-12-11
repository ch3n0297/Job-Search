"""字詞比對：只用來在畫面上標出改寫刪掉與新增的字詞。"""

import re
from itertools import groupby

Piece = tuple[str, str]

_TOKEN = re.compile(r"\s+|[一-鿿]|[^\s一-鿿]+")


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text)


def _common_words(old: list[str], new: list[str]) -> tuple[set[int], set[int]]:
    """最長共同子序列；回傳兩邊各自留下來的詞的位置。"""
    table = [[0] * (len(new) + 1) for _ in range(len(old) + 1)]
    for i in range(len(old) - 1, -1, -1):
        for j in range(len(new) - 1, -1, -1):
            if old[i] == new[j]:
                table[i][j] = table[i + 1][j + 1] + 1
            else:
                table[i][j] = max(table[i + 1][j], table[i][j + 1])
    kept_old: set[int] = set()
    kept_new: set[int] = set()
    i = j = 0
    while i < len(old) and j < len(new):
        if old[i] == new[j]:
            kept_old.add(i)
            kept_new.add(j)
            i += 1
            j += 1
        elif table[i + 1][j] >= table[i][j + 1]:
            i += 1
        else:
            j += 1
    return kept_old, kept_new


def _pieces(tokens: list[str], kept: set[int], mark: str) -> list[Piece]:
    kinds = ["same" if token.isspace() or i in kept else mark for i, token in enumerate(tokens)]
    # 夾在兩個同樣標記的詞中間的空白跟著標，畫面上才是連續的一段
    for i in range(1, len(tokens) - 1):
        if tokens[i].isspace() and kinds[i - 1] == mark and kinds[i + 1] == mark:
            kinds[i] = mark
    return [
        (kind, "".join(tokens[i] for i, _ in group))
        for kind, group in groupby(enumerate(kinds), key=lambda pair: pair[1])
    ]


def word_diff(before: str, after: str) -> tuple[list[Piece], list[Piece]]:
    old = _tokens(before)
    new = _tokens(after)
    words_old = [(i, t) for i, t in enumerate(old) if not t.isspace()]
    words_new = [(i, t) for i, t in enumerate(new) if not t.isspace()]
    kept_old, kept_new = _common_words([t for _, t in words_old], [t for _, t in words_new])
    return (
        _pieces(old, {words_old[k][0] for k in kept_old}, "del"),
        _pieces(new, {words_new[k][0] for k in kept_new}, "add"),
    )
