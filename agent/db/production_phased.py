"""Phased Batch review gate: whole-batch images first, then explicit per-image review.

Phased jobs reuse the existing IMAGE execution target and IMAGE_READY boundary. This
module never generates anything itself: it records review decisions and, on an
explicit request, queues exactly one new image version through FlowKit's request
queue so the existing worker, claim and evidence rules stay authoritative.
"""
import re
from uuid import uuid4

from agent.db import crud, schema
from agent.db.production import ProductionValidationError, _get_job, _insert_asset, _one, _rows
from agent.db.production_management import assert_not_cleaning, cleanup_pending
from agent.db.production_workflow import HOLD, _new_attempt, _update, transaction, _age_seconds, UPLOAD_VERIFY_TIMEOUT
from agent.materials import get_material
from agent.models.production import ProductionAssetCreate
from agent.worker._parsing import _is_uuid

PHASED_SCHEMA = """
CREATE TABLE IF NOT EXISTS production_media_review (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES production_job(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('IMAGE','CLIP')),
    clip_id TEXT,
    asset_id TEXT NOT NULL UNIQUE,
    version_no INTEGER NOT NULL CHECK(version_no > 0),
    prompt TEXT,
    decision TEXT NOT NULL DEFAULT 'PENDING' CHECK(decision IN ('PENDING','APPROVED','REJECTED')),
    decided_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    CHECK((kind = 'CLIP') = (clip_id IS NOT NULL)),
    FOREIGN KEY(job_id, asset_id) REFERENCES production_asset(job_id, id) ON DELETE CASCADE,
    FOREIGN KEY(job_id, clip_id) REFERENCES production_clip(job_id, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS production_media_review_job ON production_media_review(job_id, kind, version_no);
"""

REVIEW_MODES = ("AUTO", "PHASED", "HYBRID")


def is_review_mode(mode):
    return mode in ("PHASED", "HYBRID")


class PhasedError(ValueError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


# MIG-01: a database first migrated before HYBRID existed keeps the ALTER-added
# CHECK(review_mode IN ('AUTO','PHASED')). SQLite cannot alter a CHECK in place,
# so the only way to admit HYBRID is the documented table rebuild, done here
# only for tables whose stored schema still rejects it.
_REVIEW_MODE = r'(?:"review_mode"|`review_mode`|\[review_mode\]|review_mode)'
_REVIEW_MODE_CHECK = re.compile(
    rf"CHECK\s*\(\s*(?:(?:\"[^\"]+\"|`[^`]+`|\[[^\]]+\]|[A-Za-z_][\w$]*)\s*\.\s*)?"
    rf"{_REVIEW_MODE}\s+IN\s*\(([^()]*)\)\s*\)",
    re.IGNORECASE,
)
_CREATE_TABLE_NAME = re.compile(
    r"^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?P<name>\"[^\"]+\"|`[^`]+`|\[[^\]]+\]|[A-Za-z_][\w$]*)",
    re.IGNORECASE,
)
_REVIEW_MODE_TABLES = ("production_input_batch", "production_job")
_TEMP_TABLE_SUFFIX = "__review_mode_migration"


def _check_allows_hybrid(values):
    return re.search(r"\bHYBRID\b", values, re.IGNORECASE) is not None


def _rejects_hybrid(definition):
    return any(not _check_allows_hybrid(match.group(1))
               for match in _REVIEW_MODE_CHECK.finditer(definition or ""))


def _relaxed_definition(definition):
    """Append HYBRID to every review_mode CHECK that lacks it, keeping the rest verbatim."""
    pieces, end = [], 0
    for match in _REVIEW_MODE_CHECK.finditer(definition or ""):
        if _check_allows_hybrid(match.group(1)):
            continue
        pieces.append(definition[end:match.start(1)])
        pieces.append(match.group(1).rstrip() + ", 'HYBRID'")
        end = match.end(1)
    if not pieces:
        return definition
    pieces.append(definition[end:])
    return "".join(pieces)


def _renamed_definition(definition, name):
    match = _CREATE_TABLE_NAME.match(definition or "")
    if not match:
        raise RuntimeError(f"Unrecognized table definition for {name}")
    return definition[:match.start("name")] + '"' + name + '"' + definition[match.end("name"):]


async def _schema_artifacts(db, table):
    cursor = await db.execute(
        "SELECT type, name, sql FROM sqlite_master "
        "WHERE tbl_name=? AND type IN ('index','trigger') AND sql IS NOT NULL ORDER BY type, name",
        (table,),
    )
    return await cursor.fetchall()


async def _create_schema_artifacts(db, artifacts):
    for _kind, _name, statement in artifacts:
        await db.execute(statement)


async def _rebuild_table(db, table, definition, artifacts):
    temporary = table + _TEMP_TABLE_SUFFIX
    cursor = await db.execute(f"PRAGMA table_info({table})")
    quoted = ", ".join('"' + row[1].replace('"', '""') + '"' for row in await cursor.fetchall())
    await db.execute(f'DROP TABLE IF EXISTS "{temporary}"')
    await db.execute(_renamed_definition(definition, temporary))
    await db.execute(f'INSERT INTO "{temporary}" ({quoted}) SELECT {quoted} FROM "{table}"')
    expected = (await (await db.execute(f'SELECT COUNT(*) FROM "{table}"')).fetchone())[0]
    copied = (await (await db.execute(f'SELECT COUNT(*) FROM "{temporary}"')).fetchone())[0]
    if copied != expected:
        raise RuntimeError(f"{table}: copied {copied} of {expected} rows")
    await db.execute(f'DROP TABLE "{table}"')
    await db.execute(f'ALTER TABLE "{temporary}" RENAME TO "{table}"')
    await _create_schema_artifacts(db, artifacts)
    stored = await (await db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,))).fetchone()
    if not stored or _rejects_hybrid(stored[0]):
        raise RuntimeError(f"{table}: rebuild left a review_mode CHECK that rejects HYBRID")


