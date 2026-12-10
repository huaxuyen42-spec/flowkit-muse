import asyncio
import pytest
from agent.db import production, schema, production_workflow as workflow
from agent.db import production_phased_video as videos
from agent.sdk.services import operations
from agent.worker import processor
from tests.unit.test_production_phased import client, database, phased, materialized, generate_all_images, all_requests
from tests.unit.test_production_phased_clips import advance
from tests.unit.test_production_input import _settle


async def setup(phased, monkeypatch):
    from agent.services.flow_client import FlowClient
    async def live_target(self, project_id, persisted=None):
        return dict(project_id=project_id, account_path='/u/2', tab_id=99,
                    connection_id='bbbbbbbb-bbbb-4ccc-8ddd-eeeeeeeeeeee')
    monkeypatch.setattr(FlowClient, 'manual_regenerate_target', live_target)
    client, flow, runner = phased
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)
    batch = await materialized(client, 2, clip_prompts=['A', 'B', 'C'])
    await generate_all_images(runner, batch)
    await advance(client, batch)
    await _settle(runner, batch['jobs'])
    return client, flow, runner, batch


async def test_regen_one_slot_select_old_persists_no_finalizer(phased, monkeypatch):
    client, flow, runner, batch = await setup(phased, monkeypatch)
    state = await videos.review(batch['id'])
    assert [[c['name'] for c in g['clips']] for g in state['groups']] == [['Clip 1A','Clip 1B','Clip 1C'], ['Clip 2A','Clip 2B','Clip 2C']]
    group = state['groups'][1]; clip = group['clips'][1]; v1 = clip['selected_asset_id']
    path = f"/api/production/input-batches/{batch['id']}/phased/jobs/{group['job_id']}/clips/{clip['clip_id']}"
    before = await production.get_job(group['job_id'])
    source = before['generated_image']['flow_media_id']
    check = (await client.get(path+'/regenerate-check')).json()
    assert check['allowed'] and not check['requires_credit_ack']
    body = {k: check[k] for k in ('asset_id', 'expected_request_id')}
    r1, r2 = await asyncio.gather(*[client.post(path+'/regenerate', json={**body, 'confirmed': True}) for _ in range(2)])
    assert [r1.status_code, r2.status_code] == [202,202]
    # Existing scene still has v1, but a fresh generation must run, not be skipped.
    await _settle(runner, batch['jobs'])
    assert len(flow.videos) == 8
    assert flow.videos[-1]['start_image_media_id'] == source
    assert flow.videos[-1]['prompt'] == flow.videos[4]['prompt']
    state2 = await videos.review(batch['id'])
    updated = state2['groups'][1]['clips'][1]
    assert len(updated['versions']) == 3
    assert all(v['status'] == 'READY' for v in updated['versions'])
    assert updated['selected_asset_id'] != v1 and updated['status'] == 'READY'
    assert state2['groups'][0] == state['groups'][0]
    assert state2['groups'][1]['clips'][0] == group['clips'][0]
    assert (await client.post(path+'/select', json={'asset_id': v1})).status_code == 200
    await _settle(runner, batch['jobs'])
    await schema.close_db()
    final = await videos.review(batch['id'])
    assert final['groups'][1]['clips'][1]['selected_asset_id'] == v1
    assert len(flow.videos) == 8
    for job in batch['jobs']:
        detail = await production.get_job(job['id'])
        assert detail['boundary_state'] == 'CLIPS_READY' and detail['final_video'] is None
    # A late success from superseded v2 cannot replace the explicit v1 selection.
    job = await production.get_job(group['job_id'])
    newest = [a for a in job['attempts'] if a['clip_id'] == clip['clip_id']][-1]
    assert await workflow.generation_success(newest['request_id'], '20000000-0000-4000-8000-000000000099', 'https://example.com/late') is False
    assert (await production.get_job(group['job_id']))['clips'][1]['output_asset_id'] == v1


