"""Per-batch Auto Retry for phased image/video management.

Data layer + one scan service. Auto retries are NOT a second generation engine:
the scan reuses the exact manual regenerate paths (`production_phased_video.change`
and `production_phased.regenerate_image`), so every retry is an ordinary queued
request dispatched by the existing worker under MAX_CONCURRENT_REQUESTS /
API_COOLDOWN, and every existing gate (live Flow session, fences, writer leases,
frozen clip-phase image source) still applies.

Attempts created by the scan are marked `production_attempt.auto_retry=1`; the
retry counter (`auto_streak`) counts those attempts since the last READY version,
so any success resets the streak and the configured maximum bounds only NEW
generations, never the worker's internal transport/CAPTCHA retries.
"""
import asyncio
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

from agent.config import POLL_INTERVAL
from agent.db import schema
from agent.db.production import _one, _rows

AUTO_RETRY_SCHEMA = """
CREATE TABLE IF NOT EXISTS production_auto_retry(
    batch_id TEXT PRIMARY KEY,
    image_enabled INTEGER NOT NULL DEFAULT 0,
    video_enabled INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 5 CHECK(max_attempts BETWEEN 1 AND 50),
    interval_seconds INTEGER NOT NULL DEFAULT 30 CHECK(interval_seconds BETWEEN 5 AND 3600),
    video_abandon_after_seconds INTEGER NOT NULL DEFAULT 120 CHECK(video_abandon_after_seconds >= 60),
    updated_at TEXT NOT NULL
);
"""

DEFAULTS = {"image_enabled": 0, "video_enabled": 0, "max_attempts": 5, "interval_seconds": 30,
            "video_abandon_after_seconds": 120}
UNKNOWN_TIMEOUT_S = 120
VIDEO_RETRY_WAIT = 'PRODUCTION_VIDEO_RETRY_NOT_SENT'
_video_retry_request = ContextVar('production_video_retry_request', default=None)


async def migrate(db):
    await db.executescript(AUTO_RETRY_SCHEMA)
    columns = {r[1] for r in await (await db.execute('PRAGMA table_info(production_auto_retry)')).fetchall()}
    if 'video_abandon_after_seconds' not in columns:
        await db.execute('''ALTER TABLE production_auto_retry ADD COLUMN video_abandon_after_seconds
                            INTEGER NOT NULL DEFAULT 120 CHECK(video_abandon_after_seconds >= 60)''')
    if 'video_submitted_at' not in columns:
        await db.execute('ALTER TABLE production_auto_retry ADD COLUMN video_submitted_at TEXT')
        await db.execute('''UPDATE production_auto_retry SET video_submitted_at=(
            SELECT max(coalesce(a.submitted_at, a.dispatched_at)) FROM production_attempt a
            JOIN production_input_batch_item i ON i.job_id=a.job_id
            JOIN production_job j ON j.id=a.job_id
            WHERE i.input_batch_id=production_auto_retry.batch_id AND j.review_mode='PHASED'
              AND a.stage='GENERATING_CLIPS' AND a.auto_retry=1)''')
    await db.commit()


def effective(row):
    """Public config shape with defaults for a missing row."""
    if not row:
        return {"batch_id": None, **{k: bool(v) if isinstance(v, int) and k.endswith("_enabled") else v for k, v in DEFAULTS.items()}}
    return {
        "batch_id": row["batch_id"],
        "image_enabled": bool(row["image_enabled"]), "video_enabled": bool(row["video_enabled"]),
        "max_attempts": row["max_attempts"], "interval_seconds": row["interval_seconds"],
        "video_abandon_after_seconds": row["video_abandon_after_seconds"],
    }


async def get_config(batch_id):
    async with schema._db_lock:
        row = await _one(await schema.get_db(), "SELECT * FROM production_auto_retry WHERE batch_id=?", (batch_id,))
    return effective(row)


