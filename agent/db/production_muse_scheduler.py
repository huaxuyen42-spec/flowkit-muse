"""Flow x Muse multi-account scheduler (M3).

One `tick(batch_id)`:
1. polls every open Muse task of the batch (poll never creates a generation),
2. applies the account/batch effect of each newly terminal task exactly once,
3. if the batch is running, fills every free account slot with the next
   waiting clips (product-first order), one clip per free account.

Accounts are global: an account is "occupied" while the gateway reports it
busy OR any batch holds an open (PENDING/SUBMITTED) task on it, and every
tick runs under one process-wide lock, so two batches can never hand the same
account two videos at once. An UNKNOWN task stays UNKNOWN; only batches with
Auto Retry enabled can create a replacement without operator reconciliation.
"""
import asyncio
import json
from datetime import timedelta
from statistics import mean

from agent.db import production_muse, schema
from agent.db.production import _one, _rows
from agent.db.production_muse import MuseTaskError
from agent.db.production_workflow import transaction
from agent.services import muse_adapter
from agent.services import muse_scheduler as rules
from agent.services.muse_client import MuseGatewayError

_TICK_LOCK = asyncio.Lock()
_STAMP = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"


# ------------------------------------------------------------------ settings ---

async def _setting(db, batch_id):
    row = await _one(db, 'SELECT * FROM production_muse_batch_setting WHERE batch_id=?', (batch_id,))
    return row or dict(batch_id=batch_id, running=0, max_workers=None, max_attempts=3,
                       retry_enabled=0, retry_max_attempts=3, retry_interval_seconds=30,
                       backoff_until=None, backoff_step=0, started_at=None, finished_at=None)


async def _ensure_setting(db, batch_id):
    await db.execute('INSERT OR IGNORE INTO production_muse_batch_setting (batch_id) VALUES (?)', (batch_id,))


_TASKS_WITH_ATTEMPTS = '''SELECT t.*, a.auto_retry, a.retry_of_attempt_id, a.superseded_by_attempt_id
    FROM production_muse_task t LEFT JOIN production_attempt a ON a.id=t.attempt_id'''


async def _batch_accounts(db, batch_id):
    return await _rows(db, 'SELECT * FROM production_muse_batch_account WHERE batch_id=? ORDER BY position',
                       (batch_id,))


async def _account_states(db, ids):
    if not ids:
        return {}
    marks = ','.join('?' * len(ids))
    rows = await _rows(db, f'SELECT * FROM production_muse_account_state WHERE account_id IN ({marks})', tuple(ids))
    return {row['account_id']: row for row in rows}


async def _gateway_accounts(client=None):
    try:
        return {a['id']: a for a in await (client or muse_adapter.gateway_client()).accounts() if a.get('id')}
    except MuseGatewayError as exc:
        raise MuseTaskError(f'Không đọc được danh sách tài khoản Muse: {exc}', 'MUSE_GATEWAY_UNAVAILABLE') from None


async def set_accounts(batch_id, account_ids, client=None):
    """Choose which gateway accounts this batch may use (order kept). An empty
    list clears the selection; a running batch keeps its accounts until paused."""
    ids = list(dict.fromkeys(str(a).strip() for a in account_ids if str(a).strip()))
    async with schema._db_lock:
        db = await schema.get_db()
        if (await _setting(db, batch_id))['running']:
            raise MuseTaskError('Tạm dừng lô trước khi đổi tài khoản.', 'MUSE_BATCH_RUNNING')
    known = await _gateway_accounts(client) if ids else {}
    missing = [a for a in ids if a not in known]
    if missing:
        raise MuseTaskError(f'Tài khoản không có trong gateway: {", ".join(missing)}', 'MUSE_ACCOUNT_UNKNOWN', 422)
    async with transaction() as db:
        from agent.db.production_muse_pipeline import _muse_batch
        await _muse_batch(db, batch_id)
        await _ensure_setting(db, batch_id)
        await db.execute('DELETE FROM production_muse_batch_account WHERE batch_id=?', (batch_id,))
        if ids:
            await db.executemany(
                'INSERT INTO production_muse_batch_account (batch_id,account_id,label,position) VALUES (?,?,?,?)',
                [(batch_id, account_id, known[account_id].get('label'), position)
                 for position, account_id in enumerate(ids, start=1)],
            )
            await db.executemany(
                'INSERT OR IGNORE INTO production_muse_account_state (account_id,label) VALUES (?,?)',
                [(account_id, known[account_id].get('label')) for account_id in ids],
            )
    return await state(batch_id, client=client, gateway=known if ids else None)