@pytest.mark.parametrize('error', [workflow.HOLD, workflow.POLL_WAIT, workflow.VERIFYING])
@pytest.mark.parametrize('status', ['FAILED', 'PROCESSING'])
async def test_unresolved_send_blocks_independent_generation(phased, database, monkeypatch, error, status):
    """§2 fail-closed: an unproven send blocks another paid version of the slot."""
    client, flow, runner, batch = await setup(phased, monkeypatch)
    group = (await videos.review(batch['id']))['groups'][0]; clip = group['clips'][0]
    await videos.change(batch['id'], group['job_id'], clip['clip_id'], clip['selected_asset_id'], regenerate=True)
    req = next(r for r in await all_requests(batch['jobs']) if r['status'] == 'PENDING')
    await database.execute("UPDATE request SET status=?, error_message=? WHERE id=?", (status, error, req['id']))
    await database.commit()
    newest = (await videos.review(batch['id']))['groups'][0]['clips'][0]['versions'][-1]['asset_id']
    before = len(await all_requests(batch['jobs']))
    with pytest.raises(ValueError, match='chưa được xác định'):
        await videos.change(batch['id'], group['job_id'], clip['clip_id'], newest, regenerate=True)
    assert len(await all_requests(batch['jobs'])) == before
    with pytest.raises(ValueError):
        await videos.change(batch['id'], group['job_id'], clip['clip_id'], clip['selected_asset_id'])
    assert len(flow.videos) == 6



async def test_failed_regen_isolated_then_recover(phased, monkeypatch):
    client, flow, runner, batch = await setup(phased, monkeypatch)
    state = await videos.review(batch['id']); group = state['groups'][1]; clip = group['clips'][1]
    await videos.change(batch['id'], group['job_id'], clip['clip_id'], clip['selected_asset_id'], regenerate=True)
    original = flow.generate_video
    async def fail(**kw): return {'error': 'Operation failed'}
    monkeypatch.setattr(flow, 'generate_video', fail)
    await _settle(runner, batch['jobs'])
    after = await videos.review(batch['id'])
    assert after['groups'][0]['ready'] and not after['groups'][1]['ready']
    assert after['groups'][1]['clips'][1]['status'] == 'FAILED'
    retained = after['groups'][1]['clips'][1]
    assert retained['selected_asset_id'] == clip['selected_asset_id']
    assert retained['versions'][0]['status'] == 'READY' and retained['versions'][0]['url']
    monkeypatch.setattr(flow, 'generate_video', original)
    failed = after['groups'][1]['clips'][1]
    await videos.change(batch['id'], group['job_id'], clip['clip_id'], failed['versions'][-1]['asset_id'], regenerate=True)
    await _settle(runner, batch['jobs'])
    assert all(g['ready'] for g in (await videos.review(batch['id']))['groups'])


async def test_mixed_slot_counts_labels_and_order(phased, database, monkeypatch):
    client, flow, runner = phased
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)
    batch = await materialized(client, 2, clip_prompts=['A', 'B', 'C'])
    # Isolated fixture: first product needs two slots, second needs three.
    await database.execute('DELETE FROM production_clip WHERE job_id=? AND position=3', (batch['jobs'][0]['id'],))
    await database.commit()
    await generate_all_images(runner, batch)
    await advance(client, batch)
    await _settle(runner, batch['jobs'])
    result = await videos.review(batch['id'])
    assert [[c['name'] for c in g['clips']] for g in result['groups']] == [
        ['Clip 1A', 'Clip 1B'], ['Clip 2A', 'Clip 2B', 'Clip 2C']]
    assert len(flow.videos) == 5 and all(g['ready'] for g in result['groups'])


