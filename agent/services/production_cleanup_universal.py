"""Universal local deletion policy on the existing cleanup engine (v2).

No external cancellation. Scope expands from authoritative ownership, never UI rows.
Legacy v1 receipts remain handled by their unchanged policy contract.
"""
import os
import json
import hashlib
import re
from pathlib import Path
from agent.db import production, production_cleanup as repo, schema
from agent.services import production_cleanup_unified as old, production_cleanup_preview as base
from agent.services.production_cleanup_scoped import reject, fingerprint, job_guard
from agent.services.production_assets import blocking
from agent.services import production_lifecycle as lifecycle
from agent.utils.production_paths import confined_regular_file, relative_evidence

POLICY='unified-job-cleanup-v2'
VERSION='unified-job-cleanup-preview-v2'

async def resolve(db,scope):
    selected=sorted(scope.get('job_ids',[]));ids=set(selected)
    batches=set([scope['input_batch_id']]) if scope.get('input_batch_id') else set()
    while True:
        before=(set(ids),set(batches))
        for jid in sorted(ids):
            parents=await production._rows(db, """SELECT input_batch_id FROM production_input_batch_item WHERE job_id=?
                UNION SELECT i.input_batch_id FROM production_asset a JOIN production_input_asset i
                ON json_extract(a.metadata,'$.input_asset_id')=i.id WHERE a.job_id=?""",(jid,jid))
            batches.update(p['input_batch_id'] for p in parents)
        for bid in sorted(batches):
            members=await production._rows(db,"""SELECT job_id FROM production_input_batch_item WHERE input_batch_id=? AND job_id IS NOT NULL
                UNION SELECT a.job_id FROM production_asset a JOIN production_input_asset i
                ON json_extract(a.metadata,'$.input_asset_id')=i.id WHERE i.input_batch_id=?""",(bid,bid))
            ids.update(m['job_id'] for m in members)
        if before==(ids,batches): break
    batch=[]
    for bid in sorted(batches):
        record=await production._one(db,'SELECT * FROM production_input_batch WHERE id=?',(bid,))
        if not record: reject('SCOPE_NOT_FOUND')
        batch.append(dict(record=record,items=await production._rows(db,'SELECT * FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position',(bid,)),
            assets=await production._rows(db,'SELECT * FROM production_input_asset WHERE input_batch_id=? ORDER BY id',(bid,))))
    return dict(job_ids=sorted(ids),selected_job_ids=selected,input_batch_ids=sorted(batches),
        batches=[dict(id=b['record']['id'],name=b['record']['name'],job_ids=sorted({i['job_id'] for i in b['items'] if i['job_id']})) for b in batch],unmaterialized_item_ids=[]),batch

async def relations(db, job, run_id):
    # A non-exclusive legacy graph is retained, not cascaded or treated as a
    # permanent blocker to removing this production owner.
    reason, proof = await old._relations(db,job,True,run_id,universal=True)
    if reason in ('LEGACY_MAPPING_NOT_EXCLUSIVE','SHARED_MAPPING','UNOWNED_REQUEST','SHARED_REQUEST','PROTECTED_FINAL_OR_DELIVERY'):
        reason = None
    vid = job['flowkit_video_id']
    proof['delete_video'] = None
    proof['delete_requests'] = []
    for req in proof['requests']:
        rid=req['id']
        shared=await production._one(db, 'SELECT 1 FROM production_attempt WHERE request_id=? AND job_id<>?\n            UNION SELECT 1 FROM production_clip WHERE current_request_id=? AND job_id<>?',(rid,job['id'],rid,job['id']))
        if not shared and (rid in {a['request_id'] for a in job['attempts']} or any(c['current_request_id']==rid for c in job['clips'])):
            proof['delete_requests'].append(rid)
    if vid and not reason:
        from uuid import UUID, uuid5
        exclusive = vid==str(uuid5(UUID(job['id']),'video'))
        external=await production._rows(db, 'SELECT id FROM production_job WHERE flowkit_video_id=? AND id<>?\n            UNION SELECT id FROM production_job WHERE id<>? AND image_scene_id IN(SELECT id FROM scene WHERE video_id=?)\n            UNION SELECT job_id FROM production_clip WHERE job_id<>? AND flowkit_scene_id IN(SELECT id FROM scene WHERE video_id=?)\n            UNION SELECT id FROM scene WHERE video_id<>? AND parent_scene_id IN(SELECT id FROM scene WHERE video_id=?)',(vid,job['id'],job['id'],vid,job['id'],vid,vid,vid))
        proof['external_mapping_refs']=external
        scenes=await production._rows(db,'SELECT id FROM scene WHERE video_id=? ORDER BY id',(vid,))
        scene_ids={c['flowkit_scene_id'] for c in job['clips'] if c['flowkit_scene_id']}
        if job.get('image_scene_id'): scene_ids.add(job['image_scene_id'])
        exclusive=exclusive and scene_ids=={r['id'] for r in scenes}
        requests=await production._rows(db,'SELECT id FROM request WHERE video_id=? OR scene_id IN(SELECT id FROM scene WHERE video_id=?) ORDER BY id',(vid,vid))
        if exclusive and not external:
            shared_requests=await production._rows(db,'''SELECT a.request_id FROM production_attempt a JOIN request r ON r.id=a.request_id
                WHERE (r.video_id=? OR r.scene_id IN(SELECT id FROM scene WHERE video_id=?)) AND a.job_id<>?
                UNION SELECT c.current_request_id FROM production_clip c JOIN request r ON r.id=c.current_request_id
                WHERE (r.video_id=? OR r.scene_id IN(SELECT id FROM scene WHERE video_id=?)) AND c.job_id<>?''',(vid,vid,job['id'],vid,vid,job['id']))
            proof['external_request_refs']=shared_requests
            if not shared_requests:
                proof['delete_requests']=sorted(set(proof['delete_requests']) | {r['id'] for r in requests})
                proof['delete_video']=vid
    return reason, proof