async def _relax_review_mode_checks(db):
    rebuilds = []
    for table in _REVIEW_MODE_TABLES:
        stored = await (await db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,))).fetchone()
        if stored and _rejects_hybrid(stored[0]):
            rebuilds.append((table, _relaxed_definition(stored[0]), await _schema_artifacts(db, table)))
    if not rebuilds:
        return
    foreign_keys = (await (await db.execute("PRAGMA foreign_keys")).fetchone())[0]
    await db.commit()  # PRAGMA foreign_keys is a no-op inside a transaction
    await db.execute("PRAGMA foreign_keys=OFF")
    if (await (await db.execute("PRAGMA foreign_keys")).fetchone())[0]:
        raise RuntimeError("Could not disable foreign keys for the review_mode rebuild")
    try:
        await db.execute("BEGIN IMMEDIATE")
        try:
            for table, definition, artifacts in rebuilds:
                await _rebuild_table(db, table, definition, artifacts)
            violations = await (await db.execute("PRAGMA foreign_key_check")).fetchall()
            if violations:
                raise RuntimeError(
                    f"foreign_key_check found {len(violations)} violation(s) after review_mode rebuild")
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    finally:
        if foreign_keys:
            await db.execute("PRAGMA foreign_keys=ON")


async def migrate(db):
    """Add missing review columns, then relax a legacy CHECK that predates HYBRID."""
    await db.executescript(PHASED_SCHEMA)
    mode = "TEXT NOT NULL DEFAULT 'AUTO' CHECK(review_mode IN ('AUTO','PHASED','HYBRID'))"
    for table in _REVIEW_MODE_TABLES:
        columns = {row[1] for row in await (await db.execute(f"PRAGMA table_info({table})")).fetchall()}
        if "review_mode" not in columns:
            await db.execute(f"ALTER TABLE {table} ADD COLUMN review_mode {mode}")
    columns = {row[1] for row in await (await db.execute("PRAGMA table_info(production_job)")).fetchall()}
    if "approved_image_asset_id" not in columns:
        await db.execute("ALTER TABLE production_job ADD COLUMN approved_image_asset_id TEXT")
    attempts = {row[1] for row in await (await db.execute('PRAGMA table_info(production_attempt)')).fetchall()}
    if attempts and 'image_engine' not in attempts:
        await db.execute("ALTER TABLE production_attempt ADD COLUMN image_engine TEXT CHECK(image_engine IN ('FLOW','MUSE','MANUAL'))")
    await db.commit()
    await _relax_review_mode_checks(db)


VERSION_ERRORS = {"FAILED": "Tạo ảnh lỗi. Bấm Tạo lại để thử lại.",
                   "UNKNOWN": "Chưa rõ kết quả lần tạo trước. Tạo lại có thể tốn thêm lượt."}


def _version_status(asset, req):
    if asset and asset["status"] == "COMPLETED" and _is_uuid(asset.get("flow_media_id") or ""):
        return "READY"
    if not req:
        return "UNKNOWN"
    if req["status"] in ("PENDING", "PROCESSING"):
        return "GENERATING"
    if req["status"] == "COMPLETED" and _is_uuid(req.get("media_id") or "") and req.get("output_url"):
        return "READY"
    if req["status"] == "FAILED" and not (req.get("error_message") or "").startswith(HOLD):
        return "FAILED"
    # Missing evidence and timed-out submissions share a display state, not a retry policy.
    return "UNKNOWN"


async def _image_versions(db, job):
    reviews = {r["asset_id"]: r for r in await _rows(
        db, "SELECT * FROM production_media_review WHERE job_id=? AND kind='IMAGE'", (job["id"],))}
    by_id = {a["id"]: a for a in job["assets"]}
    versions = []
    for attempt in job["attempts"]:
        if attempt["stage"] != "GENERATING_IMAGE" or not attempt.get("output_asset_id"):
            continue
        asset = by_id.get(attempt["output_asset_id"])
        req = await _one(db, "SELECT * FROM request WHERE id=?", (attempt["request_id"],)) if attempt.get("request_id") else None
        engine = attempt.get('image_engine') or 'FLOW'
        muse_error = None
        local = engine in ('MANUAL', 'MUSE') and asset and asset['status'] == 'COMPLETED' and asset['metadata'].get('local_verified')
        status = ('READY' if local else 'FAILED') if engine == 'MANUAL' else _version_status(asset, req)
        if engine == 'MUSE':
            task = await _one(db, 'SELECT status,error_code FROM production_muse_image_task WHERE attempt_id=?', (attempt['id'],))
            status = ('READY' if local else {'PENDING': 'GENERATING', 'SUBMITTED': 'GENERATING',
                       'FAILED': 'FAILED'}.get((task or {}).get('status'), 'UNKNOWN'))
            muse_error = {
                'AUTH': 'Muse cần đăng nhập lại.', 'NOT_SENT': 'Muse chưa gửi prompt.',
                'MODEL_REFUSED': 'Muse trả về từ chối tạo ảnh.', 'QUOTA': 'Muse báo hết quota; chưa xác nhận ảnh đã tạo hay chưa.',
                'RESULT_UNVERIFIED': 'Chưa xác minh được tệp ảnh gốc Muse.',
                'UNKNOWN_AFTER_SEND': 'Muse có thể đã nhận prompt. Không tự gửi lại.',
                'INTERRUPTED': 'Gateway khởi động lại sau khi có thể đã gửi prompt.',
                'RECEIPT_UNCONFIRMED': 'Chưa xác nhận được task Muse. Không tự gửi lại.',
            }.get((task or {}).get('error_code'))
        review = reviews.get(attempt["output_asset_id"])
        has_attempt_img_cfg = bool(attempt.get('image_model') or (req and req.get('image_model')))
        ver_img_model = attempt.get('image_model') or (req.get('image_model') if req else None) or job.get('image_model')
        ver_img_thinking = (attempt.get('image_thinking') or (req.get('image_thinking') if req else None)) if has_attempt_img_cfg else job.get('image_thinking')
        ver_img_res = (attempt.get('image_resolution') or (req.get('image_resolution') if req else None)) if has_attempt_img_cfg else job.get('image_resolution')
        versions.append({
            "asset_id": attempt["output_asset_id"], "version": attempt["attempt_number"], "status": status,
            'image_engine': engine,
            'image_model': ver_img_model, 'image_thinking': ver_img_thinking, 'image_resolution': ver_img_res,
            'config_warning': asset['metadata'].get('config_warning') if asset else None,
            'aspect_warning': bool(local and asset['metadata'].get('aspect_warning')),
            'history_only': bool(local and asset['metadata'].get('history_only')),
            "decision": "APPROVED" if job.get("approved_image_asset_id") == attempt["output_asset_id"]
                        else review["decision"] if review else "PENDING",
            "prompt": review["prompt"] if review else None,
            "preview_url": f"/api/production/assets/{attempt['output_asset_id']}/file"
                           if asset and asset["status"] == "COMPLETED" else None,
            "error": muse_error or VERSION_ERRORS.get(status),
            "created_at": attempt["created_at"], "_request": req, "_asset": asset, "_attempt": attempt,
        })
    if versions and not reviews:
        # Before the first regeneration the only prompt ever used is the job prompt.
        for version in versions:
            version["prompt"] = job["image_prompt"]
    return versions


