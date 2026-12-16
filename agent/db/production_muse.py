"""Persistent identity and progress for Muse clip tasks (Flow x Muse lane).

One FlowKit clip attempt owns at most one gateway task. The row is written
(PENDING) *before* any HTTP call and its `idempotency_key` is the attempt id, so
a lost POST can be replayed with the same key and the gateway returns the same
task instead of starting a second generation. `gateway_task_id` is UNIQUE.

Status vocabulary matches the Google Vids lane so Tab 3 treats both alike:
PENDING (reserved, gateway not confirmed), SUBMITTED (gateway task known),
UNKNOWN (Muse may have produced a video; the task itself is never resubmitted),
COMPLETED, FAILED (Muse confirmed nothing was produced).
"""
import re
from uuid import uuid4

from agent.db import schema
from agent.db.production import _one, _rows

MUSE_SCHEMA = """
CREATE TABLE IF NOT EXISTS production_muse_task (
    id TEXT PRIMARY KEY,
    attempt_id TEXT NOT NULL UNIQUE,
    idempotency_key TEXT NOT NULL UNIQUE,
    job_id TEXT NOT NULL,
    clip_id TEXT,
    position INTEGER,
    prompt TEXT NOT NULL,
    account_id TEXT NOT NULL,
    account_label TEXT,
    aspect_ratio TEXT NOT NULL CHECK(aspect_ratio IN ('9:16','16:9')),
    duration_sec INTEGER NOT NULL CHECK(duration_sec IN (5,6,8,10)),
    input_asset_id TEXT,
    input_path TEXT,
    gateway_task_id TEXT UNIQUE,
    gateway_status TEXT,
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK(status IN ('PENDING','SUBMITTED','UNKNOWN','COMPLETED','FAILED')),
    sent INTEGER,
    scheduled_task INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    error_message TEXT,
    output_path TEXT,
    sha256 TEXT,
    size_bytes INTEGER,
    probed_duration REAL,
    probed_width INTEGER,
    probed_height INTEGER,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    submitted_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS production_muse_task_job ON production_muse_task(job_id);
CREATE INDEX IF NOT EXISTS production_muse_task_account ON production_muse_task(account_id, status);
CREATE TABLE IF NOT EXISTS production_muse_batch_setting (
    batch_id TEXT PRIMARY KEY,
    running INTEGER NOT NULL DEFAULT 0 CHECK(running IN (0,1)),
    max_workers INTEGER CHECK(max_workers IS NULL OR max_workers BETWEEN 1 AND 50),
    max_attempts INTEGER NOT NULL DEFAULT 3 CHECK(max_attempts BETWEEN 1 AND 10),
    retry_enabled INTEGER NOT NULL DEFAULT 0 CHECK(retry_enabled IN (0,1)),
    retry_max_attempts INTEGER NOT NULL DEFAULT 3 CHECK(retry_max_attempts >= 1),
    retry_interval_seconds INTEGER NOT NULL DEFAULT 30 CHECK(retry_interval_seconds BETWEEN 5 AND 3600),
    backoff_until TEXT,
    backoff_step INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE IF NOT EXISTS production_muse_batch_account (
    batch_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    label TEXT,
    position INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (batch_id, account_id)
);
CREATE TABLE IF NOT EXISTS production_muse_account_state (
    account_id TEXT PRIMARY KEY,
    label TEXT,
    cooldown_until TEXT,
    cooldown_reason TEXT,
    video_limit_until TEXT,
    weekly_video_limit_until TEXT,
    weekly_video_limit_reset_known INTEGER NOT NULL DEFAULT 0,
    blocked_reason TEXT,
    quota TEXT CHECK(quota IS NULL OR json_valid(quota)),
    quota_checked_at TEXT,
    last_assigned_at TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
"""

TASK_COLUMNS = (
    # Set once the scheduler has applied this terminal task's account/batch effect.
    ("effect_applied_at", "TEXT"),
    # 1 when Muse created a recurring Scheduled Task (e.g. every 3h) for this attempt.
    ("scheduled_task", "INTEGER NOT NULL DEFAULT 0"),
)

