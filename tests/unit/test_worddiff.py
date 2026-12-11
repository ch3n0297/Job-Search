import re

import pytest

from jobapply.web.worddiff import word_diff

SAMPLES = [
    ("Built APIs", "Built APIs"),
    ("alpha beta", "gamma delta"),
    ("", "something new"),
    ("something old", ""),
    ("", ""),
    ("Built APIs", "Built REST APIs"),
    ("用 Python 寫後端服務", "用 Go 寫後端與前端服務"),
    ("<script>alert(1)</script> & more", "<script>alert(2)</script> &amp; more"),
    ("a  b\n\nc", "a b\nc  d"),
]


def text(pieces):
    return "".join(part for _, part in pieces)


def words(pieces):
    return [
        word
        for kind, part in pieces
        if kind == "same"
        for word in re.findall(r"[一-鿿]|[^\s一-鿿]+", part)
    ]


@pytest.mark.parametrize(("before", "after"), SAMPLES)
def test_pieces_rebuild_both_texts(before, after):
    old, new = word_diff(before, after)
    assert text(old) == before
    assert text(new) == after


@pytest.mark.parametrize(("before", "after"), SAMPLES)
def test_each_side_only_has_its_own_marks(before, after):
    old, new = word_diff(before, after)
    assert all(kind in ("same", "del") for kind, _ in old)
    assert all(kind in ("same", "add") for kind, _ in new)


@pytest.mark.parametrize(("before", "after"), SAMPLES)
def test_same_words_match_in_order(before, after):
    old, new = word_diff(before, after)
    assert words(old) == words(new)


@pytest.mark.parametrize(("before", "after"), SAMPLES)
def test_whitespace_is_never_marked(before, after):
    old, new = word_diff(before, after)
    for kind, part in old + new:
        if kind != "same":
            assert part.strip()


def test_only_the_inserted_word_is_added():
    old, new = word_diff("Built APIs", "Built REST APIs")
    assert [piece for piece in old if piece[0] != "same"] == []
    assert [part for kind, part in new if kind == "add"] == ["REST"]


def test_identical_text_has_no_marks():
    old, new = word_diff("same text", "same text")
    assert old == [("same", "same text")]
    assert new == [("same", "same text")]


def test_completely_different_text_is_all_marked():
    old, new = word_diff("alpha", "beta")
    assert old == [("del", "alpha")]
    assert new == [("add", "beta")]


def test_empty_before_marks_everything_added():
    old, new = word_diff("", "new words")
    assert old == []
    assert new == [("add", "new words")]


def test_cjk_characters_are_separate_words():
    old, new = word_diff("寫後端", "寫前端")
    assert [part for kind, part in old if kind == "del"] == ["後"]
    assert [part for kind, part in new if kind == "add"] == ["前"]


def test_markup_is_kept_as_plain_text():
    old, _ = word_diff("<script>alert(1)</script> & x", "y")
    assert text(old) == "<script>alert(1)</script> & x"