def _regenerate_block(job, versions, cleaning):
    """Return a user-facing reason, or None when one new image version may be queued."""
    if not is_review_mode(job.get("review_mode")):
        return "Chỉ job theo giai đoạn mới tạo lại ảnh riêng lẻ."
    from agent.services.muse_image import LOCAL_PROJECT_ID
    if job.get('flowkit_project_id') == LOCAL_PROJECT_ID:
        return 'Lô dùng Muse, không gửi tạo lại qua Flow.'
    if cleaning:
        return "Job đang được dọn dẹp."
    if job.get("archived_at"):
        return "Job đã lưu trữ."
    if job['execution_target'] == 'CLIPS' or any(a["stage"] == "GENERATING_CLIPS" for a in job["attempts"]):
        return "Job đã bắt đầu tạo clip; không thể đổi ảnh."
    if any(v["status"] == "GENERATING" for v in versions):
        return "Ảnh đang được tạo; chờ kết quả trước khi tạo lại."
    if job["current_stage"] != "GENERATING_IMAGE":
        return "Ảnh đầu tiên chưa được tạo. Hãy chạy tạo ảnh toàn lô trước."
    if job["status"] == "DRAFT" and job.get("boundary_state") != "IMAGE_READY":
        return "Ảnh của sản phẩm này chưa tạo xong."
    held_latest = versions and held_image_request(versions[-1]['_request'])
    if (job["status"] not in ("DRAFT", "FAILED", "WAITING_CONNECTION")
            and not (job['status'] == 'GENERATING_IMAGE' and held_latest)):
        return "Job đang chạy; chờ kết quả trước khi tạo lại."
    from agent.db.production import image_scene_id
    if not image_scene_id(job) or not job.get("flowkit_video_id"):
        return "Job chưa có cảnh Flow để tạo ảnh."
    if any(not _is_uuid(ref.get("flow_media_id") or "") for ref in job["references"]):
        return "Ảnh tham chiếu chưa tải lên Flow."
    return None


def manual_upload_block(job, versions, cleaning):
    if (job.get('review_mode'), job.get('video_engine')) != ('HYBRID', 'MUSE'):
        return 'Chỉ hỗ trợ tải ảnh tay trong Flow x Muse.'
    if job.get('archived_at') or cleaning:
        return 'Job đã lưu trữ hoặc đang được dọn dẹp.'
    if (job['execution_target'] == 'CLIPS' or job['current_stage'] in ('GENERATING_CLIPS', 'FINALIZING')
            or job['status'] == 'COMPLETED' or any(a['stage'] == 'GENERATING_CLIPS' for a in job['attempts'])
            or any(c.get('prompt_asset_id') or c.get('current_request_id') or c.get('output_asset_id')
                   for c in job['clips'])):
        return 'Job đã chốt ảnh cho JSON hoặc đã bắt đầu tạo clip.'
    if (any(v['status'] == 'GENERATING' for v in versions)
            or any(a['stage'] == 'PREPARING' and a['status'] in ('PENDING', 'PROCESSING') for a in job['attempts'])):
        return 'Còn lượt tạo ảnh hoặc tải tham chiếu đang xử lý.'
    return None


def held_image_request(request):
    return bool(request and request['status'] == 'FAILED'
                and (request.get('error_message') or '').startswith(HOLD)
                and not any(request.get(key) for key in ('request_id', 'media_id', 'output_url')))


def _selection(job, versions):
    """The image this product uses: the operator's explicit choice, else the newest finished version.

    A successful generation is accepted by default; a regeneration clears the explicit
    choice so its result takes over. Returns (version or None, "MANUAL" | "AUTO" | None).
    """
    chosen = next((v for v in versions if v["asset_id"] == job.get("approved_image_asset_id")), None)
    if chosen and chosen["status"] == "READY":
        return chosen, "MANUAL"
    ready = [v for v in versions if v["status"] == "READY" and not v['_attempt'].get('superseded_by_attempt_id')
             and not v.get('history_only')]
    return (ready[-1], "AUTO") if ready else (None, None)


def _image_state(job, versions, selection):
    if selection is None and versions and versions[-1].get('history_only'):
        versions = [v for v in versions if not v.get('history_only')]
        if not versions:
            return 'NOT_STARTED'
    if any(v["status"] == "GENERATING" for v in versions):
        return "REGENERATING" if len(versions) > 1 else "GENERATING"
    if versions:
        if selection == "MANUAL" or versions[-1]["status"] == "READY":
            return "READY"
        # A failed/unknown newest attempt is unresolved until regenerated or an older version is chosen.
        return versions[-1]["status"]
    if job["status"] == "FAILED":
        return "FAILED"
    if job["status"] == "WAITING_CONNECTION":
        return "WAITING"
    if job["status"] == "DRAFT" and not job["attempts"]:
        return "NOT_STARTED"
    return "GENERATING"