BATCH_COLUMNS = (
    ("muse_aspect_ratio", "TEXT NOT NULL DEFAULT '9:16'"),
    ("muse_duration_sec", "INTEGER NOT NULL DEFAULT 8"),
)

# Auto Retry video: per-batch, independent of the image/video Auto Retry of the
# PHASED lane. retry_max_attempts has no upper bound on purpose (operator's call),
# and the first try of a clip never counts against it.
SETTING_COLUMNS = (
    ("retry_enabled", "INTEGER NOT NULL DEFAULT 0 CHECK(retry_enabled IN (0,1))"),
    ("retry_max_attempts", "INTEGER NOT NULL DEFAULT 3 CHECK(retry_max_attempts >= 1)"),
    ("retry_interval_seconds",
     "INTEGER NOT NULL DEFAULT 30 CHECK(retry_interval_seconds BETWEEN 5 AND 3600)"),
)

# Gateway error codes (muse2api flowkit-patch) that prove Muse produced nothing
# immediately: the clip may run again on another eligible account.
NO_VIDEO_CODES = ('NOT_SENT', 'PROXY', 'AUTH', 'QUOTA_EXHAUSTED', 'LIMIT_REACHED',
                  'WEEKLY_VIDEO_LIMIT', 'REFUSAL_REGION', 'REFUSAL_POLICY', 'SERVICE_BUSY')
VIDEO_LIMIT_CODES = ('LIMIT_REACHED', 'WEEKLY_VIDEO_LIMIT')
# Codes after which Muse may still deliver a video.
UNCERTAIN_CODES = ('TIMEOUT', 'UNKNOWN_AFTER_SEND', 'INTERRUPTED')
# Codes that say "this account cannot take video work right now".
ACCOUNT_CODES = ('AUTH', 'PROXY', 'QUOTA_EXHAUSTED', 'LIMIT_REACHED', 'WEEKLY_VIDEO_LIMIT', 'REFUSAL_REGION')

_SCHEDULED_TASK_TEXT_RE = re.compile(
    r"(?:\bview\s+scheduled\s+task\b"
    r"|\bscheduled\s+task\b[\s\S]{0,160}\b(?:video|limit|giới\s+hạn|chạy\s+lại|tạo\s+lại)\b"
    r"|\bhẹn\s+(?:tự\s+)?chạy\s+lại\b"
    r"|\bcứ\s+3\s*giờ\s+thử\s+(?:lại\s+)?một\s+lần\b"
    r"|\bevery\s+3\s*hours?\b"
    r"|定时任务|额度恢复后(?:再|自动)?(?:生成|重试))",
    re.I,
)


def detect_scheduled_task_text(text: str | None) -> bool:
    return bool(text and _SCHEDULED_TASK_TEXT_RE.search(str(text)))


class MuseTaskError(ValueError):
    """Lane-level refusal or terminal problem; `code` is a stable identifier."""

    def __init__(self, message, code='MUSE_ERROR', status=409):
        super().__init__(message)
        self.code = code
        self.status = status


def classify_failure(error_code, *, scheduled_task: bool = False):
    """Map a gateway failure to the FlowKit task status.

    Confirmed video limits (WEEKLY_VIDEO_LIMIT / LIMIT_REACHED) always become
    FAILED immediately — even when Muse spawned a background Scheduled Task — so
    the scheduler can reassign the clip to another eligible account right away.
    All non-limit uncertain or scheduled post-send outcomes stay UNKNOWN."""
    code = str(error_code or '').upper()
    if code in VIDEO_LIMIT_CODES:
        return 'FAILED'
    if scheduled_task:
        return 'UNKNOWN'
    return 'FAILED' if code in NO_VIDEO_CODES else 'UNKNOWN'


