"""TASK 03/04/05: mid-flight Flow account/project switch, real SQLite/HTTP/worker.

Google is the fake transport only; every state transition, guard and idempotency
check is exercised against the durable DB. No media is ever written to Production.
"""
import json
from pathlib import Path
from uuid import UUID, uuid4, uuid5

import pytest

from agent.db import crud, production, production_workflow as workflow, schema
from agent.sdk.services import operations
from agent.services.flow_target import target_json
from agent.worker import processor
from tests.unit.test_production_input import PROJECT_ID, _settle, create_plan, picture
from tests.unit.test_production_phased import (
    client, database, phased, materialized, generate_all_images,
)
from tests.unit.test_production_phased_clips import advance

OLD = dict(project_id=PROJECT_ID, account_path='/u/2', tab_id=88,
           connection_id='dddddddd-dddd-4eee-8fff-000000000099')
NEW = dict(project_id='91000000-0000-4000-8000-000000000002', account_path='/u/3',
           tab_id=101, connection_id='eeeeeeee-eeee-4eee-8fff-0000000000aa')
PENDING_VIDEO = {'data': {'operations': [{'operation': {'name': str(uuid4())},
                 'status': 'MEDIA_GENERATION_STATUS_PENDING'}]}}


def live(monkeypatch, flow, binding=NEW, connected=True):
    """A connected Extension showing exactly the selected tab, plus a live uploader."""
    holder = {'binding': binding, 'connected': connected}

    async def listing():
        return {'tabs': [{'binding': holder['binding'], 'name': 'Flow project', 'url': ''}], 'errors': []}

    monkeypatch.setattr(flow, 'list_flow_tabs', listing, raising=False)
    monkeypatch.setattr(flow, 'has_bound_connection', lambda connection_id: holder['connected'])

    async def upload(encoded, **kw):
        flow.uploads.append(kw)
        return {'status': 200, '_mediaId': str(uuid4())}

    monkeypatch.setattr(flow, 'upload_image', upload)
    monkeypatch.setattr('agent.services.flow_client.get_flow_client', lambda: flow)
    return holder


async def bind(database, jobs, target=OLD):
    for job in jobs:
        await database.execute('UPDATE production_job SET flow_target=? WHERE id=?',
                               (target_json(target), job['id']))
    await database.commit()


def split_video(monkeypatch, flow, successes=1):
    """The first dispatches succeed; every later submit is quota-rejected by Google."""
    calls = []

    async def generate_video(**kw):
        calls.append(kw)
        flow.videos.append(kw)
        if len(calls) <= successes:
            return json.loads(json.dumps(PENDING_VIDEO))
        return {'error': 'PUBLIC_ERROR_USER_QUOTA_REACHED'}

    monkeypatch.setattr(flow, 'generate_video', generate_video)
    return calls


def split_image(monkeypatch, flow, successes=1):
    calls = []
    original = flow.generate_images

    async def generate_images(**kw):
        calls.append(kw)
        if len(calls) <= successes:
            return await original(**kw)
        return {'error': 'PUBLIC_ERROR_USER_QUOTA_REACHED'}

    monkeypatch.setattr(flow, 'generate_images', generate_images)
    return calls


async def localize_image(database, root, job_id):
    """Give the generated image a verified local copy, as the operator keeps on disk."""
    job = await production.get_job(job_id)
    image = job['generated_image']
    path = Path(root) / f"{job_id}-image.png"
    path.write_bytes(picture('#c8b070'))
    await database.execute('UPDATE production_asset SET local_path=? WHERE id=?', (str(path), image['id']))
    await database.commit()
    return image


async def media_row(database, asset_id):
    cursor = await database.execute('SELECT * FROM production_target_media WHERE asset_id=?', (asset_id,))
    row = await cursor.fetchone()
    return dict(row) if row else None


async def request_count(database):
    cursor = await database.execute('SELECT count(*) FROM request')
    return (await cursor.fetchone())[0]


def endpoint(batch_id):
    return f'/api/production/input-batches/{batch_id}/retarget'


async def preview(client, batch_id, target=NEW):
    response = await client.post(endpoint(batch_id) + '/preview', json={'target': target})
    assert response.status_code == 200, response.text
    return response.json()


async def apply(client, batch_id, revision, key, target=NEW):
    response = await client.post(endpoint(batch_id) + '/apply',
                                 json={'target': target, 'revision': revision, 'idempotency_key': key})
    assert response.status_code == 202, response.text
    return response.json()


async def prepare(runner, ticks=3):
    for _ in range(ticks):
        await runner.tick()


async def clip_phase_batch(phased, database, monkeypatch, tmp_path):
    """One job whose first clip is COMPLETED and whose second is quota-rejected."""
    client, flow, runner = phased
    batch = await materialized(client, 1)
    await bind(database, batch['jobs'])
    original = flow.generate_video
    split_video(monkeypatch, flow, successes=1)
    await generate_all_images(runner, batch)
    await advance(client, batch)
    await _settle(runner, batch['jobs'])
    monkeypatch.setattr(flow, 'generate_video', original)  # only the incident failed
    job = await production.get_job(batch['jobs'][0]['id'])
    assert job['status'] == 'FAILED' and job['execution_target'] == 'CLIPS'
    first, second = job['clips']
    assert (first['status'], second['status']) == ('COMPLETED', 'FAILED')
    image = await localize_image(database, tmp_path, job['id'])
    return client, flow, runner, batch, job, image


