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
_STRONG_TYPE_ZONE = frozenset({
    "ISBN", "DOI", "ISSN", "CIP", "degree", "report", "report_heading", "standard",
    "standard_body", "gazette", "chapter_title",
})
_SUPPORTING_TYPE_ZONE = frozenset({
    "edition", "publisher", "citation", "abstract", "issue", "article_number",
    "report_number", "issuing_body", "dated_version", "multiple_headings",
})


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
    "report_heading": r"^[ \t]*(?:final |annual |technical |research |progress |evaluation |policy |working |discussion |country |regional |quarterly )*(?:report|paper|study|survey|assessment)\b[^\n]{0,60}?(?:\bno\.?|\bnumber\b|№|#|报告编号|报告号)[ \t:#-]*[A-Za-z]{0,4}[-/]?\d[\w./-]*|^[ \t]*(?:final report|annual report|progress report|evaluation report|country report|report of the\b|economic surveys|economic outlook|economic policy reforms|government at a glance|statistical yearbook)[^\n]{0,30}",
    "report_number": r"\b(?:report|working paper|discussion paper|policy paper|technical note|研究報告|技术报告|报告)[ \t]*(?:no\.?|number|№|编号|号)[ \t:#-]*[A-Za-z]{0,4}[-/]?\d[\w./-]*",
    "standard": r"\b(?:ISO(?:/IEC)?|IEC|ANSI|IEEE|GB/T|GB|DIN|BS|EN|JIS|ASTM|AS/NZS|OASIS|W3C)[ \t]*[A-Z]?[ \t]*\d{1,5}(?:[.:-]\d{1,4})+\b",
    "standard_body": r"\b(?:International Organization for Standardization|International Electrotechnical Commission|American National Standards Institute|British Standards Institution|Standards Australia|Deutsches Institut für Normung|Japanese Industrial Standards|Standards Council of Canada)\b|国家标准化管理委员会|中国国家标准化管理委员会|国家标准",
    "issuing_body": r"(?-i:\b(?:OECD|UNESCO|WHO|IMF)\b)|\b(?:Organization for Economic Cooperation and Development|Organisation for Economic Co-operation and Development|World Bank|International Monetary Fund|United Nations|European Commission|Eurostat|U\.?S\.? Census Bureau|Bureau of Labor Statistics|National Bureau of Economic Research|RAND Corporation|Government Printing Office|Her Majesty'?s Stationery Office|World Health Organization|Food and Agriculture Organization)\b|国务院|国家统计局|教育部|财政部|中国社会科学院|国家标准",
    "dated_version": r"\b(?:edition|version|rev(?:ision)?\.?|published|issued|effective)[ \t]*[:：#-]?[ \t]*(?:\d+(?:\.\d+)*|(?:19|20)\d{2}(?:[-/]\d{1,2})?)\b",
    "gazette": r"\b(?:official gazette|government gazette|state gazette|gazette of [A-Za-z]+|official journal of the [A-Za-z]+(?: [A-Za-z]+)?|government notices|state bulletin)\b|政府公报|公报|政报",
    "issue": r"\bvol(?:ume)?\.?\s*\d+[, ]+(?:no\.?|issue)\s*\d+|\b\d+\(\d+\)\s*[:,]\s*\d+[–-]\d+",
    "issue_masthead": r"\b(?:vol(?:ume)?\.?\s*\d+[^\n]{0,40}?(?:no\.?|issue)\s*\d+|(?:no\.?|issue)\s*\d+[^\n]{0,40}?\bvol(?:ume)?\.?\s*\d+)\b",
    "article_number": r"\barticle (?:number|no\.?)[: ]+e?\d+",
    "CIP": r"CIP数据核字[（(]\d{4}[）)]|图书在版编目|圖書在版編目|catalog[ui]*ng.in.publication",
    "edition": r"published in print edition|first published|\d+(?:st|nd|rd|th) edition|\d+e édition|\d+\. auflage|\d+[- ]е издание|第\s*[一二三四五六七八九十\d]+版|初版発行",
    "publisher": r"^(?:publisher[ :：]+(?=\S)|published by\b|éditeur\b|verlag\b|издательство|typis\b|excudebat\b|出版发行|出版發行|発行所|発行者)",
    "roman_year": r"^(?:anno(?: domini)?\s+)?M(?:D|C)[MDCLXVI]{2,12}\.?[ \t]*$",
    "copyright": r"(?:©|copyright)[ \t]*(?:©[ \t]*)?(?:18|19|20)\d{2}",
    "abstract": r"^(?:abstract|résumé|zusammenfassung|аннотация|摘要|要旨)\b",
    "chapter": r"^(?:chapter|chapitre|kapitel|глава|caput)\s+[\divxlc]+\b|^第[一二三四五六七八九十\d]+章",
    "chapter_title": r"^\s*(?:chapter|chapitre|kapitel|глава|caput)\s*$",
    "conference_contribution": r"^(?:conference paper|paper presented at|proceedings paper)\b",
    "conference_event": r"\b(?:international|annual|world) (?:conference|symposium|congress)\b|\bproceedings of the\b",
    "degree": r"submitted .*?for the degree|thèse de doctorat|dissertatio inauguralis|博士学位论文|修士論文|dissertation zur|автореферат диссертации",
    "citation": r"^(?:how to cite|recommended citation|to correctly reference|pour citer|zitiervorschlag|для цитирования|引用方法|推荐引用格式)",
}
_PATTERNS = {k: re.compile(v, re.I | re.M) for k, v in _PATTERNS.items()}
_REFERENCE = re.compile(r"^\s*(?:[\d.]+\s*)?(?:references|bibliography|works cited|bibliographie|literaturverzeichnis|литература|参考文献|參考文獻|bibliographia)\s*[:：]?\s*$", re.I | re.M)
_ENTRY = re.compile(r"\((?:19|20)\d{2}[a-z]?(?:,\s*\w+)?\)[.,]|^\s*\[\d+\]\s+|\bpp\.\s*\d+[–-]\d+", re.M)
_IDS = {"ISBN", "DOI", "ISSN", "PMID", "PMCID", "arXiv", "OCLC", "LCCN"}
_OWNERSHIP_RE = re.compile(r"\b(?:not to be taken|property of|reference book|library use only)\b", re.I)
_REPOSITORY_RE = re.compile(
    r"^\s*(?:institutional repository|digital repository|research repository|open access repository|"
    r"author(?:'s|’s)? accepted manuscript|accepted manuscript)\b|"
    r"\b(?:this is the author(?:'s|’s)? (?:accepted )?(?:version|manuscript)|"
    r"preprint (?:draft|version|manuscript)|postprint (?:draft|version|manuscript)|"
    r"deposited in [^\n]{0,60}repository|download(?:ed)? from [^\n]{0,80}repository|"
    r"citation for (?:this|the) published version|repository (?:cover|banner)|e-?prints?\.\w+)\b",
    re.I | re.M,
)
_ABSTRACT_HEADING_RE = re.compile(
    r"^\s*(?:abstract|résumé|zusammenfassung|аннотация|摘要|要旨)\b", re.I | re.M)
