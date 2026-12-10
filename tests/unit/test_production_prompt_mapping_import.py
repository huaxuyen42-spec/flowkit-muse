"""Task 2: server-issued manifests and atomic JSON binding on disposable SQLite/media."""
import asyncio
import copy
import hashlib
import io
import json
import zipfile
from urllib.parse import unquote
from uuid import uuid4

import pytest

from agent.db import production, production_phased, production_phased_pause, schema
from agent.db import production_workflow as workflow
from tests.unit.test_production_phased import (  # noqa: F401
    client, database, phased, materialized, generate_all_images,
)
from tests.unit.test_production_input import _settle
from tests.unit.test_production_phased_zip import _promote_images
from tests.unit.test_production_cleanup_preview import snapshot
from tests.unit.test_production_cleanup_unified import plan, execute, isolation  # noqa: F401


def endpoint(batch):
    return f"/api/production/input-batches/{batch['id']}/phased/prompt-json"


async def package(phased, database, count=3):
    client, flow, runner = phased
    batch = await materialized(client, count, video_prompt_mode='JSON', clip_prompts=[])
    await generate_all_images(runner, batch)
    await _promote_images(client, database, batch)
    response = await client.post(endpoint(batch) + '/export', json={'job_ids': [j['id'] for j in batch['jobs']]})
    assert response.status_code == 200, response.text
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    manifest = json.loads(archive.read('manifest.json'))
    document = dict(schema_version='1.0', batch_manifest_id=manifest['batch_manifest_id'], products=[
        dict(item_key=p['item_key'], clips=[dict(position=n, prompt=f"{p['item_key']} unique scene {n}")
            for n in range(1, 4)]) for p in manifest['products']])
    return batch, manifest, document, archive


async def preview(client, batch, document):
    response = await client.post(endpoint(batch) + '/preview', json=document)
    assert response.status_code == 200, response.text
    return response.json()


async def apply(client, batch, document, view=None, key=None):
    view = view or await preview(client, batch, document)
    return await client.post(endpoint(batch) + '/apply', json=dict(document=document,
        preview_fingerprint=view['preview_fingerprint'], confirmed=True),
        headers={'Idempotency-Key': key or str(uuid4())})


async def test_three_images_manifest_exact_mapping_and_partial_atomic_import(phased, database):
    client, flow, _ = phased
    batch, manifest, document, archive = await package(phased, database)
    assert manifest['schema_version'] == '1.0' and manifest['batch_id'] == batch['id']
    assert manifest['recommended_clip_count'] == 3
    assert set(archive.namelist()) == {'manifest.json'} | {p['image_filename'] for p in manifest['products']}
    for product in manifest['products']:
        job = await production.get_job(product['job_id'])
        assert product['selected_asset_id'] == job['generated_image_asset_id']
        assert hashlib.sha256(archive.read(product['image_filename'])).hexdigest() == product['image_sha256']
        assert set(product) == {'item_key', 'job_id', 'selected_asset_id', 'image_filename',
                                'product_name', 'image_sha256', 'image_version'}
    before = await snapshot(database)
    calls = (len(flow.images), len(flow.videos), len(flow.uploads))
    partial = copy.deepcopy(document)
    partial['products'] = partial['products'][:2][::-1]
    view = await preview(client, batch, partial)
    assert view['valid'] and len(view['missing']) == 1
    assert await snapshot(database) == before
    response = await apply(client, batch, partial, view)
    assert response.status_code == 200, response.text
    for index, product in enumerate(manifest['products']):
        job = await production.get_job(product['job_id'])
        old = next(j for j in before['production_job'] if j['id'] == job['id'])
        assert job['generated_image_asset_id'] == old['generated_image_asset_id']
        assert job['approved_image_asset_id'] == old['approved_image_asset_id']
        assert job['video_prompt_status'] == ('READY' if index < 2 else 'WAITING_JSON')
        assert [c['prompt'] for c in job['clips']] == ([f"{product['item_key']} unique scene {n}" for n in range(1, 4)] if index < 2 else [])
        for clip in job['clips']:
            scene = await production._one(database, 'SELECT * FROM scene WHERE id=?', (clip['flowkit_scene_id'],))
            assert scene['video_prompt'] == clip['prompt']
            assert clip['prompt_manifest_id'] == manifest['batch_manifest_id']
            assert clip['prompt_asset_id'] == product['selected_asset_id']
    after = await snapshot(database)
    for table in ('production_job', 'production_asset', 'production_attempt', 'request'):
        assert after[table] == before[table]
    remaining = dict(document, products=document['products'][2:])
    assert (await apply(client, batch, remaining)).status_code == 200
    assert calls == (len(flow.images), len(flow.videos), len(flow.uploads))
    await schema.close_db(); await schema.init_db()
    for product in manifest['products']:
        job = await production.get_job(product['job_id'])
        assert len(job['clips']) == 3 and job['video_prompt_status'] == 'READY'


