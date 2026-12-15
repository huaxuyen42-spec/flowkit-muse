"""PHASED pause/resume: persisted per-batch brakes on image and video dispatch.

Real SQLite + HTTP + worker/OperationService; Google Flow stays a fake.
No request is ever sent to a real provider.
"""
import asyncio
import json
from uuid import uuid4

import pytest

from agent.db import crud, production, production_batch, production_input, production_workflow as workflow
from agent.db import production_auto_retry as auto_retry
from agent.db import production_phased as images
from agent.db import production_phased_pause as pause
from agent.db import production_phased_video as videos
from agent.sdk.services import operations
from agent.services import flow_batch
from agent.services.flow_client import FlowClient
from agent.worker import processor
from tests.unit.test_flow_client_batch import envelope, IMAGE_URL, MEDIA
from tests.unit.test_production_phased import (
    client, database, phased, materialized, generate_all_images, all_requests,  # noqa: F401
)
from tests.unit.test_production_phased_clips import advance
from tests.unit.test_production_input import _settle

IMAGE_MODES = [
    pytest.param({}, id='phased'),
    pytest.param({'review_mode': 'HYBRID', 'video_engine': 'GOOGLE_VIDS',
                  'vids_profile_id': 'prof_test'}, id='vids'),
    pytest.param({'review_mode': 'HYBRID', 'video_engine': 'MUSE'}, id='muse'),
]


async def start_images(batch):
    run = await production_input.execute(batch['id'], 'IMAGE', f"pause-test-{batch['id']}")
    await production_batch.dispatch_batch(run['batch']['id'])

def pause_url(batch):
    return f"/api/production/input-batches/{batch['id']}/phased/pause"


async def set_pause(client, batch, **fields):
    response = await client.put(pause_url(batch), json=fields)
    assert response.status_code == 200, response.text
    return response.json()


def request_of(rows, req_type, status=None):
    return next(r for r in rows
                if r['type'] == req_type and (status is None or r['status'] == status))


async def clip_batch(phased, monkeypatch, count=1, clips=1):
    client, flow, runner = phased
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)
    batch = await materialized(client, count, clip_prompts=['A'] * clips)
    await generate_all_images(runner, batch)
    await advance(client, batch)
    return client, flow, runner, batch


async def test_pause_state_defaults_partial_updates_restart_and_batch_isolation(phased):
    client, flow, runner = phased
    first = await materialized(client, 1)
    second = await materialized(client, 1)
    empty = {'batch_id': first['id'], 'image_paused': False, 'video_paused': False, 'updated_at': None}
    assert (await client.get(pause_url(first))).json() == empty

    saved = await set_pause(client, first, image_paused=True)
    assert saved['image_paused'] is True and saved['video_paused'] is False
    # A stale tab only changes its own lane.
    saved = await set_pause(client, first, video_paused=True)
    assert saved['image_paused'] is True and saved['video_paused'] is True
    saved = await set_pause(client, first, image_paused=False)
    assert saved['image_paused'] is False and saved['video_paused'] is True

    async with workflow.transaction() as db:
        job_id = first['jobs'][0]['id']
        assert await pause.dispatch_paused(db, job_id, 'GENERATING_IMAGE') is False
        assert await pause.dispatch_paused(db, job_id, 'GENERATING_CLIPS') is True
        assert await pause.dispatch_paused(db, second['jobs'][0]['id'], 'GENERATING_CLIPS') is False

    await set_pause(client, second, image_paused=True)
    await set_pause(client, first, video_paused=False, image_paused=True)
    # Backend restart: both rows survive and stay independent.
    from agent.db import schema
    await schema.close_db()
    first_state = (await client.get(pause_url(first))).json()
    second_state = (await client.get(pause_url(second))).json()
    assert first_state['image_paused'] is True and first_state['video_paused'] is False
    assert second_state['image_paused'] is True and second_state['video_paused'] is False
    assert first_state['updated_at'] and second_state['updated_at']

    assert (await client.get('/api/production/input-batches/00000000-0000-4000-8000-000000000000/phased/pause')).status_code == 404
    assert (await client.put('/api/production/input-batches/00000000-0000-4000-8000-000000000000/phased/pause', json={'image_paused': True})).status_code == 404


