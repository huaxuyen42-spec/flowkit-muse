"""Inactive deletion evidence: disposable DB/media, no external operations."""
from uuid import uuid4
import pytest
from agent.db import production, production_workflow as workflow
from agent.services import production_assets as assets, production_cleanup_execution as executor
from tests.unit.test_production_cleanup_unified import context,video,seed,draft,plan,execute,snapshot,isolation,URL  # noqa: F401

async def attempt(db,jid,*,state='PENDING',req_state='PENDING',error=None,dispatched=None,op=None,media=None):
    rid,aid=str(uuid4()),str(uuid4())
    await db.execute("INSERT INTO request(id,type,status,error_message,request_id,media_id,output_url) VALUES(?,'GENERATE_IMAGE',?,?,?,?,?)",(rid,req_state,error,op,media,'https://example.invalid/media' if media else None))
    await db.execute("INSERT INTO production_attempt(id,job_id,stage,attempt_number,status,request_id,dispatched_at,external_operation_id) VALUES(?,?,'GENERATING_IMAGE',1,?,?,?,?)",(aid,jid,state,rid,dispatched,op))
    await db.commit();return rid,aid

@pytest.mark.parametrize('kind',['none','pending-request','presend-rejected','released-upload'])
async def test_waiting_unsent_removed_with_owned_files_and_stale_queue_blocked(context,monkeypatch,kind):
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    jid,path=await draft(db,out,'WAITING_CONNECTION');rid=None
    if kind in ('pending-request','presend-rejected'):
        rid,aid=await attempt(db,jid)
        if kind=='presend-rejected':
            await db.execute("UPDATE production_attempt SET dispatched_at='2026-01-01',operation_started_at='2026-01-01',status='PROCESSING' WHERE id=?",(aid,));await db.commit()
            await workflow.generation_failure(rid,{'error':'NO_FLOW_TAB'})
    elif kind=='released-upload':
        ref=(await production.get_job(jid))['references'][0];aid=str(uuid4())
        await db.execute("INSERT INTO production_attempt(id,job_id,asset_id,stage,attempt_number,status,dispatched_at) VALUES(?,?,?,'PREPARING',1,'PROCESSING','2026-01-01')",(aid,jid,ref['id']));await db.commit()
        await workflow.release_unsent_upload({'job_id':jid,'asset_id':ref['id'],'attempt_id':aid})
    p,r=await plan(client,{'job_ids':[jid]});assert r.status_code==200,r.text
    assert p['jobs'][0]['inactivity']=='LOCAL_FENCE'
    result=await execute(client,r.json());assert result.status_code==200,result.text
    assert not await production.get_job(jid) and not path.exists()
    assert result.json()['receipt']['deleted_bytes']==5
    if rid: assert await workflow.claim_generation(rid) is False
    assert (await execute(client,r.json())).json()==result.json()

@pytest.mark.parametrize('kind',['claim','operation','hold','missing-history','stalled','verification','upload'])
async def test_stale_flags_and_possible_external_work_are_locally_fenced(context,kind):
    client,db,out,_=context;jid,path=await draft(db,out,'WAITING_CONNECTION')
    if kind=='missing-history':
        await db.execute('UPDATE production_job SET error=? WHERE id=?',(workflow.UNKNOWN,jid));await db.commit()
    elif kind=='upload':
        ref=(await production.get_job(jid))['references'][0]
        await db.execute("INSERT INTO production_attempt(id,job_id,asset_id,stage,attempt_number,status,dispatched_at) VALUES(?,?,?,'PREPARING',1,'PROCESSING','2026-01-01')",(str(uuid4()),jid,ref['id']));await db.commit()
    else:
        rid,aid=await attempt(db,jid,state='PROCESSING' if kind=='claim' else 'FAILED' if kind=='hold' else 'PENDING',req_state='FAILED' if kind=='hold' else 'PENDING',error=workflow.HOLD if kind=='hold' else None,dispatched='2026-01-01' if kind=='claim' else None,op=str(uuid4()) if kind=='operation' else None)
        if kind=='stalled': await db.execute("UPDATE production_attempt SET stalled_at='2026-01-01' WHERE id=?",(aid,))
        if kind=='verification': await db.execute("UPDATE request SET verification_started_at='2026-01-01' WHERE id=?",(rid,))
        await db.commit()
    before=await snapshot(db);p,r=await plan(client,{'job_ids':[jid]})
    assert r.status_code==200 and p['jobs'][0]['inactivity']=='LOCAL_FENCE'
    result=await execute(client,r.json());assert result.status_code==200,result.text
    assert not path.exists() and not await production.get_job(jid)

