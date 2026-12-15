"""Phase 2 wiring tests: deterministic candidate merge in _run_dspy_extraction.

Window union, evidence-gated CIP/LoC seeding, watermark filtering, and the
seed-vs-LLM conflict audit. The LLM is monkeypatched exactly as in
tests/test_host_metadata_regressions.py.
"""

from types import SimpleNamespace

from citeindex.ingestion.models import IngestionConfig
from citeindex.ingestion.pipelines import dspy_extract

CIP_TEXT = (
    "图书在版编目（CIP）数据\n"
    "视觉SLAM十四讲：从理论到实践 / 高翔等著.—北京：电子工业出版社，2017.3\n"
    "ISBN 978-7-121-31104-8\n"
    "Ⅰ.①视… Ⅱ.①高… Ⅲ.①人工智能－视觉跟踪－研究 Ⅳ.①TP18\n"
    "中国版本图书馆CIP数据核字（2017）第053910号"
)


def _pages(n):
    return [{"id": f"p{page}_b1", "text": f"Body text page {page} filler.",
             "physical_page_index": page - 1} for page in range(1, n + 1)]


def _patch_llm(monkeypatch, csl=None, field_evidence=None, capture=None):
    """Predict returns nothing useful; deterministic seeds must survive."""
    def predict(**kwargs):
        if capture is not None:
            capture.append(kwargs)
        return SimpleNamespace(csl=dict(csl or {}), field_evidence=dict(field_evidence or {}))
    monkeypatch.setattr(dspy_extract, "get_llm_model", lambda *a, **k: None)
    monkeypatch.setattr(dspy_extract.dspy, "Predict", lambda *args: predict)


def _locate_result(document_type, pages):
    """Fake LocateBibliographicPages output via dspy.Predict for locate."""
    return document_type, pages


def test_window_union_adds_cip_page(monkeypatch):
    blocks = _pages(100)
    blocks[49] = {"id": "p50_b1", "text": CIP_TEXT, "physical_page_index": 49}
    seen = []
    def predict(**kwargs):
        seen.extend(kwargs["page_blocks"])
        return SimpleNamespace(
            document_type="book",
            type_evidence=[{"block_id": "p50_b1", "quote": "图书在版编目（CIP）数据"}],
            selected_pages=[{"page": 50, "role": "copyright",
                              "block_id": "p50_b1", "quote": "图书在版编目（CIP）数据"}])
    monkeypatch.setattr(dspy_extract, "get_llm_model", lambda *a, **k: None)
    monkeypatch.setattr(dspy_extract.dspy, "Predict", lambda *args: predict)
    selected, audit = dspy_extract.locate_bibliographic_pages(
        blocks, 100, IngestionConfig(), None, "book")
    assert 50 in audit["search_pages"]
    assert any("图书在版编目" in b["text"] for b in seen)


def test_cip_seeding_with_selection(monkeypatch):
    """Full path: locate selects book; CIP seeds beat LLM garbage."""
    blocks = dspy_extract.build_source_blocks([
        (1, ["视觉SLAM十四讲：从理论到实践", "高翔等著"]), (2, [CIP_TEXT])])
    calls = {"n": 0}

    def locate_predict(**kwargs):
        calls["n"] += 1
        return SimpleNamespace(
            document_type="book",
            type_evidence=[{"block_id": "p2_b1", "quote": "图书在版编目（CIP）数据"}],
            selected_pages=[{"page": 2, "role": "copyright",
                              "block_id": "p2_b1", "quote": "图书在版编目（CIP）数据"}])

    def extract_predict(**kwargs):
        return SimpleNamespace(csl={"title": "LLM Garbage Title"},
                                field_evidence={})

    predict_seq = [locate_predict, extract_predict]
    monkeypatch.setattr(dspy_extract, "get_llm_model", lambda *a, **k: None)
    monkeypatch.setattr(dspy_extract.dspy, "Predict",
                        lambda *args: predict_seq.pop(0))
    result = dspy_extract._run_dspy_extraction(
        "", "book", source_blocks=blocks, total_pages=2)
    assert result.get("title") == "视觉SLAM十四讲"
    assert result.get("publisher") == "电子工业出版社"
    assert result.get("issued") == {"date-parts": [[2017]]}
    assert result.get("author") == [{"literal": "高翔等"}]
    assert result.get("ISBN") in {"9787121311048", "978-7-121-31104-8"}
    assert "_metadata_conflicts" not in result or isinstance(
        result.get("_metadata_conflicts"), list)


