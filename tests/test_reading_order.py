"""Reading-order tests for scanned PDF content lists."""

from citeindex.ingestion.models import IngestionConfig
from citeindex.ingestion.pipelines.reading_order import (
    detect_direction,
    normalize_direction,
    order_content_list,
    order_page,
)


def _item(text: str, bbox: list[float], page: int = 0) -> dict:
    return {"type": "text", "text": text, "bbox": bbox, "page_idx": page}


def test_normalize_vertical_aliases():
    assert normalize_direction("vertical") == "vertical"
    assert normalize_direction("vertical-rl") == "vertical"
    assert normalize_direction("rtl") == "vertical"
    assert normalize_direction("horizontal") == "horizontal"
    assert normalize_direction("auto") == "auto"
    assert normalize_direction(None) == "horizontal"


def test_vertical_columns_read_right_to_left_then_top_to_bottom():
    items = [
        _item("left-bottom", [50, 320, 110, 600]),
        _item("right-top", [200, 10, 260, 300]),
        _item("left-top", [50, 10, 110, 300]),
        _item("right-bottom", [200, 320, 260, 600]),
    ]

    ordered = order_page(items, "vertical")

    assert [item["text"] for item in ordered] == [
        "right-top",
        "right-bottom",
        "left-top",
        "left-bottom",
    ]


def test_vertical_columns_tolerate_small_x_jitter():
    items = [
        _item("right-1", [200, 10, 260, 300]),
        _item("right-2", [205, 320, 265, 600]),
        _item("left-1", [50, 10, 110, 300]),
        _item("left-2", [48, 320, 108, 600]),
    ]

    ordered = order_page(items, "vertical")

    assert [item["text"] for item in ordered] == ["right-1", "right-2", "left-1", "left-2"]


def test_horizontal_order_is_top_to_bottom_then_left_to_right():
    items = [
        _item("bottom", [10, 300, 100, 340]),
        _item("top-right", [200, 10, 300, 50]),
        _item("top-left", [10, 10, 100, 50]),
    ]

    ordered = order_page(items, "horizontal")

    assert [item["text"] for item in ordered] == ["top-left", "top-right", "bottom"]


def test_auto_detects_tall_vertical_blocks():
    items = [
        _item("right", [200, 10, 250, 300]),
        _item("left", [50, 10, 100, 300]),
    ]

    assert detect_direction(items) == "vertical"
    assert [item["text"] for item in order_page(items, "auto")] == ["right", "left"]


def test_auto_keeps_horizontal_when_blocks_are_wide():
    items = [
        _item("top", [10, 10, 300, 50]),
        _item("bottom", [10, 100, 300, 140]),
    ]

    assert detect_direction(items) == "horizontal"
    assert [item["text"] for item in order_page(items, "auto")] == ["top", "bottom"]


def test_missing_bbox_keeps_original_order():
    items = [
        {"type": "text", "text": "first", "page_idx": 0},
        _item("second", [10, 10, 100, 50]),
    ]

    assert [item["text"] for item in order_page(items, "vertical")] == ["first", "second"]


def test_content_list_is_ordered_per_page_and_pages_stay_sorted():
    items = [
        _item("page-1-left", [50, 10, 100, 300], page=1),
        _item("page-0-right", [200, 10, 250, 300], page=0),
        _item("page-1-right", [200, 10, 250, 300], page=1),
        _item("page-0-left", [50, 10, 100, 300], page=0),
    ]

    ordered = order_content_list(items, "vertical")

    assert [item["text"] for item in ordered] == [
        "page-0-right",
        "page-0-left",
        "page-1-right",
        "page-1-left",
    ]


def test_config_canonicalizes_vertical_alias():
    config = IngestionConfig(text_direction="vertical-rl")
    assert config.text_direction == "vertical"
