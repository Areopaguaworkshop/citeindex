"""Cloud OCR backends normalized into the shared scanned ``content_list`` shape.

Each provider recognizes one rendered PDF page. The shared runner converts the
returned blocks into the same ``content_list`` that MinerU and GLM-OCR produce,
then hands the page to ``build_scanned_pipeline_result``. This keeps citation
extraction, PageIndex, Merkle construction, and persistence unchanged.

Credentials stay in environment variables:

- ``KANDIAN_TOKEN`` and ``KANDIAN_EMAIL`` for 看典古籍.
- ``GUJICOOL_ACCESS_TOKEN`` for 古籍酷.
- ``GOOGLE_CLOUD_PROJECT``, ``GOOGLE_CLOUD_LOCATION``,
  ``GOOGLE_DOCUMENTAI_PROCESSOR_ID`` for Google Document AI.
- ``AZURE_DOCINT_ENDPOINT`` and ``AZURE_DOCINT_KEY`` for Azure DI.
- ``OPENAI_API_KEY`` and optional ``OPENAI_OCR_MODEL`` for OpenAI.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import fitz
import requests

from ...utils import parse_page_range
from ..models import IngestionConfig, PipelineResult
from .mineru import content_list_to_document_structure, content_list_to_paragraphs
from .reading_order import order_content_list
from .scanned_common import build_scanned_pipeline_result


@dataclass
class OCRBlock:
    """One recognized block on one physical page."""

    text: str
    page_idx: int
    bbox: list[float] | None = None
    type: str = "text"
    confidence: float | None = None
    heading_level: int | None = None


class OCRProvider(Protocol):
    name: str

    def recognize_page(
        self,
        image: bytes,
        page_idx: int,
        width: int,
        height: int,
        config: IngestionConfig,
    ) -> list[OCRBlock]:
        """Recognize one page image and return blocks in any order."""


def _cache_root() -> Path:
    configured = os.environ.get("CITEINDEX_OCR_CACHE_DIR", "").strip()
    return Path(configured).expanduser() if configured else Path.home() / ".cache" / "citeindex" / "ocr"


def _source_digest(pdf_path: str) -> str:
    digest = hashlib.sha256()
    with open(pdf_path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _cache_path(source_digest: str, page_idx: int, config: IngestionConfig) -> Path:
    identity = "|".join(
        [
            source_digest,
            str(page_idx),
            config.ocr_engine,
            config.ocr_model,
            config.text_direction,
            os.environ.get("OPENAI_OCR_MODEL", ""),
            os.environ.get("AZURE_DOCINT_MODEL", ""),
            os.environ.get("GOOGLE_DOCUMENTAI_PROCESSOR_ID", ""),
            os.environ.get("OLLAMA_OCR_MODEL", ""),
        ]
    )
    return _cache_root() / f"{hashlib.sha256(identity.encode('utf-8')).hexdigest()}.json"


def _read_cache(path: Path) -> list[OCRBlock] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, list):
        return None
    blocks: list[OCRBlock] = []
    for item in payload:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            return None
        bbox = item.get("bbox")
        blocks.append(
            OCRBlock(
                text=item["text"],
                page_idx=int(item.get("page_idx", 0)),
                bbox=[float(value) for value in bbox] if isinstance(bbox, list) and len(bbox) >= 4 else None,
                type=str(item.get("type") or "text"),
                confidence=float(item["confidence"]) if item.get("confidence") is not None else None,
                heading_level=int(item["heading_level"]) if item.get("heading_level") is not None else None,
            )
        )
    return blocks


def _write_cache(path: Path, blocks: list[OCRBlock]) -> None:
    if not blocks:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.parent.chmod(0o700)
        except OSError:
            pass
        payload = [
            {
                "text": block.text,
                "page_idx": block.page_idx,
                "bbox": block.bbox,
                "type": block.type,
                "confidence": block.confidence,
                "heading_level": block.heading_level,
            }
            for block in blocks
        ]
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        # A cache failure must not fail ingestion.
        return


def _require_env(*names: str) -> tuple[str, ...]:
    values = tuple((os.environ.get(name) or "").strip() for name in names)
    missing = [name for name, value in zip(names, values, strict=True) if not value]
    if missing:
        raise RuntimeError(f"Missing OCR credentials: {', '.join(missing)}")
    return values


def _full_bbox(width: int, height: int) -> list[float]:
    return [0.0, 0.0, float(width), float(height)]


def _polygon_bbox(points: Any, width: int, height: int) -> list[float] | None:
    if not isinstance(points, (list, tuple)) or not points:
        return None
    flat: list[float] = []
    for point in points:
        if isinstance(point, (list, tuple)) and len(point) >= 2:
            flat.extend([float(point[0]), float(point[1])])
        elif isinstance(point, (int, float)):
            flat.append(float(point))
    if len(flat) < 4:
        return None
    xs = flat[0::2]
    ys = flat[1::2]
    return [max(0.0, min(xs)), max(0.0, min(ys)), min(float(width), max(xs)), min(float(height), max(ys))]


def _mean_confidence(words: Any) -> float | None:
    if not isinstance(words, list):
        return None
    values = [float(word.get("confidence")) for word in words if isinstance(word, dict) and word.get("confidence") is not None]
    return sum(values) / len(values) if values else None


def _boxes_bbox(boxes: list[Any], width: int, height: int) -> list[float] | None:
    coordinates = [
        box for box in boxes
        if isinstance(box, (list, tuple)) and len(box) >= 4
    ]
    if not coordinates:
        return None
    xs = [float(value) for box in coordinates for value in (box[0], box[2])]
    ys = [float(value) for box in coordinates for value in (box[1], box[3])]
    return [max(0.0, min(xs)), max(0.0, min(ys)), min(float(width), max(xs)), min(float(height), max(ys))]


def _parse_json_object(value: str) -> dict[str, Any] | None:
    text = value.strip()
    if text.startswith("```"):
        text = text.strip("`").strip()
        if "\n" in text:
            text = text.split("\n", 1)[1].strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            parsed = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return None
    return parsed if isinstance(parsed, dict) else None


class KandianProvider:
    """看典古籍 ancient OCR. Vertical columns and interlinear notes are native."""

    name = "kandian"
    url = os.environ.get("KANDIAN_OCR_URL", "https://ocr.kandianguji.com/ocr_api")

    def recognize_page(self, image: bytes, page_idx: int, width: int, height: int, config: IngestionConfig) -> list[OCRBlock]:
        token, email = _require_env("KANDIAN_TOKEN", "KANDIAN_EMAIL")
        mode = {"vertical": "sp", "horizontal": "hp"}.get(config.text_direction, "auto")
        payload = {
            "token": token,
            "email": email,
            "image": base64.b64encode(image).decode("ascii"),
            "det_mode": mode,
            "return_position": True,
            "return_choices": False,
            "det_layout": True,
            "return_layout": True,
            "version": "v2",
        }
        response = requests.post(self.url, json=payload, timeout=120)
        if response.status_code >= 400:
            raise RuntimeError(f"Kandian OCR failed with HTTP {response.status_code}")
        body = response.json()
        if body.get("message") != "success":
            raise RuntimeError(f"Kandian OCR failed: {body.get('info') or body.get('message') or 'unknown error'}")
        data = body.get("data") or {}
        lines = data.get("text_lines") if isinstance(data, dict) else None
        if not isinstance(lines, list) or not lines:
            texts = data.get("texts") if isinstance(data, dict) else None
            texts = texts if isinstance(texts, list) else []
            return [OCRBlock(str(text).strip(), page_idx, _full_bbox(width, height)) for text in texts if str(text).strip()]

        blocks: list[OCRBlock] = []
        for line in lines:
            if not isinstance(line, dict):
                continue
            text = str(line.get("text") or "").strip()
            if not text:
                continue
            blocks.append(
                OCRBlock(
                    text=text,
                    page_idx=page_idx,
                    bbox=_polygon_bbox(line.get("position"), width, height) or _full_bbox(width, height),
                    type="discarded" if line.get("layout_classes_id") == 1 else "text",
                    confidence=_mean_confidence(line.get("words")),
                )
            )
        return blocks


class GujicoolProvider:
    """古籍酷 ancient OCR. The endpoint is vertical-CJK first."""

    name = "gujicool"
    url = os.environ.get("GUJICOOL_OCR_URL", "https://gj.cool/ocr_pro")

    def recognize_page(self, image: bytes, page_idx: int, width: int, height: int, config: IngestionConfig) -> list[OCRBlock]:
        token = os.environ.get("GUJICOOL_ACCESS_TOKEN", "").strip()
        if not token:
            raise RuntimeError("Missing OCR credentials: GUJICOOL_ACCESS_TOKEN")
        response = requests.post(
            self.url,
            headers={"Authorization": f"gjcool {token}"},
            files={"img": ("page.png", image, "image/png")},
            data={"layout_type": "2"},
            timeout=120,
        )
        if response.status_code >= 400:
            raise RuntimeError(f"Gujicool OCR failed with HTTP {response.status_code}")
        body = response.json()
        if body.get("msg"):
            raise RuntimeError(f"Gujicool OCR failed: {body['msg']}")
        chars = body.get("chars") or []
        coors = body.get("coors") or []
        line_ids = body.get("line_ids") or []
        probs = body.get("char_probs") or []
        if not chars or not coors:
            return []
        groups: dict[int, list[int]] = {}
        for index, line_id in enumerate(line_ids):
            groups.setdefault(int(line_id), []).append(index)
        raw_lines = str(body.get("text") or "").split("\n")
        blocks: list[OCRBlock] = []
        for position, (_, indices) in enumerate(groups.items()):
            text = raw_lines[position].strip() if position < len(raw_lines) else "".join(str(chars[i]) for i in indices)
            if not text:
                continue
            boxes = [coors[i] for i in indices if isinstance(coors[i], (list, tuple)) and len(coors[i]) >= 4]
            bbox = _boxes_bbox(boxes, width, height) if boxes else _full_bbox(width, height)
            values = [float(probs[i]) for i in indices if i < len(probs) and isinstance(probs[i], (int, float))]
            blocks.append(
                OCRBlock(
                    text=text,
                    page_idx=page_idx,
                    bbox=bbox,
                    type="text",
                    confidence=sum(values) / len(values) if values else None,
                )
            )
        return blocks


class GoogleDocumentAIProvider:
    """Google Enterprise Document OCR through the optional Document AI SDK."""

    name = "google-docai"

    def recognize_page(self, image: bytes, page_idx: int, width: int, height: int, config: IngestionConfig) -> list[OCRBlock]:
        project, location, processor_id = _require_env(
            "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION", "GOOGLE_DOCUMENTAI_PROCESSOR_ID"
        )
        try:
            from google.cloud import documentai
        except ImportError as exc:
            raise RuntimeError("Google Document AI requires `pip install 'citeindex[ocr-google]'`") from exc

        client = documentai.DocumentProcessorServiceClient()
        name = client.processor_path(project, location, processor_id)
        request = documentai.ProcessRequest(
            name=name,
            raw_document=documentai.RawDocument(content=image, mime_type="image/png"),
        )
        document = client.process_document(request=request).document
        page = document.pages[0] if document.pages else None
        if page is None:
            return []
        blocks: list[OCRBlock] = []
        elements = list(page.paragraphs) or list(page.blocks)
        for element in elements:
            layout = element.layout
            text = _google_anchor_text(document.text, layout)
            if not text:
                continue
            blocks.append(
                OCRBlock(
                    text=text,
                    page_idx=page_idx,
                    bbox=_google_bbox(layout.bounding_poly, width, height),
                    type="text",
                    confidence=float(layout.confidence) if layout.confidence else None,
                )
            )
        return blocks


def _google_anchor_text(document_text: str, layout: Any) -> str:
    anchor = getattr(layout, "text_anchor", None)
    segments = getattr(anchor, "text_segments", None) if anchor is not None else None
    if segments:
        return "".join(document_text[int(segment.start_index):int(segment.end_index)] for segment in segments).strip()
    return ""


def _google_bbox(poly: Any, width: int, height: int) -> list[float]:
    vertices = getattr(poly, "normalized_vertices", None) or getattr(poly, "vertices", None) or []
    points = [(float(vertex.x), float(vertex.y)) for vertex in vertices]
    if not points:
        return _full_bbox(width, height)
    normalized = bool(getattr(poly, "normalized_vertices", None))
    xs = [x * width if normalized else x for x, _ in points]
    ys = [y * height if normalized else y for _, y in points]
    return [max(0.0, min(xs)), max(0.0, min(ys)), min(float(width), max(xs)), min(float(height), max(ys))]


class AzureDocumentIntelligenceProvider:
    """Azure Document Intelligence Read/Layout over the REST API."""

    name = "azure-docint"
    api_version = "2024-11-30"

    def recognize_page(self, image: bytes, page_idx: int, width: int, height: int, config: IngestionConfig) -> list[OCRBlock]:
        endpoint, key = _require_env("AZURE_DOCINT_ENDPOINT", "AZURE_DOCINT_KEY")
        model = os.environ.get("AZURE_DOCINT_MODEL", "prebuilt-layout").strip() or "prebuilt-layout"
        api_version = os.environ.get("AZURE_DOCINT_API_VERSION", self.api_version).strip() or self.api_version
        url = f"{endpoint.rstrip('/')}/documentintelligence/documentModels/{model}:analyze?api-version={api_version}"
        response = requests.post(
            url,
            headers={"Ocp-Apim-Subscription-Key": key, "Content-Type": "image/png"},
            data=image,
            timeout=60,
        )
        if response.status_code not in {200, 202}:
            raise RuntimeError(f"Azure OCR failed with HTTP {response.status_code}")
        if response.status_code == 200:
            result = response.json().get("analyzeResult") or {}
        else:
            operation = response.headers.get("Operation-Location") or response.headers.get("operation-location")
            if not operation:
                raise RuntimeError("Azure OCR did not return an Operation-Location header")
            result = self._poll(operation, key)
        page = (result.get("pages") or [{}])[0]
        lines = page.get("lines") or []
        blocks: list[OCRBlock] = []
        for line in lines:
            text = str(line.get("content") or "").strip()
            if not text:
                continue
            blocks.append(
                OCRBlock(
                    text=text,
                    page_idx=page_idx,
                    bbox=_polygon_bbox(line.get("polygon"), width, height) or _full_bbox(width, height),
                    type="text",
                    confidence=_mean_confidence(line.get("words")),
                )
            )
        return blocks

    def _poll(self, operation: str, key: str) -> dict[str, Any]:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            response = requests.get(operation, headers={"Ocp-Apim-Subscription-Key": key}, timeout=30)
            response.raise_for_status()
            body = response.json()
            if body.get("status") == "succeeded":
                return body.get("analyzeResult") or {}
            if body.get("status") in {"failed", "canceled"}:
                raise RuntimeError(f"Azure OCR failed: {body.get('status')}")
            time.sleep(1)
        raise RuntimeError("Azure OCR timed out after 60 seconds")


class OllamaOCRProvider:
    """Ollama Cloud/local vision as a text-first fallback.

    This adapter sends the full page to one model. It returns one page-level
    block, so it has no block bounding boxes. Use GLM-OCR or a cloud OCR parser
    when citation locators need block geometry.
    """

    name = "ollama"

    def recognize_page(self, image: bytes, page_idx: int, width: int, height: int, config: IngestionConfig) -> list[OCRBlock]:
        host = os.environ.get("OLLAMA_HOST", config.ollama_host).rstrip("/")
        model = os.environ.get("OLLAMA_OCR_MODEL", "").strip()
        if not model:
            model = config.ocr_model if config.ocr_model not in {"", "glm-ocr:latest"} else "deepseek-v4.1-flash:1017"
        direction = "vertical CJK, columns top-to-bottom and right-to-left" if config.text_direction == "vertical" else "horizontal"
        payload = {
            "model": model,
            "prompt": (
                "Transcribe all text on this page in reading order. "
                f"The page is {direction}. Return only the transcription. "
                "Do not summarize and do not add commentary."
            ),
            "images": [base64.b64encode(image).decode("ascii")],
            "stream": False,
        }
        headers: dict[str, str] = {}
        api_key = os.environ.get("OLLAMA_API_KEY", "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        elif "ollama.com" in host:
            raise RuntimeError("Missing OCR credentials: OLLAMA_API_KEY")
        response = requests.post(f"{host}/api/generate", headers=headers, json=payload, timeout=180)
        if response.status_code >= 400:
            raise RuntimeError(f"Ollama OCR failed with HTTP {response.status_code}")
        text = str(response.json().get("response") or "").strip()
        return [OCRBlock(text=text, page_idx=page_idx, bbox=_full_bbox(width, height))] if text else []


class OpenAIOCRProvider:
    """OpenAI vision as a text-first fallback. Bounding boxes are best effort."""
    name = "openai"

    def recognize_page(self, image: bytes, page_idx: int, width: int, height: int, config: IngestionConfig) -> list[OCRBlock]:
        key = os.environ.get("OPENAI_API_KEY", "").strip()
        if not key:
            raise RuntimeError("Missing OCR credentials: OPENAI_API_KEY")
        base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        model = os.environ.get("OPENAI_OCR_MODEL", "").strip()
        if not model:
            model = config.ocr_model if config.ocr_model not in {"", "glm-ocr:latest"} else "gpt-4.1-mini"
        direction = "vertical CJK, columns top-to-bottom and right-to-left" if config.text_direction == "vertical" else "horizontal"
        prompt = (
            "Transcribe all text on this page in reading order. "
            f"The page is {direction}. "
            "Return a JSON object with a blocks array. Each block has text, bbox as "
            "[x0,y0,x1,y1] normalized to 0-1, and type (text, heading, table, or figure). "
            "Do not summarize and do not add commentary."
        )
        payload = {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{base64.b64encode(image).decode('ascii')}", "detail": "high"}},
                    ],
                }
            ],
            "temperature": 0,
            "response_format": {"type": "json_object"},
        }
        response = requests.post(f"{base_url}/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=payload, timeout=180)
        if response.status_code == 400 and "response_format" in payload:
            payload.pop("response_format", None)
            response = requests.post(f"{base_url}/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=payload, timeout=180)
        if response.status_code >= 400:
            raise RuntimeError(f"OpenAI OCR failed with HTTP {response.status_code}")
        content = (response.json().get("choices") or [{}])[0].get("message", {}).get("content") or ""
        parsed = _parse_json_object(content)
        blocks: list[OCRBlock] = []
        if parsed:
            for item in parsed.get("blocks") or []:
                if not isinstance(item, dict):
                    continue
                text = str(item.get("text") or "").strip()
                if not text:
                    continue
                bbox = item.get("bbox")
                if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
                    bbox = [float(bbox[0]) * width, float(bbox[1]) * height, float(bbox[2]) * width, float(bbox[3]) * height]
                else:
                    bbox = _full_bbox(width, height)
                blocks.append(OCRBlock(text=text, page_idx=page_idx, bbox=bbox, type=str(item.get("type") or "text")))
        if blocks:
            return blocks
        text = str(content).strip()
        return [OCRBlock(text=text, page_idx=page_idx, bbox=_full_bbox(width, height))] if text else []


_PROVIDERS: dict[str, type[OCRProvider]] = {
    "kandian": KandianProvider,
    "gujicool": GujicoolProvider,
    "google-docai": GoogleDocumentAIProvider,
    "azure-docint": AzureDocumentIntelligenceProvider,
    "openai": OpenAIOCRProvider,
    "ollama": OllamaOCRProvider,
}


def _blocks_to_content_list(blocks: list[OCRBlock], page_sizes: dict[int, tuple[int, int]]) -> list[dict[str, Any]]:
    content: list[dict[str, Any]] = []
    for block in blocks:
        text = block.text.strip()
        if not text or block.type == "discarded":
            continue
        width, height = page_sizes.get(block.page_idx, (0, 0))
        bbox = block.bbox or _full_bbox(width, height)
        item: dict[str, Any] = {
            "type": block.type or "text",
            "page_idx": block.page_idx,
            "bbox": bbox,
            "text": text,
        }
        heading_level = block.heading_level or (2 if block.type == "heading" else None)
        if heading_level:
            item["text_level"] = heading_level
            item["heading_level"] = heading_level
        if block.confidence is not None:
            item["confidence"] = block.confidence
        content.append(item)
    return content


def run_cloud_backend(pdf_path: str, config: IngestionConfig) -> PipelineResult:
    """Render each selected page, call the configured provider, and build a record."""
    provider_type = _PROVIDERS.get(config.ocr_engine)
    if provider_type is None:
        raise ValueError(f"Unsupported cloud OCR engine: {config.ocr_engine}")
    provider = provider_type()
    blocks: list[OCRBlock] = []
    page_sizes: dict[int, tuple[int, int]] = {}
    source_digest = _source_digest(pdf_path) if config.ocr_cache else ""
    with fitz.open(pdf_path) as doc:
        page_numbers = parse_page_range(config.pages, doc.page_count) if config.pages else list(range(1, doc.page_count + 1))
        limit = config.ocr_max_cloud_pages
        if limit is not None and len(page_numbers) > limit:
            raise ValueError(
                f"Cloud OCR would process {len(page_numbers)} pages; "
                f"--ocr-max-cloud-pages is {limit}. Narrow --pages or raise the limit."
            )
        for page_number in page_numbers:
            page = doc[page_number - 1]
            pix = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
            page_sizes[page_number - 1] = (pix.width, pix.height)
            cache_path = _cache_path(source_digest, page_number - 1, config) if source_digest else None
            if cache_path is not None:
                cached = _read_cache(cache_path)
                if cached is not None:
                    blocks.extend(cached)
                    continue
            page_blocks = provider.recognize_page(
                pix.tobytes("png"),
                page_number - 1,
                pix.width,
                pix.height,
                config,
            )
            if cache_path is not None:
                _write_cache(cache_path, page_blocks)
            blocks.extend(page_blocks)

    if not blocks:
        raise RuntimeError(f"{config.ocr_engine} returned no text for {pdf_path}")

    content_list = _blocks_to_content_list(blocks, page_sizes)
    content_list = order_content_list(content_list, config.text_direction)
    page_number_map = {item["page_idx"]: item["page_idx"] + 1 for item in content_list}
    document_structure = content_list_to_document_structure(content_list, page_number_map, images=[])
    page_paragraphs = content_list_to_paragraphs(content_list, page_number_map)
    return build_scanned_pipeline_result(
        pdf_path=pdf_path,
        backend_name=config.ocr_engine,
        source_type="scanned_pdf",
        config=config,
        content_list=content_list,
        document_structure=document_structure,
        page_paragraphs=page_paragraphs,
        markdown_text=None,
        images_tmpdir=None,
        images_list=[],
    )
