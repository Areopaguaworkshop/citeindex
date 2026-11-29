"""Vertical CJK block classification tests."""

from citeindex.ingestion.pipelines.ocr_backends import OCRBlock
from citeindex.ingestion.pipelines.vertical_cjk import apply_vertical_cjk_layout


def test_vertical_layout_orders_columns_and_marks_furniture():
    blocks = [
        OCRBlock("footer", 0, [440, 1940, 560, 1970]),
        OCRBlock("right-top", 0, [700, 200, 760, 600]),
        OCRBlock("right-bottom", 0, [700, 620, 760, 1000]),
        OCRBlock("left-top", 0, [300, 200, 360, 600]),
        OCRBlock("left-bottom", 0, [300, 620, 360, 1000]),
        OCRBlock("header", 0, [420, 20, 580, 50]),
        OCRBlock("note", 0, [380, 700, 430, 760], annotation=0.9),
    ]

    ordered = apply_vertical_cjk_layout(blocks, {0: (1000, 2000)})

    assert [block.text for block in ordered] == [
        "header",
        "right-top",
        "right-bottom",
        "note",
        "left-top",
        "left-bottom",
        "footer",
    ]
    assert ordered[0].type == "header"
    assert ordered[-1].type == "footer"
    assert next(block for block in ordered if block.text == "note").type == "note"
    assert ordered[1].column_id == 0
    assert ordered[4].column_id == 3


def test_vertical_layout_leaves_single_page_block_unchanged():
    block = OCRBlock("page text", 0, [0, 0, 1000, 2000])
    ordered = apply_vertical_cjk_layout([block], {0: (1000, 2000)})

    assert ordered == [block]
    assert block.column_id == 0
    assert block.type == "text"
