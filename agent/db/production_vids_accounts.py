"""Batch-scoped Google Vids account configuration (Issue #8 — Step 2).

Choosing the primary account, the "auto-switch when quota runs out" toggle and
its ordered backups never submits a generation, creates a production task or
touches the LAB scheduler; saving is storage-only. When the toggle is ON the
switch service (`production_vids_switching`) acts on proven quota exhaustion
and reports its short status through `detail()`.

Identity rules: a backup must carry an identity observed as verified by the
LAB; an identity is the verified Google email, never the self-chosen
account label. Two different profiles that resolve to the same Google email
are refused, and no historical task identity is ever re-derived from a
profile's *current* account.
"""
from agent.config import VIDS_LAB_URL
from agent.db import schema
from agent.db.production import _one, _rows
from agent.db.production_vids import VidsTaskError, get_max_workers
from agent.db.production_workflow import transaction

UNVERIFIED_ACTUAL = 'Chưa xác minh thực thi'
VERIFIED_ACTUAL = 'Đã xác minh thực thi'
MAX_BACKUPS = 10


def normalize_email(value):
    return str(value or '').strip().lower()


def identity_of(profile):
    """Verified identity of one LAB profile. Only an observed Google email with
    the LAB's verified status counts; an account label never does."""
    block = profile.get('identity') or {}
    email = normalize_email(block.get('email'))
    status = str(block.get('status') or '').lower()
    return {'email': email or None,
            'name': str(block.get('name') or '').strip() or None,
            'status': block.get('status') or None,
            'verified': status == 'verified' and '@' in email}


def _usable(profile):
    return profile.get('enabled') is not False and profile.get('status') != 'disabled'


def _index(profiles):
    return {p.get('id'): p for p in profiles if isinstance(p, dict) and p.get('id')}


async def _stored(db, batch_id):
    batch = await _one(db, 'SELECT id, review_mode, vids_profile_id FROM production_input_batch WHERE id=?', (batch_id,))
    if not batch:
        raise VidsTaskError('Không tìm thấy lô.', 'VIDS_BATCH_UNKNOWN', 404)
    if batch['review_mode'] != 'HYBRID':
        raise VidsTaskError('Lô không dùng Google Vids.', 'VIDS_BATCH_NOT_HYBRID', 409)
    setting = await _one(db, 'SELECT auto_switch_on_quota FROM production_vids_batch_setting WHERE batch_id=?', (batch_id,))
    backups = await _rows(db, """SELECT profile_id, position, identity_email, identity_name, identity_status
        FROM production_vids_batch_account WHERE batch_id=? ORDER BY position""", (batch_id,))
    return batch, {
        'profile_id': batch['vids_profile_id'],
        'auto_switch': bool(setting and setting['auto_switch_on_quota']),
        'backups': [{'profile_id': row['profile_id'], 'position': row['position'],
                     'identity': {'email': row['identity_email'], 'name': row['identity_name'],
                                  'status': row['identity_status']}}
                    for row in backups],
    }


async def _lab_accounts(client=None):
    """Live read-only LAB profile list. Offline is a first-class answer: the
    saved configuration must still load and stay editable."""
    from agent.services import vids_adapter
    try:
        profiles = await (client or vids_adapter.lab_client()).profiles()
        if not isinstance(profiles, list):
            raise ValueError('unexpected payload')
    except Exception as exc:  # LAB boundary: any transport/shape failure is "unavailable"
        message = str(exc) or 'Google Vids LAB không kết nối được.'
        return {'available': False, 'profiles': [], 'error': message,
                'management_url': f"{VIDS_LAB_URL.rstrip('/')}/"}
    return {'available': True, 'profiles': profiles, 'error': None,
            'management_url': f"{VIDS_LAB_URL.rstrip('/')}/"}


