"""Persisted Auto Batch input plans and no-media draft materialization."""
import hashlib
import json
import shutil
from pathlib import Path
from uuid import UUID, uuid4

from agent.db import schema
from agent.services.flow_target import target_json, target_value, check_project
from agent.db.production import _get_job, _one, _rows
from agent.materials import get_material

INPUT_SCHEMA = """
CREATE TABLE IF NOT EXISTS production_input_batch (
    id TEXT PRIMARY KEY,
    mode TEXT NOT NULL DEFAULT 'AUTO' CHECK(mode='AUTO'),
    idempotency_key TEXT NOT NULL UNIQUE,
    request_fingerprint TEXT NOT NULL,
    name TEXT NOT NULL CHECK(length(trim(name)) > 0),
    flowkit_project_id TEXT NOT NULL REFERENCES project(id),
    orientation TEXT NOT NULL CHECK(orientation IN ('HORIZONTAL','VERTICAL')),
    material TEXT NOT NULL,
    image_prompt TEXT NOT NULL CHECK(length(trim(image_prompt)) > 0),
    clip_prompts TEXT NOT NULL CHECK(json_valid(clip_prompts)),
    kol_enabled INTEGER NOT NULL DEFAULT 0 CHECK(kol_enabled IN (0,1)),
    materialization_key TEXT UNIQUE,
    materialized_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE TABLE IF NOT EXISTS production_input_batch_item (
    id TEXT PRIMARY KEY,
    input_batch_id TEXT NOT NULL REFERENCES production_input_batch(id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK(position > 0),
    ref_asset_id TEXT UNIQUE,
    job_id TEXT UNIQUE REFERENCES production_job(id) ON DELETE RESTRICT,
    original_filename TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(input_batch_id, position),
    FOREIGN KEY(ref_asset_id) REFERENCES production_input_asset(id)
);
CREATE TABLE IF NOT EXISTS production_input_asset (
    id TEXT PRIMARY KEY,
    input_batch_id TEXT NOT NULL REFERENCES production_input_batch(id) ON DELETE CASCADE,
    item_id TEXT REFERENCES production_input_batch_item(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK(role IN ('REF_A','KOL')),
    local_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    metadata TEXT NOT NULL CHECK(json_valid(metadata)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    CHECK((role='REF_A')=(item_id IS NOT NULL)),
    UNIQUE(input_batch_id, item_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS production_input_one_kol
    ON production_input_asset(input_batch_id) WHERE role='KOL';
CREATE INDEX IF NOT EXISTS production_input_created ON production_input_batch(created_at DESC);
"""


async def migrate(db):
    """Additive, restart-safe columns; historical plans keep NULL (not recorded)."""
    columns = {row[1] for row in await (await db.execute("PRAGMA table_info(production_input_batch)")).fetchall()}
    if "video_model_key" not in columns:
        await db.execute("ALTER TABLE production_input_batch ADD COLUMN video_model_key TEXT")
    if 'image_engine' not in columns:
        await db.execute("ALTER TABLE production_input_batch ADD COLUMN image_engine TEXT NOT NULL DEFAULT 'FLOW' CHECK(image_engine IN ('FLOW','MUSE'))")
    if "video_prompt_mode" not in columns:
        await db.execute("ALTER TABLE production_input_batch ADD COLUMN video_prompt_mode TEXT NOT NULL DEFAULT 'COMMON' CHECK(video_prompt_mode IN ('COMMON','JSON'))")
    if "flow_target" not in columns:
        await db.execute("ALTER TABLE production_input_batch ADD COLUMN flow_target TEXT")
    if "video_engine" not in columns:
        await db.execute("ALTER TABLE production_input_batch ADD COLUMN video_engine TEXT NOT NULL DEFAULT 'FLOW' CHECK(video_engine IN ('FLOW','GOOGLE_VIDS','MUSE'))")
    if "vids_profile_id" not in columns:
        await db.execute("ALTER TABLE production_input_batch ADD COLUMN vids_profile_id TEXT")
    if "vids_model" not in columns:
        await db.execute("ALTER TABLE production_input_batch ADD COLUMN vids_model TEXT NOT NULL DEFAULT 'OMNI_1080P'")
    if "vids_aspect_ratio" not in columns:
        await db.execute("ALTER TABLE production_input_batch ADD COLUMN vids_aspect_ratio TEXT NOT NULL DEFAULT '9:16'")
    if "vids_duration_sec" not in columns:
        await db.execute("ALTER TABLE production_input_batch ADD COLUMN vids_duration_sec INTEGER NOT NULL DEFAULT 8")
    if "include_ref_video" not in columns:
        # Default 1 keeps the approved 2-ingredient behaviour for existing batches.
        await db.execute("ALTER TABLE production_input_batch ADD COLUMN include_ref_video INTEGER NOT NULL DEFAULT 1 CHECK(include_ref_video IN (0,1))")
    for name in ("image_model", "image_thinking", "image_resolution"):
        if name not in columns:
            await db.execute(f"ALTER TABLE production_input_batch ADD COLUMN {name} TEXT")
    await db.commit()


