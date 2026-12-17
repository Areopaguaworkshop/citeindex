"""Digital PDF ingestion pipeline (v0.4).

Uses PyMuPDF4LLM (GNN layout classification) as the primary tool —
falls back to raw PyMuPDF + heuristic layout if pymupdf4llm is not installed:
  1. PyMuPDF4LLM  — GNN-classified text blocks (footnote, header, footer, etc.)
  2. PageIndex    — LLM-driven section tree building (optional)
  3. Citation     — DSPy cascade on ordered raw text
  4. Document     — page-paragraph structure augmented with PageIndex headings
  5. Merkle tree  — deterministic hash chain

Layout analysis is hybrid: GNN for header/footer classification (85-100% AP),
heuristic detect_footnotes() for footnote detection (better recall than GNN's
~0.72 F1). Falls back to heuristic-only when pymupdf4llm is not installed.
"""

import logging
import os
import re
import tempfile
from typing import Any

import fitz

from ..deterministic import build_hierarchical_merkle_tree
from ..models import IngestionConfig, PipelineResult
from .common import (
    build_merkle_for_nodes,
    build_nodes_with_granularity,
    determine_doc_type,
    doc_type_to_csl_type,
    make_basic_csl,
    make_source_id,
    split_paragraphs,
)
from .layout import analyze_document_layout, analyze_document_layout_pymupdf4llm, build_page_number_map
from .pdf_text_cleanup import clean_page_texts

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Step 1: PyMuPDF text extraction
# ---------------------------------------------------------------------------

def _extract_pages(pdf_path: str, pages: list[int] | None = None) -> list[dict[str, Any]]:
    """Open PDF and return cleaned page texts for downstream processing.

    ``pages`` restricts the read to those 1-based physical page numbers; the
    page numbers returned stay physical, so a scoped page 6 is still page 6.
    """
    doc = fitz.open(pdf_path)
    indices = [page - 1 for page in pages] if pages is not None else range(doc.page_count)
    has_page_labels = bool(doc.get_page_labels())
    pages_out: list[dict[str, Any]] = []
    for idx in indices:
        page = doc[idx]
        text_page = page.get_textpage(flags=fitz.TEXTFLAGS_BLOCKS)
        layout = page.get_text("dict", textpage=text_page)
        font_sizes = {
            block["number"]: max(span["size"] for line in block["lines"] for span in line["spans"])
            for block in layout["blocks"]
            if any(line["spans"] for line in block.get("lines", []))
        }
        pages_out.append({
            "page_number": idx + 1,
            "pdf_page_label": page.get_label() if has_page_labels else None,
            "text": page.get_text(),
            "blocks": page.get_text("blocks", textpage=text_page),
            "font_sizes": font_sizes,
            "page_size": [layout["width"], layout["height"]],
        })
    doc.close()

    cleaned_texts = clean_page_texts([page["text"] for page in pages_out])
    for page, cleaned_text in zip(pages_out, cleaned_texts, strict=False):
        page["text"] = cleaned_text
    return pages_out


def _extract_page_paragraphs(raw_pages: list[dict[str, Any]]) -> list[tuple[int, list[str]]]:
    """Return list of (page_num, [paragraph_texts]) from cleaned page text."""
    result: list[tuple[int, list[str]]] = []
    for page in raw_pages:
        text = page.get("text", "")
        paragraphs = split_paragraphs(text)
        if not paragraphs and text.strip():
            paragraphs = [text.strip()]
        result.append((page["page_number"], paragraphs))
    return result


# ---------------------------------------------------------------------------
# Step 2: Image extraction via PyMuPDF
# ---------------------------------------------------------------------------

