"""Production Preset persistence, immutable snapshots, and preset-owned KOL files."""
import hashlib
import json
import os
import shutil
from pathlib import Path
from uuid import UUID, uuid4

from agent.db import schema
from agent.db.production import _one, _rows
from agent.materials import get_material

CONFIG_FIELDS = ("orientation", "material", "image_prompt", "clip_prompts", "kol_enabled",
                 "image_model", "image_thinking", "image_resolution",
                 "video_model_key", "vids_model", "vids_aspect_ratio", "vids_duration_sec")
SAVE_FIELDS = ("name", "description", *CONFIG_FIELDS)

PRESET_SCHEMA = """
CREATE TABLE IF NOT EXISTS production_preset (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL CHECK(length(trim(name)) BETWEEN 1 AND 120),
    description TEXT CHECK(description IS NULL OR length(description) <= 2000),
    flowkit_project_id TEXT NOT NULL,
    flow_project_name_snapshot TEXT,
    orientation TEXT NOT NULL CHECK(orientation IN ('HORIZONTAL','VERTICAL')),
    material TEXT NOT NULL,
    image_prompt TEXT NOT NULL CHECK(length(trim(image_prompt)) > 0),
    clip_prompts TEXT NOT NULL CHECK(json_valid(clip_prompts)),
    kol_enabled INTEGER NOT NULL DEFAULT 0 CHECK(kol_enabled IN (0,1)),
    archived_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS production_preset_active_name
    ON production_preset(lower(name)) WHERE archived_at IS NULL;
CREATE INDEX IF NOT EXISTS production_preset_updated ON production_preset(archived_at, updated_at DESC, id);
CREATE TABLE IF NOT EXISTS production_preset_asset (
    id TEXT PRIMARY KEY,
    preset_id TEXT NOT NULL REFERENCES production_preset(id) ON DELETE CASCADE,
    role TEXT NOT NULL DEFAULT 'KOL' CHECK(role='KOL'),
    local_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    metadata TEXT NOT NULL CHECK(json_valid(metadata)),
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS production_preset_one_kol
    ON production_preset_asset(preset_id) WHERE role='KOL' AND active=1;
CREATE TABLE IF NOT EXISTS production_preset_receipt (
    operation TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    result_id TEXT NOT NULL,
    completed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY(operation, idempotency_key)
);
"""


class PresetError(ValueError):
    def __init__(self, message, status=422):
        super().__init__(message); self.status = status


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def preset_dir(preset_id):
    from agent.config import OUTPUT_DIR
    root = (OUTPUT_DIR / "production-presets").resolve()
    path = root / str(UUID(str(preset_id)))
    if not path.resolve().is_relative_to(root):
        raise PresetError("Preset asset path escapes its owner.")
    return path


def confined_preset(preset_id, path):
    value = Path(path).resolve()
    if not value.is_relative_to(preset_dir(preset_id)):
        raise PresetError("Preset asset path escapes its owner.")
    return value


def _asset(row):
    if not row: return None
    value = dict(row); value["metadata"] = json.loads(value["metadata"]); value["active"] = bool(value["active"])
    value.pop("local_path", None)
    value["file_url"] = f"/api/production/preset-assets/{value['id']}/file"
    return value


async def _full(db, preset_id):
    row = await _one(db, "SELECT * FROM production_preset WHERE id=?", (preset_id,))
    if not row: return None
    value = dict(row); value["clip_prompts"] = json.loads(value["clip_prompts"]); value["kol_enabled"] = bool(value["kol_enabled"])
    asset = await _one(db, "SELECT * FROM production_preset_asset WHERE preset_id=? AND active=1", (preset_id,))
    value["kol_asset"] = _asset(asset)
    for key in ("flowkit_project_id", "flow_project_name_snapshot"):
        value.pop(key, None)
    return value