# --- video_engine CHECK relaxation --------------------------------------------
# Databases created before MUSE existed keep CHECK(video_engine IN ('FLOW','GOOGLE_VIDS')).
# SQLite cannot alter a CHECK in place, so the documented table rebuild is used,
# only for tables whose stored schema still rejects MUSE (same procedure as MIG-01
# in production_phased for review_mode).
_ENGINE_COLUMN = r'(?:"video_engine"|`video_engine`|\[video_engine\]|video_engine)'
_ENGINE_CHECK = re.compile(
    rf"CHECK\s*\(\s*(?:(?:\"[^\"]+\"|`[^`]+`|\[[^\]]+\]|[A-Za-z_][\w$]*)\s*\.\s*)?"
    rf"{_ENGINE_COLUMN}\s+IN\s*\(([^()]*)\)\s*\)",
    re.IGNORECASE,
)
_ENGINE_TABLES = ("production_job", "production_input_batch")
_TEMP_SUFFIX = "__video_engine_migration"


def _allows_muse(values):
    return re.search(r"\bMUSE\b", values, re.IGNORECASE) is not None


def rejects_muse(definition):
    return any(not _allows_muse(m.group(1)) for m in _ENGINE_CHECK.finditer(definition or ""))


def relaxed_definition(definition):
    pieces, end = [], 0
    for match in _ENGINE_CHECK.finditer(definition or ""):
        if _allows_muse(match.group(1)):
            continue
        pieces.append(definition[end:match.start(1)])
        pieces.append(match.group(1).rstrip() + ", 'MUSE'")
        end = match.end(1)
    if not pieces:
        return definition
    pieces.append(definition[end:])
    return "".join(pieces)


async def _rebuild(db, table, definition, artifacts):
    from agent.db.production_phased import _create_schema_artifacts, _renamed_definition
    temporary = table + _TEMP_SUFFIX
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
    if not stored or rejects_muse(stored[0]):
        raise RuntimeError(f"{table}: rebuild left a video_engine CHECK that rejects MUSE")


async def relax_video_engine_checks(db):
    from agent.db.production_phased import _schema_artifacts
    rebuilds = []
    for table in _ENGINE_TABLES:
        stored = await (await db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,))).fetchone()
        if stored and rejects_muse(stored[0]):
            rebuilds.append((table, relaxed_definition(stored[0]), await _schema_artifacts(db, table)))
    if not rebuilds:
        return []
    foreign_keys = (await (await db.execute("PRAGMA foreign_keys")).fetchone())[0]
    await db.commit()  # PRAGMA foreign_keys is a no-op inside a transaction
    await db.execute("PRAGMA foreign_keys=OFF")
    if (await (await db.execute("PRAGMA foreign_keys")).fetchone())[0]:
        raise RuntimeError("Could not disable foreign keys for the video_engine rebuild")
    try:
        await db.execute("BEGIN IMMEDIATE")
        try:
            for table, definition, artifacts in rebuilds:
                await _rebuild(db, table, definition, artifacts)
            violations = await (await db.execute("PRAGMA foreign_key_check")).fetchall()
            if violations:
                raise RuntimeError(
                    f"foreign_key_check found {len(violations)} violation(s) after video_engine rebuild")
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    finally:
        if foreign_keys:
            await db.execute("PRAGMA foreign_keys=ON")
    return [table for table, _definition, _artifacts in rebuilds]


