"""Local media ingestion is opt-in, so a package install stays light."""

from __future__ import annotations

from citeindex.ingestion import CiteIndexIngestionOrchestrator
from citeindex.ingestion.models import IngestionConfig


def _source(tmp_path):
    path = tmp_path / "lecture-01.mp3"
    path.write_bytes(b"not a real audio file")
    return path


def test_local_media_requires_opt_in(tmp_path):
    source = _source(tmp_path)
    orchestrator = CiteIndexIngestionOrchestrator(str(tmp_path / "corpus"))

    kind, normalized = orchestrator.detect_resource_type(str(source), IngestionConfig())

    assert kind == "media_disabled"
    assert normalized == str(source.resolve())


def test_local_media_enabled_routes_to_media(tmp_path):
    source = _source(tmp_path)
    orchestrator = CiteIndexIngestionOrchestrator(str(tmp_path / "corpus"))

    kind, normalized = orchestrator.detect_resource_type(
        str(source), IngestionConfig(media_enabled=True)
    )

    assert kind == "media"
    assert normalized == str(source.resolve())


def test_disabled_media_returns_actionable_failure(tmp_path):
    source = _source(tmp_path)
    orchestrator = CiteIndexIngestionOrchestrator(str(tmp_path / "corpus"))

    result = orchestrator.ingest(str(source), IngestionConfig())

    assert result["status"] == "blocked"
    assert result["error_code"] == "media_disabled"
    assert "--media" in result["next_action"]


def test_media_enabled_defaults_false():
    assert IngestionConfig().media_enabled is False
