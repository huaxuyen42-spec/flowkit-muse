"""Background worker — processes pending requests via Chrome extension.

Thin dispatcher: picks up PENDING requests, delegates to OperationService
for actual API work, handles status transitions + retry + scene updates.
"""
import asyncio
from contextvars import ContextVar
import base64
import json
import logging
import time
from contextlib import asynccontextmanager, AsyncExitStack

from agent.db import production_workflow
from agent.services import production_evidence, render_gate, flow_binding, manual_image_acceptance, live_dispatch_safety

import aiohttp

from agent.db import crud
from agent.services.flow_client import get_flow_client
from agent.services.flow_target import target_scope, target_value, check_project
from agent.services.event_bus import event_bus
from agent.config import POLL_INTERVAL, MAX_RETRIES, API_COOLDOWN, MAX_CONCURRENT_REQUESTS
from agent.services.flow_batch import INGREDIENTS_MODELS
from agent.worker._parsing import _is_error
from agent.sdk.services.result_handler import parse_result, apply_scene_result, apply_character_result

logger = logging.getLogger(__name__)

_API_CALL_TYPES = {"GENERATE_IMAGE", "REGENERATE_IMAGE", "EDIT_IMAGE",
                   "GENERATE_VIDEO", "REGENERATE_VIDEO", "GENERATE_VIDEO_REFS", "UPSCALE_VIDEO",
                   "GENERATE_CHARACTER_IMAGE", "REGENERATE_CHARACTER_IMAGE",
                   "EDIT_CHARACTER_IMAGE"}

_TYPE_PRIORITY = {
    "GENERATE_CHARACTER_IMAGE": 0, "REGENERATE_CHARACTER_IMAGE": 0, "EDIT_CHARACTER_IMAGE": 0,
    "GENERATE_IMAGE": 1, "REGENERATE_IMAGE": 1, "EDIT_IMAGE": 1,
    "GENERATE_VIDEO": 2, "REGENERATE_VIDEO": 2, "GENERATE_VIDEO_REFS": 2,
    "UPSCALE_VIDEO": 3,
}


class APIRateLimiter:
    """Enforces max concurrent requests AND minimum gap between API calls."""
    def __init__(self, max_concurrent: int, cooldown_seconds: float):
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._cooldown = cooldown_seconds
        self._last_call = 0.0
        self._gate = asyncio.Lock()

    async def acquire(self):
        await self._semaphore.acquire()
        try:
            async with self._gate:
                elapsed = time.monotonic() - self._last_call
                if elapsed < self._cooldown:
                    await asyncio.sleep(self._cooldown - elapsed)
                self._last_call = time.monotonic()
        except BaseException:
            self._semaphore.release()
            raise

    def release(self):
        self._semaphore.release()


_claimed_worker_ids: ContextVar[set[str] | None] = ContextVar('claimed_worker_ids', default=None)


