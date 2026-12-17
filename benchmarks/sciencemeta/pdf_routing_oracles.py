"""Measure routing with a known category and title recovery with known pages."""
import argparse
import json
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import score

from citeindex.ingestion.models import IngestionConfig
from citeindex.ingestion.pipelines.dspy_extract import (
    _title_leaf_candidate,
    locate_bibliographic_pages,
)

TYPE_OVERRIDES = {"article-journal": "paper"}


def run(predictions, labels, references):
    routing, titles = [], []
    for row in predictions:
        key = row["id"]
        blocks = row["source_blocks"]
        label = labels.get(key)
        if label:
            for known in (False, True):
                override = TYPE_OVERRIDES.get(label["type"], label["type"]) if known else None
                config = IngestionConfig(modern_pdf_routing=True, evidence_window="hybrid",
                                         doc_type_override=override)
                with patch("citeindex.ingestion.pipelines.dspy_extract.dspy.Predict") as predictor:
                    predictor.return_value.return_value = None
                    _, audit = locate_bibliographic_pages(blocks, label["page_count"], config, None, "unknown")
                pages = {item["page"] for item in audit["selected_pages"]}
                routing.append({"id": key, "category_supplied": known, "category": audit["document_type"],
                                "pages": sorted(pages), "fallback": audit["locator_route"] != "python",
                                "hit": bool(pages.intersection(label["title_pages"]))})
        gold = references.get(key)
        if not gold or "title" not in score.evaluated_fields(gold):
            continue
        ref_page = gold.get("field_evidence", {}).get("title", {}).get("page")
        if not isinstance(ref_page, int):
            continue
        previous = score.field_correct(gold, row, "title")
        visible = any(b.get("physical_page_index") == ref_page - 1 for b in blocks)
        selection = {"selected_pages": [{"page": ref_page, "role": "title_page"}]}
        candidate = _title_leaf_candidate(blocks, selection) if visible else None
        csl = dict(row["csl"])
        if candidate:
            csl["title"] = candidate["title"]
            csl.pop("subtitle", None)
            if candidate["subtitle"]:
                csl["subtitle"] = candidate["subtitle"]
        revised = {**row, "csl": csl}
        titles.append({
            "id": key, "page_available": visible, "candidate": bool(candidate),
            "before": previous, "after": score.field_correct(gold, revised, "title"),
            "record_before": bool(score.record_correct(gold, row, "strict")),
            "record_after": bool(score.record_correct(gold, revised, "strict")),
        })
    stats = Counter((r["before"], r["after"]) for r in titles)
    return {
        "routing": routing, "titles": titles,
        "summary": {
            "title_rows": len(titles), "unavailable_pages": sum(not r["page_available"] for r in titles),
            "candidates": sum(r["candidate"] for r in titles),
            "title_before": sum(r["before"] for r in titles), "title_after": sum(r["after"] for r in titles),
            "gains": stats[False, True], "losses": stats[True, False],
            "complete_before": sum(r["record_before"] for r in titles),
            "complete_after": sum(r["record_after"] for r in titles),
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("predictions", "labels", "references", "out"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    with args.references.open() as stream:
        references = {r["id"]: r for r in map(json.loads, stream)}
    with args.predictions.open() as stream:
        result = run(map(json.loads, stream), json.loads(args.labels.read_text()), references)
    args.out.write_text(json.dumps(result, indent=2) + "\n")
