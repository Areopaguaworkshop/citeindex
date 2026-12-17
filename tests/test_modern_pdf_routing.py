"""Modern PDF routing: scope, standards/issues, conflict reread, and title leaves."""

from types import SimpleNamespace

from citeindex.ingestion.models import IngestionConfig
from citeindex.ingestion.pipelines import dspy_extract
from citeindex.ingestion.pipelines.doc_type_judge import judge_document_type
from citeindex.ingestion.pipelines.identifiers import (
    detect_file_scope,
    weighted_type,
)


def block(page, text, **extra):
    return {"id": f"p{page}_{abs(hash(text)) % 100000}",
            "physical_page_index": page - 1, "text": text, **extra}


def rankings(**overrides):
    base = {role: [] for role in (
        "title_page", "cover", "imprint", "contents", "article_header",
        "chapter_opening", "colophon", "thesis_title", "thesis_approval",
        "thesis_copyright")}
    base.update(overrides)
    return base


def test_scope_detection_explicit_repository_bundle_and_pagination():
    assert detect_file_scope([block(1, "Title")], 10, explicit_pages=True)["scope"] == "excerpt"

    repo = [block(1, "Institutional Repository\nAccepted manuscript\nThis is the author accepted version")]
    scope = detect_file_scope(repo, 10)
    assert scope["scope"] == "repository"
    assert scope["repository_pages"] == [1]

    issue = [
        block(1, "Official Gazette\nVol. 12, No. 4\nContents"),
        block(2, "Abstract\nResearch article\nDOI: 10.1234/x1\nISSN 1234-5678"),
        block(10, "Abstract\nResearch article\nDOI: 10.1234/x2\nISSN 1234-5678"),
    ]
    scope = detect_file_scope(issue, 20)
    assert scope["scope"] == "bundle"
    assert scope["bundle_kind"] == "issue"
    assert scope["length_prior_zero"] is True

    restarted = [
        block(1, "First work", printed_page_label="1"),
        block(2, "Second page", printed_page_label="2"),
        block(3, "Third page", printed_page_label="3"),
        block(4, "Next work", printed_page_label="1"),
        block(5, "Next page", printed_page_label="2"),
        block(6, "Another", printed_page_label="1"),
    ]
    assert detect_file_scope(restarted, 6)["signals"]["page_number_restarts"] >= 2


def test_modern_categories_cover_standard_report_and_issue():
    standard = block(
        1,
        "ISO 9001:2015\nQuality management systems\n"
        "International Organization for Standardization\nEdition 2.0",
    )
    verdict = judge_document_type([standard], page_count=40, modern=True)
    assert verdict["type"] == "standard"
    assert verdict["confidence"] == 0.9

    report = block(1, "Technical report 2026-03\nOECD\nAnnual report\nIssuing body")
    verdict = judge_document_type([report], page_count=80, modern=True)
    assert verdict["type"] == "report"
    assert verdict["confidence"] == 0.9

    issue = [
        block(1, "Official Gazette\nVol. 12, No. 4\nContents"),
        block(2, "Abstract\nResearch article\nDOI: 10.1234/x1\nISSN 1234-5678"),
        block(10, "Abstract\nResearch article\nDOI: 10.1234/x2\nISSN 1234-5678"),
    ]
    verdict = judge_document_type(issue, page_count=20, modern=True)
    assert verdict["type"] == "issue"
    assert verdict["confidence"] == 0.9


def test_modern_scope_neutralizes_length_prior_and_legacy_is_unchanged():
    page = block(1, "Unlabelled text")
    assert weighted_type([page], 200, modern=True)[0]["book"] == 0
    assert judge_document_type([page], page_count=200)["type"] == "book"
    # An explicit excerpt must not receive a book length bonus.
    scope = detect_file_scope([page], 200, explicit_pages=True)
    scores, *_ = weighted_type([page], 200, modern=True, scoped=True, scope_info=scope)
    assert scores["book"] == 0


def test_modern_python_locator_routes_report_standard_issue_and_chapter():
    ranks = rankings(
        title_page=[{"page": 1, "score": 12}],
        imprint=[{"page": 2, "score": 8}],
        chapter_opening=[{"page": 3, "score": 9}],
        contents=[{"page": 4, "score": 10}],
    )
    for kind in ("report", "standard"):
        selected, reason = dspy_extract._python_locator_pages(
            ranks, {"type": kind, "confidence": 0.9, "evidence": []}, modern=True)
        assert reason is None
        assert selected == {"title_page": 1, "imprint": 2}

    selected, reason = dspy_extract._python_locator_pages(
        ranks, {"type": "issue", "confidence": 0.9, "evidence": []}, modern=True)
    assert reason is None
    assert selected == {"title_page": 1, "imprint": 2, "contents": 4}

    selected, reason = dspy_extract._python_locator_pages(
        ranks, {"type": "chapter", "confidence": 0.9, "evidence": []}, modern=True)
    assert reason is None
    assert selected == {"chapter_opening": 3, "imprint": 2}

    # Legacy keeps the chapter restriction.
    assert dspy_extract._python_locator_pages(
        ranks, {"type": "chapter", "confidence": 0.9, "evidence": []}
    ) == ({}, "document_type_requires_review")


