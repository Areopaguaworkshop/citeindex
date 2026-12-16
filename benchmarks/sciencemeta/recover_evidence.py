"""Run a benchmark-only second extraction pass on selected PDF pages."""

import argparse
import json
import re
from pathlib import Path

import pymupdf
from census import build_command, census, read_manifest, read_predictions
from score import _prediction_rows
from score import main as score_run

FIELD_CUES = {
    "title": re.compile(r"\btitle page\b|書名|书名", re.I),
    "author": re.compile(r"\bedited by\b|\bauthors?\b|编著|著者", re.I),
    "publisher": re.compile(r"\bpublished by\b|\ball rights reserved\b|出版社|発行所", re.I),
    "issued": re.compile(r"(?:copyright|©|出版|発行).{0,65}\b(?:18|19|20)\d{2}\b", re.I),
    "ISBN": re.compile(r"\bISBN(?:[- ]1[03])?\s*[:：]?\s*(?:97[89][ -]?)?\d", re.I),
}


def select_pages(path, missing, first_pages=6, extra_pages=4):
    with pymupdf.open(path) as document:
        ranked = []
        image_only = set()
        for number in range(first_pages, len(document)):
            text = " ".join(document[number].get_text().split())
            if not text:
                image_only.add(number + 1)
            hits = sum(bool(FIELD_CUES[field].search(text)) for field in missing)
            if hits:
                ranked.append((-hits, number + 1))
        selected = list(range(1, min(len(document), first_pages) + 1))
        extra = [number for _, number in sorted(ranked)[:extra_pages]]
        if {"publisher", "issued", "ISBN"}.intersection(missing):
            # Colophons can occur near the front or back of image-only books.
            positions = (len(document), len(document) - 1, first_pages + 1, first_pages + 2)
            for page in positions:
                if len(extra) == extra_pages:
                    break
                if page in image_only and page not in extra:
                    extra.append(page)
        selected.extend(extra)
    return sorted(selected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    rows = read_manifest(args.manifest)
    baseline = _prediction_rows(read_predictions(args.baseline))
    selected = {}
    pending = []
    for row in rows:
        record = baseline.get(row["id"], {})
        csl = record.get("csl") or {}
        missing = [field for field in FIELD_CUES if not csl.get(field)]
        failed = record.get("status") != "ok"
        if not missing and not failed:
            continue
        pages = select_pages(row["source_path"], missing)
        if not failed and not any(page > 6 for page in pages):
            continue
        selected[row["id"]] = pages
        # The extraction runner receives source identity and path only.
        pending.append({key: row[key] for key in ("id", "source_path", "modality") if key in row})
        if args.limit and len(pending) == args.limit:
            break

    args.out_dir.mkdir(parents=True, exist_ok=True)
    selection_path = args.out_dir / "pages.json"
    selection = json.dumps(selected, indent=2) + "\n"
    predictions = args.out_dir / "attempts.jsonl"
    if predictions.exists() and (not selection_path.exists() or selection_path.read_text() != selection):
        parser.error("page selection changed. Use a new output directory")
    selection_path.write_text(selection)
    print(f"Selected {len(pending)} of {len(rows)} PDFs", flush=True)
    if args.dry_run:
        return 0

    def command(row, attempt_dir):
        pages = ",".join(map(str, selected[row["id"]]))
        return build_command(row, attempt_dir, page_range=pages, cli_extra=[
            f"--pages={pages}", "--output-mode=csl_evidence", "--ocr-engine=ollama",
            "--ocr-model=inkling-2-small:cloud", "--ocr-max-cloud-pages=10",
            "--llm=ollama/deepseek-v4.1-flash:1017-cloud",
        ])

    if pending:
        census(pending, predictions, out_dir=args.out_dir, page_range="selected per PDF",
               workers=2, ocr_workers=1, timeout=600, milestone=0, command_factory=command)
    candidates = _prediction_rows(read_predictions(predictions))
    output = args.out_dir / "candidate.jsonl"
    with output.open("w", encoding="utf-8") as stream:
        for source_id, prior in baseline.items():
            rerun = candidates.get(source_id, {})
            stream.write(json.dumps(rerun if rerun.get("status") == "ok" else prior) + "\n")
    return score_run(args.manifest, output, args.out_dir / "score", "Expanded-page candidate")


if __name__ == "__main__":
    raise SystemExit(main())
