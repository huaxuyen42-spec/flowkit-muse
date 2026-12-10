"""Scoped preview against disposable SQLite and real synthetic MP4s; no live API."""
import hashlib
import json
import os
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from agent.db import production, schema
from agent.services import production_assets, production_cleanup_preview as preview
from tests.unit.test_production_cleanup_api import context, PROJECT_ID, write  # noqa: F401

URL = '/api/production/cleanup/dry-runs'


@pytest.fixture(scope='module')
def video(tmp_path_factory):
    p = tmp_path_factory.mktemp('preview-media') / 'video.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=blue:s=160x96:r=24',
                    '-t', '0.2', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(p)], check=True, capture_output=True)
    return p.read_bytes()


async def seed(db, output, video, status='COMPLETED'):
    jid, cid = str(uuid4()), str(uuid4())
    root = output / 'production' / jid
    await db.execute("INSERT INTO production_job(id,name,flowkit_project_id,orientation,material,image_prompt,status,current_stage,execution_target) VALUES(?,? ,?,'HORIZONTAL','realistic','test',?,'FINALIZING','FINAL')", (jid, 'Preview job', PROJECT_ID, status))
    await db.execute("INSERT INTO production_clip(id,job_id,position,prompt,status) VALUES(?,?,1,'move','COMPLETED')", (cid,jid))
    assets = {}
    for kind, relative, data in [('GENERATED_IMAGE','generated/image.png',b'image'), ('CLIP','clips/clip_01.mp4',video), ('FINAL_VIDEO','final/final.mp4',video), ('REFERENCE','references/source.png',b'source')]:
        aid = str(uuid4()); path = write(root / relative, data)
        meta = dict(sha256=hashlib.sha256(data).hexdigest(), size_bytes=len(data), download_status='COMPLETED', local_verified=True)
        assets[kind] = dict(id=aid,path=path,meta=meta,media_id=str(uuid4()))
        await db.execute('INSERT INTO production_asset(id,job_id,kind,clip_id,position,local_path,flow_media_id,status,metadata) VALUES(?,?,?,?,?,?,?,\'COMPLETED\',?)', (aid,jid,kind,cid if kind=='CLIP' else None,1 if kind=='REFERENCE' else None,str(path),assets[kind]['media_id'],json.dumps(meta)))
    clip, final = assets['CLIP'],assets['FINAL_VIDEO']
    sources=[dict(position=1,asset_id=clip['id'],media_id=clip['media_id'],sha256=clip['meta']['sha256'])]
    final['meta']['sources']=sources
    await db.execute('UPDATE production_asset SET metadata=? WHERE id=?',(json.dumps(final['meta']),final['id']))
    write(root/'final/final.json',json.dumps(dict(sha256=final['meta']['sha256'],sources=sources)).encode())
    write(root/'.finalize.lock',b'0')
    await db.execute('UPDATE production_job SET final_video_asset_id=?,generated_image_asset_id=? WHERE id=?',(final['id'],assets['GENERATED_IMAGE']['id'],jid))
    await db.execute('UPDATE production_clip SET output_asset_id=? WHERE id=?',(clip['id'],cid))
    await db.execute("INSERT INTO production_attempt(id,job_id,clip_id,stage,attempt_number,external_operation_id,output_asset_id,status,canonical_at) VALUES(?,?,?,'GENERATING_CLIPS',1,?,?,'COMPLETED','2026-01-01')",(str(uuid4()),jid,cid,str(uuid4()),clip['id']))
    await db.commit()
    return jid, assets


async def inspect(client, **scope):
    response = await client.post(URL, json={'scope':scope})
    assert response.status_code == 200, response.text
    return response.json()


