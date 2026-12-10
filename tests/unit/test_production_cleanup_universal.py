"""UI-05B.6: real OS leases and persisted deletion fences, disposable data only."""
import json
import sqlite3
from uuid import uuid4
from unittest.mock import AsyncMock
import pytest
from agent.db import production, schema, production_workflow as workflow, production_input, production_batch
from agent.services import production_assets as assets, production_lifecycle as lifecycle
from tests.unit.test_production_cleanup_unified import context,video,seed,draft,plan,execute,isolation,URL  # noqa: F401
from tests.unit.test_production_cleanup_inactivity import attempt

async def batch(db, job_ids):
    bid=str(uuid4())
    await db.execute("INSERT INTO production_input_batch(id,idempotency_key,request_fingerprint,name,flowkit_project_id,orientation,material,image_prompt,clip_prompts,materialization_key,materialized_at) SELECT ?,?,?,'Disposable batch',flowkit_project_id,'HORIZONTAL','realistic','test','[\"move\"]',?,'2026-01-01' FROM production_job WHERE id=?",(bid,bid,bid,bid,job_ids[0]))
    for n,jid in enumerate(job_ids,1):
        await db.execute("INSERT INTO production_input_batch_item(id,input_batch_id,position,job_id,original_filename) VALUES(?,?,?,?,?)",(str(uuid4()),bid,n,jid,'source.png'))
    await db.commit();return bid

@pytest.mark.parametrize('kind',['generator','output'])
async def test_actual_os_writer_blocks_whole_scope_then_release_allows(context,kind):
    from agent.services.production_finalize import output_lock
    client,db,out,_=context
    first,path=await draft(db,out,'WAITING_CONNECTION');second,other=await draft(db,out,'FAILED')
    bid=await batch(db,[first,second])
    async def blocked():
        preview,result=await plan(client,{'job_ids':[second]})
        assert result.status_code==409,result.text
        assert preview['summary']['selected_jobs']==2
        assert path.exists() and other.exists()
        assert any(r['reason'] in ('LOCAL_WRITER_ACTIVE','OUTPUT_LOCK_ACTIVE') for r in preview['jobs'])
    if kind=='generator':
        async with lifecycle.writer(first) as allowed:
            assert allowed
            await blocked()
    else:
        with output_lock(first) as allowed:
            assert allowed
            await blocked()
    p,r=await plan(client,{'job_ids':[second]});assert r.status_code==200,r.text
    assert (await execute(client,r.json())).status_code==200
    assert not await production_input.get(bid) and not path.exists() and not other.exists()

async def test_writer_start_after_preview_blocks_before_unlink(context):
    client,db,out,_=context;jid,path=await draft(db,out)
    _,r=await plan(client,{'job_ids':[jid]});assert r.status_code==200
    async with lifecycle.writer(jid) as allowed:
        assert allowed
        result=await execute(client,r.json());assert result.status_code==409
        assert path.exists() and await production.get_job(jid)

async def test_reopen_tombstones_block_worker_upload_cache_and_key_resurrection(context,monkeypatch):
    from agent.worker import processor
    client,db,out,_=context;jid,path=await draft(db,out,'WAITING_CONNECTION')
    rid,aid=await attempt(db,jid,state='PROCESSING',req_state='PROCESSING',op=str(uuid4()))
    oldjob=await production.get_job(jid);oldreq=await production._one(db,'SELECT * FROM request WHERE id=?',(rid,))
    _,r=await plan(client,{'job_ids':[jid]});res=await execute(client,r.json());assert res.status_code==200,res.text
    await schema.close_db();await schema.init_db();db=await schema.get_db()
    assert not await production.get_job(jid) and not path.exists()
    assert await lifecycle.fenced(db,'JOB',jid) and await lifecycle.fenced(db,'REQUEST',rid)
    assert await workflow.generation_success(rid,str(uuid4()),'https://example.invalid/result') is False
    await workflow.generation_failure(rid,{'error':'late error'})
    assert await workflow.recover_generation(oldreq) is True
    assert await workflow.claim_generation(rid) is False
    await workflow.finish_upload({'job_id':jid,'asset_id':oldjob['references'][0]['id'],'attempt_id':aid},media_id=str(uuid4()))
    await assets.save_asset(oldjob['references'][0]['id'],local_path=str(path))
    with pytest.raises(assets.OutputError): await assets._allow_local_cache(oldjob['references'][0])
    async with lifecycle.writer(jid) as allowed: assert not allowed
    live=AsyncMock(side_effect=AssertionError('must not reach remote worker'))
    monkeypatch.setattr(processor,'_process_one_live',live)
    await processor._process_one(oldreq)
    live.assert_not_called()
    assert not path.exists() and not await production.get_job(jid)
    with pytest.raises(sqlite3.IntegrityError,match='PRODUCTION_DELETED'):
        await db.execute("INSERT INTO request(id,type) VALUES(?,'GENERATE_IMAGE')",(rid,))
    await db.rollback()
    with pytest.raises(sqlite3.IntegrityError,match='PRODUCTION_DELETED'):
        await db.execute("INSERT INTO production_job(id,name,flowkit_project_id,orientation,material,image_prompt) VALUES(?,'old',?,'HORIZONTAL','realistic','test')",(jid,oldjob['flowkit_project_id']))
    await db.rollback()
    # Idempotent migration keeps deletion evidence and all unrelated records.
    before=await production._rows(db,'SELECT * FROM production_delete_marker ORDER BY kind,entity_id')
    await lifecycle.migrate(db)
    assert before==await production._rows(db,'SELECT * FROM production_delete_marker ORDER BY kind,entity_id')
    assert (await execute(client,r.json())).json()==res.json()
    assert not await (await db.execute('PRAGMA foreign_key_check')).fetchall()

