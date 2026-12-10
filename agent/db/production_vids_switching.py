"""Issue #8 step 3: durable Google Vids account switching on quota exhaustion.

The only automatic switch evidence FlowKit accepts is a task the LAB closed
with `VIDS_GENERATION_LIMIT` AND `submission_state=NOT_SUBMITTED` — the account
hit its cap before anything was sent. A SUBMITTED, UNKNOWN or unconfirmed
result is never resubmitted, never rebound and never switched; it keeps its
original account and history.

A switch step is durable (`production_vids_switch`, one row per source attempt)
and links at most one replacement attempt (`production_attempt
.switch_source_attempt_id`, UNIQUE). Replacements reuse the manual regenerate
path, so the frozen image, prompt and video config are preserved and the LAB
still owns capacity and dispatch. Work already running on the old account is
left alone; a queued task is only replaced after the LAB confirmed its own
cancellation (a worker that already claimed it answers 409 and blocks the
replacement). A new scope is started only after the old turn has ended.
"""
import asyncio
import json
from uuid import uuid4

from agent.db import schema
from agent.db.production import _one, _rows
from agent.db.production_vids import VidsTaskError, quota_not_submitted

SWITCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS production_vids_switch (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    clip_id TEXT,
    source_attempt_id TEXT NOT NULL UNIQUE,
    source_profile_id TEXT,
    source_identity_email TEXT,
    source_identity_name TEXT,
    target_profile_id TEXT,
    target_identity_email TEXT,
    target_identity_name TEXT,
    replacement_attempt_id TEXT UNIQUE,
    origin TEXT NOT NULL CHECK(origin IN ('QUOTA_FAILED','QUEUE_CANCELLED')),
    status TEXT NOT NULL
        CHECK(status IN ('PENDING','WAITING_TURN','WAITING_ACCOUNT','UNKNOWN','REPLACED','STOPPED')),
    message TEXT,
    evidence TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS production_vids_switch_batch ON production_vids_switch(batch_id);
"""

ACTIVE_STATUSES = ('PENDING', 'WAITING_TURN', 'WAITING_ACCOUNT')
STAMP = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"

_scan_lock = asyncio.Lock()


async def migrate(db):
    """Additive: the decision ledger, the replacement link column and its
    UNIQUE index. Existing attempts keep NULL and stay unlinked."""
    await db.executescript(SWITCH_SCHEMA)
    columns = {row[1] for row in await (await db.execute('PRAGMA table_info(production_attempt)')).fetchall()}
    if 'switch_source_attempt_id' not in columns:
        await db.execute('ALTER TABLE production_attempt ADD COLUMN switch_source_attempt_id TEXT')
    await db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS production_attempt_switch_source
        ON production_attempt(switch_source_attempt_id)
        WHERE switch_source_attempt_id IS NOT NULL""")
    await db.commit()


# ── Pure identity/target selection ─────────────────────────────────────────

def _email(profile):
    return str(((profile or {}).get('identity') or {}).get('email') or '').strip().lower()


def _verified(profile):
    identity = (profile or {}).get('identity') or {}
    return str(identity.get('status') or '').lower() == 'verified' and '@' in _email(profile)


def _usable(profile):
    return profile.get('enabled') is not False and profile.get('status') != 'disabled'


def label(profile_id, identity_email=None, name=None):
    parts = [str(value) for value in (name, identity_email) if value]
    return f"{' · '.join(parts)} ({profile_id})" if parts else str(profile_id)


def choose_target(profiles, backup_ids, *, source_profile_id, source_email,
                  used_profile_ids=(), used_emails=()):
    """First ordered backup that is live-usable right now.

    Dedupe is by Google identity, never by profile id alone; a capped profile is
    skipped (never rotated back into), and a busy profile only makes the switch
    wait — it is not "exhausted". Returns (target, skipped, busy_profile)."""
    index = {profile.get('id'): profile for profile in profiles
             if isinstance(profile, dict) and profile.get('id')}
    used_ids = set(used_profile_ids) | {source_profile_id}
    used_mail = {value for value in used_emails if value}
    if source_email:
        used_mail.add(str(source_email).strip().lower())
    skipped, busy = {}, None
    for backup_id in backup_ids:
        if backup_id in used_ids:
            skipped[backup_id] = 'already_tried'
            continue
        profile = index.get(backup_id)
        if not profile:
            skipped[backup_id] = 'missing'
            continue
        if not _usable(profile):
            skipped[backup_id] = 'disabled'
            continue
        if not _verified(profile):
            skipped[backup_id] = 'unverified'
            continue
        email = _email(profile)
        if email in used_mail:
            skipped[backup_id] = 'duplicate_identity'
            continue
        if str((profile.get('quota') or {}).get('status') or '').lower() == 'capped':
            skipped[backup_id] = 'capped'
            continue
        if profile.get('status') == 'busy':
            skipped[backup_id] = 'busy'
            busy = profile if busy is None else busy
            continue
        return profile, skipped, busy
    return None, skipped, busy