@pytest.mark.parametrize('invalid', ['duplicate', 'unknown', 'batch', 'extra', 'empty', 'long', 'gap', 'bool', 'too_many', 'schema'])
async def test_json_validation_rejects_whole_document(phased, database, invalid):
    client, _, _ = phased
    batch, _, document, _ = await package(phased, database, 1)
    if invalid == 'duplicate': document['products'] *= 2
    if invalid == 'unknown': document['products'][0]['item_key'] = 'P999'
    if invalid == 'batch': document['batch_manifest_id'] = str(uuid4())
    if invalid == 'extra': document['products'][0]['job_id'] = str(uuid4())
    if invalid == 'empty': document['products'][0]['clips'][0]['prompt'] = ' '
    if invalid == 'long': document['products'][0]['clips'][0]['prompt'] = 'x' * 8001
    if invalid == 'gap': document['products'][0]['clips'][1]['position'] = 3
    if invalid == 'bool': document['products'][0]['clips'][0]['position'] = True
    if invalid == 'too_many': document['products'][0]['clips'] *= 2
    if invalid == 'schema': document['schema_version'] = '2.0'
    before = await snapshot(database)
    response = await client.post(endpoint(batch) + '/preview', json=document)
    if invalid in ('duplicate', 'unknown'):
        assert response.status_code == 200 and not response.json()['valid']
        assert (await apply(client, batch, document, response.json())).status_code == 409
    else:
        assert response.status_code in (409, 422), response.text
    assert await snapshot(database) == before


@pytest.mark.parametrize('change', ['CLIPS', 'FINAL', 'asset', 'video_request', 'clip', 'cleanup'])
async def test_stale_or_ineligible_job_prevents_partial_apply(phased, database, change):
    client, _, runner = phased
    batch, manifest, document, _ = await package(phased, database, 2)
    view = await preview(client, batch, document)
    job_id = manifest['products'][1]['job_id']
    job = await production.get_job(job_id)
    if change in ('CLIPS', 'FINAL'):
        await database.execute('UPDATE production_job SET execution_target=? WHERE id=?', (change, job_id))
    elif change == 'asset':
        for _ in range(4):
            job = await production.get_job(job_id)
            versions = await production_phased._image_versions(database, job)
            response = await client.post(f"/api/production/input-batches/{batch['id']}/phased/jobs/{job_id}/image/regenerate",
                                         json={'expected_asset_id': versions[-1]['asset_id']})
            assert response.status_code == 202, response.text
            await _settle(runner, batch['jobs'])
        await _promote_images(client, database, batch)
    elif change == 'video_request':
        await database.execute("INSERT INTO request(id,type,scene_id,status) VALUES(?,'GENERATE_VIDEO',?,'PENDING')", (str(uuid4()), job['image_scene_id']))
    elif change == 'clip':
        await database.execute("INSERT INTO production_clip(id,job_id,position,prompt,status) VALUES(?,?,1,'keep','COMPLETED')", (str(uuid4()), job_id))
    else:
        _, response = await plan(client, {'job_ids': [job_id]})
        assert response.status_code == 200
        await database.execute("UPDATE production_cleanup_run SET lifecycle='EXECUTING' WHERE id=?", (response.json()['id'],))
    await database.commit()
    before = await snapshot(database)
    updated = await preview(client, batch, document)
    assert not updated['valid'] and updated['products'][1]['error']
    response = await apply(client, batch, document, view)
    assert response.status_code == 409, response.text
    assert await snapshot(database) == before
    assert not (await production.get_job(manifest['products'][0]['job_id']))['clips']


