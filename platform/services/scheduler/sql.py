"""SQL constants for the scheduler-side queue/task adapters (Spec 01 §2.7).

Dequeue statements are re-exported from the domain adapter module so
apiserver and scheduler can never drift.  The write statements live here.

P0-1: ``CAS_TASK_SQL`` derives ``updated_at`` from the *database* clock and
returns it, so the follow-up ``PgTaskRepo.save`` upsert (which the domain
adapter also aligns to the DB clock) sees identical timestamps instead of a
Python/DB clock mismatch that made every transition conflict.

P2-6: the scheduler-local ``DEQUEUE_HEADS_SQL`` orders the per-tenant heads by
the age of each tenant's oldest due task, so when active tenants outnumber the
batch limit the same quiet tenants cannot be starved forever.
"""

from __future__ import annotations

from sqlalchemy import Text, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY

from tidal.adapters.pg_sql import (
    DEPTH_SQL,
    DEQUEUE_FILL_SQL,
    POSITION_SQL,
    RECLAIM_SQL,
)

__all__ = [
    "CAS_TASK_SQL",
    "COUNT_ACTIVE_BY_TENANT_SQL",
    "COUNT_ACTIVE_SQL",
    "COUNT_RUNNING_BY_TENANT_SQL",
    "DEQUEUE_HEADS_SQL",
    "DEQUEUE_FILL_SQL",
    "DEPTH_SQL",
    "INSERT_QUEUE_SQL",
    "LIST_EXPIRED_SQL",
    "MARK_ADMITTED_SQL",
    "POSITION_SQL",
    "RECLAIM_SQL",
    "REQUEUE_ENTRY_SQL",
    "REQUEUE_TASK_SQL",
    "TASKS_BY_IDS_SQL",
    "TENANT_USAGE_SQL",
    "UNIT_USAGE_SQL",
]

INSERT_QUEUE_SQL = text(
    """
INSERT INTO queue_entries
  (task_id, tenant_id, priority, deadline, enqueue_seq, queued_at,
   run_after, est_cpu, est_mem_gb, state)
VALUES
  (:task_id, :tenant_id, :priority, :deadline, :enqueue_seq, :queued_at,
   COALESCE(CAST(:run_after AS timestamptz), now()), :est_cpu, :est_mem_gb,
   'QUEUED')
"""
)

MARK_ADMITTED_SQL = text(
    """
UPDATE queue_entries
SET state = 'ADMITTED', claim_owner = NULL, claim_expires_at = NULL
WHERE task_id = :task_id
  AND (
    CAST(:lease_owner AS text) IS NULL
    OR claim_owner = CAST(:lease_owner AS text)
  )
"""
)

# P2-12: only a still-open queue row may be reopened.  A row that a concurrent
# writer already moved to ADMITTED must never be downgraded to QUEUED.
REQUEUE_TASK_SQL = text(
    """
UPDATE queue_entries
SET state = 'QUEUED', claim_owner = NULL, claim_expires_at = NULL,
    run_after = COALESCE(CAST(:run_after AS timestamptz), run_after)
WHERE task_id = :task_id
  AND state IN ('QUEUED', 'CLAIMED')
  AND (
    CAST(:lease_owner AS text) IS NULL
    OR claim_owner = CAST(:lease_owner AS text)
  )
"""
)

REQUEUE_ENTRY_SQL = text(
    """
UPDATE queue_entries
SET priority = :priority,
    deadline = :deadline,
    enqueue_seq = :enqueue_seq,
    queued_at = :queued_at,
    run_after = COALESCE(CAST(:run_after AS timestamptz), now()),
    est_cpu = :est_cpu,
    est_mem_gb = :est_mem_gb,
    state = 'QUEUED',
    claim_owner = NULL,
    claim_expires_at = NULL
WHERE task_id = :task_id
  AND state IN ('QUEUED', 'CLAIMED')
  AND (
    CAST(:lease_owner AS text) IS NULL
    OR claim_owner IS NULL
    OR claim_owner = CAST(:lease_owner AS text)
  )
"""
)

# Phase 1 of the two-phase dequeue: one head per active tenant, ordered by the
# tenant's oldest due task so every tenant is reached before a tenant with
# newer work is sampled again.
DEQUEUE_HEADS_SQL = text(
    """
WITH active_tenants AS (
  SELECT q.tenant_id, min(q.queued_at) AS oldest
  FROM queue_entries q
  WHERE q.state = 'QUEUED'
    AND q.run_after <= now()
    AND q.tenant_id <> ALL(CAST(:exclude AS text[]))
  GROUP BY q.tenant_id
),
heads AS (
  SELECT h.id
  FROM active_tenants t
  CROSS JOIN LATERAL (
    SELECT q.id
    FROM queue_entries q
    WHERE q.tenant_id = t.tenant_id
      AND q.state = 'QUEUED'
      AND q.run_after <= now()
    ORDER BY q.priority DESC, q.queued_at ASC, q.id ASC
    FOR UPDATE SKIP LOCKED
    LIMIT 1
  ) h
  ORDER BY t.oldest ASC, t.tenant_id ASC
  LIMIT CAST(:limit AS integer)
)
UPDATE queue_entries q
SET state = 'CLAIMED',
    claim_owner = :owner,
    claim_expires_at = now() + make_interval(secs => CAST(:lease AS double precision))
FROM heads
WHERE q.id = heads.id
RETURNING q.id, q.task_id, q.tenant_id, q.priority, q.deadline,
          q.queued_at, q.enqueue_seq, q.est_cpu, q.est_mem_gb, q.run_after
"""
).bindparams(bindparam("exclude", type_=ARRAY(Text)))

