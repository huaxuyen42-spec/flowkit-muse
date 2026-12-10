"""PHASED video-only policy on cleanup-v2. Product/image owners survive."""
import shutil
from collections import defaultdict
from uuid import UUID, uuid4

from agent.db import production, production_cleanup as repo, schema
from agent.db.production_management import assert_not_cleaning
from agent.db.production_phased import PhasedError
from agent.services import production_lifecycle as lifecycle
from agent.services import production_cleanup_preview as preview
from agent.services.production_cleanup_scoped import fingerprint, reject
from agent.services.production_cleanup import _public_run

POLICY = 'phased-video-reset-v1'


async def _jobs(db, batch_id):
    batch = await production._one(db, 'SELECT * FROM production_input_batch WHERE id=?', (batch_id,))
    if not batch:
        raise PhasedError('Không tìm thấy lô.', 404)
    if batch['review_mode'] != 'PHASED':
        raise PhasedError('Chỉ lô PHASED mới được xóa Job video.', 400)
    rows = await production._rows(db, '''SELECT job_id FROM production_input_batch_item
        WHERE input_batch_id=? AND job_id IS NOT NULL ORDER BY position''', (batch_id,))
    jobs = []
    for row in rows:
        job = await production._get_job(db, row['job_id'])
        if not job or job['review_mode'] != 'PHASED':
            raise PhasedError('Quan hệ sản phẩm của lô không hợp lệ.')
        # Never expand scope into another batch, even with legacy shared owners.
        other = await production._one(db, '''SELECT 1 FROM production_input_batch_item
            WHERE job_id=? AND input_batch_id<>?''', (job['id'], batch_id))
        if other:
            raise PhasedError('Sản phẩm dùng chung với lô khác; chưa thể reset riêng.')
        pristine = job['status'] == 'DRAFT' and job['current_stage'] == 'DRAFT' and not job.get('boundary_state')
        if (not pristine and job['execution_target'] in ('CLIPS', 'FINAL')) or any(
                a['stage'] in ('GENERATING_CLIPS', 'FINALIZING') for a in job['attempts']):
            await assert_not_cleaning(db, job['id'])
            jobs.append(job)
    return jobs


async def _references(db):
    refs = defaultdict(set)
    for table in ('production_asset', 'production_input_asset', 'production_preset_asset', 'production_retained_final'):
        for row in await production._rows(db, f'SELECT id,local_path FROM {table} WHERE local_path IS NOT NULL'):
            try:
                refs[preview._key(row['local_path'])].add((table, row['id']))
            except (OSError, ValueError, RuntimeError):
                # Unresolvable ownership means no physical deletion, not failed reset.
                return None
    return refs


def _files(jobs, refs):
    root = repo._roots()['production'].absolute()
    result = []
    for job in jobs:
        row = dict(job_id=job['id'], candidates=[], exclusions=[])
        for asset in job['assets']:
            if asset['kind'] != 'CLIP' or not asset.get('local_path'):
                continue
            try:
                if refs is None:
                    raise ValueError('OWNERSHIP_UNRESOLVED')
                path, relative, info = preview._file(root, job['id'], asset['local_path'], refs, ('production_asset', asset['id']))
                digest = preview._hash(path)
                if preview._identity(info) != preview._identity(path.stat()):
                    raise ValueError('FILE_CHANGED')
                row['candidates'].append(dict(asset_id=asset['id'], relative_path=job['id']+'/'+relative,
                    expected_root='production', size_bytes=info.st_size, sha256=digest,
                    identity=preview._identity(info)))
            except (OSError, ValueError, RuntimeError) as exc:
                row['exclusions'].append(dict(asset_id=asset['id'], reason=getattr(exc, 'code', str(exc) or 'OWNERSHIP_UNVERIFIED')))
        # No directory sweep deletion: report concrete unowned/video staging files.
        known = {preview._key(a['local_path']) for a in job['assets'] if a.get('local_path')}
        try:
            preview._no_links(root / job['id'])
            for folder in ('clips', 'final'):
                directory = root / job['id'] / folder
                if not directory.exists():
                    continue
                preview._no_links(directory)
                for path in directory.iterdir():
                    if preview._key(path) not in known:
                        row['exclusions'].append(dict(relative_path=job['id']+'/'+folder+'/'+path.name, reason='UNOWNED_OR_LIVE_TEMP_FILE_PRESERVED'))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RuntimeError):
            row['exclusions'].append(dict(relative_path=job['id'], reason='VIDEO_TEMP_INVENTORY_UNVERIFIED'))
        result.append(row)
    return result