async def migrate(db):
    columns = {r[1] for r in await (await db.execute("PRAGMA table_info(production_preset)")).fetchall()}
    for column in ("image_model", "image_thinking", "image_resolution",
                   "video_model_key", "vids_model", "vids_aspect_ratio", "vids_duration_sec"):
        if column not in columns:
            await db.execute(f"ALTER TABLE production_preset ADD COLUMN {column} {'INTEGER' if column == 'vids_duration_sec' else 'TEXT'}")
    for table in ("production_job", "production_input_batch"):
        columns = {r[1] for r in await (await db.execute(f"PRAGMA table_info({table})")).fetchall()}
        if "preset_id" not in columns:
            await db.execute(f"ALTER TABLE {table} ADD COLUMN preset_id TEXT REFERENCES production_preset(id) ON DELETE SET NULL")
        if "preset_name_at_creation" not in columns:
            await db.execute(f"ALTER TABLE {table} ADD COLUMN preset_name_at_creation TEXT")
    await db.execute("CREATE INDEX IF NOT EXISTS production_job_preset ON production_job(preset_id)")
    await db.execute("CREATE INDEX IF NOT EXISTS production_input_preset ON production_input_batch(preset_id)")
    await db.commit()


async def _validate(db, body, existing=None):
    data = {k: v for k, v in body.model_dump(exclude_unset=existing is not None, mode="json").items() if k in SAVE_FIELDS or k == "clip_count"}
    merged = dict(existing or {}); merged.update(data)
    clips = merged.get("clip_prompts", [])
    if merged.get("clip_count") is not None and merged["clip_count"] != len(clips):
        raise PresetError("clip_count must match clip_prompts.")
    if not get_material(merged["material"]) and not await _one(db, "SELECT id FROM material WHERE id=?", (merged["material"],)):
        raise PresetError("Choose an available image material.")
    if existing is not None and "image_model" in data and data["image_model"] != existing.get("image_model"):
        if "image_thinking" not in data:
            merged["image_thinking"] = None
        if "image_resolution" not in data:
            merged["image_resolution"] = None
    from agent.services.flow_batch import normalize_flow_image_config
    try:
        m, th, res = normalize_flow_image_config(
            merged.get("image_model"), merged.get("image_thinking"), merged.get("image_resolution"))
    except ValueError as exc:
        raise PresetError(str(exc)) from None
    merged["image_model"], merged["image_thinking"], merged["image_resolution"] = m, th, res
    return merged


async def create(body, key):
    fingerprint = _canonical(body.model_dump(mode="json"))
    async with schema._db_lock:
        db = await schema.get_db()
        try:
            await db.execute("BEGIN IMMEDIATE")
            receipt = await _one(db, "SELECT * FROM production_preset_receipt WHERE operation='create' AND idempotency_key=?", (key,))
            if receipt:
                if receipt["request_fingerprint"] != fingerprint: raise PresetError("Idempotency key was already used for a different preset.", 409)
                result = await _full(db, receipt["result_id"]); await db.commit(); return result, False
            values = await _validate(db, body)
            if values["kol_enabled"]: raise PresetError("Upload a verified KOL before enabling KOL.")
            preset_id = str(uuid4())
            # Legacy NOT NULL column stays as an empty placeholder; no target is persisted.
            await db.execute("""INSERT INTO production_preset
                (id,name,description,flowkit_project_id,flow_project_name_snapshot,orientation,material,image_prompt,clip_prompts,kol_enabled)
                VALUES (?,?,?,?,?,?,?,?,?,0)""", (preset_id, values["name"], values.get("description"), "",
                None, values["orientation"], values["material"], values["image_prompt"], _canonical(values["clip_prompts"])))
            await db.execute(
                "UPDATE production_preset SET image_model=?,image_thinking=?,image_resolution=?,video_model_key=?,vids_model=?,vids_aspect_ratio=?,vids_duration_sec=? WHERE id=?",
                (values.get("image_model"), values.get("image_thinking"), values.get("image_resolution"),
                 values.get("video_model_key"), values.get("vids_model"), values.get("vids_aspect_ratio"),
                 values.get("vids_duration_sec"), preset_id))
            await db.execute("INSERT INTO production_preset_receipt(operation,idempotency_key,request_fingerprint,result_id) VALUES('create',?,?,?)", (key,fingerprint,preset_id))
            result = await _full(db,preset_id); await db.commit(); return result, True
        except BaseException as exc:
            await db.rollback()
            if "production_preset_active_name" in str(exc): raise PresetError("An active preset already uses that name.",409) from None
            raise