def test_chapter_seeds_only_imprint_fields(monkeypatch):
    blocks = dspy_extract.build_source_blocks([
        (1, ["Chapter One", "视觉SLAM十四讲：从理论到实践", "高翔等著"]),
        (2, [CIP_TEXT])])

    def locate_predict(**kwargs):
        return SimpleNamespace(
            document_type="chapter",
            type_evidence=[{"block_id": "p2_b1", "quote": "图书在版编目（CIP）数据"}],
            selected_pages=[
                {"page": 1, "role": "chapter opening",
                 "block_id": "p1_b1", "quote": "Chapter One"},
                {"page": 2, "role": "copyright",
                 "block_id": "p2_b1", "quote": "图书在版编目（CIP）数据"}])

    def extract_predict(**kwargs):
        # LLM proposes the chapter title with real block evidence.
        return SimpleNamespace(
            csl={"title": "Chapter One", "container-title": "视觉SLAM十四讲"},
            field_evidence={"title": {"block_id": "p1_b1", "quote": "Chapter One"},
                            "container-title": {"block_id": "p1_b2", "quote": "视觉SLAM十四讲：从理论到实践"}})

    predict_seq = [locate_predict, extract_predict]
    monkeypatch.setattr(dspy_extract, "get_llm_model", lambda *a, **k: None)
    monkeypatch.setattr(dspy_extract.dspy, "Predict",
                        lambda *args: predict_seq.pop(0))
    result = dspy_extract._run_dspy_extraction(
        "", "chapter", source_blocks=blocks, total_pages=2)
    # Container imprint fields seeded; CIP title/author are NOT the host's.
    assert result.get("publisher") == "电子工业出版社"
    assert result.get("issued") == {"date-parts": [[2017]]}
    assert result.get("title") == "Chapter One"
    assert "author" not in result


def test_watermark_filter_drops_body_repeats(monkeypatch):
    blocks = dspy_extract.build_source_blocks(
        [(1, ["Host Title", "Some author"])] +
        [(p, ["Crack by RAOGY."]) for p in range(2, 6)] +
        [(6, ["A real body paragraph."])])

    def locate_predict(**kwargs):
        return SimpleNamespace(
            document_type="book",
            type_evidence=[{"block_id": "p1_b1", "quote": "Host Title"}],
            selected_pages=[{"page": 1, "role": "title",
                              "block_id": "p1_b1", "quote": "Host Title"}])

    seen_blocks = []

    def extract_predict(**kwargs):
        seen_blocks.extend(kwargs["source_blocks"])
        # LLM proposes the title with real block evidence.
        return SimpleNamespace(csl={"title": "Host Title"},
                               field_evidence={"title": {"block_id": "p1_b1", "quote": "Host Title"}})

    predict_seq = [locate_predict, extract_predict]
    monkeypatch.setattr(dspy_extract, "get_llm_model", lambda *a, **k: None)
    monkeypatch.setattr(dspy_extract.dspy, "Predict",
                        lambda *args: predict_seq.pop(0))
    result = dspy_extract._run_dspy_extraction(
        "", "book", source_blocks=blocks, total_pages=6)
    texts = [b["text"] for b in seen_blocks]
    assert texts, "extractor saw no blocks"
    assert all("Crack by RAOGY." not in t for t in texts)
    assert any("Host Title" in t for t in texts)
    assert result.get("title") == "Host Title"


def test_unanchored_cip_never_seeds(monkeypatch):
    # Main-line shape without 图书在版编目 anchor → confidence 0.9 → no seed.
    unanchored = "某书：副标题 / 张三著.—北京：人民出版社，2015.1"
    blocks = dspy_extract.build_source_blocks([(1, [unanchored, "ISBN 978-7-121-31104-8"])])

    def locate_predict(**kwargs):
        return SimpleNamespace(
            document_type="book",
            type_evidence=[{"block_id": "p1_b1", "quote": unanchored}],
            selected_pages=[{"page": 1, "role": "copyright",
                              "block_id": "p1_b1", "quote": unanchored}])

    def extract_predict(**kwargs):
        return SimpleNamespace(csl={}, field_evidence={})

    predict_seq = [locate_predict, extract_predict]
    monkeypatch.setattr(dspy_extract, "get_llm_model", lambda *a, **k: None)
    monkeypatch.setattr(dspy_extract.dspy, "Predict",
                        lambda *args: predict_seq.pop(0))
    result = dspy_extract._run_dspy_extraction(
        "", "book", source_blocks=blocks, total_pages=1)
    assert "publisher" not in result
    assert "issued" not in result