def attempt_provenance(row):
    """Requested vs actual account for one Vids task. Identity is only what was
    snapshotted with the task; a missing actual proof is never filled from the
    profile's current account."""
    requested = ({'email': row['requested_identity_email'],
                  'name': row['requested_identity_name'],
                  'status': row['requested_identity_status']}
                 if any(row[key] for key in ('requested_identity_email', 'requested_identity_name',
                                             'requested_identity_status')) else None)
    actual = bool(row['actual_profile_id'] and row['actual_evidence'])
    # Identity the LAB recorded in the same claim as actual_profile_id. A row
    # without that proof stays identity-less; it is never filled from the
    # requested account or the profile's current account.
    identity = ({'email': row['actual_identity_email'], 'name': row['actual_identity_name'],
                 'status': row['actual_identity_status']}
                if any(row[key] for key in ('actual_identity_email', 'actual_identity_name',
                                            'actual_identity_status')) else None)
    return {'requested_profile_id': row['profile_id'], 'requested_identity': requested,
            'requested_identity_verified': bool(requested
                                               and str(requested['status'] or '').lower() == 'verified'
                                               and requested['email']),
            'actual_profile_id': row['actual_profile_id'], 'actual_identity': identity,
            'actual_evidence': row['actual_evidence'],
            'actual_recorded_at': row['actual_recorded_at'],
            'actual_status': 'VERIFIED' if actual else 'UNVERIFIED',
            'actual_label': VERIFIED_ACTUAL if actual else UNVERIFIED_ACTUAL}


async def _attempts(db, batch_id):
    rows = await _rows(db, """SELECT t.id, t.attempt_id, t.job_id, t.clip_id, t.created_at,
              t.profile_id, t.requested_identity_email, t.requested_identity_name, t.requested_identity_status,
              t.actual_profile_id, t.actual_identity_email, t.actual_identity_name,
              t.actual_identity_status, t.actual_evidence, t.actual_recorded_at,
              t.status, t.lab_status, t.lab_task_id,
              j.name AS job_name, c.position AS clip_position
        FROM production_vids_task t
        JOIN production_input_batch_item i ON i.job_id=t.job_id AND i.input_batch_id=?
        LEFT JOIN production_job j ON j.id=t.job_id
        LEFT JOIN production_clip c ON c.id=t.clip_id
        ORDER BY i.position, coalesce(c.position,0), t.created_at, t.rowid""", (batch_id,))
    return [dict(attempt_id=row['attempt_id'], job_id=row['job_id'], job_name=row['job_name'],
                 clip_id=row['clip_id'], clip_position=row['clip_position'], created_at=row['created_at'],
                 task_status=row['status'], lab_status=row['lab_status'], lab_task_id=row['lab_task_id'],
                 **attempt_provenance(row))
            for row in rows]


async def detail(batch_id, client=None):
    """Stored configuration, per-attempt requested/actual provenance and the
    switch service's short status. Reading never mutates a row; the LAB is
    queried outside the DB lock."""
    from agent.db import production_vids_switching
    async with schema._db_lock:
        db = await schema.get_db()
        batch, config = await _stored(db, batch_id)
        attempts = await _attempts(db, batch_id)
        switch = await production_vids_switching.summary(db, batch_id)
    return {'batch_id': batch['id'], 'profile_id': config['profile_id'],
            'auto_switch': config['auto_switch'], 'backups': config['backups'],
            'attempts': attempts, 'lab': await _lab_accounts(client),
            'switching_active': config['auto_switch'], 'switch': switch,
            'unverified_actual_label': UNVERIFIED_ACTUAL}


def _validate_ids(primary, backup_ids):
    if len(backup_ids) > MAX_BACKUPS:
        raise VidsTaskError(f'Chỉ chọn tối đa {MAX_BACKUPS} tài khoản dự phòng.',
                            'VIDS_ACCOUNT_BACKUP_LIMIT', 400)
    if len(set(backup_ids)) != len(backup_ids):
        raise VidsTaskError('Danh sách dự phòng có tài khoản trùng nhau.',
                            'VIDS_ACCOUNT_DUPLICATE_PROFILE', 400)
    if primary in backup_ids:
        raise VidsTaskError('Tài khoản chính không được nằm trong danh sách dự phòng.',
                            'VIDS_ACCOUNT_PRIMARY_IN_BACKUPS', 400)


def _ordered_backups(profile_index, primary_identity, backup_ids):
    ordered, seen = [], set()
    if primary_identity['verified']:
        seen.add(primary_identity['email'])
    if backup_ids and not primary_identity['verified']:
        raise VidsTaskError('Tài khoản chính chưa có danh tính Google đã xác minh; '
                            'chưa thể kiểm tra trùng tài khoản dự phòng.',
                            'VIDS_ACCOUNT_PRIMARY_UNVERIFIED', 400)
    for position, profile_id in enumerate(backup_ids, 1):
        profile = profile_index.get(profile_id)
        if not profile:
            raise VidsTaskError('Tài khoản dự phòng không tồn tại trên LAB.',
                                'VIDS_ACCOUNT_BACKUP_UNKNOWN', 400)
        if not _usable(profile):
            raise VidsTaskError('Tài khoản dự phòng đang bị tắt trên LAB.',
                                'VIDS_ACCOUNT_BACKUP_DISABLED', 400)
        identity = identity_of(profile)
        if not identity['verified']:
            raise VidsTaskError('Tài khoản dự phòng chưa có danh tính Google đã xác minh.',
                                'VIDS_ACCOUNT_BACKUP_UNVERIFIED', 400)
        if identity['email'] in seen:
            raise VidsTaskError('Danh tính Google đã dùng cho tài khoản chính hoặc tài khoản dự phòng khác.',
                                'VIDS_ACCOUNT_DUPLICATE_IDENTITY', 400)
        seen.add(identity['email'])
        ordered.append((profile_id, position, identity))
    return ordered


