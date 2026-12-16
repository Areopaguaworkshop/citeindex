"""Human-facing provenance, locator, and version/alias artifacts.

These artifacts are additive to the existing CSL/Merkle pipeline:

* ``source_provenance.json`` separates the work-level CSL record from the
  digital resource actually consulted (URL/file, access date, snapshot digest,
  archive URL, extraction method, repairs, and field verification status).
* ``locators.json`` exposes stable, human-readable quote and paragraph
  permalinks derived from ``quotation_locators.json``.
* ``record_aliases.json`` (at the corpus root) records the current version of
  each work and redirects old record IDs, folders, public IDs, and slugs to
  the newest ingestion.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from .deterministic import hash_payload
from .storage import csl_folder_name, write_json

ALIAS_FILENAME = "record_aliases.json"


_VERIFIED_FIELD_STATES = frozenset({
    "source-supported",
    "observed",
    "registry-sourced",
    "registry-corrected",
    "verified",
})


def slug_token(value: Any, max_len: int = 0) -> str:
    """Lowercase, hyphen-separated slug token that keeps CJK characters."""
    text = re.sub(r"[^\w\u4e00-\u9fff]+", "-", str(value or ""), flags=re.UNICODE)
    text = re.sub(r"-+", "-", text).strip("-").lower()
    if max_len and len(text) > max_len:
        text = text[:max_len].rstrip("-")
    return text


def public_slug(csl: Mapping[str, Any]) -> str:
    """Human-readable work slug: author-year-title (no opaque hash)."""
    authors = csl.get("author") or csl.get("editor") or []
    family = ""
    if isinstance(authors, list) and authors and isinstance(authors[0], Mapping):
        first = authors[0]
        family = first.get("literal") or first.get("family") or ""
    year = ""
    issued = csl.get("issued")
    if isinstance(issued, Mapping):
        parts = issued.get("date-parts")
        if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0]:
            year = str(parts[0][0])
    title = csl.get("title") or ""
    segments = [
        slug_token(family, 24),
        slug_token(year, 8),
        slug_token(title, 60),
    ]
    slug = "-".join(part for part in segments if part)
    if not slug:
        identity = str(csl.get("content_hash") or csl.get("id") or hash_payload(dict(csl)))
        slug = f"record-{identity[:8]}"
    return slug[:100].strip("-")


def public_id(csl: Mapping[str, Any], slug: str | None = None) -> str:
    slug = slug or public_slug(csl)
    identity = str(csl.get("content_hash") or csl.get("id") or hash_payload(dict(csl)))
    return f"{slug}-{identity[:12]}"


def record_locator(csl: Mapping[str, Any], slug: str | None = None) -> str:
    return f"citeindex:record:{public_id(csl, slug)}"


def _date_parts_to_iso(value: Any) -> str | None:
    if isinstance(value, Mapping):
        parts = value.get("date-parts")
        if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0]:
            nums = [int(part) for part in parts[0][:3]]
            if len(nums) >= 3:
                return f"{nums[0]:04d}-{nums[1]:02d}-{nums[2]:02d}"
            if len(nums) == 2:
                return f"{nums[0]:04d}-{nums[1]:02d}"
            return f"{nums[0]:04d}"
    if isinstance(value, str) and value.strip():
        return value.strip()[:10]
    return None


def _first_text(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _snapshot_identity(
    resource_type: str,
    extra: Mapping[str, Any],
    original_sha256: str | None,
    csl: Mapping[str, Any],
) -> tuple[str | None, str | None]:
    identity = extra.get("source_identity")
    if isinstance(identity, Mapping):
        digest = identity.get("sha256")
        artifact = identity.get("artifact")
    else:
        digest = None
        artifact = None
    if not digest:
        digest = extra.get("source_snapshot_digest") or original_sha256 or csl.get("source_sha256")
    if not artifact:
        if resource_type == "url_article" and digest:
            artifact = "source.html"
        elif resource_type == "media" and digest:
            artifact = "source.media"
    return (
        str(digest) if isinstance(digest, str) and digest else None,
        str(artifact) if isinstance(artifact, str) and artifact else None,
    )


def build_source_provenance(
    csl: Mapping[str, Any],
    *,
    resource_type: str,
    input_ref: str,
    extra: Mapping[str, Any] | None = None,
    original_sha256: str | None = None,
    document_json: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the digital-surrogate/provenance layer for one record."""
    extra = extra or {}
    slug = public_slug(csl)
    pid = public_id(csl, slug)
    locator = record_locator(csl, slug)
    snapshot_sha256, snapshot_artifact = _snapshot_identity(
        resource_type, extra, original_sha256, csl,
    )

    retrieval = extra.get("retrieval_metadata") if isinstance(extra.get("retrieval_metadata"), Mapping) else {}
    web = extra.get("web_metadata") if isinstance(extra.get("web_metadata"), Mapping) else {}
    consulted_url = _first_text(csl.get("URL"), retrieval.get("URL"))
    requested_url = _first_text(retrieval.get("requested_url"))
    ingested_at = csl.get("ingestion_timestamp")
    accessed = _date_parts_to_iso(csl.get("accessed")) or _first_text(retrieval.get("accessed"))
    accessed_basis = "observed" if accessed else "ingestion-date"
    if not accessed and isinstance(ingested_at, str) and ingested_at:
        accessed = ingested_at[:10]

    archive_url = None
    for container in (web, retrieval, extra, csl):
        if not isinstance(container, Mapping):
            continue
        archive_url = _first_text(
            container.get("archive_url"),
            container.get("archived_url"),
            container.get("wayback_url"),
            container.get("web_archive_url"),
        )
        if archive_url:
            break

    is_url_input = str(input_ref).startswith(("http://", "https://"))
    source_file = None if is_url_input or consulted_url else os.path.basename(str(input_ref).rstrip("/"))

    doc_meta = (document_json or {}).get("metadata") if isinstance(document_json, Mapping) else {}
    if not isinstance(doc_meta, Mapping):
        doc_meta = {}
    method_map = {
        "url_article": "html",
        "digital_pdf": "pdf-text",
        "scanned_pdf": "ocr",
        "media": "media",
    }
    extraction: dict[str, Any] = {
        "pipeline": resource_type,
        "method": method_map.get(resource_type, resource_type),
    }
    for key in ("ocr_engine", "ocr_profile", "reading_order", "document_type"):
        value = doc_meta.get(key)
        if value is not None:
            extraction[key] = value
    if "ocr_engine" not in extraction:
        backend = csl.get("_extraction_backend") or extra.get("extraction_backend")
        if backend:
            extraction["ocr_engine"] = backend

    repair = extra.get("citation_repair") if isinstance(extra.get("citation_repair"), Mapping) else {}
    applied_repairs = repair.get("applied") if isinstance(repair.get("applied"), list) else []

    field_status = dict(csl.get("_field_status") or {}) if isinstance(csl.get("_field_status"), Mapping) else {}
    flagged_fields = [
        field for field, state in field_status.items()
        if csl.get(field) is not None and state not in _VERIFIED_FIELD_STATES
    ]
    review_queue = list(csl.get("_review_queue") or []) if isinstance(csl.get("_review_queue"), list) else []

    return {
        "schema_version": "1.0",
        "record": {
            "id": csl.get("id"),
            "slug": slug,
            "public_id": pid,
            "locator": locator,
            "type": csl.get("type"),
            "title": csl.get("title"),
            "source_type": csl.get("source_type") or resource_type,
        },
        "version": {
            "content_hash": csl.get("content_hash"),
            "merkle_root": csl.get("merkle_root"),
            "source_sha256": snapshot_sha256,
            "page_scope": csl.get("page_scope"),
            "ingested_at": ingested_at,
            "version_id": str(csl.get("content_hash") or csl.get("id") or "")[:12] or None,
        },
        "consultation": {
            "resource_type": resource_type,
            "consulted_url": consulted_url,
            "requested_url": requested_url,
            "accessed": accessed,
            "accessed_basis": accessed_basis,
            "source_file": source_file,
            "snapshot_sha256": snapshot_sha256,
            "snapshot_artifact": snapshot_artifact,
            "archive_url": archive_url,
            "extraction": extraction,
            "web_metadata": dict(web) if web else {},
        },
        "repairs": {
            "source_sha256": repair.get("source_sha256"),
            "applied": applied_repairs,
        },
        "verification": {
            "citation_status": csl.get("_citation_status"),
            "field_status": field_status,
            "flagged_fields": flagged_fields,
            "review_queue": review_queue,
            "field_conflicts": dict(csl.get("_field_conflicts") or {})
            if isinstance(csl.get("_field_conflicts"), Mapping) else {},
            "field_provenance": dict(csl.get("_field_provenance") or {})
            if isinstance(csl.get("_field_provenance"), Mapping) else {},
        },
    }


