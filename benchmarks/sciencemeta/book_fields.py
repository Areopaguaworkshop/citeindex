"""Compare five evidence-backed DSPy signatures on saved book PDF blocks."""

import argparse
import hashlib
import json
import re
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from functools import cache
from pathlib import Path

import dspy
from census import read_manifest, read_predictions, run_attempt
from paired import compare
from recover_evidence import select_pages
from score import _prediction_rows
from score import main as score_run

from citeindex.ingestion.pipelines import book_field_signatures as sig
from citeindex.llm import get_llm_model

SIGNATURES = {
    "title": (sig.ExtractBookTitle, "candidates"),
    "author": (sig.ExtractBookAuthors, "contributors"),
    "publisher": (sig.ExtractBookPublisher, "organizations"),
    "issued": (sig.ExtractBookIssued, "events"),
    "ISBN": (sig.ExtractBookISBN, "identifiers"),
}


def normalized(value):
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())


_CONTRIBUTOR_EVIDENCE_RE = re.compile(
    r"(?:参加|参与)[^。\n]{0,30}(?:编写|撰稿|写作|创作)"
    r"|(?:编写|撰稿)[^。\n]{0,10}(?:工作|人员)"
    r"|等[^。\n]{0,12}(?:老师|人|同志)?[^。\n]{0,8}(?:参与|参加)[^。\n]{0,30}(?:编写|撰稿|写作)"
    r"|(?:编\s*写|撰\s*写|编\s*著|撰\s*稿)\s*了?\s*第[一二三四五六七八九十百零〇0-9]+章"
    r"|\(\s*\d+\s*\)\s*$"
)
_ROLE_MARKER_RE = re.compile(r"[著編编撰译譯]")


def contributor_evidence(candidate):
    """True when every evidence span only names a contributor, not a byline."""
    spans = getattr(candidate, "evidence", None) or []
    return bool(spans) and all(
        _CONTRIBUTOR_EVIDENCE_RE.search(str(span.quote or "")) for span in spans
    )


def malformed_author(value):
    """True when an existing literal author carries glued role text."""
    items = value if isinstance(value, list) else [value]
    for item in items:
        if isinstance(item, dict):
            literal = item.get("literal")
            if literal and _ROLE_MARKER_RE.search(str(literal)):
                return True
            parts = " ".join(str(item.get(key) or "") for key in ("given", "family"))
            if _ROLE_MARKER_RE.search(parts):
                return True
    return False


def _author_name(value):
    if isinstance(value, dict):
        literal = value.get("literal")
        if literal:
            return str(literal)
        return " ".join(str(value.get(part) or "") for part in ("given", "family")).strip()
    return str(value or "")


def valid_isbn(value):
    digits = re.sub(r"[\s-]", "", value).upper()
    if re.fullmatch(r"\d{9}[\dX]", digits, re.ASCII):
        return sum((10-i) * (10 if c == "X" else int(c)) for i, c in enumerate(digits)) % 11 == 0
    if re.fullmatch(r"97[89]\d{10}", digits, re.ASCII):
        return sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(digits)) % 10 == 0
    return False


def resolve(field, candidates):
    if field == "author":
        authors = [
            c for c in candidates
            if c.role == "author" and not contributor_evidence(c)
        ]
        names = {normalized(c.printed_name): c.printed_name for c in authors}
        return [{"literal": name} for name in names.values()] or None, authors
    if field == "publisher":
        publishers = [c for c in candidates if c.role in {"publisher", "imprint"}]
        names = {normalized(c.name): c.name for c in publishers}
        return next(iter(names.values())) if len(names) == 1 else None, publishers
    if field == "issued":
        for roles in ({"publication", "edition"}, {"copyright"}):
            events = [c for c in candidates if c.event in roles]
            if events:
                years = {c.year for c in events}
                return {"date-parts": [[years.pop()]]} if len(years) == 1 else None, events
    if field == "ISBN":
        valid = [c for c in candidates if valid_isbn(c.isbn_as_printed)]
        values = {normalized(c.isbn_as_printed): c.isbn_as_printed for c in valid}
        return next(iter(values.values())) if len(values) == 1 else None, valid
    if field == "title":
        titles = {}
        for c in candidates:
            if normalized(c.title) in {"责任编辑", "主编", "isbn", "copyright"}:
                continue
            title = c.title
            titles[normalized(title + (c.subtitle or ""))] = (title, c.subtitle, c)
        if len(titles) == 1:
            title, subtitle, candidate = next(iter(titles.values()))
            return (title, subtitle), [candidate]
    return None, []


