import logging
import os
from collections.abc import Callable

from ..models import IngestionConfig, PipelineResult

logger = logging.getLogger(__name__)


def _resolve_backend(name: str) -> Callable[[str, str, IngestionConfig | None], PipelineResult]:
    if name == "mineru":
        from . import mineru
        return mineru.run
    if name == "glm-ocr":
        from . import glm_ocr
        return glm_ocr.run
    raise ValueError(f"Unsupported scanned OCR engine: {name}")


def run(
    pdf_path: str,
    config: IngestionConfig | None = None,
) -> PipelineResult:
    cfg = config or IngestionConfig()
    backend_name = cfg.ocr_engine or "mineru"
    logger.info("Starting scanned PDF pipeline: backend=%s, file=%s", backend_name, os.path.basename(pdf_path))
    if backend_name in {"mineru", "glm-ocr"}:
        backend = _resolve_backend(backend_name)
        result = backend(pdf_path, "scanned_pdf", cfg)
    else:
        from .ocr_backends import run_cloud_backend

        result = run_cloud_backend(pdf_path, cfg)
    logger.info("Scanned PDF pipeline completed: backend=%s", backend_name)
    return result
