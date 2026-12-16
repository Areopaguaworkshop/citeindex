"""Generate a human-readable Markdown file from ingestion artifacts.

Each ingestion produces a `.md` file in the ``library/`` folder (sibling of
``corpus/``).  The file contains:

* YAML front-matter with CSL metadata
* A full inline citation at the top
* Page/section/timestamp headers with CSL-level detail
* Full extracted text under each header
* Extracted footnotes in a footer block
"""

import logging
import os
import re
from typing import Any

from .storage import csl_folder_name, ensure_dir

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# CSL formatting helpers
# ---------------------------------------------------------------------------


def _format_authors(csl: dict[str, Any]) -> str:
    authors = csl.get("author") or []
    parts: list[str] = []
    for a in authors:
        if a.get("literal"):
            parts.append(a["literal"])
        elif a.get("family"):
            given = a.get("given", "")
            parts.append(f"{a['family']}, {given}".strip(", "))
    return "; ".join(parts) if parts else "Unknown"


def _format_year(csl: dict[str, Any]) -> str:
    try:
        return str(csl["issued"]["date-parts"][0][0])
    except (KeyError, IndexError, TypeError):
        return "n.d."


def _format_inline_citation(csl: dict[str, Any]) -> str:
    """Build a full inline citation string from CSL data."""
    author = _format_authors(csl)
    title = csl.get("title", "Untitled")
    year = _format_year(csl)
    publisher = csl.get("publisher", "")
    publisher_place = csl.get("publisher-place", "")
    container = csl.get("container-title", "")
    collection = csl.get("collection-title", "")
    url = csl.get("URL", "")

    parts = [f"{author}."]

    # Title formatting
    csl_type = csl.get("type", "")
    if csl_type in ("book", "thesis"):
        parts.append(f"*{title}*.")
    elif csl_type == "webpage":
        parts.append(f"「{title}」.")
    else:
        parts.append(f"《{title}》.")

    if collection:
        parts.append(f"{collection}.")
    if container:
        parts.append(f"*{container}*.")

    # Publisher block
    pub_parts: list[str] = []
    if publisher_place:
        pub_parts.append(publisher_place)
    if publisher:
        pub_parts.append(publisher)
    if pub_parts:
        parts.append(f"{'：'.join(pub_parts)}, {year}.")
    else:
        parts.append(f"{year}.")

    if url:
        parts.append(f"URL: {url}")

    return " ".join(parts)


def _yaml_escape(value: str) -> str:
    if any(ch in value for ch in (":", "#", '"', "'", "\n", "{", "}", "[", "]")):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return value


# ---------------------------------------------------------------------------
# Front-matter
# ---------------------------------------------------------------------------


def _build_front_matter(csl: dict[str, Any], verification_status: str | None = None) -> str:
    lines = ["---"]
    lines.append(f"title: {_yaml_escape(csl.get('title', 'Untitled'))}")
    lines.append(f"author: {_yaml_escape(_format_authors(csl))}")
    lines.append(f"date: {_format_year(csl)}")
    if csl.get("publisher"):
        lines.append(f"publisher: {_yaml_escape(csl['publisher'])}")
    if csl.get("container-title"):
        lines.append(f"container-title: {_yaml_escape(csl['container-title'])}")
    lines.append(f"type: {csl.get('type', 'document')}")
    if csl.get("content_hash"):
        lines.append(f"content_hash: {csl['content_hash'][:16]}")
    if csl.get("URL"):
        lines.append(f"url: {_yaml_escape(csl['URL'])}")
    if verification_status:
        lines.append(f"citation_verification: {verification_status}")
    lines.append("---")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Per-resource-type body builders
# ---------------------------------------------------------------------------


def _index_section_levels(
    sections: list[dict[str, Any]],
    levels: dict[str, int],
    base_level: int = 2,
) -> None:
    """Walk a section_tree and record each heading → markdown level.

    Top-level sections get ``base_level`` (default ##), their children
    get ``base_level + 1`` (default ###), etc.
    """
    for section in sections:
        heading = section.get("heading") or section.get("title")
        if heading and heading not in levels:
            levels[heading] = base_level
        children = section.get("children", [])
        if children:
            _index_section_levels(children, levels, base_level=base_level + 1)


