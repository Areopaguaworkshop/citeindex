"""Locator role selection for books, theses, covers, and multilingual pages."""

from types import SimpleNamespace

from citeindex.ingestion.models import IngestionConfig
from citeindex.ingestion.pipelines import dspy_extract
from citeindex.ingestion.pipelines.frontmatter import rank_bibliographic_roles


def _rankings(**overrides):
    base = {
        "title_page": [], "cover": [], "imprint": [], "contents": [],
        "article_header": [], "chapter_opening": [], "colophon": [],
        "thesis_title": [], "thesis_approval": [], "thesis_copyright": [],
    }
    base.update(overrides)
    return base


def test_python_locator_selects_book_cover_title_imprint_and_colophon():
    selected, reason = dspy_extract._python_locator_pages(_rankings(
        cover=[{"page": 1, "score": 12}],
        title_page=[{"page": 2, "score": 12}],
        imprint=[{"page": 3, "score": 12}],
        colophon=[{"page": 20, "score": 12}],
    ), {"type": "book", "confidence": 0.95, "evidence": []})
    assert reason is None
    assert selected == {"cover": 1, "title_page": 2, "imprint": 3, "colophon": 20}


def test_python_locator_uses_strong_cover_when_title_page_missing():
    selected, reason = dspy_extract._python_locator_pages(_rankings(
        cover=[{"page": 1, "score": 12}],
        imprint=[{"page": 3, "score": 12}],
    ), {"type": "book", "confidence": 0.95, "evidence": []})
    assert reason is None
    assert selected == {"cover": 1, "imprint": 3}

    selected, reason = dspy_extract._python_locator_pages(_rankings(
        cover=[{"page": 1, "score": 8}],
    ), {"type": "book", "confidence": 0.95, "evidence": []})
    assert selected == {} and reason == "weak_title_page_evidence"


def test_python_locator_thesis_uses_two_page_budget_and_prefers_approval():
    selected, reason = dspy_extract._python_locator_pages(_rankings(
        title_page=[{"page": 1, "score": 12}],
        thesis_approval=[{"page": 3, "score": 15}],
        thesis_copyright=[{"page": 2, "score": 15}],
        imprint=[{"page": 4, "score": 20}],
    ), {"type": "thesis", "confidence": 0.95, "evidence": []})
    assert reason is None
    assert selected == {"title_page": 1, "thesis_approval": 3}

    selected, reason = dspy_extract._python_locator_pages(_rankings(
        title_page=[{"page": 1, "score": 12}],
        thesis_copyright=[{"page": 2, "score": 15}],
        imprint=[{"page": 4, "score": 20}],
    ), {"type": "thesis", "confidence": 0.95, "evidence": []})
    assert reason is None
    assert selected == {"title_page": 1, "thesis_copyright": 2}


def test_thesis_competing_approval_pages_fall_back():
    selected, reason = dspy_extract._python_locator_pages(_rankings(
        title_page=[{"page": 1, "score": 12}],
        thesis_approval=[{"page": 3, "score": 15}, {"page": 4, "score": 14}],
    ), {"type": "thesis", "confidence": 0.95, "evidence": []})
    assert selected == {}
    assert reason == "competing_thesis_approval_pages"


def test_llm_selected_pages_deduplicates_and_caps_thesis_at_two():
    items = [
        {"page": 1, "role": "title_page"},
        {"page": 2, "role": "copyright page"},
        {"page": 3, "role": "approval page"},
        {"page": 3, "role": "committee page"},
    ]
    result = dspy_extract._normalise_selected_pages(items, "thesis")
    assert [item["page"] for item in result] == [1, 3]
    assert result[1]["role"] == "approval page"


