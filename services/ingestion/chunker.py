"""Token-aware chunking with a dependency-free approximate tokenizer.

Approximate by design: `count_tokens` counts word and punctuation tokens with a
regex. It does not guarantee a chunk fits any particular model tokenizer.
Swap the function for a real tokenizer later without touching the algorithm.
"""

import hashlib
import re
from dataclasses import dataclass

from packages.core.models import Chunk, Document, DocumentFormat
from services.ingestion.parsers.base import (  # noqa: F401
    NORMALIZER_VERSION,
    PARSER_VERSION,
    ParsedDocument,
    clean_heading_text,
)

# Per-format chunking parameters (target_tokens, max_tokens, overlap_tokens)
CHUNKER_VERSION = "token-aware-v2"
FORMAT_CHUNK_PARAMS: dict[str, tuple[int, int, int]] = {
    "md": (350, 450, 50),
    "txt": (300, 400, 40),
    "html": (300, 400, 40),
    "pdf": (400, 500, 50),
    "docx": (350, 450, 50),
    "csv": (400, 500, 40),
    "json": (300, 400, 40),
    "code": (300, 400, 30),
    "yaml": (300, 400, 40),
    "default": (350, 450, 50),
}
CONTEXT_HEADER_MAX_TOKENS = 50

_TOKEN_RE = re.compile(r"\w+|[^\w\s]")
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")


def count_tokens(text: str) -> int:
    """Approximate token count: words plus standalone punctuation."""
    return len(_TOKEN_RE.findall(text))


def embedded_text(chunk: Chunk) -> str:
    """Text handed to the embedder and BM25: contextual header plus chunk text."""
    header = " > ".join(
        part for part in (chunk.metadata.get("title"), chunk.section_heading) if part
    )
    header_tokens = list(_TOKEN_RE.finditer(header))
    if len(header_tokens) > CONTEXT_HEADER_MAX_TOKENS:
        header = header[header_tokens[-CONTEXT_HEADER_MAX_TOKENS].start() :].lstrip()
    return f"{header}\n{chunk.text}" if header else chunk.text


@dataclass(frozen=True)
class _Unit:
    """One indivisible piece of a block: sentence-window, table row, or code line."""

    text: str
    tokens: int


def _split_units(text: str, kind: str) -> list[_Unit]:
    if kind == "table" or kind == "code":
        pieces = text.split("\n")
    else:
        pieces = _SENTENCE_RE.split(text)
    units: list[_Unit] = []
    for piece in pieces:
        if not piece.strip():
            continue
        # Preserve leading indentation for code blocks; trim table rows.
        if kind == "code":
            cleaned = piece.rstrip()
        else:
            cleaned = piece.strip()
        if cleaned.strip():
            units.append(_Unit(text=cleaned, tokens=count_tokens(cleaned)))
    return units