def supported(field, candidate, blocks):
    spans = candidate.evidence
    if any(span.quote not in blocks.get(span.block_id, "") for span in spans):
        return False
    quoted = normalized(" ".join(span.quote for span in spans))
    values = {
        "title": lambda: [candidate.title, candidate.subtitle, candidate.volume_designation],
        "author": lambda: [candidate.printed_name],
        "publisher": lambda: [candidate.name],
        "issued": lambda: [str(candidate.year)],
        "ISBN": lambda: [candidate.isbn_as_printed, candidate.format_as_printed],
    }[field]()
    return all(normalized(value) in quoted for value in values if value)


def extract_field(field, record, predictor, extra=None, lm=None):
    output = SIGNATURES[field][1]
    attempts = []
    stages = [record.get("source_blocks") or []]
    if extra:
        stages.append(extra)
    for blocks in stages:
        if callable(blocks):
            blocks = blocks()
        if not blocks:
            continue
        try:
            if lm is None:
                candidates = getattr(predictor(source_blocks=blocks), output)
            else:
                with dspy.context(lm=lm):
                    candidates = getattr(predictor(source_blocks=blocks), output)
            by_id = {b["id"]: b["text"] for b in blocks}
            eligible = [c for c in candidates if supported(field, c, by_id)]
            value, chosen = resolve(field, eligible)
            attempts.append({"block_ids": list(by_id),
                             "outcome": ("accepted" if value else "no_candidates" if not candidates
                                         else "unsupported" if not eligible else "unresolved"),
                             "supported": [c.model_dump() for c in eligible],
                             "candidates": [c.model_dump() for c in candidates],
                             "accepted": [c.model_dump() for c in chosen] if value else []})
        except Exception as error:
            attempts.append({"error": str(error)})
            continue
        if value:
            return value, attempts
    return None, attempts


def extract(record, predictors, extra=None, lm=None):
    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = {field: pool.submit(extract_field, field, record, predictors[field], extra, lm)
                   for field in SIGNATURES}
        results = {field: future.result() for field, future in futures.items()}
    return apply_results(record, results)


def apply_results(record, results):
    csl = dict(record.get("csl") or {})
    review = {}
    for field, (value, attempts) in results.items():
        if value and field == "title" and csl.get("title"):
            title, subtitle = value
            # Preserve existing title boundaries until the discrepancy is reviewed.
            proposed = normalized(title + (subtitle or ""))
            prior = normalized(csl["title"] + (csl.get("subtitle") or ""))
            if proposed != prior:
                attempts = [*attempts, {"outcome": "baseline_title_disagreement",
                                       "proposed": value}]
            value = None
        if value:
            if field == "author" and csl.get("author"):
                prior_names = {
                    normalized(_author_name(item))
                    for item in (csl["author"] if isinstance(csl["author"], list) else [csl["author"]])
                    if normalized(_author_name(item))
                }
                proposed_names = {
                    normalized(_author_name(item)) for item in value
                    if normalized(_author_name(item))
                }
                if prior_names and proposed_names:
                    completion = all(
                        any(prior != proposed and prior in proposed for proposed in proposed_names)
                        for prior in prior_names
                    )
                    if prior_names == proposed_names:
                        value = None
                    elif malformed_author(csl["author"]) or completion:
                        # Replace only for malformed values (glued role text) or
                        # a strict one-name completion such as 哈维 -> 威廉·哈维.
                        pass
                    else:
                        attempts = [*attempts, {"outcome": "baseline_author_disagreement",
                                               "proposed": value}]
                        value = None
        if value:
            if field == "title":
                value, subtitle = value
                csl.pop("subtitle", None)
                if subtitle:
                    csl["subtitle"] = subtitle
            csl[field] = value
        review[field] = attempts
    return {**record, "csl": csl, "book_field_attempts": review}


