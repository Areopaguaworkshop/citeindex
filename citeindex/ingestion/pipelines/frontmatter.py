"""Deterministic front-matter locator and CIP/LoC parsers (Phase 1, plan v2 §3).

Pure functions: no LLM, no network, stdlib ``re`` only (``fitz`` imported
inside :func:`load_pdf_pages`). Replaces LLM-blind page locating for a
book's own imprint/CIP metadata with a weighted marker scan over ALL pages
plus GB/T 12451—2023 / LoC RDA block parsing that emits confidence-scored
CSL field candidates with verbatim quotes.

Ported regex ideas (not copied wholesale):
- ``charlesilcn/PDF2BOOK`` cip_extractor.py — OCR-tolerant classes
  (``[．.·一。]``, ``[（(]``, ``[：:]``, ``[，,]``), ``一`` artifact strip.
- ``sabercomo/MEFinder`` bibliographic_metadata.py — confidence-scored
  candidates, LoC RDA labels, publisher-suffix regex.
"""

from __future__ import annotations

import logging
import re

__all__ = [
    "scan_pages",
    "rank_candidate_pages",
    "repeated_lines",
    "parse_cip",
    "parse_loc_cip",
    "validate_isbn13",
    "load_pdf_pages",
    "repair_ocr_numerals",
]

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 1. Marker lexicon (weighted). ZH anchors strongest per plan v2 §3.1.
# ---------------------------------------------------------------------------

MARKERS: tuple[tuple[re.Pattern[str], float], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), weight)
    for pattern, weight in [
        (r"^(?:how to cite(?: this (?:chapter|article|book))?|recommended citation|"
         r"suggested citation|pour citer|zitiervorschlag|для цитирования|"
         r"modus citandi|引用方法|推荐引用格式|推薦引用格式)\s*[:：]?$", 10),
        (r"图书在版编目", 10),
        (r"CIP数据核字", 10),
        (r"版权所有|版權所有|侵权必究", 4),
        (r"出版发行", 4),
        (r"责任编辑", 3),
        (r"定价", 2),
        (r"开本", 2),
        (r"版次", 2),
        (r"奥付|奥書", 8),
        (r"刊記|刊记", 8),
        (r"牌記|牌记|書尾題記|书尾题记", 8),
        (r"版權頁|版权页", 8),
        (r"판권|간기", 8),
        (r"発行所|発行者", 3),
        (r"©", 6),
        (r"Copyright", 6),
        (r"All rights reserved", 5),
        (r"First published|First edition", 5),
        (r"^Published in print edition\b", 8),
        (r"Printed in", 4),
        (r"Library of Congress", 4),
        (r"Cataloguing-in-Publication|Cataloging-in-Publication", 5),
        (r"ISBN", 5),
        (r"Reprinted", 3),
    ]
)

# Hyphen/space-tolerant ISBN-13 shape; validated separately by checksum.
ISBN_RE = re.compile(r"97[89](?:-?\s?\d){10}")

_CIP_HEADER_RE = re.compile(r"图书在版编目\s*[（(]\s*CIP\s*[)）]\s*数据", re.IGNORECASE)
_CIP_CERT_RE = re.compile(r"CIP数据核字\s*[（(]\s*\d{4}\s*[)）]\s*第\s*\d+\s*号")
# OCR-garbled anchors (augustin 2005: 'ffl书在版编目（C I P ) 数据', cert
# '第0739】】号'). Matched against whitespace-collapsed text only.
_CIP_HEADER_FUZZY_RE = re.compile(r".{0,3}书在版编目[（(]CIP[)）]数据")
_CIP_CERT_FUZZY_RE = re.compile(r"CIP数据核字[（(]\d{4}[)）]第?\d+[】\]]*号")
_ISBN_LINE_RE = re.compile(r"ISBN\s*[:：]?\s*([\d\-–\s]+)")
_SERIES_RE = re.compile(r"[（(]\s*(?P<series>[^（）()]{2,30}?)\s*[/／;；,，]\s*[^（）()]{0,12}?\s*[)）]")

# GB/T 12451 main line:
#   正书名 : 其他书名信息 / 责任说明 .-- 出版地 : 出版者 , 出版日期
# OCR-tolerant separator classes ported from PDF2BOOK (period may be
# misrecognized as ．·一。; dash may be —–― or 一; CJK slash ／).
_CIP_MAIN_RE = re.compile(
    r"(?P<title>[^\s/／:：].{1,120}?)"
    r"(?:\s*[：:]\s*(?P<subtitle>[^/／]{1,120}?))?"
    r"\s*[/／]\s*"
    r"(?P<resp>[^．.·一。]{2,120}?)"
    r"\s*[．.·一。]\s*[—–―-]{0,2}\s*"
    r"(?P<place>[^：:．.·一。—–―-]{1,20}?)"
    r"\s*[：:]\s*"
    r"(?P<publisher>[^，,]{2,40}?)"
    r"\s*[，,]\s*"
    r"(?P<year>(?:19|20)\d{2})"
)
# Variant without the place-publisher colon (real records: 北京.九州出版社,2018.10).
_CIP_MAIN_NOCOLON_RE = re.compile(
    r"(?P<title>[^\s/／:：].{1,120}?)"
    r"(?:\s*[：:]\s*(?P<subtitle>[^/／]{1,120}?))?"
    r"\s*[/／]\s*"
    r"(?P<resp>[^．.·一。]{2,120}?)"
    r"\s*[．.·一。]\s*[—–―-]{0,2}\s*"
    r"(?P<place>[^．.·一。，,]{1,12}?)"
    r"[．.·一。]\s*"
    r"(?P<publisher>[^，,]{2,40}?)"
    r"\s*[，,]\s*"
    r"(?P<year>(?:19|20)\d{2})"
)