@pytest.mark.parametrize('mode', IMAGE_MODES)
async def test_image_pause_blocks_new_rpc_and_resume_continues_without_duplicate(phased, database, mode):
    client, flow, runner = phased
    batch = await materialized(client, 1, **mode)
    await start_images(batch)
    saved = await set_pause(client, batch, image_paused=True)
    if mode:
        assert (await client.put(pause_url(batch), json={'video_paused': True})).status_code == 422
        assert (await client.get(pause_url(batch))).json() == saved
    for _ in range(3):
        await runner.tick()
    assert flow.uploads == []
    assert await all_requests(batch['jobs']) == []
    await set_pause(client, batch, image_paused=False)
    await runner.tick()
    assert len(flow.uploads) == 1
    await set_pause(client, batch, image_paused=True)
    # The worker may keep the request queued, but no image RPC is issued.
    await runner.tick()
    rows = await all_requests(batch['jobs'])
    request = request_of(rows, 'GENERATE_IMAGE')
    assert request['status'] == 'PENDING' and flow.images == []
    assert request['id'] not in {r['id'] for r in await crud.list_actionable_requests()}
    assert await workflow.claim_generation(request['id']) is False
    job = await production.get_job(batch['jobs'][0]['id'])
    attempt = next(a for a in job['attempts'] if a['stage'] == 'GENERATING_IMAGE')
    assert attempt['dispatched_at'] is None
    assert (await review_state(client, batch))['items'][0]['image_state'] == 'GENERATING'

    # Repeated Pause/Resume clicks never duplicate the queued work.
    for paused in (False, True, False, True):
        await set_pause(client, batch, image_paused=paused)
    await set_pause(client, batch, image_paused=False)
    await _settle(runner, batch['jobs'])

    rows = await all_requests(batch['jobs'])
    assert len([r for r in rows if r['type'] == 'GENERATE_IMAGE']) == 1
    assert len(flow.images) == 1
    item = (await review_state(client, batch))['items'][0]
    assert item['image_state'] == 'READY' and item['selected_asset_id']


async def test_paused_image_does_not_take_queue_slot_from_ready_batch(phased):
    client, _, runner = phased
    batch = await materialized(client, 1)
    await start_images(batch)
    await runner.tick()
    await runner.tick()
    await set_pause(client, batch, image_paused=True)
    paused = request_of(await all_requests(batch['jobs']), 'GENERATE_IMAGE', 'PENDING')
    # The newer request has lower queue priority and would otherwise lose the slot.
    ready = await crud.create_request('GENERATE_VIDEO')

    assert [r['id'] for r in await crud.list_actionable_requests(limit=1)] == [ready['id']]
    assert await crud.get_request(paused['id']) == paused

    await set_pause(client, batch, image_paused=False)
    assert [r['id'] for r in await crud.list_actionable_requests(limit=1)] == [paused['id']]


async def test_pause_between_claim_and_send_then_keep_in_flight_result(phased, monkeypatch):
    monkeypatch.setenv('FLOW_IMAGE_ASYNC_RPC', '0')
    client, flow, runner = phased
    batch = await materialized(client, 1, review_mode='HYBRID', video_engine='MUSE')
    await generate_all_images(runner, batch)
    item = (await review_state(client, batch))['items'][0]
    await images.regenerate_image(batch['id'], item['job_id'], item['current_asset_id'])
    request = request_of(await all_requests(batch['jobs']), 'REGENERATE_IMAGE')

    bridge = FlowClient()
    sent = asyncio.Event()
    calls = []

    class Socket:
        async def send(self, payload):
            calls.append(json.loads(payload))
            sent.set()

    socket = Socket()
    bridge.set_extension(socket)
    bridge._extensions[socket]['connection_id'] = flow.tabs[0]['binding']['connection_id']
    original = bridge.generate_images

    async def pause_before_send(**kwargs):
        assert (await crud.get_request(request['id']))['status'] == 'PROCESSING'
        await set_pause(client, batch, image_paused=True)
        return await original(**kwargs)

    monkeypatch.setattr(operations, '_ops', operations.OperationService(bridge, None))
    monkeypatch.setattr(bridge, 'generate_images', pause_before_send)
    await processor._process_one(request)
    assert calls == []
    assert (await crud.get_request(request['id']))['status'] == 'PENDING'

    await set_pause(client, batch, image_paused=False)
    monkeypatch.setattr(bridge, 'generate_images', original)
    task = asyncio.create_task(processor._process_one(request))
    try:
        await asyncio.wait_for(sent.wait(), 3)
        await asyncio.wait_for(set_pause(client, batch, image_paused=True), 3)
        await bridge.handle_message({'id': calls[0]['id'],
                                     'data': envelope(flow_batch.RPC_GEN_IMAGE, [[IMAGE_URL]])}, socket)
        await asyncio.wait_for(task, 3)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert len(calls) == 1
    saved = await crud.get_request(request['id'])
    assert saved['status'] == 'COMPLETED' and saved['media_id'] == MEDIA
    assert (await client.get(pause_url(batch))).json()['image_paused'] is True