async def image_phase_batch(phased, database, monkeypatch, tmp_path, jobs_count=1):
    """Whole image phase: the first job is quota-rejected, later jobs stay READY."""
    client, flow, runner = phased
    batch = await materialized(client, jobs_count)
    await bind(database, batch['jobs'])
    original = flow.generate_images
    split_image(monkeypatch, flow, successes=jobs_count - 1)
    await generate_all_images(runner, batch)
    monkeypatch.setattr(flow, 'generate_images', original)
    jobs = [await production.get_job(job['id']) for job in batch['jobs']]
    for job in jobs:
        image = job['generated_image']
        if image and image['status'] == 'COMPLETED':
            await localize_image(database, tmp_path, job['id'])
    return client, flow, runner, batch, jobs


async def test_clip_switch_reissues_only_missing_clip_without_duplicates(phased, database, monkeypatch, tmp_path):
    client, flow, runner, batch, job, image = await clip_phase_batch(phased, database, monkeypatch, tmp_path)
    old_video, old_image_media = job['flowkit_video_id'], image['flow_media_id']
    old_scenes = {clip['id']: clip['flowkit_scene_id'] for clip in job['clips']}
    old_requests = await crud.list_requests(video_id=old_video)
    holder = live(monkeypatch, flow)

    view = await preview(client, batch['id'])
    assert view['phase'] == 'CLIPS' and view['jobs_total'] == 1
    assert (view['clips_total'], view['clips_completed'], view['clips_eligible']) == (2, 1, 1)
    assert view['blocked'] == []
    kinds = sorted(entry['kind'] for entry in view['media'])
    assert kinds == ['CLIP', 'GENERATED_IMAGE', 'REFERENCE']
    kept = next(entry for entry in view['media'] if entry['kind'] == 'CLIP')
    assert kept['clip_position'] == 1 and kept['local_available'] is False and kept['reason']
    assert all(entry['local_available'] for entry in view['media'] if entry['kind'] != 'CLIP')
    assert view['target']['project_id'] == NEW['project_id'] and view['target']['tab_id'] == NEW['tab_id']
    assert view['current_targets'] == [json.loads(target_json(OLD))]

    # Saving the target only pins mapping + prepares media: no request, no generation.
    requests_before, videos_before = await request_count(database), len(flow.videos)
    state = await apply(client, batch['id'], view['revision'], 'switch-1')
    assert state['status'] == 'SWITCHING' and state['locked'] and state['revision'] == 1
    switched = await production.get_job(job['id'])
    assert switched['flowkit_project_id'] == NEW['project_id']
    assert switched['flowkit_video_id'] not in (None, old_video)
    assert set(clip['flowkit_scene_id'] for clip in switched['clips']).isdisjoint(old_scenes.values())
    assert all(attempt['flow_target'] == target_json(OLD) for attempt in switched['attempts']
               if attempt['stage'] in ('GENERATING_IMAGE', 'GENERATING_CLIPS'))
    assert await request_count(database) == requests_before
    assert len(flow.videos) == videos_before
    # Replayed save (same durable request) never creates a second mapping; a
    # different key while switching is refused.
    replay = await apply(client, batch['id'], view['revision'], 'switch-1')
    assert replay['revision'] == 1
    busy = await client.post(endpoint(batch['id']) + '/apply',
                             json={'target': NEW, 'revision': 1, 'idempotency_key': 'switch-other'})
    assert busy.status_code == 409
    assert len(await crud.list_requests(video_id=(await production.get_job(job['id']))['flowkit_video_id'])) == 0

    await prepare(runner)
    state = (await client.get(endpoint(batch['id']))).json()
    assert state['status'] == 'PREPARED' and state['can_continue'] and state['error'] is None
    assert len(state['media']) == 2 and all(media['status'] == 'COMPLETED' for media in state['media'])
    stale = await client.post(endpoint(batch['id']) + '/apply',
                              json={'target': NEW, 'revision': 0, 'idempotency_key': 'switch-2'})
    assert stale.status_code == 409 and 'cũ' in stale.json()['detail']

    # Continuing queues only the missing clip; the completed one keeps its old result.
    resumed = await client.post(endpoint(batch['id']) + '/continue', json={'revision': 1})
    assert resumed.status_code == 202, resumed.text
    body = resumed.json()
    assert body['queued'] == 1 and body['status'] == 'APPLIED'
    switched = await production.get_job(job['id'])
    assert switched['status'] == 'GENERATING_CLIPS'
    new_requests = await crud.list_requests(video_id=switched['flowkit_video_id'])
    assert len(new_requests) == 1
    request = new_requests[0]
    assert request['project_id'] == NEW['project_id']
    assert request['scene_id'] == switched['clips'][1]['flowkit_scene_id']
    assert request['scene_id'] != old_scenes[switched['clips'][1]['id']]
    queued_attempt = [a for a in switched['attempts'] if a['clip_id'] == switched['clips'][1]['id']][-1]
    assert queued_attempt['request_id'] == request['id']
    assert queued_attempt['flow_target'] == target_json(NEW)
    assert await request_count(database) == requests_before + 1
    assert len(flow.videos) == videos_before
    # A replayed continue (lost response, double click) queues nothing new.
    again = await client.post(endpoint(batch['id']) + '/continue', json={'revision': 1})
    assert again.status_code == 202 and again.json()['queued'] == 0
    assert await request_count(database) == requests_before + 1

    await _settle(runner, batch['jobs'])
    assert len(flow.videos) == videos_before + 1
    uploaded = await media_row(database, image['id'])
    assert flow.videos[-1]['start_image_media_id'] == uploaded['flow_media_id']
    assert flow.videos[-1]['project_id'] == NEW['project_id']
    final = await production.get_job(job['id'])
    assert final['clips'][1]['status'] == 'COMPLETED'
    assert final['status'] == 'DRAFT' and final['boundary_state'] == 'CLIPS_READY'
    # Historical mapping/media stay untouched: the old scene still points at the
    # old account's image media, and the old request history is unchanged.
    old_scene = await crud.get_scene(old_scenes[job['clips'][0]['id']])
    assert old_scene['horizontal_image_media_id'] == old_image_media
    assert len(await crud.list_requests(video_id=old_video)) == len(old_requests)
    blocked = next(row for row in old_requests if row['status'] == 'FAILED')
    assert 'PRODUCTION_QUOTA_REJECTED' in blocked['error_message']