def test_no_markers_behavior_unchanged(monkeypatch):
    blocks = _pages(20)
    locate_seen = []

    def locate_predict(**kwargs):
        locate_seen.extend(kwargs["page_blocks"])
        return SimpleNamespace(
            document_type="book",
            type_evidence=[{"block_id": "p1_b1", "quote": "Body text page 1 filler."}],
            selected_pages=[{"page": 1, "role": "title",
                              "block_id": "p1_b1", "quote": "Body text page 1 filler."}])

    def extract_predict(**kwargs):
        return SimpleNamespace(csl={}, field_evidence={})

    predict_seq = [locate_predict, extract_predict]
    monkeypatch.setattr(dspy_extract, "get_llm_model", lambda *a, **k: None)
    monkeypatch.setattr(dspy_extract.dspy, "Predict",
                        lambda *args: predict_seq.pop(0))
    result = dspy_extract._run_dspy_extraction(
        "", "book", source_blocks=blocks, total_pages=20)
    assert "_metadata_conflicts" not in result
    assert {b["page"] for b in locate_seen} == {1, 2, 3, 4, 5, 6, 18, 19, 20}


def test_seed_conflict_recorded(monkeypatch):
    blocks = dspy_extract.build_source_blocks([
        (1, ["视觉SLAM十四讲：从理论到实践", "高翔等著"]), (2, [CIP_TEXT])])

    def locate_predict(**kwargs):
        return SimpleNamespace(
            document_type="book",
            type_evidence=[{"block_id": "p2_b1", "quote": "图书在版编目（CIP）数据"}],
            selected_pages=[{"page": 2, "role": "copyright",
                              "block_id": "p2_b1", "quote": "图书在版编目（CIP）数据"}])

    def extract_predict(**kwargs):
        return SimpleNamespace(csl={"title": "视觉SLAM十四讲：从理论到实践"},
                               field_evidence={})

    predict_seq = [locate_predict, extract_predict]
    monkeypatch.setattr(dspy_extract, "get_llm_model", lambda *a, **k: None)
    monkeypatch.setattr(dspy_extract.dspy, "Predict",
                        lambda *args: predict_seq.pop(0))
    result = dspy_extract._run_dspy_extraction(
        "", "book", source_blocks=blocks, total_pages=2)
    # LLM agreed on title → equivalent → no conflict for title.
    conflicts = result.get("_metadata_conflicts", [])
    assert not any(c["field"] == "title" for c in conflicts)


def test_two_page_cip_span(monkeypatch):
    """CIP text split across two adjacent pages concatenates before parsing."""
    part1 = "图书在版编目（CIP）数据\n视觉SLAM十四讲：从理论到实践 / 高翔等著"
    part2 = ".—北京：电子工业出版社，2017.3\nISBN 978-7-121-31104-8"
    blocks = dspy_extract.build_source_blocks([(1, [part1]), (2, [part2])])

    def locate_predict(**kwargs):
        return SimpleNamespace(
            document_type="book",
            type_evidence=[{"block_id": "p1_b1", "quote": "图书在版编目（CIP）数据"}],
            selected_pages=[{"page": 1, "role": "copyright",
                              "block_id": "p1_b1", "quote": "图书在版编目（CIP）数据"}])

    def extract_predict(**kwargs):
        return SimpleNamespace(csl={}, field_evidence={})

    predict_seq = [locate_predict, extract_predict]
    monkeypatch.setattr(dspy_extract, "get_llm_model", lambda *a, **k: None)
    monkeypatch.setattr(dspy_extract.dspy, "Predict",
                        lambda *args: predict_seq.pop(0))
    result = dspy_extract._run_dspy_extraction(
        "", "book", source_blocks=blocks, total_pages=2)
    assert result.get("publisher") == "电子工业出版社"
    assert result.get("issued") == {"date-parts": [[2017]]}


# ---------------------------------------------------------------------------
# Two-type taxonomy (2026-09-26): report/manuscript fold into book;
# entry-encyclopedia follows the chapter (article-category) profile.
# ---------------------------------------------------------------------------