def _format_timestamp(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _normalize_heading_line(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip()).casefold()


def _strip_duplicate_heading_lines(text: str, headings: list[str]) -> str:
    """Remove standalone heading lines already emitted as markdown headings."""
    if not text or not headings:
        return text

    heading_set = {_normalize_heading_line(heading) for heading in headings if heading.strip()}
    if not heading_set:
        return text

    kept_lines: list[str] = []
    for line in text.splitlines():
        if _normalize_heading_line(line) in heading_set:
            continue
        kept_lines.append(line)

    cleaned = "\n".join(kept_lines).strip()
    return cleaned or text


def _build_body_document(
    csl: dict[str, Any],
    document_json: dict[str, Any],
    resource_type: str,
) -> tuple[str, list[dict[str, Any]]]:
    """Build MD body for PDF and URL article documents.

    Handles both MinerU structure (``page.paragraphs[]`` with ``type`` field)
    and fitz legacy structure (``page.columns[].paragraphs[]`` with plain text).
    Images with ``image_path`` render as ``![caption](path)``.
    """
    lines: list[str] = []
    structure = document_json.get("structure", {})
    pages = structure.get("pages", [])
    section_tree = structure.get("section_tree", [])
    footnotes_all: list[dict[str, Any]] = []

    author = _format_authors(csl)
    title = csl.get("title", "Untitled")
    year = _format_year(csl)
    publisher = csl.get("publisher", "")

    is_url = resource_type == "url_article"

    # ── Build section-tree index for heading-rich rendering ──────────
    section_levels: dict[str, int] = {}
    if section_tree:
        _index_section_levels(section_tree, section_levels, base_level=2)

    # ── Detect MinerU vs fitz structure ─────────────────────────────
    is_mineru = any("paragraphs" in page and page.get("paragraphs", []) or "sections" in page for page in pages)

    # Build a short citation prefix for page markers
    cite_prefix = f"{author}, 《{title}》"
    if publisher:
        cite_prefix += f", {publisher}"
    cite_prefix += f", {year}"

    # ── Render pages ─────────────────────────────────────────────────
    for _page_idx, page in enumerate(pages):
        page_num = page.get("page_number", "?")

        if is_mineru:
            # MinerU path: page.paragraphs[] with types
            paragraphs = page.get("paragraphs", [])
            has_mineru_headings = any(p.get("type") == "heading" for p in paragraphs)
            page_heading_texts = [
                p.get("text", "").strip()
                for p in paragraphs
                if p.get("type") == "heading" and p.get("text", "").strip()
            ]

            if not has_mineru_headings:
                # No headings: fallback page label
                section_title = page.get("section_title", "")
                if is_url:
                    label = f"Section {page_num}: {section_title}" if section_title else f"Section {page_num}"
                    lines.append(f"## {label}")
                    lines.append("")

            for para in paragraphs:
                text = para.get("text", "").strip()
                para_type = para.get("type", "")
                image_path = para.get("image_path")

                # ── Heading ──────────────────────────────────────
                if para_type == "heading" and text:
                    level = para.get("level") or section_levels.get(text, 2)
                    lines.append(f"{'#' * level} {text}")
                    lines.append("")
                    continue

                # ── Image ────────────────────────────────────────
                if para_type == "image_caption" and image_path:
                    alt_text = text if text else "image"
                    lines.append(f"![{alt_text}]({image_path})")
                    lines.append("")
                    continue

                if para_type == "image_caption" and text and not image_path:
                    lines.append(f"*{text}*")
                    lines.append("")
                    continue

                # ── Text ─────────────────────────────────────────
                if text:
                    text = _strip_duplicate_heading_lines(text, page_heading_texts)
                if text:
                    lines.append(text)
                    lines.append("")

        else:
            # Fitz fallback path: page.columns[].paragraphs[]
            columns = page.get("columns", [])
            if not columns:
                # Direct paragraphs list (older format)
                columns = [{"paragraphs": page.get("paragraphs", [])}]

            # Flatten columns into a single page
            flat_paras: list[str] = []
            for col in columns:
                for para in col.get("paragraphs", []):
                    if isinstance(para, dict):
                        flat_paras.append(para.get("text", "").strip())
                    elif isinstance(para, str):
                        flat_paras.append(para.strip())

            # Page label
            if is_url:
                lines.append(f"## Section {page_num}")
            else:
                lines.append(f"## Page {page_num}")
            lines.append("")

            for text in flat_paras:
                if text:
                    lines.append(text)
                    lines.append("")

        # ── Visible page separator with citation ──────────────────────
        if lines and lines[-1] != "":
            lines.append("")
        lines.append(f"======page:{page_num} | {cite_prefix}, p.{page_num} ========")
        lines.append("")

        # Collect footnotes
        for fn in page.get("footnotes", []):
            footnotes_all.append(fn)

    return "\n".join(lines), footnotes_all


def _build_body_media(
    csl: dict[str, Any],
    transcript_json: dict[str, Any],
) -> tuple[str, list[dict[str, Any]]]:
    """Build MD body for media (audio/video) with timestamp headers."""
    lines: list[str] = []
    segments = transcript_json.get("segments", [])
    speaker_segments = transcript_json.get("speaker_segments", [])

    author = _format_authors(csl)
    title = csl.get("title", "Untitled")
    year = _format_year(csl)

    if not segments:
        lines.append("*No transcript available.*")
        return "\n".join(lines), []

    # Build a speaker lookup for timestamp ranges
    def _find_speaker(start: float) -> str | None:
        for ss in speaker_segments:
            if ss["start"] <= start <= ss["end"]:
                return ss.get("speaker")
        return None

    # Group segments into chunks (~60 seconds each) for readability
    chunk_duration = 60.0
    chunk_start = segments[0].get("start", 0.0)
    chunk_texts: list[str] = []
    chunk_end = chunk_start

    def flush_chunk():
        nonlocal chunk_texts, chunk_start
        if not chunk_texts:
            return
        ts_start = _format_timestamp(chunk_start)
        ts_end = _format_timestamp(chunk_end)
        cite_suffix = f"{author}, 「{title}」, {ts_start}-{ts_end}, {year}"
        lines.append(f"## [{ts_start} - {ts_end}] {{{cite_suffix}}}")
        lines.append("")
        lines.append(" ".join(chunk_texts))
        lines.append("")
        chunk_texts = []

    for seg in segments:
        seg_start = seg.get("start", 0.0)
        seg_end = seg.get("end", 0.0)
        text = seg.get("text", "").strip()
        if not text:
            continue

        # Start a new chunk if we exceed the duration
        if seg_start - chunk_start >= chunk_duration and chunk_texts:
            flush_chunk()
            chunk_start = seg_start

        speaker = _find_speaker(seg_start)
        if speaker:
            chunk_texts.append(f"**[{speaker}]** {text}")
        else:
            chunk_texts.append(text)
        chunk_end = seg_end

    flush_chunk()

    return "\n".join(lines), []


# ---------------------------------------------------------------------------
# Footnotes block
# ---------------------------------------------------------------------------


def _build_footnotes_block(footnotes: list[dict[str, Any]]) -> str:
    if not footnotes:
        return ""
    lines = ["---", ""]
    for i, fn in enumerate(footnotes, start=1):
        text = ""
        if isinstance(fn, dict):
            text = fn.get("text", "") or fn.get("content", "") or str(fn)
        elif isinstance(fn, str):
            text = fn
        else:
            text = str(fn)
        lines.append(f"[^{i}]: {text.strip()}")
    lines.append("")
    return "\n".join(lines)


def _authority_links_line(authority_links: dict[str, Any]) -> str:
    """One human-readable line per linked entity (P2 D4): name → authority id."""
    parts = []
    for link in authority_links.get("links", []):
        source = link.get("source")
        if isinstance(source, dict):
            label = " ".join(str(source.get(key)) for key in ("given", "family") if source.get(key))
        else:
            label = str(source or "")
        label = label or link.get("entity_type", "entity")
        uri = link.get("uri") or ""
        authority = f"{link.get('system', '?')} {link.get('id', '?')}"
        parts.append(f"{label} → [{authority}]({uri})" if uri else f"{label} → {authority}")
    return "**Authority links:** " + "; ".join(parts)


# ---------------------------------------------------------------------------
# Human-facing citation and provenance sections
# ---------------------------------------------------------------------------

_VERIFIED_FIELD_STATES = frozenset({
    "source-supported", "observed", "registry-sourced", "registry-corrected", "verified",
})


def _format_date_parts(value: Any) -> str:
    if isinstance(value, dict):
        parts = (value.get("date-parts") or [[]])[0]
        if isinstance(parts, list) and parts:
            return "-".join(f"{int(part):02d}" if index else str(part) for index, part in enumerate(parts[:3]))
    if isinstance(value, str):
        return value
    return ""


def _escape_md_text(value: Any, limit: int = 140) -> str:
    text = " ".join(str(value or "").split()).replace("|", "\\|")
    if limit and len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    return text


def _format_field_value(field: str, value: Any) -> str:
    if value is None:
        return ""
    if field in {"author", "editor", "translator", "host", "interviewer", "director", "producer"} and isinstance(value, list):
        names = []
        for person in value:
            if isinstance(person, dict):
                if person.get("literal"):
                    names.append(str(person["literal"]))
                else:
                    names.append(" ".join(str(person[k]) for k in ("given", "family") if person.get(k)))
            elif person:
                names.append(str(person))
        return "; ".join(name for name in names if name)
    if field in {"issued", "accessed", "event-date", "original-date"}:
        return _format_date_parts(value)
    if isinstance(value, (list, dict)):
        import json

        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def _format_locator(locator: Any) -> str:
    if not isinstance(locator, dict):
        return ""
    bits: list[str] = []
    if locator.get("printed_page_label") not in (None, ""):
        bits.append(f"page {locator['printed_page_label']}")
    elif isinstance(locator.get("physical_page_index"), int):
        bits.append(f"page {locator['physical_page_index'] + 1}")
    if locator.get("section_index") is not None:
        bits.append(f"section {locator['section_index']}")
    if locator.get("paragraph_id"):
        bits.append(f"paragraph {locator['paragraph_id']}")
    if locator.get("segment_id"):
        bits.append(f"segment {locator['segment_id']}")
    if locator.get("block_id"):
        bits.append(f"block `{locator['block_id']}`")
    if locator.get("metadata_key"):
        bits.append(f"metadata `{locator['metadata_key']}`")
    if locator.get("char_start") is not None and locator.get("char_end") is not None:
        bits.append(f"chars {locator['char_start']}-{locator['char_end']}")
    return ", ".join(bits)


def _format_evidence(evidence: Any) -> str:
    if not isinstance(evidence, dict):
        return ""
    quote = evidence.get("quote")
    if not quote and isinstance(evidence.get("spans"), list):
        quote = " ".join(str(span.get("quote", "")) for span in evidence["spans"] if isinstance(span, dict))
    locator = evidence.get("locator")
    if not isinstance(locator, dict) and isinstance(evidence.get("spans"), list) and evidence["spans"]:
        first = evidence["spans"][0]
        if isinstance(first, dict):
            locator = first.get("locator")
    parts = []
    if quote:
        parts.append(f"“{_escape_md_text(quote, 140)}”")
    locator_text = _format_locator(locator)
    if locator_text:
        parts.append(f"({locator_text})")
    return " ".join(parts)


def _build_cite_this_section(
    csl: dict[str, Any],
    rendered_citation: str | None,
    provenance: dict[str, Any] | None,
    locators: dict[str, Any] | None,
) -> str:
    from .provenance import public_id, public_slug, record_locator

    folder = csl_folder_name(csl)
    if isinstance(locators, dict):
        locator_record = locators.get("record") if isinstance(locators.get("record"), dict) else {}
        manifest = locator_record.get("locator_manifest")
        if isinstance(manifest, str) and manifest.startswith("corpus/") and manifest.endswith("/locators.json"):
            folder = manifest[len("corpus/"):-len("/locators.json")]
    slug = public_slug(csl)
    pid = public_id(csl, slug)
    locator = record_locator(csl, slug)
    provenance = provenance or {}
    record = provenance.get("record") if isinstance(provenance.get("record"), dict) else {}
    version = provenance.get("version") if isinstance(provenance.get("version"), dict) else {}
    consultation = provenance.get("consultation") if isinstance(provenance.get("consultation"), dict) else {}

    citation = rendered_citation or _format_inline_citation(csl)
    consulted_url = consultation.get("consulted_url") or csl.get("URL")
    source_file = consultation.get("source_file")
    if consulted_url:
        consulted = f"<{consulted_url}>"
        if consultation.get("requested_url") and consultation.get("requested_url") != consulted_url:
            consulted += f" (requested <{consultation['requested_url']}>)"
    elif source_file:
        consulted = f"local file `{source_file}`"
    else:
        consulted = "not recorded"
    accessed = consultation.get("accessed") or _format_date_parts(csl.get("accessed")) or (
        str(csl.get("ingestion_timestamp") or "")[:10] or "not recorded"
    )
    snapshot = (
        consultation.get("snapshot_sha256")
        or version.get("source_sha256")
        or csl.get("source_sha256")
        or "not recorded"
    )
    version_id = version.get("version_id") or str(csl.get("content_hash") or csl.get("id") or "")[:12] or "not recorded"
    lines = [
        "## Cite this source",
        "",
        citation,
        "",
        f"- **Public locator:** `{record.get('locator') or locator}` (slug `{record.get('slug') or slug}`, ID `{record.get('public_id') or pid}`)",
        f"- **Consulted resource:** {consulted}",
        f"- **Accessed:** {accessed}" + (
            f" ({consultation.get('accessed_basis')})"
            if consultation.get("accessed_basis") and consultation.get("accessed_basis") != "observed" else ""
        ),
        f"- **Version:** `{version_id}` · snapshot SHA-256 `{snapshot}`",
    ]
    if consultation.get("archive_url"):
        lines.append(f"- **Archive URL:** <{consultation['archive_url']}>")
    quote_count = len(locators.get("quotes", [])) if isinstance(locators, dict) else 0
    paragraph_count = len(locators.get("paragraphs", [])) if isinstance(locators, dict) else 0
    lines.append(
        f"- **Locator manifest:** [locators.json](../corpus/{folder}/locators.json) "
        f"({quote_count} quote, {paragraph_count} paragraph locators)"
    )
    lines.append(f"- **Provenance:** [source_provenance.json](../corpus/{folder}/source_provenance.json)")
    lines.append("")
    return "\n".join(lines)


def _build_about_section(
    csl: dict[str, Any],
    provenance: dict[str, Any] | None,
    verification_report: dict[str, Any] | None,
    locators: dict[str, Any] | None = None,
) -> str:
    folder = csl_folder_name(csl)
    if isinstance(locators, dict):
        locator_record = locators.get("record") if isinstance(locators.get("record"), dict) else {}
        manifest = locator_record.get("locator_manifest")
        if isinstance(manifest, str) and manifest.startswith("corpus/") and manifest.endswith("/locators.json"):
            folder = manifest[len("corpus/"):-len("/locators.json")]
    provenance = provenance or {}
    version = provenance.get("version") if isinstance(provenance.get("version"), dict) else {}
    consultation = provenance.get("consultation") if isinstance(provenance.get("consultation"), dict) else {}
    repairs = provenance.get("repairs") if isinstance(provenance.get("repairs"), dict) else {}
    applied_repairs = repairs.get("applied") if isinstance(repairs.get("applied"), list) else []

    field_status = csl.get("_field_status") if isinstance(csl.get("_field_status"), dict) else {}
    field_evidence = csl.get("_field_evidence") if isinstance(csl.get("_field_evidence"), dict) else {}
    review_queue = csl.get("_review_queue") if isinstance(csl.get("_review_queue"), list) else []
    conflicts = csl.get("_field_conflicts") if isinstance(csl.get("_field_conflicts"), dict) else {}

    lines = ["## About this record", ""]
    if csl.get("id"):
        lines.append(f"- **Record ID:** `{csl.get('id')}`")
    if csl.get("_citation_status"):
        lines.append(f"- **Citation status:** `{csl['_citation_status']}`")
    if csl.get("ingestion_timestamp") or version.get("ingested_at"):
        lines.append(f"- **Ingested:** {version.get('ingested_at') or csl.get('ingestion_timestamp')}")
    if consultation.get("accessed"):
        lines.append(
            f"- **Accessed:** {consultation.get('accessed')} ({consultation.get('accessed_basis', 'observed')})"
        )
    if version.get("content_hash") or csl.get("content_hash"):
        lines.append(f"- **Content hash:** `{version.get('content_hash') or csl.get('content_hash')}`")
    if version.get("merkle_root") or csl.get("merkle_root"):
        lines.append(f"- **Merkle root:** `{version.get('merkle_root') or csl.get('merkle_root')}`")
    if consultation.get("snapshot_sha256"):
        lines.append(
            f"- **Source snapshot:** SHA-256 `{consultation['snapshot_sha256']}`"
            + (f" ({consultation['snapshot_artifact']})" if consultation.get("snapshot_artifact") else "")
        )
    extraction = consultation.get("extraction") if isinstance(consultation.get("extraction"), dict) else {}
    if extraction:
        detail = ", ".join(f"{key}={value}" for key, value in extraction.items() if value is not None)
        lines.append(f"- **Extraction:** {detail}")
    if repairs.get("source_sha256"):
        lines.append(f"- **Repair source SHA-256:** `{repairs['source_sha256']}`")
    lines.append(f"- **Run summary:** [ingestion_output.json](../corpus/{folder}/ingestion_output.json)")
    lines.append("")

    fields = list(dict.fromkeys([*field_status.keys(), *field_evidence.keys()]))
    present_fields = [field for field in fields if csl.get(field) is not None or field in field_evidence]
    if present_fields:
        lines.extend([
            "### Field status and evidence",
            "",
            "| Field | Value | Status | Evidence |",
            "| --- | --- | --- | --- |",
        ])
        for field in present_fields:
            value = _escape_md_text(_format_field_value(field, csl.get(field)), 100)
            state = field_status.get(field)
            if state is None and field_evidence.get(field) is not None:
                state = "source-supported"
            status = _escape_md_text(state or "unknown", 40)
            evidence = _escape_md_text(_format_evidence(field_evidence.get(field)), 240)
            lines.append(f"| `{field}` | {value} | `{status}` | {evidence} |")
        lines.append("")

    missing = [field for field, state in field_status.items() if state == "missing"]
    if missing:
        lines.append("- **Missing fields:** " + ", ".join(f"`{field}`" for field in missing))
    flagged = [
        field for field, state in field_status.items()
        if csl.get(field) is not None and state not in _VERIFIED_FIELD_STATES
    ]
    if flagged:
        lines.append(
            "- **Needs review:** " + ", ".join(f"`{field}` ({field_status.get(field)})" for field in flagged)
        )
    if review_queue:
        queue = "; ".join(
            f"`{entry.get('field', '?')}`" + (f" — {entry.get('reason')}" if entry.get("reason") else "")
            for entry in review_queue if isinstance(entry, dict)
        )
        if queue:
            lines.append(f"- **Review queue:** {queue}")
    if conflicts:
        lines.append("- **Field conflicts:** " + ", ".join(f"`{field}`" for field in conflicts))
    if csl.get("_citation_status") in {"source-supported", "verified"} and flagged:
        lines.append(
            f"- ⚠ **Contradiction:** overall citation status is `{csl['_citation_status']}` "
            f"but {', '.join(f'`{field}`' for field in flagged)} not source-supported."
        )

    if isinstance(verification_report, dict):
        lines.append(
            "- **Verification run:** status={status}; corrections={corrections}; needs-review={needs_review}".format(
                status=verification_report.get("status"),
                corrections=len(verification_report.get("corrections") or []),
                needs_review=len(verification_report.get("needs_review") or []),
            )
        )
    if applied_repairs:
        lines.append(f"- **Applied citation repairs:** {len(applied_repairs)}")
        for repair in applied_repairs:
            if not isinstance(repair, dict):
                continue
            field = repair.get("field", "?")
            old = _escape_md_text(_format_field_value(field, repair.get("old_value")), 60)
            new = _escape_md_text(_format_field_value(field, repair.get("proposed_value")), 60)
            reason = _escape_md_text(repair.get("reason"), 100)
            lines.append(f"  - `{field}`: {old or '∅'} → {new or '∅'}" + (f" ({reason})" if reason else ""))
    else:
        lines.append("- **Applied citation repairs:** none recorded")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def generate_library_markdown(
    csl_json: dict[str, Any],
    document_json: dict[str, Any] | None,
    transcript_json: dict[str, Any] | None,
    resource_type: str,
    verification_status: str | None = None,
    rendered_citation: str | None = None,
    authority_links: dict[str, Any] | None = None,
    source_provenance: dict[str, Any] | None = None,
    locators: dict[str, Any] | None = None,
    verification_report: dict[str, Any] | None = None,
) -> str:
    """Generate a complete Markdown string for the library file."""
    parts: list[str] = []

    # 1. Front-matter
    parts.append(_build_front_matter(csl_json, verification_status))
    parts.append("")

    # 2. Title + inline citation
    parts.append(f"# {csl_json.get('title', 'Untitled')}")
    parts.append("")
    parts.append(rendered_citation or _format_inline_citation(csl_json))
    parts.append("")
    if authority_links:
        parts.append(_authority_links_line(authority_links))
        parts.append("")

    # 2a. Human-facing citation and provenance sections
    parts.append(_build_cite_this_section(csl_json, rendered_citation, source_provenance, locators))
    parts.append(_build_about_section(csl_json, source_provenance, verification_report, locators))

    # 3. Body (per resource type)
    footnotes: list[dict[str, Any]] = []
    if resource_type == "media" and transcript_json:
        parts.append("---")
        parts.append("")
        body, footnotes = _build_body_media(csl_json, transcript_json)
    elif document_json:
        body, footnotes = _build_body_document(csl_json, document_json, resource_type)
    else:
        parts.append("---")
        parts.append("")
        body = "*No content available.*"

    parts.append(body)

    # 4. Footnotes
    fn_block = _build_footnotes_block(footnotes)
    if fn_block:
        parts.append(fn_block)

    return "\n".join(parts)


def write_library_markdown(
    corpus_root: str,
    csl_json: dict[str, Any],
    document_json: dict[str, Any] | None,
    transcript_json: dict[str, Any] | None,
    resource_type: str,
    verification_status: str | None = None,
    rendered_citation: str | None = None,
    authority_links: dict[str, Any] | None = None,
    source_provenance: dict[str, Any] | None = None,
    locators: dict[str, Any] | None = None,
    verification_report: dict[str, Any] | None = None,
    *,
    staged_path: str | None = None,
) -> str:
    """Generate and write the library MD file. Returns the file path."""
    # library/ is a sibling of corpus/
    library_root = os.path.join(os.path.dirname(corpus_root), "library")
    if staged_path is None:
        ensure_dir(library_root)

    folder_name = csl_folder_name(csl_json)
    md_filename = f"{folder_name}.md"
    md_path = os.path.join(library_root, md_filename)

    # Rewrite image paths relative to the actual configured corpus directory.
    if document_json:
        image_prefix = os.path.relpath(os.path.join(corpus_root, folder_name), library_root) + os.sep
        _rewrite_image_paths(document_json, image_prefix)

    content = generate_library_markdown(
        csl_json=csl_json,
        document_json=document_json,
        transcript_json=transcript_json,
        resource_type=resource_type,
        verification_status=verification_status,
        rendered_citation=rendered_citation,
        authority_links=authority_links,
        source_provenance=source_provenance,
        locators=locators,
        verification_report=verification_report,
    )

    with open(staged_path or md_path, "w", encoding="utf-8") as f:
        f.write(content)

    logger.info("Library markdown written: %s", md_path)
    return md_path


def _rewrite_image_paths(document_json: dict[str, Any], prefix: str) -> None:
    """Rewrite image_path fields in document_json paragraphs to use relative paths.

    The image paths stored by the pipeline are like ``images/filename.jpeg``
    (relative to the corpus document directory).  We prepend its path relative
    to the library directory.
    """
    structure = document_json.get("structure", {})
    for page in structure.get("pages", []):
        for para in page.get("paragraphs", []):
            img_path = para.get("image_path")
            if img_path and not img_path.startswith(("http://", "https://", "/")):
                para["image_path"] = prefix + img_path