async def get(preset_id):
    async with schema._db_lock: return await _full(await schema.get_db(), preset_id)


async def list_all(include_archived=False, limit=50, offset=0):
    async with schema._db_lock:
        db=await schema.get_db(); where="" if include_archived else "WHERE archived_at IS NULL"
        rows=await _rows(db,f"SELECT id FROM production_preset {where} ORDER BY lower(name),id LIMIT ? OFFSET ?",(limit,offset))
        return [await _full(db,r["id"]) for r in rows]


async def update(preset_id, body):
    async with schema._db_lock:
        db=await schema.get_db()
        try:
            await db.execute("BEGIN IMMEDIATE"); current=await _full(db,preset_id)
            if not current: await db.commit(); return None
            if current["archived_at"]: raise PresetError("Restore the preset before editing it.",409)
            if current["updated_at"] != body.expected_updated_at: raise PresetError("Preset was changed by another request.",409)
            values=await _validate(db,body,current)
            if values.get("kol_enabled") and not current["kol_asset"]: raise PresetError("Upload a verified KOL before enabling KOL.")
            fields={k:v for k,v in body.model_dump(exclude_unset=True,mode="json").items() if k in SAVE_FIELDS}
            if any(k in fields for k in ("image_model", "image_thinking", "image_resolution")):
                fields.update(image_model=values.get("image_model"), image_thinking=values.get("image_thinking"),
                              image_resolution=values.get("image_resolution"))
            fields.update(flowkit_project_id="", flow_project_name_snapshot=None)
            if "clip_prompts" in fields: fields["clip_prompts"]=_canonical(fields["clip_prompts"])
            if "kol_enabled" in fields: fields["kol_enabled"]=int(fields["kol_enabled"])
            if fields:
                sets=",".join(f"{k}=?" for k in fields)+",updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now','+0.001 seconds')"
                await db.execute(f"UPDATE production_preset SET {sets} WHERE id=?",(*fields.values(),preset_id))
            result=await _full(db,preset_id); await db.commit(); return result
        except BaseException as exc:
            await db.rollback()
            if "production_preset_active_name" in str(exc): raise PresetError("An active preset already uses that name.",409) from None
            raise


async def set_archived(preset_id, archived):
    async with schema._db_lock:
        db=await schema.get_db(); await db.execute("BEGIN IMMEDIATE")
        row=await _one(db,"SELECT id FROM production_preset WHERE id=?",(preset_id,))
        if not row: await db.commit(); return None
        try:
            stamp="strftime('%Y-%m-%dT%H:%M:%fZ','now')" if archived else "NULL"
            await db.execute(f"UPDATE production_preset SET archived_at={stamp},updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",(preset_id,))
            result=await _full(db,preset_id); await db.commit(); return result
        except BaseException as exc:
            await db.rollback()
            if "production_preset_active_name" in str(exc): raise PresetError("Another active preset already uses that name.",409) from None
            raise


async def delete(preset_id):
    async with schema._db_lock:
        db=await schema.get_db(); await db.execute("BEGIN IMMEDIATE")
        try:
            if not await _one(db,"SELECT id FROM production_preset WHERE id=?",(preset_id,)): await db.commit(); return False
            for table in ("production_job","production_input_batch"):
                if await _one(db,f"SELECT 1 FROM {table} WHERE preset_id=? LIMIT 1",(preset_id,)):
                    raise PresetError("Referenced presets must be archived and cannot be hard deleted.",409)
            await db.execute("DELETE FROM production_preset WHERE id=?",(preset_id,)); await db.commit(); return True
        except BaseException: await db.rollback(); raise