@pytest.mark.parametrize('request_status', ['PENDING', 'PROCESSING', 'FAILED'])
async def test_unknown_send_blocks_new_version_until_its_result_lands(phased, database, monkeypatch, request_status):
    """No second paid render while the old outcome is unproven; the late result
    of that very send still reconciles into the slot (§4 late callback)."""
    client, flow, runner, batch = await setup(phased, monkeypatch)
    group = (await videos.review(batch['id']))['groups'][0]; clip = group['clips'][0]
    v1 = clip['selected_asset_id']
    await videos.change(batch['id'], group['job_id'], clip['clip_id'], v1, regenerate=True)
    req = next(r for r in await all_requests(batch['jobs']) if r['status'] == 'PENDING')
    operation = '20000000-0000-4000-8000-000000000088'
    await database.execute("UPDATE request SET status=?,request_id=?,error_message=? WHERE id=?", (request_status, operation, workflow.POLL_WAIT, req['id']))
    await database.execute("UPDATE production_attempt SET dispatched_at='2026-01-01T00:00:00Z',operation_started_at='2026-01-01T00:00:00Z',stalled_at='2026-01-01T00:00:00Z' WHERE request_id=?", (req['id'],))
    await database.commit()
    path = f"/api/production/input-batches/{batch['id']}/phased/jobs/{group['job_id']}/clips/{clip['clip_id']}"
    count = len(await all_requests(batch['jobs']))
    check = (await client.get(path+'/regenerate-check')).json()
    assert not check['allowed'] and 'chưa được xác định' in check['reason']
    assert len(await all_requests(batch['jobs'])) == count  # GET never queues
    body = {k: check[k] for k in ('asset_id', 'expected_request_id')}
    assert (await client.post(path+'/regenerate', json=body)).status_code == 409
    assert len(await all_requests(batch['jobs'])) == count
    old = await production._one(database, 'SELECT * FROM request WHERE id=?', (req['id'],))
    assert old['request_id'] == operation and old['error_message'] == workflow.POLL_WAIT
    # The operation finally reports: the result becomes this slot's media.
    assert await workflow.generation_success(
        req['id'], '20000000-0000-4000-8000-000000000099', 'https://example.com/late') is True
    detail = await production.get_job(group['job_id'])
    historical = next(a for a in detail['attempts'] if a['request_id'] == req['id'])
    assert historical['external_operation_id'] == operation and historical['canonical_at']
    assert detail['clips'][0]['output_asset_id'] == historical['output_asset_id'] != v1
    # Only now (outcome proven) may the operator create another version.
    check = (await client.get(path+'/regenerate-check')).json()
    assert check['allowed']


async def test_failed_first_clip_and_legacy_cleared_selection_is_rescued(phased, database, monkeypatch):
    client, flow, runner, batch = await setup(phased, monkeypatch)
    group = (await videos.review(batch['id']))['groups'][0]
    no_video, legacy = group['clips'][:2]
    rejected = 'PRODUCTION_REJECTED: Flow rejected or failed the production generation.'
    # 4A-like first attempt: no successful output, Google definitively rejected it.
    first = (await production.get_job(group['job_id']))['clips'][0]
    await database.execute("UPDATE request SET status='FAILED',error_message=? WHERE id=?", (rejected, first['current_request_id']))
    await database.execute("UPDATE production_asset SET status='FAILED' WHERE id=?", (no_video['selected_asset_id'],))
    await database.execute("UPDATE production_attempt SET canonical_at=NULL WHERE request_id=?", (first['current_request_id'],))
    await database.execute("UPDATE production_clip SET output_asset_id=NULL WHERE id=?", (first['id'],))
    await database.commit()
    check = await videos.regeneration_check(batch['id'], group['job_id'], first['id'])
    assert check['allowed'] and not check['requires_credit_ack']
    await videos.change(batch['id'], group['job_id'], first['id'], check['asset_id'], regenerate=True,
                        expected_request_id=check['expected_request_id'], accept_unknown=True)
    # 4B-like older release erased selected v1 on creating v2; rescue recovers it.
    await videos.change(batch['id'], group['job_id'], legacy['clip_id'], legacy['selected_asset_id'], regenerate=True)
    job = await production.get_job(group['job_id']); second = job['clips'][1]
    await database.execute("UPDATE request SET status='FAILED',error_message=? WHERE id=?", (rejected, second['current_request_id']))
    await database.execute("UPDATE production_clip SET output_asset_id=NULL WHERE id=?", (second['id'],))
    await database.execute("UPDATE production_attempt SET canonical_at=NULL WHERE clip_id=?", (second['id'],))
    await database.commit()
    check = await videos.regeneration_check(batch['id'], group['job_id'], second['id'])
    await videos.change(batch['id'], group['job_id'], second['id'], check['asset_id'], regenerate=True,
                        expected_request_id=check['expected_request_id'], accept_unknown=True)
    assert (await production.get_job(group['job_id']))['clips'][1]['output_asset_id'] == legacy['selected_asset_id']
    await _settle(runner, batch['jobs'])
    final = (await videos.review(batch['id']))['groups'][0]
    assert final['ready'] and final['final_eligible'] and len(flow.videos) == 8


