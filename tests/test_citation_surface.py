"""Tests for human-facing citation/provenance, locators, and version aliases."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from citeindex.citation_style import format_bibliography
from citeindex.ingestion import csl as csl_module
from citeindex.ingestion.markdown_export import generate_library_markdown
from citeindex.ingestion.master import CiteIndexIngestionOrchestrator
from citeindex.ingestion.models import IngestionConfig, PipelineResult
from citeindex.ingestion.pipelines import url_article
from citeindex.ingestion.provenance import (
    build_locators,
    build_source_provenance,
    load_record_aliases,
    public_id,
    public_slug,
    resolve_record_alias,
    update_record_aliases,
)

# ---------------------------------------------------------------------------
# Heuristic URL date grounding and internal genre cleanup
# ---------------------------------------------------------------------------


def test_trafilatura_date_from_url_is_rejected(monkeypatch):
    html = (
        "<html><head><title>Paper</title></head><body>"
        "<p>See <a href='http://digitisation.example.org/wp/2009/05/18/post'>"
        "digitisation.example.org/wp/2009/05/18/post</a>.</p></body></html>"
    )
    monkeypatch.setattr(url_article, "_extract_metadata_zotero", lambda _url: {})
    monkeypatch.setattr(
        url_article.trafilatura,
        "extract_metadata",
        lambda _html: SimpleNamespace(title="Paper", author=None, date="2009-05-18"),
    )

    meta = url_article._extract_metadata(html, "https://example.org/chapter")

    assert "date" not in meta
    assert meta["title"] == "Paper"


def test_trafilatura_date_in_visible_text_is_kept(monkeypatch):
    html = "<html><body><p>Published 2009-05-18</p></body></html>"
    monkeypatch.setattr(url_article, "_extract_metadata_zotero", lambda _url: {})
    monkeypatch.setattr(
        url_article.trafilatura,
        "extract_metadata",
        lambda _html: SimpleNamespace(title="Paper", author=None, date="2009-05-18"),
    )

    meta = url_article._extract_metadata(html, "https://example.org/chapter")

    assert meta["date"] == "2009-05-18"


def test_internal_source_genre_is_removed_but_real_genre_is_kept():
    record = {
        "id": "x",
        "type": "article-journal",
        "title": "Paper",
        "genre": "digital_pdf",
    }
    exported = csl_module.export_csl(record)
    assert "genre" not in exported
    assert "genre" not in (exported.get("custom") or {})
    assert "genre" not in csl_module.normalize_cataloguing_fields(record)

    thesis = {"id": "y", "type": "thesis", "title": "T", "genre": "PhD thesis"}
    assert csl_module.export_csl(thesis)["genre"] == "PhD thesis"
    assert csl_module.normalize_cataloguing_fields(thesis)["genre"] == "PhD thesis"


def test_dhq_style_citation_does_not_render_internal_genre():
    bibliography, _ = format_bibliography(
        [{
            "id": "dhq",
            "type": "article-journal",
            "title": "A Culture of non-citation",
            "author": [{"family": "Blaney", "given": "Jonathan"}],
            "issued": {"date-parts": [[2017]]},
            "container-title": "Digital Humanities Quarterly",
            "genre": "digital_pdf",
        }],
        "chicago-author-date",
    )
    assert "digital_pdf" not in bibliography
    assert "Culture of non-citation" in bibliography


# ---------------------------------------------------------------------------
# Source provenance (digital-surrogate layer)
# ---------------------------------------------------------------------------


def _csl(**extra):
    base = {
        "id": "abcdef1234567890",
        "content_hash": "abcdef1234567890" + "0" * 48,
        "merkle_root": "root-hash",
        "title": "A Culture of Non-citation",
        "type": "article-journal",
        "author": [{"family": "Blaney", "given": "Jonathan"}],
        "issued": {"date-parts": [[2017]]},
        "source_type": "digital_pdf",
        "ingestion_timestamp": "2026-12-16T10:00:00+00:00",
        "_citation_status": "source-supported",
        "_field_status": {"title": "source-supported", "issued": "unverified"},
    }
    base.update(extra)
    return base


def test_provenance_separates_url_consultation_from_work_csl():
    csl = _csl(
        URL="https://example.org/article",
        accessed={"date-parts": [[2026, 12, 16]]},
    )
    provenance = build_source_provenance(
        csl,
        resource_type="url_article",
        input_ref="https://example.org/article",
        extra={
            "source_identity": {"sha256": "a" * 64, "artifact": "source.html"},
            "retrieval_metadata": {
                "URL": "https://example.org/article",
                "requested_url": "https://www.example.org/old",
                "accessed": "2026-12-16",
            },
            "web_metadata": {"archive_url": "https://web.archive.org/example"},
            "citation_repair": {"source_sha256": "a" * 64, "applied": [{"field": "title"}]},
        },
    )

    assert provenance["consultation"]["consulted_url"] == "https://example.org/article"
    assert provenance["consultation"]["requested_url"] == "https://www.example.org/old"
    assert provenance["consultation"]["accessed"] == "2026-12-16"
    assert provenance["consultation"]["accessed_basis"] == "observed"
    assert provenance["consultation"]["snapshot_sha256"] == "a" * 64
    assert provenance["consultation"]["snapshot_artifact"] == "source.html"
    assert provenance["consultation"]["archive_url"] == "https://web.archive.org/example"
    assert provenance["consultation"]["extraction"]["method"] == "html"
    assert provenance["repairs"]["applied"] == [{"field": "title"}]
    assert provenance["verification"]["flagged_fields"] == ["issued"]


def test_local_pdf_provenance_records_file_digest_and_ingestion_access_date():
    provenance = build_source_provenance(
        _csl(),
        resource_type="digital_pdf",
        input_ref="/tmp/paper.pdf",
        extra={"source_identity": {"sha256": "b" * 64}},
        original_sha256="b" * 64,
    )

    assert provenance["consultation"]["consulted_url"] is None
    assert provenance["consultation"]["source_file"] == "paper.pdf"
    assert provenance["consultation"]["accessed"] == "2026-12-16"
    assert provenance["consultation"]["accessed_basis"] == "ingestion-date"
    assert provenance["consultation"]["snapshot_sha256"] == "b" * 64
    assert provenance["consultation"]["extraction"]["method"] == "pdf-text"
    assert provenance["version"]["merkle_root"] == "root-hash"


def test_media_url_provenance_keeps_observed_access_metadata():
    csl = _csl(
        URL="https://example.org/video",
        accessed={"date-parts": [[2026, 12, 15]]},
        source_type="media",
    )
    provenance = build_source_provenance(
        csl,
        resource_type="media",
        input_ref="https://example.org/video",
        extra={"source_identity": {"sha256": "c" * 64, "artifact": "source.media"}},
        document_json={"metadata": {"asr": {"backend": "wenbi"}}},
    )
    assert provenance["consultation"]["consulted_url"] == "https://example.org/video"
    assert provenance["consultation"]["accessed"] == "2026-12-15"
    assert provenance["consultation"]["snapshot_artifact"] == "source.media"
    assert provenance["consultation"]["extraction"]["method"] == "media"


# ---------------------------------------------------------------------------
# Public locators and version/alias map
# ---------------------------------------------------------------------------


def test_build_locators_creates_slug_first_quote_and_paragraph_permalinks():
    csl = _csl()
    locators = build_locators(
        csl,
        [
            {
                "span_id": "1111111111111111",
                "quote": "A Culture of non-citation begins here",
                "locator": {
                    "paragraph_id": "p1_1",
                    "node_id": "node-1",
                    "printed_page_label": "3",
                    "physical_page_index": 0,
                },
                "citation_item": {"id": csl["id"], "label": "page", "locator": "3"},
            },
            {
                "span_id": "2222222222222222",
                "quote": "Another quotation in the same paragraph",
                "locator": {
                    "paragraph_id": "p1_1",
                    "node_id": "node-1",
                    "printed_page_label": "3",
                    "physical_page_index": 0,
                },
                "citation_item": {"id": csl["id"], "label": "page", "locator": "3"},
            },
        ],
        folder_name="blaney_2017_test_hash",
    )

    record = locators["record"]
    assert record["slug"] == public_slug(csl) == "blaney-2017-a-culture-of-non-citation"
    assert record["public_id"] == public_id(csl, record["slug"])
    assert record["locator"] == f"citeindex:record:{record['public_id']}"
    assert record["library_path"] == "library/blaney_2017_test_hash.md"
    assert len(locators["quotes"]) == 2
    assert len(locators["paragraphs"]) == 1
    quote = locators["quotes"][0]
    assert quote["anchor"].startswith("quote-p3-")
    assert quote["fragment"] == f"#{quote['anchor']}"
    assert quote["permalink"] == f"{record['locator']}#{quote['anchor']}"
    paragraph = locators["paragraphs"][0]
    assert paragraph["anchor"].startswith("para-p3-p1_1")
    assert paragraph["quote_count"] == 2
    assert paragraph["permalink"].endswith(paragraph["anchor"])


def test_record_alias_map_points_old_versions_to_current_ingestion(tmp_path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    old_csl = _csl(
        id="oldrecord0000000",
        content_hash="oldrecord0000000" + "0" * 48,
        title="Draft title",
    )
    old_prov = build_source_provenance(
        old_csl,
        resource_type="digital_pdf",
        input_ref="/tmp/paper.pdf",
        extra={"source_identity": {"sha256": "d" * 64}},
    )
    update_record_aliases(str(corpus), old_csl, old_prov, "blaney_2017_draft_oldhash")

    new_csl = _csl(
        id="newrecord0000000",
        content_hash="newrecord0000000" + "0" * 48,
        title="Final title",
        ingestion_timestamp="2026-12-17T10:00:00+00:00",
    )
    new_prov = build_source_provenance(
        new_csl,
        resource_type="digital_pdf",
        input_ref="/tmp/paper.pdf",
        extra={"source_identity": {"sha256": "d" * 64}},
    )
    update_record_aliases(str(corpus), new_csl, new_prov, "blaney_2017_final_newhash")

    data = load_record_aliases(str(corpus))
    entry = data["records"][new_prov["record"]["slug"]]
    assert entry["current"]["record_id"] == "newrecord0000000"
    assert len(entry["versions"]) == 2
    assert data["aliases"]["oldrecord0000000"]["record_id"] == "newrecord0000000"
    assert data["aliases"]["blaney_2017_draft_oldhash"]["folder"] == "blaney_2017_final_newhash"
    assert data["aliases"][old_prov["record"]["public_id"]]["public_id"] == new_prov["record"]["public_id"]
    assert resolve_record_alias(str(corpus), "oldrecord0000000")["folder"] == "blaney_2017_final_newhash"
    assert resolve_record_alias(str(corpus), new_prov["record"]["public_id"])["record_id"] == new_csl["id"]


# ---------------------------------------------------------------------------
# Library Markdown sections
# ---------------------------------------------------------------------------


def test_library_markdown_emits_cite_this_and_about_this_record_sections():
    csl = _csl(
        URL="https://example.org/article",
        accessed={"date-parts": [[2026, 12, 16]]},
        _field_status={"title": "source-supported", "issued": "unverified"},
        _field_evidence={
            "title": {
                "quote": "A Culture of Non-citation",
                "locator": {"block_id": "p1_b1", "printed_page_label": "3", "char_start": 0, "char_end": 24},
            }
        },
        _review_queue=[{"field": "type", "reason": "unverified"}],
    )
    provenance = build_source_provenance(
        csl,
        resource_type="url_article",
        input_ref="https://example.org/article",
        extra={
            "source_identity": {"sha256": "e" * 64, "artifact": "source.html"},
            "citation_repair": {
                "source_sha256": "e" * 64,
                "applied": [{
                    "field": "title",
                    "old_value": "Old",
                    "proposed_value": "A Culture of Non-citation",
                    "quote": "A Culture of Non-citation",
                    "locator": {"block_id": "p1_b1", "printed_page_label": "3"},
                    "reason": "Title page",
                }],
            },
        },
    )
    locators = build_locators(
        csl,
        [{
            "span_id": "abcdef1234567890",
            "quote": "A Culture of Non-citation",
            "locator": {"paragraph_id": "p1_1", "printed_page_label": "3", "char_start": 0, "char_end": 24},
            "citation_item": {"id": csl["id"], "label": "page", "locator": "3"},
        }],
        folder_name="blaney_2017_test_hash",
    )

    markdown = generate_library_markdown(
        csl_json=csl,
        document_json=None,
        transcript_json=None,
        resource_type="url_article",
        rendered_citation="Blaney, Jonathan. 2017. “A Culture of Non-citation.”",
        source_provenance=provenance,
        locators=locators,
        verification_report={"status": "needs_review", "corrections": [], "needs_review": [{"field": "issued"}]},
    )

    assert "## Cite this source" in markdown
    assert "Blaney, Jonathan. 2017." in markdown
    assert "https://example.org/article" in markdown
    assert "2026-12-16" in markdown
    assert "snapshot SHA-256 `" + "e" * 64 + "`" in markdown
    assert "citeindex:record:" in markdown
    assert "../corpus/blaney_2017_test_hash/locators.json" in markdown
    assert "../corpus/blaney_2017_test_hash/source_provenance.json" in markdown
    assert "## About this record" in markdown
    assert "### Field status and evidence" in markdown
    assert "| `title` |" in markdown
    assert "Needs review:" in markdown
    assert "Contradiction:" in markdown
    assert "Review queue:" in markdown
    assert "Applied citation repairs:" in markdown
    assert "`title`: Old → A Culture of Non-citation (Title page)" in markdown
    assert "ingestion_output.json" in markdown
    assert "Merkle root" in markdown


# ---------------------------------------------------------------------------
# End-to-end additive artifacts
# ---------------------------------------------------------------------------


def test_ingestion_writes_provenance_locators_alias_and_expanded_library(
    tmp_path, monkeypatch,
):
    source = tmp_path / "paper.pdf"
    source.write_bytes(b"%PDF-1.4\n% stub\n")
    csl = {
        "title": "Test Book",
        "type": "book",
        "author": [{"family": "Doe", "given": "Jane"}],
        "issued": {"date-parts": [[2024]]},
        "genre": "digital_pdf",
        "_citation_status": "source-supported",
        "_field_status": {"title": "source-supported", "issued": "unverified"},
        "_field_evidence": {
            "title": {
                "quote": "Test Book",
                "locator": {"block_id": "p1_b1", "physical_page_index": 0},
            }
        },
    }
    result = PipelineResult(
        status="ok",
        source_id="source",
        resource_type="digital_pdf",
        csl_json=csl,
        document_json={
            "metadata": {},
            "structure": {
                "pages": [{
                    "page_number": 1,
                    "paragraphs": [{"paragraph_id": "p1_1", "text": "Test Book", "type": "text"}],
                }],
            },
        },
        merkle_tree={"root": "root-hash"},
        extra={
            "source_blocks": [{"id": "p1_b1", "text": "Test Book", "physical_page_index": 0}],
            "citation_repair": {
                "source_sha256": "a" * 64,
                "applied": [{
                    "field": "title",
                    "old_value": "Draft",
                    "proposed_value": "Test Book",
                    "quote": "Test Book",
                    "locator": {"block_id": "p1_b1", "physical_page_index": 0},
                    "reason": "Title page",
                }],
            },
        },
    )
    orchestrator = CiteIndexIngestionOrchestrator(str(tmp_path / "corpus"))
    monkeypatch.setattr(orchestrator, "detect_resource_type", lambda *_a, **_k: ("digital_pdf", str(source)))
    monkeypatch.setattr(orchestrator, "route_to_pipeline", lambda *_a, **_k: result)
    monkeypatch.setattr(CiteIndexIngestionOrchestrator, "_layout_features", lambda *_a, **_k: None)

    output = orchestrator.ingest(str(source), IngestionConfig(output_mode="full", use_pageindex=False))

    assert output["status"] == "ok", output
    document = Path(output["document_path"])
    csl_stored = json.loads((document / "csl.json").read_text())
    assert "genre" not in csl_stored
    provenance = json.loads((document / "source_provenance.json").read_text())
    assert provenance["consultation"]["source_file"] == "paper.pdf"
    assert provenance["consultation"]["accessed"]
    import hashlib

    assert provenance["consultation"]["snapshot_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert provenance["consultation"]["extraction"]["method"] == "pdf-text"
    assert provenance["repairs"]["applied"][0]["reason"] == "Title page"
    locators = json.loads((document / "locators.json").read_text())
    assert locators["record"]["slug"] == "doe-2024-test-book"
    assert locators["record"]["locator"].startswith("citeindex:record:doe-2024-test-book-")
    assert output["public_id"] == provenance["record"]["public_id"]
    assert output["locators_path"].endswith("locators.json")
    assert output["source_provenance_path"].endswith("source_provenance.json")

    markdown = Path(output["library_md_path"]).read_text()
    assert "## Cite this source" in markdown
    assert "## About this record" in markdown
    assert "Needs review:" in markdown
    assert "Contradiction:" in markdown
    assert "Digital_pdf" not in markdown
    assert "pipeline=digital_pdf, method=pdf-text" in markdown

    aliases = json.loads((tmp_path / "corpus" / "record_aliases.json").read_text())
    entry = aliases["records"]["doe-2024-test-book"]
    assert entry["current"]["record_id"] == csl_stored["id"]
    assert entry["current"]["folder"] == document.name
    assert entry["current"]["public_id"] == provenance["record"]["public_id"]


def test_csl_only_mode_does_not_persist_provenance_or_locators(tmp_path, monkeypatch):
    source = tmp_path / "paper.pdf"
    source.write_bytes(b"%PDF-1.4\n% stub\n")
    csl = {"title": "Test Book", "type": "book", "author": [{"family": "Doe"}], "issued": {"date-parts": [[2024]]}}
    result = PipelineResult(
        status="ok",
        source_id="source",
        resource_type="digital_pdf",
        csl_json=csl,
        document_json={"structure": {"pages": []}},
        merkle_tree={"root": "root-hash"},
    )
    orchestrator = CiteIndexIngestionOrchestrator(str(tmp_path / "corpus"))
    monkeypatch.setattr(orchestrator, "detect_resource_type", lambda *_a, **_k: ("digital_pdf", str(source)))
    monkeypatch.setattr(orchestrator, "route_to_pipeline", lambda *_a, **_k: result)
    monkeypatch.setattr(CiteIndexIngestionOrchestrator, "_layout_features", lambda *_a, **_k: None)

    output = orchestrator.ingest(str(source), IngestionConfig(output_mode="csl_only", use_pageindex=False))

    assert output["status"] == "ok", output
    names = {path.name for path in Path(output["document_path"]).iterdir()}
    assert "source_provenance.json" not in names
    assert "locators.json" not in names
    assert not (tmp_path / "library").exists()


def test_mcp_exposes_new_resources_and_resolves_record_aliases(tmp_path):
    import pytest

    pytest.importorskip("mcp")
    from citeindex.mcp import library, server
    from citeindex.mcp.security import configure

    corpus = tmp_path / "corpus"
    record = corpus / "doe_2024_current"
    record.mkdir(parents=True)
    csl = {"id": "newid", "type": "book", "title": "Current Title"}
    (record / "csl.json").write_text(json.dumps(csl), encoding="utf-8")
    provenance = {"record": {"id": "newid", "slug": "doe-2024-current-title"}, "consultation": {}}
    locators = {"record": {"id": "newid", "locator": "citeindex:record:doe-2024-current-title-abcd1234"}, "quotes": []}
    (record / "source_provenance.json").write_text(json.dumps(provenance), encoding="utf-8")
    (record / "locators.json").write_text(json.dumps(locators), encoding="utf-8")
    (corpus / "record_aliases.json").write_text(json.dumps({
        "schema_version": "1.0",
        "records": {
            "doe-2024-current-title": {
                "slug": "doe-2024-current-title",
                "current": {
                    "record_id": "newid",
                    "folder": "doe_2024_current",
                    "public_id": "doe-2024-current-title-abcd1234",
                    "slug": "doe-2024-current-title",
                },
                "versions": [],
            }
        },
        "aliases": {
            "oldid": {
                "record_id": "newid",
                "folder": "doe_2024_current",
                "public_id": "doe-2024-current-title-abcd1234",
                "slug": "doe-2024-current-title",
            }
        },
    }), encoding="utf-8")
    configure(corpus_root=corpus)

    folder, record_csl = library.find_record("oldid")
    assert folder == record
    assert record_csl["title"] == "Current Title"
    paths = library.library_get("newid")["paths"]
    assert paths["source_provenance.json"].endswith("source_provenance.json")
    assert paths["locators.json"].endswith("locators.json")
    assert "doe-2024-current-title-abcd1234" in server.corpus_locators_resource("newid")
    assert "newid" in server.corpus_provenance_resource("newid")
    assert "citeindex://corpus/{source_id}/locators" in server.citeindex_info()["resources"]
    assert "citeindex://corpus/{source_id}/provenance" in server.citeindex_info()["resources"]