def replay(record, saved):
    results = {}
    for field, attempts in saved.get("book_field_attempts", {}).items():
        model = SIGNATURES[field][0].output_fields[SIGNATURES[field][1]].annotation.__args__[0]
        value = None
        for attempt in attempts:
            blocks = {b["id"]: b["text"] for b in record.get("source_blocks", [])}
            candidates = [model.model_validate(c) for c in attempt.get("candidates", [])]
            value, _ = resolve(field, [c for c in candidates if supported(field, c, blocks)])
            if value:
                break
        results[field] = value, attempts
    return apply_results(record, results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--expanded", type=Path, help="Optional expanded-page predictions for unresolved fields")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--recover", action="store_true", help="Read up to four additional cue-ranked pages")
    parser.add_argument("--llm", default="ollama/deepseek-v4.1-flash:1017-cloud")
    parser.add_argument("--replay-attempts", type=Path, help="Replay candidates on identical baseline blocks")
    args = parser.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    output = args.out_dir / "predictions.jsonl"
    inputs = {}
    for name in ("manifest", "baseline", "expanded", "replay_attempts"):
        path = getattr(args, name)
        if path:
            with path.open("rb") as stream:
                inputs[name] = {"path": str(path.resolve()), "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}
    config = {"inputs": inputs, "llm": args.llm, "recover": args.recover,
              "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "target_strict_accuracy": 0.90}
    metadata = args.out_dir / "run.json"
    if metadata.exists():
        if json.loads(metadata.read_text())["config"] != config:
            parser.error("Run configuration changed. Use a fresh output directory.")
    elif output.exists():
        parser.error("Existing predictions lack run metadata. Use a fresh output directory.")
    else:
        metadata.write_text(json.dumps({"config": config, "command": sys.argv,
                                        "started_at": datetime.now(UTC).isoformat()}, indent=2) + "\n")
    cached = _prediction_rows(read_predictions(args.replay_attempts)) if args.replay_attempts else {}
    baseline = _prediction_rows(read_predictions(args.baseline))
    expanded = _prediction_rows(read_predictions(args.expanded)) if args.expanded else {}
    sources = {row["id"]: row for row in read_manifest(args.manifest)}

    def recover(source_id):
        row = sources[source_id]
        pages = select_pages(row["source_path"], SIGNATURES, first_pages=10)
        extra_pages = [page for page in pages if page > 10]
        if not extra_pages:
            return []
        scope = ",".join(map(str, pages))
        result = run_attempt(
            {key: row[key] for key in ("id", "source_path", "modality") if key in row},
            attempt=1, attempt_dir=args.out_dir / "recovery" / source_id,
            page_range=scope, pages=scope, workers=1, timeout=600,
            cli_extra=[f"--pages={scope}", "--output-mode=csl_evidence", "--ocr-engine=ollama",
                       "--ocr-model=inkling-2-small:cloud", "--ocr-max-cloud-pages=14",
                       f"--llm={args.llm}"],
        )
        return result["source_blocks"] if result["status"] == "ok" else []

    predictors = {field: dspy.Predict(signature) for field, (signature, _) in SIGNATURES.items()}
    completed = {row["id"] for row in read_predictions(output)}
    lm = None if args.replay_attempts else get_llm_model(args.llm)
    with output.open("a") as stream:
        for record in baseline.values():
            if record["id"] in completed:
                continue
            extra = expanded.get(record["id"], {}).get("source_blocks")
            if not extra and args.recover:
                extra = cache(lambda source_id=record["id"]: recover(source_id))
            result = record
            if record["status"] == "ok":
                result = (replay(record, cached[record["id"]]) if args.replay_attempts
                          else extract(record, predictors, extra, lm))
            print(json.dumps(result, ensure_ascii=False), file=stream, flush=True)
    score_run(args.manifest, args.baseline, args.out_dir / "baseline-score", "Baseline")
    status = score_run(args.manifest, output, args.out_dir / "score", "Five book signatures")
    comparison = compare(sources.values(), baseline, _prediction_rows(read_predictions(output)))
    (args.out_dir / "paired.json").write_text(json.dumps(comparison, indent=2) + "\n")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
