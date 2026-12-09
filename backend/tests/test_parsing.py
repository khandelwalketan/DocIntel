"""Parser, cleaning and chunking tests. Real sample files live in tests/fixtures/."""

from pathlib import Path
from uuid import uuid4

import pytest

from app.ingestion.errors import PermanentIngestionError
from app.parsing.chunking import TextChunk, chunk_blocks, chunk_id
from app.parsing.cleaning import clean_blocks, clean_text
from app.parsing.models import Block
from app.parsing.parsers import parse

FIXTURES = Path(__file__).parent / "fixtures"


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


# --- real files ----------------------------------------------------------------------------------


def test_text_pdf_extracts_pages_and_text():
    parsed = parse(".pdf", _fixture("sample-a4.pdf"))
    assert parsed.page_count == 9
    assert parsed.needs_ocr is False
    assert parsed.blocks, "expected paragraphs from a text-based PDF"
    assert all(b.page is not None and 1 <= b.page <= 9 for b in parsed.blocks)


def test_table_pdf_parses_text_layer():
    parsed = parse(".pdf", _fixture("sample-with-table.pdf"))
    assert parsed.page_count == 3
    assert parsed.blocks
    # Table cells come out as text lines. Proper table structure needs a table extractor (later).


def test_scanned_pdf_is_flagged_for_ocr():
    parsed = parse(".pdf", _fixture("sample-scanned.pdf"))
    assert parsed.page_count == 3
    assert parsed.needs_ocr is True
    assert parsed.blocks == []
    assert parsed.ocr_pages == [1, 2, 3]


def test_docx_title_style_becomes_the_root_heading():
    parsed = parse(".docx", _fixture("sample-simple.docx"))
    assert parsed.blocks
    # The file's only heading is its Title, so every paragraph sits under it.
    assert all(b.heading_path == ("Sample Word document",) for b in parsed.blocks)


def test_docx_with_headings_and_table():
    parsed = parse(".docx", _fixture("sample-document-xl.docx"))
    assert any(b.heading_path for b in parsed.blocks), "headings should populate heading_path"
    assert any(b.kind == "table" for b in parsed.blocks)


# --- synthetic inputs ----------------------------------------------------------------------------


def test_markdown_headings_build_nested_paths():
    md = "# Intro\n\nHello there.\n\n## Details\n\nMore text.\n\n# Next\n\nLast."
    blocks = parse(".md", md.encode()).blocks
    assert [(b.text, b.heading_path) for b in blocks] == [
        ("Hello there.", ("Intro",)),
        ("More text.", ("Intro", "Details")),
        ("Last.", ("Next",)),
    ]


def test_html_headings_paragraphs_and_tables():
    html = (
        "<html><body><h1>Title</h1><p>Para one.</p><h2>Sub</h2><p>Para two.</p>"
        "<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>"
        "</body></html>"
    )
    blocks = parse(".html", html.encode()).blocks
    assert blocks[0] == Block("paragraph", "Para one.", None, ("Title",))
    assert blocks[1] == Block("paragraph", "Para two.", None, ("Title", "Sub"))
    assert blocks[2] == Block("table", "A | B\n1 | 2", None, ("Title", "Sub"))


def test_txt_splits_on_blank_lines():
    blocks = parse(".txt", b"First.\n\nSecond.").blocks
    assert [b.text for b in blocks] == ["First.", "Second."]


def test_corrupt_pdf_is_permanent():
    with pytest.raises(PermanentIngestionError):
        parse(".pdf", b"this is not a pdf")


def test_unsupported_extension_is_permanent():
    with pytest.raises(PermanentIngestionError):
        parse(".exe", b"MZ")


def test_non_utf8_text_is_permanent():
    with pytest.raises(PermanentIngestionError):
        parse(".txt", b"\xff\xfe\x00bad")


# --- cleaning ------------------------------------------------------------------------------------


def test_clean_text_normalises_unicode_and_whitespace():
    assert clean_text("ﬁne text\x00\n\n\n\nend") == "fine text\n\nend"


def test_clean_blocks_drops_empty_blocks():
    blocks = [Block("paragraph", "   \x00 ", 1, ()), Block("paragraph", "kept", 1, ())]
    assert [b.text for b in clean_blocks(blocks)] == ["kept"]


# --- chunking ------------------------------------------------------------------------------------


def _para(text: str, page: int | None = 1, path: tuple[str, ...] = ()) -> Block:
    return Block("paragraph", text, page, path)


def test_chunks_respect_max_size_and_section_boundaries():
    blocks = [
        _para("alpha " * 60, 1, ("A",)),
        _para("beta " * 60, 2, ("A",)),
        _para("gamma " * 60, 3, ("B",)),
    ]
    chunks = chunk_blocks(blocks, target=400, max_chars=500, overlap=50)
    assert all(len(c.text) <= 500 for c in chunks)
    assert {c.heading_path for c in chunks} == {("A",), ("B",)}
    assert [c.position for c in chunks] == list(range(len(chunks)))
    first_b = next(c for c in chunks if c.heading_path == ("B",))
    assert "beta" not in first_b.text  # no overlap leaks across a heading


def test_no_chunk_exceeds_max_even_with_overlap_tail():
    # Paragraphs sized so that (overlap tail + next paragraph) would overflow max_chars.
    blocks = [_para("a b " * 100, 1, ()) for _ in range(6)]
    chunks = chunk_blocks(blocks, target=400, max_chars=500, overlap=150)
    assert chunks and all(len(c.text) <= 500 for c in chunks)


def test_running_footers_are_detected_despite_changing_page_numbers():
    from app.parsing.parsers import _line_key, _repeated_edge_lines

    pages = [f"Quarterly Report\nBody text number {i}.\nPage {i} of 3" for i in range(1, 4)]
    repeated = _repeated_edge_lines(pages)
    assert _line_key("Page 3 of 9") == _line_key("Page 4 of 9") == "Page # of #"
    assert "Quarterly Report" in repeated and "Page # of #" in repeated


def test_overlap_carries_tail_between_consecutive_chunks():
    blocks = [_para(f"sentence number {i} " * 10, 1) for i in range(8)]
    chunks = chunk_blocks(blocks, target=300, max_chars=400, overlap=60)
    assert len(chunks) >= 2
    for prev, nxt in zip(chunks, chunks[1:], strict=False):
        assert prev.text[-30:] in nxt.text


def test_tables_are_isolated_chunks():
    blocks = [
        _para("before table", 1, ("S",)),
        Block("table", "a | b\n1 | 2", 1, ("S",)),
        _para("after table", 1, ("S",)),
    ]
    chunks = chunk_blocks(blocks)
    assert [c.kind for c in chunks] == ["paragraph", "table", "paragraph"]
    assert chunks[1].text == "a | b\n1 | 2"
    assert "before" not in chunks[1].text


def test_page_range_is_tracked():
    blocks = [_para("x" * 100, 2), _para("y" * 100, 3)]
    (chunk,) = chunk_blocks(blocks, target=1000, max_chars=1500, overlap=0)
    assert (chunk.page_start, chunk.page_end) == (2, 3)


def test_chunk_ids_are_deterministic_and_document_scoped():
    chunk = TextChunk(0, "paragraph", "text", 1, 1, ())
    doc_a, doc_b = uuid4(), uuid4()
    assert chunk_id(doc_a, chunk) == chunk_id(doc_a, chunk)
    assert chunk_id(doc_a, chunk) != chunk_id(doc_b, chunk)


def test_invalid_chunk_parameters_are_rejected():
    with pytest.raises(ValueError):
        chunk_blocks([_para("x")], target=100, max_chars=50, overlap=10)