async def test_manual_binding_is_request_local_and_routes_new_connection(phased, database, monkeypatch):
    import json
    from agent.services.flow_client import FlowClient
    client, flow, runner, batch = await setup(phased, monkeypatch)
    group = (await videos.review(batch['id']))['groups'][0]; clip = group['clips'][0]
    job = await production.get_job(group['job_id'])
    binding = dict(project_id=job['flowkit_project_id'], account_path='/u/1', tab_id=2,
                   connection_id='aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee')
    await database.execute('UPDATE production_job SET flow_target=? WHERE id=?', (json.dumps(binding), group['job_id']))
    await database.commit()
    from tests.unit.test_flow_target import Socket
    from agent.services.flow_target import current_target
    bridge = FlowClient(); socket = Socket(bridge); bridge.set_extension(socket)
    bridge._extensions[socket]['connection_id'] = 'bbbbbbbb-bbbb-4ccc-8ddd-eeeeeeeeeeee'
    # The request-local target is verified through the worker's tab listing:
    # report the same tab on the reconnected session so it is honoured as-is.
    flow.tabs.append({'binding': dict(project_id=job['flowkit_project_id'], account_path='/u/2', tab_id=99,
                                      connection_id='bbbbbbbb-bbbb-4ccc-8ddd-eeeeeeeeeeee'),
                      'name': 'Flow tab'})
    monkeypatch.setattr('agent.services.flow_client.get_flow_client', lambda: bridge)
    before = len(await all_requests(batch['jobs']))
    check = await videos.regeneration_check(batch['id'], group['job_id'], clip['clip_id'])
    assert check['allowed']
    await videos.change(batch['id'], group['job_id'], clip['clip_id'], clip['selected_asset_id'], regenerate=True)
    assert len(await all_requests(batch['jobs'])) == before + 1
    updated = await production.get_job(group['job_id'])
    assert updated['flow_target'] == binding
    assert updated['clips'][0]['output_asset_id'] == clip['selected_asset_id']
    req = await production._one(database, 'SELECT * FROM request WHERE id=?', (updated['clips'][0]['current_request_id'],))
    async def send_mock(req, *args):
        assert current_target.get()['tab_id'] == 99
        assert current_target.get()['account_path'] == '/u/2'
        assert (await bridge.batch_rpc('eb1hJf', 'mock-only'))['status'] == 200
    monkeypatch.setattr(processor, '_process_one_live', send_mock)
    await processor._process_one(req)
    assert len(socket.sent) == 1
    assert socket.sent[0]['params']['flowTarget']['connection_id'] != binding['connection_id']


async def test_no_current_target_creates_no_attempt(phased, monkeypatch):
    from agent.services.flow_client import FlowClient
    client, flow, runner, batch = await setup(phased, monkeypatch)
    async def unavailable(self, project_id, persisted=None):
        raise ValueError('FLOW_TARGET_UNAVAILABLE')
    monkeypatch.setattr(FlowClient, 'manual_regenerate_target', unavailable)
    group = (await videos.review(batch['id']))['groups'][0]; clip = group['clips'][0]
    before = await production.get_job(group['job_id'])
    assert not (await videos.regeneration_check(batch['id'], group['job_id'], clip['clip_id']))['allowed']
    with pytest.raises(ValueError, match='FLOW_TARGET_UNAVAILABLE'):
        await videos.change(batch['id'], group['job_id'], clip['clip_id'], clip['selected_asset_id'], regenerate=True)
    assert (await production.get_job(group['job_id']))['attempts'] == before['attempts']