def summary_rows(rows):
    """Short, aggregate status for the compact accounts panel. Waiting states
    win over a finished switch, then an unknown submit, then a stop."""
    rows = list(rows)
    if not rows:
        return {'state': 'NONE', 'message': None, 'counts': {}, 'active': 0,
                'switched': 0, 'stopped': 0, 'unknown': 0,
                'source_profile_id': None, 'target_profile_id': None,
                'source_identity_email': None, 'source_identity_name': None,
                'target_identity_email': None, 'target_identity_name': None,
                'updated_at': None}
    counts = {status: sum(1 for row in rows if row['status'] == status)
              for status in ('PENDING', 'WAITING_TURN', 'WAITING_ACCOUNT', 'UNKNOWN',
                             'REPLACED', 'STOPPED')}
    active = sum(counts[status] for status in ACTIVE_STATUSES)
    latest = rows[-1]
    if active:
        state = 'WAITING'
        waiting = [row for row in rows if row['status'] in ACTIVE_STATUSES]
        latest = waiting[-1]
        message = latest['message'] or 'Đang chờ để chuyển tài khoản Google Vids.'
    elif counts['UNKNOWN']:
        state = 'UNKNOWN'
        latest = [row for row in rows if row['status'] == 'UNKNOWN'][-1]
        message = latest['message'] or 'Đã gửi lại nhưng chưa xác định kết quả; không tự gửi lại.'
    elif counts['STOPPED']:
        state = 'STOPPED'
        latest = [row for row in rows if row['status'] == 'STOPPED'][-1]
        message = latest['message'] or 'Không còn tài khoản dự phòng khả dụng; đã dừng chuyển tự động.'
    else:
        state = 'SWITCHED'
        switched = [row for row in rows if row['status'] == 'REPLACED']
        latest = switched[-1]
        message = latest['message'] or f"Đã chuyển {len(switched)} clip sang tài khoản dự phòng."
    return {'state': state, 'message': message, 'counts': counts,
            'active': active, 'switched': counts['REPLACED'],
            'stopped': counts['STOPPED'], 'unknown': counts['UNKNOWN'],
            'source_profile_id': latest['source_profile_id'],
            'target_profile_id': latest['target_profile_id'],
            'source_identity_email': latest['source_identity_email'],
            'source_identity_name': latest['source_identity_name'],
            'target_identity_email': latest['target_identity_email'],
            'target_identity_name': latest['target_identity_name'],
            'updated_at': latest['updated_at']}


async def summary(db, batch_id):
    rows = await _rows(db, 'SELECT * FROM production_vids_switch WHERE batch_id=? ORDER BY created_at,rowid',
                       (batch_id,))
    return summary_rows(rows)


# ── Durable decision writes ────────────────────────────────────────────────

async def _insert_decision(db, *, batch_id, task, origin, evidence):
    await db.execute("""INSERT INTO production_vids_switch
        (id,batch_id,job_id,clip_id,source_attempt_id,source_profile_id,
         source_identity_email,source_identity_name,origin,status,evidence)
        VALUES (?,?,?,?,?,?,?,?,?,'PENDING',?)
        ON CONFLICT(source_attempt_id) DO NOTHING""",
        (str(uuid4()), batch_id, task['job_id'], task['clip_id'], task['attempt_id'],
         task['profile_id'], task.get('requested_identity_email'),
         task.get('requested_identity_name'), origin,
         json.dumps(evidence, ensure_ascii=False)))


_SWITCH_FIELDS = ('source_identity_email', 'source_identity_name', 'target_profile_id',
                  'target_identity_email', 'target_identity_name', 'replacement_attempt_id')