_CHINESE_PUBLISHER_SUFFIX = (
    r"(?:出版(?:集团|集團)(?:股份有限公司|有限公司)?|出版中心|出版社|印书馆|印書館|书局|書局)"
)
_PUBLISHER_SUFFIX_RE = re.compile(_CHINESE_PUBLISHER_SUFFIX)
# Longest-first alternation so 主编 is consumed whole, never 编 alone. The
# 等 et-al marker stays with the name (高翔等 is a CSL literal), never stripped.
_ROLE_SUFFIX_RE = re.compile(
    r"\s*(?:校订|校訂|校译|校譯|译注|譯注|编译|編譯|主编|主編|编著|編著|编写|編寫|"
    r"改编|改編|整理|摄影|绘|繪|著|编|編|译|譯|校|撰)\s*$"
)
# Leading nationality bracket （美）诺曼著 → 诺曼: not part of the CSL name.
_COUNTRY_PREFIX_RE = re.compile(r"^[\[［【(（〔][^\]］】)）〕]{1,8}[\]］】)）〕]\s*")


def _clean_person(name: str) -> str:
    name = _COUNTRY_PREFIX_RE.sub("", name.strip())
    name = name.strip(" •·・,，、;；")  # OCR separator noise (augustin: '译•')
    prev = None
    while prev != name:
        prev = name
        name = _ROLE_SUFFIX_RE.sub("", name)
    return name.strip()


# GB/T responsibility markers: 著/编 → author, 译 → translator.
_TRANSLATOR_ROLES = {"译", "譯", "译注", "譯注", "校译", "校譯", "翻译", "翻譯"}


def _person_with_role(person: str) -> tuple[str, str]:
    """Return (cleaned name, trailing responsibility marker)."""
    person = person.strip(" •·・,，、;；")
    match = _ROLE_SUFFIX_RE.search(person)
    role = match.group(0).strip() if match else ""
    return _clean_person(person), role


# OCR attaches a stray lowercase letter to a printed ordinal ('g9th'); the
# pattern requires one letter directly before a numeric ordinal, so 'x86'
# and 'COVID-19' are untouched.
_OCR_ORDINAL_RE = re.compile(r"(?<![A-Za-z])[a-z](?=\d+(?:st|nd|rd|th)\b)")


def repair_ocr_numerals(text: str) -> str:
    """Drop OCR junk letters glued to ordinals: '(7th—g9th Century)' → 9th."""
    return _OCR_ORDINAL_RE.sub("", text) if text else text

_LOC_ANCHOR_RE = re.compile(
    r"Library\s+of\s+Congress\s+Catalog(?:uing|ing)[- ]in[- ]Publication(?:\s+Data)?"
    r"|Catalog(?:uing|ing)[- ]in[- ]Publication\s+Data",
    re.IGNORECASE,
)

# Repeated-block normalization: collapse whitespace, strip punctuation.
_REPEAT_STRIP_RE = re.compile(r"[\W_]+", re.UNICODE)


def _normalize_block_key(line: str) -> str:
    """Position-free normalized key for the repeated-block watermark heuristic."""
    return _REPEAT_STRIP_RE.sub("", line).casefold() if len(line.strip()) < 60 else ""


# ---------------------------------------------------------------------------
# 2. Page scanning
# ---------------------------------------------------------------------------


