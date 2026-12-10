"""Unified cleanup acceptance on disposable SQLite and fixture media only."""
import json
from uuid import uuid4
from unittest.mock import AsyncMock
import pytest
from agent.db import production, schema, production_workflow as workflow
from agent.services import production_assets as assets, production_cleanup_execution as executor
from tests.unit.test_production_cleanup_preview import context,video,seed,snapshot,PROJECT_ID,write  # noqa:F401
from tests.unit.test_production_cleanup_scoped import execute

URL='/api/production/cleanup/dry-runs'

@pytest.fixture(autouse=True)
def isolation(monkeypatch):
    def forbidden(*a,**k): raise AssertionError('No remote requests permitted')
    monkeypatch.setattr('socket.create_connection',forbidden)

async def plan(client,scope):
    r=await client.post(URL,json={'scope':scope,'manage_jobs':True});assert r.status_code==200,r.text
    p=r.json()
    r=await client.post(URL,json={'scope':scope,'manage_jobs':True,'preview_fingerprint':p['fingerprint']},headers={'Idempotency-Key':str(uuid4())})
    return p,r

async def draft(db,output,status='DRAFT'):
    jid,cid,aid=[str(uuid4()) for _ in range(3)]
    await db.execute("INSERT INTO production_job(id,name,flowkit_project_id,orientation,material,image_prompt,status) VALUES(?,'Disposable',?,'HORIZONTAL','realistic','test',?)",(jid,PROJECT_ID,status))
    await db.execute("INSERT INTO production_clip(id,job_id,position,prompt) VALUES(?,?,1,'move')",(cid,jid))
    path=write(output/'production'/jid/'references/source.png',b'image')
    import hashlib
    meta={'sha256':hashlib.sha256(b'image').hexdigest(),'size_bytes':5,'local_verified':True,'content_type':'image/png'}
    await db.execute("INSERT INTO production_asset(id,job_id,kind,position,local_path,metadata,reference_role) VALUES(?,?,'REFERENCE',1,?,?,'LEGACY')",(aid,jid,str(path),json.dumps(meta)))
    await db.commit();return jid,path

async def test_completed_archives_and_keeps_final_search_playback_delivery(context,video,monkeypatch):
    from agent.db import production_delivery
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    jid,a=await seed(db,out,video)
    meta={**a['FINAL_VIDEO']['meta'],**assets.probe(a['FINAL_VIDEO']['path'])}
    await db.execute('UPDATE production_asset SET metadata=? WHERE id=?',(json.dumps(meta),a['FINAL_VIDEO']['id']));await db.commit()
    delivery,_=await production_delivery.create_delivery(jid,str(uuid4()))
    before=await snapshot(db);manifest=a['FINAL_VIDEO']['path'].with_name('final.json').read_bytes()
    p,r=await plan(client,{'job_ids':[jid]});assert r.status_code==200,r.text
    assert p['summary']['archive_jobs']==1 and p['summary']['permanent_jobs']==0
    res=await execute(client,r.json());assert res.status_code==200,res.text
    assert res.json()['receipt']['job_results'][0]['outcome']=='ARCHIVED'
    assert (await client.get('/api/production/jobs')).json()==[]
    listed=(await client.get('/api/production/jobs',params={'status':'COMPLETED','include_archived_completed':True,'search':'Preview'})).json()
    assert len(listed)==1 and listed[0]['id']==jid
    assert (await client.get(listed[0]['final_video']['file_url']+'?download=true')).content==video
    assert a['FINAL_VIDEO']['path'].read_bytes()==video and a['FINAL_VIDEO']['path'].with_name('final.json').read_bytes()==manifest
    assert await production_delivery.get(delivery['id'])==delivery
    after=await snapshot(db)
    assert before['production_attempt']==after['production_attempt'] and before['production_clip']==after['production_clip']

@pytest.mark.parametrize('reference_present',[False,True])
async def test_already_cleaned_can_archive_and_dispose_reference_copy(context,video,monkeypatch,reference_present):
    from tests.unit.test_production_cleanup_scoped import plan as old_plan
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    jid,a=await seed(db,out,video);old=await old_plan(client,[jid]);assert (await execute(client,old)).status_code==200
    if not reference_present: a['REFERENCE']['path'].unlink()
    expected=6 if reference_present else 0
    p,r=await plan(client,{'job_ids':[jid]});assert r.status_code==200,r.text
    assert p['summary']['candidate_bytes']==expected and p['jobs'][0]['already_cleaned']
    result=await execute(client,r.json());assert result.status_code==200,result.text
    assert result.json()['receipt']['deleted_bytes']==expected and (await production.get_job(jid))['archived_at']
    assert (await execute(client,r.json())).json()==result.json()

