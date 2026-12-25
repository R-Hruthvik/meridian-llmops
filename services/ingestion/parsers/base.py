"""Shared parser output contract."""

import re
from dataclasses import dataclass, field

from packages.core.models import DocumentFormat

_EMPTY_ANCHOR_RE = re.compile(r"\[\]\(\s*#[^)]*\)")
# Sphinx/MkDocs permalink anchors like [¶](https://...#anchor) or [#](#anchor).
_PERMALINK_ANCHOR_RE = re.compile(
    r"\s*\[(?:¶|#|permalink|headerlink)\]\([^)]*\)\s*",
    re.IGNORECASE,
)
# Redundant markdown escapes in extracted heading text (e.g. "5\." -> "5.").
_ESCAPED_PUNCT_RE = re.compile(r"\\([.()\[\]{}!#*+\-])")


def clean_heading_text(text: str) -> str:
    """Strip permalink anchors/escapes from extracted heading metadata."""
    cleaned = _EMPTY_ANCHOR_RE.sub("", text)
    cleaned = _PERMALINK_ANCHOR_RE.sub(" ", cleaned)
    cleaned = _ESCAPED_PUNCT_RE.sub(r"\1", cleaned)
    return " ".join(cleaned.split())


@dataclass(frozen=True)
class Block:
    """A structural unit of a parsed document.

    ``kind`` is one of ``heading | paragraph | list | table | code``.
    ``page`` is 1-based for paginated formats and None otherwise.
    """

    kind: str
    text: str
    level: int | None = None
    page: int | None = None


@dataclass(frozen=True)
class ParsedPage:
    """One extracted page of a paginated document."""

    number: int
    text: str


@dataclass(frozen=True)
class ParsedDocument:
    """Format-independent parse result consumed by the chunker."""

    title: str
    format: DocumentFormat
    blocks: list[Block] = field(default_factory=list)
    pages: list[ParsedPage] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        """Flattened text view (legacy callers and the graph extractor).

        Headings are re-emitted as Markdown headings so the flattened text keeps
        its structure for downstream structural chunking.
        """
        parts: list[str] = []
        for block in self.blocks:
            if not block.text.strip():
                continue
            if block.kind == "heading":
                level = block.level if isinstance(block.level, int) and 1 <= block.level <= 6 else 1
                parts.append(f"{'#' * level} {block.text.strip()}")
            else:
                parts.append(block.text)
        return "\n\n".join(parts)


# Parser/normalizer provenance versions tracked in the index manifest.
PARSER_VERSION = "v1"
NORMALIZER_VERSION = "v1"