def scan_pages(pages: list[dict]) -> list[dict]:
    """Annotate every page with imprint-marker evidence, sorted best-first.

    ``pages`` is the ALL-pages list ``{"page": int (1-based), "text": str}``
    in document order. Returns one annotation per input page, sorted by
    descending score: ``{"page", "score", "markers", "isbn_candidates",
    "repeated_block"}``. Repeated watermark lines never contribute to
    ``score``.
    """
    if not pages:
        return []

    # Pass 1: per-page marker hits on lines not part of a repeated block.
    line_keys: dict[str, set[int]] = {}
    page_lines: list[list[str]] = []
    for page in pages:
        text = str(page.get("text") or "")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        page_lines.append(lines)
        for ln in lines:
            key = _normalize_block_key(ln)
            if key:
                line_keys.setdefault(key, set()).add(int(page.get("page", 0)))

    repeated_keys = {key for key, pagenos in line_keys.items() if len(pagenos) >= 3}
    repeated_pages: set[int] = set()
    for key in repeated_keys:
        repeated_pages |= line_keys[key]

    results: list[dict] = []
    for page, lines in zip(pages, page_lines, strict=False):
        pageno = int(page.get("page", 0))
        score = 0.0
        markers: list[str] = []
        isbns: list[str] = []
        for ln in lines:
            key = _normalize_block_key(ln)
            if key and key in repeated_keys:
                continue  # watermark line: no marker credit
            for pattern, weight in MARKERS:
                m = pattern.search(ln)
                if m:
                    score += weight
                    markers.append(m.group(0))
            isbns.extend(ISBN_RE.findall(ln))

        # ISBN candidates: a single list per page, dedup, order preserved.
        seen: set[str] = set()
        isbn_candidates: list[str] = []
        for x in isbns:
            if x not in seen:
                seen.add(x)
                isbn_candidates.append(x)
        results.append(
            {
                "page": pageno,
                "score": score,
                "markers": markers,
                "isbn_candidates": isbn_candidates,
                "repeated_block": pageno in repeated_pages,
            }
        )

    results.sort(key=lambda r: (-r["score"], r["page"]))
    return results


def rank_candidate_pages(pages: list[dict], top_k: int = 8) -> list[int]:
    """Top-scoring pages plus the best page's two neighbors, capped at ``top_k``."""
    ranked = scan_pages(pages)
    if not ranked:
        return []
    best = ranked[0]["page"]
    total = len(pages)
    selected = {best, best - 1, best + 1}
    for entry in ranked:
        if len(selected) >= top_k:
            break
        selected.add(entry["page"])
    valid = {p for p in selected if 1 <= p <= total}
    return sorted(valid)


def repeated_lines(pages: list[dict]) -> set[str]:
    """Normalized text appearing on ≥3 distinct pages, <60 chars (watermark set).

    Same normalization as :func:`scan_pages` — one implementation, shared.
    """
    line_keys: dict[str, set[int]] = {}
    for page in pages:
        text = str(page.get("text") or "")
        for ln in text.splitlines():
            key = _normalize_block_key(ln)
            if key:
                line_keys.setdefault(key, set()).add(int(page.get("page", 0)))
    return {key for key, pagenos in line_keys.items() if len(pagenos) >= 3}


# ---------------------------------------------------------------------------
# 3. Chinese CIP parsing (GB/T 12451—2023)
# ---------------------------------------------------------------------------


def _clean_cjk(s: str) -> str:
    """Strip whitespace inserted between CJK chars by text extraction."""
    return re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", s.strip())


def _candidate(field: str, value, confidence: float, quote: str) -> dict | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if field == "year":
        try:
            value = int(text)
        except ValueError:
            return None
    else:
        value = _clean_cjk(text)
        if not value:
            return None
    return {"field": field, "value": value, "confidence": confidence, "quote": quote}


