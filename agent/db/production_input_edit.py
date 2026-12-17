"""Atomic configuration edits for a whole, provably pristine materialized batch.

No worker calls, media mutation, job replacement or schema changes. Existing start,
coordinator creation and worker claims share _db_lock and BEGIN IMMEDIATE with us.
"""
import hashlib
import json
from datetime import datetime, timezone
from uuid import uuid4

from agent.db import schema, production_input
from agent.services.flow_target import target_json
from agent.db.production import _one
from agent.db.production_management import cleanup_pending

STARTED = "Job đã bắt đầu sản xuất. Không thể sửa cấu hình của job này."
RESTRICTED = "Ảnh sản phẩm, thứ tự ảnh và ảnh/cấu hình KOL được giữ nguyên sau khi tạo job nháp."
CONFIG = ("flow_target", "flowkit_project_id", "orientation", "material", "image_prompt",
          "image_model", "image_thinking", "image_resolution", "video_model_key", "video_prompt_mode")


async def _snapshot(db, batch_id):
    batch = await production_input._detail(db, batch_id)
    if not batch:
        return None
    reason = None
    if not batch["materialized_at"] or not batch["items"] or len(batch["jobs"]) != len(batch["items"]):
        reason = "Lô chưa có đầy đủ job nháp."
    for item, job in zip(batch["items"], batch["jobs"]):
        if job is None:
            reason = "Lô thiếu job đã liên kết. Cần kiểm tra dữ liệu."
            continue
        if await cleanup_pending(db, job['id']):
            reason = 'Job đang có thao tác Xóa & Dọn dẹp chưa hoàn tất.'
        # Any coordinator membership is execution intent, even before dispatch and
        # even if a job still has a DRAFT label. Never edit after such intent.
        owned = await _one(db, "SELECT 1 FROM production_batch_item WHERE job_id=? LIMIT 1", (job["id"],))
        # execution_target is configuration, not execution evidence: migrated
        # databases default to FINAL even for newly materialized pristine drafts.
        if (owned or job["status"] != "DRAFT" or job["current_stage"] != "DRAFT" or job["archived_at"]
                or job["boundary_state"] or job["error"]
                or job["flowkit_video_id"] or job["attempts"] or job["generated_image_asset_id"] or job["final_video_asset_id"]):
            reason = STARTED
            if job["attempts"]:
                reason += " Đã có lịch sử attempt; không thể sửa dù tiến độ còn 0."
            elif owned:
                reason += " Job đã được đưa vào lượt chạy."
        if any(c["status"] != "PENDING" or any(c.get(k) for k in ("effective_prompt", "flowkit_scene_id", "current_request_id", "output_asset_id", "error")) for c in job["clips"]):
            reason = STARTED
        if any(a["kind"] != "REFERENCE" or a["status"] != "PENDING" or a["flow_media_id"] or a["remote_url"] for a in job["assets"]):
            reason = STARTED
        # Fail closed on divergent snapshots or reference mappings; don't silently
        # overwrite edits made via a separate single-job API.
        expected = [("REF_A", item["ref_asset_id"])]
        if batch["kol_enabled"] and batch["kol_asset"]:
            expected.append(("KOL", batch["kol_asset"]["id"]))
        actual = [(a["reference_role"], a["metadata"].get("input_asset_id")) for a in job["references"]]
        prompts = batch["clip_prompts"] if batch["video_prompt_mode"] == "COMMON" else []
        if not reason and (any(job[k] != batch[k] for k in CONFIG)
                or [c["position"] for c in job["clips"]] != list(range(1, len(prompts) + 1))
                or [c["prompt"] for c in job["clips"]] != prompts
                or actual != expected or batch["kol_enabled"] != bool(batch["kol_asset"])):
            reason = "Cấu hình lô và job không khớp. Cần kiểm tra dữ liệu trước khi chỉnh sửa."
    revision = hashlib.sha256(production_input._canonical(batch).encode()).hexdigest()
    return {"editable": reason is None, "reason": reason, "restriction": RESTRICTED,
            "revision": revision, "batch": batch}


async def inspect(batch_id):
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute("BEGIN")
        try:
            return await _snapshot(db, batch_id)
        finally:
            await db.rollback()  # End read snapshot; no mutations.


async def update(batch_id, body):
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute("BEGIN IMMEDIATE")
        try:
            snapshot = await _snapshot(db, batch_id)
            if not snapshot:
                await db.rollback(); return None
            if not snapshot["editable"]:
                raise production_input.InputValidationError(snapshot["reason"], 409)
            if snapshot["revision"] != body.expected_revision:
                raise production_input.InputValidationError("Cấu hình đã thay đổi. Hủy chỉnh sửa và mở lại dữ liệu mới nhất.", 409)
            batch = snapshot["batch"]
            values = body.model_dump(mode="json")
            if batch['review_mode'] == 'HYBRID' and batch['video_engine'] == 'MUSE':
                values['material'] = 'realistic'
            if values["video_prompt_mode"] != batch["video_prompt_mode"]:
                raise production_input.InputValidationError("Không thể đổi chế độ prompt sau khi tạo job.", 409)
            if "flow_target" not in body.model_fields_set:
                values["flow_target"] = batch.get("flow_target")
            if values["kol_enabled"] != batch["kol_enabled"] or values.get("preset_kol_asset_id"):
                raise production_input.InputValidationError(RESTRICTED, 409)
            await production_input._validate_config(db, values)
            # Provenance remains a snapshot; this endpoint never copies preset media.
            if values.get("preset_id") and not await _one(db, "SELECT id FROM production_preset WHERE id=?", (values["preset_id"],)):
                raise production_input.InputValidationError("Preset không còn tồn tại.", 409)
            values["flow_target"] = target_json(values.get("flow_target"))
            now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            fields = ("name", *CONFIG, "preset_id", "preset_name_at_creation")
            await db.execute(f"UPDATE production_input_batch SET {','.join(k+'=?' for k in fields)},image_engine=?,clip_prompts=?,updated_at=? WHERE id=?",
                             (*(values[k] for k in fields), values['image_engine'], json.dumps(values["clip_prompts"]), now, batch_id))
            width = max(2, len(str(len(batch["items"]))))
            for item, job in zip(batch["items"], batch["jobs"]):
                job_values = {**values, "name": f"{values['name']} - {item['position']:0{width}d}"}
                await db.execute(f"UPDATE production_job SET {','.join(k+'=?' for k in fields)},updated_at=? WHERE id=?",
                                 (*(job_values[k] for k in fields), now, job["id"]))
                prompts = values["clip_prompts"] if values["video_prompt_mode"] == "COMMON" else []
                for position, prompt in enumerate(prompts, 1):
                    if position <= len(job["clips"]):
                        await db.execute("UPDATE production_clip SET prompt=?,updated_at=? WHERE id=?", (prompt, now, job["clips"][position - 1]["id"]))
                    else:
                        await db.execute("INSERT INTO production_clip(id,job_id,position,prompt) VALUES(?,?,?,?)", (str(uuid4()), job["id"], position, prompt))
                # Only surplus pristine clip configuration rows; no assets or
                # attempts can exist by the guard above. Jobs/media stay intact.
                await db.execute("DELETE FROM production_clip WHERE job_id=? AND position>?", (job["id"], len(prompts)))
            result = await _snapshot(db, batch_id)
            await db.commit()
            return result
        except BaseException:
            await db.rollback()
            raise
