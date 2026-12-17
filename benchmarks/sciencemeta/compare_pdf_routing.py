"""Compare deterministic PDF routes on frozen text and separately labelled sources."""
from __future__ import annotations

import argparse
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from time import perf_counter

from citeindex.ingestion.models import IngestionConfig
from citeindex.ingestion.pipelines.dspy_extract import locate_bibliographic_pages


def _wilson(hits: int, total: int) -> list[float] | None:
    if total <= 0:
        return None
    z = 1.96
    p = hits / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return [round(max(0.0, centre - margin), 6), round(min(1.0, centre + margin), 6)]


def summarize(records: list[dict], *, labels: dict | None = None) -> dict:
    """Compute class-level metrics, coverage, abstentions and confidence intervals."""
    labels = labels or {}
    typed = [row for row in records if row.get("expected")]
    labels_types = {name for row in typed for name in (row["expected"], row["predicted"]) if name}
    per_class = {}
    for name in sorted(labels_types):
        tp = sum(row["expected"] == row["predicted"] == name for row in typed)
        predicted = sum(row["predicted"] == name for row in typed)
        expected = sum(row["expected"] == name for row in typed)
        precision = tp / predicted if predicted else 0.0
        recall = tp / expected if expected else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        per_class[name] = {
            "precision": {"hits": tp, "n": predicted, "value": round(precision, 6),
                          "ci95": _wilson(tp, predicted)},
            "recall": {"hits": tp, "n": expected, "value": round(recall, 6),
                       "ci95": _wilson(tp, expected)},
            "f1": round(f1, 6),
        }
    supported_classes = [name for name in per_class
                         if per_class[name]["recall"]["n"] > 0]
    macro_f1 = (sum(per_class[name]["f1"] for name in supported_classes) / len(supported_classes)
                if supported_classes else 0.0)
    confusion: dict[str, dict[str, int]] = defaultdict(dict)
    for row in typed:
        expected = row["expected"]
        predicted = row.get("predicted") or "unknown"
        confusion.setdefault(expected, {})
        confusion[expected][predicted] = confusion[expected].get(predicted, 0) + 1
    known_pages = [row for row in records if row.get("title_pages")]
    pages_found = sum(bool(row.get("title_page_found")) for row in known_pages)
    coverage = sum(row.get("route") == "python" for row in records)
    typed_correct = sum(row["expected"] == row["predicted"] for row in typed)
    return {
        "records": len(records),
        "typed_records": len(typed),
        "type_accuracy": {
            "hits": typed_correct, "n": len(typed),
            "value": round(typed_correct / len(typed), 6) if typed else 0.0,
            "ci95": _wilson(typed_correct, len(typed)),
        },
        "macro_f1": round(macro_f1, 6),
        "per_class": per_class,
        "confusion": dict(confusion),
        "automatic_coverage": {"hits": coverage, "n": len(records),
                               "value": round(coverage / len(records), 6) if records else 0.0},
        "abstentions": {
            "unknown_type": sum(row.get("predicted") == "unknown" for row in records),
            "no_selected_pages": sum(not row.get("pages") for row in records),
        },
        "title_page_recall": {
            "hits": pages_found, "n": len(known_pages),
            "value": round(pages_found / len(known_pages), 6) if known_pages else 0.0,
            "ci95": _wilson(pages_found, len(known_pages)),
        },
        "breakdowns": _breakdowns(records, labels),
    }


def _breakdowns(records: list[dict], labels: dict) -> dict:
    groups: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for row in records:
        label = labels.get(row.get("id"), {})
        for key in ("language", "length_band", "modality"):
            value = label.get(key)
            if value is not None:
                groups[key][str(value)].append(row)
    result = {}
    for key, buckets in groups.items():
        result[key] = {}
        for value, rows in sorted(buckets.items()):
            typed = [row for row in rows if row.get("expected")]
            known = [row for row in rows if row.get("title_pages")]
            result[key][value] = {
                "records": len(rows),
                "type_accuracy": {
                    "hits": sum(row["expected"] == row["predicted"] for row in typed),
                    "n": len(typed),
                },
                "title_page_recall": {
                    "hits": sum(bool(row.get("title_page_found")) for row in known),
                    "n": len(known),
                },
            }
    return result


ROUTING_ARMS = {
    "legacy": (False, "soft"),
    "evidence_only": (True, "none"),
    "hard_50": (True, "hard50"),
    "modern": (True, "soft"),
}


def compare(frozen, labels, *, conflict_model=None):
    from unittest.mock import patch

    arms = dict(ROUTING_ARMS)
    lm = None
    if conflict_model:
        from citeindex.llm import get_llm_model

        arms["modern_with_conflict_review"] = (True, "soft")
        lm = get_llm_model(conflict_model, temperature=0.1)
    report = {mode: [] for mode in arms}
    for row in frozen:
        key = row["id"]
        if key not in labels:
            continue
        label = labels[key]
        for mode, (modern, policy) in arms.items():
            cfg = IngestionConfig(
                evidence_window="hybrid", modern_pdf_routing=modern,
                pdf_length_policy=policy, pages=label.get("pages"),
            )
            blocks = row["source_blocks"]
            started = perf_counter()
            if mode == "modern_with_conflict_review":
                cfg.llm_model = conflict_model
                _, audit = locate_bibliographic_pages(blocks, label["page_count"], cfg, lm, "unknown")
            else:
                # Return an empty reply so fallback routes are reported without cloud calls.
                with patch("citeindex.ingestion.pipelines.dspy_extract.dspy.Predict") as predict:
                    predict.return_value.return_value = None
                    _, audit = locate_bibliographic_pages(
                        blocks, label["page_count"], cfg, None, "unknown",
                    )
            pages = {item["page"] for item in audit["selected_pages"]}
            title_pages = label.get("title_pages") or []
            report[mode].append({
                "id": key, "expected": label.get("type"), "predicted": audit["document_type"],
                "route": audit["locator_route"], "pages": sorted(pages), "title_pages": title_pages,
                "title_page_found": bool(pages.intersection(title_pages)),
                "scope": audit.get("scope_label"), "document_category": audit.get("document_category"),
                "excluded_pages": audit["excluded_reference_pages"],
                "model_calls": audit.get("locator_calls", 0) if mode == "modern_with_conflict_review" else 0,
                "seconds": round(perf_counter() - started, 4),
            })
    if any(len(rows) != len(labels) or {r["id"] for r in rows} != set(labels)
           for rows in report.values()):
        raise ValueError("Every labelled PDF must have exactly one set of frozen blocks")
    return {mode: {
        "type_matches": sum(row["expected"] == row["predicted"] for row in rows
                            if row.get("expected")),
        "title_page_matches": sum(row["title_page_found"] for row in rows),
        "routes": dict(Counter(row["route"] for row in rows)),
        "model_calls": sum(row["model_calls"] for row in rows),
        "metrics": summarize(rows, labels=labels),
        "records": rows,
    } for mode, rows in report.items()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frozen", type=Path, required=True)
    parser.add_argument("--labels", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--conflict-model", help="Explicitly enable a fifth arm with model fallback")
    args = parser.parse_args()
    with args.frozen.open(encoding="utf-8") as stream:
        report = compare(map(json.loads, stream), json.loads(args.labels.read_text(encoding="utf-8")),
                         conflict_model=args.conflict_model)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
