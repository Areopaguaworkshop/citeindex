"""Reading-order normalization for scanned PDF content lists.

Scanned pages arrive as a flat list of text blocks. Horizontal pages read
top-to-bottom, left-to-right. Vertical CJK pages read top-to-bottom within a
column, and columns run right-to-left.

The functions here operate on MinerU/GLM-style ``content_list`` items with a
``bbox`` of ``[x0, y0, x1, y1]``. They do not change text, page assignment, or
block type. They only reorder blocks on each page.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

VERTICAL_DIRECTIONS = {"vertical", "vertical-rl", "vertical_rl", "rtl", "tblr"}


def normalize_direction(value: str | None) -> str:
    """Return ``horizontal``, ``vertical``, or ``auto``."""
    direction = (value or "horizontal").strip().lower()
    if direction in VERTICAL_DIRECTIONS:
        return "vertical"
    if direction == "auto":
        return "auto"
    return "horizontal"


def _bbox(item: dict[str, Any]) -> list[float] | None:
    bbox = item.get("bbox")
    if not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
        return None
    try:
        return [float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])]
    except (TypeError, ValueError):
        return None


def _is_tall(bbox: list[float]) -> bool:
    width = bbox[2] - bbox[0]
    height = bbox[3] - bbox[1]
    return width > 0 and height / width >= 1.5


def detect_direction(items: Iterable[dict[str, Any]]) -> str:
    """Infer a page reading direction from block geometry.

    A page is treated as vertical when most measurable blocks are tall and
    narrow. The heuristic is deliberately conservative: unclear pages keep the
    existing horizontal order.
    """
    boxes = [bbox for item in items if (bbox := _bbox(item)) is not None]
    if len(boxes) < 2:
        return "horizontal"
    tall = sum(1 for bbox in boxes if _is_tall(bbox))
    return "vertical" if tall / len(boxes) >= 0.6 else "horizontal"


def _column_overlap(left: list[float], right: list[float]) -> float:
    overlap = min(left[2], right[2]) - max(left[0], right[0])
    if overlap <= 0:
        return 0.0
    narrower = min(left[2] - left[0], right[2] - right[0])
    return overlap / narrower if narrower > 0 else 0.0


def _order_vertical(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group blocks into columns, then read columns right-to-left."""
    columns: list[list[dict[str, Any]]] = []
    for item in sorted(items, key=lambda entry: _bbox(entry)[0], reverse=True):
        bbox = _bbox(item)
        for column in columns:
            anchor = _bbox(column[0])
            if _column_overlap(bbox, anchor) >= 0.5:
                column.append(item)
                break
        else:
            columns.append([item])

    columns.sort(key=lambda column: max(_bbox(item)[2] for item in column), reverse=True)
    ordered: list[dict[str, Any]] = []
    for column in columns:
        ordered.extend(sorted(column, key=lambda item: (_bbox(item)[1], _bbox(item)[0])))
    return ordered


def _order_horizontal(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(items, key=lambda item: (_bbox(item)[1], _bbox(item)[0]))


def order_page(items: list[dict[str, Any]], direction: str | None = "horizontal") -> list[dict[str, Any]]:
    """Reorder one page's blocks. Missing geometry keeps the original order."""
    if len(items) < 2 or any(_bbox(item) is None for item in items):
        return list(items)
    resolved = normalize_direction(direction)
    if resolved == "auto":
        resolved = detect_direction(items)
    if resolved == "vertical":
        return _order_vertical(items)
    return _order_horizontal(items)


def order_content_list(
    items: list[dict[str, Any]] | None,
    direction: str | None = "horizontal",
) -> list[dict[str, Any]]:
    """Reorder a full ``content_list`` by page, preserving page order.

    Items without ``page_idx`` are treated as page 0. Items within a page keep
    their original order when their geometry is incomplete.
    """
    if not items:
        return []
    resolved = normalize_direction(direction)
    if resolved == "horizontal":
        return list(items)

    pages: dict[int, list[dict[str, Any]]] = {}
    for item in items:
        page_idx = item.get("page_idx", 0)
        if not isinstance(page_idx, int):
            page_idx = 0
        pages.setdefault(page_idx, []).append(item)

    ordered: list[dict[str, Any]] = []
    for page_idx in sorted(pages):
        ordered.extend(order_page(pages[page_idx], resolved))
    return ordered
