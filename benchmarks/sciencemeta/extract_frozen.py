"""Run paired metadata extraction on frozen OCR/source blocks with a shared LM cache.

Both a control checkout and a patched checkout are invoked with PYTHONPATH
pointing at that checkout.  The two runs consume the same frozen
``source_blocks`` from a saved predictions file, so cloud OCR is never called
again.  Model responses are cached by (signature name, input kwargs): identical
prompts receive the identical reply in both arms, eliminating LLM sampling
noise wherever the two code versions build the same prompt.  A prompt that
differs because of the code change gets its own model call and is counted as a
cache miss.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from types import SimpleNamespace

import dspy
import fitz

import citeindex
from citeindex.ingestion.models import IngestionConfig
from citeindex.ingestion.pipelines import dspy_extract as extraction
from citeindex.ingestion.pipelines.common import determine_doc_type


def _serialise_result(result):
    if hasattr(result, "toDict"):
        data = result.toDict()
    elif hasattr(result, "model_dump"):
        data = result.model_dump()
    elif isinstance(result, dict):
        data = result
    else:
        data = {k: v for k, v in vars(result).items() if not k.startswith("_")}
    return json.loads(json.dumps(data, ensure_ascii=False, default=str))


def _prompt_key(signature, kwargs):
    payload = json.dumps(
        {
            "signature": getattr(signature, "__name__", str(signature)),
            "kwargs": kwargs,
        },
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class SharedLMCache:
    def __init__(self, path: Path, model: str):
        self.model = model
        self.path = path
        self.lock = threading.Lock()
        self.entries: dict[str, dict] = {}
        self.hits = 0
        self.misses = 0
        self.extra_calls = 0
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                item = json.loads(line)
                self.entries[item["key"]] = item["data"]

    def get(self, signature, kwargs):
        key = _prompt_key(signature, {"model": self.model, "inputs": kwargs})
        with self.lock:
            if key in self.entries:
                self.hits += 1
                return key, self.entries[key]
        return key, None

    def put(self, key, signature, data):
        with self.lock:
            self.entries[key] = data
            self.misses += 1
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({
                    "key": key,
                    "signature": getattr(signature, "__name__", str(signature)),
                    "data": data,
                }, ensure_ascii=False) + "\n")


def install_cache(cache: SharedLMCache):
    original_predict = dspy.Predict

    def cached_predict(signature):
        real_predictor = original_predict(signature)

        def predict(**kwargs):
            key, cached = cache.get(signature, kwargs)
            if cached is not None:
                return SimpleNamespace(**cached)
            result = real_predictor(**kwargs)
            data = _serialise_result(result)
            cache.put(key, signature, data)
            return SimpleNamespace(**data)

        return predict

    dspy.Predict = cached_predict


def load_jsonl(path: Path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--frozen", type=Path, required=True,
                        help="saved predictions JSONL whose source_blocks are frozen OCR/source blocks")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--llm", default="ollama/deepseek-v4.1-flash:1214-cloud")
    parser.add_argument("--modern-pdf-routing", action="store_true")
    parser.add_argument("--compare-pdf-titles", action="store_true")
    parser.add_argument("--page-range", default="1-6")
    parser.add_argument("--pages", default="")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--ids", default="", help="comma-separated source id prefixes for a smoke subset")
    args = parser.parse_args()

    manifest_rows = {row["id"]: row for row in load_jsonl(args.manifest)}
    frozen_rows = {row["id"]: row for row in load_jsonl(args.frozen)}
    ids = [row["id"] for row in load_jsonl(args.manifest) if row["id"] in frozen_rows]
    if args.ids:
        prefixes = tuple(part for part in args.ids.split(",") if part)
        ids = [source_id for source_id in ids if source_id.startswith(prefixes)]
    if args.limit:
        ids = ids[:args.limit]

    cache = SharedLMCache(args.cache, args.llm)
    install_cache(cache)
    print(f"citeindex={citeindex.__file__} records={len(ids)} cache_entries={len(cache.entries)}", flush=True)

    def run_one(source_id):
        started = time.monotonic()
        manifest_row = manifest_rows[source_id]
        frozen = frozen_rows[source_id]
        blocks = frozen.get("source_blocks") or []
        source_path = manifest_row.get("source_path")
        try:
            with Path(source_path).open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            expected = frozen.get("source_sha256") or manifest_row.get("source_sha256")
            if not expected or expected != digest or manifest_row.get("source_sha256") not in (None, digest):
                raise ValueError("frozen input digest does not match PDF")
            with fitz.open(source_path) as pdf:
                total_pages = pdf.page_count
            doc_type = determine_doc_type(source_path, total_pages)
            config = IngestionConfig(
                evidence_window="hybrid",
                compare_pdf_titles=args.compare_pdf_titles,
                modern_pdf_routing=args.modern_pdf_routing,
                llm_model=args.llm,
                output_mode="csl_evidence",
                page_range=args.page_range,
                pages=args.pages or None,
            )
            result = extraction._run_dspy_extraction(
                "", doc_type, config=config, source_blocks=blocks, total_pages=total_pages,
            )
            return {
                "id": source_id,
                "modality": manifest_row.get("modality"),
                "status": "ok" if result else "failed",
                "error": None if result else "empty extraction",
                "seconds": round(time.monotonic() - started, 3),
                "csl": result or {},
                "source_blocks": blocks,
                "source_sha256": digest,
            }
        except Exception as error:  # keep the run terminal and visible
            return {
                "id": source_id,
                "modality": manifest_row.get("modality"),
                "status": "failed",
                "error": f"{type(error).__name__}: {error}",
                "seconds": round(time.monotonic() - started, 3),
                "csl": {},
                "source_blocks": blocks,
            }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    completed = {}
    if args.out.exists():
        for row in load_jsonl(args.out):
            if row.get("status") == "ok":
                completed[row["id"]] = row
    pending = [source_id for source_id in ids if source_id not in completed]
    with args.out.open("a", encoding="utf-8") as stream:
        if args.workers <= 1:
            for source_id in pending:
                row = run_one(source_id)
                print(json.dumps(row, ensure_ascii=False), file=stream, flush=True)
                print(f"done {row['id'][:8]} {row['status']} {row['seconds']}s "
                      f"hits={cache.hits} misses={cache.misses}", flush=True)
        else:
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                futures = {pool.submit(run_one, source_id): source_id for source_id in pending}
                for future in as_completed(futures):
                    row = future.result()
                    print(json.dumps(row, ensure_ascii=False), file=stream, flush=True)
                    print(f"done {row['id'][:8]} {row['status']} {row['seconds']}s "
                          f"hits={cache.hits} misses={cache.misses}", flush=True)
    print(f"finished records={len(ids)} hits={cache.hits} misses={cache.misses} "
          f"citeindex={citeindex.__file__}", flush=True)


if __name__ == "__main__":
    main()
