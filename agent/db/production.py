"""Additive Production Studio schema and repositories on FlowKit's shared SQLite DB."""
import json
import shutil
import sqlite3
from pathlib import Path
from uuid import uuid4

from agent.db import schema
from agent.materials import get_material
from agent.services.flow_target import target_json, target_value, check_project
from agent.models.production import (
    ProductionAssetCreate, ProductionAttemptCreate, ProductionJobCreate,
)

# Applied by init_db on every startup. Only new tables/indexes are touched.
PRODUCTION_SCHEMA = """
BEGIN;
CREATE TABLE IF NOT EXISTS production_job (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL CHECK(length(trim(name)) > 0),
    flowkit_project_id TEXT NOT NULL REFERENCES project(id),
    flowkit_video_id TEXT REFERENCES video(id) ON DELETE SET NULL,
    orientation TEXT NOT NULL CHECK(orientation IN ('HORIZONTAL','VERTICAL')),
    material TEXT NOT NULL,
    image_prompt TEXT NOT NULL CHECK(length(trim(image_prompt)) > 0),
    video_engine TEXT NOT NULL DEFAULT 'FLOW' CHECK(video_engine IN ('FLOW','GOOGLE_VIDS','MUSE')),
    execution_target TEXT NOT NULL DEFAULT 'IMAGE' CHECK(execution_target IN ('IMAGE','CLIPS','FINAL')),
    boundary_state TEXT CHECK(boundary_state IN ('IMAGE_READY','CLIPS_READY') OR boundary_state IS NULL),
    status TEXT NOT NULL DEFAULT 'DRAFT' CHECK(status IN
        ('DRAFT','PREPARING','GENERATING_IMAGE','GENERATING_CLIPS','FINALIZING','COMPLETED','FAILED','WAITING_CONNECTION')),
    current_stage TEXT NOT NULL DEFAULT 'DRAFT' CHECK(current_stage IN
        ('DRAFT','PREPARING','GENERATING_IMAGE','GENERATING_CLIPS','FINALIZING')),
    error TEXT,
    generated_image_asset_id TEXT,
    final_video_asset_id TEXT,
    archived_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    FOREIGN KEY(id, generated_image_asset_id) REFERENCES production_asset(job_id, id),
    FOREIGN KEY(id, final_video_asset_id) REFERENCES production_asset(job_id, id)
);
CREATE TABLE IF NOT EXISTS production_clip (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES production_job(id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK(typeof(position) = 'integer' AND position > 0),
    prompt TEXT NOT NULL CHECK(length(trim(prompt)) > 0),
    effective_prompt TEXT,
    flowkit_scene_id TEXT REFERENCES scene(id) ON DELETE SET NULL,
    current_request_id TEXT REFERENCES request(id) ON DELETE SET NULL,
    output_asset_id TEXT,
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK(status IN ('PENDING','PROCESSING','COMPLETED','FAILED')),
    error TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(job_id, position),
    UNIQUE(job_id, id),
    FOREIGN KEY(job_id, output_asset_id) REFERENCES production_asset(job_id, id)
);
CREATE TABLE IF NOT EXISTS production_asset (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES production_job(id) ON DELETE CASCADE,
    clip_id TEXT,
    kind TEXT NOT NULL CHECK(kind IN ('REFERENCE','GENERATED_IMAGE','CLIP','FINAL_VIDEO')),
    position INTEGER CHECK(position IS NULL OR (typeof(position) = 'integer' AND position > 0)),
    local_path TEXT,
    flow_media_id TEXT,
    remote_url TEXT,
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK(status IN ('PENDING','PROCESSING','COMPLETED','FAILED')),
    metadata TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(metadata)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(job_id, id),
    CHECK((kind = 'CLIP') = (clip_id IS NOT NULL)),
    CHECK((kind = 'REFERENCE') = (position IS NOT NULL)),
    FOREIGN KEY(job_id, clip_id) REFERENCES production_clip(job_id, id)
);
CREATE UNIQUE INDEX IF NOT EXISTS production_reference_position
    ON production_asset(job_id, position) WHERE kind = 'REFERENCE';
CREATE TABLE IF NOT EXISTS production_attempt (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES production_job(id) ON DELETE CASCADE,
    clip_id TEXT,
    asset_id TEXT,
    stage TEXT NOT NULL CHECK(stage IN ('PREPARING','GENERATING_IMAGE','GENERATING_CLIPS','FINALIZING')),
    attempt_number INTEGER NOT NULL CHECK(attempt_number > 0),
    request_id TEXT REFERENCES request(id) ON DELETE SET NULL,
    external_operation_id TEXT,
    output_asset_id TEXT,
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK(status IN ('PENDING','PROCESSING','COMPLETED','FAILED')),
    error TEXT,
    operation_started_at TEXT,
    stalled_at TEXT,
    stall_reason TEXT,
    canonical_at TEXT,
    superseded_by_attempt_id TEXT REFERENCES production_attempt(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    CHECK((stage = 'GENERATING_CLIPS') = (clip_id IS NOT NULL)),
    FOREIGN KEY(job_id, clip_id) REFERENCES production_clip(job_id, id),
    FOREIGN KEY(job_id, asset_id) REFERENCES production_asset(job_id, id),
    FOREIGN KEY(job_id, output_asset_id) REFERENCES production_asset(job_id, id)
);
CREATE UNIQUE INDEX IF NOT EXISTS production_attempt_sequence
    ON production_attempt(job_id, stage, coalesce(clip_id,''), coalesce(asset_id,''), attempt_number);
CREATE INDEX IF NOT EXISTS production_job_created ON production_job(created_at, id);
CREATE INDEX IF NOT EXISTS production_job_status ON production_job(status, created_at, id);
CREATE INDEX IF NOT EXISTS production_job_project ON production_job(flowkit_project_id);
CREATE TABLE IF NOT EXISTS production_bulk_receipt (
    idempotency_key TEXT PRIMARY KEY,
    request_fingerprint TEXT NOT NULL,
    result TEXT NOT NULL CHECK(json_valid(result)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
COMMIT;
"""


