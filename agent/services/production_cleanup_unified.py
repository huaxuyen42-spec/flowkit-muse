"""Unified management policy for the existing cleanup executor; no remote calls.

Completed jobs retain identity via archive. Non-completed deletion is limited to
proven terminal standalone graphs or the existing whole-pristine-batch contract.
"""
import json
import re
from pathlib import Path
from uuid import UUID, uuid5

from agent.db import production, production_cleanup as repo, production_batch_cleanup, schema
from agent.db.production_management import cleanup_pending
from agent.services import production_cleanup_preview as base
from agent.services.production_assets import blocking
from agent.services.production_cleanup_scoped import reject, job_guard, fingerprint
from agent.utils.production_paths import confined_regular_file, relative_evidence

POLICY = 'unified-job-cleanup-v1'
VERSION = 'unified-job-cleanup-preview-v1'


def _inactivity(job, requests):
    """Read durable lifecycle evidence; never poll, cancel, or change a status.

    PROCESSING remains a local claim even if a remote result has arrived. Only
    pending *unsent* work can be removed under the executor's existing DB lock.
    """
    from agent.db.production_workflow import CONNECTION_WAIT, HOLD, WAITING, unusual_activity_error
    from agent.worker._parsing import _is_uuid
    from agent.db.production_workflow import UNKNOWN
    if not job['attempts'] and (job.get('error') == UNKNOWN or (job.get('error') or '').startswith(HOLD)):
        return 'MISSING_REQUEST_EVIDENCE', 'UNKNOWN'
    closed = 0
    for attempt in job['attempts']:
        if attempt['status'] == 'PROCESSING': return 'UNRESOLVED_ATTEMPT', 'ACTIVE'
        if attempt['stage'] in ('GENERATING_IMAGE', 'GENERATING_CLIPS'):
            req = requests.get(attempt['request_id'])
            if not req: return 'MISSING_REQUEST_EVIDENCE', 'UNKNOWN'
            if (req.get('error_message') or '').startswith(HOLD): return 'EXTERNAL_OUTCOME_UNRESOLVED', 'UNKNOWN'
            if req['status'] == 'PROCESSING': return 'ACTIVE_REQUEST', 'ACTIVE'
            if attempt.get('external_operation_id') and attempt['external_operation_id'] != req.get('request_id'):
                return 'EXTERNAL_OUTCOME_UNRESOLVED', 'UNKNOWN'
            if attempt['status'] == 'PENDING' and req['status'] == 'PENDING':
                no_remote = not any(attempt.get(k) for k in ('dispatched_at', 'external_operation_id', 'canonical_at', 'stalled_at'))
                no_remote = no_remote and not any(req.get(k) for k in ('request_id', 'media_id', 'output_url', 'verification_started_at'))
                # generation_failure resets dispatched_at only after a proven
                # pre-fetch rejection; operation_started_at can then remain.
                unsent = req.get('error_message') == CONNECTION_WAIT or (not req.get('error_message') and not attempt.get('operation_started_at'))
                if no_remote and unsent and attempt.get('error') in (None, WAITING): continue
                return 'EXTERNAL_OUTCOME_UNRESOLVED', 'UNKNOWN'
            if attempt['status'] not in ('COMPLETED', 'FAILED'):
                return 'UNRESOLVED_ATTEMPT', 'UNKNOWN'
            if req['status'] == 'COMPLETED':
                if not _is_uuid(req.get('media_id') or '') or not req.get('output_url'):
                    return 'MISSING_COMPLETION_EVIDENCE', 'UNKNOWN'
                closed += 1
            elif req['status'] == 'FAILED':
                # The generic failure marker also covers permission errors during
                # verification. With an existing operation it is not termination proof.
                if req.get('request_id') or attempt.get('external_operation_id'):
                    return 'TERMINATION_NOT_PROVEN', 'UNKNOWN'
                rejected = req.get('error_message') == unusual_activity_error(req['type']) and not req.get('request_id') and not attempt.get('external_operation_id')
                if req.get('error_message') != 'Flow rejected or failed the production generation.' and not rejected:
                    return 'EXTERNAL_OUTCOME_UNRESOLVED', 'UNKNOWN'
                closed += 1
            else: return 'ACTIVE_REQUEST', 'ACTIVE'
        elif attempt['stage'] == 'PREPARING':
            if attempt['status'] == 'COMPLETED':
                asset = next((a for a in job['assets'] if a['id'] == attempt['asset_id']), None)
                if not asset or not _is_uuid(asset.get('flow_media_id') or ''): return 'UPLOAD_OUTCOME_UNRESOLVED', 'UNKNOWN'
                closed += 1
            elif (attempt['status'] not in ('PENDING', 'FAILED') or
                  any(attempt.get(k) for k in ('dispatched_at', 'external_operation_id', 'operation_started_at')) or
                  (attempt['status'] == 'PENDING' and attempt.get('error'))):
                return 'UPLOAD_OUTCOME_UNRESOLVED', 'UNKNOWN'
        elif attempt['status'] not in ('COMPLETED', 'FAILED'):
            return 'UNRESOLVED_ATTEMPT', 'UNKNOWN'
    return None, 'TERMINATED' if closed else 'NOT_SUBMITTED'


