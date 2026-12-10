"""TASK 03: real DB/API/orchestrator/worker, with only Google replaced by FakeFlow."""
import asyncio
import json

import pytest

from agent.db import crud, production, production_phased, production_workflow as workflow, schema
from agent.sdk.services import operations
from agent.services.flow_target import current_target
from agent.services.production_orchestrator import ProductionOrchestrator
from agent.worker import processor
from tests.unit.test_production_phased import (
    client, database, phased, materialized, generate_all_images, review, all_requests,
)
from tests.unit.test_production_input import create_plan, picture, _settle, PROJECT_ID
from tests.unit.test_production_orchestrator import no_delay


async def advance(client, batch):
    response = await client.post(f"/api/production/input-batches/{batch['id']}/phased/continue-clips")
    assert response.status_code == 202, response.text
    return response.json()


async def regen(client, batch, item):
    response = await client.post(
        f"/api/production/input-batches/{batch['id']}/phased/jobs/{item['job_id']}/image/regenerate",
        json={'expected_asset_id': item['current_asset_id']})
    assert response.status_code == 202, response.text


async def test_eight_of_ten_then_remaining_two_no_duplicates(phased, database, monkeypatch):
    client, flow, runner = phased
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)
    batch = await create_plan(client, kol_enabled=False, review_mode='PHASED')
    files = [('files', (f'{n}.png', picture((n * 20, 10, 50)), 'image/png')) for n in range(10)]
    assert (await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files=files)).status_code == 201
    batch = (await client.post(f"/api/production/input-batches/{batch['id']}/materialize",
                               headers={'Idempotency-Key': batch['id']})).json()
    original = flow.generate_images
    calls = 0

    async def fail_once(**kw):
        nonlocal calls
        calls += 1
        if calls == 9:
            return {'error': 'Operation failed'}
        return await original(**kw)

    monkeypatch.setattr(flow, 'generate_images', fail_once)
    await generate_all_images(runner, batch)
    state = await review(client, batch)
    failed = next(i for i in state['items'] if i['image_state'] == 'FAILED')
    regenerating = next(i for i in reversed(state['items']) if i['image_state'] == 'READY')
    await regen(client, batch, regenerating)
    assert (await review(client, batch))['eligible_count'] == 8
    first, double = await asyncio.gather(advance(client, batch), advance(client, batch))
    moved = first['transitioned_job_ids'] + double['transitioned_job_ids']
    assert len(moved) == len(set(moved)) == 8
    assert failed['job_id'] not in moved and regenerating['job_id'] not in moved
    assert flow.videos == []  # transition is DB-only; worker owns dispatch
    await schema.close_db()
    assert (await advance(client, batch))['transitioned_job_ids'] == []
    await _settle(runner, batch['jobs'])
    assert len(flow.videos) == 16
    for jid in moved:
        job = await production.get_job(jid)
        assert job['boundary_state'] == 'CLIPS_READY' and job['final_video'] is None
        assert job['approved_image_asset_id'] == job['generated_image_asset_id']
    # A failed image's history stays durable while its successful regen unlocks only this job.
    assert (await production.get_job(failed['job_id']))['status'] == 'FAILED'
    await regen(client, batch, failed)
    await _settle(runner, batch['jobs'])
    assert (await review(client, batch))['eligible_count'] == 2
    last = await advance(client, batch)
    assert set(last['transitioned_job_ids']) == {failed['job_id'], regenerating['job_id']}
    await _settle(ProductionOrchestrator(flow, rate_limiter=no_delay), batch['jobs'])
    assert len(flow.videos) == 20
    assert (await review(client, batch))['phase'] == 'CLIPS_READY'
    assert (await advance(client, batch))['transitioned_job_ids'] == []
    for job in batch['jobs']:
        await client.post(f"/api/production/jobs/{job['id']}/run")
    await _settle(runner, batch['jobs'])
    assert len(flow.videos) == 20
    requests = [r for r in await all_requests(batch['jobs']) if r['type'] == 'GENERATE_VIDEO']
    assert len(requests) == len({r['id'] for r in requests}) == 20
    assert all(i['clips_completed'] == i['clips_total'] == 2 for i in (await review(client, batch))['items'])


