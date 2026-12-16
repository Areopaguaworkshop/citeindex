"""Field-specific recovery from the PDF blocks available to the ingestion."""
import re
from collections import defaultdict
from time import monotonic

from ..citation_verification import evaluate_block_evidence
from ..registry_fill import canonical_isbn
from .confidence import confidence_for_evidence
from .identifiers import analyze, role_points
from .zones import evidence_zone, has_zone_candidate

_MARKERS = {
    "ISBN": r"\bISBN(?:-1[03])?\b|ISBN(?=\d)",
    "publisher": r"^(?:publisher\b|published by\b|éditeur\b|verlag\b|издательство|typis\b|出版发行|出版發行|発行所|発行者)",
    "issued": r"published in print edition|first published|copyright|©|première édition|auflage|издание|anno domini|第\s*[一二三四五六七八九十\d]+\s*版|初版",
    "author": r"^(?:about the authors?[ \t]*$|about the contributors?[ \t]*$|à propos de l.auteur|über die autor\w*|об авторе|de auctore|著者紹介|作者简介|作者簡介|By[ \t]+[A-Z][a-z]+[ \t]+[A-Z][a-z]+[ \t]*$|作者[:：])",
    "editor": r"^(?:edited by|sous la direction de|herausgegeben von|под редакцией|edidit|主编|主編|編者)",
    "title": r"^(?:title[:：]|titre[:：]|书名[:：]|書名[:：]|how to cite|recommended citation)",
    "container-title": r"^(?:how to cite|recommended citation|suggested citation|引用方法|推荐引用格式)",
}
_PATTERNS = {key: re.compile(pattern, re.I | re.M) for key, pattern in _MARKERS.items()}
_ISBN = re.compile(r"\bISBN(?:-1[03])?[ \t:：]*((?:97[89][ -]?)?(?:\d[ -]?){9}[\dX])(?![ -]?\d)", re.I)
_EDITION = re.compile(r"(\d{4})年(?:\s*\d{1,2}月)?\s*第[一二三四五六七八九十\d]+版|published in print edition[^\n\d]{0,30}(\d{4})", re.I)
_PUBLISHER = re.compile(r"^(?:Publisher\s*[:：]?\s+|Published by[ \t]+)([^\n]{2,90})$", re.M | re.I)


def discover(blocks):
    pages = defaultdict(list)
    for block in blocks:
        index = block.get("physical_page_index")
        if isinstance(index, int):
            pages[index + 1].append(block)
    ranks = defaultdict(list)
    proposals = defaultdict(list)
    excluded = set()
    for page, group in pages.items():
        text = "\n".join(b["text"] for b in group)
        info = analyze(text)
        if info["excluded"]:
            excluded.add(page)
            continue
        hits = {key for key, pattern in _PATTERNS.items() if pattern.search(text)}
        points, _ = role_points(info)
        if "ISBN" in info["cited"] and "ISBN" not in info["signals"]:
            hits.discard("ISBN")
        imprint = hits & {"ISBN", "publisher", "issued"}
        if page == 1 or any(b.get("role") == "heading" for b in group[:2]):
            hits.add("title")
        for field in hits:
            score = 1 + (sum(points.values()) if field in imprint else 0)
            if field == "author" and re.search(r"^about the authors?[ \t]*$", text, re.I | re.M):
                score += 5
            if field == "title" and page == 1:
                score += 3
            if field == "issued" and _EDITION.search(text):
                score += 3
            ranks[field].append((score, page))
        # Require corroborating imprint signals before automatic fills.
        if len(imprint) < 2 and not _EDITION.search(text):
            continue
        for block in group:
            for field, pattern in (("ISBN", _ISBN), ("issued", _EDITION), ("publisher", _PUBLISHER)):
                for match in pattern.finditer(block["text"]):
                    value = match[1]
                    if field == "ISBN" and not any(value in raw for raw in info["host_isbns"]):
                        continue
                    if field == "issued":
                        value = {"date-parts": [[int(match[1] or match[2])]]}
                    proposals[field].append((value, {"block_id": block["id"], "quote": match[0]}))
    ranking = {key: [p for _, p in sorted(items, key=lambda pair: (-pair[0], pair[1]))[:5]]
               for key, items in ranks.items()}
    return pages, ranking, proposals, excluded


def recovery_blocks(pages, selected, fields):
    """Bound the model input, keeping lines near field markers first."""
    result = []
    for page in selected:
        remaining = 6000 // len(selected)
        group = pages[page]
        priority = set()
        for i, block in enumerate(group):
            if any(_PATTERNS[f].search(block["text"]) for f in fields):
                priority.update((i, i + 1))
        for i in sorted(range(len(group)), key=lambda i: (i not in priority, i)):
            block = group[i]
            text = block["text"]
            if len(text) > remaining:
                offsets = [m.start() for f in fields if (m := _PATTERNS[f].search(text))]
                start = max(0, min(offsets, default=0) - 80)
                text = text[start:start + remaining]
            result.append({**block, "text": text})
            remaining -= len(text)
            if remaining <= 0:
                break
    return result