class InputValidationError(ValueError):
    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status


def _canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


async def _validate_config(db, values):
    from agent.services import muse_image
    if values.get('image_engine') == 'MUSE':
        if not muse_image.enabled():
            raise InputValidationError('Bước này chỉ hỗ trợ Flow tạo ảnh.')
        if (values.get('review_mode'), values.get('video_engine')) != ('HYBRID', 'MUSE'):
            raise InputValidationError('Model ảnh Muse chỉ hỗ trợ lô Flow x Muse.')
        values['flowkit_project_id'] = muse_image.LOCAL_PROJECT_ID
        values['flow_target'] = None
        values['image_model'] = None
        values['image_thinking'] = None
        values['image_resolution'] = None
        await db.execute('INSERT OR IGNORE INTO project(id,name) VALUES (?,?)',
                         (muse_image.LOCAL_PROJECT_ID, 'Muse · dự án nội bộ'))
    elif values.get('image_engine', 'FLOW') != 'FLOW' or values.get('flowkit_project_id') == muse_image.LOCAL_PROJECT_ID:
        raise InputValidationError('Chọn dự án Flow đang hoạt động cho model Flow.')
    else:
        from agent.services.flow_batch import normalize_flow_image_config
        try:
            m, th, res = normalize_flow_image_config(
                values.get('image_model'), values.get('image_thinking'), values.get('image_resolution'))
        except ValueError as exc:
            raise InputValidationError(str(exc)) from None
        values['image_model'], values['image_thinking'], values['image_resolution'] = m, th, res
    key = values.get('video_model_key')
    if key == 'macaron_cookie_r2v_8s':
        raise InputValidationError('Omni 1.2 Ingredients 8s is disabled.')
    from agent.services.flow_batch import INGREDIENTS_MODELS
    if key in INGREDIENTS_MODELS and (
            values.get('review_mode') != 'PHASED' or values.get('orientation') != 'VERTICAL'
            or values.get('video_engine', 'FLOW') != 'FLOW' or not values.get('flow_target')):
        raise InputValidationError('Ingredients 10s requires PHASED, portrait and explicit Flow binding.')
    mode = values.get("video_prompt_mode", "COMMON")
    from agent.models.production import json_prompts_allowed
    if mode not in ("COMMON", "JSON") or (mode == "JSON" and not json_prompts_allowed(
            values.get("review_mode"), values.get("video_engine", "FLOW"))):
        raise InputValidationError("JSON video prompts require PHASED or Flow x Muse mode.")
    prompts = values.get("clip_prompts")
    if (not isinstance(prompts, list) or len(prompts) > 5
            or any(not isinstance(p, str) or not p.strip() for p in prompts)
            or (mode == "COMMON" and not prompts)):
        raise InputValidationError("COMMON mode requires non-empty clip prompts; JSON mode allows no clips.")
    if not isinstance(values.get("image_prompt"), str) or not values["image_prompt"].strip():
        raise InputValidationError("Image prompt is required.")
    try:
        check_project(values.get("flow_target"), values["flowkit_project_id"])
    except ValueError as exc:
        raise InputValidationError(str(exc)) from None
    project = await _one(db, "SELECT status FROM project WHERE id=?", (values["flowkit_project_id"],))
    if not project or project["status"] != "ACTIVE":
        raise InputValidationError("Choose an existing active FlowKit project.")
    material = values["material"]
    if not get_material(material) and not await _one(db, "SELECT id FROM material WHERE id=?", (material,)):
        raise InputValidationError("Choose an available image material.")
    if values.get("review_mode") == "HYBRID" and values.get("video_engine") == "MUSE":
        # Flow x Muse: Flow images, Muse image-to-video. Accounts are chosen per
        # clip by the Muse lane, never stored as a single batch profile.
        if values.get("muse_aspect_ratio") not in ("9:16", "16:9"):
            raise InputValidationError("Choose a supported Muse aspect ratio.")
        if values.get("muse_duration_sec") not in (5, 6, 8, 10):
            raise InputValidationError("Muse duration must be 5, 6, 8 or 10 seconds.")
    elif values.get("review_mode") == "HYBRID":
        if values.get("video_engine") != "GOOGLE_VIDS":
            raise InputValidationError("Hybrid batches require the Google Vids video engine.")
        if not values.get("vids_profile_id"):
            raise InputValidationError("Choose one connected Google Vids account.")
        if values.get("vids_model") not in ("OMNI_1080P", "OMNI_720P"):
            raise InputValidationError("Choose a supported Google Vids model.")
        if values.get("vids_aspect_ratio") not in ("9:16", "16:9"):
            raise InputValidationError("Choose a supported Google Vids aspect ratio.")
        if values.get("vids_duration_sec") not in (8, 10):
            raise InputValidationError("Google Vids duration must be 8 or 10 seconds.")
    elif values.get("video_engine") == "GOOGLE_VIDS":
        raise InputValidationError("The Google Vids engine requires a Hybrid batch.")
    elif values.get("video_engine") == "MUSE":
        raise InputValidationError("The Muse engine requires a Flow x Muse (Hybrid) batch.")