_ARTICLE_LABEL_RE = re.compile(
    r"^\s*(?:original article|research article|review article|article scientifique|"
    r"originalarbeit|научная статья|原著論文|研究论文|technical article)\b", re.I | re.M)
_ARTICLE_IDENT_RE = re.compile(
    r"\b10\.\d{4,9}/|\bISSN\b|\bvol(?:ume)?\.?\s*\d+\b|\barticle (?:number|no\.?)\b", re.I)
_ARTICLE_MASTHEAD_RE = re.compile(
    r"\bISSN\b|\bvol(?:ume)?\.?\s*\d+[^\n]{0,30}?(?:no\.?|issue)\s*\d+", re.I)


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


def reference_page(text):
    """Detect reference lists, including continuation pages without a heading."""
    numbered = re.findall(r"^[ \t]*(?:\[\d{1,4}\][ \t]*|\d{1,4}[.)]?[ \t]+)[A-Z][^\n]+", text, re.M)
    years = re.findall(r"\b(?:18|19|20)\d{2}\b", text)
    return bool((_REFERENCE.search(text) and len(_ENTRY.findall(text)) >= 2)
                or len(numbered) >= 5 and len(years) >= 4)


def ownership_label(text):
    """A library ownership stamp or label is not a title page."""
    return bool(len(str(text).split()) <= 32
                and re.search(r"\blibrary\b", str(text), re.I)
                and _OWNERSHIP_RE.search(str(text)))


