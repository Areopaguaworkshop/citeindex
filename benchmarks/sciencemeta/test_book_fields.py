from types import SimpleNamespace

from book_fields import SIGNATURES, extract, resolve, sig, valid_isbn


def test_expanded_blocks_recover_year_and_reject_unlocated_title():
    first = [{"id": "stamp", "text": "Boston Public Library 1853"}]
    expanded = [{"id": "verso", "text": "Copyright 1975"}]

    def event(block, year, role):
        return sig.DatedEvent(
            year=year, month=None, day=None, event=role, edition_as_printed=None,
            evidence=[sig.SourceSpan(block_id=block["id"], quote=block["text"])],
        )

    def dates(source_blocks):
        if source_blocks == first:
            return SimpleNamespace(events=[event(first[0], 1853, "other")])
        return SimpleNamespace(events=[event(expanded[0], 1975, "copyright")])

    predictors = {
        field: lambda source_blocks, output=output: SimpleNamespace(**{output: []})
        for field, (_, output) in SIGNATURES.items()
    }
    predictors["issued"] = dates
    predictors["title"] = lambda source_blocks: SimpleNamespace(candidates=[
        sig.TitleCandidate(title="False title", subtitle=None, volume_designation=None,
                           evidence=[sig.SourceSpan(block_id="stamp", quote="False title")])
    ])
    result = extract({"csl": {"title": "Child of Night"}, "source_blocks": first},
                     predictors, expanded)
    assert result["csl"] == {"title": "Child of Night", "issued": {"date-parts": [[1975]]}}
    assert len(result["book_field_attempts"]["issued"]) == 2


def test_isbn_preserves_leading_zero_and_abstains_on_multiple_formats():
    assert valid_isbn("0-13-152358-9")
    assert not valid_isbn("13-152358-9")
    candidates = [
        sig.BookIdentifier(isbn_as_printed=isbn, format_as_printed=label,
                           evidence=[sig.SourceSpan(block_id="verso", quote=isbn)])
        for isbn, label in [("978-3-031-09954-0", None), ("978-3-031-09955-7", "eBook")]
    ]
    assert resolve("ISBN", candidates)[0] is None


def test_title_preserves_existing_title_on_unsupported_field_assignment():
    block = {"id": "cover", "text": "Onion Smudge\nVol. XX, No. 9"}
    candidate = sig.TitleCandidate(
        title="Onion Smudge", subtitle="Vol. XX, No. 9", volume_designation=None,
        evidence=[sig.SourceSpan(block_id=block["id"], quote=block["text"])],
    )
    predictors = {
        field: lambda source_blocks, output=output: SimpleNamespace(**{output: []})
        for field, (_, output) in SIGNATURES.items()
    }
    predictors["title"] = lambda source_blocks: SimpleNamespace(candidates=[candidate])
    result = extract({"csl": {"title": "Onion Smudge"}, "source_blocks": [block]}, predictors)
    assert result["csl"] == {"title": "Onion Smudge"}
    assert result["book_field_attempts"]["title"][-1]["outcome"] == "baseline_title_disagreement"
