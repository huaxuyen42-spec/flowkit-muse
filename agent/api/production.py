"""Production job lifecycle and verified local asset serving."""
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Query, Request

from agent.db import production
from agent.services.flow_target import FlowTarget
from agent.models.production import (
    JobFilter, ProductionBatch, ProductionBatchCreate, ProductionJob,
    ProductionJobCreate, ProductionJobUpdate, ProductionBulkCreate, ProductionInputBatchCreate,
    ProductionInputBatchUpdate, ProductionDraftBatchUpdate, ProductionInputOrder, ProductionInputBatchExecute,
    ProductionPresetCreate, ProductionPresetUpdate, ProductionPresetDuplicate,
    ProductionCleanupDryRunCreate, ProductionCleanupExecute, PhasedImageSelect, PhasedImageRegenerate, PhasedClipRegenerate,
    PhasedAutoRetryConfig, PhasedContinueClips, PhasedPauseConfig, PhasedDiscardPending, PhasedVideoIngredientConfig, VidsStartSelected, VidsConcurrencyConfig,
    PhasedRetargetPreview, PhasedRetargetApply, PhasedRetargetContinue, PhasedConfirmLostVideos,
    VidsAccountConfig, MuseClipGenerate, MuseBatchAccounts, MuseSchedulerLimits, MuseReconcile,
    PromptJSONApply, PromptJSONDocument, PromptJSONExport,
)

router = APIRouter(prefix="/production", tags=["production"])


def _require_lab_ui(request: Request):
    import os
    from urllib.parse import urlsplit
    from agent.config import API_PORT

    ports = {str(API_PORT), os.environ.get('FLOW_DASHBOARD_PORT', '5173')}
    allowed = {f'http://{host}:{port}' for host in ('127.0.0.1', 'localhost') for port in ports}
    try:
        source = urlsplit(request.headers.get('origin') or request.headers.get('referer') or '')
    except ValueError:
        raise HTTPException(403, 'Nguồn gọi không hợp lệ.') from None
    origin = f'{source.scheme}://{source.netloc}'
    # REST CORS currently allows '*'; this process-launch route needs its own CSRF fence.
    if (not request.client or request.client.host not in ('127.0.0.1', '::1')
            or request.url.hostname not in ('127.0.0.1', 'localhost')
            or origin not in allowed or request.headers.get('X-FlowKit-UI') != 'hybrid-lab'
            or request.headers.get('sec-fetch-site') == 'cross-site'):
        raise HTTPException(403, 'Chỉ cho phép thao tác từ giao diện FlowKit nội bộ.')


@router.get('/vids/lab')
def vids_lab_status(request: Request):
    _require_lab_ui(request)
    from agent.services import vids_lab_launcher
    return vids_lab_launcher.status()


@router.post('/vids/lab/start')
async def vids_lab_start(request: Request):
    _require_lab_ui(request)
    if await request.body():
        raise HTTPException(422, 'Không nhận đường dẫn, câu lệnh hoặc tham số khởi động.')
    from starlette.concurrency import run_in_threadpool
    from agent.services import vids_lab_launcher
    return await run_in_threadpool(vids_lab_launcher.start)


@router.get('/ui-config')
async def ui_config():
    from agent import config
    return config.ui_config()


@router.get('/batch-center')
async def batch_center(search: str = Query(default='', max_length=200), status: str = '', kind: str = '',
                       sort: str = Query(default='updated', pattern='^(updated|created|name)$'),
                       limit: int = Query(default=20, ge=1, le=100), offset: int = Query(default=0, ge=0)):
    from agent.db import production_center
    return await production_center.list_groups(search, status, kind, sort, limit, offset)


@router.get('/batch-center/{kind}/{identifier}')
async def batch_center_detail(kind: str, identifier: str):
    from agent.db import production_center
    result = await production_center.detail(kind, identifier)
    if result is None:
        raise HTTPException(404, 'Lô không còn khả dụng.')
    return result

@router.get("/flow-tabs")
async def flow_tabs():
    from agent.services.flow_client import get_flow_client
    return await get_flow_client().list_flow_tabs()


@router.post("/flow-tabs/select")
async def select_flow_tab(body: FlowTarget):
    from agent.services.flow_client import get_flow_client
    from agent.db import schema
    binding = body.model_dump(mode="json", exclude_none=True)
    listing = await get_flow_client().list_flow_tabs()
    selected = next((tab for tab in listing["tabs"] if tab["binding"] == binding), None)
    if selected is None:
        raise HTTPException(409, "FLOW_TARGET_STALE: refresh and select the open tab again.")
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute("INSERT OR IGNORE INTO project(id,name) VALUES(?,?)", (binding["project_id"], selected["name"]))
        await db.commit()
        row = await production._one(db, "SELECT id,name,status FROM project WHERE id=?", (binding["project_id"],))
    if row["status"] != "ACTIVE":
        raise HTTPException(409, "The saved project is not active.")
    return {"project": row, "binding": binding}


def _cleanup_error(exc):
    return HTTPException(getattr(exc, "status", 422), {
        "code": getattr(exc, "code", "VALIDATION_ERROR"), "message": str(exc),
    })


@router.get("/storage/summary")
async def storage_summary():
    from agent.services import production_cleanup
    return await production_cleanup.storage_summary()


@router.get("/storage/candidates")
async def storage_candidates(
    decision: str | None = Query(None, pattern="^(PROTECTED|CANDIDATE|UNKNOWN)$"),
    owner_type: str | None = Query(None, pattern="^(PRODUCTION_JOB|PRODUCTION_INPUT_BATCH|PRODUCTION_PRESET)$"),
    reason_code: str | None = Query(None, min_length=1, max_length=120),
    candidate_class: str | None = Query(
        None, pattern="^(OWNER_CONFINED_ORPHAN_REFERENCE|SUPERSEDED_OWNER_FILE|MATERIALIZED_INPUT_ASSET|"
                       "TERMINAL_INPUT_PLAN_METADATA|REPLACED_PRESET_KOL)$"),
    limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0),
):
    from agent.services import production_cleanup
    return await production_cleanup.storage_candidates(
        decision=decision, owner_type=owner_type, reason_code=reason_code,
        candidate_class=candidate_class, limit=limit, offset=offset,
    )


@router.post("/cleanup/dry-runs")
async def create_cleanup_dry_run(body: ProductionCleanupDryRunCreate, request: Request):
    from agent.db import production_cleanup as repository
    from agent.services import production_cleanup
    if body.scope is not None:
        # Preview is read-only; explicit fingerprint-bound preparation persists a cleanup run.
        from agent.services.production_cleanup_preview import preview_scope
        try:
            scope = body.scope.model_dump(mode="json", exclude_none=True)
            if body.preview_fingerprint:
                from agent.services.production_cleanup_scoped import prepare
                return await prepare(scope, body.preview_fingerprint, request.headers.get('Idempotency-Key', ''), manage_jobs=body.manage_jobs)
            if body.manage_jobs:
                from agent.services.production_cleanup_universal import preview_scope as unified_preview
                return await unified_preview(scope)
            return await preview_scope(scope)
        except repository.CleanupValidationError as exc:
            raise _cleanup_error(exc) from None
    key = request.headers.get("Idempotency-Key", "").strip()
    if not key:
        raise HTTPException(422, {"code": "IDEMPOTENCY_KEY_REQUIRED", "message": "Idempotency-Key is required."})
    try:
        result, created = await production_cleanup.create_dry_run(
            idempotency_key=key, policy_id=body.policy_id,
            overrides=body.overrides.model_dump() if body.overrides else None,
        )
    except repository.CleanupValidationError as exc:
        raise _cleanup_error(exc) from None
    from fastapi.responses import JSONResponse
    return JSONResponse(result, status_code=201 if created else 200)


