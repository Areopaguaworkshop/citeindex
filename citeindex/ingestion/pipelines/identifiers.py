"""Local bibliographic signals. Scores are heuristic points, never probabilities."""
import re
from collections import defaultdict
from functools import lru_cache

from ..registry_fill import canonical_isbn

FRONT_ZONE_END = 10
BACK_ZONE_PAGES = 5
FRONT_ZONE_BONUS = 15
BACK_ZONE_BONUS = 12
TYPE_ZONE_CAP = 20
TYPE_COMBO_BONUS = 10
_STRONG_TYPE_ZONE = frozenset({"ISBN", "DOI", "ISSN", "CIP", "degree", "report"})
_SUPPORTING_TYPE_ZONE = frozenset({"edition", "publisher", "citation", "abstract", "issue", "article_number"})


def page_zone(page, total_pages):
    """Return front, back, or body for a 1-based physical page."""
    if not isinstance(page, int) or not isinstance(total_pages, int) or total_pages < 1:
        return "body"
    if not 1 <= page <= total_pages:
        return "body"
    if page <= min(FRONT_ZONE_END, total_pages):
        return "front"
    if page > total_pages - BACK_ZONE_PAGES:
        return "back"
    return "body"


def zone_bonus(page, total_pages):
    zone = page_zone(page, total_pages)
    if zone == "front":
        return FRONT_ZONE_BONUS
    if zone == "back":
        return BACK_ZONE_BONUS
    return 0


def type_zone_bonus(signal, zone):
    if zone not in {"front", "back"}:
        return 0
    if signal in _STRONG_TYPE_ZONE:
        return 15
    if signal in _SUPPORTING_TYPE_ZONE:
        return 8
    return 0


_PATTERNS = {
    "ISBN": r"(?<!\d)97[89](?:[ -]?\d){10}(?!\d)|\bISBN(?:-10)?[ :：]*\d(?:[ -]?\d){8}[ -]?[\dX](?![ -]?\d)",
    "ISSN": r"\b(?:[ep]-?)?ISSN[ :：]*\d{4}-?\d{3}[\dX]\b",
    "DOI": r"\b10\.\d{4,9}/[^\s<>\u3000]+",
    "LCCN": r"\bLCCN[ :]*[a-z]{0,3}\d{8,10}\b",
    "OCLC": r"\bOCLC[ :#]*\d{4,12}\b",
    "PMID": r"\bPMID[ :]*\d{5,9}\b",
    "PMCID": r"\bPMC\d{5,10}\b",
    "arXiv": r"\barXiv[ :]*\d{4}\.\d{4,5}(?:v\d+)?\b",
    "report": r"^(?:technical report|research report|rapport technique|forschungsbericht|технический отчёт|研究報告|技术报告)[ \t]*(?:no\.?|№)?[ \t:#-]*[A-Z]*[-/]?\d[\w/-]*",
    "issue": r"\bvol(?:ume)?\.?\s*\d+[, ]+(?:no\.?|issue)\s*\d+|\b\d+\(\d+\)\s*[:,]\s*\d+[–-]\d+",
    "article_number": r"\barticle (?:number|no\.?)[: ]+e?\d+",
    "CIP": r"CIP数据核字[（(]\d{4}[）)]|图书在版编目|圖書在版編目|catalog[ui]*ng.in.publication",
    "edition": r"published in print edition|first published|\d+(?:st|nd|rd|th) edition|\d+e édition|\d+\. auflage|\d+[- ]е издание|第\s*[一二三四五六七八九十\d]+版|初版発行",
    "publisher": r"^(?:publisher[ :：]+(?=\S)|published by\b|éditeur\b|verlag\b|издательство|typis\b|excudebat\b|出版发行|出版發行|発行所|発行者)",
    "roman_year": r"^(?:anno(?: domini)?\s+)?M(?:D|C)[MDCLXVI]{2,12}\.?[ \t]*$",
    "copyright": r"(?:©|copyright)[ \t]*(?:©[ \t]*)?(?:18|19|20)\d{2}",
    "abstract": r"^(?:abstract|résumé|zusammenfassung|аннотация|摘要|要旨)\b",
    "chapter": r"^(?:chapter|chapitre|kapitel|глава|caput)\s+[\divxlc]+\b|^第[一二三四五六七八九十\d]+章",
    "degree": r"submitted .*?for the degree|thèse de doctorat|dissertatio inauguralis|博士学位论文|修士論文|dissertation zur|автореферат диссертации",
    "citation": r"^(?:how to cite|recommended citation|to correctly reference|pour citer|zitiervorschlag|для цитирования|引用方法|推荐引用格式)",
}
_PATTERNS = {k: re.compile(v, re.I | re.M) for k, v in _PATTERNS.items()}
_REFERENCE = re.compile(r"^\s*(?:[\d.]+\s*)?(?:references|bibliography|works cited|bibliographie|literaturverzeichnis|литература|参考文献|參考文獻|bibliographia)\s*[:：]?\s*$", re.I | re.M)
_ENTRY = re.compile(r"\((?:19|20)\d{2}[a-z]?(?:,\s*\w+)?\)[.,]|^\s*\[\d+\]\s+|\bpp\.\s*\d+[–-]\d+", re.M)
_IDS = {"ISBN", "DOI", "ISSN", "PMID", "PMCID", "arXiv", "OCLC", "LCCN"}


