"""Persisted per-batch dispatch brakes. Already sent work can finish."""
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar


from agent.db import crud, schema
from agent.db.production import _one

PAUSE_SCHEMA = """
CREATE TABLE IF NOT EXISTS production_phased_pause(
    batch_id TEXT PRIMARY KEY REFERENCES production_input_batch(id) ON DELETE CASCADE,
    image_paused INTEGER NOT NULL DEFAULT 0 CHECK(image_paused IN (0, 1)),
    video_paused INTEGER NOT NULL DEFAULT 0 CHECK(video_paused IN (0, 1)),
    updated_at TEXT NOT NULL
);
"""
_COLUMNS = {"image": "image_paused", "video": "video_paused"}
IMAGE_PAUSED = 'PRODUCTION_IMAGE_PAUSED_BEFORE_SEND'
_image_job = ContextVar('production_image_job', default=None)


@contextmanager
def image_dispatch(job_id):
    scope = _image_job.set(job_id)
    try:
        yield
    finally:
        _image_job.reset(scope)


@asynccontextmanager
async def image_send_gate(*, check=True):
    job_id = _image_job.get()
    if not check or job_id is None:
        yield True
        return
    # Serialize the handoff to the provider transport with saving Pause. Do
    # not hold the lock while waiting for the provider's result.
    async with schema._db_lock:
        yield not await dispatch_paused(await schema.get_db(), job_id, 'GENERATING_IMAGE')


async def migrate(db):
    await db.executescript(PAUSE_SCHEMA)
    await db.commit()


def effective(row, batch_id=None):
    return {
        "batch_id": (row["batch_id"] if row else None) or batch_id,
        "image_paused": bool(row["image_paused"]) if row else False,
        "video_paused": bool(row["video_paused"]) if row else False,
        "updated_at": row["updated_at"] if row else None,
    }


async def get_state(batch_id):
    async with schema._db_lock:
        row = await _one(await schema.get_db(),
                         "SELECT * FROM production_phased_pause WHERE batch_id=?", (batch_id,))
    return effective(row, batch_id)


async def save_state(batch_id, *, image_paused=None, video_paused=None):
    """Update only supplied lanes; Resume creates no work."""
    async with schema._db_lock:
        db = await schema.get_db()
        row = await _one(db, "SELECT * FROM production_phased_pause WHERE batch_id=?", (batch_id,))
        values = {**effective(row), "batch_id": batch_id}
        values["image_paused"] = int(bool(values["image_paused"] if image_paused is None else image_paused))
        values["video_paused"] = int(bool(values["video_paused"] if video_paused is None else video_paused))
        values["updated_at"] = crud._now()
        await db.execute("""INSERT INTO production_phased_pause(batch_id,image_paused,video_paused,updated_at)
            VALUES (:batch_id,:image_paused,:video_paused,:updated_at)
            ON CONFLICT(batch_id) DO UPDATE SET image_paused=:image_paused,
            video_paused=:video_paused,updated_at=:updated_at""", values)
        await db.commit()
        saved = await _one(db, "SELECT * FROM production_phased_pause WHERE batch_id=?", (batch_id,))
    return effective(saved, batch_id)


async def is_paused(db, batch_id, kind):
    column = _COLUMNS[kind]
    row = await _one(db, f"SELECT {column} AS paused FROM production_phased_pause WHERE batch_id=?", (batch_id,))
    return bool(row and row["paused"])


async def dispatch_paused(db, job_id, stage):
    """Image work is shared by all review modes; the video brake stays PHASED."""
    kind = "image" if stage == "GENERATING_IMAGE" else "video" if stage == "GENERATING_CLIPS" else None
    if not kind:
        return False
    column = _COLUMNS[kind]
    row = await _one(db, f"""SELECT 1 AS paused
        FROM production_input_batch_item i
        JOIN production_input_batch b ON b.id=i.input_batch_id
        JOIN production_phased_pause p ON p.batch_id=i.input_batch_id
         WHERE i.job_id=? AND p.{column}=1
           AND (b.review_mode='PHASED' OR (b.review_mode='HYBRID' AND ?='image'))
         LIMIT 1""", (job_id, kind))
    return row is not None