@router.get("/cleanup/dry-runs")
async def list_cleanup_dry_runs(limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    from agent.services import production_cleanup
    return await production_cleanup.list_dry_runs(limit=limit, offset=offset)


@router.get("/cleanup/dry-runs/{cleanup_run_id}")
async def get_cleanup_dry_run(cleanup_run_id: UUID):
    from agent.services import production_cleanup
    result = await production_cleanup.get_dry_run(str(cleanup_run_id))
    if not result:
        raise HTTPException(404, {"code": "CLEANUP_RUN_NOT_FOUND", "message": "Cleanup dry run not found."})
    return result


@router.post("/cleanup/dry-runs/{cleanup_run_id}/execute")
async def execute_cleanup_dry_run(cleanup_run_id: UUID, body: ProductionCleanupExecute):
    from agent.db import production_cleanup as repository
    from agent.services import production_cleanup_execution
    try:
        return await production_cleanup_execution.execute_run(
            str(cleanup_run_id), candidate_fingerprint=body.candidate_fingerprint)
    except repository.CleanupValidationError as exc:
        raise _cleanup_error(exc) from None


@router.post("/cleanup/dry-runs/{cleanup_run_id}/retry")
async def retry_cleanup_dry_run(cleanup_run_id: UUID, body: ProductionCleanupExecute):
    from agent.db import production_cleanup as repository
    from agent.services import production_cleanup_execution
    try:
        return await production_cleanup_execution.retry_run(
            str(cleanup_run_id), candidate_fingerprint=body.candidate_fingerprint)
    except repository.CleanupValidationError as exc:
        raise _cleanup_error(exc) from None


def _preset_error(exc):
    return HTTPException(getattr(exc, "status", 422), str(exc))


@router.post("/presets")
async def create_preset(body: ProductionPresetCreate, request: Request):
    from agent.db import production_preset
    key = request.headers.get("Idempotency-Key", "").strip()
    if not key: raise HTTPException(422, "Idempotency-Key is required.")
    try: result, created = await production_preset.create(body, key)
    except production_preset.PresetError as exc: raise _preset_error(exc) from None
    from fastapi.responses import JSONResponse
    return JSONResponse(result, status_code=201 if created else 200)


@router.get("/presets")
async def list_presets(include_archived: bool = False, limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    from agent.db import production_preset
    return await production_preset.list_all(include_archived, limit, offset)


@router.get("/presets/{preset_id}")
async def get_preset(preset_id: UUID):
    from agent.db import production_preset
    result = await production_preset.get(str(preset_id))
    if not result: raise HTTPException(404, "Production preset not found.")
    return result


@router.patch("/presets/{preset_id}")
async def update_preset(preset_id: UUID, body: ProductionPresetUpdate):
    from agent.db import production_preset
    try: result = await production_preset.update(str(preset_id), body)
    except production_preset.PresetError as exc: raise _preset_error(exc) from None
    if not result: raise HTTPException(404, "Production preset not found.")
    return result


@router.post("/presets/{preset_id}/duplicate")
async def duplicate_preset(preset_id: UUID, body: ProductionPresetDuplicate, request: Request):
    from agent.db import production_preset
    key=request.headers.get("Idempotency-Key","").strip()
    if not key: raise HTTPException(422,"Idempotency-Key is required.")
    try: result,created=await production_preset.duplicate(str(preset_id),body,key)
    except production_preset.PresetError as exc: raise _preset_error(exc) from None
    if not result: raise HTTPException(404,"Production preset not found.")
    from fastapi.responses import JSONResponse
    return JSONResponse(result,status_code=201 if created else 200)


@router.post("/presets/{preset_id}/archive")
async def archive_preset(preset_id: UUID):
    from agent.db import production_preset
    try: result=await production_preset.set_archived(str(preset_id),True)
    except production_preset.PresetError as exc: raise _preset_error(exc) from None
    if not result: raise HTTPException(404,"Production preset not found.")
    return result


@router.delete("/presets/{preset_id}/archive")
async def restore_preset(preset_id: UUID):
    from agent.db import production_preset
    try: result=await production_preset.set_archived(str(preset_id),False)
    except production_preset.PresetError as exc: raise _preset_error(exc) from None
    if not result: raise HTTPException(404,"Production preset not found.")
    return result


@router.delete("/presets/{preset_id}", status_code=204)
async def delete_preset(preset_id: UUID):
    from agent.db import production_preset
    try: deleted=await production_preset.delete(str(preset_id))
    except production_preset.PresetError as exc: raise _preset_error(exc) from None
    if not deleted: raise HTTPException(404,"Production preset not found.")


@router.put("/presets/{preset_id}/kol")
async def put_preset_kol(preset_id: UUID, request: Request):
    from agent.services.production_preset_uploads import upload
    return await upload(str(preset_id),request)


@router.delete("/presets/{preset_id}/kol")
async def delete_preset_kol(preset_id: UUID):
    from agent.db import production_preset
    result=await production_preset.remove_kol(str(preset_id))
    if not result: raise HTTPException(404,"Production preset not found.")
    return result


@router.get("/preset-assets/{asset_id}/file")
async def get_preset_asset(asset_id: UUID):
    from agent.db import production_preset
    from fastapi.responses import FileResponse
    result=await production_preset.asset_file(str(asset_id))
    if not result: raise HTTPException(404,"Verified preset image is not available.")
    path,metadata=result
    return FileResponse(path,media_type=metadata["content_type"])


def _input_error(exc):
    return HTTPException(getattr(exc, "status", 422), str(exc))


@router.post("/input-batches")
async def create_input_batch(body: ProductionInputBatchCreate, request: Request):
    from agent.db import production_input
    key = request.headers.get("Idempotency-Key", "").strip()
    if not key:
        raise HTTPException(422, "Idempotency-Key is required.")
    try:
        result, created = await production_input.create(body, key)
    except production_input.InputValidationError as exc:
        raise _input_error(exc) from None
    from fastapi.responses import JSONResponse
    return JSONResponse(result, status_code=201 if created else 200)


@router.get("/input-batches")
async def list_input_batches(limit: int = Query(default=50, ge=1, le=100), offset: int = Query(default=0, ge=0)):
    from agent.db import production_input
    return await production_input.list_all(limit, offset)


@router.post("/input-batches/{batch_id}/execute", status_code=202)
async def execute_input_batch(batch_id: str, body: ProductionInputBatchExecute):
    import asyncio
    from agent.db import production_input, production_batch
    try:
        result = await production_input.execute(batch_id, body.target, body.idempotency_key)
    except production_input.InputValidationError as exc:
        raise _input_error(exc) from None
    if result is None:
        raise HTTPException(404, "Production input batch not found.")
    asyncio.create_task(production_batch.dispatch_batch(result["batch"]["id"]))
    return result


@router.get("/input-batches/{batch_id}")
async def get_input_batch(batch_id: str):
    from agent.db import production_input
    result = await production_input.get(batch_id)
    if not result:
        raise HTTPException(404, "Production input batch not found.")
    return result


@router.get("/input-batches/{batch_id}/deletion-preview")
async def preview_input_deletion(batch_id: str):
    from agent.db import production_batch_cleanup, production_input
    try:
        result = await production_batch_cleanup.inspect(batch_id)
    except production_input.InputValidationError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    if result is None:
        raise HTTPException(404, {"code": "INPUT_BATCH_NOT_FOUND"})
    return result


@router.delete("/input-batches/{batch_id}", status_code=204)
async def delete_unused_input_batch(batch_id: str, expected_revision: str = Query(..., min_length=64, max_length=64)):
    from agent.db import production_batch_cleanup, production_input
    try:
        result = await production_batch_cleanup.delete(batch_id, expected_revision)
    except production_input.InputValidationError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    if result is None:
        raise HTTPException(404, {"code": "INPUT_BATCH_NOT_FOUND"})


@router.patch("/input-batches/{batch_id}")
async def update_input_batch(batch_id: str, body: ProductionInputBatchUpdate):
    from agent.db import production_input
    try:
        result = await production_input.update(batch_id, body)
    except production_input.InputValidationError as exc:
        raise _input_error(exc) from None
    if not result:
        raise HTTPException(404, "Production input batch not found.")
    return result


@router.get("/input-batches/{batch_id}/draft-edit")
async def inspect_draft_batch(batch_id: UUID):
    from agent.db import production_input_edit
    result = await production_input_edit.inspect(str(batch_id))
    if not result:
        raise HTTPException(404, "Production input batch not found.")
    return result


@router.patch("/input-batches/{batch_id}/draft-edit")
async def update_draft_batch(batch_id: UUID, body: ProductionDraftBatchUpdate):
    from agent.db import production_input_edit, production_input
    try:
        result = await production_input_edit.update(str(batch_id), body)
    except production_input.InputValidationError as exc:
        raise _input_error(exc) from None
    if not result:
        raise HTTPException(404, "Production input batch not found.")
    return result


@router.post("/input-batches/{batch_id}/ref-a", status_code=201)
async def add_input_ref_a(batch_id: str, request: Request, after_item_id: str | None = None):
    from agent.services.production_input_uploads import upload
    return await upload(batch_id, request, "REF_A", after_item_id)


@router.put("/input-batches/{batch_id}/kol")
async def put_input_kol(batch_id: str, request: Request):
    from agent.services.production_input_uploads import upload
    return await upload(batch_id, request, "KOL")


@router.patch("/input-batches/{batch_id}/items/order")
async def order_input_items(batch_id: str, body: ProductionInputOrder):
    from agent.db import production_input
    try:
        result = await production_input.reorder(batch_id, [str(i) for i in body.item_ids])
    except production_input.InputValidationError as exc:
        raise _input_error(exc) from None
    if not result:
        raise HTTPException(404, "Production input batch not found.")
    return result


@router.delete("/input-batches/{batch_id}/items/{item_id}")
async def delete_input_item(batch_id: str, item_id: str):
    from agent.db import production_input
    try:
        result = await production_input.remove(batch_id, item_id=item_id)
    except production_input.InputValidationError as exc:
        raise _input_error(exc) from None
    if not result:
        raise HTTPException(404, "Production input batch not found.")
    return result


@router.delete("/input-batches/{batch_id}/kol")
async def delete_input_kol(batch_id: str):
    from agent.db import production_input
    try:
        result = await production_input.remove(batch_id, kol=True)
    except production_input.InputValidationError as exc:
        raise _input_error(exc) from None
    if not result:
        raise HTTPException(404, "Production input batch not found.")
    return result


@router.get("/input-batches/{batch_id}/materialization-status")
async def input_materialization_status(batch_id: UUID):
    from agent.db import production_input
    result = await production_input.materialization_status(str(batch_id))
    if result is None:
        raise HTTPException(404, "Production input batch not found.")
    return result


@router.post("/input-batches/{batch_id}/materialize")
async def materialize_input_batch(batch_id: str, request: Request):
    from agent.db import production_input
    key = request.headers.get("Idempotency-Key", "").strip()
    if not key:
        raise HTTPException(422, "Idempotency-Key is required.")
    try:
        result = await production_input.materialize(batch_id, key)
    except production_input.InputValidationError as exc:
        raise _input_error(exc) from None
    if not result:
        raise HTTPException(404, "Production input batch not found.")
    return result


@router.get("/input-batches/{batch_id}/phased/review")
async def phased_review(batch_id: UUID):
    from agent.db import production_phased
    result = await production_phased.review(str(batch_id))
    if not result:
        raise HTTPException(404, "Production input batch not found.")
    return result


@router.post('/input-batches/{batch_id}/vids/jobs/{job_id}/clips/{clip_id}/generate', status_code=202)
async def vids_generate_clip(batch_id: UUID, job_id: UUID, clip_id: UUID, body: PhasedClipRegenerate | None = None):
    """Task 03A: submit/regenerate ONE Hybrid clip on Google Vids via the 02A
    adapter. An optional prompt is request-local (this version only). Returns
    the refreshed Tab-3 review payload."""
    from agent.db import production_vids_pipeline
    from agent.db.production_vids import VidsTaskError
    try:
        prompt = (body.prompt if body and body.prompt else None)
        return await production_vids_pipeline.generate_clip(str(batch_id), str(job_id), str(clip_id),
                                                            prompt=prompt, auto_dispatch=True)
    except VidsTaskError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.get('/muse/gateway')
async def muse_gateway_state():
    """State of the local muse2api gateway (read-only; never starts it)."""
    from agent.services import muse_gateway_process
    return await muse_gateway_process.snapshot()


@router.post('/muse/gateway/start')
async def muse_gateway_start():
    """Start the local gateway once, detached, on the fixed uvicorn command."""
    from agent.services import muse_gateway_process
    try:
        return await muse_gateway_process.start()
    except muse_gateway_process.MuseGatewayProcessError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.post('/muse/gateway/stop')
async def muse_gateway_stop():
    """Stop the gateway; refused while Muse work is running or when the port is foreign."""
    from agent.services import muse_gateway_process
    try:
        return await muse_gateway_process.stop()
    except muse_gateway_process.MuseGatewayProcessError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.get('/muse/accounts')
async def muse_accounts():
    """Read-only Muse account pool from the local gateway (no generation)."""
    from agent.services import muse_adapter
    from agent.services.muse_client import MuseGatewayError
    try:
        accounts = await muse_adapter.gateway_client().accounts()
    except MuseGatewayError as exc:
        raise HTTPException(503, str(exc)) from None
    keep = ('id', 'label', 'enabled', 'ok', 'busy', 'note', 'quota', 'checked_at', 'last_used', 'essential_ok')
    return [{k: account.get(k) for k in keep} for account in accounts]


@router.get('/muse/image-capability')
async def muse_image_capability():
    from agent.services.muse_image import enabled
    return {'enabled': enabled()}


@router.post('/input-batches/{batch_id}/muse/jobs/{job_id}/clips/{clip_id}/generate', status_code=202)
async def muse_generate_clip(batch_id: UUID, job_id: UUID, clip_id: UUID, body: MuseClipGenerate):
    """Flow x Muse: submit ONE clip on the chosen Muse account. Refused while a
    previous Muse task of the clip is unresolved. Returns the Tab-3 payload."""
    from agent.db import production_muse_pipeline
    from agent.db.production_muse import MuseTaskError
    try:
        return await production_muse_pipeline.generate_clip(str(batch_id), str(job_id), str(clip_id),
                                                            body.account_id, prompt=body.prompt)
    except MuseTaskError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.post('/input-batches/{batch_id}/muse/poll')
async def muse_poll(batch_id: UUID):
    """Poll open Muse tasks of the batch; never starts a new generation."""
    from agent.db import production_muse_pipeline
    from agent.db.production_muse import MuseTaskError
    try:
        return await production_muse_pipeline.poll_batch(str(batch_id))
    except MuseTaskError as exc:
        raise HTTPException(exc.status, str(exc)) from None


async def _muse_scheduler_call(coro):
    from agent.db.production_muse import MuseTaskError
    try:
        return await coro
    except MuseTaskError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.get('/input-batches/{batch_id}/muse/scheduler')
async def muse_scheduler_state(batch_id: UUID):
    """Accounts, free slots, queue counts and ETA of one Flow x Muse batch."""
    from agent.db import production_muse_scheduler as scheduler
    return await _muse_scheduler_call(scheduler.state(str(batch_id)))


@router.put('/input-batches/{batch_id}/muse/accounts')
async def muse_set_accounts(batch_id: UUID, body: MuseBatchAccounts):
    from agent.db import production_muse_scheduler as scheduler
    return await _muse_scheduler_call(scheduler.set_accounts(str(batch_id), body.account_ids))


@router.put('/input-batches/{batch_id}/muse/limits')
async def muse_set_limits(batch_id: UUID, body: MuseSchedulerLimits):
    from agent.db import production_muse_scheduler as scheduler
    return await _muse_scheduler_call(scheduler.set_limits(
        str(batch_id), max_workers=body.max_workers, max_attempts=body.max_attempts,
        retry_enabled=body.retry_enabled, retry_max_attempts=body.retry_max_attempts,
        retry_interval_seconds=body.retry_interval_seconds))


@router.post('/input-batches/{batch_id}/muse/quota-refresh')
async def muse_quota_refresh(batch_id: UUID):
    """Read Muse usage for idle accounts of the batch (no generation)."""
    from agent.db import production_muse_scheduler as scheduler
    results = await _muse_scheduler_call(scheduler.refresh_quota(str(batch_id)))
    return {'results': results, 'state': await _muse_scheduler_call(scheduler.state(str(batch_id)))}


@router.post('/input-batches/{batch_id}/muse/start', status_code=202)
async def muse_start(batch_id: UUID):
    """Run the batch: every free account gets the next waiting clip, until all
    clips are done. Spends Muse quota."""
    from agent.db import production_muse_scheduler as scheduler
    await _muse_scheduler_call(scheduler.set_running(str(batch_id), True))
    tick = await _muse_scheduler_call(scheduler.tick(str(batch_id)))
    return {'tick': tick, 'state': await _muse_scheduler_call(scheduler.state(str(batch_id)))}


@router.post('/input-batches/{batch_id}/muse/start-selected', status_code=202)
async def muse_start_selected(batch_id: UUID, body: VidsStartSelected):
    """Tab 2: approve the shown image of each ticked product. Never generates;
    the batch runs from Tab 3's "Chạy lô"."""
    from agent.db import production_muse_scheduler as scheduler
    return await _muse_scheduler_call(scheduler.start_selected(str(batch_id), [str(j) for j in body.job_ids]))


@router.post('/input-batches/{batch_id}/muse/pause')
async def muse_pause(batch_id: UUID):
    """Stop new submissions; open tasks keep being polled to completion."""
    from agent.db import production_muse_scheduler as scheduler
    await _muse_scheduler_call(scheduler.set_running(str(batch_id), False))
    return await _muse_scheduler_call(scheduler.state(str(batch_id)))


@router.post('/muse/accounts/{account_id}/unblock')
async def muse_unblock_account(account_id: str):
    from agent.db import production_muse_scheduler as scheduler
    await scheduler.unblock_account(account_id.strip()[:200])
    return {'account_id': account_id, 'unblocked': True}


@router.post('/input-batches/{batch_id}/muse/jobs/{job_id}/clips/{clip_id}/regenerate', status_code=202)
async def muse_regenerate_clip(batch_id: UUID, job_id: UUID, clip_id: UUID, body: PhasedClipRegenerate | None = None):
    """One new version of one clip on the best free Muse account (spends quota).
    An optional prompt is request-local."""
    from agent.db import production_muse_scheduler as scheduler
    prompt = body.prompt if body and body.prompt else None
    return await _muse_scheduler_call(scheduler.regenerate_clip(str(batch_id), str(job_id), str(clip_id), prompt=prompt))


@router.post('/input-batches/{batch_id}/muse/jobs/{job_id}/clips/{clip_id}/select')
async def muse_select_clip(batch_id: UUID, job_id: UUID, clip_id: UUID, body: PhasedImageSelect):
    """Choose which completed Muse MP4 version the clip uses for Final."""
    from agent.db import production_muse_pipeline
    return await _muse_scheduler_call(production_muse_pipeline.select_version(
        str(batch_id), str(job_id), str(clip_id), str(body.asset_id)))


@router.post('/input-batches/{batch_id}/muse/jobs/{job_id}/clips/{clip_id}/reconcile')
async def muse_reconcile_clip(batch_id: UUID, job_id: UUID, clip_id: UUID, body: MuseReconcile):
    """Close an UNKNOWN clip after the operator confirmed on muse.ai that no
    usable video exists; the clip may then run again."""
    from agent.db import production_muse_scheduler as scheduler
    return await _muse_scheduler_call(scheduler.reconcile_unknown(
        str(batch_id), str(job_id), str(clip_id), note=body.note))


@router.post('/input-batches/{batch_id}/vids/jobs/{job_id}/clips/{clip_id}/select')
async def vids_select_clip(batch_id: UUID, job_id: UUID, clip_id: UUID, body: PhasedImageSelect):
    """Task 03A: choose which completed Vids MP4 version the clip uses."""
    from agent.db import production_vids_pipeline
    from agent.db.production_vids import VidsTaskError
    try:
        return await production_vids_pipeline.select_version(str(batch_id), str(job_id), str(clip_id), str(body.asset_id))
    except VidsTaskError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.post('/input-batches/{batch_id}/vids/continue', status_code=202)
async def vids_continue_clips(batch_id: UUID):
    """Task 03A: generate only the Hybrid clips that have no Vids version yet.
    Never resubmits a clip that already has one; submissions run one at a time."""
    from agent.db import production_vids_pipeline
    from agent.db.production_vids import VidsTaskError
    try:
        return await production_vids_pipeline.continue_clips(str(batch_id))
    except VidsTaskError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.post('/input-batches/{batch_id}/vids/retry-failed', status_code=202)
async def vids_retry_failed_clips(batch_id: UUID):
    """Bulk "Tạo lại các clip lỗi": one new attempt per Hybrid clip whose Vids
    task is terminally FAILED, every submission queued first, then ONE scoped
    scheduler start. COMPLETED/SUBMITTED/UNKNOWN clips are never retried and a
    running scope is never widened — queued tasks wait for the existing Resume."""
    from agent.db import production_vids_pipeline
    from agent.db.production_vids import VidsTaskError
    try:
        return await production_vids_pipeline.retry_failed_clips(str(batch_id))
    except VidsTaskError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.post('/input-batches/{batch_id}/vids/start', status_code=202)
async def vids_start_selected(batch_id: UUID, body: VidsStartSelected):
    """One explicit video action for exactly the ticked Hybrid products:
    preflight, approval of the shown image, clipped submission of missing clips,
    then a scheduler scoped to this turn's LAB tasks. Allows quota spend."""
    from agent.db import production_vids_pipeline
    from agent.db.production_vids import VidsTaskError
    try:
        return await production_vids_pipeline.start_selected(
            str(batch_id), [str(job_id) for job_id in body.job_ids])
    except VidsTaskError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.post('/input-batches/{batch_id}/vids/resume', status_code=202)
async def vids_resume_queued(batch_id: UUID):
    """After a restart: re-enable dispatch for the batch's still-queued LAB
    tasks only. Creates and resubmits nothing."""
    from agent.db import production_vids_pipeline
    from agent.db.production_vids import VidsTaskError
    try:
        return await production_vids_pipeline.resume_batch(str(batch_id))
    except VidsTaskError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.get('/input-batches/{batch_id}/vids/scheduler')
async def vids_scheduler_state(batch_id: UUID):
    """Read-only LAB scheduler/queue state used by the video tab to show the
    resume action only when queued tasks exist and the scheduler is OFF."""
    from agent.db import production_vids_pipeline
    from agent.db.production_vids import VidsTaskError
    try:
        return await production_vids_pipeline.scheduler_state(str(batch_id))
    except VidsTaskError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.put('/input-batches/{batch_id}/vids/concurrency')
async def vids_set_concurrency(batch_id: UUID, body: VidsConcurrencyConfig):
    """Max Workers of this batch: saved per batch and hot-applied to the batch's
    running LAB scope. Lowering never aborts a generation already in flight —
    the LAB only consults the limit before a new submission."""
    from agent.db import production_vids_pipeline
    from agent.db.production_vids import VidsTaskError
    try:
        return await production_vids_pipeline.set_max_workers(str(batch_id), body.max_workers)
    except VidsTaskError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.post('/input-batches/{batch_id}/vids/poll')
async def vids_poll(batch_id: UUID):
    """Poll every active Google Vids task of the batch and finalize verified
    MP4s into their jobs. Returns the refreshed Tab-3 review payload."""
    from agent.db import production_vids_pipeline
    from agent.db.production_vids import VidsTaskError
    try:
        payload = await production_vids_pipeline.poll_batch(str(batch_id))
        # Turning the scheduler OFF is owner-matched and only happens once every
        # task of the FlowKit turn is terminal.
        await production_vids_pipeline.release_owned_scope(str(batch_id))
        return payload
    except VidsTaskError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.get('/input-batches/{batch_id}/vids/accounts')
async def vids_accounts(batch_id: UUID):
    """Issue #8 step 2: stored primary account, auto-switch toggle, ordered
    backups and the requested-vs-actual account of every Vids attempt. The LAB
    profile list is read live; offline keeps the stored configuration readable."""
    from agent.db import production_vids_accounts
    from agent.db.production_vids import VidsTaskError
    try:
        return await production_vids_accounts.detail(str(batch_id))
    except VidsTaskError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.put('/input-batches/{batch_id}/vids/accounts')
async def vids_save_accounts(batch_id: UUID, body: VidsAccountConfig):
    """Persist this batch's account configuration only. Creates no task, emits
    no generation and makes no scheduler call; it works on a materialized batch
    too. The next user-initiated run submits on the stored primary, while tasks
    already running keep the account they were executed on."""
    from agent.db import production_vids_accounts
    from agent.db.production_vids import VidsTaskError
    try:
        return await production_vids_accounts.save(
            str(batch_id), profile_id=body.profile_id, auto_switch=body.auto_switch,
            backup_profile_ids=body.backup_profile_ids)
    except VidsTaskError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.get("/vids/profiles")
async def vids_profiles():
    """Read-only proxy to the Google Vids LAB profile list (Hybrid Task 01).

    Never sends generation and never stores LAB credentials; when the LAB is
    offline the saved Hybrid configuration stays intact and the UI shows the
    error instead of failing the batch.
    """
    from fastapi.responses import JSONResponse
    from agent.config import VIDS_LAB_URL, VIDS_LAB_TIMEOUT
    import httpx
    try:
        async with httpx.AsyncClient(timeout=VIDS_LAB_TIMEOUT) as client:
            response = await client.get(f"{VIDS_LAB_URL}/api/profiles")
            response.raise_for_status()
            profiles = response.json()
            if not isinstance(profiles, list):
                raise ValueError("Unexpected LAB payload")
            return {"available": True, "profiles": profiles, "error": None,
                    "management_url": f"{VIDS_LAB_URL.rstrip('/')}/"}
    except Exception as exc:
        reason = f"Google Vids LAB không kết nối được ({VIDS_LAB_URL})."
        if isinstance(exc, httpx.HTTPStatusError):
            reason = f"Google Vids LAB trả lỗi HTTP {exc.response.status_code}."
        elif isinstance(exc, (ValueError, TypeError)):
            reason = "Google Vids LAB trả dữ liệu không đúng định dạng."
        return JSONResponse({"available": False, "profiles": [], "error": reason,
                             "management_url": f"{VIDS_LAB_URL.rstrip('/')}/"}, status_code=200)


@router.get('/input-batches/{batch_id}/phased/videos')
async def phased_videos(batch_id: UUID):
    from agent.db.production_phased_video import review
    result = await review(str(batch_id))
    if result is None:
        raise HTTPException(404, 'Batch not found')
    return result


@router.post('/input-batches/{batch_id}/phased/videos/confirm-lost')
async def phased_confirm_lost_videos(batch_id: UUID, body: PhasedConfirmLostVideos):
    from agent.db.production_phased import PhasedError
    from agent.db.production_video_abandon import confirm_operator_batch

    try:
        return await confirm_operator_batch(str(batch_id), [str(rid) for rid in body.request_ids])
    except PhasedError as exc:
        raise _input_error(exc) from None


_ZIP_NAME_FORBIDDEN = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f-\x9f]')
_VIETNAM_TIME = timezone(timedelta(hours=7))


def _image_zip_disposition(label: str, batch_id: UUID, batch_name: str | None, included: int) -> str:
    name = ' '.join(_ZIP_NAME_FORBIDDEN.sub('-', batch_name or '').split())[:60].rstrip()
    if not name:
        name = f'Lô {str(batch_id)[:6]}'
    stamp = datetime.now(_VIETNAM_TIME).strftime('%d-%m %Hh%M')
    filename = f'{label} - {name} - {included} ảnh - {stamp}.zip'
    # NFKD, as used for final video names, does not transliterate Vietnamese đ.
    ascii_name = unicodedata.normalize('NFKD', filename.replace('đ', 'd').replace('Đ', 'D'))
    ascii_name = _ZIP_NAME_FORBIDDEN.sub('-', ascii_name.encode('ascii', 'ignore').decode('ascii'))
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename, safe='')}"


