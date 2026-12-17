# ADR 0003: OCR with OCRmyPDF, in a separate queue, Docker only

Status: accepted (Phase 2c)

## Decision

- **OCRmyPDF** (MPL-2.0, per its PyPI listing) adds a text layer to image-only PDF pages. It
  drives Tesseract and Ghostscript. We do not call Tesseract directly, because OCRmyPDF handles
  page rendering, rotation and skipping pages that already have text.
- **Docker only.** Tesseract, Ghostscript and qpdf are installed in the backend image. Local
  runs on Windows do not need OCR, and OCR tests skip there.
- **English (`eng`)** for now. Other languages need Tesseract language packs in the image.
- **Separate `ocr` queue.** OCR is slow and CPU-heavy, so parse jobs don't wait behind it.
- **OCR output is cached per document.** The text-layer PDF is stored and referenced by
  `documents.ocr_storage_key`. Retries and reprocessing reuse it instead of running OCR again.
  Per-page caching was considered and rejected, since OCRmyPDF's output file is already a
  complete cache for the document.

## Flow

1. The parse job finds image-only pages and queues an `ocr` job. No chunks are written yet.
2. The `ocr` job writes the text-layer PDF and queues a `parse` job.
3. The `parse` job parses the OCR output, chunks it and marks the document `indexed`.

## Failure policy

| Failure                                                                        | Action                                          |
| ------------------------------------------------------------------------------ | ----------------------------------------------- |
| Encrypted or unreadable input (OCRmyPDF `EncryptedPdfError`, `InputFileError`) | permanent: no retry                             |
| Tesseract or Ghostscript crash, timeout, out of memory                         | transient: retry with backoff, then dead-letter |
| No text even after OCR                                                         | permanent: document failed                      |

## Consequences

- The backend image is larger, and OCR work scales with the number of workers on the `ocr`
  queue. Scale that queue separately from parse workers.
- Tesseract accuracy varies with scan quality. Phase 3 evaluation will measure it.
