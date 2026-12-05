"""Send a job id to Celery. Called only AFTER the job row is committed.

Using the job id as the Celery task id means a duplicate send is visible in logs and
the worker's claim step makes the duplicate harmless.
"""

from uuid import UUID

from app.worker.celery_app import PROCESS_TASK, celery_app


def enqueue_job(job_id: UUID) -> None:
    celery_app.send_task(PROCESS_TASK, args=[str(job_id)], task_id=str(job_id))
