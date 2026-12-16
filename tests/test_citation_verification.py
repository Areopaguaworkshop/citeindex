from types import SimpleNamespace

from citeindex.ingestion import citation_verification


def _config(**changes):
    values = {
        "crossref_enabled": True,
        "openlibrary_enabled": True,
        "offline_verification": False,
        "registry_contact_email": None,
        "citation_verifier_model": None,
    }
    values.update(changes)
    return SimpleNamespace(**values)


def test_registry_value_changes_csl_only_when_source_quote_supports_it(monkeypatch):
    monkeypatch.setattr(
        citation_verification,
        "lookup_crossref_doi",
        lambda *args, **kwargs: {
            "status": "found",
            "candidate": {"DOI": "10.1000/example", "title": "Correct Title", "publisher": "Unseen Press"},
            "provenance": {"provider": "crossref", "request_identifier": "10.1000/example"},
        },
    )
    document = {"structure": {"pages": [{"page_number": "xii", "physical_page_index": 0, "paragraphs": [{"paragraph_id": "p1_1", "node_id": "n1", "char_start": 0, "char_end": 42, "text": "Correct Title. DOI: 10.1000/example."}]}]}}

    csl, report = citation_verification.verify_citation_metadata(
        {"title": "Draft Title"}, document, "digital_pdf", {}, _config(),
    )

    assert csl == {"title": "Draft Title"}
    assert "publisher" not in csl
    assert report["status"] == "needs_review"
    assert report["corrections"][0]["locator"]["physical_page_index"] == 0
    assert report["corrections"][0]["locator"]["printed_page_label"] == "xii"
    assert report["applied_corrections"] == []


def test_url_evidence_uses_snapshot_and_paragraph_locator(tmp_path, monkeypatch):
    snapshot = tmp_path / "source.html"
    snapshot.write_text("<html>Correct Title</html>", encoding="utf-8")
    monkeypatch.setattr(
        citation_verification,
        "lookup_crossref_doi",
        lambda *args, **kwargs: {"status": "found", "candidate": {"title": "Correct Title"}, "provenance": {"provider": "crossref"}},
    )
    document = {"metadata": {"url": "https://example.org"}, "structure": {"pages": [{"paragraphs": [{"paragraph_id": "p1_1", "node_id": "n1", "char_start": 0, "char_end": 13, "text": "Correct Title"}]}]}}

    _, report = citation_verification.verify_citation_metadata(
        {"title": "Draft"}, document, "url_article", {"source_snapshot_path": str(snapshot)}, _config(),
    )

    locator = report["corrections"][0]["locator"]
    assert locator["snapshot_artifact"] == "source.html"
    assert locator["paragraph_id"] == "p1_1"


def test_model_is_not_called_without_an_unresolved_conflict(monkeypatch):
    monkeypatch.setattr(
        citation_verification,
        "lookup_crossref_doi",
        lambda *args, **kwargs: {"status": "found", "candidate": {"title": "Correct Title"}, "provenance": {"provider": "crossref"}},
    )
    monkeypatch.setattr(citation_verification, "_model_review", lambda *_args: (_ for _ in ()).throw(AssertionError("must not run")))

    _, report = citation_verification.verify_citation_metadata(
        {"title": "Correct Title"}, {"structure": {"pages": []}}, "digital_pdf", {}, _config(citation_verifier_model="openai/gpt-5"),
    )

    assert report["model_review"] == "not_requested"


