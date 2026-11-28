"""Cloud OCR adapter tests with mocked HTTP responses."""

from __future__ import annotations

import json

import fitz
import pytest

from citeindex.ingestion.models import IngestionConfig
from citeindex.ingestion.pipelines import ocr_backends, scanned_common, scanned_pdf
from citeindex.ingestion.pipelines.ocr_backends import (
    AzureDocumentIntelligenceProvider,
    GujicoolProvider,
    KandianProvider,
    OCRBlock,
    OllamaOCRProvider,
    OpenAIOCRProvider,
    _polygon_bbox,
)


class FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.headers: dict[str, str] = {}

    def json(self) -> dict:
        return self._payload


def test_kandian_maps_lines_and_vertical_mode(monkeypatch):
    captured: dict = {}

    def fake_post(url, json=None, timeout=None):
        captured.update({"url": url, "json": json, "timeout": timeout})
        return FakeResponse(
            {
                "message": "success",
                "data": {
                    "text_lines": [
                        {
                            "text": "右列第一行",
                            "position": [[200, 10], [250, 10], [250, 100], [200, 100]],
                            "layout_classes_id": 0,
                            "words": [{"confidence": 0.9}, {"confidence": 0.7}],
                        },
                        {
                            "text": "左列第一行",
                            "position": [[50, 10], [100, 10], [100, 100], [50, 100]],
                            "layout_classes_id": 0,
                            "words": [{"confidence": 0.8}],
                        },
                        {
                            "text": "页眉",
                            "position": [[0, 0], [300, 0], [300, 20], [0, 20]],
                            "layout_classes_id": 1,
                            "words": [],
                        },
                    ]
                },
            }
        )

    monkeypatch.setenv("KANDIAN_TOKEN", "token")
    monkeypatch.setenv("KANDIAN_EMAIL", "user@example.com")
    monkeypatch.setattr(ocr_backends.requests, "post", fake_post)

    provider = KandianProvider()
    provider.url = "https://example.test/ocr"
    blocks = provider.recognize_page(b"image", 2, 300, 200, IngestionConfig(text_direction="vertical"))

    assert captured["json"]["det_mode"] == "sp"
    assert captured["json"]["return_position"] is True
    assert [block.text for block in blocks] == ["右列第一行", "左列第一行", "页眉"]
    assert blocks[0].bbox == [200.0, 10.0, 250.0, 100.0]
    assert blocks[0].confidence == pytest.approx(0.8)
    assert blocks[2].type == "discarded"


def test_gujicool_groups_chars_by_line(monkeypatch):
    def fake_post(url, headers=None, files=None, data=None, timeout=None):
        return FakeResponse(
            {
                "text": "右列\n左列",
                "chars": ["右", "列", "左", "列"],
                "coors": [[200, 10, 220, 30], [220, 10, 240, 30], [50, 10, 70, 30], [70, 10, 90, 30]],
                "line_ids": [0, 0, 1, 1],
                "char_probs": [0.9, 0.8, 0.7, 0.6],
            }
        )

    monkeypatch.setenv("GUJICOOL_ACCESS_TOKEN", "token")
    monkeypatch.setattr(ocr_backends.requests, "post", fake_post)

    provider = GujicoolProvider()
    provider.url = "https://example.test/ocr"
    blocks = provider.recognize_page(b"image", 0, 300, 200, IngestionConfig(text_direction="vertical"))

    assert [block.text for block in blocks] == ["右列", "左列"]
    assert blocks[0].bbox == [200.0, 10.0, 240.0, 30.0]
    assert blocks[0].confidence == pytest.approx(0.85)


def test_openai_maps_normalized_boxes(monkeypatch):
    def fake_post(url, headers=None, timeout=None, **kwargs):
        assert headers["Authorization"] == "Bearer key"
        content = {
            "blocks": [
                {"text": "Title", "bbox": [0.1, 0.1, 0.9, 0.2], "type": "heading"},
                {"text": "Body", "bbox": [0.1, 0.3, 0.9, 0.8], "type": "text"},
            ]
        }
        return FakeResponse({"choices": [{"message": {"content": json.dumps(content)}}]})

    monkeypatch.setenv("OPENAI_API_KEY", "key")
    monkeypatch.setattr(ocr_backends.requests, "post", fake_post)

    blocks = OpenAIOCRProvider().recognize_page(b"image", 1, 1000, 500, IngestionConfig())

    assert [block.text for block in blocks] == ["Title", "Body"]
    assert blocks[0].bbox == [100.0, 50.0, 900.0, 100.0]
    assert blocks[0].type == "heading"


def test_ollama_returns_page_level_text(monkeypatch):
    captured: dict = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured.update({"url": url, "headers": headers, "payload": json})
        return FakeResponse({"response": "右列第一行\n左列第一行"})

    monkeypatch.setenv("OLLAMA_API_KEY", "key")
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    monkeypatch.delenv("OLLAMA_OCR_MODEL", raising=False)
    monkeypatch.setattr(ocr_backends.requests, "post", fake_post)

    blocks = OllamaOCRProvider().recognize_page(
        b"image", 0, 300, 200, IngestionConfig(ocr_engine="ollama", text_direction="vertical")
    )

    assert captured["url"] == "http://localhost:11434/api/generate"
    assert captured["headers"]["Authorization"] == "Bearer key"
    assert captured["payload"]["model"] == "deepseek-v4.1-flash:1017"
    assert blocks[0].text == "右列第一行\n左列第一行"
    assert blocks[0].bbox == [0.0, 0.0, 300.0, 200.0]