class ProductionValidationError(ValueError):
    """Safe, user-facing validation failure without database details."""


async def migrate(db):
    columns = {row[1] for row in await (await db.execute("PRAGMA table_info(production_asset)")).fetchall()}
    if "reference_role" not in columns:
        await db.execute("ALTER TABLE production_asset ADD COLUMN reference_role TEXT CHECK(reference_role IN ('LEGACY','REF_A','KOL') OR reference_role IS NULL)")
    await db.execute("UPDATE production_asset SET reference_role='LEGACY' WHERE kind='REFERENCE' AND reference_role IS NULL")
    """Apply additive, restart-safe Production Studio management columns."""
    columns = {row[1] for row in await (await db.execute("PRAGMA table_info(production_job)")).fetchall()}
    if "archived_at" not in columns:
        await db.execute("ALTER TABLE production_job ADD COLUMN archived_at TEXT")
    if "execution_target" not in columns:
        await db.execute("ALTER TABLE production_job ADD COLUMN execution_target TEXT NOT NULL DEFAULT 'FINAL' CHECK(execution_target IN ('IMAGE','CLIPS','FINAL'))")
    if "boundary_state" not in columns:
        await db.execute("ALTER TABLE production_job ADD COLUMN boundary_state TEXT CHECK(boundary_state IN ('IMAGE_READY','CLIPS_READY') OR boundary_state IS NULL)")
    if "video_model_key" not in columns:
        # Persisted selection only; historical rows stay NULL (not recorded).
        await db.execute("ALTER TABLE production_job ADD COLUMN video_model_key TEXT")
    if "flow_target" not in columns:
        await db.execute("ALTER TABLE production_job ADD COLUMN flow_target TEXT")
    if "video_prompt_mode" not in columns:
        await db.execute("ALTER TABLE production_job ADD COLUMN video_prompt_mode TEXT NOT NULL DEFAULT 'COMMON' CHECK(video_prompt_mode IN ('COMMON','JSON'))")
    if "image_scene_id" not in columns:
        await db.execute("ALTER TABLE production_job ADD COLUMN image_scene_id TEXT REFERENCES scene(id)")
    if "video_engine" not in columns:
        await db.execute("ALTER TABLE production_job ADD COLUMN video_engine TEXT NOT NULL DEFAULT 'FLOW' CHECK(video_engine IN ('FLOW','GOOGLE_VIDS','MUSE'))")
    for name in ("image_model", "image_thinking", "image_resolution"):
        if name not in columns:
            await db.execute(f"ALTER TABLE production_job ADD COLUMN {name} TEXT")
    attempt_columns = {row[1] for row in await (await db.execute("PRAGMA table_info(production_attempt)")).fetchall()}
    if attempt_columns:
        for name in ("operation_started_at", "stalled_at", "stall_reason", "canonical_at", "superseded_by_attempt_id",
                     "image_model", "image_thinking", "image_resolution"):
            if name not in attempt_columns:
                await db.execute(f"ALTER TABLE production_attempt ADD COLUMN {name} TEXT")
    await db.execute("CREATE INDEX IF NOT EXISTS production_job_archived ON production_job(archived_at, created_at, id)")
    await db.commit()