async def set_limits(batch_id, *, max_workers=None, max_attempts=None, retry_enabled=None,
                     retry_max_attempts=None, retry_interval_seconds=None):
    async with transaction() as db:
        from agent.db.production_muse_pipeline import _muse_batch
        await _muse_batch(db, batch_id)
        await _ensure_setting(db, batch_id)
        if max_workers is not None:
            await db.execute(f'UPDATE production_muse_batch_setting SET max_workers=?,updated_at={_STAMP} '
                             'WHERE batch_id=?', (max_workers or None, batch_id))
        if max_attempts is not None:
            await db.execute(f'UPDATE production_muse_batch_setting SET max_attempts=?,updated_at={_STAMP} '
                             'WHERE batch_id=?', (max_attempts, batch_id))
        if retry_enabled is not None:
            await db.execute(f'UPDATE production_muse_batch_setting SET retry_enabled=?,updated_at={_STAMP} '
                             'WHERE batch_id=?', (int(bool(retry_enabled)), batch_id))
        if retry_max_attempts is not None:
            if int(retry_max_attempts) < 1:
                raise MuseTaskError('Số lượt retry phải từ 1 trở lên.', 'MUSE_RETRY_INVALID', 422)
            try:
                await db.execute(f'UPDATE production_muse_batch_setting SET retry_max_attempts=?,updated_at={_STAMP} '
                                 'WHERE batch_id=?', (int(retry_max_attempts), batch_id))
            except OverflowError:
                raise MuseTaskError('Số lượt retry vượt khả năng lưu của SQLite.', 'MUSE_RETRY_INVALID', 422) from None
        if retry_interval_seconds is not None:
            if not 5 <= int(retry_interval_seconds) <= 3600:
                raise MuseTaskError('Khoảng cách retry phải từ 5 đến 3600 giây.', 'MUSE_RETRY_INVALID', 422)
            await db.execute(f'UPDATE production_muse_batch_setting SET retry_interval_seconds=?,updated_at={_STAMP} '
                             'WHERE batch_id=?', (int(retry_interval_seconds), batch_id))
    return await state(batch_id)


async def set_running(batch_id, running):
    async with transaction() as db:
        from agent.db.production_muse_pipeline import _muse_batch
        await _muse_batch(db, batch_id)
        if running and not await _batch_accounts(db, batch_id):
            raise MuseTaskError('Chọn tài khoản Muse cho lô trước khi chạy.', 'MUSE_ACCOUNTS_REQUIRED')
        await _ensure_setting(db, batch_id)
        if running:
            await db.execute(f"UPDATE production_muse_batch_setting SET running=1,started_at={_STAMP},"
                             f"finished_at=NULL,updated_at={_STAMP} WHERE batch_id=?", (batch_id,))
        else:
            await db.execute(f'UPDATE production_muse_batch_setting SET running=0,updated_at={_STAMP} '
                             'WHERE batch_id=?', (batch_id,))


async def unblock_account(account_id):
    """Operator action after fixing login/proxy/region or confirming weekly video limit reopened."""
    async with transaction() as db:
        await db.execute(f'UPDATE production_muse_account_state SET blocked_reason=NULL,cooldown_until=NULL,'
                         f'cooldown_reason=NULL,weekly_video_limit_until=NULL,weekly_video_limit_reset_known=0,'
                         f'updated_at={_STAMP} WHERE account_id=?', (account_id,))


# --------------------------------------------------------------------- quota ---

async def refresh_quota(batch_id, client=None):
    """Read Muse Settings usage for every idle account of the batch. Busy
    accounts are skipped (a quota read leases the account in the gateway)."""
    client = client or muse_adapter.gateway_client()
    async with schema._db_lock:
        db = await schema.get_db()
        selected = [row['account_id'] for row in await _batch_accounts(db, batch_id)]
        open_rows = await _rows(db, "SELECT DISTINCT account_id FROM production_muse_task "
                                    "WHERE status IN ('PENDING','SUBMITTED')")
        from agent.db.production_muse_image import busy as image_busy
        occupied = {row['account_id'] for row in open_rows} | await image_busy(db)
    known = await _gateway_accounts(client)
    results = {}
    for account_id in selected:
        if account_id in occupied or (known.get(account_id) or {}).get('busy'):
            results[account_id] = 'busy'
            continue
        try:
            quota = await client.quota(account_id)
        except MuseGatewayError as exc:
            results[account_id] = f'error: {exc}'
            continue
        async with transaction() as db:
            await db.execute(f"""INSERT INTO production_muse_account_state (account_id,label,quota,quota_checked_at)
                VALUES (?,?,?,{_STAMP}) ON CONFLICT(account_id) DO UPDATE SET quota=excluded.quota,
                quota_checked_at=excluded.quota_checked_at,updated_at={_STAMP}""",
                (account_id, (known.get(account_id) or {}).get('label'), json.dumps(quota)))
        results[account_id] = 'ok'
    return results