class WorkerController:
    """Controls the background worker loop with rate limiting and graceful shutdown."""

    def __init__(self):
        self._shutdown = asyncio.Event()
        self._active_ids: set[str] = set()
        self._rate_limiter = APIRateLimiter(MAX_CONCURRENT_REQUESTS, API_COOLDOWN)
        self._deferred: dict[str, float] = {}  # rid -> defer_until timestamp
        self._retry_after: dict[str, float] = {}  # rid -> retry_after timestamp

    @property
    def active_count(self) -> int:
        """Number of currently active requests."""
        return len(self._active_ids)

    async def start(self):
        """Start the worker loop."""
        if not manual_image_acceptance.ENABLED and not live_dispatch_safety.ENABLED:
            await self._cleanup_stale_processing()
        await self._run_loop()

    def request_shutdown(self):
        """Signal the worker to stop after current tasks drain."""
        self._shutdown.set()

    async def drain(self, timeout: float = 30.0):
        """Wait until all active tasks complete, with timeout."""
        deadline = time.monotonic() + timeout
        while self._active_ids and time.monotonic() < deadline:
            await asyncio.sleep(0.5)
        if self._active_ids:
            logger.warning("Drain timeout: %d tasks still active after %.0fs", len(self._active_ids), timeout)

    async def _cleanup_stale_processing(self):
        """Classify persisted work before the worker selects from the queue."""
        try:
            processing = await crud.list_requests(status="PROCESSING")
            pending = await crud.list_requests(status="PENDING")
            recovered = 0
            reset = 0
            for req in processing + pending:
                if await production_workflow.recover_generation(req):
                    recovered += 1
                    continue
                if req["status"] == "PROCESSING":
                    await crud.update_request(req["id"], status="PENDING",
                                              error_message="reset: stale PROCESSING on startup")
                    logger.warning("Stale request reset: %s type=%s", req["id"][:8], req.get("type"))
                    reset += 1
            if reset:
                logger.info("Cleaned up %d stale PROCESSING requests", reset)
            if recovered:
                logger.info("Recovered %d production requests with preserved evidence", recovered)
        except Exception as e:
            logger.warning("Could not clean up stale requests: %s", e)

    async def _run_loop(self):
        client = get_flow_client()

        while not self._shutdown.is_set():
            try:
                if not client.connected:
                    await asyncio.sleep(POLL_INTERVAL)
                    continue

                # Deadlines must still be scanned when all render slots are busy.
                # This only enqueues; ordinary worker capacity controls dispatch.
                try:
                    from agent.db.production_auto_retry import scan as _auto_retry_scan
                    if not manual_image_acceptance.ENABLED and not live_dispatch_safety.ENABLED:
                        await _auto_retry_scan()
                except Exception as e:
                    logger.debug("Auto-retry scan skipped: %s", e)

                now = time.time()
                slots_available = MAX_CONCURRENT_REQUESTS - len(self._active_ids)
                if slots_available <= 0:
                    await asyncio.sleep(POLL_INTERVAL)
                    continue

                # Exclude cooldowns before slicing the priority queue; otherwise
                # deferred head entries can starve ready work behind them.
                self._deferred = {k: v for k, v in self._deferred.items() if v > now}
                self._retry_after = {k: v for k, v in self._retry_after.items() if v > now}
                pending = await crud.list_actionable_requests(
                    exclude_ids=self._active_ids | self._deferred.keys() | self._retry_after.keys(),
                    limit=slots_available,
                )

                pending_count = len(pending)
                await event_bus.emit("worker_tick", {
                    "active": len(self._active_ids),
                    "slots": slots_available,
                    "pending": pending_count,
                })

                if pending:
                    logger.info("Worker: %d actionable, %d active, %d slots",
                                len(pending), len(self._active_ids), slots_available)

                for req in pending:
                    if slots_available <= 0:
                        break
                    rid = req["id"]

                    # Skip in-flight
                    if rid in self._active_ids:
                        continue

                    # Skip recently deferred (prereq or retry cooldown)
                    if rid in self._deferred and self._deferred[rid] > now:
                        continue
                    self._deferred.pop(rid, None)

                    # Skip if retry backoff not elapsed
                    if rid in self._retry_after and self._retry_after[rid] > now:
                        continue

                    self._active_ids.add(rid)
                    slots_available -= 1
                    asyncio.create_task(self._run_one(req))

            except Exception as e:
                logger.exception("Worker loop error: %s", e)

            await asyncio.sleep(POLL_INTERVAL)

    @asynccontextmanager
    async def api_slot(self):
        """Share queue throttling with production reference uploads."""
        await self._rate_limiter.acquire()
        try:
            yield
        finally:
            self._rate_limiter.release()

    async def _run_one(self, req: dict):
        rid = req["id"]
        token = _claimed_worker_ids.set(self._active_ids)
        try:
            await self._rate_limiter.acquire()
            try:
                await _process_one(req, self._deferred, self._retry_after)
            finally:
                self._rate_limiter.release()
        finally:
            self._active_ids.discard(rid)
            _claimed_worker_ids.reset(token)


