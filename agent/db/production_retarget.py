"""Mid-flight Flow account/project switch for one PHASED batch.

The switch is split into explicit, durable steps so a restart, a lost response
or a repeated click can never create a second generation or leave a job half
old / half new:

1. ``preview`` is read-only: it validates the live tab and counts what moves.
2. ``apply`` pins the batch into ``SWITCHING`` (no dispatch anywhere), snapshots
   every existing attempt's target, closes requests that were queued but never
   sent, and creates the NEW project's video/scene mapping plus the per-target
   media rows that must exist on the new target (references / approved image).
3. the orchestrator's ``prepare_tick`` uploads those media one row at a time;
   an unclear upload is held as UNKNOWN — it is never re-sent automatically.
4. ``continue_after_switch`` queues ONLY evidence-eligible missing parts with
   the new target snapshot and releases the dispatch block. It does not run
   until the operator clicks it.

Old attempts keep their own ``flow_target`` snapshot and their request keeps
the old project/scene ids, so a late poll/callback still reconciles against the
target it was actually sent to.
"""
import base64
import json
import logging
import os
from pathlib import Path
from uuid import UUID, uuid5

from agent.config import BASE_DIR
from agent.db import crud, schema
from agent.db.production import ProductionValidationError, _get_job, _one, _rows, _insert_asset
from agent.db.production_phased_pause import IMAGE_PAUSED, image_dispatch
from agent.db.production_workflow import (
    CONNECTION_WAIT, HOLD, _new_attempt, _queue, _rejection, _update, transaction,
)
from agent.models.production import ProductionAssetCreate
from agent.services import production_eligibility as eligibility
from agent.services.flow_target import target_json, target_value, target_scope
from agent.worker._parsing import _is_error, _is_uuid

logger = logging.getLogger(__name__)

#: Upload attempts spent this process when the diagnostic budget
#: (FLOWKIT_RETARGET_UPLOAD_BUDGET) is in force; see prepare_tick.
_upload_budget_spent = 0

#: Written on a request/attempt that was queued but never claimed. Such a turn
#: never reached Google, so replacing it cannot abandon a paid render.
RETARGET_UNSENT = "PRODUCTION_RETARGET_UNSENT"

SWITCHING = "SWITCHING"
PREPARED = "PREPARED"
CONTINUING = "CONTINUING"
APPLIED = "APPLIED"
FAILED = "FAILED"
LOCKED_STATUSES = (SWITCHING, PREPARED, CONTINUING)

MEDIA_PENDING = "PENDING"
MEDIA_UPLOADING = "UPLOADING"
MEDIA_COMPLETED = "COMPLETED"
MEDIA_UNKNOWN = "UNKNOWN"
MEDIA_FAILED = "FAILED"

RETARGET_SCHEMA = """
CREATE TABLE IF NOT EXISTS production_retarget (
    batch_id TEXT PRIMARY KEY REFERENCES production_input_batch(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'IDLE',
    target TEXT,
    previous_targets TEXT,
    idempotency_key TEXT,
    error TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE TABLE IF NOT EXISTS production_retarget_job (
    batch_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    target_key TEXT,
    progress TEXT,
    error TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(batch_id, job_id)
);
CREATE TABLE IF NOT EXISTS production_target_media (
    target_key TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    flow_media_id TEXT,
    remote_url TEXT,
    error TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(target_key, asset_id)
);
CREATE INDEX IF NOT EXISTS production_target_media_status
    ON production_target_media(job_id, status);
"""