async def test_mixed_batch_expands_deduplicates_retires_history_preserves_library(context,video):
    client,db,out,_=context
    completed,a=await seed(db,out,video)
    failed,p1=await draft(db,out,'FAILED');waiting,p2=await draft(db,out,'WAITING_CONNECTION');fresh,p3=await draft(db,out)
    bid=await batch(db,[completed,failed,waiting,fresh])
    from tests.unit.test_production_cleanup_preview import write
    import hashlib
    input_id=str(uuid4());source=write(out/'production-input'/bid/'refs'/(input_id+'.png'),b'source')
    item=await production._one(db,'SELECT id FROM production_input_batch_item WHERE job_id=?',(completed,))
    await db.execute("INSERT INTO production_input_asset(id,input_batch_id,item_id,role,local_path,sha256,metadata) VALUES(?,?,?,'REF_A',?,?,?)",(input_id,bid,item['id'],str(source),hashlib.sha256(b'source').hexdigest(),json.dumps({'size_bytes':6})))
    await db.execute("UPDATE production_asset SET metadata=json_set(metadata,'$.input_asset_id',?) WHERE id=?",(input_id,a['REFERENCE']['id']))
    rid,aid=await attempt(db,waiting,state='PROCESSING',req_state='PROCESSING',op=str(uuid4()))
    execution=str(uuid4())
    await db.execute("INSERT INTO production_batch(id,idempotency_key,source,request_fingerprint,input_batch_id) VALUES(?,?,'SELECTED','fixture',?)",(execution,execution,bid))
    for n,jid in enumerate([completed,failed,waiting,fresh],1):
        await db.execute('INSERT INTO production_batch_item(batch_id,job_id,position,dispatched_at) VALUES(?,?,?,?)',(execution,jid,n,'2026-01-01'))
    await db.commit()
    final=a['FINAL_VIDEO']['path'];manifest=final.with_name('final.json').read_bytes()
    p,r=await plan(client,{'job_ids':[failed,waiting]});assert r.status_code==200,r.text
    assert p['summary']['selected_jobs']==4 and p['summary']['expanded_batches']==1 and p['summary']['directly_selected_jobs']==2
    assert p['summary']['permanent_jobs']==3 and p['summary']['archive_jobs']==1
    res=await execute(client,r.json());assert res.status_code==200,res.text
    assert res.json()['receipt']['management_complete']
    assert final.read_bytes()==video and final.with_name('final.json').read_bytes()==manifest
    ref=(await production.get_job(completed))['references'][0]
    assert 'input_asset_id' not in ref['metadata']
    assert ref['metadata']['retired_input_source']=={'input_batch_id':bid,'input_asset_id':input_id}
    assert not source.exists()
    assert not await production_input.get(bid) and not await production_batch.get_batch(execution)
    assert all([not await production.get_job(jid) for jid in [failed,waiting,fresh]])
    assert (await client.get('/api/production/jobs')).json()==[]
    listed=(await client.get('/api/production/jobs',params={'status':'COMPLETED','include_archived_completed':True})).json()
    assert [j['id'] for j in listed]==[completed]
    assert (await client.get(listed[0]['final_video']['file_url']+'?download=true')).content==video
    assert not await (await db.execute('PRAGMA foreign_key_check')).fetchall()
    assert await lifecycle.fenced(db,'INPUT_KEY',bid) and await lifecycle.fenced(db,'EXECUTION_KEY',execution)
    assert not await production_input.materialize(bid,'production-materialize:'+bid)