async def snapshot(db,scope,run_id=None):
    resolved,batches=await resolve(db,scope)
    result,jobs,refs,_=await base.snapshot_with_db(db,{'job_ids':resolved['job_ids']},run_id)
    result.update(version=VERSION,scope=resolved,coverage_complete=True,batch_action='DELETE_WHOLE_BATCHES')
    proofs={}
    for row,job in zip(result['jobs'],jobs):
        reason,proof=await relations(db,job,run_id)
        if await lifecycle.fenced(db,'JOB',job['id'],run_id): reason='UNRESOLVED_CLEANUP'
        row.update(status=job['status'],action='DELETE_JOB',
            decision='BLOCKED' if reason else 'ELIGIBLE',reason=reason,inactivity='ACTIVE' if reason=='LOCAL_WRITER_ACTIVE' else 'LOCAL_FENCE',
            remote_may_continue=any(a.get('dispatched_at') or a.get('external_operation_id') for a in job['attempts']) or any(r.get('request_id') for r in proof['requests']))
        row.pop('_verify_files',None)
        if not reason: row['_verify_files']=True
        proofs[job['id']]=proof
    guard=repo._sha(dict(jobs=[job_guard(j) for j in jobs],proofs=proofs,batches=batches))
    return result,jobs,refs,guard,batches