async def _set(db, decision_id, status, message=None, **fields):
    assignments = ['status=?', 'message=?', f'updated_at={STAMP}']
    values = [status, message]
    for name in _SWITCH_FIELDS:
        if name in fields:
            assignments.append(f'{name}=?')
            values.append(fields[name])
    values.append(decision_id)
    await db.execute(f"UPDATE production_vids_switch SET {','.join(assignments)} WHERE id=?", values)


async def _set_status(decision, status, message, **fields):
    async with schema._db_lock:
        db = await schema.get_db()
        await _set(db, decision['id'], status, message, **fields)
        await db.commit()


async def _stop(decision, message):
    await _set_status(decision, 'STOPPED', message)


async def _wait(decision, message, **fields):
    await _set_status(decision, 'WAITING_TURN', message, **fields)


async def _task_rows(db, batch_id):
    return await _rows(db, """SELECT t.* FROM production_vids_task t
        JOIN production_input_batch_item i ON i.job_id=t.job_id
        WHERE i.input_batch_id=? ORDER BY t.created_at,t.rowid""", (batch_id,))


async def _decisions(db, batch_id):
    return await _rows(db, 'SELECT * FROM production_vids_switch WHERE batch_id=? ORDER BY created_at,rowid',
                       (batch_id,))


async def _latest_attempt_ids(rows):
    latest = {}
    for row in rows:
        latest[row['clip_id'] or ''] = row['attempt_id']
    return latest


# ── Scan: detect evidence, cancel confirmed-queued work, replace, dispatch ──

async def scan(batch_id):
    """One durable step of the switch service. Safe to call from every poll:
    repeated/concurrent calls create no second decision and no second attempt."""
    from agent.db import production_vids_pipeline as pipeline
    if batch_id in pipeline._ACTIVE_BATCHES:
        return None
    async with _scan_lock:
        return await _scan_locked(batch_id)


async def _scan_locked(batch_id):
    from agent.db import production_vids_pipeline as pipeline
    from agent.services import vids_adapter

    async with schema._db_lock:
        db = await schema.get_db()
        batch = await _one(db, 'SELECT * FROM production_input_batch WHERE id=?', (batch_id,))
        if not batch or batch['review_mode'] != 'HYBRID' or not batch['materialized_at']:
            return None
        setting = await _one(db, 'SELECT auto_switch_on_quota FROM production_vids_batch_setting WHERE batch_id=?',
                             (batch_id,))
        if not setting or not setting['auto_switch_on_quota']:
            return None
        backups = [row['profile_id'] for row in await _rows(
            db, 'SELECT profile_id FROM production_vids_batch_account WHERE batch_id=? ORDER BY position',
            (batch_id,))]
        rows = await _task_rows(db, batch_id)

    # An empty backup list is a legitimate post-promote state (the switch stays
    # ON but has nothing left to try), so a new quota failure still opens its
    # durable decision and stops finitely instead of being ignored. Queued work
    # is never cancelled in that state: there is nowhere to move it.
    await _record_candidates(batch_id, rows, backups)
    async with schema._db_lock:
        db = await schema.get_db()
        decisions = [row for row in await _decisions(db, batch_id)
                     if row['status'] in ACTIVE_STATUSES]
    if not decisions:
        return None

    client = vids_adapter.lab_client()
    profiles = await _profiles(client)
    scope = await _scope(client)
    for decision in decisions:
        await _advance(batch_id, decision, backups, profiles, scope, client)
    await _start_replacements(batch_id, client)


async def _profiles(client):
    from agent.services.vids_client import VidsLabError
    try:
        value = await client.profiles()
        return value if isinstance(value, list) else None
    except VidsLabError:
        return None


async def _scope(client):
    from agent.services.vids_client import VidsLabError
    try:
        return await client.scheduler_scope()
    except VidsLabError:
        return None


