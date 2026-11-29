"""Filename author heuristics must not turn a title word into an author."""

from __future__ import annotations

from citeindex.ingestion.pipelines.common import parse_author_from_filename


def test_yearless_title_word_is_not_an_author():
    assert parse_author_from_filename("Zhuangzi-sample.pdf") is None
    assert parse_author_from_filename("Analects-translation.pdf") is None


def test_author_year_title_still_parses():
    assert parse_author_from_filename("Chatonnet-2023-Syriac-World-Search.pdf") == {
        "family": "Chatonnet",
        "literal": "Chatonnet",
    }


def test_chinese_author_year_still_parses():
    assert parse_author_from_filename("张三-2023-书名.pdf") == {
        "family": "张三",
        "literal": "张三",
    }