def _upload_retry_state(job, cleaning=None):
    """(eligible, reason) for manually retrying a terminally-failed reference
    upload on a PREPARING phased job. One manual click queues exactly one
    attempt; the automatic 180s/5-attempt recovery chain is never reset."""
    if not is_review_mode(job.get('review_mode')) or job.get('archived_at') or cleaning:
        return False, 'Job không đủ điều kiện thử lại upload.'
    if job['execution_target'] != 'IMAGE' or job['current_stage'] != 'PREPARING':
        return False, 'Job không đang ở bước upload ảnh tham chiếu.'
    pending_refs = [r for r in job['references'] if not _is_uuid(r.get('flow_media_id') or '')]
    if not pending_refs:
        return False, 'Ảnh tham chiếu đã upload xong.'
    for ref in pending_refs:
        attempts = [a for a in job['attempts']
                    if a['stage'] == 'PREPARING' and a.get('asset_id') == ref['id']]
        if not attempts:
            return False, 'Chưa có lần upload nào cho ảnh này.'
        last = attempts[-1]
        expired_hold = (last['status'] == 'PROCESSING'
                        and _age_seconds(last.get('dispatched_at') or last.get('updated_at')) >= UPLOAD_VERIFY_TIMEOUT)
        if any(a['status'] == 'PENDING' for a in attempts):
            return False, 'Còn upload đang chạy hoặc chưa xác định kết quả.'
        if last['status'] == 'PROCESSING' and not expired_hold:
            return False, 'Upload đang chờ xác minh kết quả (trong ngưỡng 180 giây).'
        if last['status'] not in ('FAILED', 'PROCESSING'):
            return False, 'Upload chưa ở trạng thái kết thúc.'
        if not ref.get('local_path'):
            return False, 'Không còn file ảnh gốc để upload.'
    return True, None


async def retry_upload(batch_id, job_id):
    """Queue exactly ONE manual upload attempt for a terminally-failed reference.

    The attempt is created PENDING/undispatched: the orchestrator's next tick
    claims it and performs the upload through the current Flow connection. The
    5 old attempts and their evidence are never touched."""
    from agent.services.flow_client import get_flow_client
    if not get_flow_client().connected:
        raise PhasedError('Extension chưa kết nối; hãy mở tab Flow rồi thử lại.')
    async with transaction() as db:
        item, job = await _phased_job(db, batch_id, job_id)
        if item is None:
            return None
        from agent.db.production_phased_pause import is_paused
        if await is_paused(db, batch_id, 'image'):
            raise PhasedError('Đang tạm dừng tạo ảnh cho lô này. Bấm Tiếp tục tạo ảnh rồi thử lại.')
        from agent.db import production_retarget
        await production_retarget.require_unlocked(db, batch_id)
        eligible, reason = _upload_retry_state(job)
        if not eligible:
            raise PhasedError(reason)
        ref = next(r for r in job['references'] if not _is_uuid(r.get('flow_media_id') or ''))
        # Close a long-unclear hold first (same fail-closed policy as the
        # automatic chain): a FAILED@PREPARING job never reaches reconcile's
        # upload block, so the explicit user action settles it here.
        stale = [a for a in job['attempts']
                 if a['stage'] == 'PREPARING' and a.get('asset_id') == ref['id']][-1]
        if stale['status'] == 'PROCESSING':
            await _update(db, 'production_attempt', stale['id'], status='FAILED')
        await _new_attempt(db, job_id, 'PREPARING', asset_id=ref['id'])
        await _update(db, 'production_asset', ref['id'], status='PENDING')
        await _update(db, 'production_job', job_id, status='PREPARING', current_stage='PREPARING', error=None)
    return await _review(db, batch_id)


async def _review_item(db, item, job):
    from agent.db.production_auto_retry import auto_streak
    versions = await _image_versions(db, job)
    cleaning = await cleanup_pending(db, job["id"])
    manual_block = manual_upload_block(job, versions, cleaning)
    block = _regenerate_block(job, versions, cleaning)
    selected, selection = _selection(job, versions)
    state = _image_state(job, versions, selection)
    video_block = await _video_block(db, job, versions, selected, state)
    upload_retry, upload_retry_reason = _upload_retry_state(job, cleaning)
    started = job['execution_target'] == 'CLIPS'
    clips_done = sum(c['status'] == 'COMPLETED' for c in job['clips'])
    public = [{k: v for k, v in version.items() if not k.startswith("_")} for version in versions]
    from agent.services.production_eligibility import unresolved_slots
    from agent.services import manual_image_acceptance
    unknown = manual_image_acceptance.ENABLED and job['review_mode'] == 'PHASED'
    if block is None:
        unresolved = [entry for entry in await unresolved_slots(db, job, 'GENERATING_IMAGE')
                      if not entry['attempt'].get('superseded_by_attempt_id')]
        if unresolved:
            unknown = unknown or job['review_mode'] == 'PHASED' or all(
                held_image_request(entry['request']) for entry in unresolved)
            if not unknown:
                block = 'Còn lượt tạo ảnh cần đối soát trước khi tạo lại.'
    error = None
    if state in ("FAILED", "UNKNOWN"):
        error = versions[-1]['error'] if versions else "Không chuẩn bị được ảnh sản phẩm gốc."
    return {
        "item_id": item["id"], "position": item["position"], "original_filename": item["original_filename"],
        "ref_asset_url": f"/api/production/input-assets/{item['ref_asset_id']}/file" if item.get("ref_asset_id") else None,
        "job_id": job["id"], "name": job["name"], "job_status": job["status"], "error": error,
        "image_prompt": job["image_prompt"], "image_state": state,
        "image_model": job.get("image_model"), "image_thinking": job.get("image_thinking"),
        "image_resolution": job.get("image_resolution"),
        "selected_asset_id": selected["asset_id"] if selected else None, "selection": selection,
        "current_asset_id": versions[-1]["asset_id"] if versions else None,
        "ready_for_video": video_block is None, "video_block_reason": video_block,
        "clips_started": started, "clips_completed": clips_done, "clips_total": len(job['clips']),
        "clip_state": ('READY' if job.get('boundary_state') == 'CLIPS_READY' else
                       'FAILED' if job['status'] == 'FAILED' else 'GENERATING') if started else 'NOT_STARTED',
        "can_regenerate": block is None, "regenerate_block_reason": block, "versions": public,
        "regenerate_requires_confirmation": unknown,
        "auto_count": auto_streak(versions),
        "can_retry_upload": upload_retry, "retry_upload_reason": upload_retry_reason,
        'can_upload_manual': manual_block is None, 'manual_upload_block_reason': manual_block,
    }


STATES = ("NOT_STARTED", "GENERATING", "REGENERATING", "WAITING", "READY", "FAILED", "UNKNOWN")