# P0-1: the CAS and the follow-up domain upsert must share one clock.  The
# returned ``updated_at`` is the database-generated value and becomes the
# task's ``updated_at`` before saving.
CAS_TASK_SQL = text(
    """
UPDATE tasks
SET state = :to_state, updated_at = now(), version = version + 1,
    lease_owner = COALESCE(CAST(:lease_owner AS text), lease_owner),
    lease_epoch = lease_epoch
      + CASE WHEN CAST(:lease_owner AS text) IS NULL THEN 0 ELSE 1 END,
    lease_expires_at = CASE WHEN CAST(:lease_owner AS text) IS NULL
      THEN lease_expires_at
      ELSE now() + make_interval(secs => 60) END
WHERE id = :task_id
  AND state = :expected_state
  AND updated_at <= GREATEST(now(), CAST(:now AS timestamptz))
  AND (
    CAST(:lease_owner AS text) IS NULL
    OR lease_owner IS NULL
    OR lease_owner = CAST(:lease_owner AS text)
    OR lease_expires_at IS NULL
    OR lease_expires_at < now()
  )
RETURNING updated_at
"""
)

COUNT_ACTIVE_SQL = text(
    """
SELECT count(*)
FROM tasks
WHERE tenant_id = :tenant_id
  AND state IN ('RUNNING', 'ADMITTED')
"""
)

# P2-7: one round trip for every admitted tenant instead of N single counts.
COUNT_ACTIVE_BY_TENANT_SQL = text(
    """
SELECT tenant_id, count(*) AS active
FROM tasks
WHERE tenant_id = ANY(CAST(:tenant_ids AS text[]))
  AND state IN ('RUNNING', 'ADMITTED')
GROUP BY tenant_id
"""
).bindparams(bindparam("tenant_ids", type_=ARRAY(Text)))

COUNT_RUNNING_BY_TENANT_SQL = text(
    """
SELECT tenant_id, count(*) AS active
FROM tasks
WHERE tenant_id = ANY(CAST(:tenant_ids AS text[]))
  AND state = 'RUNNING'
GROUP BY tenant_id
"""
).bindparams(bindparam("tenant_ids", type_=ARRAY(Text)))

TASK_COLUMNS = """
       id, tenant_id, owner_uid, task_type, title, params, priority, deadline,
       idempotency_key, state, attempts, max_attempts, checkpoint_uri,
       checkpoint_step, result_uri, error, est_cpu, est_mem_gb, est_duration_s,
       tokens_used, cpu_seconds, created_at, updated_at, queued_at, started_at,
       finished_at
"""

# P2-7: batch fetch of the candidate tasks (avoids one ``get`` per candidate).
TASKS_BY_IDS_SQL = text(
    f"""
SELECT{TASK_COLUMNS}
FROM tasks
WHERE id = ANY(CAST(:task_ids AS text[]))
"""
).bindparams(bindparam("task_ids", type_=ARRAY(Text)))

# P1-8: per-tenant usage for the current day in one aggregate query.
# P1-7: per-org-unit usage aggregated in PG (no 100k-row process-side scan).
UNIT_USAGE_SQL = text(
    """
SELECT org_unit_id,
       count(*) FILTER (
         WHERE state IN ('QUEUED', 'ADMITTED', 'RUNNING', 'CHECKPOINTED')
       ) AS concurrent,
       COALESCE(
         sum(cpu_seconds) FILTER (
           WHERE updated_at >= CAST(:day_start AS timestamptz)
         ), 0) AS cpu_seconds,
       COALESCE(
         sum(tokens_used) FILTER (
           WHERE updated_at >= CAST(:day_start AS timestamptz)
         ), 0) AS tokens
FROM tasks
WHERE org_unit_id IS NOT NULL
GROUP BY org_unit_id
"""
)

TENANT_USAGE_SQL = text(
    """
SELECT tenant_id,
       COALESCE(sum(cpu_seconds), 0) AS cpu_seconds,
       COALESCE(sum(tokens_used), 0) AS tokens
FROM tasks
WHERE tenant_id = ANY(CAST(:tenant_ids AS text[]))
  AND updated_at >= CAST(:day_start AS timestamptz)
GROUP BY tenant_id
"""
).bindparams(bindparam("tenant_ids", type_=ARRAY(Text)))

# Predicate query: an expiring task must not hide behind the first list page.
LIST_EXPIRED_SQL = text(
    f"""
SELECT{TASK_COLUMNS}
FROM tasks
WHERE state = 'QUEUED'
  AND deadline IS NOT NULL
  AND deadline < :now
ORDER BY deadline ASC, id ASC
LIMIT :limit
"""
)