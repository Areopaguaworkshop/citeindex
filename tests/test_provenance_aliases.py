"""Scoped page windows stay distinct in the record alias map."""

from citeindex.ingestion.provenance import (
    build_source_provenance,
    load_record_aliases,
    update_record_aliases,
)


def _csl(record_id, page_scope=None, title="Same title"):
    return {
        "id": record_id,
        "content_hash": record_id + "0" * 48,
        "type": "book",
        "title": title,
        "author": [{"literal": "Jane Doe"}],
        "issued": {"date-parts": [[2020]]},
        "page_scope": page_scope,
    }


def test_scoped_page_windows_of_same_pdf_do_not_merge_aliases(tmp_path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    first = _csl("first0000000000", "1-6")
    second = _csl("second000000000", "7-12")
    first_prov = build_source_provenance(
        first, resource_type="digital_pdf", input_ref="/tmp/book.pdf",
        extra={"source_identity": {"sha256": "a" * 64}},
    )
    second_prov = build_source_provenance(
        second, resource_type="digital_pdf", input_ref="/tmp/book.pdf",
        extra={"source_identity": {"sha256": "a" * 64}},
    )
    update_record_aliases(str(corpus), first, first_prov, "same_first_folder")
    update_record_aliases(str(corpus), second, second_prov, "same_second_folder")

    data = load_record_aliases(str(corpus))
    entries = list(data["records"].values())
    assert len(entries) == 2
    assert all(len(entry["versions"]) == 1 for entry in entries)
    assert {entry["current"]["record_id"] for entry in entries} == {
        "first0000000000", "second000000000",
    }
    assert "same_first_folder" not in data["aliases"]
    assert "first0000000000" not in data["aliases"]
