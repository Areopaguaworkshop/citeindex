"""Field-specific DSPy candidate generators for the ScienceMetaBench book pilot."""

from typing import Literal

import dspy
from pydantic import BaseModel, Field


class SourceSpan(BaseModel):
    block_id: str
    quote: str = Field(min_length=1, description="Exact substring of the identified block")


class CitedCandidate(BaseModel):
    evidence: list[SourceSpan] = Field(min_length=1)


class TitleCandidate(CitedCandidate):
    title: str
    subtitle: str | None
    volume_designation: str | None


class Contributor(CitedCandidate):
    printed_name: str
    role: Literal["author", "editor", "translator", "other", "unclear"]


class Organization(CitedCandidate):
    name: str
    role: Literal["publisher", "imprint", "distributor", "printer", "rights_holder", "unclear"]


class DatedEvent(CitedCandidate):
    year: int
    month: int | None = Field(ge=1, le=12)
    day: int | None = Field(ge=1, le=31)
    event: Literal["publication", "edition", "printing", "copyright", "renewal", "other", "unclear"]
    edition_as_printed: str | None


class BookIdentifier(CitedCandidate):
    isbn_as_printed: str
    format_as_printed: str | None


class ExtractBookTitle(dspy.Signature):
    """Read the host title across adjacent title-page lines. Keep the subtitle and
    volume designation distinct. Exclude series headings, editorial labels and
    catalog boilerplate. Cite each component. Return [] when unsupported.
    """

    source_blocks: list[dict] = dspy.InputField(desc="Ordered blocks with IDs, pages, zones and text")
    candidates: list[TitleCandidate] = dspy.OutputField()


class ExtractBookAuthors(dspy.Signature):
    """Read the work's ordered responsibility statement. Separate each printed
    person or organization and cite its role cue. Preserve literal CJK spelling.
    Omit unnamed people implied by et al. or 等. Return [] when unsupported.
    """

    source_blocks: list[dict] = dspy.InputField(desc="Title, credit and catalog blocks with IDs")
    contributors: list[Contributor] = dspy.OutputField()


class ExtractBookPublisher(dspy.Signature):
    """Identify organizations for this edition. Classify each using the wording
    around its name, including regional distribution and licensing clauses.
    Capture the complete name and all co-publishers. Return [] when unsupported.
    """

    source_blocks: list[dict] = dspy.InputField(desc="Ordered title and imprint blocks with IDs")
    organizations: list[Organization] = dspy.OutputField()


class ExtractBookIssued(dspy.Signature):
    """Identify dated events and which edition they describe. Preserve only the
    printed precision. Classify library stamps and dates about other works as
    other. Attach the phrase establishing each event. Return [] when unsupported.
    """

    source_blocks: list[dict] = dspy.InputField(desc="Dated imprint and edition blocks with IDs")
    events: list[DatedEvent] = dspy.OutputField()


class ExtractBookISBN(dspy.Signature):
    """Read each ISBN of this work separately. Preserve leading zeros, X and
    the printed format label. Cite the exact digits and supporting label, using
    separate spans when necessary. Exclude cited works. Return [] when unsupported.
    """

    source_blocks: list[dict] = dspy.InputField(desc="ISBN and adjacent format/edition blocks with IDs")
    identifiers: list[BookIdentifier] = dspy.OutputField()
