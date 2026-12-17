"""Metrics for the frozen PDF routing comparison."""

from compare_pdf_routing import summarize


def test_summarize_reports_class_metrics_and_abstentions():
    records = [
        {"id": "a", "expected": "book", "predicted": "book", "route": "python",
         "pages": [1], "title_pages": [1], "title_page_found": True},
        {"id": "b", "expected": "book", "predicted": "unknown", "route": "llm",
         "pages": [], "title_pages": [2], "title_page_found": False},
        {"id": "c", "expected": "report", "predicted": "report", "route": "python",
         "pages": [3], "title_pages": [3], "title_page_found": True},
    ]
    labels = {"a": {"language": "en"}, "b": {"language": "en"}, "c": {"language": "fr"}}
    result = summarize(records, labels=labels)
    assert result["type_accuracy"]["hits"] == 2
    assert result["type_accuracy"]["n"] == 3
    assert abs(result["macro_f1"] - 0.833333) < 1e-5
    assert result["per_class"]["book"]["recall"]["hits"] == 1
    assert result["per_class"]["book"]["recall"]["n"] == 2
    assert result["confusion"]["book"]["unknown"] == 1
    assert result["abstentions"]["unknown_type"] == 1
    assert result["title_page_recall"]["hits"] == 2
    assert result["breakdowns"]["language"]["en"]["records"] == 2


def test_compare_allows_title_only_labels(monkeypatch):
    import compare_pdf_routing as module

    def fake_locate(blocks, page_count, config, lm, doc_type):
        return [], {
            "document_type": "book", "locator_route": "python",
            "selected_pages": [{"page": 2, "role": "title_page"}],
            "excluded_reference_pages": [],
        }

    monkeypatch.setattr(module, "locate_bibliographic_pages", fake_locate)
    report = module.compare(
        [{"id": "x", "source_blocks": []}],
        {"x": {"page_count": 10, "title_pages": [2], "language": "en"}},
    )
    assert set(report) == {"legacy", "evidence_only", "hard_50", "modern"}
    assert all(arm["model_calls"] == 0 for arm in report.values())
    assert report["legacy"]["title_page_matches"] == 1
    assert report["modern"]["metrics"]["title_page_recall"]["hits"] == 1
    assert report["modern"]["metrics"]["typed_records"] == 0
    assert report["modern"]["metrics"]["breakdowns"]["language"]["en"]["records"] == 1
