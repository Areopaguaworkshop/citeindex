"""Golden OCR runner for the synthetic ancient-Chinese vertical page.

Live mode calls one CiteIndex OCR backend and scores its paragraph order and
text against ``ancient_vertical.json``. Offline mode scores a saved paragraph
list, so the scorer can be checked without credentials or network access.

Examples:
    python benchmarks/ocr/golden/run.py --provider kandian
    python benchmarks/ocr/golden/run.py --provider gujicool --out reports/gujicool.md
    python benchmarks/ocr/golden/run.py --paragraphs-json saved.json
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cer import cer as character_error_rate  # noqa: E402

from citeindex import ingest  # noqa: E402
from citeindex.ingestion.models import OCR_ENGINES, IngestionConfig  # noqa: E402

HERE = Path(__file__).resolve().parent


def normalize(text: str) -> str:
    return "".join(unicodedata.normalize("NFC", text).split())


def normalize_match(text: str) -> str:
    """Remove whitespace/punctuation and fold common CJK variants for matching."""
    normalized = unicodedata.normalize("NFC", text)
    variants = str.maketrans({"無": "无", "説": "說", "爲": "為", "衆": "眾", "眞": "真", "敎": "教"})
    return "".join(
        character
        for character in normalized
        if not character.isspace() and not unicodedata.category(character).startswith("P")
    ).translate(variants)


def score(expected: dict[str, Any], paragraphs: list[str]) -> dict[str, Any]:
    columns = [str(column) for column in expected.get("columns", [])]
    passages = [str(passage) for passage in expected.get("required_passages", [])] or columns
    exact_text = bool(expected.get("exact_text", True))
    expected_text = normalize(str(expected.get("expected_text") or "".join(columns))) if exact_text else None
    actual_text = normalize("".join(paragraphs))
    actual_match = normalize_match(actual_text)
    cursor = 0
    found: list[bool] = []
    for passage in passages:
        position = actual_match.find(normalize_match(passage), cursor)
        found.append(position >= 0)
        if position >= 0:
            cursor = position + len(normalize_match(passage))
    return {
        "status": "ok",
        "id": expected.get("id"),
        "exact_text": exact_text,
        "expected_text": expected_text,
        "actual_text": actual_text,
        "cer": character_error_rate(expected_text, actual_text) if expected_text is not None else None,
        "order_ok": all(found),
        "columns_found": found,
        "missing_columns": [passage for passage, ok in zip(passages, found, strict=True) if not ok],
        "paragraph_count": len(paragraphs),
        "paragraphs": paragraphs,
    }


def paragraphs_from_result(result: dict[str, Any]) -> list[str]:
    document = (result.get("sub_pipeline_outputs") or {}).get("document_json") or {}
    pages = (document.get("structure") or {}).get("pages") or []
    paragraphs: list[str] = []
    for page in pages:
        for paragraph in page.get("paragraphs") or []:
            text = paragraph.get("text") if isinstance(paragraph, dict) else None
            if isinstance(text, str) and text.strip():
                paragraphs.append(text.strip())
    return paragraphs


def run_live(
    provider: str,
    pdf: Path,
    direction: str,
    use_cache: bool,
    model: str | None,
    ollama_host: str | None,
    punctuate: bool,
) -> list[str]:
    config = IngestionConfig(
        ocr_engine=provider,
        ocr_model=model or "glm-ocr:latest",
        ollama_host=ollama_host or "http://localhost:11434",
        text_direction=direction,
        force_pdf_kind="force_ocr",
        use_pageindex=False,
        ocr_cache=use_cache,
        ocr_punctuate=punctuate,
    )
    with tempfile.TemporaryDirectory(prefix="citeindex-ocr-golden-") as corpus:
        result = ingest(str(pdf), corpus_root=corpus, config=config)
    if result.get("status") != "ok":
        raise RuntimeError(result.get("error_message") or result.get("error_code") or "ingestion failed")
    paragraphs = paragraphs_from_result(result)
    if not paragraphs:
        raise RuntimeError("OCR returned no paragraphs")
    return paragraphs


def load_paragraphs(path: Path) -> list[str]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, dict):
        payload = payload.get("paragraphs")
    if not isinstance(payload, list) or not all(isinstance(item, str) for item in payload):
        raise ValueError("paragraphs JSON must be a string array or an object with a paragraphs array")
    return payload


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# OCR golden result: {report['id']}",
        "",
        f"- provider: `{report['provider']}`",
        f"- text direction: `{report['text_direction']}`",
        (
            f"- CER: {report['cer']:.4f}"
            if report.get("cer") is not None
            else "- CER: not scored (passage-level fixture)"
        ),
        f"- column order: {'pass' if report['order_ok'] else 'fail'}",
        f"- passages found: {sum(report['columns_found'])}/{len(report['columns_found'])}",
        "",
    ]
    if report.get("expected_text"):
        lines.extend(["## Expected", "", f"`{report['expected_text']}`", ""])
    lines.extend(["## Actual", "", f"`{report['actual_text']}`", ""])
    if report.get("missing_columns"):
        lines.extend(["## Missing passages", ""])
        lines.extend(f"- `{column}`" for column in report["missing_columns"])
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--provider", choices=list(OCR_ENGINES), default="kandian")
    parser.add_argument("--manifest", type=Path, default=HERE / "ancient_vertical.json")
    parser.add_argument("--pdf", type=Path, help="Override the manifest PDF path")
    parser.add_argument("--ocr-model", help="Model name for model-backed providers")
    parser.add_argument("--ollama-host", help="Ollama base URL for the ollama provider")
    parser.add_argument("--text-direction", choices=["horizontal", "auto", "vertical", "vertical-rl"])
    parser.add_argument("--paragraphs-json", type=Path, help="Score saved paragraphs instead of calling a provider")
    parser.add_argument("--use-cache", action="store_true", help="Allow a previous cloud OCR cache hit")
    parser.add_argument("--ocr-punctuate", action="store_true", help="Add punctuation with Gujicool Chat")
    parser.add_argument("--out", type=Path, help="Write a Markdown report and its JSON sibling")
    args = parser.parse_args(argv)

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    direction = args.text_direction or str(manifest.get("text_direction") or "vertical")
    try:
        if args.paragraphs_json:
            paragraphs = load_paragraphs(args.paragraphs_json)
        else:
            pdf = args.pdf or (args.manifest.parent / str(manifest.get("pdf") or ""))
            if not pdf.is_file():
                raise FileNotFoundError(f"golden PDF not found: {pdf}")
            paragraphs = run_live(
                args.provider, pdf, direction, args.use_cache, args.ocr_model, args.ollama_host, args.ocr_punctuate
            )
        report = score(manifest, paragraphs)
    except Exception as exc:
        print(json.dumps({"status": "error", "provider": args.provider, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 2

    report.update(provider=args.provider, text_direction=direction)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(render_markdown(report), encoding="utf-8")
        args.out.with_suffix(".json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
