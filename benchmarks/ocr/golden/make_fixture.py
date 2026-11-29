"""Generate the synthetic ancient-Chinese vertical golden fixture.

The page is rendered to an image before it is placed in the PDF, so the file
has no text layer. A scanned-PDF backend must actually OCR it.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import fitz

COLUMNS = [
    "學而時習之",
    "不亦說乎",
    "有朋自遠方來",
    "人不知而不慍",
]


def build_pdf(path: Path) -> None:
    page_width, page_height = 600, 800
    font_size = 30
    line_gap = 52
    right_margin = 500
    column_gap = 80

    source = fitz.open()
    page = source.new_page(width=page_width, height=page_height)
    for column_index, text in enumerate(COLUMNS):
        x = right_margin - column_index * column_gap
        for character_index, character in enumerate(text):
            page.insert_text(
                (x, 90 + character_index * line_gap),
                character,
                fontsize=font_size,
                fontname="china-t",
                color=(0, 0, 0),
            )
    pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
    image_bytes = pixmap.tobytes("jpeg", jpg_quality=90)
    source.close()

    target = fitz.open()
    target_page = target.new_page(width=page_width, height=page_height)
    target_page.insert_image(target_page.rect, stream=image_bytes)
    path.parent.mkdir(parents=True, exist_ok=True)
    target.save(path)
    target.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path(__file__).with_name("ancient_vertical.pdf"))
    args = parser.parse_args()
    build_pdf(args.out)
    print(args.out)


if __name__ == "__main__":
    main()
