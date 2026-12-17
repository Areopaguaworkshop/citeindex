# CiteIndex

[![PyPI](https://img.shields.io/pypi/v/citeindex)](https://pypi.org/project/citeindex/)
[![PyPI Downloads](https://static.pepy.tech/personalized-badge/citeindex?period=total&units=INTERNATIONAL_SYSTEM&left_color=BLACK&right_color=RED&left_text=downloads)](https://pepy.tech/projects/citeindex)

CiteIndex turns PDFs, web pages, Office documents, DjVu files, and media into
CSL-JSON citations and a searchable library of source material. It records
where a quotation came from, such as a PDF page, a web section, or a media
timestamp, so researchers and agent tools can check a citation against its
source.

## Requirements

- Python 3.12 or newer.
- Access to a configured model for model-assisted extraction. The CLI defaults
  to Ollama with `deepseek-v4.1-flash:cloud`.
- An OCR backend for scanned PDFs. Digital PDFs with usable text can skip OCR.

## Installation

```bash
python -m pip install citeindex
```

Install the extras for the inputs you use.

| Use case | Extra |
| --- | --- |
| Scanned PDF with the MinerU pipeline | `citeindex[ocr-mineru]` |
| Enhanced PDF layout analysis | `citeindex[layout]` |
| Agent access over MCP | `citeindex[mcp]` |
| Media probing and download | `citeindex[media]` |
| Local transcription with WhisperX | `citeindex[media-asr]` |
| JavaScript-rendered web pages | `citeindex[web-browser]` |

## Configuration

Use `--llm` with a provider-qualified model ID to select the metadata model.
For a provider that needs credentials, use [`.env.example`](.env.example) as
the template for a local `.env`. Configure the OCR provider separately with
`--ocr-engine` and, where applicable, `--ocr-model`.

## Quick start

Replace `paper.pdf` with an existing PDF. The command asks CiteIndex to retain
citation evidence alongside the record. Use a fresh output directory for this
example. Re-ingesting an existing full record in a smaller output mode can
remove its full-output artifacts.

```bash
citeindex paper.pdf --output-mode csl_evidence
```

In `corpus/`, open the new record folder and inspect `csl.json` for the
citation, `csl-export.json` for a CSL processor, and
`quotation_locators.json` for available source spans. The default `full`
output mode also writes a human-readable Markdown entry under `library/`.

To run source-evidence checks during ingestion:

```bash
citeindex paper.pdf --verify-citations --offline-verification
```

`--offline-verification` blocks registry and verifier-model requests during
citation verification. Extraction and OCR use their own provider settings.

## What it does

- **PDFs and scans.** Locate bibliographic pages, extract metadata and retain
  exact evidence spans. PDF locators distinguish physical pages from printed
  page labels when both are available.
- **Web articles.** Read bibliographic metadata from HTML and retain a fetched
  snapshot when available. Browser-backed extraction supports pages that
  require JavaScript.
- **Media and other documents.** Ingest Office and DjVu files, or pass
  `--media` for audio and video. Available transcript evidence can carry
  timestamps.
- **Verification and repair.** Review the original source using the
  [citation-verification workflow](.agents/skills/citation-verification/SKILL.md).
  Apply quotation-backed corrections with `--repair-proposal` so CiteIndex
  regenerates dependent hashes, locators and output files.
- **Provenance.** Full records include source provenance, a Merkle manifest
  and public record locators. Keep the original source or snapshot to check
  quotation evidence later.

## What's new in 0.18.1

- Matching citation slugs no longer merge unrelated source histories.
- Public record IDs resolve against current aliases, preventing unrelated
  historical records from redirecting to one another.
- Roman-numeral evidence is used only for year-precision dates.

See the [changelog](CHANGELOG.md) for earlier changes.

## Experimental modern PDF routing

In a source checkout, pass `--modern-pdf-routing` to classify PDFs and select
bibliography pages before extracting citation fields. The flag is off by default
and is unavailable in the 0.18.1 package.

In a live comparison on 20 synthetic PDFs across five languages and four
categories, it produced 19/20 complete citations and 20/20 exact titles. The
baseline produced 13/20 complete citations and 19/20 exact titles. The set used
selectable text and designed layouts, so it does not measure naturally varied
published PDFs or scanned-page OCR.

## MCP

Run the local server over stdio after installing the MCP extra.

```bash
python -m pip install 'citeindex[mcp]'
citeindex-mcp --corpus-root corpus
```

Read an existing record with `library_get` or check its citation and quotations
with `citation_verify`. To enable `ingest_source`, launch with `--allow-write`.
For local files, set `--input-root` to the directory the server may read. Poll
`ingestion_status` with the job ID while ingestion is running.

## Python API

```python
from citeindex import ingest

result = ingest("paper.pdf")
print(result["status"])
```

## Documentation

- [Pipeline design](docs/design.md) explains ingestion, storage, and evidence.
- [MCP server and client setup](docs/2026-11-17-citeindex-mcp-plan.html) covers
  registration and tool calls.
- [Citation verification](.agents/skills/citation-verification/SKILL.md)
  explains how to check fields and submit a repair.
- Run `citeindex --help` or `citeindex-mcp --help` for the options available
  in your installation.

## Testing

From a repository checkout:

```bash
python -m pip install -e '.[dev]'
python -m pytest
```

## Changelog

See the [changelog](CHANGELOG.md) for released features and fixes.

## License

MIT, as declared in [`pyproject.toml`](pyproject.toml).