@pytest.mark.parametrize('outcome',['success','definitive-failure','exact-rejection'])
async def test_reconciled_waiting_terminal_evidence_allows_delete(context,monkeypatch,outcome):
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    jid,path=await draft(db,out,'WAITING_CONNECTION')
    rid,aid=await attempt(db,jid,state='FAILED',req_state='FAILED',error=workflow.HOLD,dispatched='2026-01-01')
    p=(await client.post(URL,json={'scope':{'job_ids':[jid]},'manage_jobs':True})).json()
    assert p['jobs'][0]['decision']=='ELIGIBLE'
    # Simulate the already-supported durable result writer; no remote calls.
    if outcome=='success':
        await db.execute("UPDATE request SET status='COMPLETED',media_id=?,output_url='https://example.invalid/media',error_message=NULL WHERE id=?",(str(uuid4()),rid))
        await db.execute("UPDATE production_attempt SET status='COMPLETED' WHERE id=?",(aid,));await db.commit()
    else:
        await workflow.generation_failure(rid,{'error':'operation failed' if outcome=='definitive-failure' else workflow.UNUSUAL_ACTIVITY})
    p,r=await plan(client,{'job_ids':[jid]});assert r.status_code==200,r.text
    assert p['jobs'][0]['inactivity']=='LOCAL_FENCE'
    assert (await execute(client,r.json())).status_code==200
    assert not await production.get_job(jid) and not path.exists()

async def test_claim_after_preview_makes_confirmation_stale(context,monkeypatch):
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    jid,path=await draft(db,out,'WAITING_CONNECTION');rid,aid=await attempt(db,jid)
    _,r=await plan(client,{'job_ids':[jid]});assert r.status_code==200,r.text
    assert await workflow.claim_generation(rid) is True
    res=await execute(client,r.json());assert res.status_code==409
    assert path.exists() and await production.get_job(jid)

async def test_partial_cleanup_blocks_clip_retry_without_new_request(context,monkeypatch):
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    jid,path=await draft(db,out,'WAITING_CONNECTION');_,r=await plan(client,{'job_ids':[jid]})
    def fail(path):raise PermissionError('fixture')
    monkeypatch.setattr(executor,'_unlink',fail)
    assert (await execute(client,r.json())).json()['lifecycle']=='COMPLETED_WITH_ERRORS'
    before=await snapshot(db)
    with pytest.raises(production.ProductionValidationError): await workflow.retry_stalled_clip(jid,1)
    assert before==await snapshot(db)


async def test_old_unified_receipt_without_new_explanation_remains_executable(context,monkeypatch):
    import json
    from agent.db import production_cleanup as repo
    from agent.services.production_cleanup_scoped import fingerprint
    from agent.services import production_cleanup_universal as current, production_cleanup_unified as legacy
    for name in ('POLICY','preview_scope','snapshot','inspect_files'):
        monkeypatch.setattr(current,name,getattr(legacy,name))
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    jid,path=await draft(db,out);_,r=await plan(client,{'job_ids':[jid]});run=r.json()
    policy=run['policy_snapshot']
    for row in policy['preview']['jobs']: row.pop('inactivity',None)
    run['candidate_fingerprint']=fingerprint(policy,run['items'])
    await db.execute('UPDATE production_cleanup_run SET policy_snapshot=?,candidate_fingerprint=? WHERE id=?',(json.dumps(policy),run['candidate_fingerprint'],run['id']));await db.commit()
    res=await execute(client,run);assert res.status_code==200,res.text
    assert not await production.get_job(jid) and not path.exists()

async def test_mixed_batch_keeps_mapping_and_completed_sibling_final(context,video,monkeypatch):
    from tests.unit.test_production_cleanup_preview import link_batch
    from agent.db import production_input
    client,db,out,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',out)
    one=await seed(db,out,video);two=await seed(db,out,video)
    bid=await link_batch(db,out,[one,two])
    await db.execute("UPDATE production_job SET status='WAITING_CONNECTION' WHERE id=?",(two[0],));await db.commit()
    before=await snapshot(db);original=one[1]['FINAL_VIDEO']['path'].read_bytes()
    p,r=await plan(client,{'input_batch_id':bid});assert r.status_code==409
    assert before==await snapshot(db)
    assert await production_input._materialization_state(db,bid)=='MATERIALIZED'
    assert one[1]['FINAL_VIDEO']['path'].read_bytes()==original
    assert (await client.get((await production.get_job(one[0]))['final_video']['file_url'])).content==original
