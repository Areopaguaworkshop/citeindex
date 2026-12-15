"""Replay deterministic recovery over archived hybrid outputs, without model calls."""
import json
import sys
from copy import deepcopy
from pathlib import Path

import pymupdf

from citeindex.ingestion.pipelines.dspy_extract import _edition_conflict, build_source_blocks
from citeindex.ingestion.pipelines.pdf_recovery import recover
from benchmarks.sciencemeta.score import evaluated_fields, field_correct, record_correct


def replay(root, destination):
    predictions = {r["id"]: r for r in map(json.loads, (root / "hybrid/predictions.jsonl").read_text().splitlines())}
    with destination.open("x") as report:
        for row in map(json.loads, (root / "manifest.jsonl").read_text().splitlines()):
            original = predictions[row["id"]]
            with pymupdf.open(row["source_path"]) as doc:
                blocks = build_source_blocks([[b[4] for b in page.get_text("blocks")] for page in doc])
            for scope in ("first10", "full"):
                available = [b for b in blocks if scope == "full" or b["physical_page_index"] < 10]
                pred = deepcopy(original)
                csl = pred.get("csl") or {}
                audit = recover(available, csl, csl.get("_field_evidence", {}),
                                csl.get("_field_confidence", {}), {}, {}, {}, {}, 0.8,
                                None, [], _edition_conflict(csl, available))
                fields = sorted(evaluated_fields(row))
                result = dict(id=row["id"], scope=scope, archived_status=pred["status"], audit=audit,
                              discovery_only=pred["status"] != "ok" or csl.get("type") == "article-journal")
                if result["discovery_only"]:
                    pred = original
                for label, attempt in (("before", original), ("after", pred)):
                    result[label] = dict(strict=record_correct(row, attempt, "strict"),
                                         fields={f: field_correct(row, attempt, f) for f in fields})
                print(json.dumps(result, ensure_ascii=False), file=report)
                print(row["id"][:5], scope, [sum(result[k]["fields"].values()) for k in ("before", "after")],
                      [(c["field"], c["after"]) for c in audit["changes"]], audit["field_pages"].get("author"))


if __name__ == "__main__":
    replay(Path(sys.argv[1]), Path(sys.argv[2]))