def parse_cip(text: str) -> list[dict]:
    """Parse a Chinese CIP block (GB/T 12451—2023 grammar, OCR-tolerant).

    Returns candidate CSL fields with confidence 0.99 when the header anchor
    ``图书在版编目`` is present, else 0.9; ``[]`` when nothing CIP-shaped is
    found. Works on whatever text the caller passes, including a CIP block
    spanning two pages (caller concatenates).
    """
    if not text:
        return []
    collapsed = re.sub(r"\s+", "", text)
    strict = bool(_CIP_HEADER_RE.search(text) or _CIP_CERT_RE.search(text))
    fuzzy = not strict and bool(
        _CIP_HEADER_FUZZY_RE.search(collapsed) or _CIP_CERT_FUZZY_RE.search(collapsed))
    # ponytail: without the header anchor we accept any main-line-shaped
    # statement; upgrade path is requiring the anchor once false-positive
    # rates are measured on the real corpus.
    confidence = 0.99 if strict or fuzzy else 0.9

    match = None
    if strict:
        match = _CIP_MAIN_RE.search(text) or _CIP_MAIN_NOCOLON_RE.search(text)
    if match is None and (strict or fuzzy):
        # OCR recovery (augustin 论三位一体, 2005): on the garbled raw text
        # the resp-class cannot cross the '.' inside a Latin parenthetical,
        # so the no-colon variant mis-splits place into publisher. Never
        # search the raw text for fuzzy blocks — re-parse the collapsed
        # body after the header with the Latin parenthetical stripped and
        # the '；'→'I' OCR artifact fixed. The seeding host lookup falls
        # back to value-string containment, so a collapsed quote still
        # resolves to its block.
        header = _CIP_HEADER_RE.search(collapsed) or _CIP_HEADER_FUZZY_RE.search(collapsed)
        body = collapsed[header.end():] if header else collapsed
        body = re.sub(r"[(（][^()（）]*?[A-Za-z][^()（）]*?[)）]", "", body)
        body = re.sub(r"(?<=[著编译校撰订辑理])I", "；", body)
        match = _CIP_MAIN_RE.search(body) or _CIP_MAIN_NOCOLON_RE.search(body)
    elif match is None:
        match = _CIP_MAIN_RE.search(text) or _CIP_MAIN_NOCOLON_RE.search(text)
    if not match:
        return []

    quote = match.group(0).strip()
    fields: list[dict] = []
    title = match.group("title")
    # Series 丛书名 lives inside （） outside the main statement (before or after).
    series_match = next(
        (
            m
            for m in _SERIES_RE.finditer(text)
            if not (m.start() < match.end() and m.end() > match.start())
        ),
        None,
    )

    if series_match:
        cand = _candidate("series", series_match.group("series"), confidence, series_match.group(0))
        if cand:
            fields.append(cand)

    cand = _candidate("title", title, confidence, quote)
    if cand:
        fields.append(cand)
    if match.group("subtitle"):
        cand = _candidate("subtitle", match.group("subtitle"), confidence, quote)
        if cand:
            fields.append(cand)

    resp = match.group("resp") or ""
    for person in re.split(r"[;；]", resp):
        name, role = _person_with_role(person)
        if not name:
            continue
        cand = _candidate("translator" if role in _TRANSLATOR_ROLES else "authors",
                          name, confidence, quote)
        if cand:
            fields.append(cand)

    place = match.group("place") or ""
    if place.startswith("一"):
        place = place[1:]
    cand = _candidate("place", place, confidence, quote)
    if cand:
        fields.append(cand)

    publisher = re.sub(r"\s+", "", match.group("publisher") or "")
    if _PUBLISHER_SUFFIX_RE.search(publisher) or re.search(r"[A-Za-z]", publisher):
        cand = _candidate("publisher", publisher, confidence, quote)
        if cand:
            fields.append(cand)

    cand = _candidate("year", match.group("year"), confidence, quote)
    if cand:
        fields.append(cand)

    for m in _ISBN_LINE_RE.finditer(text):
        raw = re.sub(r"[\s–]", "", m.group(1))
        if validate_isbn13(raw):
            cand = _candidate("ISBN", raw, confidence, m.group(0).strip())
            if cand:
                fields.append(cand)
            break

    if fuzzy:
        # OCR-noisy anchor: the title/series garble (论二位一体) must not
        # seed, but the responsibility statement's names are structured and
        # stay seedable.
        fields = [c for c in fields
                  if c["field"] in ("place", "publisher", "year", "ISBN", "authors", "translator")]
    return fields


# ---------------------------------------------------------------------------
# 4. Library of Congress RDA block parsing
# ---------------------------------------------------------------------------