async def test_idempotency_reconcile_conflict_and_confirmation(phased, database):
    client, _, _ = phased
    batch, _, document, _ = await package(phased, database, 1)
    view = await preview(client, batch, document)
    key = str(uuid4())
    receipt_url = endpoint(batch) + '/receipts/' + key
    assert not (await client.get(receipt_url)).json()['applied']
    body = dict(document=document, preview_fingerprint=view['preview_fingerprint'])
    assert (await client.post(endpoint(batch) + '/apply', json=body, headers={'Idempotency-Key': key})).status_code == 422
    body['confirmed'] = False
    assert (await client.post(endpoint(batch) + '/apply', json=body, headers={'Idempotency-Key': key})).status_code == 422
    responses = await asyncio.gather(apply(client, batch, document, view, key), apply(client, batch, document, view, key))
    assert all(r.status_code == 200 for r in responses)
    assert responses[0].json() == responses[1].json()
    assert (await client.get(receipt_url)).json()['receipt'] == responses[0].json()
    assert len(await production._rows(database, 'SELECT * FROM production_clip')) == 3
    document['products'][0]['clips'][0]['prompt'] = 'changed'
    assert (await apply(client, batch, document, view, key)).status_code == 409
    assert (await apply(client, batch, document, view)).status_code == 409


async def test_continue_only_ready_selected_jobs_and_prompt_provenance(phased, database):
    client, flow, _ = phased
    batch, manifest, document, _ = await package(phased, database, 3)
    document['products'] = document['products'][:2]
    assert (await apply(client, batch, document)).status_code == 200
    first, second, missing = [p['job_id'] for p in manifest['products']]
    response = await client.post(f"/api/production/input-batches/{batch['id']}/phased/continue-clips", json={'job_ids': [first, missing]})
    assert response.status_code == 202, response.text
    assert response.json()['transitioned_job_ids'] == [first]
    assert response.json()['skipped_job_ids'] == [missing]
    assert (await production.get_job(second))['execution_target'] == 'IMAGE'
    job = await production.get_job(first)
    await production_phased_pause.save_state(batch['id'], video_paused=True)
    await workflow.reconcile(first, connected=True, batch=True, effective_prompts={c['id']: c['prompt'] for c in job['clips']})
    job = await production.get_job(first)
    for clip in job['clips']:
        attempt = next(a for a in job['attempts'] if a['clip_id'] == clip['id'])
        req = await production._one(database, 'SELECT * FROM request WHERE id=?', (attempt['request_id'],))
        assert req['edit_prompt'] == clip['prompt']
        assert req['scene_id'] == clip['flowkit_scene_id']
        assert not await workflow.claim_generation(req['id'])
    assert not flow.videos


async def test_json_with_clips_cleanup_removes_image_and_clip_scene_graph(phased, database):
    client, _, _ = phased
    batch, manifest, document, _ = await package(phased, database, 1)
    assert (await apply(client, batch, document)).status_code == 200
    job = await production.get_job(manifest['products'][0]['job_id'])
    assert len(await production._rows(database, 'SELECT id FROM scene WHERE video_id=?', (job['flowkit_video_id'],))) == 4
    _, response = await plan(client, {'job_ids': [job['id']]})
    assert response.status_code == 200, response.text
    assert (await execute(client, response.json())).status_code == 200
    for table in ('production_job', 'production_clip', 'production_asset', 'production_attempt', 'production_prompt_manifest', 'production_prompt_receipt', 'scene', 'video'):
        assert not await production._rows(database, f'SELECT * FROM {table}')
    assert not await (await database.execute('PRAGMA foreign_key_check')).fetchall()


@pytest.mark.parametrize('count', [1, 5])
async def test_clip_count_limits_and_export_skip_report(phased, database, count):
    client, _, _ = phased
    batch, manifest, document, _ = await package(phased, database, 2)
    job_id = manifest['products'][1]['job_id']
    await database.execute('UPDATE production_asset SET local_path=NULL WHERE id=?', (manifest['products'][1]['selected_asset_id'],))
    await database.commit()
    response = await client.post(endpoint(batch) + '/export', json={'job_ids': [p['job_id'] for p in manifest['products']]})
    assert response.status_code == 200 and response.headers['X-Skipped-Jobs'] == job_id
    assert response.headers['X-Included-Count'] == '1'
    fallback, encoded = response.headers['Content-Disposition'].split("; filename*=UTF-8''")
    assert fallback.startswith('attachment; filename="Goi anh AI - ') and ' - 1 anh - ' in fallback
    assert unquote(encoded).startswith(f"Gói ảnh AI - {batch['name']} - 1 ảnh - ")
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    assert len(json.loads(archive.read('manifest.json'))['products']) == 1
    assert archive.namelist() == ['P001.png', 'manifest.json']
    document['products'] = document['products'][:1]
    document['products'][0]['clips'] = [dict(position=n, prompt=f'Scene {n}') for n in range(1, count + 1)]
    assert (await apply(client, batch, document)).status_code == 200


