"""Persisted coordinator above the existing per-job production workflow."""
import asyncio
import json
from uuid import uuid4

from agent.db import crud, schema
from agent.db.production import _get_job, _one, _rows

BATCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS production_batch (
    id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL CHECK(source IN ('SELECTED','ALL')),
    request_fingerprint TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT 'FINAL' CHECK(target IN ('IMAGE','CLIPS','FINAL')),
    input_batch_id TEXT REFERENCES production_input_batch(id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    started_at TEXT,
    completed_at TEXT
);
CREATE TABLE IF NOT EXISTS production_batch_item (
    batch_id TEXT NOT NULL REFERENCES production_batch(id) ON DELETE CASCADE,
    job_id TEXT NOT NULL REFERENCES production_job(id) ON DELETE RESTRICT,
    position INTEGER NOT NULL CHECK(position > 0),
    dispatch_started_at TEXT,
    dispatched_at TEXT,
    last_error TEXT,
    PRIMARY KEY (batch_id, job_id),
    UNIQUE(batch_id, position)
);
CREATE INDEX IF NOT EXISTS production_batch_created ON production_batch(created_at DESC);
CREATE INDEX IF NOT EXISTS production_batch_item_job ON production_batch_item(job_id);
"""


class BatchValidationError(ValueError):
    pass


async def migrate(db):
    """Add target audit fields without rebuilding existing batch tables."""
    columns = {row[1] for row in await (await db.execute("PRAGMA table_info(production_batch)")).fetchall()}
    if "target" not in columns:
        await db.execute("ALTER TABLE production_batch ADD COLUMN target TEXT NOT NULL DEFAULT 'FINAL' CHECK(target IN ('IMAGE','CLIPS','FINAL'))")
    if "input_batch_id" not in columns:
        await db.execute("ALTER TABLE production_batch ADD COLUMN input_batch_id TEXT REFERENCES production_input_batch(id) ON DELETE RESTRICT")
    await db.execute("CREATE INDEX IF NOT EXISTS production_batch_input ON production_batch(input_batch_id, created_at DESC)")
    await db.commit()


def _target_done(job, target):
    image_done = bool(job.get("generated_image") and job["generated_image"]["status"] == "COMPLETED")
    clips_done = image_done and bool(job["clips"]) and all(c["status"] == "COMPLETED" for c in job["clips"])
    return image_done if target == "IMAGE" else clips_done if target == "CLIPS" else job["status"] == "COMPLETED"


def _item_status(job, target="FINAL"):
    if _target_done(job, target):
        return "COMPLETED"
    if job["status"] == "FAILED":
        return "FAILED"
    if job["status"] == "DRAFT":
        return "QUEUED"
    return "RUNNING"


def _aggregate(items):
    states = [item["status"] for item in items]
    if not states or all(state == "QUEUED" for state in states):
        return "QUEUED"
    if all(state == "COMPLETED" for state in states):
        return "COMPLETED"
    if all(state in ("COMPLETED", "FAILED") for state in states):
        return "COMPLETED_WITH_ERRORS" if "COMPLETED" in states else "FAILED"
    return "RUNNING"


async def _eligible(db, row):
    from agent.db.production_management import cleanup_pending
    if await cleanup_pending(db,row["id"]):
        return False, "has unresolved cleanup"
    if row["archived_at"]:
        return False, "is archived"
    if row["status"] == "COMPLETED":
        return False, "is already completed"
    if row["status"] == "DRAFT" or row["status"] == "WAITING_CONNECTION":
        return True, None
    if row["status"] == "FAILED":
        job = await _get_job(db, row["id"])
        if job["can_retry_reference"] or job["current_stage"] == "FINALIZING":
            return True, None
        return False, "cannot be retried safely"
    return False, f"is already active ({row['status']})"


async def eligible_ids():
    async with schema._db_lock:
        db = await schema.get_db()
        rows = await _rows(db, "SELECT * FROM production_job WHERE archived_at IS NULL ORDER BY created_at, rowid")
        result = []
        for row in rows:
            ok, _ = await _eligible(db, row)
            if ok:
                result.append(row["id"])
        return result


async def create_batch(*, job_ids, run_all, idempotency_key, target="FINAL", input_batch_id=None):
    if not idempotency_key.strip():
        raise BatchValidationError("An idempotency key is required.")
    if run_all and job_ids:
        raise BatchValidationError("Run All cannot include explicit job IDs.")
    if not run_all and not job_ids:
        raise BatchValidationError("Choose at least one production job.")
    if len(job_ids) != len(set(job_ids)):
        raise BatchValidationError("Duplicate production job IDs are not allowed.")
    source = "ALL" if run_all else "SELECTED"
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute("BEGIN IMMEDIATE")
        try:
            from agent.services.production_lifecycle import fenced
            if await fenced(db,'EXECUTION_KEY',idempotency_key): raise BatchValidationError('This execution batch was deleted.')
            existing = await _one(db, "SELECT * FROM production_batch WHERE idempotency_key=?", (idempotency_key,))
            requested = [] if run_all else list(job_ids)
            fingerprint = json.dumps({"source": source, "job_ids": requested, "target": target, "input_batch_id": input_batch_id}, separators=(",", ":"))
            if existing:
                if existing["request_fingerprint"] != fingerprint:
                    raise BatchValidationError("This idempotency key was already used for a different batch request.")
                await db.rollback()
                return existing["id"], False
            if run_all:
                rows = await _rows(db, "SELECT * FROM production_job WHERE archived_at IS NULL ORDER BY created_at, rowid")
                requested = []
                for row in rows:
                    ok, _ = await _eligible(db, row)
                    if ok:
                        requested.append(row["id"])
                if not requested:
                    raise BatchValidationError("No eligible active production jobs are available.")
                fingerprint = json.dumps({"source": source, "job_ids": []}, separators=(",", ":"))
            else:
                placeholders = ",".join("?" for _ in requested)
                rows = await _rows(db, f"SELECT * FROM production_job WHERE id IN ({placeholders})", requested)
                by_id = {row["id"]: row for row in rows}
                errors = []
                for job_id in requested:
                    row = by_id.get(job_id)
                    if not row:
                        errors.append(f"{job_id}: not found")
                        continue
                    ok, reason = await _eligible(db, row)
                    if not ok:
                        errors.append(f"{job_id}: {reason}")
                if errors:
                    raise BatchValidationError("Batch rejected: " + "; ".join(errors))
            batch_id = str(uuid4())
            await db.execute("INSERT INTO production_batch (id,idempotency_key,source,request_fingerprint,target,input_batch_id) VALUES (?,?,?,?,?,?)",
                             (batch_id, idempotency_key, source, fingerprint, target, input_batch_id))
            await db.executemany("INSERT INTO production_batch_item (batch_id,job_id,position) VALUES (?,?,?)",
                                 [(batch_id, job_id, position) for position, job_id in enumerate(requested, 1)])
            await db.commit()
            return batch_id, True
        except BaseException:
            await db.rollback()
            raise


_dispatch_locks: dict[str, asyncio.Lock] = {}


async def dispatch_batch(batch_id):
    """Idempotently activate items through run_job; per-job workflow owns all execution."""
    from agent.db.production_workflow import run_job
    lock = _dispatch_locks.setdefault(batch_id, asyncio.Lock())
    async with lock:
        try:
            async with schema._db_lock:
                db = await schema.get_db()
                batch_row = await _one(db, "SELECT target FROM production_batch WHERE id=?", (batch_id,))
                batch_target = batch_row["target"] if batch_row else "FINAL"
                items = await _rows(db, "SELECT job_id,dispatched_at FROM production_batch_item WHERE batch_id=? ORDER BY position", (batch_id,))
                if not items:
                    return None
                await db.execute("UPDATE production_batch SET started_at=coalesce(started_at,?) WHERE id=?", (crud._now(), batch_id))
                await db.commit()
            for item in items:
                if item["dispatched_at"]:
                    continue
                job_id = item["job_id"]
                try:
                    async with schema._db_lock:
                        db = await schema.get_db()
                        await db.execute("UPDATE production_batch_item SET dispatch_started_at=coalesce(dispatch_started_at,?) WHERE batch_id=? AND job_id=?",
                                         (crud._now(), batch_id, job_id))
                        await db.commit()
                    if batch_target == "FINAL":
                        await run_job(job_id, source_batch_id=batch_id)
                    else:
                        await run_job(job_id, batch_target, source_batch_id=batch_id)
                    async with schema._db_lock:
                        db = await schema.get_db()
                        await db.execute("UPDATE production_batch_item SET dispatched_at=coalesce(dispatched_at,?),last_error=NULL WHERE batch_id=? AND job_id=?",
                                         (crud._now(), batch_id, job_id))
                        await db.commit()
                except Exception as exc:
                    async with schema._db_lock:
                        db = await schema.get_db()
                        await db.execute("UPDATE production_batch_item SET last_error=? WHERE batch_id=? AND job_id=?", (str(exc), batch_id, job_id))
                        await db.commit()
            return await reconcile_batch(batch_id)
        finally:
            # Keep the lock object registered so a waiter that already captured
            # it cannot race with a newly created lock for the same batch.
            pass


async def reconcile_batch(batch_id):
    batch = await get_batch(batch_id)
    if not batch:
        return None
    if batch["status"] in ("COMPLETED", "COMPLETED_WITH_ERRORS", "FAILED"):
        async with schema._db_lock:
            db = await schema.get_db()
            await db.execute("UPDATE production_batch SET completed_at=coalesce(completed_at,?) WHERE id=?", (crud._now(), batch_id))
            await db.commit()
        batch = await get_batch(batch_id)
    return batch


async def recover_batches():
    """Safe after restart: /run is idempotent and jobs already activated are unchanged."""
    async with schema._db_lock:
        rows = await _rows(await schema.get_db(), "SELECT id FROM production_batch WHERE completed_at IS NULL ORDER BY created_at")
    for row in rows:
        await dispatch_batch(row["id"])


async def get_batch(batch_id):
    async with schema._db_lock:
        db = await schema.get_db()
        batch = await _one(db, "SELECT * FROM production_batch WHERE id=?", (batch_id,))
        if not batch:
            return None
        rows = await _rows(db, "SELECT * FROM production_batch_item WHERE batch_id=? ORDER BY position", (batch_id,))
        items = []
        for row in rows:
            job = await _get_job(db, row["job_id"])
            items.append({**row, "status": _item_status(job, batch["target"]), "job": job})
        status = _aggregate(items)
        removed=await _one(db,"SELECT count(*) AS n FROM production_delete_marker WHERE kind='EXECUTION_ITEM' AND json_extract(evidence,'$.batch_id')=?",(batch_id,))
        return {**batch, "deleted_items":removed['n'], "status": status, "total_items": len(items),
                "completed_items": sum(item["status"] == "COMPLETED" for item in items), "items": items}


async def list_batches(limit=50, offset=0):
    async with schema._db_lock:
        rows = await _rows(await schema.get_db(), "SELECT id FROM production_batch ORDER BY created_at DESC,rowid DESC LIMIT ? OFFSET ?", (limit, offset))
    return [await reconcile_batch(row["id"]) for row in rows]