async def migrate(db):
    """Additive tables/columns, then relax a legacy video_engine CHECK."""
    await db.executescript(MUSE_SCHEMA)
    columns = {row[1] for row in await (await db.execute("PRAGMA table_info(production_input_batch)")).fetchall()}
    for name, ddl in BATCH_COLUMNS:
        if name not in columns:
            await db.execute(f"ALTER TABLE production_input_batch ADD COLUMN {name} {ddl}")
    columns = {row[1] for row in await (await db.execute("PRAGMA table_info(production_muse_task)")).fetchall()}
    for name, ddl in TASK_COLUMNS:
        if name not in columns:
            await db.execute(f"ALTER TABLE production_muse_task ADD COLUMN {name} {ddl}")
    columns = {row[1] for row in await (await db.execute("PRAGMA table_info(production_muse_account_state)")).fetchall()}
    if 'video_limit_until' not in columns:
        await db.execute('ALTER TABLE production_muse_account_state ADD COLUMN video_limit_until TEXT')
    if 'weekly_video_limit_until' not in columns:
        await db.execute('ALTER TABLE production_muse_account_state ADD COLUMN weekly_video_limit_until TEXT')
    if 'weekly_video_limit_reset_known' not in columns:
        await db.execute('ALTER TABLE production_muse_account_state ADD COLUMN weekly_video_limit_reset_known INTEGER NOT NULL DEFAULT 0')
    columns = {row[1] for row in await (await db.execute("PRAGMA table_info(production_muse_batch_setting)")).fetchall()}
    for name, ddl in SETTING_COLUMNS:
        if name not in columns:
            await db.execute(f"ALTER TABLE production_muse_batch_setting ADD COLUMN {name} {ddl}")
    await db.commit()
    await relax_video_engine_checks(db)


# --- task rows -------------------------------------------------------------------
_STAMP = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"


async def video_limit_active(db, account_id):
    """Return 'WEEKLY_VIDEO_LIMIT', 'LIMIT_REACHED', or None (truthy iff video-limited)."""
    from agent.services import muse_scheduler as rules
    state = await _one(
        db,
        'SELECT video_limit_until, weekly_video_limit_until FROM production_muse_account_state WHERE account_id=?',
        (account_id,),
    )
    if not state:
        return None
    now = rules.utcnow()
    wk_until = rules.parse_time(state.get('weekly_video_limit_until'))
    if wk_until and wk_until > now:
        return 'WEEKLY_VIDEO_LIMIT'
    daily_until = rules.parse_time(state.get('video_limit_until'))
    if daily_until and daily_until > now:
        return 'LIMIT_REACHED'
    return None


async def record_video_limit(db, row, reported_reset, *, code='LIMIT_REACHED'):
    from agent.services import muse_scheduler as rules
    code = str(code or 'LIMIT_REACHED').upper()
    effect = rules.account_effect(code, rules.utcnow(), video_limit_reset_at=reported_reset)
    if code == 'WEEKLY_VIDEO_LIMIT':
        until_iso = rules.iso(effect['weekly_video_limit_until'])
        known = int(bool(effect.get('weekly_video_limit_reset_known')))
        await db.execute(f'''INSERT INTO production_muse_account_state
            (account_id,label,weekly_video_limit_until,weekly_video_limit_reset_known)
            VALUES (?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET
            weekly_video_limit_until=CASE
                WHEN excluded.weekly_video_limit_reset_known=1 THEN excluded.weekly_video_limit_until
                ELSE max(coalesce(weekly_video_limit_until,''),excluded.weekly_video_limit_until)
            END,
            weekly_video_limit_reset_known=CASE
                WHEN excluded.weekly_video_limit_reset_known=1 THEN 1
                WHEN coalesce(weekly_video_limit_until,'')<=excluded.weekly_video_limit_until THEN excluded.weekly_video_limit_reset_known
                ELSE coalesce(weekly_video_limit_reset_known,0)
            END,
            updated_at={_STAMP}''',
            (row['account_id'], row['account_label'], until_iso, known))
    else:
        await db.execute(f'''INSERT INTO production_muse_account_state (account_id,label,video_limit_until)
            VALUES (?,?,?) ON CONFLICT(account_id) DO UPDATE SET
            video_limit_until=max(coalesce(video_limit_until,''),excluded.video_limit_until), updated_at={_STAMP}''',
            (row['account_id'], row['account_label'], rules.iso(effect['cooldown_until'])))
    await db.execute(f'UPDATE production_muse_task SET effect_applied_at={_STAMP} WHERE id=?', (row['id'],))


