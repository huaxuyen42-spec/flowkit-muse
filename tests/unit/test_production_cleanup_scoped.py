"""Destructive tests are confined to disposable SQLite and synthetic local media."""
import json
import os
from pathlib import Path
from uuid import uuid4
from unittest.mock import AsyncMock

import pytest
from agent.db import production, schema
from agent.services import production_assets as assets, production_cleanup_execution as executor
from tests.unit.test_production_cleanup_preview import context, video, seed, link_batch, inspect, snapshot  # noqa: F401

URL='/api/production/cleanup/dry-runs'


async def plan(client,ids=None,batch=None):
    scope={'input_batch_id':batch} if batch else {'job_ids':ids}
    preview=await inspect(client,**scope)
    key=str(uuid4())
    r=await client.post(URL,json={'scope':scope,'preview_fingerprint':preview['fingerprint']},headers={'Idempotency-Key':key})
    assert r.status_code==200,r.text
    return r.json()


async def execute(client,run,action='execute'):
    return await client.post(URL+'/'+run['id']+'/'+action,json={'candidate_fingerprint':run['candidate_fingerprint']})


@pytest.fixture(autouse=True)
def no_remote(monkeypatch):
    def forbidden(*a,**k): raise AssertionError('No network allowed')
    monkeypatch.setattr('socket.create_connection',forbidden)


async def test_completed_cleanup_preserves_final_history_and_never_redownloads(context,video,monkeypatch):
    client,db,output,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',output)
    jid,a=await seed(db,output,video)
    original=await production.get_job(jid)
    preserved={p:p.read_bytes() for p in (a['REFERENCE']['path'],a['FINAL_VIDEO']['path'],a['FINAL_VIDEO']['path'].with_name('final.json'))}
    run=await plan(client,[jid])
    assert a['CLIP']['path'].exists() and a['GENERATED_IMAGE']['path'].exists()
    r=await execute(client,run);assert r.status_code==200,r.text
    receipt=r.json()['receipt']
    assert receipt['deleted_count']==2 and receipt['deleted_bytes']==len(video)+5
    assert not a['CLIP']['path'].exists() and not a['GENERATED_IMAGE']['path'].exists()
    assert all(p.read_bytes()==data for p,data in preserved.items())
    current=await production.get_job(jid)
    assert current['status']=='COMPLETED' and current['clips'][0]['status']=='COMPLETED'
    assert current['final_video']==original['final_video'] and current['attempts']==original['attempts']
    assert current['clips'][0]['output_video']['file_url'] is None
    assert current['generated_image']['metadata']['local_cleanup']['state']=='CLEANED'
    response=await client.get(current['final_video']['file_url'],headers={'Range':'bytes=0-15'})
    assert response.status_code==206 and response.content==video[:16]
    assert assets.probe(a['FINAL_VIDEO']['path'])['size_bytes']==len(video)
    flow=AsyncMock()
    assert (await client.get('/api/production/assets/'+a['GENERATED_IMAGE']['id']+'/file')).status_code==410
    with pytest.raises(assets.OutputError): await assets.ensure_generated_image(original['generated_image'],flow)
    with pytest.raises(assets.OutputError): await assets.ensure_clip(original,original['clips'][0],flow)
    flow.get_media.assert_not_called()
    repeat=await execute(client,run)
    assert repeat.json()['receipt']==receipt
    preview=await inspect(client,job_ids=[jid])
    assert preview['summary']['candidate_bytes']==0


async def test_stale_preview_blocks_all_jobs(context,video,monkeypatch):
    client,db,output,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',output)
    one=await seed(db,output,video);two=await seed(db,output,video)
    run=await plan(client,[one[0],two[0]])
    two[1]['FINAL_VIDEO']['path'].write_bytes(b'corrupt')
    r=await execute(client,run)
    assert r.status_code==409,r.text
    assert all(a['CLIP']['path'].exists() and a['GENERATED_IMAGE']['path'].exists() for _,a in [one,two])

