"""Run offline PDF identifier diagnostics and produce a report draft for HTML rendering."""
import json
import sys
from pathlib import Path

import pymupdf

from citeindex.ingestion.pipelines.doc_type_judge import judge_document_type
from citeindex.ingestion.pipelines.dspy_extract import _python_locator_pages, build_source_blocks
from citeindex.ingestion.pipelines.frontmatter import rank_bibliographic_roles, scan_pages
from citeindex.ingestion.pipelines.identifiers import analyze, page_zone, weighted_type, zone_bonus


def inspect(row):
    with pymupdf.open(row["source_path"]) as doc:
        paragraphs = [[b[4] for b in page.get_text("blocks") if b[6] == 0] for page in doc]
    blocks = build_source_blocks(paragraphs)
    count = len(paragraphs)
    pages = [{"page": i, "text": "\n".join(s.strip() for s in group if s.strip())}
             for i, group in enumerate(paragraphs, 1)]
    old = scan_pages(pages)
    ranks = rank_bibliographic_roles(blocks, count)
    verdict = judge_document_type(blocks, page_count=count)
    selected, reason = _python_locator_pages(ranks, verdict)
    details = {}
    for page in pages:
        info = analyze(page["text"])
        if any(info.values()):
            details[page["page"]] = dict(
                info, zone=page_zone(page["page"], count),
                zone_bonus=zone_bonus(page["page"], count))
    return dict(id=row["id"], title=row["csl"]["title"], pages=count,
                previous_imprint=[p for p in old if p["score"] > 0][:5],
                ranks={k: v[:5] for k, v in ranks.items()}, verdict=verdict,
                type_scores=weighted_type(blocks, count)[0], selected=selected,
                fallback=reason, details=details)


def report(rows):
    yield """---
template: doc
theme: paper
lang: en
title: PDF identifier scoring audit
---
The ScienceMetaBench PDFs were read locally using native text blocks. The original marker scan and the new page scores use different scales. Compare page order. The routing simulation uses all pages and text only. Live layout and model decisions can differ.

## Reading the scores
Each identifier category contributes once per page. ISBN and ISSN require valid checksums. DOI checks cover syntax. Citation context can exclude a page. Ownership comes first: excluded reference pages and cited identifiers never receive a position bonus. Preferred zones add +15 on pages 1-10 and +12 on the last five pages; the maximum applies once when zones overlap. Type scores add +15 for ISBN, DOI, ISSN, CIP, degree or report evidence in a preferred zone and +8 for supporting cues, capped at +20 per type. Finding two or more host categories together on one preferred-zone page adds +10 once for imprint/article-header pages and once per type. The type classifier uses distinct evidence across pages. A weighted winner needs 40 points and a 15-point lead for the high confidence route. Opening labels and explicit overrides take precedence. Existing layout and language cues help when identifiers are absent. Scores are heuristic and the pilot is a development sample.
"""
    for row in rows:
        yield "## " + row["title"]
        yield f'{row["pages"]} pages. Type estimate **{row["verdict"]["type"]}**. ' + (
            "Model review requested: " + row["fallback"].replace("_", " ") + "."
            if row["fallback"] else "Python selected " + str(row["selected"]) + ".")
        yield "Type points — " + ", ".join(f"{key} {value}" for key, value in row["type_scores"].items())
        yield "Original imprint ranking — " + (", ".join(f'p. {r["page"]} ({r["score"]:g})' for r in row["previous_imprint"]) or "none")
        yield ""
        yield "| Role | Page | Points | Evidence |\n|---|---|---|---|"
        for role, records in row["ranks"].items():
            for record in records[:3]:
                features = ", ".join(f'{k.replace("_", " ")} {v:g}' for k, v in record["features"].items())
                yield f'| {role.replace("_", " ")} | {record["page"]} | {record["score"]:g} | {features} |'
        yield ""
        for page, info in row["details"].items():
            parts = []
            for category in ("signals", "cited", "invalid"):
                for key, value in info[category].items():
                    if key in {"ISBN", "ISSN", "DOI", "LCCN", "OCLC", "PMID", "PMCID", "arXiv"}:
                        parts.append(f"{category} {key} {value}")
            if parts:
                yield (f'- Page {page} ({info.get("zone", "body")} zone, '
                       f'+{info.get("zone_bonus", 0)}) — ' + ", ".join(parts))


if __name__ == "__main__":
    root, output = map(Path, sys.argv[1:])
    rows = []
    with (output / "diagnostics.jsonl").open("x") as log:
        for line in root.read_text().splitlines():
            result = inspect(json.loads(line))
            rows.append(result)
            print(json.dumps(result, ensure_ascii=False), file=log, flush=True)
            print(result["id"][:5], result["verdict"]["type"], result["type_scores"],
                  [(r["page"], r["score"]) for r in result["ranks"]["imprint"]], result["fallback"], flush=True)
    (output / "report.md").write_text("\n".join(report(rows)))