async def _relations(db, job, whole_batch, run_id, *, universal=False):
    jid=job['id']
    proof={}
    for key,sql in {
        'input_links':'SELECT * FROM production_input_batch_item WHERE job_id=? ORDER BY id',
        'run_links':'SELECT * FROM production_batch_item WHERE job_id=? ORDER BY batch_id',
        'deliveries':'SELECT id,final_asset_id FROM production_delivery WHERE job_id=? ORDER BY id',
        'requests':'''SELECT * FROM request WHERE id IN (SELECT request_id FROM production_attempt WHERE job_id=?)
                       OR video_id=(SELECT flowkit_video_id FROM production_job WHERE id=?)
                       OR scene_id IN (SELECT id FROM scene WHERE video_id=(SELECT flowkit_video_id FROM production_job WHERE id=?))
                       OR id IN (SELECT current_request_id FROM production_clip WHERE job_id=?) ORDER BY id''',
    }.items():
        proof[key]=await production._rows(db,sql,(jid,jid,jid,jid) if key=='requests' else (jid,))
    if await cleanup_pending(db,jid,run_id): return 'UNRESOLVED_CLEANUP',proof
    if job['status']=='COMPLETED': return None,proof
    if not universal:
        if job['status'] not in ('DRAFT','FAILED','WAITING_CONNECTION'): return 'ACTIVE_OR_AUTOMATIC_RESUME',proof
        if proof['deliveries'] or job['final_video_asset_id'] or any(a['kind']=='FINAL_VIDEO' for a in job['assets']): return 'PROTECTED_FINAL_OR_DELIVERY',proof
        if proof['run_links']: return 'EXECUTION_BATCH_HISTORY',proof
        if proof['input_links'] or any(a['metadata'].get('input_asset_id') for a in job['assets']):
            if not whole_batch: return 'WHOLE_PRISTINE_BATCH_REQUIRED',proof
        if await production._one(db,"SELECT 1 FROM production_bulk_receipt r,json_tree(r.result) j WHERE j.type='text' AND j.value=?",(jid,)):
            return 'BULK_RECEIPT_REQUIRES_HISTORY',proof
        if any(a['metadata'].get('download_status')=='PROCESSING' or a['status']=='PROCESSING' for a in job['assets']): return 'ACTIVE_ASSET',proof
        if any(c['status']=='PROCESSING' for c in job['clips']): return 'ACTIVE_REQUEST',proof
        requests={r['id']:r for r in proof['requests']}
        reason,classification = _inactivity(job,requests)
        proof['inactivity'] = classification
        if reason: return reason,proof
        if any(a['metadata'].get('local_cleanup',{}).get('state')=='PENDING' and a['metadata']['local_cleanup'].get('run_id')!=run_id for a in job['assets']):
            return 'UNRESOLVED_CLEANUP',proof
    else:
        requests={r['id']:r for r in proof['requests']}
        if proof['deliveries']: return 'PROTECTED_FINAL_OR_DELIVERY',proof
    vid=job['flowkit_video_id']
    if vid:
        if vid!=str(uuid5(UUID(jid),'video')): return 'LEGACY_MAPPING_NOT_EXCLUSIVE',proof
        proof['video']=await production._one(db,'SELECT * FROM video WHERE id=?',(vid,))
        proof['scenes']=await production._rows(db,'SELECT * FROM scene WHERE video_id=? ORDER BY id',(vid,))
        ids={c['flowkit_scene_id'] for c in job['clips'] if c['flowkit_scene_id']}
        if job.get('image_scene_id'): ids.add(job['image_scene_id'])
        if not proof['video'] or ids!={s['id'] for s in proof['scenes']}: return 'LEGACY_MAPPING_NOT_EXCLUSIVE',proof
        if any(c['flowkit_scene_id'] and c['flowkit_scene_id']!=str(uuid5(UUID(jid),c['id'])) for c in job['clips']): return 'LEGACY_MAPPING_NOT_EXCLUSIVE',proof
        if await production._one(db,'SELECT 1 FROM production_job WHERE flowkit_video_id=? AND id<>?',(vid,jid)): return 'SHARED_MAPPING',proof
        if await production._one(db,'SELECT 1 FROM production_job WHERE id<>? AND image_scene_id IN (SELECT id FROM scene WHERE video_id=?)',(jid,vid)): return 'SHARED_MAPPING',proof
        if await production._one(db,'SELECT 1 FROM production_clip WHERE job_id<>? AND flowkit_scene_id IN (SELECT id FROM scene WHERE video_id=?)',(jid,vid)): return 'SHARED_MAPPING',proof
        if await production._one(db,'SELECT 1 FROM scene WHERE video_id<>? AND parent_scene_id IN (SELECT id FROM scene WHERE video_id=?)',(vid,vid)): return 'SHARED_MAPPING',proof
    elif job.get('image_scene_id') or any(c['flowkit_scene_id'] for c in job['clips']): return 'LEGACY_MAPPING_NOT_EXCLUSIVE',proof
    if any(r['id'] not in {a['request_id'] for a in job['attempts']} for r in requests.values()): return 'UNOWNED_REQUEST',proof
    scene_ids={c['flowkit_scene_id'] for c in job['clips'] if c['flowkit_scene_id']}
    if job.get('image_scene_id'): scene_ids.add(job['image_scene_id'])
    if any(r.get('video_id') not in (None,vid) or (r.get('scene_id') and r['scene_id'] not in scene_ids) or r.get('project_id') not in (None,job['flowkit_project_id']) for r in requests.values()): return 'SHARED_REQUEST',proof
    for rid in requests:
        if await production._one(db,'SELECT 1 FROM production_clip WHERE current_request_id=? AND job_id<>?',(rid,jid)): return 'SHARED_REQUEST',proof
        if await production._one(db,'SELECT 1 FROM production_attempt WHERE request_id=? AND job_id<>?',(rid,jid)): return 'SHARED_REQUEST',proof
    return None,proof