async def prepare(batch_id, key):
    try:
        key = str(UUID(key))
    except (ValueError, TypeError, AttributeError):
        raise PhasedError('Idempotency-Key phải là UUID.', 400) from None
    async with schema._db_lock:
        db = await schema.get_db()
        try:
            await db.execute('BEGIN IMMEDIATE')
            existing = await repo.get_run_with_db(db, key)
            if existing:
                if existing['policy_snapshot'].get('policy_id') != POLICY or existing['policy_snapshot']['batch_id'] != batch_id:
                    raise PhasedError('Idempotency-Key đã dùng cho thao tác khác.')
                await db.rollback()
                return _public_run(existing)
            jobs = await _jobs(db, batch_id)
            rows = _files(jobs, await _references(db))
            history = []
            for job in jobs:
                attempts = [a for a in job['attempts'] if a['stage'] in ('GENERATING_CLIPS', 'FINALIZING')]
                requests = {a['request_id'] for a in attempts if a.get('request_id')}
                requests.update(c['current_request_id'] for c in job['clips'] if c.get('current_request_id'))
                # Catch legacy video queue rows not attached to an attempt.
                scenes = [c['flowkit_scene_id'] for c in job['clips'] if c.get('flowkit_scene_id')]
                for sid in scenes:
                    if await production._one(db, 'SELECT 1 FROM production_clip WHERE flowkit_scene_id=? AND job_id<>?', (sid,job['id'])):
                        raise PhasedError('Cảnh dùng chung với sản phẩm khác; không thể reset riêng.')
                    requests.update(r['id'] for r in await production._rows(db, '''SELECT id FROM request WHERE scene_id=?
                        AND type IN ('GENERATE_VIDEO','REGENERATE_VIDEO','GENERATE_VIDEO_REFS','UPSCALE_VIDEO')''', (sid,)))
                for rid in requests:
                    shared = await production._one(db, '''SELECT 1 FROM production_attempt WHERE request_id=?
                        AND (job_id<>? OR stage NOT IN ('GENERATING_CLIPS','FINALIZING'))
                        UNION SELECT 1 FROM production_clip WHERE current_request_id=? AND job_id<>?''', (rid, job['id'], rid, job['id']))
                    if shared:
                        raise PhasedError('Video request dùng chung; không thể xóa mà giữ nguyên lô khác.')
                history.append(dict(job_id=job['id'], request_ids=sorted(requests),
                    attempt_ids=[a['id'] for a in attempts], clip_ids=[c['id'] for c in job['clips']],
                    asset_ids=[a['id'] for a in job['assets'] if a['kind']=='CLIP' or
                        (a['kind']=='FINAL_VIDEO' and a['status']!='COMPLETED')]))
            policy = dict(policy_id=POLICY, name='PHASED video reset', batch_id=batch_id, history=history,
                preview=dict(scope=dict(job_ids=[j['id'] for j in jobs]), jobs=rows))
            items = []
            for row in rows:
                for file in row['candidates']:
                    items.append(dict(owner_type='PRODUCTION_JOB', owner_id=row['job_id'], record_type='production_asset',
                        record_id=file['asset_id'], relative_path=file['relative_path'], expected_root='production',
                        reason_code='SCOPED_JOB_FILE', decision='CANDIDATE', observed_size=file['size_bytes'],
                        observed_sha256=file['sha256'], observed_mtime_ns=file['identity'][3], source_updated_at=None,
                        source_evidence=dict(candidate_class='SCOPED_JOB_FILE', file=file)))
            fp = fingerprint(policy, items)
            now = repo._now()
            await db.execute('''INSERT INTO production_cleanup_run
                (id,idempotency_key,request_fingerprint,lifecycle,policy_snapshot,scan_started_at,scan_completed_at,candidate_fingerprint,candidate_count,candidate_bytes)
                VALUES(?,?,?,'READY',?,?,?,?,?,?)''', (key,key,repo._sha(dict(policy=POLICY,batch_id=batch_id)),repo._canonical(policy),now,now,fp,len(items),sum(i['observed_size'] for i in items)))
            fields = ('owner_type','owner_id','record_type','record_id','relative_path','expected_root','reason_code','decision','observed_size','observed_sha256','observed_mtime_ns','source_updated_at')
            for n, item in enumerate(items, 1):
                await db.execute('''INSERT INTO production_cleanup_item
                    (id,run_id,position,owner_type,owner_id,record_type,record_id,relative_path,expected_root,reason_code,decision,
                    observed_size,observed_sha256,observed_mtime_ns,source_updated_at,source_evidence)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''', (str(uuid4()),key,n,*[item[k] for k in fields],repo._canonical(item['source_evidence'])))
            # Fences and READY intent commit together, before any unlink/reset.
            await fence(db, await repo.get_run_with_db(db, key))
            await db.commit()
            return _public_run(await repo.get_run_with_db(db, key))
        except BaseException:
            await db.rollback()
            raise