def test_modern_locator_passes_hypotheses_and_rereads_once(monkeypatch):
    blocks = [block(1, "Book Title"), block(2, "Body page"), block(3, "More body")]
    calls = []

    # Use stable block id rather than relying on hash().
    blocks[0] = {"id": "p1", "physical_page_index": 0, "text": "Book Title"}
    def predict_stable(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return SimpleNamespace(
                document_type="unknown", type_evidence=[], selected_pages=[],
                uncertain=True, decision_reason="competing hypotheses",
            )
        return SimpleNamespace(
            document_type="book",
            type_evidence=[{"block_id": "p1", "quote": "Book Title"}],
            selected_pages=[{"page": 1, "role": "title_page",
                             "block_id": "p1", "quote": "Book Title"}],
            uncertain=False, decision_reason="title page resolves the conflict",
        )

    monkeypatch.setattr(dspy_extract.dspy, "Predict", lambda signature: predict_stable)
    config = IngestionConfig(evidence_window="hybrid", modern_pdf_routing=True)
    selected, audit = dspy_extract.locate_bibliographic_pages(blocks, 3, config, None, "book")
    assert [block["id"] for block in selected] == ["p1"]
    assert audit["document_type"] == "book"
    assert audit["status"] == "selected"
    assert audit["locator_calls"] == 2
    assert audit["reread"] is True
    assert audit["hypotheses"]
    assert calls[0]["reread"] is False and calls[1]["reread"] is True
    assert "hypotheses" in calls[0] and "scope" in calls[0]


def test_modern_locator_marks_persistent_uncertainty(monkeypatch):
    blocks = [block(1, "Unclear text"), block(2, "More unclear text")]
    calls = []

    def predict(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            document_type="unknown", type_evidence=[], selected_pages=[],
            uncertain=True, decision_reason="cannot resolve",
        )

    monkeypatch.setattr(dspy_extract.dspy, "Predict", lambda signature: predict)
    config = IngestionConfig(evidence_window="hybrid", modern_pdf_routing=True)
    _, audit = dspy_extract.locate_bibliographic_pages(blocks, 5, config, None, "book")
    assert audit["document_type"] == "unknown"
    assert audit["status"] == "needs_review"
    assert audit["uncertainty"] == "model_reported_uncertainty"
    assert audit["locator_calls"] == 2


def test_title_leaf_reconstructs_adjacent_lines_and_splits_subtitle():
    blocks = [
        block(1, "An Atlas of", max_font_size=21),
        block(1, "Imaginary Estuaries: A Survey", max_font_size=21),
        block(1, "by Ada Lee", max_font_size=12),
        block(1, "Example Press", max_font_size=11),
    ]
    selection = {"selected_pages": [{"page": 1, "role": "title_page"}]}
    candidate = dspy_extract._title_leaf_candidate(blocks, selection)
    assert candidate is not None
    assert candidate["title"] == "An Atlas of Imaginary Estuaries"
    assert candidate["subtitle"] == "A Survey"
    assert [span["block_id"] for span in candidate["spans"]] == [
        blocks[0]["id"], blocks[1]["id"]]
    assert candidate["support"]["locator"]["physical_page_index"] == 0


def test_modern_extraction_reconstructs_multiline_title_with_exact_spans(monkeypatch):
    blocks = [
        {"id": "p1_a", "physical_page_index": 0, "text": "An Atlas of", "max_font_size": 26},
        {"id": "p1_b", "physical_page_index": 0, "text": "Imaginary Estuaries", "max_font_size": 26},
        {"id": "p2_a", "physical_page_index": 1,
         "text": "ISBN 978-953-307-503-7\nPublished by Example Press", "max_font_size": 11},
    ]
    selection = {
        "document_type": "book", "status": "selected", "locator_route": "python",
        "selected_pages": [{"page": 1, "role": "title_page"}, {"page": 2, "role": "imprint"}],
        "type_evidence": [{"block_id": "p1_a", "quote": "An Atlas of"}],
        "python_page_rankings": {
            "title_page": [{"page": 1, "score": 12}],
            "cover": [], "imprint": [{"page": 2, "score": 8}], "contents": [],
            "article_header": [], "chapter_opening": [], "colophon": [],
            "thesis_title": [], "thesis_approval": [], "thesis_copyright": [],
        },
    }

    def fake_locate(blocks_arg, total_pages, config, lm, doc_type):
        return blocks, selection

    def predict(signature):
        assert signature is dspy_extract.ExtractBookMetadata

        def extract(**kwargs):
            return SimpleNamespace(
                csl={"title": "An Atlas of"},
                field_evidence={"title": {"block_id": "p1_a", "quote": "An Atlas of"}},
            )
        return extract

    monkeypatch.setattr(dspy_extract, "locate_bibliographic_pages", fake_locate)
    monkeypatch.setattr(dspy_extract, "get_llm_model", lambda *a, **k: None)
    monkeypatch.setattr(dspy_extract.dspy, "Predict", predict)
    result = dspy_extract._run_dspy_extraction(
        "", "book", config=IngestionConfig(evidence_window="hybrid", modern_pdf_routing=True),
        source_blocks=blocks, total_pages=10,
    )
    assert result["title"] == "An Atlas of Imaginary Estuaries"
    assert [span["block_id"] for span in result["_field_evidence"]["title"]["spans"]] == [
        "p1_a", "p1_b"]
    comparison = result["_bibliographic_selection"]["title_comparison"]
    assert comparison["reason"] == "multiline_title_completion"


def test_modern_issue_selection_uses_issue_signature(monkeypatch):
    blocks = [{"id": "p1", "physical_page_index": 0, "text": "Gazette masthead"}]

    def fake_locate(blocks_arg, total_pages, config, lm, doc_type):
        return blocks, {
            "document_type": "document", "status": "selected", "locator_route": "python",
            "selected_pages": [{"page": 1, "role": "title_page"}],
            "type_evidence": [{"block_id": "p1", "quote": "Gazette masthead"}],
            "python_page_rankings": {},
        }

    seen = []

    def predict(signature):
        seen.append(signature)

        def extract(**kwargs):
            return SimpleNamespace(csl={"title": "Gazette masthead"}, field_evidence={
                "title": {"block_id": "p1", "quote": "Gazette masthead"}})
        return extract

    monkeypatch.setattr(dspy_extract, "locate_bibliographic_pages", fake_locate)
    monkeypatch.setattr(dspy_extract, "get_llm_model", lambda *a, **k: None)
    monkeypatch.setattr(dspy_extract.dspy, "Predict", predict)
    result = dspy_extract._run_dspy_extraction(
        "", "book", config=IngestionConfig(evidence_window="hybrid", modern_pdf_routing=True),
        source_blocks=blocks, total_pages=2,
    )
    assert seen and seen[0] is dspy_extract.ExtractIssueMetadata
    assert result.get("type") == "document"


def test_conference_contribution_has_dedicated_score_and_extractor():
    from citeindex.ingestion.pipelines.doc_type_judge import judge_document_type

    blocks = [{"id": "p1", "physical_page_index": 0,
               "text": "Conference Paper\nInternational Symposium\nExample contribution\n"
                       "DOI: 10.1234/example\nAbstract\nSource evidence."}]
    verdict = judge_document_type(blocks, page_count=24, modern=True)
    assert verdict["type"] == "paper-conference"
    selected, _ = dspy_extract._python_locator_pages(
        {"article_header": [{"page": 1, "score": 20}]}, verdict, modern=True,
    )
    assert selected == {"article_header": 1}
    assert dspy_extract._PDF_EXTRACTION_SIGNATURES["paper-conference"] is dspy_extract.ExtractConferenceMetadata

    proceedings = [{"id": "p1", "physical_page_index": 0,
                     "text": "Proceedings of the International Symposium\nISBN 978-953-307-503-7"}]
    assert judge_document_type(proceedings, page_count=254, modern=True)["type"] != "paper-conference"


def test_family_first_byline_stops_title_without_font_sizes():
    blocks = [block(1, "印刷证据与现代研究图书馆"), block(1, "林文清"), block(1, "第一版")]
    selection = {"selected_pages": [{"page": 1, "role": "title_page"}]}
    candidate = dspy_extract._title_leaf_candidate(
        blocks, selection, [{"family": "林", "given": "文清"}])
    assert candidate["title"] == blocks[0]["text"]
    assert len(candidate["spans"]) == 1


def test_clipped_title_needs_edge_and_two_distinct_confirming_pages():
    title = "La bibliothèque modern"
    first = block(1, title, bbox=[10, 20, 601, 40], page_size=[595, 842])
    evidence = {"block_id": first["id"], "quote": title}
    blocks = [first, block(2, title + "e · 2", reading_order=0)]
    recover = dspy_extract._clipped_title_candidate
    assert recover(title, evidence, blocks) is None
    blocks.append(block(3, title + "e · 3", reading_order=0))
    value, support = recover(title, evidence, blocks)
    assert value == support["quote"] == title + "e"
    assert support["block_id"] == blocks[1]["id"]
    first["bbox"][2] = 450
    assert recover(title, evidence, blocks) is None


def test_chinese_report_type_label_is_not_joined_to_title():
    blocks = [block(1, "区域档案中的开放元数据"), block(1, "研究报告")]
    selection = {"selected_pages": [{"page": 1, "role": "title_page"}]}
    candidate = dspy_extract._title_leaf_candidate(blocks, selection)
    assert candidate["title"] == "区域档案中的开放元数据"
    for label in ("研究报告", "技術報告"):
        assert dspy_extract._rejected_title_block(block(1, label))
        assert not dspy_extract._rejected_title_block(block(1, "中国经济" + label))