async def test_manual_regenerate_fenced_job_never_enqueues(phased, monkeypatch):
    from tests.unit.test_newbatch_fence import _fence
    client, flow, runner, batch = await setup(phased, monkeypatch)
    group = (await videos.review(batch['id']))['groups'][0]; clip = group['clips'][0]
    before = await all_requests(batch['jobs'])
    await _fence('JOB', group['job_id'])
    with pytest.raises(ValueError):
        await videos.change(batch['id'], group['job_id'], clip['clip_id'], clip['selected_asset_id'], regenerate=True)
    assert await all_requests(batch['jobs']) == before


async def test_repeated_clicks_survive_restart_and_out_of_order_completion(phased, database, monkeypatch):
    from agent.db import crud
    from agent.services.production_lifecycle import writer
    client, flow, runner, batch = await setup(phased, monkeypatch)
    group = (await videos.review(batch['id']))['groups'][0]
    first, second = group['clips'][:2]
    before = {r['id'] for r in await all_requests(batch['jobs'])}
    base = f"/api/production/input-batches/{batch['id']}/phased/jobs/{group['job_id']}/clips/"
    # Four same-slot clicks and a different-slot click while the job has a writer.
    async with writer(group['job_id']) as held:
        assert held
        replies = await asyncio.gather(*[
            client.post(base + c['clip_id'] + '/regenerate', json={})
            for c in [first, first, second, first, first]])
    assert [r.status_code for r in replies] == [202] * 5
    queued = [r for r in await all_requests(batch['jobs']) if r['id'] not in before]
    assert len(queued) == 5
    assert {r['id'] for r in queued} <= {r['id'] for r in await crud.list_actionable_requests(limit=100)}
    # Both the additive migration and recovery must preserve all queued requests.
    await schema.close_db()
    await schema.init_db()
    await processor.WorkerController()._cleanup_stale_processing()
    assert {r['id'] for r in queued} <= {r['id'] for r in await crud.list_actionable_requests(limit=100)}
    job = await production.get_job(group['job_id'])
    latest = job['clips'][0]['current_request_id']
    newest = next(r for r in queued if r['id'] == latest)
    await processor._process_one(newest)
    selected = (await production.get_job(group['job_id']))['clips'][0]['output_asset_id']
    await runner.tick()
    assert not (await videos.review(batch['id']))['groups'][0]['final_eligible']
    # Latest finishes first; older requests must still generate, not copy its scene.
    for req in queued:
        if req['id'] != latest:
            await processor._process_one(req)
    await _settle(runner, batch['jobs'])
    job = await production.get_job(group['job_id'])
    assert len(flow.videos) == 11
    assert job['clips'][0]['output_asset_id'] == selected
    versions = (await videos.review(batch['id']))['groups'][0]['clips'][0]['versions']
    assert len(versions) == 5 and all(v['status'] == 'READY' for v in versions)
    assert len({v['url'] for v in versions}) == 5
    assert (await videos.review(batch['id']))['groups'][0]['final_eligible']
    assets = {a['id']: a for a in job['assets']}
    snapshot = {v['asset_id']: assets[v['asset_id']] for v in versions}
    # Replaying a stale queue snapshot or callback cannot mutate a finished version.
    for req in queued:
        await processor._process_one(req)
        assert await workflow.generation_success(req['id'], '20000000-0000-4000-8000-000000000099', 'https://example.com/wrong') is False
    assets = {a['id']: a for a in (await production.get_job(group['job_id']))['assets']}
    assert {aid: assets[aid] for aid in snapshot} == snapshot
    assert len(flow.videos) == 11