@router.get('/input-batches/{batch_id}/phased/images/zip')
async def phased_images_zip(batch_id: UUID, job_ids: str):
    """Image tab "Tải ảnh đã chọn": one ZIP of exactly the in-use image of the
    given products — one entry per product, never other versions. Read-only:
    reuses verified local assets; products without a usable image are skipped
    and listed in X-Skipped-Jobs."""
    from uuid import UUID as _UUID
    from fastapi.responses import Response
    from agent.db import production_phased
    ids = []
    for part in job_ids.split(','):
        part = part.strip()
        if not part:
            continue
        try:
            ids.append(str(_UUID(part)))
        except ValueError:
            raise HTTPException(422, 'Chưa chọn sản phẩm hợp lệ nào để tải ảnh.') from None
    if not ids:
        raise HTTPException(422, 'Chưa chọn sản phẩm hợp lệ nào để tải ảnh.')
    if len(ids) > 100:
        raise HTTPException(422, 'Một lượt chỉ tải ảnh của tối đa 100 sản phẩm.')
    result = await production_phased.images_zip(str(batch_id), ids)
    if result is None:
        raise HTTPException(404, 'Lô không tồn tại.')
    payload, summary = result
    if not summary['included']:
        raise HTTPException(404, 'Không có ảnh hợp lệ nào trong lựa chọn.')
    included = len(summary['included'])
    return Response(payload, media_type='application/zip', headers={
        'Content-Disposition': _image_zip_disposition('Ảnh đã chọn', batch_id, summary['batch_name'], included),
        'X-Included-Count': str(included),
        'X-Skipped-Jobs': ','.join(summary['skipped']),
    })