def extract_pdf_images(
    pdf_path: str,
    output_dir: str,
    source_id: str,
    min_width: int = 100,
    min_height: int = 100,
) -> list[dict[str, Any]]:
    """Extract images from a PDF and save them to output_dir/images/."""
    images_dir = os.path.join(output_dir, "images")
    os.makedirs(images_dir, exist_ok=True)

    doc = fitz.open(pdf_path)
    extracted: list[dict[str, Any]] = []

    for page_idx in range(doc.page_count):
        page = doc[page_idx]
        image_list = page.get_images(full=True)

        for img_index, img_info in enumerate(image_list):
            xref = img_info[0]
            try:
                base_image = doc.extract_image(xref)
            except Exception:
                continue
            if not base_image:
                continue

            width = base_image.get("width", 0)
            height = base_image.get("height", 0)
            if width < min_width and height < min_height:
                continue

            ext = base_image.get("ext", "png")
            image_bytes = base_image.get("image")
            if not image_bytes:
                continue

            bbox = _get_image_bbox(page, xref)
            filename = f"{source_id}_p{page_idx + 1}_img{img_index + 1}.{ext}"
            filepath = os.path.join(images_dir, filename)
            with open(filepath, "wb") as f:
                f.write(image_bytes)

            rel_path = f"images/{filename}"
            extracted.append({
                "page_idx": page_idx,
                "bbox": list(bbox),
                "relative_path": rel_path,
                "width": width,
                "height": height,
                "filename": filename,
            })

    doc.close()
    logger.info("Extracted %d images from %s", len(extracted), pdf_path)
    return extracted


def _get_image_bbox(page: fitz.Page, xref: int) -> tuple[float, ...]:
    """Find image bbox on a page by matching xref in text blocks."""
    for block in page.get_text("dict")["blocks"]:
        if block.get("type") == 1 and block.get("image") == xref:
            return tuple(block.get("bbox", (0, 0, 0, 0)))
    return (0, 0, 0, 0)


def _embed_images_into_pages(
    document_structure: dict[str, Any],
    images: list[dict[str, Any]],
    page_numbers: list[int] | None = None,
) -> None:
    """Add image_caption paragraphs to document_structure pages.

    ``page_numbers`` maps each page in the (possibly scoped) document structure
    to its physical page number; without it the structure is assumed to hold
    every page in order and ``page_idx`` is used directly.
    """
    pages = document_structure.get("pages", [])
    index_by_page = None
    if page_numbers is not None:
        index_by_page = {number: index for index, number in enumerate(page_numbers)}
    for img in images:
        page_idx = img.get("page_idx", 0)
        target = page_idx if index_by_page is None else index_by_page.get(page_idx + 1)
        if target is not None and 0 <= target < len(pages):
            pages[target].setdefault("paragraphs", []).append({
                "paragraph_id": f"p{target + 1}_img_{len(pages[target].get('paragraphs', []))}",
                "text": img.get("caption", "image"),
                "type": "image_caption",
                "image_path": img.get("relative_path"),
            })


def _page_position(page_num: int, page_numbers: list[int] | None) -> int | None:
    """Map a physical page number to its index in the (possibly scoped) pages list."""
    if page_numbers is None:
        return page_num - 1
    try:
        return page_numbers.index(page_num)
    except ValueError:
        return None


def _attach_layout_footnotes(
    document_structure: dict[str, Any],
    page_layouts: list[dict[str, Any]],
    page_numbers: list[int] | None = None,
) -> None:
    """Copy layout-detected footnotes onto the matching document pages.

    Also removes footnote text from page body paragraphs to avoid
    duplication (PyMuPDF extracts footnotes as body text, but we now
    know they should be footnotes only).
    """
    pages = document_structure.get("pages", [])
    for layout in page_layouts:
        page_num = layout.get("page_number")
        if not isinstance(page_num, int):
            continue

        page_idx = _page_position(page_num, page_numbers)
        if page_idx is None or page_idx < 0 or page_idx >= len(pages):
            continue

        footnotes = layout.get("footnotes") or []
        if footnotes:
            pages[page_idx]["footnotes"] = footnotes
            # Remove footnote text from body paragraphs to avoid duplication.
            # Footnote text blocks were misclassified as body paragraphs by
            # PyMuPDF, so we strip them now that layout analysis identifies them.
            # Whitespace may differ (trailing spaces, line break variants), so
            # we normalize before comparing.
            fn_signatures = set()
            for fn in footnotes:
                fn_text = fn.get("text", "")
                if fn_text:
                    # Normalize: collapse whitespace, strip edges
                    sig = " ".join(fn_text.split())
                    fn_signatures.add(sig[:200])  # Use first 200 chars as signature

            if fn_signatures:
                filtered = []
                for para in pages[page_idx].get("paragraphs", []):
                    para_text = para.get("text", "")
                    if para_text:
                        sig = " ".join(para_text.split())
                        if sig[:200] in fn_signatures:
                            logger.debug(
                                "Removing footnote text from body paragraph on page %d: %.50s...",
                                page_num, para_text.strip(),
                            )
                            continue
                    filtered.append(para)
                pages[page_idx]["paragraphs"] = filtered