async def _one(db, sql, params=()):
    async with db.execute(sql, params) as cursor:
        row = await cursor.fetchone()
        return dict(row) if row else None


async def _rows(db, sql, params=()):
    async with db.execute(sql, params) as cursor:
        return [dict(row) for row in await cursor.fetchall()]


def _asset(row):
    row["metadata"] = json.loads(row["metadata"])
    row["download_status"] = row["metadata"].get("download_status", "PENDING") if row["kind"] in ("CLIP", "FINAL_VIDEO") else None
    row["file_url"] = f"/api/production/assets/{row['id']}/file" if row["local_path"] and (row["download_status"] == "COMPLETED" or row["metadata"].get("local_verified")) else None
    if row['metadata'].get('local_cleanup', {}).get('state') in ('PENDING', 'CLEANED'):
        row['file_url'] = None
    return row


def waiting_video_prompts(job):
    return job.get("video_prompt_mode") == "JSON" and (
        not job.get("clips") or any(not c.get("prompt", "").strip() for c in job["clips"]))


def image_scene_id(job):
    return job.get("image_scene_id") or (job["clips"][0].get("flowkit_scene_id") if job["clips"] else None)


async def _get_job(db, job_id):
    job = await _one(db, "SELECT * FROM production_job WHERE id = ?", (job_id,))
    if job is None:
        return None
    job["flow_target"] = target_value(job.get("flow_target"))
    assets = [_asset(row) for row in await _rows(
        db, "SELECT * FROM production_asset WHERE job_id = ? ORDER BY position, created_at, rowid", (job_id,))]
    by_id = {asset["id"]: asset for asset in assets}
    job["assets"] = assets
    job["references"] = [asset for asset in assets if asset["kind"] == "REFERENCE"]
    job["generated_image"] = by_id.get(job["generated_image_asset_id"])
    job["final_video"] = by_id.get(job["final_video_asset_id"])
    job["clips"] = await _rows(
        db, "SELECT * FROM production_clip WHERE job_id = ? ORDER BY position", (job_id,))
    for clip in job["clips"]:
        clip["output_video"] = by_id.get(clip["output_asset_id"])
    job["attempts"] = await _rows(
        db, "SELECT * FROM production_attempt WHERE job_id = ? ORDER BY created_at, rowid", (job_id,))
    for attempt in job["attempts"]:
        attempt["processing_state"] = (
            "STALLED" if attempt.get("stalled_at") else
            "QUEUED" if attempt["status"] == "PENDING" else attempt["status"]
        )
        attempt["retry_eligible"] = bool(
            attempt["stage"] == "GENERATING_CLIPS" and attempt.get("stalled_at")
            and not attempt.get("canonical_at") and not attempt.get("superseded_by_attempt_id")
        )
    # Only a proven local read failure (before any Flow RPC) is safely retryable here.
    preparing = [a for a in job['attempts'] if a['stage'] == 'PREPARING']
    latest = {a['asset_id']: a for a in preparing}
    job['can_retry_reference'] = bool(
        job['status'] == 'FAILED' and job['current_stage'] == 'PREPARING' and latest
        and len(preparing) == len(job['attempts'])
        and all(a['status'] == 'FAILED' and a['error'] ==
                'Cannot read the reference. Use a local PNG, JPEG or WebP image up to 20 MB.'
                for a in latest.values()))
    job["video_prompt_status"] = "WAITING_JSON" if waiting_video_prompts(job) else "READY"
    return job