async def test_pause_while_reference_waits_for_dispatch_slot(phased):
    from contextlib import asynccontextmanager
    from agent.services.flow_target import target_scope

    client, fake, runner = phased
    batch = await materialized(client, 1)
    await start_images(batch)
    bridge = FlowClient()

    class Socket:
        async def send(self, payload):
            pytest.fail('reference upload reached the socket while paused')

    bridge.set_extension(Socket())

    @asynccontextmanager
    async def pause_in_slot():
        await set_pause(client, batch, image_paused=True)
        yield

    job = await production.get_job(batch['jobs'][0]['id'])
    prompts = {clip['id']: clip['prompt'] for clip in job['clips']}
    action = await workflow.reconcile(job['id'], connected=True, batch=True, effective_prompts=prompts)
    runner.client, runner.rate_limiter = bridge, pause_in_slot
    with target_scope(None):
        await runner._upload(action)
    job = await production.get_job(action['job_id'])
    assert job['attempts'][0]['status'] == 'PENDING' and job['attempts'][0]['dispatched_at'] is None
    assert job['references'][0]['status'] == 'PENDING'

    from tests.unit.test_production_orchestrator import no_delay
    runner.client, runner.rate_limiter = fake, no_delay
    await set_pause(client, batch, image_paused=False)
    await _settle(runner, batch['jobs'])
    assert len(fake.uploads) == len(fake.images) == 1


async def test_video_pause_blocks_new_rpc_and_resume_continues(phased, monkeypatch):
    client, flow, runner, batch = await clip_batch(phased, monkeypatch, clips=2)
    await set_pause(client, batch, video_paused=True)
    await _settle(runner, batch['jobs'])

    rows = await all_requests(batch['jobs'])
    queued = [r for r in rows if r['type'] == 'GENERATE_VIDEO']
    assert len(queued) == 2 and all(r['status'] == 'PENDING' for r in queued)
    assert not {r['id'] for r in queued} & {r['id'] for r in await crud.list_actionable_requests()}
    assert flow.videos == []
    for request in queued:
        attempt = None
        for item in batch['jobs']:
            job = await production.get_job(item['id'])
            attempt = next((a for a in job['attempts'] if a['request_id'] == request['id']), None)
            if attempt:
                break
        assert attempt and attempt['dispatched_at'] is None

    await set_pause(client, batch, video_paused=False)
    await _settle(runner, batch['jobs'])
    assert len(flow.videos) == 2
    state = await videos.review(batch['id'])
    assert all(c['status'] == 'READY' for group in state['groups'] for c in group['clips'])
    assert len([r for r in await all_requests(batch['jobs']) if r['type'] == 'GENERATE_VIDEO']) == 2


async def test_video_pause_keeps_in_flight_result_and_completion(phased, monkeypatch, database):
    client, flow, runner, batch = await clip_batch(phased, monkeypatch)
    # Queue the clip work first, then emulate an operation acknowledged BEFORE
    # the pause: its remote id must keep being polled while paused.
    for _ in range(4):
        await runner.tick()
        rows = await all_requests(batch['jobs'])
        if any(r['type'] == 'GENERATE_VIDEO' and r['status'] == 'PENDING' for r in rows):
            break
    rows = await all_requests(batch['jobs'])
    request = request_of(rows, 'GENERATE_VIDEO')
    operation = str(uuid4())
    await database.execute("UPDATE request SET request_id=?,status='PENDING' WHERE id=?", (operation, request['id']))
    await database.execute("UPDATE production_attempt SET dispatched_at='2026-01-01T00:00:00Z' WHERE request_id=?", (request['id'],))
    await database.commit()
    await set_pause(client, batch, video_paused=True)

    assert request['id'] in {r['id'] for r in await crud.list_actionable_requests()}
    current = await production._one(database, 'SELECT * FROM request WHERE id=?', (request['id'],))
    await processor._process_one(current)

    assert flow.videos == []  # never a new submission
    assert flow.polls and flow.polls[-1][0]['operation']['name'] == operation
    rows = await all_requests(batch['jobs'])
    assert request_of(rows, 'GENERATE_VIDEO')['status'] == 'COMPLETED'
    state = await videos.review(batch['id'])
    assert state['groups'][0]['clips'][0]['status'] == 'READY'