async def fence(db, run):
    for job in run['policy_snapshot']['history']:
        for kind, field in [('REQUEST','request_ids'),('ATTEMPT','attempt_ids'),('CLIP','clip_ids'),('ASSET','asset_ids')]:
            for identity in job[field]:
                await lifecycle.remember(db, kind, identity, run['id'])


async def validate(db, run, *, initial=False):
    policy = run['policy_snapshot']
    if fingerprint(policy, run['items']) != run['candidate_fingerprint']:
        reject('PERSISTED_EVIDENCE_CHANGED')
    batch = await production._one(db, 'SELECT review_mode FROM production_input_batch WHERE id=?', (policy['batch_id'],))
    if not batch or batch['review_mode'] != 'PHASED':
        reject('SCOPE_NOT_FOUND')
    rows = {r['job_id']:r for r in policy['preview']['jobs']}
    for job in policy['history']:
        member = await production._one(db, 'SELECT 1 FROM production_input_batch_item WHERE input_batch_id=? AND job_id=?', (policy['batch_id'],job['job_id']))
        if not member:
            reject('SCOPE_CHANGED')
    refs = await _references(db)
    current = {}
    for jid, row in rows.items():
        candidates = []
        for f in row['candidates']:
            asset = await production._one(db, "SELECT * FROM production_asset WHERE id=? AND job_id=? AND kind='CLIP'", (f['asset_id'],jid))
            if not asset or refs is None:
                continue
            try:
                path, _, info = preview._file(repo._roots()['production'].absolute(),jid,asset['local_path'],refs,('production_asset',asset['id']))
                if preview._identity(info)==f['identity'] and preview._hash(path)==f['sha256']:
                    candidates.append(f)
            except (OSError, ValueError, RuntimeError):
                pass
        current[jid] = dict(candidates=candidates)
    return current


async def mark_asset(db, item, run_id, state):
    # IDs are fenced; rows are removed atomically at finish, never downloaded again.
    return