def test_all_declared_scalar_and_structured_fields_use_source_evidence(monkeypatch):
    candidate = {
        "DOI": "10.1000/example", "title": "Correct Title",
        "author": [{"given": "Ada", "family": "Lovelace"}],
        "issued": {"date-parts": [[2019]]}, "publisher": "Press",
        "publisher-place": "London", "container-title": "Journal",
        "URL": "https://example.org/work", "page": "10-20",
    }
    monkeypatch.setattr(citation_verification, "lookup_crossref_doi", lambda *args, **kwargs: {"status": "found", "candidate": candidate, "provenance": {"provider": "crossref"}})
    text = "Ada Lovelace. Correct Title. 2019. Press, London. Journal 10-20. DOI: 10.1000/example. https://example.org/work"
    document = {"metadata": {"source_path": "missing.pdf"}, "structure": {"pages": [{"page_number": 12, "physical_page_index": 0, "paragraphs": [{"node_id": "source:n", "char_start": 0, "char_end": len(text), "text": text}]}]}}
    draft = {"title": "Draft", "author": [{"family": "Other"}], "issued": {"date-parts": [[2020]]}}

    result, report = citation_verification.verify_citation_metadata(draft, document, "scanned_pdf", {}, _config())

    assert report["status"] == "verified"
    assert result["author"] == candidate["author"]
    assert result["issued"] == candidate["issued"]
    assert result["publisher-place"] == "London"
    assert result["URL"] == candidate["URL"]
    assert report["applied_corrections"]
    assert report["applied_corrections"][0]["locator"]["node_id"] == "source:n"


def test_model_receives_only_disputed_field_and_invalid_decision_is_rejected(monkeypatch):
    captured = {}
    monkeypatch.setattr(citation_verification, "lookup_crossref_doi", lambda *args, **kwargs: {"status": "found", "candidate": {"title": "Registry title"}, "provenance": {"provider": "crossref"}})
    document = {"structure": {"pages": [{"paragraphs": [{"node_id": "n1", "text": "Draft title"}]}]}}

    def model(field, draft, registry, evidence, model_name):
        captured.update(field=field, draft=draft, registry=registry, evidence=evidence)
        return {"verdict": "accept", "field": field, "selected_value": "Draft title", "quote": "Draft title", "locator": evidence[0]["locator"], "confidence": 0.9, "rationale": "exact source"}

    monkeypatch.setattr(citation_verification, "_model_review", model)
    result, report = citation_verification.verify_citation_metadata({"title": "Draft title"}, document, "digital_pdf", {}, _config(citation_verifier_model="openai/gpt-5"))

    assert captured["field"] == "title"
    assert captured["draft"] == "Draft title"
    assert captured["registry"] == "Registry title"
    assert captured["evidence"] and all("title" not in item for item in captured["evidence"])
    assert result["title"] == "Draft title"
    assert report["status"] == "verified"


def test_print_date_source_wins_over_conflicting_online_registry_date(monkeypatch):
    monkeypatch.setattr(citation_verification, "lookup_crossref_doi", lambda *args, **kwargs: {"status": "found", "candidate": {"issued": {"date-parts": [[2020]]}}, "provenance": {"provider": "crossref"}})
    text = "Printed edition 2019; online publication 2020."
    document = {"structure": {"pages": [{"physical_page_index": 0, "paragraphs": [{"node_id": "n-date", "text": text}]}]}}

    result, report = citation_verification.verify_citation_metadata({"issued": {"date-parts": [[2019]]}}, document, "digital_pdf", {}, _config())

    assert result["issued"] == {"date-parts": [[2019]]}
    assert report["status"] == "needs_review"
    assert report["needs_review"][0]["source_value"] == {"date-parts": [[2019]]}


def test_bibliography_doi_is_not_used_as_host_doi(monkeypatch):
    captured = {}
    monkeypatch.setattr(citation_verification, "lookup_crossref_doi", lambda doi, **_: captured.setdefault("doi", doi) or {"status": "skipped", "candidate": {}, "provenance": {}})
    document = {"structure": {"pages": [{"paragraphs": [{"node_id": "n1", "text": "References: Example. doi:10.1000/cited-work"}]}]}}

    _, report = citation_verification.verify_citation_metadata({"title": "Host"}, document, "digital_pdf", {}, _config())

    assert captured["doi"] is None
    assert report["field_states"]["title"] == "unverified"


def test_registry_match_without_source_evidence_is_not_verified(monkeypatch):
    monkeypatch.setattr(citation_verification, "lookup_crossref_doi", lambda *args, **kwargs: {
        "status": "found", "candidate": {"DOI": "10.1000/example", "title": "Host"}, "provenance": {},
    })

    _, report = citation_verification.verify_citation_metadata(
        {"DOI": "10.1000/example", "title": "Host"}, {}, "digital_pdf", {}, _config(),
    )

    assert report["status"] == "needs_review"
    assert report["verified"] is False