def test_report_folds_to_book_in_selection(monkeypatch):
    blocks = dspy_extract.build_source_blocks([(1, ["A Standalone Report"])])

    def locate_predict(**kwargs):
        return SimpleNamespace(
            document_type="report",
            type_evidence=[{"block_id": "p1_b1", "quote": "A Standalone Report"}],
            selected_pages=[{"page": 1, "role": "title",
                             "block_id": "p1_b1", "quote": "A Standalone Report"}])

    def extract_predict(**kwargs):
        return SimpleNamespace(csl={}, field_evidence={})

    predict_seq = [locate_predict, extract_predict]
    monkeypatch.setattr(dspy_extract, "get_llm_model", lambda *a, **k: None)
    monkeypatch.setattr(dspy_extract.dspy, "Predict",
                        lambda *args: predict_seq.pop(0))
    result = dspy_extract._run_dspy_extraction(
        "", "report", source_blocks=blocks, total_pages=1)
    assert result["type"] == "book"


def test_doc_type_mapping_folds_report_manuscript():
    from citeindex.ingestion.pipelines.common import doc_type_to_csl_type
    assert doc_type_to_csl_type("report") == "book"
    assert doc_type_to_csl_type("manuscript") == "book"
    assert doc_type_to_csl_type("thesis") == "thesis"
    assert doc_type_to_csl_type("entry-encyclopedia") == "entry-encyclopedia"


def test_entry_encyclopedia_profile_is_chapter_like():
    from citeindex.ingestion.csl import evaluation_fields
    fields = evaluation_fields({"type": "entry-encyclopedia"}, "digital_pdf")
    assert {"container-title", "page", "publisher", "editor"} <= fields


def test_cip_seeding_entry_encyclopedia_imprint_only(monkeypatch):
    """Entry profile: only container imprint fields seed from the CIP."""
    blocks = dspy_extract.build_source_blocks([
        (1, ["The Entry", "视觉SLAM十四讲：从理论到实践"]), (2, [CIP_TEXT])])

    def locate_predict(**kwargs):
        return SimpleNamespace(
            document_type="entry-encyclopedia",
            type_evidence=[{"block_id": "p2_b1", "quote": "图书在版编目（CIP）数据"}],
            selected_pages=[
                {"page": 1, "role": "entry opening",
                 "block_id": "p1_b1", "quote": "The Entry"},
                {"page": 2, "role": "copyright",
                 "block_id": "p2_b1", "quote": "图书在版编目（CIP）数据"}])

    def extract_predict(**kwargs):
        return SimpleNamespace(csl={"title": "The Entry", "container-title": "视觉SLAM十四讲"},
                               field_evidence={"title": {"block_id": "p1_b1", "quote": "The Entry"}})

    predict_seq = [locate_predict, extract_predict]
    monkeypatch.setattr(dspy_extract, "get_llm_model", lambda *a, **k: None)
    monkeypatch.setattr(dspy_extract.dspy, "Predict",
                        lambda *args: predict_seq.pop(0))
    result = dspy_extract._run_dspy_extraction(
        "", "entry-encyclopedia", source_blocks=blocks, total_pages=2)
    assert result.get("publisher") == "电子工业出版社"
    assert result.get("title") == "The Entry"
    assert "author" not in result  # CIP author describes the host encyclopedia


def test_online_first_published_seeds_year(monkeypatch):
    """'First published online: YYYY' (last page) seeds issued for online entries."""
    blocks = dspy_extract.build_source_blocks([
        (1, ["Brill Encyclopedia of Early Christianity Online", "Cyprian of Carthage"]),
        (14, ["Cite this page", "First published online: 2018"])])

    def locate_predict(**kwargs):
        return SimpleNamespace(
            document_type="entry-encyclopedia",
            type_evidence=[{"block_id": "p1_b2", "quote": "Cyprian of Carthage"}],
            selected_pages=[{"page": 1, "role": "article_header",
                             "block_id": "p1_b2", "quote": "Cyprian of Carthage"}])

    def extract_predict(**kwargs):
        return SimpleNamespace(
            csl={"title": "Cyprian of Carthage",
                 "container-title": "Brill Encyclopedia of Early Christianity Online"},
            field_evidence={"title": {"block_id": "p1_b2", "quote": "Cyprian of Carthage"}})

    predict_seq = [locate_predict, extract_predict]
    monkeypatch.setattr(dspy_extract, "get_llm_model", lambda *a, **k: None)
    monkeypatch.setattr(dspy_extract.dspy, "Predict",
                        lambda *args: predict_seq.pop(0))
    result = dspy_extract._run_dspy_extraction(
        "", "entry-encyclopedia", source_blocks=blocks, total_pages=14)
    assert result.get("issued") == {"date-parts": [[2018]]}
    assert result.get("title") == "Cyprian of Carthage"