def _locator_token(locator: Any) -> str:
    if not isinstance(locator, Mapping):
        return "q"
    if locator.get("printed_page_label") not in (None, ""):
        return "p" + slug_token(locator.get("printed_page_label"), 12)
    if locator.get("section_index") is not None:
        return "s" + slug_token(locator.get("section_index"), 8)
    if locator.get("segment_id") is not None:
        return "t" + slug_token(locator.get("segment_id"), 12)
    if isinstance(locator.get("physical_page_index"), int):
        return "p" + str(locator["physical_page_index"] + 1)
    return "q"


def _quote_anchor(entry: Mapping[str, Any]) -> tuple[str, str]:
    locator = entry.get("locator") if isinstance(entry.get("locator"), Mapping) else {}
    span_id = entry.get("span_id")
    if not isinstance(span_id, str) or not span_id:
        span_id = hash_payload({"quote": entry.get("quote"), "locator": locator})
    quote = str(entry.get("quote") or "")
    snippet = "-".join(slug_token(word) for word in re.findall(r"\w+", quote, flags=re.UNICODE)[:4])
    snippet = snippet[:32].strip("-") or "quote"
    anchor = f"quote-{_locator_token(locator)}-{snippet}-{span_id[:8]}"
    return anchor, span_id


def build_locators(
    csl: Mapping[str, Any],
    quotation_locators: list[Mapping[str, Any]] | None = None,
    *,
    folder_name: str | None = None,
) -> dict[str, Any]:
    """Build slug-first record/paragraph/quote locators from quote sidecar entries."""
    slug = public_slug(csl)
    pid = public_id(csl, slug)
    locator = record_locator(csl, slug)
    folder = folder_name or csl_folder_name(dict(csl))

    quotes: list[dict[str, Any]] = []
    paragraphs: dict[str, dict[str, Any]] = {}
    seen_anchors: set[str] = set()
    for raw in quotation_locators or []:
        if not isinstance(raw, Mapping):
            continue
        coordinates = raw.get("locator") if isinstance(raw.get("locator"), Mapping) else {}
        anchor, span_id = _quote_anchor(raw)
        if anchor in seen_anchors:
            suffix = hash_payload({"anchor": anchor, "locator": coordinates})[:8]
            anchor = f"{anchor}-{suffix}"
        seen_anchors.add(anchor)
        citation_item = raw.get("citation_item") if isinstance(raw.get("citation_item"), Mapping) else {}
        entry = {
            "anchor": anchor,
            "fragment": f"#{anchor}",
            "permalink": f"{locator}#{anchor}",
            "span_id": span_id,
            "label": citation_item.get("label"),
            "locator": citation_item.get("locator"),
            "citation_item": dict(citation_item),
            "locator_coordinates": dict(coordinates),
            "paragraph_id": coordinates.get("paragraph_id"),
            "node_id": coordinates.get("node_id"),
            "quote": raw.get("quote"),
        }
        quotes.append(entry)

        paragraph_id = coordinates.get("paragraph_id")
        if not isinstance(paragraph_id, str) or not paragraph_id:
            continue
        if paragraph_id in paragraphs:
            group = paragraphs[paragraph_id]
            group["quote_count"] += 1
            if span_id not in group["span_ids"]:
                group["span_ids"].append(span_id)
            continue
        loc = _locator_token(coordinates)
        para_anchor = f"para-{loc}-{slug_token(paragraph_id, 40)}"
        if para_anchor in seen_anchors:
            para_anchor = f"{para_anchor}-{hash_payload(coordinates)[:8]}"
        seen_anchors.add(para_anchor)
        paragraphs[paragraph_id] = {
            "anchor": para_anchor,
            "fragment": f"#{para_anchor}",
            "permalink": f"{locator}#{para_anchor}",
            "paragraph_id": paragraph_id,
            "label": citation_item.get("label"),
            "locator": citation_item.get("locator"),
            "node_id": coordinates.get("node_id"),
            "locator_coordinates": dict(coordinates),
            "quote_count": 1,
            "span_ids": [span_id],
        }

    return {
        "schema_version": "1.0",
        "record": {
            "id": csl.get("id"),
            "slug": slug,
            "public_id": pid,
            "locator": locator,
            "library_path": f"library/{folder}.md",
            "locator_manifest": f"corpus/{folder}/locators.json",
        },
        "paragraphs": list(paragraphs.values()),
        "quotes": quotes,
    }