def _quota_of(state_row, gateway_account):
    if state_row and state_row['quota']:
        try:
            return json.loads(state_row['quota'])
        except ValueError:
            pass
    cached = (gateway_account or {}).get('quota')
    return cached if isinstance(cached, dict) else None


# ------------------------------------------------------------------- effects ---

async def _apply_effects(batch_id):
    """Apply each newly terminal task's effect once (account cooldown/block,
    batch backoff on overload, backoff reset on success)."""
    now = rules.utcnow()
    async with transaction() as db:
        rows = await _rows(db, """SELECT t.* FROM production_muse_task t
            JOIN production_input_batch_item i ON i.job_id=t.job_id
            WHERE i.input_batch_id=? AND t.effect_applied_at IS NULL
              AND t.status IN ('COMPLETED','FAILED','UNKNOWN') ORDER BY t.finished_at,t.rowid""", (batch_id,))
        await _ensure_setting(db, batch_id)
        for row in rows:
            if row['status'] == 'COMPLETED':
                await db.execute(f'UPDATE production_muse_batch_setting SET backoff_step=0,backoff_until=NULL,'
                                 f'updated_at={_STAMP} WHERE batch_id=?', (batch_id,))
                await production_muse.clear_video_limits(db, row['account_id'])
            else:
                state_row = await _one(db, 'SELECT * FROM production_muse_account_state WHERE account_id=?',
                                       (row['account_id'],))
                effect = rules.account_effect(row['error_code'], now, _quota_of(state_row, None))
                if effect.get('weekly_video_limit_until'):
                    known = int(bool(effect.get('weekly_video_limit_reset_known')))
                    await db.execute(f"""INSERT INTO production_muse_account_state
                        (account_id,label,weekly_video_limit_until,weekly_video_limit_reset_known)
                        VALUES (?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET
                        weekly_video_limit_until=max(coalesce(weekly_video_limit_until,''),excluded.weekly_video_limit_until),
                        weekly_video_limit_reset_known=max(coalesce(weekly_video_limit_reset_known,0),excluded.weekly_video_limit_reset_known),
                        updated_at={_STAMP}""",
                        (row['account_id'], row['account_label'],
                         rules.iso(effect['weekly_video_limit_until']), known))
                if effect.get('cooldown_until'):
                    await db.execute(f"""INSERT INTO production_muse_account_state (account_id,label,cooldown_until,cooldown_reason)
                        VALUES (?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET
                        cooldown_until=max(coalesce(cooldown_until,''),excluded.cooldown_until),
                        cooldown_reason=excluded.cooldown_reason,updated_at={_STAMP}""",
                        (row['account_id'], row['account_label'], rules.iso(effect['cooldown_until']), effect['reason']))
                if effect.get('blocked_reason'):
                    await db.execute(f"""INSERT INTO production_muse_account_state (account_id,label,blocked_reason)
                        VALUES (?,?,?) ON CONFLICT(account_id) DO UPDATE SET blocked_reason=excluded.blocked_reason,
                        updated_at={_STAMP}""", (row['account_id'], row['account_label'], effect['blocked_reason']))
                if effect.get('batch_backoff'):
                    setting = await _setting(db, batch_id)
                    step = int(setting['backoff_step'] or 0)
                    until = now + timedelta(seconds=rules.backoff_seconds(step))
                    await db.execute(f'UPDATE production_muse_batch_setting SET backoff_step=?,backoff_until=?,'
                                     f'updated_at={_STAMP} WHERE batch_id=?', (step + 1, rules.iso(until), batch_id))
            await db.execute(f'UPDATE production_muse_task SET effect_applied_at={_STAMP} WHERE id=?', (row['id'],))


# -------------------------------------------------------------------- view ---

