"""Pattern-based and DSPy metadata extraction from document source text."""

import json
import logging
import re
from typing import Any

import dspy

from ...llm import get_llm_model
from ..models import IngestionConfig
from .common import PAGE_NUMBER_PATTERNS as _PAGE_NUM_PATTERNS
from .confidence import (
    CONFIDENCE_WEAK_SEED,
    build_review_queue,
    confidence_for_evidence,
    review_threshold,
    seed_confidence,
)
from .doc_type_judge import judge_document_type
from .zones import (
    evidence_zone,
    has_zone_candidate,
    is_degenerate_zone,
    label_zones,
    rank_zones,
)

logger = logging.getLogger(__name__)


def select_source_evidence(
    source_text: str,
    budget: int = 8000,
    region_hints: list[str] | None = None,
) -> str:
    """Select front matter plus later identity-bearing regions within a budget."""
    if len(source_text) <= budget:
        return source_text
    chunks = [source_text[: min(4000, budget)]]
    remaining = budget - len(chunks[0])
    markers = ("isbn", "copyright", "published", "university press", "doi", "cite this", *(region_hints or []))
    lowered = source_text.casefold()
    for marker in markers:
        start = lowered.find(marker.casefold())
        if start < 0:
            continue
        excerpt = source_text[max(0, start - 500): start + 1500]
        if excerpt not in chunks and remaining > 0:
            excerpt = excerpt[:remaining]
            chunks.append(excerpt)
            remaining -= len(excerpt)
    return "\n\n[additional source evidence]\n\n".join(chunks)


def build_source_blocks(page_paragraphs: list[Any]) -> list[dict[str, Any]]:
    """Create physical-page blocks; printed page labels never replace coordinates."""
    blocks: list[dict[str, Any]] = []
    for physical_page_index, paragraphs in enumerate(page_paragraphs):
        page_index = physical_page_index + 1
        if isinstance(paragraphs, tuple) and len(paragraphs) == 2:
            page_index, paragraphs = paragraphs
        values = paragraphs.get("paragraphs", []) if isinstance(paragraphs, dict) else paragraphs
        for paragraph_index, paragraph in enumerate(values or [], start=1):
            text = paragraph.get("text", "") if isinstance(paragraph, dict) else str(paragraph)
            if not text.strip():
                continue
            blocks.append({
                "id": f"p{physical_page_index + 1}_b{paragraph_index}",
                "physical_page_index": physical_page_index,
                "printed_page_label": str(page_index),
                "text": text.strip(),
                "page": page_index,
                "role": "heading" if isinstance(paragraph, dict) and paragraph.get("type") == "heading" else "body",
            })
    return blocks


def gather_evidence_candidates(source_blocks: list[dict[str, Any]], query: str = "") -> list[dict[str, Any]]:
    """Gather source blocks and rank them lexically; no extra model call required."""
    terms = {term.casefold() for term in re.findall(r"[\w\u3400-\u9fff]+", query) if len(term) > 2}
    anchors = {block.get("physical_page_index") for block in source_blocks
               if isinstance(block.get("physical_page_index"), int) and any(
                   marker in block.get("text", "").casefold() for marker in
                   ("isbn", "copyright", "published by", "出版社", "版权", "imprint", "出版发行"))}
    candidates = []
    for position, block in enumerate(source_blocks):
        text = block.get("text", "")
        lowered = text.casefold()
        score = sum(lowered.count(term) for term in terms)
        if isinstance(block.get("physical_page_index"), int) and block["physical_page_index"] < 4:
            score += 8
        page = block.get("physical_page_index")
        if isinstance(page, int):
            score += 6 if page in anchors else 3 if page - 1 in anchors or page + 1 in anchors else 0
        if any(marker in lowered for marker in ("bibliography", "references", "参考文献", "书目")):
            score -= 20
        if any(marker in lowered for marker in ("title", "copyright", "isbn", "doi", "版权", "出版")):
            score += 1
        candidates.append({**block, "score": score, "_source_order": position})
    return sorted(candidates, key=lambda item: (-item["score"], item.get("physical_page_index", 0), item["_source_order"]))


def select_candidate_regions(pageindex_result: dict[str, Any] | None, max_regions: int = 12) -> list[dict[str, Any]]:
    """Flatten PageIndex ranges into retrieval hints without treating summaries as evidence."""
    if not pageindex_result:
        return []
    regions: list[dict[str, Any]] = []

    def visit(nodes: Any) -> None:
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            heading = node.get("heading") or node.get("title") or ""
            start = node.get("start_page") or node.get("start_index")
            end = node.get("end_page") or node.get("end_index")
            lowered = str(heading).casefold()
            role = "section"
            if any(term in lowered for term in ("bibliograph", "reference", "参考文献", "书目")):
                role = "bibliography"
            elif any(term in lowered for term in ("copyright", "imprint", "colophon", "版权", "出版")):
                role = "imprint"
            elif any(term in lowered for term in ("introduction", "title", "前言", "序")):
                role = "front_matter"
            if start is not None or end is not None or role in {"imprint", "front_matter"}:
                regions.append({"heading": heading, "start_page": start, "end_page": end, "role": role})
            visit(node.get("children") or node.get("nodes"))

    visit(pageindex_result.get("level_1") or pageindex_result.get("structure"))
    return sorted(regions, key=lambda r: r["role"] not in {"imprint", "front_matter"})[:max_regions]


# ---------------------------------------------------------------------------
# CJK detection
# ---------------------------------------------------------------------------

_CJK_RANGES = (
    ("\u4e00", "\u9fff"),   # CJK Unified Ideographs
    ("\u3400", "\u4dbf"),   # Extension A
    ("\uf900", "\ufaff"),   # Compatibility
    ("\u3000", "\u303f"),   # Punctuation
)


def _has_cjk(text: str) -> bool:
    """Return True if *text* contains any CJK character."""
    for ch in text:
        for lo, hi in _CJK_RANGES:
            if lo <= ch <= hi:
                return True
    return False


def _is_cjk_dominant(text: str) -> bool:
    """Return True if CJK characters make up a significant fraction."""
    if not text:
        return False
    cjk_count = sum(
        1 for ch in text
        for lo, hi in _CJK_RANGES
        if lo <= ch <= hi
    )
    return cjk_count / max(len(text), 1) > 0.15


_KANA_RANGES = (("\u3040", "\u30ff"),)
_HANGUL_RANGES = (("\uac00", "\ud7af"), ("\u1100", "\u11ff"), ("\u3130", "\u318f"))


def _script_profile(text: str) -> str:
    """Coarse script of the page text: japanese, korean, chinese, or latin.

    Used only to decide whether an end-of-book colophon pass is warranted:
    Japanese 奥付, Korean 간기/판권 and Chinese 牌記/版權頁 carry the imprint
    that front matter often lacks.
    """
    if not text:
        return "latin"
    sample = text[:20000]
    letters = sum(1 for ch in sample if ch.isalpha()) or 1
    kana = sum(1 for ch in sample if any(lo <= ch <= hi for lo, hi in _KANA_RANGES))
    hangul = sum(1 for ch in sample if any(lo <= ch <= hi for lo, hi in _HANGUL_RANGES))
    han = sum(1 for ch in sample if "\u4e00" <= ch <= "\u9fff")
    if kana / letters > 0.02:
        return "japanese"
    if hangul / letters > 0.05:
        return "korean"
    if han / max(len(sample), 1) > 0.15:
        return "chinese"
    return "latin"


# ---------------------------------------------------------------------------
# DSPy Signatures
# ---------------------------------------------------------------------------

class LocateBibliographicPages(dspy.Signature):
    """Jointly identify the supplied document's type and ALL bibliographic pages.
    Read the original multilingual page blocks. Page numbers are physical
    PDF positions, not printed folios. Classify the supplied work, not works cited
    or reviewed. A whole edited volume is book; a separately supplied contribution
    is chapter. A journal book review is article-journal, not the reviewed book.
    ISBN alone does not distinguish a chapter from its book. Length is not proof.

    Select every relevant bibliographic page, not only one page. For books consider:
    front cover (封面; title/author/publisher may also appear here), full title page
    (title/subtitle/author/editor/translator/publisher/place/edition), copyright or
    imprint or 版权页 or CIP page on the title verso, colophon (刊記/刊記/奥付/牌記/牌记/
    판권/간기), contents (目錄/目次), preface/postface signature or date, and
    explicit how-to-cite pages. A front cover can support title/author/publisher
    when a full title page is absent, but a full title page and imprint page take
    precedence when present. For a thesis or dissertation select at most TWO
    primary bibliographic pages: the title page (title/author/degree/department/
    institution/date) plus the approval/signature/committee page (答辩/委员会/
    supervisor/advisor/chair) or the copyright page (©/year/rights) when an
    approval page is absent; abstract/contents are supporting context only.
    For articles select the article header/footer.
    Exclude references, bibliographies and adverts.
    Return type book, chapter, article-journal, entry-encyclopedia, thesis,
    or unknown. Standalone monographs, reports and manuscripts are book.
    For each selected page return page (1-based), role, block_id and an exact
    quote establishing its role. Give type_evidence as block_id/quote spans.
    If evidence is insufficient return unknown; never guess from a filename.
    """
    page_blocks: list[dict[str, Any]] = dspy.InputField()
    type_hint: str = dspy.InputField(desc="Weak heuristic hint; not evidence.")
    type_override: str = dspy.InputField(desc="Explicit user choice, if supplied. Use it when compatible with evidence; otherwise return unknown.")
    document_type: str = dspy.OutputField()
    type_evidence: list[dict[str, str]] = dspy.OutputField()
    selected_pages: list[dict[str, Any]] = dspy.OutputField()


class LocateModernBibliographicPages(dspy.Signature):
    """Resolve the citation target jointly from competing type and page hypotheses.
    Read the original multilingual page blocks. Page numbers are physical PDF
    positions. Classify the supplied work, not works cited or reviewed.
    A whole edited volume is book; a separately supplied contribution is chapter.
    A journal book review is article-journal. An individual conference contribution
    is paper-conference. A complete proceedings volume is book. A report is report; a standard is
    report with its standard number and issuing body; a whole issue or gazette is
    document with masthead, date and contents. Length is a soft prior only.

    The hypotheses input carries Python scores and candidate pages. Treat them as
    hypotheses, not answers. Compare the page previews and nearby evidence. If
    the leading hypotheses disagree, identify the citation target and quote exact
    supporting spans. Exclude references, bibliographies, adverts, library labels
    and repository banners from host evidence unless corroborated. For a thesis
    select at most TWO primary pages: title page plus approval/signature or
    copyright. For articles select the article header/footer. For a book select
    title page, imprint/copyright and optional distinct cover/colophon. For a
    report or standard select the title/masthead and imprint; for an issue or
    gazette select the masthead, date and contents. For each selected page return
    page (1-based), role, block_id and an exact quote establishing its role.
    Give type_evidence as block_id/quote spans. Return unknown if evidence is
    insufficient. Set uncertain true when competing targets cannot be resolved
    from the supplied pages.
    """
    page_blocks: list[dict[str, Any]] = dspy.InputField()
    type_hint: str = dspy.InputField(desc="Weak heuristic hint; not evidence.")
    type_override: str = dspy.InputField(desc="Explicit user choice, if supplied. Use it when compatible with evidence; otherwise return unknown.")
    hypotheses: list[dict[str, Any]] = dspy.InputField(
        desc="Competing document types, heuristic scores, candidate pages and evidence.")
    scope: dict[str, Any] = dspy.InputField(
        desc="Detected file scope, page-number continuity and multiple-opening signals.")
    reread: bool = dspy.InputField(desc="True only for the single targeted reread.")
    document_type: str = dspy.OutputField()
    type_evidence: list[dict[str, str]] = dspy.OutputField()
    selected_pages: list[dict[str, Any]] = dspy.OutputField()
    uncertain: bool = dspy.OutputField()
    decision_reason: str = dspy.OutputField()


def _pages_from_blocks(blocks):
    """Group blocks into frontmatter-style page dicts {"page": 1-based, "text"}."""
    pages: list[dict[str, Any]] = []
    by_index: dict[int, list[str]] = {}
    for block in blocks:
        index = block.get("physical_page_index")
        if isinstance(index, int):
            by_index.setdefault(index, []).append(block.get("text", ""))
    for index in sorted(by_index):
        pages.append({"page": index + 1, "text": "\n".join(by_index[index])})
    return pages


def _deterministic_scan(blocks):
    """Marker-scan all pages; (annotations, ranked shortlist pages). Never raises."""
    try:
        from .frontmatter import scan_pages
        annotations = scan_pages(_pages_from_blocks(blocks))
        positive = [a for a in annotations if a["score"] > 0]
        if not positive:
            return [], []
        top = positive[:8]
        ranked = {a["page"] for a in top}
        for a in positive[:1]:  # best page's two neighbors
            ranked |= {a["page"] - 1, a["page"] + 1}
        return annotations, sorted(p for p in ranked if p >= 1)
    except Exception:
        logger.warning("Deterministic front-matter scan failed", exc_info=True)
        return [], []


def _page_window_blocks(blocks, config, total_pages):
    """Every block inside the configured page window.

    The locator answers the document type only; extraction always reads the
    whole configured window so a page it did not select cannot lose a field.
    """
    from ...utils import parse_page_range

    window = {page for page in parse_page_range(config.page_range, total_pages)
              if 1 <= page <= total_pages}
    return [block for block in blocks
            if isinstance(block.get("physical_page_index"), int)
            and block["physical_page_index"] + 1 in window]


def _unique_role_page(rankings, role, threshold):
    """Return the unique best page for *role*, or a causal fallback reason."""
    ranked = rankings.get(role) or []
    if not ranked or ranked[0]["score"] < threshold:
        return None, f"weak_{role}_evidence"
    best, *others = ranked
    if others and best["score"] - others[0]["score"] < 2:
        return None, f"competing_{role}_pages"
    return best["page"], None


def _python_locator_pages(rankings, judgement, *, modern=False):
    """Return high-confidence role/page pairs, or an explicit fallback reason.

    Books select the required title page and imprint/copyright page, then add a
    distinct cover and/or colophon when their evidence is strong. Theses select
    the title page plus at most one secondary page (approval preferred, then
    copyright/imprint), matching the two-page thesis budget.
    """
    confidence = judgement.get("confidence", 0)
    doc_kind = judgement.get("type")
    if confidence < 0.9:
        return {}, "uncertain_document_type"
    allowed = {"book", "paper", "thesis"} | ({"chapter", "report", "standard", "issue", "paper-conference"} if modern else set())
    if doc_kind not in allowed:
        return {}, "document_type_requires_review"
    thresholds = {"title_page": 9, "imprint": 6, "article_header": 7}
    selected = {}
    if doc_kind == "paper":
        page, reason = _unique_role_page(rankings, "article_header", thresholds["article_header"])
        if page is None:
            return {}, reason
        selected = {"article_header": page}
        if modern:
            title_page, _ = _unique_role_page(rankings, "title_page", 7)
            if title_page is not None and title_page != page:
                selected["title_page"] = title_page
        if len(selected) > 1:
            return dict(sorted(selected.items(), key=lambda item: item[1])), None
        return selected, None
    if doc_kind == "paper-conference":
        for role, threshold in (("article_header", 7), ("chapter_opening", 8), ("title_page", 9)):
            page, reason = _unique_role_page(rankings, role, threshold)
            if page is not None:
                return {role: page}, None
            if reason and reason.startswith("competing_"):
                return {}, reason
        return {}, "weak_conference_opening_evidence"
    if doc_kind == "chapter":
        page, reason = _unique_role_page(rankings, "chapter_opening", 8)
        if page is None:
            return {}, reason
        selected["chapter_opening"] = page
        imprint, _ = _unique_role_page(rankings, "imprint", thresholds["imprint"])
        if imprint is not None and imprint != page:
            selected["imprint"] = imprint
        return dict(sorted(selected.items(), key=lambda item: item[1])), None
    if doc_kind in {"report", "standard"}:
        page, reason = _unique_role_page(rankings, "title_page", thresholds["title_page"])
        if page is None:
            cover_page, _ = _unique_role_page(rankings, "cover", 12)
            if cover_page is None:
                return {}, reason
            selected["cover"] = cover_page
            page = cover_page
        else:
            selected["title_page"] = page
        imprint, _ = _unique_role_page(rankings, "imprint", thresholds["imprint"])
        if imprint is not None and imprint != page:
            selected["imprint"] = imprint
        colophon, _ = _unique_role_page(rankings, "colophon", 10)
        if colophon is not None and colophon not in selected.values():
            selected["colophon"] = colophon
        return dict(sorted(selected.items(), key=lambda item: item[1])), None
    if doc_kind == "issue":
        page, reason = _unique_role_page(rankings, "title_page", thresholds["title_page"])
        if page is None:
            page, _ = _unique_role_page(rankings, "cover", 12)
            if page is None:
                return {}, reason
            selected["cover"] = page
        else:
            selected["title_page"] = page
        imprint, _ = _unique_role_page(rankings, "imprint", thresholds["imprint"])
        if imprint is not None and imprint != page:
            selected["imprint"] = imprint
        contents, _ = _unique_role_page(rankings, "contents", 10)
        if contents is not None and contents not in selected.values():
            selected["contents"] = contents
        return dict(sorted(selected.items(), key=lambda item: item[1])), None
    page, reason = _unique_role_page(rankings, "title_page", thresholds["title_page"])
    if page is None and doc_kind == "thesis":
        page, alt_reason = _unique_role_page(rankings, "thesis_title", 10)
        if page is None:
            return {}, reason
    if page is None and doc_kind == "book":
        # A strong front cover can act as the title-page substitute when the
        # title leaf is missing; its title/author/publisher may be all we have.
        cover_page, _ = _unique_role_page(rankings, "cover", 12)
        if cover_page is None:
            return {}, reason
        selected["cover"] = cover_page
        imprint, imprint_reason = _unique_role_page(rankings, "imprint", thresholds["imprint"])
        if imprint is not None and imprint != cover_page:
            selected["imprint"] = imprint
        for role, threshold in (("colophon", 10),):
            candidate, _ = _unique_role_page(rankings, role, threshold)
            if candidate is not None and candidate not in selected.values():
                selected[role] = candidate
        return dict(sorted(selected.items(), key=lambda item: item[1])), None
    if page is None:
        return {}, reason
    selected["title_page"] = page
    if doc_kind == "thesis":
        # Cap at two primary pages: title page + best approval/copyright page.
        for role, threshold in (
            ("thesis_approval", 10),
            ("thesis_copyright", 10),
            ("imprint", thresholds["imprint"]),
        ):
            candidate, candidate_reason = _unique_role_page(rankings, role, threshold)
            if candidate is None:
                if candidate_reason and candidate_reason.startswith("competing_"):
                    return {}, candidate_reason
                continue
            if candidate != page:
                selected[role] = candidate
                break
        return selected, None
    # Book: required title page + imprint, with optional distinct cover/colophon.
    imprint, reason = _unique_role_page(rankings, "imprint", thresholds["imprint"])
    if imprint is None:
        return {}, reason
    selected["imprint"] = imprint
    for role, threshold in (("cover", 10), ("colophon", 10)):
        candidate, candidate_reason = _unique_role_page(rankings, role, threshold)
        if candidate is None or candidate in selected.values():
            continue
        selected[role] = candidate
    return dict(sorted(selected.items(), key=lambda item: item[1])), None


