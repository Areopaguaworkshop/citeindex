"""Read physical pages and verify quote locations in the CiteIndex environment."""
import json
import sys
from contextlib import redirect_stdout

with redirect_stdout(sys.stderr):
    import pymupdf

    from citeindex.ingestion.pipelines.digital_pdf import _extract_pages


def main():
    path = sys.argv[1]
    evidence = json.load(sys.stdin)
    with pymupdf.open(path) as document:
        if evidence is None:
            pages = _extract_pages(path)
            for page, entry in zip(document, pages, strict=True):
                if len(entry["text"].strip()) < 24:
                    try:
                        text_page = page.get_textpage_ocr(full=True, dpi=150)
                        entry["text"] = page.get_text(textpage=text_page)
                    except (RuntimeError, ValueError):
                        pass
            return [entry["text"] for entry in pages]

        citations = []
        ocr = {}
        for item in evidence:
            number = item["page"]
            if not 1 <= number <= len(document) or not item["quote"].strip():
                continue
            page = document[number - 1]
            matches = page.search_for(item["quote"])
            if not matches and len(page.get_text().strip()) < 24:
                try:
                    if number not in ocr:
                        ocr[number] = page.get_textpage_ocr(full=True, dpi=150)
                    matches = page.search_for(item["quote"], textpage=ocr[number])
                except (RuntimeError, ValueError):
                    continue
            if len(matches) != 1:
                continue
            box = matches[0] * page.rotation_matrix
            citations.append({
                "field_path": item["field_path"], "page": number,
                "bbox": [box.x0 / page.rect.width, box.y0 / page.rect.height,
                         box.width / page.rect.width, box.height / page.rect.height],
                "reference_text": item["quote"], "source": "citeindex",
            })
        return citations


if __name__ == "__main__":
    with redirect_stdout(sys.stderr):
        result = main()
    json.dump(result, sys.stdout, ensure_ascii=False)
