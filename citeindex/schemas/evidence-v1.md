# Portable source evidence

Full CiteIndex records can contain `evidence-v1.json` alongside the citation.
Use the CSL export for bibliographic data and the sidecar for source tracing.
Keep the source file or HTML snapshot with the same SHA-256 digest. Pin the
evidence root in an independently trusted run receipt.

The header identifies the source bytes, source type, optional page scope,
physical page count, and pages with text. PDF page indices are zero based.
Printed labels are separate. Each entry contains its text, location, source
block spans, and Merkle proof. Offsets count Unicode code points within a
source block. An occurrence ID binds a source digest to its locator. A repeated
passage may have multiple IDs.

Regions enclose source blocks. They use integer millionths of page width and
height, ordered left, top, right, bottom. Digital PDF regions use the unrotated
crop frame. OCR regions with a known rendered frame use the rendered page.
A page-only entry can still open its original page. It does not identify a
precise rectangle. The sidecar only describes pages with extracted text.
Proofs describe extracted evidence and cannot establish OCR accuracy.

## Verify a passage

Serialize arrays and objects as compact UTF-8 JSON with lexicographically sorted
object keys, unescaped Unicode and no floats. Hash each canonical value with
SHA-256 and encode the digest as lowercase hexadecimal. The leaf is the hash of
`["leaf", payload]`. At each proof step, hash `["node", left, right]` in the
indicated order. Promote unpaired nodes unchanged. Use the hash of
`["empty"]` for an empty tree. The final root is the hash of
`["evidence-v1", header, tree_root]`. Verify it against the pinned root and
hash the source bytes independently before rendering.

The portable evidence root is separate from the existing record and document
hashes. Re-ingest a saved source and use a repair proposal to revise a
citation. Unchanged source extraction preserves the portable evidence root.
