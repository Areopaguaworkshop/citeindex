"""OCR profile defaults for scanned PDFs."""

import pytest

from citeindex.ingestion.models import IngestionConfig


def test_standard_profile_keeps_existing_defaults():
    config = IngestionConfig()

    assert config.ocr_profile == "standard"
    assert config.ocr_engine == "mineru"
    assert config.ocr_model == "glm-ocr:latest"
    assert config.text_direction == "horizontal"


def test_ancient_cjk_profile_sets_vertical_specialist_defaults():
    config = IngestionConfig(ocr_profile="ancient-cjk")

    assert config.ocr_engine == "paddleocr"
    assert config.ocr_model == ""
    assert config.text_direction == "vertical"


def test_ancient_cjk_profile_allows_explicit_overrides():
    config = IngestionConfig(
        ocr_profile="ancient-cjk",
        ocr_engine="kandian",
        ocr_model="extract_text",
        text_direction="horizontal",
    )

    assert config.ocr_engine == "kandian"
    assert config.ocr_model == "extract_text"
    assert config.text_direction == "horizontal"


def test_unknown_profile_is_rejected():
    with pytest.raises(ValueError, match="ocr_profile"):
        IngestionConfig(ocr_profile="vertical-ish")