def _batch_phase(batch, items):
    if not batch["materialized_at"]:
        return "SETUP"
    if items and all(i['clip_state'] == 'READY' for i in items):
        return 'CLIPS_READY'
    if any(i['clips_started'] for i in items):
        return 'CLIP_GENERATION'
    if any(i["image_state"] in ("NOT_STARTED", "GENERATING", "REGENERATING", "WAITING") for i in items):
        return "IMAGE_GENERATION"
    if items and all(i["ready_for_video"] for i in items):
        return "IMAGES_READY"
    return "IMAGE_REVIEW"


async def _review(db, batch_id):
    batch = await _one(db, "SELECT * FROM production_input_batch WHERE id=?", (batch_id,))
    if not batch:
        return None
    exported = {}
    if batch['video_engine'] == 'MUSE' and batch['video_prompt_mode'] == 'JSON':
        for row in await _rows(db, """SELECT json_extract(p.value,'$.job_id') AS job_id,
                json_extract(p.value,'$.selected_asset_id') AS asset_id
                FROM production_prompt_manifest m, json_each(m.manifest,'$.products') p
                WHERE m.batch_id=? ORDER BY m.rowid DESC""", (batch_id,)):
            exported.setdefault(row['job_id'], row['asset_id'])
    items = []
    for item in await _rows(db, "SELECT * FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position", (batch_id,)):
        job = await _get_job(db, item["job_id"]) if item["job_id"] else None
        if job:
            entry = await _review_item(db, item, job)
            last_export = exported.get(job['id'])
            if last_export and entry['selected_asset_id'] and last_export != entry['selected_asset_id']:
                entry['ai_export_stale'] = True
            items.append(entry)
    counts = {state: sum(i["image_state"] == state for i in items) for state in STATES}
    phase = _batch_phase(batch, items)
    eligible = sum(i["ready_for_video"] for i in items)
    return {"batch_id": batch_id, "review_mode": batch["review_mode"], "video_prompt_mode": batch['video_prompt_mode'], "phase": phase,
            'image_engine': batch['image_engine'],
            "video_engine": batch['video_engine'],
            "total": len(items), "counts": counts, "items": items,
            "can_continue": eligible > 0, "eligible_count": eligible,
            "continue_block_reason": None if eligible else
                "Chưa có sản phẩm mới đủ điều kiện tạo clip." if items else "Lô chưa có sản phẩm."}


async def _video_block(db, job, versions, selected, state):
    from agent.db.production import waiting_video_prompts
    if waiting_video_prompts(job):
        return 'Chờ nhập JSON video'
    if job.get('review_mode') == 'HYBRID':
        return 'Google Vids adapter chưa sẵn sàng; chưa thể tạo clip.'
    if not is_review_mode(job.get('review_mode')) or job['execution_target'] != 'IMAGE':
        return 'Job đã chuyển giai đoạn hoặc không thuộc chế độ ảnh PHASED.'
    if job.get('archived_at') or await cleanup_pending(db, job['id']):
        return 'Job đã lưu trữ hoặc đang được dọn dẹp.'
    if any(a['stage'] == 'GENERATING_CLIPS' for a in job['attempts']):
        return 'Job đã bắt đầu tạo clip.'
    if state != 'READY' or not selected:
        return 'Ảnh chưa đạt hoặc đang tạo lại.'
    if job.get('video_prompt_mode') == 'JSON' and any(
            c.get('prompt_asset_id') != selected['asset_id'] for c in job['clips']):
        return 'Ảnh đang dùng khác ảnh đã gán JSON video. Chọn lại ảnh đã nhập JSON.'
    # An old chosen version never overrides an unresolved NEWER operation. Only
    # versions newer than the selected READY one can block: earlier failures are
    # history (the SP10 family — a late-READY regeneration must let the product
    # re-enter the clip phase).
    chosen = next((index for index, v in enumerate(versions) if v['asset_id'] == selected['asset_id']), None)
    for v in versions[0 if chosen is None else chosen + 1:]:
        req = v['_request']
        if (v['status'] in ('UNKNOWN', 'GENERATING') or not req
                or req['status'] not in ('COMPLETED', 'FAILED')
                or (req.get('error_message') or '').startswith(HOLD)):
            return 'Còn operation ảnh chưa xác định kết quả.'
    if job.get('approved_image_asset_id') and selected['asset_id'] != job['approved_image_asset_id']:
        return 'Phiên bản đã chọn không còn hợp lệ.'
    if (job['current_stage'] != 'GENERATING_IMAGE' or not job['clips']
            or any(not c.get('flowkit_scene_id') for c in job['clips'])
            or not job.get('flowkit_video_id')):
        return 'Job chưa có đủ cảnh để tạo clip.'
    from agent.db import production_retarget
    for ref in job['references']:
        # After a target switch the old project's media id is not valid on the
        # new project; only the per-target upload proves the reference exists.
        if await production_retarget.target_media(db, job, ref) is None:
            return 'Ảnh tham chiếu chưa sẵn sàng trên project Flow hiện tại.'
    asset = selected['_asset']
    if not asset:
        return 'Không tìm thấy asset ảnh đã chọn.'
    return None