async def _prerequisites_met(req: dict, orientation: str) -> bool:
    """Check if prerequisites are ready. Returns False to defer (stay PENDING)."""
    req_type = req.get("type", "")
    if req_type == 'GENERATE_VIDEO' and req.get('video_model_key') in INGREDIENTS_MODELS:
        return True  # Frozen source is validated at claim/dispatch, never read from a mutable scene.
    prefix = "vertical" if orientation == "VERTICAL" else "horizontal"

    # Video gen needs scene image to be ready; upscale needs video to be ready
    if req_type in ("GENERATE_VIDEO", "REGENERATE_VIDEO", "GENERATE_VIDEO_REFS", "UPSCALE_VIDEO"):
        scene = await crud.get_scene(req.get("scene_id"))
        if not scene:
            return True  # let _dispatch handle "scene not found"
        if req_type in ("GENERATE_VIDEO", "REGENERATE_VIDEO", "GENERATE_VIDEO_REFS"):
            if not scene.get(f"{prefix}_image_media_id"):
                logger.info("VIDEO prereq deferred: scene=%s no %s_image_media_id", req.get("scene_id","")[:12], prefix)
                return False
        elif req_type == "UPSCALE_VIDEO":
            if not scene.get(f"{prefix}_video_media_id"):
                logger.info("UPSCALE prereq deferred: scene=%s no %s_video_media_id", req.get("scene_id","")[:12], prefix)
                return False

    # Edit requests need source media (own image or parent's for INSERT scenes)
    if req_type in ("EDIT_IMAGE", "EDIT_CHARACTER_IMAGE"):
        if not req.get("source_media_id"):
            if req_type == "EDIT_CHARACTER_IMAGE":
                char = await crud.get_character(req.get("character_id"))
                if not char or not char.get("media_id"):
                    return False
            elif req_type == "EDIT_IMAGE":
                scene = await crud.get_scene(req.get("scene_id"))
                if not scene:
                    return True  # let _dispatch handle
                # CONTINUATION scenes always use parent's image as source
                src = None
                if scene.get("parent_scene_id"):
                    parent = await crud.get_scene(scene["parent_scene_id"])
                    src = parent.get(f"{prefix}_image_media_id") if parent else None
                if not src:
                    src = scene.get(f"{prefix}_image_media_id")
                logger.info("EDIT_IMAGE prereq: scene=%s src=%s parent=%s", req.get("scene_id","")[:12], src, scene.get("parent_scene_id","")[:12] if scene.get("parent_scene_id") else "none")
                if not src:
                    return False

    return True


async def _resolve_orientation(req: dict) -> str:
    """Resolve orientation from request, falling back to video table, then VERTICAL."""
    orient = req.get("orientation")
    if orient:
        return orient
    vid = req.get("video_id")
    if vid:
        video = await crud.get_video(vid)
        if video and video.get("orientation"):
            return video["orientation"]
    return "VERTICAL"


