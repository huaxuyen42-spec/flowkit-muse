"""Reserve an account ahead of HTTP, then poll without replaying a submit."""
import hashlib
import json
import re
from uuid import uuid4

import httpx

from agent.db import production_phased as phased, production_retarget, schema
from agent.db.production import _get_job, _one, _rows
from agent.db.production_management import cleanup_pending
from agent.db.production_phased_pause import is_paused
from agent.db.production_workflow import _mapping, _new_attempt, _update, transaction
from agent.services import muse_image
from agent.services.muse_client import MuseGatewayError
from agent.services.production_assets import blocking, confined, job_dir


async def migrate(db):
    await db.executescript('''CREATE TABLE IF NOT EXISTS production_muse_image_task (
        attempt_id TEXT PRIMARY KEY REFERENCES production_attempt(id) ON DELETE CASCADE,
        job_id TEXT NOT NULL REFERENCES production_job(id) ON DELETE CASCADE,
        batch_id TEXT NOT NULL REFERENCES production_input_batch(id) ON DELETE CASCADE,
        account_id TEXT NOT NULL, idempotency_key TEXT UNIQUE NOT NULL, fingerprint TEXT NOT NULL,
        gateway_task_id TEXT UNIQUE, status TEXT NOT NULL
            CHECK(status IN ('PENDING','SUBMITTED','UNKNOWN','COMPLETED','FAILED')),
        sent INTEGER CHECK(sent IN (0,1)), error_code TEXT,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    );
    CREATE UNIQUE INDEX IF NOT EXISTS production_muse_image_busy_account
        ON production_muse_image_task(account_id) WHERE status IN ('PENDING','SUBMITTED','UNKNOWN');''')


async def busy(db):
    return {r['account_id'] for r in await _rows(db, """SELECT account_id FROM production_muse_image_task
        WHERE status IN ('PENDING','SUBMITTED','UNKNOWN')""")}


def read_references(job, kol_enabled):
    result = []
    for role in (('KOL', 'REF_A') if kol_enabled else ('REF_A',)):
        refs = [r for r in job['references'] if r['reference_role'] == role]
        if len(refs) != 1:
            raise ValueError('Missing reference')
        ref = refs[0]
        meta = ref['metadata']
        path = confined(job['id'], ref['local_path'])
        if (not meta.get('local_verified') or meta.get('content_type') not in {'image/jpeg', 'image/png', 'image/webp'}
                or not 0 < path.stat().st_size <= muse_image.MAX_IMAGE_BYTES):
            raise ValueError('Invalid reference')
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != meta.get('sha256'):
            raise ValueError('Changed reference')
        result.append((role, meta['content_type'], raw))
    return result


async def reserve(batch_id, job_id, accounts):
    async with transaction() as db:
        batch = await _one(db, 'SELECT * FROM production_input_batch WHERE id=?', (batch_id,))
        if not batch or batch['image_engine'] != 'MUSE' or await is_paused(db, batch_id, 'image'):
            return None
        await production_retarget.require_unlocked(db, batch_id)
        item, job = await phased._phased_job(db, batch_id, job_id)
        if (not item or job['status'] != 'GENERATING_IMAGE' or job['execution_target'] != 'IMAGE'
                or job['attempts'] or job.get('archived_at')):
            return None
        occupied = await busy(db)
        occupied.update(r['account_id'] for r in await _rows(db, """SELECT account_id FROM production_muse_task
            WHERE status IN ('PENDING','SUBMITTED')"""))
        selected = await _rows(db, 'SELECT account_id FROM production_muse_batch_account WHERE batch_id=? ORDER BY position', (batch_id,))
        aid = next((r['account_id'] for r in selected if r['account_id'] in accounts and r['account_id'] not in occupied), None)
        if not aid:
            return None
        try:
            refs = await blocking(read_references, job, batch['kol_enabled'])
        except (OSError, ValueError, TypeError):
            await _update(db, 'production_job', job_id, status='FAILED', error='Ảnh tham chiếu Muse không hợp lệ.')
            return None
        if not await _mapping(db, job, {c['id']: c['prompt'] for c in job['clips']}):
            raise phased.PhasedError('Không tạo được mapping ảnh Muse.')
        asset = str(uuid4())
        await db.execute("INSERT INTO production_asset(id,job_id,kind,status) VALUES (?,?,'GENERATED_IMAGE','PENDING')", (asset, job_id))
        attempt = await _new_attempt(db, job_id, 'GENERATING_IMAGE', output_asset_id=asset)
        await _update(db, 'production_attempt', attempt, image_engine='MUSE')
        fingerprint = hashlib.sha256(json.dumps([aid, job['image_prompt'], [(role, mime, hashlib.sha256(data).hexdigest())
                                                                           for role, mime, data in refs]]).encode()).hexdigest()
        key = f'flowkit-image-{attempt}'
        await db.execute('''INSERT INTO production_muse_image_task(attempt_id,job_id,batch_id,account_id,idempotency_key,fingerprint,status)
                            VALUES (?,?,?,?,?,?,'PENDING')''', (attempt, job_id, batch_id, aid, key, fingerprint))
        row = await _one(db, 'SELECT * FROM production_muse_image_task WHERE attempt_id=?', (attempt,))
        return row, job['image_prompt'], refs