def parse_loc_cip(text: str) -> list[dict]:
    """Parse an English LoC Cataloging-in-Publication RDA block.

    Labeled fields (``Names:``, ``Title:``, ``Description:``,
    ``Identifiers:``, …) separated by ``|``. Confidence 0.98. Returns
    ``[]`` without the LoC CIP anchor (both modern and ``… Data`` spellings).
    """
    if not text or not _LOC_ANCHOR_RE.search(text):
        return []
    confidence = 0.98

    def labeled(label: str) -> list[str]:
        # RDA segments repeat after `|` without re-stating the label:
        # `Description: A | B` = two Description values.
        m = re.search(rf"(?:^|\n)\s*{label}\s*:\s*(?P<val>[^\n]+)", text)
        if not m:
            return []
        return [seg.strip() for seg in m.group("val").split("|") if seg.strip()]

    fields: list[dict] = []

    # Title: X / Y — author goes to Names:, remainder may carry a subtitle.
    title_parts = labeled("Title")
    title = ""
    if title_parts:
        m = re.match(r"(?P<title>.+?)\s+/\s+", title_parts[0])
        raw_title = m.group("title") if m else title_parts[0]
        title = re.sub(r"\s+([:;,.])", r"\1", raw_title).strip(" .")
        # Subtitle after ':' stays inside title per RDA transcription; keep
        # first colon segment as title, rest as subtitle.
        # ponytail: single-colon split; multi-colon RDA subtitles are rare,
        # upgrade to MEFinder-style full transcription if corpus shows them.
        if "：" in title:
            title, _, subtitle = title.partition("：")
        elif ":" in title:
            title, _, subtitle = title.partition(":")
        else:
            subtitle = ""
        if title:
            fields.append(
                {"field": "title", "value": title, "confidence": confidence, "quote": f"Title: {title_parts[0]}"}
            )
        if subtitle.strip():
            fields.append(
                {
                    "field": "subtitle",
                    "value": subtitle.strip(),
                    "confidence": confidence,
                    "quote": f"Title: {title_parts[0]}",
                }
            )

    # Names: first entry is the book's own author.
    for name in labeled("Names"):
        # 'Family, Given' with OCR-drifted spacing (benedict
        # 'Vogüé,Adalbert de'). The particle stays inside the family
        # position ('de Vogüé' style records keep it in family); the
        # given portion follows the comma.
        m = re.match(r"([A-ZÀ-ÖØ-Þ][\w'’.-]*),\s*([A-ZÀ-ÖØ-Þ][\w'’.\- ]*?)\s*$",
                     name.strip(" ."))
        if m:
            family, given = m.group(1), m.group(2).strip()
            fields.append(
                {
                    "field": "author",
                    "value": {"family": family, "given": given},
                    "confidence": confidence,
                    "quote": f"Names: {name}",
                }
            )
        break  # ponytail: first name only; add relator parsing if corpus needs it

    # Description: any segment may carry place : publisher, year.
    for desc in labeled("Description"):
        m = re.search(
            r"(?P<place>[A-Z][A-Za-z .\-]{1,40}(?:\s*[;,]\s*[A-Z][A-Za-z .\-]{1,40}){0,2})\s*:\s*"
            r"(?P<publisher>[A-Z][\w&'’.,\- ]{1,80}?)"
            r"\s*,\s*(?:\[)?(?P<year>(?:19|20)\d{2})\]?",
            desc,
        )
        if m:
            place = re.split(r"\s*;\s*", m.group("place"))[0].strip()
            fields.append(
                {"field": "place", "value": place, "confidence": confidence, "quote": desc}
            )
            publisher = m.group("publisher").strip(" ,.")
            fields.append(
                {"field": "publisher", "value": publisher, "confidence": confidence, "quote": desc}
            )
            fields.append(
                {"field": "year", "value": int(m.group("year")), "confidence": confidence, "quote": desc}
            )
            break

    # Identifiers: LCCN + ISBN(s).
    for ident in labeled("Identifiers"):
        isbn_m = re.search(r"ISBN\s*[:：]?\s*([\d\-]+)", ident, re.IGNORECASE)
        if isbn_m:
            raw = re.sub(r"-", "", isbn_m.group(1))
            if validate_isbn13(raw):
                fields.append(
                    {
                        "field": "ISBN",
                        "value": raw,
                        "confidence": confidence,
                        "quote": isbn_m.group(0).strip(),
                    }
                )
        lccn_m = re.search(r"LCCN\s+(\d+)", ident)
        if lccn_m:
            fields.append(
                {
                    "field": "LCCN",
                    "value": lccn_m.group(1),
                    "confidence": confidence,
                    "quote": lccn_m.group(0).strip(),
                }
            )
        if any(f["field"] == "ISBN" for f in fields):
            break  # first valid ISBN wins; later segments are other formats

    # Subjects / Classification: kept verbatim, one candidate per segment.
    for subject in labeled("Subjects"):
        fields.append(
            {"field": "subjects", "value": subject, "confidence": confidence, "quote": subject}
        )
        break
    for classification in labeled("Classification"):
        fields.append(
            {"field": "classification", "value": classification, "confidence": confidence, "quote": classification}
        )
        break

    return fields


# ---------------------------------------------------------------------------
# 5. ISBN checksum (GB/T 5795-2006 / mod-10 weighted)
# ---------------------------------------------------------------------------


def validate_isbn13(s: str) -> bool:
    """ISBN-13: 13 digits, 978/979 prefix, mod-10 checksum with weights 1,3."""
    digits = re.sub(r"[\s\-–]", "", str(s or ""))
    if len(digits) != 13 or not digits.isdigit():
        return False
    if not digits.startswith(("978", "979")):
        return False
    total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(digits[:12]))
    return (10 - total % 10) % 10 == int(digits[12])


# ---------------------------------------------------------------------------
# 6. PDF loading (fitz imported here only)
# ---------------------------------------------------------------------------


def load_pdf_pages(pdf_path) -> list[dict]:
    """Extract one ``{"page": i+1, "text": str}`` per page via PyMuPDF."""
    import fitz  # local import: module stays importable without PyMuPDF

    doc = fitz.open(str(pdf_path))
    try:
        return [{"page": i + 1, "text": page.get_text()} for i, page in enumerate(doc)]
    finally:
        doc.close()

_PAGE_ROLE_CUES = {
    "imprint": re.compile(
        r"出版[社發发]|圖書在版編目|奥付|発行所|発行者|"
        r"\b(?:dépôt légal|achevé d’imprimer|impressum|verlagsort|"
        r"издательство|подписано в печать|typis|impressum est|excudebat)\b", re.I
    ),
    "contents": re.compile(
        r"^(?:table of contents|contents|table des matières|inhaltsverzeichnis|"
        r"оглавление|содержание|目录|目錄|目次|index capitum)\s*$", re.I | re.M
    ),
    "article_header": re.compile(
        r"^\s*(?:abstract|résumé|zusammenfassung|аннотация|摘要|要旨)\b|"
        r"\b10\.\d{4,9}/\S+", re.I | re.M
    ),
    "chapter_opening": re.compile(
        r"^\s*(?:chapter|chapitre|kapitel|глава|caput)\s+[\divxlc]+\b|"
        r"^\s*第[一二三四五六七八九十\d]+章", re.I | re.M
    ),
}