@router.post('/input-batches/{batch_id}/phased/prompt-json/export')
async def prompt_json_export(batch_id: UUID, body: PromptJSONExport):
    from fastapi.responses import Response
    from agent.db import production_prompt_mapping as mapping
    from agent.db.production_phased import PhasedError
    try:
        payload, report = await mapping.export_images(str(batch_id), [str(j) for j in body.job_ids])
    except PhasedError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    return Response(payload, media_type='application/zip', headers={
        'Content-Disposition': _image_zip_disposition('Gói ảnh AI', batch_id, report['batch_name'], report['included']),
        'X-Included-Count': str(report['included']),
        'X-Skipped-Jobs': ','.join(r['job_id'] for r in report['skipped']),
        'X-Batch-Manifest-Id': report['batch_manifest_id'],
    })


@router.post('/input-batches/{batch_id}/phased/prompt-json/preview')
async def prompt_json_preview(batch_id: UUID, body: PromptJSONDocument):
    from agent.db import production_prompt_mapping as mapping
    from agent.db.production_phased import PhasedError
    try:
        return await mapping.preview(str(batch_id), body)
    except PhasedError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.get('/input-batches/{batch_id}/phased/prompt-json/receipts/{key}')
async def prompt_json_receipt(batch_id: UUID, key: UUID):
    from agent.db import production_prompt_mapping as mapping
    result = await mapping.receipt(str(batch_id), str(key))
    return {'applied': result is not None, 'receipt': result}


