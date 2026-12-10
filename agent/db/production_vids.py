"""Persistent identity and progress for Google Vids clip tasks (Hybrid Task 02A).

One FlowKit clip attempt owns at most one LAB task: `attempt_id` and
`lab_task_id` are UNIQUE, so a repeated submit call can never create a second
generation. Rows survive restarts so polling resumes from the known LAB task
id instead of resubmitting. Task 02B will attach the verified MP4 to the
canonical ProductionClip/ProductionAsset; this module only tracks the adapter
pipeline (submit → poll → ingest).
"""
from uuid import uuid4

from agent.db import schema
from agent.db.production import _one, _rows

# One Chrome profile drives one Vids tab, so the per-batch generation
# concurrency is a small, explicit band rather than the fleet worker count.
MAX_WORKERS_MIN, MAX_WORKERS_MAX = 1, 5

VIDS_SCHEMA = """
CREATE TABLE IF NOT EXISTS production_vids_task (
    id TEXT PRIMARY KEY,
    attempt_id TEXT NOT NULL UNIQUE,
    job_id TEXT NOT NULL,
    clip_id TEXT,
    position INTEGER,
    prompt TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    model TEXT NOT NULL CHECK(model IN ('OMNI_1080P','OMNI_720P')),
    aspect_ratio TEXT NOT NULL CHECK(aspect_ratio IN ('9:16','16:9')),
    duration_sec INTEGER NOT NULL CHECK(duration_sec IN (8,10)),
    input_asset_id TEXT,
    input_path TEXT,
    lab_task_id TEXT UNIQUE,
    lab_status TEXT,
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK(status IN ('PENDING','SUBMITTED','UNKNOWN','COMPLETED','FAILED')),
    error_code TEXT,
    error_message TEXT,
    output_path TEXT,
    sha256 TEXT,
    size_bytes INTEGER,
    probed_duration REAL,
    probed_width INTEGER,
    probed_height INTEGER,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS production_vids_task_job ON production_vids_task(job_id);
CREATE TABLE IF NOT EXISTS production_vids_batch_setting (
    batch_id TEXT PRIMARY KEY,
    max_workers INTEGER NOT NULL CHECK(max_workers BETWEEN 1 AND 5),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE IF NOT EXISTS production_vids_batch_account (
    batch_id TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    identity_email TEXT,
    identity_name TEXT,
    identity_status TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (batch_id, profile_id),
    UNIQUE (batch_id, position)
);
"""

# Additive account columns. Existing tasks keep NULL here: no historical row is
# ever backfilled from a profile's *current* account, so the UI can tell an
# unproven attempt ("Chưa xác minh thực thi") from a recorded one.
ACCOUNT_COLUMNS = {
    'production_vids_task': (
        ('requested_identity_email', 'TEXT'),
        ('requested_identity_name', 'TEXT'),
        ('requested_identity_status', 'TEXT'),
        ('actual_profile_id', 'TEXT'),
        ('actual_identity_email', 'TEXT'),
        ('actual_identity_name', 'TEXT'),
        ('actual_identity_status', 'TEXT'),
        ('actual_evidence', 'TEXT'),
        ('actual_recorded_at', 'TEXT'),
    ),
    'production_vids_batch_setting': (
        ('auto_switch_on_quota', 'INTEGER NOT NULL DEFAULT 0'),
    ),
}

# Submit evidence reported by the LAB. Kept separate from the account columns so
# a legacy row is plainly "no evidence" instead of looking like a failed submit.
EVIDENCE_COLUMNS = {
    'production_vids_task': (
        ('submission_state', 'TEXT'),
    ),
}


class VidsTaskError(ValueError):
    """Adapter-level refusal or terminal problem; `code` is a stable identifier."""

    def __init__(self, message, code='VIDS_ERROR', status=409):
        super().__init__(message)
        self.code = code
        self.status = status


# Terminal LAB outcomes that never prove the clip's own result is absent: the
# engine stopped without a confirmed correlation (or the task vanished), so a
# generated video may still exist on Google's side. A clicked-but-unconfirmed
# submit and an explicit rejection are kept here too: neither may auto-retry.
UNCERTAIN_ERROR_CODES = ('VIDS_TASK_MISSING_AT_LAB', 'VIDS_SUBMISSION_UNKNOWN',
                         'VIDS_SUBMISSION_REJECTED')


def result_unconfirmed(row):
    """The LAB finished, but could not prove which clip the result belongs to —
    or whether one exists. Terminal for FlowKit, yet never a green light for an
    automatic resubmit: the original generation may already own a video."""
    if not row or row['status'] != 'FAILED':
        return False
    code = str(row['error_code'] or '').upper()
    return code.endswith('RESULT_UNCONFIRMED') or code in UNCERTAIN_ERROR_CODES


def quota_not_submitted(row):
    """The only account-switch evidence FlowKit accepts: the LAB reported the
    account's Vids generation cap AND proved the click never reached Google.
    Timeouts, missing cards, login/settings errors and any SUBMITTED/UNKNOWN
    outcome are deliberately not evidence."""
    if not row or row['status'] != 'FAILED' or result_unconfirmed(row):
        return False
    return (str(row['error_code'] or '').upper() == 'VIDS_GENERATION_LIMIT'
            and str(row['submission_state'] or '').upper() == 'NOT_SUBMITTED')