async def _snapshot(db, batch_id):
    """Everything one scheduling decision needs, read in one locked pass."""
    setting = await _setting(db, batch_id)
    accounts = await _batch_accounts(db, batch_id)
    states = await _account_states(db, [a['account_id'] for a in accounts])
    items = await _rows(db, 'SELECT * FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position',
                        (batch_id,))
    clips, tasks_by_clip, json_waiting = [], {}, 0
    for item in items:
        if not item['job_id']:
            continue
        job = await _one(db, 'SELECT * FROM production_job WHERE id=?', (item['job_id'],))
        if (not job or job['video_engine'] != 'MUSE' or job['archived_at']
                or job['execution_target'] == 'FINAL' or job['final_video_asset_id']):
            continue
        job_clips = await _rows(db, 'SELECT * FROM production_clip WHERE job_id=? ORDER BY position', (job['id'],))
        if job['video_prompt_mode'] == 'JSON' and (not job_clips or any(not (c['prompt'] or '').strip() for c in job_clips)):
            json_waiting += 1   # no clip exists yet: the scheduler has nothing to run for it
            continue
        for clip in job_clips:
            clips.append(dict(job_id=job['id'], clip_id=clip['id'], item_position=item['position'],
                              clip_position=clip['position'], selected=clip['output_asset_id'],
                              image_ready=bool(job['approved_image_asset_id'])))
            tasks_by_clip[clip['id']] = []
    if tasks_by_clip:
        marks = ','.join('?' * len(tasks_by_clip))
        for row in await _rows(db, f'{_TASKS_WITH_ATTEMPTS} WHERE t.clip_id IN ({marks}) '
                                   'ORDER BY t.created_at,t.rowid', tuple(tasks_by_clip)):
            tasks_by_clip[row['clip_id']].append(row)
    open_rows = await _rows(db, "SELECT account_id, count(*) AS n FROM production_muse_task "
                                "WHERE status IN ('PENDING','SUBMITTED') GROUP BY account_id")
    from agent.db.production_muse_image import busy as image_busy
    open_by_account = {row['account_id']: row['n'] for row in open_rows}
    for account_id in await image_busy(db):
        open_by_account[account_id] = open_by_account.get(account_id, 0) + 1
    durations = await _rows(db, "SELECT submitted_at, finished_at FROM production_muse_task "
                                "WHERE status='COMPLETED' AND submitted_at IS NOT NULL AND finished_at IS NOT NULL "
                                "ORDER BY finished_at DESC LIMIT 20")
    return dict(setting=setting, accounts=accounts, states=states, clips=clips, tasks_by_clip=tasks_by_clip,
                json_waiting=json_waiting,
                 open_by_account=open_by_account, durations=durations)


def _is_video_limit_fail(task):
    return (task['status'] == 'FAILED'
            and str(task.get('error_code') or '').upper() in production_muse.VIDEO_LIMIT_CODES)


def _retry_status(tasks, setting, now):
    if any(t['status'] in ('PENDING', 'SUBMITTED') for t in tasks):
        return 'open'
    if any(t['status'] == 'COMPLETED' for t in tasks):
        return 'done'
    if tasks and _is_video_limit_fail(tasks[-1]):
        # Account-bound video limit: hand off immediately to another eligible account
        # without waiting retry_interval_seconds or burning the clip's retry budget.
        return 'waiting'
    # Older scheduler dispatches also set auto_retry, even for the first try.
    # Only an explicitly linked replacement under Auto Retry uses this budget.
    if sum(bool(t['auto_retry'] and t['retry_of_attempt_id']) for t in tasks) >= setting['retry_max_attempts']:
        return 'exhausted'
    if tasks:
        last = tasks[-1]
        finished = rules.parse_time(last['finished_at'] or last['created_at'])
        if finished and now < finished + timedelta(seconds=setting['retry_interval_seconds']):
            return 'retry_delayed'
    return 'waiting'


async def retry_source(db, batch_id, clip_id):
    """Recheck a queued retry inside the transaction that reserves its slot."""
    setting = await _setting(db, batch_id)
    if not setting['retry_enabled'] or not setting['running']:
        return None
    tasks = await _rows(db, f'{_TASKS_WITH_ATTEMPTS} WHERE t.clip_id=? ORDER BY t.created_at,t.rowid', (clip_id,))
    if tasks and _retry_status(tasks, setting, rules.utcnow()) == 'waiting':
        return tasks[-1]['attempt_id']
    return None


def _classify_clips(snap, now):
    waiting, counts = [], dict(waiting=0, retry_delayed=0, open=0, done=0, needs_operator=0,
                               exhausted=0, unknown=0, no_image=0)
    setting = snap['setting']
    max_attempts = int(setting['max_attempts'] or 3)
    retry = bool(setting['retry_enabled'])
    for clip in sorted(snap['clips'], key=lambda c: (c['item_position'], c['clip_position'])):
        tasks = snap['tasks_by_clip'][clip['clip_id']]
        if clip['selected']:
            counts['done'] += 1
            continue
        if not clip['image_ready']:
            counts['no_image'] += 1
            continue
        if retry:
            reason = _retry_status(tasks, setting, now)
        else:
            current = [t for t in tasks if not t['superseded_by_attempt_id']]
            if any(t['status'] == 'UNKNOWN' for t in current):
                reason = 'unknown'
            elif (any(t['auto_retry'] and t['retry_of_attempt_id'] for t in tasks)
                  and current and current[-1]['status'] == 'FAILED'
                  and not _is_video_limit_fail(current[-1])):
                # Turning Auto Retry off must not fall through to the legacy retry rules.
                reason = 'needs_operator' if current[-1]['error_code'] in rules.NEEDS_OPERATOR_CODES else 'exhausted'
            else:
                _, reason = rules.clip_waiting(current, max_attempts)
        counts[reason] += 1
        if reason == 'waiting':
            waiting.append((clip['job_id'], clip['clip_id']))
    return waiting, counts