def input_dir(batch_id):
    from agent.config import OUTPUT_DIR
    root = (OUTPUT_DIR / "production-input").resolve()
    path = root / str(UUID(batch_id))
    if not path.resolve().is_relative_to(root):
        raise InputValidationError("Input asset path escapes its owner.")
    return path


def confined_input(batch_id, path):
    path = Path(path).resolve()
    if not path.is_relative_to(input_dir(batch_id)):
        raise InputValidationError("Input asset path is outside its owner.")
    return path


def _asset(row):
    value = dict(row)
    value["metadata"] = json.loads(value["metadata"])
    value["file_url"] = f"/api/production/input-assets/{value['id']}/file"
    return value


async def _detail(db, batch_id):
    batch = await _one(db, "SELECT * FROM production_input_batch WHERE id=?", (batch_id,))
    if not batch:
        return None
    batch["flow_target"] = target_value(batch.get("flow_target"))
    batch["kol_enabled"] = bool(batch["kol_enabled"])
    batch["clip_prompts"] = json.loads(batch["clip_prompts"])
    rows = await _rows(db, "SELECT * FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position", (batch_id,))
    assets = [_asset(r) for r in await _rows(db, "SELECT * FROM production_input_asset WHERE input_batch_id=? ORDER BY created_at,rowid", (batch_id,))]
    by_id = {a["id"]: a for a in assets}
    jobs = []
    for item in rows:
        item["ref_asset"] = by_id.get(item["ref_asset_id"])
        if item["job_id"]:
            jobs.append(await _get_job(db, item["job_id"]))
    batch["items"] = rows
    batch["kol_asset"] = next((a for a in assets if a["role"] == "KOL"), None)
    n, c = len(rows), len(batch["clip_prompts"])
    async def coordinator_context(job_id):
        return await _one(db, """SELECT b.id AS coordinator_batch_id,b.target AS coordinator_target,i.last_error AS coordinator_error
            FROM production_batch_item i JOIN production_batch b ON b.id=i.batch_id
            WHERE b.input_batch_id=? AND i.job_id=?
            ORDER BY b.created_at DESC,b.rowid DESC LIMIT 1""", (batch_id, job_id))
    def stage(job, coordinator):
        image = bool(job.get("generated_image") and job["generated_image"]["status"] == "COMPLETED")
        clips = sum(clip["status"] == "COMPLETED" for clip in job["clips"])
        return {"job_id": job["id"], "target": job["execution_target"], "boundary_state": job.get("boundary_state"),
                "image_completed": image, "clips_completed": clips, "clips_expected": len(job["clips"]),
                "final_completed": job["status"] == "COMPLETED", "status": job["status"],
                "coordinator_batch_id": coordinator["coordinator_batch_id"] if coordinator else None,
                "coordinator_target": coordinator["coordinator_target"] if coordinator else None,
                "coordinator_error": coordinator["coordinator_error"] if coordinator else None}
    stages = [stage(job, await coordinator_context(job["id"])) for job in jobs]
    batch["summary"] = {
        "production_jobs_expected": n, "generated_images_expected": n,
        "generated_clips_expected": sum(len(j['clips']) for j in jobs) if batch['video_prompt_mode'] == 'JSON' else n * c, "final_videos_expected": n,
        "kol_images": 1 if batch["kol_enabled"] and batch["kol_asset"] else 0,
        "draft": sum(j["status"] == "DRAFT" for j in jobs),
        "completed": sum(j["status"] == "COMPLETED" for j in jobs),
        "failed": sum(j["status"] == "FAILED" for j in jobs),
        "waiting": sum(j["status"] == "WAITING_CONNECTION" for j in jobs),
    }
    batch["stage_summary"] = {
        "images_completed": sum(s["image_completed"] for s in stages),
        "clips_completed": sum(s["clips_completed"] for s in stages),
        "finals_completed": sum(s["final_completed"] for s in stages),
    }
    batch["execution"] = stages
    if not batch["materialized_at"]:
        batch["lifecycle"] = "DRAFT_INPUT"
    elif jobs and all(j["status"] == "COMPLETED" for j in jobs):
        batch["lifecycle"] = "COMPLETED"
    elif jobs and all(j["status"] == "DRAFT" and not j["attempts"] for j in jobs):
        batch["lifecycle"] = "JOBS_CREATED"
    else:
        batch["lifecycle"] = "PARTIALLY_EXECUTED"
    batch["jobs"] = jobs
    return batch


