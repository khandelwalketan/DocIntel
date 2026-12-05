# ADR 0002: Celery + Redis for ingestion, with a Postgres job table as the outbox

Status: accepted (Phase 2a)

## Context
Ingestion (parse, chunk, embed, index) is slow, CPU-heavy and sometimes fails. Work must survive
worker crashes, broker outages and retries, and must not block the upload request.

## Decision
1. **Celery + Redis** as the task queue. Mature retry, acknowledgement and beat scheduling.
   Trade-off: workers use synchronous SQLAlchemy (psycopg), not the async engine the API uses.
   Arq would be async-native but has a smaller ecosystem for retries and monitoring.
2. **The job row is the source of truth.** The upload transaction writes `documents` and
   `ingestion_jobs` together. Celery is only a delivery mechanism.
3. **Dispatch after commit.** If the broker is down, the upload still succeeds. The reaper
   (Celery beat, every minute) re-dispatches jobs that were never sent.
4. **Claim with a conditional UPDATE** (`queued -> running`). Duplicate deliveries are harmless.
5. **Fencing and leases.** Writes after the claim check `locked_by`. A stale worker's late write
   does nothing. A running job whose lease expired can be claimed again.
6. **Acks late.** `task_acks_late` and `task_reject_on_worker_lost` redeliver a task if its
   worker dies.

## Failure policy
| Failure | Action |
|---|---|
| Object missing, size mismatch, corrupt file | permanent: job `failed`, document `failed`, no retry |
| Storage or DB outage, timeout | transient: retry with exponential backoff and jitter, up to `max_attempts`, then `dead` |
| Unknown exception | treated as transient (visible after retries, never silently lost) |
| Worker crash mid-job | lease expires, the job is claimed again |
| Broker down at upload | row committed, reaper dispatches later |
| Document deleted during processing | job `cancelled` |

## Consequences
- Two processes need a schedule: one Celery worker pool and one beat process. Run exactly one beat.
- "At-least-once" delivery means the pipeline must be idempotent. Phase 2b makes chunk IDs
  deterministic so re-runs overwrite instead of duplicating.
- Reaper recovery of crashed-worker leases is incomplete until Exercise 2 is done.
- Kafka and Pub/Sub were considered and rejected for now: no need for replay or multi-consumer
  fan-out at this scale. Revisit if ingestion events must feed several consumers.