async def snapshot(db,scope,run_id=None):
    result,jobs,refs,_=await base.snapshot_with_db(db,scope,run_id)
    result['version']=VERSION
    batch=None;whole=False
    if scope.get('input_batch_id'):
        bid=scope['input_batch_id']
        batch={name:await production._rows(db,sql,(bid,)) for name,sql in {
            'record':'SELECT * FROM production_input_batch WHERE id=?',
            'items':'SELECT * FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position',
            'assets':'SELECT * FROM production_input_asset WHERE input_batch_id=? ORDER BY id',
        }.items()}
        if jobs and all(j and j['status']=='DRAFT' for j in jobs):
            inspected=await production_batch_cleanup._snapshot(db,bid,run_id)
            whole=bool(inspected and inspected[0]['can_delete'])
            if whole:
                for a in batch['assets']:
                    owners=await production._rows(db,"SELECT job_id FROM production_asset WHERE json_extract(metadata,'$.input_asset_id')=?",(a['id'],))
                    if any(r['job_id'] not in result['scope']['job_ids'] for r in owners): whole=False
        result['batch_action']='DELETE_PRISTINE_BATCH' if whole else 'PRESERVE_BATCH'
    proofs={}
    for row,job in zip(result['jobs'],jobs):
        if not job: continue
        reason,proof=await _relations(db,job,whole,run_id)
        row.update(inactivity=proof.get('inactivity'),status=job['status'],action='ARCHIVE_COMPLETED' if job['status']=='COMPLETED' else 'DELETE_JOB')
        if reason:
            row.pop('_verify_files',None);row.update(decision='BLOCKED',reason=reason)
        elif job['status']!='COMPLETED':
            row.update(decision='ELIGIBLE',reason=None,_verify_files=True)
        proofs[job['id']]={k:v for k,v in proof.items() if k!='inactivity'}
    # Private state is hashed, not persisted as credential-bearing raw requests.
    guard=repo._sha({'jobs':[job_guard(j) if j else None for j in jobs],'proofs':proofs,'batch':batch})
    return result,jobs,refs,guard,batch