def _account_view(snap, gateway, now):
    from datetime import datetime, timezone
    view = []
    for row in snap['accounts']:
        account_id = row['account_id']
        state_row = snap['states'].get(account_id)
        live = gateway.get(account_id)
        quota = _quota_of(state_row, live)
        cooldown = rules.parse_time(state_row['cooldown_until']) if state_row else None
        limit_until = rules.parse_time(state_row.get('video_limit_until')) if state_row else None
        weekly_until = rules.parse_time(state_row.get('weekly_video_limit_until')) if state_row else None
        weekly_known = bool(state_row.get('weekly_video_limit_reset_known')) if state_row else False
        if (not weekly_until or weekly_until <= now) and live and live.get('video_limit_kind') == 'WEEKLY_VIDEO_LIMIT':
            gw_ts = live.get('video_limit_until')
            if isinstance(gw_ts, (int, float)) and gw_ts > now.timestamp():
                weekly_until = datetime.fromtimestamp(gw_ts, tz=timezone.utc)
                weekly_known = bool(live.get('video_limit_reset_known'))
        reason = None
        code = None
        limit_reset_known = None
        if not live:
            code, reason = 'MISSING_IN_GATEWAY', 'Không có trong gateway'
        elif live.get('enabled') is False:
            code, reason = 'DISABLED', 'Đang tắt trong gateway'
        elif live.get('ok') is False or live.get('essential_ok') is False:
            code, reason = 'GATEWAY_ERROR', 'Gateway báo lỗi đăng nhập'
        elif state_row and state_row['blocked_reason']:
            code, reason = 'BLOCKED', state_row['blocked_reason']
        elif weekly_until and weekly_until > now:
            code = 'WEEKLY_VIDEO_LIMIT'
            limit_reset_known = weekly_known
            reason = ('Hết hạn mức video tuần (chờ mở lại).'
                      if weekly_known else 'Hết hạn mức video tuần (tạm nghỉ chờ kiểm tra lại).')
        elif limit_until and limit_until > now:
            code, reason = 'LIMIT_REACHED', 'Muse báo chạm giới hạn tạo video theo ngày.'
        elif cooldown and cooldown > now:
            code, reason = 'COOLDOWN', state_row['cooldown_reason'] or 'Đang nghỉ'
        rank = rules.quota_rank(quota)
        if reason is None and rank is None:
            if rules._extra_tokens_left(quota):
                code = 'QUOTA_TOKENS_OFF'
                reason = 'Hết quota tuần; token bổ sung đang tắt (đặt MUSE_ALLOW_EXTRA_TOKENS=1 để dùng)'
            else:
                code, reason = 'QUOTA_EXHAUSTED', 'Hết quota tuần và token bổ sung'
        occupied = bool(snap['open_by_account'].get(account_id)) or bool((live or {}).get('busy'))
        active_until = (
            rules.iso(weekly_until) if code == 'WEEKLY_VIDEO_LIMIT'
            else rules.iso(limit_until) if code == 'LIMIT_REACHED'
            else (state_row['cooldown_until'] if state_row else None)
        )
        view.append(dict(id=account_id, label=row['label'] or (live or {}).get('label'),
                         usable=reason is None, reason=reason, block_code=code,
                         can_unblock=rules.can_unblock(code), occupied=occupied, rank=rank,
                         capacity=rules.estimated_capacity(quota), quota=quota,
                         cooldown_until=active_until,
                         limit_reset_known=limit_reset_known,
                         last_assigned=rules.parse_time(state_row['last_assigned_at']) if state_row else None,
                         open_tasks=snap['open_by_account'].get(account_id, 0)))
    return view


def _avg_seconds(durations):
    values = []
    for row in durations:
        start, end = rules.parse_time(row['submitted_at']), rules.parse_time(row['finished_at'])
        if start and end and end > start:
            values.append((end - start).total_seconds())
    return mean(values) if values else rules.DEFAULT_CLIP_SECONDS


DEFAULT_MAX_WORKERS = 50


def _worker_cap(setting):
    return setting['max_workers'] or DEFAULT_MAX_WORKERS


def _slots(setting, accounts):
    usable = sum(a['usable'] for a in accounts)
    cap = _worker_cap(setting)
    return max(0, min(usable, cap))


