"""Portable evidence v1. All signed numbers are integers, including millionths of a page."""
import hashlib
import json
import math
import re
from bisect import bisect_right
from collections import defaultdict


def digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _region(block, kind):
    box, size = block.get("bbox"), block.get("page_size")
    if not box or not size or len(box) != 4 or len(size) != 2:
        return None
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (*box, *size)) or min(size) <= 0:
        return None
    if kind == "scanned_pdf" and not block.get("render_pixels"):
        return None
    rect = [max(0, min(1000000, round(v * 1000000 / size[i % 2]))) for i, v in enumerate(box)]
    if rect[0] >= rect[2] or rect[1] >= rect[3] or rect == [0, 0, 1000000, 1000000]:
        return None
    return rect


def _tree(entries):
    level = [(digest(["leaf", e["payload"]]), [e]) for e in entries]
    while len(level) > 1:
        parents = []
        for i in range(0, len(level), 2):
            if i + 1 == len(level):
                parents.append(level[i])
                continue
            (left, a), (right, b) = level[i:i+2]
            for e in a:
                e["proof"].append(["right", right])
            for e in b:
                e["proof"].append(["left", left])
            parents.append((digest(["node", left, right]), a + b))
        level = parents
    return level[0][0] if level else digest(["empty"])


def verify(entry, header, trusted_root):
    value = digest(["leaf", entry["payload"]])
    for side, other in entry["proof"]:
        if side not in ("left", "right"):
            return False
        pair = [other, value] if side == "left" else [value, other]
        value = digest(["node", *pair])
    return digest(["evidence-v1", header, value]) == trusted_root


def build_evidence(source, kind, scope, quotes, blocks, page_count=None):
    """Use exact block offsets. Ambiguous repeats deliberately fall back to the page."""
    groups = defaultdict(list)
    for b in blocks:
        if b.get("text") and not b.get("metadata_key"):
            groups[b.get("physical_page_index")].append(b)
    indices = {}
    for page, group in groups.items():
        parts, offsets, pos = [], [], 0
        for b in group:
            for m in re.finditer(r"\S+", b["text"]):
                parts.append(m[0])
                offsets.append((pos, pos + len(m[0]), b, m.start()))
                pos += len(m[0])
        indices[page] = ("".join(parts), offsets, [item[1] for item in offsets])
    entries = []
    for q in quotes:
        if not isinstance(q.get("locator"), dict) or not q.get("quote"):
            continue
        loc, text = q["locator"], q["quote"]
        page = loc.get("physical_page_index")
        if page is None and kind != "url_article":
            continue
        spans = []
        direct = [b for b in groups.get(page, []) if b.get("id") == loc.get("block_id") and loc.get("block_id")]
        if len(direct) == 1 and direct[0]["text"] == text:
            matches = [(direct[0], 0, len(text))]
        else:
            matches = []
            raw, offsets, ends = indices.get(page, ("", [], []))
            key = "".join(text.split())
            start = raw.find(key)
            if key and start >= 0 and raw.find(key, start+1) < 0:
                end = start + len(key)
                for i in range(bisect_right(ends, start), len(offsets)):
                    lo, hi, b, offset = offsets[i]
                    if lo >= end:
                        break
                    stop = offset + min(end, hi) - lo
                    if matches and matches[-1][0] is b:
                        matches[-1] = (b, matches[-1][1], stop)
                    else:
                        matches.append((b, offset + max(0, start-lo), stop))
        for b, begin, end in matches:
            spans.append({"block_id": b["id"], "start": begin, "end": end,
                          "quote": b["text"][begin:end], "region": _region(b, kind),
                          "physical_page_index": b.get("physical_page_index")})
        anchor = {k: loc[k] for k in ("paragraph_id", "block_id", "node_id", "section_index",
                                     "physical_page_index", "printed_page_label") if k in loc}
        occurrence = digest(["occurrence", source, anchor])
        status = "text" if page is None else "block-region" if spans and all(s["region"] for s in spans) else "page"
        payload = {"id": occurrence, "locator": anchor, "text": text, "spans": spans,
                   "text_sha256": hashlib.sha256(text.encode()).hexdigest(), "precision": status}
        entries.append({"payload": payload, "proof": []})
    header = {"source_sha256": source, "kind": kind, "scope": scope, "page_count": page_count,
              "pages_with_text": sorted({e["payload"]["locator"]["physical_page_index"] for e in entries
                                         if "physical_page_index" in e["payload"]["locator"]}),
              "frame": "rendered" if kind == "scanned_pdf" else "unrotated",
              "count": len(entries), "version": 1}
    return {"header": header, "entries": entries, "root": digest(["evidence-v1", header, _tree(entries)])}
