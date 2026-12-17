from citeindex.ingestion.pipelines.doc_type_judge import judge_document_type
from citeindex.ingestion.pipelines.frontmatter import rank_bibliographic_roles
from citeindex.ingestion.pipelines.identifiers import (
    analyze,
    page_zone,
    valid_issn,
    weighted_type,
    zone_bonus,
)


def block(page, text):
    return dict(id=f"p{page}", physical_page_index=page-1, text=text)


def test_reference_ownership():
    refs = block(16, "8. References\nSmith (2010). ISBN 978-0-226-04120-9\nDOI: 10.1234/ref")
    imprint = block(20, "ISBN 978-953-307-503-7\nPublisher InTech\nPublished in print edition July, 2011")
    ranks = rank_bibliographic_roles([refs, imprint], 21)
    assert [r["page"] for r in ranks["imprint"]] == [20]
    assert not ranks["article_header"]
    assert judge_document_type([refs, imprint], page_count=21)["type"] == "book"


def test_checksums_and_capping():
    assert valid_issn("ISSN 0378-5955")
    assert not valid_issn("0378-5956")
    assert "ISBN" in analyze("ISBN 0-306-40615-2")["signals"]
    assert "ISBN" in analyze("ISBN 978-953-307-503-8")["invalid"]
    text = "ISBN 978-953-307-503-7\n"
    ranks = rank_bibliographic_roles([block(1, text), block(2, text * 5)], 2)
    assert ranks["imprint"][0]["score"] == ranks["imprint"][1]["score"]


def test_header_and_cited_doi():
    body = block(400, "Jones (2008). Journal 32(3), 303–311. doi:10.1111/example")
    assert judge_document_type([body], page_count=900)["type"] == "book"
    article = block(1, "DOI: 10.1234/example.\nISSN 0378-5955\nVol. 8, No. 2\nAbstract")
    result = judge_document_type([article], page_count=10)
    assert result["type"] == "paper"
    assert result["type_scores"]["paper"] >= 60


def test_default_cascade_uses_ranked_late_imprint(monkeypatch):
    from types import SimpleNamespace

    from citeindex.ingestion.pipelines import dspy_extract
    from citeindex.ingestion.pipelines.common import enrich_csl_with_citation_cascade

    blocks = [
        dict(block(1, "A Book Title"), max_font_size=30),
        block(8, "References\nISBN 978-0-226-04120-9"),
        block(12, "The degree of variation in the sample."),
        block(20, "ISBN 978-953-307-503-7\nPublisher InTech\nPublished in print edition July, 2011"),
        block(35, "Body text"),
    ]
    for b in blocks:
        b.setdefault("max_font_size", 10)
    calls = []

    def predict(signature):
        assert signature is dspy_extract.ExtractBookMetadata
        def extract(**kwargs):
            calls.append([b["id"] for b in kwargs["source_blocks"]])
            return SimpleNamespace(csl={}, field_evidence={})
        return extract

    monkeypatch.setattr(dspy_extract, "get_llm_model", lambda *args, **kwargs: None)
    monkeypatch.setattr(dspy_extract.dspy, "Predict", predict)
    result = enrich_csl_with_citation_cascade({}, "", None, 40, source_blocks=blocks)
    audit = result["_bibliographic_selection"]
    assert audit["locator_route"] == "python"
    assert audit["excluded_reference_pages"] == [8]
    assert "p20" in calls[0] and "p8" not in calls[0]
    assert result["ISBN"] == "978-953-307-503-7"
    assert result["publisher"] == "InTech"
    assert result["issued"] == {"date-parts": [[2011]]}


def test_competing_evidence_requests_model():
    from citeindex.ingestion.pipelines.dspy_extract import _python_locator_pages

    pages = [block(1, "5"), block(1, "Article title"),
             block(20, "Edited by J. Smith\nISBN 978-953-307-503-7\nPublisher InTech\nPublished in print edition July, 2011")]
    verdict = judge_document_type(pages, page_count=21)
    assert verdict["type"] == "chapter"
    assert _python_locator_pages(rank_bibliographic_roles(pages, 21), verdict) == ({}, "uncertain_document_type")


