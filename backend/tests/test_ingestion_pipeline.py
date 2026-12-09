
"""End-to-end job pipeline on real sample files: parse -> clean -> chunk -> store."""

from pathlib import Path

from sqlalchemy import select

from app.db.models import Chunk, Document, IngestionJob
from app.ingestion.service import run_job
from tests.test_ingestion import RUN, MemStorage, read_doc_status, read_job, seed

FIXTURES = Path(__file__).parent / "fixtures"


def _chunks(factory, doc_id):
    with factory() as s:
        return list(
            s.scalars(
                select(Chunk)
                .where(Chunk.document_id == doc_id)
                .order_by(Chunk.position)
            )
        )


def test_text_pdf_is_chunked_and_indexed(sync_session_factory):
    factory = sync_session_factory
    storage = MemStorage()
    data = (FIXTURES / "sample-a4.pdf").read_bytes()
    doc_id, job_id = seed(factory, storage, content=data, filename="sample-a4.pdf")

    assert run_job(job_id, factory, storage, **RUN).status == "succeeded"
    assert read_doc_status(factory, doc_id) == "indexed"

    chunks = _chunks(factory, doc_id)
    assert len(chunks) > 1
    assert all(c.page_start is not None for c in chunks)

    with factory() as s:
        doc = s.get(Document, doc_id)
        assert doc is not None and doc.page_count == 9 and doc.needs_ocr is False


def test_scanned_pdf_fails_with_clear_ocr_message(sync_session_factory):
    factory = sync_session_factory
    storage = MemStorage()
    data = (FIXTURES / "sample-scanned.pdf").read_bytes()
    doc_id, job_id = seed(factory, storage, content=data, filename="sample-scanned.pdf")

    assert run_job(job_id, factory, storage, **RUN).status == "failed"
    assert read_job(factory, job_id)["error_kind"] == "permanent"
    assert read_doc_status(factory, doc_id) == "failed"

    with factory() as s:
        doc = s.get(Document, doc_id)
        assert doc is not None and "OCR" in (doc.error_message or "")

    assert _chunks(factory, doc_id) == []


def test_rerun_produces_identical_chunk_ids(sync_session_factory):
    factory = sync_session_factory
    storage = MemStorage()
    data = (FIXTURES / "sample-a4.pdf").read_bytes()
    doc_id, job_id = seed(factory, storage, content=data, filename="sample-a4.pdf")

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