def valid_issn(value):
    compact = re.sub(r"[^0-9X]", "", value.upper())
    return bool(re.fullmatch(r"\d{7}[\dX]", compact)) and sum(
        (10 if c == "X" else int(c)) * (8 - i) for i, c in enumerate(compact)
    ) % 11 == 0


@lru_cache(maxsize=128)
def analyze(text):
    """Keep one example per signal and ownership class, capping repeated hits."""
    signals, cited, invalid = {}, {}, {}
    host_isbns = []
    heading = _REFERENCE.search(text)
    dense = len(_ENTRY.findall(text)) >= 3
    for kind, pattern in _PATTERNS.items():
        for match in pattern.finditer(text):
            raw = match.group()
            if kind == "DOI":
                raw = raw.rstrip(".,;:，。")
                if raw.endswith(")") and raw.count(")") > raw.count("("):
                    raw = raw[:-1]
            if ((kind == "ISBN" and not canonical_isbn(re.sub(r"^ISBN(?:-10)?[ :：]*", "", raw, flags=re.I)))
                    or (kind == "ISSN" and not valid_issn(raw))
                    or (kind == "DOI" and not re.search(r"\w", raw.split("/", 1)[1]))):
                invalid.setdefault(kind, raw)
                continue
            prior = text[max(0, match.start() - 245):match.start()]
            in_entry = kind in _IDS | {"issue"} and _ENTRY.search(prior)
            if (heading and match.start() >= heading.start()) or in_entry or (dense and kind in _IDS):
                cited.setdefault(kind, raw)
            else:
                signals.setdefault(kind, raw)
                if kind == "ISBN" and raw not in host_isbns:
                    host_isbns.append(raw)
    excluded = bool((heading or dense or cited) and not signals.keys() & (_IDS | {"publisher", "edition", "abstract", "CIP", "citation"}))
    return dict(signals=signals, cited=cited, invalid=invalid, excluded=excluded, host_isbns=host_isbns)


def role_points(info):
    s = info["signals"]
    imprint = {"ISBN": 30, "CIP": 30, "edition": 25, "publisher": 15, "copyright": 12,
               "LCCN": 15, "OCLC": 6, "citation": 20, "roman_year": 8}
    article = {"DOI": 30, "ISSN": 12, "issue": 20, "article_number": 12,
               "PMID": 20, "PMCID": 20, "arXiv": 20, "abstract": 12}
    book = {k: v for k, v in imprint.items() if k in s}
    if "publisher" in s and len(book) == 1:
        book["publisher"] = 4
    if "ISBN" in s and "publisher" in s:
        book["isbn_publisher"] = 20
    return book, {k: v for k, v in article.items() if k in s}


