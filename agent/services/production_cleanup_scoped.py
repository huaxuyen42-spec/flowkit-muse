"""Completed-intermediate policy adapter for the existing cleanup run/executor.

No deletion entry point here. Planning persists existing run/item tables; execution
uses the existing claims, unlink primitive, per-file receipts and retry lifecycle.
"""
import copy
import json
from uuid import UUID, uuid4

from agent.db import production, production_cleanup as repo, schema
from agent.services import production_cleanup_preview as preview
from agent.services.production_cleanup import _public_run
from agent.services.production_assets import blocking

POLICY = 'completed-intermediates-execution-v1'


def reject(code='SCOPED_PREVIEW_CHANGED'):
    raise repo.CleanupValidationError('Phạm vi hoặc bằng chứng an toàn đã thay đổi. Cần xem trước lại; không tự gửi lại.', 409, code)


def job_guard(job):
    value = copy.deepcopy(job)
    def clean(obj):
        if isinstance(obj, dict):
            obj.pop('file_url', None)
            obj.pop('local_cleanup', None)
            for child in obj.values(): clean(child)
        elif isinstance(obj, list):
            for child in obj: clean(child)
    clean(value)
    return repo._sha(value)


def fingerprint(policy, items):
    fields = ('owner_type','owner_id','record_type','record_id','relative_path','expected_root','reason_code',
              'decision','observed_size','observed_sha256','observed_mtime_ns','source_updated_at','source_evidence')
    return repo._sha({'policy':policy,'items':[{k:i.get(k) for k in fields} for i in items]})


def accepted(result):
    if (not result['coverage_complete'] or (not result['jobs'] and not result.get('scope',{}).get('input_batch_ids')) or
            any(j['decision'] != 'ELIGIBLE' for j in result['jobs'])):
        reject('SCOPE_NOT_FULLY_ELIGIBLE')


def policy_handler(run):
    value=run['policy_snapshot'].get('policy_id')
    if value=='phased-video-reset-v1':
        from agent.services import production_video_reset
        return production_video_reset
    if value=='unified-job-cleanup-v2':
        from agent.services import production_cleanup_universal
        return production_cleanup_universal
    if value=='unified-job-cleanup-v1':
        from agent.services import production_cleanup_unified
        return production_cleanup_unified
    if value==POLICY:
        import sys
        return sys.modules[__name__]
    return None