@production_evidence.production_video
async def _process_one(req: dict, deferred: dict = None, retry_after: dict = None):
    if live_dispatch_safety.ENABLED and not await live_dispatch_safety.admitted(req['id']):
        return
    from agent.services.production_lifecycle import writer, fenced
    from agent.db import schema, production
    async with schema._db_lock:
        db=await schema.get_db()
        if not await manual_image_acceptance.allowed(db, req):
            return
        if await fenced(db,'REQUEST',req['id']): return
        # Checked before any binding lookup, so the brake does not depend on
        # flow_target, review_mode or independent_generation - the three things
        # that made the incident dispatch possible. Read-only work (an operation
        # this request already owns, or poll-only verification) is not a
        # submission and keeps flowing. The write happens outside the lock and
        # only for a request that is not fenced, exactly like the gate below.
        brake = render_gate.submit_is_new(req) and render_gate.enabled()
        owners=await production._rows(db,'''SELECT job_id FROM production_attempt WHERE request_id=?
            UNION SELECT job_id FROM production_clip WHERE current_request_id=?
            UNION SELECT id AS job_id FROM production_job WHERE flowkit_video_id=(SELECT video_id FROM request WHERE id=?)
            ORDER BY job_id''',(req['id'],req['id'],req['id']))
    if brake:
        logger.warning("Request %s blocked: video render brake is on", req['id'][:8])
        await crud.update_request(req['id'], status='PENDING',
                                  error_message=render_gate.MESSAGE)
        if deferred is not None:
            deferred[req['id']] = time.time() + render_gate.RETRY_SECONDS
        return
    async with AsyncExitStack() as leases:
        for owner in owners:
            if not await leases.enter_async_context(writer(owner['job_id'])): return
        bindings = []
        tabs = None
        for owner in owners:
            job = await production.get_job(owner['job_id'])
            attempt = next((a for a in job['attempts'] if a['request_id'] == req['id']
                            and a['stage'] in ('GENERATING_CLIPS', 'GENERATING_IMAGE')), None)
            candidate = next((a for a in job['assets'] if attempt
                              and a['id'] == attempt['output_asset_id']), None)
            target = (candidate['metadata'].get('manual_regenerate_target') if candidate else None)
            if target is None and attempt is not None:
                # Per-attempt snapshot: an attempt created before a batch target
                # switch must keep dispatching to the project it was queued for.
                target = target_value(attempt.get('flow_target'))
            if target is None:
                target = job.get('flow_target')
            # The request captured its own project at queue time; a batch switch
            # changes the job's project, never this request's mapping.
            project_id = req.get('project_id') or job['flowkit_project_id']
            client = get_flow_client()
            tabs = tabs or flow_binding.Tabs(client)
            try:
                # The persisted binding (per-request manual target OR the job's
                # frozen flow_target) dies with an extension reconnect or a tab
                # recreate. Adopt the verified tab for the SAME project, otherwise
                # fail closed: dispatching without a target lets the extension pick
                # any open Flow tab, which is how a request landed in another
                # project during the 2026-10-27 incident. Nothing is submitted here.
                # After a batch target switch the job's project is the NEW one
                # while an older attempt still owns the target it was queued for:
                # that attempt resolves (and is checked below) against its own
                # request project and is never re-persisted as the job's binding.
                frozen = target_value(job.get('flow_target'))
                adopt = target is None or target_value(target) == frozen
                target = await flow_binding.resolve_job(
                    client, job, target, tabs=tabs, project_id=project_id, adopt=adopt)
            except flow_binding.FlowBindingError as exc:
                # An operation this request already owns keeps its id and may be
                # polled read-only on the verified live tab even when that binding
                # could not be persisted. A NEW submission is never allowed on an
                # unproven stored binding, and nothing is submitted here.
                resuming = bool(req.get('request_id') or req.get('verification_started_at'))
                if exc.code == 'FLOW_TARGET_PERSIST_FAILED' and resuming and exc.target is not None:
                    logger.warning('Request %s keeps polling its existing operation on the verified '
                                   'tab; the binding is not persisted: %s', req['id'][:8], exc)
                    target = exc.target
                else:
                    logger.warning('Request %s held on Flow target: %s', req['id'][:8], exc)
                    await production_workflow.record_binding_wait(req['id'], str(exc))
                    if deferred is not None:
                        deferred[req['id']] = time.time() + 30
                    return
            bindings.append(check_project(target, project_id))
        if len(bindings) > 1 and any(value != bindings[0] for value in bindings):
            raise ValueError('FLOW_TARGET_AMBIGUOUS_JOB')
        with target_scope(bindings[0] if bindings else None):
            await _process_one_live(req,deferred,retry_after)