class TokenAwareChunker:
    """Splits parsed blocks into chunks bounded by an approximate token budget."""

    def __init__(
        self,
        target_tokens: int = 350,
        max_tokens: int = 450,
        overlap_tokens: int = 50,
        source_format: str = "default",
        format: str | None = None,
        doc_format: str | None = None,
    ):
        if format is not None:
            source_format = format
        if doc_format is not None:
            source_format = doc_format
        # Accept DocumentFormat-like values.
        source_format = getattr(source_format, "value", source_format)
        source_format = str(source_format).lower() if source_format else "default"
        params = FORMAT_CHUNK_PARAMS.get(source_format, FORMAT_CHUNK_PARAMS["default"])
        self.target_tokens = target_tokens if target_tokens != 350 else params[0]
        self.max_tokens = max_tokens if max_tokens != 450 else params[1]
        self.overlap_tokens = overlap_tokens if overlap_tokens != 50 else params[2]
        self.source_format = source_format

    def _resolve_budgets(self, source_format: str) -> tuple[int, int, int]:
        """Format-specific budgets for one document, without touching instance state.

        Explicit-config detection compares against the instance's resolved budgets,
        not the raw constructor arguments: a chunker constructed for one format
        (for example PDF) keeps that format's parameters when asked to chunk another.
        """
        if (
            source_format
            and source_format in FORMAT_CHUNK_PARAMS
            and source_format != self.source_format
        ):
            fmt_params = FORMAT_CHUNK_PARAMS[source_format]
            defaults = FORMAT_CHUNK_PARAMS["default"]
            return (
                fmt_params[0] if self.target_tokens == defaults[0] else self.target_tokens,
                fmt_params[1] if self.max_tokens == defaults[1] else self.max_tokens,
                fmt_params[2] if self.overlap_tokens == defaults[2] else self.overlap_tokens,
            )
        return self.target_tokens, self.max_tokens, self.overlap_tokens

    # ------------------------------------------------------------------ API

    def chunk(self, doc: Document) -> list[Chunk]:
        """Legacy entry point: parse the document text, then chunk it."""
        from services.ingestion.parsers import parse_text

        doc_format = getattr(doc.format, "value", doc.format)
        try:
            parsed_format = DocumentFormat(doc_format)
        except (ValueError, KeyError):
            parsed_format = DocumentFormat.MARKDOWN
        parsed = parse_text(doc.text, parsed_format, title=doc.title)
        return self.chunk_document(
            parsed,
            doc_id=doc.id,
            source=doc.source,
            source_format=str(doc.format.value if hasattr(doc.format, "value") else doc.format),
            title=doc.title,
        )

    def chunk_document(
        self,
        parsed: ParsedDocument,
        doc_id: str,
        source: str = "",
        source_format: str = "",
        title: str | None = None,
        tenant_id: str = "default",
        format: str | None = None,
    ) -> list[Chunk]:
        if format is not None:
            source_format = format
        source_format = getattr(source_format, "value", source_format)
        source_format = str(source_format).lower() if source_format not in (None, "") else ""
        if source_format and source_format not in FORMAT_CHUNK_PARAMS:
            source_format = "default" if not source_format else source_format
        resolved_title = title or parsed.title
        # Per-document budgets: resolved locally so one document's format can
        # never mutate the chunker and leak into a later or concurrent document.
        target_tokens, max_tokens, overlap_tokens = self._resolve_budgets(source_format)
        heading_chain: list[tuple[int, str]] = []
        pending: list[tuple[str, str, int | None]] = []  # (text, kind, page)
        pending_tokens = 0
        chunks: list[Chunk] = []

        def heading_path() -> str:
            return " > ".join(text for _, text in heading_chain)

        def flush(force: bool = False) -> None:
            nonlocal pending, pending_tokens
            if not pending:
                return
            text = "\n\n".join(item[0] for item in pending).strip()
            if not text:
                pending, pending_tokens = [], 0
                return
            pages = [page for _, _, page in pending if page is not None]
            chunks.append(
                self._build_chunk(
                    index=len(chunks),
                    doc_id=doc_id,
                    text=text,
                    heading_path=heading_path(),
                    page_start=min(pages) if pages else None,
                    page_end=max(pages) if pages else None,
                    title=resolved_title,
                    source=source,
                    source_format=source_format or self.source_format,
                    tenant_id=tenant_id,
                )
            )
            pending, pending_tokens = [], 0

        for block in parsed.blocks:
            tokens = count_tokens(block.text)
            if block.kind == "heading":
                cleaned_heading = clean_heading_text(block.text)
                if not cleaned_heading:
                    continue
                # Flush at top-level boundaries when the chunk is already substantial.
                if (
                    block.level is not None
                    and block.level <= 2
                    and pending_tokens >= 0.4 * target_tokens
                ):
                    flush()
                level = block.level if block.level is not None else 1
                heading_chain = [(lvl, text) for lvl, text in heading_chain if lvl < level]
                heading_chain.append((level, cleaned_heading))
                continue

            if tokens > max_tokens:
                flush()
                for piece in self._split_oversized(block, target_tokens, max_tokens, overlap_tokens):
                    if pending_tokens + piece[1] > target_tokens and pending_tokens > 0:
                        flush()
                        prefix = self._overlap_prefix(chunks, heading_path(), overlap_tokens)
                        if prefix[0]:
                            pending.append(prefix)
                            pending_tokens = count_tokens(prefix[0])
                    pending.append((piece[0], block.kind, block.page))
                    pending_tokens += piece[1]
                continue

            if pending_tokens + tokens > target_tokens and pending_tokens > 0:
                flush()
            pending.append((block.text, block.kind, block.page))
            pending_tokens += tokens
        flush()

        return self._enrich_chunk_relationships(self._merge_tiny(chunks, max_tokens))

    # -------------------------------------------------------------- internals

    def _overlap_prefix(
        self, chunks: list[Chunk], current_heading_path: str, overlap_tokens: int
    ) -> tuple[str, str, int | None]:
        """Sentence-aligned tail of the previous chunk, bounded by overlap_tokens.

        Text without sentence punctuation falls back to a word window so the
        overlap never balloons past the configured budget.
        """
        if (
            not chunks
            or not overlap_tokens
            or chunks[-1].metadata.get("heading_path", "") != current_heading_path
        ):
            return ("", "paragraph", None)
        sentences = _SENTENCE_RE.split(chunks[-1].text)
        taken: list[str] = []
        budget = overlap_tokens
        for sentence in reversed(sentences):
            cost = count_tokens(sentence)
            if cost > budget:
                if taken:
                    break
                taken.append(self._word_window(sentence, overlap_tokens))
                break
            taken.append(sentence)
            budget -= cost
            if budget <= 0:
                break
        return (" ".join(reversed(taken)).strip(), "paragraph", chunks[-1].metadata.get("page_end"))

    def _word_window(self, text: str, overlap_tokens: int) -> str:
        words = text.split()
        window: list[str] = []
        total = 0
        for word in reversed(words):
            cost = count_tokens(word)
            if window and total + cost > overlap_tokens:
                break
            window.append(word)
            total += cost
            if total >= overlap_tokens:
                break
        return " ".join(reversed(window))

    def _split_oversized(
        self, block, target_tokens: int, max_tokens: int, overlap_tokens: int
    ) -> list[tuple[str, int]]:
        units = _split_units(block.text, block.kind)
        pieces: list[tuple[str, int]] = []
        piece_budget = max(
            1,
            min(target_tokens, max_tokens - min(overlap_tokens, max_tokens - 1)),
        )
        # Recursive separator fallback for oversized single units: try clause
        # boundaries before degrading to a hard word split.
        separators = ["\n\n", "\n", ". ", "; ", ", ", " "]

        def _recursive_split_text(text: str, budget: int) -> list[str]:
            text = text.strip()
            if not text or count_tokens(text) <= budget:
                return [text] if text else []
            for sep in separators:
                if sep not in text:
                    continue
                parts = [p for p in text.split(sep) if p.strip()]
                if len(parts) < 2:
                    continue
                # Greedily group parts up to budget.
                groups: list[str] = []
                current: list[str] = []
                current_tokens = 0
                for part in parts:
                    cost = count_tokens(part)
                    if current and current_tokens + cost > budget:
                        groups.append(sep.join(current).strip())
                        current = [part]
                        current_tokens = cost
                    else:
                        current.append(part)
                        current_tokens += cost
                if current:
                    groups.append(sep.join(current).strip())
                if len(groups) > 1:
                    out: list[str] = []
                    for g in groups:
                        out.extend(_recursive_split_text(g, budget))
                    return out
            # Last resort: hard word split.
            words = text.split()
            result: list[str] = []
            window: list[str] = []
            window_tokens = 0
            for word in words:
                cost = count_tokens(word)
                if window and window_tokens + cost > budget:
                    result.append(" ".join(window))
                    window, window_tokens = [], 0
                window.append(word)
                window_tokens += cost
            if window:
                result.append(" ".join(window))
            return result

        def _code_sections(units: list[_Unit]) -> list[list[_Unit]]:
            """Group code lines into sections separated by blank lines.

            Blank lines typically separate functions/classes, so keeping each
            section whole avoids cutting mid-function.
            """
            sections: list[list[_Unit]] = []
            current_section: list[_Unit] = []
            for unit in units:
                if not unit.text.strip():
                    if current_section:
                        sections.append(current_section)
                        current_section = []
                    continue
                current_section.append(unit)
            if current_section:
                sections.append(current_section)
            return sections or [units]

        current: list[str] = []
        current_tokens = 0

        def flush_current() -> None:
            nonlocal current, current_tokens
            if current:
                pieces.append(("\n".join(current), current_tokens))
                current, current_tokens = [], 0

        sections = _code_sections(units) if block.kind == "code" else [units]
        for section in sections:
            section_tokens = sum(u.tokens for u in section)
            if section_tokens > piece_budget:
                # Section itself oversized: flush pending, then split section.
                flush_current()
                for unit in section:
                    if unit.tokens > max_tokens:
                        if current:
                            flush_current()
                        for piece_text in _recursive_split_text(unit.text, piece_budget):
                            if piece_text.strip():
                                pieces.append((piece_text, count_tokens(piece_text)))
                    else:
                        if current_tokens + unit.tokens > piece_budget and current:
                            flush_current()
                        current.append(unit.text)
                        current_tokens += unit.tokens
                flush_current()
            else:
                if current_tokens + section_tokens > piece_budget and current:
                    flush_current()
                for unit in section:
                    current.append(unit.text)
                    current_tokens += unit.tokens
        flush_current()
        return pieces

    def _merge_tiny(self, chunks: list[Chunk], max_tokens: int) -> list[Chunk]:
        """Merge sub-20-token chunks into a same-section neighbour; renumber afterwards."""
        merged: list[Chunk] = []
        index = 0
        while index < len(chunks):
            chunk = chunks[index]
            if (
                merged
                and chunk.metadata.get("token_count", 0) < 20
                and merged[-1].section_heading == chunk.section_heading
                and count_tokens(merged[-1].text) + count_tokens(chunk.text) <= max_tokens
            ):
                previous = merged[-1]
                combined_text = f"{previous.text}\n\n{chunk.text}".strip()
                pages = [
                    page
                    for page in (
                        previous.metadata.get("page_start"),
                        chunk.metadata.get("page_start"),
                    )
                    if page is not None
                ]
                page_ends = [
                    page
                    for page in (previous.metadata.get("page_end"), chunk.metadata.get("page_end"))
                    if page is not None
                ]
                metadata = dict(previous.metadata)
                metadata.update(
                    token_count=count_tokens(combined_text),
                    content_hash=hashlib.sha256(combined_text.encode()).hexdigest(),
                    page_start=min(pages) if pages else None,
                    page_end=max(page_ends) if page_ends else None,
                )
                merged[-1] = previous.model_copy(
                    update={"text": combined_text, "metadata": metadata}
                )
                index += 1
                continue
            if (
                chunk.metadata.get("token_count", 0) < 20
                and index + 1 < len(chunks)
                and chunk.section_heading == chunks[index + 1].section_heading
                and count_tokens(chunk.text) + count_tokens(chunks[index + 1].text)
                <= max_tokens
            ):
                following = chunks[index + 1]
                combined_text = f"{chunk.text}\n\n{following.text}".strip()
                metadata = dict(following.metadata)
                pages = [
                    page
                    for page in (
                        chunk.metadata.get("page_start"),
                        following.metadata.get("page_start"),
                    )
                    if page is not None
                ]
                page_ends = [
                    page
                    for page in (chunk.metadata.get("page_end"), following.metadata.get("page_end"))
                    if page is not None
                ]
                metadata.update(
                    token_count=count_tokens(combined_text),
                    content_hash=hashlib.sha256(combined_text.encode()).hexdigest(),
                    page_start=min(pages) if pages else None,
                    page_end=max(page_ends) if page_ends else None,
                )
                merged.append(
                    following.model_copy(update={"text": combined_text, "metadata": metadata})
                )
                index += 2
                continue
            merged.append(chunk)
            index += 1
        return [
            chunk.model_copy(
                update={
                    "id": self._chunk_id(chunk.document_id, position),
                    "chunk_index": position,
                    "metadata": {**chunk.metadata, "chunk_index": position},
                }
            )
            for position, chunk in enumerate(merged)
        ]

    def _enrich_chunk_relationships(self, chunks: list[Chunk]) -> list[Chunk]:
        """Annotate chunks with adjacent and same-section (parent/child) links."""
        if not chunks:
            return chunks
        groups: dict[tuple[str, str], list[Chunk]] = {}
        for chunk in chunks:
            key = (
                chunk.document_id,
                str(chunk.metadata.get("heading_path") or chunk.section_heading or ""),
            )
            groups.setdefault(key, []).append(chunk)

        enriched: list[Chunk] = []
        for index, chunk in enumerate(chunks):
            metadata = dict(chunk.metadata)
            metadata["prev_chunk_id"] = chunks[index - 1].id if index > 0 else None
            metadata["previous_chunk_id"] = metadata["prev_chunk_id"]
            metadata["prev_id"] = metadata["prev_chunk_id"]
            metadata["previous"] = metadata["prev_chunk_id"]
            metadata["prev"] = metadata["prev_chunk_id"]
            metadata["next_chunk_id"] = (
                chunks[index + 1].id if index + 1 < len(chunks) else None
            )
            metadata["next_id"] = metadata["next_chunk_id"]
            metadata["next"] = metadata["next_chunk_id"]
            metadata["previous_chunk"] = metadata["prev_chunk_id"]
            metadata["next_chunk"] = metadata["next_chunk_id"]
            key = (
                chunk.document_id,
                str(metadata.get("heading_path") or chunk.section_heading or ""),
            )
            siblings = groups.get(key, [chunk])
            if len(siblings) > 1 and chunk.id == siblings[0].id:
                metadata["parent_id"] = None
                metadata["parent_chunk_id"] = None
                metadata["parent"] = None
                metadata["child_ids"] = [item.id for item in siblings[1:]]
                metadata["children"] = list(metadata["child_ids"])
                metadata["child_chunks"] = list(metadata["child_ids"])
            elif len(siblings) > 1:
                metadata["parent_id"] = siblings[0].id
                metadata["parent_chunk_id"] = siblings[0].id
                metadata["parent"] = siblings[0].id
                metadata["parent_chunk"] = siblings[0].id
                metadata["child_ids"] = []
                metadata["children"] = []
                metadata["child_chunks"] = []
            else:
                metadata["parent_id"] = None
                metadata["parent_chunk_id"] = None
                metadata["parent"] = None
                metadata["parent_chunk"] = None
                metadata["child_ids"] = []
                metadata["children"] = []
                metadata["child_chunks"] = []
            metadata["group_key"] = f"{chunk.document_id}::{metadata.get('heading_path') or chunk.section_heading or ''}"
            metadata["group"] = metadata["group_key"]
            metadata["sibling_count"] = len(siblings)
            enriched.append(chunk.model_copy(update={"metadata": metadata}))
        return enriched

    def enrich_chunk_relationships(self, chunks: list[Chunk]) -> list[Chunk]:
        return self._enrich_chunk_relationships(chunks)

    def add_chunk_relationships(self, chunks: list[Chunk]) -> list[Chunk]:
        return self._enrich_chunk_relationships(chunks)

    def add_relationships(self, chunks: list[Chunk]) -> list[Chunk]:
        return self._enrich_chunk_relationships(chunks)

    def annotate_relationships(self, chunks: list[Chunk]) -> list[Chunk]:
        return self._enrich_chunk_relationships(chunks)

    @staticmethod
    def _chunk_id(doc_id: str, index: int) -> str:
        return f"{doc_id}-c{index:04d}"

    def _build_chunk(
        self,
        index: int,
        doc_id: str,
        text: str,
        heading_path: str,
        page_start: int | None,
        page_end: int | None,
        title: str,
        source: str,
        source_format: str,
        tenant_id: str,
    ) -> Chunk:
        return Chunk(
            id=self._chunk_id(doc_id, index),
            document_id=doc_id,
            text=text,
            chunk_index=index,
            section_heading=heading_path or None,
            metadata={
                "tenant_id": tenant_id,
                "filename": source.rsplit("/", 1)[-1] if source else "",
                "title": title,
                "source": source,
                "source_format": source_format or DocumentFormat.TXT.value,
                "heading_path": heading_path,
                "page_start": page_start,
                "page_end": page_end,
                "chunk_index": index,
                "token_count": count_tokens(text),
                "content_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            },
        )