@pytest.mark.parametrize('state',['DRAFT','FAILED'])
async def test_standalone_permanent_delete_owned_file(context,monkeypatch,state):
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    jid,path=await draft(db,out,state)
    p,r=await plan(client,{'job_ids':[jid]});assert r.status_code==200,r.text
    res=await execute(client,r.json());assert res.status_code==200,res.text
    assert not path.exists() and await production.get_job(jid) is None
    assert res.json()['receipt']['deleted_bytes']==5 and res.json()['receipt']['job_results'][0]['outcome']=='DELETED'
    assert (await client.get('/api/production/jobs/'+jid)).status_code==404
    assert (await execute(client,r.json())).json()==res.json()
    assert not await (await db.execute('PRAGMA foreign_key_check')).fetchall()

@pytest.mark.parametrize('state',['WAITING_CONNECTION','GENERATING_IMAGE','GENERATING_CLIPS','PREPARING','FINALIZING'])
async def test_inactive_stored_labels_do_not_block(context,state):
    client,db,out,_=context;jid,path=await draft(db,out,state)
    p,r=await plan(client,{'job_ids':[jid]})
    assert r.status_code==200 and p['jobs'][0]['inactivity']=='LOCAL_FENCE'
    result=await execute(client,r.json());assert result.status_code==200,result.text
    assert not path.exists() and not await production.get_job(jid)

async def test_failed_unknown_remote_operation_locally_fenced(context):
    client,db,out,_=context;jid,path=await draft(db,out,'FAILED');rid,aid=str(uuid4()),str(uuid4())
    await db.execute("INSERT INTO request(id,type,status,request_id,error_message) VALUES(?,'GENERATE_IMAGE','FAILED',?,'PRODUCTION_OUTCOME_UNKNOWN')",(rid,str(uuid4())))
    await db.execute("INSERT INTO production_attempt(id,job_id,stage,attempt_number,status,request_id,dispatched_at) VALUES(?,?,'GENERATING_IMAGE',1,'FAILED',?,'2026-01-01')",(aid,jid,rid));await db.commit()
    p,r=await plan(client,{'job_ids':[jid]})
    assert r.status_code==200,r.text
    assert (await execute(client,r.json())).status_code==200
    assert not path.exists() and not await production.get_job(jid)

async def test_partial_files_no_false_delete_claim_and_explicit_retry(context,monkeypatch):
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    one,p1=await draft(db,out);two,p2=await draft(db,out,'FAILED')
    _,r=await plan(client,{'job_ids':[one,two]});assert r.status_code==200,r.text
    unlink=executor._unlink
    def fail(path):
        if path==p1:raise PermissionError('fixture')
        unlink(path)
    monkeypatch.setattr(executor,'_unlink',fail)
    res=await execute(client,r.json());assert res.status_code==200,res.text
    assert res.json()['lifecycle']=='COMPLETED_WITH_ERRORS' and res.json()['receipt']['deleted_bytes']==5
    assert await production.get_job(one) and await production.get_job(two)
    assert {x['outcome'] for x in res.json()['receipt']['job_results']}=={'FILES_PARTIAL','WAITING_FOR_SCOPE'}
    with pytest.raises(production.ProductionValidationError):await workflow.run_job(one)
    assert await workflow.reconcile(two,connected=True,batch=True,effective_prompts={}) is None
    before=await snapshot(db);assert (await client.get(URL+'/'+r.json()['id'])).status_code==200;assert before==await snapshot(db)
    monkeypatch.setattr(executor,'_unlink',unlink)
    res=await execute(client,r.json(),'retry');assert res.status_code==200,res.text
    assert res.json()['receipt']['deleted_bytes']==10 and await production.get_job(one) is None and await production.get_job(two) is None

async def test_stale_mixed_scope_never_silently_skips(context,video,monkeypatch):
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    done,a=await seed(db,out,video);jid,path=await draft(db,out)
    p,r=await plan(client,{'job_ids':[done,jid]});assert r.status_code==200,r.text
    await db.execute("UPDATE production_job SET status='PREPARING' WHERE id=?",(jid,));await db.commit()
    res=await execute(client,r.json());assert res.status_code==409
    assert a['CLIP']['path'].exists() and path.exists() and not (await production.get_job(done))['archived_at']

async def test_shared_and_external_reference_bytes_preserved(context,monkeypatch):
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    jid,path=await draft(db,out);other,otherpath=await draft(db,out)
    await db.execute('UPDATE production_asset SET local_path=? WHERE job_id=?',(str(path),other));await db.commit()
    p,r=await plan(client,{'job_ids':[jid]});assert r.status_code==200,r.text
    assert p['summary']['candidate_bytes']==0 and p['summary']['excluded_files']==1
    res=await execute(client,r.json());assert res.status_code==200,res.text
    assert path.read_bytes()==b'image' and await production.get_job(other)


