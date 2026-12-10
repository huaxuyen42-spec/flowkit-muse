"""Task 1 image-first JSON mode. Real temporary SQLite/ASGI; fake Flow only."""
from uuid import uuid4

import pytest

from agent.db import production, production_auto_retry, production_input, production_input_edit
from agent.db import production_phased, production_phased_final, production_workflow as workflow, schema
from tests.unit.test_production_input import client, database, plan, _settle  # noqa: F401
from tests.unit.test_production_phased import (  # noqa: F401
    phased, materialized, generate_all_images, review, all_requests,
)


async def test_mode_validation_and_persisted_draft(client):
    for mode in ('AUTO', 'PHASED', 'HYBRID'):
        for prompts in ([], [' ']):
            response = await client.post('/api/production/input-batches', json=plan(
                review_mode=mode, clip_prompts=prompts), headers={'Idempotency-Key': str(uuid4())})
            assert response.status_code == 422
    for changes in ({'image_prompt': ' '}, {'review_mode': 'AUTO'}, {'review_mode': 'HYBRID'}):
        payload = plan(review_mode='PHASED', video_prompt_mode='JSON', clip_prompts=[])
        payload.update(changes)
        response = await client.post('/api/production/input-batches', json=payload,
                                     headers={'Idempotency-Key': str(uuid4())})
        assert response.status_code == 422
    payload = plan(review_mode='PHASED', video_prompt_mode='JSON', kol_enabled=False)
    payload.pop('clip_prompts')
    key = str(uuid4())
    response = await client.post('/api/production/input-batches', json=payload, headers={'Idempotency-Key': key})
    assert response.status_code == 201, response.text
    batch = response.json()
    assert batch['video_prompt_mode'] == 'JSON' and batch['clip_prompts'] == []
    assert (await client.post('/api/production/input-batches', json=payload,
                             headers={'Idempotency-Key': key})).json()['id'] == batch['id']
    payload['video_prompt_mode'] = 'COMMON'
    payload['clip_prompts'] = ['Pan left']
    assert (await client.post('/api/production/input-batches', json=payload,
                             headers={'Idempotency-Key': key})).status_code == 409
    await schema.close_db()
    restored = (await client.get(f"/api/production/input-batches/{batch['id']}")).json()
    assert restored['video_prompt_mode'] == 'JSON' and restored['clip_prompts'] == []
    endpoint = f"/api/production/input-batches/{batch['id']}"
    rejected = await client.patch(endpoint, json={'expected_updated_at': restored['updated_at'],
                                                 'video_prompt_mode': 'COMMON'})
    assert rejected.status_code == 422
    changed = await client.patch(endpoint, json={'expected_updated_at': restored['updated_at'],
        'video_prompt_mode': 'COMMON', 'clip_prompts': ['Pan left']})
    assert changed.status_code == 200
    assert (await client.patch(endpoint, json={'expected_updated_at': restored['updated_at'],
        'video_prompt_mode': 'JSON', 'clip_prompts': []})).status_code == 409


async def test_json_materialization_idempotency_and_locked_mode(phased, database):
    client, _, _ = phased
    # Even supplied COMMON text cannot become fallback clips in JSON mode.
    batch = await materialized(client, 2, video_prompt_mode='JSON', clip_prompts=['Do not use fallback'])
    assert batch['summary']['generated_clips_expected'] == 0
    assert all(j['clips'] == [] and j['video_prompt_status'] == 'WAITING_JSON'
               and j['video_prompt_mode'] == 'JSON' for j in batch['jobs'])
    assert (await production_input.materialization_status(batch['id']))['state'] == 'MATERIALIZED'
    replay = await production_input.materialize(batch['id'], f"phased-{batch['id']}")
    assert [j['id'] for j in replay['jobs']] == [j['id'] for j in batch['jobs']]
    assert (await (await database.execute('SELECT count(*) FROM production_clip')).fetchone())[0] == 0
    snapshot = await production_input_edit.inspect(batch['id'])
    assert snapshot['editable']
    body = plan(review_mode='PHASED', video_prompt_mode='COMMON', kol_enabled=False,
                expected_revision=snapshot['revision'])
    response = await client.patch(f"/api/production/input-batches/{batch['id']}/draft-edit", json=body)
    assert response.status_code == 409
    body.update(video_prompt_mode='JSON', clip_prompts=[], image_prompt='Real updated image prompt')
    response = await client.patch(f"/api/production/input-batches/{batch['id']}/draft-edit", json=body)
    assert response.status_code == 200, response.text
    assert all(j['clips'] == [] for j in response.json()['batch']['jobs'])
    assert (await client.patch(f"/api/production/input-batches/{batch['id']}", json={
        'expected_updated_at': batch['updated_at'], 'video_prompt_mode': 'COMMON'})).status_code == 409