async def snapshot(db):
    tables = await production._rows(db,"SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    return {r['name']: await production._rows(db, 'SELECT * FROM '+r['name']) for r in tables}


async def test_verified_bytes_preservation_fingerprint_and_no_writes(context,video,monkeypatch):
    client,db,output,_=context
    jid,assets=await seed(db,output,video)
    temp=write(output/'production'/jid/'final/normalized-000.mp4',video)
    stamp=assets['FINAL_VIDEO']['path'].stat().st_mtime_ns
    os.utime(temp,ns=(stamp-1000,stamp-1000))
    unknown=write(temp.parent/'user-owned.txt',b'keep')
    before=await snapshot(db)
    files={p:(p.read_bytes(),p.stat().st_mtime_ns) for p in output.rglob('*') if p.is_file()}
    def forbidden(*args,**kwargs): raise AssertionError('Preview must not delete files or access network')
    with monkeypatch.context() as guard:
        guard.setattr(os,'unlink',forbidden)
        guard.setattr(Path,'unlink',forbidden)
        guard.setattr('socket.create_connection',forbidden)
        result=await inspect(client,job_ids=[jid])
        again=await inspect(client,job_ids=[jid])
    assert result==again
    assert result['preview_only'] and result['executable'] is False and 'id' not in result
    assert result['summary']==dict(selected_jobs=1,eligible_jobs=1,blocked_jobs=0,unresolved_jobs=0,unresolved_input_items=0,preserved_finals=1,candidate_bytes=5+2*len(video),images=1,clips=1,temps=1,excluded_files=1)
    assert {f['relative_path'] for f in result['jobs'][0]['candidates']}=={jid+'/generated/image.png',jid+'/clips/clip_01.mp4',jid+'/final/normalized-000.mp4'}
    assert await snapshot(db)==before
    assert {p:(p.read_bytes(),p.stat().st_mtime_ns) for p in files}==files
    assert (await client.get('/api/production/cleanup/dry-runs')).json()['total']==0
    monkeypatch.setattr(production_assets,'OUTPUT_DIR',output)
    final=await client.get(f"/api/production/assets/{assets['FINAL_VIDEO']['id']}/file",headers={'Range':'bytes=0-15'})
    assert final.status_code==206 and final.content==video[:16]
    await db.execute('UPDATE production_job SET name=? WHERE id=?',('renamed',jid));await db.commit()
    assert (await inspect(client,job_ids=[jid]))['fingerprint'] != result['fingerprint']


@pytest.mark.parametrize('defect',['missing','corrupt','receipt','hash','canonical','shared-final'])
async def test_bad_final_blocks_every_candidate(context,video,defect):
    client,db,output,_=context;jid,a=await seed(db,output,video)
    if defect=='missing': await db.execute('UPDATE production_asset SET local_path=? WHERE id=?',(str(output/'absent.mp4'),a['FINAL_VIDEO']['id']))
    if defect=='corrupt': a['FINAL_VIDEO']['path'].write_bytes(b'not an mp4')
    if defect=='receipt': a['FINAL_VIDEO']['path'].with_name('final.json').write_text('{}')
    if defect=='hash':
        a['FINAL_VIDEO']['meta']['sha256']='0'*64
        await db.execute('UPDATE production_asset SET metadata=? WHERE id=?',(json.dumps(a['FINAL_VIDEO']['meta']),a['FINAL_VIDEO']['id']))
    if defect=='canonical': await db.execute('UPDATE production_attempt SET canonical_at=NULL WHERE job_id=?',(jid,))
    if defect=='shared-final': await db.execute('UPDATE production_asset SET local_path=? WHERE id=?',(str(a['FINAL_VIDEO']['path']),a['REFERENCE']['id']))
    await db.commit();r=await inspect(client,job_ids=[jid])
    assert r['summary']['unresolved_jobs']==1 and r['summary']['candidate_bytes']==0


@pytest.mark.parametrize('defect',['shared','shared-alias','external','hardlink','changed','wrong-directory','symlink','junction'])
async def test_unsafe_candidates_excluded(context,video,defect,monkeypatch):
    client,db,output,_=context;jid,a=await seed(db,output,video);image=a['GENERATED_IMAGE']
    if defect=='shared': await db.execute('UPDATE production_asset SET local_path=? WHERE id=?',(str(image['path']),a['REFERENCE']['id']))
    if defect=='shared-alias': await db.execute('UPDATE production_asset SET local_path=? WHERE id=?',(str(image['path'].parent/'..'/'generated'/'image.png'),a['REFERENCE']['id']))
    if defect=='external': await db.execute('UPDATE production_asset SET local_path=? WHERE id=?',(str(write(output.parent/'external.png',b'image')),image['id']))
    if defect=='hardlink': os.link(image['path'],image['path'].with_name('shared.png'))
    if defect=='changed': image['path'].write_bytes(b'changed')
    if defect=='wrong-directory': await db.execute('UPDATE production_asset SET local_path=? WHERE id=?',(str(a['REFERENCE']['path']),image['id']))
    if defect in ('symlink','junction'):
        # Windows link creation may require admin; simulate only filesystem link metadata.
        original=Path.is_symlink if defect=='symlink' else Path.stat
        if defect=='symlink': monkeypatch.setattr(Path,'is_symlink',lambda p: True if p==image['path'] else original(p))
        else:
            from types import SimpleNamespace
            def stat(p,*args,**kwargs):
                if p==image['path'].parent and kwargs.get('follow_symlinks') is False:
                    return SimpleNamespace(st_file_attributes=0x400, st_mode=original(p).st_mode)
                return original(p,*args,**kwargs)
            monkeypatch.setattr(Path,'stat',stat)
    await db.commit();r=await inspect(client,job_ids=[jid])
    assert r['summary']['images']==0 and r['summary']['clips']==1 and r['summary']['excluded_files']==1
    assert str(output.parent) not in json.dumps(r)


@pytest.mark.parametrize('activity',['pending','unknown-operation','finalizer-lock','db-lock','queued','core-request'])
async def test_inflight_blocked(context,video,activity):
    client,db,output,_=context;jid,a=await seed(db,output,video)
    if activity=='pending': await db.execute("UPDATE production_attempt SET status='PROCESSING' WHERE job_id=?",(jid,))
    if activity=='unknown-operation': await db.execute("UPDATE production_attempt SET status='FAILED' WHERE job_id=?",(jid,))
    if activity=='queued':
        bid=str(uuid4())
        await db.execute("INSERT INTO production_batch(id,idempotency_key,source,request_fingerprint) VALUES(?,?,'SELECTED','fixture')",(bid,bid))
        await db.execute('INSERT INTO production_batch_item(batch_id,job_id,position) VALUES(?,?,1)',(bid,jid))
    if activity=='core-request':
        rid=str(uuid4())
        await db.execute("INSERT INTO request(id,type,status) VALUES(?,'GENERATE_VIDEO','PENDING')",(rid,))
        await db.execute('UPDATE production_clip SET current_request_id=? WHERE job_id=?',(rid,jid))
    await db.commit()
    if activity=='db-lock':
        async with schema._db_lock:
            assert (await client.post(URL,json={'scope':{'job_ids':[jid]}})).status_code==409
        return
    if activity=='finalizer-lock':
        p=output/'production'/jid/'.finalize.lock'
        with p.open('r+b') as f:
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(f.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            r=await inspect(client,job_ids=[jid])
    else: r=await inspect(client,job_ids=[jid])
    assert r['summary']['blocked_jobs']==1 and r['summary']['candidate_bytes']==0


@pytest.mark.parametrize('scope',[{}, {'job_ids':[]}, {'job_ids':['bad']}, {'job_ids':[str(uuid4())],'input_batch_id':str(uuid4())}, {'path':'C:/secret'}])
async def test_invalid_scope(context,scope):
    assert (await context[0].post(URL,json={'scope':scope})).status_code==422


async def test_missing_duplicate_scope(context):
    client=context[0];jid=str(uuid4())
    assert (await client.post(URL,json={'scope':{'job_ids':[jid,jid]}})).status_code==422
    assert (await client.post(URL,json={'scope':{'job_ids':[jid]}})).status_code==404
    assert (await client.post(URL,json={'scope':{'input_batch_id':jid}})).status_code==404


async def link_batch(db,output,jobs):
    bid=str(uuid4())
    await db.execute("INSERT INTO production_input_batch(id,idempotency_key,request_fingerprint,name,flowkit_project_id,orientation,material,image_prompt,clip_prompts,materialization_key,materialized_at) VALUES(?,?,?,'batch',?,'HORIZONTAL','realistic','test','[\"move\"]',?,'2026-01-01')",(bid,bid,bid,PROJECT_ID,bid))
    for n,(jid,assets) in enumerate(jobs,1):
        item,aid=str(uuid4()),str(uuid4())
        await db.execute('INSERT INTO production_input_batch_item(id,input_batch_id,position,job_id,original_filename) VALUES(?,?,?,?,?)',(item,bid,n,jid,'source.png'))
        await db.execute("INSERT INTO production_input_asset(id,input_batch_id,item_id,role,local_path,sha256,metadata) VALUES(?,?,?,'REF_A',?,'sha','{}')",(aid,bid,item,str(write(output/'production-input'/bid/(aid+'.png'),b'source'))))
        await db.execute('UPDATE production_input_batch_item SET ref_asset_id=? WHERE id=?',(aid,item))
        await db.execute('UPDATE production_asset SET metadata=? WHERE id=?',(json.dumps({'input_asset_id':aid}),assets['REFERENCE']['id']))
    await db.commit();return bid


async def test_batch_authoritative_mixed_and_partial(context,video):
    client,db,output,_=context
    jobs=[await seed(db,output,video,status) for status in ['COMPLETED','DRAFT','WAITING_CONNECTION']]
    bid=await link_batch(db,output,jobs)
    r=await inspect(client,input_batch_id=bid)
    assert r['scope']['job_ids']==[j[0] for j in jobs] and r['coverage_complete']
    assert r['summary']['selected_jobs']==3 and r['summary']['eligible_jobs']==1 and r['summary']['blocked_jobs']==2
    await db.execute('INSERT INTO production_input_batch_item(id,input_batch_id,position,original_filename) VALUES(?,?,4,?)',(str(uuid4()),bid,'not-materialized.png'));await db.commit()
    r=await inspect(client,input_batch_id=bid)
    assert not r['coverage_complete'] and r['summary']['unresolved_jobs']==3 and r['summary']['unresolved_input_items']==1
    explicit=await inspect(client,job_ids=[jobs[0][0]])
    assert explicit['summary']['unresolved_jobs']==1


async def test_batch_unlinked_ownership_is_reported_not_hidden(context,video):
    client,db,output,_=context
    first=await seed(db,output,video);orphan=await seed(db,output,video)
    bid=await link_batch(db,output,[first])
    source=await production._one(db,'SELECT id FROM production_input_asset WHERE input_batch_id=?',(bid,))
    await db.execute('UPDATE production_asset SET metadata=? WHERE id=?',(json.dumps({'input_asset_id':source['id']}),orphan[1]['REFERENCE']['id']));await db.commit()
    r=await inspect(client,input_batch_id=bid)
    assert r['scope']['unlinked_job_ids']==[orphan[0]]
    assert r['scope']['job_ids']==[first[0],orphan[0]]
    assert not r['coverage_complete'] and r['summary']['unresolved_jobs']==2
    assert (await inspect(client,job_ids=[orphan[0]]))['summary']['unresolved_jobs']==1


async def test_newer_temp_and_policy_override_excluded(context,video):
    client,db,output,_=context;jid,a=await seed(db,output,video)
    path=write(a['FINAL_VIDEO']['path'].with_name('final.part.mp4'),video)
    stamp=a['FINAL_VIDEO']['path'].stat().st_mtime_ns+1000000000
    os.utime(path,ns=(stamp,stamp))
    r=await inspect(client,job_ids=[jid])
    assert r['summary']['temps']==0 and r['summary']['excluded_files']==1
    assert (await client.post(URL,json={'scope':{'job_ids':[jid]},'policy_id':'anything'})).status_code==422
    assert (await client.post(URL,json={'scope':{'job_ids':[jid]},'overrides':{}})).status_code==422


async def test_state_drift_rejected_without_holding_lock_during_decode(context,video,monkeypatch):
    import asyncio
    client,db,output,_=context;jid,_=await seed(db,output,video)
    original=preview._inspect_files;loop=asyncio.get_running_loop()
    async def change():
        async with schema._db_lock:
            await db.execute("UPDATE production_job SET status='FINALIZING' WHERE id=?",(jid,))
            await db.commit()
    def inspect_and_change(job,refs):
        assert not schema._db_lock.locked()
        result=original(job,refs)
        asyncio.run_coroutine_threadsafe(change(),loop).result(timeout=5)
        return result
    monkeypatch.setattr(preview,'_inspect_files',inspect_and_change)
    response=await client.post(URL,json={'scope':{'job_ids':[jid]}})
    assert response.status_code==409 and response.json()['detail']['code']=='PREVIEW_CHANGED'


async def test_empty_batch_truthful(context):
    client,db,output,_=context
    bid=await link_batch(db,output,[])
    await db.execute('UPDATE production_input_batch SET materialization_key=NULL,materialized_at=NULL WHERE id=?',(bid,));await db.commit()
    result=await inspect(client,input_batch_id=bid)
    assert result['coverage_complete'] and result['scope']['job_ids']==[]
    assert result['summary']['selected_jobs']==0 and result['summary']['candidate_bytes']==0