def inspect_files(result,jobs,refs,batches,*,locked=False):
    # Content verification protects Finals; confinement/exclusive ownership is
    # sufficient to dispose intermediates, even when their metadata is stale.
    def inventory(row, root, owner, assets, root_name):
        protected = {row['preserved_final']['relative_path']} if row.get('preserved_final') else set()
        records = {base._key(a['local_path']): a for a in assets if a.get('local_path')}
        paths = {Path(a['local_path']) for a in assets if a.get('local_path')}
        directory = root / owner
        if directory.exists():
            safe=True
            try: base._no_links(directory)
            except (OSError,ValueError):
                safe=False
                row['exclusions'].append(dict(relative_path=owner,reason='UNSAFE_PATH'))
            def unreadable(exc):
                row['exclusions'].append(dict(relative_path=str(exc.filename),reason='UNREADABLE_DIRECTORY'))
            for parent, dirs, files in os.walk(directory, followlinks=False,onerror=unreadable) if safe else []:
                # Never descend through junctions/reparse points.
                for name in list(dirs):
                    try: base._no_links(Path(parent)/name)
                    except (OSError,ValueError):
                        dirs.remove(name)
                        row['exclusions'].append(dict(relative_path=owner+'/'+name,reason='UNSAFE_PATH'))
                paths.update(Path(parent)/name for name in files if not name.startswith(('.writer-', '.finalize.lock')))
        for path in sorted(paths):
            asset=records.get(base._key(path));record=(('production_asset' if root_name=='production' else 'production_input_asset'),asset['id']) if asset else None
            try:
                relative=owner+'/'+relative_evidence(root/owner,path)
                if relative in protected: continue
                if not asset and not (re.fullmatch(r'(?:generated/[a-f0-9-]{36}\.part|clips/\d{3}-[a-f0-9-]{36}\.part\.mp4|final/(?:final(?:\.part)?\.(?:mp4|json)|normalized-\d{3}\.mp4))', relative[len(owner)+1:])):
                    row['exclusions'].append(dict(relative_path=relative,reason='UNKNOWN_FILE_PRESERVED'))
                    continue
                checked=confined_regular_file(root,relative,must_exist=False)
                if not checked.exists(): continue
                checked,_,info=base._file(root,owner,path,refs,record)
                digest=base._hash(checked)
                if base._identity(info)!=base._identity(checked.stat()): raise ValueError('FILE_CHANGED')
                row['candidates'].append(dict(asset_id=asset['id'] if asset else None,category='REFERENCE' if root_name!='production' else {'REFERENCE':'REFERENCE','GENERATED_IMAGE':'IMAGE','CLIP':'CLIP'}.get(asset.get('kind') if asset else None,'TEMP'),
                    relative_path=relative,size_bytes=info.st_size,sha256=digest,identity=base._identity(info),file_owner=owner,
                    expected_root=root_name,record_type=record[0] if record else None))
            except (OSError,ValueError,KeyError) as exc:
                row['exclusions'].append(dict(asset_id=asset['id'] if asset else None,relative_path=None,reason=getattr(exc,'code','OWNERSHIP_UNVERIFIED')))
    for row,job in zip(result['jobs'],jobs):
        row.pop('_verify_files',None)
        if row['decision']!='ELIGIBLE': continue
        final=job.get('final_video')
        # A published Final remains valid without trusting live attempt states.
        if final and final['kind']=='FINAL_VIDEO' and final['status']=='COMPLETED' and final['download_status']=='COMPLETED':
            try:
                root=repo._roots()['production'].absolute()
                relative=relative_evidence(root/job['id'],Path(final['local_path']))
                base._no_links(root)
                path=confined_regular_file(root,job['id']+'/'+relative)
                info=path.stat()
                checked=base.probe(path)
                if relative!='final/final.mp4' or checked['sha256']!=final['metadata'].get('sha256') or checked['size_bytes']!=final['metadata'].get('size_bytes') or base._identity(info)!=base._identity(path.stat()): raise ValueError('FINAL_UNVERIFIED')
                row['preserved_final']=dict(asset_id=final['id'],relative_path=job['id']+'/'+relative,sha256=checked['sha256'],size_bytes=checked['size_bytes'],identity=base._identity(info))
            except (OSError,ValueError,KeyError,TypeError):
                row['exclusions'].append(dict(asset_id=final['id'],relative_path=None,reason='FINAL_UNVERIFIED_NOT_RETAINED'))
        inventory(row,repo._roots()['production'].absolute(),job['id'],job['assets'],'production')
    result['batch_files']=[]
    result['batch_exclusions']=[]
    for batch in batches:
        bid=batch['record']['id'];row=dict(candidates=[],exclusions=[],preserved_final=None)
        inventory(row,repo._roots()['production-input'].absolute(),bid,batch['assets'],'production-input')
        result['batch_files'].extend(dict(f,owner_id=bid) for f in row['candidates'])
        result['batch_exclusions'].extend(row['exclusions'])
    return result

def summarize(result):
    old.summarize(result)
    result['summary'].update(directly_selected_jobs=len(result['scope']['selected_job_ids']),expanded_batches=len(result['scope']['input_batch_ids']),
        remote_uncertain_jobs=sum(bool(j.get('remote_may_continue')) for j in result['jobs']),
        candidate_count=sum(len(j['candidates']) for j in result['jobs'])+len(result.get('batch_files',[])))
    result['summary']['candidate_bytes']+=sum(f['size_bytes'] for f in result.get('batch_files',[]))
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
    summarize(result);result['fingerprint']=repo._sha({'result':result,'guard':guard})
    return result