def _remove_header_footer_paragraphs(
    document_structure: dict[str, Any],
    page_layouts: list[dict[str, Any]],
    page_numbers: list[int] | None = None,
) -> None:
    """Remove running header/footer text from page body paragraphs.

    Layout analysis identifies header/footer blocks (short text in the
    top/bottom 12% of the page).  These blocks are not body content but
    were extracted as paragraphs by PyMuPDF.  Remove them, using the
    same normalised-signature matching as footnote removal.
    """
    pages = document_structure.get("pages", [])
    for layout in page_layouts:
        page_num = layout.get("page_number")
        if not isinstance(page_num, int):
            continue

        page_idx = _page_position(page_num, page_numbers)
        if page_idx is None or page_idx < 0 or page_idx >= len(pages):
            continue

        headers_footers = layout.get("headers_footers") or []
        if not headers_footers:
            continue

        hf_signatures = set()
        for hf in headers_footers:
            hf_text = hf.get("text", "")
            if hf_text:
                sig = " ".join(hf_text.split())
                hf_signatures.add(sig[:200])

        if hf_signatures:
            filtered = []
            for para in pages[page_idx].get("paragraphs", []):
                para_text = para.get("text", "")
                if para_text:
                    sig = " ".join(para_text.split())
                    if sig[:200] in hf_signatures:
                        logger.debug(
                            "Removing header/footer text from body paragraph on page %d: %.50s...",
                            page_num, para_text.strip(),
                        )
                        continue
                filtered.append(para)
            pages[page_idx]["paragraphs"] = filtered


def _apply_page_number_map(
    document_structure: dict[str, Any],
    page_number_map: dict[int, int],
) -> None:
    """Update document structure page_number values using the real printed page numbers.

    By default PyMuPDF gives 1-based physical indices.  ``page_number_map``
    maps 0-based physical indices → printed page numbers.  This function
    rewrites each page's ``page_number`` field accordingly.
    """
    pages = document_structure.get("pages", [])
    for page_idx, page in enumerate(pages):
        printed = page_number_map.get(page_idx)
        if printed is not None:
            page["page_number"] = printed


def _structure_page_number_map(
    document_structure: dict[str, Any],
    page_number_map: dict[int, int],
    page_numbers: list[int] | None,
) -> dict[int, int]:
    """Align a physical→printed page map with the document structure's order.

    Unscoped, structure index equals 0-based physical index, so the map is used
    as-is.  A scoped structure holds only the selected pages, so each index is
    resolved through the physical page it represents.
    """
    if page_numbers is None:
        return page_number_map
    aligned: dict[int, int] = {}
    for index, _page in enumerate(document_structure.get("pages", [])):
        if index >= len(page_numbers):
            continue
        physical = page_numbers[index]
        aligned[index] = page_number_map.get(physical - 1, physical)
    return aligned


def _page_range_bounds(page_range: str | None) -> tuple[int | None, int | None]:
    """Parse a PageIndex page label like ``3`` or ``3-5`` into numeric bounds."""
    if not page_range:
        return None, None

    matches = re.findall(r"\d+", str(page_range))
    if not matches:
        return None, None

    start = int(matches[0])
    end = int(matches[-1]) if len(matches) > 1 else start
    return start, end