async def state(batch_id, client=None, *, gateway=None):
    """Read-only scheduler view for the dashboard."""
    async with schema._db_lock:
        db = await schema.get_db()
        from agent.db.production_muse_pipeline import _muse_batch
        batch = await _muse_batch(db, batch_id)
        snap = await _snapshot(db, batch_id)
    if gateway is not None:
        gateway_ok = True
    else:
        try:
            gateway, gateway_ok = await _gateway_accounts(client), True
        except MuseTaskError:
            gateway, gateway_ok = {}, False
    now = rules.utcnow()
    accounts = _account_view(snap, gateway, now)
    waiting, counts = _classify_clips(snap, now)
    open_batch = sum(1 for tasks in snap['tasks_by_clip'].values()
                     for t in tasks if t['status'] in ('PENDING', 'SUBMITTED'))
    slots = _slots(snap['setting'], accounts)
    capacities = [a['capacity'] for a in accounts if a['usable']]
    known_capacity = sum(c for c in capacities if c is not None)
    warnings = []
    if not gateway_ok:
        warnings.append('Gateway Muse không phản hồi.')
    if snap['accounts'] and not slots:
        if all(a['block_code'] in ('WEEKLY_VIDEO_LIMIT', 'LIMIT_REACHED') for a in accounts):
            warnings.append('Tất cả tài khoản đã chọn đang chạm hạn mức tạo video (tuần/24h); tạm ngừng gửi video mới cho tới khi hạn mức mở lại.')
        else:
            warnings.append('Không còn tài khoản Muse nào dùng được.')
    if capacities and None not in capacities and known_capacity < len(waiting):
        warnings.append(f'Quota tuần ước tính còn ~{known_capacity} video, ít hơn {len(waiting)} clip đang chờ.')
    setting = snap['setting']
    avg = _avg_seconds(snap['durations'])
    return dict(batch_id=batch_id, image_engine=batch['image_engine'], running=bool(setting['running']), max_workers=setting['max_workers'],
                max_attempts=setting['max_attempts'], backoff_until=setting['backoff_until'],
                retry_enabled=bool(setting['retry_enabled']),
                retry_max_attempts=setting['retry_max_attempts'],
                retry_interval_seconds=setting['retry_interval_seconds'],
                started_at=setting['started_at'], finished_at=setting['finished_at'],
                slots=slots, open=open_batch,
                counts={**counts, 'waiting': len(waiting), 'json_waiting': snap['json_waiting']},
                avg_clip_seconds=round(avg), eta_seconds=rules.eta_seconds(len(waiting), open_batch, slots, avg),
                estimated_capacity=known_capacity if capacities and None not in capacities else None,
                gateway_ok=gateway_ok, warnings=warnings,
                accounts=[{k: (rules.iso(v) if k == 'last_assigned' else v) for k, v in a.items()} for a in accounts])


# --------------------------------------------------------------------- tick ---

async def tick(batch_id, client=None):
    """Poll, apply effects, then fill free slots when the batch is running.
    Returns {'submitted': [...], 'skipped': reason|None}."""
    from agent.db.production_muse_pipeline import generate_clip, poll_batch
    async with _TICK_LOCK:
        await poll_batch(batch_id, client=client)
        await _apply_effects(batch_id)
        async with schema._db_lock:
            db = await schema.get_db()
            snap = await _snapshot(db, batch_id)
        setting = snap['setting']
        if not setting['running']:
            return dict(submitted=[], skipped='paused')
        now = rules.utcnow()
        backoff = rules.parse_time(setting['backoff_until'])
        if backoff and backoff > now:
            return dict(submitted=[], skipped='backoff')
        waiting, counts = _classify_clips(snap, now)
        open_batch = sum(1 for tasks in snap['tasks_by_clip'].values()
                         for t in tasks if t['status'] in ('PENDING', 'SUBMITTED'))
        if not waiting:
            if counts['retry_delayed']:
                return dict(submitted=[], skipped='retry_delay', counts=counts)
            if not open_batch:
                async with transaction() as db:
                    await db.execute(f'UPDATE production_muse_batch_setting SET running=0,finished_at={_STAMP},'
                                     f'updated_at={_STAMP} WHERE batch_id=?', (batch_id,))
                return dict(submitted=[], skipped='finished', counts=counts)
            return dict(submitted=[], skipped='nothing_waiting')
        try:
            gateway = await _gateway_accounts(client)
        except MuseTaskError:
            return dict(submitted=[], skipped='gateway_unavailable')
        accounts = _account_view(snap, gateway, now)
        cap = _worker_cap(setting)
        free_slots = max(0, min(cap - open_batch, sum(a['usable'] and not a['occupied'] for a in accounts)))
        submitted = []
        for (job_id, clip_id), account_id in rules.choose(waiting, accounts, free_slots):
            async with transaction() as db:
                await db.execute(f'UPDATE production_muse_account_state SET last_assigned_at={_STAMP},'
                                 f'updated_at={_STAMP} WHERE account_id=?', (account_id,))
            try:
                prev_tasks = snap['tasks_by_clip'][clip_id]
                is_auto = bool(
                    setting['retry_enabled']
                    and prev_tasks
                    and not (_is_video_limit_fail(prev_tasks[-1])
                             and not any(t['status'] == 'UNKNOWN' and not t['superseded_by_attempt_id'] for t in prev_tasks))
                )
                await generate_clip(batch_id, job_id, clip_id, account_id, client=client, auto=is_auto)
                submitted.append(dict(job_id=job_id, clip_id=clip_id, account_id=account_id))
            except MuseTaskError as exc:
                if exc.code in ('MUSE_DISABLED_MODE', 'MUSE_GATEWAY_UNAVAILABLE'):
                    break
                if exc.code.startswith('MUSE_ACCOUNT_') or exc.code == 'GATEWAY_REJECTED':
                    async with transaction() as db:
                        await db.execute(f"""UPDATE production_muse_account_state SET cooldown_until=?,
                            cooldown_reason=?,updated_at={_STAMP} WHERE account_id=?""",
                            (rules.iso(now + rules.SHORT_COOLDOWN), str(exc)[:200], account_id))
        await _apply_effects(batch_id)
        return dict(submitted=submitted, skipped=None)