async def test_export_uses_older_in_use_image_not_newest_version(phased, database):
    client, _, runner = phased
    batch, manifest, _, _ = await package(phased, database, 3)
    product = manifest['products'][1]
    response = await client.post(f"/api/production/input-batches/{batch['id']}/phased/jobs/{product['job_id']}/image/regenerate",
                                 json={'expected_asset_id': product['selected_asset_id']})
    assert response.status_code == 202, response.text
    await _settle(runner, batch['jobs'])
    await _promote_images(client, database, batch)
    await production_phased.select_image(batch['id'], product['job_id'], product['selected_asset_id'])
    response = await client.post(endpoint(batch) + '/export', json={'job_ids': [p['job_id'] for p in manifest['products']]})
    assert response.status_code == 200, response.text
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    current = json.loads(archive.read('manifest.json'))
    assert len(archive.namelist()) == 4
    for expected, actual in zip(manifest['products'], current['products']):
        assert actual['selected_asset_id'] == expected['selected_asset_id']
        job = await production.get_job(actual['job_id'])
        from pathlib import Path
        asset = next(a for a in job['assets'] if a['id'] == actual['selected_asset_id'])
        assert archive.read(actual['image_filename']) == Path(asset['local_path']).read_bytes()


async def test_apply_database_failure_rolls_back_all_clips_and_receipt(phased, database, monkeypatch):
    client, _, _ = phased
    batch, _, document, _ = await package(phased, database, 2)
    view = await preview(client, batch, document)
    before = await snapshot(database)
    original = database.execute
    inserted = 0
    def fail_second_job(sql, parameters=None):
        nonlocal inserted
        if 'INSERT INTO production_clip' in sql:
            inserted += 1
            if inserted == 4:
                raise RuntimeError('injected clip insert failure')
        return original(sql, parameters or ())
    monkeypatch.setattr(database, 'execute', fail_second_job)
    with pytest.raises(RuntimeError, match='injected clip insert failure'):
        await apply(client, batch, document, view)
    assert await snapshot(database) == before
    assert not database.in_transaction


async def test_wrong_batch_and_changed_file_rejected(phased, database):
    from pathlib import Path
    client, _, _ = phased
    batch, manifest, document, _ = await package(phased, database, 1)
    other = await materialized(client, 1, video_prompt_mode='JSON', clip_prompts=[])
    assert (await client.post(endpoint(other) + '/preview', json=document)).status_code == 409
    view = await preview(client, batch, document)
    job = await production.get_job(manifest['products'][0]['job_id'])
    path = Path(job['generated_image']['local_path'])
    data = path.read_bytes()
    path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    response = await preview(client, batch, document)
    assert not response['valid']
    assert (await apply(client, batch, document, view)).status_code == 409
    assert not (await production.get_job(job['id']))['clips']


@pytest.mark.parametrize('mode', ['COMMON', 'AUTO', 'HYBRID'])
async def test_other_modes_reject_prompt_import_without_changes(phased, database, mode):
    client, _, _ = phased
    batch, _, document, _ = await package(phased, database, 1)
    if mode == 'COMMON':
        await database.execute("UPDATE production_input_batch SET video_prompt_mode='COMMON' WHERE id=?", (batch['id'],))
    else:
        await database.execute('UPDATE production_input_batch SET review_mode=? WHERE id=?', (mode, batch['id']))
    await database.commit()
    before = await snapshot(database)
    assert (await client.post(endpoint(batch) + '/preview', json=document)).status_code == 409
    assert (await client.post(endpoint(batch) + '/export', json={'job_ids': [j['id'] for j in batch['jobs']]})).status_code == 409
    assert await snapshot(database) == before


