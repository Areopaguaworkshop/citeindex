# CiteIndex on ExtractBench v1.2

The baseline reads source pages with CiteIndex, falls back to Tesseract OCR on
sparse pages, and sends the page text and task schema to Ollama. It accepts
evidence boxes only where a quote has a unique match on the cited page. This
first configuration sends the whole document in one request. It can miss dense
tables, visual content and evidence that spans several lines.

Install the official harness at commit
`86887befc9dc53f57214b845c95f8e1c18afd724` with `uv sync --locked`. Use a
separate CiteIndex virtual environment with its normal PDF dependencies and
install English Tesseract data. The runner finds the CiteIndex interpreter at
`.venv/bin/python` in the repository. Set `CITEINDEX_PYTHON` to override it.

Run these commands from the ExtractBench checkout. Set `CITEINDEX_ROOT` to the
absolute path to the CiteIndex checkout. The default model is the configured
Ollama cloud model `deepseek-v4.1-flash:1017-cloud`. Set
`CITEINDEX_BENCH_MODEL` to choose a different model.

```bash
.venv/bin/extract-bench download --test
.venv/bin/python "$CITEINDEX_ROOT/benchmarks/extractbench/runner.py" \
  run citeindex --test --output_dir=output-pilot --max_concurrent=3 --open_report=False

.venv/bin/extract-bench download --revision v1.2
.venv/bin/python "$CITEINDEX_ROOT/benchmarks/extractbench/runner.py" \
  run citeindex --input_dir=data --output_dir=output-v12 --max_concurrent=12 --open_report=False
```

The smoke split resolves to `1107fe033a94e93cbc47bb44ded14f02e9c61c62`.
The full v1.2 manifest resolves to `1a4a8f34cfd9f352d76682be32836e1769163300`
and contains 370 cases. Check that manifest before reporting scores. Use a fresh
output directory for a configuration change. Ollama responses expose token
counts but this runner has no verified dollar price for the cloud model.
Treat the cost as unavailable in a leaderboard comparison.