async def test_json_image_ready_review_retry_selection_and_no_video(phased, database):
    client, flow, runner = phased
    batch = await materialized(client, 2, video_prompt_mode='JSON', clip_prompts=[])
    await generate_all_images(runner, batch)
    state = await review(client, batch)
    assert state['counts']['READY'] == 2 and not state['can_continue']
    assert all(i['video_block_reason'] == 'Chờ nhập JSON video' and i['can_regenerate']
               and not i['ready_for_video'] and i['clips_total'] == 0 for i in state['items'])
    first = state['items'][0]
    endpoint = f"/api/production/input-batches/{batch['id']}/phased"
    response = await client.post(f'{endpoint}/continue-clips')
    assert response.status_code == 409 and 'Chờ nhập JSON video' in response.text
    # Image-only scenes have NULL video_prompt, never empty or invented clip text.
    scenes = await production._rows(database, 'SELECT * FROM scene ORDER BY id')
    assert len(scenes) == 2 and all(s['video_prompt'] is None for s in scenes)
    regen = await client.post(f"{endpoint}/jobs/{first['job_id']}/image/regenerate", json={
        'expected_asset_id': first['current_asset_id'], 'image_prompt': 'Rotate product under soft light'})
    assert regen.status_code == 202, regen.text
    await _settle(runner, batch['jobs'])
    fresh = await production.get_job(first['job_id'])
    scene = await production._one(database, 'SELECT * FROM scene WHERE id=?', (fresh['image_scene_id'],))
    assert 'Rotate product' in scene['image_prompt'] and scene['video_prompt'] is None
    selected = await client.post(f"{endpoint}/jobs/{first['job_id']}/image/select",
                                json={'asset_id': first['current_asset_id']})
    assert selected.status_code == 200, selected.text
    from tests.unit.test_production_phased_zip import _promote_images
    await _promote_images(client, database, batch)
    download = await client.get(f"{endpoint}/images/zip?job_ids={first['job_id']}")
    assert download.status_code == 200 and download.headers['X-Included-Count'] == '1'
    for job in batch['jobs']:
        saved = await production.get_job(job['id'])
        assert saved['status'] == 'DRAFT' and saved['boundary_state'] == 'IMAGE_READY'
        assert saved['video_prompt_status'] == 'WAITING_JSON' and saved['clips'] == []
        assert not (await production_phased_final.eligibility(database, saved))[0]
        rerun = await client.post(f"/api/production/jobs/{job['id']}/run")
        assert rerun.status_code == 202 and rerun.json()['execution_target'] == 'IMAGE'
    for target in ('CLIPS', 'FINAL'):
        with pytest.raises(production_input.InputValidationError):
            await production_input.execute(batch['id'], target, str(uuid4()))
    await production_auto_retry.save_config(batch['id'], video_enabled=True, image_enabled=False)
    await production_auto_retry.scan(force=True)
    await _settle(runner, batch['jobs'])
    assert len(flow.images) == 3 and flow.videos == []
    assert not [r for r in await all_requests(batch['jobs']) if r['type'] == 'GENERATE_VIDEO']
    await schema.close_db()
    restored = await production_input.get(batch['id'])
    assert restored['stage_summary']['images_completed'] == 2
    assert restored['stage_summary']['finals_completed'] == 0
    assert all(j['clips'] == [] and j['video_prompt_mode'] == 'JSON' for j in restored['jobs'])


async def test_json_queue_worker_and_reconcile_fail_closed(phased, database):
    client, flow, runner = phased
    batch = await materialized(client, 1, video_prompt_mode='JSON', clip_prompts=[])
    await generate_all_images(runner, batch)
    job = await production.get_job(batch['jobs'][0]['id'])
    # Adversarial stale scheduler input must not bypass persisted worker guard.
    fake_clip = {'id': str(uuid4()), 'flowkit_scene_id': job['image_scene_id']}
    async with workflow.transaction() as db:
        with pytest.raises(production.ProductionValidationError, match='Chờ nhập JSON video'):
            await workflow._queue(db, job, fake_clip, 'GENERATING_CLIPS')
        from agent.db import crud
        rid = await crud.insert_request(db, 'GENERATE_VIDEO', orientation=job['orientation'],
            scene_id=job['image_scene_id'], project_id=job['flowkit_project_id'], video_id=job['flowkit_video_id'])
        # A malformed queued video attached to an image attempt still cannot be sent.
        await workflow._new_attempt(db, job['id'], 'GENERATING_IMAGE', request_id=rid,
                                    independent=True)
    assert await workflow.claim_generation(rid) is False
    from agent.db import crud
    legacy = await crud.create_request('GENERATE_VIDEO', orientation=job['orientation'],
        scene_id=job['image_scene_id'], project_id=job['flowkit_project_id'], video_id=job['flowkit_video_id'])
    assert await workflow.claim_generation(legacy['id']) is False
    await database.execute('UPDATE production_attempt SET superseded_by_attempt_id=? WHERE request_id=?',
                           (job['attempts'][-1]['id'], rid))
    await database.commit()
    for target in ('CLIPS', 'FINAL'):
        await database.execute("UPDATE production_job SET execution_target=?,status='PREPARING' WHERE id=?",
                               (target, job['id']))
        await database.commit()
        await workflow.reconcile(job['id'], connected=True, batch=True, effective_prompts={})
        held = await production.get_job(job['id'])
        assert held['execution_target'] == 'IMAGE' and held['status'] == 'DRAFT'
        assert held['boundary_state'] == 'IMAGE_READY' and held['error'] is None
        assert not (await production_phased_final.eligibility(database, held))[0]
    assert flow.videos == []


