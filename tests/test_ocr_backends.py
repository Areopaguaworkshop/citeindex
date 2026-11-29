"""Cloud OCR adapter tests with mocked HTTP responses."""

from __future__ import annotations

import json
import sys
import types

import fitz
import pytest

from citeindex.ingestion.models import IngestionConfig, PipelineResult
from citeindex.ingestion.pipelines import ocr_backends, scanned_common, scanned_pdf
from citeindex.ingestion.pipelines.ocr_backends import (
    AzureDocumentIntelligenceProvider,
    GujicoolChatProvider,
    GujicoolProvider,
    KandianProvider,
    OCRBlock,
    OllamaOCRProvider,
    OpenAIOCRProvider,
    PaddleOCRProvider,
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
                "layer": [[0, 0], [0, 0], [1, 0], [1, 0]],
                "anno": [0.1, 0.1, 0.1, 0.1],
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
    assert blocks[0].line_id == 0
    assert blocks[0].layer == [0, 0]


def test_gujicool_provider_logs_in_with_apiid_password(monkeypatch):
    calls: list[dict] = []

    def fake_post(url, headers=None, files=None, data=None, timeout=None):
        calls.append({"url": url, "headers": headers})
        if url.endswith("/ocr_login"):
            return FakeResponse({"access_token": "fresh-token"})
        return FakeResponse(
            {
                "text": "山木",
                "chars": ["山", "木"],
                "coors": [[0, 0, 10, 10], [10, 0, 20, 10]],
                "line_ids": [0, 0],
                "char_probs": [0.9, 0.8],
                "layer": [[0, 0], [0, 0]],
                "anno": [0.0, 0.0],
            }
        )

    monkeypatch.delenv("GUJICOOL_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("GUJICOOL_OCR_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("GUJICOOL_APIID", "api-id")
    monkeypatch.setenv("GUJICOOL_PASSWORD", "password")
    monkeypatch.setattr(ocr_backends.requests, "post", fake_post)

    provider = GujicoolProvider()
    provider.url = "https://example.test/ocr"
    blocks = provider.recognize_page(b"image", 0, 100, 100, IngestionConfig(ocr_engine="gujicool"))

    assert calls[0]["url"] == "https://gj.cool/ocr_login"
    assert calls[1]["headers"]["Authorization"] == "gjcool fresh-token"
    assert [block.text for block in blocks] == ["山木"]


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


def test_gujicool_chat_maps_openai_response(monkeypatch):
    captured: dict = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured.update({"url": url, "headers": headers, "payload": json})
        return FakeResponse({"choices": [{"message": {"content": "山木自寇也"}}]})

    monkeypatch.setenv("GUJICOOL_CHAT_BASE_URL", "https://api.example.test")
    monkeypatch.setenv("GUJICOOL_CHAT_API_KEY", "key")
    monkeypatch.delenv("GUJICOOL_CHAT_MODEL", raising=False)
    monkeypatch.setattr(ocr_backends.requests, "post", fake_post)

    blocks = GujicoolChatProvider().recognize_page(
        b"image", 0, 300, 200, IngestionConfig(ocr_engine="gujicool-chat")
    )

    assert captured["url"] == "https://api.example.test/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer key"
    assert captured["payload"]["model"] == "ocr"
    assert blocks[0].text == "山木自寇也"
    assert blocks[0].bbox == [0.0, 0.0, 300.0, 200.0]


def test_gujicool_chat_uses_ocr_model_for_extract_text(monkeypatch):
    captured: dict = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured.update(json or {})
        return FakeResponse({"choices": [{"message": {"content": "山木自寇也，"}}]})

    monkeypatch.setenv("GUJICOOL_CHAT_BASE_URL", "https://api.example.test")
    monkeypatch.setenv("GUJICOOL_CHAT_API_KEY", "key")
    monkeypatch.delenv("GUJICOOL_CHAT_MODEL", raising=False)
    monkeypatch.setattr(ocr_backends.requests, "post", fake_post)

    GujicoolChatProvider().recognize_page(
        b"image", 0, 300, 200, IngestionConfig(ocr_engine="gujicool-chat", ocr_model="extract_text")
    )

    assert captured["model"] == "extract_text"


def test_gujicool_chat_punctuate(monkeypatch):
    captured: dict = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured.update(json or {})
        return FakeResponse({"choices": [{"message": {"content": "學而時習之，不亦說乎！"}}]})

    monkeypatch.setenv("GUJICOOL_CHAT_BASE_URL", "https://api.example.test/v1")
    monkeypatch.setenv("GUJICOOL_CHAT_API_KEY", "key")
    monkeypatch.setattr(ocr_backends.requests, "post", fake_post)

    text = GujicoolChatProvider().punctuate("學而時習之不亦說乎", IngestionConfig(ocr_engine="gujicool-chat"))

    assert captured["model"] == "punctuate"
    assert captured["messages"][0]["content"] == "學而時習之不亦說乎"
    assert text == "學而時習之，不亦說乎！"


def test_add_punctuation_attaches_page_text(monkeypatch):
    class FakePunctuator:
        def punctuate(self, text, config):
            return text + "。"

    monkeypatch.setattr(ocr_backends, "GujicoolChatProvider", FakePunctuator)
    document = {
        "metadata": {},
        "structure": {
            "pages": [
                {
                    "physical_page_index": 0,
                    "paragraphs": [{"text": "學而時習之"}, {"text": "不亦說乎"}],
                }
            ]
        },
    }
    result = PipelineResult(
        status="ok",
        source_id="s",
        resource_type="scanned_pdf",
        csl_json={},
        document_json=document,
        extra={},
    )

    ocr_backends._add_punctuation(result, document["structure"], IngestionConfig(ocr_engine="gujicool-chat"))

    assert document["metadata"]["punctuated_text"] == [{"page_idx": 0, "text": "學而時習之\n不亦說乎。"}]
    assert result.extra["punctuated_text"] == document["metadata"]["punctuated_text"]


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


class FakePaddleResult:
    def __init__(self, data: dict):
        self.json = {"res": data}


def _fake_paddle_module(builds: list[dict], result: dict):
    class FakePaddleOCR:
        def __init__(self, **options):
            builds.append(options)

        def predict(self, array):
            assert array is not None
            return [FakePaddleResult(result)]

    module = types.ModuleType("paddleocr")
    module.PaddleOCR = FakePaddleOCR
    return module


def test_paddleocr_provider_maps_lines_to_blocks(monkeypatch):
    builds: list[dict] = []
    monkeypatch.setitem(
        sys.modules,
        "paddleocr",
        _fake_paddle_module(
            builds,
            {
                "rec_polys": [
                    [[700, 10], [760, 10], [760, 100], [700, 100]],
                    [[100, 10], [160, 10], [160, 100], [100, 100]],
                ],
                "rec_texts": ["右列", "左列"],
                "rec_scores": [0.9, 0.8],
            },
        ),
    )
    monkeypatch.setattr(ocr_backends, "_png_to_bgr", lambda image: object())

    provider = PaddleOCRProvider()
    blocks = provider.recognize_page(b"png", 0, 1000, 2000, IngestionConfig(ocr_profile="ancient-cjk"))

    assert [block.text for block in blocks] == ["右列", "左列"]
    assert blocks[0].bbox == [700.0, 10.0, 760.0, 100.0]
    assert blocks[0].confidence == pytest.approx(0.9)
    assert builds[0]["text_detection_model_name"] == "PP-OCRv5_server_det"
    assert builds[0]["device"] == "cpu"
    assert "text_recognition_model_name" not in builds[0]


def test_paddleocr_provider_uses_explicit_recognition_model(monkeypatch):
    builds: list[dict] = []
    monkeypatch.setitem(
        sys.modules,
        "paddleocr",
        _fake_paddle_module(builds, {"rec_polys": [[[0, 0], [10, 0], [10, 10], [0, 10]]], "rec_texts": ["字"], "rec_scores": [1.0]}),
    )
    monkeypatch.setattr(ocr_backends, "_png_to_bgr", lambda image: object())

    provider = PaddleOCRProvider()
    config = IngestionConfig(ocr_profile="ancient-cjk", ocr_model="PP-OCRv6_medium_rec")
    provider.recognize_page(b"png", 0, 100, 100, config)
    provider.recognize_page(b"png", 0, 100, 100, config)

    assert len(builds) == 1
    assert builds[0]["text_recognition_model_name"] == "PP-OCRv6_medium_rec"


def test_paddleocr_provider_reports_missing_optional_dependency(monkeypatch):
    monkeypatch.setitem(sys.modules, "paddleocr", None)
    provider = PaddleOCRProvider()

    with pytest.raises(RuntimeError, match=r"citeindex\[ocr-paddle\]"):
        provider.recognize_page(b"png", 0, 100, 100, IngestionConfig(ocr_profile="ancient-cjk"))


def test_paddleocr_render_budget_replaces_default_zoom():
    class Page:
        rect = types.SimpleNamespace(width=595.0, height=842.0)

    assert ocr_backends._page_zoom(PaddleOCRProvider(), Page()) == pytest.approx(2400 / 842)
    assert ocr_backends._page_zoom(KandianProvider(), Page()) == 2.0

    class TinyPage:
        rect = types.SimpleNamespace(width=100.0, height=100.0)

    assert ocr_backends._page_zoom(PaddleOCRProvider(), TinyPage()) == 4.0
