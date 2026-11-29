"""Golden ancient-Chinese OCR fixture and scorer tests."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import fitz

GOLDEN = Path(__file__).resolve().parents[1] / "benchmarks" / "ocr" / "golden"
_SPEC = importlib.util.spec_from_file_location("ocr_golden_run", GOLDEN / "run.py")
assert _SPEC is not None and _SPEC.loader is not None
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
score = _MODULE.score


def _manifest() -> dict:
    return json.loads((GOLDEN / "ancient_vertical.json").read_text(encoding="utf-8"))


def test_fixture_is_image_only_and_readable():
    pdf = GOLDEN / "ancient_vertical.pdf"
    assert pdf.is_file()
    document = fitz.open(pdf)
    try:
        assert document.page_count == 1
        assert document[0].get_text().strip() == ""
        assert document[0].get_images(full=True)
    finally:
        document.close()


def test_expected_columns_score_perfectly():
    manifest = _manifest()
    report = score(manifest, manifest["columns"])

    assert report["cer"] == 0.0
    assert report["order_ok"] is True
    assert report["columns_found"] == [True, True, True, True]
    assert report["missing_columns"] == []


def test_reversed_columns_fail_reading_order():
    manifest = _manifest()
    report = score(manifest, list(reversed(manifest["columns"])))

    assert report["order_ok"] is False
    assert report["cer"] > 0.0
    assert report["missing_columns"]


def test_missing_column_is_reported():
    manifest = _manifest()
    report = score(manifest, manifest["columns"][:2])

    assert report["order_ok"] is False
    assert report["missing_columns"] == ["有朋自遠方來", "人不知而不慍"]


def test_real_zhuangzi_fixture_scores_required_passages():
    manifest = json.loads((GOLDEN / "zhuangzi_50_51.json").read_text(encoding="utf-8"))
    report = score(manifest, manifest["required_passages"])

    assert report["exact_text"] is False
    assert report["cer"] is None
    assert report["order_ok"] is True
    assert report["missing_columns"] == []

    reversed_report = score(manifest, list(reversed(manifest["required_passages"])))
    assert reversed_report["order_ok"] is False


def test_required_passage_matching_folds_common_variants():
    manifest = {
        "id": "variant",
        "exact_text": False,
        "required_passages": ["人皆知有用之用，而莫知无用之用也。"],
    }
    report = score(manifest, ["人皆知有用之用，而莫知無用之用也。"])

    assert report["order_ok"] is True
    assert report["missing_columns"] == []