def recover(blocks, accepted, evidence, confidences, reasons, sources, drops, zones,
            threshold, predict, fallback_pages, edition_conflict, *, used=()):
    started = monotonic()
    pages, ranks, proposals, excluded = discover(blocks)
    fields = ["ISBN", "publisher", "issued", "title", "author", "editor"]
    if accepted.get("type") == "chapter":
        fields.append("container-title")
    triggers = {}
    for field in fields:
        if field not in accepted:
            if field in ("author", "editor") and ("author" in accepted or "editor" in accepted):
                continue
            triggers[field] = "missing"
        elif field == "ISBN" and not canonical_isbn(str(accepted[field])):
            triggers[field] = "invalid_checksum"
        elif confidences.get(field, 0) < threshold:
            triggers[field] = "weak_evidence"
    if edition_conflict:
        triggers["issued"] = "catalogue_edition_conflict"
    audit = dict(scanned_pages=sorted(pages), excluded_pages=sorted(excluded), field_pages=ranks, triggers=triggers,
                 changes=[], conflicts=[], rejected=[], calls=0, recovery_pages=[])
    resolved = set()

    def consider(field, value, citation, origin, candidates):
        supported, reason = evaluate_block_evidence(field, value, citation, candidates)
        if field == "ISBN" and not canonical_isbn(str(value)):
            reason = "invalid_checksum"
        if (field in ("publisher", "title") and evidence_zone(supported, zones)
                and has_zone_candidate(field, zones)):
            if field not in accepted:
                drops[field] = {"reason": "wrong_role", "quote": supported["quote"]}
            audit["rejected"].append(dict(field=field, reason="wrong_zone", value=value))
            return
        if reason or not supported:
            audit["rejected"].append(dict(field=field, reason=reason or "wrong_zone", value=value))
            return
        old = accepted.get(field)
        if field == "issued" and old and old["date-parts"][0][0] == value["date-parts"][0][0]:
            return
        if old == value or (field == "ISBN" and canonical_isbn(str(old)) == canonical_isbn(str(value))):
            return
        score, why = confidence_for_evidence(field, supported, candidates, zones)
        change = dict(field=field, before=old, after=value, evidence=supported,
                      previous_evidence=evidence.get(field), source=origin)
        if old is not None:
            stronger = (origin == "printed_imprint" and (
                triggers.get(field) == "invalid_checksum" or
                (field == "issued" and edition_conflict and
                 supported["locator"]["physical_page_index"] + 1 == edition_conflict["page"]
                 and str(value["date-parts"][0][0]) == edition_conflict["edition"][:4])))
            if not stronger:
                audit["conflicts"].append(change)
                confidences[field], reasons[field] = 0.0, "conflicting_evidence"
                return
        accepted[field], evidence[field] = value, supported
        confidences[field], reasons[field] = score, why
        sources[field] = origin
        drops.pop(field, None)
        resolved.add(field)
        audit["changes"].append(change)

    for field, choices in proposals.items():
        distinct = {canonical_isbn(v) if field == "ISBN" else str(v) for v, _ in choices}
        if len(distinct) == 1:
            value, citation = choices[0]
            consider(field, value, citation, "printed_imprint", blocks)
        else:
            triggers[field] = "multiple_candidates"
            audit["conflicts"].append(dict(field=field, candidates=choices))
            if field in accepted:
                confidences[field], reasons[field] = 0.0, "multiple_candidates"
    if triggers.get("ISBN") == "invalid_checksum" and "ISBN" not in resolved:
        confidences["ISBN"], reasons["ISBN"] = 0.0, "invalid_checksum"
    pending = [f for f in triggers if f not in resolved]
    available = {p for p, group in pages.items() if any(b["id"] not in used for b in group)}
    preferred = [next((p for p in ranks.get(f, []) if p in available), None) for f in pending]
    selected = list(dict.fromkeys([p for p in preferred if p is not None] +
                                  [p for p in fallback_pages if p in pages and p not in excluded]))[:3]
    audit["candidate_pages"] = selected
    if pending and selected and predict:
        audit["recovery_pages"] = selected
        snippets = recovery_blocks(pages, selected, pending)
        audit["calls"] = 1
        try:
            prediction = predict(snippets, selected, pending)
            for field in pending:
                if field in prediction.csl:
                    citation = prediction.field_evidence.get(field)
                    shown, reason = evaluate_block_evidence(field, prediction.csl[field], citation, snippets)
                    if not shown:
                        audit["rejected"].append(dict(field=field, reason=reason))
                        continue
                    # Resolve offsets against the original, untruncated source.
                    consider(field, prediction.csl[field], citation,
                             "focused_recovery", [b for p in selected for b in pages[p]])
        except Exception as exc:
            audit["error"] = type(exc).__name__
    audit["seconds"] = round(monotonic() - started, 4)
    return audit
