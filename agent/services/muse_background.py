"""Background loop for Flow x Muse batches.

Every interval it ticks each running Muse batch (poll + fill free account
slots) and keeps polling paused batches that still have open tasks, so
results land even while no dashboard page is open. Persisted progress is
never reset on errors; a failed tick is logged and retried next interval.
"""
import asyncio
import logging

logger = logging.getLogger(__name__)


class MuseBackgroundScheduler:
    def __init__(self, interval=10.0):
        self.interval = interval
        self._stop = asyncio.Event()

    def request_shutdown(self):
        self._stop.set()

    async def start(self):
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception:
                logger.exception('Background Muse tick interrupted; persisted progress is kept')
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                pass

    async def tick(self):
        from agent.services import muse_image
        if muse_image.enabled():
            from agent.db import production_muse_image
            try:
                await production_muse_image.tick()
            except Exception:
                logger.warning('Muse image tick failed; saved tasks will be polled again')
        from agent.db import production_muse_scheduler as scheduler
        for batch_id in await scheduler.active_batch_ids():
            if self._stop.is_set():
                break
            try:
                await scheduler.tick(batch_id)
            except Exception:
                logger.exception('Background Muse tick failed: batch=%s', batch_id[:8])
