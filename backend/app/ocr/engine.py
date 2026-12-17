"""OCR for image-only PDFs, using OCRmyPDF (MPL-2.0), which drives Tesseract.

This module imports ocrmypdf, which needs Tesseract and Ghostscript installed on the system.
Those are installed in the Docker image only, so this module is imported by the worker and
never by the API.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import ocrmypdf
from ocrmypdf.exceptions import EncryptedPdfError, InputFileError

from app.ingestion.errors import PermanentIngestionError

OCR_LANGUAGE = "eng"  # Tesseract language pack; the Docker image installs tesseract-ocr-eng


class OcrmypdfEngine:
    version = f"ocrmypdf-{ocrmypdf.__version__}"

    def run(self, pdf: bytes) -> bytes:
        """Return the PDF with a text layer added to its image-only pages.

        Pages that already have text are left alone (skip_text=True), so mixed documents are
        safe to pass through.
        """
        with tempfile.TemporaryDirectory(prefix="ocr-") as tmp:
            src = Path(tmp) / "input.pdf"
            dst = Path(tmp) / "output.pdf"
            src.write_bytes(pdf)
            try:
                ocrmypdf.ocr(
                    src,
                    dst,
                    language=OCR_LANGUAGE,
                    skip_text=True,
                    output_type="pdf",
                    optimize=0,  # optimisation is slow and not needed for text extraction
                    progress_bar=False,
                )
            except (InputFileError, EncryptedPdfError) as exc:
                # The file itself is the problem, so retrying will not help.
                raise PermanentIngestionError(f"OCR rejected the file: {exc}") from exc
            return dst.read_bytes()