async def test_image_switch_carries_ready_image_and_reopens_rejected_slot(phased, database, monkeypatch, tmp_path):
    client, flow, runner, batch, jobs = await image_phase_batch(phased, database, monkeypatch, tmp_path, jobs_count=2)
    rejected = next(job for job in jobs if job['status'] == 'FAILED')
    carried = next(job for job in jobs if job['status'] == 'DRAFT')
    assert rejected['generated_image']['status'] == 'FAILED'
    assert carried['generated_image']['status'] == 'COMPLETED'
    old_scenes = {job['id']: [clip['flowkit_scene_id'] for clip in job['clips']] for job in jobs}
    holder = live(monkeypatch, flow)

    view = await preview(client, batch['id'])
    assert view['phase'] == 'IMAGE' and view['clips_completed'] == 0 and view['blocked'] == []
    kinds = sorted(entry['kind'] for entry in view['media'])
    assert kinds == ['GENERATED_IMAGE', 'REFERENCE', 'REFERENCE']
    assert all(entry['local_available'] for entry in view['media'])
    # Only the successful generation is recorded; the quota-rejected submit never
    # reached the fake's success path.
    assert len(flow.images) == 1

    state = await apply(client, batch['id'], view['revision'], 'image-switch')
    assert state['status'] == 'SWITCHING'
    assert len(flow.images) == 1
    pause_url = f"/api/production/input-batches/{batch['id']}/phased/pause"
    assert (await client.put(pause_url, json={'image_paused': True})).status_code == 200
    uploads = len(flow.uploads)
    await prepare(runner, ticks=1)
    assert len(flow.uploads) == uploads
    assert (await client.get(endpoint(batch['id']))).json()['status'] == 'SWITCHING'
    assert (await client.put(pause_url, json={'image_paused': False})).status_code == 200
    await prepare(runner, ticks=4)
    state = (await client.get(endpoint(batch['id']))).json()
    assert state['status'] == 'PREPARED' and state['error'] is None
    assert len(state['media']) == 3 and all(media['status'] == 'COMPLETED' for media in state['media'])

    resumed = await client.post(endpoint(batch['id']) + '/continue', json={'revision': state['revision']})
    assert resumed.status_code == 202, resumed.text
    assert resumed.json()['queued'] == 1
    rejected = await production.get_job(rejected['id'])
    carried = await production.get_job(carried['id'])
    new_images = await crud.list_requests(video_id=rejected['flowkit_video_id'])
    assert len(new_images) == 1 and new_images[0]['type'] == 'REGENERATE_IMAGE'
    assert new_images[0]['project_id'] == NEW['project_id']
    assert new_images[0]['scene_id'] == rejected['clips'][0]['flowkit_scene_id']
    assert await crud.list_requests(video_id=carried['flowkit_video_id']) == []
    # The carried READY image is not re-sent, and the reference characters now use
    # the new project's uploaded media — a later manual regeneration is valid there.
    reference = rejected['references'][0]
    uploaded = await media_row(database, reference['id'])
    character = await crud.get_character(str(uuid5(UUID(rejected['id']), reference['id'])))
    assert character['media_id'] == uploaded['flow_media_id']

    await _settle(runner, batch['jobs'])
    assert len(flow.images) == 2
    assert flow.images[-1]['project_id'] == NEW['project_id']
    assert flow.images[-1]['character_media_ids'] == [uploaded['flow_media_id']]
    reviewed = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()
    item = next(entry for entry in reviewed['items'] if entry['job_id'] == rejected['id'])
    assert item['image_state'] == 'READY' and item['selected_asset_id'] == item['current_asset_id']

    # The switch keeps the clip phase usable: both jobs continue on the new target.
    moved = await advance(client, batch)
    assert set(moved['transitioned_job_ids']) == {rejected['id'], carried['id']}
    await _settle(runner, batch['jobs'])
    assert len(flow.videos) == 4
    for entry in (rejected, carried):
        detail = await production.get_job(entry['id'])
        assert detail['approved_image_asset_id'] == detail['generated_image_asset_id']
        assert set(clip['flowkit_scene_id'] for clip in detail['clips']).isdisjoint(old_scenes[entry['id']])
        # The carried image uses its NEW-project upload; the re-sent one was born
        # on the new project and needs none.
        asset = detail['generated_image']
        uploaded = await media_row(database, asset['id'])
        expected = uploaded['flow_media_id'] if uploaded else asset['flow_media_id']
        scene = await crud.get_scene(detail['clips'][0]['flowkit_scene_id'])
        assert scene['horizontal_image_media_id'] == expected
        starts = [call for call in flow.videos if call['start_image_media_id'] == expected]
        assert len(starts) == 2 and all(call['project_id'] == NEW['project_id'] for call in starts)
        assert all(clip['status'] == 'COMPLETED' for clip in detail['clips'])