async def _process_one_live(req, deferred=None, retry_after=None):
    rid, req_type = req["id"], req["type"]
    # A stale queue snapshot must not copy a newer scene's output onto history
    # through the already-completed shortcut (which precedes claim_generation).
    from agent.db import schema
    async with schema._db_lock:
        db = await schema.get_db()
        owner = await production_workflow._owner(db, rid)
        if owner and await production_workflow._retired_generation(db, owner):
            return
    orientation = await _resolve_orientation(req)

    if not owner and await _is_already_completed(req, orientation):
        logger.info("Request %s skipped — already COMPLETED", rid[:8])
        # Copy existing result data from scene/character onto the request record
        skip_kwargs = {"status": "COMPLETED", "error_message": "skipped: already completed"}
        prefix = "vertical" if orientation == "VERTICAL" else "horizontal"
        if req_type in ("GENERATE_CHARACTER_IMAGE", "REGENERATE_CHARACTER_IMAGE", "EDIT_CHARACTER_IMAGE"):
            char = await crud.get_character(req.get("character_id"))
            if char:
                skip_kwargs["media_id"] = char.get("media_id")
                skip_kwargs["output_url"] = char.get("image_url")
        else:
            scene = await crud.get_scene(req.get("scene_id"))
            if scene:
                if req_type == "GENERATE_IMAGE":
                    skip_kwargs["media_id"] = scene.get(f"{prefix}_image_media_id")
                    skip_kwargs["output_url"] = scene.get(f"{prefix}_image_url")
                elif req_type in ("GENERATE_VIDEO", "REGENERATE_VIDEO", "GENERATE_VIDEO_REFS"):
                    skip_kwargs["media_id"] = scene.get(f"{prefix}_video_media_id")
                    skip_kwargs["output_url"] = scene.get(f"{prefix}_video_url")
                elif req_type == "UPSCALE_VIDEO":
                    skip_kwargs["media_id"] = scene.get(f"{prefix}_upscale_media_id")
                    skip_kwargs["output_url"] = scene.get(f"{prefix}_upscale_url")
        await crud.update_request(rid, **skip_kwargs)
        return

    # Check prerequisites before dispatching — don't burn retries on missing deps
    if not await _prerequisites_met(req, orientation):
        if deferred is not None:
            deferred[rid] = time.time() + 30  # defer 30s before rechecking
        return

    owned = await production_workflow.claim_generation(rid, active_request_ids=_claimed_worker_ids.get() or ())
    if owned is False:
        return
    if owned is True:
        # Race with a batch target switch that committed after the claim: no RPC
        # has been issued yet, so close this turn as unsent instead of sending a
        # render to the old (possibly exhausted) account.
        from agent.db import production_retarget
        async with schema._db_lock:
            db = await schema.get_db()
            owner = await production_workflow._owner(db, rid)
            held = bool(owner and await production_retarget.blocked(db, owner['job_id']))
        if held:
            await production_workflow.abandon_claim_for_retarget(rid)
            return
    logger.info("Processing request %s type=%s", rid[:8], req_type)
    if owned is None:
        await crud.update_request(rid, status="PROCESSING")
    await event_bus.emit("request_update", {"id": rid, "status": "PROCESSING", "type": req_type})

    try:
        # Production video uses its job's frozen model; everything else keeps the global resolver.
        model = (await production_workflow.video_model_for_request(rid)
                 if owned and req_type == "GENERATE_VIDEO" else None)
        from agent.db.production_phased_pause import image_dispatch
        from agent.db.production_auto_retry import video_retry_dispatch
        image_job = owner['job_id'] if owned and owner and owner['stage'] == 'GENERATING_IMAGE' else None
        with image_dispatch(image_job), video_retry_dispatch(owner if owned else None):
            result = await _dispatch(req, orientation, video_model_key=model)
        if owned and result.get('abandoned'):
            await event_bus.emit('request_update', {'id': rid, 'status': 'FAILED', 'abandoned': True})
            return
        if _is_error(result):
            if owned:
                await production_workflow.generation_failure(rid, result)
            else:
                await _handle_failure(rid, req, result, retry_after)
        else:
            gen_result = parse_result(result, req_type)
            historical = bool(owned and result.get('historical_result'))
            if not historical:
                await crud.update_request(rid, status="COMPLETED", media_id=gen_result.media_id, output_url=gen_result.url)
            if owned:
                meta_patch = {}
                media_list = (result.get("data") or {}).get("media") if isinstance(result.get("data"), dict) else None
                if isinstance(media_list, list) and media_list:
                    gi = (media_list[0].get("image") or {}).get("generatedImage") or {}
                    if gi.get("configWarning"):
                        meta_patch["config_warning"] = gi["configWarning"]
                    if gi.get("actualConfig"):
                        meta_patch["actual_image_config"] = gi["actualConfig"]
                canonical = await production_workflow.generation_success(
                    rid, gen_result.media_id, gen_result.url,
                    **({'historical': True} if historical else {}),
                    **({'metadata_patch': meta_patch} if meta_patch else {}))
            else:
                canonical = True
            if req_type in ("GENERATE_CHARACTER_IMAGE", "REGENERATE_CHARACTER_IMAGE", "EDIT_CHARACTER_IMAGE"):
                char_id = req.get("character_id")
                if char_id:
                    await apply_character_result(char_id, gen_result)
            elif canonical:
                await apply_scene_result(req.get("scene_id"), req_type, orientation, gen_result, request_id=rid)
            await event_bus.emit("request_update", {"id": rid, "status": "COMPLETED"})
            logger.info("Request %s COMPLETED: media=%s", rid[:8], gen_result.media_id[:20] if gen_result.media_id else "?")
    except Exception as e:
        logger.exception("Request %s exception: %s", rid[:8], e)
        await event_bus.emit("request_update", {"id": rid, "status": "FAILED", "error": str(e)})
        if owned:
            await production_workflow.generation_failure(rid, {"error": str(e)})
        else:
            await _handle_failure(rid, req, {"error": str(e)}, retry_after)