async def snapshot(preset_id):
    async with schema._db_lock:
        db=await schema.get_db(); value=await _full(db,preset_id)
        if not value: return None
        if value["archived_at"]: raise PresetError("Archived presets cannot be newly applied.",409)
        keys=CONFIG_FIELDS
        return {**{k:json.loads(json.dumps(value[k])) for k in keys},"preset_id":value["id"],"preset_name_at_creation":value["name"],"kol_asset_id":value["kol_asset"]["id"] if value["kol_asset"] else None}


def _write_atomic(path, raw):
    path.parent.mkdir(parents=True,exist_ok=True); temp=path.with_suffix(path.suffix+".tmp")
    try:
        with temp.open("xb") as stream: stream.write(raw); stream.flush(); os.fsync(stream.fileno())
        os.replace(temp,path)
    finally:
        temp.unlink(missing_ok=True)


async def replace_kol(preset_id, raw, metadata, key):
    fingerprint=metadata["sha256"]
    async with schema._db_lock:
        db=await schema.get_db(); path=None
        try:
            await db.execute("BEGIN IMMEDIATE")
            preset=await _full(db,preset_id)
            if not preset: await db.commit(); return None,False
            if preset["archived_at"]: raise PresetError("Restore the preset before replacing its KOL.",409)
            receipt=await _one(db,"SELECT * FROM production_preset_receipt WHERE operation=? AND idempotency_key=?",(f"kol:{preset_id}",key))
            if receipt:
                if receipt["request_fingerprint"]!=fingerprint: raise PresetError("Idempotency key was already used for different KOL bytes.",409)
                result=await _full(db,preset_id); await db.commit(); return result,False
            asset_id=str(uuid4()); path=preset_dir(preset_id)/f"{asset_id}{metadata['extension']}"
            _write_atomic(path,raw)
            await db.execute("UPDATE production_preset_asset SET active=0,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE preset_id=? AND active=1",(preset_id,))
            await db.execute("INSERT INTO production_preset_asset(id,preset_id,local_path,sha256,metadata) VALUES(?,?,?,?,?)",(asset_id,preset_id,str(path),metadata["sha256"],_canonical(metadata)))
            await db.execute("UPDATE production_preset SET kol_enabled=1,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",(preset_id,))
            await db.execute("INSERT INTO production_preset_receipt(operation,idempotency_key,request_fingerprint,result_id) VALUES(?,?,?,?)",(f"kol:{preset_id}",key,fingerprint,asset_id))
            result=await _full(db,preset_id); await db.commit(); return result,True
        except BaseException:
            await db.rollback()
            if path: path.unlink(missing_ok=True)
            raise


async def remove_kol(preset_id):
    async with schema._db_lock:
        db=await schema.get_db(); await db.execute("BEGIN IMMEDIATE")
        if not await _one(db,"SELECT id FROM production_preset WHERE id=?",(preset_id,)): await db.commit(); return None
        await db.execute("UPDATE production_preset_asset SET active=0,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE preset_id=? AND active=1",(preset_id,))
        await db.execute("UPDATE production_preset SET kol_enabled=0,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",(preset_id,))
        result=await _full(db,preset_id); await db.commit(); return result


async def asset_file(asset_id):
    async with schema._db_lock:
        db=await schema.get_db(); row=await _one(db,"SELECT * FROM production_preset_asset WHERE id=? AND active=1",(asset_id,))
        if not row:return None
        path=confined_preset(row["preset_id"],row["local_path"]); metadata=json.loads(row["metadata"])
        if not path.is_file() or path.stat().st_size!=metadata["size_bytes"] or hashlib.sha256(path.read_bytes()).hexdigest()!=row["sha256"]: return None
        return path,metadata


