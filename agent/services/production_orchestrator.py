"""DB-driven coordinator. Only the existing worker performs image/video generation."""
import asyncio
import base64
import logging
from pathlib import Path

from agent.config import BASE_DIR, USE_BATCH_RPC
from agent.db import production, production_workflow as workflow
from agent.sdk.services.operations import _build_video_prompt
from agent.services.flow_client import get_flow_client
from agent.services import flow_binding
from agent.services.flow_target import target_scope
from agent.worker._parsing import _is_error, _is_uuid

logger = logging.getLogger(__name__)


def _read_reference(local_path):
    path = Path(local_path)
    if not path.is_absolute():
        path = BASE_DIR / path
    # Windows registry MIME mappings can omit .webp entirely.
    mime = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png',
            '.webp': 'image/webp'}.get(path.suffix.lower())
    if mime not in ('image/png', 'image/jpeg', 'image/webp'):
        raise ValueError('Use a PNG, JPEG or WebP reference image.')
    if not path.is_file() or path.stat().st_size > 20 * 1024 * 1024:
        raise ValueError('Reference must be an existing image file no larger than 20 MB.')
    raw = path.read_bytes()
    if not raw:
        raise ValueError('Reference image is empty.')
    return base64.b64encode(raw).decode('ascii'), mime, path.name


class ProductionOrchestrator:
    def __init__(self, client=None, interval=5.0, rate_limiter=None):
        self.client = client if client is not None else get_flow_client()
        self.interval = interval
        self.rate_limiter = rate_limiter
        self._shutdown = asyncio.Event()

    def request_shutdown(self):
        self._shutdown.set()

    async def start(self):
        from agent.db import production_retarget
        try:
            # An UPLOADING media row can only be an orphan of a previous process.
            await production_retarget.reclaim_orphans()
        except Exception:
            logger.exception('Retarget media orphan reclaim interrupted; persisted state will be revisited')
        while not self._shutdown.is_set():
            try:
                await self.tick()
            except Exception:
                logger.exception('Production reconciliation interrupted; persisted progress will be revisited')
            try:
                await asyncio.wait_for(self._shutdown.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                pass

    async def tick(self):
        # Share preflight discovery; uploads recheck after waiting for a slot.
        tabs = flow_binding.Tabs(self.client)
        from agent.db import production_retarget
        try:
            # Durable media preparation for an in-flight target switch. One row
            # per tick; every upload is idempotent and never a generation.
            await production_retarget.prepare_tick(self.client)
        except Exception:
            logger.exception('Retarget media preparation interrupted; persisted state will be revisited')
        for job_id in await workflow.runnable_ids():
            if self._shutdown.is_set():
                break
            job = await production.get_job(job_id)
            if job is None:  # A verified inactive job may have been deleted since the snapshot.
                continue
            from agent.services.muse_image import LOCAL_PROJECT_ID
            if job['flowkit_project_id'] == LOCAL_PROJECT_ID and job['current_stage'] != 'FINALIZING':
                continue
            target = job.get('flow_target')
            try:
                # A reconnect invalidates the frozen tab/connection pair; adopt the
                # verified tab for the SAME project, or hold. Never fall back to
                # unbound routing: the extension would pick any open Flow tab.
                target = await flow_binding.resolve_job(self.client, job, target, tabs=tabs)
            except flow_binding.FlowBindingError as exc:
                if job['current_stage'] == 'FINALIZING':
                    # Local finalization (verified local clips + ffmpeg) may run
                    # without a binding, but every Flow RPC on that path is refused
                    # downstream instead of borrowing whichever tab is open.
                    logger.warning('Job %s finalizes without a verified target: %s', job_id[:8], exc)
                    target = None
                else:
                    logger.warning('Job %s held on Flow target: %s', job_id[:8], exc)
                    # A FAILED job keeps its recorded failure; only an active job
                    # is moved to WAITING_CONNECTION for the next tick to retry.
                    if job['status'] != 'FAILED':
                        await workflow.hold_for_binding(job_id, str(exc))
                    continue
            with target_scope(target):
                if job['current_stage'] == 'FINALIZING':
                    if job['status'] == 'FINALIZING' or (job['status'] == 'WAITING_CONNECTION' and self.client.connected):
                        from agent.services.production_finalize import finalize_job
                        await finalize_job(job_id, self.client, require_bound=target is None)
                    continue
                effective = {clip['id']: await _build_video_prompt(clip['prompt'], {}, job['flowkit_project_id'])
                             for clip in job['clips']}
                connected = self.client.connected and self.client.ws_stats.get('flow_url_supported') is not False
                action = await workflow.reconcile(job_id, connected=connected,
                                                   batch=USE_BATCH_RPC, effective_prompts=effective)
                if action:
                    await self._upload(action)

    async def _upload(self, action):
        from agent.services.production_lifecycle import writer
        async with writer(action['job_id']) as allowed:
            if allowed: await self._upload_live(action)

    async def _upload_live(self, action):
        from agent.db.production_phased_pause import IMAGE_PAUSED, image_dispatch
        try:
            encoded, mime, name = await asyncio.to_thread(_read_reference, action['local_path'])
        except (OSError, ValueError):
            await workflow.finish_upload(action, error='Cannot read the reference. Use a local PNG, JPEG or WebP image up to 20 MB.')
            return
        if self.rate_limiter is None:
            # Same limiter as the generation worker: uploads also obey its cooldown/slots.
            from agent.worker.processor import get_worker_controller
            self.rate_limiter = get_worker_controller().api_slot
        try:
            async with self.rate_limiter():
                if not self.client.connected:
                    # Claimed, but not sent. Release the claim so reconnect can safely try once.
                    await workflow.release_unsent_upload(action)
                    return
                job = await production.get_job(action['job_id'])
                if job is None:
                    return
                try:
                    # The tick snapshot can go stale while the shared slot is busy.
                    target = await flow_binding.resolve_job(self.client, job, job.get('flow_target'),
                                                            project_id=action['project_id'])
                except flow_binding.FlowBindingError as exc:
                    await workflow.release_unsent_upload(action)
                    await workflow.hold_for_binding(action['job_id'], str(exc))
                    return
                with target_scope(target), image_dispatch(action['job_id'] if action['preparing_image'] else None):
                    result = await self.client.upload_image(encoded, mime_type=mime,
                        project_id=action['project_id'], file_name=name)
        except asyncio.CancelledError:
            # The persisted PROCESSING upload is intentionally held after a restart.
            raise
        except Exception:
            await workflow.finish_upload(action, uncertain=True)
            return
        media_id = result.get('_mediaId')
        if not _is_error(result) and _is_uuid(media_id or ''):
            await workflow.finish_upload(action, media_id=media_id)
        elif result.get('error') == IMAGE_PAUSED or workflow.rejected_before_send(result):
            await workflow.release_unsent_upload(action)
        else:
            # Persist an allowlisted diagnostic, never an RPC payload/token.
            message = str(result.get('error') or '').upper()
            code = next((code for code in (
                'CAPTCHA_FAILED', 'CAPTCHA_TIMEOUT', 'PERMISSION_DENIED',
                'INVALID_ARGUMENT', 'RESOURCE_EXHAUSTED', 'TIMEOUT',
            ) if code in message), 'UNCONFIRMED_RESPONSE')
            logger.warning('Production reference upload unconfirmed: job=%s code=%s', action['job_id'], code)
            await workflow.finish_upload(action, uncertain=True,
                error=f'Reference upload unconfirmed ({code}). {workflow.UNKNOWN}')