async def continue_clips(batch_id, job_ids=None):
    """Atomically freeze each eligible image and advance it once; no RPC here.

    `job_ids` (optional) restricts the transition to the products the operator
    ticked. Unknown ids are refused before any job is touched, so a stale UI
    never advances a product that is not part of this batch."""
    async with transaction() as db:
        batch = await _one(db, 'SELECT * FROM production_input_batch WHERE id=?', (batch_id,))
        if not batch:
            return None
        if batch['review_mode'] == 'HYBRID':
            raise PhasedError('Google Vids adapter chưa sẵn sàng; chưa thể chuyển sang tạo clip.')
        if not is_review_mode(batch['review_mode']) or not batch['materialized_at']:
            raise PhasedError('Chỉ tiếp tục lô PHASED đã tạo Job.')
        items = await _rows(db, 'SELECT * FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position', (batch_id,))
        requested = None
        if job_ids is not None:
            requested = {str(job_id) for job_id in job_ids}
            if not requested:
                raise PhasedError('Chưa chọn sản phẩm nào để tạo video.', 400)
            known = {item['job_id'] for item in items if item['job_id']}
            if requested - known:
                raise PhasedError('Có sản phẩm đã chọn không thuộc lô này.', 400)
        from agent.db import production_retarget
        await production_retarget.require_unlocked(db, batch_id)
        transitioned = []
        for item in items:
            job = await _get_job(db, item['job_id']) if item['job_id'] else None
            if not job or (requested is not None and job['id'] not in requested):
                continue
            versions = await _image_versions(db, job)
            selected, selection = _selection(job, versions)
            if await _video_block(db, job, versions, selected, _image_state(job, versions, selection)):
                continue
            asset, req = selected['_asset'], selected['_request']
            if asset['status'] != 'COMPLETED' or not _is_uuid(asset.get('flow_media_id') or ''):
                await _update(db, 'production_asset', asset['id'], status='COMPLETED',
                              flow_media_id=req['media_id'], remote_url=req['output_url'])
                asset = dict(asset, flow_media_id=req['media_id'], remote_url=req['output_url'])
            from agent.services.flow_batch import INGREDIENTS_MODELS
            if job.get('video_model_key') in INGREDIENTS_MODELS:
                from agent.db import production_retarget
                media = await production_retarget.target_media(db, job, asset)
                if (not media or not _is_uuid(media[0]) or job['orientation'] != 'VERTICAL'
                        or not job.get('flow_target') or job.get('video_engine') != 'FLOW'):
                    raise PhasedError('Ingredients 10s requires approved Tab-2 target media, portrait and explicit binding.')
                if job.get('ingredient_media_id') and job['ingredient_media_id'] != media[0]:
                    raise PhasedError('Frozen Tab-2 ingredient cannot change.')
                await _update(db, 'production_job', job['id'], ingredient_media_id=media[0])
            await _update(db, 'production_job', job['id'], approved_image_asset_id=asset['id'],
                          generated_image_asset_id=asset['id'], execution_target='CLIPS',
                          status='PREPARING', boundary_state=None, error=None)
            transitioned.append(job['id'])
        result = await _review(db, batch_id)
        result['transitioned_job_ids'] = transitioned
        if not transitioned and batch.get('video_prompt_mode') == 'JSON':
            raise PhasedError('Chờ nhập JSON video')
        if requested is not None:
            result['skipped_job_ids'] = sorted(requested - set(transitioned))
        return result


async def review(batch_id):
    async with schema._db_lock:
        return await _review(await schema.get_db(), batch_id)


_ZIP_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _zip_entry_name(item, version, suffix):
    """One recognizable name per product: position, product name, version."""
    name = _ZIP_UNSAFE.sub('', str(item['name'] or 'san-pham')).strip() or 'san-pham'
    return f"{item['position']:02d} - {name} - v{version['version']}{suffix}"


async def images_zip(batch_id, job_ids):
    """One ZIP of exactly the in-use image of the requested products.

    Each product contributes one entry: the version `_selection` already
    resolves — the operator's explicit choice, else the newest finished
    version — never other versions. Read-only: nothing is created, downloaded
    from Flow or changed; only assets already verified locally are packed, and
    a product without such an image is skipped and reported by id. Returns
    (zip bytes, report with batch name, included entries and skipped job IDs) or None when
    the batch does not exist."""
    import io
    import zipfile
    from agent.db.production import _asset
    async with schema._db_lock:
        db = await schema.get_db()
        data = await _review(db, batch_id)
        if data is None:
            return None
        by_job = {item['job_id']: item for item in data['items']}
        included, skipped = [], []
        buffer = io.BytesIO()
        # Images are already compressed; STORED keeps the pack instant.
        with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_STORED) as archive:
            for job_id in dict.fromkeys(job_ids):
                item = by_job.get(job_id)
                version = next((v for v in (item or {}).get('versions', [])
                                if v['asset_id'] == item.get('selected_asset_id')), None) if item else None
                if item is None or version is None:
                    skipped.append(job_id)
                    continue
                try:
                    row = await _one(db, 'SELECT * FROM production_asset WHERE id=?', (version['asset_id'],))
                    raw, suffix = _zip_image(_asset(row) if row else None)
                    entry = _zip_entry_name(item, version, suffix)
                    archive.writestr(entry, raw)
                    included.append(entry)
                except (OSError, ValueError):
                    skipped.append(job_id)
        batch = await _one(db, 'SELECT name FROM production_input_batch WHERE id=?', (batch_id,))
        return buffer.getvalue(), {'batch_name': batch['name'], 'included': included, 'skipped': skipped}


def _zip_image(asset):
    """Read an already verified local image; never fetch or publish media."""
    from agent.services.production_assets import confined
    if not asset or not asset['local_path'] or not asset['metadata'].get('local_verified'):
        raise ValueError('LOCAL_IMAGE_MISSING')
    path = confined(asset['job_id'], asset['local_path'])
    if not path.is_file() or path.stat().st_size != asset['metadata'].get('size_bytes'):
        raise ValueError('LOCAL_IMAGE_CHANGED')
    return path.read_bytes(), path.suffix


async def _phased_job(db, batch_id, job_id):
    batch = await _one(db, "SELECT review_mode FROM production_input_batch WHERE id=?", (batch_id,))
    if not batch:
        return None, None
    if not is_review_mode(batch["review_mode"]):
        raise PhasedError("Lô này không dùng chế độ theo giai đoạn.")
    item = await _one(db, "SELECT * FROM production_input_batch_item WHERE input_batch_id=? AND job_id=?", (batch_id, job_id))
    if not item:
        raise PhasedError("Job không thuộc lô này.", 404)
    try:
        await assert_not_cleaning(db, job_id)
    except ProductionValidationError as exc:
        raise PhasedError(str(exc)) from None
    job = await _get_job(db, job_id)
    if not job or not is_review_mode(job.get("review_mode")):
        raise PhasedError("Job này không dùng chế độ theo giai đoạn.")
    return item, job


async def _ensure_reviews(db, job, versions):
    """Freeze the prompt of versions created before review rows existed."""
    for version in versions:
        if not await _one(db, "SELECT id FROM production_media_review WHERE asset_id=?", (version["asset_id"],)):
            await db.execute("""INSERT INTO production_media_review (id,job_id,kind,asset_id,version_no,prompt,decision)
                VALUES (?,?,'IMAGE',?,?,?,'PENDING')""",
                (str(uuid4()), job["id"], version["asset_id"], version["version"], version["prompt"] or job["image_prompt"]))