# Extra bibliographic roles for books and theses. Keep these cues multilingual:
# CJK, Korean, Japanese, and common Western-language thesis/imprint wording.
_EXTRA_PAGE_ROLE_CUES = {
    "cover": re.compile(
        r"^\s*(?:cover|front cover|封面|表紙|표지|couverture|umschlag|cubierta|"
        r"portada|frontespizio|обложка)\s*$", re.I | re.M
    ),
    "colophon": re.compile(
        r"奥付|奥書|刊記|刊记|牌記|牌记|書尾題記|书尾题记|판권|간기|"
        r"発行所|発行者|印刷所|\b(?:colophon|printed by|printer\s*:|publication note)\b",
        re.I,
    ),
    "thesis_title": re.compile(
        r"\b(?:thesis|dissertation|in partial fulfillment|degree of|doctor(?:ate)?|"
        r"master(?:’s|'s)?|ph\.?d|thèse|tesis|tese|dissertazione|diplomarbeit|"
        r"masterarbeit|диссертация|магистр)\b|"
        r"学位论文|學位論文|論文|学位申請|博士|硕士|碩士|修士|학위논문|학위|석사|박사",
        re.I,
    ),
    "thesis_approval": re.compile(
        r"\b(?:approval page|signature page|approved by|thesis committee|dissertation committee|"
        r"committee members?|advisor|adviser|supervisor|co-supervisor|chair(?:person)?|dean|"
        r"board of examiners|oral examination|page d’approbation|page d'approbation|approuvé|"
        r"approuvée|jury|directeur de thèse|directrice de thèse|rapporteur|soutenance|"
        r"président du jury|genehmigungsseite|betreuer|gutachter|prüfungsausschuss|"
        r"página de aprobación|aprobado|director de tesis|tribunal|relatore|commissione|"
        r"страница утверждения|утверждено|научный руководитель|комитет|диссертация|"
        r"banca|orientador|aprovado)\b|"
        r"论文答辩|論文答辯|答辩委员会|答辯委員會|指导教师|指導教師|指导老师|指導老師|导师|導師|"
        r"评审委员|評審委員|学位论文答辩|學位論文答辯|지도교수|심사위원|"
        r"審査委員|指導教員|承認書",
        re.I,
    ),
    "thesis_copyright": re.compile(
        r"©|\bcopyright\b|\ball rights reserved\b|tous droits réservés|"
        r"alle rechte vorbehalten|todos los derechos reservados|"
        r"tutti i diritti riservati|все права защищены|版权所有|版權所有|著作权|著作權|"
        r"无断転載|無断転載|무단전재|판권|版权页|版權頁",
        re.I,
    ),
}
_PAGE_ROLE_CUES_ALL = {**_PAGE_ROLE_CUES, **_EXTRA_PAGE_ROLE_CUES}


def selected_page_role_priority(role: str) -> int:
    """Return the precedence rank for a locator-selected page role.

    Shared by deterministic page selection and LLM selected-page
    normalisation so role wording and CJK translations stay aligned.
    """
    role = str(role or "").casefold()
    if "title" in role or "标题" in role or "書名" in role or "书名" in role:
        return 0
    if "cover" in role or "封面" in role:
        return 1
    if any(token in role for token in (
        "approval", "signature", "committee", "degree", "submission",
        "答辩", "答辯", "委员会", "委員會", "指导教师", "指導教師", "导师", "導師",
        "签名", "簽名", "署名", "심사", "지도", "審査", "承認",
    )):
        return 2
    if any(token in role for token in (
        "copyright", "imprint", "cip", "版权", "版權", "©",
    )):
        return 3
    if any(token in role for token in ("colophon", "奥付", "刊記", "刊记", "牌記", "牌记")):
        return 4
    if any(token in role for token in ("preface", "postface", "序", "跋")):
        return 5
    if any(token in role for token in ("contents", "目錄", "目录", "目次")):
        return 7
    if any(token in role for token in ("article", "chapter")):
        return 2
    return 6

