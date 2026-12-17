"""Job logic tests: sync SQLite + in-memory storage. No Redis, no Celery, no MinIO needed."""

import random
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, delete
from sqlalchemy.orm import sessionmaker

from app.db.models import Base, Document, IngestionJob, User, Workspace
from app.ingestion.errors import PermanentIngestionError, classify
from app.ingestion.retry_policy import backoff_seconds
from app.ingestion.service import reap, run_job
from app.storage import StorageObjectMissing

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
CONTENT = b"hello world"
RUN = dict(worker_id="worker-a", base_seconds=5.0, cap_seconds=300.0, lease_seconds=900, now=NOW)


class MemStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put(self, key: str, data: bytes) -> None:
        self.objects[key] = data

    def get(self, key: str) -> bytes:
        if key not in self.objects:
            raise StorageObjectMissing(key)
        return self.objects[key]

    def delete(self, key: str) -> None:
        self.objects.pop(key, None)

    def exists(self, key: str) -> bool:
        return key in self.objects


class FlakyStorage(MemStorage):
    def get(self, key: str) -> bytes:
        raise ConnectionError("storage unreachable")


@pytest.fixture
def factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'jobs.db'}")
    Base.metadata.create_all(engine)
    yield sessionmaker(engine, expire_on_commit=False)
    engine.dispose()


