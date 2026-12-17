"""End-to-end job pipeline on real sample files: parse -> clean -> chunk -> store."""

from pathlib import Path

from sqlalchemy import select

from app.db.models import Chunk, Document, IngestionJob
from app.ingestion.errors import PermanentIngestionError
from app.ingestion.service import run_job
from tests.test_ingestion import RUN, MemStorage, read_doc_status, seed

FIXTURES = Path(__file__).parent / "fixtures"


def _chunks(factory, doc_id):
    with factory() as s:
        return list(
            s.scalars(select(Chunk).where(Chunk.document_id == doc_id).order_by(Chunk.position))
        )


class FakeOcr:
    """Stands in for OCRmyPDF, so these tests do not need Tesseract."""

    version = "fake-ocr-1"

    def __init__(
        self,
        output: bytes | None = None,
        error: Exception | None = None,
    ) -> None:
        self.output = output
        self.error = error
        self.calls = 0

    def run(self, pdf: bytes) -> bytes:
        self.calls += 1

        if self.error is not None:
            raise self.error

        assert self.output is not None
        return self.output


def test_text_pdf_is_chunked_and_indexed(sync_session_factory):
    factory = sync_session_factory
    storage = MemStorage()

    data = (FIXTURES / "sample-a4.pdf").read_bytes()
    doc_id, job_id = seed(
        factory,
        storage,
        content=data,
        filename="sample-a4.pdf",
    )

    assert run_job(job_id, factory, storage, **RUN).status == "succeeded"
    assert read_doc_status(factory, doc_id) == "indexed"

    chunks = _chunks(factory, doc_id)
    assert len(chunks) > 1
    assert all(c.page_start is not None for c in chunks)

    with factory() as s:
        doc = s.get(Document, doc_id)
        assert doc is not None
        assert doc.page_count == 9
        assert doc.needs_ocr is False


def test_scanned_pdf_queues_ocr_then_indexes(sync_session_factory):
    factory = sync_session_factory
    storage = MemStorage()

    scanned = (FIXTURES / "sample-scanned.pdf").read_bytes()
    text_pdf = (FIXTURES / "sample-a4.pdf").read_bytes()

    engine = FakeOcr(output=text_pdf)

    doc_id, parse_job = seed(
        factory,
        storage,
        content=scanned,
        filename="sample-scanned.pdf",
    )

    # Step 1: Parse job detects scanned pages and schedules OCR.
    first = run_job(
        parse_job,
        factory,
        storage,
        ocr_engine=engine,
        **RUN,
    )

    assert first.status == "succeeded"
    assert first.next_job_type == "ocr"
    assert read_doc_status(factory, doc_id) == "processing"
    assert _chunks(factory, doc_id) == []

    # Step 2: OCR job generates a searchable PDF and schedules parsing.
    ocr = run_job(
        first.next_job_id,
        factory,
        storage,
        ocr_engine=engine,
        **RUN,
    )

    assert ocr.status == "succeeded"
    assert ocr.next_job_type == "parse"
    assert engine.calls == 1

    # Step 3: Parse the OCR output and create chunks.
    final = run_job(
        ocr.next_job_id,
        factory,
        storage,
        ocr_engine=engine,
        **RUN,
    )

    assert final.status == "succeeded"
    assert final.next_job_id is None
    assert read_doc_status(factory, doc_id) == "indexed"

    assert len(_chunks(factory, doc_id)) > 1

    with factory() as s:
        doc = s.get(Document, doc_id)
        assert doc is not None
        assert doc.ocr_storage_key is not None
        assert doc.page_count == 9

    # OCR output is reused; OCR is not run again during parsing.
    assert engine.calls == 1


def test_ocr_rejecting_the_file_fails_the_document(sync_session_factory):
    factory = sync_session_factory
    storage = MemStorage()

    scanned = (FIXTURES / "sample-scanned.pdf").read_bytes()

    engine = FakeOcr(error=PermanentIngestionError("OCR rejected the file"))

    doc_id, parse_job = seed(
        factory,
        storage,
        content=scanned,
        filename="sample-scanned.pdf",
    )

    first = run_job(
        parse_job,
        factory,
        storage,
        ocr_engine=engine,
        **RUN,
    )

    ocr = run_job(
        first.next_job_id,
        factory,
        storage,
        ocr_engine=engine,
        **RUN,
    )

    assert ocr.status == "failed"
    assert read_doc_status(factory, doc_id) == "failed"


def test_rerun_produces_identical_chunk_ids(sync_session_factory):
    factory = sync_session_factory
    storage = MemStorage()

    data = (FIXTURES / "sample-a4.pdf").read_bytes()
    doc_id, job_id = seed(
        factory,
        storage,
        content=data,
        filename="sample-a4.pdf",
    )

    assert run_job(job_id, factory, storage, **RUN).status == "succeeded"

    first = [(c.id, c.text) for c in _chunks(factory, doc_id)]

    # Force the same job to run again, as a retry or a manual reprocess would.
    with factory() as s:
        job = s.get(IngestionJob, job_id)
        assert job is not None
        job.status = "queued"
        s.commit()

    assert run_job(job_id, factory, storage, **RUN).status == "succeeded"

    second = [(c.id, c.text) for c in _chunks(factory, doc_id)]

    assert first == second
