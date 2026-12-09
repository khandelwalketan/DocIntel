"""Turn raw file bytes into ordered blocks with page and heading context.

Parsers never raise on odd content silently: unreadable input raises PermanentIngestionError so
the job fails once with a clear message instead of being retried.
"""

from __future__ import annotations

import io
import re
from collections import Counter

from bs4 import BeautifulSoup
from docx import Document as DocxDocument
from docx.table import Table
from docx.text.paragraph import Paragraph
from pypdf import PdfReader

from app.ingestion.errors import PermanentIngestionError
from app.parsing.models import Block, ParsedDocument

# A page with fewer extractable characters than this is treated as image-only (needs OCR).
OCR_MIN_CHARS = 20

_HEADINGS = {f"h{i}": i for i in range(1, 7)}
_HTML_TAGS = [*_HEADINGS, "p", "li", "pre", "table"]
_MD_HEADING = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_DOCX_HEADING = re.compile(r"^Heading (\d)$")


def parse(ext: str, data: bytes) -> ParsedDocument:
    if ext == ".pdf":
        return _parse_pdf(data)
    if ext == ".docx":
        return _parse_docx(data)
    if ext == ".html":
        return _parse_html(_decode(data))
    if ext == ".md":
        return _parse_markdown(_decode(data))
    if ext == ".txt":
        return _parse_text(_decode(data))
    raise PermanentIngestionError(f"unsupported file type: {ext or '(none)'}")


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise PermanentIngestionError("text file is not valid UTF-8") from e


def _push_heading(stack: list[tuple[int, str]], level: int, text: str) -> None:
    """Maintain the heading stack: a new heading closes every heading at its level or deeper."""
    while stack and stack[-1][0] >= level:
        stack.pop()
    stack.append((level, text))


def _path(stack: list[tuple[int, str]]) -> tuple[str, ...]:
    return tuple(text for _, text in stack)


# --- PDF ----------------------------------------------------------------------------------------


def _parse_pdf(data: bytes) -> ParsedDocument:
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise PermanentIngestionError("encrypted PDF is not supported")
        texts = [(page.extract_text() or "").strip() for page in reader.pages]
    except PermanentIngestionError:
        raise
    except Exception as e:  # pypdf raises many exception types on malformed input
        raise PermanentIngestionError(f"unreadable PDF: {e}") from e

    repeated = _repeated_edge_lines(texts)
    blocks: list[Block] = []
    ocr_pages: list[int] = []
    for number, text in enumerate(texts, start=1):
        body = "\n".join(
            line for line in text.splitlines() if line.strip() and _line_key(line) not in repeated
        )
        if len(body) < OCR_MIN_CHARS:
            ocr_pages.append(number)
            continue
        blocks.extend(Block("paragraph", para, number, ()) for para in _pdf_paragraphs(body))
    return ParsedDocument(blocks, len(texts), bool(ocr_pages), ocr_pages)


def _line_key(line: str) -> str:
    """Normalise a line so 'Page 3 of 9' and 'Page 4 of 9' count as the same running footer."""
    return re.sub(r"\d+", "#", line.strip())


def _repeated_edge_lines(texts: list[str]) -> set[str]:
    """Keys of lines near the top or bottom of most pages: running headers and footers."""
    if len(texts) < 3:
        return set()
    counts: Counter[str] = Counter()
    for text in texts:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        counts.update({_line_key(line) for line in lines[:2] + lines[-2:]})
    return {key for key, n in counts.items() if n > len(texts) / 2 and len(key) < 120}


def _pdf_paragraphs(body: str) -> list[str]:
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", body)  # rejoin words hyphenated across lines
    return [" ".join(p.split()) for p in re.split(r"\n\s*\n", text) if p.strip()]


# --- DOCX ---------------------------------------------------------------------------------------


def _docx_heading_level(style_name: str) -> int | None:
    if style_name == "Title":
        return 0
    match = _DOCX_HEADING.match(style_name)
    return int(match.group(1)) if match else None


def _parse_docx(data: bytes) -> ParsedDocument:
    try:
        doc = DocxDocument(io.BytesIO(data))
    except Exception as e:
        raise PermanentIngestionError(f"unreadable DOCX: {e}") from e

    blocks: list[Block] = []
    stack: list[tuple[int, str]] = []
    # Walk the body in document order so paragraphs and tables stay interleaved correctly.
    for element in doc.element.body.iterchildren():
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "p":
            para = Paragraph(element, doc)
            text = para.text.strip()
            level = _docx_heading_level(para.style.name if para.style is not None else "")
            if level is not None:
                if text:
                    _push_heading(stack, level, text)
                continue
            if text:
                blocks.append(Block("paragraph", text, None, _path(stack)))
        elif tag == "tbl":
            rows = [
                " | ".join(cell.text.strip() for cell in row.cells)
                for row in Table(element, doc).rows
            ]
            text = "\n".join(row for row in rows if row.strip(" |"))
            if text:
                blocks.append(Block("table", text, None, _path(stack)))
    return ParsedDocument(blocks, None, False)


# --- HTML, Markdown, plain text -----------------------------------------------------------------


def _parse_html(html: str) -> ParsedDocument:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    root = soup.body or soup
    blocks: list[Block] = []
    stack: list[tuple[int, str]] = []
    for el in root.find_all(_HTML_TAGS):
        if el.find_parent("table") is not None:
            continue  # table cells are emitted with their table, not separately
        if el.name == "table":
            rows = [
                " | ".join(c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"]))
                for tr in el.find_all("tr")
            ]
            text = "\n".join(row for row in rows if row.strip(" |"))
            if text:
                blocks.append(Block("table", text, None, _path(stack)))
            continue
        text = " ".join(el.get_text(" ", strip=True).split())
        if not text:
            continue
        if el.name in _HEADINGS:
            _push_heading(stack, _HEADINGS[el.name], text)
            continue
        blocks.append(Block("paragraph", text, None, _path(stack)))
    return ParsedDocument(blocks, None, False)


def _parse_markdown(markdown: str) -> ParsedDocument:
    blocks: list[Block] = []
    stack: list[tuple[int, str]] = []
    lines_buffer: list[str] = []

    def flush() -> None:
        if not lines_buffer:
            return
        body = "\n".join(lines_buffer).strip()
        kind = "table" if body.startswith("|") else "paragraph"
        blocks.append(Block(kind, body, None, _path(stack)))
        lines_buffer.clear()

    for line in markdown.splitlines():
        match = _MD_HEADING.match(line)
        if match:
            flush()
            _push_heading(stack, len(match.group(1)), match.group(2))
            continue
        if not line.strip():
            flush()
            continue
        lines_buffer.append(line)
    flush()
    return ParsedDocument(blocks, None, False)


def _parse_text(text: str) -> ParsedDocument:
    blocks = [
        Block("paragraph", para.strip(), None, ())
        for para in re.split(r"\n\s*\n", text)
        if para.strip()
    ]
    return ParsedDocument(blocks, None, False)
