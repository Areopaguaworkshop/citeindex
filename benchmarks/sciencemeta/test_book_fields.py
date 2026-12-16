from types import SimpleNamespace

from book_fields import SIGNATURES, apply_results, contributor_evidence, extract, resolve, sig, valid_isbn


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


def test_contributor_list_is_not_accepted_as_author():
    byline = sig.Contributor(
        printed_name="曾津津", role="author",
        evidence=[sig.SourceSpan(block_id="b0", quote="曾津津 编著")],
    )
    contributor = sig.Contributor(
        printed_name="杨林丽", role="author",
        evidence=[sig.SourceSpan(
            block_id="b5",
            quote="杨林丽、周海燕等老师也参与了本书部分章节的编写",
        )],
    )
    value, chosen = resolve("author", [byline, contributor])
    assert value == [{"literal": "曾津津"}]
    assert chosen == [byline]


def test_existing_author_is_not_replaced_by_a_superset():
    baseline = {"csl": {"author": [{"literal": "曾津津"}]}}
    result = apply_results(baseline, {
        "author": ([{"literal": "曾津津"}, {"literal": "杨林丽"}], []),
    })
    assert result["csl"]["author"] == [{"literal": "曾津津"}]
    assert result["book_field_attempts"]["author"][-1]["outcome"] == \
        "baseline_author_disagreement"


def test_contribution_chapter_and_toc_entries_are_not_authors():
    chapter_contributor = sig.Contributor(
        printed_name="丁学俊", role="author",
        evidence=[sig.SourceSpan(
            block_id="ocr_3", quote="华中理工大学丁学俊编\n写了第九章至第十一章")],
    )
    toc_name = sig.Contributor(
        printed_name="张令珩", role="author",
        evidence=[sig.SourceSpan(block_id="ocr_1", quote="张令珩(19)")],
    )
    assert contributor_evidence(chapter_contributor) is True
    assert contributor_evidence(toc_name) is True


def test_existing_author_is_preserved_on_variant_disagreement():
    baseline = {"csl": {"author": [
        {"family": "卢特考斯基", "given": "马雷克"},
    ]}}
    result = apply_results(baseline, {
        "author": ([{"literal": "马雷克·卢特考夫斯基"}], []),
    })
    assert result["csl"]["author"] == [{"family": "卢特考斯基", "given": "马雷克"}]
    assert result["book_field_attempts"]["author"][-1]["outcome"] == \
        "baseline_author_disagreement"


def test_glued_role_author_is_replaced():
    baseline = {"csl": {"author": [{"literal": "魏斐德著梁禾"}]}}
    result = apply_results(baseline, {
        "author": ([{"literal": "魏斐德"}], []),
    })
    assert result["csl"]["author"] == [{"literal": "魏斐德"}]


def test_incomplete_cjk_name_is_completed_but_superset_is_rejected():
    # A transliterated given-name completion is a real improvement.
    baseline = {"csl": {"author": [{"literal": "哈维"}]}}
    result = apply_results(baseline, {
        "author": ([{"literal": "威廉·哈维"}], []),
    })
    assert result["csl"]["author"] == [{"literal": "威廉·哈维"}]

    # Adding contributor names to an already-correct author is still rejected.
    baseline = {"csl": {"author": [{"literal": "曾津津"}]}}
    result = apply_results(baseline, {
        "author": ([{"literal": "曾津津"}, {"literal": "杨林丽"}], []),
    })
    assert result["csl"]["author"] == [{"literal": "曾津津"}]
    assert result["book_field_attempts"]["author"][-1]["outcome"] == \
        "baseline_author_disagreement"