@pytest.mark.parametrize('message',['PRODUCTION_OUTCOME_UNKNOWN','timeout','PUBLIC_ERROR_UNUSUAL_ACTIVITY'])
async def test_failed_without_dispatch_timestamp_is_locally_deletable(context,message):
    client,db,out,_=context;jid,path=await draft(db,out,'FAILED');rid,aid=str(uuid4()),str(uuid4())
    await db.execute("INSERT INTO request(id,type,status,error_message) VALUES(?,'GENERATE_IMAGE','FAILED',?)",(rid,message))
    await db.execute("INSERT INTO production_attempt(id,job_id,stage,attempt_number,status,request_id) VALUES(?,?,'GENERATING_IMAGE',1,'FAILED',?)",(aid,jid,rid));await db.commit()
    p,r=await plan(client,{'job_ids':[jid]})
    assert r.status_code==200,r.text
    assert (await execute(client,r.json())).status_code==200
    assert not path.exists() and not await production.get_job(jid)

async def test_failed_operation_local_graph_deleted_remote_evidence_retained(context,monkeypatch):
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    jid,path=await draft(db,out,'FAILED');rid,aid,op=str(uuid4()),str(uuid4()),str(uuid4())
    await db.execute("INSERT INTO request(id,type,status,request_id,error_message) VALUES(?,'GENERATE_IMAGE','FAILED',?,'Flow rejected or failed the production generation.')",(rid,op))
    await db.execute("INSERT INTO production_attempt(id,job_id,stage,attempt_number,status,request_id,external_operation_id,dispatched_at) VALUES(?,?,'GENERATING_IMAGE',1,'FAILED',?,?,'2026-01-01')",(aid,jid,rid,op));await db.commit()
    p,r=await plan(client,{'job_ids':[jid]});assert r.status_code==200,r.text
    assert p['jobs'][0]['remote_may_continue']
    res=await execute(client,r.json());assert res.status_code==200,res.text
    assert not await production.get_job(jid) and not path.exists()
    assert not await production._one(db,'SELECT 1 FROM request WHERE id=?',(rid,))
    assert res.json()['policy_snapshot']['history'][0]['attempts'][0]['external_operation_id']==op
    assert not await (await db.execute('PRAGMA foreign_key_check')).fetchall()

async def test_unlink_completed_db_finalization_crash_is_recoverable(context,monkeypatch):
    from agent.services import production_cleanup_universal as unified
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    jid,path=await draft(db,out);_,r=await plan(client,{'job_ids':[jid]});run=r.json()
    original=unified.finish
    async def fail(*args):
        await original(*args)
        raise RuntimeError('disposable fixture commit failure')
    monkeypatch.setattr(unified,'finish',fail)
    with pytest.raises(RuntimeError): await execute(client,run)
    assert not path.exists() and await production.get_job(jid)
    saved=(await client.get(URL+'/'+run['id'])).json()
    assert saved['lifecycle']=='EXECUTING' and saved['can_resume']
    assert saved['items'][0]['result_status']=='DELETED'
    with pytest.raises(production.ProductionValidationError): await production.duplicate_job(jid)
    monkeypatch.setattr(unified,'finish',original)
    result=await execute(client,run);assert result.status_code==200,result.text
    assert result.json()['receipt']['deleted_bytes']==5 and not await production.get_job(jid)

async def test_missing_final_still_blocks_zero_file_cleanup(context,video,monkeypatch):
    from tests.unit.test_production_cleanup_scoped import plan as old_plan
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    jid,a=await seed(db,out,video);old=await old_plan(client,[jid]);await execute(client,old)
    a['FINAL_VIDEO']['path'].unlink()
    p,r=await plan(client,{'job_ids':[jid]})
    assert r.status_code==409 and p['jobs'][0]['decision']=='UNRESOLVED' and p['jobs'][0]['reason']=='FINAL_UNVERIFIED'
    assert not (await production.get_job(jid))['archived_at']


async def test_zero_file_claim_blocks_older_delete_and_run(context,monkeypatch):
    from agent.services import production_cleanup_universal as unified
    from agent.db import production_management
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    jid,path=await draft(db,out);path.unlink()
    _,r=await plan(client,{'job_ids':[jid]});assert r.status_code==200,r.text
    original=unified.finish
    async def fail(*args): raise RuntimeError('fixture')
    monkeypatch.setattr(unified,'finish',fail)
    with pytest.raises(RuntimeError): await execute(client,r.json())
    assert not (await production_management.inspect(jid))['can_delete']
    assert (await client.delete('/api/production/jobs/'+jid)).status_code==409
    with pytest.raises(production.ProductionValidationError): await workflow.run_job(jid)
    monkeypatch.setattr(unified,'finish',original)
    result=await execute(client,r.json());assert result.status_code==200,result.text
    assert result.json()['receipt']['deleted_bytes']==0 and not await production.get_job(jid)

