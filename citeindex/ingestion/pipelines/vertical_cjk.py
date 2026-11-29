"""Vertical CJK layout classification for scanned OCR blocks.

The module does not parse a PDF. It operates on provider blocks that already
carry text and a pixel bounding box. It groups blocks into right-to-left
columns, marks short top/bottom blocks as header/footer, and marks small-text
or interlinear blocks as notes.

The output stays in the shared ``OCRBlock``/``content_list`` contract. Header,
footer, and note blocks are excluded from body paragraphs but remain in source
blocks for page-label and evidence inspection.
"""

from __future__ import annotations

from typing import Any


def _bbox(block: Any) -> list[float] | None:
    value = getattr(block, "bbox", None)
    if not isinstance(value, (list, tuple)) or len(value) < 4:
        return None
    try:
        return [float(value[0]), float(value[1]), float(value[2]), float(value[3])]
    except (TypeError, ValueError):
        return None


def _column_overlap(left: list[float], right: list[float]) -> float:
    overlap = min(left[2], right[2]) - max(left[0], right[0])
    if overlap <= 0:
        return 0.0
    narrower = min(left[2] - left[0], right[2] - right[0])
    return overlap / narrower if narrower > 0 else 0.0


def _columns(blocks: list[Any]) -> list[list[Any]]:
    columns: list[list[Any]] = []
    measured = [block for block in blocks if _bbox(block) is not None]
    missing = [block for block in blocks if _bbox(block) is None]
    for block in sorted(measured, key=lambda item: _bbox(item)[0], reverse=True):
        bbox = _bbox(block)
        for column in columns:
            if _column_overlap(bbox, _bbox(column[0])) >= 0.5:
                column.append(block)
                break
        else:
            columns.append([block])
    columns.sort(key=lambda column: max(_bbox(item)[2] for item in column), reverse=True)
    for column in columns:
        column.sort(key=lambda item: (_bbox(item)[1], _bbox(item)[0]))
    if missing:
        columns.append(missing)
    return columns


def _is_note(block: Any) -> bool:
    annotation = getattr(block, "annotation", None)
    if isinstance(annotation, (int, float)) and annotation >= 0.6:
        return True
    layer = getattr(block, "layer", None)
    return isinstance(layer, list) and len(layer) >= 3


def _classify_page(blocks: list[Any], width: int, height: int) -> list[Any]:
    if len(blocks) < 2:
        for block in blocks:
            block.column_id = 0
        return blocks

    columns = _columns(blocks)
    for column_index, column in enumerate(columns):
        for block in column:
            block.column_id = column_index

    body = [block for block in blocks if len(str(getattr(block, "text", ""))) >= 20]
    body_top = min((_bbox(block)[1] for block in body if _bbox(block)), default=0.0)
    body_bottom = max((_bbox(block)[3] for block in body if _bbox(block)), default=float(height))
    header_limit = max(height * 0.06, min(body_top + height * 0.01, height * 0.10))
    footer_limit = max(height * 0.88, min(body_bottom - height * 0.01, height * 0.94))

    headers: list[Any] = []
    footers: list[Any] = []
    body_blocks: list[Any] = []
    for column in columns:
        for block in column:
            text = str(getattr(block, "text", "")).strip()
            bbox = _bbox(block)
            if _is_note(block):
                block.type = "note"
                body_blocks.append(block)
            elif bbox and len(text) <= 40 and bbox[3] <= header_limit:
                block.type = "header"
                headers.append(block)
            elif bbox and len(text) <= 40 and bbox[1] >= footer_limit:
                block.type = "footer"
                footers.append(block)
            else:
                block.type = "text"
                body_blocks.append(block)
    return headers + body_blocks + footers


def apply_vertical_cjk_layout(blocks: list[Any], page_sizes: dict[int, tuple[int, int]]) -> list[Any]:
    """Classify and order blocks page by page, right-to-left."""
    pages: dict[int, list[Any]] = {}
    for block in blocks:
        page_idx = int(getattr(block, "page_idx", 0) or 0)
        pages.setdefault(page_idx, []).append(block)

    ordered: list[Any] = []
    for page_idx in sorted(pages):
        width, height = page_sizes.get(page_idx, (0, 0))
        ordered.extend(_classify_page(pages[page_idx], width, height))
    return ordered