async def migrate(db):
    """Additive: new tables and defaulted/NULL columns only; every existing row
    keeps its data and old batches stay without auto-switch or backups."""
    await db.executescript(VIDS_SCHEMA)
    for group in (ACCOUNT_COLUMNS, EVIDENCE_COLUMNS):
        for table, columns in group.items():
            existing = {row[1] for row in await (await db.execute(f'PRAGMA table_info({table})')).fetchall()}
            for name, ddl in columns:
                if name not in existing:
                    await db.execute(f'ALTER TABLE {table} ADD COLUMN {name} {ddl}')
    await db.commit()


async def create_submission(db, *, attempt_id, job_id, clip_id, position, prompt,
                            profile_id, model, aspect_ratio, duration_sec,
                            input_asset_id=None, input_path=None):
    """Insert the attempt-scoped task row. Returns (row, created): an existing
    row for the same attempt_id is returned unchanged so a repeated call can
    never start a second generation."""
    existing = await _one(db, 'SELECT * FROM production_vids_task WHERE attempt_id=?', (attempt_id,))
    if existing:
        return existing, False
    task_id = str(uuid4())
    await db.execute(
        """INSERT INTO production_vids_task
           (id,attempt_id,job_id,clip_id,position,prompt,profile_id,model,aspect_ratio,duration_sec,input_asset_id,input_path)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (task_id, attempt_id, job_id, clip_id, position, prompt, profile_id, model,
         aspect_ratio, duration_sec, input_asset_id, input_path))
    return await _one(db, 'SELECT * FROM production_vids_task WHERE id=?', (task_id,)), True


async def attach_lab_task(db, task_id, lab_task_id, lab_status='queued'):
    await db.execute("UPDATE production_vids_task SET lab_task_id=?,lab_status=?,status='SUBMITTED',"
                     "error_code=NULL,error_message=NULL,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",
                     (lab_task_id, lab_status, task_id))


async def record_requested_identity(db, task_id, identity):
    """Snapshot the requested account's identity at submit time. Historical rows
    keep NULL and are never re-derived from a profile's current account."""
    identity = identity or {}
    await db.execute("""UPDATE production_vids_task SET requested_identity_email=?,
        requested_identity_name=?,requested_identity_status=?,
        updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?""",
        (identity.get('email'), identity.get('name'), identity.get('status'), task_id))


async def record_submission_state(db, task_id, state):
    """Store the LAB's submit evidence once. A later (possibly ambiguous) poll
    never rewrites the decisive first proof."""
    if state not in ('NOT_SUBMITTED', 'SUBMITTED', 'UNKNOWN'):
        return
    await db.execute("""UPDATE production_vids_task SET submission_state=coalesce(submission_state,?),
        updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?""", (state, task_id))


async def record_actual_evidence(db, attempt_id, profile_id, evidence, identity=None):
    """First LAB execution proof of this attempt: the profile the LAB bound the
    task to plus the identity snapshot the LAB recorded in that same claim.
    Never inferred from the requested account or from a profile's current
    account, and never overwritten by a later poll."""
    if not attempt_id or not profile_id or not evidence:
        return
    identity = identity or {}
    await db.execute("""UPDATE production_vids_task SET actual_profile_id=?,actual_identity_email=?,
        actual_identity_name=?,actual_identity_status=?,actual_evidence=?,
        actual_recorded_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        WHERE attempt_id=? AND actual_profile_id IS NULL""",
        (profile_id, identity.get('email'), identity.get('name'), identity.get('status'),
         evidence, attempt_id))


async def mark(db, task_id, status, *, lab_status=None, error_code=None, error_message=None):
    await db.execute("UPDATE production_vids_task SET status=?,"
                     "lab_status=coalesce(?,lab_status),"
                     "error_code=coalesce(?,error_code),error_message=coalesce(?,error_message),"
                     "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",
                     (status, lab_status, error_code, error_message, task_id))


async def save_result(db, task_id, *, output_path, sha256, size_bytes, probed_duration,
                      probed_width, probed_height, lab_status='completed'):
    await db.execute("""UPDATE production_vids_task SET status='COMPLETED',lab_status=?,output_path=?,
        sha256=?,size_bytes=?,probed_duration=?,probed_width=?,probed_height=?,error_code=NULL,error_message=NULL,
        updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?""",
        (lab_status, output_path, sha256, size_bytes, probed_duration, probed_width, probed_height, task_id))


def clamp_max_workers(value) -> int:
    """Anything outside the supported band becomes a value the LAB can honour,
    never a stored setting that silently disables concurrency."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = MAX_WORKERS_MIN
    return max(MAX_WORKERS_MIN, min(MAX_WORKERS_MAX, number))


async def get_max_workers(db, batch_id) -> int:
    row = await _one(db, 'SELECT max_workers FROM production_vids_batch_setting WHERE batch_id=?', (batch_id,))
    return clamp_max_workers(row['max_workers']) if row else MAX_WORKERS_MIN


async def set_max_workers(db, batch_id, value) -> int:
    effective = clamp_max_workers(value)
    await db.execute("""INSERT INTO production_vids_batch_setting (batch_id,max_workers) VALUES (?,?)
        ON CONFLICT(batch_id) DO UPDATE SET max_workers=excluded.max_workers,
        updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')""", (batch_id, effective))
    await db.commit()
    return effective


async def get_by_attempt(attempt_id):
    async with schema._db_lock:
        db = await schema.get_db()
        return await _one(db, 'SELECT * FROM production_vids_task WHERE attempt_id=?', (attempt_id,))


async def list_for_job(job_id):
    async with schema._db_lock:
        db = await schema.get_db()
        return await _rows(db, 'SELECT * FROM production_vids_task WHERE job_id=? ORDER BY created_at,rowid', (job_id,))