def _owned_file(root,owner,value,refs,record,meta,category,asset_id=None):
    path,relative,info=base._file(root,owner,value,refs,record)
    if category!='TEMP' and (meta.get('sha256')!=base._hash(path) or meta.get('size_bytes')!=info.st_size):
        raise base._FileReason('ASSET_UNVERIFIED')
    return dict(asset_id=asset_id,category=category,relative_path=owner+'/'+relative,size_bytes=info.st_size,
                sha256=base._hash(path),identity=base._identity(info),file_owner=owner)


def _delete_files(job,refs):
    root=repo._roots()['production'].absolute();jid=job['id']
    row=dict(job_id=jid,name=job['name'],status=job['status'],action='DELETE_JOB',decision='ELIGIBLE',reason=None,preserved_final=None,candidates=[],exclusions=[])
    try:
        # A final is protected even when its DB pointer is absent or corrupt.
        if (root/jid/'final/final.mp4').exists() or (root/jid/'final/final.json').exists():
            raise base._FileReason('PROTECTED_FINAL_OR_DELIVERY')
        for a in job['assets']:
            if not a['local_path']: continue
            if a['metadata'].get('local_cleanup',{}).get('state')=='CLEANED': continue
            category={'REFERENCE':'REFERENCE','GENERATED_IMAGE':'IMAGE','CLIP':'CLIP'}.get(a['kind'])
            if not category: raise base._FileReason('PROTECTED_FINAL_OR_DELIVERY')
            try:
                relative=relative_evidence(root/jid,Path(a['local_path']))
                allowed={'REFERENCE':'references/','IMAGE':'generated/','CLIP':'clips/'}[category]
                if not relative.startswith(allowed): raise base._FileReason('UNEXPECTED_LAYOUT')
                path=confined_regular_file(root,jid+'/'+relative,must_exist=False)
                if not path.exists():
                    row['exclusions'].append(dict(asset_id=a['id'],category=category,relative_path=jid+'/'+relative,reason='ALREADY_ABSENT'))
                    continue
                item=_owned_file(root,jid,a['local_path'],refs,('production_asset',a['id']),a['metadata'],category,a['id'])
                row['candidates'].append(item)
            except base._FileReason as exc:
                if exc.code not in ('SHARED_PATH','HARDLINK'): raise
                row['exclusions'].append(dict(asset_id=a['id'],category=category,relative_path=None,reason=exc.code))
            except ValueError:
                # External references are user-owned; keep them and disclose exclusion.
                if not Path(a['local_path']).absolute().is_relative_to(root/jid):
                    row['exclusions'].append(dict(asset_id=a['id'],category=category,relative_path=None,reason='EXTERNAL_FILE_PRESERVED'))
                else: raise
        finaldir=root/jid/'final'
        if finaldir.exists():
            base._no_links(finaldir)
            for p in sorted(finaldir.iterdir()):
                if p.name in ('final.part.mp4','final.part.json') or re.fullmatch(r'normalized-\d{3}\.mp4',p.name):
                    row['candidates'].append(_owned_file(root,jid,p,refs,None,{},'TEMP'))
                else: row['exclusions'].append(dict(category='TEMP',relative_path=None,reason='UNKNOWN_FILE_PRESERVED'))
    except (OSError,ValueError,KeyError,TypeError) as exc:
        row.update(decision='BLOCKED',reason=exc.code if isinstance(exc,base._FileReason) else 'OWNERSHIP_OR_FILE_UNVERIFIED',candidates=[])
    return row


