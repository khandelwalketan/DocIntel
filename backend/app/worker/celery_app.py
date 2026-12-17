from celery import Celery

from app.core.config import get_settings

PROCESS_TASK = "ingestion.process_job"
REAP_TASK = "ingestion.reap_jobs"
DEFAULT_QUEUE = "celery"
OCR_QUEUE = "ocr"  # OCR is slow and CPU-heavy, so it gets its own queue

celery_app = Celery(
    "docintel",
    broker=get_settings().redis_url,
    include=["app.worker.tasks"],
)
celery_app.conf.update(
    # Acknowledge after the task finishes. If the worker dies mid-task, Redis redelivers it.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    # One message at a time per worker process, so a slow job does not starve others.
    worker_prefetch_multiplier=1,
    task_serializer="json",
    accept_content=["json"],
    result_backend=None,  # job status lives in Postgres, not in Celery's result store
    beat_schedule={
        "reap-ingestion-jobs": {"task": REAP_TASK, "schedule": 60.0},
    },
)