async def test_failed_owned_video_scene_and_request_graph_removed(context,monkeypatch):
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    jid,path=await draft(db,out,'FAILED')
    job=await production.get_job(jid)
    assert await workflow._mapping(db,job,{c['id']:'move' for c in job['clips']});await db.commit()
    job=await production.get_job(jid);vid=job['flowkit_video_id'];sid=job['clips'][0]['flowkit_scene_id'];rid,aid=str(uuid4()),str(uuid4())
    await db.execute("INSERT INTO request(id,type,status,video_id,scene_id,project_id,error_message) VALUES(?,'GENERATE_VIDEO','FAILED',?,?,?,'Flow rejected or failed the production generation.')",(rid,vid,sid,PROJECT_ID))
    await db.execute("INSERT INTO production_attempt(id,job_id,clip_id,stage,attempt_number,status,request_id) VALUES(?,?,?,'GENERATING_CLIPS',1,'FAILED',?)",(aid,jid,job['clips'][0]['id'],rid));await db.commit()
    _,r=await plan(client,{'job_ids':[jid]});assert r.status_code==200,r.text
    result=await execute(client,r.json());assert result.status_code==200,result.text
    assert not path.exists() and not await production.get_job(jid)
    for table,key in [('video',vid),('scene',sid),('request',rid)]:
        assert not await production._one(db,'SELECT 1 FROM '+table+' WHERE id=?',(key,))
    assert not await (await db.execute('PRAGMA foreign_key_check')).fetchall()

@pytest.mark.parametrize('unsafe',['hardlink','symlink','junction'])
async def test_noncompleted_linked_file_never_unlinked(context,monkeypatch,unsafe):
    from pathlib import Path
    from types import SimpleNamespace
    import os
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    jid,path=await draft(db,out)
    if unsafe=='hardlink':
        os.link(path,out/'other-link.png')
    elif unsafe=='symlink':
        original=Path.is_symlink
        monkeypatch.setattr(Path,'is_symlink',lambda p: p==path or original(p))
    else:
        original=Path.stat
        def stat(p,*args,**kwargs):
            if p==path.parent and kwargs.get('follow_symlinks') is False:
                return SimpleNamespace(st_file_attributes=0x400,st_mode=original(p).st_mode)
            return original(p,*args,**kwargs)
        monkeypatch.setattr(Path,'stat',stat)
    p,r=await plan(client,{'job_ids':[jid]})
    if unsafe=='hardlink':
        assert r.status_code==200,r.text
        result=await execute(client,r.json());assert result.status_code==200,result.text
        assert result.json()['receipt']['deleted_bytes']==0
    else: assert r.status_code==409
    assert path.read_bytes()==b'image'


async def test_state_change_between_scan_and_prepare_transaction_rejects(context,monkeypatch):
    from agent.services import production_cleanup_universal as unified
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    jid,path=await draft(db,out);scope={'job_ids':[jid]}
    p=(await client.post(URL,json={'scope':scope,'manage_jobs':True})).json()
    original=unified.preview_scope
    async def mutate(scope):
        result=await original(scope)
        await db.execute("UPDATE production_job SET image_prompt='changed' WHERE id=?",(jid,));await db.commit()
        return result
    monkeypatch.setattr(unified,'preview_scope',mutate)
    r=await client.post(URL,json={'scope':scope,'manage_jobs':True,'preview_fingerprint':p['fingerprint']},headers={'Idempotency-Key':str(uuid4())})
    assert r.status_code==409 and path.exists() and await production.get_job(jid)
    assert not await production._one(db,'SELECT 1 FROM production_cleanup_run')


async def test_shared_database_request_pointer_preserved_without_cascading_delete(context):
    client,db,out,_=context;jid,path=await draft(db,out,'FAILED');other,_=await draft(db,out)
    rid,aid=str(uuid4()),str(uuid4())
    await db.execute("INSERT INTO request(id,type,status,error_message) VALUES(?,'GENERATE_IMAGE','FAILED','Flow rejected or failed the production generation.')",(rid,))
    await db.execute("INSERT INTO production_attempt(id,job_id,stage,attempt_number,status,request_id) VALUES(?,?,'GENERATING_IMAGE',1,'FAILED',?)",(aid,jid,rid))
    await db.execute('UPDATE production_clip SET current_request_id=? WHERE job_id=?',(rid,other));await db.commit()
    before=await snapshot(db)
    p,r=await plan(client,{'job_ids':[jid]})
    assert r.status_code==200,r.text
    result=await execute(client,r.json());assert result.status_code==200,result.text
    assert not await production.get_job(jid) and not path.exists()
    assert await production._one(db,'SELECT 1 FROM request WHERE id=?',(rid,))
    assert (await production.get_job(other))['clips'][0]['current_request_id']==rid
