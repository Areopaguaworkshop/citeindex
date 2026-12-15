"""Compare first-pass and source-reviewed ScienceMetaBench predictions."""

import argparse
import json
from collections import Counter
from pathlib import Path

from score import _prediction_rows, evaluated_fields, field_correct, record_correct


def load_rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--first-pass", type=Path, required=True)
    parser.add_argument("--reviewed", type=Path)
    args = parser.parse_args()

    gold = load_rows(args.manifest)
    first = _prediction_rows(load_rows(args.first_pass))
    reviewed = _prediction_rows(load_rows(args.reviewed)) if args.reviewed else {}
    print(json.dumps(compare(gold, first, reviewed if args.reviewed else None), indent=2))


def compare(gold, first, reviewed=None):
    transitions = Counter()
    field_transitions = {}
    field_misses = Counter()
    details = []
    for row in gold:
        fields = evaluated_fields(row)
        if not fields:
            continue
        source_id = row["id"]
        before = first.get(source_id, {})
        after = (reviewed or {}).get(source_id, {})
        for prediction in (before, after):
            digest = prediction.get("source_sha256")
            if digest is not None and digest != row.get("source_sha256"):
                raise ValueError(f"source digest mismatch for {source_id}")
        misses = [field for field in sorted(fields) if not field_correct(row, before, field)]
        field_misses.update(misses)
        detail = {"id": source_id, "first_pass_status": before.get("status", "missing"),
                  "first_pass_misses": misses}
        if reviewed is not None:
            was_correct = record_correct(row, before, "strict")
            is_correct = record_correct(row, after, "strict")
            outcome = {(True, True): "preserved", (False, True): "repaired",
                       (True, False): "regressed", (False, False): "still_wrong"}
            transition = outcome[was_correct, is_correct]
            transitions[transition] += 1
            detail["transition"] = transition
            detail["reviewed_status"] = after.get("status", "missing")
            detail["reviewed_misses"] = [
                field for field in sorted(fields) if not field_correct(row, after, field)
            ]
            for field in sorted(fields):
                field_transition = outcome[field not in misses, field not in detail["reviewed_misses"]]
                field_transitions.setdefault(field, Counter())[field_transition] += 1
        details.append(detail)
    return {"scored": len(details), "first_pass_field_misses": field_misses,
            "transitions": transitions, "field_transitions": field_transitions, "records": details}


if __name__ == "__main__":
    main()