async def test_json_retarget_keeps_ready_image_and_retries_missing_image(phased, database, monkeypatch, tmp_path):
    from tests.unit.test_production_retarget import (
        NEW, apply, bind, endpoint, live, localize_image, prepare, preview, split_image,
    )
    client, flow, runner = phased
    batch = await materialized(client, 2, video_prompt_mode='JSON', clip_prompts=[])
    await bind(database, batch['jobs'])
    original = flow.generate_images
    split_image(monkeypatch, flow, successes=1)
    await generate_all_images(runner, batch)
    monkeypatch.setattr(flow, 'generate_images', original)
    old = [await production.get_job(j['id']) for j in batch['jobs']]
    ready = next(j for j in old if j['generated_image']['status'] == 'COMPLETED')
    await localize_image(database, tmp_path, ready['id'])
    live(monkeypatch, flow)
    view = await preview(client, batch['id'])
    assert not view['blocked'] and view['phase'] == 'IMAGE'
    await apply(client, batch['id'], view['revision'], 'json-image-retarget')
    await prepare(runner, ticks=4)
    state = (await client.get(endpoint(batch['id']))).json()
    assert state['status'] == 'PREPARED', state
    resumed = await client.post(endpoint(batch['id']) + '/continue', json={'revision': state['revision']})
    assert resumed.status_code == 202 and resumed.json()['queued'] == 1, resumed.text
    await _settle(runner, batch['jobs'])
    for previous in old:
        moved = await production.get_job(previous['id'])
        assert moved['image_scene_id'] != previous['image_scene_id']
        scene = await production._one(database, 'SELECT * FROM scene WHERE id=?', (moved['image_scene_id'],))
        assert scene['video_id'] == moved['flowkit_video_id'] and scene['video_prompt'] is None
        assert moved['flowkit_project_id'] == NEW['project_id'] and moved['clips'] == []
        assert moved['status'] == 'DRAFT' and moved['boundary_state'] == 'IMAGE_READY'
    assert len(flow.images) == 2 and flow.videos == []


async def test_json_retry_preserves_unresolved_image_state(phased, database):
    client, _, runner = phased
    batch = await materialized(client, 1, video_prompt_mode='JSON', clip_prompts=[])
    await generate_all_images(runner, batch)
    job = await production.get_job(batch['jobs'][0]['id'])
    current = (await review(client, batch))['items'][0]['current_asset_id']
    await production_phased.regenerate_image(batch['id'], job['id'], current)
    saved = await production.get_job(job['id'])
    retry = saved['attempts'][-1]
    await database.execute("UPDATE request SET status='FAILED',error_message=? WHERE id=?", (workflow.HOLD, retry['request_id']))
    await database.execute("UPDATE production_job SET status='PREPARING' WHERE id=?", (job['id'],))
    await database.commit()
    await workflow.reconcile(job['id'], connected=True, batch=True, effective_prompts={})
    saved = await production.get_job(job['id'])
    assert saved['status'] == 'WAITING_CONNECTION' and saved['error'] == workflow.UNKNOWN


