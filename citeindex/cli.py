"""CiteIndex CLI — ingest sources with proper citation.

Usage:
    citeindex <path_or_url>              # ingest a file or URL
    citeindex <path_or_url> [options]    # ingest with options
"""

import argparse
import json
import sys
from email.utils import parseaddr

from citeindex.ingestion import CiteIndexIngestionOrchestrator
from citeindex.ingestion.models import OCR_ENGINES, OCR_PROFILES, OUTPUT_MODES, IngestionConfig
from citeindex.logging_config import configure_logging


def _mineru_timeout_seconds(value: str) -> int:
    timeout = int(value)
    if timeout < 1 or timeout > 3600:
        raise argparse.ArgumentTypeError("must be between 1 and 3600 seconds")
    return timeout


def _non_negative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be 0 or greater")
    return parsed


def _mineru_chunk_pages(value: str) -> int | str:
    normalized = value.strip().lower()
    if normalized == "auto":
        return "auto"
    return _non_negative_int(value)


def _provider_qualified_model(value: str) -> str:
    model = value.strip()
    if not model or "/" not in model or model.startswith("/") or model.endswith("/"):
        raise argparse.ArgumentTypeError("must be a non-empty provider-qualified model, e.g. openai/gpt-5")
    return model


def _contact_email(value: str) -> str:
    address = value.strip()
    _, parsed = parseaddr(address)
    if not address or parsed != address or "@" not in parsed:
        raise argparse.ArgumentTypeError("must be a valid email address")
    local, _, domain = parsed.partition("@")
    if not local or not domain or "." not in domain:
        raise argparse.ArgumentTypeError("must be a valid email address")
    return address


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="citeindex",
        description="CiteIndex — ingest sources with proper citation",
    )
    parser.add_argument(
        "input",
        help="Input file path or URL to ingest",
    )
    parser.add_argument(
        "--corpus-root",
        default="corpus",
        help="Corpus output root directory (default: corpus)",
    )
    parser.add_argument(
        "--schema-version",
        default="1.0.0",
        help="Schema version tag (default: 1.0.0)",
    )
    parser.add_argument(
        "--llm",
        default="ollama/deepseek-v4.1-flash:cloud",
        help="LLM model for DSPy extraction (default: ollama/deepseek-v4.1-flash:cloud)",
    )
    parser.add_argument(
        "--ocr-profile",
        choices=list(OCR_PROFILES),
        default="standard",
        help="Scanned OCR profile: standard, or ancient-cjk for vertical ancient Chinese (default: standard)",
    )
    parser.add_argument(
        "--ocr-engine",
        choices=list(OCR_ENGINES),
        default=None,
        help="Scanned PDF OCR backend; defaults to the selected profile",
    )
    parser.add_argument(
        "--ocr-model",
        default=None,
        help="Model name for model-backed OCR engines; defaults to the selected profile",
    )
    parser.add_argument(
        "--ollama-host",
        default="http://localhost:11434",
        help="Ollama base URL for glm-ocr; use https://ollama.com with OLLAMA_API_KEY for cloud (default: http://localhost:11434)",
    )
    parser.add_argument(
        "--ocr-max-cloud-pages",
        type=int,
        default=None,
        help="Refuse cloud OCR when the selected pages exceed this count (default: unlimited)",
    )
    parser.add_argument(
        "--ocr-cache",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Cache cloud OCR page results by source digest and provider settings (default: enabled)",
    )
    parser.add_argument(
        "--ocr-punctuate",
        action="store_true",
        help="Add punctuation to cloud OCR page text with the Gujicool Chat punctuate model",
    )
    parser.add_argument(
        "--mineru-backend",
        default="pipeline",
        help="MinerU execution backend passed to the CLI (default: pipeline)",
    )
    parser.add_argument(
        "--mineru-timeout",
        type=_mineru_timeout_seconds,
        default=3600,
        help="MinerU subprocess timeout in seconds, up to 3600 (default: 3600)",
    )
    parser.add_argument(
        "--mineru-chunk-pages",
        type=_mineru_chunk_pages,
        default="auto",
        help="Split large PDFs into MinerU chunks: auto, a page count, or 0 to disable (default: auto)",
    )
    parser.add_argument(
        "--text-direction",
        "-td",
        choices=["horizontal", "auto", "vertical", "vertical-rl"],
        default=None,
        help="Reading order for scanned PDFs; defaults to the selected profile (vertical for ancient-cjk)",
    )
    parser.add_argument(
        "--vertical-lang",
        choices=["ch", "japan"],
        default="ch",
        help="Language for vertical text OCR: ch or japan (default: ch)",
    )
    parser.add_argument(
        "--lang",
        "-l",
        default="auto",
        help="OCR language (default: auto-detect)",
    )
    parser.add_argument(
        "--page-range",
        "--citation-pages",
        "-p",
        default="1-6",
        help='Citation search pages, 1-based physical PDF positions; -3 means last 3 (default: "1-6")',
    )
    parser.add_argument(
        "--type",
        "-t",
        choices=["book", "thesis", "journal", "bookchapter"],
        help="Override automatic document type detection",
    )
    parser.add_argument(
        "--no-layout",
        action="store_true",
        help="Disable layout analysis (column/footnote detection)",
    )
    parser.add_argument(
        "--is-primary",
        action="store_true",
        help="Mark source as primary (line-level granularity). Default: secondary (paragraph-level)",
    )
    parser.add_argument(
        "--no-pageindex",
        action="store_true",
        help="Disable PageIndex LLM-driven tree building for section hierarchy",
    )
    parser.add_argument(
        "--output-mode",
        choices=list(OUTPUT_MODES),
        default="full",
        help="Artifacts to persist: full (default), csl_evidence (CSL plus blocks/layout), "
        "csl_only (CSL and run summary only)",
    )
    parser.add_argument(
        "--pages",
        default=None,
        help="Process only these pages (e.g. '1-6') and anchor the record identity to the "
        "source file instead of the page Merkle tree",
    )
    parser.add_argument(
        "--force-ocr",
        action="store_true",
        help="Force scanned PDF pipeline (OCR) regardless of PDF type detection",
    )
    parser.add_argument(
        "--force-digital",
        action="store_true",
        help="Force digital PDF pipeline regardless of PDF type detection",
    )
    parser.add_argument(
        "--pageindex-model",
        default="ollama/deepseek-v4.1-flash:cloud",
        help="LLM model for PageIndex tree building (default: ollama/deepseek-v4.1-flash:cloud)",
    )
    parser.add_argument(
        "--verify-citations",
        action="store_true",
        help="Verify citation metadata against source evidence (default: disabled)",
    )
    parser.add_argument(
        "--citation-verifier-model",
        type=_provider_qualified_model,
        help="Provider-qualified strong model for citation conflicts, e.g. openai/gpt-5",
    )
    parser.add_argument(
        "--no-crossref",
        dest="crossref_enabled",
        action="store_false",
        default=True,
        help="Disable Crossref DOI lookup during citation verification",
    )
    parser.add_argument(
        "--offline-verification",
        action="store_true",
        help="Block registry and verifier-model requests during citation verification",
    )
    parser.add_argument(
        "--repair-proposal",
        help="JSON evidence-backed repair proposal; corrections are applied through normal re-finalization",
    )
    parser.add_argument("--online-enrich", action=argparse.BooleanOptionalAction, default=False,
                        help="Enrich PDF metadata from registries (development opt-in; release benchmark pending)")
    parser.add_argument("--zone-ranking", action=argparse.BooleanOptionalAction, default=True,
                        help="Order prompt blocks by zone before extraction (disable to A/B the ranking)")
    parser.add_argument("--modern-pdf-routing", action="store_true",
                        help="Use experimental, evidence-first PDF category routing")
    parser.add_argument("--compare-pdf-titles", action="store_true",
                        help="Try the experimental evidence-backed PDF title comparison")
    parser.add_argument("--evidence-window", choices=("locator", "range", "hybrid"), default="hybrid",
                        help="hybrid: use Python for clear cases and the LLM locator otherwise; locator: always use the LLM; range: extract every block in --citation-pages")
    parser.add_argument("--review-threshold", type=float, default=0.80,
                        help="Queue a field for review when its confidence falls below this value")
    parser.add_argument(
        "--registry-fill",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Fill empty fields from OpenLibrary/Crossref when the front matter prints an ISBN or DOI "
        "(off by default; never overwrites printed values)",
    )
    parser.add_argument("--online-enrich-providers", default="crossref,openalex,openlibrary,datacite",
                        help="Comma-separated enabled metadata registries")
    parser.add_argument("--online-enrich-min-score", type=float, default=0.90)
    parser.add_argument("--online-enrich-timeout", type=float, default=20.0,
                        help="Whole enrichment request budget in seconds")
    parser.add_argument("--online-enrich-cache-ttl", type=float, default=604800.0,
                        help="Positive registry cache lifetime in seconds")
    parser.add_argument("--online-enrich-ai-fallback", action="store_true",
                        help="Opt into identifier discovery with mandatory native online search")
    parser.add_argument("--online-enrich-ai-provider", choices=("claude", "gemini", "openai"))
    parser.add_argument("--online-enrich-ai-model", help="Supported native search model; provider default if omitted")
    parser.add_argument("--online-enrich-ai-domains", default="doi.org,crossref.org,openlibrary.org,datacite.org",
                        help="Comma-separated accepted AI discovery source domains")
    parser.add_argument("--enrich-proposal", help="Registry-backed proposal; freshly validated after source repair")
    parser.add_argument("--no-openlibrary", dest="openlibrary_enabled", action="store_false", default=True)
    parser.add_argument("--citation-style", default="chicago-author-date", help="Bundled CSL rendering style")
    parser.add_argument(
        "--media",
        dest="media_enabled",
        action="store_true",
        help="Enable local audio/video ingestion; off by default",
    )
    parser.add_argument(
        "--media-asr-backend",
        choices=["whisperx", "wenbi"],
        default="whisperx",
        help="Media transcription adapter (default: whisperx)",
    )
    parser.add_argument(
        "--wenbi-asr-provider",
        choices=["funasr", "whisper", "gladia"],
        default="funasr",
        help="Explicit Wenbi ASR provider; Gladia may upload audio (default: funasr)",
    )
    parser.add_argument(
        "--wenbi-whisper-model",
        default="large-v3-turbo",
        help="Whisper model when Wenbi provider is whisper (default: large-v3-turbo)",
    )
    parser.add_argument(
        "--wenbi-speaker-labels",
        action="store_true",
        help="Ask the selected Wenbi provider for speaker labels when supported",
    )
    parser.add_argument(
        "--wenbi-python",
        help="Python interpreter from an isolated Wenbi environment",
    )
    parser.add_argument(
        "--registry-contact-email",
        type=_contact_email,
        help="Contact email for polite registry requests",
    )
    parser.add_argument(
        "--all-url-article",
        "-aua",
        action="store_true",
        help="Crawl the input URL and ingest all discovered article pages",
    )
    parser.add_argument(
        "--update-url-article",
        "-uua",
        action="store_true",
        help="Crawl and compare content hashes; skip unchanged, re-ingest updated",
    )
    parser.add_argument(
        "--crawl-depth",
        type=int,
        default=2,
        help="Max BFS crawl depth for --all-url-article (default: 2)",
    )
    parser.add_argument(
        "--crawl-max-pages",
        type=int,
        default=100,
        help="Max pages for --all-url-article (default: 100)",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        default=True,
        help="Enable verbose/debug logging (default: enabled)",
    )
    parser.add_argument(
        "--quiet",
        "-q",
        dest="verbose",
        action="store_false",
        help="Disable verbose/debug logging",
    )

    parser.add_argument(
        "--log-format",
        choices=["console", "json"],
        default="console",
        help="Log output format (default: console)",
    )

    args = parser.parse_args()
    configure_logging(args.verbose, args.log_format)

    # Determine force_pdf_kind from mutually exclusive flags
    force_pdf_kind = None
    if args.force_ocr:
        force_pdf_kind = "force_ocr"
    elif args.force_digital:
        force_pdf_kind = "force_digital"

    try:
        config = IngestionConfig(
            llm_model=args.llm,
            ocr_profile=args.ocr_profile,
            ocr_engine=args.ocr_engine,
            ocr_model=args.ocr_model,
            ollama_host=args.ollama_host,
            ocr_max_cloud_pages=args.ocr_max_cloud_pages,
            ocr_cache=args.ocr_cache,
            ocr_punctuate=args.ocr_punctuate,
            mineru_backend=args.mineru_backend,
            mineru_timeout=args.mineru_timeout,
            mineru_chunk_pages=args.mineru_chunk_pages,
            text_direction=args.text_direction,
            vertical_lang=args.vertical_lang,
            lang=args.lang,
            page_range=args.page_range,
            pages=args.pages,
            doc_type_override=args.type,
            use_layout_analysis=not args.no_layout,
            is_primary=args.is_primary,
            output_mode=args.output_mode,
            use_pageindex=not args.no_pageindex,
            pageindex_model=args.pageindex_model,
            verify_citations=args.verify_citations,
            citation_verifier_model=args.citation_verifier_model,
            crossref_enabled=args.crossref_enabled,
            openlibrary_enabled=args.openlibrary_enabled,
            offline_verification=args.offline_verification,
            registry_contact_email=args.registry_contact_email,
            force_pdf_kind=force_pdf_kind,
            repair_proposal=args.repair_proposal,
            registry_fill=args.registry_fill,
            review_threshold=args.review_threshold,
            evidence_window=args.evidence_window,
            zone_ranking=args.zone_ranking,
            compare_pdf_titles=args.compare_pdf_titles,
            modern_pdf_routing=args.modern_pdf_routing,
            online_enrich=args.online_enrich,
            online_enrich_providers=tuple(p.strip() for p in args.online_enrich_providers.split(",")),
            online_enrich_min_score=args.online_enrich_min_score,
            online_enrich_timeout=args.online_enrich_timeout,
            online_enrich_cache_ttl=args.online_enrich_cache_ttl,
            online_enrich_ai_fallback=args.online_enrich_ai_fallback,
            online_enrich_ai_provider=args.online_enrich_ai_provider,
            online_enrich_ai_model=args.online_enrich_ai_model,
            online_enrich_ai_domains=tuple(d.strip() for d in args.online_enrich_ai_domains.split(",")),
            enrich_proposal=args.enrich_proposal,
            citation_style=args.citation_style,
            media_enabled=args.media_enabled,
            media_asr_backend=args.media_asr_backend,
            wenbi_asr_provider=args.wenbi_asr_provider,
            wenbi_whisper_model=args.wenbi_whisper_model,
            wenbi_speaker_labels=args.wenbi_speaker_labels,
            wenbi_python=args.wenbi_python,
        )
    except ValueError as exc:
        parser.error(str(exc))

    orchestrator = CiteIndexIngestionOrchestrator(
        corpus_root=args.corpus_root,
        schema_version=args.schema_version,
    )

    if args.all_url_article or args.update_url_article:
        output = orchestrator.ingest_all_urls(
            root_url=args.input,
            config=config,
            update=args.update_url_article,
            max_depth=args.crawl_depth,
            max_pages=args.crawl_max_pages,
        )
    else:
        output = orchestrator.ingest(args.input, config=config)

    print(json.dumps(output, indent=2, ensure_ascii=False, sort_keys=True))
    sys.exit(1 if output.get("status") == "blocked" else 0)


if __name__ == "__main__":
    main()