@pytest.mark.parametrize('change',['status','pending-request','shared','hardlink','path','final-hash','new-member'])
async def test_revalidation_blocks_stale_unsafe_or_active(context,video,monkeypatch,change):
    client,db,output,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',output)
    one=await seed(db,output,video);jid,a=one
    bid=await link_batch(db,output,[one])
    run=await plan(client,batch=bid)
    if change=='status': await db.execute("UPDATE production_job SET status='WAITING_CONNECTION' WHERE id=?",(jid,))
    if change=='pending-request':
        rid=str(uuid4());await db.execute("INSERT INTO request(id,type,status) VALUES(?,'GENERATE_VIDEO','PENDING')",(rid,))
        await db.execute('UPDATE production_clip SET current_request_id=? WHERE job_id=?',(rid,jid))
    if change=='shared': await db.execute('UPDATE production_asset SET local_path=? WHERE id=?',(str(a['CLIP']['path']),a['REFERENCE']['id']))
    if change=='hardlink': os.link(a['CLIP']['path'],output/'hardlink.mp4')
    if change=='path': await db.execute('UPDATE production_asset SET local_path=? WHERE id=?',(str(a['FINAL_VIDEO']['path']),a['CLIP']['id']))
    if change=='final-hash': a['FINAL_VIDEO']['path'].with_name('final.json').write_text('{}')
    if change=='new-member': await db.execute('INSERT INTO production_input_batch_item(id,input_batch_id,position,original_filename) VALUES(?,?,2,?)',(str(uuid4()),bid,'new.png'))
    await db.commit()
    r=await execute(client,run);assert r.status_code==409,r.text
    assert a['CLIP']['path'].exists() and a['GENERATED_IMAGE']['path'].exists()
    receipt=(await client.get(URL+'/'+run['id'])).json()
    assert receipt['lifecycle']=='STALE'


async def test_partial_failure_retry_and_no_false_bytes(context,video,monkeypatch):
    client,db,output,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',output)
    jid,a=await seed(db,output,video);run=await plan(client,[jid])
    original=executor._unlink
    def fail(path):
        if path==a['CLIP']['path']: raise PermissionError('fixture is in use')
        original(path)
    monkeypatch.setattr(executor,'_unlink',fail)
    first=await execute(client,run);assert first.status_code==200,first.text
    assert first.json()['lifecycle']=='COMPLETED_WITH_ERRORS'
    assert first.json()['receipt']['deleted_bytes']==5 and first.json()['receipt']['failed_retryable_count']==1
    assert (await execute(client,run)).json()['receipt']==first.json()['receipt']
    monkeypatch.setattr(executor,'_unlink',original)
    second=await execute(client,run,'retry');assert second.status_code==200,second.text
    assert second.json()['receipt']['deleted_bytes']==5+len(video)
    assert second.json()['receipt']['deleted_count']==2
    assert (await execute(client,run,'retry')).json()['receipt']==second.json()['receipt']


async def test_crash_after_unlink_readonly_recovery_and_explicit_resume(context,video,monkeypatch):
    client,db,output,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',output)
    jid,a=await seed(db,output,video)
    # Match normal reference creation: legacy NULL roles are migrated on restart.
    await db.execute("UPDATE production_asset SET reference_role='LEGACY' WHERE kind='REFERENCE' AND job_id=?",(jid,));await db.commit()
    run=await plan(client,[jid])
    original=executor._unlink;deleted=[]
    def crash(path):
        original(path);deleted.append(path);raise RuntimeError('simulated process interruption after unlink')
    monkeypatch.setattr(executor,'_unlink',crash)
    with pytest.raises(RuntimeError): await execute(client,run)
    before=await snapshot(db)
    saved=(await client.get(URL+'/'+run['id'])).json()
    assert saved['lifecycle']=='EXECUTING' and saved['can_resume']
    assert await snapshot(db)==before and len(deleted)==1
    # Reopen simulates process restart; GET still never retries deletion.
    await schema.close_db();await schema.init_db()
    assert (await client.get(URL+'/'+run['id'])).json()['lifecycle']=='EXECUTING'
    monkeypatch.setattr(executor,'_unlink',original)
    resumed=await execute(client,run);assert resumed.status_code==200,resumed.text
    receipt=resumed.json()['receipt']
    assert receipt['already_absent_count']==1 and receipt['deleted_count']==1
    missing_size=5 if deleted[0]==a['GENERATED_IMAGE']['path'] else len(video)
    assert receipt['deleted_bytes']==len(video)+5-missing_size
    assert (await production.get_job(jid))['status']=='COMPLETED'