async def _record_candidates(batch_id, rows, backups):
    """Open one decision per eligible source attempt. Evidence is read from the
    stored task row only — never inferred from a profile or from logs. Queued
    work is only considered for replacement when a backup still exists."""
    async with schema._db_lock:
        db = await schema.get_db()
        existing = {row['source_attempt_id'] for row in await _decisions(db, batch_id)}
        latest = await _latest_attempt_ids(rows)
        active_clips = {row['clip_id'] for row in rows
                        if row['status'] in ('PENDING', 'SUBMITTED', 'UNKNOWN')}
        exhausted = {row['profile_id'] for row in rows if quota_not_submitted(row)}
    for row in rows:
        if row['attempt_id'] in existing or latest.get(row['clip_id'] or '') != row['attempt_id']:
            continue
        if quota_not_submitted(row):
            if row['clip_id'] in active_clips:
                continue
            async with schema._db_lock:
                db = await schema.get_db()
                await _insert_decision(db, batch_id=batch_id, task=row, origin='QUOTA_FAILED',
                                       evidence={'action': 'REPLACE_FAILED',
                                                 'error_code': row['error_code'],
                                                 'submission_state': row['submission_state'],
                                                 'lab_status': row['lab_status'],
                                                 'lab_task_id': row['lab_task_id'],
                                                 'profile_id': row['profile_id']})
                await db.commit()
            existing.add(row['attempt_id'])
        elif (backups and row['status'] == 'SUBMITTED'
              and (row['lab_status'] or '') in ('queued', 'retry_wait')
              and row['profile_id'] in exhausted):
            async with schema._db_lock:
                db = await schema.get_db()
                await _insert_decision(db, batch_id=batch_id, task=row, origin='QUEUE_CANCELLED',
                                       evidence={'action': 'CANCEL_QUEUED',
                                                 'lab_task_id': row['lab_task_id'],
                                                 'lab_status': row['lab_status'],
                                                 'profile_id': row['profile_id']})
                await db.commit()
            existing.add(row['attempt_id'])


def _norm(value):
    return str(value or '').strip().lower()


async def _config_snapshot(db, batch_id):
    """Stored account configuration as one comparable value: primary, toggle
    and the ordered backup rows (with their identity snapshots)."""
    batch = await _one(db, 'SELECT vids_profile_id FROM production_input_batch WHERE id=?', (batch_id,))
    if not batch:
        return None
    setting = await _one(db, 'SELECT auto_switch_on_quota FROM production_vids_batch_setting WHERE batch_id=?',
                         (batch_id,))
    backups = await _rows(db, """SELECT profile_id, identity_email, identity_name, identity_status
        FROM production_vids_batch_account WHERE batch_id=? ORDER BY position""", (batch_id,))
    return {'primary': batch['vids_profile_id'],
            'auto': bool(setting and setting['auto_switch_on_quota']),
            'backups': [dict(row) for row in backups]}


async def _promote_target(db, batch_id, *, source_profile_id, target_id, target_email, expected=None):
    """Make the successful switch target the batch primary and take it out of
    the backup list, together with every profile sharing that Google identity.
    Remaining backups keep their relative order and the old capped account is
    never re-added.

    Nothing is written when a newer operator choice is already stored: the
    primary must still be the source, the toggle must still be ON, `expected`
    (the configuration the switch started from) must still match, and the
    target must still be a configured backup. Runs inside the caller's
    transaction so the ledger link and the configuration change commit together.
    """
    current = await _config_snapshot(db, batch_id)
    if not current or not current['auto'] or current['primary'] != source_profile_id:
        return False
    if expected is not None and current != expected:
        return False
    if target_id not in [row['profile_id'] for row in current['backups']]:
        return False
    identity = _norm(target_email)
    remaining = [row for row in current['backups']
                 if row['profile_id'] != target_id
                 and not (identity and _norm(row['identity_email']) == identity)]
    await db.execute('DELETE FROM production_vids_batch_account WHERE batch_id=?', (batch_id,))
    for position, row in enumerate(remaining, 1):
        await db.execute("""INSERT INTO production_vids_batch_account
            (batch_id,profile_id,position,identity_email,identity_name,identity_status)
            VALUES (?,?,?,?,?,?)""",
            (batch_id, row['profile_id'], position, row['identity_email'],
             row['identity_name'], row['identity_status']))
    await db.execute(f"""UPDATE production_input_batch SET vids_profile_id=?,updated_at={STAMP}
        WHERE id=? AND vids_profile_id=?""", (target_id, batch_id, source_profile_id))
    return True