def test_equivalent_candidate_values_handles_dict_values():
    """A dict-shaped LLM value (issued) must not crash the conflict audit."""
    assert dspy_extract._equivalent_candidate_values("issued", "1909", {"date-parts": [[1909]]})
    assert not dspy_extract._equivalent_candidate_values("issued", "1909", {"date-parts": [[1911]]})


def test_cjk_title_page_credits_parse_roles():
    assert dspy_extract._cjk_imprint_credit("〔清〕郭慶藩撰") == ("author", "郭慶藩")
    assert dspy_extract._cjk_imprint_credit("王孝魚點校") == ("editor", "王孝魚")
    assert dspy_extract._cjk_imprint_credit("新編諸子集成（第一輯") is None
    assert dspy_extract._cjk_role_marker("點校") == "點校"


def test_cjk_split_credit_seeds_author_and_editor():
    blocks = [
        {"id": "b0", "text": "莊子集釋", "physical_page_index": 4},
        {"id": "b1", "text": "王孝魚", "physical_page_index": 4},
        {"id": "b2", "text": "清郭慶藩撰", "physical_page_index": 4},
        {"id": "b3", "text": "點校", "physical_page_index": 4},
    ]
    selection = {"document_type": "book", "selected_pages": [{"page": 5, "block_id": "b0", "quote": "莊子集釋"}]}
    accepted: dict = {}
    evidence: dict = {}

    dspy_extract._seed_deterministic_candidates(
        blocks, [], [], selection, accepted, evidence, content_list=[], zones={}
    )

    assert accepted["author"] == [{"literal": "郭慶藩"}]
    assert accepted["editor"] == [{"literal": "王孝魚"}]
    assert evidence["author"] and evidence["editor"]


def test_locator_window_adds_tail_for_front_window_only(monkeypatch):
    blocks = [{"id": f"p{i}", "text": f"Original page {i}", "physical_page_index": i - 1}
              for i in range(1, 31)]
    seen = []

    def predict(**kwargs):
        seen.extend(kwargs["page_blocks"])
        return SimpleNamespace(document_type="book", type_evidence=[], selected_pages=[])

    monkeypatch.setattr(dspy_extract.dspy, "Predict", lambda *args: predict)

    dspy_extract.locate_bibliographic_pages(blocks, 30, IngestionConfig(), None, "book")
    assert {b["page"] for b in seen} == {1, 2, 3, 4, 5, 6, 28, 29, 30}

    seen.clear()
    dspy_extract.locate_bibliographic_pages(
        blocks, 30, IngestionConfig(page_range="10-12"), None, "book")
    assert {b["page"] for b in seen} == {10, 11, 12}


def test_cjk_tail_pass_recovers_colophon_fields(monkeypatch):
    blocks = [
        {"id": f"p{i}_b1", "text": ("第一頁 書名" if i == 1 else f"正文第{i}頁"),
         "physical_page_index": i - 1}
        for i in range(1, 21)
    ]
    blocks[-1]["text"] = "版權頁 中華書局 1961"
    calls = []

    def locate_predict(**kwargs):
        return SimpleNamespace(
            document_type="book",
            type_evidence=[{"block_id": "p1_b1", "quote": "第一頁 書名"}],
            selected_pages=[{"page": 1, "role": "title",
                             "block_id": "p1_b1", "quote": "第一頁 書名"}])

    def extract_predict(**kwargs):
        ids = [block["id"] for block in kwargs["source_blocks"]]
        if "p20_b1" in ids:
            calls.append("tail")
            quote = "版權頁 中華書局 1961"
            return SimpleNamespace(
                csl={"publisher": "中華書局", "issued": {"date-parts": [[1961]]}},
                field_evidence={"publisher": {"block_id": "p20_b1", "quote": quote},
                                "issued": {"block_id": "p20_b1", "quote": quote}})
        calls.append("front")
        return SimpleNamespace(csl={}, field_evidence={})

    sequence = [locate_predict, extract_predict]
    monkeypatch.setattr(dspy_extract, "get_llm_model", lambda *a, **k: None)
    monkeypatch.setattr(dspy_extract.dspy, "Predict", lambda *args: sequence.pop(0))

    result = dspy_extract._run_dspy_extraction(
        "", "book", config=IngestionConfig(evidence_window="range"),
        source_blocks=blocks, total_pages=20)

    assert calls == ["front", "front", "tail"]
    assert result["publisher"] == "中華書局"
    assert result["issued"] == {"date-parts": [[1961]]}
    assert result["_bibliographic_selection"]["fallback_pages"] == [18, 19, 20]
    assert result["_bibliographic_selection"]["fallback_reason"] == "cjk_missing_fields"