async def _insert_asset(db, job_id, body):
    values = body.model_dump(mode="json")
    values["metadata"] = json.dumps(values["metadata"], ensure_ascii=False)
    asset_id = str(uuid4())
    # Column names are only from the validated internal model, never API input keys.
    await db.execute(
        f"INSERT INTO production_asset (id, job_id, {', '.join(values)}) "
        f"VALUES (?, ?, {', '.join('?' for _ in values)})",
        (asset_id, job_id, *values.values()),
    )
    return asset_id


async def create_job(body: ProductionJobCreate) -> dict:
    """Atomically persist a draft and all children; create no FlowKit requests."""
    async with schema._db_lock:
        db = await schema.get_db()
        try:
            await db.execute("BEGIN IMMEDIATE")
            project = await _one(db, "SELECT status FROM project WHERE id = ?", (str(body.flowkit_project_id),))
            if not project or project["status"] != "ACTIVE":
                raise ProductionValidationError("Choose an existing active FlowKit project.")
            if not get_material(body.material) and not await _one(db, "SELECT id FROM material WHERE id = ?", (body.material,)):
                raise ProductionValidationError("Choose an available image material.")
            job_id = str(uuid4())
            await db.execute(
                "INSERT INTO production_job (id, name, flowkit_project_id, orientation, material, image_prompt, video_model_key, video_engine) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (job_id, body.name, str(body.flowkit_project_id), body.orientation, body.material, body.image_prompt,
                 body.video_model_key, body.video_engine),
            )
            await db.execute("UPDATE production_job SET flow_target=? WHERE id=?", (target_json(body.flow_target), job_id))
            await db.executemany(
                "INSERT INTO production_clip (id, job_id, position, prompt) VALUES (?, ?, ?, ?)",
                [(str(uuid4()), job_id, clip.position, clip.prompt) for clip in body.clips],
            )
            for reference in body.references:
                await _insert_asset(db, job_id, ProductionAssetCreate(kind="REFERENCE", **reference.model_dump()))
            result = await _get_job(db, job_id)
            await db.commit()
            return result
        except BaseException:
            await db.rollback()
            raise