def load_record_aliases(corpus_root: str) -> dict[str, Any]:
    import json

    path = os.path.join(corpus_root, ALIAS_FILENAME)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("records"), dict):
        data["records"] = {}
    if not isinstance(data.get("aliases"), dict):
        data["aliases"] = {}
    return data


def _same_record_source(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    if left.get("page_scope") != right.get("page_scope"):
        return False
    record_id = left.get("record_id")
    source_sha256 = left.get("source_sha256")
    return bool(
        (record_id and record_id == right.get("record_id"))
        or (source_sha256 and source_sha256 == right.get("source_sha256"))
    )


def update_record_aliases(
    corpus_root: str,
    csl: Mapping[str, Any],
    provenance: Mapping[str, Any],
    folder_name: str,
) -> dict[str, Any]:
    """Record the current version and point old identifiers at it."""
    data = load_record_aliases(corpus_root)
    records = data["records"]
    aliases = data["aliases"]
    record = provenance.get("record") if isinstance(provenance.get("record"), Mapping) else {}
    consultation = provenance.get("consultation") if isinstance(provenance.get("consultation"), Mapping) else {}
    slug = str(record.get("slug") or public_slug(csl))
    record_info = {
        "record_id": csl.get("id"),
        "folder": folder_name,
        "public_id": record.get("public_id") or public_id(csl, slug),
        "slug": slug,
        "content_hash": csl.get("content_hash"),
        "source_sha256": consultation.get("snapshot_sha256") or csl.get("source_sha256"),
        "page_scope": csl.get("page_scope"),
        "ingested_at": csl.get("ingestion_timestamp"),
        "accessed": consultation.get("accessed"),
        "source_type": csl.get("source_type"),
        "title": csl.get("title"),
        "type": csl.get("type"),
    }
    page_scope = record_info["page_scope"]
    entry_key = next(
        (
            key for key, candidate in records.items()
            if isinstance(candidate, Mapping)
            and isinstance(candidate.get("current"), Mapping)
            and _same_record_source(record_info, candidate["current"])
        ),
        None,
    )

    previous: dict[str, Any] = {}
    if entry_key is None:
        entry_key = slug
        if entry_key in records:
            # Keep unrelated sources and distinct page windows in separate entries.
            scope_token = "".join(
                char if char.isalnum() or char in "._-" else "_"
                for char in str(page_scope or "full")
            )[:24] or "full"
            candidate_key = f"{slug}@{scope_token}"
            suffix = 1
            while candidate_key in records:
                candidate_key = f"{slug}@{scope_token}-{suffix}"
                suffix += 1
            entry_key = candidate_key
        entry = {"slug": slug, "versions": [], "current": record_info}
        records[entry_key] = entry
    else:
        entry = records[entry_key]
        if isinstance(entry.get("current"), Mapping):
            previous = dict(entry["current"])
        if entry_key != slug and slug not in records:
            entry["slug"] = slug
            records.pop(entry_key)
            records[slug] = entry
            aliases[entry_key] = {
                "record_id": record_info["record_id"],
                "folder": record_info["folder"],
                "public_id": record_info["public_id"],
                "slug": slug,
            }
            entry_key = slug
        elif entry_key != slug:
            entry["slug"] = slug

    versions = entry.get("versions")
    if not isinstance(versions, list):
        versions = []
    replaced = False
    for index, version in enumerate(versions):
        if isinstance(version, Mapping) and (
            (record_info["record_id"] is not None and version.get("record_id") == record_info["record_id"])
            or (
                record_info["record_id"] is None
                and version.get("folder") == record_info["folder"]
            )
        ):
            versions[index] = record_info
            replaced = True
            break
    if not replaced:
        versions.append(record_info)
    entry["versions"] = versions
    entry["current"] = record_info
    entry["slug"] = slug
    entry["updated_at"] = datetime.now(UTC).replace(microsecond=0).isoformat()

    previous_ids = {str(value) for value in (previous.get("record_id"), previous.get("folder"), previous.get("public_id")) if value}
    target = {
        "record_id": record_info["record_id"],
        "folder": record_info["folder"],
        "public_id": record_info["public_id"],
        "slug": slug,
    }
    for alias_key, alias_target in list(aliases.items()):
        if not isinstance(alias_target, Mapping):
            continue
        if str(alias_target.get("record_id") or "") in previous_ids or str(alias_target.get("folder") or "") in previous_ids or str(alias_target.get("public_id") or "") in previous_ids:
            aliases[alias_key] = dict(target)
    for version in versions:
        if not isinstance(version, Mapping) or not _same_record_source(version, record_info):
            continue
        if version.get("record_id") == record_info["record_id"] and version.get("folder") == record_info["folder"]:
            continue
        for key in (version.get("record_id"), version.get("folder"), version.get("public_id")):
            if key:
                aliases[str(key)] = dict(target)

    data["schema_version"] = "1.0"
    data["updated_at"] = entry["updated_at"]
    write_json(os.path.join(corpus_root, ALIAS_FILENAME), data)
    return data


def resolve_record_alias(corpus_root: str, identifier: str) -> dict[str, Any] | None:
    """Resolve an old record id/folder/public id/slug to the current record."""
    if not identifier:
        return None
    data = load_record_aliases(corpus_root)
    records = data.get("records") or {}
    aliases = data.get("aliases") or {}
    entry = records.get(identifier)
    if isinstance(entry, Mapping):
        current = entry.get("current")
        if isinstance(current, Mapping):
            return dict(current)
    historical = None
    for entry in records.values():
        if not isinstance(entry, Mapping):
            continue
        current = entry.get("current")
        if not isinstance(current, Mapping):
            continue
        if current.get("public_id") == identifier:
            return dict(current)
        versions = entry.get("versions")
        if not isinstance(versions, list):
            continue
        for version in versions:
            if isinstance(version, Mapping) and identifier in (
                version.get("record_id"), version.get("folder"), version.get("public_id"),
            ):
                if _same_record_source(version, current):
                    return dict(current)
                # Older alias maps could group different sources by slug.
                # Prefer the original record over an unrelated redirect.
                historical = dict(version)
    if historical is not None:
        return historical
    target = aliases.get(identifier)
    if isinstance(target, Mapping):
        return dict(target)
    return None
