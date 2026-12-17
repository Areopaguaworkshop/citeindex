"""Skill-guided citation re-verification audit for the dev frozen paired predictions.

This harness applies the citation-verification skill rules to the 127 dev
records:
  * inspect title/imprint/copyright blocks (first/last 10 pages plus the
    selected bibliographic blocks),
  * ask the verifier model for verified/corrected/needs-review per field with
    exact source quotations,
  * validate every proposed correction against the exact source block and
    value evidence before writing a repair-proposal entry,
  * write a re-verified prediction arm without touching persisted CSL files.

In production the proposal file would be applied by CiteIndex re-ingestion via
--repair-proposal; frozen benchmark rows have no persisted corpus directory, so
the validated proposals are applied to an in-memory evaluation copy and saved
separately.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from citeindex.ingestion import citation_verification as cv
from citeindex.ingestion.pipelines.zones import evidence_zone, label_zones
from citeindex.llm import get_llm_model

TRACKED = ("title", "subtitle", "collection-title", "container-title", "author", "editor", "publisher", "issued", "ISBN")


def read_jsonl(path: Path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def norm_ws(text: str) -> str:
    return " ".join(str(text or "").split())


def marker_score(text: str) -> int:
    markers = (
        "图书在版编目", "CIP", "版权", "版權", "版权所有", "出版发行", "出版發行",
        "版次", "印次", "开本", "開本", "字数", "字數", "定价", "定價", "ISBN",
        "第1版", "印刷", "印数", "印數", "统一书号",
        "©", "copyright", "all rights reserved", "Library of Congress",
        "printed in", "first published", "reprinted", "edition", "publisher",
        "imprint",
    )
    text_cf = text.casefold()
    return sum(1 for marker in markers if marker.casefold() in text_cf)


def audit_blocks(record, char_budget=16000, max_blocks=90):
    blocks = record.get("source_blocks") or []
    csl = record.get("csl") or {}
    selection = csl.get("_bibliographic_selection") or {}
    required_ids = set()
    for evidence in (csl.get("_field_evidence") or {}).values():
        if isinstance(evidence, dict):
            if evidence.get("block_id"):
                required_ids.add(evidence["block_id"])
            for span in evidence.get("spans") or []:
                if isinstance(span, dict) and span.get("block_id"):
                    required_ids.add(span["block_id"])
    page_roles = {}
    for item in selection.get("selected_pages") or []:
        if isinstance(item, dict):
            page = item.get("page")
            if isinstance(page, int):
                page_roles[page] = item.get("role", "")
            for key in ("block_id", "related_block_id"):
                if item.get(key):
                    required_ids.add(item[key])
    # Include all pages selected as title/imprint/copyright/colophon.
    selected_pages = {
        item.get("page") for item in (selection.get("selected_pages") or [])
        if isinstance(item, dict) and isinstance(item.get("page"), int)
    }
    pages_available = sorted({
        b.get("physical_page_index") + 1 for b in blocks
        if isinstance(b.get("physical_page_index"), int)
    })
    total_pages = max(pages_available) if pages_available else 0
    # Marker-ranked pages in the first and last ten pages, as the skill says.
    edge_pages = [p for p in pages_available if p <= 10 or p > max(0, total_pages - 10)]
    page_text = {}
    for block in blocks:
        idx = block.get("physical_page_index")
        if isinstance(idx, int):
            page_text.setdefault(idx + 1, []).append(str(block.get("text") or ""))
    ranked_edge = sorted(
        ((marker_score("\n".join(page_text.get(p, []))), p) for p in edge_pages),
        reverse=True,
    )
    marker_pages = {p for score, p in ranked_edge[:6] if score >= 2}
    chosen_pages = set(selected_pages) | marker_pages
    # Always show first two pages for title-page checking if present.
    chosen_pages |= {p for p in pages_available if p <= 2}

    def block_rank(block):
        idx = block.get("physical_page_index")
        page = idx + 1 if isinstance(idx, int) else 999999
        return (0 if block.get("id") in required_ids else 1,
                0 if page in chosen_pages else 1, page, str(block.get("id")))

    # Prefer required/selected blocks, then chosen marker pages; cap size.
    ordered = sorted(blocks, key=block_rank)
    selected = []
    used_chars = 0
    for block in ordered:
        block_id = block.get("id")
        idx = block.get("physical_page_index")
        page = idx + 1 if isinstance(idx, int) else None
        if block_id not in required_ids and page not in chosen_pages:
            continue
        text = str(block.get("text") or "")
        if not text.strip():
            continue
        remaining = char_budget - used_chars
        if remaining <= 0:
            break
        piece = text[:2200]
        if used_chars + len(piece) > char_budget:
            if block_id not in required_ids:
                continue
            piece = piece[:remaining]
        selected.append({
            "id": block_id,
            "page": page,
            "printed_page_label": block.get("printed_page_label"),
            "role": block.get("role"),
            "page_role": page_roles.get(page),
            "text": piece,
        })
        used_chars += len(piece)
        if len(selected) >= max_blocks:
            break
    return selected, selection, page_roles


PROMPT = """You are a CiteIndex citation-verification auditor. Follow the citation-verification skill exactly.