@pytest.mark.parametrize('mutation', ['processing', 'hold'])
async def test_unresolved_clip_blocks_new_target_and_late_callback_reconciles(
        phased, database, monkeypatch, tmp_path, mutation):
    """§2 fail-closed on the new target: an unproven send is never replaced, even
    when a later attempt reports quota. Its late result still lands on old mapping."""
    client, flow, runner, batch, job, image = await clip_phase_batch(phased, database, monkeypatch, tmp_path)
    old_video = job['flowkit_video_id']
    clip = job['clips'][1]
    attempt = [entry for entry in job['attempts'] if entry['clip_id'] == clip['id']][-1]
    operation = '1a724fd9-0000-4000-8000-0000000000aa'
    if mutation == 'processing':
        await database.execute("UPDATE request SET status='PROCESSING', request_id=?, error_message=? WHERE id=?",
                               (operation, 'PRODUCTION_POLL_WAIT', attempt['request_id']))
        await database.execute("UPDATE production_attempt SET status='PROCESSING', external_operation_id=? WHERE id=?",
                               (operation, attempt['id']))
    else:
        # An operation id with no proven outcome stays unresolved even though
        # the setup's receipt also carries a quota rejection (the 05/c1 shape).
        await database.execute("UPDATE request SET status='FAILED', request_id=?, error_message=? WHERE id=?",
                               (operation, 'PRODUCTION_OUTCOME_UNKNOWN', attempt['request_id']))
        await database.execute("UPDATE production_attempt SET status='FAILED', error=? WHERE id=?",
                               ('PRODUCTION_OUTCOME_UNKNOWN', attempt['id']))
    # A newer attempt that merely reports quota must not unlock the slot.
    later_request = await crud.insert_request(await schema.get_db(), 'GENERATE_VIDEO',
                                              orientation='HORIZONTAL', scene_id=clip['flowkit_scene_id'],
                                              project_id=OLD['project_id'], video_id=old_video)
    later_attempt = str(uuid4())
    await database.execute("UPDATE request SET status='FAILED', error_message=? WHERE id=?",
                           ('PRODUCTION_QUOTA_REJECTED: PUBLIC_ERROR_USER_QUOTA_REACHED', later_request))
    number = max(entry['attempt_number'] for entry in job['attempts'] if entry['clip_id'] == clip['id']) + 1
    await database.execute('''INSERT INTO production_attempt
        (id,job_id,stage,clip_id,request_id,attempt_number,status,error,flow_target)
        VALUES (?,?,'GENERATING_CLIPS',?,?,?,'FAILED',?,?)''',
        (later_attempt, job['id'], clip['id'], later_request, number,
         'PRODUCTION_QUOTA_REJECTED', target_json(OLD)))
    await database.commit()

    holder = live(monkeypatch, flow)
    view = await preview(client, batch['id'])
    assert view['clips_eligible'] == 0
    blocked = [entry for entry in view['blocked'] if entry.get('clip_position') == clip['position']]
    assert len(blocked) == 1 and 'không gửi lại' in blocked[0]['reason']
    state = await apply(client, batch['id'], view['revision'], f'unresolved-{mutation}')
    assert state['status'] == 'SWITCHING'
    await prepare(runner, ticks=3)
    videos_before = len(flow.videos)
    resumed = (await client.post(endpoint(batch['id']) + '/continue',
                                 json={'revision': state['revision']})).json()
    assert resumed['queued'] == 0 and resumed['status'] == 'APPLIED'
    assert len(flow.videos) == videos_before
    switched = await production.get_job(job['id'])
    assert await crud.list_requests(video_id=switched['flowkit_video_id']) == []

    # Old callback: accepted against the mapping it was sent to, never resubmitted.
    media = str(uuid4())
    assert await workflow.generation_success(attempt['request_id'], media, 'https://example.com/recovered') is True
    settled = await production.get_job(job['id'])
    assert settled['clips'][1]['status'] == 'COMPLETED'
    assert settled['clips'][1]['output_asset_id'] == attempt['output_asset_id']
    assert len(flow.videos) == videos_before
    await runner.tick()
    final = await production.get_job(job['id'])
    assert final['status'] == 'DRAFT' and final['boundary_state'] == 'CLIPS_READY'
    assert final['clips'][0]['output_asset_id'] == job['clips'][0]['output_asset_id']


