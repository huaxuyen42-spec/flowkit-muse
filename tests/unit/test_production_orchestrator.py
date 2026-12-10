"""Real SQLite + HTTP + worker/OperationService, with Google replaced by a fake."""
import asyncio
import sqlite3
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from unittest.mock import AsyncMock

from agent.db import crud, production, production_workflow as workflow, schema
from agent.sdk.services import operations
from agent.services.production_orchestrator import ProductionOrchestrator
from agent.worker import processor
from tests.unit.test_production import database, client, payload  # isolated fixtures

IMAGE = '20000000-0000-4000-8000-000000000001'
REFERENCE = '20000000-0000-4000-8000-000000000002'


class FakeFlow:
    connected = True
    ws_stats = {'flow_url_supported': True}

    def __init__(self):
        self.images = []
        self.videos = []
        self.uploads = []
        self.polls = []
        self.scopes = []

    async def generate_images(self, **kw):
        self.images.append(kw)
        return {'data': {'media': [{'name': IMAGE, 'image': {'generatedImage': {
            'mediaId': IMAGE, 'fifeUrl': f'https://example.com/image/{IMAGE}'}}}]}}

    async def generate_video(self, **kw):
        self.videos.append(kw)
        return {'data': {'operations': [{'operation': {'name': str(uuid4())}, 'status': 'MEDIA_GENERATION_STATUS_PENDING'}]}}

    async def check_video_status(self, ops, project_id=None):
        self.polls.append(ops)
        self.scopes.append(project_id)
        mid = str(uuid4())
        return {'data': {'operations': [{'operation': {'name': ops[0]['operation']['name'],
                'metadata': {'video': {'mediaId': mid, 'fifeUrl': f'https://example.com/video/{mid}'}}},
                'status': 'MEDIA_GENERATION_STATUS_SUCCESSFUL'}]}}

    async def upload_image(self, encoded, **kw):
        self.uploads.append(kw)
        return {'status': 200, '_mediaId': REFERENCE}


@asynccontextmanager
async def no_delay():
    yield


@pytest.fixture
async def setup(client, monkeypatch):
    monkeypatch.setattr(crud, '_db_lock', schema._db_lock)
    # This suite isolates generation stages; finalization has real-media tests separately.
    monkeypatch.setattr('agent.services.production_finalize.finalize_job', AsyncMock())
    flow = FakeFlow()
    monkeypatch.setattr(operations, '_ops', operations.OperationService(flow, None))
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)
    runner = ProductionOrchestrator(flow, rate_limiter=no_delay)
    return client, flow, runner


async def draft(client, count=2, references=None):
    body = payload(count)
    body['references'] = references if references is not None else [{'position':1, 'flow_media_id':REFERENCE}]
    response = await client.post('/api/production/jobs', json=body)
    assert response.status_code == 201, response.text
    return response.json()


async def run(client, job):
    response = await client.post(f'/api/production/jobs/{job["id"]}/run')
    assert response.status_code == 202
    return response.json()


async def requests(job):
    return await crud.list_requests(video_id=(await production.get_job(job['id']))['flowkit_video_id'])


async def process_pending(job):
    for req in await requests(job):
        if req['status']=='PENDING':
            await processor._process_one(req)


async def image_done(setup, count=2):
    client, flow, runner = setup
    job = await draft(client, count)
    await run(client, job)
    await runner.tick()
    await process_pending(job)
    await runner.tick()
    return await production.get_job(job['id'])


async def test_run_is_fast_durable_and_double_click_is_idempotent(setup):
    client, flow, runner = setup
    job = await draft(client)
    await runner.tick()
    assert (await production.get_job(job['id']))['status'] == 'DRAFT'
    first, second = await asyncio.gather(run(client,job), run(client,job))
    assert first['status'] == second['status'] == 'PREPARING'
    assert flow.images == []
    await asyncio.gather(runner.tick(), ProductionOrchestrator(flow, rate_limiter=no_delay).tick())
    await run(client,job)
    await runner.tick()
    rows = await requests(job)
    assert len(rows) == 1 and rows[0]['type'] == 'GENERATE_IMAGE'
    saved = await production.get_job(job['id'])
    assert len(await crud.list_scenes(saved['flowkit_video_id'])) == 2
    assert len(saved['attempts']) == 1
    assert saved['attempts'][0]['request_id'] == rows[0]['id']
    await asyncio.gather(processor._process_one(rows[0]), processor._process_one(rows[0]))
    assert len(flow.images) == 1


