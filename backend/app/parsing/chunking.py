"""Structure-aware chunking.

Rules:
- Chunks never cross a heading boundary, so every chunk has one clear section.
- Paragraphs are packed up to `target` characters, never beyond `max_chars`.
- Consecutive paragraph chunks in the same section share an `overlap` tail, so a fact that
  straddles a boundary is still findable.
- Tables are kept whole where possible and are never merged with prose.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from uuid import UUID, uuid5

from app.parsing.models import Block

# Fixed namespace. Changing it changes every chunk id, so never edit it once data exists.
CHUNK_NAMESPACE = UUID("3f7a9c1e-5b2d-4e8a-9c6f-1a2b3c4d5e6f")


@dataclass(frozen=True)
class TextChunk:
    position: int
    kind: str  # "paragraph" | "table"
    text: str
    page_start: int | None
    page_end: int | None
    heading_path: tuple[str, ...]


def chunk_id(document_id: UUID, chunk: TextChunk) -> UUID:
    """Same document, same position, same text -> same id. Re-ingestion is idempotent."""
    digest = hashlib.sha256(chunk.text.encode("utf-8")).hexdigest()
    return uuid5(CHUNK_NAMESPACE, f"{document_id}:{chunk.position}:{digest}")


def chunk_blocks(
    blocks: list[Block], *, target: int = 1200, max_chars: int = 1800, overlap: int = 150
) -> list[TextChunk]:
    if not (0 <= overlap < target <= max_chars):
        raise ValueError("require 0 <= overlap < target <= max_chars")
    out: list[TextChunk] = []
    for path, group in _group_by_heading(blocks):
        writer = _SectionWriter(out, path, target, max_chars, overlap)
        for block in group:
            if block.kind == "table":
                writer.add_table(block.text, block.page)
            else:
                writer.add_paragraph(block.text, block.page)
        writer.flush()
    return [replace(chunk, position=i) for i, chunk in enumerate(out)]


def _group_by_heading(blocks: list[Block]) -> list[tuple[tuple[str, ...], list[Block]]]:
    groups: list[tuple[tuple[str, ...], list[Block]]] = []
    for block in blocks:
        if groups and groups[-1][0] == block.heading_path:
            groups[-1][1].append(block)
        else:
            groups.append((block.heading_path, [block]))
    return groups


class _SectionWriter:
    """Packs the blocks of one section into chunks."""

    def __init__(
        self,
        out: list[TextChunk],
        path: tuple[str, ...],
        target: int,
        max_chars: int,
        overlap: int,
    ) -> None:
        self.out = out
        self.path = path
        self.target = target
        self.max_chars = max_chars
        self.overlap = overlap
        self.text = ""
        self.pages: set[int] = set()
        self.dirty = False  # True when the buffer holds content not yet emitted

    def add_paragraph(self, text: str, page: int | None) -> None:
        for piece in _split_long(text, self.max_chars):
            if self.text and len(self.text) + 2 + len(piece) > self.max_chars:
                self.flush()  # emit what we have; keeps the overlap tail when it fits
                if len(self.text) + 2 + len(piece) > self.max_chars:
                    self.text = ""  # no room for the tail alongside this piece
            self.text = f"{self.text}\n\n{piece}" if self.text else piece
            self.dirty = True
            if page is not None:
                self.pages.add(page)
            if len(self.text) >= self.target:
                self.flush()

    def add_table(self, text: str, page: int | None) -> None:
        self.flush()
        self.text = ""  # tables do not inherit overlap from the prose before them
        for piece in _split_long(text, self.max_chars):
            self._emit("table", piece, {page} if page is not None else set())

    def flush(self) -> None:
        if not self.dirty:
            return
        self._emit("paragraph", self.text, self.pages)
        self.text = _tail(self.text, self.overlap)  # seeds the next chunk
        self.pages = set()
        self.dirty = False

    def _emit(self, kind: str, text: str, pages: set[int]) -> None:
        self.out.append(
            TextChunk(
                position=0,  # assigned in chunk_blocks
                kind=kind,
                text=text,
                page_start=min(pages) if pages else None,
                page_end=max(pages) if pages else None,
                heading_path=self.path,
            )
        )


def _split_long(text: str, max_chars: int) -> list[str]:
    """Split text longer than max_chars at word boundaries. Hard-cut only single huge tokens."""
    if len(text) <= max_chars:
        return [text]
    pieces: list[str] = []
    current = ""
    for word in text.split():
        while len(word) > max_chars:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(word[:max_chars])
            word = word[max_chars:]
        if current and len(current) + 1 + len(word) > max_chars:
            pieces.append(current)
            current = word
        else:
            current = f"{current} {word}" if current else word
    if current:
        pieces.append(current)
    return pieces


def _tail(text: str, n: int) -> str:
    """The last n characters, starting at a word boundary. Empty if the text is shorter than n."""
    if n <= 0 or len(text) <= n:
        return ""
    tail = text[-n:]
    cut = tail.find(" ")
    return tail[cut + 1 :] if cut != -1 else tail