Interpret the source independently. The original extraction will be compared afterward.
Audit ONLY the host work's own printed metadata. Never use cited works, running heads,
series headings as work titles, or external knowledge. Check the title page first, then the imprint /
copyright page, then other supplied pages. Treat page roles as hypotheses.
Infer whether the target is a book, article, chapter, thesis, report, standard,
issue or gazette. For an article use the opening and byline, and record the journal separately.
For a chapter keep the edited volume separate. For a conference paper keep the
contribution title separate from the proceedings and event. For a thesis distinguish the
research title from the degree and institution. For a report or standard keep
the issuing body, report or standard number, version and publication date
distinct from the title and any series banner. For a serial or gazette
distinguish the whole issue masthead, date, number and contents from individual
contributions. A book title may span adjacent lines, with series and volume
described separately. Page roles supplied with the blocks are hypotheses; check
the printed page itself before accepting them. The supplied blocks are excerpts from the
host PDF. Copy exact quotes from the cited blocks. For a title or subtitle over
adjacent blocks on one page, supply an ordered spans array of block_id and quote
objects instead of a single block_id and quote.

Identify supported values for title, subtitle, collection-title, container-title,
author, editor, publisher, issued and ISBN. For a supported value return status
"corrected", its CSL value, block_id, exact quote and the attribution reason.
Omit uncertain fields or mark them "needs-review". Do not propose null removals.

Use CSL shapes: title/subtitle/publisher are strings; author is a CSL name list such
as [{{"literal": "Jane Doe"}}] or [{{"family": "Doe", "given": "Jane"}}]; issued is
{{"date-parts": [[YEAR]]}}; ISBN is a string. For CJK credits use printed role cues
(著/編/輯/點校/校注/譯), strip dynasty qualifiers, prefer title page for names and
copyright page for edition/printing/ISBN/place. Do not invent values. For each
verified/corrected field include the exact supporting quote and block_id; for
corrected also include a short reason.

Return ONLY a JSON object in this exact shape:
{{"fields": {{
  "title": {{"status": "verified|corrected|needs-review", "proposed_value": null, "block_id": null, "quote": null, "reason": null}},
  "subtitle": {{"status": "...", "proposed_value": null, "block_id": null, "quote": null, "reason": null}},
  "editor": {{"status": "...", "proposed_value": null, "block_id": null, "quote": null, "reason": null}},
  "container-title": {{"status": "...", "proposed_value": null, "block_id": null, "quote": null, "reason": null}},
  "collection-title": {{"status": "...", "proposed_value": null, "block_id": null, "quote": null, "reason": null}},
  "author": {{"status": "...", "proposed_value": null, "block_id": null, "quote": null, "reason": null}},
  "publisher": {{"status": "...", "proposed_value": null, "block_id": null, "quote": null, "reason": null}},
  "issued": {{"status": "...", "proposed_value": null, "block_id": null, "quote": null, "reason": null}},
  "ISBN": {{"status": "...", "proposed_value": null, "block_id": null, "quote": null, "reason": null}}
}}}}