class RetargetError(ValueError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


async def migrate(db):
    await db.executescript(RETARGET_SCHEMA)
    await db.commit()


def target_key(target):
    value = target_value(target)
    return f"{value['project_id']}|{value.get('account_path') or ''}"


def _now():
    return crud._now()


# ── Read helpers ──────────────────────────────────────────────────────────────

async def _state_row(db, batch_id):
    return await _one(db, "SELECT * FROM production_retarget WHERE batch_id=?", (batch_id,))


async def blocked(db, job_id):
    """True while the job's batch is owned by an unfinished target switch."""
    row = await _one(db, '''SELECT r.status FROM production_retarget r
        JOIN production_input_batch_item i ON i.input_batch_id=r.batch_id
        WHERE i.job_id=?''', (job_id,))
    return bool(row and row["status"] in LOCKED_STATUSES)


async def require_unlocked(db, batch_id):
    row = await _state_row(db, batch_id)
    if row and row["status"] in LOCKED_STATUSES:
        from agent.db.production_phased import PhasedError
        raise PhasedError("Đang đổi tài khoản/Project Flow; chờ bước chuẩn bị hoàn tất rồi bấm Tiếp tục.")


async def is_retargeted(db, job):
    row = await _one(db, "SELECT target_key FROM production_retarget_job WHERE job_id=? LIMIT 1", (job["id"],))
    if not row or not job.get("flow_target"):
        return False
    return row["target_key"] == target_key(job["flow_target"])


async def target_media(db, job, asset):
    """(media_id, url) for one asset on the job's CURRENT target, or None.

    Non-retargeted jobs keep the asset's own Flow media. A retargeted job may
    only use the media uploaded to (or verified for) the new project, never the
    old project's id — even though the asset row still stores the old id. An
    asset produced *after* the switch by a send snapshotted to this same target
    needs no upload: its own media id was created on this project.
    """
    if asset is None:
        return None
    if not await is_retargeted(db, job):
        if _is_uuid(asset.get("flow_media_id") or ""):
            return asset["flow_media_id"], asset.get("remote_url")
        return None
    row = await _one(db, "SELECT * FROM production_target_media WHERE target_key=? AND asset_id=?",
                     (target_key(job["flow_target"]), asset["id"]))
    if row and row["status"] == MEDIA_COMPLETED and _is_uuid(row.get("flow_media_id") or ""):
        return row["flow_media_id"], row.get("remote_url") or asset.get("remote_url")
    if _is_uuid(asset.get("flow_media_id") or ""):
        attempt = await _one(db, '''SELECT flow_target FROM production_attempt
            WHERE output_asset_id=? AND request_id IS NOT NULL
            ORDER BY rowid DESC LIMIT 1''', (asset["id"],))
        if (attempt and attempt.get("flow_target")
                and target_key(attempt["flow_target"]) == target_key(job["flow_target"])):
            return asset["flow_media_id"], asset.get("remote_url")
    return None


async def _media_rows_for_job(db, batch_id, job_id):
    return await _rows(db, '''SELECT m.* FROM production_target_media m
        JOIN production_retarget_job j ON j.job_id=m.job_id AND j.target_key=m.target_key
        WHERE j.batch_id=? AND j.job_id=? ORDER BY m.kind, m.asset_id''', (batch_id, job_id))


async def _job_media_ready(db, batch_id, job_id):
    rows = await _media_rows_for_job(db, batch_id, job_id)
    return all(row["status"] == MEDIA_COMPLETED for row in rows)


def _public_state(row, jobs, media):
    return {
        "batch_id": row["batch_id"], "revision": row["revision"], "status": row["status"],
        "target": target_value(row["target"]) if row.get("target") else None,
        "previous_targets": json.loads(row.get("previous_targets") or "[]"),
        "error": row.get("error"),
        "jobs": [dict(job_id=j["job_id"], status=j["status"], target_key=j["target_key"],
                      progress=json.loads(j.get("progress") or "{}"), error=j.get("error")) for j in jobs],
        "media": [dict(asset_id=m["asset_id"], job_id=m["job_id"], kind=m["kind"], status=m["status"],
                       error=m.get("error")) for m in media],
        "can_continue": row["status"] == PREPARED,
        "locked": row["status"] in LOCKED_STATUSES,
    }


async def state(batch_id):
    async with schema._db_lock:
        db = await schema.get_db()
        row = await _state_row(db, batch_id)
        if not row:
            return {"batch_id": batch_id, "revision": 0, "status": "IDLE", "target": None,
                    "previous_targets": [], "error": None, "jobs": [], "media": [],
                    "can_continue": False, "locked": False}
        jobs = await _rows(db, "SELECT * FROM production_retarget_job WHERE batch_id=? ORDER BY job_id", (batch_id,))
        media = await _rows(db, '''SELECT m.* FROM production_target_media m
            JOIN production_retarget_job j ON j.job_id=m.job_id AND j.target_key=m.target_key
            WHERE j.batch_id=? ORDER BY m.job_id, m.kind''', (batch_id,))
        return _public_state(row, jobs, media)


def _target_key_of_job(job):
    return target_key(job["flow_target"]) if job.get("flow_target") else None


async def _reference_path(ref):
    """Local bytes of a reference asset; None when they are not on disk."""
    local = ref.get("local_path")
    if not local:
        return None
    path = Path(local)
    if not path.is_absolute():
        path = BASE_DIR / path
    return path if path.is_file() else None


async def _needed_media(db, job):
    """What must exist on the new target for this job to keep working.

    Clip phase still needs the reference characters (``continue-clips`` and the
    reconciler refuse a job whose references are not on the current project) and
    the approved image every remaining i2v clip starts from. A job whose clips
    are all complete needs neither: its Final is assembled from local media.
    """
    references = []
    image = None
    clip_phase = (job["execution_target"] in ("CLIPS", "FINAL")
                  or any(a["stage"] == "GENERATING_CLIPS" for a in job["attempts"]))
    if clip_phase:
        missing = any(clip["status"] != "COMPLETED" or not clip.get("output_asset_id")
                      for clip in job["clips"])
        if missing:
            references = list(job["references"])
            if job.get("approved_image_asset_id"):
                image = next((a for a in job["assets"] if a["id"] == job["approved_image_asset_id"]), None)
    else:
        references = list(job["references"])
        from agent.db import production_phased as images
        versions = await images._image_versions(db, job)
        selected, _ = images._selection(job, versions)
        if selected:
            image = selected.get("_asset")
    return clip_phase, references, image


def _media_plan(job, references, image):
    plan = []
    for ref in references:
        plan.append(dict(asset=ref, kind="REFERENCE"))
    if image is not None:
        plan.append(dict(asset=image, kind="GENERATED_IMAGE"))
    return plan


# ── Preview (read-only) ───────────────────────────────────────────────────────

async def _live_client():
    from agent.services.flow_client import get_flow_client
    return get_flow_client()


async def _validate_live(client, target):
    target = target_value(target)
    try:
        listing = await client.list_flow_tabs()
    except Exception:
        raise RetargetError("Chưa đọc được danh sách tab Flow. Mở Extension rồi thử lại.") from None
    matches = [tab for tab in listing.get("tabs") or [] if tab.get("binding") == target]
    if len(matches) != 1:
        raise RetargetError("Tab/project đã thay đổi hoặc không còn mở. Chọn lại tab Flow.")
    if not client.has_bound_connection(target["connection_id"]):
        raise RetargetError("Kết nối Extension của tab đã đổi. Chọn lại tab Flow.")
    return target, str(matches[0].get("name") or target["project_id"])[:200]


async def preview(batch_id, target):
    client = await _live_client()
    target, project_name = await _validate_live(client, target)
    async with schema._db_lock:
        db = await schema.get_db()
        batch = await _one(db, "SELECT * FROM production_input_batch WHERE id=?", (batch_id,))
        if not batch:
            raise RetargetError("Không tìm thấy lô.", 404)
        if batch["review_mode"] != "PHASED":
            raise RetargetError("Chỉ áp dụng cho lô PHASED.")
        row = await _state_row(db, batch_id)
        if row and row["status"] == SWITCHING:
            raise RetargetError("Đang có một lần đổi đích chưa chuẩn bị xong.")
        jobs, blocked_items, media, currents = [], [], [], set()
        clips_total = clips_completed = clips_eligible = 0
        for item in await _rows(db, "SELECT * FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position", (batch_id,)):
            job = await _get_job(db, item["job_id"]) if item["job_id"] else None
            if not job:
                continue
            if job.get("archived_at"):
                blocked_items.append(dict(job_id=job["id"], position=item["position"], name=job["name"],
                                          scope="JOB", reason="Job đã lưu trữ."))
                continue
            if job.get("flow_target"):
                currents.add(target_json(job["flow_target"]))
            clip_phase, references, image = await _needed_media(db, job)
            job_missing = 0
            for clip in job["clips"]:
                clips_total += 1
                if clip["status"] == "COMPLETED" and clip["output_asset_id"]:
                    clips_completed += 1
                    continue
                job_missing += 1
                eligible, reason = await eligibility.clip_guard(db, job, clip)
                if eligible:
                    clips_eligible += 1
                else:
                    blocked_items.append(dict(job_id=job["id"], position=item["position"], name=job["name"],
                                              scope="CLIP", clip_position=clip["position"], reason=reason))
            if clip_phase and job_missing and not image:
                blocked_items.append(dict(job_id=job["id"], position=item["position"], name=job["name"],
                                          scope="JOB", reason="Chưa có ảnh đã chốt để chuyển sang project mới."))
            if not clip_phase:
                from agent.db import production_phased as images
                versions = await images._image_versions(db, job)
                selected, _ = images._selection(job, versions)
                if not selected and versions:
                    allowed, reason = await eligibility.image_guard(db, job, allow_completed=False)
                    if not allowed:
                        blocked_items.append(dict(job_id=job["id"], position=item["position"],
                                                  name=job["name"], scope="JOB", reason=reason))
            for entry in _media_plan(job, references, image):
                asset = entry["asset"]
                exists = bool(await _reference_path(asset))
                media.append(dict(job_id=job["id"], name=job["name"], asset_id=asset["id"],
                                  kind=entry["kind"], local_available=exists,
                                  reason=None if exists else "Cần tải/giữ bản local trước khi chuyển."))
            if clip_phase:
                # Completed clips stay on the OLD target. Final assembly needs their
                # bytes locally (Flow media ids are project-bound), so surface any
                # clip without a verified local copy as media to preserve. This
                # never blocks the still-missing clips on the new target.
                for clip in job["clips"]:
                    if clip["status"] != "COMPLETED" or not clip.get("output_asset_id"):
                        continue
                    asset = next((a for a in job["assets"] if a["id"] == clip["output_asset_id"]), None)
                    if not asset:
                        continue
                    local = bool(await _reference_path(asset))
                    media.append(dict(job_id=job["id"], name=job["name"], asset_id=asset["id"],
                                      kind="CLIP", clip_position=clip["position"],
                                      local_available=local,
                                      reason=None if local else
                                      "Clip đã xong trên đích cũ; giữ/nhập bản local đã xác minh trước khi ghép Final."))
            jobs.append(dict(job_id=job["id"], position=item["position"], name=job["name"],
                             phase="CLIPS" if clip_phase else "IMAGE",
                             missing_clips=job_missing, clips=len(job["clips"])))
        return {
            "batch_id": batch_id, "revision": row["revision"] if row else 0,
            "current_targets": [json.loads(value) for value in sorted(currents)],
            "target": target, "project_name": project_name,
            "phase": "CLIPS" if any(job["phase"] == "CLIPS" for job in jobs) else "IMAGE",
            "jobs_total": len(jobs), "clips_total": clips_total,
            "clips_completed": clips_completed, "clips_eligible": clips_eligible,
            "jobs": jobs, "blocked": blocked_items, "media": media,
            "warnings": ([] if target.get("account_path") else
                         ["Tab không có /u/N/: tài khoản Google chưa được xác minh, chỉ dùng khi DEV đã bật explicit-tab."]),
            "apply_hint": "Lưu đích mới chỉ đổi mapping/chuẩn bị media; không tạo generation. "
                          "Sau khi chuẩn bị xong, bấm Tiếp tục phần đủ điều kiện.",
        }


# ── Apply ─────────────────────────────────────────────────────────────────────

async def _snapshot_attempts(db, job, old_target):
    old = target_json(old_target) if old_target else None
    for attempt in job["attempts"]:
        if attempt.get("flow_target"):
            continue
        if old is None:
            continue
        await _update(db, "production_attempt", attempt["id"], flow_target=old)


async def _close_unsent(db, job):
    """Requests queued but never claimed cannot have reached Google."""
    closed = 0
    for attempt in job["attempts"]:
        if attempt["stage"] not in ("GENERATING_IMAGE", "GENERATING_CLIPS"):
            continue
        if attempt["status"] not in ("PENDING", "PROCESSING") or attempt.get("dispatched_at"):
            continue
        request = await _one(db, "SELECT * FROM request WHERE id=?", (attempt["request_id"],)) if attempt.get("request_id") else None
        if not request or request["status"] != "PENDING" or request.get("request_id"):
            continue
        await _update(db, "request", request["id"], status="FAILED", error_message=RETARGET_UNSENT)
        await _update(db, "production_attempt", attempt["id"], status="FAILED", error=RETARGET_UNSENT)
        closed += 1
    return closed


async def _close_rejected_legacy(db, job, target):
    """Free the active-generation slot held by a legacy attempt Google provably rejected.

    ``_close_unsent`` covers never-claimed requests. A claimed send that Google
    answered with a named rejection stays behind as a slot-active attempt with
    the OLD target snapshot: once continue re-points the clip's
    ``current_request_id`` the reconciler no longer matches that attempt, so it
    keeps ``PROCESSING`` forever and the unique index refuses the replacement
    INSERT (the production 500). The evidence classifier verdict that ALLOWS this
    continuation (REJECTED: Google answered, no operation, no media, no
    transport ambiguity) is exactly the proof the old send produced nothing, so
    the attempt here gets the same terminal writes ``_consume`` makes for a
    FAILED request. Attempts carrying THIS switch's target, sends whose request
    is still open and any unresolved verdict stay untouched (fail-closed)."""
    current = target_json(target)
    closed = 0
    for attempt in job["attempts"]:
        if attempt["stage"] != "GENERATING_CLIPS":
            continue
        if attempt["status"] not in ("PENDING", "PROCESSING"):
            continue
        # This switch's own attempt is guarded by _queued_for_target, not closed.
        if attempt.get("flow_target") == current:
            continue
        if (attempt.get("superseded_by_attempt_id") or attempt.get("stalled_at")
                or attempt.get("independent_generation") or not attempt.get("request_id")):
            continue
        request = await _one(db, "SELECT * FROM request WHERE id=?", (attempt["request_id"],))
        if request and request["status"] in ("PENDING", "PROCESSING"):
            continue  # a real worker turn may still own this outcome
        kind, _ = eligibility.classify(attempt, request,
                                       eligibility.events(job["id"], attempt.get("request_id")))
        if kind != eligibility.REJECTED:
            continue
        await _update(db, "production_attempt", attempt["id"], status="FAILED",
                      error=_rejection(request.get("error_message") or '')
                      or 'Flow generation failed. Review this attempt before a targeted retry.')
        if attempt.get("output_asset_id"):
            await _update(db, "production_asset", attempt["output_asset_id"], status="FAILED")
        closed += 1
    return closed


async def _copy_mapping(db, job, target, key):
    """Create (or reuse) the job's video/scenes inside the new Flow project.

    A job that was never mapped is left unmapped on purpose: the existing
    reconciler creates its mapping in ``flowkit_project_id`` (now the new
    project) with the real prompts on the first tick. Creating empty scenes
    here would freeze them without prompts and break generation.
    """
    old_video, old_project = job.get("flowkit_video_id"), job.get("flowkit_project_id")
    old_scenes = {clip["id"]: clip.get("flowkit_scene_id") for clip in job["clips"]}
    if not old_video:
        return dict(video_id=None, scenes={}, old_project=old_project,
                    old_video_id=None, old_scenes=old_scenes), None
    if any(not scene_id for scene_id in old_scenes.values()):
        return None, "Job chưa có đủ cảnh Flow cũ để chuyển."
    vid = str(uuid5(UUID(job["id"]), f"retarget-video:{key}"))
    await db.execute("INSERT OR IGNORE INTO video (id,project_id,title,orientation) VALUES (?,?,?,?)",
                     (vid, target["project_id"], job["name"], job["orientation"]))
    if old_project:
        await db.execute("INSERT OR IGNORE INTO project_character(project_id,character_id) "
                         "SELECT ?,character_id FROM project_character WHERE project_id=?",
                         (target["project_id"], old_project))
    new_scenes = {}
    image_sid = None
    if job.get('image_scene_id'):
        old_image = await _one(db, 'SELECT * FROM scene WHERE id=?', (job['image_scene_id'],))
        if not old_image:
            return None, 'Job chưa có cảnh ảnh Flow cũ để chuyển.'
        image_sid = str(uuid5(UUID(job['id']), f'retarget-image:{key}'))
        await db.execute('''INSERT OR IGNORE INTO scene
            (id,video_id,display_order,prompt,image_prompt,character_names,chain_type,source)
            VALUES (?,?,1,?,?,?,'ROOT','root')''',
            (image_sid, vid, old_image['prompt'], old_image['image_prompt'], old_image['character_names']))
    for clip in job["clips"]:
        sid = str(uuid5(UUID(job["id"]), f"retarget-scene:{key}:{clip['id']}"))
        old_scene = await _one(db, "SELECT * FROM scene WHERE id=?", (clip["flowkit_scene_id"],))
        old_scene = old_scene or {}
        await db.execute('''INSERT OR IGNORE INTO scene
            (id,video_id,display_order,prompt,image_prompt,video_prompt,character_names,chain_type,source,transition_prompt)
            VALUES (?,?,?,?,?,?,?,'ROOT','root',?)''',
            (sid, vid, clip["position"],
             old_scene.get("prompt") or job.get("image_prompt"),
             old_scene.get("image_prompt") or job.get("image_prompt"),
             old_scene.get("video_prompt") or clip.get("prompt"),
             old_scene.get("character_names"), old_scene.get("transition_prompt")))
        new_scenes[clip["id"]] = sid
    return dict(video_id=vid, scenes=new_scenes, image_scene_id=image_sid, old_project=old_project,
                old_video_id=old_video, old_scenes=old_scenes), None


async def _map_job(db, batch_id, item, job, target, key):
    """Pin one job to the new target without touching its attempt history."""
    await _snapshot_attempts(db, job, job.get("flow_target"))
    closed = await _close_unsent(db, job)
    mapping, blocked_reason = await _copy_mapping(db, job, target, key)
    if mapping is None:
        await db.execute('''INSERT INTO production_retarget_job
            (batch_id,job_id,status,target_key,progress,error,updated_at) VALUES (?,?,'BLOCKED',?,?,?,?)
            ON CONFLICT(batch_id,job_id) DO UPDATE SET status=excluded.status,target_key=excluded.target_key,
            progress=excluded.progress,error=excluded.error,updated_at=excluded.updated_at''',
            (batch_id, job["id"], key, json.dumps(dict(closed_unsent=closed)), blocked_reason, _now()))
        return "BLOCKED"
    await _update(db, "production_job", job["id"], flowkit_project_id=target["project_id"],
                   flowkit_video_id=mapping["video_id"], flow_target=target_json(target), error=None)
    if job.get('video_prompt_mode') == 'JSON':
        await _update(db, 'production_job', job['id'], image_scene_id=mapping.get('image_scene_id'))
    for clip in job["clips"]:
        await _update(db, "production_clip", clip["id"], flowkit_scene_id=mapping["scenes"].get(clip["id"]))
    clip_phase, references, image = await _needed_media(db, job)
    status, error, media = "PREPARED", None, _media_plan(job, references, image)
    if clip_phase and not any(clip["status"] != "COMPLETED" or not clip.get("output_asset_id")
                              for clip in job["clips"]):
        media = []  # nothing left to generate on the new target
    elif clip_phase and image is None:
        status, error, media = "BLOCKED", "Chưa có ảnh đã chốt để chuyển sang project mới.", []
    if status == "PREPARED":
        for entry in media:
            if entry["kind"] == "REFERENCE" and not (await _reference_path(entry["asset"])):
                status, error, media = "BLOCKED", "Ảnh tham chiếu không còn bản local để chuyển.", []
                break
    for entry in media:
        asset = entry["asset"]
        # Re-saving the same target must not re-send an upload whose outcome is
        # unknown: only the operator's explicit per-row retry may do that.
        await db.execute('''INSERT INTO production_target_media
            (target_key,asset_id,job_id,kind,status,flow_media_id,remote_url,error,updated_at)
            VALUES (?,?,?,?,?,NULL,NULL,NULL,?)
            ON CONFLICT(target_key,asset_id) DO UPDATE SET
              status=CASE WHEN production_target_media.status IN ('COMPLETED','UNKNOWN')
                          THEN production_target_media.status ELSE 'PENDING' END,
              error=CASE WHEN production_target_media.status='UNKNOWN'
                         THEN production_target_media.error ELSE NULL END,
              updated_at=excluded.updated_at''',
            (key, asset["id"], job["id"], entry["kind"], MEDIA_PENDING, _now()))
    progress = dict(old_project=mapping["old_project"], old_video_id=mapping["old_video_id"],
                    old_scenes=mapping["old_scenes"], new_video_id=mapping["video_id"],
                    new_scenes=mapping["scenes"], closed_unsent=closed)
    await db.execute('''INSERT INTO production_retarget_job
        (batch_id,job_id,status,target_key,progress,error,updated_at) VALUES (?,?,?,?,?,?,?)
        ON CONFLICT(batch_id,job_id) DO UPDATE SET status=excluded.status,target_key=excluded.target_key,
        progress=excluded.progress,error=excluded.error,updated_at=excluded.updated_at''',
        (batch_id, job["id"], status, key, json.dumps(progress), error, _now()))
    return status


async def _settle(db, batch_id):
    row = await _state_row(db, batch_id)
    if not row or row["status"] in (APPLIED, FAILED):
        return
    pending = await _one(db, '''SELECT count(*) n FROM production_target_media m
        JOIN production_retarget_job j ON j.job_id=m.job_id AND j.target_key=m.target_key
        WHERE j.batch_id=? AND m.status IN (?,?) AND j.status NOT IN ('BLOCKED','FAILED')''',
        (batch_id, MEDIA_PENDING, MEDIA_UPLOADING))
    if pending and pending["n"]:
        # Only a job that can still continue keeps the batch in SWITCHING; the
        # remaining uploads of an already-blocked job are not needed to proceed.
        return
    # A media row that will not arrive on its own blocks exactly its own job, so
    # the operator sees which part cannot continue on the new target.
    for media in await _rows(db, '''SELECT m.job_id, m.status, m.error FROM production_target_media m
            JOIN production_retarget_job j ON j.job_id=m.job_id AND j.target_key=m.target_key
            WHERE j.batch_id=? AND m.status IN (?,?)''', (batch_id, MEDIA_UNKNOWN, MEDIA_FAILED)):
        await db.execute("UPDATE production_retarget_job SET status='BLOCKED',error=?,updated_at=? "
                         "WHERE batch_id=? AND job_id=? AND status NOT IN ('BLOCKED','FAILED')",
                         (media.get("error") or "Media chưa sẵn sàng trên đích mới.",
                          _now(), batch_id, media["job_id"]))
    jobs = await _rows(db, "SELECT * FROM production_retarget_job WHERE batch_id=?", (batch_id,))
    blocked_jobs = [j for j in jobs if j["status"] in ("BLOCKED", "FAILED")]
    error = ("Chưa chuyển được media sang đích mới: " + "; ".join(
        f"{j['job_id'][:8]} — {j.get('error')}" for j in blocked_jobs[:3])) if blocked_jobs else None
    await db.execute("UPDATE production_retarget SET status=?,error=?,updated_at=? WHERE batch_id=?",
                     (PREPARED, error, _now(), batch_id))


async def apply(batch_id, target, revision, idempotency_key):
    client = await _live_client()
    target = target_value(target)
    target, project_name = await _validate_live(client, target)
    key = target_key(target)
    async with transaction() as db:
        batch = await _one(db, "SELECT * FROM production_input_batch WHERE id=?", (batch_id,))
        if not batch:
            raise RetargetError("Không tìm thấy lô.", 404)
        if batch["review_mode"] != "PHASED":
            raise RetargetError("Chỉ áp dụng cho lô PHASED.")
        row = await _state_row(db, batch_id)
        if (row and row.get("idempotency_key") == idempotency_key
                and row.get("target") == target_json(target)):
            pass  # same durable request replayed: never a second mapping
        else:
            if row and row["status"] in (SWITCHING, CONTINUING):
                raise RetargetError("Đang đổi đích; chờ chuẩn bị xong hoặc thử lại sau.")
            expected = row["revision"] if row else 0
            if revision is not None and int(revision) != expected:
                raise RetargetError("Bản xem trước đã cũ. Xem lại thay đổi rồi lưu.")
            project = await _one(db, "SELECT status FROM project WHERE id=?", (target["project_id"],))
            if project and project["status"] != "ACTIVE":
                raise RetargetError("Project Flow mới không ở trạng thái hoạt động.")
            if not project:
                await db.execute("INSERT OR IGNORE INTO project(id,name,status) VALUES (?,?,'ACTIVE')",
                                 (target["project_id"], project_name))
            jobs = []
            previous = set()
            for item in await _rows(db, "SELECT * FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position", (batch_id,)):
                job = await _get_job(db, item["job_id"]) if item["job_id"] else None
                if job and not job.get("archived_at"):
                    jobs.append((item, job))
                    if job.get("flow_target"):
                        previous.add(target_json(job["flow_target"]))
            await db.execute('''INSERT INTO production_retarget
                (batch_id,revision,status,target,previous_targets,idempotency_key,error,updated_at)
                VALUES (?,?,?,?,?,?,NULL,?)
                ON CONFLICT(batch_id) DO UPDATE SET revision=excluded.revision,status=excluded.status,
                  target=excluded.target,previous_targets=excluded.previous_targets,
                  idempotency_key=excluded.idempotency_key,error=NULL,updated_at=excluded.updated_at''',
                (batch_id, expected + 1, SWITCHING, target_json(target),
                 json.dumps(sorted(previous)), idempotency_key, _now()))
            for item, job in jobs:
                await _map_job(db, batch_id, item, job, target, key)
            await _settle(db, batch_id)
    return await state(batch_id)


# ── Durable preparation tick ──────────────────────────────────────────────────

def _encode_reference(path):
    from agent.services.production_orchestrator import _read_reference
    return _read_reference(str(path))


def _media_error(result):
    return str(result.get("error") or "Upload không xác nhận được.")[:200]


async def _upload_media(client, row, target):
    from agent.services import production_assets as assets, rpc_evidence
    job = await _get_job_db(row["job_id"])
    asset = next((a for a in job["assets"] if a["id"] == row["asset_id"]), None)
    if not asset or asset["job_id"] != job["id"]:
        return MEDIA_FAILED, "Asset không thuộc job.", None, None
    path = asset.get("local_path")
    if not (path and Path(path).is_file()) and asset["kind"] == "GENERATED_IMAGE":
        # Lazy, read-only Flow media download — never a generation.
        try:
            await assets.ensure_generated_image(asset, client)
        except Exception:
            # Nothing was uploaded, so this is NOT an unknown remote outcome:
            # the operator opens Flow (or restores the file) and retries.
            return MEDIA_FAILED, "Chưa tải được ảnh gốc về máy để chuyển; mở Google Flow rồi Thử lại upload.", None, None
        job = await _get_job_db(row["job_id"])
        asset = next((a for a in job["assets"] if a["id"] == row["asset_id"]), None)
        path = asset.get("local_path") if asset else None
    if not path or not Path(path).is_file():
        return MEDIA_FAILED, "Không có bản local để chuyển sang project mới.", None, None
    encoded, mime, name = _encode_reference(Path(path))
    clip_phase = job['execution_target'] in ('CLIPS', 'FINAL') or any(
        attempt['stage'] == 'GENERATING_CLIPS' for attempt in job['attempts'])
    with target_scope(target), image_dispatch(None if clip_phase else job['id']):
        result = await client.upload_image(encoded, mime_type=mime,
                                           project_id=target["project_id"], file_name=name)
    if result.get('error') == IMAGE_PAUSED:
        return MEDIA_PENDING, None, None, None
    media_id = result.get("_mediaId") if isinstance(result, dict) else None
    if not _is_error(result) and _is_uuid(media_id or ""):
        return MEDIA_COMPLETED, None, media_id, None
    from agent.db.production_workflow import rejected_before_send, tab_identity_lost
    if tab_identity_lost(result or {}):
        logger.warning("Retarget media %s/%s outcome FAILED(tab_lost); raw: %s",
                       row["job_id"][:8], row["asset_id"][:8], rpc_evidence.describe_rpc_result(result))
        return MEDIA_FAILED, ("Tab Flow của đích này không còn; mở lại tab rồi Chọn lại tab Flow → Xem trước → "
                              "Lưu đích mới, hoặc bấm Thử lại upload."), None, None
    if rejected_before_send(result or {}):
        logger.warning("Retarget media %s/%s outcome PENDING(rejected_before_send); raw: %s",
                       row["job_id"][:8], row["asset_id"][:8], rpc_evidence.describe_rpc_result(result))
        return MEDIA_PENDING, "Chưa gửi được upload (tab/connection); sẽ thử lại khi kết nối ổn định.", None, None
    logger.warning("Retarget media %s/%s outcome UNKNOWN; raw: %s",
                   row["job_id"][:8], row["asset_id"][:8], rpc_evidence.describe_rpc_result(result))
    return MEDIA_UNKNOWN, "Upload chưa xác định kết quả; giữ nguyên để đối soát, không tự gửi lại.", None, None


async def _get_job_db(job_id):
    async with schema._db_lock:
        return await _get_job(await schema.get_db(), job_id)


async def _media_update(db, target_key, asset_id, **values):
    """Composite-key write; the generic ``_update`` helper only knows ``id``."""
    assert set(values) <= {"status", "flow_media_id", "remote_url", "error"}
    values["updated_at"] = _now()
    await db.execute(
        f"UPDATE production_target_media SET {', '.join(k + '=?' for k in values)} "
        "WHERE target_key=? AND asset_id=?",
        (*values.values(), target_key, asset_id))


#: Media rows are flipped to UPLOADING just before the upload RPC, so a row that
#: is still UPLOADING when a new process starts was cut off mid-request.
ORPHANED_UPLOAD = ("Upload bị gián đoạn vì backend khởi động lại giữa chừng; "
                   "bấm Thử lại upload để gửi lại chính row đó.")

#: ``flowConnectionId`` is minted per WS session and never reused, so a target
#: pinned to an id no live session carries can never upload again.
DEAD_BINDING = ("Kết nối Extension của đích này đã mất (Extension nối lại, Chrome khởi động lại "
                "hoặc backend restart) nên chưa upload nào được gửi; mở lại tab Flow của đích rồi "
                "Chọn lại tab Flow → Xem trước → Lưu đích.")


async def _fail_unsent_media(db, batch_id, key):
    """Settle a dead binding's media rows that provably never reached Flow.

    The binding check happens before the upload RPC, so these rows carry no
    remote outcome and are FAILED rather than UNKNOWN. Leaving them PENDING would
    park the batch in SWITCHING forever, where preview/apply refuse a new target
    and the operator has no affordance left; PREPARED + FAILED surfaces re-select.
    """
    await db.execute('''UPDATE production_target_media SET status=?, error=?, updated_at=?
        WHERE status IN (?,?) AND EXISTS (SELECT 1 FROM production_retarget_job j
            WHERE j.batch_id=? AND j.job_id=production_target_media.job_id
              AND j.target_key=production_target_media.target_key AND j.target_key=?)''',
        (MEDIA_FAILED, DEAD_BINDING, _now(), MEDIA_PENDING, MEDIA_UPLOADING, batch_id, key))


async def reclaim_orphans():
    """Settle media rows that a restart left in UPLOADING.

    The orchestrator is the only uploader, so such a row cannot have a request in
    flight any more. Left alone it would keep the batch in SWITCHING, where the
    operator has no affordance to recover; it is reported as UNKNOWN instead,
    which surfaces the in-card retry (and re-select) path and never re-sends by
    itself, because the upload may already have reached Flow.
    """
    async with schema._db_lock:
        db = await schema.get_db()
        cur = await db.execute(
            "UPDATE production_target_media SET status=?, error=?, updated_at=? WHERE status=?",
            (MEDIA_UNKNOWN, ORPHANED_UPLOAD, _now(), MEDIA_UPLOADING))
        count = cur.rowcount
        for batch in await _rows(db, "SELECT batch_id FROM production_retarget WHERE status=?", (SWITCHING,)):
            await _settle(db, batch["batch_id"])
        await db.commit()
    if count:
        logger.warning("Settled %s media upload(s) interrupted by a restart as UNKNOWN", count)
    return count


async def prepare_tick(client):
    """Upload at most one prepared media row per orchestrator tick."""
    global _upload_budget_spent
    # Diagnostic single-shot budget: when FLOWKIT_RETARGET_UPLOAD_BUDGET is set,
    # only that many upload attempts may run per process. A row that stays
    # PENDING (rejected before send) would otherwise be picked up again by the
    # next tick — an auto-retry loop the operator never asked for.
    budget = os.environ.get("FLOWKIT_RETARGET_UPLOAD_BUDGET")
    if budget is not None:
        try:
            if _upload_budget_spent >= int(budget):
                return False
        except ValueError:
            pass
    async with schema._db_lock:
        db = await schema.get_db()
        row = await _one(db, '''WITH pending AS (
            SELECT m.*, j.batch_id, r.target, p.image_paused,
                   (pj.execution_target NOT IN ('CLIPS','FINAL') AND NOT EXISTS (
                       SELECT 1 FROM production_attempt a WHERE a.job_id=m.job_id AND a.stage='GENERATING_CLIPS'
                   )) AS image_phase
            FROM production_target_media m
            JOIN production_retarget_job j ON j.job_id=m.job_id AND j.target_key=m.target_key
            JOIN production_job pj ON pj.id=m.job_id
            JOIN production_retarget r ON r.batch_id=j.batch_id
            LEFT JOIN production_phased_pause p ON p.batch_id=j.batch_id
            WHERE r.status=? AND m.status=?
            ) SELECT * FROM pending WHERE NOT image_phase OR NOT coalesce(image_paused,0)
            ORDER BY updated_at, asset_id LIMIT 1''',
            (SWITCHING, MEDIA_PENDING))
        if not row:
            # Nothing left to upload: settle every switching batch so the
            # operator can continue (or see exactly which job is blocked).
            for batch in await _rows(db, "SELECT batch_id FROM production_retarget WHERE status=?", (SWITCHING,)):
                await _settle(db, batch["batch_id"])
            await db.commit()
            return False
        await _media_update(db, row["target_key"], row["asset_id"], status=MEDIA_UPLOADING, error=None)
        await db.commit()
    target = target_value(row["target"])
    if not client.has_bound_connection(target["connection_id"]):
        async with schema._db_lock:
            db = await schema.get_db()
            await _fail_unsent_media(db, row["batch_id"], row["target_key"])
            await _settle(db, row["batch_id"])
            await db.commit()
        return False
    try:
        status, error, media_id, url = await _upload_media(client, row, target)
    except Exception as exc:
        from agent.services import rpc_evidence
        logger.warning("Retarget media upload failed (details omitted); exc=%s",
                       rpc_evidence.sanitize(str(exc)))
        status, error, media_id, url = MEDIA_UNKNOWN, "Upload chưa xác định kết quả; giữ nguyên để đối soát.", None, None
    if (status, error) != (MEDIA_PENDING, None):  # Local pause did not spend an upload turn.
        _upload_budget_spent += 1
    async with schema._db_lock:
        db = await schema.get_db()
        await _media_update(db, row["target_key"], row["asset_id"], status=status,
                            flow_media_id=media_id, remote_url=url, error=error)
        if status == MEDIA_UNKNOWN:
            await db.execute("UPDATE production_retarget_job SET status='BLOCKED',error=?,updated_at=? WHERE batch_id=? AND job_id=?",
                             ("Media chưa xác định kết quả upload; kiểm tra rồi Thử lại upload.", _now(), row["batch_id"], row["job_id"]))
        await _settle(db, row["batch_id"])
        await db.commit()
    return True


async def retry_media(batch_id, asset_id):
    async with transaction() as db:
        row = await _one(db, "SELECT * FROM production_target_media WHERE asset_id=? AND job_id IN (SELECT job_id FROM production_retarget_job WHERE batch_id=?)",
                         (asset_id, batch_id))
        if not row:
            raise RetargetError("Media không thuộc lần đổi đích này.", 404)
        if row["status"] not in (MEDIA_UNKNOWN, MEDIA_FAILED, MEDIA_PENDING):
            raise RetargetError("Media này đã sẵn sàng trên đích mới.")
        await db.execute("UPDATE production_target_media SET status=?,error=NULL,updated_at=? WHERE target_key=? AND asset_id=?",
                         (MEDIA_PENDING, _now(), row["target_key"], asset_id))
        await db.execute("UPDATE production_retarget_job SET status='PENDING',error=NULL,updated_at=? WHERE batch_id=? AND job_id=?",
                         (_now(), batch_id, row["job_id"]))
        await db.execute("UPDATE production_retarget SET status=?,error=NULL,updated_at=? WHERE batch_id=?",
                         (SWITCHING, _now(), batch_id))
    return await state(batch_id)


# ── Explicit continue ─────────────────────────────────────────────────────────

async def _queued_for_target(db, job_id, clip_id, target):
    """An active attempt already carries THIS switch's target snapshot.

    A replayed continue (lost response, double click) must never enqueue a
    second request for a slot whose first request is still queued: an unclaimed
    PENDING send is exactly what the eligibility classifier reads as replaceable.
    """
    return bool(await _one(db, '''SELECT a.id FROM production_attempt a
        JOIN request r ON r.id=a.request_id
        WHERE a.job_id=? AND a.clip_id IS ? AND a.flow_target=?
          AND a.status IN ('PENDING','PROCESSING') AND r.status IN ('PENDING','PROCESSING')
          AND a.superseded_by_attempt_id IS NULL AND a.stalled_at IS NULL''',
        (job_id, clip_id, target_json(target))))


async def _refresh_characters(db, job, target):
    """Re-point the job's reference characters at the new project's uploads.

    Image requests resolve character media ids through ``project_character``;
    ids uploaded to the old project are not valid on the new one, so the switch
    must refresh them in the same transaction that releases new work.
    """
    names = []
    for ref in job["references"]:
        media = await target_media(db, job, ref)
        if not media:
            continue
        cid = str(uuid5(UUID(job["id"]), ref["id"]))
        name = f'production-ref-{ref["id"]}'
        await db.execute('''INSERT INTO character (id,name,slug,entity_type,media_id,reference_image_url)
            VALUES (?,?,?,'visual_asset',?,?)
            ON CONFLICT(id) DO UPDATE SET media_id=excluded.media_id,
              reference_image_url=excluded.reference_image_url''',
            (cid, name, name, media[0], media[1]))
        await db.execute('INSERT OR IGNORE INTO project_character (project_id,character_id) VALUES (?,?)',
                         (target["project_id"], cid))
        names.append(name)
    from agent.db.production import image_scene_id
    if names and image_scene_id(job):
        await _update(db, "scene", image_scene_id(job),
                      character_names=json.dumps(names))


async def _continue_job(db, batch_id, job, target, key):
    clip_phase = (job["execution_target"] in ("CLIPS", "FINAL")
                  or any(a["stage"] == "GENERATING_CLIPS" for a in job["attempts"]))
    if not await _job_media_ready(db, batch_id, job["id"]):
        return 0
    # A claim released after apply (worker raced the switch) must not keep the
    # active-generation slot busy; it is provably unsent, so close it here too.
    await _close_unsent(db, job)
    # Same slot hygiene for a CLAIMED legacy send whose request Google answered
    # with a clean terminal rejection (evidence classifier, fail-closed).
    await _close_rejected_legacy(db, job, target)
    job = await _get_job(db, job["id"])
    # Every carried job (including one whose image is READY) must point its
    # reference characters at the NEW project's uploads: a later manual image
    # regeneration resolves character media ids through project_character.
    await _refresh_characters(db, job, target)
    if clip_phase:
        if not any(clip["status"] != "COMPLETED" for clip in job["clips"]):
            return 0
        source = next((a for a in job["assets"] if a["id"] == job.get("approved_image_asset_id")), None)
        media = await target_media(db, job, source)
        if not media:
            return 0
        prefix = "vertical" if job["orientation"] == "VERTICAL" else "horizontal"
        queued = 0
        for clip in job["clips"]:
            if clip["status"] == "COMPLETED" and clip["output_asset_id"]:
                continue
            if await _queued_for_target(db, job["id"], clip["id"], target):
                continue  # replayed continue: this slot is already waiting for the worker
            allowed, _ = await eligibility.clip_guard(db, job, clip)
            if not allowed:
                continue
            await _update(db, "scene", clip["flowkit_scene_id"], **{
                f"{prefix}_image_media_id": media[0], f"{prefix}_image_url": media[1],
                f"{prefix}_image_status": "COMPLETED", f"{prefix}_video_status": "PENDING"})
            await _queue(db, job, clip, "GENERATING_CLIPS", target=target)
            queued += 1
        if queued:
            await _update(db, "production_job", job["id"], status="GENERATING_CLIPS",
                          boundary_state=None, error=None)
        return queued
    # Image phase: a READY image is carried; only a provably-rejected slot is re-sent.
    from agent.db import production_phased as images
    versions = await images._image_versions(db, job)
    selected, _ = images._selection(job, versions)
    if selected:
        return 0
    if await _queued_for_target(db, job["id"], None, target):
        return 0  # replayed continue: the image request is already queued
    if not versions:
        # Never-generated image: the existing reconciler queues the first image
        # against the new project once its references are prepared.
        if job["status"] == "FAILED":
            await _update(db, "production_job", job["id"], status="PREPARING",
                          current_stage="PREPARING", boundary_state=None, error=None)
        return 0
    allowed, _ = await eligibility.image_guard(db, job, allow_completed=False)
    if not allowed:
        return 0
    await images.close_terminal_image_attempts(db, job)
    from agent.db.production import image_scene_id
    request_id = await crud.insert_request(
        db, "REGENERATE_IMAGE", orientation=job["orientation"],
        scene_id=image_scene_id(job),
        project_id=job["flowkit_project_id"], video_id=job["flowkit_video_id"])
    asset_id = await _insert_asset(db, job["id"], ProductionAssetCreate(kind="GENERATED_IMAGE"))
    await _new_attempt(db, job["id"], "GENERATING_IMAGE", request_id=request_id,
                       output_asset_id=asset_id, flow_target=target)
    await _update(db, "production_job", job["id"], generated_image_asset_id=asset_id,
                  approved_image_asset_id=None)
    await images._ensure_reviews(db, job, versions)
    now = crud._now()
    await db.execute("""UPDATE production_media_review SET decision='REJECTED',decided_at=?,updated_at=?
        WHERE job_id=? AND kind='IMAGE' AND decision IN ('PENDING','APPROVED')""", (now, now, job["id"]))
    number = (await _one(db, "SELECT attempt_number FROM production_attempt WHERE request_id=?", (request_id,)))["attempt_number"]
    from uuid import uuid4
    await db.execute("""INSERT INTO production_media_review (id,job_id,kind,asset_id,version_no,prompt,decision)
        VALUES (?,?,'IMAGE',?,?,?,'PENDING')""",
        (str(uuid4()), job["id"], asset_id, number, job["image_prompt"]))
    return 1


async def continue_after_switch(batch_id, revision):
    async with transaction() as db:
        row = await _state_row(db, batch_id)
        if not row:
            raise RetargetError("Chưa có lần đổi đích nào.", 404)
        if revision is not None and int(revision) != row["revision"]:
            raise RetargetError("Bản xem trước đã cũ. Xem lại trạng thái đổi đích.")
        queued = 0
        if row["status"] == APPLIED:
            pass  # replayed click: the queueing below is idempotent per slot
        elif row["status"] == CONTINUING:
            pass  # resume a lost response; queueing is idempotent per eligible slot
        elif row["status"] != PREPARED:
            raise RetargetError("Bản đổi đích chưa chuẩn bị xong; chưa thể tiếp tục.")
        else:
            await db.execute("UPDATE production_retarget SET status=?,updated_at=? WHERE batch_id=?",
                             (CONTINUING, _now(), batch_id))
        if row["status"] != APPLIED:
            target = target_value(row["target"])
            key = target_key(target)
            jobs = []
            for item in await _rows(db, "SELECT * FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position", (batch_id,)):
                job = await _get_job(db, item["job_id"]) if item["job_id"] else None
                if job:
                    jobs.append(job)
            for job in jobs:
                state_row = await _one(db, "SELECT * FROM production_retarget_job WHERE batch_id=? AND job_id=?", (batch_id, job["id"]))
                if not state_row or state_row["status"] in ("BLOCKED", "FAILED"):
                    continue
                try:
                    queued += await _continue_job(db, batch_id, job, target, key)
                except ProductionValidationError:
                    continue
            await db.execute("UPDATE production_retarget SET status=?,updated_at=? WHERE batch_id=?",
                             (APPLIED, _now(), batch_id))
    result = await state(batch_id)
    result["queued"] = queued
    return result
