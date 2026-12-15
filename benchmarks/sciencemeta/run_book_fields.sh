#!/usr/bin/env bash
set -euo pipefail

manifest=${1:?Provide the ScienceMetaBench manifest}
output=${2:?Provide a fresh output directory}
python_bin=${PYTHON_BIN:-.venv/bin/python}
pages=1-10
model=ollama/deepseek-v4.1-flash:1017-cloud
baseline_status=0
expanded_args=(--recover)
if [[ -n ${3:-} ]]; then
  expanded_args=(--expanded "$3")
fi

"$python_bin" benchmarks/sciencemeta/census.py --manifest "$manifest" \
  --predictions "$output/baseline.jsonl" --out-dir "$output" \
  --page-range "$pages" --pages "$pages" --workers 2 --timeout 600 \
  --cli-extra="--pages=$pages" --cli-extra=--output-mode=csl_evidence \
  --cli-extra=--ocr-engine=ollama --cli-extra=--ocr-model=inkling-2-small:cloud \
  --cli-extra=--ocr-max-cloud-pages=10 --cli-extra="--llm=$model" || baseline_status=$?
"$python_bin" benchmarks/sciencemeta/book_fields.py --manifest "$manifest" \
  --baseline "$output/baseline.jsonl" --out-dir "$output/five-fields" --llm "$model" "${expanded_args[@]}"
exit "$baseline_status"