# Approval pages are only strong when the page itself names an approval/committee
# event. Advisor/chair names are supporting cues unless the same page also
# carries degree/thesis context; this avoids promoting prefaces and acknowledgments
# that merely mention "my supervisor".
_THESIS_APPROVAL_STRONG_RE = re.compile(
    r"\b(?:approval page|signature page|approved by|thesis committee|"
    r"dissertation committee|committee members?|board of examiners|oral examination|"
    r"page d’approbation|page d'approbation|página de aprobación|"
    r"página de aprovação|pagina di approvazione|genehmigungsseite|"
    r"страница утверждения)\b|"
    r"论文答辩|論文答辯|答辩委员会|答辯委員會|学位论文答辩|學位論文答辯|심사위원|"
    r"審査委員|承認書|签名页|簽名頁",
    re.I,
)
_THESIS_APPROVAL_ROLE_RE = re.compile(
    r"\b(?:advisor|adviser|supervisor|co-supervisor|chair(?:person)?|dean|jury|"
    r"directeur de thèse|directrice de thèse|rapporteur|soutenance|"
    r"président du jury|betreuer|gutachter|prüfungsausschuss|aprobado|"
    r"director de tesis|tribunal|relatore|commissione|утверждено|"
    r"научный руководитель|комитет|banca|orientador)\b|"
    r"指导教师|指導教師|指导老师|指導老師|导师|導師|评审委员|評審委員|지도교수|指導教員",
    re.I,
)
_THESIS_DEGREE_CONTEXT_RE = re.compile(
    r"(?:thesis|dissertation|degree|doctor|master|ph\.?d|"
    r"学位|學位|論文|论文|博士|硕士|碩士|修士|학위|석사|박사)",
    re.I,
)