async def regenerate_clip(batch_id, job_id, clip_id, prompt=None, client=None):
    """Explicit "Tạo lại" for one clip (also after a READY version exists): the
    clip runs now on the best FREE account of the batch, chosen by the same
    rules as the scheduler. Refused while the clip has an unresolved task or no
    account is free; never queues silently."""
    from agent.db.production_muse_pipeline import generate_clip
    async with _TICK_LOCK:
        async with schema._db_lock:
            db = await schema.get_db()
            from agent.db.production_muse_pipeline import _muse_batch
            await _muse_batch(db, batch_id)
            snap = await _snapshot(db, batch_id)
        if not snap['accounts']:
            raise MuseTaskError('Chọn tài khoản Muse cho lô trước.', 'MUSE_ACCOUNTS_REQUIRED')
        accounts = _account_view(snap, await _gateway_accounts(client), rules.utcnow())
        picks = rules.choose([clip_id], accounts, 1)
        if not picks:
            raise MuseTaskError('Chưa có tài khoản Muse rảnh; chờ clip đang chạy xong rồi thử lại.',
                                'MUSE_NO_FREE_ACCOUNT')
        account_id = picks[0][1]
        async with transaction() as db:
            await db.execute(f'UPDATE production_muse_account_state SET last_assigned_at={_STAMP},'
                             f'updated_at={_STAMP} WHERE account_id=?', (account_id,))
        return await generate_clip(batch_id, job_id, clip_id, account_id, prompt=prompt, client=client)


async def start_selected(batch_id, job_ids, client=None):
    """Tab 2 "Tiếp tục tạo video" for a Flow x Muse batch.

    Approves the exact image shown for each ticked product (the clip source) and
    stops there. Generating costs Muse quota on whichever accounts the operator
    picks, so the batch is only started from Tab 3's "Chạy lô", after the account
    selection. Unticked products are never approved, so they are never picked."""
    from agent.db.production_muse_pipeline import _muse_batch
    from agent.db.production_phased import PhasedError, _image_versions, _selection, select_image
    requested = list(dict.fromkeys(str(job_id) for job_id in job_ids))
    if not requested:
        raise MuseTaskError('Chưa chọn sản phẩm nào để tạo video.', 'MUSE_JOB_REQUIRED', 400)
    async with schema._db_lock:
        db = await schema.get_db()
        await _muse_batch(db, batch_id)
        items = await _rows(db, 'SELECT job_id FROM production_input_batch_item WHERE input_batch_id=?', (batch_id,))
        if any(job_id not in {i['job_id'] for i in items} for job_id in requested):
            raise MuseTaskError('Có sản phẩm đã chọn không thuộc lô này.', 'MUSE_JOB_NOT_IN_BATCH', 400)
        has_accounts = bool(await _batch_accounts(db, batch_id))
        plans, blocked = [], []
        from agent.db.production import _get_job
        for job_id in requested:
            job = await _get_job(db, job_id)
            if not job or job.get('video_engine') != 'MUSE' or job.get('archived_at'):
                blocked.append({'job_id': job_id, 'reason': 'Job không còn thuộc lane Muse hoặc đã lưu trữ.'})
                continue
            from agent.db.production import waiting_video_prompts
            if waiting_video_prompts(job):
                blocked.append({'job_id': job_id, 'reason': 'Chờ nhập JSON video: xuất gói ảnh cho AI rồi áp dụng prompt trước.'})
                continue
            versions = await _image_versions(db, job)
            if any(v['status'] == 'GENERATING' for v in versions):
                blocked.append({'job_id': job_id, 'reason': 'Ảnh đang được tạo lại; chờ kết quả trước khi tạo video.'})
                continue
            selected, _ = _selection(job, versions)
            if not selected or selected['status'] != 'READY':
                blocked.append({'job_id': job_id, 'reason': 'Chưa có ảnh dùng được để tạo video.'})
                continue
            needs_select = (
                job.get('approved_image_asset_id') != selected['asset_id']
                or (job['current_stage'] == 'GENERATING_IMAGE'
                    and job['status'] in ('FAILED', 'WAITING_CONNECTION')
                    and job['execution_target'] == 'IMAGE')
            )
            plans.append((job_id, selected['asset_id'], needs_select))
    approved, already = [], []
    for job_id, asset_id, needs in plans:
        if not needs:
            already.append(job_id)
            continue
        try:
            await select_image(batch_id, job_id, asset_id)
            approved.append(job_id)
        except PhasedError as exc:
            blocked.append({'job_id': job_id, 'reason': str(exc)})
    from agent.db.production_phased_video import review
    payload = await review(batch_id)
    payload['action'] = {'requested': len(requested), 'approved': approved, 'already_approved': already,
                         'blocked': blocked, 'running': False, 'needs_accounts': not has_accounts,
                         'submitted': []}
    return payload


