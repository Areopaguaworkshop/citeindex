import pymupdf

from citeindex.ingestion.citation_verification import evaluate_block_evidence
from citeindex.ingestion.pdf_classifier import classify_pdf
from citeindex.ingestion.pipelines.dspy_extract import (
    _deterministic_scan,
    _duplicate_subtitle,
    _edition_conflict,
)


def test_separate_pdf_byline():
    blocks = [{"id": str(i), "physical_page_index": 0, "text": text}
              for i, text in enumerate(["Pierre Mah´e", "University", "Liva Ralaivola",
                                       "School", "V´eronique Stoven", "Lab", "Jean-Philippe Vert"])]
    spans = [{"block_id": b["id"], "quote": b["text"]} for b in blocks[::2]]
    names = [{"given": first, "family": last} for first, last in [
        ("Pierre", "Mahé"), ("Liva", "Ralaivola"), ("Véronique", "Stoven"), ("Jean-Philippe", "Vert")]]
    assert evaluate_block_evidence("author", names, spans, blocks)[1] is None
    for invalid in [spans[::-1], spans[:-1]]:
        assert evaluate_block_evidence("author", names, invalid, blocks)[0] is None
    blocks[-1]["physical_page_index"] = 1
    assert evaluate_block_evidence("author", names, spans, blocks)[0] is None


def test_subtitle():
    assert _duplicate_subtitle(dict(title="文言文阅读知识积累", subtitle="知识积累"))
    assert _duplicate_subtitle(dict(title="Book: A History", subtitle="A History"))
    assert not _duplicate_subtitle(dict(title="The Knowledge Contract", subtitle="Politics and Paradigms"))
    assert not _duplicate_subtitle(dict(title="Earth", subtitle="artH"))


def test_late_marker():
    blocks = [{"physical_page_index": 19, "text": "How to cite this chapter:"}]
    assert 20 in _deterministic_scan(blocks)[1]
    assert 20 not in _deterministic_scan([])[1]


def test_quality(tmp_path):
    path = tmp_path / "toc.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((20, 30), "Introduction to the textbook " + "." * 110 + " 1")
        doc.save(path)
    assert classify_pdf(path).document_kind == "digital_pdf"


def test_edition_and_role():
    blocks = [{"id": "a", "physical_page_index": 3,
               "text": "主编龙小农\nCIP数据核字（2010）第241421号\n2011年2月第1版2012年再印"}]
    assert _edition_conflict({"issued": {"date-parts": [[2010]]}}, blocks)["page"] == 4
    assert not _edition_conflict({"issued": {"date-parts": [[2011]]}}, blocks)
    args = [{"literal": "龙小农"}], {"block_id": "a", "quote": "龙小农"}, blocks
    assert evaluate_block_evidence("author", *args)[1] == "wrong_role"
    assert evaluate_block_evidence("editor", *args)[1] is None


def test_recover_printed_imprint_and_biography():
    from types import SimpleNamespace

    from citeindex.ingestion.pipelines.pdf_recovery import recover

    blocks = [
        dict(id="toc", physical_page_index=2, text="About the Author ............... 1"),
        dict(id="bio", physical_page_index=7, text="About the Author\nJane Doe is a professor."),
        dict(id="isbn", physical_page_index=19, text="ISBN 978-953-307-503-7"),
        dict(id="pub", physical_page_index=19, text="Publisher InTech"),
        dict(id="date", physical_page_index=19, text="Published in print edition July, 2011"),
    ]
    record = {"title": "Book"}
    evidence = {}

    def predict(snippets, pages, fields):
        assert pages == [8]
        assert "author" in fields
        return SimpleNamespace(csl={"author": [{"literal": "Jane Doe"}]},
                               field_evidence={"author": {"block_id": "bio", "quote": "Jane Doe"}})

    audit = recover(blocks, record, evidence, {"title": 1}, {}, {}, {}, {}, .8, predict, [], None)
    assert audit["calls"] == 1 and "error" not in audit
    assert record["ISBN"] == "978-953-307-503-7"
    assert record["publisher"] == "InTech"
    assert record["issued"]["date-parts"] == [[2011]]
    assert record["author"][0]["literal"] == "Jane Doe"
    assert evidence["ISBN"]["locator"]["physical_page_index"] == 19


def test_edition_supersedes_cip_and_publisher_conflict_is_reviewed():
    from citeindex.ingestion.pipelines.pdf_recovery import recover

    blocks = [dict(id="a", physical_page_index=3,
                   text="CIP数据核字（2010）\n2011年2月第1版\nPublisher Other Press")]
    record = {"issued": {"date-parts": [[2010]]}, "publisher": "Example Press"}
    confidence = {}
    audit = recover(blocks, record, {}, confidence, {}, {}, {}, {}, .8, None, [],
                    _edition_conflict(record, blocks))
    assert record["issued"] == {"date-parts": [[2011]]}
    assert record["publisher"] == "Example Press"
    assert confidence["publisher"] == 0
    assert audit["changes"][0]["before"] == {"date-parts": [[2010]]}