async def observe(client, task, payload):
    if (not isinstance(payload, dict) or payload.get('account_id') != task['account_id']
            or not re.fullmatch(r'task_[a-f0-9]{20}', str(payload.get('id')))
            or (task['gateway_task_id'] and payload['id'] != task['gateway_task_id'])):
        raise ValueError('Wrong gateway task identity')
    remote = payload.get('status')
    sent = payload.get('sent')
    code = payload.get('error_code')
    status = 'SUBMITTED'
    output = None
    if remote == 'failed':
        status = 'FAILED' if (sent is False and code in ('NOT_SENT', 'AUTH')) or code == 'MODEL_REFUSED' else 'UNKNOWN'
    elif remote == 'completed' and sent is True:
        try:
            result = payload['result']
            output = await blocking(muse_image.normalize, await muse_image.download(client, result), result)
            status = 'COMPLETED'
        except (OSError, ValueError, TypeError, KeyError, AttributeError, MuseGatewayError, httpx.TransportError):
            code = 'RESULT_UNVERIFIED'
    elif remote not in ('queued', 'processing'):
        raise ValueError('Unknown gateway task status')

    async with transaction() as db:
        current = await _one(db, 'SELECT * FROM production_muse_image_task WHERE attempt_id=?', (task['attempt_id'],))
        if not current or current['status'] in ('COMPLETED', 'FAILED') or await cleanup_pending(db, task['job_id']):
            return
        if current['gateway_task_id'] not in (None, payload['id']):
            raise ValueError('Gateway task changed during poll')
        if current['sent'] == 1 and sent is not True:
            return  # An older response cannot negate durable send evidence.
        await db.execute('''UPDATE production_muse_image_task SET status=?,gateway_task_id=?,sent=?,error_code=?
            WHERE attempt_id=?''', (status, payload['id'], int(sent) if type(sent) is bool else None, code, task['attempt_id']))
        attempt = await _one(db, 'SELECT * FROM production_attempt WHERE id=?', (task['attempt_id'],))
        if status == 'UNKNOWN':
            await _update(db, 'production_attempt', attempt['id'], status='FAILED')
            if await _one(db, 'SELECT 1 FROM production_job WHERE id=? AND generated_image_asset_id IS NULL', (task['job_id'],)):
                await _update(db, 'production_job', task['job_id'], status='FAILED', error='Chưa xác định kết quả ảnh Muse.')
        if status == 'FAILED':
            await _update(db, 'production_attempt', attempt['id'], status='FAILED')
            await _update(db, 'production_asset', attempt['output_asset_id'], status='FAILED')
            if not attempt['superseded_by_attempt_id']:
                await _update(db, 'production_job', task['job_id'], status='FAILED', error='Muse không tạo ảnh.')
        if not output:
            return
        job = await _get_job(db, task['job_id'])
        path = confined(job['id'], job_dir(job['id']) / 'generated' / (attempt['output_asset_id'] + '.png'))
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix('.part')
        raw, meta = output
        try:
            part.write_bytes(raw)
            part.replace(path)
        finally:
            part.unlink(missing_ok=True)
        await _update(db, 'production_asset', attempt['output_asset_id'], status='COMPLETED', local_path=str(path), metadata=json.dumps(meta))
        await _update(db, 'production_attempt', attempt['id'], status='COMPLETED')
        if not job['approved_image_asset_id'] and not job['generated_image_asset_id'] and not attempt['superseded_by_attempt_id']:
            await _update(db, 'production_job', job['id'], status='DRAFT', boundary_state='IMAGE_READY',
                          generated_image_asset_id=attempt['output_asset_id'], error=None)


