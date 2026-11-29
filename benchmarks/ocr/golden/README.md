# Ancient-Chinese OCR golden test

This fixture checks two things on one synthetic vertical CJK page:

1. The OCR text is correct.
2. The columns are read **right-to-left**, with characters **top-to-bottom**.

The PDF has no text layer. A scanned backend must actually OCR the image.

## Before running

- Install the provider extras: `citeindex[ocr-google]` for Google, `citeindex[ocr-mineru]` for MinerU, or `citeindex[ocr-paddle]` for local PaddleOCR and GLM-OCR layout.
- Export provider credentials in the shell. The runner reads environment variables only.
- Live calls upload the page image and may cost money. The runner disables the OCR cache by default for a clean measurement; add `--use-cache` to allow a cache hit.

## Real sample: Zhuangzi pages 50-51

`zhuangzi_50_51.json` points at a two-page vertical scan from the user-provided
`Zhuangzi-sample.pdf`. The extracted PDF is intentionally gitignored until its
redistribution rights are confirmed. To run it locally:

```bash
python - <<'PY'
import fitz
src = fitz.open("Zhuangzi-sample.pdf")
out = fitz.open()
out.insert_pdf(src, from_page=49, to_page=50)
out.save("benchmarks/ocr/golden/zhuangzi_50_51.pdf")
PY
python benchmarks/ocr/golden/run.py \
  --manifest benchmarks/ocr/golden/zhuangzi_50_51.json \
  --provider kandian
```

The fixture uses required passages rather than exact full-page text because
page 50 contains dense interlinear commentary. It checks that the main passage
on page 50, the 孔子/接輿 passage, and the closing 山木 passage all appear in
right-to-left order.

## Credentials

Copy `.env.example` to `.env` and fill the provider values. `.env` is
gitignored. `citeindex` loads it at import time.

```bash
cp .env.example .env
# edit .env locally
```

The runner also accepts variables exported in the shell.

## Fixture

- `ancient_vertical.pdf` — image-only page.
- `ancient_vertical.json` — expected columns and full text.
- `make_fixture.py` — regenerates the PDF with PyMuPDF's built-in `china-t` font.

Expected order:

```
學而時習之
不亦說乎
有朋自遠方來
人不知而不慍
```

## Run one provider

```bash
# Local PaddleOCR (ancient-cjk default); no credentials
pip install 'citeindex[ocr-paddle]'
python benchmarks/ocr/golden/run.py --provider paddleocr

# Kandian
export KANDIAN_TOKEN=...
export KANDIAN_EMAIL=...
python benchmarks/ocr/golden/run.py --provider kandian

# Gujicool
export GUJICOOL_ACCESS_TOKEN=...
python benchmarks/ocr/golden/run.py --provider gujicool

# Google Document AI
export GOOGLE_CLOUD_PROJECT=...
export GOOGLE_CLOUD_LOCATION=us
export GOOGLE_DOCUMENTAI_PROCESSOR_ID=...
python benchmarks/ocr/golden/run.py --provider google-docai

# Azure Document Intelligence
export AZURE_DOCINT_ENDPOINT=...
export AZURE_DOCINT_KEY=...
python benchmarks/ocr/golden/run.py --provider azure-docint

# OpenAI
export OPENAI_API_KEY=...
python benchmarks/ocr/golden/run.py --provider openai --ocr-model gpt-4.1-mini

# Ollama Cloud
export OLLAMA_API_KEY=...
python benchmarks/ocr/golden/run.py --provider ollama \
  --ocr-model deepseek-v4.1-flash:1017 --ollama-host https://ollama.com
```

The runner prints JSON and exits non-zero if the golden PDF is missing or a provider fails. Add `--out reports/kandian.md` to write a Markdown report and a JSON sibling.

## Offline scorer check

```bash
python benchmarks/ocr/golden/run.py --paragraphs-json benchmarks/ocr/golden/expected.json
```

`expected.json` can be a string array or an object with a `paragraphs` array. This does not call a provider.

## Score

- `cer`: character error rate after Unicode NFC normalization and whitespace removal.
- `order_ok`: every expected column appears in right-to-left order.
- `columns_found`: per-column match flags.
- `missing_columns`: columns not found in order.

The fixture is synthetic and small. Add real, public-domain ancient pages before making a release decision.