def test_same_isbn_in_imprint_and_suggested_citation():
    from citeindex.ingestion.pipelines.pdf_recovery import discover

    blocks = [block(20, "ISBN 978-953-307-503-7\nPublisher InTech\nSmith (2011). ISBN: 978-953-307-503-7")]
    _, _, proposals, _ = discover(blocks)
    assert {value for value, _ in proposals["ISBN"]} == {"978-953-307-503-7"}


def test_zone_boundaries_and_overlap():
    assert page_zone(10, 100) == "front"
    assert zone_bonus(10, 100) == 15
    assert page_zone(11, 100) == "body"
    assert zone_bonus(11, 100) == 0
    assert page_zone(95, 100) == "body"
    assert page_zone(96, 100) == "back"
    assert zone_bonus(96, 100) == 12
    assert zone_bonus(16, 21) == 0
    assert zone_bonus(17, 21) == 12
    assert zone_bonus(8, 12) == 15
    assert zone_bonus(11, 12) == 12
    assert zone_bonus(1, 4) == 15


def test_position_bonus_for_page_roles():
    isbn = "ISBN 978-953-307-503-7"
    ranks = rank_bibliographic_roles([block(3, isbn), block(50, isbn)], 100)
    assert ranks["imprint"][0]["page"] == 3
    assert ranks["imprint"][0]["score"] == 45
    assert ranks["imprint"][0]["features"]["preferred_zone"] == 15
    assert ranks["imprint"][1]["score"] == 30
    late = rank_bibliographic_roles([block(16, isbn), block(20, isbn)], 21)
    assert late["imprint"][0]["page"] == 20
    assert late["imprint"][0]["score"] == 42
    assert late["imprint"][1]["score"] == 30


def test_extended_title_page_front_bonus():
    blocks = [dict(block(8, "Book Title"), max_font_size=30),
              dict(block(30, "Body"), max_font_size=10),
              dict(block(31, "Body"), max_font_size=10),
              block(1, "Cover")]
    ranks = rank_bibliographic_roles(blocks, 50)
    assert ranks["title_page"][0]["page"] == 8
    assert ranks["title_page"][0]["features"]["early_page"] == 2


def test_position_bonus_never_rescues_cited_or_reference_pages():
    refs = block(20, "References\nSmith (2010). ISBN 978-0-226-04120-9")
    ranks = rank_bibliographic_roles(
        [dict(block(1, "Title"), max_font_size=24), refs], 21)
    assert not ranks["imprint"]
    cited = block(2, "Smith (2010). ISBN 978-0-226-04120-9")
    ranks = rank_bibliographic_roles(
        [dict(block(1, "Title"), max_font_size=24), cited], 21)
    assert not ranks["imprint"]


def test_position_bonus_for_type_scores_and_cap():
    front = weighted_type([block(2, "ISBN 978-953-307-503-7")], 100)
    body = weighted_type([block(50, "ISBN 978-953-307-503-7")], 100)
    assert front[0]["book"] == 45
    assert body[0]["book"] == 30
    front_doi = weighted_type([block(1, "DOI: 10.1234/example")], 100)
    body_doi = weighted_type([block(50, "DOI: 10.1234/example")], 100)
    assert front_doi[0]["paper"] == 40
    assert body_doi[0]["paper"] == 25
    capped = weighted_type([block(
        2, "ISBN 978-953-307-503-7\nPublisher: InTech\nPublished in print edition July, 2011")], 100)
    assert capped[0]["book"] == 95
    _, winner, margin, proof, _ = weighted_type(
        [block(50, "ISBN 978-953-307-503-7"), block(2, "ISBN 978-953-307-503-7")], 100)
    assert winner == "book" and margin == 45
    isbn = next(item for item in proof if item["signal"] == "ISBN")
    assert isbn["block_id"] == "p2" and isbn["zone"] == "front"