def repository_banner(text):
    """Return the matched repository-wrapper phrase, or None."""
    match = _REPOSITORY_RE.search(str(text))
    return match.group().strip() if match else None


def detect_file_scope(blocks, total_pages=None, *, explicit_pages=False):
    """Classify the file scope before type scoring.

    Explicit page selections win. Otherwise inspect the opening pages for a
    repository wrapper, page-number restarts, and multiple article openings.
    The result records the evidence so routing decisions stay auditable.
    """
    if explicit_pages:
        return {"scope": "excerpt", "reason": "explicit_pages",
                "length_prior_zero": True, "uncertain_pagination": False,
                "issue_like": False, "bundle_kind": None,
                "repository_pages": [], "signals": {"explicit_pages": True}}
    pages = defaultdict(list)
    for block in blocks or []:
        if isinstance(block, dict):
            index = block.get("physical_page_index")
            text = block.get("text")
            if isinstance(index, int) and isinstance(text, str) and text.strip():
                pages[index + 1].append(block)
    texts = {page: "\n".join(b["text"] for b in items) for page, items in pages.items()}
    repository_pages, repository_quotes = [], []
    for page in sorted(texts)[:2]:
        quote = repository_banner(texts[page])
        if quote:
            repository_pages.append(page)
            repository_quotes.append({"page": page, "quote": quote})
    opening_pages = []
    for page, text in sorted(texts.items()):
        if page <= 1:
            continue
        if ((_ABSTRACT_HEADING_RE.search(text) and _ARTICLE_IDENT_RE.search(text))
                or (_ARTICLE_LABEL_RE.search(text) and (
                    _ABSTRACT_HEADING_RE.search(text) or _ARTICLE_IDENT_RE.search(text)))):
            opening_pages.append(page)
    masthead_pages = [page for page, text in texts.items() if _ARTICLE_MASTHEAD_RE.search(text)]
    imprint_pages = [page for page, text in texts.items()
                     if re.search(r"\bISBN(?:-1[03])?\b|CIP数据核字|图书在版编目|圖書在版編目", text, re.I)]
    gazette_pages = [page for page, text in texts.items() if _PATTERNS["gazette"].search(text)]
    # Printed folio continuity is only trusted on consecutive physical pages.
    numeric = []
    for page in sorted(pages):
        labels = [str(b.get("printed_page_label")).strip() for b in pages[page]
                  if b.get("printed_page_label") is not None]
        label = next((int(value) for value in labels if value.isdigit()), None)
        if label is not None:
            numeric.append((page, label))
    back_jumps = sum(1 for (p1, l1), (p2, l2) in zip(numeric, numeric[1:], strict=False)
                     if p2 == p1 + 1 and l2 < l1)
    nonmonotonic = sum(1 for (p1, l1), (p2, l2) in zip(numeric, numeric[1:], strict=False)
                       if p2 == p1 + 1 and (l2 < l1 or l2 - l1 > 5))
    uncertain = bool(len(numeric) >= 5 and nonmonotonic >= max(2, len(numeric) // 2))
    issue_like = bool(len(opening_pages) >= 2 and (
        gazette_pages or len(set(masthead_pages)) >= 2 or not imprint_pages))
    multiple_works = bool(len(opening_pages) >= 2 and (
        not imprint_pages or back_jumps >= 1 or len(opening_pages) >= 3))
    signals = {
        "repository_pages": repository_pages,
        "repository_quotes": repository_quotes,
        "article_opening_pages": opening_pages,
        "masthead_pages": masthead_pages,
        "imprint_pages": imprint_pages,
        "gazette_pages": gazette_pages,
        "numeric_labels": len(numeric),
        "page_number_restarts": back_jumps,
        "uncertain_pagination": uncertain,
    }
    if repository_pages:
        return {"scope": "repository", "reason": "repository_wrapper",
                "length_prior_zero": bool(uncertain), "uncertain_pagination": uncertain,
                "issue_like": issue_like, "bundle_kind": None,
                "repository_pages": repository_pages, "signals": signals}
    if multiple_works:
        return {"scope": "bundle", "reason": "multiple_article_openings",
                "length_prior_zero": True, "uncertain_pagination": uncertain,
                "issue_like": issue_like, "bundle_kind": "issue" if issue_like else "bundle",
                "repository_pages": [], "signals": signals}
    return {"scope": "whole", "reason": "single_work",
            "length_prior_zero": uncertain, "uncertain_pagination": uncertain,
            "issue_like": issue_like, "bundle_kind": None,
            "repository_pages": [], "signals": signals}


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


def page_length_adjustments(page_count, *, scoped=False):
    """A bounded length adjustment for a whole PDF near the 50-page midpoint."""
    from math import log2

    length = 0 if scoped or not page_count else max(-10, min(10, 6 * log2(page_count / 50)))
    return {"book": length, "thesis": length / 2, "paper": -length,
            "chapter": -length, "report": 0, "standard": 0, "issue": 0}


def hard_length_exclusions(page_count, *, scoped=False):
    """Benchmark-only 50-page partition for books/theses versus contributions."""
    if scoped or not page_count:
        return set()
    return {"book", "thesis"} if page_count < 50 else {"paper", "chapter"}


def weighted_type(blocks, page_count, *, modern=False, scoped=False, scope_info=None,
                  length_policy="soft"):
    """Aggregate distinct features once per document with verbatim evidence."""
    grouped = defaultdict(list)
    for b in blocks:
        if isinstance(b, dict) and isinstance(b.get("physical_page_index"), int) and isinstance(b.get("text"), str):
            grouped[b["physical_page_index"] + 1].append(b)
    evidence = {}
    ignored = set()
    combo_pages = defaultdict(set)
    if modern:
        weights = {
            "book": {"ISBN": 30, "CIP": 30, "publisher": 15, "edition": 20, "LCCN": 10, "roman_year": 10},
            "paper": {"DOI": 25, "ISSN": 15, "issue": 20, "abstract": 15, "PMID": 25, "PMCID": 20, "article_number": 15},
            "chapter": {"numbered_contribution": 60, "chapter": 25, "chapter_title": 40,
                        "ISBN": 15, "DOI": 20, "citation": 15, "abstract": 10},
            "thesis": {"degree": 50, "abstract": 10},
            "report": {"report": 35, "report_heading": 25, "report_number": 35,
                       "issuing_body": 20, "dated_version": 15},
            "paper-conference": {"conference_contribution": 40, "conference_event": 25,
                                 "DOI": 20, "abstract": 15},
            "standard": {"standard": 50, "standard_body": 35, "issuing_body": 15, "dated_version": 15},
            "issue": {"gazette": 35, "issue_masthead": 35, "multiple_headings": 20, "dated_version": 15},
        }
    else:
        weights = {
            "book": {"ISBN": 30, "CIP": 30, "publisher": 15, "edition": 20, "LCCN": 10, "roman_year": 10},
            "paper": {"DOI": 25, "ISSN": 15, "issue": 20, "abstract": 15, "PMID": 25, "PMCID": 20, "article_number": 15},
            "chapter": {"numbered_contribution": 60, "chapter": 25, "chapter_title": 40,
                        "ISBN": 15, "DOI": 20, "citation": 15, "abstract": 10},
            "thesis": {"degree": 50, "abstract": 10},
            "report": {"report": 50},
        }
    modern_front_only = {
        "conference_contribution", "conference_event",
        "report", "report_heading", "report_number", "standard", "standard_body",
        "issuing_body", "dated_version", "gazette", "issue_masthead", "multiple_headings",
    }
    for page, group in grouped.items():
        page_text = "\n".join(b["text"] for b in group)
        info = analyze(page_text)
        if info["excluded"] or modern and reference_page(page_text):
            ignored.update(b.get("id") for b in group if b.get("id"))
            continue
        zone = page_zone(page, page_count)
        bonus = zone_bonus(page, page_count)
        page_signals = set(info["signals"])
        if modern and not scoped and page > 12:
            page_signals -= weights["paper"].keys()
            page_signals -= modern_front_only
        if page > 6:
            page_signals -= {"chapter", "abstract", "degree", "issue"}
        if zone != "body":
            for kind, signals in weights.items():
                if len(page_signals & signals.keys()) >= 2:
                    combo_pages[kind].add(page)
        for key, quote in info["signals"].items():
            if key not in page_signals:
                continue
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
    if (modern or page_count <= 35) and "ISBN" in evidence:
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
    if modern and scope_info and scope_info.get("issue_like"):
        opening = (scope_info.get("signals") or {}).get("article_opening_pages") or []
        if len(opening) >= 2:
            page = next((p for p in opening if grouped.get(p)), None)
            if page is not None:
                owner = next((b for b in grouped[page] if b.get("text", "").strip()), None)
                if owner:
                    evidence["multiple_headings"] = dict(
                        signal="multiple_headings", quote=owner["text"].strip()[:200],
                        block_id=owner.get("id", ""), page=page,
                        zone=page_zone(page, page_count), zone_bonus=0)
    scores = {}
    for kind, signals in weights.items():
        base = sum(v for k, v in signals.items() if k in evidence)
        bonus = min(TYPE_ZONE_CAP, sum(
            type_zone_bonus(k, evidence[k].get("zone", "body"))
            for k in signals if k in evidence))
        if combo_pages.get(kind):
            bonus += TYPE_COMBO_BONUS
        scores[kind] = base + bonus
    if (not {"chapter", "numbered_contribution", "chapter_title"} & evidence.keys()
            or (not modern and page_count > 35)):
        scores["chapter"] = 0
    if modern:
        if not {"conference_contribution", "conference_event"} & evidence.keys() or not (
                {"conference_contribution", "DOI", "abstract"} & evidence.keys()):
            scores["paper-conference"] = 0
        if "standard" not in evidence:
            scores["standard"] = 0
        if not {"report", "report_heading", "report_number"} & evidence.keys():
            scores["report"] = 0
        if not ({"gazette", "issue_masthead"} & evidence.keys()
                or "multiple_headings" in evidence):
            scores["issue"] = 0
        if length_policy == "soft":
            adjustments = page_length_adjustments(page_count, scoped=scoped)
            for kind, signals in weights.items():
                if scores[kind] > 0 and evidence.keys() & signals.keys():
                    scores[kind] += adjustments.get(kind, 0)
        elif length_policy == "hard50":
            for kind in hard_length_exclusions(page_count, scoped=scoped):
                scores[kind] = 0
    elif page_count > 100:
        scores["book"] += 5
    winner, second = sorted(scores, key=scores.get, reverse=True)[:2]
    proof = [evidence[k] for k in weights[winner] if k in evidence]
    return scores, winner, scores[winner] - scores[second], proof, ignored
