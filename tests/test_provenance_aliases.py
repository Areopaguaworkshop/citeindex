"""Scoped page windows stay distinct in the record alias map."""

from citeindex.ingestion.provenance import (
    build_source_provenance,
    load_record_aliases,
    public_id,
    resolve_record_alias,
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


def test_unrelated_sources_with_same_slug_keep_distinct_records(tmp_path, monkeypatch):
    import json

    from citeindex.mcp import library
    from citeindex.mcp.security import build_config

    monkeypatch.setattr(library, "config", lambda: build_config(corpus_root=tmp_path))
    monkeypatch.setattr(library, "resolve_corpus_child", lambda name: tmp_path / name)
    first = dict(_csl("first0000000000"), source_sha256="a" * 64)
    second = dict(_csl("second000000000"), source_sha256="b" * 64)
    for record in (first, second):
        folder = tmp_path / record["id"]
        # Record folders normally differ from their CSL IDs.
        folder = folder.with_name(f"book_{folder.name}")
        folder.mkdir()
        (folder / "csl.json").write_text(json.dumps(record), encoding="utf-8")
        update_record_aliases(str(tmp_path), record, {}, folder.name)

    assert len(load_record_aliases(str(tmp_path))["records"]) == 2
    for record in (first, second):
        assert library.find_record(record["id"], exact=True)[1] == record
        assert library.find_record(public_id(record), exact=True)[1] == record


def test_legacy_slug_collision_resolves_original_record(tmp_path):
    from citeindex.ingestion.storage import write_json

    first = {"record_id": "old", "folder": "old_folder", "public_id": "old-public",
             "source_sha256": "a" * 64, "page_scope": None}
    second = {"record_id": "new", "folder": "new_folder", "public_id": "new-public",
              "source_sha256": "b" * 64, "page_scope": None}
    write_json(str(tmp_path / "record_aliases.json"), {
        "records": {"same-slug": {"current": second, "versions": [first, second]}},
        "aliases": {"old": second, "old-public": second},
    })

    assert resolve_record_alias(str(tmp_path), "old") == first
    assert resolve_record_alias(str(tmp_path), "old-public") == first
    assert resolve_record_alias(str(tmp_path), "new-public") == second