def test_latin_book_skips_tail_pass(monkeypatch):
    blocks = _pages(20)
    calls = []

    def locate_predict(**kwargs):
        return SimpleNamespace(
            document_type="book",
            type_evidence=[{"block_id": "p1_b1", "quote": "Body text page 1 filler."}],
            selected_pages=[{"page": 1, "role": "title",
                             "block_id": "p1_b1", "quote": "Body text page 1 filler."}])

    def extract_predict(**kwargs):
        if any(str(item.get("role")) == "tail colophon"
               for item in kwargs.get("bibliographic_pages") or []):
            calls.append("tail")
        else:
            calls.append("front")
        return SimpleNamespace(csl={}, field_evidence={})

    sequence = [locate_predict, extract_predict]
    monkeypatch.setattr(dspy_extract, "get_llm_model", lambda *a, **k: None)
    monkeypatch.setattr(dspy_extract.dspy, "Predict", lambda *args: sequence.pop(0))

    result = dspy_extract._run_dspy_extraction(
        "", "book", source_blocks=blocks, total_pages=20)

    assert calls == ["front", "front"]
    assert "publisher" not in result
    assert "fallback_pages" not in result.get("_bibliographic_selection", {})


def test_script_profile_distinguishes_cjk_books():
    assert dspy_extract._script_profile("これは日本語のテキストです") == "japanese"
    assert dspy_extract._script_profile("한국어 텍스트입니다") == "korean"
    assert dspy_extract._script_profile("這是中文文本") == "chinese"
    assert dspy_extract._script_profile("English text") == "latin"


def test_cjk_tail_seeding_reads_end_pages():
    blocks = [
        {"id": f"p{i}", "text": f"正文第{i}頁", "physical_page_index": i - 1}
        for i in range(1, 21)
    ]
    blocks[-1]["text"] = "清郭慶藩撰"
    accepted: dict = {}
    evidence: dict = {}

    dspy_extract._seed_deterministic_candidates(
        blocks, [], [],
        {"document_type": "book", "selected_pages": [], "fallback_pages": [18, 19, 20]},
        accepted, evidence, content_list=[], zones={})

    assert accepted["author"] == [{"literal": "郭慶藩"}]
    assert evidence["author"]


def test_hybrid_locator_routes_clear_and_ambiguous_sources(monkeypatch):
    calls = []

    def predict(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            document_type="book",
            type_evidence=[{"block_id": "imprint", "quote": "ISBN"}],
            selected_pages=[{"page": 2, "role": "imprint", "block_id": "imprint", "quote": "ISBN"}],
        )

    monkeypatch.setattr(dspy_extract.dspy, "Predict", lambda *args: predict)
    config = IngestionConfig(evidence_window="hybrid")
    blocks = [
        {"id": "cover", "text": "A History of Books", "physical_page_index": 0,
         "max_font_size": 24},
        {"id": "imprint", "text": "ISBN 9780123456786\nPublished by Example Press\nCopyright",
         "physical_page_index": 1, "max_font_size": 11},
        {"id": "body", "text": "Body text", "physical_page_index": 2, "max_font_size": 11},
    ]
    selected, audit = dspy_extract.locate_bibliographic_pages(blocks, 3, config, None, "book")
    assert not calls
    assert audit["locator_route"] == "python"
    assert audit["locator_calls"] == 0
    assert [block["id"] for block in selected] == ["cover", "imprint"]

    del blocks[0]["max_font_size"]
    selected, audit = dspy_extract.locate_bibliographic_pages(blocks, 3, config, None, "book")
    assert len(calls) == 1
    assert audit["locator_route"] == "llm"
    assert audit["locator_calls"] == 1
    assert audit["fallback_reason"] == "weak_title_page_evidence"
    assert [block["id"] for block in selected] == ["imprint"]
