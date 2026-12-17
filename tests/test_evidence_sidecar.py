from copy import deepcopy

from citeindex.ingestion.evidence import build_evidence, verify


def test_proof_binds_page_region_and_quote_and_distinguishes_repeats():
    blocks = [
        {"id": block_id, "text": "Repeated paragraph", "physical_page_index": page,
         "page_size": [200, 300], "bbox": [10, 20, 100, 40]}
        for page, block_id in enumerate(("b1", "b2", "b3"))
    ]
    quotes = [{"quote": block["text"], "locator": {"block_id": block["id"], "physical_page_index": page}}
              for page, block in enumerate(blocks)]
    doc = build_evidence("a" * 64, "digital_pdf", "1-3", quotes, blocks, 5)
    assert len({entry["payload"]["id"] for entry in doc["entries"]}) == 3
    for entry in doc["entries"]:
        assert verify(entry, doc["header"], doc["root"])
    changed = deepcopy(doc["entries"][0])
    changed["payload"]["spans"][0]["region"][0] += 1
    assert not verify(changed, doc["header"], doc["root"])
    assert not verify(doc["entries"][0], {**doc["header"], "scope": "1-5"}, doc["root"])


def test_scan_without_known_render_frame_has_page_precision():
    block = {"id": "ocr_1", "text": "Text", "physical_page_index": 5,
             "bbox": [1, 2, 3, 4], "page_size": [200, 300]}
    quote = {"quote": "Text", "locator": {"block_id": "ocr_1", "physical_page_index": 5}}
    doc = build_evidence("b" * 64, "scanned_pdf", "6", [quote], [block], 10)
    assert doc["header"]["pages_with_text"] == [5]
    assert doc["entries"][0]["payload"]["precision"] == "page"