async def test_video_auto_retry_is_not_submitted_while_paused(phased, monkeypatch):
    client, flow, runner, batch = await clip_batch(phased, monkeypatch)
    clip = (await videos.review(batch['id']))['groups'][0]['clips'][0]
    await videos.change(batch['id'], (await videos.review(batch['id']))['groups'][0]['job_id'],
                        clip['clip_id'], clip['selected_asset_id'], regenerate=True)
    original = flow.generate_video

    async def fail(**kw):
        return {'error': 'Operation failed'}
    monkeypatch.setattr(flow, 'generate_video', fail)
    await _settle(runner, batch['jobs'])
    monkeypatch.setattr(flow, 'generate_video', original)
    await auto_retry.save_config(batch['id'], video_enabled=True, max_attempts=5, interval_seconds=30)
    await set_pause(client, batch, video_paused=True)

    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    job = await production.get_job((await videos.review(batch['id']))['groups'][0]['job_id'])
    assert not [a for a in job['attempts'] if a.get('auto_retry')]
    with pytest.raises(images.PhasedError, match='tạm dừng tạo video'):
        await videos.change(batch['id'], (await videos.review(batch['id']))['groups'][0]['job_id'],
                            clip['clip_id'], None, regenerate=True)

    await set_pause(client, batch, video_paused=False)
    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    job = await production.get_job((await videos.review(batch['id']))['groups'][0]['job_id'])
    assert len([a for a in job['attempts'] if a.get('auto_retry')]) == 1


@pytest.mark.parametrize('mode', IMAGE_MODES)
async def test_image_auto_retry_is_not_submitted_while_paused(phased, monkeypatch, mode):
    client, flow, runner = phased
    batch = await materialized(client, 1, **mode)
    await generate_all_images(runner, batch)
    entry = (await review_state(client, batch))['items'][0]
    original = flow.generate_images

    async def fail(**kw):
        return {'error': 'Operation failed'}
    await images.regenerate_image(batch['id'], entry['job_id'], entry['current_asset_id'])
    monkeypatch.setattr(flow, 'generate_images', fail)
    await _settle(runner, batch['jobs'])
    monkeypatch.setattr(flow, 'generate_images', original)
    await auto_retry.save_config(batch['id'], image_enabled=True, max_attempts=5, interval_seconds=30)
    await set_pause(client, batch, image_paused=True)

    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    job = await production.get_job(entry['job_id'])
    assert not [a for a in job['attempts'] if a.get('auto_retry')]
    with pytest.raises(images.PhasedError, match='tạm dừng tạo ảnh'):
        await images.regenerate_image(batch['id'], entry['job_id'], entry['current_asset_id'])

    await set_pause(client, batch, image_paused=False)
    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    job = await production.get_job(entry['job_id'])
    assert len([a for a in job['attempts'] if a.get('auto_retry')]) == 1


async def review_state(client, batch):
    response = await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")
    assert response.status_code == 200, response.text
    return response.json()


async def test_defaults_partial_updates_restart_and_isolation(phased):
    client, flow, runner = phased
    a, b = await materialized(client, 1), await materialized(client, 1)
    url = f"/api/production/input-batches/{a['id']}/phased/pause"
    assert (await client.get(url)).json() == dict(batch_id=a['id'], image_paused=False, video_paused=False, updated_at=None)
    await set_pause(client, a, image_paused=True)
    result = await set_pause(client, a, video_paused=True)
    assert result['image_paused'] and result['video_paused']
    await set_pause(client, a, image_paused=False)
    from agent.db import schema
    await schema.close_db()
    result = (await client.get(url)).json()
    assert not result['image_paused'] and result['video_paused']
    assert not (await client.get(f"/api/production/input-batches/{b['id']}/phased/pause")).json()['video_paused']