@router.post('/input-batches/{batch_id}/phased/prompt-json/apply')
async def prompt_json_apply(batch_id: UUID, body: PromptJSONApply,
                            idempotency_key: UUID = Header(alias='Idempotency-Key')):
    from agent.db import production_prompt_mapping as mapping
    from agent.db.production_phased import PhasedError
    try:
        return await mapping.apply(str(batch_id), body, str(idempotency_key))
    except (PhasedError, production.ProductionValidationError) as exc:
        raise HTTPException(getattr(exc, 'status', 409), str(exc)) from None


@router.post('/input-batches/{batch_id}/phased/jobs/{job_id}/clips/{clip_id}/select')
async def phased_video_select(batch_id: UUID, job_id: UUID, clip_id: UUID, body: PhasedImageSelect):
    from agent.db.production_phased_video import change
    from agent.db.production_phased import PhasedError
    try:
        return await change(str(batch_id), str(job_id), str(clip_id), str(body.asset_id))
    except PhasedError as exc:
        raise _input_error(exc) from None


@router.post('/input-batches/{batch_id}/phased/jobs/{job_id}/clips/{clip_id}/regenerate', status_code=202)
async def phased_video_regenerate(batch_id: UUID, job_id: UUID, clip_id: UUID, body: PhasedClipRegenerate):
    from agent.db.production_phased_video import change
    from agent.db.production_phased import PhasedError
    try:
        return await change(str(batch_id), str(job_id), str(clip_id),
                            str(body.asset_id) if body.asset_id else None, regenerate=True,
                            expected_request_id=str(body.expected_request_id) if body.expected_request_id else None,
                            accept_unknown=body.accept_unknown,
                            prompt=body.prompt)
    except PhasedError as exc:
        raise _input_error(exc) from None