async def create(body, key):
    from agent.db import production_preset
    values = body.model_dump(mode="json")
    preset_kol_asset_id = values.pop("preset_kol_asset_id", None)
    identity = {**values, "preset_kol_asset_id": preset_kol_asset_id}
    if identity['image_engine'] == 'FLOW':
        identity.pop('image_engine')  # Keep existing creation receipts replayable.
    if identity.get("flow_target") is None:
        identity.pop("flow_target", None)
    # An unset model keeps pre-2B.1 fingerprints byte-identical; a set one changes identity.
    if identity.get("video_model_key") is None:
        identity.pop("video_model_key", None)
    for field in ("image_model", "image_thinking", "image_resolution"):
        if identity.get(field) is None:
            identity.pop(field, None)
    # AUTO keeps pre-phased fingerprints byte-identical; PHASED changes identity.
    if identity.get("review_mode") == "AUTO":
        identity.pop("review_mode", None)
    if identity.get("video_prompt_mode") == "COMMON":
        identity.pop("video_prompt_mode", None)
    # FLOW keeps pre-hybrid fingerprints byte-identical; a Vids config changes identity.
    if identity.get("video_engine", "FLOW") == "FLOW":
        identity.pop("video_engine", None)
        for field in ("vids_profile_id", "vids_model", "vids_aspect_ratio", "vids_duration_sec"):
            identity.pop(field, None)
    # Muse settings only belong to a Muse batch: FLOW and GOOGLE_VIDS keep their
    # existing fingerprints byte-identical; a Muse batch drops the unused Vids fields.
    if identity.get("video_engine") == "MUSE":
        for field in ("vids_profile_id", "vids_model", "vids_aspect_ratio", "vids_duration_sec"):
            identity.pop(field, None)
    else:
        for field in ("muse_aspect_ratio", "muse_duration_sec"):
            identity.pop(field, None)
    fingerprint = _canonical(identity)
    if values['review_mode'] == 'HYBRID' and values['video_engine'] == 'MUSE':
        values['material'] = 'realistic'
    async with schema._db_lock:
        db = await schema.get_db()
        from agent.services.production_lifecycle import fenced
        if await fenced(db,'INPUT_KEY',key): raise InputValidationError('This batch was intentionally deleted; the old key cannot recreate it.',410)
        existing = await _one(db, "SELECT * FROM production_input_batch WHERE idempotency_key=?", (key,))
        if existing:
            if existing["request_fingerprint"] != fingerprint:
                raise InputValidationError("This idempotency key was used for different input.", 409)
            return await _detail(db, existing["id"]), False
    batch_id = str(uuid4())
    copied_kol = None
    if preset_kol_asset_id:
        if not values.get("preset_id") or not values["kol_enabled"]:
            raise InputValidationError("Preset KOL requires enabled preset provenance.")
        try:
            copied_kol = await production_preset.copy_kol_asset(values["preset_id"], preset_kol_asset_id, input_dir(batch_id))
        except production_preset.PresetError as exc:
            raise InputValidationError(str(exc)) from None
        if not copied_kol:
            raise InputValidationError("The applied preset KOL snapshot is unavailable.", 409)
    try:
        async with schema._db_lock:
            db = await schema.get_db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                existing = await _one(db, "SELECT * FROM production_input_batch WHERE idempotency_key=?", (key,))
                if existing:
                    if existing["request_fingerprint"] != fingerprint:
                        raise InputValidationError("This idempotency key was used for different input.", 409)
                    result = await _detail(db, existing["id"])
                    await db.commit()
                    return result, False
                await _validate_config(db, values)
                await db.execute("""INSERT INTO production_input_batch
                    (id,idempotency_key,request_fingerprint,name,flowkit_project_id,orientation,material,image_prompt,clip_prompts,kol_enabled,preset_id,preset_name_at_creation,video_model_key,video_engine,vids_profile_id,vids_model,vids_aspect_ratio,vids_duration_sec)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (batch_id, key, fingerprint, values["name"], values["flowkit_project_id"],
                    values["orientation"], values["material"], values["image_prompt"], json.dumps(values["clip_prompts"]), int(values["kol_enabled"]),
                    values.get("preset_id"), values.get("preset_name_at_creation"), values.get("video_model_key"), values.get("video_engine", "FLOW"),
                    values.get("vids_profile_id"), values.get("vids_model", "OMNI_1080P"), values.get("vids_aspect_ratio", "9:16"), values.get("vids_duration_sec", 8)))
                await db.execute(
                    "UPDATE production_input_batch SET flow_target=?,review_mode=?,video_prompt_mode=?,image_engine=?,image_model=?,image_thinking=?,image_resolution=? WHERE id=?",
                    (target_json(values.get("flow_target")), values.get("review_mode") or "AUTO", values["video_prompt_mode"],
                     values['image_engine'], values.get('image_model'), values.get('image_thinking'), values.get('image_resolution'), batch_id))
                if values.get("video_engine") == "MUSE":
                    await db.execute("UPDATE production_input_batch SET muse_aspect_ratio=?,muse_duration_sec=? WHERE id=?",
                                     (values["muse_aspect_ratio"], values["muse_duration_sec"], batch_id))
                if copied_kol:
                    asset_id = str(uuid4())
                    metadata = copied_kol["metadata"]
                    await db.execute("""INSERT INTO production_input_asset
                        (id,input_batch_id,item_id,role,local_path,sha256,metadata) VALUES (?,?,NULL,'KOL',?,?,?)""",
                        (asset_id,batch_id,copied_kol["local_path"],copied_kol["sha256"],json.dumps(metadata)))
                result = await _detail(db, batch_id)
                await db.commit()
                copied_kol = None
                return result, True
            except BaseException:
                await db.rollback()
                raise
    finally:
        if copied_kol:
            Path(copied_kol["local_path"]).unlink(missing_ok=True)
            shutil.rmtree(input_dir(batch_id), ignore_errors=True)


async def get(batch_id):
    async with schema._db_lock:
        return await _detail(await schema.get_db(), batch_id)


async def list_all(limit=50, offset=0):
    async with schema._db_lock:
        db = await schema.get_db()
        ids = [r["id"] for r in await _rows(db, "SELECT id FROM production_input_batch ORDER BY created_at DESC,rowid DESC LIMIT ? OFFSET ?", (limit, offset))]
        return [await _detail(db, i) for i in ids]


async def update(batch_id, body):
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute("BEGIN IMMEDIATE")
        try:
            row = await _one(db, "SELECT * FROM production_input_batch WHERE id=?", (batch_id,))
            if not row:
                await db.rollback(); return None
            if row["materialized_at"]:
                raise InputValidationError("Materialized input batches cannot be changed.", 409)
            values = body.model_dump(exclude_unset=True, mode="json")
            expected = values.pop("expected_updated_at")
            if expected != row["updated_at"]:
                raise InputValidationError("The input batch changed; reload before saving.", 409)
            merged = dict(row)
            merged.update(values)
            if 'image_model' in values and values['image_model'] != row.get('image_model'):
                if 'image_thinking' not in values:
                    merged['image_thinking'] = None
                if 'image_resolution' not in values:
                    merged['image_resolution'] = None
            if merged['review_mode'] == 'HYBRID' and merged['video_engine'] == 'MUSE':
                values['material'] = merged['material'] = 'realistic'
            if "clip_prompts" in merged and not isinstance(merged["clip_prompts"], list):
                merged["clip_prompts"] = json.loads(merged["clip_prompts"])
            await _validate_config(db, merged)
            if merged['image_engine'] == 'MUSE':
                values.update(flowkit_project_id=merged['flowkit_project_id'], flow_target=None,
                              image_model=None, image_thinking=None, image_resolution=None)
            elif any(k in values for k in ('image_engine', 'image_model', 'image_thinking', 'image_resolution')):
                values.update(image_model=merged.get('image_model'), image_thinking=merged.get('image_thinking'),
                              image_resolution=merged.get('image_resolution'))
            if not values:
                raise InputValidationError("Provide at least one field to update.")
            stored = {k: (target_json(v) if k == "flow_target" else json.dumps(v) if k == "clip_prompts" else int(v) if k == "kol_enabled" else v) for k, v in values.items()}
            await db.execute(f"UPDATE production_input_batch SET {','.join(f'{k}=?' for k in stored)},updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?", (*stored.values(), batch_id))
            result = await _detail(db, batch_id)
            await db.commit(); return result
        except BaseException:
            await db.rollback(); raise


async def add_assets(batch_id, prepared, role, after_item_id=None):
    """Persist already decoded/re-encoded files. Caller cleans returned paths on failure."""
    created_paths = []
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute("BEGIN IMMEDIATE")
        try:
            batch = await _one(db, "SELECT * FROM production_input_batch WHERE id=?", (batch_id,))
            if not batch:
                raise InputValidationError("Production input batch not found.", 404)
            if batch["materialized_at"]:
                raise InputValidationError("Materialized input batches cannot be changed.", 409)
            if role == "KOL" and not batch["kol_enabled"]:
                raise InputValidationError("Enable KOL before uploading its reference.", 409)
            items = await _rows(db, "SELECT * FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position", (batch_id,))
            if role == "REF_A" and len(items) + len(prepared) > 100:
                raise InputValidationError("An Auto Batch supports at most 100 Ref A images.", 422)
            total = (await _one(db, "SELECT coalesce(sum(json_extract(metadata,'$.size_bytes')),0) AS n FROM production_input_asset WHERE input_batch_id=?", (batch_id,)))["n"]
            replacing = await _one(db, "SELECT * FROM production_input_asset WHERE input_batch_id=? AND role='KOL'", (batch_id,)) if role == "KOL" else None
            if total - (json.loads(replacing["metadata"])["size_bytes"] if replacing else 0) + sum(len(raw) for raw, _ in prepared) > 200 * 1024 * 1024:
                raise InputValidationError("Input-batch uploads may not exceed 200 MB.", 413)
            directory = confined_input(batch_id, input_dir(batch_id) / "references")
            directory.mkdir(parents=True, exist_ok=True)
            made = []
            for raw, metadata in prepared:
                meta = dict(metadata); extension = meta.pop("extension")
                path = confined_input(batch_id, directory / f"{uuid4()}{extension}")
                temp = confined_input(batch_id, path.with_suffix(path.suffix + ".part"))
                temp.write_bytes(raw); temp.replace(path); created_paths.append(path)
                made.append((path, meta))
            if role == "KOL":
                if len(made) != 1: raise InputValidationError("Upload exactly one KOL image.")
                await db.execute("DELETE FROM production_input_asset WHERE input_batch_id=? AND role='KOL'", (batch_id,))
                path, meta = made[0]
                await db.execute("INSERT INTO production_input_asset (id,input_batch_id,item_id,role,local_path,sha256,metadata) VALUES (?,?,NULL,'KOL',?,?,?)",
                    (str(uuid4()), batch_id, str(path), meta["sha256"], json.dumps(meta)))
            else:
                if after_item_id:
                    matches = [i for i in items if i["id"] == after_item_id]
                    if not matches: raise InputValidationError("after_item_id is not part of this batch.")
                    insert_at = matches[0]["position"]
                else: insert_at = len(items)
                await db.execute("UPDATE production_input_batch_item SET position=position+1000 WHERE input_batch_id=? AND position>?", (batch_id, insert_at))
                for offset, (path, meta) in enumerate(made, 1):
                    item_id, asset_id = str(uuid4()), str(uuid4())
                    position = insert_at + offset
                    await db.execute("INSERT INTO production_input_batch_item (id,input_batch_id,position,ref_asset_id,original_filename) VALUES (?,?,?,NULL,?)",
                        (item_id, batch_id, position, meta["filename"]))
                    await db.execute("INSERT INTO production_input_asset (id,input_batch_id,item_id,role,local_path,sha256,metadata) VALUES (?,?,?,'REF_A',?,?,?)",
                        (asset_id, batch_id, item_id, str(path), meta["sha256"], json.dumps(meta)))
                    await db.execute("UPDATE production_input_batch_item SET ref_asset_id=? WHERE id=?", (asset_id, item_id))
                await db.execute("UPDATE production_input_batch_item SET position=position-1000+? WHERE input_batch_id=? AND position>1000", (len(made), batch_id))
            await db.execute("UPDATE production_input_batch SET updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?", (batch_id,))
            result = await _detail(db, batch_id)
            await db.commit(); return result
        except BaseException:
            await db.rollback()
            for p in created_paths: p.unlink(missing_ok=True)
            raise


async def reorder(batch_id, item_ids):
    async with schema._db_lock:
        db = await schema.get_db(); await db.execute("BEGIN IMMEDIATE")
        try:
            batch = await _one(db, "SELECT materialized_at FROM production_input_batch WHERE id=?", (batch_id,))
            if not batch: await db.rollback(); return None
            if batch["materialized_at"]: raise InputValidationError("Materialized input batches cannot be changed.", 409)
            current = [r["id"] for r in await _rows(db, "SELECT id FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position", (batch_id,))]
            if len(item_ids) != len(set(item_ids)) or set(item_ids) != set(current):
                raise InputValidationError("Order must contain every item exactly once.")
            await db.execute("UPDATE production_input_batch_item SET position=position+1000 WHERE input_batch_id=?", (batch_id,))
            for position, item_id in enumerate(item_ids, 1):
                await db.execute("UPDATE production_input_batch_item SET position=?,updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?", (position, item_id))
            await db.execute("UPDATE production_input_batch SET updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?", (batch_id,))
            result = await _detail(db, batch_id); await db.commit(); return result
        except BaseException: await db.rollback(); raise


async def remove(batch_id, item_id=None, kol=False):
    async with schema._db_lock:
        db = await schema.get_db(); await db.execute("BEGIN IMMEDIATE")
        try:
            batch = await _one(db, "SELECT materialized_at FROM production_input_batch WHERE id=?", (batch_id,))
            if not batch: await db.rollback(); return None
            if batch["materialized_at"]: raise InputValidationError("Materialized input batches cannot be changed.", 409)
            if kol:
                await db.execute("DELETE FROM production_input_asset WHERE input_batch_id=? AND role='KOL'", (batch_id,))
            else:
                row = await _one(db, "SELECT position FROM production_input_batch_item WHERE id=? AND input_batch_id=?", (item_id, batch_id))
                if not row: raise InputValidationError("Input item not found.", 404)
                await db.execute("DELETE FROM production_input_batch_item WHERE id=?", (item_id,))
                await db.execute("UPDATE production_input_batch_item SET position=position-1 WHERE input_batch_id=? AND position>?", (batch_id, row["position"]))
            await db.execute("UPDATE production_input_batch SET updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?", (batch_id,))
            result = await _detail(db, batch_id); await db.commit(); return result
        except BaseException: await db.rollback(); raise


def _copy_verified(source, target, expected):
    source = Path(source); target = Path(target)
    with source.open("rb") as src, target.open("wb") as dst: shutil.copyfileobj(src, dst)
    if hashlib.sha256(target.read_bytes()).hexdigest() != expected:
        raise InputValidationError("A planning reference changed on disk; upload it again.")


async def execute(batch_id, target, key):
    """Create/reconcile one target-aware coordinator from persisted item membership."""
    from agent.db import production_batch
    detail = await get(batch_id)
    if not detail:
        return None
    if not detail["materialized_at"]:
        raise InputValidationError("Materialize this input batch before execution.", 409)
    if detail.get("review_mode") == "PHASED" and target != "IMAGE":
        # Clips start only from approved images (Phased Batch TASK 03).
        raise InputValidationError("Phased batches only generate images until every image is reviewed.", 409)
    if detail.get("review_mode") == "HYBRID" and target != "IMAGE":
        # Engine isolation (Hybrid TASK 01): clips will be generated by Google Vids,
        # which has no adapter yet. Never fall through to the Flow video engine.
        raise InputValidationError("Google Vids adapter chưa sẵn sàng; lô Hybrid chỉ tạo ảnh ở bước này.", 409)
    eligible, excluded = [], []
    async with schema._db_lock:
        db = await schema.get_db()
        if detail['image_engine'] == 'MUSE':
            from agent.services.muse_image import enabled
            from agent.db.production_phased_pause import is_paused
            if not enabled() or await is_paused(db, batch_id, 'image'):
                raise InputValidationError('Muse DEV chưa bật hoặc lô đang tạm dừng tạo ảnh.', 409)
            if not await _one(db, 'SELECT 1 FROM production_muse_batch_account WHERE batch_id=?', (batch_id,)):
                raise InputValidationError('Chọn tài khoản Muse trước khi tạo ảnh.', 409)
        for item in detail["items"]:
            if not item["job_id"]:
                excluded.append({"item_id": item["id"], "reason": "not materialized"})
                continue
            row = await _one(db, "SELECT * FROM production_job WHERE id=?", (item["job_id"],))
            job = await _get_job(db, item["job_id"]) if row else None
            if not row:
                excluded.append({"job_id": item["job_id"], "reason": "not found"})
            elif row["archived_at"]:
                excluded.append({"job_id": row["id"], "reason": "archived"})
            elif production_batch._target_done(job, target):
                excluded.append({"job_id": row["id"], "reason": "target already complete"})
            elif target == "CLIPS" and not (
                job.get("generated_image") and job["generated_image"]["status"] == "COMPLETED"
            ):
                excluded.append({"job_id": row["id"], "reason": "image not complete"})
            elif row["status"] == "FAILED" and not (job["can_retry_reference"] or job["current_stage"] == "FINALIZING"):
                excluded.append({"job_id": row["id"], "reason": "cannot be retried safely"})
            else:
                eligible.append(row["id"])
    if not eligible:
        raise InputValidationError("No eligible safe jobs remain for this target.", 409)
    try:
        coordinator_id, created = await production_batch.create_batch(
            job_ids=eligible, run_all=False, idempotency_key=key, target=target, input_batch_id=batch_id)
    except production_batch.BatchValidationError as exc:
        raise InputValidationError(str(exc), 409) from None
    return {"batch": await production_batch.get_batch(coordinator_id), "created": created,
            "eligible_count": len(eligible), "excluded_count": len(excluded), "excluded": excluded}


async def _materialization_state(db, batch_id):
    """Classify durable ownership, not frontend counters or the old HTTP outcome."""
    batch = await _one(db, "SELECT materialized_at,materialization_key FROM production_input_batch WHERE id=?", (batch_id,))
    if not batch:
        return None
    items = await _rows(db, "SELECT job_id FROM production_input_batch_item WHERE input_batch_id=?", (batch_id,))
    linked = {i["job_id"] for i in items if i["job_id"]}
    owned = {r["job_id"] for r in await _rows(db, """SELECT DISTINCT a.job_id FROM production_asset a
        JOIN production_input_asset i ON json_extract(a.metadata,'$.input_asset_id')=i.id
        WHERE i.input_batch_id=?""", (batch_id,))}
    existing = {r["id"] for r in await _rows(db, """SELECT j.id FROM production_job j JOIN production_input_batch_item i
        ON i.job_id=j.id WHERE i.input_batch_id=?""", (batch_id,))}
    coordinator = await _one(db, "SELECT id FROM production_batch WHERE input_batch_id=? LIMIT 1", (batch_id,))
    if batch["materialized_at"] and batch["materialization_key"] and items and len(linked) == len(items) and linked == existing == owned:
        return "MATERIALIZED"
    if not batch["materialized_at"] and not batch["materialization_key"] and not linked and not owned and not coordinator:
        return "NOT_MATERIALIZED"
    return "UNKNOWN"


async def materialization_status(batch_id):
    # Wait for this process's in-flight materialization. Snapshot reads never
    # mutate records. A later POST must still revalidate under a write transaction.
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute("BEGIN")
        try:
            state = await _materialization_state(db, batch_id)
            if state is None:
                return None
            return {"batch_id": batch_id, "state": state,
                    "batch": await _detail(db, batch_id) if state != "UNKNOWN" else None}
        finally:
            await db.rollback()


async def materialize(batch_id, key):
    from agent.services.production_assets import job_dir, confined
    staged = []
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute("BEGIN IMMEDIATE")
        try:
            batch = await _detail(db, batch_id)
            if not batch:
                await db.rollback(); return None
            if batch["materialized_at"]:
                if batch["materialization_key"] != key:
                    raise InputValidationError("This input batch was already materialized.", 409)
                await db.rollback(); return batch
            if await _materialization_state(db, batch_id) != "NOT_MATERIALIZED":
                raise InputValidationError("Materialization state is inconsistent; manual verification is required.", 409)
            owner = await _one(db, "SELECT id FROM production_input_batch WHERE materialization_key=? AND id<>?", (key, batch_id))
            if owner:
                raise InputValidationError("Materialization key belongs to another batch. Refresh and use the batch-scoped key.", 409)
            if not batch["items"]: raise InputValidationError("Upload at least one Ref A image.")
            if batch["kol_enabled"] != bool(batch["kol_asset"]):
                raise InputValidationError("KOL requires exactly one verified image when enabled.")
            await _validate_config(db, batch)
            sources = []
            for item in batch["items"]:
                sources.append((item["ref_asset"], "REF_A", item))
            if batch["kol_asset"]: sources.append((batch["kol_asset"], "KOL", None))
            for asset, _, _ in sources:
                path = confined_input(batch_id, asset["local_path"])
                if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != asset["sha256"] or not asset["metadata"].get("local_verified"):
                    raise InputValidationError("Every input reference must be verified and unchanged.")
            width = max(2, len(str(len(batch["items"]))))
            jobs = []
            for item in batch["items"]:
                job_id = str(uuid4()); refs = [(item["ref_asset"], "REF_A")]
                if batch["kol_asset"]: refs.append((batch["kol_asset"], "KOL"))
                copies = []
                directory = confined(job_id, job_dir(job_id) / "references"); directory.mkdir(parents=True, exist_ok=True)
                for asset, role in refs:
                    target = confined(job_id, directory / f"{uuid4()}{Path(asset['local_path']).suffix.lower()}")
                    temp = confined(job_id, target.with_suffix(target.suffix + ".part"))
                    _copy_verified(asset["local_path"], temp, asset["sha256"]); staged.append(temp)
                    copies.append((temp, target, asset, role))
                jobs.append((job_id, item, copies))
            # The batch binding must belong to the batch's own Flow project;
            # a mismatched target is refused instead of being copied onto jobs.
            try:
                bound = check_project(batch.get("flow_target"), batch["flowkit_project_id"])
            except ValueError:
                raise InputValidationError("FLOW_TARGET_PROJECT_MISMATCH") from None
            for job_id, item, copies in jobs:
                for temp, target, _, _ in copies: temp.replace(target); staged.append(target)
                name = f"{batch['name']} - {item['position']:0{width}d}"
                await db.execute("""INSERT INTO production_job
                    (id,name,flowkit_project_id,orientation,material,image_prompt,preset_id,preset_name_at_creation,video_model_key,video_engine)
                    VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (job_id, name, batch["flowkit_project_id"], batch["orientation"], batch["material"], batch["image_prompt"],
                     batch.get("preset_id"), batch.get("preset_name_at_creation"), batch.get("video_model_key"), batch.get("video_engine", "FLOW")))
                await db.execute(
                    "UPDATE production_job SET flow_target=?,review_mode=?,video_prompt_mode=?,image_model=?,image_thinking=?,image_resolution=? WHERE id=?",
                    (target_json(bound), batch.get("review_mode") or "AUTO", batch["video_prompt_mode"],
                     batch.get("image_model"), batch.get("image_thinking"), batch.get("image_resolution"), job_id))
                if batch["video_prompt_mode"] == "COMMON":
                    await db.executemany("INSERT INTO production_clip (id,job_id,position,prompt) VALUES (?,?,?,?)",
                        [(str(uuid4()), job_id, p, prompt) for p, prompt in enumerate(batch["clip_prompts"], 1)])
                for position, (_, target, source, role) in enumerate(copies, 1):
                    metadata = dict(source["metadata"]); metadata["input_asset_id"] = source["id"]
                    await db.execute("""INSERT INTO production_asset
                        (id,job_id,kind,position,local_path,status,metadata,reference_role)
                        VALUES (?,?,'REFERENCE',?,?, 'PENDING',?,?)""",
                        (str(uuid4()), job_id, position, str(target), json.dumps(metadata), role))
                await db.execute("UPDATE production_input_batch_item SET job_id=?,updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?", (job_id, item["id"]))
            await db.execute("UPDATE production_input_batch SET materialization_key=?,materialized_at=strftime('%Y-%m-%dT%H:%M:%SZ','now'),updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=? AND materialized_at IS NULL", (key, batch_id))
            result = await _detail(db, batch_id); await db.commit(); return result
        except BaseException:
            await db.rollback()
            for path in staged: Path(path).unlink(missing_ok=True)
            raise