async def select_image(batch_id, job_id, asset_id):
    """Persist the operator's choice of one exact finished version ("Dùng phiên bản này")."""
    async with transaction() as db:
        item, job = await _phased_job(db, batch_id, job_id)
        if item is None:
            return None
        from agent.db import production_retarget
        await production_retarget.require_unlocked(db, batch_id)
        if job['execution_target'] == 'CLIPS' or any(a["stage"] == "GENERATING_CLIPS" for a in job["attempts"]):
            raise PhasedError(f"{job['name']}: đã bắt đầu tạo clip; không thể đổi ảnh.")
        versions = await _image_versions(db, job)
        if any(v["status"] == "GENERATING" for v in versions):
            raise PhasedError(f"{job['name']}: đang tạo lại ảnh; chờ kết quả trước khi đổi phiên bản.")
        version = next((v for v in versions if v["asset_id"] == asset_id), None)
        if not version:
            raise PhasedError(f"{job['name']}: phiên bản ảnh không thuộc job này.")
        if version["status"] != "READY":
            raise PhasedError(f"{job['name']}: phiên bản ảnh này không dùng được.")
        if job.get('video_engine') == 'MUSE' and any(c.get('prompt_asset_id') not in (None, asset_id) for c in job['clips']):
            raise PhasedError('Ảnh này khác phiên bản đã gán JSON video.')
        asset, req = version["_asset"], version["_request"]
        if version['image_engine'] in ('MANUAL', 'MUSE'):
            try:
                _zip_image(asset)
            except (OSError, ValueError):
                raise PhasedError('File ảnh thủ công không còn hợp lệ.') from None
        elif asset["status"] != "COMPLETED" or not _is_uuid(asset.get("flow_media_id") or ""):
            # The worker recorded the result on the request only; persist it on the asset once.
            await _update(db, "production_asset", asset_id, status="COMPLETED",
                          flow_media_id=req["media_id"], remote_url=req["output_url"])
        await _ensure_reviews(db, job, versions)
        now = crud._now()
        await db.execute("""UPDATE production_media_review SET decision='PENDING',decided_at=NULL,updated_at=?
            WHERE job_id=? AND kind='IMAGE' AND decision='APPROVED' AND asset_id<>?""", (now, job_id, asset_id))
        await db.execute("UPDATE production_media_review SET decision='APPROVED',decided_at=?,updated_at=? WHERE asset_id=?",
                         (now, now, asset_id))
        values = dict(approved_image_asset_id=asset_id, generated_image_asset_id=asset_id)
        if job["current_stage"] == "GENERATING_IMAGE" and job["status"] in ("FAILED", "WAITING_CONNECTION"):
            # Every image attempt is terminal and a valid version is chosen: rest at the image boundary.
            values.update(status="DRAFT", boundary_state="IMAGE_READY", error=None)
        await _update(db, "production_job", job_id, **values)
        return await _review(db, batch_id)


async def close_terminal_image_attempts(db, job):
    """Close still-open image attempts whose request is already terminal.

    A job resting at the IMAGE_READY boundary gets no reconciler tick, so a
    failed regeneration can leave its attempt PENDING/PROCESSING forever while
    the unique active-generation index refuses every new attempt. Same terminal
    writes as _consume; a PENDING attempt with a terminal request is stale by
    definition — that request can never run again."""
    from agent.db.production_workflow import _update
    for attempt in job["attempts"]:
        if attempt["stage"] != "GENERATING_IMAGE" or attempt["status"] not in ("PENDING", "PROCESSING") or not attempt.get("request_id"):
            continue
        req = await _one(db, "SELECT status,error_message FROM request WHERE id=?", (attempt["request_id"],))
        if not req or req["status"] not in ("FAILED", "COMPLETED"):
            continue
        if attempt.get('superseded_by_attempt_id') or (req.get('error_message') or '').startswith(HOLD):
            continue  # A local hold does not establish a remote failure.
        if req["status"] == "FAILED":
            await _update(db, "production_attempt", attempt["id"], status="FAILED",
                          error="Flow generation failed. Review this attempt before a targeted retry.")
            if attempt.get("output_asset_id"):
                await _update(db, "production_asset", attempt["output_asset_id"], status="FAILED")
        else:
            await _update(db, "production_attempt", attempt["id"], status="COMPLETED", error=None)