def seed(
    factory,
    storage: MemStorage,
    *,
    content: bytes = CONTENT,
    filename: str = "t.txt",
    size: int | None = None,
    max_attempts: int = 5,
    job_status: str = "queued",
    attempts: int = 0,
    created_at: datetime = NOW,
    updated_at: datetime = NOW,
    dispatched_at: datetime | None = None,
    locked_by: str | None = None,
    locked_at: datetime | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Create user -> workspace -> document (+ content in storage) -> ingestion job."""
    with factory() as s:
        user = User(email=f"{uuid.uuid4().hex}@example.com", password_hash="x")
        s.add(user)
        s.flush()
        ws = Workspace(name="ws", created_by=user.id)
        s.add(ws)
        s.flush()
        key = f"{ws.id}/{uuid.uuid4()}.txt"
        doc = Document(
            workspace_id=ws.id,
            title="t",
            filename=filename,
            content_type="text/plain",
            size_bytes=len(content) if size is None else size,
            sha256=uuid.uuid4().hex + uuid.uuid4().hex[:32],
            storage_key=key,
            status="uploaded",
            created_by=user.id,
        )
        s.add(doc)
        s.flush()
        job = IngestionJob(
            document_id=doc.id,
            status=job_status,
            attempts=attempts,
            max_attempts=max_attempts,
            created_at=created_at,
            updated_at=updated_at,
            dispatched_at=dispatched_at,
            locked_by=locked_by,
            locked_at=locked_at,
        )
        s.add(job)
        s.commit()
        doc_id, job_id = doc.id, job.id
    storage.put(key, content)
    return doc_id, job_id


def read_job(factory, job_id) -> dict:
    with factory() as s:
        j = s.get(IngestionJob, job_id)
        assert j is not None
        return {
            "status": j.status,
            "attempts": j.attempts,
            "error_kind": j.error_kind,
            "dispatched_at": j.dispatched_at,
        }


def read_doc_status(factory, doc_id) -> str:
    with factory() as s:
        d = s.get(Document, doc_id)
        assert d is not None
        return d.status


# --- happy path and idempotency ----------------------------------------------------------


def test_happy_path_marks_job_and_document(factory):
    storage = MemStorage()
    doc_id, job_id = seed(factory, storage)
    result = run_job(job_id, factory, storage, **RUN)
    assert result.status == "succeeded"
    assert read_job(factory, job_id)["status"] == "succeeded"
    assert read_job(factory, job_id)["attempts"] == 1
    assert read_doc_status(factory, doc_id) == "indexed"


def test_duplicate_delivery_is_skipped(factory):
    storage = MemStorage()
    _, job_id = seed(factory, storage)
    assert run_job(job_id, factory, storage, **RUN).status == "succeeded"
    second = run_job(job_id, factory, storage, **RUN)
    assert second.status == "skipped"
    assert read_job(factory, job_id)["attempts"] == 1  # no extra attempt was counted


# --- failure classes ---------------------------------------------------------------------


def test_transient_failure_retries_then_dead_letters(factory):
    storage = FlakyStorage()
    doc_id, job_id = seed(factory, storage, max_attempts=2)

    first = run_job(job_id, factory, storage, **RUN)
    assert first.status == "retry"
    assert 0.0 <= first.retry_in <= 5.0  # base 5s, first attempt
    job = read_job(factory, job_id)
    assert job["status"] == "queued" and job["attempts"] == 1 and job["error_kind"] == "transient"

    second = run_job(job_id, factory, storage, **RUN)
    assert second.status == "dead"
    assert read_job(factory, job_id)["attempts"] == 2
    assert read_doc_status(factory, doc_id) == "failed"


def test_missing_source_fails_permanently_without_retry(factory):
    storage = MemStorage()
    doc_id, job_id = seed(factory, storage)
    storage.objects.clear()  # the object disappeared from storage
    result = run_job(job_id, factory, storage, **RUN)
    assert result.status == "failed"
    job = read_job(factory, job_id)
    assert job["status"] == "failed" and job["attempts"] == 1
    assert read_doc_status(factory, doc_id) == "failed"


def test_size_mismatch_is_permanent(factory):
    storage = MemStorage()
    _, job_id = seed(factory, storage, size=999)  # recorded size does not match stored bytes
    assert run_job(job_id, factory, storage, **RUN).status == "failed"


def test_deleted_document_cancels_job(factory):
    storage = MemStorage()
    doc_id, job_id = seed(factory, storage)
    with factory() as s:
        s.execute(delete(Document).where(Document.id == doc_id))
        s.commit()
    assert run_job(job_id, factory, storage, **RUN).status == "cancelled"


# --- leases --------------------------------------------------------------------------------


def test_expired_lease_is_reclaimed(factory):
    storage = MemStorage()
    doc_id, job_id = seed(
        factory,
        storage,
        job_status="running",
        attempts=1,
        locked_by="crashed-worker",
        locked_at=NOW - timedelta(seconds=2000),  # older than the 900s lease
    )
    result = run_job(job_id, factory, storage, **RUN)
    assert result.status == "succeeded"
    assert read_job(factory, job_id)["attempts"] == 2


def test_fresh_lease_is_not_stolen(factory):
    storage = MemStorage()
    _, job_id = seed(
        factory,
        storage,
        job_status="running",
        attempts=1,
        locked_by="busy-worker",
        locked_at=NOW - timedelta(seconds=10),
    )
    assert run_job(job_id, factory, storage, **RUN).status == "skipped"


# --- reaper --------------------------------------------------------------------------------


def test_reaper_redispatches_jobs_never_sent(factory):
    storage = MemStorage()
    _, old_job = seed(factory, storage, created_at=NOW - timedelta(seconds=120))
    _, fresh_job = seed(factory, storage, created_at=NOW - timedelta(seconds=5))
    sent: list = []
    recovered = reap(
        factory,
        lambda job_id, job_type: sent.append(job_id),
        now=NOW,
        dispatch_grace_seconds=30,
        redispatch_after_seconds=300,
    )
    assert recovered == 1
    assert sent == [old_job]  # the fresh job is still inside the grace window
    assert read_job(factory, old_job)["dispatched_at"] is not None
    assert fresh_job not in sent


def test_reaper_redispatches_jobs_sitting_queued(factory):
    storage = MemStorage()
    _, job_id = seed(
        factory,
        storage,
        dispatched_at=NOW - timedelta(seconds=1000),
        updated_at=NOW - timedelta(seconds=1000),
        created_at=NOW - timedelta(seconds=1000),
    )
    sent: list = []
    assert (
        reap(
            factory,
            lambda job_id, job_type: sent.append(job_id),
            now=NOW,
            dispatch_grace_seconds=30,
            redispatch_after_seconds=300,
        )
        == 1
    )
    assert sent == [job_id]


# --- pure functions ------------------------------------------------------------------------


class _Ceiling:
    """Fake RNG that always returns the upper bound, so the ceiling is observable."""

    def uniform(self, a: float, b: float) -> float:
        return b


def test_backoff_doubles_and_is_capped():
    assert backoff_seconds(1, 5, 300, _Ceiling()) == 5
    assert backoff_seconds(3, 5, 300, _Ceiling()) == 20
    assert backoff_seconds(10, 5, 300, _Ceiling()) == 300
    with pytest.raises(ValueError):
        backoff_seconds(0, 5, 300)


def test_backoff_jitter_stays_within_bounds():
    rng = random.Random(42)
    for attempt in range(1, 8):
        assert 0.0 <= backoff_seconds(attempt, 5, 300, rng) <= 300


def test_classify_known_errors():
    assert classify(PermanentIngestionError("corrupt")) == "permanent"
    assert classify(StorageObjectMissing("k")) == "permanent"
    assert classify(ConnectionError("down")) == "transient"
    assert classify(TimeoutError()) == "transient"
    assert classify(ValueError("unknown")) == "transient"  # default: retry, then dead-letter