async def test_expansion_has_no_page_limit_and_cancel_is_read_only(context):
    client,db,out,_=context
    ids=[]
    for n in range(105):
        jid,_=await draft(db,out);ids.append(jid)
    bid=await batch(db,ids)
    p=(await client.post(URL,json={'scope':{'job_ids':[ids[-1]]},'manage_jobs':True})).json()
    assert p['scope']['job_ids']==sorted(ids) and p['summary']['selected_jobs']==105
    assert p['scope']['input_batch_ids']==[bid]
    assert not await production._one(db,'SELECT 1 FROM production_delete_marker')
    assert not await production._one(db,'SELECT 1 FROM production_cleanup_run')
    assert len((await production_input.get(bid))['jobs'])==105

async def test_dead_process_releases_lease_without_age_heuristic(context):
    import subprocess,sys
    client,db,out,_=context;jid,path=await draft(db,out)
    lease=out/'production'/jid/('.writer-'+str(uuid4())+'.lock')
    code="from pathlib import Path;from agent.services.production_lifecycle import lease_file;import sys;ctx=lease_file(Path(sys.argv[1]),True);ctx.__enter__();print('locked',flush=True);sys.stdin.read();import os;os._exit(0)"
    child=subprocess.Popen([sys.executable,'-B','-c',code,str(lease)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True)
    try:
        assert child.stdout.readline().strip()=='locked'
        assert not lifecycle.writers_idle(out/'production',jid)
        # Closing stdin makes the actual interpreter exit without cleanup. On
        # Windows a venv launcher may be a different PID from that interpreter.
        child.communicate('exit',timeout=10)
    finally:
        if child.poll() is None: child.kill();child.wait(timeout=10)
    assert lifecycle.writers_idle(out/'production',jid)
    p,r=await plan(client,{'job_ids':[jid]});assert r.status_code==200,r.text
    assert (await execute(client,r.json())).status_code==200 and not path.exists()

async def test_stale_transfer_flags_and_exact_partial_files_do_not_block(context):
    from tests.unit.test_production_cleanup_preview import write
    client,db,out,_=context;jid,path=await draft(db,out,'WAITING_CONNECTION')
    job=await production.get_job(jid);aid=str(uuid4());cid=job['clips'][0]['id']
    await db.execute("INSERT INTO production_asset(id,job_id,kind,clip_id,metadata) VALUES(?,?,'CLIP',?,?)",(aid,jid,cid,json.dumps({'download_status':'PROCESSING'})))
    await db.execute('UPDATE production_clip SET output_asset_id=? WHERE id=?',(aid,cid))
    await db.execute("UPDATE production_asset SET metadata=json_set(metadata,'$.upload_status','PROCESSING') WHERE job_id=? AND kind='REFERENCE'",(jid,));await db.commit()
    partial=write(out/'production'/jid/'clips'/('001-'+aid+'.part.mp4'),b'partial')
    image=write(out/'production'/jid/'generated'/(str(uuid4())+'.part'),b'partial image')
    unknown=write(out/'production'/jid/'generated'/'user.txt',b'keep')
    p,r=await plan(client,{'job_ids':[jid]});assert r.status_code==200,r.text
    assert p['summary']['temps']==2
    result=await execute(client,r.json());assert result.status_code==200,result.text
    assert result.json()['receipt']['deleted_bytes']==5+7+13
    assert not partial.exists() and not image.exists() and not path.exists()
    assert unknown.read_bytes()==b'keep'

async def test_surviving_execution_batch_has_consistent_live_counts(context):
    client,db,out,_=context;one,p1=await draft(db,out);two,p2=await draft(db,out)
    bid=str(uuid4())
    await db.execute("INSERT INTO production_batch(id,idempotency_key,source,request_fingerprint) VALUES(?,?,'SELECTED','fixture')",(bid,bid))
    for n,jid in enumerate([one,two],1): await db.execute('INSERT INTO production_batch_item(batch_id,job_id,position) VALUES(?,?,?)',(bid,jid,n))
    await db.commit()
    _,r=await plan(client,{'job_ids':[one]});res=await execute(client,r.json());assert res.status_code==200,res.text
    remaining=await production_batch.get_batch(bid)
    assert remaining['total_items']==1 and remaining['deleted_items']==1
    assert [i['job_id'] for i in remaining['items']]==[two]
    assert p2.exists() and not p1.exists()
    assert not await (await db.execute('PRAGMA foreign_key_check')).fetchall()

async def test_old_bulk_creation_receipt_cannot_resurrect_deleted_owner(context):
    from tests.unit.test_production_bulk import payload
    client,db,out,_=context
    body=payload(1)
    project=(await production._one(db,'SELECT id FROM project'))['id']
    body['jobs'][0]['flowkit_project_id']=project
    key=str(uuid4())
    made=await client.post('/api/production/jobs/bulk',json=body,headers={'Idempotency-Key':key});assert made.status_code==201,made.text
    jid=made.json()['jobs'][0]['job']['id']
    _,run=await plan(client,{'job_ids':[jid]});assert run.status_code==200,run.text
    result=await execute(client,run.json());assert result.status_code==200,result.text
    replay=await client.post('/api/production/jobs/bulk',json=body,headers={'Idempotency-Key':key})
    # Bulk API maps domain validation (not key/body collision) to 422.
    assert replay.status_code==422,replay.text
    assert replay.json()['detail']=='This creation receipt contains deleted jobs; it cannot be replayed.'
    assert not await production.get_job(jid)
    assert await production._one(db,'SELECT 1 FROM production_bulk_receipt WHERE idempotency_key=?',(key,))

async def test_additive_migration_preserves_existing_data_and_backup_recovery(context):
    import aiosqlite
    client,db,out,dbpath=context;jid,path=await draft(db,out)
    # Simulate the pre-feature schema only on this disposable database.
    await db.executescript('DROP TRIGGER production_no_resurrect_job; DROP TRIGGER production_no_resurrect_request; DROP TRIGGER production_no_resurrect_input; DROP TABLE production_delete_marker; DROP TABLE production_delete_migration;')
    before=await production.get_job(jid)
    backup=dbpath.with_name('pre-feature-backup.db')
    async with aiosqlite.connect(backup) as destination: await db.backup(destination)
    await lifecycle.migrate(db)
    assert await production.get_job(jid)==before and path.read_bytes()==b'image'
    assert await production._rows(db,'SELECT version FROM production_delete_migration')==[{'version':1}]
    assert not await (await db.execute('PRAGMA foreign_key_check')).fetchall()
    async with aiosqlite.connect(backup) as original:
        assert (await (await original.execute('SELECT id FROM production_job')).fetchone())[0]==jid
        assert not await (await original.execute("SELECT name FROM sqlite_master WHERE name='production_delete_marker'")).fetchone()

async def test_writer_rechecks_deletion_after_registration_gate_acquired(context,monkeypatch):
    from contextlib import contextmanager
    from agent.services import production_finalize
    client,db,out,dbpath=context;jid,path=await draft(db,out)
    original=production_finalize.output_lock
    @contextmanager
    def interleaved(job_id):
        # Other process commits after the initial read but before lock acquisition.
        with sqlite3.connect(dbpath) as other:
            other.execute("INSERT INTO production_delete_marker(kind,entity_id,run_id) VALUES('JOB',?,'fixture')",(jid,))
        with original(job_id) as gate: yield gate
    monkeypatch.setattr(production_finalize,'output_lock',interleaved)
    async with lifecycle.writer(jid) as allowed: assert not allowed
    assert not list(path.parent.parent.glob('.writer-*.lock'))

async def test_fence_commit_failure_rolls_back_before_unlink_and_is_recoverable(context,monkeypatch):
    from agent.services import production_cleanup_universal as policy
    client,db,out,_=context;jid,path=await draft(db,out)
    _,r=await plan(client,{'job_ids':[jid]});run=r.json()
    original=policy.fence
    async def fail(db,run):
        await original(db,run)
        raise RuntimeError('disposable fixture fence failure')
    monkeypatch.setattr(policy,'fence',fail)
    with pytest.raises(RuntimeError,match='fence failure'): await execute(client,run)
    assert not db.in_transaction and path.exists()
    assert not await lifecycle.fenced(db,'JOB',jid)
    saved=(await client.get(URL+'/'+run['id'])).json()
    assert saved['can_resume'] and saved['items'][0]['result_status']=='PENDING'
    monkeypatch.setattr(policy,'fence',original)
    result=await execute(client,run);assert result.status_code==200,result.text
    assert not path.exists() and not await production.get_job(jid)