async def _advance(batch_id, decision, backups, profiles, scope, client):
    from agent.db import production_vids, production_vids_pipeline as pipeline
    from agent.db.production_workflow import transaction
    from agent.services.vids_client import VidsLabError, VidsLabRejected

    async with schema._db_lock:
        db = await schema.get_db()
        task = await _one(db, 'SELECT * FROM production_vids_task WHERE attempt_id=?',
                          (decision['source_attempt_id'],))
    if not task:
        await _stop(decision, 'Không tìm thấy task gốc của lần chuyển tài khoản.')
        return

    # Restart recovery: a replacement attempt may exist even though the scan
    # that created it died before recording the link.
    if not decision['replacement_attempt_id']:
        async with schema._db_lock:
            db = await schema.get_db()
            linked = await _one(db, 'SELECT id FROM production_attempt WHERE switch_source_attempt_id=?',
                                (task['attempt_id'],))
        if linked:
            await _set_status(decision, decision['status'], decision['message'],
                              replacement_attempt_id=linked['id'])
            decision = {**decision, 'replacement_attempt_id': linked['id']}

    # A replacement already exists: its own outcome owns the next step, and it
    # is never resubmitted, relinked or moved to another account.
    if decision['replacement_attempt_id']:
        replacement = await production_vids.get_by_attempt(decision['replacement_attempt_id'])
        target = label(decision['target_profile_id'], decision['target_identity_email'],
                       decision['target_identity_name'])
        if not replacement:
            await _stop(decision, 'Bản thay thế đã tạo nhưng chưa có task LAB; không tự gửi lại.')
            return
        if decision['target_profile_id']:
            # A restart between creating the replacement and promoting it must
            # finish the same promotion, but only while the stored primary is
            # still the source and the target is still a configured backup.
            async with transaction() as db:
                await _promote_target(db, batch_id, source_profile_id=task['profile_id'],
                                      target_id=decision['target_profile_id'],
                                      target_email=decision['target_identity_email'])
        if replacement['status'] == 'UNKNOWN':
            await _set_status(decision, 'UNKNOWN',
                              f'Đã gửi lại trên {target} nhưng chưa xác định kết quả; không tự gửi lại.')
        elif replacement['status'] == 'COMPLETED':
            await _set_status(decision, 'REPLACED', f'Đã chuyển sang {target}; clip đã hoàn tất.')
        elif replacement['status'] == 'FAILED':
            await _set_status(decision, 'REPLACED',
                              f'Đã chuyển sang {target} nhưng bản thay thế lỗi; không tự chuyển tiếp.')
        else:
            await _wait(decision, f'Đã gửi lại trên {target}; chờ task LAB hoàn tất.')
        return

    # Queued work may only be replaced after the LAB itself confirmed that no
    # worker started it (its own cancel refuses a claimed task with 409).
    if task['status'] == 'SUBMITTED' and (task['lab_status'] or '') in ('queued', 'retry_wait'):
        if not task['lab_task_id']:
            await _stop(decision, 'Task đang chờ nhưng thiếu mã task trên LAB.')
            return
        try:
            await client.cancel_task(task['lab_task_id'])
        except VidsLabRejected as exc:
            if exc.status == 404:
                await _stop(decision, 'Task đã xếp hàng nhưng không còn trên LAB; '
                                      'chưa đủ bằng chứng an toàn để gửi lại.')
                return
            reason = ('Task đã được worker nhận trước khi hủy; chờ kết quả trên tài khoản cũ.'
                      if exc.status == 409 else f'LAB từ chối hủy task đang chờ: {exc}')
            await _wait(decision, reason)
            return
        except VidsLabError as exc:
            await _wait(decision, f'LAB chưa xác nhận hủy task đang chờ: {exc}')
            return
        async with schema._db_lock:
            db = await schema.get_db()
            await production_vids.record_submission_state(db, task['id'], 'NOT_SUBMITTED')
            await production_vids.mark(
                db, task['id'], 'FAILED', lab_status='cancelled',
                error_code='VIDS_SWITCH_CANCELLED',
                error_message='Đã hủy an toàn trên LAB để chuyển tài khoản (chưa gửi generation).')
            fresh = await _one(db, 'SELECT * FROM production_vids_task WHERE id=?', (task['id'],))
            await pipeline.reconcile_terminal_task(db, fresh)
            await db.commit()
        task = {**task, 'status': 'FAILED', 'lab_status': 'cancelled',
                'error_code': 'VIDS_SWITCH_CANCELLED', 'submission_state': 'NOT_SUBMITTED'}

    if task['status'] == 'COMPLETED':
        await _stop(decision, 'Clip đã hoàn tất trên tài khoản cũ; không cần chuyển.')
        return
    if task['status'] in ('PENDING', 'SUBMITTED', 'UNKNOWN'):
        await _wait(decision, 'Task cũ chưa kết thúc; không gửi lại và không chuyển tài khoản.')
        return
    quota_proof = quota_not_submitted(task)
    if decision['origin'] == 'QUOTA_FAILED' and not quota_proof:
        await _stop(decision, 'Task cũ không còn đủ bằng chứng hết quota + chưa gửi; không tự tạo lại.')
        return
    if decision['origin'] == 'QUEUE_CANCELLED' and (task['lab_status'] or '') != 'cancelled' \
            and not quota_proof:
        # The worker claimed it before the cancel; only its own quota +
        # NOT_SUBMITTED outcome can still authorize a switch, never a sent job.
        await _stop(decision, 'Task đã xếp hàng nhưng LAB chưa xác nhận hủy; không tạo task thay thế.')
        return

    if profiles is None:
        await _wait(decision, 'LAB không kết nối được; chưa thể chọn tài khoản thay thế.')
        return

    # Fill the source identity from the live LAB read only while the record has
    # no snapshot; from then on it is history, never re-derived.
    if not decision['source_identity_email']:
        source = next((p for p in profiles if p.get('id') == task['profile_id']), None)
        if _email(source):
            name = str((source or {}).get('name') or '').strip() or None
            await _set_status(decision, decision['status'], decision['message'],
                              source_identity_email=_email(source), source_identity_name=name)
            decision = {**decision, 'source_identity_email': _email(source),
                        'source_identity_name': name}

    # Only a switch that really created a replacement used its target account;
    # a tentative target of a waiting decision never blocks that account.
    async with schema._db_lock:
        db = await schema.get_db()
        history = await _rows(db, """SELECT * FROM production_vids_switch
            WHERE clip_id IS ? AND batch_id=? AND replacement_attempt_id IS NOT NULL""",
                              (task['clip_id'], batch_id))
    used_ids = set()
    used_mail = set()
    for row in history:
        used_ids |= {row['source_profile_id'], row['target_profile_id']}
        used_mail |= {row['source_identity_email'], row['target_identity_email']}
    target, skipped, busy = choose_target(
        profiles, backups, source_profile_id=task['profile_id'],
        source_email=decision['source_identity_email'] or task.get('requested_identity_email'),
        used_profile_ids=used_ids, used_emails=used_mail)
    if not target:
        if busy:
            await _set_status(decision, 'WAITING_ACCOUNT',
                              f"Tài khoản dự phòng {label(busy.get('id'), _email(busy), busy.get('name'))} "
                              'đang bận; chờ lượt hiện tại.')
        else:
            await _stop(decision, 'Không còn tài khoản dự phòng khả dụng '
                                  '(đã chạm giới hạn/đã tắt/chưa xác minh).')
        return

    target_id = target['id']
    target_email = _email(target) or None
    target_name = str(target.get('name') or '').strip() or None
    target_label = label(target_id, target_email, target_name)
    if scope and scope.get('scheduler_running'):
        owner = str(scope.get('owner') or '')
        ours = owner.startswith(f'flowkit:{batch_id}:')
        active = _active_generations(scope)
        remaining = int(scope.get('scope_remaining') or 0)
        if ours and active == 0 and remaining == 0:
            try:
                await client.stop_scheduler_scope(owner)
            except VidsLabError as exc:
                await _wait(decision, f'Chờ lượt cũ kết thúc: {exc}')
                return
        else:
            message = (f'Đang chờ lượt cũ kết thúc để chuyển sang {target_label}.'
                       if ours else 'LAB đang chạy một lượt khác; chờ lượt đó kết thúc.')
            await _wait(decision, message, target_profile_id=target_id,
                        target_identity_email=target_email, target_identity_name=target_name)
            return
    elif scope is None:
        await _wait(decision, 'Không đọc được trạng thái scheduler LAB; chưa thể chuyển tài khoản.')
        return

    # The configuration the switch was authorized from. Promotion only happens
    # while this is still what the operator has stored.
    async with schema._db_lock:
        db = await schema.get_db()
        expected = await _config_snapshot(db, batch_id)
    await _wait(decision, f'Đang tạo bản thay thế trên {target_label}.',
                target_profile_id=target_id, target_identity_email=target_email,
                target_identity_name=target_name)
    try:
        await pipeline.generate_clip(
            batch_id, task['job_id'], task['clip_id'], prompt=task['prompt'],
            profile_override=target_id, switch_source_attempt_id=task['attempt_id'])
    except VidsTaskError as exc:
        # The durable decision keeps the reason; a transient LAB/turn state
        # waits, any other refusal stops instead of resubmitting blindly.
        if exc.code in ('VIDS_TASK_UNRESOLVED', 'VIDS_LAB_OFFLINE', 'VIDS_SCHEDULER_BUSY',
                        'VIDS_BATCH_BUSY'):
            await _wait(decision, f'Chưa tạo được bản thay thế: {exc}')
        else:
            await _stop(decision, f'Chưa tạo được bản thay thế: {exc}')
        return

    async with schema._db_lock:
        db = await schema.get_db()
        attempt = await _one(db, 'SELECT * FROM production_attempt WHERE switch_source_attempt_id=?',
                             (task['attempt_id'],))
    replacement = await production_vids.get_by_attempt(attempt['id']) if attempt else None
    if not attempt or not replacement:
        await _stop(decision, 'Không xác định được attempt thay thế; không gửi lại.')
        return
    if replacement['status'] == 'UNKNOWN':
        status, message = 'UNKNOWN', (
            f'Đã gửi lại trên {target_label} nhưng chưa xác định kết quả; không tự gửi lại.')
    elif replacement['status'] == 'FAILED':
        status, message = 'REPLACED', (
            f'Đã chuyển sang {target_label} nhưng bản thay thế lỗi; không tự chuyển tiếp.')
    else:
        status, message = 'REPLACED', f'Đã chuyển sang {target_label}.'
    async with transaction() as db:
        # Promoting the target, pruning it (and every profile with the same
        # Google identity) from the backups and linking the replacement commit
        # as one step; a newer operator save is never overwritten.
        await _promote_target(db, batch_id, source_profile_id=task['profile_id'],
                              target_id=target_id, target_email=target_email,
                              expected=expected)
        await _set(db, decision['id'], status, message,
                   target_profile_id=target_id, target_identity_email=target_email,
                   target_identity_name=target_name,
                   replacement_attempt_id=attempt['id'])