async def tick(client=None):
    client = client or muse_image.gateway()
    async with schema._db_lock:
        db = await schema.get_db()
        tasks = await _rows(db, "SELECT * FROM production_muse_image_task WHERE status IN ('PENDING','SUBMITTED','UNKNOWN')")
        queued = await _rows(db, """SELECT b.id AS batch_id,j.id AS job_id FROM production_input_batch b
            JOIN production_input_batch_item i ON i.input_batch_id=b.id JOIN production_job j ON j.id=i.job_id
            WHERE b.image_engine='MUSE' AND j.status='GENERATING_IMAGE' AND j.execution_target='IMAGE'
            AND NOT EXISTS(SELECT 1 FROM production_attempt a WHERE a.job_id=j.id)
            ORDER BY b.created_at,i.position""")
    for task in tasks:
        try:
            await observe(client, task, await muse_image.poll(client, task))
        except (MuseGatewayError, ValueError):
            # A missing or ambiguous receipt cannot license another POST.
            async with transaction() as db:
                cursor = await db.execute("UPDATE production_muse_image_task SET status='UNKNOWN',error_code='RECEIPT_UNCONFIRMED' WHERE attempt_id=? AND status='PENDING'",
                                          (task['attempt_id'],))
                if cursor.rowcount:
                    await _update(db, 'production_attempt', task['attempt_id'], status='FAILED')
                    await _update(db, 'production_job', task['job_id'], status='FAILED', error='Chưa xác định kết quả ảnh Muse.')
    if not queued:
        return
    from agent.db.production_muse_scheduler import _quota_of, _account_states
    from agent.services import muse_scheduler as rules
    pool = await client.accounts()
    async with schema._db_lock:
        state = await _account_states(await schema.get_db(), [a['id'] for a in pool])
    now = rules.utcnow()
    accounts = set()
    for account in pool:
        aid = account['id']
        entry = state.get(aid) or {}
        cooldown = rules.parse_time(entry.get('cooldown_until'))
        if (account.get('enabled') and account.get('ok') is not False and account.get('essential_ok') is not False
                and not account.get('busy')
                and not entry.get('blocked_reason') and not (cooldown and cooldown > now)
                and rules.quota_rank(_quota_of(entry, account)) is not None):
            accounts.add(aid)
    for row in queued:
        try:
            claim = await reserve(row['batch_id'], row['job_id'], accounts)
        except phased.PhasedError:
            continue
        if not claim:
            continue
        task, prompt, refs = claim
        # Pause may have been saved while reading references or reserving the slot.
        async with transaction() as db:
            attempt = await _one(db, 'SELECT output_asset_id FROM production_attempt WHERE id=?', (task['attempt_id'],))
            if not attempt:
                continue
            if await is_paused(db, task['batch_id'], 'image') or await cleanup_pending(db, task['job_id']):
                await db.execute('DELETE FROM production_muse_image_task WHERE attempt_id=?', (task['attempt_id'],))
                await db.execute('DELETE FROM production_attempt WHERE id=?', (task['attempt_id'],))
                await db.execute('DELETE FROM production_asset WHERE id=?', (attempt['output_asset_id'],))
                continue
        try:
            payload = await muse_image.submit(client, account_id=task['account_id'], prompt=prompt,
                                              references=refs, key=task['idempotency_key'])
            await observe(client, task, payload)
        except (MuseGatewayError, ValueError):
            # Poll-by-key on the next tick; never resend after a lost acknowledgement.
            continue