def test_same_page_cooccurrence_bonus():
    paired = rank_bibliographic_roles(
        [block(3, "ISBN 978-953-307-503-7\nPublisher: InTech")], 100)["imprint"][0]
    single = rank_bibliographic_roles(
        [block(3, "ISBN 978-953-307-503-7")], 100)["imprint"][0]
    assert paired["features"]["same_page_combo"] == 10
    assert paired["score"] == 90
    assert "same_page_combo" not in single["features"]
    assert single["score"] == 45
    article = rank_bibliographic_roles(
        [block(2, "DOI: 10.1234/example\nISSN 0378-5955")], 100)["article_header"][0]
    assert article["features"]["same_page_combo"] == 10
    assert article["score"] == 67
    assert weighted_type([block(
        2, "DOI: 10.1234/example\nISSN 0378-5955")], 100)[0]["paper"] == 70
    body = weighted_type([block(
        50, "ISBN 978-953-307-503-7\nPublisher: InTech\nPublished in print edition July, 2011")], 100)
    assert body[0]["book"] == 65


def test_front_identifier_sets_high_confidence_type():
    verdict = judge_document_type([block(2, "ISBN 978-953-307-503-7")], page_count=100)
    assert verdict["type"] == "book"
    assert verdict["confidence"] == 0.9
    assert verdict["type_scores"]["book"] == 45


def test_modern_length_prior_is_bounded_and_ignores_explicit_scope():
    from citeindex.ingestion.pipelines.identifiers import page_length_adjustments

    assert page_length_adjustments(25)["book"] == -6
    assert page_length_adjustments(100)["chapter"] == -6
    assert page_length_adjustments(9_999)["book"] == 10
    assert not any(page_length_adjustments(100, scoped=True).values())
    assert judge_document_type([block(1, "Unlabelled text")], page_count=200, modern=True)["type"] == "unknown"


def test_modern_long_chapter_retains_its_score():
    blocks = [block(1, "Chapter 3\nDOI: 10.1234/example\nHow to cite\nISBN 978-953-307-503-7")]
    old, *_ = weighted_type(blocks, 75)
    modern, *_ = weighted_type(blocks, 75, modern=True)
    assert old["chapter"] == 0
    assert modern["chapter"] >= 40


def test_modern_reference_continuation_page_does_not_vote_for_article():
    refs = block(481, "\n".join(f"[{i}]Smith et al. (2020) Example" for i in range(10))
                 + "\nJournal Vol. 8, No. 2\nDOI: 10.1234/example")
    cover = block(1, "Example title\nISBN 978-953-307-503-7\nPublisher Example Press")
    scores, winner, _, _, ignored = weighted_type([cover, refs], 500, modern=True)
    assert refs["id"] in ignored
    assert scores["paper"] == 0
    assert winner == "book"


def test_length_ablation_keeps_evidence_and_scope_fixed():
    blocks = [block(1, "ISBN 978-953-307-503-7\nPublisher Example Press")]
    scores = {
        mode: weighted_type(blocks, 25, modern=True, length_policy=mode)[0]["book"]
        for mode in ("none", "soft", "hard50")
    }
    assert scores["none"] > 40
    assert scores["soft"] == scores["none"] - 6
    assert scores["hard50"] == 0
    assert weighted_type(blocks, 25, modern=True, scoped=True, length_policy="hard50")[0]["book"] == scores["none"]


def test_hard_length_ablation_blocks_long_article_opening_label():
    blocks = [block(1, "Original Article\nDOI: 10.1234/example\nAbstract")]
    assert judge_document_type(blocks, page_count=75, modern=True, length_policy="none")["type"] == "paper"
    assert judge_document_type(blocks, page_count=75, modern=True, length_policy="hard50")["type"] == "unknown"