def _active_generations(scope):
    value = (scope or {}).get('active_generations')
    if isinstance(value, (list, tuple, set)):
        return len(value)
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


async def _start_replacements(batch_id, client):
    """Start one scoped dispatcher for the replacement tasks that are queued and
    terminal-free. Never widens an already running/foreign scope."""
    from agent.db import production_vids, production_vids_pipeline as pipeline
    from agent.services.vids_client import VidsLabError

    async with schema._db_lock:
        db = await schema.get_db()
        decisions = [row for row in await _decisions(db, batch_id)
                     if row['replacement_attempt_id'] and row['status'] in ('REPLACED', 'WAITING_TURN')]
        attempt_ids = [row['replacement_attempt_id'] for row in decisions]
        if not attempt_ids:
            return None
        tasks = await _rows(db, 'SELECT * FROM production_vids_task WHERE attempt_id IN (%s)'
                           % ','.join('?' * len(attempt_ids)), tuple(attempt_ids))
        max_workers = await production_vids.get_max_workers(db, batch_id)
    queued = sorted({row['lab_task_id'] for row in tasks
                     if row['status'] == 'SUBMITTED' and row['lab_task_id']
                     and (row['lab_status'] or 'queued') in ('queued', 'retry_wait')})
    if not queued:
        return None
    scope = await _scope(client)
    if scope and scope.get('scheduler_running'):
        return None
    if scope is None:
        return None
    owner = f'flowkit:{batch_id}:{uuid4().hex[:12]}'
    try:
        result = await client.start_scheduler_scope(
            queued, owner=owner, max_concurrent_generations=max_workers)
    except VidsLabError as exc:
        async with schema._db_lock:
            db = await schema.get_db()
            for decision in decisions:
                if decision['status'] == 'REPLACED':
                    await _set(db, decision['id'], 'WAITING_TURN',
                               f'Đã gửi lại nhưng chưa bật được scheduler LAB: {exc}')
            await db.commit()
        return None
    if not result.get('running'):
        return result
    pipeline._ACTION_SCOPES[batch_id] = {'owner': result.get('owner') or owner,
                                         'task_ids': queued, 'max_workers': max_workers}
    return result