def test_registry_does_not_treat_modified_metadata_as_issued(monkeypatch):
    monkeypatch.setattr(citation_verification, "lookup_crossref_doi", lambda *args, **kwargs: {
        "status": "found", "candidate": {"issued": {"date-parts": [[2024, 2, 3]]}}, "provenance": {},
    })
    block = {"id": "modified", "text": "2024-02-03", "metadata_key": "article:modified_time",
             "snapshot_artifact": "source.html", "source_digest": "digest"}

    result, report = citation_verification.verify_citation_metadata(
        {"DOI": "10.1000/example"}, {}, "url_article", {"source_blocks": [block]}, _config(),
    )

    assert "issued" not in result
    assert report["status"] == "needs_review"


# 978-0-19-953556-9 has a valid mod-10 checksum.
_ISBN = "978-0-19-953556-9"


def test_openlibrary_isbn_used_when_crossref_finds_nothing(monkeypatch):
    monkeypatch.setattr(citation_verification, "lookup_crossref_doi", lambda *args, **kwargs: {"status": "not_found", "candidate": None, "provenance": {}})
    ol_calls = {}
    def ol_lookup(isbn, **kwargs):
        ol_calls.update(kwargs)
        return {
            "status": "found", "candidate": {"title": "The Book", "ISBN": "9780199535569"},
            "provenance": {"provider": "openlibrary", "request_identifier": "9780199535569"},
        }

    monkeypatch.setattr(citation_verification, "lookup_openlibrary_isbn", ol_lookup)
    document = {"structure": {"pages": [{"paragraphs": [{"node_id": "n1", "text": "The Book"}]}]}}

    result, report = citation_verification.verify_citation_metadata(
        {"title": "Draft", "ISBN": _ISBN}, document, "digital_pdf", {}, _config(),
    )

    assert report["registry"]["provenance"]["provider"] == "openlibrary"
    assert ol_calls["openlibrary_enabled"] is True
    assert report["corrections"][0]["field"] == "title"
    assert report["corrections"][0]["value"] == "The Book"


def test_openlibrary_not_called_when_crossref_resolves(monkeypatch):
    monkeypatch.setattr(citation_verification, "lookup_crossref_doi", lambda *args, **kwargs: {"status": "found", "candidate": {"title": "Correct Title"}, "provenance": {"provider": "crossref"}})
    monkeypatch.setattr(
        citation_verification, "lookup_openlibrary_isbn",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not run")),
    )
    document = {"structure": {"pages": [{"paragraphs": [{"node_id": "n1", "text": "Correct Title"}]}]}}

    _, report = citation_verification.verify_citation_metadata(
        {"title": "Draft", "DOI": "10.1000/example", "ISBN": _ISBN}, document, "digital_pdf", {}, _config(),
    )

    assert report["registry"]["provenance"]["provider"] == "crossref"


def test_openlibrary_disabled_is_skipped(monkeypatch):
    monkeypatch.setattr(citation_verification, "lookup_crossref_doi", lambda *args, **kwargs: {"status": "not_found", "candidate": None, "provenance": {}})
    monkeypatch.setattr(
        citation_verification, "lookup_openlibrary_isbn",
        lambda isbn, **kwargs: {"status": "skipped", "candidate": None, "provenance": {"provider": "openlibrary"}},
    )

    _, report = citation_verification.verify_citation_metadata(
        {"title": "Draft", "ISBN": _ISBN}, {"structure": {"pages": []}}, "digital_pdf", {}, _config(openlibrary_enabled=False),
    )

    assert report["registry"]["status"] == "skipped"
    assert report["status"] == "skipped"


