from dataclasses import dataclass, field


@dataclass(frozen=True)
class Block:
    """One unit of extracted text, in document order, with its location context."""

    kind: str  # "paragraph" | "table"
    text: str
    page: int | None  # 1-based; None for formats without pages (DOCX, HTML, Markdown, TXT)
    heading_path: tuple[str, ...]  # e.g. ("Chapter 2", "Results"); () before any heading


@dataclass(frozen=True)
class ParsedDocument:
    blocks: list[Block]
    page_count: int | None
    needs_ocr: bool  # True if at least one page had no extractable text
    ocr_pages: list[int] = field(default_factory=list)