async def clear_video_limits(db, account_id):
    """Clear active video limit state once a video task genuinely succeeds on this account."""
    if not account_id:
        return
    await db.execute(f'''UPDATE production_muse_account_state
        SET video_limit_until=NULL, weekly_video_limit_until=NULL, weekly_video_limit_reset_known=0,
            updated_at={_STAMP}
        WHERE account_id=?''', (account_id,))


async def create_reservation(db, *, attempt_id, job_id, clip_id, position, prompt, account_id,
                             account_label, aspect_ratio, duration_sec, input_asset_id=None):
    """Insert the attempt-scoped row before any HTTP call. Returns (row, created);
    an existing row for the attempt is returned unchanged."""
    existing = await _one(db, 'SELECT * FROM production_muse_task WHERE attempt_id=?', (attempt_id,))
    if existing:
        return existing, False
    task_id = str(uuid4())
    await db.execute(
        """INSERT INTO production_muse_task
           (id,attempt_id,idempotency_key,job_id,clip_id,position,prompt,account_id,account_label,
            aspect_ratio,duration_sec,input_asset_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (task_id, attempt_id, f'flowkit-muse-{attempt_id}', job_id, clip_id, position, prompt,
         account_id, account_label, aspect_ratio, duration_sec, input_asset_id))
    return await _one(db, 'SELECT * FROM production_muse_task WHERE id=?', (task_id,)), True


async def attach_gateway_task(db, task_id, gateway_task_id, gateway_status='queued'):
    await db.execute(
        f"""UPDATE production_muse_task SET gateway_task_id=?,gateway_status=?,status='SUBMITTED',
            error_code=NULL,error_message=NULL,submitted_at=coalesce(submitted_at,{_STAMP}),
            updated_at={_STAMP} WHERE id=? AND (gateway_task_id IS NULL OR gateway_task_id=?)""",
        (gateway_task_id, gateway_status, task_id, gateway_task_id))


async def mark(db, task_id, status, *, gateway_status=None, error_code=None, error_message=None,
               sent=None, scheduled_task=None):
    terminal = status in ('COMPLETED', 'FAILED', 'UNKNOWN')
    await db.execute(
        f"""UPDATE production_muse_task SET status=?,gateway_status=coalesce(?,gateway_status),
            error_code=coalesce(?,error_code),error_message=coalesce(?,error_message),
            sent=coalesce(?,sent),
            scheduled_task=CASE WHEN ? IS NULL THEN scheduled_task ELSE ? END,
            finished_at=CASE WHEN ? THEN coalesce(finished_at,{_STAMP}) ELSE finished_at END,
            updated_at={_STAMP} WHERE id=?""",
        (status, gateway_status, error_code, error_message,
         None if sent is None else int(bool(sent)),
         None if scheduled_task is None else int(bool(scheduled_task)),
         0 if scheduled_task is None else int(bool(scheduled_task)),
         int(terminal), task_id))


async def save_result(db, task_id, *, output_path, sha256, size_bytes, probed_duration,
                      probed_width, probed_height):
    await db.execute(
        f"""UPDATE production_muse_task SET status='COMPLETED',gateway_status='completed',sent=1,
            output_path=?,sha256=?,size_bytes=?,probed_duration=?,probed_width=?,probed_height=?,
            error_code=NULL,error_message=NULL,finished_at=coalesce(finished_at,{_STAMP}),
            updated_at={_STAMP} WHERE id=?""",
        (output_path, sha256, size_bytes, probed_duration, probed_width, probed_height, task_id))


async def get_by_attempt(attempt_id):
    async with schema._db_lock:
        db = await schema.get_db()
        return await _one(db, 'SELECT * FROM production_muse_task WHERE attempt_id=?', (attempt_id,))


async def list_for_job(job_id):
    async with schema._db_lock:
        db = await schema.get_db()
        return await _rows(db, 'SELECT * FROM production_muse_task WHERE job_id=? ORDER BY created_at,rowid',
                           (job_id,))