@pytest.mark.parametrize('count', [2,5])
async def test_end_to_end_queue_worker_shared_source_and_finalizing(setup, count):
    client, flow, runner = setup
    job = await image_done(setup, count)
    assert len(flow.images) == 1
    assert flow.images[0]['character_media_ids'] == [REFERENCE]
    assert job['generated_image']['flow_media_id'] == IMAGE
    assert len(await requests(job)) == count+1
    scenes = await crud.list_scenes(job['flowkit_video_id'])
    assert len(scenes) == count
    assert all(s['horizontal_image_media_id']==IMAGE for s in scenes)
    assert all(s['chain_type']=='ROOT' and not s['parent_scene_id'] and not s['horizontal_end_scene_media_id'] for s in scenes)
    assert [s['video_prompt'] for s in scenes] == [f'Camera movement {n}' for n in range(1,count+1)]
    await runner.tick()
    await run(client,job)
    await runner.tick()
    assert len(await requests(job)) == count+1
    await process_pending(job)
    await runner.tick()
    final = await production.get_job(job['id'])
    assert final['status'] == final['current_stage'] == 'FINALIZING'
    assert final['final_video'] is None
    assert len(flow.videos)==count
    assert all(v['start_image_media_id']==IMAGE and not v['end_image_media_id'] for v in flow.videos)
    assert {v['prompt'] for v in flow.videos} == {c['effective_prompt'] for c in final['clips']}
    assert all(c['output_video']['remote_url'] and c['output_video']['flow_media_id'] for c in final['clips'])
    assert all(a['status']=='COMPLETED' for a in final['attempts'])
    assert all(a['external_operation_id'] for a in final['attempts'] if a['clip_id'])
    await run(client,job)
    await schema.close_db()
    await schema.init_db()
    await ProductionOrchestrator(flow,rate_limiter=no_delay).tick()
    assert await production.get_job(job['id']) == final
    assert len(await requests(job)) == count+1
    assert len(flow.images)==1 and len(flow.videos)==count


async def test_waiting_connection_preserves_completed_progress(setup):
    client, flow, runner = setup
    job = await draft(client)
    flow.connected = False
    await run(client,job)
    await runner.tick()
    waiting = await production.get_job(job['id'])
    assert waiting['status']=='WAITING_CONNECTION' and not waiting['attempts']
    flow.connected = True
    await runner.tick()
    await process_pending(job)
    await runner.tick()
    rows = [r for r in await requests(job) if r['type']=='GENERATE_VIDEO']
    await processor._process_one(rows[0])
    flow.connected = False
    await runner.tick()
    before = await production.get_job(job['id'])
    assert before['status']=='WAITING_CONNECTION'
    assert sum(c['status']=='COMPLETED' for c in before['clips'])==1
    await schema.close_db()
    await schema.init_db()
    await run(client,job)
    flow.connected = True
    await ProductionOrchestrator(flow,rate_limiter=no_delay).tick()
    await process_pending(job)
    await runner.tick()
    assert (await production.get_job(job['id']))['status']=='FINALIZING'
    assert len(flow.images)==1 and len(flow.videos)==2


async def test_failed_clip_does_not_erase_completed_or_inflight_clips(setup):
    client, flow, runner = setup
    job = await image_done(setup,3)
    rows = [r for r in await requests(job) if r['type']=='GENERATE_VIDEO']
    await processor._process_one(rows[0])
    await crud.update_request(rows[1]['id'],status='FAILED',error_message='Backend rejected generation')
    await runner.tick()
    failed = await production.get_job(job['id'])
    assert failed['status']=='FAILED'
    assert sorted(c['status'] for c in failed['clips'])==['COMPLETED','FAILED','PENDING']
    await processor._process_one(rows[2])
    await runner.tick()
    await run(client,job)
    await runner.tick()
    failed = await production.get_job(job['id'])
    assert failed['status']=='FAILED'
    assert sorted(c['status'] for c in failed['clips'])==['COMPLETED','COMPLETED','FAILED']
    assert len(await requests(job))==4 and len(flow.images)==1 and len(flow.videos)==2