def _normalise_selected_pages(items, document_type):
    """Deduplicate page roles while keeping source order and thesis page budget."""
    from .frontmatter import selected_page_role_priority

    def role_rank(item):
        return selected_page_role_priority(str(item.get("role") or ""))

    deduped = {}
    for item in items:
        page = item.get("page")
        if page not in deduped or role_rank(item) < role_rank(deduped[page]):
            deduped[page] = item
    ordered = sorted(deduped.values(), key=lambda item: item.get("page") or 0)
    if document_type != "thesis":
        return ordered
    # Thesis: at most two primary pages — title page plus approval/copyright.
    title_like = [item for item in ordered if role_rank(item) <= 1]
    secondary = [
        item for item in ordered
        if role_rank(item) in (2, 3)
    ]
    # Prefer an approval/signature page over a copyright page regardless of
    # physical page order (approval usually carries degree/committee metadata).
    secondary.sort(key=lambda item: (role_rank(item), item.get("page") or 0))
    chosen = []
    if title_like:
        chosen.append(title_like[0])
        for item in secondary:
            if item.get("page") != chosen[0].get("page"):
                chosen.append(item)
                break
    else:
        chosen = ordered[:2]
    return sorted(chosen, key=lambda item: item.get("page") or 0)

def _filter_modern_rankings(rankings, blocks, scope_info):
    """Remove reference/ownership/repository pages from misleading page roles."""
    from .identifiers import analyze, ownership_label, reference_page, repository_banner

    excluded_all = set()
    bad_title = set()
    for page in _pages_from_blocks(blocks):
        text = page["text"]
        page_no = page["page"]
        if reference_page(text):
            excluded_all.add(page_no)
            continue
        if ownership_label(text):
            bad_title.add(page_no)
            continue
        if repository_banner(text):
            signals = analyze(text)["signals"]
            if not ({"ISBN", "CIP", "publisher"} & signals.keys()):
                page_items = [b for b in blocks
                              if isinstance(b, dict) and b.get("physical_page_index") == page_no - 1
                              and isinstance(b.get("text"), str)]
                sizes = sorted(float(b.get("max_font_size") or 0) for b in page_items)
                median_size = sizes[len(sizes) // 2] if sizes else 0.0
                prominent = bool(median_size and any(
                    float(b.get("max_font_size") or 0) >= 1.4 * median_size
                    and 2 <= len(b["text"].split()) <= 30 for b in page_items))
                if not prominent:
                    bad_title.add(page_no)
    filtered = {}
    for role, rows in rankings.items():
        kept = []
        for row in rows:
            page = row.get("page")
            if page in excluded_all:
                continue
            if page in bad_title and role in {"title_page", "cover", "article_header", "chapter_opening"}:
                continue
            kept.append(row)
        filtered[role] = kept
    return filtered


def _modern_hypotheses(judgement, rankings):
    """Turn deterministic scores and page rankings into explicit locator hypotheses."""
    role_map = {
        "book": ("title_page", "imprint"),
        "paper": ("article_header",),
        "paper-conference": ("article_header", "chapter_opening", "title_page"),
        "chapter": ("chapter_opening", "imprint"),
        "thesis": ("title_page", "thesis_approval", "thesis_copyright", "imprint"),
        "report": ("title_page", "cover", "imprint"),
        "standard": ("title_page", "cover", "imprint"),
        "issue": ("cover", "title_page", "imprint", "contents"),
    }
    csl_map = {"paper": "article-journal", "standard": "report", "issue": "document"}
    scores = judgement.get("type_scores") or {}
    ordered = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    if not ordered and judgement.get("type"):
        ordered = [(judgement["type"], judgement.get("confidence", 0))]
    hypotheses = []
    for kind, score in ordered[:3]:
        pages = []
        for role in role_map.get(kind, ("title_page", "imprint")):
            pages.extend(row["page"] for row in rankings.get(role, [])[:2])
        hypotheses.append({
            "type": csl_map.get(kind, kind),
            "category": kind,
            "score": score,
            "pages": list(dict.fromkeys(pages)),
        })
    return hypotheses


def locate_bibliographic_pages(blocks, total_pages, config, lm, doc_type):
    """Classify the document type and record which pages the locator chose.

    Hybrid selection expands the opening window with strong ranked evidence.
    The configured ``page_range`` is the base search window, but strongly
    evidenced cover, title-verso, thesis approval/copyright, and colophon pages
    may be added even when they sit outside it; supplied blocks remain the hard
    boundary (for example a scoped ``--pages`` run cannot select unseen pages).
    """
    from ...utils import parse_page_range
    from .frontmatter import rank_bibliographic_roles

    modern = getattr(config, "modern_pdf_routing", False)
    length_policy = getattr(config, "pdf_length_policy", "soft")
    explicit_pages = bool(getattr(config, "pages", None))
    hy = getattr(config, "evidence_window", None) == "hybrid"
    scope_info = None
    scoped = explicit_pages
    if modern:
        from .identifiers import detect_file_scope, ownership_label, reference_page, repository_banner

        scope_info = detect_file_scope(blocks, total_pages, explicit_pages=explicit_pages)
        scoped = bool(scope_info.get("length_prior_zero") or explicit_pages)
    window = set(parse_page_range(config.page_range, total_pages))
    window = {p for p in window if 1 <= p <= total_pages}
    # CJK colophons (奥付/刊記/牌記/판권) sit at the end. Let the locator see the
    # last three pages whenever the window starts at page 1; extraction still
    # only receives pages it selects, or a focused tail pass when fields remain.
    if 1 in window and total_pages >= 4:
        window |= {total_pages - 2, total_pages - 1, total_pages}
    # Phase 1 (plan v2 §3.1): union the window with marker-scan hits so
    # imprints outside the printed-folio window (pages 5-6) are searchable.
    _, scan_ranked = _deterministic_scan(blocks)
    window |= {p for p in scan_ranked if 1 <= p <= total_pages}
    rankings = rank_bibliographic_roles(blocks, total_pages, modern=modern)
    if modern:
        rankings = _filter_modern_rankings(rankings, blocks, scope_info)
    excluded = set()
    if hy:
        from .identifiers import analyze

        for role in ("imprint", "article_header"):
            window.update(row["page"] for row in rankings.get(role, [])[:3] if row["score"] >= 20)
        excluded = {p["page"] for p in _pages_from_blocks(blocks) if analyze(p["text"])["excluded"]}
        window -= excluded
    # Cover/title-verso/thesis/colophon cues can sit just outside the default
    # page_range; bring only strongly evidenced pages into the candidate window.
    for role, threshold in (
        ("cover", 10), ("colophon", 10), ("thesis_title", 10),
        ("thesis_approval", 10), ("thesis_copyright", 10),
    ):
        window.update(row["page"] for row in rankings.get(role, [])[:3] if row["score"] >= threshold)
    if modern:
        for page in _pages_from_blocks(blocks):
            text = page["text"]
            if reference_page(text) or ownership_label(text):
                excluded.add(page["page"])
            elif repository_banner(text) and len(text.split()) <= 32:
                excluded.add(page["page"])
        window -= excluded
    candidates = [b for b in blocks if isinstance(b.get("physical_page_index"), int)
                  and b["physical_page_index"] + 1 in window]
    # Reserve space for every page so a verbose cover cannot crowd out the colophon.
    page_budget = max(1, 18000 // max(len(window), 1))
    previews, remaining = [], {}
    for block in candidates:
        page = block["physical_page_index"] + 1
        available = remaining.setdefault(page, page_budget)
        text = block["text"][:available]
        if text:
            previews.append({**block, "text": text, "page": page})
            remaining[page] -= len(text)
    audit = {"search_pages": sorted(window), "selected_pages": [],
             "document_type": "unknown", "type_evidence": [],
             "status": "needs_review"}
    audit["excluded_reference_pages"] = sorted(excluded)
    if modern and scope_info is not None:
        audit["scope"] = scope_info
        audit["scope_label"] = scope_info["scope"]
    audit["python_page_rankings"] = {role: ranked[:5] for role, ranked in rankings.items()}
    if not previews:
        audit.update(locator_route="no_evidence", locator_calls=0)
        return [], audit
    judgement = None
    if modern or hy:
        judgement = judge_document_type(candidates, page_count=total_pages,
                                        override=config.doc_type_override, modern=modern,
                                        scoped=scoped, scope_info=scope_info,
                                        length_policy=length_policy)
        if modern:
            doc_type = judgement["type"] if judgement["confidence"] >= 0.9 else "unknown"
        audit["type_scores"] = judgement.get("type_scores", {})
    if hy:
        available = {b["page"] for b in previews}
        ranked_in_window = {
            role: [item for item in items if item["page"] in available]
            for role, items in rankings.items()
        }
        if modern and not scoped:
            ranked_in_window["article_header"] = [
                item for item in ranked_in_window.get("article_header", []) if item["page"] <= 12
            ]
        selected, reason = _python_locator_pages(ranked_in_window, judgement, modern=modern)
        if selected:
            pages = set(selected.values())
            type_aliases = {"paper": "article-journal"} if not modern else {
                "paper": "article-journal", "standard": "report", "issue": "document"}
            audit.update(
                locator_route="python", locator_calls=0, status="selected",
                document_type=type_aliases.get(judgement["type"], judgement["type"]),
                type_evidence=judgement["evidence"],
                selected_pages=[
                    {"page": page, "role": role}
                    for role, page in sorted(selected.items(), key=lambda item: item[1])
                ],
            )
            if modern:
                audit["document_category"] = judgement["type"]
                audit["decision_reason"] = "python_scores_and_pages_agree"
            return [b for b in candidates if b["physical_page_index"] + 1 in pages], audit
        audit["fallback_reason"] = reason
    audit.update(locator_route="llm", locator_calls=1)
    if modern:
        audit["reread"] = False
    by_id = {b["id"]: b for b in previews}

    def supported(span):
        if not isinstance(span, dict):
            return False
        block = by_id.get(span.get("block_id"))
        quote = span.get("quote")
        return bool(block and isinstance(quote, str) and quote.strip()
                    and quote in block["text"])

    audit["locator_model"] = config.llm_model
    hypotheses = _modern_hypotheses(
        judgement if judgement is not None else {"type": doc_type}, rankings
    ) if modern else None
    if modern:
        audit["hypotheses"] = hypotheses
    signature = LocateModernBibliographicPages if modern else LocateBibliographicPages

    def call_locator(current_previews, reread=False):
        kwargs = {
            "page_blocks": current_previews,
            "type_hint": doc_type,
            "type_override": config.doc_type_override or "",
        }
        if modern:
            kwargs.update(hypotheses=hypotheses or [], scope=scope_info or {}, reread=reread)
        with dspy.context(lm=lm):
            return dspy.Predict(signature)(**kwargs)

    try:
        result = call_locator(previews)
    except Exception:
        if not hy:
            raise
        logger.warning("Bibliographic locator model failed", exc_info=True)
        audit["status"] = "failed"
        return [], audit

    def consume(res, current_previews):
        current_by_id = {b["id"]: b for b in current_previews}

        def supports(span):
            if not isinstance(span, dict):
                return False
            block = current_by_id.get(span.get("block_id"))
            quote = span.get("quote")
            return bool(block and isinstance(quote, str) and quote.strip()
                        and quote in block["text"])

        valid = []
        for item in getattr(res, "selected_pages", None) or []:
            if supports(item) and item.get("page") == current_by_id[item["block_id"]]["page"]:
                valid.append(item)
        raw_type = getattr(res, "document_type", None)
        aliases = {"manuscript": "book"} if modern else {"report": "book", "manuscript": "book"}
        if modern:
            aliases.update({"standard": "report", "issue": "document"})
        selected_doc_type = aliases.get(raw_type, raw_type)
        return valid, raw_type, selected_doc_type, current_by_id, supports

    validated_selected, raw_type, selected_doc_type, by_id_result, supported_result = consume(result, previews)
    if modern:
        def unresolved(valid, res):
            return bool(getattr(res, "uncertain", False)
                        or getattr(res, "document_type", None) in (None, "", "unknown")
                        or not valid)

        if unresolved(validated_selected, result):
            target_pages = {page for item in (hypotheses or []) for page in item.get("pages", [])}
            if target_pages:
                target_pages |= {page - 1 for page in target_pages} | {page + 1 for page in target_pages}
                focused = [block for block in previews if block.get("page") in target_pages]
            else:
                focused = list(previews)
            if not focused:
                focused = list(previews)
            try:
                audit["locator_calls"] = 2
                audit["reread"] = True
                audit["reread_pages"] = sorted({block["page"] for block in focused})
                second = call_locator(focused, reread=True)
                v2, rt2, st2, by2, sp2 = consume(second, focused)
                second_uncertain = bool(getattr(second, "uncertain", False))
                second_evidence = getattr(second, "type_evidence", None) or []
                if ((not second_uncertain) and rt2 not in (None, "", "unknown")
                        and v2 and second_evidence) or (
                        not validated_selected and v2 and second_evidence):
                    validated_selected, raw_type, selected_doc_type = v2, rt2, st2
                    by_id_result, supported_result, result = by2, sp2, second
            except Exception:
                logger.warning("Bibliographic locator targeted reread failed", exc_info=True)
                audit["reread"] = False
    audit["selected_pages"] = _normalise_selected_pages(validated_selected, selected_doc_type)
    pages = {item["page"] for item in audit["selected_pages"]}
    type_evidence = getattr(result, "type_evidence", None) or []
    evidence = [span for span in type_evidence if supported_result(span)
                and by_id_result.get(span.get("block_id"), {}).get("page") in pages][:8]
    allowed_types = {"book", "chapter", "article-journal", "entry-encyclopedia", "thesis",
                     "report", "manuscript"}
    if modern:
        allowed_types |= {"standard", "issue", "document", "paper-conference"}
    if raw_type in allowed_types and evidence:
        audit["document_type"] = selected_doc_type
        audit["type_evidence"] = evidence
    if modern:
        decision_reason = str(getattr(result, "decision_reason", "") or "")
        if decision_reason:
            audit["decision_reason"] = decision_reason
        if raw_type in {"standard", "issue"}:
            audit["document_category"] = raw_type
        if (bool(getattr(result, "uncertain", False)) or audit["document_type"] == "unknown"
                or not pages or not evidence):
            if bool(getattr(result, "uncertain", False)):
                reason = "model_reported_uncertainty"
            elif audit["document_type"] == "unknown":
                reason = "unconfirmed_document_type"
            elif not pages:
                reason = "no_supported_pages"
            else:
                reason = "missing_type_evidence"
            audit["uncertainty"] = reason
            if not config.doc_type_override:
                audit["document_type"] = "unknown"
    override = {"bookchapter": "chapter", "journal": "article-journal"}.get(
        config.doc_type_override, config.doc_type_override)
    if override and override != audit["document_type"]:
        audit["document_type"] = "unknown"
    if pages and audit["document_type"] != "unknown":
        audit["status"] = "selected"
    return [b for b in candidates if b["physical_page_index"] + 1 in pages], audit

class ExtractDocumentMetadata(dspy.Signature):
    """Extract ONLY the ingested source's own citation metadata, never its works cited.
    Use supplied original blocks, not summaries. Distinguish author/editor/translator.
    Preserve name order and CJK literal names. Read complete titles across adjacent
    blocks, keeping subtitle separate when printed separately. Distinguish revised
    publication dates from original dates, and co-publishers from series titles.
    The author is printed on the work's own title/imprint pages; never take an
    author from a subject heading, a series/collection title, or a work cited
    inside. A Latin-genitive collection title (Gregorii Nysseni Opera) is
    collection-title; its author is the named person (Gregory of Nyssa).
    'Compiled by X' on a bibliography makes X its author. When several presses
    are printed together on the imprint, emit all of them in printed order
    joined with '; '. EDIDIT, RECENSUIT, CURAVIT and 'edited by' mark an editor.
    'translated by X' makes X a translator even when X also appears as author.
    A leading quantity printed in the title block belongs to the title
    ('160 Unpublished Homilies of Jacob of Serugh').
    Determine whether the host is a book, chapter, report or article from its
    title and imprint pages; the doc_type input is only a hint. Do not infer
    publisher place or dates. For edited books, editor may be present without
    author; translators belong in translator, not author.
    For article-journal use the article title/author and journal container-title,
    volume, issue and printed page range; never use a reviewed book's metadata.
    For chapter use chapter title/author, book container-title and book editors,
    publisher and chapter printed page range. For book use the whole volume title
    and contributors, not an internal chapter or series heading. Physical PDF
    positions are evidence locators, never CSL page values.
    Omit unknown fields. For each value cite a block_id and exact supporting quote.
    A quoted reference to another work is NOT evidence of the host's identity.
    """
    source_blocks: list[dict[str, Any]] = dspy.InputField()
    bibliographic_pages: list[dict[str, Any]] = dspy.InputField(
        desc="Selected pages with physical page, bibliographic role and evidence quote; use these roles to identify the host title and contributors.")
    doc_type: str = dspy.InputField(desc="Heuristic hint, not authoritative classification.")
    missing_fields: list[str] = dspy.InputField()
    csl: dict[str, Any] = dspy.OutputField(desc="CSL metadata: typed name arrays, issued date-parts, other fields strings.")
    field_evidence: dict[str, Any] = dspy.OutputField(desc="CSL field -> {block_id, quote} or list of exact spans. For separate bylines give one exact quote per person in printed order, skipping affiliations. No invented IDs or quotations.")


class ExtractBookMetadata(ExtractDocumentMetadata):
    """Extract the volume's metadata together with exact quotations for every field.
    Read the title page and imprint together. Separate the volume's title,
    subtitle, series, volume number and edition. Preserve qualifying exam,
    year and region prefixes across adjacent title lines. Never repeat the
    end of the title as a subtitle. Use the actual author or
    editor statement. Use the edition's publisher, year and ISBN. Prefer a printed edition date over CIP registration or reprinting dates. 主编 identifies an editor. A chapter
    heading, a series heading and a catalog heading can all appear near the title.
    Preserve original script and contributor order. Omit unprinted values.
    """


class ExtractJournalArticleMetadata(ExtractDocumentMetadata):
    """Extract the article and its journal metadata together with exact quotations.
    Distinguish the article title and byline from the journal title. Extract
    DOI, volume, issue, printed pagination or article number, and the
    publication date. Received and accepted dates describe submission history.
    Cite the host article's DOI, including for reviews and editorials. Preserve
    original script and contributor order. Omit unprinted values.
    """


class ExtractChapterMetadata(ExtractDocumentMetadata):
    """Extract a contribution and its containing book with exact quotations.
    Use the chapter opening for chapter title and authors. Use the book's
    title, editors, imprint, year and ISBN for container metadata. Keep chapter
    authors and volume editors distinct. Use the chapter's own DOI and printed
    page range when present. Preserve original script. Omit unprinted values.
    """


class ExtractThesisMetadata(ExtractDocumentMetadata):
    """Extract the volume's metadata together with exact quotations for every field.
    Read the title page, copyright page and approval/signature/committee page;
    a thesis normally supplies at most two primary pages (title plus approval
    or copyright). Separate title, subtitle and degree designation; identify the
    candidate author, supervisors/committee members, degree, department and
    degree-granting institution, and the submission or degree date. Distinguish
    the granting university from a repository or publisher; use publisher for the
    printed granting institution and genre for the printed degree or thesis
    designation. Never repeat the end of the title as a subtitle. Preserve
    original script and contributor order. Omit unprinted values.
    """


class ExtractReportMetadata(ExtractDocumentMetadata):
    """Identify the issuing body, report title, number, version and publication date.
    Distinguish the report title from a programme or series banner. Keep series
    and geographical or topical part labels with their printed attribution.
    For a standard, keep the standard number, issuing body, edition/version and
    publication date separate from the title and any parent series. Cite exact
    spans from the report's opening and colophon.
    """


class ExtractIssueMetadata(ExtractDocumentMetadata):
    """Extract a whole issue or gazette masthead as the host work.
    Identify the issue title or masthead, issuing or publishing body, volume,
    issue or gazette number, publication date and any editor. Keep individual
    contributions inside the issue separate from the host masthead; do not
    mistake an article title for the whole issue. Cite exact spans from the
    masthead, contents and colophon.
    """


class ExtractConferenceMetadata(ExtractDocumentMetadata):
    """Read the contribution opening and byline. Use its title, authors and DOI.
    Separate the proceedings title, conference name, publication date and
    printed page range. A heading on a cited paper cannot identify the host.
    """


_PDF_EXTRACTION_SIGNATURES = {
    "paper-conference": ExtractConferenceMetadata,
    "book": ExtractBookMetadata,
    "article-journal": ExtractJournalArticleMetadata,
    "chapter": ExtractChapterMetadata,
    "thesis": ExtractThesisMetadata,
    "report": ExtractReportMetadata,
    "document": ExtractIssueMetadata,
}


class RefineMissingField(dspy.Signature):
    """Answer exactly ONE CSL field that the main pass left empty.

    Read only the supplied blocks: they are the ones whose printed zone owns
    the requested field. Return the value in the same CSL shape the host
    extractor uses (a string for title/publisher, ``{"date-parts": [[year]]}``
    for issued, a name array for author) plus the block_id and the exact quote
    that prints it. Never infer a publisher from a place, a date from a
    copyright renewal, or an author from a work cited inside. If the blocks do
    not print the field, return an empty value.
    """
    field: str = dspy.InputField(
        desc="One of title, publisher, issued, author.")
    source_blocks: list[dict[str, Any]] = dspy.InputField(
        desc="Blocks whose zone owns the field; each has id, text and zone.")
    value: Any = dspy.OutputField(
        desc="The single CSL value: string for title/publisher, date-parts for issued, name array for author.")
    block_id: str = dspy.OutputField(desc="id of the block that prints the value.")
    quote: str = dspy.OutputField(desc="Exact substring of that block supporting the value.")


# ---------------------------------------------------------------------------
# Author parsing
# ---------------------------------------------------------------------------

def _parse_authors(author_str: str) -> list[dict[str, str]]:
    """Parse an author string into a CSL author list.

    Handles:
    - CJK names separated by spaces: "刘文锁 王泽祥 王龙"
    - Western names with commas/semicolons: "John Smith, Jane Doe"
    - Mixed formats
    - Semicolons always split first (universal delimiter)
    """
    if not author_str or not author_str.strip():
        return []

    # Step 1: split on semicolons (universal delimiter)
    segments = re.split(r"[;；]", author_str)
    authors: list[dict[str, str]] = []

    for segment in segments:
        segment = segment.strip()
        if not segment:
            continue

        if _is_cjk_dominant(segment):
            # CJK segment — split on whitespace; each token is one author
            names = segment.split()
            for name in names:
                name = name.strip()
                if name:
                    authors.append({"literal": name})
        elif "," in segment:
            # Western names separated by commas
            parts = [p.strip() for p in segment.split(",") if p.strip()]
            # Heuristic: "Smith, John" (family, given) vs "John Smith, Jane Doe"
            # If exactly 2 parts and the second looks like a first name, treat as single author
            if len(parts) == 2 and " " not in parts[0] and " " not in parts[1]:
                authors.append({"family": parts[0], "given": parts[1]})
            else:
                for part in parts:
                    authors.extend(_parse_single_western_name(part))
        else:
            authors.extend(_parse_single_western_name(segment))

    return authors


def _parse_single_western_name(name: str) -> list[dict[str, str]]:
    """Parse a single Western-style name into CSL format."""
    name = name.strip()
    if not name:
        return []

    if _has_cjk(name):
        return [{"literal": name}]

    if " " in name:
        parts = name.rsplit(" ", 1)
        return [{"family": parts[-1], "given": parts[0]}]

    return [{"literal": name}]


# ---------------------------------------------------------------------------
# Pattern-based extraction helpers
# ---------------------------------------------------------------------------

# DOI
_DOI_RE = re.compile(r"(?:DOI|doi)\s*[:：]?\s*(10\.\d{4,}/\S+)")

# Chinese article code: 文章编号: 1002—4743 ( 2022) 01—0074—07
_ARTICLE_CODE_RE = re.compile(
    r"文章编号\s*[:：]\s*"
    r"(\d{4})\s*[—\-]\s*(\d{4})"      # ISSN first half
    r"\s*\(\s*(\d{4})\s*\)"            # year
    r"\s*(\d{1,2})"                    # issue
    r"\s*[—\-]\s*(\d{4})"             # start page (padded)
    r"\s*[—\-]\s*(\d{2})"             # page count
)

# ISSN
_ISSN_RE = re.compile(r"ISSN\s*[:：]?\s*(\d{4}[\-—]\d{3}[\dXx])")

# Running headers — journal name must be the *main content* of a short discarded block
# e.g. "《西域研究》 2022 年第 1 期" — whole block is basically just the header
_CN_JOURNAL_RE = re.compile(r"^[《](.+?)[》]")
_CN_HEADER_YEAR_ISSUE_RE = re.compile(
    r"(\d{4})\s*年\s*第?\s*(\d{1,2})\s*期"
)

# Abstract / keywords labels (multi-language)
_ABSTRACT_LABELS = re.compile(
    r"^(?:内容提要|摘\s*要|Abstract|ABSTRACT|Zusammenfassung|Résumé)\s*[:：]?\s*",
    re.IGNORECASE,
)
_KEYWORD_LABELS = re.compile(
    r"^(?:关键词|关\s*键\s*词|Keywords?|KEYWORDS?|Schlüsselwörter|Mots[- ]clés)\s*[:：]?\s*",
    re.IGNORECASE,
)

def _get_text(item: dict[str, Any]) -> str:
    """Extract text from a content_list item."""
    return (item.get("text") or "").strip()


def _extract_doi(texts: list[str]) -> str | None:
    """Find a DOI in a list of text strings."""
    for t in texts:
        m = _DOI_RE.search(t)
        if m:
            doi = m.group(1).rstrip(".,;:")
            return doi
    return None


def _extract_abstract(items: list[dict[str, Any]], start_idx: int) -> str | None:
    """Starting from *start_idx*, collect contiguous text as abstract."""
    text = _get_text(items[start_idx])
    body = _ABSTRACT_LABELS.sub("", text).strip()
    # Possibly runs across the next block if it's still on the same page
    page = items[start_idx].get("page_idx", -1)
    idx = start_idx + 1
    while idx < len(items):
        nxt = items[idx]
        if nxt.get("page_idx", -1) != page:
            break
        nxt_text = _get_text(nxt)
        # Stop if this looks like a new section
        if _KEYWORD_LABELS.match(nxt_text) or nxt.get("text_level") == 1:
            break
        body += " " + nxt_text
        idx += 1
    return body.strip() if body.strip() else None


def _extract_keywords(text: str) -> str | None:
    """Return keyword string from a keyword-labelled block.

    Stops before Chinese bibliographic codes like 中图分类号, 文献标识码, 文章编号.
    """
    body = _KEYWORD_LABELS.sub("", text).strip()
    # Truncate at Chinese classification codes that follow keywords
    for stop in ("中图分类号", "文献标识码", "文章编号"):
        idx = body.find(stop)
        if idx > 0:
            body = body[:idx].strip()
    return body if body else None


def _parse_article_code(text: str) -> dict[str, Any]:
    """Parse Chinese article code into ISSN, year, issue, page range."""
    m = _ARTICLE_CODE_RE.search(text)
    if not m:
        return {}
    issn_first, issn_second, year, issue, start_page_raw, page_count_raw = m.groups()
    start_page = int(start_page_raw)
    page_count = int(page_count_raw)
    end_page = start_page + page_count - 1
    return {
        "ISSN": f"{issn_first}-{issn_second}",
        "issued": {"date-parts": [[int(year)]]},
        "issue": issue.lstrip("0") or "1",
        "page": f"{start_page}-{end_page}",
    }


def _extract_journal_from_header(text: str) -> str | None:
    """Extract journal name from running header like 《西域研究》2022年第1期.

    Only accept short blocks (< 80 chars) that look like actual running headers,
    not footnotes containing embedded book references like 《丝路探险》.
    """
    if len(text) > 80:
        return None
    m = _CN_JOURNAL_RE.search(text)
    if m:
        return m.group(1).strip()
    return None


def _extract_year_issue_from_header(text: str) -> dict[str, Any]:
    """Extract year and issue from running header."""
    m = _CN_HEADER_YEAR_ISSUE_RE.search(text)
    if not m:
        return {}
    year, issue = m.groups()
    return {
        "issued": {"date-parts": [[int(year)]]},
        "issue": issue.lstrip("0") or "1",
    }


def _extract_page_from_block(text: str) -> int | None:
    """Try each page-number pattern against *text*, return int or None."""
    for pat in _PAGE_NUM_PATTERNS:
        m = pat.search(text)
        if m:
            try:
                num = int(m.group(1))
                if 1 <= num <= 9999:
                    return num
            except ValueError:
                continue
    return None


# ---------------------------------------------------------------------------
# Public API: pattern-based extraction from content_list
# ---------------------------------------------------------------------------

def extract_metadata_from_content_list(
    content_list: list[dict],
    discarded_blocks: list[dict] | None = None,
) -> dict[str, Any]:
    """Pattern-based extraction from MinerU content_list. Returns CSL dict.

    Parameters
    ----------
    content_list : list of dict
        Items from MinerU's ``content_list.json``.  Each item has at least
        ``text``, ``page_idx``, and optionally ``text_level``, ``type``.
    discarded_blocks : list of dict, optional
        Blocks MinerU discarded (running headers, page numbers, etc.).
    """
    if not content_list:
        return {}

    csl: dict[str, Any] = {}
    all_texts: list[str] = [_get_text(it) for it in content_list]
    discarded_texts: list[str] = (
        [_get_text(b) for b in discarded_blocks] if discarded_blocks else []
    )
    combined_texts = all_texts + discarded_texts

    # --- Title: first text_level==1 on page_idx 0 --------------------------
    title_idx: int | None = None
    for i, item in enumerate(content_list):
        if item.get("page_idx", -1) == 0 and item.get("text_level") == 1:
            text = _get_text(item)
            if text:
                csl["title"] = text
                title_idx = i
                break

    # --- Authors: next text block after title on page_idx 0 -----------------
    if title_idx is not None:
        for i in range(title_idx + 1, len(content_list)):
            item = content_list[i]
            if item.get("page_idx", -1) != 0:
                break
            text = _get_text(item)
            if not text:
                continue
            # Skip if it's an abstract or keyword line
            if _ABSTRACT_LABELS.match(text) or _KEYWORD_LABELS.match(text):
                break
            # Skip if it looks like a DOI line
            if _DOI_RE.match(text):
                break
            csl["author"] = _parse_authors(text)
            break

    # --- Abstract -----------------------------------------------------------
    for i, item in enumerate(content_list):
        text = _get_text(item)
        if _ABSTRACT_LABELS.match(text):
            abstract = _extract_abstract(content_list, i)
            if abstract:
                csl["abstract"] = abstract
            break

    # --- Keywords -----------------------------------------------------------
    for item in content_list:
        text = _get_text(item)
        if _KEYWORD_LABELS.match(text):
            kw = _extract_keywords(text)
            if kw:
                csl["keyword"] = kw
            break

    # --- DOI ----------------------------------------------------------------
    doi = _extract_doi(combined_texts)
    if doi:
        csl["DOI"] = doi

    # --- ISSN ---------------------------------------------------------------
    for t in combined_texts:
        m = _ISSN_RE.search(t)
        if m:
            csl["ISSN"] = m.group(1)
            break

    # --- Article code (Chinese journals) ------------------------------------
    for t in combined_texts:
        ac = _parse_article_code(t)
        if ac:
            for k, v in ac.items():
                if k not in csl:
                    csl[k] = v
            break

    # --- Running headers from discarded blocks ------------------------------
    for t in discarded_texts:
        if not t:
            continue
        # Journal name
        if "container-title" not in csl:
            jname = _extract_journal_from_header(t)
            if jname:
                csl["container-title"] = jname
        # Year / issue from header
        yi = _extract_year_issue_from_header(t)
        if yi:
            if "issued" not in csl and "issued" in yi:
                csl["issued"] = yi["issued"]
            if "issue" not in csl and "issue" in yi:
                csl["issue"] = yi["issue"]

    # --- Page numbers from discarded blocks ---------------------------------
    if "page" not in csl and discarded_texts:
        page_nums: list[int] = []
        for t in discarded_texts:
            pn = _extract_page_from_block(t)
            if pn is not None:
                page_nums.append(pn)
        if page_nums:
            csl["page"] = f"{min(page_nums)}-{max(page_nums)}"

    csl["_extraction_method"] = "pattern"
    logger.info("Pattern extraction produced %d fields", len(csl) - 1)
    return csl


# ---------------------------------------------------------------------------
# Public API: page number extraction
# ---------------------------------------------------------------------------

def extract_page_numbers_from_content_list(
    content_list: list[dict],
) -> dict[int, int]:
    """Map page_idx → actual journal page number from discarded blocks.

    Scans discarded blocks for page-number patterns
    (``· N ·``, ``— N —``, ``第N页``, ``Page N``, ``S. N``, ``p. N``),
    then selects the best continuous sequence to filter out spurious
    numbers from footnote references or unrelated pages.
    """
    # Collect all candidates per page_idx: {page_idx: [candidate_nums]}
    candidates: dict[int, list[int]] = {}

    for item in content_list:
        page_idx = item.get("page_idx")
        if page_idx is None:
            continue

        item_type = item.get("type", "")
        text = _get_text(item)
        if not text:
            continue

        # Only consider short discarded blocks (actual headers/footers, not footnotes)
        if item_type in ("discarded", "header", "footer", "page_number"):
            if len(text) > 20:
                # Long discarded blocks are likely footnotes, not page numbers
                continue
            pn = _extract_page_from_block(text)
            if pn is not None:
                candidates.setdefault(page_idx, []).append(pn)

    if not candidates:
        return {}

    # Select best continuous sequence
    return _select_continuous_sequence(candidates)


def _select_continuous_sequence(
    candidates: dict[int, list[int]],
) -> dict[int, int]:
    """Pick the best set of page numbers that forms a continuous sequence.

    For each page_idx that has candidates, try to find a consistent offset
    (actual_page = page_idx + offset) that satisfies the most pages.
    """
    from collections import Counter

    # Compute all possible offsets: offset = candidate - page_idx
    offset_votes: Counter = Counter()
    for page_idx, nums in candidates.items():
        for num in nums:
            offset = num - page_idx
            offset_votes[offset] += 1

    if not offset_votes:
        return {}

    # Pick the offset with the most votes
    best_offset, best_count = offset_votes.most_common(1)[0]

    # Build final map using this offset — only include pages that agree
    page_map: dict[int, int] = {}
    for _item_list in candidates.values():
        pass  # just need the keys
    for page_idx, nums in candidates.items():
        expected = page_idx + best_offset
        if expected in nums:
            page_map[page_idx] = expected
        else:
            # Accept the candidate closest to expected
            closest = min(nums, key=lambda n: abs(n - expected))
            if abs(closest - expected) <= 1:
                page_map[page_idx] = closest

    # Fill gaps using the offset for pages without candidates
    if page_map:
        max_idx = max(candidates.keys())
        for idx in range(max_idx + 1):
            if idx not in page_map:
                page_map[idx] = idx + best_offset

    return page_map


# ---------------------------------------------------------------------------
# Public API: DSPy fallback
# ---------------------------------------------------------------------------

def extract_metadata_with_dspy_fallback(
    content_list: list[dict],
    mineru_markdown: str,
    doc_type: str,
    config: IngestionConfig | None = None,
    discarded_blocks: list[dict] | None = None,
) -> dict[str, Any]:
    """Pattern first, DSPy fallback for missing critical fields (title/author).

    Returns a CSL-compatible dict.
    """
    # Step 1: pattern extraction
    csl = extract_metadata_from_content_list(content_list, discarded_blocks)

    # Step 2: check if critical fields are present
    has_title = bool(csl.get("title"))
    has_author = bool(csl.get("author"))

    if has_title and has_author:
        return csl

    # Step 3: DSPy fallback
    logger.info("Pattern extraction missing %s — invoking DSPy fallback",
                "title+author" if not has_title and not has_author
                else ("title" if not has_title else "author"))

    dspy_csl = _run_dspy_extraction(mineru_markdown, doc_type, config)
    if not dspy_csl:
        return csl

    # Merge: pattern results take priority, DSPy fills gaps
    for key, value in dspy_csl.items():
        if key.startswith("_"):
            continue
        if key not in csl or not csl[key]:
            csl[key] = value

    csl["_extraction_method"] = "pattern+dspy"
    return csl


def _is_byline_page(role: str) -> bool:
    """Recognize locator labels for opening pages without matching running headers."""
    label = re.sub(r"[-_/\s]+", " ", str(role).casefold()).strip()
    return bool(re.fullmatch(
        r"(?:(?:front )?cover|title(?: page)?|thesis title|article header|"
        r"(?:title and )?chapter opening(?: title)?)"
        r"(?: and (?:authors|authorship))?", label
    ))


def _pdf_byline_evidence(names, citation, blocks, selection, originals):
    """Recover omitted separators only in a complete, cited PDF byline."""
    from ..citation_verification import _value_alternatives, evaluate_block_evidence

    if not isinstance(names, list) or not 2 <= len(names) <= 8 or not selection:
        return None
    if isinstance(citation, dict) and "spans" in citation:
        citation = citation["spans"]
    if isinstance(citation, list):
        if not citation or len(citation) > len(names) or not all(
            isinstance(span, dict) and isinstance(span.get("quote"), str)
            and span["quote"].strip() and span.get("block_id") == citation[0].get("block_id")
            for span in citation
        ):
            return None
        citation = {"block_id": citation[0].get("block_id"), "quote": _evidence_quote(citation)}
    if not isinstance(citation, dict) or not citation.get("block_id"):
        return None
    block = next((b for b in blocks if b.get("id") == citation["block_id"]), None)
    if not block or block.get("snapshot_artifact") or block.get("role") in {"reference", "references"}:
        return None
    original = next((b for b in originals if b.get("id") == block["id"]), None)
    if not original or original["text"] != block["text"]:
        return None
    index = block.get("physical_page_index")
    if not isinstance(index, int) or index + 1 in selection.get("excluded_reference_pages", []):
        return None
    if not any(p.get("page") == index + 1 and _is_byline_page(p.get("role", ""))
               for p in selection.get("selected_pages", [])):
        return None
    quote = citation.get("quote")
    if not isinstance(quote, str):
        return None
    quote_flat = " ".join(quote.split())
    parts = []
    for name in names:
        if not isinstance(name, dict):
            return None
        if set(name) == {"literal"}:
            part = name["literal"]
        elif set(name) == {"given", "family"} and all(isinstance(v, str) and v.strip() for v in name.values()):
            variants = _value_alternatives(name)[0]
            part = next(
                (variant for variant in variants if " ".join(variant.split()) in quote_flat),
                variants[0] if variants else "",
            )
        else:
            return None
        if not isinstance(part, str) or not part.strip():
            return None
        parts.append(" ".join(part.split()))
    if quote_flat != " ".join(parts):
        return None
    # Do not search other blocks or allow extra names, affiliations or role labels.
    separator = r"(?:\s+and\s+|\s*[,，、]\s*(?:and\s+)?|\s*&\s*|\s+-\s+|\s+)"
    text = block["text"].strip()
    pattern = separator.join(map(re.escape, parts))
    if not re.fullmatch(pattern, " ".join(text.split())):
        # A PDF text block can contain both the byline and the affiliation.
        # Require a line boundary and an explicit institution label.
        affiliation = re.search(
            r"\n[ \t]*(?:University of|Polytechnic of|Department of|Institute of)\b",
            text,
        )
        if not affiliation:
            return None
        text = text[:affiliation.start()].rstrip()
        if not re.fullmatch(pattern, " ".join(text.split())):
            return None
    exact = {"block_id": block["id"], "quote": text}
    return evaluate_block_evidence("author", names, exact, blocks)[0]


def _evidence_quote(evidence: Any) -> str | None:
    """Quote(s) submitted for a rejected field, for the ``_field_drops`` audit."""
    spans = evidence.get("spans") if isinstance(evidence, dict) and "spans" in evidence else evidence
    if isinstance(spans, list):
        quotes = [span.get("quote") for span in spans
                  if isinstance(span, dict) and isinstance(span.get("quote"), str)]
        return " ".join(quotes) if quotes else None
    if isinstance(spans, dict) and isinstance(spans.get("quote"), str):
        return spans["quote"]
    return None


def _rejection_reason(field: str, value: Any, evidence: Any) -> str:
    """Short human-readable reason why validate_block_evidence rejected a field."""
    from ..csl import valid_host_value
    if not valid_host_value(field, value):
        return f"invalid {field} value"
    spans = evidence.get("spans") if isinstance(evidence, dict) and "spans" in evidence else evidence
    if not isinstance(spans, list) or not 1 <= len(spans) <= 8:
        return f"invalid evidence spans for {field}"
    for span in spans:
        if not isinstance(span, dict) or not str(span.get("quote") or "").strip():
            return f"missing quote for {field}"
    return f"quote for {field} not found in source blocks or does not support value"


def _filter_repeated_lines(blocks, ranked, scan_ranked):
    """Drop watermark lines recurring on ≥3 pages from non-ranked pages.

    A running header can repeat the real title; the ranked shortlist keeps
    its pages' copies. Blocks on non-ranked pages whose whole normalized
    text is a repeated line ("Crack by RAOGY."-style) are removed from the
    LLM's candidate pool.
    """
    if not blocks:
        return blocks, ranked
    try:
        from .frontmatter import _normalize_block_key, repeated_lines
        repeated = repeated_lines(_pages_from_blocks(
            [b for b in blocks if isinstance(b.get("physical_page_index"), int)]))
        if not repeated:
            return blocks, ranked
        ranked_pages = set(scan_ranked)

        def keep(block):
            page = block.get("physical_page_index")
            if isinstance(page, int) and page + 1 in ranked_pages:
                return True
            return _normalize_block_key(block.get("text", "")) not in repeated

        blocks = [b for b in blocks if keep(b)]
        ranked = [b for b in ranked if any(nb["id"] == b["id"] for nb in blocks)] \
            if ranked else ranked
        return blocks, ranked
    except Exception:
        logger.warning("Repeated-line filter failed", exc_info=True)
        return blocks, ranked


_CIP_FIELD_MAP = {
    "title": "title", "subtitle": "subtitle", "authors": "author",
    "author": "author",  # LoC parser emits CSL-shaped dict values directly
    "place": "publisher-place", "publisher": "publisher", "year": "issued",
    "ISBN": "ISBN", "series": "collection-title", "translator": "translator",
    "editor": "editor",
}
# Online reference works: the cite-this-page block prints a high-precision year.
_ONLINE_YEAR_RE = re.compile(r"First published online\s*[:：]?\s*((?:19|20)\d{2})")
# Latin imprint copyright lines. Variants seen on the scanned corpus:
# benedict 'Copyright© 2006 St. Bede's Publications' (an earlier '©2001'
# French-copyright line in the same block carries the original edition and
# must NOT win), book-step1 'Translation copyrighted, Gstercian
# Publications, Inc. 2004', anthony1-letters 'first pub  \nlished in 1995'
# (OCR break inside 'published', and the 'Copyright ©1990, 1995' line in
# the same block records the earlier edition). Branch priority is handled
# by the caller: edition-first-publication > Copyright-prefixed > bare ©.
_COPYRIGHT_YEAR_RE = re.compile(
    r"(?P<copyright>Copyright(?:ed)?)\b[^\n]{0,80}?(?P<year>(?:19|20)\d{2})"
    r"|first\s+pub\s*li\s*shed\s+(?:in\s+)?(?P<year2>(?:19|20)\d{2})"
    r"|©\s*(?:(?P<name2>[A-ZÀ-ÖØ-Þ][\w&'’.\-, ]{0,60}?),?\s+)?(?P<year3>(?:19|20)\d{2})",
    re.IGNORECASE,
)
# Scholarly Latin role verbs marking an editor on the title page.
_EDITOR_VERB_RE = re.compile(r"\b(EDIDIT|RECENSUIT|CURAVIT|Herausgegeben|HERAUSGEGEBEN)\b")
# Translator credit lines on scanned title/copyright pages:
# 'Translated, with an Introduction and Notes by Robert A. Kitchen and
# Martien F. G. Parmentier' (book-step1), 'Translation and Notes: Fr.
# MAXIMOS CONSTAS' (aimilianos), '[translated] by Adam Lehto' (aphrahat
# LoC block). A line ending at 'by'/'Translation:' with the name in the
# next block is handled by the caller ('Translated by' / 'Gerald
# Malsbary', benedict). CJK 译 credits put the name before the marker and
# are handled separately.
_TRANSLATOR_LINE_RE = re.compile(
    r"Translat(?:ed|ion)[^\n]{0,60}?\s*(?:by\b|[:：])\s*"
    r"(?P<names>[A-ZÀ-ÖØ-Þ][\w'’.\-]*(?:\s+[A-ZÀ-ÖØ-Þ][\w'’.\-]*){0,5}"
    r"(?:\s+and\s+[A-ZÀ-ÖØ-Þ][\w'’.\-]*(?:\s+[A-ZÀ-ÖØ-Þ][\w'’.\-]*){0,5})*)",
)
# Series-shaped title-page headings route to collection-title, never title.
_SERIES_VOCAB_RE = re.compile(
    r"serie|series|studien|studies|corpus|scriptorum|monumenta|bibliothek"
    r"|library|council|schriftsteller|丛书|译丛|文庫|文库",
    re.IGNORECASE,
)
# Front-matter section headings are never the book title.
_FRONTMATTER_VOCAB_RE = re.compile(
    r"preface|foreword|acknowledg|introduction|contents|appendix|index"
    r"|bibliography|about the author|prooemium|praefatio|vorwort|目录|前言|序言|导论"
    r"|how to use|note on the text",
    re.IGNORECASE,
)
# OCR-garbled headings must not become titles (astudy: 'THE DIVINE
# LI+URGY OF ST JON CHRSOSTOM' — the LLM's corrected title wins instead).
_HEADING_GARBLE_RE = re.compile(
    r"[A-Za-z]\+|\+[A-Za-z]|\w+·\w+|[A-Z]{2,}[a-z]\w*|\w*[a-z][A-Z]{2,}\w*|\"|“|”"
)
# Imprint lines name the publisher, optionally followed by a place
# (book-step1 'CISTERCIAN PUBLICATIONS KALAMAZOO, MICHIGAN'; benedict
# "St. Bede's Publications Petersham, MA"; clemens "J.C. HINRICHS'SCHE
# BUCHHANDLUNG"). 'edition' is deliberately not a suffix — it matches the
# book-type line 'Third Edition'.
_PUBLISHER_SUFFIX_WORDS = "publications|publishers|press|verlag|publishing|buchhandlung|books"
_IMPRINT_BLOCK_RE = re.compile(
    rf"^(?P<pub>[A-Z][\w&'’.\- ]{{1,60}}?\s(?:{_PUBLISHER_SUFFIX_WORDS})\.?)"
    rf"(?:,?\s+(?P<place>[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ0-9.,\- ]{{0,39}}?))?$",
    re.IGNORECASE,
)


def _latin_person_value(raw: str):
    """CSL-shaped name from a Latin-script person string, else None.

    The final token is the family name ('Robert A. Kitchen' → given
    'Robert A.', family 'Kitchen'; 'G. GARITTE' → given 'G.', family
    'GARITTE'), a single token becomes family. OCR glues nobiliary particles
    to the surname ('Adalbert deVogüé' → 'Adalbert de Vogüé'; the LoC block
    confirms 'Vogüé, Adalbert de'). Digits and CJK are rejected.
    """
    if not raw:
        return None
    name = re.sub(r"\s+", " ", raw.strip()).strip(" .,")
    name = " ".join(re.sub(r"^(de|van|von|del|della|di|la|le)(?=[A-ZÀ-Þ])", r"\1 ", token)
                    for token in name.split())
    if not name or _has_cjk(name) or re.search(r"\d", name):
        return None
    tokens = name.split()
    if len(tokens) == 1:
        return {"family": name}
    return {"given": " ".join(tokens[:-1]), "family": tokens[-1]}


def _split_person_list(names: str) -> list[dict]:
    """'Robert A. Kitchen and Martien F. G. Parmentier' → two CSL names."""
    return [p for p in (_latin_person_value(part) for part in re.split(r"\s+and\s+", names.strip())) if p]


# CJK title-page credit markers. A role verb follows the person's name
# (郭慶藩撰, 王孝魚點校); 撰/著/纂/述 make the person the author, while
# 編/輯 and 點校/校注/註 make the person an editor or collator.
_CJK_AUTHOR_ROLES = ("纂", "述", "撰", "著")
_CJK_EDITOR_ROLES = ("點校", "点校", "校注", "校點", "校点", "編輯", "编辑",
                     "編", "编", "輯", "辑", "註", "注", "校")
_CJK_DYNASTIES = ("民國", "民国", "清", "明", "宋", "元", "唐", "漢", "汉", "魏", "晉", "晋", "隋")


def _clean_cjk_credit(text: str) -> str:
    return re.sub(r"[\s\[\]〔〕（）()]", "", text or "")


def _cjk_imprint_credit(text: str) -> tuple[str, str] | None:
    """(csl_field, literal_name) for a same-line Chinese credit, else None.

    '〔清〕郭慶藩撰' → ('author', '郭慶藩'); '王孝魚點校' → ('editor', '王孝魚').
    The longest role suffix wins so 點校 is not read as 校.
    """
    cleaned = _clean_cjk_credit(text)
    if not cleaned:
        return None
    for role in sorted(_CJK_AUTHOR_ROLES + _CJK_EDITOR_ROLES, key=len, reverse=True):
        if not cleaned.endswith(role):
            continue
        name = cleaned[: -len(role)]
        for dynasty in _CJK_DYNASTIES:
            if name.startswith(dynasty) and len(name) - len(dynasty) >= 2:
                name = name[len(dynasty):]
                break
        if 2 <= len(name) <= 4 and all("\u4e00" <= char <= "\u9fff" for char in name):
            return ("author" if role in _CJK_AUTHOR_ROLES else "editor"), name
        return None
    return None


def _cjk_role_marker(text: str) -> str | None:
    """The role when a block is only a credit marker ('點校'), else None."""
    cleaned = _clean_cjk_credit(text)
    for role in sorted(_CJK_AUTHOR_ROLES + _CJK_EDITOR_ROLES, key=len, reverse=True):
        if cleaned == role:
            return role
    return None


# Role and institution words that can never open a person name on a scanned
# title page (clemens 'VON' / 'IM AUFTRAGE ...'; fiey 'HERAUSGEGEBEN VOM
# ORIENT-INSTITUT ...').
_NAME_LEAD_STOP = {"VON", "DER", "DEN", "DIE", "DAS", "IM", "AM", "IN", "AN", "BEI",
                   "VOM", "ZUM", "ET", "EX", "DE", "AUFTRAGE", "PROFESSOR", "PROIESSOR",
                   "EDIDIT", "RECENSUIT", "CURAVIT", "HERAUSGEGEBEN"}


def _person_leading(text: str):
    """CSL name at the start of a scanned credit block, else None.

    'G. GARITTE' → given G., family GARITTE; 'DR. OTTO STÄHLIN PROIESSOR ...'
    → given OTTO, family STÄHLIN (the trailing office is dropped). Bare role
    and institution words are rejected.
    """
    if not text:
        return None
    rest = re.sub(r"^(?:DR|PROF|D)\.?\s+", "", text.strip(), flags=re.IGNORECASE)
    parts = [t for t in re.split(r"\s+", rest) if t]
    taken = []
    for token in parts:
        word = token.rstrip(".,;:")
        if not word or word.upper() in _NAME_LEAD_STOP \
                or not re.fullmatch(r"[A-Za-zÀ-ÖØ-Þà-öø-ÿ][\w'’\-]*", word):
            break
        taken.append(token.rstrip(";:"))
        if len(taken) == 2:
            break
    return _latin_person_value(" ".join(taken)) if len(taken) == 2 else None


# Chinese imprint year statements, ranked on the same ladder as the Latin
# copyright lines (year2 → copyright → bare): an edition statement
# ('1998年3月第1版', '1998年第1版', '第一版1998') outranks an explicit
# publication year ('1998年出版', '出版年份：1998').
_CJK_YEAR_PATTERNS = {
    "year2": re.compile(
        r"(?P<year>(?:19|20)\d{2})\s*年(?:\s*\d{1,2}\s*月)?\s*"
        r"第\s*[0-9一二三四五六七八九十]{1,2}\s*版"
        r"|第\s*[0-9一二三四五六七八九十]{1,2}\s*版[^\n]{0,8}?(?P<year2>(?:19|20)\d{2})"),
    "copyright": re.compile(
        r"(?P<year>(?:19|20)\d{2})\s*年(?:\s*\d{1,2}\s*月)?\s*(?:出版发行|出版|发行|印刷)"
        r"|(?:出版|印刷|发行)年(?:份)?\s*[:：]\s*(?P<year2>(?:19|20)\d{2})"),
}
# Chinese imprint lines end in the publisher form ('中华书局', '北京：商务印书馆').
# A full-line match only: a citation or body sentence that merely mentions a
# publisher must not seed one.
_CJK_IMPRINT_BLOCK_RE = re.compile(
    r"^(?:(?P<place>[\u4e00-\u9fff]{2,10})[:：,，]\s*)?"
    r"(?P<pub>[\u4e00-\u9fff·]{2,14}"
    r"(?:出版社|出版集团|出版公司|书局|書局|印书馆|印書館|书店|書店))$")


def _cjk_year(text: str, priority: str):
    """Chinese imprint year at one priority level ('year2'/'copyright'), else None."""
    pattern = _CJK_YEAR_PATTERNS.get(priority)
    if pattern is None:
        return None
    m = pattern.search(text)
    return (m.group("year") or m.group("year2")) if m else None


def _cjk_imprint(text: str):
    """(publisher, place) from a Chinese imprint line, else None."""
    m = _CJK_IMPRINT_BLOCK_RE.match(text.strip())
    if not m:
        return None
    return m.group("pub"), m.group("place") or ""


def _roman_year(text: str):
    """'MDCCCCXLIX' → 1949 when the Roman numeral is a plausible imprint year."""
    m = re.fullmatch(r"(?P<num>[MDCLXVI]{6,18})", text.strip())
    if not m:
        return None
    values = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
    num = m.group("num")
    total = sum(values[c] for c in num)
    for a, b in zip(num, num[1:], strict=False):
        if values[a] < values[b]:
            total -= 2 * values[a]
    return total if 1400 <= total <= 2030 else None


def _heading_title_candidates(content_list):
    """Heading-based title/subtitle/author candidates (scanned).

    Guards derived from the 12-source probe (2026-09-26): front-matter,
    garbled and series-shaped headings are skipped; only headings inside the
    front block of sampled pages can be a title (back-matter chapters carry
    their own L1s — astudy p112, orthodox p241). Same-page L1 pairs are
    title+subtitle; a single heading splits on a medial ' The ' (book-step1)
    or takes the immediately following L2 heading as its subtitle
    (antonyletters). Classical editions that print the author as a two-token
    all-caps heading beside an editor-verb get it back as an author literal
    (clemens 'CLEMENS ALEXANDRINUS').
    """
    items = [it for it in (content_list or [])
             if isinstance(it, dict) and (it.get("text") or "").strip()]
    pages: dict[int, list[dict]] = {}
    for idx, item in enumerate(items):
        if item.get("text_level") == 1 and isinstance(item.get("page_idx"), int):
            pages.setdefault(item["page_idx"], []).append(
                {"text": item["text"].strip(), "index": idx})
    if not pages:
        return []
    # Front block: the leading run of sampled pages (the citation-pages
    # sampler takes pages 1-10 plus the last 3). Titles live here; the tail
    # run is back matter.
    sampled = sorted({it["page_idx"] for it in items if isinstance(it.get("page_idx"), int)})
    front: set[int] = set()
    for p in sampled:
        if front and p - max(front) > 3:
            break
        front.add(p)
    cands: list[dict] = []
    for page in sorted(pages):
        if page not in front:
            continue
        heads = pages[page]
        first = heads[0]["text"]
        if _FRONTMATTER_VOCAB_RE.search(first) or _HEADING_GARBLE_RE.search(first):
            continue
        if _SERIES_VOCAB_RE.search(first):
            continue
        page_texts = "\n".join((it.get("text") or "") for it in items
                               if it.get("page_idx") == page)
        if len(heads) >= 2 and not _HEADING_GARBLE_RE.search(heads[1]["text"]):
            cands.append({"field": "title", "value": first, "confidence": 0.95, "quote": first})
            cands.append({"field": "subtitle", "value": heads[1]["text"],
                          "confidence": 0.95, "quote": heads[1]["text"]})
        elif (split := re.match(r"^(?P<t>.+?)\s(?P<s>The\s.+)$", first)) \
                and len(split.group("t").split()) >= 2 and len(split.group("s").split()) >= 2:
            cands.append({"field": "title", "value": split.group("t"),
                          "confidence": 0.95, "quote": first})
            cands.append({"field": "subtitle", "value": split.group("s"),
                          "confidence": 0.95, "quote": first})
        else:
            title = {"field": "title", "value": first, "confidence": 0.95, "quote": first}
            nxt = items[heads[0]["index"] + 1] if heads[0]["index"] + 1 < len(items) else None
            if nxt and nxt.get("page_idx") == page and nxt.get("text_level") == 2 \
                    and not _HEADING_GARBLE_RE.search(nxt.get("text") or "") \
                    and not _FRONTMATTER_VOCAB_RE.search(nxt.get("text") or ""):
                cands.append(title)
                cands.append({"field": "subtitle", "value": nxt["text"].strip(),
                              "confidence": 0.95, "quote": nxt["text"].strip()})
            else:
                # Sole heading, no printed subtitle partner: a later LLM
                # subtitle would compose into a different title.
                title["_no_subtitle"] = True
                cands.append(title)
        toks = first.split()
        if (len(toks) == 2 and first == first.upper() and all(t.isalpha() for t in toks)
                and _EDITOR_VERB_RE.search(page_texts)
                and not re.search(r"\bby\s+[A-ZÀ-ÖØ-Þ]", page_texts)):
            # Author printed as the title-page heading in a critical edition.
            cands.append({"field": "authors", "value": first.title(),
                          "confidence": 0.95, "quote": first})
        return cands
    return cands
_CIP_ALLOWED_BY_TYPE = {
    # Whole-volume types take the CIP's own identity; contributions only
    # take the container imprint fields (CIP describes the host's book).
    "book": ("title", "subtitle", "authors", "author", "translator", "editor", "place", "publisher", "year", "ISBN", "series"),
    "thesis": ("title", "subtitle", "authors", "author", "translator", "editor", "place", "publisher", "year", "ISBN", "series"),
    # Article-category contributions (chapter, encyclopedia entry): the CIP
    # describes the host container, so only imprint fields are safe to seed.
    "chapter": ("place", "publisher", "year", "ISBN"),
    "entry-encyclopedia": ("place", "publisher", "year", "ISBN"),
    "article-journal": ("place", "publisher", "year", "ISBN"),
}


def _seed_deterministic_candidates(pre_blocks, scan_annotations, scan_ranked,
                                   selection, accepted, evidence, content_list=None,
                                   zones=None):
    """Seed evidence-gated CIP/LoC candidates into ``accepted``/``evidence``.

    Candidates carry confidence ≥0.95 (anchored CIP 0.99 / LoC RDA 0.98;
    unanchored 0.9 is excluded). Values must pass ``validate_block_evidence``
    like any LLM proposal — deterministic provenance is not a bypass.
    ``zones`` maps block id → zone; a ``running_head``/``contents`` block may
    not seed a title or publisher while another zone could supply it. Each
    seeded candidate also records its Phase 6 ``_confidence`` (0.90, or 0.50
    when the host block carries no strong marker) for ``_field_confidence``.
    Returns the list of seeded (csl_field, candidate) pairs for the audit.
    """
    from ..citation_verification import validate_block_evidence

    if selection is None or not pre_blocks:
        return []
    # OCR backends can hand back structured text for a block. The seeds reason
    # about strings only, so a block without string text is dropped once here
    # rather than crashing each scan loop on .strip().
    pre_blocks = [b for b in pre_blocks if isinstance(b.get("text"), str)]
    if not pre_blocks:
        return []
    doc_type = selection.get("document_type")
    allowed = _CIP_ALLOWED_BY_TYPE.get(doc_type)
    if not allowed:
        return []
    seeded_fields = []
    try:
        from .frontmatter import parse_cip, parse_loc_cip, validate_isbn13
        candidates = []
        seen = set()
        # Heading/LoC/credit rules are scanned-only: content_list is the
        # scanned pipeline's OCR payload, and the digital path passes None.
        # The year and imprint seeds below run on both paths — they only need
        # the block list. Heading candidates go first so a title-page heading
        # beats a CIP/LoC transcription of the same field.
        scanned = content_list is not None
        if scanned:
            for cand in _heading_title_candidates(content_list):
                key = (cand["field"],
                       json.dumps(cand["value"], sort_keys=True, ensure_ascii=False))
                if key not in seen:
                    seen.add(key)
                    candidates.append(cand)
            # astudy-style LoC entry line: 'Hostetter, Jr., William Taylor A
            # Study of The Divine Liturgy of St John Chrysostom'. The title
            # page's own heading is OCR-garbled ('LI+URGY'), so the catalog
            # entry is the only clean printed title. ponytail: anchored to the
            # LIBRARY OF CONGRESS page + surname-first entry; upgrade when a
            # source prints a clean heading after a garbled one.
            for block in pre_blocks:
                text = (block.get("text") or "").strip()
                entry = re.match(
                    r"(?P<surname>[A-ZÀ-ÖØ-Þ][\w'’\-]+),\s*"
                    r"(?:(?:Jr|Sr|II|III|IV)\.?,\s*)?"
                    r"[A-ZÀ-ÖØ-Þ][\w'’.\- ]{1,40}?\s+(?P<title>(?:A|An|The)\s+\S.*)$",
                    text)
                if not entry:
                    continue
                page = block.get("physical_page_index")
                if not any("LIBRARY OF CONGRESS" in (b.get("text") or "").upper()
                           for b in pre_blocks if b.get("physical_page_index") == page):
                    continue
                title = entry.group("title")
                for sep in (" / ", " -- ", " ; ", " (", " ["):
                    title = title.split(sep)[0]
                title = title.strip(" .")
                if len(title.split()) < 4 or _HEADING_GARBLE_RE.search(title):
                    continue
                key = ("title", json.dumps(title, sort_keys=True, ensure_ascii=False))
                if key not in seen:
                    seen.add(key)
                    candidates.append({"field": "title", "value": title,
                                       "confidence": 0.95, "quote": text})
                break
        # C2 (scanned two-type plan 2026-09-26): parse EVERY sampled page,
        # not just the marker-ranked shortlist — the CJK colophon or LoC CIP
        # can sit on any of the ≤13 sampled pages (使徒教父著作: CIP on p2).
        # Adjacent-page joins try every consecutive pair (CIP spanning two
        # pages), not just the top-2 ranked pages.
        page_text = {}
        for block in pre_blocks:
            page = block.get("physical_page_index")
            if isinstance(page, int):
                page_text.setdefault(page, []).append(block.get("text", ""))
        joined = {p: "\n".join(ts) for p, ts in page_text.items()}
        parse_units = []
        for p in sorted(joined):
            parse_units.append((f"page {p}", joined[p]))
        for p in sorted(joined):
            if p + 1 in joined:
                parse_units.append((f"pages {p}-{p+1}", joined[p] + "\n" + joined[p + 1]))
        for _where, text in parse_units:
            for parsed in (parse_cip(text), parse_loc_cip(text)):
                for cand in parsed:
                    # ponytail: json key — dict values (LoC author) aren't hashable
                    key = (cand["field"], json.dumps(cand["value"], sort_keys=True, ensure_ascii=False))
                    if cand["confidence"] >= 0.95 and key not in seen:
                        seen.add(key)
                        candidates.append(cand)
        # Online reference works print 'First published online: YYYY' in the
        # cite-this-page block — a high-precision deterministic year source
        # that sits off the marker-ranked shortlist.
        if doc_type in {"entry-encyclopedia", "article-journal"}:
            for block in pre_blocks:
                m = _ONLINE_YEAR_RE.search(block.get("text", ""))
                if m:
                    key = ("year", json.dumps(int(m.group(1))))
                    if key not in seen:
                        seen.add(key)
                        candidates.append({"field": "year", "value": int(m.group(1)),
                                           "confidence": 0.99,
                                           "quote": block.get("text", "")})
                    break
        # Imprint copyright lines are high-precision year sources on both
        # pipelines: the scanned OCR blocks and the digital path's
        # build_source_blocks output share the same block shape. Branch
        # priority matters (scanned two-type plan 2026-09-26):
        # an edition-first-publication statement beats a Copyright-prefixed
        # line, which beats a bare © notice. anthony1-letters carries both
        # 'first pub lished in 1995' and 'Copyright ©1990, 1995' (the 1990
        # earlier edition); benedict carries '©2001 Abbaye de Bellefontaine'
        # (the French original) and 'Copyright© 2006 St. Bede's Publications'
        # (this edition). Latin ©-years inside a CJK block are often reprint
        # years, so such a block is ignored unless a Chinese year form
        # matched ('1998年第1版', '出版年份：1998', ...); a CJK block with
        # no year at all is still skipped.
        if doc_type in {"book", "thesis"}:
            year_block = None
            for priority in ("year2", "copyright", None):
                for block in pre_blocks:
                    raw = block.get("text")
                    text = raw if isinstance(raw, str) else ""
                    if not text:
                        continue
                    if _has_cjk(text):
                        cjk_year = _cjk_year(text, priority)
                        if cjk_year is None:
                            continue
                        year_block = (cjk_year, text)
                        break
                    matches = list(_COPYRIGHT_YEAR_RE.finditer(text))
                    if not matches:
                        continue
                    chosen = matches[0] if priority is None \
                        else next((m for m in matches if m.group(priority)), None)
                    if chosen is None:
                        continue
                    year_block = (chosen.group("year") or chosen.group("year2")
                                  or chosen.group("year3"), text)
                    break
                if year_block:
                    break
            if year_block:
                year = int(year_block[0])
                key = ("year", json.dumps(year))
                if key not in seen:
                    seen.add(key)
                    candidates.append({"field": "year", "value": year,
                                       "confidence": 0.95, "quote": year_block[1]})
            else:
                # Scholarly imprints print the year as a Roman numeral
                # (anthony-coptic 'PARISIIS MDCCCCXLIX' → 1949). Only a
                # standalone numeral counts; embedded ones are dates in prose.
                for block in pre_blocks:
                    text = block.get("text", "")
                    if _has_cjk(text):
                        continue
                    year = next((y for line in text.splitlines()
                                 if (y := _roman_year(line))), None)
                    if year:
                        key = ("year", json.dumps(year))
                        if key not in seen:
                            seen.add(key)
                            candidates.append({"field": "year", "value": year,
                                               "confidence": 0.95, "quote": text})
                        break
        # Imprint lines name the publisher and usually a place (book-step1
        # 'CISTERCIAN PUBLICATIONS KALAMAZOO, MICHIGAN'; benedict "St. Bede's
        # Publications Petersham, MA"). Both pipelines supply the block list
        # the seed consumes. The title-page garbles ('Gstercian Publications',
        # 'paBLfcatíons') fail the digit/garble guards, so only a clean
        # imprint seeds. 'edition' is not a suffix word (it would match
        # 'Third Edition'). Chinese imprints ('中华书局', '北京：商务印书馆')
        # are matched by their own full-line rule; _IMPRINT_BLOCK_RE stays
        # Latin-only.
        if doc_type in {"book", "thesis"}:
            for block in pre_blocks:
                raw = block.get("text")
                text = (raw if isinstance(raw, str) else "").strip()
                if not text:
                    continue
                # Phase 3: a repeated imprint line is a running head, not the
                # printed imprint; skip it while an imprint zone exists.
                if is_degenerate_zone((zones or {}).get(block["id"])) \
                        and has_zone_candidate("publisher", zones or {}):
                    logger.warning("Skipping publisher seed from %s zone (another zone could supply it)",
                                   (zones or {}).get(block["id"]))
                    continue
                if _has_cjk(text):
                    found = _cjk_imprint(text)
                    if not found:
                        continue
                    pub, place = found
                    for field, value in (("publisher", pub), ("place", place)):
                        if not value:
                            continue
                        key = (field, json.dumps(value, sort_keys=True, ensure_ascii=False))
                        if key not in seen:
                            seen.add(key)
                            candidates.append({"field": field, "value": value,
                                               "confidence": 0.95, "quote": text})
                    break
                m = _IMPRINT_BLOCK_RE.match(text)
                if not m:
                    continue
                pub = m.group("pub").strip(" .,")
                place = (m.group("place") or "").strip(" .,")
                # A digit anywhere means it is not a bare imprint line
                # ('Gstercian Publications, Inc. 2004' — the year lands in
                # the place group and the publisher is garbled).
                if re.search(r"\d", pub) or (place and re.search(r"\d", place)) \
                        or re.search(r"\bby\b", text, re.IGNORECASE) \
                        or _HEADING_GARBLE_RE.search(pub):
                    continue
                for field, value in (("publisher", pub), ("place", place)):
                    if not value:
                        continue
                    key = (field, json.dumps(value, sort_keys=True, ensure_ascii=False))
                    if key not in seen:
                        seen.add(key)
                        candidates.append({"field": field, "value": value,
                                           "confidence": 0.95, "quote": text})
                break
        # Title pages print the author on a 'by <name>' line (benedict p0
        # 'by Adalbert deVogüé' → Adalbert de Vogüé; the OCR glues the
        # nobiliary particle, so only this seed yields the canonical form).
        # Some title lines carry the author inline ('The Demonstrations of
        # Aphrahat, the Persian Sage' → Aphrahat, the Persian Sage); the LoC
        # catalog block spells the same person its own way ('Aphraates') and
        # must not win.
        if scanned and doc_type in {"book", "thesis"} \
                and "author" not in {cand["field"] for cand in candidates} \
                and "authors" not in {cand["field"] for cand in candidates}:
            for block in pre_blocks:
                text = block.get("text", "").strip()
                byline = re.fullmatch(r"(?i)by\s+(?P<name>[^\n]{2,60})", text)
                person = _latin_person_value(byline.group("name")) if byline else None
                if not person and len(text) <= 80:
                    epithet = re.fullmatch(
                        r"The\s+.+?\sof\s+(?P<person>[A-ZÀ-ÖØ-Þ][\w'’.\- ]+,\s+the\s+"
                        r"[A-ZÀ-ÖØ-Þ][\w'’.\- ]+)", text)
                    if epithet:
                        person = {"literal": epithet.group("person")}
                if person:
                    key = ("authors", json.dumps(person, sort_keys=True, ensure_ascii=False))
                    if key not in seen:
                        seen.add(key)
                        candidates.append({"field": "authors", "value": person,
                                           "confidence": 0.95, "quote": text})
                    break
        # Translator credits on scanned title pages. The name usually sits on
        # the same line (book-step1 'Translated, ... by Robert A. Kitchen and
        # Martien F. G. Parmentier' → two names) but may be a bare 'Translated
        # by' block followed by the name (benedict 'Gerald Malsbary'). CJK
        # colophons put the name before 译 (使徒教父著作 '高陈宝婵 等译').
        if scanned and doc_type in {"book", "thesis"} \
                and "translator" not in {cand["field"] for cand in candidates}:
            texts = [b.get("text", "") for b in pre_blocks]
            for i, text in enumerate(texts):
                m = _TRANSLATOR_LINE_RE.search(text)
                if m and (people := _split_person_list(m.group("names"))):
                    key = ("translator", json.dumps(people, sort_keys=True, ensure_ascii=False))
                    if key not in seen:
                        seen.add(key)
                        candidates.append({"field": "translator", "value": people,
                                           "confidence": 0.95, "quote": text})
                    break
                if re.match(r"(?i)Translat(?:ed|ion)\b[^\n]*\bby\s*$", text.strip()) \
                        and i + 1 < len(texts) and (person := _person_leading(texts[i + 1])):
                    key = ("translator", json.dumps([person], sort_keys=True, ensure_ascii=False))
                    if key not in seen:
                        seen.add(key)
                        candidates.append({"field": "translator", "value": [person],
                                           "confidence": 0.95, "quote": texts[i + 1]})
                    break
                cjk = re.search(r"(?P<n>[\u4e00-\u9fff]{2,4}(?:\s*等)?)译", text)
                if cjk:
                    literal = re.sub(r"\s+", "", cjk.group("n"))
                    key = ("translator", json.dumps([{"literal": literal}],
                                                    sort_keys=True, ensure_ascii=False))
                    if key not in seen:
                        seen.add(key)
                        candidates.append({"field": "translator", "value": [{"literal": literal}],
                                           "confidence": 0.95, "quote": text})
                    break
        # A bare role verb opens a title-page editor credit (anthony-coptic
        # 'EDIDIT' / 'G. GARITTE'; clemens 'HERAUSGEGEBEN' ... 'VON' / 'DR.
        # OTTO STÄHLIN...'). Non-bare lines (fiey/acoptic series editors) are
        # left alone, and the lookahead stays on the verb's page.
        if scanned and doc_type in {"book", "thesis"} \
                and "editor" not in {cand["field"] for cand in candidates}:
            texts = [(b.get("text", ""), b.get("physical_page_index")) for b in pre_blocks]
            for i, (text, page) in enumerate(texts):
                if not re.fullmatch(r"(?i)(EDIDIT|RECENSUIT|CURAVIT|HERAUSGEGEBEN)\.?",
                                    text.strip()):
                    continue
                for j in range(i + 1, min(i + 6, len(texts))):
                    cand_text, cand_page = texts[j]
                    if cand_page != page:
                        break
                    if re.fullmatch(r"(?i)von\.?", cand_text.strip()):
                        nxt = texts[j + 1] if j + 1 < len(texts) \
                            and texts[j + 1][1] == page else None
                        person = _person_leading(nxt[0]) if nxt else None
                        quote = nxt[0] if nxt else cand_text
                    else:
                        person = _person_leading(cand_text)
                        quote = cand_text
                    if not person:
                        continue
                    key = ("editor", json.dumps(person, sort_keys=True, ensure_ascii=False))
                    if key not in seen:
                        seen.add(key)
                        candidates.append({"field": "editor", "value": person,
                                           "confidence": 0.95, "quote": quote})
                    break
        # CJK chief-editor credits (主编) name the edition's editor
        # (使徒教父著作 '黄锡木主编' → 黄锡木). Only a line that ends at the
        # marker counts — the general '主编…副主编…' masthead does not.
        if scanned and doc_type in {"book", "thesis"} \
                and "editor" not in {cand["field"] for cand in candidates}:
            for block in pre_blocks:
                text = block.get("text", "").strip()
                if not text.endswith("主编"):
                    continue
                people = [{"literal": p} for p in re.split(r"\s+", text[:-2].strip())
                          if len(p) >= 2 and _has_cjk(p)]
                if people:
                    key = ("editor", json.dumps(people, sort_keys=True, ensure_ascii=False))
                    if key not in seen:
                        seen.add(key)
                        candidates.append({"field": "editor", "value": people,
                                           "confidence": 0.95, "quote": text})
                break
        # CJK title-page credits. 撰/著 name the author; 編/輯 and
        # 點校/校注/註 name an editor. PaddleOCR often splits the name and the
        # role into adjacent line blocks, so a bare role marker is paired with
        # the nearest preceding name-shaped block on the same page. Only
        # locator-selected bibliographic pages are scanned: a body line that
        # happens to end in 撰 must not become an author.
        if scanned and doc_type in {"book", "thesis"}:
            selected_pages = set()
            for item in selection.get("selected_pages") or []:
                page = item.get("page") if isinstance(item, dict) else item
                if isinstance(page, int):
                    selected_pages.add(page)
            selected_pages.update(
                page for page in (selection.get("fallback_pages") or []) if isinstance(page, int)
            )
            present = {cand["field"] for cand in candidates} | set(accepted)
            for index, block in enumerate(pre_blocks):
                page = block.get("physical_page_index")
                if not selected_pages or not isinstance(page, int) or page + 1 not in selected_pages:
                    continue
                text = block.get("text", "")
                credit = _cjk_imprint_credit(text)
                if credit is None:
                    role = _cjk_role_marker(text)
                    if role is None:
                        continue
                    field = "author" if role in _CJK_AUTHOR_ROLES else "editor"
                    for back in range(index - 1, max(-1, index - 5), -1):
                        previous = pre_blocks[back]
                        if previous.get("physical_page_index") != page:
                            break
                        name = _clean_cjk_credit(previous.get("text", ""))
                        if 2 <= len(name) <= 4 and all("\u4e00" <= char <= "\u9fff" for char in name):
                            credit = (field, name)
                            text = previous.get("text", "")
                            break
                if credit is None:
                    continue
                field, name = credit
                if field in present:
                    continue
                key = (field, json.dumps([{"literal": name}], sort_keys=True, ensure_ascii=False))
                if key in seen:
                    continue
                seen.add(key)
                present.add(field)
                candidates.append({"field": field, "value": [{"literal": name}],
                                   "confidence": 0.95, "quote": text})
        # A sole-heading title (no printed subtitle partner) must not gain a
        # subtitle from another layer: the composed title would diverge.
        heading_no_subtitle = any(c.get("_no_subtitle") for c in candidates
                                  if c["field"] == "title")
        for cand in candidates:
            source_field = cand["field"]
            if source_field not in allowed:
                continue
            if source_field == "subtitle" and heading_no_subtitle:
                continue
            csl_field = _CIP_FIELD_MAP[source_field]
            if csl_field in accepted:
                continue
            value = cand["value"]
            # ponytail: a value ending mid-phrase means the printed line was
            # OCR-truncated (caridi: "...in the Catholic and"); skip the seed
            # and let the LLM read the complete block. Upgrade: LoC parser
            # joins RDA continuation lines across blocks.
            if source_field in ("title", "subtitle") and isinstance(value, str):
                stripped = value.rstrip()
                if stripped.endswith(("/", ":", "：", "-", "—", ",", "，")) or \
                        stripped.casefold().endswith((" and", " or", " of", " the", "与", "和", "及", "或")):
                    logger.warning("Skipping truncated deterministic %s=%r",
                                   source_field, stripped[:50])
                    continue
            if source_field == "year":
                value = {"date-parts": [[int(value)]]}
            elif source_field in ("authors", "translator", "editor"):
                # Heading/credit seeds may already emit CSL-shaped names.
                if isinstance(value, str):
                    value = [{"literal": value}]
                elif isinstance(value, dict):
                    value = [value]
            elif source_field == "author" and isinstance(value, dict):
                value = [value]  # LoC Names: CSL-shaped, needs the list wrap
            elif source_field == "ISBN" and not validate_isbn13(value):
                logger.warning("Rejected deterministic ISBN (checksum): %s", value)
                continue
            if csl_field == "ISBN":
                value = str(value)
            # Locate the block whose text contains the candidate's quote.
            # The parser's quote spans the whole CIP main line, which
            # build_source_blocks may split across paragraph blocks — fall
            # back to any block containing the value's own strings.
            from ..citation_verification import _value_strings
            quote = cand["quote"]
            host = next((b for b in pre_blocks if quote and quote in b.get("text", "")), None)
            if host is None:
                value_strs = [s for s in _value_strings(value) if s and s.strip()]
                host = next((b for b in pre_blocks
                             if any(s in b.get("text", "") for s in value_strs)), None)
                if host is not None:
                    quote = host["text"]
            if host is None:
                logger.warning("Deterministic candidate %s=%r lacks a host block",
                               csl_field, value)
                continue
            # Phase 3: a running head repeats another page's line and a
            # contents entry lists another work's title. Neither may seed a
            # title or publisher while another zone could supply the field.
            seed_zone = (zones or {}).get(host["id"])
            if csl_field in {"title", "publisher"} and is_degenerate_zone(seed_zone) \
                    and has_zone_candidate(csl_field, zones or {}):
                logger.warning("Skipping %s seed from %s zone (another zone could supply it)",
                               csl_field, seed_zone)
                continue
            spans = [{"block_id": host["id"], "quote": quote}]
            supported = validate_block_evidence(csl_field, value, spans, pre_blocks)
            if not supported:
                logger.warning("Rejected deterministic candidate %s=%r: %s",
                               csl_field, value,
                               _rejection_reason(csl_field, value, spans))
                continue
            accepted[csl_field] = value
            evidence[csl_field] = supported
            # Phase 6: a seed starts at 0.90 and falls to 0.50 only when its
            # host block carries no strong marker; a degenerate-zone fallback
            # still scores 0.60 through the ladder.
            cand["_confidence"], cand["_confidence_reason"] = seed_confidence(
                csl_field, host.get("text", ""), seed_zone)
            seeded_fields.append((csl_field, cand))
    except Exception:
        logger.warning("Deterministic candidate seeding failed", exc_info=True)
    return seeded_fields


def _equivalent_candidate_values(csl_field, deterministic, llm):
    """Loose equivalence for the conflict audit (no false conflicts)."""
    from ..citation_verification import _value_strings
    det = {v.casefold().strip() for v in _value_strings(deterministic) if v.strip()}
    llm_s = {v.casefold().strip() for v in _value_strings(llm) if v.strip()}
    if det and (det <= llm_s or llm_s <= det):
        return True
    return (
        isinstance(deterministic, str)
        and isinstance(llm, str)
        and (deterministic.strip() in llm or llm.strip() in deterministic)
    )


def _refine_empty_fields(
    lm: Any,
    accepted: dict[str, Any],
    evidence: dict[str, Any],
    field_drops: dict[str, dict[str, Any]],
    field_confidences: dict[str, float],
    confidence_reasons: dict[str, str],
    field_source: dict[str, str],
    blocks: list[dict[str, Any]],
    zone_by_id: dict[str, str],
    evaluated: set[str],
    selection: dict[str, Any] | None = None,
) -> int:
    """Re-ask only the evaluated fields the main pass left empty.

    One focused question per field, in :data:`refinement.TARGETED_FIELDS`
    priority order and at most ``refinement.TARGETED_MAX_CALLS`` per record. A
    field whose owning zones are absent from the window is never asked. The
    answer enters the record only when :func:`evaluate_block_evidence` passes;
    a rejected attempt stays visible as ``_field_drops[field]["targeted"]``.

    Returns the number of model calls attempted.
    """
    from ..citation_verification import evaluate_block_evidence
    from . import refinement as targeted

    pending = targeted.empty_fields(accepted, evaluated)
    if not pending or lm is None:
        return 0
    predictor = dspy.Predict(RefineMissingField)
    calls = 0
    for field in pending:
        if calls >= targeted.TARGETED_MAX_CALLS:
            break
        excerpts = targeted.owning_blocks(field, blocks, zone_by_id)
        if not excerpts:
            continue
        calls += 1
        excerpt_ids = {block["id"] for block in excerpts}
        try:
            with dspy.context(lm=lm):
                result = predictor(field=field, source_blocks=excerpts)
            value = getattr(result, "value", None)
            span = {"block_id": getattr(result, "block_id", None),
                    "quote": getattr(result, "quote", None)}
            supported, reason = evaluate_block_evidence(field, value, span, blocks)
        except Exception:
            logger.warning("Targeted refinement failed for %s", field, exc_info=True)
            continue
        # The question was scoped to the owning zones; a quote resolved outside
        # them is a wrong-role answer, exactly as Phase 3 judges the main pass.
        resolved = supported.get("spans") if isinstance(supported, dict) and "spans" in supported \
            else [supported]
        if supported and any(isinstance(item, dict) and item.get("block_id") not in excerpt_ids
                             for item in resolved):
            supported, reason = None, "wrong_role"
        if supported:
            accepted[field] = value
            evidence[field] = supported
            field_source[field] = "targeted"
            # Phase 6 ladder, unchanged: an owning-zone exact quote scores 0.95,
            # a normalised match 0.90. A value accepted here is not a seed.
            field_confidences[field], confidence_reasons[field] = \
                confidence_for_evidence(field, supported, blocks, zone_by_id)
            field_drops.pop(field, None)
            logger.info("Targeted refinement filled %s", field)
            continue
        drop = field_drops.setdefault(field, {"reason": reason or "quote_mismatch"})
        drop["targeted"] = "rejected"
        if field == "author" and selection is not None:
            selection.setdefault("author_rejections", []).append({
                "stage": "targeted", "value": value, "citation": span,
                "reason": reason or "quote_mismatch",
                "cited_prompt_blocks": [
                    {"id": block["id"], "text": block["text"]} for block in excerpts
                ],
            })
        logger.warning("Targeted refinement rejected %s: %s", field, reason or "quote_mismatch")
    return calls


def _edition_conflict(record, blocks):
    issued = record.get("issued") or {}
    dates = issued.get("date-parts") if isinstance(issued, dict) else None
    if not dates or not dates[0]:
        return None
    year = str(dates[0][0])
    for page in _pages_from_blocks(blocks):
        text = re.sub(r"\s+", "", page["text"])
        if not re.search(r"CIP数据核字[（(]" + re.escape(year) + r"[）)]", text, re.I):
            continue
        edition = re.search(r"(\d{4})年(?:\d{1,2}月)?第[一二三四五六七八九十\d]+版", text)
        if edition and edition[1] != year:
            return {"page": page["page"], "edition": edition[0], "catalogue_year": year}
    return None


def _duplicate_subtitle(record):
    title, sub = record.get("title"), record.get("subtitle")
    if not isinstance(title, str) or not isinstance(sub, str) or not sub.strip():
        return False
    title, sub = (" ".join(x.casefold().split()) for x in (title, sub))
    return title == sub or (title.endswith(sub) and (
        title[-len(sub)-1] in " :：—–-" or re.fullmatch(r"[一-鿿]{4,}", sub) is not None))


def _series_cover_title_candidate(title, original_evidence, blocks, selection):
    """Find a distinct title leaf when the accepted title is a series cover."""
    from ..citation_verification import validate_block_evidence

    if not isinstance(title, str) or not re.search(r"\bseries$", title.strip(), re.I):
        return None
    rankings = selection.get("python_page_rankings", {})
    covers = {row["page"] for row in rankings.get("cover", []) if row["score"] >= 12}
    spans = original_evidence.get("spans", [original_evidence]) if original_evidence else []
    cited = {span.get("block_id") for span in spans}
    if not any(block["id"] in cited and isinstance(block.get("physical_page_index"), int)
               and block["physical_page_index"] + 1 in covers
               for block in blocks):
        return None

    title_pages = {row["page"] for row in rankings.get("title_page", [])
                   if row["score"] >= 9} - covers
    if len(title_pages) != 1:
        return None
    page = next(iter(title_pages))
    page_blocks = [
        block for block in blocks
        if block.get("physical_page_index") == page - 1 and block["text"].strip()
    ]
    if len(page_blocks) < 2:
        return None
    first, *rest = page_blocks
    title_text = first["text"].strip()
    size = first.get("max_font_size") or 0
    if (not 2 <= len(title_text.split()) <= 30 or "\n" in title_text
            or re.search(r"\bseries$", title_text, re.I)
            or size <= max(block.get("max_font_size") or 0 for block in rest)):
        return None
    support = validate_block_evidence(
        "title", title_text, [{"block_id": first["id"], "quote": title_text}], blocks,
    )
    return (title_text, support) if support else None


_TITLE_REJECT_RE = re.compile(
    r"^\s*(?:by\b|edited by\b|editors?\b|translated by\b|sous la direction de\b|"
    r"herausgegeben von\b|под редакцией\b|isbn\b|issn\b|doi\b|abstract\b|"
    r"contents\b|table of contents\b|chapter\b|part\b|series\b|©|copyright\b|"
    r"published\b|publisher\b|printed\b|vol(?:ume)?\.?\s*\d|no\.?\s*\d|"
    r"to\s+[A-Z][^\n]{0,40}[—._]|主\s*[编編]\s*$)", re.I)
_TITLE_CREDIT_RE = re.compile(r"(?:著|编|編|译|譯|主编|主編|校注|點校|校訂|编著|編著|等)\s*$")
_TITLE_NOISE_RE = re.compile(
    r"(?:图书在版编目|CIP数据核字|版权所有|侵权必究|版权信息|出版发行|责任编辑|"
    r"^(?:研究|工作|技[术術]|年度|政策)[报報]告$|"
    r"开本|開本|印张|印張|字数|字數|定价|定價|版次|印次|版权所有|版權所有)|"
    r"\b(?:archive\.org|scholarworks|digital commons|institutional repository|"
    r"accepted manuscript|all rights reserved|dissertation|partial fulfillment|"
    r"graduate school|submitted to|presented to|supervisor|committee|"
    r"editors?|eds?\.?|https?://|www\.|about the book|about the author)\b|"
    r"\bISBN(?:-1[03])?\b|\bISSN\b|\bDOI\b|@|"
    r"^[A-ZÀ-ÖØ-Þ][\w'’.-]+,\s*[A-ZÀ-ÖØ-Þ]", re.I)


def _rejected_title_block(block):
    text = str(block.get("text") or "").strip()
    if not text or len(text.split()) > 60 or len(text) > 400:
        return True
    from .identifiers import ownership_label, reference_page, repository_banner

    if reference_page(text) or ownership_label(text) or repository_banner(text):
        return True
    if _TITLE_REJECT_RE.search(text) or _TITLE_CREDIT_RE.search(text):
        return True
    if _TITLE_NOISE_RE.search(text):
        return True
    if _FRONTMATTER_VOCAB_RE.search(text) or _SERIES_VOCAB_RE.search(text):
        return True
    if _IMPRINT_BLOCK_RE.match(text) or re.search(
            r"(?:出版社|出版集团|书局|書局|印书馆|印書館)$", text.strip()):
        return True
    if re.search(r"\b(?:19|20)\d{2}\b", text) and len(text.split()) <= 8:
        return True
    return False


def _title_continuation(block):
    """A smaller adjacent title-page line that continues the title or subtitle."""
    if _rejected_title_block(block):
        return False
    text = re.sub(r"\s+", " ", str(block.get("text") or "")).strip()
    if not text:
        return False
    if re.search(r"[（(]\s*第\s*[0-9一二三四五六七八九十]+\s*[册冊版卷]", text):
        return False
    if re.search(r"第\s*[0-9一二三四五六七八九十]+\s*[卷册冊]|\b(?:volume|vol\.?|part|edition)\b|\d+卷", text, re.I):
        return not re.search(r"[0-9０-９]", text) or bool(re.fullmatch(
            r"第\s*[0-9一二三四五六七八九十]+\s*[卷册冊]", text))
    words = text.split()
    if len(words) >= 3 and any(word.casefold() in {
            "a", "an", "the", "of", "for", "and", "in", "to", "on", "with"} for word in words):
        return True
    return (any("\u4e00" <= char <= "\u9fff" for char in text) and len(text) <= 60
            and not re.search(r"[0-9０-９]", text) and "期" not in text)


def _clipped_title_candidate(title, evidence, blocks):
    """Recover a cut-off word only when two running heads agree."""
    from ..citation_verification import validate_block_evidence

    if not isinstance(title, str) or len(title) < 12 or not isinstance(evidence, dict):
        return None
    original = next((b for b in blocks if b.get("id") == evidence.get("block_id")), None)
    if not original or original.get("text", "").strip() != title:
        return None
    box, size = original.get("bbox") or [], original.get("page_size") or []
    if len(box) != 4 or not size or box[2] < size[0] - 1:
        return None
    matches = {}
    for block in blocks:
        page = block.get("physical_page_index")
        if page is None or page == original.get("physical_page_index") or block.get("reading_order") != 0:
            continue
        match = re.fullmatch(
            r"(" + re.escape(title) + r"[^\W\d_]{1,4})\s+(?:[·|–—-]\s*)?\d+",
            (block.get("text") or "").strip(),
        )
        if match:
            matches.setdefault(match[1], {})[page] = block
    if len(matches) != 1:
        return None
    value, pages = next(iter(matches.items()))
    if len(pages) < 2:
        return None
    quote = {"block_id": next(iter(pages.values()))["id"], "quote": value}
    support = validate_block_evidence("title", value, quote, blocks)
    return (value, support) if support else None


def _title_leaf_candidate(blocks, selection, authors=()):
    """Reconstruct a title leaf from the title page, joining adjacent lines.

    Returns ``{"title", "subtitle", "full_title", "spans", "support",
    "subtitle_support", "page", "score"}`` or ``None``. Every value is gated by
    exact source spans; this never invents text.
    """
    from ..citation_verification import validate_block_evidence

    if not selection:
        return None
    selected_pages = selection.get("selected_pages") or []
    ranked_pages = []
    for item in selected_pages:
        if not isinstance(item, dict) or not isinstance(item.get("page"), int):
            continue
        role = str(item.get("role") or "").casefold()
        if "title" in role or "masthead" in role:
            ranked_pages.append((0, item["page"]))
        elif "cover" in role:
            ranked_pages.append((1, item["page"]))
    if ranked_pages:
        target_page = sorted(ranked_pages)[0][1]
    else:
        rankings = selection.get("python_page_rankings") or {}
        for role, threshold in (("title_page", 9), ("cover", 12)):
            rows = [row for row in rankings.get(role, []) if row.get("score", 0) >= threshold]
            if rows:
                target_page = max(rows, key=lambda row: row.get("score", 0)).get("page")
                break
        else:
            return None
    if not isinstance(target_page, int):
        return None
    page_blocks = [block for block in blocks
                   if block.get("physical_page_index") == target_page - 1
                   and isinstance(block.get("text"), str) and block["text"].strip()]
    if not page_blocks:
        return None
    page_blocks.sort(key=lambda block: (block.get("bbox") or [0, 0])[1]
                     if isinstance(block.get("bbox"), list) and len(block["bbox"]) >= 2 else 0)
    # Keep bylines as boundaries, including family-first names without spaces.
    def compact(value):
        return "".join(value.split()).casefold()

    bylines = set()
    for person in authors or ():
        if isinstance(person, dict):
            given, family = person.get("given") or "", person.get("family") or ""
            bylines.update(map(compact, (given + family, family + given, person.get("literal") or "")))
        elif isinstance(person, str):
            bylines.add(compact(person))
    bylines.discard("")

    def rejected(block):
        return compact(block["text"]) in bylines or _rejected_title_block(block)

    acceptable = [block for block in page_blocks if not rejected(block)]
    if not acceptable:
        return None
    sizes = [float(block.get("max_font_size") or 0) for block in acceptable]
    max_size = max(sizes) if sizes else 0.0
    selected = []
    if max_size > 0:
        top_index = max(range(len(page_blocks)),
                        key=lambda index: float(page_blocks[index].get("max_font_size") or 0)
                        if not rejected(page_blocks[index]) else -1)
        threshold = max_size * 0.75
        accepted_indices = [
            index for index, block in enumerate(page_blocks)
            if not rejected(block)
            and float(block.get("max_font_size") or 0) >= threshold
        ]
        if top_index in accepted_indices:
            selected_indices = [top_index]
            current = top_index
            while current - 1 in accepted_indices and len(selected_indices) < 4:
                current -= 1
                selected_indices.append(current)
            current = top_index
            while current + 1 in accepted_indices and len(selected_indices) < 4:
                current += 1
                selected_indices.append(current)
            selected = [page_blocks[index] for index in sorted(selected_indices)]
        else:
            selected = [page_blocks[top_index]]
    else:
        for block in page_blocks:
            if rejected(block):
                if selected:
                    break
                continue
            selected.append(block)
            if len(selected) >= 3:
                break
    if not selected:
        return None
    # Include a smaller adjacent subtitle/volume line when it clearly continues
    # the title (for example '第四卷' or 'questions & answers').
    selected_indices = {page_blocks.index(block) for block in selected}
    expanded = set(selected_indices)
    for anchor in sorted(selected_indices):
        for neighbour in (anchor - 1, anchor + 1):
            if neighbour in expanded or not 0 <= neighbour < len(page_blocks):
                continue
            if len(expanded) >= len(selected_indices) + 2:
                break
            if compact(page_blocks[neighbour]["text"]) not in bylines and _title_continuation(page_blocks[neighbour]):
                expanded.add(neighbour)
    selected = [page_blocks[index] for index in sorted(expanded)]
    selected.sort(key=lambda block: page_blocks.index(block))

    def clean(text):
        return re.sub(r"\s+", " ", str(text).replace("\u00ad", "")).strip()

    parts = [clean(block["text"]) for block in selected if clean(block["text"])]
    if not parts:
        return None
    full_title = " ".join(parts)
    title, subtitle = full_title, None
    match = re.search(r"[:：]\s*", full_title)
    if match and len(full_title[:match.start()].strip()) >= 2 and len(full_title[match.end():].strip()) >= 3:
        title = full_title[:match.start()].strip()
        subtitle = full_title[match.end():].strip()
    spans = [{"block_id": block["id"], "quote": block["text"].strip()} for block in selected]
    support = validate_block_evidence("title", title, spans, blocks)
    if support is None and subtitle is not None:
        support = validate_block_evidence("title", full_title, spans, blocks)
        if support is not None:
            title, subtitle = full_title, None
    if support is None:
        return None
    subtitle_support = (validate_block_evidence("subtitle", subtitle, spans, blocks)
                        if subtitle else None)
    return {
        "title": title, "subtitle": subtitle, "full_title": full_title,
        "spans": spans, "support": support, "subtitle_support": subtitle_support,
        "page": target_page, "score": max_size,
    }


def _run_dspy_extraction(
    source_text: str,
    doc_type: str,
    config: IngestionConfig | None = None,
    region_hints: list[str] | None = None,
    source_blocks: list[dict[str, Any]] | None = None,
    candidate_regions: list[dict[str, Any]] | None = None,
    total_pages: int | None = None,
    content_list: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Locate/classify PDF pages, extract and validate, with at most one refinement."""
    from ..citation_verification import HOST_FIELDS, evaluate_block_evidence, validate_block_evidence
    from ..csl import evaluation_fields
    from .common import doc_type_to_csl_type
    cfg = config or IngestionConfig()
    # Phase 6: a misconfigured threshold fails before any model call.
    threshold = review_threshold(cfg)
    blocks = source_blocks if source_blocks is not None else [
        {"id": f"text_{i}", "text": text, "char_start": start}
        for i, (start, text) in enumerate(
            (m.start(), m.group()) for m in re.finditer(r"[^\n]+", source_text)
        ) if text.strip()
    ]
    if not blocks:
        return {}
    # Stage 2 (advisory): a deterministic type verdict is recorded for audit
    # only. It must not change doc_type, prompts, deterministic seeds or the
    # locator's answer; a later stage wires it into policy.
    modern_routing = getattr(cfg, "modern_pdf_routing", False)
    scope_info = None
    if modern_routing:
        from .identifiers import detect_file_scope

        scope_info = detect_file_scope(
            blocks, total_pages, explicit_pages=bool(getattr(cfg, "pages", None)))
    doc_type_judgement = judge_document_type(
        blocks, page_count=total_pages, override=cfg.doc_type_override,
        modern=modern_routing,
        scoped=bool((scope_info and scope_info.get("length_prior_zero")) or getattr(cfg, "pages", None)),
        scope_info=scope_info, length_policy=getattr(cfg, "pdf_length_policy", "soft"))
    selection = None
    located = False
    lm = None
    pre_blocks = blocks  # full pre-locate block list for deterministic candidates
    if total_pages is not None:
        try:
            lm = get_llm_model(cfg.llm_model, temperature=0.1)
            located_blocks, selection = locate_bibliographic_pages(blocks, total_pages, cfg, lm, doc_type)
            located = selection.get("status") != "failed"
        except Exception:
            logger.warning("Bibliographic page selection failed", exc_info=True)
            selection = {"status": "failed"}
            located_blocks = []
        # Phase 1 ships both behaviours behind --evidence-window so the two can
        # be measured against each other: "range" feeds every block in the
        # configured window, "locator" keeps the pages the locator chose.
        excluded = set(selection.get("excluded_reference_pages", []))
        if excluded:
            pre_blocks = [b for b in pre_blocks if not isinstance(b.get("physical_page_index"), int)
                          or b["physical_page_index"] + 1 not in excluded]
        window_blocks = _page_window_blocks(pre_blocks, cfg, total_pages)
        if getattr(cfg, "evidence_window", "locator") == "range" or not located_blocks:
            blocks = window_blocks
        else:
            blocks = located_blocks
        if not blocks:
            return {"_bibliographic_selection": selection, "_citation_status": "incomplete",
                    "_doc_type_judgement": doc_type_judgement}
        if located and selection.get("document_type") != "unknown":
            doc_type = {"chapter": "bookchapter", "article-journal": "journal",
                        "standard": "report", "issue": "document"}.get(
                selection["document_type"], selection["document_type"])
        elif getattr(cfg, "modern_pdf_routing", False) and not cfg.doc_type_override:
            doc_type = "unknown"
        # An 'unknown' type means the page locator found the front matter but
        # could not confirm what the document is. Extraction still runs over
        # the window with the caller's doc_type and no forced type: discarding
        # it would leave the filename as the only title.
    ranked = ([{**b, "score": 0} for b in blocks] if located else
              gather_evidence_candidates(blocks, " ".join(region_hints or [])))
    for block in ranked:
        physical = block.get("physical_page_index")
        for region in ([] if located else candidate_regions or []):
            start, end = region.get("start_page"), region.get("end_page")
            if isinstance(physical, int) and isinstance(start, int) and isinstance(end, int) and start <= physical + 1 <= end:
                block["score"] += 12 if region["role"] in {"imprint", "front_matter"} else -20 if region["role"] == "bibliography" else 0
    ranked.sort(key=lambda block: -block["score"])
    accepted, evidence, used = {}, {}, set()
    field_drops: dict[str, dict[str, Any]] = {}
    field_confidences: dict[str, float] = {}
    confidence_reasons: dict[str, str] = {}
    field_source: dict[str, str] = {}
    # Phase 3 (plan v2 §3): one rule-based labelling pass over the window.
    # The prompt reads identity zones first and furniture last; the block set
    # itself is unchanged (Phase 1 owns the window). Built before the locator's
    # type is accepted so its evidence can be scored too.
    zone_by_id = {block["id"]: block["zone"]
                  for block in label_zones(pre_blocks, page_count=total_pages)}
    if located and selection.get("document_type") != "unknown":
        accepted["type"] = selection["document_type"]
        evidence["type"] = validate_block_evidence(
            "type", accepted["type"], selection["type_evidence"], pre_blocks)
        if evidence["type"] is not None:
            field_confidences["type"], confidence_reasons["type"] = confidence_for_evidence(
                "type", evidence["type"], pre_blocks, zone_by_id)
    # Phase 2 (plan v2 §3.5-3.7): deterministic CIP/LoC candidates seeded
    # with evidence-gated confidence; recurring watermark lines dropped from
    # non-ranked pages before the LLM sees them.
    scan_annotations, scan_ranked = _deterministic_scan(pre_blocks)
    blocks, ranked = _filter_repeated_lines(blocks, ranked, scan_ranked)
    if getattr(cfg, "zone_ranking", True):
        ranked = rank_zones([{**block, "zone": zone_by_id.get(block["id"], "body")}
                             for block in ranked])
    script = _script_profile("".join(str(block.get("text") or "") for block in pre_blocks))
    tail_pages = (
        list(range(max(1, total_pages - 2), total_pages + 1))
        if total_pages and total_pages >= 4 else []
    )
    seed_selection = selection
    if script in {"japanese", "korean", "chinese"} and tail_pages:
        seed_selection = {**(selection or {}), "fallback_pages": tail_pages}
    seeded = _seed_deterministic_candidates(
        pre_blocks, scan_annotations, scan_ranked, seed_selection, accepted, evidence,
        content_list=content_list, zones=zone_by_id)
    for csl_field, cand in seeded:
        field_confidences[csl_field] = cand["_confidence"]
        confidence_reasons[csl_field] = cand["_confidence_reason"]
    if modern_routing and doc_type in {"report", "document", "paper-conference"}:
        csl_type = doc_type
    else:
        csl_type = doc_type_to_csl_type(doc_type)
    hybrid = getattr(cfg, "evidence_window", None) == "hybrid"
    signature = ExtractDocumentMetadata
    if hybrid and (cfg.doc_type_override or (selection or {}).get("status") == "selected"):
        signature = _PDF_EXTRACTION_SIGNATURES.get(csl_type, signature)
    if selection is not None and hybrid:
        selection["extraction_signature"] = signature.__name__
    profile = evaluation_fields({"type": csl_type}, "digital_pdf")
    if signature is ExtractThesisMetadata:
        profile.add("genre")
    profile |= {"publisher-place", "subtitle", "collection-title", "collection-number"}
    # A scanned title seeded from a lone heading with no printed subtitle
    # partner (使徒教父著作, PSALMS AND THE LIFE OF FAITH) must not gain an
    # LLM-invented subtitle: the composed title would then diverge.
    if any(csl_field == "title" and cand.get("_no_subtitle") for csl_field, cand in seeded):
        profile.discard("subtitle")
    carry: list[dict] = []
    last_values = None
    model_proposals: dict[str, Any] = {}
    predictor = None
    try:
        if lm is None:
            lm = get_llm_model(cfg.llm_model, temperature=0.1)
        predictor = dspy.Predict(signature)
        for attempt in range(2):
            selected, remaining = list(carry), 12000 - sum(len(block["text"]) for block in carry)
            page_allowance: dict[int, int] = {}
            page_count = len({b.get("physical_page_index") for b in ranked})
            for block in ranked:
                if remaining <= 0:
                    break
                if block["id"] in used or block["score"] < 0:
                    continue
                available = remaining
                if located:
                    page = block["physical_page_index"]
                    available = min(remaining, page_allowance.setdefault(page, 12000 // max(page_count, 1)))
                text = block["text"][:available]
                if not text:
                    continue
                selected.append({**block, "text": text})
                used.add(block["id"])
                remaining -= len(text)
                if located:
                    page_allowance[page] -= len(text)
            if not selected:
                break
            if attempt == 0:
                carry = selected[:4]
            with dspy.context(lm=lm):
                result = predictor(source_blocks=selected, doc_type=doc_type,
                                   bibliographic_pages=selection.get("selected_pages", []) if selection else [],
                                   missing_fields=[f for f in sorted(profile) if f not in accepted])
            values, citations = result.csl, result.field_evidence
            if not isinstance(values, dict) or not isinstance(citations, dict):
                continue
            # Every proposal is kept for arbitration: the final attempt may
            # break out of the loop before it could be recorded as last_values.
            for field in HOST_FIELDS:
                if field in values:
                    model_proposals[field] = values[field]
            for field in HOST_FIELDS:
                if field in accepted or field not in values:
                    continue
                if (field == "type" and located
                        and selection.get("document_type") not in (None, "unknown")
                        and values[field] != selection["document_type"]):
                    field_drops[field] = {"reason": "wrong_role",
                                          "quote": _evidence_quote(citations.get(field))}
                    continue
                supported, reason = evaluate_block_evidence(
                    field, values[field], citations.get(field), selected)
                # Diagnose a rejected citation outside the prompt without accepting it.
                if (reason == "not_found" and field in {"title", "publisher"}
                        and has_zone_candidate(field, zone_by_id)):
                    rejected, _ = evaluate_block_evidence(
                        field, values[field], citations.get(field), pre_blocks)
                    if evidence_zone(rejected, zone_by_id):
                        reason = "wrong_role"
                if field == "author" and reason == "quote_mismatch":
                    supported = _pdf_byline_evidence(
                        values[field], citations.get(field), selected, selection, pre_blocks)
                if supported:
                    # Phase 3: a running head or contents line may not supply
                    # a title or publisher while another zone could.
                    if field in {"title", "publisher"}:
                        chosen_zone = evidence_zone(supported, zone_by_id)
                        if chosen_zone and has_zone_candidate(field, zone_by_id):
                            field_drops[field] = {
                                "reason": "wrong_role",
                                "quote": _evidence_quote(citations.get(field))}
                            logger.warning("Rejected %s from %s zone (another zone could supply it)",
                                           field, chosen_zone)
                            continue
                    accepted[field], evidence[field] = values[field], supported
                    field_drops.pop(field, None)
                    # Phase 6: score the rung the evidence gate actually used.
                    field_confidences[field], confidence_reasons[field] = \
                        confidence_for_evidence(field, supported, selected, zone_by_id)
                else:
                    # Never drop a field silently: the audit carries why and
                    # the quote the model offered.
                    field_drops[field] = {"reason": reason or "quote_mismatch",
                                          "quote": _evidence_quote(citations.get(field))}
                    if field == "author" and selection is not None:
                        citation = citations.get(field)
                        spans = citation.get("spans", citation) if isinstance(citation, dict) else citation
                        spans = spans if isinstance(spans, list) else [spans]
                        block_ids = [
                            span.get("block_id") for span in spans[:8] if isinstance(span, dict)
                        ]
                        selection.setdefault("author_rejections", []).append({
                            "value": values[field], "citation": citation, "reason": reason,
                            "cited_prompt_blocks": [
                                {"id": block["id"], "text": block["text"]}
                                for block in selected if block["id"] in block_ids
                            ],
                        })
                    logger.warning("Rejected host field %s (%s doc_type=%s): %s",
                                   field, len(selected), doc_type,
                                   _rejection_reason(field, values[field], citations.get(field)))
            essential = {"title", "issued", "type"}
            if doc_type in {"book", "bookchapter"}:
                essential.add("publisher")
            if essential <= accepted.keys() and ("author" in accepted or "editor" in accepted):
                break
            last_values = values
    except Exception:
        logger.warning("DSPy host metadata extraction failed", exc_info=True)
    # CJK colophon fallback: Japanese 奥付, Korean 간기/판권 and Chinese 牌記/
    # 版權頁 carry the imprint that front matter often lacks. One focused pass
    # over the last three pages, only when a required field is still missing.
    recovery_pages = tail_pages if script in {"japanese", "korean", "chinese"} else []
    progressive = hybrid and total_pages is not None and csl_type in {"book", "chapter", "thesis"}
    if progressive:
        from .pdf_recovery import recover

        def focused_predict(snippets, pages, fields):
            with dspy.context(lm=lm):
                return predictor(
                    source_blocks=snippets, doc_type=doc_type,
                    bibliographic_pages=[{"page": page, "role": "field recovery"} for page in pages],
                    missing_fields=fields,
                )

        unused = {b["physical_page_index"] + 1 for b in pre_blocks
                  if isinstance(b.get("physical_page_index"), int) and b["id"] not in used}
        ranked_imprints = (selection or {}).get("python_page_rankings", {}).get("imprint", [])
        fallback = [item["page"] for item in ranked_imprints] + recovery_pages
        recovery = recover(
            pre_blocks, accepted, evidence, field_confidences, confidence_reasons,
            field_source, field_drops, zone_by_id, threshold,
            focused_predict if predictor is not None else None,
            [page for page in fallback if page in unused], _edition_conflict(accepted, pre_blocks),
            used=used,
        )
        selection = dict(selection or {}, recovery=recovery, recovery_pages=recovery["recovery_pages"])
        if recovery["calls"]:
            selection["recovery_reason"] = "field_evidence"
        recovery_pages = []
    if predictor is not None and recovery_pages:
        missing_required = (
            any(field not in accepted for field in ("publisher", "issued"))
            or not ("author" in accepted or "editor" in accepted)
        )
        tail_blocks = [
            block for block in pre_blocks
            if isinstance(block.get("physical_page_index"), int)
            and block["physical_page_index"] + 1 in recovery_pages
            and block.get("id") not in used
        ]
        if missing_required and tail_blocks:
            tail_selected: list[dict] = []
            remaining_chars = 6000
            per_page = 6000 // max(len(recovery_pages), 1)
            allowance: dict[int, int] = {}
            for block in tail_blocks:
                index = block["physical_page_index"]
                available = min(remaining_chars, allowance.setdefault(index, per_page))
                text = str(block.get("text") or "")[:available]
                if not text:
                    continue
                tail_selected.append({**block, "text": text})
                remaining_chars -= len(text)
                allowance[index] -= len(text)
            if tail_selected:
                try:
                    with dspy.context(lm=lm):
                        tail_result = predictor(
                            source_blocks=tail_selected,
                            doc_type=doc_type,
                            bibliographic_pages=[{"page": page, "role": "imprint or colophon"}
                                                 for page in recovery_pages],
                            missing_fields=[field for field in sorted(profile) if field not in accepted],
                        )
                    values, citations = tail_result.csl, tail_result.field_evidence
                    if isinstance(values, dict) and isinstance(citations, dict):
                        for field in HOST_FIELDS:
                            if field in accepted or field not in values or field == "type":
                                continue
                            supported, _reason = evaluate_block_evidence(
                                field, values[field], citations.get(field), tail_selected)
                            if not supported:
                                continue
                            accepted[field], evidence[field] = values[field], supported
                            field_drops.pop(field, None)
                            field_confidences[field], confidence_reasons[field] = (
                                confidence_for_evidence(field, supported, tail_selected, zone_by_id)
                            )
                    audit = dict(selection or {})
                    if hybrid:
                        audit["recovery_pages"] = sorted({b["physical_page_index"] + 1 for b in tail_selected})
                        audit["recovery_reason"] = "missing_imprint_fields"
                    else:
                        audit["fallback_pages"] = recovery_pages
                        audit["fallback_reason"] = "cjk_missing_fields"
                    selection = audit
                    logger.info("Bibliographic recovery pass added pages %s", recovery_pages)
                except Exception:
                    logger.warning("Bibliographic recovery pass failed", exc_info=True)
    # Phase 2 §3.7 audit: deterministic seeds win over LLM proposals by
    # confidence; disagreements are recorded, never silently dropped.
    # Phase 3 §Explicit arbitration: a deterministic seed wins a disagreement
    # with the model, and both values are recorded so the choice is auditable.
    # Agreement records nothing; a model-only field is kept as before.
    field_conflicts: dict[str, dict[str, Any]] = {}
    if seeded:
        conflicts = []
        for csl_field, cand in seeded:
            llm_value = model_proposals.get(csl_field) or (last_values or {}).get(csl_field)
            if llm_value and not _equivalent_candidate_values(csl_field, cand["value"], llm_value):
                conflicts.append({
                    "field": csl_field,
                    "deterministic_value": cand["value"],
                    "llm_value": llm_value,
                    "confidence": cand["confidence"],
                })
                field_conflicts[csl_field] = {
                    "seed": accepted.get(csl_field, cand["value"]),
                    "model": llm_value,
                    "chosen": "seed",
                }
        if conflicts:
            # Audit-only key (underscore namespace, never a CSL field).
            accepted["_metadata_conflicts"] = conflicts
    # A title/publisher that had to come from a running head or a contents
    # line (no other zone could supply it) is auditable, never silent.
    for field in ("title", "publisher"):
        if field in accepted:
            fallback = evidence_zone(evidence.get(field), zone_by_id)
            if fallback:
                field_conflicts.setdefault(field, {})["fallback_zone"] = fallback
    if field_conflicts:
        accepted["_field_conflicts"] = field_conflicts
    # Phase 7: only the fields still absent get one focused question each, and
    # only when an LM is configured. `evaluated` is the field profile for this
    # document type, so a journal article never re-asks for a publisher.
    if lm is not None:
        try:
            _refine_empty_fields(
                lm, accepted, evidence, field_drops, field_confidences,
                confidence_reasons, field_source, blocks, zone_by_id,
                {field for field in profile if field not in accepted}, selection=selection)
        except Exception:
            logger.warning("Targeted field refinement failed", exc_info=True)
    conflict = _edition_conflict(accepted, pre_blocks)
    if conflict:
        accepted["_edition_conflict"] = conflict
        field_confidences["issued"] = 0.0
        confidence_reasons["issued"] = "catalogue_edition_conflict"
    compare_titles = (getattr(cfg, "compare_pdf_titles", False) or modern_routing)
    if compare_titles and selection is not None:
        series = None
        if csl_type == "book" and not accepted.get("subtitle"):
            series = _series_cover_title_candidate(
                accepted.get("title"), evidence.get("title"), pre_blocks, selection,
            )
        clipped = _clipped_title_candidate(accepted.get("title"), evidence.get("title"), pre_blocks)
        if series or clipped:
            title, support = series or clipped
            selection["title_comparison"] = {
                "previous": {"value": accepted["title"], "evidence": evidence["title"]},
                "selected": {"value": title, "evidence": support},
                "chosen": "candidate",
                "reason": "series_cover_vs_title_page" if series else "clipped_title_recovered",
            }
            accepted["title"], evidence["title"] = title, support
            field_source["title"] = "title_page" if series else "running_header"
            field_confidences["title"], confidence_reasons["title"] = confidence_for_evidence(
                "title", support, pre_blocks, zone_by_id,
            )
        elif csl_type in {"book", "report", "document", "thesis", "article-journal"}:
            candidate = _title_leaf_candidate(pre_blocks, selection, accepted.get("author"))
            accepted_title = accepted.get("title")
            if candidate is not None:
                def norm(value):
                    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()

                accepted_evidence = evidence.get("title")
                accepted_pages = set()
                if isinstance(accepted_evidence, dict):
                    locator = accepted_evidence.get("locator") or {}
                    if isinstance(locator.get("physical_page_index"), int):
                        accepted_pages.add(locator["physical_page_index"] + 1)
                    for span in accepted_evidence.get("spans") or []:
                        if isinstance(span, dict) and isinstance(span.get("locator"), dict):
                            index = span["locator"].get("physical_page_index")
                            if isinstance(index, int):
                                accepted_pages.add(index + 1)
                rankings = selection.get("python_page_rankings") or {}
                title_pages = {row["page"] for row in rankings.get("title_page", [])
                               if row.get("score", 0) >= 9}
                selected_title_pages = {
                    item.get("page") for item in selection.get("selected_pages") or []
                    if isinstance(item, dict) and "title" in str(item.get("role") or "").casefold()
                }
                candidate_page = candidate["page"]
                author_names = []
                for name in accepted.get("author") or []:
                    if isinstance(name, dict):
                        literal = name.get("literal") or " ".join(
                            part for part in (name.get("given"), name.get("family")) if part)
                    else:
                        literal = str(name)
                    if literal.strip():
                        author_names.append(norm(literal))
                author_candidate = bool(author_names) and all(
                    name in norm(candidate["title"]) for name in author_names)
                reason = None
                chosen = None
                if not accepted_title:
                    reason = "missing_title_recovered"
                    chosen = candidate
                elif norm(accepted_title) == norm(candidate["title"]):
                    if candidate.get("subtitle") and not accepted.get("subtitle") \
                            and candidate.get("subtitle_support"):
                        accepted["subtitle"] = candidate["subtitle"]
                        evidence["subtitle"] = candidate["subtitle_support"]
                        field_source["subtitle"] = "title_page"
                        field_confidences["subtitle"], confidence_reasons["subtitle"] = (
                            confidence_for_evidence("subtitle", candidate["subtitle_support"],
                                                    pre_blocks, zone_by_id))
                        selection["title_comparison"] = {
                            "previous": {"value": accepted_title, "evidence": accepted_evidence},
                            "selected": {"value": accepted["title"], "subtitle": candidate["subtitle"],
                                         "evidence": candidate["support"]},
                            "chosen": "candidate",
                            "reason": "subtitle_reconstructed",
                        }
                elif (not author_candidate and candidate_page in title_pages
                      and candidate_page in selected_title_pages
                      and (not accepted_pages or not (accepted_pages & title_pages))):
                    accepted_blocks = [b for b in pre_blocks
                                       if isinstance(accepted_evidence, dict)
                                       and b.get("id") == accepted_evidence.get("block_id")]
                    accepted_text = " ".join(str(b.get("text") or "") for b in accepted_blocks)
                    from .identifiers import ownership_label, reference_page, repository_banner
                    wrong_role = bool(accepted_text) and (
                        ownership_label(accepted_text) or bool(repository_banner(accepted_text))
                        or reference_page(accepted_text))
                    accepted_cover = any(
                        row.get("page") in accepted_pages
                        for row in rankings.get("cover", [])[:3] if row.get("score", 0) >= 10)
                    if not accepted_title or wrong_role or accepted_cover:
                        reason = "title_page_over_other_page"
                        chosen = candidate
                elif (not accepted.get("subtitle") and not author_candidate
                      and accepted_title and candidate["page"] in selected_title_pages
                      and norm(candidate["title"]).startswith(norm(accepted_title))
                      and len(norm(candidate["title"])) > len(norm(accepted_title))
                      and len(candidate["spans"]) >= 2
                      and any(span.get("block_id") == (accepted_evidence or {}).get("block_id")
                              for span in candidate["spans"] if isinstance(span, dict))):
                    reason = "multiline_title_completion"
                    chosen = candidate
                if chosen and reason:
                    title = chosen["title"]
                    support = chosen["support"]
                    previous = {"value": accepted_title, "evidence": accepted_evidence}
                    selection["title_comparison"] = {
                        "previous": previous,
                        "selected": {"value": title, "evidence": support},
                        "chosen": "candidate", "reason": reason,
                        "candidate_page": chosen["page"],
                    }
                    accepted["title"], evidence["title"] = title, support
                    field_source["title"] = "title_page"
                    field_confidences["title"], confidence_reasons["title"] = confidence_for_evidence(
                        "title", support, pre_blocks, zone_by_id,
                    )
                    if chosen.get("subtitle") and not accepted.get("subtitle") \
                            and chosen.get("subtitle_support"):
                        accepted["subtitle"] = chosen["subtitle"]
                        evidence["subtitle"] = chosen["subtitle_support"]
                        field_source["subtitle"] = "title_page"
                        field_confidences["subtitle"], confidence_reasons["subtitle"] = (
                            confidence_for_evidence("subtitle", chosen["subtitle_support"],
                                                    pre_blocks, zone_by_id))
                elif accepted_title and norm(accepted_title) != norm(candidate["title"]):
                    selection["title_comparison"] = {
                        "previous": {"value": accepted_title, "evidence": accepted_evidence},
                        "selected": {"value": candidate["title"], "evidence": candidate["support"]},
                        "chosen": "accepted",
                        "reason": "kept_accepted_title",
                        "candidate_page": candidate["page"],
                    }
        if (isinstance(accepted.get("title"), str)
                and re.search(r"\bseries$", accepted["title"].strip(), re.I)
                and (selection.get("title_comparison") or {}).get("chosen") != "candidate"):
            # Keep the quoted value available to an explicitly invoked reviewer.
            field_confidences["title"] = 0.0
            confidence_reasons["title"] = "possible_series_title"
    if _duplicate_subtitle(accepted):
        for mapping in (accepted, evidence, field_source, field_confidences,
                        confidence_reasons, field_drops):
            mapping.pop("subtitle", None)
    if field_source:
        accepted["_field_source"] = field_source
    if accepted:
        accepted["_field_evidence"] = evidence
    if field_drops:
        accepted["_field_drops"] = field_drops
    # Phase 6: every accepted field carries a confidence; every absent field
    # already has a `_field_drops` reason. The queue is a report, not an action.
    evaluated = {field for field in accepted if not field.startswith("_")}
    for field in evaluated:
        if field not in field_confidences:
            # Only the locator's own type can be accepted without a resolved
            # span; score it low so the review queue names it.
            field_confidences[field] = CONFIDENCE_WEAK_SEED
            confidence_reasons[field] = "unverified"
    if evaluated:
        accepted["_field_confidence"] = field_confidences
        accepted["_review_queue"] = build_review_queue(
            field_confidences, field_drops, threshold,
            reasons=confidence_reasons, evidence=evidence)
    # OCR numeral repair is deterministic: the LLM transcribes printed
    # ordinals faithfully but keeps the OCR junk letter ('g9th' for '9th').
    if "title" in accepted or "subtitle" in accepted:
        from .frontmatter import repair_ocr_numerals
        for field in ("title", "subtitle", "container-title"):
            if isinstance(accepted.get(field), str):
                accepted[field] = repair_ocr_numerals(accepted[field])
    if selection is not None:
        accepted["_bibliographic_selection"] = selection
        if not accepted.get("title"):
            accepted["_citation_status"] = "incomplete"
    accepted["_doc_type_judgement"] = doc_type_judgement
    return accepted


# ---------------------------------------------------------------------------
# Backwards-compatible alias used by digital_pdf.py
# ---------------------------------------------------------------------------

def extract_metadata_from_mineru(
    mineru_markdown: str,
    doc_type: str,
    config: IngestionConfig | None = None,
) -> dict[str, Any]:
    """Legacy entry point — delegates to DSPy extraction directly."""
    return _run_dspy_extraction(mineru_markdown, doc_type, config)


def extract_metadata_with_dspy_priority(
    content_list: list[dict],
    normalized_markdown: str,
    doc_type: str,
    config: IngestionConfig | None = None,
    discarded_blocks: list[dict] | None = None,
    source_blocks: list[dict[str, Any]] | None = None,
    candidate_regions: list[dict[str, Any]] | None = None,
    region_hints: list[str] | None = None,
    total_pages: int | None = None,
) -> dict[str, Any]:
    """Pattern extraction followed by DSPy, allowing DSPy to overwrite fields.

    This is intended for scanned-document backends where structured OCR output
    is authoritative and DSPy should be allowed to refine deterministic parsing.
    """
    # Restrict heuristic fallbacks to front matter; body DOIs belong to cited works.
    front = [item for item in content_list if 0 <= item.get("page_idx", 999) < 4]
    pattern_csl = extract_metadata_from_content_list(front, discarded_blocks)
    blocks = source_blocks or [
        {"id": f"ocr_{i}", "text": _get_text(item), "physical_page_index": item.get("page_idx"),
         "role": item.get("type", "text")}
        for i, item in enumerate(content_list) if _get_text(item)
    ]
    dspy_csl = _run_dspy_extraction(normalized_markdown, doc_type, config,
                                    source_blocks=blocks, candidate_regions=candidate_regions,
                                    region_hints=region_hints, total_pages=total_pages,
                                    content_list=content_list)
    if total_pages is not None:
        # Page-bounded extraction must not reintroduce unselected heuristic
        # fields. C1 (scanned two-type plan 2026-09-26): the pattern layer
        # fills ONLY fields the DSPy run left empty — it never overwrites
        # LLM values or deterministic seeds.
        merged = dict(dspy_csl)
        for key, value in pattern_csl.items():
            if key.startswith("_") or value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            if isinstance(value, list) and not value:
                continue
            # Never pin OCR garble as a title: the pattern layer reads the
            # same garbled heading the LLM rejects (astudy), and a later
            # clean reading would then be blocked by the merge.
            if key in {"title", "subtitle"} and isinstance(value, str) \
                    and _HEADING_GARBLE_RE.search(value):
                logger.warning("Dropping garbled pattern %s=%r", key, value[:50])
                continue
            if merged.get(key) in (None, "", []):
                merged[key] = value
        merged["_extraction_method"] = "bibliographic_pages+dspy+pattern_fill"
        return merged
    if not dspy_csl:
        pattern_csl.setdefault("_extraction_method", pattern_csl.get("_extraction_method", "pattern"))
        return pattern_csl

    merged = dict(pattern_csl)
    for key, value in dspy_csl.items():
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        if isinstance(value, list) and not value:
            continue
        merged[key] = value

    merged["_extraction_method"] = "pattern+dspy_priority"
    return merged


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _set_if_present(d: dict[str, Any], key: str, value: Any) -> None:
    if value and isinstance(value, str) and value.strip():
        d[key] = value.strip()
