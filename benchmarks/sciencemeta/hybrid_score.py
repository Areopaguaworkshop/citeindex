"""Score three frozen benchmark arms after extraction and review finish."""
import argparse
import json
from collections import Counter
from pathlib import Path

from score import evaluated_fields, record_correct, score


def load(path):
    rows = {}
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            rows[row["id"]] = row
    return rows


def compare(references, paths):
    report, outcomes = {}, {}
    for name, path in paths.items():
        rows = load(path)
        if rows.keys() != references.keys():
            raise ValueError(f"{name} and reference IDs differ")
        eligible = {key: row for key, row in rows.items() if row.get("status") == "ok"}
        stats = score(list(references.values()), eligible)
        stats["status_counts"] = dict(Counter(row["status"] for row in rows.values()))
        audits = [row["reverify_audit"] for row in rows.values() if "reverify_audit" in row]
        stats["review_requests"] = len(audits)
        stats["review_calls"] = sum(not audit["cache_hit"] for audit in audits)
        stats["review_cache_hits"] = sum(audit["cache_hit"] for audit in audits)
        latencies = sorted(audit["seconds"] for audit in audits)
        stats["review_p95_seconds_including_cache_hits"] = latencies[(95 * len(latencies) + 99) // 100 - 1] if latencies else None
        outcomes[name] = {key: bool(record_correct(references[key], row, "strict"))
                          for key, row in eligible.items() if evaluated_fields(references[key])}
        if name != "baseline":
            pairs = [(old, outcomes[name][key]) for key, old in outcomes["baseline"].items()
                     if key in outcomes[name]]
            stats["matched_complete"] = {"n": len(pairs), "gains": pairs.count((False, True)),
                                         "losses": pairs.count((True, False))}
        report[name] = stats
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gold", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--selective", type=Path, required=True)
    parser.add_argument("--full", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report = compare(load(args.gold), {"baseline": args.baseline,
                                      "selective": args.selective, "full": args.full})
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