async def save_config(batch_id, *, image_enabled=None, video_enabled=None, max_attempts=None,
                      interval_seconds=None, video_abandon_after_seconds=None):
    """Upsert one row; only the passed fields change. Bounds match the table CHECKs."""
    async with schema._db_lock:
        db = await schema.get_db()
        row = await _one(db, "SELECT * FROM production_auto_retry WHERE batch_id=?", (batch_id,))
        values = dict(row) if row else {**DEFAULTS, "batch_id": batch_id}
        if image_enabled is not None:
            values["image_enabled"] = int(bool(image_enabled))
        if video_enabled is not None:
            values["video_enabled"] = int(bool(video_enabled))
        if max_attempts is not None:
            if not 1 <= int(max_attempts) <= 50:
                raise ValueError("Số lần retry tối đa phải từ 1 đến 50.")
            values["max_attempts"] = int(max_attempts)
        if interval_seconds is not None:
            if not 5 <= int(interval_seconds) <= 3600:
                raise ValueError("Thời gian giữa các lượt retry phải từ 5 đến 3600 giây.")
            values["interval_seconds"] = int(interval_seconds)
        if video_abandon_after_seconds is not None:
            if type(video_abandon_after_seconds) is not int or video_abandon_after_seconds < 60:
                raise ValueError('Bỏ lượt video sau ít nhất 60 giây (số nguyên).')
            values['video_abandon_after_seconds'] = video_abandon_after_seconds
        from agent.db.crud import _now
        values["updated_at"] = _now()
        await db.execute("""INSERT INTO production_auto_retry(batch_id,image_enabled,video_enabled,max_attempts,
            interval_seconds,video_abandon_after_seconds,updated_at)
            VALUES (:batch_id,:image_enabled,:video_enabled,:max_attempts,:interval_seconds,
                    :video_abandon_after_seconds,:updated_at)
            ON CONFLICT(batch_id) DO UPDATE SET image_enabled=:image_enabled,video_enabled=:video_enabled,
            max_attempts=:max_attempts,interval_seconds=:interval_seconds,
            video_abandon_after_seconds=:video_abandon_after_seconds,updated_at=:updated_at""", values)
        await db.commit()
        saved = await _one(db, "SELECT * FROM production_auto_retry WHERE batch_id=?", (batch_id,))
    return effective(saved)


# ── Pure eligibility helpers (versions carry `_attempt`/`_request` internals) ──

def _age_seconds(value):
    if not value:
        return None
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(str(value).replace("Z", "+00:00"))).total_seconds()
    except ValueError:
        return None


def auto_streak(versions):
    """Auto-retry attempts in the current streak. A READY version that was NOT
    created by Auto Retry resets it; a successful auto attempt concludes its own
    streak (still counted), so the label can show it succeeded."""
    count = 0
    for version in reversed(versions):
        attempt = version.get("_attempt") or {}
        replaced_image = (attempt.get("stage") == "GENERATING_IMAGE"
                          and attempt.get("superseded_by_attempt_id"))
        if version.get("status") == "READY" and not attempt.get("auto_retry") and not replaced_image:
            break
        if attempt.get("auto_retry"):
            count += 1
    return count


def unknown_age(version, *, phased=False):
    """PHASED video uses first dispatch; never age an unsent queue entry."""
    attempt = version.get("_attempt") or {}
    req = version.get("_request") or {}
    if phased:
        if not attempt.get('dispatched_at'):
            return None
        ages = [_age_seconds(value) for value in
                (attempt.get('operation_started_at'), attempt['dispatched_at'])]
        return max((age for age in ages if age is not None), default=None)
    ages = [age for age in (
        _age_seconds(attempt.get("dispatched_at")),
        _age_seconds(attempt.get("operation_started_at")),
        _age_seconds(req.get("verification_started_at"))) if age is not None]
    return max(ages) if ages else None


def _blocking_unresolved(versions, *, phased=False):
    """True while any version has an active request: PENDING/PROCESSING (queue or
    render) or an UNKNOWN result younger than UNKNOWN_TIMEOUT_S."""
    for version in versions:
        if (version.get("_attempt") or {}).get("superseded_by_attempt_id"):
            continue
        request = version.get('_request') or {}
        if phased and (version.get('status') == 'GENERATING'
                       or (version.get('status') == 'UNKNOWN' and request.get('request_id'))):
            return True
        if version.get("status") == "UNKNOWN":
            age = unknown_age(version, phased=phased)
            if age is None or age < UNKNOWN_TIMEOUT_S:
                return True
        elif version.get("status") == "GENERATING":
            return True
    return False


def _quota_rejected(version):
    """A named quota rejection is a known non-render: retrying the same account
    only burns attempts. The operator must switch the Flow target first."""
    request = version.get("_request") or {}
    message = request.get("error_message") or ""
    return "PRODUCTION_QUOTA_REJECTED" in message or "PUBLIC_ERROR_USER_QUOTA_REACHED" in message