async def test_image_pause_queues_without_dispatch_and_resume_does_not_duplicate(phased):
    client, flow, runner = phased
    batch = await materialized(client, 1)
    await start_images(batch)
    await set_pause(client, batch, image_paused=True)
    await runner.tick()
    assert not flow.uploads and not await all_requests(batch['jobs'])
    await set_pause(client, batch, image_paused=False)
    await runner.tick()
    await set_pause(client, batch, image_paused=True)
    await runner.tick()
    requests = [r for r in await all_requests(batch['jobs']) if r['type'] == 'GENERATE_IMAGE']
    assert len(requests) == 1 and requests[0]['status'] == 'PENDING' and flow.images == []
    await set_pause(client, batch, image_paused=False)
    await _settle(runner, batch['jobs'])
    assert len(flow.images) == 1
    assert len([r for r in await all_requests(batch['jobs']) if r['type'] == 'GENERATE_IMAGE']) == 1


async def test_video_pause_blocks_dispatch_and_manual_retry(phased, monkeypatch):
    client, flow, runner, batch = await clip_batch(phased, monkeypatch)
    await set_pause(client, batch, video_paused=True)
    await _settle(runner, batch['jobs'])
    queued = [r for r in await all_requests(batch['jobs']) if r['type'] == 'GENERATE_VIDEO']
    assert len(queued) == 1 and queued[0]['status'] == 'PENDING' and flow.videos == []
    group = (await videos.review(batch['id']))['groups'][0]
    with pytest.raises(images.PhasedError, match='tạm dừng tạo video'):
        await videos.change(batch['id'], group['job_id'], group['clips'][0]['clip_id'], None, regenerate=True)
    await set_pause(client, batch, video_paused=False)
    await _settle(runner, batch['jobs'])
    assert len(flow.videos) == 1


async def test_known_operation_keeps_polling_and_completes_while_paused(phased, monkeypatch, database):
    client, flow, runner, batch = await clip_batch(phased, monkeypatch)
    for _ in range(4):
        await runner.tick()
        rows = await all_requests(batch['jobs'])
        if any(r['type'] == 'GENERATE_VIDEO' and r['status'] == 'PENDING' for r in rows):
            break
    req = next(r for r in rows if r['type'] == 'GENERATE_VIDEO')
    operation = str(uuid4())
    await database.execute("UPDATE request SET request_id=?,status='PENDING' WHERE id=?", (operation, req['id']))
    await database.execute("UPDATE production_attempt SET dispatched_at='2026-01-01T00:00:00Z' WHERE request_id=?", (req['id'],))
    await database.commit()
    await set_pause(client, batch, video_paused=True)
    current = await production._one(database, 'SELECT * FROM request WHERE id=?', (req['id'],))
    await processor._process_one(current)
    assert flow.videos == [] and flow.polls[-1][0]['operation']['name'] == operation
    assert next(r for r in await all_requests(batch['jobs']) if r['id'] == req['id'])['status'] == 'COMPLETED'


@pytest.mark.parametrize('lane', ['image', 'video'])
async def test_auto_retry_paused_lane_creates_no_attempt(phased, monkeypatch, lane):
    client, flow, runner = phased
    batch = await materialized(client, 1, clip_prompts=['A'])
    await generate_all_images(runner, batch)
    if lane == 'video':
        await advance(client, batch)
        group = (await videos.review(batch['id']))['groups'][0]
        await videos.change(batch['id'], group['job_id'], group['clips'][0]['clip_id'], None, regenerate=True)
        method = 'generate_video'
    else:
        job = await production.get_job(batch['jobs'][0]['id'])
        await images.regenerate_image(batch['id'], job['id'], job['generated_image_asset_id'])
        method = 'generate_images'
    original = getattr(flow, method)
    async def fail(**kwargs): return {'error': 'Operation failed'}
    monkeypatch.setattr(flow, method, fail)
    await _settle(runner, batch['jobs'])
    monkeypatch.setattr(flow, method, original)
    await auto_retry.save_config(batch['id'], **{lane + '_enabled': True})
    await set_pause(client, batch, **{lane + '_paused': True})
    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    job = await production.get_job(batch['jobs'][0]['id'])
    assert not [a for a in job['attempts'] if a.get('auto_retry')]
    if lane == 'image':
        with pytest.raises(images.PhasedError, match='tạm dừng tạo ảnh'):
            await images.regenerate_image(batch['id'], job['id'], job['generated_image_asset_id'])
    await set_pause(client, batch, **{lane + '_paused': False})
    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    job = await production.get_job(batch['jobs'][0]['id'])
    assert len([a for a in job['attempts'] if a.get('auto_retry')]) == 1