@router.get('/input-batches/{batch_id}/phased/jobs/{job_id}/clips/{clip_id}/regenerate-check')
async def phased_video_regenerate_check(batch_id: UUID, job_id: UUID, clip_id: UUID):
    from agent.db.production_phased_video import regeneration_check
    from agent.db.production_phased import PhasedError
    try:
        return await regeneration_check(str(batch_id), str(job_id), str(clip_id))
    except PhasedError as exc:
        raise _input_error(exc) from None


@router.post('/input-batches/{batch_id}/phased/videos/delete')
async def phased_video_delete(batch_id: UUID, request: Request):
    from agent.services.production_video_reset import delete
    from agent.db.production_phased import PhasedError
    from agent.db.production_cleanup import CleanupValidationError
    from agent.db.production import ProductionValidationError
    try:
        return await delete(str(batch_id), request.headers.get('Idempotency-Key'))
    except (PhasedError, CleanupValidationError) as exc:
        raise HTTPException(getattr(exc, 'status', 409), str(exc)) from None
    except ProductionValidationError as exc:
        raise HTTPException(409, str(exc)) from None


@router.get('/input-batches/{batch_id}/phased/videos/delete/{run_id}')
async def phased_video_delete_receipt(batch_id: UUID, run_id: UUID):
    from agent.db import production_cleanup, schema
    from agent.services.production_cleanup import _public_run
    async with schema._db_lock:
        run = await production_cleanup.get_run_with_db(await schema.get_db(), str(run_id))
    if not run or run['policy_snapshot'].get('policy_id') != 'phased-video-reset-v1' or run['policy_snapshot'].get('batch_id') != str(batch_id):
        raise HTTPException(404, 'Không tìm thấy biên lai xóa video của lô này.')
    return _public_run(run)


@router.get('/input-batches/{batch_id}/phased/auto-retry')
async def phased_auto_retry_get(batch_id: UUID):
    from agent.db import production_auto_retry, production_input, schema
    async with schema._db_lock:
        if not await production_input._one(await schema.get_db(), 'SELECT id FROM production_input_batch WHERE id=?', (str(batch_id),)):
            raise HTTPException(404, 'Production input batch not found.')
    config = await production_auto_retry.get_config(str(batch_id))
    return {**config, 'batch_id': str(batch_id)}