async def test_click_during_initial_generation_keeps_initial_request(phased, monkeypatch):
    from agent.services.flow_client import FlowClient
    async def target(self, project_id, persisted=None):
        return dict(project_id=project_id, account_path='/u/2', tab_id=99,
                    connection_id='bbbbbbbb-bbbb-4ccc-8ddd-eeeeeeeeeeee')
    monkeypatch.setattr(FlowClient, 'manual_regenerate_target', target)
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)
    client, flow, runner = phased
    batch = await materialized(client, 1, clip_prompts=['A'])
    await generate_all_images(runner, batch)
    await advance(client, batch)
    await runner.tick()
    job = await production.get_job(batch['jobs'][0]['id'])
    clip = job['clips'][0]
    await videos.change(batch['id'], job['id'], clip['id'], None, regenerate=True)
    await _settle(runner, batch['jobs'])
    versions = (await videos.review(batch['id']))['groups'][0]['clips'][0]['versions']
    assert len(flow.videos) == 2
    assert len(versions) == 2 and all(v['status'] == 'READY' for v in versions)


async def test_historical_request_result_reconciles_after_crash(phased, database, monkeypatch):
    from agent.db import crud
    client, flow, runner, batch = await setup(phased, monkeypatch)
    group = (await videos.review(batch['id']))['groups'][0]; clip = group['clips'][0]
    for _ in range(2):
        await videos.change(batch['id'], group['job_id'], clip['clip_id'], None, regenerate=True)
    job = await production.get_job(group['job_id'])
    old = [a for a in job['attempts'] if a['clip_id'] == clip['clip_id']][-2]
    media = '20000000-0000-4000-8000-000000000099'
    await crud.update_request(old['request_id'], status='COMPLETED', media_id=media, output_url='https://example.com/recovered')
    await _settle(runner, batch['jobs'])
    job = await production.get_job(group['job_id'])
    asset = next(a for a in job['assets'] if a['id'] == old['output_asset_id'])
    assert asset['status'] == 'COMPLETED' and asset['flow_media_id'] == media
    assert job['clips'][0]['output_asset_id'] != asset['id']


async def test_no_duplicate_click_during_dispatch_and_request_fence(phased, database, monkeypatch):
    from tests.unit.test_newbatch_fence import _fence
    client, flow, runner, batch = await setup(phased, monkeypatch)
    group = (await videos.review(batch['id']))['groups'][0]; first, second = group['clips'][:2]
    await videos.change(batch['id'], group['job_id'], first['clip_id'], None, regenerate=True)
    queued = next(r for r in await all_requests(batch['jobs']) if r['status'] == 'PENDING')
    entered, release = asyncio.Event(), asyncio.Event()
    original = flow.generate_video
    async def pause(**kwargs):
        entered.set()
        await release.wait()
        return await original(**kwargs)
    monkeypatch.setattr(flow, 'generate_video', pause)
    running = asyncio.create_task(processor._process_one(queued))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        # §2: while that paid send is in flight its outcome is unproven, so that
        # slot is never sent again — even for an explicit extra version. Another
        # slot of the same job stays independent.
        for _ in range(2):
            with pytest.raises(ValueError, match='chưa được xác định'):
                await videos.change(batch['id'], group['job_id'], first['clip_id'], None, regenerate=True)
        await videos.change(batch['id'], group['job_id'], second['clip_id'], None, regenerate=True)
    finally:
        release.set()
        await running
    stored = await production._one(database, 'SELECT * FROM request WHERE id=?', (queued['id'],))
    assert stored['status'] == 'COMPLETED' and stored['output_url']
    # With the outcome proven, explicit versions are allowed again (and still
    # queue independently while the previous request is merely unsent).
    for clip in (first, second, first):
        await videos.change(batch['id'], group['job_id'], clip['clip_id'], None, regenerate=True)
    # Fence an independent request after admission: neither stale worker nor
    # claim/recovery may send it, even though it has the new independent flag.
    pending = [r for r in await all_requests(batch['jobs']) if r['status'] == 'PENDING']
    assert len(pending) == 4  # 1 queued during the dispatch + 3 explicit versions
    fenced = pending[0]
    await _fence('REQUEST', fenced['id'])
    before = len(flow.videos)
    await processor._process_one(fenced)
    assert await workflow.claim_generation(fenced['id']) is False
    assert await workflow.recover_generation(fenced) is True
    assert len(flow.videos) == before
    for req in pending[1:]:
        await processor._process_one(req)
    assert len(flow.videos) == 10