async def test_old_attempt_dispatch_keeps_old_target_and_job_keeps_new(
        phased, database, monkeypatch, tmp_path):
    """After the job is pinned to the NEW target, an attempt that was queued on
    the OLD one still resolves and dispatches against the OLD project — and its
    verified binding is never written back as the job's target."""
    from agent.services.flow_target import current_target

    client, flow, runner, batch, job, image = await clip_phase_batch(
        phased, database, monkeypatch, tmp_path)
    clip = job['clips'][1]
    attempt = next(entry for entry in job['attempts']
                   if entry['clip_id'] == clip['id'] and entry['request_id'])
    operation = '1a724fd9-0000-4000-8000-0000000000ab'
    # An in-flight send on the OLD target: the outcome is not proven yet.
    await database.execute("UPDATE request SET status='PROCESSING', request_id=?, error_message=? WHERE id=?",
                           (operation, 'PRODUCTION_POLL_WAIT', attempt['request_id']))
    await database.execute("UPDATE production_attempt SET status='PROCESSING', external_operation_id=? WHERE id=?",
                           (operation, attempt['id']))
    await database.commit()

    holder = {'tabs': [dict(OLD), dict(NEW)]}
    async def listing():
        return {'tabs': [{'binding': dict(tab), 'name': 'Flow project', 'url': ''}
                         for tab in holder['tabs']], 'errors': []}
    monkeypatch.setattr(flow, 'list_flow_tabs', listing, raising=False)
    monkeypatch.setattr(flow, 'has_bound_connection', lambda connection_id: True)
    monkeypatch.setattr('agent.services.flow_client.get_flow_client', lambda: flow)

    await apply(client, batch['id'], (await preview(client, batch['id']))['revision'], 'old-attempt')
    switched = await production.get_job(job['id'])
    assert switched['flowkit_project_id'] == NEW['project_id']
    assert switched['flow_target'] == json.loads(target_json(NEW))

    seen = []
    async def capture(req, *args):
        seen.append(current_target.get())
    monkeypatch.setattr(processor, '_process_one_live', capture)
    await processor._process_one(await crud.get_request(attempt['request_id']))

    assert seen == [dict(OLD)]
    after = await production.get_job(job['id'])
    assert after['flow_target'] == json.loads(target_json(NEW))
    assert (await crud.get_request(attempt['request_id']))['status'] == 'PROCESSING'


async def test_worker_claim_race_never_duplicates_and_reissues_unsent_turn(phased, database, monkeypatch, tmp_path):
    client, flow, runner = phased
    batch = await materialized(client, 1)
    await bind(database, batch['jobs'])
    await generate_all_images(runner, batch)
    await advance(client, batch)
    await runner.tick()  # queue both clips; the worker has not run yet
    job = await production.get_job(batch['jobs'][0]['id'])
    old_video = job['flowkit_video_id']
    first, second = job['clips']
    old_requests = {clip['id']: clip['current_request_id'] for clip in job['clips']}
    assert all(old_requests.values())
    await localize_image(database, tmp_path, job['id'])
    # The worker claims the first clip while the operator is on the preview screen.
    assert await workflow.claim_generation(old_requests[first['id']]) is True

    holder = live(monkeypatch, flow)
    view = await preview(client, batch['id'])
    assert view['clips_eligible'] == 1
    assert [entry['clip_position'] for entry in view['blocked']] == [first['position']]
    state = await apply(client, batch['id'], view['revision'], 'race-claim')
    assert state['status'] == 'SWITCHING'
    requests = {row['id']: row for row in await crud.list_requests(video_id=old_video)}
    assert requests[old_requests[first['id']]]['status'] == 'PROCESSING'
    unsent = requests[old_requests[second['id']]]
    assert unsent['status'] == 'FAILED' and 'PRODUCTION_RETARGET_UNSENT' in unsent['error_message']
    claimed_attempt = next(entry for entry in (await production.get_job(job['id']))['attempts']
                           if entry['request_id'] == old_requests[first['id']])
    assert claimed_attempt['status'] == 'PROCESSING'
    # A stale queue reader cannot send while the switch is pinned.
    videos_before = len(flow.videos)
    await processor._process_one(requests[old_requests[first['id']]])
    assert len(flow.videos) == videos_before
    # The processor releases the post-claim race as provably unsent; it is then
    # eligible exactly once on the new target.
    assert await workflow.abandon_claim_for_retarget(old_requests[first['id']])
    await prepare(runner, ticks=3)
    resumed = (await client.post(endpoint(batch['id']) + '/continue',
                                 json={'revision': state['revision']})).json()
    assert resumed['queued'] == 2
    replay = (await client.post(endpoint(batch['id']) + '/continue',
                                json={'revision': state['revision']})).json()
    assert replay['queued'] == 0
    await _settle(runner, batch['jobs'])
    assert len(flow.videos) == videos_before + 2
    switched = await production.get_job(job['id'])
    assert {entry['project_id'] for entry in await crud.list_requests(video_id=switched['flowkit_video_id'])} == {NEW['project_id']}
    assert all(clip['status'] == 'COMPLETED' for clip in switched['clips'])
    assert switched['status'] == 'DRAFT'