def rank_bibliographic_roles(blocks: list[dict], total_pages: int, *, modern: bool = False) -> dict[str, list[dict]]:
    """Rank available physical pages by role using heuristic scores and visible cues."""
    from statistics import median
    from unicodedata import normalize

    pages: dict[int, list[dict]] = {}
    for block in blocks:
        index = block.get("physical_page_index")
        if isinstance(index, int) and 0 <= index < total_pages and block.get("text", "").strip():
            pages.setdefault(index + 1, []).append(block)
    texts = {page: normalize("NFKC", "\n".join(b["text"] for b in items))
             for page, items in pages.items()}
    imprint = {row["page"]: row["score"] for row in scan_pages([
        {"page": page, "text": value} for page, value in texts.items()
    ])}
    sizes = [b["max_font_size"] for items in pages.values() for b in items
             if b.get("max_font_size")]
    typical_size = median(sizes) if sizes else None
    rankings: dict[str, list[dict]] = {role: [] for role in ("title_page", *_PAGE_ROLE_CUES_ALL)}
    from .identifiers import analyze, role_points, zone_bonus

    for page, items in pages.items():
        value = texts[page]
        info = analyze(value)
        if info["excluded"]:
            continue
        imprint_points, article_points = role_points(info)
        bonus = zone_bonus(page, total_pages)
        cues = {role: regex.search(value) for role, regex in _PAGE_ROLE_CUES_ALL.items()}
        prominent = typical_size is not None and any(
            b.get("max_font_size", 0) >= 1.4 * typical_size and len(b["text"]) < 240
            for b in items
        )
        sparse = len(value) <= 750
        centered = any(
            0 < box[2] - box[0] < 0.85 * width
            and abs((box[0] + box[2]) / 2 - width / 2) < 0.12 * width
            and box[1] < 0.65 * height
            for b in items if len(box := b.get("bbox", [])) == 4
            and len(size := b.get("page_size", [])) == 2
            and (width := size[0]) > 0 and (height := size[1]) > 0
        )
        features = {
            "title_page": {"early_page": 5 if page <= 6 else 2 if page <= 10 else 0,
                           "sparse_text": 2 if sparse else 0,
                           "prominent_text": 4 if prominent else 0,
                           "centered_block": 2 if centered else 0,
                           "contents_penalty": -9 if cues["contents"] else 0,
                           "imprint_penalty": -6 if imprint[page] >= 6 or cues["imprint"] else 0},
            "imprint": {"existing_markers": imprint[page],
                        "multilingual_cue": 6 if cues["imprint"] else 0},
            "contents": {"heading": 10 if cues["contents"] else 0},
            "article_header": {"identifier_or_abstract": 7 if cues["article_header"] else 0},
            "chapter_opening": {"heading": 8 if cues["chapter_opening"] else 0},
        }
        if imprint_points:
            features["imprint"] = dict(imprint_points)
            features["imprint"]["preferred_zone"] = bonus
        elif info["invalid"].get("ISBN") or info["cited"].get("ISBN"):
            features["imprint"] = {}
        if article_points:
            features["article_header"] = dict(article_points)
            features["article_header"]["preferred_zone"] = bonus
        elif info["cited"] or info["invalid"]:
            features["article_header"] = {}
        if features["imprint"] and bonus and cues["imprint"]:
            features["imprint"]["preferred_zone"] = bonus
        if features["article_header"] and bonus and cues["article_header"]:
            features["article_header"]["preferred_zone"] = bonus
        if features["imprint"] and bonus and len(set(imprint_points) - {"isbn_publisher"}) >= 2:
            features["imprint"]["same_page_combo"] = 10
        if features["article_header"] and bonus and len(article_points) >= 2:
            features["article_header"]["same_page_combo"] = 10
        if not (page <= 10 or prominent):
            features["title_page"] = {}
        # --- extended bibliographic roles (books, theses, CJK/other scripts) ---
        extra_features: dict[str, dict[str, float | int]] = {
            "cover": {}, "colophon": {}, "thesis_title": {},
            "thesis_approval": {}, "thesis_copyright": {},
        }
        if page <= 3 or cues["cover"]:
            cover = {}
            if page == 1:
                cover["front_position"] = 6
            elif page == 2:
                cover["front_position"] = 2
            if cues["cover"]:
                cover["cover_cue"] = 6
            if prominent:
                cover["prominent_text"] = 4
            if sparse:
                cover["sparse_text"] = 2
            if centered:
                cover["centered_block"] = 2
            if imprint[page] >= 6 or cues["imprint"]:
                cover["imprint_penalty"] = -8
            if cues["contents"]:
                cover["contents_penalty"] = -8
            if cues["thesis_approval"] or cues["thesis_copyright"]:
                cover["front_matter_penalty"] = -6
            if len(value) > 1200:
                cover["long_text_penalty"] = -6
            extra_features["cover"] = cover
        if cues["colophon"] or (page > max(10, total_pages - 10) and imprint[page] >= 6):
            extra_features["colophon"] = {
                "colophon_cue": 10 if cues["colophon"] else 0,
                "back_position": 6 if page > max(10, total_pages - 10) else 0,
                "existing_markers": min(imprint[page], 8),
            }
        if cues["thesis_title"]:
            extra_features["thesis_title"] = {
                "thesis_cue": 8,
                "early_page": 5 if page <= 6 else 2 if page <= 10 else 0,
                "prominent_text": 4 if prominent else 0,
                "sparse_text": 2 if sparse else 0,
                "centered_block": 2 if centered else 0,
                "contents_penalty": -9 if cues["contents"] else 0,
                "imprint_penalty": -6 if imprint[page] >= 6 or cues["imprint"] else 0,
            }
        strong_approval = _THESIS_APPROVAL_STRONG_RE.search(value)
        role_approval = _THESIS_APPROVAL_ROLE_RE.search(value)
        degree_context = _THESIS_DEGREE_CONTEXT_RE.search(value)
        if strong_approval or (role_approval and degree_context):
            extra_features["thesis_approval"] = {
                "approval_cue": 12 if strong_approval else 8,
                "early_page": 5 if page <= 6 else 2 if page <= 10 else 0,
                "sparse_text": 2 if sparse else 0,
                "degree_cue": 4 if degree_context else 0,
            }
        if cues["thesis_copyright"] and page <= 20:
            extra_features["thesis_copyright"] = {
                "copyright_cue": 10,
                "imprint_markers": min(imprint[page], 8),
                "early_page": 4 if page <= 6 else 1 if page <= 12 else 0,
                "copyright_symbol": 3 if re.search(r"©|copyright|版权所有|版權所有", value, re.I) else 0,
            }
        if modern:
            if (page <= 10 and re.search(
                    r"^\s*(?:chapter|chapitre|kapitel|глава|caput)\s*$", value, re.I | re.M)):
                extra_features["chapter_opening"] = {"heading": 8, "standalone_chapter": 4}
                features["chapter_opening"] = extra_features["chapter_opening"]
            title_scores = features.get("title_page") or {}
            if title_scores:
                max_size = max((float(b.get("max_font_size") or 0) for b in items), default=0.0)
                if max_size and typical_size and max_size >= 1.7 * typical_size:
                    title_scores["display_font"] = min(6, round((max_size / typical_size - 1) * 3))
                if (len(items) <= 2 and len(value.strip()) <= 120
                        and not cues["contents"] and not cues["imprint"]):
                    title_scores["clean_display_page"] = 3
                if len(items) == 1 and len(value.strip()) <= 100 and not cues["contents"]:
                    title_scores["single_block_display"] = 6
                sentence_marks = len(re.findall(r"[。！？!?](?:\s|$)|\.(?:\s+[A-Z])", value))
                if len(value) > 320 or sentence_marks >= 3 or len(items) > 5:
                    title_scores["prose_penalty"] = -6
                letters = sum(char.isalpha() for char in value)
                if len(value) > 40 and letters / len(value) < 0.45:
                    title_scores["noise_penalty"] = -4
            cover_scores = features.get("cover") or {}
            if cover_scores:
                if (len(items) > 4 or len(value) > 350
                        or re.search(r"\b(?:illustrations|contents|table of contents|list of)\b",
                                     value, re.I)):
                    cover_scores["dense_penalty"] = -8
                if len(items) > 3 and re.search(r"\b(?:map|illustration|figure)\b", value, re.I):
                    cover_scores["illustration_penalty"] = -6
        features.update(extra_features)
        for role, scores in features.items():
            score = sum(scores.values())
            if score > 0:
                rankings[role].append({"page": page, "score": score,
                                       "features": {key: value for key, value in scores.items() if value}})
    return {role: sorted(rows, key=lambda row: (-row["score"], row["page"]))
            for role, rows in rankings.items()}