def test_polygon_bbox_accepts_flat_and_nested_points():
    assert _polygon_bbox([10, 20, 30, 40], 100, 100) == [10.0, 20.0, 30.0, 40.0]
    assert _polygon_bbox([[10, 20], [30, 20], [30, 40], [10, 40]], 100, 100) == [10.0, 20.0, 30.0, 40.0]


def test_azure_maps_result_lines(monkeypatch):
    def fake_post(url, headers=None, data=None, timeout=None):
        assert headers["Ocp-Apim-Subscription-Key"] == "key"
        return FakeResponse(
            {
                "analyzeResult": {
                    "pages": [
                        {
                            "lines": [
                                {
                                    "content": "Azure line",
                                    "polygon": [10, 20, 90, 20, 90, 40, 10, 40],
                                    "words": [{"confidence": 0.9}, {"confidence": 0.7}],
                                }
                            ]
                        }
                    ]
                }
            }
        )

    monkeypatch.setenv("AZURE_DOCINT_ENDPOINT", "https://example.test")
    monkeypatch.setenv("AZURE_DOCINT_KEY", "key")
    monkeypatch.setattr(ocr_backends.requests, "post", fake_post)

    blocks = AzureDocumentIntelligenceProvider().recognize_page(b"image", 0, 100, 100, IngestionConfig())

    assert [block.text for block in blocks] == ["Azure line"]
    assert blocks[0].bbox == [10.0, 20.0, 90.0, 40.0]
    assert blocks[0].confidence == pytest.approx(0.8)


def test_scanned_pdf_dispatches_cloud_engine(monkeypatch):
    called: dict = {}

    def fake_cloud(pdf_path, config):
        called.update({"pdf": pdf_path, "engine": config.ocr_engine})
        return {"status": "ok"}

    monkeypatch.setattr(ocr_backends, "run_cloud_backend", fake_cloud)

    result = scanned_pdf.run("source.pdf", IngestionConfig(ocr_engine="kandian"))

    assert result == {"status": "ok"}
    assert called == {"pdf": "source.pdf", "engine": "kandian"}


def test_config_rejects_non_positive_cloud_page_budget():
    with pytest.raises(ValueError, match="ocr_max_cloud_pages"):
        IngestionConfig(ocr_max_cloud_pages=0)
    with pytest.raises(ValueError, match="ocr_max_cloud_pages"):
        IngestionConfig(ocr_max_cloud_pages=-1)


def test_cloud_runner_enforces_page_budget(tmp_path):
    pdf_path = tmp_path / "two-pages.pdf"
    document = fitz.open()
    document.new_page(width=300, height=200)
    document.new_page(width=300, height=200)
    document.save(str(pdf_path))
    document.close()

    with pytest.raises(ValueError, match="Cloud OCR would process 2 pages"):
        ocr_backends.run_cloud_backend(
            str(pdf_path),
            IngestionConfig(ocr_engine="kandian", ocr_max_cloud_pages=1),
        )


def test_cloud_runner_caches_pages(monkeypatch, tmp_path):
    class FakeProvider:
        name = "kandian"
        calls = 0

        def recognize_page(self, image, page_idx, width, height, config):
            type(self).calls += 1
            return [OCRBlock("cached line", page_idx, [10, 10, 90, 90])]

    monkeypatch.setitem(ocr_backends._PROVIDERS, "kandian", FakeProvider)
    monkeypatch.setattr(scanned_common, "extract_metadata_with_dspy_priority", lambda **kwargs: {})
    monkeypatch.setenv("CITEINDEX_OCR_CACHE_DIR", str(tmp_path / "cache"))

    pdf_path = tmp_path / "page.pdf"
    document = fitz.open()
    document.new_page(width=300, height=200)
    document.save(str(pdf_path))
    document.close()
    config = IngestionConfig(ocr_engine="kandian", use_pageindex=False, text_direction="vertical")

    ocr_backends.run_cloud_backend(str(pdf_path), config)
    ocr_backends.run_cloud_backend(str(pdf_path), config)

    assert FakeProvider.calls == 1
    assert list((tmp_path / "cache").glob("*.json"))


def test_cloud_runner_preserves_vertical_reading_order(monkeypatch, tmp_path):
    class FakeProvider:
        name = "kandian"

        def recognize_page(self, image, page_idx, width, height, config):
            return [
                OCRBlock("left-bottom", 0, [50, 120, 100, 190]),
                OCRBlock("right-top", 0, [200, 10, 250, 90]),
                OCRBlock("left-top", 0, [50, 10, 100, 90]),
                OCRBlock("right-bottom", 0, [200, 120, 250, 190]),
            ]

    monkeypatch.setitem(ocr_backends._PROVIDERS, "kandian", FakeProvider)
    monkeypatch.setattr(
        scanned_common,
        "extract_metadata_with_dspy_priority",
        lambda **kwargs: {},
    )

    pdf_path = tmp_path / "page.pdf"
    document = fitz.open()
    document.new_page(width=300, height=200)
    document.save(str(pdf_path))
    document.close()

    result = ocr_backends.run_cloud_backend(
        str(pdf_path),
        IngestionConfig(ocr_engine="kandian", text_direction="vertical", use_pageindex=False),
    )

    paragraphs = result.document_json["structure"]["pages"][0]["paragraphs"]
    assert [paragraph["text"] for paragraph in paragraphs] == [
        "right-top",
        "right-bottom",
        "left-top",
        "left-bottom",
    ]
    assert result.document_json["metadata"]["reading_order"] == "vertical"