async def test_switch_requires_live_verified_tab_phased_batch_and_fresh_revision(
        phased, database, monkeypatch, tmp_path):
    client, flow, runner, batch, jobs = await image_phase_batch(phased, database, monkeypatch, tmp_path)
    holder = live(monkeypatch, flow)
    # The tab now shows a different project: preview refuses before any write.
    holder['binding'] = dict(NEW, tab_id=NEW['tab_id'] + 1)
    response = await client.post(endpoint(batch['id']) + '/preview', json={'target': NEW})
    assert response.status_code == 409 and 'Tab/project' in response.json()['detail']
    holder['binding'] = NEW
    holder['connected'] = False
    response = await client.post(endpoint(batch['id']) + '/preview', json={'target': NEW})
    assert response.status_code == 409 and 'Kết nối Extension' in response.json()['detail']
    holder['connected'] = True
    assert (await client.get(endpoint(batch['id']))).json()['status'] == 'IDLE'
    # Only PHASED batches may switch, so an AUTO batch is untouched.
    auto = await create_plan(client, kol_enabled=False, review_mode='AUTO')
    response = await client.post(f"/api/production/input-batches/{auto['id']}/retarget/preview",
                                 json={'target': NEW})
    assert response.status_code == 409 and 'PHASED' in response.json()['detail']
    response = await client.post(f"/api/production/input-batches/{auto['id']}/retarget/apply",
                                 json={'target': NEW, 'revision': 0, 'idempotency_key': 'auto'})
    assert response.status_code == 409

    view = await preview(client, batch['id'])
    stale = await client.post(endpoint(batch['id']) + '/apply',
                              json={'target': NEW, 'revision': view['revision'] + 1, 'idempotency_key': 'stale'})
    assert stale.status_code == 409 and 'cũ' in stale.json()['detail']
    state = await apply(client, batch['id'], view['revision'], 'validation')
    assert state['status'] == 'SWITCHING'
    # The tab loses its live connection between save and preparation. That id is
    # minted per session and never reused, so nothing can ever upload on it: the
    # rows that provably never reached Flow settle as FAILED, which is exactly
    # what re-opens target selection instead of parking the batch in SWITCHING.
    uploads_before = len(flow.uploads)
    holder['connected'] = False
    await prepare(runner, ticks=2)
    state = (await client.get(endpoint(batch['id']))).json()
    assert len(flow.uploads) == uploads_before  # no RPC was even attempted
    assert state['status'] == 'PREPARED' and state['error']
    assert all(entry['status'] == 'FAILED' for entry in state['media'])
    assert all(job['status'] == 'BLOCKED' for job in state['jobs'])
    # The same project reopened as a new session: preview/apply run again and only
    # prepare media — no generation is queued by the recovery itself.
    fresh = dict(NEW, connection_id='ffffffff-ffff-4eee-8fff-0000000000bb', tab_id=NEW['tab_id'] + 3)
    holder['binding'], holder['connected'] = fresh, True
    view = await preview(client, batch['id'], fresh)
    rebound = await apply(client, batch['id'], view['revision'], 'rebind-after-disconnect', fresh)
    assert rebound['status'] == 'SWITCHING'
    await prepare(runner, ticks=4)
    state = (await client.get(endpoint(batch['id']))).json()
    assert state['status'] == 'PREPARED' and state['error'] is None
    assert all(entry['status'] == 'COMPLETED' for entry in state['media'])
    assert len(flow.uploads) == uploads_before + len(state['media'])
    assert (await client.post(endpoint(batch['id']) + '/continue',
                              json={'revision': state['revision'] + 1})).status_code == 409


async def test_lost_tab_during_prep_settles_for_rebind_and_recovers(
        phased, database, monkeypatch, tmp_path):
    """No Flow tab at all must not park the batch in SWITCHING forever.

    A pre-send tab rejection means nothing left the machine, so the row is
    settled as FAILED: that is what surfaces the in-card re-select affordance.
    """
    client, flow, runner, batch, job, image = await clip_phase_batch(phased, database, monkeypatch, tmp_path)
    live(monkeypatch, flow)
    baseline = await request_count(database)
    view = await preview(client, batch['id'])
    state = await apply(client, batch['id'], view['revision'], 'lost-tab')
    assert state['status'] == 'SWITCHING'

    async def closed_tab(encoded, **kw):
        flow.uploads.append(kw)
        return {'error': 'NO_FLOW_TAB'}

    monkeypatch.setattr(flow, 'upload_image', closed_tab)
    await prepare(runner, ticks=4)
    state = (await client.get(endpoint(batch['id']))).json()
    assert state['status'] == 'PREPARED' and state['can_continue']
    assert state['error'] and 'Chưa chuyển được media' in state['error']
    assert [entry['status'] for entry in state['jobs']] == ['BLOCKED']
    lost = [entry for entry in state['media'] if entry['status'] == 'FAILED']
    assert lost and 'Tab Flow' in lost[0]['error']
    assert await request_count(database) == baseline
    resumed = (await client.post(endpoint(batch['id']) + '/continue',
                                 json={'revision': state['revision']})).json()
    assert resumed['queued'] == 0 and await request_count(database) == baseline

    # The operator re-selects the freshly opened tab and saves: same project and
    # account, only the tab id changed, so nothing is re-mapped and no media row
    # is re-sent by itself — the save re-arms the preparation.
    rebound = dict(NEW, tab_id=102)
    live(monkeypatch, flow, binding=rebound)
    view = await preview(client, batch['id'], target=rebound)
    assert view['revision'] == state['revision']
    state = await apply(client, batch['id'], view['revision'], 'lost-tab-rebind', target=rebound)
    assert state['status'] == 'SWITCHING'
    assert sorted(entry['status'] for entry in state['media']) == ['PENDING', 'PENDING']

    await prepare(runner, ticks=4)
    state = (await client.get(endpoint(batch['id']))).json()
    assert state['status'] == 'PREPARED' and state['error'] is None
    assert all(entry['status'] == 'COMPLETED' for entry in state['media'])
    assert state['target']['tab_id'] == 102 and state['target']['project_id'] == NEW['project_id']
    sent_before = await request_count(database)
    resumed = (await client.post(endpoint(batch['id']) + '/continue',
                                 json={'revision': state['revision']})).json()
    assert resumed['queued'] == 1
    assert await request_count(database) == sent_before + 1