@router.put('/input-batches/{batch_id}/phased/auto-retry')
async def phased_auto_retry_put(batch_id: UUID, body: PhasedAutoRetryConfig):
    from agent.db import production_auto_retry, production_input, schema
    async with schema._db_lock:
        if not await production_input._one(await schema.get_db(), 'SELECT id FROM production_input_batch WHERE id=?', (str(batch_id),)):
            raise HTTPException(404, 'Production input batch not found.')
    try:
        return await production_auto_retry.save_config(
            str(batch_id), **body.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.get('/input-batches/{batch_id}/phased/video-ingredient')
async def phased_video_ingredient_get(batch_id: UUID):
    from agent.db import production_input, schema
    async with schema._db_lock:
        row = await production_input._one(await schema.get_db(),
            'SELECT include_ref_video FROM production_input_batch WHERE id=?', (str(batch_id),))
    if not row:
        raise HTTPException(404, 'Production input batch not found.')
    return {'batch_id': str(batch_id), 'include_ref': bool(row['include_ref_video'])}


@router.put('/input-batches/{batch_id}/phased/video-ingredient')
async def phased_video_ingredient_put(batch_id: UUID, body: PhasedVideoIngredientConfig):
    from agent.db import production_input, schema
    async with schema._db_lock:
        db = await schema.get_db()
        cursor = await db.execute('UPDATE production_input_batch SET include_ref_video=? WHERE id=?',
                                  (int(body.include_ref), str(batch_id)))
        await db.commit()
    if not cursor.rowcount:
        raise HTTPException(404, 'Production input batch not found.')
    return {'batch_id': str(batch_id), 'include_ref': body.include_ref}


@router.get('/input-batches/{batch_id}/phased/pause')
async def phased_pause_get(batch_id: UUID):
    from agent.db import production_input, production_phased_pause, schema
    async with schema._db_lock:
        batch = await production_input._one(
            await schema.get_db(), 'SELECT review_mode FROM production_input_batch WHERE id=?', (str(batch_id),))
    if not batch:
        raise HTTPException(404, 'Production input batch not found.')
    return await production_phased_pause.get_state(str(batch_id))


@router.put('/input-batches/{batch_id}/phased/pause')
async def phased_pause_put(batch_id: UUID, body: PhasedPauseConfig):
    from agent.db import production_input, production_phased_pause, schema
    async with schema._db_lock:
        batch = await production_input._one(
            await schema.get_db(), 'SELECT review_mode FROM production_input_batch WHERE id=?', (str(batch_id),))
    if not batch:
        raise HTTPException(404, 'Production input batch not found.')
    if batch['review_mode'] not in ('PHASED', 'HYBRID'):
        raise HTTPException(422, 'Lô này không hỗ trợ tạm dừng tạo ảnh.')
    if batch['review_mode'] != 'PHASED' and body.video_paused is not None:
        raise HTTPException(422, 'Dùng nút tạm dừng riêng trong Quản lý video của lô này.')
    return await production_phased_pause.save_state(
        str(batch_id), **body.model_dump(exclude_unset=True))


@router.post('/input-batches/{batch_id}/phased/finalize', status_code=202)
async def phased_finalize(batch_id: UUID):
    from agent.db.production_phased_final import start
    from agent.db.production_phased import PhasedError
    try:
        return await start(str(batch_id))
    except PhasedError as exc:
        raise _input_error(exc) from None


@router.post("/input-batches/{batch_id}/phased/continue-clips", status_code=202)
async def phased_continue_clips(batch_id: UUID, body: PhasedContinueClips | None = None):
    from agent.db import production_phased
    try:
        # Only a body that omits job_ids keeps the legacy "every eligible
        # product" behaviour; an explicit list (even empty) is passed through
        # so the DB layer refuses it instead of widening the action.
        selected = [str(job_id) for job_id in body.job_ids] if body and body.job_ids is not None else None
        result = await production_phased.continue_clips(str(batch_id), selected)
    except production_phased.PhasedError as exc:
        raise _input_error(exc) from None
    if result is None:
        raise HTTPException(404, "Production input batch not found.")
    return result


@router.post("/input-batches/{batch_id}/phased/jobs/{job_id}/image/select")
async def phased_select_image(batch_id: UUID, job_id: UUID, body: PhasedImageSelect):
    from agent.db import production_phased
    try:
        result = await production_phased.select_image(str(batch_id), str(job_id), str(body.asset_id))
    except production_phased.PhasedError as exc:
        raise _input_error(exc) from None
    if not result:
        raise HTTPException(404, "Production input batch not found.")
    return result


@router.post('/input-batches/{batch_id}/phased/jobs/{job_id}/image/upload')
async def phased_upload_image(batch_id: UUID, job_id: UUID, request: Request,
                              idempotency_key: str = Header(min_length=1, max_length=128),
                              expected_asset_id: UUID | None = None, confirmed_ratio: bool = False,
                              use_immediately: bool = True):
    from agent.db import production_manual_image, production_phased
    from agent.services.production_assets import blocking
    from agent.services.production_references import MAX_IMAGE_BYTES
    from agent.services import live_dispatch_safety, manual_image_acceptance
    if live_dispatch_safety.ENABLED or manual_image_acceptance.ENABLED:
        raise HTTPException(423, 'Chế độ kiểm thử live không cho phép tải ảnh thủ công.')
    import logging
    from python_multipart.exceptions import MultipartParseError
    from starlette.datastructures import UploadFile
    from starlette.exceptions import HTTPException as StarletteHTTPException
    from starlette.requests import ClientDisconnect
    stream = request.stream()
    total = 0

    async def receive():
        nonlocal total
        chunk = await anext(stream, b'')
        total += len(chunk)
        if total > MAX_IMAGE_BYTES + 64 * 1024:
            raise HTTPException(413, 'Ảnh vượt quá 20 MB.')
        return {'type': 'http.request', 'body': chunk, 'more_body': bool(chunk)}

    try:
        try:
            async with Request(request.scope, receive).form(max_files=1, max_fields=0) as form:
                file = form.get('file')
                if not isinstance(file, UploadFile):
                    raise HTTPException(422, 'Cần đúng một ảnh trong trường file.')
                data = await file.read(MAX_IMAGE_BYTES + 1)
        except MultipartParseError:
            raise HTTPException(400, 'Form tải ảnh không hợp lệ. Hãy gửi đúng một file ảnh.') from None
        except StarletteHTTPException as exc:
            if exc.status_code == 400:
                raise HTTPException(400, 'Form tải ảnh không hợp lệ. Hãy gửi đúng một file ảnh.') from None
            raise
        prepared = await blocking(production_manual_image.prepare, data)
        await production_manual_image.upload(str(batch_id), str(job_id), prepared,
                                            str(expected_asset_id) if expected_asset_id else None,
                                            idempotency_key, confirmed_ratio, use_immediately)
        return await production_phased.review(str(batch_id))
    except production_phased.PhasedError as exc:
        raise _input_error(exc) from None
    except ClientDisconnect:
        raise HTTPException(400, 'Kết nối bị ngắt trước khi tải xong ảnh.') from None
    except StarletteHTTPException:
        raise
    except Exception:
        logging.getLogger(__name__).exception('Manual image upload failed for job %s', job_id)
        raise HTTPException(503, 'Chưa xác nhận được kết quả tải ảnh. Hãy bấm Làm mới để kiểm tra trước khi gửi lại.') from None


@router.post("/input-batches/{batch_id}/phased/jobs/{job_id}/image/regenerate", status_code=202)
async def phased_regenerate_image(batch_id: UUID, job_id: UUID, body: PhasedImageRegenerate):
    from agent.db import production_phased
    try:
        result = await production_phased.regenerate_image(
            str(batch_id), str(job_id), str(body.expected_asset_id) if body.expected_asset_id else None, body.image_prompt,
            accept_unknown=body.accept_unknown,
            image_model=body.image_model, image_thinking=body.image_thinking, image_resolution=body.image_resolution)
    except production_phased.PhasedError as exc:
        raise _input_error(exc) from None
    if not result:
        raise HTTPException(404, "Production input batch not found.")
    return result


@router.post('/input-batches/{batch_id}/phased/jobs/{job_id}/retry-upload', status_code=202)
async def phased_retry_upload(batch_id: UUID, job_id: UUID):
    """Manually re-queue ONE upload attempt for a terminally-failed reference."""
    from agent.db import production_phased
    try:
        result = await production_phased.retry_upload(str(batch_id), str(job_id))
    except production_phased.PhasedError as exc:
        raise _input_error(exc) from None
    if not result:
        raise HTTPException(404, 'Production input batch not found.')
    return result


@router.post('/input-batches/{batch_id}/phased/discard-pending')
async def phased_discard_pending(batch_id: UUID, body: PhasedDiscardPending):
    """Operator discard: close every UNSENT pending request of the batch.

    Only requests with no external operation id and no dispatch are closed;
    anything already sent to Google stays fail-closed untouched.
    """
    if not body.confirm:
        raise HTTPException(422, 'Xác nhận discard-pending bằng confirm=true.')
    from agent.db.production_workflow import discard_batch_pending
    result = await discard_batch_pending(str(batch_id))
    if result is None:
        raise HTTPException(404, 'Production input batch not found.')
    return result


# ── Mid-flight Flow target switch (PHASED) ──────────────────────────────────

@router.get('/input-batches/{batch_id}/retarget')
async def phased_retarget_state(batch_id: UUID):
    from agent.db import production_input, production_retarget, schema
    async with schema._db_lock:
        if not await production_input._one(await schema.get_db(),
                                           'SELECT id FROM production_input_batch WHERE id=?', (str(batch_id),)):
            raise HTTPException(404, 'Production input batch not found.')
    return await production_retarget.state(str(batch_id))


@router.post('/input-batches/{batch_id}/retarget/preview')
async def phased_retarget_preview(batch_id: UUID, body: PhasedRetargetPreview):
    """Read-only: validate the selected tab and count what would move."""
    from agent.db import production_retarget
    try:
        return await production_retarget.preview(str(batch_id), body.target.model_dump(mode='json', exclude_none=True))
    except production_retarget.RetargetError as exc:
        raise _input_error(exc) from None


@router.post('/input-batches/{batch_id}/retarget/apply', status_code=202)
async def phased_retarget_apply(batch_id: UUID, body: PhasedRetargetApply):
    """Pin the batch to the new target and prepare its media; never generates."""
    from agent.db import production_retarget
    try:
        return await production_retarget.apply(
            str(batch_id), body.target.model_dump(mode='json', exclude_none=True),
            body.revision, body.idempotency_key)
    except production_retarget.RetargetError as exc:
        raise _input_error(exc) from None


@router.post('/input-batches/{batch_id}/retarget/continue', status_code=202)
async def phased_retarget_continue(batch_id: UUID, body: PhasedRetargetContinue):
    """Queue only evidence-eligible missing parts on the new target."""
    from agent.db import production_retarget
    try:
        return await production_retarget.continue_after_switch(str(batch_id), body.revision)
    except production_retarget.RetargetError as exc:
        raise _input_error(exc) from None


@router.post('/input-batches/{batch_id}/retarget/media/{asset_id}/retry', status_code=202)
async def phased_retarget_media_retry(batch_id: UUID, asset_id: UUID):
    from agent.db import production_retarget
    try:
        return await production_retarget.retry_media(str(batch_id), str(asset_id))
    except production_retarget.RetargetError as exc:
        raise _input_error(exc) from None


@router.get("/input-assets/{asset_id}/file")
async def input_asset_file(asset_id: str):
    from fastapi.responses import FileResponse
    from agent.db import production_input, schema
    try:
        UUID(asset_id)
    except ValueError:
        raise HTTPException(404, "Production input asset not found.") from None
    async with schema._db_lock:
        row = await production_input._one(await schema.get_db(), "SELECT * FROM production_input_asset WHERE id=?", (asset_id,))
    if not row:
        raise HTTPException(404, "Production input asset not found.")
    asset = production_input._asset(row)
    try:
        path = production_input.confined_input(asset["input_batch_id"], asset["local_path"])
        if not path.is_file() or path.stat().st_size != asset["metadata"]["size_bytes"]:
            raise ValueError
    except (OSError, ValueError):
        raise HTTPException(404, "Verified planning image is not available.") from None
    return FileResponse(path, media_type=asset["metadata"]["content_type"])


@router.post("/jobs", response_model=ProductionJob, status_code=201)
async def create(body: ProductionJobCreate):
    try:
        return await production.create_job(body)
    except production.ProductionValidationError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/jobs/bulk")
async def create_bulk(body: ProductionBulkCreate, request: Request):
    key = request.headers.get("Idempotency-Key", "").strip()
    if not key:
        raise HTTPException(422, "Idempotency-Key is required.")
    try:
        result, created = await production.create_jobs_bulk(body, key)
    except production.ProductionValidationError as exc:
        status = 409 if "Idempotency key" in str(exc) else 422
        raise HTTPException(status, str(exc)) from None
    from fastapi.responses import JSONResponse
    return JSONResponse(result, status_code=201 if created else 200)


@router.get("/jobs", response_model=list[ProductionJob])
async def list_all(
    status: JobFilter | None = None,
    search: str | None = Query(default=None, min_length=1, max_length=100),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    include_archived_completed: bool = False,
):
    return await production.list_jobs(status=status, search=search, limit=limit, offset=offset, include_archived_completed=include_archived_completed)


@router.post("/batches", response_model=ProductionBatch, status_code=202)
async def create_batch(body: ProductionBatchCreate):
    import asyncio
    from agent.db import production_batch
    try:
        batch_id, created = await production_batch.create_batch(
            job_ids=[str(job_id) for job_id in body.job_ids], run_all=body.run_all,
            idempotency_key=body.idempotency_key, target=body.target,
        )
    except production_batch.BatchValidationError as exc:
        raise HTTPException(409, str(exc)) from exc
    # Schedule on both first submission and idempotent API retries. The
    # coordinator claims each item atomically, so this also resumes work whose
    # previous background dispatch was interrupted without activating jobs twice.
    asyncio.create_task(production_batch.dispatch_batch(batch_id))
    return await production_batch.get_batch(batch_id)


@router.get("/batches", response_model=list[ProductionBatch])
async def list_batches(limit: int = Query(default=50, ge=1, le=100), offset: int = Query(default=0, ge=0)):
    from agent.db import production_batch
    return await production_batch.list_batches(limit=limit, offset=offset)


@router.get("/batches/eligible")
async def batch_eligible():
    from agent.db import production_batch
    ids = await production_batch.eligible_ids()
    return {"count": len(ids), "job_ids": ids}


@router.get("/batches/{batch_id}", response_model=ProductionBatch)
async def get_batch(batch_id: str):
    from agent.db import production_batch
    batch = await production_batch.reconcile_batch(batch_id)
    if batch is None:
        raise HTTPException(404, "Production batch not found.")
    return batch


@router.patch("/jobs/{job_id}", response_model=ProductionJob)
async def update(job_id: str, body: ProductionJobUpdate):
    try:
        job = await production.update_job(job_id, body)
    except production.ProductionValidationError as exc:
        raise HTTPException(409, str(exc)) from exc
    if job is None:
        raise HTTPException(404, "Production job not found.")
    return job


@router.post("/jobs/{job_id}/duplicate", response_model=ProductionJob, status_code=201)
async def duplicate(job_id: str):
    job = await production.duplicate_job(job_id)
    if job is None:
        raise HTTPException(404, "Production job not found.")
    return job


@router.post("/jobs/{job_id}/archive", response_model=ProductionJob)
async def archive(job_id: str):
    try:
        job = await production.set_archived(job_id, True)
    except production.ProductionValidationError as exc:
        raise HTTPException(409, str(exc)) from exc
    if job is None:
        raise HTTPException(404, "Production job not found.")
    return job


@router.delete("/jobs/{job_id}/archive", response_model=ProductionJob)
async def unarchive(job_id: str):
    try:
        job = await production.set_archived(job_id, False)
    except production.ProductionValidationError as exc:
        raise HTTPException(409, str(exc)) from exc
    if job is None:
        raise HTTPException(404, "Production job not found.")
    return job


@router.delete("/jobs/{job_id}", status_code=204)
async def delete(job_id: str, expected_revision: str | None = None):
    try:
        deleted = await production.delete_job(job_id, expected_revision)
    except production.ProductionValidationError as exc:
        raise HTTPException(409, str(exc)) from exc
    if deleted is None:
        raise HTTPException(404, "Production job not found.")


@router.get("/jobs/{job_id}/management")
async def inspect_management(job_id: str):
    from agent.db.production_management import inspect
    result = await inspect(job_id)
    if result is None:
        raise HTTPException(404, "Production job not found.")
    return result


@router.get("/jobs/{job_id}", response_model=ProductionJob)
async def get(job_id: str):
    job = await production.get_job(job_id)
    if job is None:
        raise HTTPException(404, "Production job not found.")
    return job


@router.post("/jobs/{job_id}/clips/{position}/retry", response_model=ProductionJob, status_code=202)
async def retry_clip(job_id: str, position: int):
    from agent.db.production_workflow import retry_stalled_clip
    try:
        job = await retry_stalled_clip(job_id, position)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    if job is None:
        raise HTTPException(404, "Production job not found.")
    return job


@router.post("/jobs/{job_id}/run", response_model=ProductionJob, status_code=202)
async def run(job_id: str):
    from agent.db.production_workflow import run_job
    job = await run_job(job_id, "FINAL")
    if job is None:
        raise HTTPException(404, "Production job not found.")
    return job


def _download_name(name: str) -> str:
    plain = unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode().lower()
    safe = re.sub(r'[^a-z0-9]+', '-', plain).strip('-')[:80]
    return f"{safe or 'production-video'}.mp4"


@router.get("/assets/{asset_id}/thumbnail")
async def asset_thumbnail(asset_id: str):
    from fastapi.responses import Response
    from agent.services.production_thumbnails import thumbnail, ThumbnailUnavailable
    try:
        data = await thumbnail(asset_id)
    except ThumbnailUnavailable:
        raise HTTPException(404, "Thumbnail unavailable.", headers={"Cache-Control": "no-store"}) from None
    # Recheck source identity on every visit; the server reuses durable JPEG bytes.
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.get("/assets/{asset_id}/file")
async def asset_file(asset_id: str, download: bool = False):
    from uuid import UUID
    from fastapi.responses import FileResponse
    from agent.db import schema
    from agent.services.production_assets import confined, OutputError
    try:
        UUID(asset_id)
    except ValueError:
        raise HTTPException(404, "Production asset not found.") from None
    async with schema._db_lock:
        db = await schema.get_db()
        row = await production._one(db, "SELECT * FROM production_asset WHERE id=?", (asset_id,))
        retained = await production._one(db, 'SELECT * FROM production_retained_final WHERE id=?', (asset_id,)) if not row else None
        if retained:
            from agent.services.production_lifecycle import retained_asset
            row = retained_asset(retained)
    if not row:
        raise HTTPException(404, "Production asset not found.")
    asset = production._asset(row)
    if asset['metadata'].get('local_cleanup', {}).get('state') in ('PENDING', 'CLEANED'):
        raise HTTPException(410, 'Local intermediate was cleaned or cleanup is unresolved; automatic download is disabled.')
    if asset['kind'] == 'GENERATED_IMAGE' and asset['status'] == 'COMPLETED' and not asset['metadata'].get('local_verified'):
        from agent.services.production_assets import ensure_generated_image
        from agent.services.flow_client import get_flow_client
        try:
            await ensure_generated_image(asset, get_flow_client())
        except OutputError as exc:
            raise HTTPException(503, str(exc)) from None
        async with schema._db_lock:
            asset = production._asset(await production._one(await schema.get_db(), 'SELECT * FROM production_asset WHERE id=?', (asset_id,)))
    image = asset['kind'] in ('REFERENCE', 'GENERATED_IMAGE') and asset['metadata'].get('local_verified')
    video = asset['status'] == 'COMPLETED' and asset['kind'] in ('CLIP', 'FINAL_VIDEO') and asset['download_status'] == 'COMPLETED'
    if not (image or video) or not asset['local_path']:
        raise HTTPException(404, "Verified local output is not available.")
    try:
        path = confined(asset['job_id'], asset['local_path'])
        if not path.is_file() or path.stat().st_size != asset['metadata'].get('size_bytes'):
            raise OutputError('Missing or changed output')
    except (OSError, ValueError):
        raise HTTPException(404, "Verified local output is not available.") from None
    filename = path.name
    disposition = 'inline'
    if download and asset['kind'] == 'FINAL_VIDEO':
        job = await production.get_job(asset['job_id'])
        filename, disposition = _download_name(job['name'] if job else retained['name'] if retained else 'production-video'), 'attachment'
    return FileResponse(path, media_type=asset['metadata']['content_type'] if image else 'video/mp4',
                        filename=filename, content_disposition_type=disposition)


@router.post('/jobs/{job_id}/references', response_model=ProductionJob, status_code=201)
async def upload_references(job_id: str, request: Request):
    from agent.services.production_references import attach_references
    return await attach_references(job_id, request)


@router.delete('/jobs/{job_id}/references/{asset_id}', response_model=ProductionJob)
async def remove_reference(job_id: str, asset_id: str):
    from agent.services.production_references import delete_reference
    return await delete_reference(job_id, asset_id)
