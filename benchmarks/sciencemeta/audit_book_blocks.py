"""Locate literal gold clues and extraction failures in saved book OCR runs."""

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

from book_fields import normalized, supported
from census import read_manifest, read_predictions
from score import _prediction_rows, evaluated_fields, field_correct

from citeindex.ingestion.pipelines.book_field_signatures import BookIdentifier, DatedEvent


def clue_parts(csl, field):
    value = csl[field]
    if field == "author":
        return [name.get("literal") or name["family"] for name in value]
    if field == "issued":
        return [str(value["date-parts"][0][0])]
    if field == "title":
        return [value, *([csl["subtitle"]] if csl.get("subtitle") else [])]
    return [str(value)]


def locate(record, parts):
    blocks = record.get("source_blocks", [])
    return [
        [block.get("physical_page_index") for block in blocks
         if normalized(part) in normalized(block["text"])]
        for part in parts
    ]


def attempt_outcome(field, record, attempts):
    if not attempts:
        return "no_attempt"
    if any(attempt.get("accepted") for attempt in attempts):
        return "accepted_mismatch"
    if any(attempt.get("error") for attempt in attempts):
        return "extraction_error"
    candidates = [value for attempt in attempts for value in attempt.get("candidates", [])]
    if not candidates:
        return "no_candidates"
    model = {"issued": DatedEvent, "ISBN": BookIdentifier}[field]
    blocks = {block["id"]: block["text"] for block in record.get("source_blocks", [])}
    if any(supported(field, model.model_validate(candidate), blocks) for candidate in candidates):
        return "supported_but_unresolved"
    return "failed_evidence_check"


def fingerprint(path):
    with path.open("rb") as stream:
        return {"path": str(path.resolve()), "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "baseline", "expanded", "signatures", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    baseline, expanded, signatures = [
        _prediction_rows(read_predictions(path)) for path in (args.baseline, args.expanded, args.signatures)
    ]
    counts = {}
    records = []
    unresolved_attempts = {"issued": Counter(), "ISBN": Counter()}
    for row in read_manifest(args.manifest):
        source = row["id"]
        before, after, candidate = (run.get(source, {}) for run in (baseline, expanded, signatures))
        for field in sorted(evaluated_fields(row)):
            if not row["csl"].get(field):
                continue
            baseline_correct = field_correct(row, before, field)
            signature_correct = field_correct(row, candidate, field)
            if baseline_correct and signature_correct:
                continue
            parts = clue_parts(row["csl"], field)
            first = locate(before, parts)
            extra = locate(after, parts)
            field_counts = counts.setdefault(field, Counter())
            field_counts["baseline_correct" if baseline_correct else "baseline_wrong"] += 1
            if not baseline_correct:
                expanded_status = ("literal_clues_on_both" if all(first) and all(extra)
                                   else "literal_clues_baseline_only" if all(first)
                                   else "literal_clues_expanded_only" if all(extra)
                                   else "literal_clues_incomplete")
                field_counts[expanded_status] += 1
                field_counts["expanded_ingestion_correct"] += field_correct(row, after, field)
            attempts = candidate.get("book_field_attempts", {}).get(field, [])
            outcome = None
            if field in unresolved_attempts and not signature_correct:
                outcome = attempt_outcome(field, before, attempts)
                unresolved_attempts[field][outcome] += 1
            records.append({
                "id": source, "field": field, "gold": row["csl"][field], "literal_clues": parts,
                "baseline_pages_zero_based": first, "expanded_pages_zero_based": extra,
                "baseline_correct": baseline_correct, "signature_correct": signature_correct,
                "expanded_correct": field_correct(row, after, field),
                "baseline": (before.get("csl") or {}).get(field),
                "signature": (candidate.get("csl") or {}).get(field),
                "expanded": (after.get("csl") or {}).get(field),
                "attempt_outcome": outcome,
                "attempts": attempts,
            })
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({
        "method": "Normalized literal substring per block. A hit can be incidental and a miss can reflect spelling, OCR, or layout.",
        "inputs": {name: fingerprint(getattr(args, name)) for name in ("manifest", "baseline", "expanded", "signatures")},
        "counts": counts, "unresolved_attempts": unresolved_attempts, "records": records,
    }, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