async def test_regenerate_prompt_is_request_local_and_history_stays(phased, database, monkeypatch):
    """Edit-prompt regenerate: the override rides only its own request; the scene,
    the clip's stored prompt and every prior version keep their original prompt."""
    from agent.db import crud
    client, flow, runner, batch = await setup(phased, monkeypatch)
    state = await videos.review(batch['id'])
    group = state['groups'][0]; clip = group['clips'][0]
    path = f"/api/production/input-batches/{batch['id']}/phased/jobs/{group['job_id']}/clips/{clip['clip_id']}"
    check = (await client.get(path + '/regenerate-check')).json()
    assert check['allowed']
    job_before = await production.get_job(group['job_id'])
    clip_before = next(c for c in job_before['clips'] if c['id'] == clip['clip_id'])
    scene_id = clip_before['flowkit_scene_id']
    scene_prompt_before = (await (await database.execute(
        'SELECT video_prompt FROM scene WHERE id=?', (scene_id,))).fetchone())['video_prompt']
    original_built = flow.videos[0]['prompt']

    # Button 1 semantics: no prompt → the selected version's prompt is reused.
    assert (await client.post(path + '/regenerate', json={})).status_code == 202
    # Button 2 semantics: each edited click carries its own prompt.
    edited = 'Camera orbits slowly clockwise around the product, no dialogue.'
    assert (await client.post(path + '/regenerate', json={'prompt': edited})).status_code == 202
    assert (await client.post(path + '/regenerate', json={'prompt': '  Tilt up gently, silent.  '})).status_code == 202
    await _settle(runner, batch['jobs'])

    # Dispatches: the first reuse matches the original build; the edited ones
    # contain exactly their override (build may only append, never replace).
    assert flow.videos[-3]['prompt'] == original_built
    assert edited in flow.videos[-2]['prompt']
    assert 'Tilt up gently, silent.' in flow.videos[-1]['prompt']
    assert len(flow.videos) == 9

    # Persistence: the override lives on its request row only.
    job = await production.get_job(group['job_id'])
    attempts = [a for a in job['attempts'] if a['clip_id'] == clip['clip_id']]
    assert len(attempts) == 4
    stored = [(await crud.get_request(a['request_id'])).get('edit_prompt') for a in attempts]
    assert stored == [None, None, edited, 'Tilt up gently, silent.']

    # History untouched: scene and clip prompts are byte-identical.
    scene_prompt_after = (await (await database.execute(
        'SELECT video_prompt FROM scene WHERE id=?', (scene_id,))).fetchone())['video_prompt']
    assert scene_prompt_after == scene_prompt_before
    clip_row = await (await database.execute(
        'SELECT prompt, effective_prompt FROM production_clip WHERE id=?', (clip['clip_id'],))).fetchone()
    assert clip_row['prompt'] == clip_before['prompt']
    assert clip_row['effective_prompt'] == clip_before.get('effective_prompt')

    # Review payload: per-version prompt reflects what each version really used.
    state2 = await videos.review(batch['id'])
    updated = next(c for g in state2['groups'] for c in g['clips'] if c['clip_id'] == clip['clip_id'])
    assert updated['prompt'] == clip_before['prompt']
    assert [v['prompt'] for v in updated['versions']] == [
        clip_before['prompt'], clip_before['prompt'], edited, 'Tilt up gently, silent.']
    # Old finished versions keep their asset and READY status; nothing was replaced.
    assert updated['versions'][0]['status'] == 'READY' and updated['versions'][0]['asset_id'] == clip['selected_asset_id']
