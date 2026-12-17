"""Send a job id to Celery. Called only AFTER the job row is committed.

Using the job id as the Celery task id means a duplicate send is visible in logs and
the worker's claim step makes the duplicate harmless.
"""

from uuid import UUID

from app.worker.celery_app import DEFAULT_QUEUE, OCR_QUEUE, PROCESS_TASK, celery_app


def enqueue_job(job_id: UUID, job_type: str = "parse") -> None:
    queue = OCR_QUEUE if job_type == "ocr" else DEFAULT_QUEUE
    celery_app.send_task(PROCESS_TASK, args=[str(job_id)], task_id=str(job_id), queue=queue)