async def validate(db,run,*,initial=False):
    policy=run['policy_snapshot'];saved=policy['preview']
    if fingerprint(policy,run['items'])!=run['candidate_fingerprint']: reject('PERSISTED_EVIDENCE_CHANGED')
    result,jobs,refs,guard,batch=await snapshot(db,policy['scope'],run['id'])
    if guard!=policy['state_guard'] or result['scope']!=saved['scope']: reject()
    result=await blocking(lambda:inspect_files(result,jobs,refs,batch,locked=True))
    if initial and (result.get('batch_files')!=saved.get('batch_files') or result.get('batch_exclusions')!=saved.get('batch_exclusions')): reject('INVENTORY_CHANGED')
    if any(r['decision']!='ELIGIBLE' for r in result['jobs']): reject('SCOPE_NOT_FULLY_ELIGIBLE')
    for row,prior in zip(result['jobs'],saved['jobs']):
        if row['preserved_final']!=prior['preserved_final']: reject('FINAL_PROTECTION_CHANGED')
        if initial and row!=prior: reject()
    original={(r['job_id'],f['relative_path']):f for r in saved['jobs'] for f in r['candidates']}
    original.update({(f['owner_id'],f['relative_path']):f for f in saved.get('batch_files',[])})
    if len(original)!=len(run['items']): reject('INVENTORY_CHANGED')
    for item in run['items']:
        f=original.get((item['owner_id'],item['relative_path']))
        if not f or f!=item['source_evidence'].get('file') or item['record_id']!=f['asset_id'] or item['expected_root']!=f.get('expected_root','production'): reject('INVENTORY_CHANGED')
        if any(r['preserved_final'] and item['relative_path']==r['preserved_final']['relative_path'] and item['expected_root']=='production' for r in saved['jobs']): reject('PROTECTED_FINAL')
    current={r['job_id']:r for r in result['jobs']}
    for f in result.get('batch_files',[]): current.setdefault(f['owner_id'],dict(candidates=[]))['candidates'].append(f)
    return current

async def mark_asset(db,item,run_id,state):
    # Universal deletion removes the rows at finish; tombstones prevent re-download.
    return

async def fence(db,run):
    for job in run['policy_snapshot']['history']:
        await lifecycle.remember(db,'JOB',job['job_id'],run['id'])
        current=await production._get_job(db,job['job_id'])
        _,proof=await relations(db,current,run['id'])
        for rid in proof['delete_requests']: await lifecycle.remember(db,'REQUEST',rid,run['id'])

