"""Real OCRmyPDF test. Runs only where ocrmypdf and Tesseract are installed (the Docker image).

Locally, pytest skips this file automatically.
"""

from pathlib import Path

import pytest

pytestmark = pytest.mark.ocr

FIXTURES = Path(__file__).parent / "fixtures"


def test_real_ocr_adds_text_layer_to_scanned_pdf():
    pytest.importorskip("ocrmypdf")
    from app.ocr.engine import OcrmypdfEngine
    from app.parsing.parsers import parse

    output = OcrmypdfEngine().run((FIXTURES / "sample-scanned.pdf").read_bytes())
    parsed = parse(".pdf", output)
    assert parsed.needs_ocr is False
    assert parsed.blocks, "OCR should produce text on every page"
