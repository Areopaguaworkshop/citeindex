# Frozen PDF hybrid benchmark

Run from the CiteIndex checkout with `PYTHONPATH=.` and the project's Python
environment. The scripts accept `--help` for their full arguments.

1. Run `extract_frozen.py` with the source manifest, frozen blocks and an
   explicit model. It checks the PDF digest, uses saved source blocks and
   writes one extraction record per input. Put the extraction JSONL and its
   model cache in a new run directory.
2. Run `hybrid_review.py` with the extraction JSONL, source manifest,
   review model and output paths. The review prompt contains bibliographic
   blocks without the extraction's values or the reference answers. The
   full arm reviews every record. The selective arm reuses the same reviewed
   output only where the original extraction meets the trigger rules.
   Its call count and review latency are estimates from those records.
3. Run `hybrid_score.py` with frozen baseline, selective and full predictions
   and the reference file. It requires matching IDs and reports completion,
   strict and field scores, matched gains and losses, and review call counts.

The review stage writes individual repair bundles beside its proposal JSONL.
Benchmark corrections are applied to a separate prediction copy. To apply a
bundle to a persisted record, use CiteIndex ingestion with `--repair-proposal`.
A proposal with changed source bytes or a stale old field value is rejected.

## Experimental modern PDF routing

Enable `--modern-pdf-routing` on the CiteIndex CLI or on `extract_frozen.py`.
The routing code detects whole files, explicit excerpts, repository wrappers
and bundles/whole issues before scoring. Page-number restarts and multiple
article openings neutralise the length prior. Categories include books,
journal articles, chapters, theses, reports, standards, and whole issues or
gazettes; issued-body/report-number, standard-number and masthead/contents
signals have dedicated weights. The length adjustment is bounded and centred
on 50 pages. Strong positive evidence still determines the category and
ambiguous cases reach the locator model with competing hypotheses and the
detected scope. A single targeted reread is allowed, then unresolved cases are
flagged with an uncertainty reason.

The deterministic path also filters reference continuation pages, library
ownership labels and repository banners from title-page roles. When
`--compare-pdf-titles` is enabled or modern routing is active, extraction
checks the title leaf and reconstructs adjacent title lines with exact spans,
recording the competing title evidence in `_bibliographic_selection`.

`extract_frozen.py` and `hybrid_review.py` keep extraction and independent
review separate; the review prompt carries page roles, category guidance for
reports, standards and issues, and adjacent-span title/subtitle repairs.

Use `compare_pdf_routing.py --frozen ... --labels ... --out ...` to compare
deterministic routes. The labels JSON is an object keyed by source ID. Each
entry needs the original PDF's `page_count`; optional fields are expected CSL
`type`, acceptable physical `title_pages` (one-based), `pages` for an explicit
excerpt, and `language`/`length_band`/`modality` for breakdowns. The output
reports type accuracy, per-class precision/recall/F1, macro F1, a confusion
matrix, automatic coverage, abstentions, title-page recall with Wilson 95%
intervals, and breakdowns. Unresolved cases count as fallbacks, and the runner
makes no model requests.

The independent review prompt receives page roles and category-specific
guidance. Title and subtitle proposals may use ordered adjacent source spans.
The repair path verifies every quotation and saves the spans through normal
ingestion. The benchmark's older review outputs should be kept in a separate
run directory when comparing prompt revisions.

### Isolate the page-count rule

The deterministic routing comparison runs four arms over the same blocks.
The legacy arm uses the original judge. Evidence-only, hard 50-page and
soft-prior arms use the modern judge with identical non-length cues. The
hard arm excludes article and chapter at 50 pages or more, and book and
thesis below 50. Unreliable scope disables both length adjustments. The
length arms are benchmark controls, and the runtime default remains soft.

Pass `--conflict-model` to add a fifth arm with real model calls on
uncertain cases. Keep this option unset for local-only data. The resulting
report counts locator requests, abstentions and reference title pages
included anywhere in the selected pages.

### Check category and page dependencies

Run `pdf_routing_oracles.py` with frozen extraction predictions, inspected
routing labels, and citation references. It runs the deterministic locator
with and without the reference category and measures title-page selection.
It also supplies the reference page to the existing title-leaf candidate
builder. This diagnostic deliberately substitutes every proposed title to
expose candidates that could damage an already correct record. It leaves
other citation fields fixed and does not enable automatic replacement.