async def copy_kol_asset_with_db(db, preset_id, asset_id, destination):
    """Copy one immutable applied KOL snapshot while the caller owns the DB lock."""
    row=await _one(db,"SELECT * FROM production_preset_asset WHERE id=? AND preset_id=?",(asset_id,preset_id))
    if not row:return None
    source=confined_preset(preset_id,row["local_path"]); metadata=json.loads(row["metadata"])
    raw=source.read_bytes() if source.is_file() else b""
    if hashlib.sha256(raw).hexdigest()!=row["sha256"]: raise PresetError("Preset KOL is not verified.")
    destination=Path(destination).resolve(); destination.mkdir(parents=True,exist_ok=True)
    target=destination/f"{uuid4()}{metadata['extension']}"; _write_atomic(target,raw)
    return {"local_path":str(target),"sha256":row["sha256"],"metadata":json.loads(json.dumps(metadata))}


async def copy_kol_asset(preset_id, asset_id, destination):
    """Copy one applied KOL snapshot into a caller-owned directory, even if it is no longer current."""
    async with schema._db_lock:
        return await copy_kol_asset_with_db(await schema.get_db(), preset_id, asset_id, destination)


async def copy_kol(preset_id, destination):
    """Copy the current verified KOL into a caller-owned confined directory."""
    async with schema._db_lock:
        db=await schema.get_db(); row=await _one(db,"SELECT id FROM production_preset_asset WHERE preset_id=? AND active=1",(preset_id,))
    return await copy_kol_asset(preset_id,row["id"],destination) if row else None


async def duplicate(preset_id, body, key):
    fingerprint=_canonical(body.model_dump(mode="json"))+":"+preset_id
    async with schema._db_lock:
        db=await schema.get_db(); target_path=None
        try:
            await db.execute("BEGIN IMMEDIATE")
            receipt=await _one(db,"SELECT * FROM production_preset_receipt WHERE operation='duplicate' AND idempotency_key=?",(key,))
            if receipt:
                if receipt["request_fingerprint"]!=fingerprint: raise PresetError("Idempotency key was already used for a different duplicate.",409)
                result=await _full(db,receipt["result_id"]); await db.commit(); return result,False
            source=await _full(db,preset_id)
            if not source: await db.commit(); return None,False
            new_id=str(uuid4())
            await db.execute("""INSERT INTO production_preset(id,name,description,flowkit_project_id,flow_project_name_snapshot,orientation,material,image_prompt,clip_prompts,kol_enabled)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",(new_id,body.name,source["description"],"",None,source["orientation"],source["material"],source["image_prompt"],_canonical(source["clip_prompts"]),int(source["kol_enabled"])))
            await db.execute(
                "UPDATE production_preset SET image_model=?,image_thinking=?,image_resolution=?,video_model_key=?,vids_model=?,vids_aspect_ratio=?,vids_duration_sec=? WHERE id=?",
                (source.get("image_model"), source.get("image_thinking"), source.get("image_resolution"),
                 source.get("video_model_key"), source.get("vids_model"), source.get("vids_aspect_ratio"),
                 source.get("vids_duration_sec"), new_id))
            asset=await _one(db,"SELECT * FROM production_preset_asset WHERE preset_id=? AND active=1",(preset_id,))
            if asset:
                metadata=json.loads(asset["metadata"]); source_path=confined_preset(preset_id,asset["local_path"]); aid=str(uuid4()); target_path=preset_dir(new_id)/f"{aid}{metadata['extension']}"
                _write_atomic(target_path,source_path.read_bytes())
                await db.execute("INSERT INTO production_preset_asset(id,preset_id,local_path,sha256,metadata) VALUES(?,?,?,?,?)",(aid,new_id,str(target_path),asset["sha256"],asset["metadata"]))
            await db.execute("INSERT INTO production_preset_receipt(operation,idempotency_key,request_fingerprint,result_id) VALUES('duplicate',?,?,?)",(key,fingerprint,new_id))
            result=await _full(db,new_id); await db.commit(); return result,True
        except BaseException as exc:
            await db.rollback()
            if target_path: target_path.unlink(missing_ok=True)
            if "production_preset_active_name" in str(exc): raise PresetError("An active preset already uses that name.",409) from None
            raise