Source blocks:
{blocks}
"""


def _extract_json(text: str):
    if isinstance(text, dict):
        return text
    if isinstance(text, list):
        return _extract_json(text[0] if text else "")
    text = str(text or "").strip()
    # strip markdown fences
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start:end + 1])
        raise


def _response_text(response):
    if isinstance(response, str):
        return response
    if isinstance(response, list) and response:
        return _response_text(response[0])
    if isinstance(response, dict):
        for key in ("content", "text", "message"):
            if key in response:
                return _response_text(response[key])
    if hasattr(response, "content"):
        return str(response.content)
    return str(response)


class ResponseCache:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.entries = {}
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    item = json.loads(line)
                    self.entries[item["key"]] = item["response"]

    def get(self, key):
        with self.lock:
            return self.entries.get(key)

    def put(self, key, response):
        with self.lock:
            self.entries[key] = response
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"key": key, "response": response}, ensure_ascii=False) + "\n")


def _validate_correction(field, proposal, current_csl, blocks_by_id, zones=None, visible=None):
    """Return (accepted, proposal_entry, reason) following the skill validator."""
    if not isinstance(proposal, dict):
        return False, None, "malformed_proposal"
    status = proposal.get("status")
    if status != "corrected":
        return None, None, None
    if proposal.get("proposed_value") is None:
        return False, None, "missing_value"
    proposed = proposal["proposed_value"]
    spans = proposal.get("spans")
    if spans is not None and (field not in {"title", "subtitle"}
                              or not isinstance(spans, list) or not 2 <= len(spans) <= 8):
        return False, None, "invalid_spans"
    citations = spans if spans is not None else [proposal]
    for span in citations:
        if not isinstance(span, dict) or not isinstance(span.get("block_id"), str):
            return False, None, "block_not_found"
        block_id, quote = span["block_id"], span.get("quote")
        text = str(blocks_by_id.get(block_id, {}).get("text") or "")
        if visible is not None:
            text = visible.get(block_id, "")
        if not isinstance(quote, str) or not quote.strip() or quote not in text:
            return False, None, "quote_not_exact_substring"
    if not cv.valid_host_value(field, proposed):
        return False, None, "invalid_value"
    evidence = spans if spans is not None else {
        "block_id": proposal["block_id"], "quote": proposal["quote"],
    }
    supported = cv.validate_block_evidence(field, proposed, evidence, list(blocks_by_id.values()))
    if not supported:
        return False, None, "value_not_supported_by_quote"
    if evidence_zone(supported, zones or {}):
        return False, None, "wrong_page_role"
    if proposed == current_csl.get(field):
        return None, None, None
    entry = {
        "status": "proposed",
        "field": field,
        "old_value": current_csl.get(field),
        "proposed_value": proposed,
        "quote": supported["quote"],
        "locator": supported["locator"],
        "reason": proposal.get("reason") or "source-supported correction",
    }
    if spans is not None:
        entry["spans"] = spans
    return True, entry, None


def review_triggers(csl):
    """Select records where an independent interpretation could change the result."""
    triggers = {item["field"] for item in csl.get("_review_queue", [])
                if item.get("field") in TRACKED}
    required = ("title", "issued", "publisher") if csl.get("type") == "book" else ("title",)
    triggers.update(field for field in required if not csl.get(field))
    if not (csl.get("author") or csl.get("editor")):
        triggers.add("author")
    title = csl.get("title")
    collection = csl.get("collection-title")
    ranks = (csl.get("_bibliographic_selection") or {}).get("python_page_rankings", {})
    titles = ranks.get("title_page", [])
    if (isinstance(title, str) and (re.search(r"\bseries$", title.strip(), re.I)
                                    or isinstance(collection, str) and title.casefold() == collection.casefold())
            or len(titles) > 1 and titles[0]["score"] >= 9 and titles[0]["score"] - titles[1]["score"] <= 1):
        triggers.add("title")
    if csl.get("_edition_conflict"):
        triggers.add("issued")
    return sorted(triggers)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--predictions", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out-predictions", type=Path, required=True)
    parser.add_argument("--out-selective", type=Path, required=True)
    parser.add_argument("--out-audit", type=Path, required=True)
    parser.add_argument("--out-proposals", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--llm", required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--ids", default="")
    args = parser.parse_args()

    predictions = read_jsonl(args.predictions)
    manifest = {row["id"]: row for row in read_jsonl(args.manifest)}
    if args.ids:
        prefixes = tuple(p for p in args.ids.split(",") if p)
        predictions = [row for row in predictions if row["id"].startswith(prefixes)]
    if args.limit:
        predictions = predictions[:args.limit]
    cache = ResponseCache(args.cache)
    lm = get_llm_model(args.llm, temperature=0.0)
    fingerprints = {
        row["id"]: hashlib.sha256(json.dumps(
            [PROMPT, args.llm, row, manifest.get(row["id"])],
            sort_keys=True, ensure_ascii=False,
        ).encode()).hexdigest()
        for row in predictions
    }

    def audit_one(record):
        started = time.monotonic()
        record_id = record["id"]
        blocks = record.get("source_blocks") or []
        blocks_by_id = {b.get("id"): b for b in blocks if b.get("id")}
        selected, _, _ = audit_blocks(record)
        visible = {b["id"]: b["text"] for b in selected}
        zones = {b["id"]: b["zone"] for b in label_zones(blocks)}
        current = {
            field: (record.get("csl") or {}).get(field)
            for field in TRACKED
        }
        prompt = PROMPT.format(
            blocks=json.dumps(selected, ensure_ascii=False),
        )
        key = hashlib.sha256((args.llm + "\n" + prompt).encode()).hexdigest()
        cached = cache.get(key)
        raw = None
        error = None
        if cached is not None:
            raw = cached
        else:
            try:
                response = lm(messages=[{"role": "user", "content": prompt}])
                raw = _response_text(response)
                cache.put(key, raw)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
        parsed = None
        if raw is not None:
            try:
                parsed = _extract_json(raw)
            except Exception as exc:
                error = f"json: {exc}"
        csl = dict(record.get("csl") or {})
        audit = {
            "id": record_id,
            "triggers": review_triggers(current | (record.get("csl") or {})),
            "cache_hit": cached is not None,
            "error": error,
            "fields": {},
            "applied_corrections": [],
            "proposals": [],
        }
        if isinstance(parsed, dict) and isinstance(parsed.get("fields"), dict):
            fields = parsed["fields"]
            for field in TRACKED:
                proposal = fields.get(field)
                proposal = proposal if isinstance(proposal, dict) else {}
                status = proposal.get("status") or "needs-review"
                audit["fields"][field] = {
                    "status": status,
                    "block_id": proposal.get("block_id"),
                    "quote": proposal.get("quote"),
                    "reason": proposal.get("reason"),
                    "proposed_value": proposal.get("proposed_value"),
                    "current_value": current.get(field),
                }
                quote, block_id = proposal.get("quote"), proposal.get("block_id")
                in_view = isinstance(block_id, str) and isinstance(quote, str) and quote in visible.get(block_id, "")
                if status == "verified":
                    if not in_view or not cv.validate_block_evidence(
                        field, current.get(field), {"block_id": block_id, "quote": quote}, blocks,
                    ):
                        audit["fields"][field]["status"] = "needs-review"
                    continue
                if status == "corrected" and not manifest.get(record_id, {}).get("source_sha256"):
                    accepted, entry, reject_reason = False, None, "missing_frozen_source_evidence"
                else:
                    accepted, entry, reject_reason = _validate_correction(
                        field, proposal, current, blocks_by_id, zones, visible)
                if accepted is True:
                    proposed = entry["proposed_value"]
                    if field == "author" and isinstance(proposed, str):
                        proposed = [{"literal": proposed}]
                    if proposed is None:
                        csl.pop(field, None)
                    else:
                        csl[field] = proposed
                    audit["applied_corrections"].append({
                        "field": field, "old_value": current.get(field),
                        "new_value": proposed, "block_id": proposal.get("block_id"),
                        "quote": proposal.get("quote"), "reason": proposal.get("reason"),
                    })
                    audit["proposals"].append(entry)
                elif accepted is False:
                    audit["fields"][field]["status"] = "needs-review"
                    audit["fields"][field]["rejected_reason"] = reject_reason
                elif status == "corrected":
                    audit["fields"][field]["status"] = "verified"
        else:
            audit["error"] = error or "missing structured review"
        audit["seconds"] = time.monotonic() - started
        # attach proposal entries (without huge source blocks) for the global file
        out_prediction = {k: v for k, v in record.items() if k != "source_blocks"}
        out_prediction.update(csl=csl, reverify_audit=audit, audit_input_sha256=fingerprints[record["id"]])
        if audit["error"]:
            out_prediction["status"] = "review_incomplete"
        return out_prediction, audit

    args.out_predictions.parent.mkdir(parents=True, exist_ok=True)
    completed = {}
    if args.out_predictions.exists():
        for row in read_jsonl(args.out_predictions):
            if (row.get("status") == "ok" and row.get("reverify_audit")
                    and row["id"] in fingerprints
                    and row.get("audit_input_sha256") == fingerprints[row["id"]]):
                completed[row["id"]] = row
    pending = [row for row in predictions if row["id"] not in completed]
    print(f"records={len(predictions)} pending={len(pending)} cache={len(cache.entries)}", flush=True)
    with args.out_predictions.open("a", encoding="utf-8") as stream:
        if args.workers <= 1:
            for record in pending:
                out_row, audit = audit_one(record)
                print(json.dumps(out_row, ensure_ascii=False), file=stream, flush=True)
                print(f"done {record['id'][:8]} corrections={len(audit['applied_corrections'])} "
                      f"error={audit['error']}", flush=True)
        else:
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                futures = {pool.submit(audit_one, row): row["id"] for row in pending}
                for future in as_completed(futures):
                    out_row, audit = future.result()
                    print(json.dumps(out_row, ensure_ascii=False), file=stream, flush=True)
                    print(f"done {out_row['id'][:8]} corrections={len(audit['applied_corrections'])} "
                          f"error={audit['error']}", flush=True)

    rows = read_jsonl(args.out_predictions)
    # Keep latest row per id.
    latest = {row["id"]: row for row in rows if row["id"] in fingerprints
              and row.get("audit_input_sha256") == fingerprints[row["id"]]}
    all_rows = list(latest.values())
    args.out_predictions.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in all_rows),
        encoding="utf-8",
    )
    originals = {row["id"]: {k: v for k, v in row.items() if k != "source_blocks"}
                 for row in predictions}
    with args.out_selective.open("w", encoding="utf-8") as stream:
        for row in all_rows:
            selected = row if row["reverify_audit"]["triggers"] else originals[row["id"]]
            print(json.dumps(selected, ensure_ascii=False), file=stream)
    proposals = []
    for row in all_rows:
        audit = row.get("reverify_audit") or {}
        if audit.get("proposals"):
            proposals.append({
                "source_sha256": manifest.get(row["id"], {}).get("source_sha256"),
                "record_id": row["id"],
                "proposals": audit["proposals"],
            })
    repair_dir = args.out_proposals.with_suffix(".repairs")
    repair_dir.mkdir(parents=True, exist_ok=True)
    for item in proposals:
        name = hashlib.sha256(item["record_id"].encode()).hexdigest()
        (repair_dir / f"{name}.json").write_text(
            json.dumps(item, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
    args.out_proposals.write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in proposals),
        encoding="utf-8",
    )
    args.out_audit.write_text(json.dumps({
        "records": len(all_rows),
        "fields": {
            field: {
                status: sum(
                    1 for row in all_rows
                    for field_name, value in ((row.get("reverify_audit") or {}).get("fields") or {}).items()
                    if field_name == field and value.get("status") == status
                )
                for status in ("verified", "corrected", "needs-review")
            }
            for field in TRACKED
        },
        "applied": sum(len((row.get("reverify_audit") or {}).get("applied_corrections") or []) for row in all_rows),
        "records_with_corrections": sum(bool((row.get("reverify_audit") or {}).get("applied_corrections")) for row in all_rows),
        "errors": sum(bool((row.get("reverify_audit") or {}).get("error")) for row in all_rows),
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"finished records={len(all_rows)} proposals={sum(len(p['proposals']) for p in proposals)}", flush=True)


if __name__ == "__main__":
    main()