def item_eligible(versions, max_attempts, *, block_reason=None, phased=False):
    """Retry terminal failures, abandoned operations, or eligible unknown sends.
    A retained older READY selection is a fallback, not a success — the newest
    attempt's failure is what Auto Retry answers."""
    if not versions or block_reason:
        return False
    latest = versions[-1]
    if phased and (latest.get('status') == 'READY'
                   or (latest.get('_request') or {}).get('status') == 'COMPLETED'
                   or (latest.get('_attempt') or {}).get('status') == 'COMPLETED'):
        return False
    if _quota_rejected(versions[-1]):
        return False
    if phased and any(_other_clip_work(v['_attempt'], v['_request']) for v in versions[:-1]
                      if v.get('_attempt') and v.get('_request')):
        return False
    if _blocking_unresolved(versions[-1:] if phased else versions, phased=phased):
        return False
    if auto_streak(versions) >= max_attempts:
        return False
    return latest.get("status") in (("FAILED", "UNKNOWN", "ABANDONED") if phased else ("FAILED", "UNKNOWN"))


def _other_clip_work(attempt, request):
    # A stale, non-current auto retry cannot claim; an independent manual
    # request or an earlier unresolved operation can still be live.
    if request.get('status') == 'PROCESSING':
        return True
    if attempt.get('abandoned_at'):
        return False
    if request.get('status') == 'PENDING':
        return bool(request.get('request_id') or
                    (not attempt.get('superseded_by_attempt_id') and not attempt.get('auto_retry')))
    return bool(request.get('request_id') and (request.get('error_message') or '').startswith(
        ('PRODUCTION_OUTCOME_UNKNOWN', 'PRODUCTION_POLL_WAIT')))


async def require_video_retry(db, batch_id, clip, versions, expected_request_id):
    """Authoritative gate under BEGIN IMMEDIATE, shared by independent workers."""
    from agent.db.production_phased import PhasedError
    from agent.db.production_phased_pause import is_paused
    if await is_paused(db, batch_id, 'video'):
        raise PhasedError('Đang tạm dừng tạo video cho lô này. Bấm Tiếp tục tạo video rồi thử lại.')
    cfg = await _one(db, 'SELECT * FROM production_auto_retry WHERE batch_id=?', (batch_id,))
    if (not cfg or not cfg['video_enabled'] or clip['current_request_id'] != expected_request_id
            or not item_eligible(versions, cfg['max_attempts'], phased=True)):
        raise PhasedError('Auto Retry chưa đủ điều kiện hoặc lượt hiện tại đã đổi.')


def video_interval_elapsed(last, interval_seconds):
    age = _age_seconds(last)
    return not last or (age is not None and age >= interval_seconds)


async def _video_config(db, job_id):
    return await _one(db, '''SELECT r.* FROM production_auto_retry r
        JOIN production_input_batch_item i ON i.input_batch_id=r.batch_id WHERE i.job_id=?''', (job_id,))


async def video_dispatch_allowed(db, attempt, *, active_request_ids=()):
    """Recheck queued PHASED auto retries inside the worker's claim transaction."""
    from agent.db import production, production_phased_video as videos
    if not attempt.get('auto_retry') or attempt['stage'] != 'GENERATING_CLIPS':
        return True
    job = await production._get_job(db, attempt['job_id'])
    if not job:
        return False
    if job['review_mode'] != 'PHASED':
        return True
    cfg = await _video_config(db, job['id'])
    if not cfg or not cfg['video_enabled']:
        return False
    from agent.db.production_phased_pause import is_paused
    if await is_paused(db, cfg['batch_id'], 'video'):
        return False
    # Older releases could queue a replacement while an earlier poll was live.
    for old in await _rows(db, '''SELECT a.id, a.request_id AS rid, a.abandoned_at, a.auto_retry,
        a.retry_sent_at, a.submitted_at, a.operation_started_at,
        a.superseded_by_attempt_id, r.status, r.request_id, r.error_message
        FROM production_attempt a JOIN request r ON r.id=a.request_id
        WHERE a.clip_id=? AND a.id<>?''', (attempt['clip_id'], attempt['id'])):
        if (old['rid'] in active_request_ids or _other_clip_work(old, old)
                or (old['id'] == attempt.get('retry_of_attempt_id') and old['status'] == 'COMPLETED')):
            return False
        if old['auto_retry']:
            last = old['retry_sent_at'] or old['submitted_at'] or old['operation_started_at']
            if not video_interval_elapsed(last, cfg['interval_seconds']):
                return False
    clip = next((c for c in job['clips'] if c['id'] == attempt['clip_id']), None)
    return bool(clip and clip['current_request_id'] == attempt['request_id']
                 and auto_streak(await videos._versions(db, job, clip)) <= cfg['max_attempts'])