def test_openlibrary_subtitle_flows_through_reconciliation(monkeypatch):
    monkeypatch.setattr(citation_verification, "lookup_crossref_doi", lambda *args, **kwargs: {"status": "not_found", "candidate": None, "provenance": {}})
    monkeypatch.setattr(citation_verification, "lookup_openlibrary_isbn", lambda isbn, **kwargs: {
        "status": "found", "candidate": {"subtitle": "A Study in Origins"}, "provenance": {"provider": "openlibrary"},
    })
    text = "The Book: A Study in Origins"
    document = {"structure": {"pages": [{"paragraphs": [{"node_id": "n1", "text": text}]}]}}

    result, report = citation_verification.verify_citation_metadata(
        {"title": "The Book", "ISBN": _ISBN}, document, "digital_pdf", {}, _config(),
    )

    correction = next(c for c in report["corrections"] if c["field"] == "subtitle")
    assert correction["value"] == "A Study in Origins"
    assert result.get("subtitle") == "A Study in Origins" or report["needs_review"]


def test_multiline_ocr_title_evidence_supported():
    """Printed titles split across extraction line breaks still validate."""
    blocks = [{"id": "p1_b1", "text": "论三位一\n体", "physical_page_index": 0, "printed_page_label": "1"}]
    evidence = [{"block_id": "p1_b1", "quote": "论三位一\n体"}]
    resolved = citation_verification.validate_block_evidence("title", "论三位一体", evidence, blocks)
    assert resolved and resolved["locator"]["char_start"] == 0


def test_multiline_latin_title_evidence_supported():
    blocks = [{"id": "p1_b2", "text": "GREGORY OF NYSSA A ND MACARIU\nS", "physical_page_index": 0}]
    evidence = [{"block_id": "p1_b2", "quote": "GREGORY OF NYSSA A ND MACARIU\nS"}]
    resolved = citation_verification.validate_block_evidence("title", "Gregory of Nyssa and Macarius", evidence, blocks)
    assert resolved


def test_whitespace_drift_quote_resolves_instead_of_raising():
    """Evidence quotes whose whitespace drifted from the OCR block text must
    resolve via the tolerant path, not raise on an exact re-index (sp1 gold
    evidence rescoring crashed here)."""
    blocks = [{"id": "p2_b1", "text": "A Study of the Divine\nLiturgy of St John", "physical_page_index": 1}]
    evidence = [{"block_id": "p2_b1", "quote": "A Study of the Divine Liturgy of St John"}]
    resolved = citation_verification.validate_block_evidence(
        "title", "A Study of the Divine Liturgy of St John", evidence, blocks)
    assert resolved and resolved["locator"]["char_start"] == 0


def test_invented_title_still_rejected_under_tolerance():
    blocks = [{"id": "a", "text": "Plain Title", "physical_page_index": 0}]
    assert citation_verification.validate_block_evidence(
        "title", "Invented", [{"block_id": "a", "quote": "Plain Title"}], blocks) is None


def test_full_width_digits_and_dashes_support_canonical_values():
    blocks = [
        {"id": "b_date", "text": "２０１２年３月第　一　版", "physical_page_index": 2},
        {"id": "b_isbn", "text": "ISBN ９７８‐７‐０３‐０３３６６１‐３", "physical_page_index": 2},
    ]
    assert citation_verification.validate_block_evidence(
        "issued", {"date-parts": [[2012]]},
        {"block_id": "b_date", "quote": "２０１２年３月第　一　版"}, blocks)
    assert citation_verification.validate_block_evidence(
        "ISBN", "978-7-03-033661-3",
        {"block_id": "b_isbn", "quote": "ISBN ９７８‐７‐０３‐０３３６６１‐３"}, blocks)


def test_evidence_lookup_survives_values_that_normalise_to_empty():
    # A lone soft hyphen normalises to an empty string; it must not satisfy
    # every quote and must not break the candidate/normal-form alignment.
    assert citation_verification._find_evidence("\u00ad", [{"quote": "anything"}]) is None
    assert citation_verification._find_evidence(
        "2012", [{"quote": "２０１２年３月第　一　版"}]
    ) is not None


def test_roman_year_does_not_verify_month_or_day():
    quote = [{"quote": "PARISIIS MDCCCCXLIX"}]

    assert citation_verification._find_evidence({"date-parts": [[1949]]}, quote) == quote[0]
    assert citation_verification._find_evidence({"date-parts": [[1949, 6]]}, quote) is None
    assert citation_verification._find_evidence({"date-parts": [[1949, 6, 1]]}, quote) is None