def weighted_type(blocks, page_count):
    """Aggregate distinct features once per document with verbatim evidence."""
    grouped = defaultdict(list)
    for b in blocks:
        if isinstance(b, dict) and isinstance(b.get("physical_page_index"), int) and isinstance(b.get("text"), str):
            grouped[b["physical_page_index"] + 1].append(b)
    evidence = {}
    ignored = set()
    combo_pages = defaultdict(set)
    weights = {
        "book": {"ISBN": 30, "CIP": 30, "publisher": 15, "edition": 20, "LCCN": 10, "roman_year": 10},
        "paper": {"DOI": 25, "ISSN": 15, "issue": 20, "abstract": 15, "PMID": 25, "PMCID": 20, "article_number": 15},
        "chapter": {"numbered_contribution": 60, "chapter": 25, "ISBN": 15, "DOI": 20, "citation": 15},
        "thesis": {"degree": 50, "abstract": 10},
        "report": {"report": 50},
    }
    for page, group in grouped.items():
        info = analyze("\n".join(b["text"] for b in group))
        if info["excluded"]:
            ignored.update(b.get("id") for b in group if b.get("id"))
            continue
        zone = page_zone(page, page_count)
        bonus = zone_bonus(page, page_count)
        page_signals = set(info["signals"])
        if page > 6:
            page_signals -= {"chapter", "abstract", "degree", "issue"}
        if zone != "body":
            for kind, signals in weights.items():
                if len(page_signals & signals.keys()) >= 2:
                    combo_pages[kind].add(page)
        for key, quote in info["signals"].items():
            if page > 6 and key in {"chapter", "abstract", "degree", "issue"}:
                continue
            owner = next((b for b in group if quote in b["text"]), None)
            if owner:
                candidate = dict(signal=key, quote=quote, block_id=owner.get("id", ""),
                                 page=page, zone=zone, zone_bonus=bonus)
                current = evidence.get(key)
                if current is None or bonus > current.get("zone_bonus", 0):
                    evidence[key] = candidate
    # A numbered contribution often opens with a standalone numeral and
    # carries a separate edited volume imprint towards the end.
    if page_count <= 35 and "ISBN" in evidence:
        for page, group in grouped.items():
            if page > 3 or len(group) < 2:
                continue
            if re.fullmatch(r"\d{1,2}", group[0]["text"].strip()) and any(
                re.search(r"^edited by\b", b["text"], re.I | re.M)
                for p, items in grouped.items() if p > page for b in items
            ):
                evidence["numbered_contribution"] = dict(
                    signal="numbered_contribution", block_id=group[0].get("id", ""),
                    quote=group[0]["text"].strip(), page=page,
                    zone=page_zone(page, page_count), zone_bonus=0)
                if evidence["numbered_contribution"]["zone"] != "body" and (
                        {"ISBN", "DOI", "citation"} & evidence.keys()):
                    combo_pages["chapter"].add(page)
                break
    scores = {}
    for kind, signals in weights.items():
        base = sum(v for k, v in signals.items() if k in evidence)
        bonus = min(TYPE_ZONE_CAP, sum(
            type_zone_bonus(k, evidence[k].get("zone", "body"))
            for k in signals if k in evidence))
        if combo_pages.get(kind):
            bonus += TYPE_COMBO_BONUS
        scores[kind] = base + bonus
    if not {"chapter", "numbered_contribution"} & evidence.keys() or page_count > 35:
        scores["chapter"] = 0
    if page_count > 100:
        scores["book"] += 5
    winner, second = sorted(scores, key=scores.get, reverse=True)[:2]
    proof = [evidence[k] for k in weights[winner] if k in evidence]
    return scores, winner, scores[winner] - scores[second], proof, ignored