async def finish(db, run_id, receipt):
    run = await repo.get_run_with_db(db, run_id)
    await validate(db, run)
    policy = run['policy_snapshot']
    residual = [dict(job_id=r['job_id'], **e) for r in policy['preview']['jobs'] for e in r['exclusions']]
    residual.extend(dict(relative_path=i['relative_path'],reason=i['error_code'] or i['result_status'])
        for i in run['items'] if i['result_status'] not in ('DELETED','ALREADY_ABSENT'))
    for old in policy['history']:
        jid = old['job_id']
        job = await production._get_job(db, jid)
        clips = job['clips']
        # Published Finals stay in Video hoàn thành as detached, immutable assets.
        for asset in job['assets']:
            if asset['kind']=='FINAL_VIDEO':
                meta = dict(asset['metadata'])
                path = asset.get('local_path')
                if path and asset['status']=='COMPLETED' and meta.get('download_status')=='COMPLETED' and not asset['metadata'].get('video_reset_retained'):
                    from agent.services.production_assets import confined
                    source = confined(jid, path)
                    target = confined(jid, source.with_name('retained-'+asset['id']+'.mp4'))
                    # Independent immutable name: next Final may reuse final.mp4.
                    if source.is_file():
                        if target.exists():
                            preview._no_links(target)
                        else:
                            staging = target.with_name(target.name+'.'+str(uuid4())+'.part')
                            try:
                                with source.open('rb') as incoming, staging.open('xb') as outgoing:
                                    shutil.copyfileobj(incoming, outgoing)
                                if preview._hash(source) != preview._hash(staging):
                                    raise PhasedError('Chưa xác nhận bảo toàn Final MP4; video reset chưa hoàn tất.')
                                staging.replace(target)
                            finally:
                                staging.unlink(missing_ok=True)
                        if preview._hash(source) != preview._hash(target):
                            raise PhasedError('Chưa xác nhận bảo toàn Final MP4; video reset chưa hoàn tất.')
                        path = str(target)
                        meta['video_reset_retained'] = True
                    else:
                        residual.append(dict(asset_id=asset['id'], reason='FINAL_FILE_MISSING'))
                await db.execute('UPDATE production_asset SET metadata=?,local_path=? WHERE id=?', (repo._canonical(meta),path,asset['id']))
        await db.execute('UPDATE production_job SET final_video_asset_id=NULL WHERE id=?', (jid,))
        await db.execute("DELETE FROM production_media_review WHERE job_id=? AND kind='CLIP'", (jid,))
        await db.execute("DELETE FROM production_attempt WHERE job_id=? AND stage IN ('GENERATING_CLIPS','FINALIZING')", (jid,))
        await db.execute('UPDATE production_clip SET output_asset_id=NULL,current_request_id=NULL WHERE job_id=?', (jid,))
        await db.execute("DELETE FROM production_asset WHERE job_id=? AND kind='CLIP'", (jid,))
        await db.execute("DELETE FROM production_asset WHERE job_id=? AND kind='FINAL_VIDEO' AND status<>'COMPLETED' AND id NOT IN (SELECT final_asset_id FROM production_delivery)", (jid,))
        await db.execute('DELETE FROM production_clip WHERE job_id=?', (jid,))
        for rid in old['request_ids']:
            await db.execute('DELETE FROM request WHERE id=?', (rid,))
        for clip in clips:
            await db.execute('''INSERT INTO production_clip(id,job_id,position,prompt,effective_prompt,flowkit_scene_id)
                VALUES(?,?,?,?,?,?)''', (str(uuid4()),jid,clip['position'],clip['prompt'],clip['effective_prompt'],clip['flowkit_scene_id']))
            # Image fields and original scenes remain for image history; only video outputs reset.
            sid = clip['flowkit_scene_id']
            if sid:
                shared = await production._one(db, 'SELECT 1 FROM production_clip WHERE flowkit_scene_id=? AND job_id<>?', (sid,jid))
                if not shared:
                    await db.execute('''UPDATE scene SET horizontal_video_url=NULL,horizontal_video_media_id=NULL,horizontal_video_status='PENDING',
                        vertical_video_url=NULL,vertical_video_media_id=NULL,vertical_video_status='PENDING',
                        horizontal_upscale_url=NULL,horizontal_upscale_media_id=NULL,horizontal_upscale_status='PENDING',
                        vertical_upscale_url=NULL,vertical_upscale_media_id=NULL,vertical_upscale_status='PENDING' WHERE id=?''', (sid,))
        await db.execute("UPDATE production_job SET execution_target='IMAGE',status='DRAFT',current_stage='GENERATING_IMAGE',boundary_state='IMAGE_READY',error=NULL,updated_at=? WHERE id=?", (repo._now(),jid))
        # Old execution queues may not re-arm this surviving product record.
        queues = await production._rows(db, '''SELECT i.batch_id FROM production_batch_item i
            JOIN production_batch b ON b.id=i.batch_id WHERE i.job_id=? AND b.target<>'IMAGE' ''', (jid,))
        for queue in queues:
            await lifecycle.remember(db, 'EXECUTION_ITEM', queue['batch_id']+':'+jid, run_id, dict(batch_id=queue['batch_id'], job_id=jid))
            await db.execute('DELETE FROM production_batch_item WHERE batch_id=? AND job_id=?', (queue['batch_id'],jid))
    # Do not change persisted ON/OFF, interval, max attempts, or either Pause lane.
    await db.execute('UPDATE production_auto_retry SET video_submitted_at=NULL WHERE batch_id=?', (policy['batch_id'],))
    receipt.update(management_complete=True, deleted_video_jobs=len(policy['history']),
        batch_id=policy['batch_id'], residual_files=residual)
    return True


async def delete(batch_id, key):
    from agent.services.production_cleanup_execution import execute_run
    run = await prepare(batch_id, key)
    return await execute_run(run['id'], candidate_fingerprint=run['candidate_fingerprint'])