@live_dispatch_safety.worker_request
async def _dispatch(req: dict, orientation: str, video_model_key: str | None = None) -> dict:
    """Route request to the appropriate OperationService method."""
    if manual_image_acceptance.ENABLED:
        from agent.db import schema
        async with schema._db_lock:
            if not await manual_image_acceptance.allowed(await schema.get_db(), req, consume=True):
                raise RuntimeError('Request has no manual image acceptance permission in this process.')
    from agent.sdk.services.operations import get_operations
    ops = get_operations()
    req_type, rid = req["type"], req["id"]
    pid = req.get("project_id", "0")

    # Scene-based operations
    if req_type in ("GENERATE_IMAGE", "REGENERATE_IMAGE", "EDIT_IMAGE",
                    "GENERATE_VIDEO", "REGENERATE_VIDEO", "GENERATE_VIDEO_REFS", "UPSCALE_VIDEO"):
        scene = await crud.get_scene(req.get("scene_id"))
        if not scene:
            return {"error": "Scene not found"}
        scene["_project_id"] = pid

        if req_type in ("GENERATE_IMAGE", "REGENERATE_IMAGE"):
            from agent.db.production_workflow import image_config_for_request
            img_model, img_thinking, img_res = await image_config_for_request(rid)
            return await ops.generate_scene_image(
                scene, orientation,
                image_model=img_model, image_thinking=img_thinking, image_resolution=img_res,
            )
        if req_type == "EDIT_IMAGE":
            return await ops.edit_scene_image(scene, orientation, source_media_id=req.get("source_media_id"))
        if req_type in ("GENERATE_VIDEO", "REGENERATE_VIDEO"):
            # Request-local prompt override (phased edit-prompt regenerate); the
            # scene's stored prompt is only the fallback for ordinary requests.
            prompt_override = (req.get("edit_prompt") or "").strip() or None
            if req.get('video_model_key') in INGREDIENTS_MODELS and video_model_key != req['video_model_key']:
                return {'error': 'Ingredients request cannot fall back to I2V'}
            if video_model_key in INGREDIENTS_MODELS:
                if req.get('video_model_key') != video_model_key or not req.get('source_media_id'):
                    return {'error': 'Ingredients request snapshot is missing'}
                return await ops.generate_scene_video(scene, orientation, request_id=rid,
                    video_model_key=video_model_key, prompt_override=prompt_override,
                    ingredient_media_id=req['source_media_id'],
                    ingredient_ref_media_id=req.get('source_ref_media_id'))
            if video_model_key is not None:
                return await ops.generate_scene_video(scene, orientation, request_id=rid,
                                                      video_model_key=video_model_key,
                                                      prompt_override=prompt_override)
            return await ops.generate_scene_video(scene, orientation, request_id=rid,
                                                  prompt_override=prompt_override)
        if req_type == "GENERATE_VIDEO_REFS":
            return await ops.generate_scene_video_refs(scene, orientation, request_id=rid)
        if req_type == "UPSCALE_VIDEO":
            return await ops.upscale_scene_video(scene, orientation, request_id=rid)

    # Character operations
    if req_type in ("GENERATE_CHARACTER_IMAGE", "REGENERATE_CHARACTER_IMAGE", "EDIT_CHARACTER_IMAGE"):
        char = await crud.get_character(req.get("character_id"))
        if not char:
            return {"error": "Character not found"}
        if req_type == "REGENERATE_CHARACTER_IMAGE":
            # Clear existing media so generate_reference_image takes the normal (not fast) path
            await crud.update_character(char["id"], media_id=None, reference_image_url=None)
            char["media_id"] = None
            char["reference_image_url"] = None
            return await ops.generate_reference_image(char, pid)
        if req_type == "EDIT_CHARACTER_IMAGE":
            src = req.get("source_media_id") or char.get("media_id")
            if not src:
                return {"error": "No source image to edit — generate a reference image first"}
            edit_prompt = char.get("image_prompt") or char.get("description", "")
            project = await crud.get_project(pid) if pid != "0" else None
            tier = project.get("user_paygate_tier", "PAYGATE_TIER_ONE") if project else "PAYGATE_TIER_ONE"
            aspect = "IMAGE_ASPECT_RATIO_LANDSCAPE" if char.get("entity_type") in ("location",) else "IMAGE_ASPECT_RATIO_PORTRAIT"
            return await ops._client.edit_image(
                prompt=edit_prompt, source_media_id=src,
                project_id=pid, aspect_ratio=aspect,
                user_paygate_tier=tier,
            )
        return await ops.generate_reference_image(char, pid)

    return {"error": f"Unknown request type: {req_type}"}