def _pageindex_sections_to_document_tree(
    nodes: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Convert CiteIndex PageIndex nodes into document_json section_tree nodes."""
    sections: list[dict[str, Any]] = []
    for node in nodes:
        heading = node.get("heading") or node.get("title")
        if not heading:
            continue

        children = _pageindex_sections_to_document_tree(node.get("children", []))
        start_page, end_page = _section_bounds(node)
        section: dict[str, Any] = {
            "heading": heading,
            "page_range": _bounds_to_page_range(start_page, end_page),
            "children": children,
        }
        if node.get("node_id"):
            section["node_id"] = node["node_id"]
        sections.append(section)
    return sections


def _bounds_to_page_range(
    start_page: int | None,
    end_page: int | None,
) -> str | None:
    if start_page is None or end_page is None:
        return None
    if start_page == end_page:
        return str(start_page)
    return f"{start_page}-{end_page}"


def _section_bounds(node: dict[str, Any]) -> tuple[int | None, int | None]:
    """Derive a node's page span from its own range plus descendant locators."""
    start_page, end_page = _page_range_bounds(node.get("page_range") or node.get("page_label"))

    for child in node.get("children", []):
        child_start, child_end = _section_bounds(child)
        if child_start is None or child_end is None:
            continue
        start_page = child_start if start_page is None else min(start_page, child_start)
        end_page = child_end if end_page is None else max(end_page, child_end)

    return start_page, end_page


def _collect_pageindex_headings(
    nodes: list[dict[str, Any]],
    level: int = 2,
    spans: list[dict[str, Any]] | None = None,
) -> tuple[dict[int, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Build page-start heading inserts and page spans from a section tree."""
    by_page: dict[int, list[dict[str, Any]]] = {}
    collected_spans = spans if spans is not None else []

    for node in nodes:
        heading = node.get("heading") or node.get("title")
        if not heading:
            continue

        start_page, end_page = _page_range_bounds(node.get("page_range") or node.get("page_label"))
        if start_page is not None:
            by_page.setdefault(start_page, []).append({
                "heading": heading,
                "level": level,
            })
            collected_spans.append({
                "heading": heading,
                "level": level,
                "start": start_page,
                "end": end_page or start_page,
            })

        child_by_page, _ = _collect_pageindex_headings(
            node.get("children", []),
            level=level + 1,
            spans=collected_spans,
        )
        for page_num, headings in child_by_page.items():
            by_page.setdefault(page_num, []).extend(headings)

    return by_page, collected_spans


def _annotate_document_with_pageindex(
    document_structure: dict[str, Any],
    ci_tree: dict[str, Any],
) -> None:
    """Inject PageIndex hierarchy into document structure for downstream export."""
    section_tree = _pageindex_sections_to_document_tree(ci_tree.get("level_1", []))
    if not section_tree:
        return

    document_structure["section_tree"] = section_tree
    headings_by_page, spans = _collect_pageindex_headings(section_tree)

    for page in document_structure.get("pages", []):
        page_num = page.get("page_number")
        if not isinstance(page_num, int):
            continue

        body_paragraphs = [
            para for para in page.get("paragraphs", [])
            if para.get("type") != "heading"
        ]
        page_headings = headings_by_page.get(page_num, [])
        if page_headings:
            heading_paragraphs = [
                {
                    "paragraph_id": f"p{page_num}_heading_{idx + 1}",
                    "text": item["heading"],
                    "type": "heading",
                    "level": item["level"],
                }
                for idx, item in enumerate(page_headings)
            ]
            page["paragraphs"] = heading_paragraphs + body_paragraphs
        else:
            page["paragraphs"] = body_paragraphs

        active_sections = [
            span for span in spans
            if span["start"] <= page_num <= span["end"]
        ]
        if active_sections:
            active_sections.sort(key=lambda span: (span["level"], span["start"]))
            page["section_title"] = active_sections[-1]["heading"]


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def run(
    pdf_path: str,
    source_type: str = "digital_pdf",
    config: IngestionConfig | None = None,
) -> PipelineResult:
    cfg = config or IngestionConfig()
    source_id = make_source_id(pdf_path)

    # Open PDF once for metadata
    doc_tmp = fitz.open(pdf_path)
    # Embedded PDF titles are commonly stale labels (e.g. "new doc 6"); keep
    # the filename provisional until source-page evidence establishes the title.
    title = os.path.basename(pdf_path)
    num_pages = doc_tmp.page_count
    doc_tmp.close()

    doc_type = cfg.doc_type_override or determine_doc_type(pdf_path, num_pages)
    logger.info("Document type: %s (pages=%d)", doc_type, num_pages)

    # A scoped run (``pages``) reads only that window.  Page numbers stay
    # physical everywhere downstream.
    selected_pages: list[int] | None = None
    if cfg.pages:
        from ...utils import parse_page_range

        selected_pages = parse_page_range(cfg.pages, num_pages)
        if not selected_pages:
            raise ValueError(f"pages {cfg.pages!r} selects no page in a {num_pages}-page document")
        logger.info("Scoped extraction: pages %s of %d", cfg.pages, num_pages)

    page_layouts: list[dict[str, Any]] | None = None
    numbering_layouts: list[dict[str, Any]] | None = None
    # Keep raw PyMuPDF blocks for citation evidence.  The layout path replaces
    # page text with classified body paragraphs, which deliberately omit them.
    source_pages = _extract_pages(pdf_path, selected_pages)

    # ── Step 1: Text extraction + Layout analysis ─────────────────
    # When layout analysis is enabled and pymupdf4llm is installed,
    # we use the GNN-classified blocks for text extraction and layout analysis.
    # Falls back to raw PyMuPDF extraction + heuristic layout otherwise.
    if cfg.use_layout_analysis:
        try:
            page_layouts = analyze_document_layout_pymupdf4llm(pdf_path)
            # Page numbering is detected across the whole file before the
            # scoped window narrows what is extracted.
            numbering_layouts = page_layouts
            if selected_pages is not None:
                wanted = set(selected_pages)
                page_layouts = [
                    layout for layout in page_layouts if layout.get("page_number") in wanted
                ]
                if not page_layouts:
                    raise ValueError("layout analysis returned no page in the scoped range")
            # Build page_paragraphs from the layout results (body text only,
            # headers/footers already excluded by the GNN classification).
            raw_pages = []
            for layout in page_layouts:
                page_texts = []
                for col in layout.get("columns", []):
                    for para in col.get("paragraphs", []):
                        page_texts.append(para.get("text", ""))
                raw_pages.append({
                    "page_number": layout.get("page_number", 0),
                    "text": "\n\n".join(t for t in page_texts if t.strip()),
                    "blocks": [],
                })
            # Apply clean_page_texts for text segmentation (split_paragraphs
            # needs clean \n\n breaks; layout gives classified blocks but
            # clean_page_texts handles repeated-header stripping).
            cleaned_texts = clean_page_texts([p.get("text", "") for p in raw_pages])
            for page, cleaned_text in zip(raw_pages, cleaned_texts, strict=False):
                page["text"] = cleaned_text
            page_paragraphs = _extract_page_paragraphs(raw_pages)
            ordered_text = "\n\n".join(layout.get("ordered_text", "") for layout in page_layouts)
        except Exception:
            logger.warning("pymupdf4llm layout failed, falling back to raw extraction", exc_info=True)
            page_layouts = None

    if page_layouts is None:
        # Fallback: raw PyMuPDF extraction (no layout classification)
        raw_pages = source_pages
        page_paragraphs = _extract_page_paragraphs(raw_pages)
        ordered_text = "\n\n".join(p["text"] for p in raw_pages)

    # ── Step 2: Image extraction ──────────────────────────────────────
    pdf_images: list[dict[str, Any]] = []
    _images_tmpdir: str | None = None
    if cfg.use_layout_analysis:
        try:
            _images_tmpdir = tempfile.mkdtemp(prefix="citeindex_imgs_")
            pdf_images = extract_pdf_images(
                pdf_path,
                _images_tmpdir,
                source_id,
                page_indices=(
                    None if selected_pages is None else [page - 1 for page in selected_pages]
                ),
            )
        except Exception:
            logger.warning("Image extraction failed", exc_info=True)

    # ── Step 3: Build flat document structure ───────────────────────
    document_structure = _build_flat_document_structure(page_paragraphs)

    # Embed images into pages if available
    if pdf_images:
        _embed_images_into_pages(document_structure, pdf_images, page_numbers=selected_pages)

    # ── Step 3b: Layout post-processing (footnotes, page numbers, headers/footers)
    # When pymupdf4llm was used, footnotes are already extracted and headers/footers
    # are already excluded from columns. We still need to:
    #   - Remove any footnote text that leaked into body paragraphs
    #   - Remove any header/footer text that leaked (safety net)
    #   - Apply the page number map
    page_number_map: dict[int, int] = {i: i + 1 for i in range(num_pages)}
    detected_map: dict[int, int] = {}
    if page_layouts is not None:
        _attach_layout_footnotes(document_structure, page_layouts, page_numbers=selected_pages)
        _remove_header_footer_paragraphs(document_structure, page_layouts, page_numbers=selected_pages)

        # Build page number map from detected page numbers in headers/footers
        detected_map = build_page_number_map(numbering_layouts or page_layouts)
        if detected_map:
            page_number_map = detected_map
            logger.info(
                "Page number map from layout: offset=%d (covers %d/%d pages)",
                page_number_map.get(0, 1) - 1,
                len(page_number_map),
                num_pages,
            )
            # Update document structure page numbers to use real printed numbers
            _apply_page_number_map(
                document_structure,
                _structure_page_number_map(document_structure, page_number_map, selected_pages),
            )
    elif cfg.use_layout_analysis:
        try:
            page_layouts = analyze_document_layout(pdf_path)
            _attach_layout_footnotes(document_structure, page_layouts, page_numbers=selected_pages)
            _remove_header_footer_paragraphs(document_structure, page_layouts, page_numbers=selected_pages)

            detected_map = build_page_number_map(page_layouts)
            if detected_map:
                page_number_map = detected_map
                logger.info(
                    "Page number map from layout: offset=%d (covers %d/%d pages)",
                    page_number_map.get(0, 1) - 1,
                    len(page_number_map),
                    num_pages,
                )
                _apply_page_number_map(
                    document_structure,
                    _structure_page_number_map(document_structure, page_number_map, selected_pages),
                )
        except Exception:
            logger.warning("Layout analysis failed", exc_info=True)

    # ── Step 4: PageIndex tree (default, uses PDF directly) ─────────
    pageindex_tree_json = None
    if cfg.use_pageindex and not cfg.pages:
        try:
            from .pageindex_tree import pageindex_to_citeindex_tree, run_pageindex_tree
            pi_result = run_pageindex_tree(pdf_path, model=cfg.pageindex_model)
            if pi_result and pi_result.get("structure"):
                pageindex_tree_json = pi_result
                logger.info("PageIndex tree built: %d sections", len(pi_result["structure"]))
            else:
                logger.info("PageIndex tree empty, using flat structure")
        except Exception:
            logger.warning("PageIndex failed, using flat structure", exc_info=True)

    # ── Step 5: Citation extraction ─────────────────────────────────
    from .common import enrich_csl_with_citation_cascade

    base_csl = make_basic_csl(
        source_id=source_id, title=title,
        csl_type=doc_type_to_csl_type(cfg.doc_type_override or determine_doc_type(pdf_path, num_pages)),
        extra={},
    )
    from .dspy_extract import build_source_blocks, select_candidate_regions
    # Use original PyMuPDF blocks before layout cleanup removes imprint text.
    evidence_pages = [
        (page["page_number"], [block for block in page["blocks"]
                               if len(block) > 4 and isinstance(block[4], str)])
        for page in source_pages
    ]
    source_blocks = build_source_blocks([
        (page_number, [block[4] for block in blocks])
        for page_number, blocks in evidence_pages
    ])
    for block in source_blocks:
        original_page = source_pages[block["physical_page_index"]]
        _, page_blocks = evidence_pages[block["physical_page_index"]]
        order = int(block["id"].split("_b", 1)[1]) - 1
        original_block = page_blocks[order]
        block["bbox"] = list(original_block[:4])
        block["page_size"] = original_page["page_size"]
        block["reading_order"] = order
        if original_block[5] in original_page["font_sizes"]:
            block["max_font_size"] = original_page["font_sizes"][original_block[5]]
        physical_index = original_page["page_number"] - 1
        block["physical_page_index"] = physical_index
        block["id"] = f"p{physical_index + 1}_{block['id'].split('_', 1)[1]}"
        block.pop("printed_page_label", None)
        if original_page.get("pdf_page_label"):
            block["printed_page_label"] = original_page["pdf_page_label"]
            block["page_label_source"] = "pdf-page-label"
        elif physical_index in detected_map:
            block["printed_page_label"] = str(detected_map[physical_index])
            block["page_label_source"] = "layout-sequence"
    for page, original_page in zip(document_structure["pages"], source_pages, strict=False):
        physical_index = original_page["page_number"] - 1
        page["physical_page_index"] = physical_index
        if original_page.get("pdf_page_label"):
            page["printed_page_label"] = original_page["pdf_page_label"]
            page["page_label_source"] = "pdf-page-label"
        elif physical_index in detected_map:
            page["printed_page_label"] = str(detected_map[physical_index])
            page["page_label_source"] = "layout-sequence"
    candidate_regions = select_candidate_regions(pageindex_tree_json)
    region_hints = []
    if pageindex_tree_json:
        from .dspy_extract import select_candidate_regions
        region_hints = [r.get("heading", "") for r in select_candidate_regions(pageindex_tree_json) if r.get("heading")]
    enriched_csl = enrich_csl_with_citation_cascade(
        base_csl=base_csl, ordered_text=ordered_text,
        pdf_path=pdf_path, num_pages=num_pages, config=cfg,
        region_hints=region_hints, source_blocks=source_blocks,
        candidate_regions=candidate_regions,
    )

    csl = dict(base_csl)
    for key, value in enriched_csl.items():
        if key == "id":
            continue
        if value is not None:
            csl[key] = value
    from ..csl import evaluation_fields
    supported = csl.get("_field_evidence", {})
    csl["_field_status"] = {
        field: "source-supported" if field in supported else "unverified" if csl.get(field) is not None else "missing"
        for field in evaluation_fields(csl, "digital_pdf")
    }
    if csl.get("title") == title and (title == os.path.basename(pdf_path) or title.casefold().endswith(".pdf")):
        csl["_field_status"]["title"] = "provisional-filename"
    csl["_citation_status"] = "source-supported" if (
        csl["_field_status"].get("title") == "source-supported" and
        any(csl["_field_status"].get(role) == "source-supported" for role in ("author", "editor")) and
        csl["_field_status"].get("issued") == "source-supported"
    ) else "incomplete"

    # ── Step 6: Nodes + Merkle ─────────────────────────────────────
    if cfg.pages:
        # Nodes exist only to feed the Merkle root, and a scoped record is
        # anchored to the file digest plus the page window instead.
        nodes: list[dict[str, Any]] = []
        merkle_tree: dict[str, Any] | None = None
        logger.info("Scoped page ingestion: nodes and Merkle tree skipped")
    else:
        nodes = build_nodes_with_granularity(source_id, page_paragraphs, is_primary=cfg.is_primary)
        merkle_tree = build_merkle_for_nodes(nodes)
        if document_structure.get("pages"):
            hierarchical = build_hierarchical_merkle_tree(document_structure)
            merkle_tree["hierarchical_root"] = hierarchical.get("root")
            merkle_tree["proof_tree"] = hierarchical.get("proof_tree")

    document_json: dict[str, Any] = {
        "source_id": source_id,
        "source_type": source_type,
        "metadata": {
            "title": title,
            "page_count": len(page_paragraphs),
            "source_path": os.path.abspath(pdf_path),
        },
        "structure": document_structure,
        "nodes": nodes,
    }

    # ── Step 7: Extra (PageIndex tree + images) ─────────────────────
    extra: dict[str, Any] = {}
    from .dspy_extract import build_source_blocks
    extra["source_blocks"] = source_blocks
    extra["source_page_count"] = num_pages
    if pageindex_tree_json is not None:
        from .dspy_extract import select_candidate_regions
        from .pageindex_tree import pageindex_to_citeindex_tree
        extra["candidate_regions"] = select_candidate_regions(pageindex_tree_json)
        ci_tree = pageindex_to_citeindex_tree(
            pi_result=pageindex_tree_json,
            doc_id=source_id,
            csl_data=csl,
            page_number_map=page_number_map,
            merkle_root=(merkle_tree or {}).get("root"),
            page_layouts=page_layouts,
        )
        _annotate_document_with_pageindex(document_structure, ci_tree)
        extra["pageindex_tree"] = ci_tree
        logger.info("PageIndex → CiteIndex tree: %d sections", len(ci_tree.get("level_1", [])))

    # Locators are part of the persisted source representation, not a
    # verification-only sidecar.  Add them after PageIndex has finished
    # reshaping paragraphs.
    from .common import attach_evidence_locators
    attach_evidence_locators(document_structure, nodes, page_layouts, nodes_use_physical_pages=True)

    if pdf_images and _images_tmpdir:
        extra["_images_tmpdir"] = _images_tmpdir
        extra["_images_list"] = pdf_images

    return PipelineResult(
        status="ok",
        source_id=source_id,
        resource_type=source_type,
        csl_json=csl,
        document_json=document_json,
        merkle_tree=merkle_tree,
        extra=extra,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _build_flat_document_structure(
    page_paragraphs: list[tuple[int, list[str]]],
) -> dict[str, Any]:
    """Build a minimal page-based document structure (no heading detection)."""
    pages: list[dict[str, Any]] = []
    for page_num, paragraphs in page_paragraphs:
        page_dict: dict[str, Any] = {
            "page_number": page_num,
            "physical_page_index": len(pages),
            "paragraphs": [
                {
                    "paragraph_id": f"p{page_num}_{i + 1}",
                    "text": p,
                    "type": "text",
                }
                for i, p in enumerate(paragraphs)
                if p.strip()
            ],
            "footnotes": [],
        }
        pages.append(page_dict)

    return {"pages": pages, "section_tree": []}