async def test_output_lock_blocks_other_cleanup_and_finalization(context,video,monkeypatch):
    client,db,output,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',output)
    jid,a=await seed(db,output,video);run=await plan(client,[jid])
    from agent.services.production_finalize import output_lock
    with output_lock(jid) as acquired:
        assert acquired
        response=await execute(client,run)
        assert response.status_code==409 and response.json()['detail']['code']=='OUTPUT_LOCK_ACTIVE'
    assert a['CLIP']['path'].exists()


async def test_tampered_item_cannot_remove_final(context,video,monkeypatch):
    client,db,output,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',output)
    jid,a=await seed(db,output,video);run=await plan(client,[jid])
    await db.execute('UPDATE production_cleanup_item SET relative_path=? WHERE run_id=?',(jid+'/final/final.mp4',run['id']));await db.commit()
    response=await execute(client,run)
    assert response.status_code==409
    assert a['FINAL_VIDEO']['path'].read_bytes()==video


async def test_prepare_idempotency_and_mixed_scope_never_execute(context,video,monkeypatch):
    client,db,output,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',output)
    jid,a=await seed(db,output,video);draft,_=await seed(db,output,video,'DRAFT')
    scope={'job_ids':[jid,draft]};p=await inspect(client,**scope)
    result=await client.post(URL,json={'scope':scope,'preview_fingerprint':p['fingerprint']},headers={'Idempotency-Key':str(uuid4())})
    assert result.status_code==409
    scope={'job_ids':[jid]};p=await inspect(client,**scope);key=str(uuid4())
    body={'scope':scope,'preview_fingerprint':p['fingerprint']};headers={'Idempotency-Key':key}
    first=await client.post(URL,json=body,headers=headers);second=await client.post(URL,json=body,headers=headers)
    assert first.json()==second.json() and first.json()['id']==key
    assert a['CLIP']['path'].exists()
    assert (await client.post(URL,json={**body,'preview_fingerprint':'0'*64},headers=headers)).status_code==409

async def test_batch_delivery_and_final_listing_remain_unchanged(context,video,monkeypatch):
    from agent.db import production_delivery, production_input
    client,db,output,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',output)
    one=await seed(db,output,video);two=await seed(db,output,video)
    bid=await link_batch(db,output,[one,two])
    for jid,a in [one,two]:
        meta={**a['FINAL_VIDEO']['meta'],**assets.probe(a['FINAL_VIDEO']['path'])}
        await db.execute('UPDATE production_asset SET metadata=? WHERE id=?',(json.dumps(meta),a['FINAL_VIDEO']['id']))
    await db.commit()
    delivery,_=await production_delivery.create_delivery(one[0],str(uuid4()))
    before=await snapshot(db)
    run=await plan(client,batch=bid)
    response=await execute(client,run);assert response.status_code==200,response.text
    after=await snapshot(db)
    for table in ['production_job','production_clip','production_attempt','production_input_batch','production_input_batch_item','production_input_asset','production_delivery','production_delivery_receipt','production_batch','production_batch_item','request']:
        assert after[table]==before[table],table
    assert await production_input._materialization_state(db,bid)=='MATERIALIZED'
    assert await production_delivery.get(delivery['id'])==delivery
    for jid,a in [one,two]:
        got=await client.get('/api/production/jobs/'+jid)
        assert got.json()['status']=='COMPLETED' and got.json()['final_video']['id']==a['FINAL_VIDEO']['id']
        assert (await client.get(got.json()['final_video']['file_url']+'?download=true')).content==video
    library=await client.get('/api/production/jobs',params={'status':'COMPLETED'})
    assert library.status_code==200
    listed={j['id']:j for j in library.json()}
    for jid,a in [one,two]:
        assert listed[jid]['final_video']['id']==a['FINAL_VIDEO']['id']
        assert listed[jid]['final_video']['file_url'] and not listed[jid]['archived_at']