def test_isbn_alone_triggers_recovery_and_invalid_checksum_is_rejected():
    from types import SimpleNamespace

    from citeindex.ingestion.pipelines.pdf_recovery import recover

    record = dict(title="Book", publisher="Press", issued={"date-parts": [[2011]]},
                  author=[{"literal": "Jane Doe"}])
    blocks = [dict(id="b", physical_page_index=19, text="ISBN 978-953-307-503-8")]

    def predict(snippets, pages, fields):
        return SimpleNamespace(csl={"ISBN": "978-953-307-503-8"},
                               field_evidence={"ISBN": {"block_id": "b", "quote": blocks[0]["text"]}})

    audit = recover(blocks, record, {}, dict.fromkeys(record, 1), {}, {}, {}, {}, .8, predict, [], None)
    assert audit["triggers"] == {"ISBN": "missing"}
    assert audit["recovery_pages"] == [20]
    assert audit["rejected"][0]["reason"] == "invalid_checksum"
    assert "ISBN" not in record


def test_references_cannot_supply_host_imprint():
    from citeindex.ingestion.pipelines.pdf_recovery import recover

    blocks = [dict(id="ref", physical_page_index=10,
                   text="References\nPublisher InTech\nISBN 978-953-307-503-7")]
    record = {}
    audit = recover(blocks, record, {}, {}, {}, {}, {}, {}, .8, None, [11], None)
    assert not record and audit["excluded_pages"] == [11]
    assert audit["candidate_pages"] == []


def test_pdf_byline_separator_recovery():
    from citeindex.ingestion.pipelines.dspy_extract import _pdf_byline_evidence

    names = [{"given": "Ada", "family": "Lee"}, {"literal": "John Wu"}]
    citation = {"block_id": "b", "quote": "Ada Lee John Wu"}
    selection = {"selected_pages": [{"page": 2, "role": "title_page"}]}

    def recover(text, source=citation, route=selection, suffix=""):
        blocks = [{"id": "b", "physical_page_index": 1, "text": text}]
        return _pdf_byline_evidence(names, source, blocks, route, [{**blocks[0], "text": text + suffix}])

    for text in ["Ada Lee and John Wu", "Ada Lee, John Wu", "Ada Lee、John Wu"]:
        assert recover(text)["quote"] == text
    for text in ["Edited by Ada Lee and John Wu", "John Wu and Ada Lee",
                 "Ada Lee, Jane Doe and John Wu", "Ada Lee and John Wu (eds.)"]:
        assert recover(text) is None
    text = "Ada Lee and John Wu"
    assert recover(text + "\nPolytechnic of Bari")["quote"] == text
    assert recover(text + "\nJane Doe") is None
    assert recover(text + " Polytechnic of Bari") is None
    spans = [{"block_id": "b", "quote": part} for part in ("Ada Lee", "John Wu")]
    assert recover(text, {"spans": spans})["quote"] == text
    assert recover(text, spans[::-1]) is None
    assert recover(text, [spans[0], {**spans[1], "block_id": "other"}]) is None
    assert recover(text, suffix=" and Jane Doe") is None
    assert recover(text, {**citation, "block_id": "other"}) is None
    assert recover(text, {**citation, "quote": "Ada Lee"}) is None
    assert recover(text, route={**selection, "excluded_reference_pages": [2]}) is None
    assert recover(text, route={"selected_pages": [{"page": 2, "role": "imprint"}]}) is None


def test_cjk_structured_byline_and_split_spans():
    from citeindex.ingestion.pipelines.dspy_extract import _pdf_byline_evidence

    blocks = [{"id": "b", "physical_page_index": 1, "text": "于永玉\u3000吴亚铃"}]
    names = [{"family": "于", "given": "永玉"}, {"family": "吴", "given": "亚铃"}]
    single, reason = evaluate_block_evidence(
        "author", names, {"block_id": "b", "quote": "于永玉\u3000吴亚铃"}, blocks)
    assert reason is None and single["quote"] == "于永玉\u3000吴亚铃"

    spans = [{"block_id": "b", "quote": "于永玉"}, {"block_id": "b", "quote": "吴亚铃"}]
    split, reason = evaluate_block_evidence("author", names, spans, blocks)
    assert reason is None and split["quote"] == "于永玉 吴亚铃"
    assert evaluate_block_evidence("author", names, spans[::-1], blocks)[0] is None

    route = {"selected_pages": [{"page": 2, "role": "title_page"}]}
    recovered = _pdf_byline_evidence(names, spans, blocks, route, blocks)
    assert recovered and recovered["quote"] == "于永玉\u3000吴亚铃"


def test_cjk_transliterated_given_family_name_is_supported():
    blocks = [{"id": "b", "physical_page_index": 0,
               "text": "[英] 威廉·哈维 著 田洺 译"}]
    names = [{"family": "哈维", "given": "威廉"}]
    evidence, reason = evaluate_block_evidence(
        "author", names, {"block_id": "b", "quote": "威廉·哈维 著"}, blocks)
    assert reason is None and evidence and evidence["quote"] == "威廉·哈维 著"

    blocks_middle_dot = [{"id": "b", "physical_page_index": 0,
                          "text": "威廉・哈维 著"}]
    evidence, reason = evaluate_block_evidence(
        "author", names, {"block_id": "b", "quote": "威廉・哈维 著"}, blocks_middle_dot)
    assert reason is None and evidence


def test_pdf_byline_locator_roles():
    from citeindex.ingestion.pipelines.dspy_extract import _is_byline_page

    for role in ("title", "title_page", "article_header", "Chapter-opening", "chapter opening/title",
                 "title and chapter opening", "chapter opening title and authorship"):
        assert _is_byline_page(role)
    for role in ("chapter running header with DOI", "article running header", "references",
                 "title in references", "book imprint", "chapter opening bibliography", ""):
        assert not _is_byline_page(role)
