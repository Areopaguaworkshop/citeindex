"""Audit archived paired predictions against native PDF text without rescoring gold."""
import json
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path

import pymupdf

from score import evaluated_fields, field_correct, record_correct


def compact(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).casefold()


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def audit(root, output):
    gold = rows(root / "manifest.jsonl")
    for lane in ("locator", "hybrid"):
        predictions = rows(root / lane / "predictions.jsonl")
        by_id = {p["id"]: p for p in predictions}
        if len(predictions) != len(gold) or set(by_id) != {r["id"] for r in gold}:
            raise ValueError("Expected exactly one prediction per manifest ID")
        totals = Counter()
        for row in gold:
            pred = by_id[row["id"]]
            csl = pred.get("csl") or {}
            strict = bool(record_correct(row, pred, "strict"))
            totals["records"] += 1
            totals["strict"] += strict
            with pymupdf.open(row["source_path"]) as doc:
                pages = {}
                for field in sorted(evaluated_fields(row)):
                    ev = (csl.get("_field_evidence") or {}).get(field) or {}
                    spans = ev if isinstance(ev, list) else ev.get("spans") or [ev]
                    checks = []
                    for span in spans:
                        page = (span.get("locator") or {}).get("physical_page_index")
                        quote = span.get("quote") or ""
                        valid = isinstance(page, int) and 0 <= page < len(doc)
                        if valid and page not in pages:
                            pages[page] = compact(doc[page].get_text())
                        match = compact(quote) in pages[page] if valid and quote.strip() else None
                        checks.append(dict(page=page + 1 if valid else None, quote=quote, match=match))
                    status = ("failed_run" if pred["status"] != "ok" else
                              "missing" if not csl.get(field) else
                              "quotes_found" if checks and all(c["match"] for c in checks) else
                              "unresolved")
                    totals[status] += 1
                    print(json.dumps(dict(lane=lane, id=row["id"], field=field,
                          record_strict=strict, field_strict=field_correct(row, pred, field),
                          expected=row["csl"].get(field), actual=csl.get(field),
                          checks=checks, status=status, human_verdict=None),
                          ensure_ascii=False), file=output)
        print(lane, dict(totals))


if __name__ == "__main__":
    with Path(sys.argv[2]).open("x") as output:
        audit(Path(sys.argv[1]), output)