async def active_batch_ids():
    """Batches the background loop owns: running ones, open tasks, plus any
    completed Muse task whose asset/clip finalization was interrupted."""
    async with schema._db_lock:
        db = await schema.get_db()
        rows = await _rows(db, """SELECT b.id FROM production_input_batch b
            WHERE b.review_mode='HYBRID' AND b.video_engine='MUSE' AND b.materialized_at IS NOT NULL AND (
              EXISTS (SELECT 1 FROM production_muse_batch_setting s WHERE s.batch_id=b.id AND s.running=1)
              OR EXISTS (SELECT 1 FROM production_muse_task t JOIN production_input_batch_item i ON i.job_id=t.job_id
                         WHERE i.input_batch_id=b.id AND t.status IN ('PENDING','SUBMITTED'))
              OR EXISTS (SELECT 1 FROM production_muse_task t
                         JOIN production_attempt a ON a.id=t.attempt_id
                         JOIN production_asset pa ON pa.id=a.output_asset_id
                         JOIN production_clip c ON c.id=t.clip_id
                         JOIN production_input_batch_item i ON i.job_id=t.job_id
                         WHERE i.input_batch_id=b.id AND t.status='COMPLETED'
                           AND (pa.status<>'COMPLETED' OR a.canonical_at IS NULL
                                OR c.output_asset_id IS NULL
                                OR (c.output_asset_id=pa.id AND c.status<>'COMPLETED'))))
            ORDER BY b.id""")
    return [row['id'] for row in rows]


async def reconcile_unknown(batch_id, job_id, clip_id, note=None):
    """Operator verified on muse.ai that the UNKNOWN clip produced no usable
    video: close all unsuperseded UNKNOWN tasks on that clip as FAILED so the
    clip may run again (spends quota again)."""
    from agent.db.production_muse_pipeline import _batch_and_job, reconcile_terminal_task
    async with transaction() as db:
        await _batch_and_job(db, batch_id, job_id, clip_id)
        tasks = await _rows(db, """SELECT t.* FROM production_muse_task t
            JOIN production_attempt a ON a.id=t.attempt_id
            WHERE t.job_id=? AND t.clip_id=? AND t.status='UNKNOWN'
              AND a.superseded_by_attempt_id IS NULL
            ORDER BY a.attempt_number""", (job_id, clip_id))
        if not tasks:
            raise MuseTaskError('Clip không có task Muse ở trạng thái UNKNOWN.', 'MUSE_NOT_UNKNOWN')
        for task in tasks:
            message = f"Người vận hành xác nhận không có video ({task['error_code'] or 'UNKNOWN'})"
            if note:
                message += f': {str(note)[:300]}'
            await db.execute(f"""UPDATE production_muse_task SET status='FAILED',error_code='OPERATOR_CONFIRMED_NO_VIDEO',
                scheduled_task=0,error_message=?,finished_at=coalesce(finished_at,{_STAMP}),updated_at={_STAMP} WHERE id=?""",
                (message, task['id']))
            fresh = await _one(db, 'SELECT * FROM production_muse_task WHERE id=?', (task['id'],))
            await reconcile_terminal_task(db, fresh)
    from agent.db.production_phased_video import review
    return await review(batch_id)