async def _reupload_media(url: str, project_id: str) -> str | None:
    """Download image from URL and re-upload to get a fresh media_id."""
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status != 200:
                    logger.warning("Re-upload: failed to download %s (status %d)", url[:60], resp.status)
                    return None
                image_bytes = await resp.read()
                content_type = resp.headers.get("Content-Type", "image/jpeg")

        if not content_type.startswith("image/"):
            logger.warning("Re-upload: unexpected content-type %s from %s", content_type, url[:60])
            return None
        image_b64 = base64.b64encode(image_bytes).decode()
        mime = content_type.split(";")[0].strip()

        client = get_flow_client()
        result = await client.upload_image(image_b64, mime_type=mime, project_id=project_id)
        new_mid = result.get("_mediaId")
        if new_mid:
            logger.info("Re-upload OK: fresh media_id=%s", new_mid[:20])
            return new_mid
        logger.warning("Re-upload: no media_id in response: %s", str(result)[:200])
    except Exception as e:
        logger.warning("Re-upload failed: %s", e)
    return None


async def _recover_entity_not_found(req: dict) -> bool:
    """When Google returns 'entity not found', re-upload the image to get a fresh media_id."""
    req_type = req.get("type", "")
    pid = req.get("project_id", "")
    orientation = await _resolve_orientation(req)
    prefix = "vertical" if orientation == "VERTICAL" else "horizontal"

    # Scene-based requests: re-upload scene image
    if req_type in ("GENERATE_VIDEO", "REGENERATE_VIDEO", "GENERATE_VIDEO_REFS", "UPSCALE_VIDEO"):
        scene = await crud.get_scene(req.get("scene_id"))
        if not scene:
            return False
        url = scene.get(f"{prefix}_image_url")
        if not url:
            return False
        new_mid = await _reupload_media(url, pid)
        if new_mid:
            await crud.update_scene(scene["id"], **{f"{prefix}_image_media_id": new_mid})
            logger.info("Recovered scene %s: new %s_image_media_id=%s", scene["id"][:12], prefix, new_mid[:12])
            return True

    # Character-based requests: re-upload ref image
    if req_type in ("EDIT_CHARACTER_IMAGE",):
        char = await crud.get_character(req.get("character_id"))
        if not char:
            return False
        url = char.get("reference_image_url")
        if not url:
            return False
        new_mid = await _reupload_media(url, pid)
        if new_mid:
            await crud.update_character(char["id"], media_id=new_mid)
            logger.info("Recovered character %s: new media_id=%s", char["id"][:12], new_mid[:12])
            return True

    return False