def test_multilingual_locator_cues_for_thesis_and_colophon():
    for approval in (
        "APPROVAL PAGE\nCommittee: Dr. A. Supervisor\nDegree: Doctor of Philosophy",
        "学位论文答辩委员会\n指导教师：张三",
        "論文答辯委員會\n指導教師：山田",
        "학위논문 심사위원\n지도교수",
        "審査委員\n指導教員",
        "PAGE D'APPROBATION\nDirecteur de thèse: Dr. A",
        "Genehmigungsseite\nBetreuer: Prof. Dr. B",
        "Página de aprobación\nDirector de tesis: Dr. C",
        "Страница утверждения\nНаучный руководитель: д-р D",
    ):
        ranks = rank_bibliographic_roles([
            {"physical_page_index": 0, "text": "Thesis Title", "max_font_size": 24},
            {"physical_page_index": 2, "text": approval, "max_font_size": 11},
        ], 20)
        assert ranks["thesis_approval"], approval
        assert ranks["thesis_approval"][0]["page"] == 3

    for colophon in (
        "奥付 発行所", "刊記 牌記", "판권 간기", "Colophon\nPrinted by Example Press",
    ):
        ranks = rank_bibliographic_roles([
            {"physical_page_index": 19, "text": colophon, "max_font_size": 11},
        ], 20)
        assert ranks["colophon"], colophon
        assert ranks["colophon"][0]["page"] == 20


def test_locator_window_pulls_in_strong_thesis_approval_page(monkeypatch):
    blocks = [
        {"id": f"p{i}", "text": ("Thesis Title" if i == 1 else "Body page filler."),
         "physical_page_index": i - 1}
        for i in range(1, 21)
    ]
    blocks[9]["text"] = "APPROVAL PAGE\nCommittee: Dr. A. Supervisor\nDegree: PhD"
    seen = []

    def predict(**kwargs):
        seen.extend(kwargs["page_blocks"])
        return SimpleNamespace(document_type="thesis", type_evidence=[], selected_pages=[])

    monkeypatch.setattr(dspy_extract.dspy, "Predict", lambda *args: predict)
    dspy_extract.locate_bibliographic_pages(blocks, 20, IngestionConfig(), None, "thesis")
    assert 10 in {block["page"] for block in seen}


def test_byline_recovery_accepts_cover_and_thesis_title_roles():
    blocks = [{"id": "b", "physical_page_index": 0, "text": "Ada Lee John Wu"}]
    names = [{"given": "Ada", "family": "Lee"}, {"literal": "John Wu"}]
    spans = [
        {"block_id": "b", "quote": "Ada Lee"},
        {"block_id": "b", "quote": "John Wu"},
    ]
    for role in ("cover", "thesis_title"):
        route = {"selected_pages": [{"page": 1, "role": role}]}
        recovered = dspy_extract._pdf_byline_evidence(
            names, spans, blocks, route, blocks)
        assert recovered and recovered["quote"] == "Ada Lee John Wu"


def test_series_cover_yields_to_unique_title_leaf():
    blocks = [
        {"id": "p1_b1", "text": "FIELD ATLAS SERIES", "physical_page_index": 0, "max_font_size": 21},
        {"id": "p2_b1", "text": "An Atlas of Imaginary Estuaries",
         "physical_page_index": 1, "max_font_size": 21},
        {"id": "p2_b2", "text": "A Survey of Tidal Forms", "physical_page_index": 1, "max_font_size": 13},
    ]
    rankings = {"python_page_rankings": _rankings(
        cover=[{"page": 1, "score": 12}],
        title_page=[{"page": 1, "score": 11}, {"page": 2, "score": 11}],
    )}
    value, support = dspy_extract._series_cover_title_candidate(
        "FIELD ATLAS SERIES", {"block_id": "p1_b1"}, blocks, rankings,
    )
    assert value == "An Atlas of Imaginary Estuaries"
    assert support["spans"][0]["block_id"] == "p2_b1"

    blocks[2]["max_font_size"] = 21
    assert dspy_extract._series_cover_title_candidate(
        "FIELD ATLAS SERIES", {"block_id": "p1_b1"}, blocks, rankings,
    ) is None