@contextmanager
def video_retry_dispatch(attempt):
    rid = attempt['request_id'] if (attempt and attempt['auto_retry']
                                    and attempt['stage'] == 'GENERATING_CLIPS') else None
    token = _video_retry_request.set(rid)
    try:
        yield
    finally:
        _video_retry_request.reset(token)


@asynccontextmanager
async def video_retry_send_gate(*, check):
    """Pace actual new renders at the extension handoff, never the result wait."""
    rid = _video_retry_request.get()
    if not check or rid is None:
        yield True
        return
    from agent.db import production_retarget
    from agent.db.production_workflow import transaction, _retired_generation
    from agent.services.production_lifecycle import fenced
    async with transaction() as db:
        attempt = await _one(db, 'SELECT * FROM production_attempt WHERE request_id=?', (rid,))
        req = await _one(db, 'SELECT status,request_id FROM request WHERE id=?', (rid,))
        if (not attempt or not req or req['status'] != 'PROCESSING' or req['request_id']
                or await fenced(db, 'REQUEST', rid) or await _retired_generation(db, attempt)
                or await production_retarget.blocked(db, attempt['job_id'])
                or not await video_dispatch_allowed(db, attempt)):
            yield False
            return
        yield True
        await db.execute('UPDATE production_attempt SET retry_sent_at=? WHERE id=?',
                         (datetime.now(timezone.utc).isoformat(), attempt['id']))


# ── Scan service (called from the existing worker loop) ──

_scan_lock = asyncio.Lock()
_last_scan = 0.0
_last_submit = {}


def reset_pacing():
    """Test hook: forget pacing so a forced scan may submit immediately."""
    global _last_scan
    _last_scan = 0.0
    _last_submit.clear()


async def scan(force=False):
    """Reconcile every eligible Flow UNKNOWN, then queue every eligible replacement."""
    global _last_scan
    if not force and time.monotonic() - _last_scan < POLL_INTERVAL:
        return
    _last_scan = time.monotonic()
    async with _scan_lock:
        async with schema._db_lock:
            db = await schema.get_db()
            configs = await _rows(db, "SELECT * FROM production_auto_retry WHERE image_enabled=1 OR video_enabled=1")
            if not configs:
                return
            from agent.db import production
            plan = []
            for cfg in configs:
                batch = await _one(db, "SELECT * FROM production_input_batch WHERE id=? AND materialized_at IS NOT NULL", (cfg["batch_id"],))
                if not batch or batch.get("review_mode") not in ("PHASED", "HYBRID"):
                    continue
                jobs = []
                for item in await _rows(db, "SELECT * FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position", (cfg["batch_id"],)):
                    job = await production._get_job(db, item["job_id"]) if item.get("job_id") else None
                    if job and not job.get("archived_at"):
                        jobs.append(job)
                pause = await _one(db, "SELECT * FROM production_phased_pause WHERE batch_id=?", (cfg["batch_id"],))
                plan.append((cfg, jobs, pause))
        from agent.db.production_video_abandon import reconcile_unknown
        for cfg, jobs, pause in plan:
            if cfg['video_enabled'] and not (pause and pause['video_paused']):
                for job in jobs:
                    if _phased_flow_clips(job):
                        await reconcile_unknown(job['id'])
        for cfg, jobs, pause in plan:
            if cfg['video_enabled'] and not (pause and pause['video_paused']):
                await _queue_flow_retries(cfg, jobs)
            batch_id = cfg["batch_id"]
            if not force and time.monotonic() - _last_submit.get(batch_id, 0.0) < max(1, cfg["interval_seconds"]):
                continue
            if await _submit_one(cfg, jobs, pause):
                _last_submit[batch_id] = time.monotonic()