async def test_fake_worker_dispatches_each_products_own_prompt_and_image(phased, database, monkeypatch):
    from agent.sdk.services import operations
    client, flow, runner = phased
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)
    batch, manifest, document, _ = await package(phased, database, 3)
    assert (await apply(client, batch, document)).status_code == 200
    images_before = list(flow.images)
    expected = {}
    for product in manifest['products']:
        job = await production.get_job(product['job_id'])
        for clip in job['clips']:
            expected[clip['flowkit_scene_id']] = (clip['prompt'], job['generated_image']['flow_media_id'])
    response = await client.post(f"/api/production/input-batches/{batch['id']}/phased/continue-clips",
                                 json={'job_ids': [p['job_id'] for p in manifest['products']]})
    assert response.status_code == 202 and not flow.videos
    await _settle(runner, batch['jobs'])
    assert len(flow.videos) == 9 and flow.images == images_before
    assert {call['scene_id'] for call in flow.videos} == set(expected)
    for call in flow.videos:
        prompt, media = expected[call['scene_id']]
        scene = await production._one(database, 'SELECT * FROM scene WHERE id=?', (call['scene_id'],))
        assert call['prompt'] == await operations._build_video_prompt(prompt, scene, call['project_id'])
        assert call['start_image_media_id'] == media
    for product in manifest['products']:
        job = await production.get_job(product['job_id'])
        assert job['boundary_state'] == 'CLIPS_READY' and not job['final_video']
        for attempt in [a for a in job['attempts'] if a['stage'] == 'GENERATING_CLIPS']:
            clip = next(c for c in job['clips'] if c['id'] == attempt['clip_id'])
            request = await production._one(database, 'SELECT * FROM request WHERE id=?', (attempt['request_id'],))
            assert request['edit_prompt'] == clip['prompt']
    before = await snapshot(database)
    assert (await apply(client, batch, document)).status_code == 409
    assert await snapshot(database) == before


@pytest.mark.parametrize('change', ['target', 'retarget_lock', 'shared_video'])
async def test_apply_rechecks_target_lock_and_mapping_ownership(phased, database, change):
    client, _, _ = phased
    batch, _, document, _ = await package(phased, database, 2)
    view = await preview(client, batch, document)
    if change == 'target':
        await database.execute('UPDATE production_job SET flow_target=? WHERE id=?',
            (json.dumps(dict(project_id=str(uuid4()), account_path='/u/3', tab_id=101,
                            connection_id=str(uuid4()))), batch['jobs'][1]['id']))
    elif change == 'retarget_lock':
        await database.execute("INSERT INTO production_retarget(batch_id,status) VALUES(?,'SWITCHING')", (batch['id'],))
    else:
        other = await materialized(client, 1, video_prompt_mode='JSON', clip_prompts=[])
        job = await production.get_job(batch['jobs'][1]['id'])
        await database.execute('UPDATE production_job SET flowkit_video_id=? WHERE id=?',
                               (job['flowkit_video_id'], other['jobs'][0]['id']))
    await database.commit()
    before = await snapshot(database)
    assert (await apply(client, batch, document, view)).status_code == 409
    assert await snapshot(database) == before


async def test_changed_image_after_apply_blocks_continue_until_original_selected(phased, database):
    client, _, runner = phased
    batch, manifest, document, _ = await package(phased, database, 1)
    assert (await apply(client, batch, document)).status_code == 200
    product = manifest['products'][0]
    base = f"/api/production/input-batches/{batch['id']}/phased"
    response = await client.post(f"{base}/jobs/{product['job_id']}/image/regenerate",
                                 json={'expected_asset_id': product['selected_asset_id']})
    assert response.status_code == 202, response.text
    await _settle(runner, batch['jobs'])
    review = (await client.get(base + '/review')).json()
    assert not review['items'][0]['ready_for_video']
    assert 'khác ảnh' in review['items'][0]['video_block_reason']
    assert (await client.post(base + '/continue-clips', json={'job_ids': [product['job_id']]})).status_code == 409
    assert (await production.get_job(product['job_id']))['execution_target'] == 'IMAGE'
    await production_phased.select_image(batch['id'], product['job_id'], product['selected_asset_id'])
    assert (await client.post(base + '/continue-clips', json={'job_ids': [product['job_id']]})).status_code == 202


async def test_concurrent_different_keys_apply_only_once(phased, database):
    client, _, _ = phased
    batch, _, document, _ = await package(phased, database, 1)
    view = await preview(client, batch, document)
    responses = await asyncio.gather(apply(client, batch, document, view), apply(client, batch, document, view))
    assert sorted(r.status_code for r in responses) == [200, 409]
    assert len(await production._rows(database, 'SELECT * FROM production_clip')) == 3
    assert len(await production._rows(database, 'SELECT * FROM production_prompt_receipt')) == 1
