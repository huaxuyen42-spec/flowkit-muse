"""Background Google Vids poll for auto-switch batches (Issue #8 point 3).

The dashboard button is not the only caller of `poll_batch`: this loop keeps a
batch moving while no page is open. Its scope is deliberately narrow — only a
HYBRID, materialized batch whose `auto_switch_on_quota` is ON and that still
holds a pollable Vids task or an active switch decision.

It reuses the SAME `poll_batch` the button calls, so there is no second
dispatcher: the loop itself never creates, resubmits or rebinds a task. Two
guards keep polls from overlapping: the pipeline's per-batch poll guard (shared
with the endpoint) and this loop's own in-flight set; a user turn that holds
`pipeline._ACTIVE_BATCHES` is skipped until it ends. After a restart the loop
simply resumes polling and the durable ledger / UNIQUE constraints keep a
switch step from being applied twice.
"""
import asyncio
import logging

from agent.db import schema
from agent.db.production import _rows

logger = logging.getLogger(__name__)

ACTIVE_DECISIONS = ('PENDING', 'WAITING_TURN', 'WAITING_ACCOUNT')


async def enabled_batch_ids():
    """Batches the background poll owns right now.

    A stored task is pollable when it is SUBMITTED, or PENDING/UNKNOWN with a
    known LAB task id (a submit that never got an id has nothing to ask the
    LAB about). A freshly FAILED quota task without a decision row is included
    so a quota hit that lands while the dashboard is closed still opens its
    durable decision. Active switch decisions are polled because the LAB
    profile state is what lets them advance."""
    async with schema._db_lock:
        db = await schema.get_db()
        rows = await _rows(db, """SELECT b.id FROM production_input_batch b
            JOIN production_vids_batch_setting s ON s.batch_id=b.id
            WHERE s.auto_switch_on_quota=1 AND b.review_mode='HYBRID'
              AND b.materialized_at IS NOT NULL
              AND (
                EXISTS (SELECT 1 FROM production_vids_task t
                        JOIN production_input_batch_item i ON i.job_id=t.job_id
                        WHERE i.input_batch_id=b.id
                          AND (t.status='SUBMITTED'
                               OR (t.status IN ('PENDING','UNKNOWN') AND t.lab_task_id IS NOT NULL)))
                OR EXISTS (SELECT 1 FROM production_vids_task t
                           JOIN production_input_batch_item i ON i.job_id=t.job_id
                           WHERE i.input_batch_id=b.id AND t.status='FAILED'
                             AND t.error_code='VIDS_GENERATION_LIMIT'
                             AND t.submission_state='NOT_SUBMITTED'
                             AND NOT EXISTS (SELECT 1 FROM production_vids_switch w
                                             WHERE w.source_attempt_id=t.attempt_id))
                OR EXISTS (SELECT 1 FROM production_vids_switch w
                           WHERE w.batch_id=b.id AND w.status IN ('PENDING','WAITING_TURN','WAITING_ACCOUNT'))
              )
            ORDER BY b.id""")
    return [row['id'] for row in rows]


class VidsBackgroundPoller:
    def __init__(self, interval=15.0):
        self.interval = interval
        self._stop = asyncio.Event()
        self._inflight = set()

    def request_shutdown(self):
        self._stop.set()

    async def start(self):
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception:
                logger.exception('Background Vids poll interrupted; persisted progress is kept')
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                pass

    async def poll_batch(self, batch_id):
        from agent.db import production_vids_pipeline as pipeline
        # A running user turn owns the batch; the pipeline's poll guard covers
        # the dashboard button, the in-flight set covers this loop itself.
        if batch_id in self._inflight or batch_id in pipeline._ACTIVE_BATCHES:
            return None
        self._inflight.add(batch_id)
        try:
            return await pipeline.poll_batch(batch_id)
        finally:
            self._inflight.discard(batch_id)

    async def tick(self):
        for batch_id in await enabled_batch_ids():
            if self._stop.is_set():
                break
            try:
                await self.poll_batch(batch_id)
            except Exception:
                logger.exception('Background Vids poll failed: batch=%s', batch_id[:8])