async def test_tab_mismatch_during_media_upload_remains_provably_unsent(
        phased, database, monkeypatch, tmp_path):
    from agent.db import production_retarget
    client, flow, runner, batch, job, image = await clip_phase_batch(phased, database, monkeypatch, tmp_path)
    live(monkeypatch, flow)
    view = await preview(client, batch['id'])
    state = await apply(client, batch['id'], view['revision'], 'tab-mismatch')
    media = state['media'][0]
    baseline = await request_count(database)

    async def mismatch(encoded, **kwargs):
        return {'error': 'maseQ: FLOW_TARGET_TAB_MISMATCH'}

    monkeypatch.setattr(flow, 'upload_image', mismatch)
    result = await production_retarget._upload_media(flow, media, NEW)
    assert result[0] == production_retarget.MEDIA_PENDING
    assert result[2:] == (None, None)
    assert await request_count(database) == baseline


async def test_reapply_same_target_never_re_sends_an_unknown_upload(
        phased, database, monkeypatch, tmp_path):
    """Re-selecting the tab after a lost connection re-arms only provable rows.

    An upload with an unclear outcome may already have landed on the project, so
    saving the same target again must hold it; only the explicit per-row retry
    re-sends it.
    """
    client, flow, runner, batch, job, image = await clip_phase_batch(phased, database, monkeypatch, tmp_path)
    holder = live(monkeypatch, flow)
    view = await preview(client, batch['id'])
    state = await apply(client, batch['id'], view['revision'], 'reapply-unknown')
    assert state['status'] == 'SWITCHING'
    assets = [row[0] for row in await (await database.execute(
        'SELECT asset_id FROM production_target_media ORDER BY asset_id')).fetchall()]
    unclear, armed = assets
    await database.execute("UPDATE production_target_media SET status='UNKNOWN',error='không xác nhận được response' "
                           "WHERE asset_id=?", (unclear,))
    await database.commit()

    # The connection dies: the still-queued row settles, the unclear one is held.
    holder['connected'] = False
    await prepare(runner, ticks=2)
    state = (await client.get(endpoint(batch['id']))).json()
    held = {entry['asset_id']: entry['status'] for entry in state['media']}
    assert held == {unclear: 'UNKNOWN', armed: 'FAILED'}
    assert state['status'] == 'PREPARED' and state['error']

    holder['connected'] = True
    fresh = dict(NEW, connection_id='ffffffff-ffff-4eee-8fff-0000000000cc', tab_id=NEW['tab_id'] + 5)
    holder['binding'] = fresh
    view = await preview(client, batch['id'], fresh)
    state = await apply(client, batch['id'], view['revision'], 'reapply-same-project', fresh)
    held = {entry['asset_id']: entry['status'] for entry in state['media']}
    assert held == {unclear: 'UNKNOWN', armed: 'PENDING'}
    uploads_before = len(flow.uploads)
    await prepare(runner, ticks=3)
    state = (await client.get(endpoint(batch['id']))).json()
    assert len(flow.uploads) == uploads_before + 1  # only the provably-unsent row
    assert {entry['asset_id']: entry['status'] for entry in state['media']} == {unclear: 'UNKNOWN', armed: 'COMPLETED'}
    assert state['status'] == 'PREPARED' and state['error']

    retried = await client.post(f"{endpoint(batch['id'])}/media/{unclear}/retry")
    assert retried.status_code == 202
    await prepare(runner, ticks=2)
    state = (await client.get(endpoint(batch['id']))).json()
    assert all(entry['status'] == 'COMPLETED' for entry in state['media'])
    assert state['status'] == 'PREPARED' and state['error'] is None
    assert len(flow.uploads) == uploads_before + 2