async def test_only_verified_obsolete_temp_removed(context,video,monkeypatch):
    from tests.unit.test_production_cleanup_api import write
    client,db,output,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',output)
    jid,a=await seed(db,output,video);final=a['FINAL_VIDEO']['path']
    temp=write(final.with_name('normalized-000.mp4'),video)
    unknown=write(final.with_name('user-video.mp4'),video)
    stamp=final.stat().st_mtime_ns-1000000;os.utime(temp,ns=(stamp,stamp))
    run=await plan(client,[jid]);result=await execute(client,run)
    assert result.status_code==200,result.text
    assert result.json()['receipt']['deleted_count']==3
    assert not temp.exists() and unknown.read_bytes()==video and final.read_bytes()==video


@pytest.mark.parametrize('link',['symlink','junction'])
async def test_execution_rejects_link_metadata(context,video,monkeypatch,link):
    from types import SimpleNamespace
    client,db,output,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',output)
    jid,a=await seed(db,output,video);run=await plan(client,[jid]);target=a['CLIP']['path']
    original=Path.is_symlink if link=='symlink' else Path.stat
    if link=='symlink': monkeypatch.setattr(Path,'is_symlink',lambda p: True if p==target else original(p))
    else:
        def stat(p,*args,**kwargs):
            if p==target.parent and kwargs.get('follow_symlinks') is False:
                return SimpleNamespace(st_file_attributes=0x400,st_mode=original(p).st_mode)
            return original(p,*args,**kwargs)
        monkeypatch.setattr(Path,'stat',stat)
    response=await execute(client,run);assert response.status_code==409,response.text
    assert target.read_bytes()==video


async def test_concurrent_state_change_after_first_item_stops_and_records_partial(context,video,monkeypatch):
    from agent.db import production_cleanup_execution as records
    client,db,output,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',output)
    jid,a=await seed(db,output,video);run=await plan(client,[jid])
    original=records.record_item_outcome;calls=[]
    async def record(*args,**kwargs):
        result=await original(*args,**kwargs);calls.append(1)
        await db.execute("UPDATE production_job SET status='FINALIZING' WHERE id=?",(jid,))
        return result
    monkeypatch.setattr(records,'record_item_outcome',record)
    response=await execute(client,run)
    assert response.status_code==409 and len(calls)==1
    saved=(await client.get(URL+'/'+run['id'])).json()
    assert saved['lifecycle']=='EXECUTING' and saved['can_resume']
    assert sum(i['result_status']=='DELETED' for i in saved['items'])==1
    assert a['FINAL_VIDEO']['path'].read_bytes()==video


async def test_active_lazy_image_download_blocks_cleanup(context,video,monkeypatch):
    import asyncio
    client,db,output,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',output)
    jid,a=await seed(db,output,video);run=await plan(client,[jid])
    job=await production.get_job(jid)
    entered=asyncio.Event();release=asyncio.Event()
    async def download(*args):
        entered.set();await release.wait()
    monkeypatch.setattr(assets,'_cache_generated_image',download)
    task=asyncio.create_task(assets.ensure_generated_image(job['generated_image'],AsyncMock()))
    try:
        await asyncio.wait_for(entered.wait(),5)
        response=await execute(client,run)
        assert response.status_code==409 and response.json()['detail']['code']=='OUTPUT_LOCK_ACTIVE'
        assert a['GENERATED_IMAGE']['path'].exists() and a['CLIP']['path'].exists()
    finally:
        release.set();await task
    assert (await execute(client,run)).status_code==200


async def test_missing_final_receipt_fails_closed(context,video,monkeypatch):
    client,db,output,_=context;monkeypatch.setattr(assets,'OUTPUT_DIR',output)
    jid,a=await seed(db,output,video);run=await plan(client,[jid])
    a['FINAL_VIDEO']['path'].with_name('final.json').unlink()
    response=await execute(client,run)
    assert response.status_code==409
    assert a['CLIP']['path'].exists() and a['GENERATED_IMAGE']['path'].exists()