async def save(batch_id, *, profile_id, auto_switch, backup_profile_ids, client=None):
    """Persist the batch's account configuration. No task is created, no clip
    is dispatched and no scheduler call is made here."""
    primary = str(profile_id or '').strip()
    if not primary:
        raise VidsTaskError('Hãy chọn tài khoản Google Vids chính.', 'VIDS_ACCOUNT_PRIMARY_REQUIRED', 400)
    backup_ids = [str(value or '').strip() for value in (backup_profile_ids or [])]
    if any(not value for value in backup_ids):
        raise VidsTaskError('Tài khoản dự phòng không hợp lệ.', 'VIDS_ACCOUNT_BACKUP_UNKNOWN', 400)
    _validate_ids(primary, backup_ids)
    auto = bool(auto_switch)
    async with schema._db_lock:
        db = await schema.get_db()
        batch, current = await _stored(db, batch_id)
    stored_backups = [row['profile_id'] for row in current['backups']]
    # A successful switch may leave the toggle ON with no backup left (the
    # promoted primary consumed the list). Reloading/saving that exact state
    # must stay valid; turning the toggle ON from any other state still
    # requires a backup and is never silently turned off.
    if auto and not backup_ids and not (current['auto_switch'] and not stored_backups):
        raise VidsTaskError('Bật tự đổi khi hết quota cần ít nhất một tài khoản dự phòng.',
                            'VIDS_ACCOUNT_BACKUP_REQUIRED', 400)
    if (primary == (current['profile_id'] or '') and auto == current['auto_switch']
            and backup_ids == stored_backups):
        return await detail(batch_id, client)
    needs_lab = bool(backup_ids or auto or primary != (current['profile_id'] or ''))
    ordered = []
    if needs_lab:
        lab = await _lab_accounts(client)
        if not lab['available']:
            raise VidsTaskError('Không đọc được danh sách tài khoản Google Vids trên LAB: '
                                + str(lab['error']), 'VIDS_ACCOUNT_LAB_UNAVAILABLE', 503)
        profiles = _index(lab['profiles'])
        primary_profile = profiles.get(primary)
        if not primary_profile:
            raise VidsTaskError('Tài khoản chính không tồn tại trên LAB.',
                                'VIDS_ACCOUNT_PRIMARY_UNKNOWN', 400)
        if not _usable(primary_profile):
            raise VidsTaskError('Tài khoản chính đang bị tắt trên LAB.',
                                'VIDS_ACCOUNT_PRIMARY_DISABLED', 400)
        ordered = _ordered_backups(profiles, identity_of(primary_profile), backup_ids)
    async with transaction() as db:
        _, inside = await _stored(db, batch_id)
        if primary != (inside['profile_id'] or ''):
            await db.execute("""UPDATE production_input_batch
                SET vids_profile_id=?, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?""",
                (primary, batch_id))
        await db.execute("""INSERT INTO production_vids_batch_setting (batch_id,max_workers,auto_switch_on_quota)
            VALUES (?,?,?) ON CONFLICT(batch_id) DO UPDATE SET auto_switch_on_quota=excluded.auto_switch_on_quota,
            updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')""",
            (batch_id, await get_max_workers(db, batch_id), int(auto)))
        await db.execute('DELETE FROM production_vids_batch_account WHERE batch_id=?', (batch_id,))
        for backup_id, position, identity in ordered:
            await db.execute("""INSERT INTO production_vids_batch_account
                (batch_id,profile_id,position,identity_email,identity_name,identity_status)
                VALUES (?,?,?,?,?,?)""",
                (batch_id, backup_id, position, identity['email'], identity['name'], identity['status']))
    return await detail(batch_id, client)