async def test_restart_mid_upload_is_reclaimed_as_unknown_and_operator_retry_completes(
        phased, database, monkeypatch, tmp_path):
    """A restart between the UPLOADING flag and the result must not park forever.

    prepare_tick only picks PENDING rows, so an orphaned UPLOADING row would keep
    the batch in SWITCHING with no operator affordance. Reclaim reports it as
    UNKNOWN: nothing is re-sent until the operator retries that one row.
    """
    client, flow, runner, batch, job, image = await clip_phase_batch(phased, database, monkeypatch, tmp_path)
    live(monkeypatch, flow)
    baseline = await request_count(database)
    view = await preview(client, batch['id'])
    state = await apply(client, batch['id'], view['revision'], 'crash-media')
    assert state['status'] == 'SWITCHING'

    # The crash lands after the UPLOADING flag and before the response.
    rows = await database.execute('SELECT asset_id FROM production_target_media')
    asset = (await rows.fetchone())[0]
    await database.execute("UPDATE production_target_media SET status='UPLOADING' WHERE asset_id=?", (asset,))
    await database.commit()

    from agent.db import production_retarget
    assert await production_retarget.reclaim_orphans() == 1
    state = (await client.get(endpoint(batch['id']))).json()
    orphaned = next(entry for entry in state['media'] if entry['asset_id'] == asset)
    assert orphaned['status'] == 'UNKNOWN' and 'khởi động lại' in orphaned['error']
    assert state['status'] == 'SWITCHING'  # the other row is still queued
    assert await request_count(database) == baseline  # reclaim sends nothing

    # Preparation finishes; the settled batch shows the interrupted row as a
    # failure the operator resolves, and continue refuses the blocked job.
    await prepare(runner, ticks=3)
    state = (await client.get(endpoint(batch['id']))).json()
    assert state['status'] == 'PREPARED' and state['error']
    assert [entry['status'] for entry in state['jobs']] == ['BLOCKED']
    assert sorted(entry['status'] for entry in state['media']) == ['COMPLETED', 'UNKNOWN']
    resumed = (await client.post(endpoint(batch['id']) + '/continue',
                                 json={'revision': state['revision']})).json()
    assert resumed['queued'] == 0 and await request_count(database) == baseline

    retried = await client.post(f"{endpoint(batch['id'])}/media/{asset}/retry")
    assert retried.status_code == 202 and retried.json()['status'] == 'SWITCHING'
    await prepare(runner, ticks=4)
    state = (await client.get(endpoint(batch['id']))).json()
    assert state['status'] == 'PREPARED' and state['error'] is None
    assert all(entry['status'] == 'COMPLETED' for entry in state['media'])
    assert await request_count(database) == baseline


async def test_unknown_media_upload_blocks_only_its_job_and_retry_recovers(
        phased, database, monkeypatch, tmp_path):
    client, flow, runner, batch, job, image = await clip_phase_batch(phased, database, monkeypatch, tmp_path)
    old_video = job['flowkit_video_id']
    holder = live(monkeypatch, flow)
    view = await preview(client, batch['id'])
    state = await apply(client, batch['id'], view['revision'], 'hold-media')
    assert state['status'] == 'SWITCHING'
    # Simulated restart between save and preparation: everything is durable.
    await schema.close_db()
    assert (await client.get(endpoint(batch['id']))).json()['status'] == 'SWITCHING'

    async def dropped(encoded, **kw):
        raise RuntimeError('extension disconnected mid-upload')

    monkeypatch.setattr(flow, 'upload_image', dropped)
    await runner.tick()
    state = (await client.get(endpoint(batch['id']))).json()
    assert state['status'] == 'PREPARED' and state['can_continue']
    assert state['error'] and 'Chưa chuyển được media' in state['error']
    assert [entry['status'] for entry in state['jobs']] == ['BLOCKED']
    statuses = sorted(entry['status'] for entry in state['media'])
    assert statuses == ['PENDING', 'UNKNOWN']  # never re-sent automatically
    # Continue refuses the blocked job: nothing is queued on the new target.
    resumed = (await client.post(endpoint(batch['id']) + '/continue',
                                 json={'revision': state['revision']})).json()
    assert resumed['queued'] == 0
    switched = await production.get_job(job['id'])
    assert await crud.list_requests(video_id=switched['flowkit_video_id']) == []

    unknown_asset = next(entry['asset_id'] for entry in state['media'] if entry['status'] == 'UNKNOWN')
    retried = await client.post(f"{endpoint(batch['id'])}/media/{unknown_asset}/retry")
    assert retried.status_code == 202 and retried.json()['status'] == 'SWITCHING'
    live(monkeypatch, flow)  # the Extension is back; the operator retries the upload
    await prepare(runner, ticks=4)
    state = (await client.get(endpoint(batch['id']))).json()
    assert state['status'] == 'PREPARED' and state['error'] is None
    assert state['media'] and all(entry['status'] == 'COMPLETED' for entry in state['media'])
    resumed = (await client.post(endpoint(batch['id']) + '/continue',
                                 json={'revision': state['revision']})).json()
    assert resumed['queued'] == 1
    assert (await client.post(f"{endpoint(batch['id'])}/media/{unknown_asset}/retry")).status_code == 409
    await _settle(runner, batch['jobs'])
    final = await production.get_job(job['id'])
    assert final['clips'][1]['status'] == 'COMPLETED'
    # Only the missing clip was re-sent; the old video keeps exactly its two
    # historical clip sends (plus the original image request).
    old_videos = [row for row in await crud.list_requests(video_id=old_video) if row['type'] == 'GENERATE_VIDEO']
    assert len(old_videos) == 2
    new_videos = [row for row in await crud.list_requests(video_id=final['flowkit_video_id']) if row['type'] == 'GENERATE_VIDEO']
    assert len(new_videos) == 1