async def regenerate_image(batch_id, job_id, expected_asset_id, image_prompt=None, auto=False, *,
                           accept_unknown=False, image_model=None, image_thinking=None, image_resolution=None):
    """Queue exactly one new image version for one job; older versions stay untouched.

    Per-image `image_model` / `image_thinking` / `image_resolution` apply ONLY to
    this attempt/request and never mutate the job, batch, or any other image."""
    async with transaction() as db:
        item, job = await _phased_job(db, batch_id, job_id)
        if item is None:
            return None
        from agent.services import manual_image_acceptance
        if manual_image_acceptance.ENABLED and (auto or job.get('review_mode') != 'PHASED' or not accept_unknown):
            raise PhasedError('Acceptance mode requires an explicitly confirmed manual PHASED image retry.')
        from agent.db import production_retarget
        await production_retarget.require_unlocked(db, batch_id)
        from agent.db.production_phased_pause import is_paused
        if await is_paused(db, batch_id, 'image'):
            raise PhasedError('Đang tạm dừng tạo ảnh cho lô này. Bấm Tiếp tục tạo ảnh rồi thử lại.')
        versions = await _image_versions(db, job)
        block = _regenerate_block(job, versions, await cleanup_pending(db, job_id))
        if block:
            raise PhasedError(block)
        from agent.services import production_eligibility as eligibility
        unresolved = [entry for entry in await eligibility.unresolved_slots(db, job, 'GENERATING_IMAGE')
                      if not entry['attempt'].get('superseded_by_attempt_id')]
        if unresolved:
            if auto:
                from agent.db.production_auto_retry import item_eligible, unknown_age, UNKNOWN_TIMEOUT_S
                cfg = await _one(db, 'SELECT image_enabled,max_attempts FROM production_auto_retry WHERE batch_id=?',
                                 (batch_id,))
                allowed = (
                    cfg and cfg['image_enabled'] and versions and versions[-1]['status'] == 'UNKNOWN'
                    and item_eligible(versions, cfg['max_attempts'])
                    and all(held_image_request(entry['request'])
                            and not entry['attempt'].get('external_operation_id')
                            and (unknown_age({'_attempt': entry['attempt'], '_request': entry['request']}) or 0)
                            >= UNKNOWN_TIMEOUT_S for entry in unresolved)
                )
            else:
                allowed = accept_unknown and (job['review_mode'] == 'PHASED' or all(
                    held_image_request(entry['request']) for entry in unresolved))
            if not allowed:
                raise PhasedError(f"{job['name']}: Lần gửi ảnh trước chưa được xác định — chưa thể gửi lại.")
        current = versions[-1]["asset_id"] if versions else None
        if expected_asset_id != current:
            raise PhasedError("Ảnh đã thay đổi. Làm mới trạng thái rồi thử lại.")
        # Pin the CURRENT runtime connection for this manual image regeneration —
        # the same request-local routing manual VIDEO regeneration uses. Without
        # it the dispatch falls back to the job's frozen flow_target, which dies
        # (FLOW_TARGET_CONNECTION_MISMATCH, before any RPC) on every extension
        # reconnect. A missing/ambiguous Flow tab refuses the click cleanly.
        from agent.services.flow_client import get_flow_client
        try:
            target = await get_flow_client().manual_regenerate_target(
                job["flowkit_project_id"], job.get("flow_target"))
        except ValueError as exc:
            raise PhasedError(str(exc)) from None
        # Free the active-attempt slot from any stale open attempt before queuing.
        await close_terminal_image_attempts(db, job)
        await _ensure_reviews(db, job, versions)
        now = crud._now()
        await db.execute("""UPDATE production_media_review SET decision='REJECTED',decided_at=?,updated_at=?
            WHERE job_id=? AND kind='IMAGE' AND decision IN ('PENDING','APPROVED')""", (now, now, job_id))
        prompt = (image_prompt or "").strip() or job["image_prompt"]
        if prompt != job["image_prompt"]:
            material = get_material(job["material"]) or await _one(db, "SELECT * FROM material WHERE id=?", (job["material"],))
            prefix = (material or {}).get("scene_prefix") or ""
            scene_prompt = f"{prefix} {prompt}" if prefix and not prompt.startswith(prefix) else prompt
            from agent.db.production import image_scene_id
            scenes = {c['flowkit_scene_id'] for c in job['clips'] if c.get('flowkit_scene_id')}
            scenes.add(image_scene_id(job))
            for sid in scenes - {None}:
                await _update(db, "scene", sid, prompt=prompt, image_prompt=scene_prompt)
        await _update(db, "production_job", job_id, image_prompt=prompt, approved_image_asset_id=None)
        # Resolve per-attempt Flow image config (override applies ONLY to this attempt/request).
        from agent.services.flow_batch import normalize_flow_image_config
        eff_model = image_model if image_model is not None else job.get("image_model")
        if image_model is not None and image_model != job.get("image_model"):
            eff_thinking = image_thinking
            eff_resolution = image_resolution
        else:
            eff_thinking = image_thinking if image_thinking is not None else job.get("image_thinking")
            eff_resolution = image_resolution if image_resolution is not None else job.get("image_resolution")
        try:
            eff_model, eff_thinking, eff_resolution = normalize_flow_image_config(
                eff_model, eff_thinking, eff_resolution)
        except ValueError as exc:
            raise PhasedError(str(exc), 422) from None
        # REGENERATE_IMAGE always dispatches; GENERATE_IMAGE would be skipped once the scene has an image.
        from agent.db.production import image_scene_id
        rid = await crud.insert_request(db, "REGENERATE_IMAGE", orientation=job["orientation"],
                                        scene_id=image_scene_id(job),
                                        project_id=job["flowkit_project_id"], video_id=job["flowkit_video_id"])
        if eff_model is not None:
            await db.execute(
                "UPDATE request SET image_model=?,image_thinking=?,image_resolution=? WHERE id=?",
                (eff_model, eff_thinking, eff_resolution, rid),
            )
        asset_id = await _insert_asset(db, job_id, ProductionAssetCreate(kind="GENERATED_IMAGE"))
        # Exempt the new row from the unique active slot only until the old rows
        # point to it; their status and request evidence remain intact.
        attempt_id = await _new_attempt(db, job_id, "GENERATING_IMAGE", request_id=rid,
                                         output_asset_id=asset_id, auto=auto, flow_target=target,
                                         independent=bool(unresolved))
        if eff_model is not None:
            await db.execute(
                "UPDATE production_attempt SET image_model=?,image_thinking=?,image_resolution=? WHERE id=?",
                (eff_model, eff_thinking, eff_resolution, attempt_id),
            )
        if unresolved:
            marker = 'AUTO_UNKNOWN_SUPERSEDED' if auto else 'MANUAL_UNKNOWN_SUPERSEDED'
            for entry in unresolved:
                old = entry['attempt']
                await _update(db, 'production_attempt', old['id'], superseded_by_attempt_id=attempt_id,
                              canonical_at=None, error=f'{marker}: remote cancellation is not confirmed.')
            await _update(db, 'production_attempt', attempt_id, independent_generation=0,
                          retry_of_attempt_id=(versions[-1]['_attempt'] if versions else unresolved[-1]['attempt'])['id'])
        # Request-local routing evidence, exactly like manual clip regeneration.
        import json as _json
        await _update(db, "production_asset", asset_id,
                      metadata=_json.dumps({"manual_regenerate_target": target}))
        number = (await _one(db, "SELECT attempt_number FROM production_attempt WHERE id=?", (attempt_id,)))["attempt_number"]
        await db.execute("""INSERT INTO production_media_review (id,job_id,kind,asset_id,version_no,prompt,decision)
            VALUES (?,?,'IMAGE',?,?,?,'PENDING')""", (str(uuid4()), job_id, asset_id, number, prompt))
        result = await _review(db, batch_id)
    manual_image_acceptance.grant(rid, attempt_id)
    return result
