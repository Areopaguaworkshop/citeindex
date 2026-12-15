"""Compare rule scores with a learned ranker using saved locator page labels."""

import argparse
import hashlib
import json
import re
from pathlib import Path

import numpy as np

from citeindex.ingestion.pipelines.frontmatter import rank_bibliographic_roles

ROLE_LABELS = {"title_page": re.compile(r"\btitle\b", re.I),
               "imprint": re.compile(r"copyright|imprint|colophon", re.I)}


def fit_logistic(features, labels):
    """Fit a small regularized logistic model on standardized page features."""
    center = features.mean(axis=0)
    scale = features.std(axis=0)
    scale[scale == 0] = 1
    x = (features - center) / scale
    weights = np.zeros(x.shape[1])
    intercept = 0.0
    for _ in range(500):
        error = 1 / (1 + np.exp(-np.clip(x @ weights + intercept, -35, 35))) - labels
        weights -= 0.1 * (x.T @ error / len(x) + 0.01 * weights)
        intercept -= 0.1 * error.mean()
    return center, scale, weights, intercept


def cases(rows, role, page_counts):
    pattern = ROLE_LABELS[role]
    for row in rows:
        selected = (row.get("csl") or {}).get("_bibliographic_selection", {}).get("selected_pages", [])
        gold = {p["page"] for p in selected if pattern.search(p.get("role", ""))}
        blocks = row.get("source_blocks") or []
        pages = sorted({b["physical_page_index"] + 1 for b in blocks
                        if isinstance(b.get("physical_page_index"), int)})
        if not gold or not pages:
            continue
        total_pages = page_counts[row["id"]]
        ranking = rank_bibliographic_roles(blocks, total_pages)[role]
        rules = {item["page"]: item for item in ranking}
        digest = row.get("source_sha256") or row["id"]
        split = "held_out" if hashlib.sha256(digest.encode()).digest()[0] < 77 else "train"
        yield {
            "id": row["id"], "split": split, "gold_pages": sorted(gold),
            "pages": [{"page": page, "score": rules.get(page, {}).get("score", 0),
                       "features": {**rules.get(page, {}).get("features", {}),
                                    "page": page, "relative_position": page / total_pages}}
                      for page in pages],
        }


def compare(documents, k):
    training = [doc for doc in documents if doc["split"] == "train"]
    held_out = [doc for doc in documents if doc["split"] == "held_out"]
    if not training or not held_out:
        raise ValueError("Both training and held-out documents are needed")
    keys = sorted({key for doc in training for row in doc["pages"] for key in row["features"]})

    def matrix(documents):
        return np.array([[row["features"].get(key, 0) for key in keys]
                         for doc in documents for row in doc["pages"]])

    labels = np.array([row["page"] in doc["gold_pages"] for doc in training for row in doc["pages"]])
    if len(np.unique(labels)) != 2:
        raise ValueError("Training requires both positive and negative page examples")
    center, scale, weights, intercept = fit_logistic(matrix(training), labels)
    metrics = {name: {"top_1": 0, f"top_{k}": 0} for name in ("rules", "rules_all_pages", "learned")}
    for doc in held_out:
        scores = (matrix([doc]) - center) / scale @ weights + intercept
        rules = sorted(doc["pages"], key=lambda row: (-row["score"], row["page"]))
        orders = {
            "rules": [row["page"] for row in rules if row["score"] > 0],
            "rules_all_pages": [row["page"] for row in rules],
            "learned": [row["page"] for row, _ in sorted(
                zip(doc["pages"], scores, strict=True), key=lambda item: (-item[1], item[0]["page"]))],
        }
        for name, pages in orders.items():
            metrics[name]["top_1"] += bool(set(pages[:1]).intersection(doc["gold_pages"]))
            metrics[name][f"top_{k}"] += bool(set(pages[:k]).intersection(doc["gold_pages"]))
        doc["rankings"] = orders
    return {"train_documents": len(training), "held_out_documents": len(held_out),
            "metrics": metrics, "model": {"feature_names": keys, "center": center.tolist(),
                                          "scale": scale.tolist(), "weights": weights.tolist(),
                                          "intercept": intercept}, "documents": documents}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("predictions", type=Path)
    parser.add_argument("page_counts", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with args.predictions.open() as stream:
        rows = [json.loads(line) for line in stream if line.strip()]
    page_counts = {row["id"]: row["page_count"]
                   for row in json.loads(args.page_counts.read_text())["records"]}
    inputs = {}
    for path in (args.predictions, args.page_counts):
        with path.open("rb") as stream:
            inputs[str(path)] = hashlib.file_digest(stream, "sha256").hexdigest()
    result = {"method": "Document holdout by source digest. Targets are prior locator annotations, not independent gold.",
              "inputs": inputs,
              "roles": {role: compare(list(cases(rows, role, page_counts)), k)
                        for role, k in (("title_page", 3), ("imprint", 5))}}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    for role, report in result["roles"].items():
        print(role, report["train_documents"], report["held_out_documents"], report["metrics"])


if __name__ == "__main__":
    main()