async def prepare(scope, confirmed, key, *, manage_jobs=False):
    from agent.services import production_cleanup_universal as unified
    policy_id=unified.POLICY if manage_jobs else POLICY
    try: key = str(UUID(key))
    except (ValueError, TypeError): reject('IDEMPOTENCY_KEY_REQUIRED')
    intent = repo._sha(dict(scope=scope, preview_fingerprint=confirmed, policy=policy_id))
    async with schema._db_lock:
        db = await schema.get_db()
        existing = await repo._one(db,'SELECT id,request_fingerprint FROM production_cleanup_run WHERE idempotency_key=?',(key,))
        if existing:
            if existing['request_fingerprint'] != intent: reject('IDEMPOTENCY_CONFLICT')
            return _public_run(await repo.get_run_with_db(db,existing['id']))
    result = await (unified.preview_scope(scope) if manage_jobs else preview.preview_scope(scope))
    if result['fingerprint'] != confirmed: reject()
    accepted(result)
    if not manage_jobs and not result['summary']['candidate_bytes']: reject('NO_CANDIDATES')
    async with schema._db_lock:
        db = await schema.get_db()
        try:
            await db.execute('BEGIN IMMEDIATE')
            existing = await repo._one(db,'SELECT id,request_fingerprint FROM production_cleanup_run WHERE idempotency_key=?',(key,))
            if existing:
                if existing['request_fingerprint'] != intent: reject('IDEMPOTENCY_CONFLICT')
                await db.rollback()
                return _public_run(await repo.get_run_with_db(db,existing['id']))
            if manage_jobs:
                snapshot,jobs,refs,guard,batch=await unified.snapshot(db,scope)
                snapshot=await blocking(unified.inspect_files,snapshot,jobs,refs,batch)
                checked=snapshot['jobs']
                if snapshot['scope']!=result['scope'] or checked!=result['jobs'] or snapshot.get('batch_files')!=result.get('batch_files'): reject()
                # Bind confirmation to all DB relationships, including changes that
                # leave the visible file list identical between scan and transaction.
                unsigned={k:v for k,v in result.items() if k!='fingerprint'}
                if repo._sha({'result':unsigned,'guard':guard})!=confirmed: reject()
            else:
                snapshot,jobs,refs,_ = await preview.snapshot_with_db(db,scope)
                if snapshot['scope'] != result['scope'] or not snapshot['coverage_complete'] or not all(j.get('_verify_files') for j in snapshot['jobs']): reject()
                checked = [await blocking(preview._inspect_files,job,refs) for job in jobs]
                if checked != result['jobs']: reject()
            candidate_class='SCOPED_JOB_FILE' if manage_jobs else 'COMPLETED_INTERMEDIATE'
            policy = dict(policy_id=policy_id,name='Unified job cleanup' if manage_jobs else 'Completed-job intermediates only',description='Explicit scoped cleanup; preserve finals and required history.',
                enabled_candidate_classes=[candidate_class],minimum_ages={candidate_class:0},
                scope=scope,preview=result,job_guards={j['id']:job_guard(j) for j in jobs})
            if manage_jobs:
                policy['state_guard']=guard
                policy['history']=[dict(job_id=j['id'],status=j['status'],flowkit_video_id=j['flowkit_video_id'],
                    attempts=[{k:a.get(k) for k in ('id','stage','status','request_id','external_operation_id','output_asset_id','dispatched_at','canonical_at')} for a in j['attempts']],
                     assets=[{k:a.get(k) for k in ('id','kind','status','flow_media_id')} for a in j['assets']]) for j in jobs]
                if policy_id == 'unified-job-cleanup-v2':
                    policy['history']=[dict(job_id=j['id']) for j in jobs]
                    policy['description']='Explicit local deletion; retain verified Final MP4 and access metadata only.'
            items=[]
            for job in checked:
                for file in job['candidates']:
                    items.append(dict(owner_type='PRODUCTION_JOB',owner_id=job['job_id'],record_type=file.get('record_type','production_asset' if file['asset_id'] else None),
                        record_id=file['asset_id'],relative_path=file['relative_path'],expected_root=file.get('expected_root','production'),reason_code=candidate_class,
                        decision='CANDIDATE',observed_size=file['size_bytes'],observed_sha256=file['sha256'],observed_mtime_ns=file['identity'][3],source_updated_at=None,
                         source_evidence={'candidate_class':candidate_class,'file':file}))
            for file in result.get('batch_files',[]):
                items.append(dict(owner_type='PRODUCTION_INPUT_BATCH',owner_id=file['owner_id'],record_type=file.get('record_type'),record_id=file['asset_id'],
                    relative_path=file['relative_path'],expected_root=file['expected_root'],reason_code=candidate_class,decision='CANDIDATE',observed_size=file['size_bytes'],
                    observed_sha256=file['sha256'],observed_mtime_ns=file['identity'][3],source_updated_at=None,source_evidence={'candidate_class':candidate_class,'file':file}))
            fp=fingerprint(policy,items); now=repo._now()
            await db.execute('''INSERT INTO production_cleanup_run
                (id,idempotency_key,request_fingerprint,lifecycle,policy_snapshot,scan_started_at,scan_completed_at,candidate_fingerprint,candidate_count,candidate_bytes)
                VALUES(?,?,?,'READY',?,?,?,?,?,?)''',(key,key,intent,repo._canonical(policy),now,now,fp,len(items),sum(i['observed_size'] for i in items)))
            for n,item in enumerate(items,1):
                await db.execute('''INSERT INTO production_cleanup_item
                    (id,run_id,position,owner_type,owner_id,record_type,record_id,relative_path,expected_root,reason_code,decision,
                    observed_size,observed_sha256,observed_mtime_ns,source_updated_at,source_evidence) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (str(uuid4()),key,n,*[item[k] for k in ('owner_type','owner_id','record_type','record_id','relative_path','expected_root','reason_code','decision','observed_size','observed_sha256','observed_mtime_ns','source_updated_at')],repo._canonical(item['source_evidence'])))
            await db.commit()
            return _public_run(await repo.get_run_with_db(db,key))
        except BaseException:
            await db.rollback();raise


async def validate(db,run,*,initial=False):
    """Caller holds the job output locks and a SQLite write transaction."""
    policy=run['policy_snapshot']
    if fingerprint(policy,run['items']) != run['candidate_fingerprint']: reject('PERSISTED_EVIDENCE_CHANGED')
    result,jobs,refs,_=await preview.snapshot_with_db(db,policy['scope'],run['id'])
    saved=policy['preview']
    if result['scope'] != saved['scope'] or not result['coverage_complete'] or not all(r.get('_verify_files') for r in result['jobs']): reject()
    by_id={}
    for job in jobs:
        if job_guard(job) != policy['job_guards'].get(job['id']): reject()
        checked=await blocking(preview._inspect_idle_files,job,refs)
        prior=next(r for r in saved['jobs'] if r['job_id']==job['id'])
        if checked['decision'] != 'ELIGIBLE' or checked['preserved_final'] != prior['preserved_final']: reject('FINAL_PROTECTION_CHANGED')
        if initial and checked != prior: reject()
        by_id[job['id']] = checked
    # Never trust an injected inventory row, even under the scoped policy.
    original={(j['job_id'],f['relative_path']):f for j in saved['jobs'] for f in j['candidates']}
    if len(original)!=len(run['items']): reject('INVENTORY_CHANGED')
    for item in run['items']:
        f=original.get((item['owner_id'],item['relative_path']))
        if (not f or f!=item['source_evidence'].get('file') or item['expected_root']!='production'
                or item['record_id']!=f['asset_id'] or item['observed_size']!=f['size_bytes'] or item['observed_sha256']!=f['sha256']
                or item['observed_mtime_ns']!=f['identity'][3] or item['decision']!='CANDIDATE'): reject('INVENTORY_CHANGED')
        rel=item['relative_path'].split('/')
        if len(rel)!=3 or rel[0]!=item['owner_id'] or rel[1] not in ('generated','clips','final') or rel[2] in ('final.mp4','final.json'): reject('PROTECTED_FINAL')
        if rel[1]=='final' and f['category']!='TEMP': reject('PROTECTED_FINAL')
    return by_id


async def mark_asset(db,item,run_id,state):
    if not item['record_id']: return
    row=await production._one(db,"SELECT metadata FROM production_asset WHERE id=? AND job_id=? AND kind IN ('GENERATED_IMAGE','CLIP')",(item['record_id'],item['owner_id']))
    if not row: reject('ASSET_OWNER_CHANGED')
    metadata=json.loads(row['metadata'])
    metadata['local_cleanup']=dict(state=state,run_id=run_id,item_id=item['id'],recorded_at=repo._now())
    await db.execute('UPDATE production_asset SET metadata=? WHERE id=?',(repo._canonical(metadata),item['record_id']))