async def test_additive_migration_defaults_and_common_fingerprint(client, database):
    from agent.models.production import ProductionInputBatchCreate
    from agent.db.production_input import _canonical
    payload = plan(kol_enabled=False)
    model = ProductionInputBatchCreate(**payload).model_dump(mode='json')
    # The prior fingerprint omitted default AUTO/FLOW and unrecorded fields.
    # Flow x Muse added muse_* model defaults; like vids_*, they never enter a
    # non-Muse fingerprint. The new default image_engine=FLOW is omitted too.
    for field in ('video_prompt_mode', 'review_mode', 'video_engine', 'image_engine', 'flow_target', 'video_model_key',
                  'vids_profile_id', 'vids_model', 'vids_aspect_ratio', 'vids_duration_sec',
                  'muse_aspect_ratio', 'muse_duration_sec'):
        model.pop(field)
    model['preset_kol_asset_id'] = None
    key = str(uuid4())
    response = await client.post('/api/production/input-batches', json=payload, headers={'Idempotency-Key': key})
    assert response.status_code == 201
    batch = response.json()
    stored = await production._one(database, 'SELECT * FROM production_input_batch WHERE id=?', (batch['id'],))
    assert stored['request_fingerprint'] == _canonical(model)
    assert batch['video_prompt_mode'] == 'COMMON'
    await production_input.migrate(database)
    await production.migrate(database)
    assert (await production_input.get(batch['id']))['video_prompt_mode'] == 'COMMON'


async def test_historical_schema_migration_preserves_common_rows(phased, database):
    client, _, _ = phased
    batch = await materialized(client, 1)
    tables = ('production_input_batch', 'production_job', 'production_clip', 'production_asset')
    before = {table: await production._rows(database, f'SELECT * FROM {table}') for table in tables}
    # Recreate the pre-task schema in this temporary test database, not runtime data.
    await database.execute('ALTER TABLE production_input_batch DROP COLUMN video_prompt_mode')
    await database.execute('ALTER TABLE production_job DROP COLUMN video_prompt_mode')
    await database.execute('ALTER TABLE production_job DROP COLUMN image_scene_id')
    await database.commit()
    await production_input.migrate(database)
    await production.migrate(database)
    await production_input.migrate(database)
    await production.migrate(database)
    assert {table: await production._rows(database, f'SELECT * FROM {table}') for table in tables} == before
    restored = await production_input.get(batch['id'])
    assert restored['video_prompt_mode'] == restored['jobs'][0]['video_prompt_mode'] == 'COMMON'
    assert len(restored['jobs'][0]['clips']) == 2
    assert (await (await database.execute('PRAGMA foreign_key_check')).fetchall()) == []


@pytest.mark.parametrize('accept_unknown', [False, True])
async def test_json_manual_image_retry_issue11(phased, database, accept_unknown):
    import asyncio
    client, flow, runner = phased
    batch = await materialized(client, 1, video_prompt_mode='JSON', clip_prompts=[])
    await generate_all_images(runner, batch)
    job = await production.get_job(batch['jobs'][0]['id'])
    old = next(a for a in job['attempts'] if a['stage'] == 'GENERATING_IMAGE')
    await database.execute("UPDATE request SET status='FAILED',media_id=NULL,output_url=NULL,error_message=? WHERE id=?",
                           (workflow.HOLD, old['request_id']))
    await database.execute("UPDATE production_attempt SET status='PROCESSING',canonical_at=NULL WHERE id=?", (old['id'],))
    await database.execute("UPDATE production_asset SET status='FAILED',flow_media_id=NULL WHERE id=?", (old['output_asset_id'],))
    await database.execute("UPDATE production_job SET generated_image_asset_id=NULL,approved_image_asset_id=NULL,status='FAILED' WHERE id=?", (job['id'],))
    await database.commit()
    item = (await review(client, batch))['items'][0]
    assert item['regenerate_requires_confirmation']
    with pytest.raises(production_phased.PhasedError):
        await production_phased.regenerate_image(batch['id'], job['id'], item['current_asset_id'], auto=True, accept_unknown=True)
    endpoint = f"/api/production/input-batches/{batch['id']}/phased/jobs/{job['id']}/image/regenerate"
    body = {'expected_asset_id': item['current_asset_id'], 'accept_unknown': accept_unknown}
    responses = await asyncio.gather(client.post(endpoint, json=body), client.post(endpoint, json=body))
    assert sorted(r.status_code for r in responses) == ([202, 409] if accept_unknown else [409, 409])
    saved = await production.get_job(job['id'])
    images = [a for a in saved['attempts'] if a['stage'] == 'GENERATING_IMAGE']
    assert len(images) == (2 if accept_unknown else 1) and saved['clips'] == []
    if accept_unknown:
        assert images[0]['superseded_by_attempt_id'] == images[-1]['id']
        assert await workflow.claim_generation(old['request_id']) is False
        assert await workflow.generation_success(old['request_id'], str(uuid4()), 'https://example.com/old.png') is False
        assert await workflow.generation_success(images[-1]['request_id'], str(uuid4()), 'https://example.com/new.png') is True
        await runner.tick()
        saved = await production.get_job(job['id'])
        assert saved['generated_image_asset_id'] == images[-1]['output_asset_id']
        assert saved['status'] == 'DRAFT' and saved['boundary_state'] == 'IMAGE_READY'
    assert len(flow.images) == 1 and flow.videos == []