def inspect_files(result,jobs,refs,batch,*,locked=False):
    for index,(row,job) in enumerate(zip(result['jobs'],jobs)):
        if not row.pop('_verify_files',False): continue
        if job['status']=='COMPLETED':
            inspected=base._inspect_idle_files(job,refs) if locked else base._inspect_files(job,refs)
            inspected.update(status=job['status'],action='ARCHIVE_COMPLETED')
            inspected['already_cleaned']=not inspected['candidates'] and inspected['decision']=='ELIGIBLE'
        else:
            if locked: inspected=_delete_files(job,refs)
            else:
                try:
                    with base._finalizer_idle(repo._roots()['production'].absolute(),job['id']): inspected=_delete_files(job,refs)
                except (OSError,ValueError): inspected={**row,'decision':'BLOCKED','reason':'OUTPUT_LOCK_ACTIVE'}
        if row.get('inactivity'): inspected['inactivity']=row['inactivity']
        result['jobs'][index]=inspected
    if result.get('batch_action')=='DELETE_PRISTINE_BATCH' and batch:
        row=result['jobs'][0];bid=result['scope']['input_batch_id']
        for a in batch['assets']:
            try:
                root=repo._roots()['production-input'].absolute()
                relative=relative_evidence(root/bid,Path(a['local_path']))
                path=confined_regular_file(root,bid+'/'+relative,must_exist=False)
                if not path.exists(): continue
                meta=json.loads(a['metadata']);meta['sha256']=a['sha256']
                f=_owned_file(root,bid,a['local_path'],refs,('production_input_asset',a['id']),meta,'REFERENCE',a['id'])
                f.update(expected_root='production-input',record_type='production_input_asset')
                row['candidates'].append(f)
            except (OSError,ValueError,KeyError):
                row.update(decision='BLOCKED',reason='INPUT_SOURCE_NOT_EXCLUSIVE',candidates=[])
    return result


def summarize(result):
    rows=result['jobs'];files=[f for r in rows for f in r['candidates']]
    result['summary']=dict(selected_jobs=len(rows),eligible_jobs=sum(r['decision']=='ELIGIBLE' for r in rows),blocked_jobs=sum(r['decision']=='BLOCKED' for r in rows),
        unresolved_jobs=sum(r['decision']=='UNRESOLVED' for r in rows),unresolved_input_items=len(result['scope'].get('unmaterialized_item_ids',[])),
        preserved_finals=sum(bool(r['preserved_final']) for r in rows),candidate_bytes=sum(f['size_bytes'] for f in files),
        images=sum(f['category']=='IMAGE' for f in files),clips=sum(f['category']=='CLIP' for f in files),temps=sum(f['category']=='TEMP' for f in files),
        references=sum(f['category']=='REFERENCE' for f in files),excluded_files=sum(len(r['exclusions']) for r in rows),
        permanent_jobs=sum(r.get('action')=='DELETE_JOB' and r['decision']=='ELIGIBLE' for r in rows),
        archive_jobs=sum(r.get('action')=='ARCHIVE_COMPLETED' and r['decision']=='ELIGIBLE' for r in rows))
    return result


async def preview_scope(scope):
    async with schema._db_lock:
        db=await schema.get_db();await db.execute('BEGIN')
        try: result,jobs,refs,guard,batch=await snapshot(db,scope)
        finally: await db.rollback()
    result=await blocking(inspect_files,result,jobs,refs,batch)
    async with schema._db_lock:
        db=await schema.get_db();await db.execute('BEGIN')
        try: current=await snapshot(db,scope)
        finally: await db.rollback()
    if guard!=current[3]: reject()
    summarize(result)
    result['fingerprint']=repo._sha({'result':result,'guard':guard})
    return result


