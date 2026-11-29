"""Named SQL statements for the PG queue (Spec 01 section 2.7)."""

from __future__ import annotations

from sqlalchemy import Text, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY

__all__ = [
    "AUDIT_LOCK_SQL",
    "DEQUEUE_FILL_SQL",
    "DEQUEUE_HEADS_SQL",
    "DEPTH_SQL",
    "POSITION_SQL",
    "POSITION_TENANT_SQL",
    "RECLAIM_SQL",
]

_RETURNING = """
RETURNING q.id, q.task_id, q.tenant_id, q.priority, q.deadline,
          q.queued_at, q.enqueue_seq, q.est_cpu, q.est_mem_gb, q.run_after
"""

# Phase 1: one head per active tenant so quiet tenants enter DRF.
DEQUEUE_HEADS_SQL = text(
    f"""
WITH active_tenants AS (
  SELECT DISTINCT q.tenant_id
  FROM queue_entries q
  WHERE q.state = 'QUEUED'
    AND q.run_after <= now()
    AND q.tenant_id <> ALL(CAST(:exclude AS text[]))
),
heads AS (
  SELECT h.id
  FROM active_tenants t
  CROSS JOIN LATERAL (
    SELECT q.id, q.priority, q.queued_at
    FROM queue_entries q
    WHERE q.tenant_id = t.tenant_id
      AND q.state = 'QUEUED'
      AND q.run_after <= now()
    ORDER BY q.priority DESC, q.queued_at ASC, q.id ASC
    FOR UPDATE SKIP LOCKED
    LIMIT 1
  ) h
  ORDER BY h.priority DESC, h.queued_at ASC, h.id ASC
  LIMIT CAST(:limit AS integer)
)
UPDATE queue_entries q
SET state = 'CLAIMED',
    claim_owner = :owner,
    claim_expires_at = now() + make_interval(secs => CAST(:lease AS double precision))
FROM heads
WHERE q.id = heads.id
{_RETURNING}
"""
).bindparams(bindparam("exclude", type_=ARRAY(Text)))

# Phase 2: global fit by urgency, excluding already-claimed rows.
DEQUEUE_FILL_SQL = text(
    f"""
WITH picked AS (
  SELECT q.id
  FROM queue_entries q
  WHERE q.state = 'QUEUED'
    AND q.run_after <= now()
    AND q.tenant_id <> ALL(CAST(:exclude AS text[]))
  ORDER BY q.priority DESC, q.queued_at ASC, q.id ASC
  FOR UPDATE SKIP LOCKED
  LIMIT CAST(:limit AS integer)
)
UPDATE queue_entries q
SET state = 'CLAIMED',
    claim_owner = :owner,
    claim_expires_at = now() + make_interval(secs => CAST(:lease AS double precision))
FROM picked
WHERE q.id = picked.id
{_RETURNING}
"""
).bindparams(bindparam("exclude", type_=ARRAY(Text)))

RECLAIM_SQL = text(
    """
UPDATE queue_entries
SET state = 'QUEUED', claim_owner = NULL, claim_expires_at = NULL
WHERE id IN (
  SELECT id FROM queue_entries
  WHERE state = 'CLAIMED' AND claim_expires_at < now()
  FOR UPDATE SKIP LOCKED
  LIMIT 200
)
"""
)

POSITION_SQL = text(
    """
SELECT CASE
  WHEN NOT EXISTS (
    SELECT 1 FROM queue_entries me
    WHERE me.task_id = :task_id
      AND me.state = 'QUEUED'
      AND me.run_after <= now()
  ) THEN 0
  ELSE (
    SELECT count(*) + 1
    FROM queue_entries q
    JOIN queue_entries me ON me.task_id = :task_id
    WHERE me.state = 'QUEUED'
      AND me.run_after <= now()
      AND q.state = 'QUEUED'
      AND q.run_after <= now()
      AND (q.priority > me.priority
        OR (q.priority = me.priority AND q.queued_at < me.queued_at)
        OR (q.priority = me.priority AND q.queued_at = me.queued_at AND q.id < me.id))
  )
END
"""
)

POSITION_TENANT_SQL = text(
    """
SELECT CASE
  WHEN NOT EXISTS (
    SELECT 1 FROM queue_entries me
    WHERE me.task_id = :task_id
      AND me.state = 'QUEUED'
      AND me.run_after <= now()
  ) THEN 0
  ELSE (
    SELECT count(*) + 1
    FROM queue_entries q
    JOIN queue_entries me ON me.task_id = :task_id
    WHERE me.state = 'QUEUED'
      AND me.run_after <= now()
      AND q.state = 'QUEUED'
      AND q.run_after <= now()
      AND q.tenant_id = me.tenant_id
      AND (q.priority > me.priority
        OR (q.priority = me.priority AND q.queued_at < me.queued_at)
        OR (q.priority = me.priority AND q.queued_at = me.queued_at AND q.id < me.id))
  )
END
"""
)

DEPTH_SQL = text(
    """
SELECT tenant_id, count(*) AS depth
FROM queue_entries
WHERE state = 'QUEUED'
GROUP BY GROUPING SETS ((tenant_id), ())
"""
)

AUDIT_LOCK_SQL = text("SELECT pg_advisory_xact_lock(hashtext('tidal:audit'))")