def _phased_flow_clips(job):
    return (job['review_mode'] == 'PHASED' and job['execution_target'] == 'CLIPS'
            and job['video_engine'] == 'FLOW')


async def _queue_flow_retries(cfg, jobs):
    from agent.db import production, production_phased as images, production_phased_video as videos
    queued = 0
    for snapshot in jobs:
        if not _phased_flow_clips(snapshot):
            continue
        job = await production.get_job(snapshot['id'])
        if not job:
            continue
        for clip in job['clips']:
            async with schema._db_lock:
                versions = await videos._versions(await schema.get_db(), job, clip)
            if not item_eligible(versions, cfg['max_attempts'], phased=True):
                continue
            prompt = next((v['_request'].get('edit_prompt') for v in reversed(versions)
                           if (v.get('_request') or {}).get('edit_prompt')), None)
            try:
                await videos.change(cfg['batch_id'], job['id'], clip['id'], None, regenerate=True,
                                    expected_request_id=clip['current_request_id'], prompt=prompt, auto=True)
            except (images.PhasedError, production.ProductionValidationError):
                continue  # The authoritative transaction refused this clip.
            queued += 1
    return queued


async def _submit_one(cfg, jobs, pause=None) -> bool:
    """Keep the existing single-retry cadence for images and Google Vids."""
    from agent.db import production, production_phased as images, production_vids, production_phased_video as videos
    from agent.db.production_management import cleanup_pending
    batch_id = cfg["batch_id"]
    max_attempts = cfg["max_attempts"]
    # Pause skips retry creation; deadlines and UNKNOWN policy remain unchanged.
    video_paused = bool(pause and pause["video_paused"])
    image_paused = bool(pause and pause["image_paused"])
    # Video first: change() re-checks the live Flow session and every safety gate.
    if cfg["video_enabled"] and not video_paused:
        for job in jobs:
            # Hybrid lane (Task 03A): retry only vids clips whose latest version
            # FAILED as a confirmed LAB outcome. An unresolved task (PENDING/
            # SUBMITTED) or an UNKNOWN outcome is NEVER auto-retried — the task
            # id may still be running or its fate unknown; poll/resolution only.
            if job["review_mode"] == "HYBRID":
                if job.get("video_engine") != "GOOGLE_VIDS":
                    # Muse clips are retried by the Muse lane's account-aware
                    # scheduler, never by the Google Vids auto-retry path.
                    continue
                for clip in job["clips"]:
                    async with schema._db_lock:
                        versions = await videos._versions(await schema.get_db(), job, clip)
                    if any((v.get("_vids") or {}).get("status") in ("PENDING", "SUBMITTED", "UNKNOWN")
                           for v in versions):
                        continue
                    if not versions or auto_streak(versions) >= max_attempts:
                        continue
                    if versions[-1].get("status") != "FAILED":
                        continue
                    # A terminal result the LAB could not correlate may still be a
                    # real (unclaimed) video; only a confirmed failure may retry.
                    if production_vids.result_unconfirmed(versions[-1].get("_vids")):
                        continue
                    prompt = versions[-1].get("prompt") or None
                    try:
                        from agent.db.production_vids_pipeline import generate_clip
                        await generate_clip(cfg["batch_id"], job["id"], clip["id"], prompt=prompt, auto=True)
                        return True
                    except Exception:
                        continue  # gate refused: try other items
                continue
    if cfg["image_enabled"] and not image_paused:
        from agent.services.flow_client import get_flow_client
        if not get_flow_client().connected:
            return False  # no extension/session: pause new image retries
        for job in jobs:
            if job["review_mode"] not in ("PHASED", "HYBRID") or job["execution_target"] != "IMAGE":
                continue
            async with schema._db_lock:
                db = await schema.get_db()
                # Same lazy persistence the manual regenerate path applies: free
                # the active-attempt slot from stale open attempts first.
                await images.close_terminal_image_attempts(db, job)
                await db.commit()
                job = await production._get_job(db, job["id"])
                versions = await images._image_versions(db, job)
                block = images._regenerate_block(job, versions, await cleanup_pending(db, job["id"]))
            if not item_eligible(versions, max_attempts, block_reason=block):
                continue
            try:
                await images.regenerate_image(batch_id, job["id"], versions[-1]["asset_id"], None, auto=True)
                return True
            except images.PhasedError:
                continue
    return False