async def validate(db,run,*,initial=False):
    policy=run['policy_snapshot'];saved=policy['preview']
    if fingerprint(policy,run['items'])!=run['candidate_fingerprint']: reject('PERSISTED_EVIDENCE_CHANGED')
    result,jobs,refs,guard,batch=await snapshot(db,policy['scope'],run['id'])
    if guard!=policy['state_guard'] or result['scope']!=saved['scope'] or not result['coverage_complete']: reject()
    # Output locks are already held by the shared executor.
    result=await blocking(lambda:inspect_files(result,jobs,refs,batch,locked=True))
    if any(r['decision']!='ELIGIBLE' for r in result['jobs']): reject('SCOPE_NOT_FULLY_ELIGIBLE')
    for row,old in zip(result['jobs'],saved['jobs']):
        if row['preserved_final']!=old['preserved_final']: reject('FINAL_PROTECTION_CHANGED')
        # New explanatory field is derived, not part of older persisted receipts.
        comparable=lambda value:{k:v for k,v in value.items() if k!='inactivity'}
        if initial and comparable(row)!=comparable(old): reject()
    original={(r['job_id'],f['relative_path']):f for r in saved['jobs'] for f in r['candidates']}
    if len(original)!=len(run['items']): reject('INVENTORY_CHANGED')
    for i in run['items']:
        f=original.get((i['owner_id'],i['relative_path']))
        if not f or f!=i['source_evidence'].get('file') or i['expected_root']!=f.get('expected_root','production') or i['record_id']!=f['asset_id']:
            reject('INVENTORY_CHANGED')
        rel=i['relative_path'].split('/')
        if len(rel)!=3 or rel[0]!=f.get('file_owner',i['owner_id']) or rel[-1] in ('final.mp4','final.json'): reject('PROTECTED_FINAL')
    return {r['job_id']:r for r in result['jobs']}


async def mark_asset(db,item,run_id,state):
    if item['record_type']!='production_asset' or not item['record_id']: return
    row=await production._one(db,"SELECT metadata FROM production_asset WHERE id=? AND job_id=? AND kind<>'FINAL_VIDEO'",(item['record_id'],item['owner_id']))
    if not row: reject('ASSET_OWNER_CHANGED')
    meta=json.loads(row['metadata']);meta['local_cleanup']=dict(state=state,run_id=run_id,item_id=item['id'],recorded_at=repo._now())
    await db.execute('UPDATE production_asset SET metadata=? WHERE id=?',(repo._canonical(meta),item['record_id']))


async def finish(db,run_id,receipt):
    """Called inside the executor's final transaction: graph + receipt commit together."""
    run=await repo.get_run_with_db(db,run_id)
    await validate(db,run)
    ok=all(i['result_status'] in ('DELETED','ALREADY_ABSENT') for i in run['items'])
    results=[]
    for row in run['policy_snapshot']['preview']['jobs']:
        jid=row['job_id'];job=await production._get_job(db,jid)
        own=[i for i in run['items'] if i['owner_id']==jid]
        if not ok:
            results.append(dict(job_id=jid,name=row['name'],action=row['action'],outcome='FILES_PARTIAL' if any(i['result_status'] not in ('DELETED','ALREADY_ABSENT') for i in own) else 'WAITING_FOR_SCOPE',files_deleted=sum(i['result_status']=='DELETED' for i in own)))
            continue
        if row['action']=='ARCHIVE_COMPLETED':
            await db.execute("UPDATE production_job SET archived_at=coalesce(archived_at,?),updated_at=? WHERE id=?",(repo._now(),repo._now(),jid))
        else:
            # Detach only the complete pristine input graph, never one batch member.
            if run['policy_snapshot']['preview'].get('batch_action')=='DELETE_PRISTINE_BATCH':
                await db.execute('UPDATE production_input_batch_item SET job_id=NULL WHERE job_id=?',(jid,))
            await db.execute('DELETE FROM production_job WHERE id=?',(jid,))
            if job['flowkit_video_id']:
                await db.execute('DELETE FROM video WHERE id=?',(job['flowkit_video_id'],))
            else:
                for a in job['attempts']:
                    if a['request_id']: await db.execute('DELETE FROM request WHERE id=?',(a['request_id'],))
        results.append(dict(job_id=jid,name=row['name'],action=row['action'],outcome='ARCHIVED' if row['action']=='ARCHIVE_COMPLETED' else 'DELETED'))
    if ok and run['policy_snapshot']['preview'].get('batch_action')=='DELETE_PRISTINE_BATCH':
        bid=run['policy_snapshot']['scope']['input_batch_id']
        await db.execute('UPDATE production_input_batch_item SET ref_asset_id=NULL WHERE input_batch_id=?',(bid,))
        await db.execute('DELETE FROM production_input_asset WHERE input_batch_id=?',(bid,))
        await db.execute('DELETE FROM production_input_batch_item WHERE input_batch_id=?',(bid,))
        await db.execute('DELETE FROM production_input_batch WHERE id=?',(bid,))
    receipt['job_results']=results
    receipt['management_complete']=ok
    return ok