async def test_manual_v1_frozen_before_queue_and_binding_reaches_worker(phased, database, monkeypatch):
    client, flow, runner = phased
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)
    batch = await materialized(client, 1, clip_prompts=['One', 'Two', 'Three'])
    await generate_all_images(runner, batch)
    item = (await review(client, batch))['items'][0]
    v1 = item['current_asset_id']
    await regen(client, batch, item)
    await _settle(runner, batch['jobs'])
    base = f"/api/production/input-batches/{batch['id']}/phased/jobs/{item['job_id']}/image"
    chosen = await client.post(f'{base}/select', json={'asset_id': v1})
    assert chosen.status_code == 200
    job = await production.get_job(item['job_id'])
    media = next(a['flow_media_id'] for a in job['assets'] if a['id'] == v1)
    binding = {'project_id': PROJECT_ID, 'account_path': '/u/1', 'tab_id': 123,
               'connection_id': '20000000-0000-4000-8000-000000000009'}
    await database.execute('UPDATE production_job SET flow_target=? WHERE id=?', (json.dumps(binding), job['id']))
    await database.commit()
    # A LIVE binding is honored as-is by dispatch; only a dead one falls back to
    # fresh same-project resolution. The fake extension reports this tab, so the
    # job's recorded binding verifies without being replaced.
    flow.tabs.append({'binding': dict(binding), 'name': 'Flow tab'})
    seen = []
    original = flow.generate_video

    async def capture(**kw):
        seen.append(current_target.get())
        return await original(**kw)

    monkeypatch.setattr(flow, 'generate_video', capture)
    await advance(client, batch)
    assert (await client.post(f'{base}/select', json={'asset_id': v1})).status_code == 409
    assert (await client.post(f'{base}/regenerate', json={'expected_asset_id': v1})).status_code == 409
    await runner.tick()
    pending = [r for r in await all_requests(batch['jobs']) if r['status'] == 'PENDING']
    assert len(pending) == 3
    await processor._process_one(pending[0]); await runner.tick()
    assert (await review(client, batch))['items'][0]['clips_completed'] == 1
    await _settle(runner, batch['jobs'])
    assert len(flow.videos) == 3 and all(v['start_image_media_id'] == media for v in flow.videos)
    assert seen == [binding] * 3
    job = await production.get_job(job['id'])
    assert job['flow_target'] == binding
    assert job['approved_image_asset_id'] == job['generated_image_asset_id'] == v1
    assert job['boundary_state'] == 'CLIPS_READY' and job['final_video'] is None


async def test_unknown_even_with_selected_old_image_is_not_dispatched(phased, database):
    client, flow, runner = phased
    batch = await materialized(client, 2)
    await generate_all_images(runner, batch)
    item = (await review(client, batch))['items'][0]
    await regen(client, batch, item)
    job = await production.get_job(item['job_id'])
    attempt = [a for a in job['attempts'] if a['stage'] == 'GENERATING_IMAGE'][-1]
    await database.execute("UPDATE request SET status='FAILED',error_message=? WHERE id=?",
                           (workflow.HOLD + ' unknown operation', attempt['request_id']))
    await database.commit()
    base = f"/api/production/input-batches/{batch['id']}/phased/jobs/{job['id']}/image"
    assert (await client.post(f'{base}/select', json={'asset_id': item['current_asset_id']})).status_code == 200
    before = {r['id'] for r in await all_requests(batch['jobs'])}
    result = await advance(client, batch)
    assert result['transitioned_job_ids'] == [batch['jobs'][1]['id']]
    assert job['id'] not in (await advance(client, batch))['transitioned_job_ids']
    assert {r['id'] for r in await all_requests(batch['jobs'])} == before
    held = await production.get_job(job['id'])
    assert held['execution_target'] == 'IMAGE' and flow.videos == []
    assert not next(i for i in result['items'] if i['job_id'] == job['id'])['ready_for_video']


async def test_missing_images_and_auto_batches_cannot_use_continue(phased):
    client, flow, _ = phased
    batch = await materialized(client, 2)
    assert (await advance(client, batch))['transitioned_job_ids'] == []
    auto = await create_plan(client, kol_enabled=False)
    response = await client.post(f"/api/production/input-batches/{auto['id']}/phased/continue-clips")
    assert response.status_code == 409
    assert flow.videos == flow.images == []