async def _handle_failure(rid: str, req: dict, result: dict, retry_after: dict = None):
    error_msg = result.get("error")
    if not error_msg:
        data = result.get("data", {})
        if isinstance(data, dict):
            ef = data.get("error", "Unknown error")
            if isinstance(ef, dict):
                error_msg = ef.get("message", json.dumps(ef)[:200])
                # Extract detailed reason from error details (e.g. PUBLIC_ERROR_UNSAFE_GENERATION)
                details = ef.get("details", [])
                if details and isinstance(details, list):
                    for d in details:
                        reason = d.get("reason") if isinstance(d, dict) else None
                        if reason:
                            error_msg = f"{error_msg} [{reason}]"
                            break
            else:
                error_msg = str(ef)
        else:
            error_msg = "Unknown error"
    if isinstance(error_msg, dict):
        error_msg = json.dumps(error_msg)[:200]

    # Auto-recover expired media by re-uploading
    if "not found" in str(error_msg).lower():
        recovered = await _recover_entity_not_found(req)
        if recovered:
            logger.info("Request %s: recovered expired media, retrying", rid[:8])
            await crud.update_request(rid, status="PENDING", error_message=f"recovered: {error_msg}")
            return

    error_lower = str(error_msg).lower()

    # A capability the batch path does not have, or a missing Flow project, is
    # a configuration answer — not something a retry can reach. Fail it once.
    if "unsupported_on_batch_api" in error_lower or "no_flow_project" in error_lower:
        await crud.update_request(rid, status="FAILED", error_message=str(error_msg))
        await _mark_scene_failed(req)
        logger.error("Request %s FAILED (not retryable): %s", rid[:8], error_msg)
        return

    # WS transient errors (extension disconnect/reconnect): retry without incrementing count
    if "extension reconnected" in error_lower or "extension disconnected" in error_lower or "extension not connected" in error_lower:
        await crud.update_request(rid, status="PENDING", error_message=str(error_msg))
        logger.info("Request %s transient WS error, will retry (no retry increment): %s", rid[:8], error_msg)
        return

    # reCAPTCHA errors: retry up to 10 times — deferred dict in main loop handles delay
    if "captcha" in error_lower or "recaptcha" in error_lower:
        retry = req.get("retry_count", 0) + 1
        if retry < 10:
            await crud.update_request(rid, status="PENDING", retry_count=retry, error_message=str(error_msg))
            logger.warning("Request %s reCAPTCHA failed (retry %d/10), will retry", rid[:8], retry)
            return
        else:
            await crud.update_request(rid, status="FAILED", error_message=str(error_msg))
            await _mark_scene_failed(req)
            logger.error("Request %s FAILED after 10 reCAPTCHA retries: %s", rid[:8], error_msg)
            return

    retry = req.get("retry_count", 0) + 1
    if retry < MAX_RETRIES:
        now = time.time()
        if retry_after is not None:
            ra = retry_after.get(rid, 0.0)
            if ra > now:
                # Still in backoff — reset to PENDING so it's not stuck in PROCESSING
                await crud.update_request(rid, status="PENDING", error_message=str(error_msg))
                return
            retry_after[rid] = now + min(2 ** retry * 10, 300)
        await crud.update_request(rid, status="PENDING", retry_count=retry, error_message=str(error_msg))
        logger.warning("Request %s failed (retry %d/%d): %s", rid[:8], retry, MAX_RETRIES, error_msg)
    else:
        await crud.update_request(rid, status="FAILED", error_message=str(error_msg))
        await _mark_scene_failed(req)
        logger.error("Request %s FAILED permanently: %s", rid[:8], error_msg)


async def _mark_scene_failed(req: dict):
    scene_id = req.get("scene_id")
    if not scene_id:
        return
    orientation = await _resolve_orientation(req)
    prefix = "vertical" if orientation == "VERTICAL" else "horizontal"
    req_type = req["type"]
    updates = {}
    if req_type in ("GENERATE_IMAGE", "REGENERATE_IMAGE", "EDIT_IMAGE"):
        updates[f"{prefix}_image_status"] = "FAILED"
    elif req_type in ("GENERATE_VIDEO", "REGENERATE_VIDEO", "GENERATE_VIDEO_REFS"):
        updates[f"{prefix}_video_status"] = "FAILED"
    elif req_type == "UPSCALE_VIDEO":
        updates[f"{prefix}_upscale_status"] = "FAILED"
    if updates:
        await crud.update_scene(scene_id, **updates)


async def _is_already_completed(req: dict, orientation: str) -> bool:
    scene_id = req.get("scene_id")
    req_type = req.get("type", "")
    if not scene_id or req_type == "GENERATE_CHARACTER_IMAGE":
        return False
    scene = await crud.get_scene(scene_id)
    if not scene:
        return False
    prefix = "vertical" if orientation == "VERTICAL" else "horizontal"
    if req_type in ("EDIT_IMAGE", "REGENERATE_IMAGE", "REGENERATE_VIDEO", "REGENERATE_CHARACTER_IMAGE", "EDIT_CHARACTER_IMAGE"):
        return False  # Always run — explicitly requesting new generation
    if req_type == "GENERATE_IMAGE":
        return scene.get(f"{prefix}_image_status") == "COMPLETED"
    if req_type in ("GENERATE_VIDEO", "GENERATE_VIDEO_REFS"):
        return scene.get(f"{prefix}_video_status") == "COMPLETED"
    if req_type == "UPSCALE_VIDEO":
        return scene.get(f"{prefix}_upscale_status") == "COMPLETED"
    return False


# ─── Module-level controller ──────────────────────────────────

_controller: WorkerController | None = None


def get_worker_controller() -> WorkerController:
    global _controller
    if _controller is None:
        _controller = WorkerController()
    return _controller
