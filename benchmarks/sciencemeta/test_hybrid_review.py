"""Regression checks for the explicit PDF reviewer."""
from hybrid_review import _validate_correction, review_triggers


def test_high_confidence_series_still_requests_review():
    csl = {"type": "book", "title": "Field Atlas Series", "collection-title": "Field Atlas Series",
           "issued": {"date-parts": [[2024]]}, "publisher": "Press", "author": [{"literal": "A Writer"}]}
    assert review_triggers(csl) == ["title"]


def test_repair_requires_exact_quote_and_host_role():
    block = {"id": "p2_b1", "text": "An Atlas of Imaginary Estuaries", "physical_page_index": 1}
    proposal = {"status": "corrected", "proposed_value": block["text"], "quote": block["text"],
                "block_id": block["id"], "reason": "Printed on the title page"}
    current = {"title": "Field Atlas Series"}
    blocks = {block["id"]: block}
    accepted, repair, reason = _validate_correction("title", proposal, current, blocks)
    assert accepted and reason is None
    assert repair["old_value"] == current["title"]
    assert repair["locator"]["char_start"] == 0
    assert not _validate_correction("title", {**proposal, "quote": "Imaginary atlas"}, current, blocks)[0]
    assert not _validate_correction("title", proposal, current, blocks, {block["id"]: "running_head"})[0]


def test_adjacent_title_lines_are_retained_in_repair_proposal():
    blocks = {
        "p2_b1": {"id": "p2_b1", "text": "An Atlas", "physical_page_index": 1},
        "p2_b2": {"id": "p2_b2", "text": "of Imaginary Estuaries", "physical_page_index": 1},
    }
    spans = [{"block_id": key, "quote": block["text"]} for key, block in blocks.items()]
    proposal = {"status": "corrected", "proposed_value": "An Atlas of Imaginary Estuaries", "spans": spans}
    ok, repair, _ = _validate_correction("title", proposal, {"title": "An Atlas"}, blocks)
    assert ok and repair["spans"] == spans
    assert repair["locator"]["physical_page_index"] == 1
    blocks["p2_b2"]["physical_page_index"] = 2
    assert not _validate_correction("title", proposal, {"title": "An Atlas"}, blocks)[0]