async def create_jobs_bulk(body, idempotency_key: str) -> tuple[dict, bool]:
    """Validate and atomically create ordered DRAFT jobs and owned preset KOL snapshots."""
    from agent.db import production_preset
    from agent.services.production_assets import confined, job_dir
    request = body.model_dump(mode="json")
    for job in request["jobs"]:
        if job.get("flow_target") is None:
            job.pop("flow_target", None)
        # An unset model keeps pre-2B.1 receipts byte-identical; a set one changes identity.
        if job.get("video_model_key") is None:
            job.pop("video_model_key", None)
    fingerprint = json.dumps(request, sort_keys=True, separators=(",", ":"))
    copied_paths = []
    async with schema._db_lock:
        db = await schema.get_db()
        try:
            await db.execute("BEGIN IMMEDIATE")
            receipt = await _one(db, "SELECT * FROM production_bulk_receipt WHERE idempotency_key=?", (idempotency_key,))
            if receipt:
                import hashlib
                if receipt["request_fingerprint"] not in (fingerprint, 'sha256:'+hashlib.sha256(fingerprint.encode()).hexdigest()):
                    raise ProductionValidationError("Idempotency key was already used for a different Custom Batch.")
                result = json.loads(receipt["result"])
                from agent.services.production_lifecycle import fenced
                # Preserve the original idempotency receipt, never recreate deleted members.
                for mapping in result.get('jobs',[]):
                    jid=mapping.get('job_id') or mapping.get('id') or mapping.get('job',{}).get('id')
                    if jid and await fenced(db,'JOB',jid):
                        raise ProductionValidationError('This creation receipt contains deleted jobs; it cannot be replayed.')
                await db.commit()
                return result, False
            for row_index, item in enumerate(body.jobs, 1):
                project = await _one(db, "SELECT status FROM project WHERE id=?", (str(item.flowkit_project_id),))
                if not project or project["status"] != "ACTIVE":
                    raise ProductionValidationError(f"Video {row_index}: choose an existing active FlowKit project.")
                if not get_material(item.material) and not await _one(db, "SELECT id FROM material WHERE id=?", (item.material,)):
                    raise ProductionValidationError(f"Video {row_index}: choose an available image material.")
            mappings = []
            for item in body.jobs:
                job_id = str(uuid4())
                kol = None
                if item.preset_kol_asset_id:
                    try:
                        destination = confined(job_id, job_dir(job_id) / "references")
                        kol = await production_preset.copy_kol_asset_with_db(
                            db, str(item.preset_id), str(item.preset_kol_asset_id), destination)
                    except production_preset.PresetError as exc:
                        raise ProductionValidationError(str(exc)) from None
                    if not kol:
                        raise ProductionValidationError("The applied preset KOL snapshot is unavailable.")
                    copied_paths.append(Path(kol["local_path"]))
                await db.execute(
                    "INSERT INTO production_job (id,name,flowkit_project_id,orientation,material,image_prompt,preset_id,preset_name_at_creation,video_model_key,video_engine) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (job_id, item.name, str(item.flowkit_project_id), item.orientation, item.material, item.image_prompt,
                     str(item.preset_id) if item.preset_id else None, item.preset_name_at_creation, item.video_model_key, item.video_engine),
                )
                await db.execute("UPDATE production_job SET flow_target=? WHERE id=?", (target_json(item.flow_target), job_id))
                await db.executemany(
                    "INSERT INTO production_clip (id,job_id,position,prompt) VALUES (?,?,?,?)",
                    [(str(uuid4()), job_id, clip.position, clip.prompt) for clip in item.clips],
                )
                if kol:
                    metadata = dict(kol["metadata"]); metadata["preset_asset_id"] = str(item.preset_kol_asset_id)
                    await _insert_asset(db, job_id, ProductionAssetCreate(
                        kind="REFERENCE", position=1, local_path=kol["local_path"], status="PENDING",
                        metadata=metadata, reference_role="KOL"))
                mappings.append({"client_row_id": str(item.client_row_id), "job": await _get_job(db, job_id)})
            result = {"jobs": mappings}
            await db.execute(
                "INSERT INTO production_bulk_receipt (idempotency_key,request_fingerprint,result) VALUES (?,?,?)",
                (idempotency_key, fingerprint, json.dumps(result, ensure_ascii=False)),
            )
            await db.commit()
            return result, True
        except BaseException:
            await db.rollback()
            for path in copied_paths:
                path.unlink(missing_ok=True)
                shutil.rmtree(path.parent, ignore_errors=True)
            raise


async def get_job(job_id: str) -> dict | None:
    async with schema._db_lock:
        return await _get_job(await schema.get_db(), job_id)