async def test_resume_pending_image_after_database_reopen(setup):
    client, flow, runner = setup
    job = await draft(client)
    await run(client,job)
    await runner.tick()
    ids = [r['id'] for r in await requests(job)]
    await schema.close_db()
    await schema.init_db()
    await ProductionOrchestrator(flow,rate_limiter=no_delay).tick()
    assert [r['id'] for r in await requests(job)] == ids
    await process_pending(job)
    assert len(flow.images)==1


async def test_restart_unknown_image_is_held_not_regenerated(setup):
    client, flow, runner = setup
    job = await draft(client)
    await run(client,job)
    await runner.tick()
    req = (await requests(job))[0]
    assert await workflow.claim_generation(req['id']) is True
    await schema.close_db()
    await schema.init_db()
    await processor.WorkerController()._cleanup_stale_processing()
    await runner.tick()
    await run(client,job)
    await runner.tick()
    saved = await production.get_job(job['id'])
    assert saved['status']=='WAITING_CONNECTION'
    assert saved['error']==workflow.UNKNOWN
    assert (await crud.get_request(req['id']))['status']=='FAILED'
    assert len(await requests(job))==1
    assert flow.images==[]


async def test_restart_known_video_operation_polls_without_new_submit(setup):
    client, flow, runner = setup
    job = await image_done(setup)
    req = next(r for r in await requests(job) if r['type']=='GENERATE_VIDEO')
    await workflow.claim_generation(req['id'])
    op = str(uuid4())
    await crud.update_request(req['id'],request_id=op)
    await schema.close_db()
    await schema.init_db()
    await processor.WorkerController()._cleanup_stale_processing()
    resumed = await crud.get_request(req['id'])
    assert resumed['status']=='PENDING' and resumed['request_id']==op
    await processor._process_one(resumed)
    assert flow.videos==[]
    assert flow.polls[0][0]['operation']['name']==op
    await runner.tick()
    saved = await production.get_job(job['id'])
    assert sum(c['status']=='COMPLETED' for c in saved['clips'])==1
    assert saved['status']=='GENERATING_CLIPS'


async def test_submit_ack_lost_does_not_auto_retry_image(setup,monkeypatch):
    client, flow, runner = setup
    job = await draft(client)
    await run(client,job)
    await runner.tick()
    monkeypatch.setattr(flow,'generate_images',AsyncMock(return_value={'error':'Extension disconnected'}))
    await process_pending(job)
    await runner.tick()
    assert (await production.get_job(job['id']))['status']=='WAITING_CONNECTION'
    await run(client,job)
    await process_pending(job)
    await runner.tick()
    assert flow.generate_images.await_count==1
    assert len(await requests(job))==1


async def test_poll_timeout_keeps_operation_and_retry_polls_only(setup):
    client, flow, runner = setup
    job = await image_done(setup)
    req = next(r for r in await requests(job) if r['type']=='GENERATE_VIDEO')
    op = str(uuid4())
    await workflow.claim_generation(req['id'])
    await crud.update_request(req['id'],request_id=op)
    await workflow.generation_failure(req['id'], {'error':'Polling timeout after 420s'})
    resumed = await crud.get_request(req['id'])
    assert resumed['request_id']==op and resumed['status']=='PENDING' and resumed['next_retry_at']
    await runner.tick()
    assert (await production.get_job(job['id']))['status']=='WAITING_CONNECTION'
    await processor._process_one(resumed)
    await runner.tick()
    assert flow.videos==[] and len(flow.polls)==1
    assert sum(c['status']=='COMPLETED' for c in (await production.get_job(job['id']))['clips'])==1


async def test_local_reference_upload_persisted_and_reused(setup,tmp_path):
    client, flow, runner = setup
    path = tmp_path/'reference.png'
    path.write_bytes(b'fake image bytes')
    job = await draft(client,references=[{'position':1,'local_path':str(path)}])
    await run(client,job)
    await runner.tick()
    saved = await production.get_job(job['id'])
    assert saved['references'][0]['flow_media_id']==REFERENCE
    assert saved['attempts'][0]['stage']=='PREPARING' and saved['attempts'][0]['status']=='COMPLETED'
    assert len(flow.uploads)==1 and flow.uploads[0]['project_id']==job['flowkit_project_id']
    await schema.close_db()
    await schema.init_db()
    await runner.tick()
    await runner.tick()
    assert len(flow.uploads)==1 and len(await requests(job))==1
    await process_pending(job)
    assert flow.images[0]['character_media_ids']==[REFERENCE]