async def finish(db,run_id,receipt):
    run=await repo.get_run_with_db(db,run_id);current=await validate(db,run)
    rows=run['policy_snapshot']['preview']['jobs'];results=[]
    saved=run['policy_snapshot']['preview']
    receipt['residual_files']=[dict(owner_id=r['job_id'],**e) for r in rows for e in r['exclusions']]+saved.get('batch_exclusions',[])+[
        dict(relative_path=i['relative_path'],reason=i['error_code'] or i['result_status']) for i in run['items'] if i['result_status'] not in ('DELETED','ALREADY_ABSENT')]
    planned={(i['expected_root'],i['relative_path']) for i in run['items']}
    receipt['residual_files'] += [dict(relative_path=f['relative_path'],reason='LATE_LOCAL_FILE') for row in current.values() for f in row['candidates'] if (f.get('expected_root','production'),f['relative_path']) not in planned]
    receipt['residual_files'] += [dict(owner_id=r['job_id'],relative_path=r['job_id'],reason='LOCAL_WRITER_TEMP_RESIDUE_POSSIBLE') for r in rows if r['status'] not in ('DRAFT','FAILED','COMPLETED') or not lifecycle.writers_idle(repo._roots()['production'].absolute(),r['job_id'])]
    for row in rows:
        directory=repo._roots()['production'].absolute()/row['job_id']
        try:
            base._no_links(directory)
            receipt['residual_files'] += [dict(relative_path=row['job_id']+'/'+p.name,reason='LOCAL_LOCK_FILE_PRESERVED') for p in directory.iterdir() if p.name=='.finalize.lock' or re.fullmatch(r'\.writer-[a-f0-9-]{36}\.lock',p.name)]
        except (OSError,ValueError): pass
    # Detach only resolved members. Execution batches containing unrelated jobs survive.
    touched=set()
    for row in rows:
        jid=row['job_id'];job=await production._get_job(db,jid)
        links=await production._rows(db,'SELECT * FROM production_batch_item WHERE job_id=?',(jid,))
        for link in links:
            touched.add(link['batch_id'])
            await lifecycle.remember(db,'EXECUTION_ITEM',link['batch_id']+':'+jid,run_id,dict(batch_id=link['batch_id'],job_id=jid,name=job['name'],status=job['status'],position=link['position']))
        await db.execute('DELETE FROM production_batch_item WHERE job_id=?',(jid,))
        await db.execute('UPDATE production_input_batch_item SET job_id=NULL WHERE job_id=?',(jid,))
        if row['preserved_final']:
            asset=job['final_video'];meta=asset['metadata']
            minimal={k:meta[k] for k in ('sha256','size_bytes','duration','width','height','duration_sec') if k in meta}
            minimal.update(download_status='COMPLETED')
            await db.execute('INSERT OR REPLACE INTO production_retained_final VALUES(?,?,?,?,?,?,?,?)',
                (asset['id'],jid,job['name'],job['orientation'],asset['local_path'],repo._canonical(minimal),job['created_at'],repo._now()))
        _,proof=await relations(db,job,run_id)
        for rid in proof['delete_requests']: await db.execute('DELETE FROM request WHERE id=?',(rid,))
        for table in ('production_vids_task','production_retarget_job','production_target_media'):
            await db.execute(f'DELETE FROM {table} WHERE job_id=?',(jid,))
        # Bulk receipts contain full job snapshots; keep replay fencing, not prompts/assets.
        bulk=await production._rows(db,"SELECT * FROM production_bulk_receipt r WHERE EXISTS(SELECT 1 FROM json_tree(r.result) j WHERE j.type='text' AND j.value=?)",(jid,))
        for record in bulk:
            value=json.loads(record['result'])
            value['jobs']=[{'job_id':jid} if (m.get('job_id') or m.get('id') or m.get('job',{}).get('id'))==jid else m for m in value.get('jobs',[])]
            digest=record['request_fingerprint']
            if not digest.startswith('sha256:'): digest='sha256:'+hashlib.sha256(digest.encode()).hexdigest()
            await db.execute('UPDATE production_bulk_receipt SET result=?,request_fingerprint=? WHERE idempotency_key=?',(repo._canonical(value),digest,record['idempotency_key']))
        await db.execute('DELETE FROM production_delivery_receipt WHERE result_id IN(SELECT id FROM production_delivery WHERE job_id=?)',(jid,))
        await db.execute('UPDATE production_job SET final_video_asset_id=NULL,generated_image_asset_id=NULL,approved_image_asset_id=NULL WHERE id=?',(jid,))
        await db.execute('DELETE FROM production_attempt WHERE job_id=?',(jid,))
        await db.execute('UPDATE production_clip SET output_asset_id=NULL WHERE job_id=?',(jid,))
        await db.execute('DELETE FROM production_asset WHERE job_id=?',(jid,))
        await db.execute('DELETE FROM production_clip WHERE job_id=?',(jid,))
        await db.execute('DELETE FROM production_job WHERE id=?',(jid,))
        if proof['delete_video']: await db.execute('DELETE FROM video WHERE id=?',(proof['delete_video'],))
        results.append(dict(job_id=jid,name=row['name'],action='DELETE_JOB',outcome='DELETED'))
    for bid in run['policy_snapshot']['preview']['scope']['input_batch_ids']:
        record=await production._one(db,'SELECT * FROM production_input_batch WHERE id=?',(bid,))
        await lifecycle.remember(db,'INPUT_BATCH',bid,run_id,dict(name=record['name']))
        await lifecycle.remember(db,'INPUT_KEY',record['idempotency_key'],run_id)
        await db.execute('DELETE FROM production_auto_retry WHERE batch_id=?',(bid,))
        await db.execute('DELETE FROM production_vids_batch_setting WHERE batch_id=?',(bid,))
        await db.execute('DELETE FROM production_retarget_job WHERE batch_id=?',(bid,))
        await db.execute('UPDATE production_batch SET input_batch_id=NULL WHERE input_batch_id=?',(bid,))
        await db.execute('UPDATE production_input_batch_item SET ref_asset_id=NULL WHERE input_batch_id=?',(bid,))
        await db.execute('DELETE FROM production_input_asset WHERE input_batch_id=?',(bid,))
        await db.execute('DELETE FROM production_input_batch_item WHERE input_batch_id=?',(bid,))
        await db.execute('DELETE FROM production_input_batch WHERE id=?',(bid,))
    for bid in touched:
        if not await production._one(db,'SELECT 1 FROM production_batch_item WHERE batch_id=?',(bid,)):
            record=await production._one(db,'SELECT * FROM production_batch WHERE id=?',(bid,))
            await lifecycle.remember(db,'EXECUTION_BATCH',bid,run_id)
            await lifecycle.remember(db,'EXECUTION_KEY',record['idempotency_key'],run_id)
            await db.execute('DELETE FROM production_batch WHERE id=?',(bid,))
    receipt.update(job_results=results,management_complete=True)
    return True