async def list_jobs(*, status: str | None = None, search: str | None = None,
                    limit: int = 50, offset: int = 0, include_archived_completed: bool = False) -> list[dict]:
    async with schema._db_lock:
        db = await schema.get_db()
        clauses, params = [], []
        if status == "ARCHIVED":
            clauses.append("archived_at IS NOT NULL")
        else:
            clauses.append("1=1" if include_archived_completed and status == "COMPLETED" else "archived_at IS NULL")
            if status == "RUNNING":
                clauses.append("status IN ('PREPARING','GENERATING_IMAGE','GENERATING_CLIPS','FINALIZING','WAITING_CONNECTION')")
            elif status:
                clauses.append("status = ?")
                params.append(status)
        if search:
            clauses.append("(name LIKE ? ESCAPE '\\' COLLATE NOCASE OR image_prompt LIKE ? ESCAPE '\\' COLLATE NOCASE)")
            term = search.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            params.extend([f"%{term}%", f"%{term}%"])
        where = "WHERE " + " AND ".join(clauses)
        if include_archived_completed and status == 'COMPLETED':
            from agent.services.production_lifecycle import retained_job
            retained_where = "WHERE name LIKE ? ESCAPE '\\' COLLATE NOCASE" if search else ''
            retained_params = [params[-1]] if search else []
            rows = await _rows(db, f'''SELECT id,0 AS retained,created_at FROM production_job {where}
                UNION ALL SELECT id,1 AS retained,created_at FROM production_retained_final {retained_where}
                UNION ALL SELECT a.id,2 AS retained,a.created_at FROM production_asset a JOIN production_job j ON j.id=a.job_id
                WHERE a.kind='FINAL_VIDEO' AND a.status='COMPLETED'
                AND json_extract(a.metadata,'$.video_reset_retained')=1
                AND json_extract(a.metadata,'$.download_status')='COMPLETED'
                AND (? IS NULL OR j.name LIKE ? ESCAPE '\\' COLLATE NOCASE)
                ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?''', (*params,*retained_params,search,params[-1] if search else None,limit,offset))
            result=[]
            for row in rows:
                if row['retained']==2:
                    asset=_asset(await _one(db,'SELECT * FROM production_asset WHERE id=?',(row['id'],)))
                    job=await _get_job(db,asset['job_id'])
                    result.append(dict(job,id=asset['id'],status='COMPLETED',final_video_asset_id=asset['id'],final_video=asset,clips=[],attempts=[]))
                else:
                    result.append(retained_job(await _one(db,'SELECT * FROM production_retained_final WHERE id=?',(row['id'],))) if row['retained'] else await _get_job(db,row['id']))
            return result
        rows = await _rows(db, f"SELECT id FROM production_job {where} ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                           (*params, limit, offset))
        return [await _get_job(db, row["id"]) for row in rows]


async def update_job(job_id, body) -> dict | None:
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute("BEGIN IMMEDIATE")
        try:
            job = await _get_job(db, job_id)
            if job is None:
                await db.rollback()
                return None
            from agent.db.production_management import assert_not_cleaning
            await assert_not_cleaning(db,job_id)
            if job['status'] != 'DRAFT' or job['archived_at']:
                raise ProductionValidationError("Only an active draft can be edited.")
            values = body.model_dump(exclude_unset=True, exclude={'clips'}, mode='json')
            from agent.services.flow_batch import INGREDIENTS_MODELS
            if values.get('video_model_key', job.get('video_model_key')) in INGREDIENTS_MODELS and (
                    job.get('review_mode') != 'PHASED' or job.get('video_engine') != 'FLOW'
                    or values.get('orientation', job['orientation']) != 'VERTICAL'
                    or not values.get('flow_target', job.get('flow_target'))):
                raise ProductionValidationError('Ingredients 10s requires PHASED, portrait and explicit binding.')
            if ('video_model_key' in values and values['video_model_key'] != job['video_model_key']
                    and any(a['stage'] == 'GENERATING_CLIPS' for a in job['attempts'])):
                # The execution snapshot is frozen once clip generation has started.
                raise ProductionValidationError("The video model cannot change after clip generation has started.")
            if 'flow_target' in values and values['flow_target'] != job.get('flow_target'):
                if job['attempts'] or job['flowkit_video_id'] or job['current_stage'] != 'DRAFT':
                    raise ProductionValidationError("Flow target cannot change after production has started.")
                if await _one(db, "SELECT 1 FROM production_batch_item WHERE job_id=?", (job_id,)):
                    raise ProductionValidationError("Flow target cannot change after scheduling.")
            try:
                check_project(values.get('flow_target', job.get('flow_target')), values.get('flowkit_project_id', job['flowkit_project_id']))
            except ValueError as exc:
                raise ProductionValidationError(str(exc)) from None
            if 'flow_target' in values:
                values['flow_target'] = target_json(values['flow_target'])
            project_id = values.get('flowkit_project_id')
            if project_id:
                project = await _one(db, "SELECT status FROM project WHERE id=?", (project_id,))
                if not project or project['status'] != 'ACTIVE':
                    raise ProductionValidationError("Choose an existing active FlowKit project.")
            material = values.get('material')
            if material and not get_material(material) and not await _one(db, "SELECT id FROM material WHERE id=?", (material,)):
                raise ProductionValidationError("Choose an available image material.")
            for key, value in values.items():
                await db.execute(f"UPDATE production_job SET {key}=?, updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?", (value, job_id))
            if body.clips is not None:
                await db.execute("DELETE FROM production_clip WHERE job_id=?", (job_id,))
                await db.executemany("INSERT INTO production_clip (id, job_id, position, prompt) VALUES (?, ?, ?, ?)",
                                     [(str(uuid4()), job_id, c.position, c.prompt) for c in body.clips])
            result = await _get_job(db, job_id)
            await db.commit()
            return result
        except BaseException:
            await db.rollback()
            raise


async def duplicate_job(job_id: str) -> dict | None:
    """Create an isolated DRAFT; copy only declared inputs and controlled references."""
    from agent.services.production_assets import confined, job_dir
    async with schema._db_lock:
        db = await schema.get_db()
        source = await _get_job(db, job_id)
        if source is None:
            return None
        from agent.db.production_management import assert_not_cleaning
        await assert_not_cleaning(db, job_id)
        new_id = str(uuid4())
        copied = []
        await db.execute("BEGIN IMMEDIATE")
        try:
            await db.execute("INSERT INTO production_job (id,name,flowkit_project_id,orientation,material,image_prompt,video_model_key,video_engine) VALUES (?,?,?,?,?,?,?,?)",
                             (new_id, f"{source['name']} (bản sao)", source['flowkit_project_id'], source['orientation'], source['material'], source['image_prompt'],
                              source['video_model_key'], source.get('video_engine', 'FLOW')))
            await db.execute("UPDATE production_job SET flow_target=? WHERE id=?", (target_json(source.get('flow_target')), new_id))
            await db.executemany("INSERT INTO production_clip (id,job_id,position,prompt) VALUES (?,?,?,?)",
                                 [(str(uuid4()), new_id, c['position'], c['prompt']) for c in source['clips']])
            for ref in source['references']:
                if not ref['local_path'] or not ref['metadata'].get('local_verified'):
                    continue
                old = confined(job_id, ref['local_path'])
                if not old.is_file():
                    continue
                target_dir = confined(new_id, job_dir(new_id) / 'references')
                target_dir.mkdir(parents=True, exist_ok=True)
                target = confined(new_id, target_dir / f"{uuid4()}{old.suffix.lower()}")
                shutil.copy2(old, target)
                copied.append(target)
                metadata = {k: v for k, v in ref['metadata'].items() if k not in ('flow_media_id', 'remote_url')}
                await _insert_asset(db, new_id, ProductionAssetCreate(kind='REFERENCE', position=ref['position'],
                    local_path=str(target), status='PENDING', metadata=metadata,
                    reference_role=ref.get('reference_role') or 'LEGACY'))
            result = await _get_job(db, new_id)
            await db.commit()
            return result
        except BaseException:
            await db.rollback()
            for path in copied:
                Path(path).unlink(missing_ok=True)
            raise


async def set_flow_target(job_id: str, target) -> bool:
    """Adopt a VERIFIED binding for the job's OWN project; never another project.

    Only the tab/connection pair may be refreshed (extension reconnect). The
    ``flowkit_project_id`` column is authoritative and is re-checked here, so a
    stale or hostile target can never move work into a different Flow project.
    """
    value = target_value(target)
    if value is None:
        return False
    async with schema._db_lock:
        db = await schema.get_db()
        row = await _one(db, "SELECT flowkit_project_id, flow_target FROM production_job WHERE id=?", (job_id,))
        if not row or str(row['flowkit_project_id']).lower() != value['project_id']:
            return False
        if row['flow_target'] == target_json(value):
            return False
        await db.execute("UPDATE production_job SET flow_target=?, "
                         "updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?",
                         (target_json(value), job_id))
        await db.commit()
    return True


async def set_archived(job_id: str, archived: bool) -> dict | None:
    async with schema._db_lock:
        db = await schema.get_db()
        job = await _get_job(db, job_id)
        if job is None:
            return None
        from agent.db.production_management import assert_not_cleaning
        await assert_not_cleaning(db,job_id)
        if job['status'] not in ('COMPLETED', 'FAILED'):
            raise ProductionValidationError("Only completed or failed jobs can be archived.")
        await db.execute("UPDATE production_job SET archived_at=CASE WHEN ? THEN strftime('%Y-%m-%dT%H:%M:%SZ','now') ELSE NULL END, updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?", (archived, job_id))
        await db.commit()
        return await _get_job(db, job_id)


async def delete_job(job_id: str, expected_revision: str | None = None) -> bool | None:
    from agent.db.production_management import delete
    return await delete(job_id, expected_revision)


async def create_asset(job_id: str, body: ProductionAssetCreate) -> dict:
    """Store metadata only. No file access, upload, download or output selection."""
    async with schema._db_lock:
        db = await schema.get_db()
        try:
            from agent.db.production_management import assert_not_cleaning
            await assert_not_cleaning(db, job_id)
            asset_id = await _insert_asset(db, job_id, body)
            result = _asset(await _one(db, "SELECT * FROM production_asset WHERE id = ?", (asset_id,)))
            await db.commit()
            return result
        except sqlite3.IntegrityError as exc:
            await db.rollback()
            raise ProductionValidationError("Check the asset's job, clip and reference position.") from exc
        except BaseException:
            await db.rollback()
            raise


async def create_attempt(job_id: str, body: ProductionAttemptCreate) -> dict:
    """Append an attempt record; never run or retry media work."""
    async with schema._db_lock:
        db = await schema.get_db()
        try:
            await db.execute("BEGIN IMMEDIATE")
            from agent.db.production_management import assert_not_cleaning
            await assert_not_cleaning(db, job_id)
            values = body.model_dump(mode="json")
            if body.request_id:
                request = await _one(db,
                    "SELECT r.id FROM request r JOIN production_job j ON r.project_id = j.flowkit_project_id "
                    "WHERE r.id = ? AND j.id = ?", (str(body.request_id), job_id))
                if request is None:
                    raise ProductionValidationError("The request must belong to the job's FlowKit project.")
            sequence = await _one(db,
                "SELECT coalesce(max(attempt_number), 0) + 1 AS n FROM production_attempt "
                "WHERE job_id = ? AND stage = ? AND clip_id IS ? AND asset_id IS ?",
                (job_id, body.stage, values["clip_id"], values["asset_id"]))
            attempt_id = str(uuid4())
            await db.execute(
                f"INSERT INTO production_attempt (id, job_id, attempt_number, {', '.join(values)}) "
                f"VALUES (?, ?, ?, {', '.join('?' for _ in values)})",
                (attempt_id, job_id, sequence["n"], *values.values()),
            )
            result = await _one(db, "SELECT * FROM production_attempt WHERE id = ?", (attempt_id,))
            await db.commit()
            return result
        except sqlite3.IntegrityError as exc:
            await db.rollback()
            raise ProductionValidationError("Attempt references must belong to the same production job.") from exc
        except BaseException:
            await db.rollback()
            raise