async def test_missing_reference_file_fails_without_generation(setup):
    client, flow, runner = setup
    job = await draft(client,references=[{'position':1,'local_path':'missing-image.png'}])
    await run(client,job)
    await runner.tick()
    assert (await production.get_job(job['id']))['status']=='FAILED'
    assert flow.uploads==flow.images==flow.videos==[]
    assert await requests(job)==[]


async def test_cancelled_upload_is_not_repeated_on_restart(setup,tmp_path,monkeypatch):
    client, flow, runner = setup
    path = tmp_path/'reference.png'
    path.write_bytes(b'fake image')
    entered = asyncio.Event()
    async def interrupted(*args,**kwargs):
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(flow,'upload_image',AsyncMock(side_effect=interrupted))
    job = await draft(client,references=[{'position':1,'local_path':str(path)}])
    await run(client,job)
    task = asyncio.create_task(runner.tick())
    await asyncio.wait_for(entered.wait(),2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await schema.close_db()
    await schema.init_db()
    await runner.tick()
    assert (await production.get_job(job['id']))['status']=='WAITING_CONNECTION'
    assert flow.upload_image.await_count==1


async def test_request_and_attempt_atomicity(setup,database):
    client, flow, runner = setup
    job = await draft(client)
    await run(client,job)
    await database.execute("CREATE TRIGGER fail_attempt BEFORE INSERT ON production_attempt BEGIN SELECT RAISE(ABORT, 'test'); END")
    await database.commit()
    with pytest.raises(sqlite3.IntegrityError):
        await runner.tick()
    saved = await production.get_job(job['id'])
    assert saved['flowkit_video_id'] is None and saved['attempts']==[]
    assert (await (await database.execute('SELECT count(*) FROM request')).fetchone())[0]==0


async def test_active_attempt_constraint(setup,database):
    client, flow, runner = setup
    job = await draft(client)
    await run(client,job)
    await runner.tick()
    async with workflow.transaction() as db:
        second = await crud.insert_request(db,'GENERATE_IMAGE',project_id=job['flowkit_project_id'])
        with pytest.raises(sqlite3.IntegrityError):
            await workflow._new_attempt(db,job['id'],'GENERATING_IMAGE',request_id=second)
        # Roll back the deliberately invalid test transaction including the orphan request.
        await db.rollback()
    assert len(await requests(job))==1


async def test_completed_without_metadata_is_held(setup):
    client, flow, runner = setup
    job = await draft(client)
    await run(client,job)
    await runner.tick()
    req = (await requests(job))[0]
    await crud.update_request(req['id'],status='COMPLETED',media_id='CAMSbad',output_url=None)
    await runner.tick()
    assert (await production.get_job(job['id']))['status']=='WAITING_CONNECTION'
    assert len(await requests(job))==1 and flow.videos==[]


async def test_missing_run_job_returns_404(setup):
    client,_,_ = setup
    assert (await client.post(f'/api/production/jobs/{uuid4()}/run')).status_code==404


async def test_background_loop_stops_cleanly(setup):
    _, flow,_ = setup
    runner = ProductionOrchestrator(flow,interval=0.01,rate_limiter=no_delay)
    task = asyncio.create_task(runner.start())
    await asyncio.sleep(0.02)
    runner.request_shutdown()
    await asyncio.wait_for(task,1)


async def test_unsent_upload_reuses_claim_after_reconnect(setup,tmp_path):
    client, flow, runner = setup
    path = tmp_path/'reference.png'
    path.write_bytes(b'image')
    @asynccontextmanager
    async def disconnected_slot():
        flow.connected = False
        yield
    runner.rate_limiter = disconnected_slot
    job = await draft(client,references=[{'position':1,'local_path':str(path)}])
    await run(client,job)
    await runner.tick()
    saved = await production.get_job(job['id'])
    assert saved['attempts'][0]['status']=='PENDING'
    assert saved['attempts'][0]['dispatched_at'] is None
    assert flow.uploads==[]
    flow.connected = True
    runner.rate_limiter = no_delay
    await runner.tick()
    assert len(flow.uploads)==1
    assert len((await production.get_job(job['id']))['attempts'])==1


async def test_missing_flow_tab_waits_before_submission(setup):
    client, flow, runner = setup
    flow.ws_stats = {'flow_url_supported':False}
    job = await draft(client)
    await run(client,job)
    await runner.tick()
    saved = await production.get_job(job['id'])
    assert saved['status']=='WAITING_CONNECTION'
    assert saved['attempts']==[]


async def test_non_batch_transport_rejected(setup,monkeypatch):
    from agent.services import production_orchestrator
    client,flow,runner=setup
    monkeypatch.setattr(production_orchestrator,'USE_BATCH_RPC',False)
    job=await draft(client)
    await run(client,job)
    await runner.tick()
    assert (await production.get_job(job['id']))['status']=='FAILED'
    assert flow.images==flow.videos==[]


async def test_definitive_failure_keeps_history_no_retry(setup,monkeypatch):
    client,flow,runner=setup
    job=await draft(client)
    await run(client,job)
    await runner.tick()
    monkeypatch.setattr(flow,'generate_images',AsyncMock(return_value={'error':'permission denied'}))
    await process_pending(job)
    await runner.tick()
    failed=await production.get_job(job['id'])
    assert failed['status']=='FAILED' and failed['attempts'][0]['status']=='FAILED'
    assert failed['generated_image']['status']=='FAILED'
    await run(client,job)
    await runner.tick()
    assert flow.generate_images.await_count==1
    assert len(await requests(job))==1


async def test_unknown_video_submit_on_restart_is_held(setup):
    client,flow,runner=setup
    job=await image_done(setup)
    req=next(r for r in await requests(job) if r['type']=='GENERATE_VIDEO')
    await workflow.claim_generation(req['id'])
    await schema.close_db()
    await schema.init_db()
    await processor.WorkerController()._cleanup_stale_processing()
    await runner.tick()
    saved=await production.get_job(job['id'])
    assert saved['status']=='WAITING_CONNECTION' and saved['generated_image']['status']=='COMPLETED'
    assert len(await requests(job))==3
    assert flow.videos==[]


async def test_two_jobs_share_project_but_never_scene_or_source_state(setup):
    client,flow,runner=setup
    first=await draft(client,2)
    second=await draft(client,5,references=[{'position':1,'flow_media_id':str(uuid4())}])
    await run(client,first)
    await run(client,second)
    await runner.tick()
    a,b=await production.get_job(first['id']),await production.get_job(second['id'])
    assert a['flowkit_video_id']!=b['flowkit_video_id']
    assert not set(c['flowkit_scene_id'] for c in a['clips']) & set(c['flowkit_scene_id'] for c in b['clips'])
    assert len(await requests(first))==len(await requests(second))==1
    await process_pending(first)
    await process_pending(second)
    assert {tuple(i['character_media_ids']) for i in flow.images}=={(REFERENCE,),(second['references'][0]['flow_media_id'],)}


async def test_vertical_workflow_uses_same_mapping(setup):
    client,flow,runner=setup
    body=payload(2)
    body['orientation']='PORTRAIT'
    response=await client.post('/api/production/jobs',json=body)
    job=response.json()
    await run(client,job)
    await runner.tick()
    await process_pending(job)
    await runner.tick()
    await process_pending(job)
    await runner.tick()
    saved=await production.get_job(job['id'])
    assert saved['status']=='FINALIZING'
    assert all(v['aspect_ratio']=='VIDEO_ASPECT_RATIO_PORTRAIT' for v in flow.videos)
    scenes=await crud.list_scenes(saved['flowkit_video_id'])
    assert all(s['vertical_image_media_id']==IMAGE for s in scenes)


async def test_rolled_back_queue_entry_never_dispatches(setup):
    assert await workflow.claim_generation(str(uuid4())) is False


async def test_rate_limiter_cancel_releases_capacity():
    limiter=processor.APIRateLimiter(1,60)
    await limiter.acquire()
    limiter.release()
    pending=asyncio.create_task(limiter.acquire())
    await asyncio.sleep(0.01)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    limiter._cooldown=0
    await asyncio.wait_for(limiter.acquire(),0.5)
    limiter.release()


async def test_legacy_processing_recovery_is_unchanged(setup):
    request=await crud.create_request('GENERATE_IMAGE')
    await crud.update_request(request['id'],status='PROCESSING')
    await processor.WorkerController()._cleanup_stale_processing()
    resumed=await crud.get_request(request['id'])
    assert resumed['status']=='PENDING'
    assert resumed['error_message']=='reset: stale PROCESSING on startup'


@pytest.mark.parametrize('error',['NO_FLOW_TAB','NO_AT_TOKEN','FLOW_TAB_DISCARDED','CAPTCHA_FAILED: CAPTCHA_TIMEOUT',
                                 'FLOW_TARGET_TAB_MISMATCH'])
async def test_confirmed_preflight_rejection_can_resume_same_request(setup,monkeypatch,error):
    client,flow,runner=setup
    job=await draft(client)
    await run(client,job)
    await runner.tick()
    original=flow.generate_images
    monkeypatch.setattr(flow,'generate_images',AsyncMock(return_value={'error':error}))
    await process_pending(job)
    await runner.tick()
    saved=await production.get_job(job['id'])
    assert saved['status']=='WAITING_CONNECTION'
    assert saved['attempts'][0]['dispatched_at'] is None
    assert len(await requests(job))==1
    monkeypatch.setattr(flow,'generate_images',original)
    await process_pending(job)
    await runner.tick()
    assert (await production.get_job(job['id']))['status']=='GENERATING_CLIPS'
    assert len(flow.images)==1 and len(await requests(job))==3


@pytest.mark.parametrize('error', ['NO_AT_TOKEN', 'maseQ: FLOW_TARGET_TAB_MISMATCH'])
async def test_upload_no_flow_tab_can_resume_without_new_attempt(setup,tmp_path,monkeypatch,error):
    client,flow,runner=setup
    path=tmp_path/'ref.png'
    path.write_bytes(b'fake image')
    job=await draft(client,references=[{'position':1,'local_path':str(path)}])
    await run(client,job)
    original=flow.upload_image
    monkeypatch.setattr(flow,'upload_image',AsyncMock(return_value={'error':error}))
    await runner.tick()
    held = await production.get_job(job['id'])
    assert held['status']=='WAITING_CONNECTION'
    assert held['references'][0]['status']=='PENDING'
    assert held['attempts'][0]['status']=='PENDING'
    assert held['attempts'][0]['dispatched_at'] is None
    monkeypatch.setattr(flow,'upload_image',original)
    await runner.tick()
    saved=await production.get_job(job['id'])
    assert saved['references'][0]['status']=='COMPLETED'
    assert len(saved['attempts'])==1 and len(flow.uploads)==1
    assert saved['attempts'][0]['id']==held['attempts'][0]['id']


@pytest.mark.parametrize('error', ['TIMEOUT', 'Extension disconnected'])
async def test_uncertain_upload_is_not_released_or_immediately_retried(setup,tmp_path,monkeypatch,error):
    client,flow,runner=setup
    path=tmp_path/'ref.png'
    path.write_bytes(b'fake image')
    job=await draft(client,references=[{'position':1,'local_path':str(path)}])
    await run(client,job)
    upload=AsyncMock(return_value={'error':error})
    monkeypatch.setattr(flow,'upload_image',upload)
    await runner.tick()
    held=await production.get_job(job['id'])
    assert held['status']=='WAITING_CONNECTION'
    assert held['attempts'][0]['status']=='PROCESSING'
    assert held['attempts'][0]['dispatched_at'] is not None
    await runner.tick()
    assert upload.await_count==1


async def test_upload_diagnostic_is_persisted_without_provider_payload(setup,tmp_path,monkeypatch):
    client,flow,runner=setup
    path=tmp_path/'ref.png'
    path.write_bytes(b'fake image')
    job=await draft(client,references=[{'position':1,'local_path':str(path)}])
    await run(client,job)
    monkeypatch.setattr(flow,'upload_image',AsyncMock(return_value={'error':'RESOURCE_EXHAUSTED: private-test-detail'}))
    await runner.tick()
    saved=await production.get_job(job['id'])
    assert 'RESOURCE_EXHAUSTED' in saved['attempts'][0]['error']
    assert 'private-test-detail' not in str(saved)
    assert saved['status']=='WAITING_CONNECTION'
