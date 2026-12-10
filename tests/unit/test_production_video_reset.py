"""Issue #7: real disposable DB/HTTP, fake Flow only."""
from uuid import uuid4
import asyncio
import hashlib
from pathlib import Path

import pytest

from agent.db import crud, production, production_workflow as workflow, schema
from tests.unit.test_production_phased import (
    client, database, phased, materialized, generate_all_images, review,
)
from tests.unit.test_production_phased_clips import advance
from tests.unit.test_production_orchestrator import no_delay
from agent.services import production_video_reset as reset, production_assets as assets
from agent.models.production import ProductionAssetCreate


async def test_reset_preserves_images_and_allows_explicit_new_round(phased):
    client, flow, runner = phased
    batch = await materialized(client, 2)
    await generate_all_images(runner, batch)
    first = (await review(client, batch))['items'][0]
    base = f"/api/production/input-batches/{batch['id']}/phased"
    regenerated = await client.post(f"{base}/jobs/{first['job_id']}/image/regenerate", json={'expected_asset_id': first['current_asset_id']})
    assert regenerated.status_code == 202
    from tests.unit.test_production_input import _settle
    await _settle(runner, batch['jobs'])
    assert (await client.post(f"{base}/jobs/{first['job_id']}/image/select", json={'asset_id': first['current_asset_id']})).status_code == 200
    images = await review(client, batch)
    before = [await production.get_job(j['id']) for j in batch['jobs']]
    await advance(client, batch)
    await runner.tick()
    old = [await production.get_job(j['id']) for j in batch['jobs']]
    key = str(uuid4())
    url = f"/api/production/input-batches/{batch['id']}/phased/videos/delete"
    response = await client.post(url, headers={'Idempotency-Key': key})
    assert response.status_code == 200, response.text
    run = response.json()
    assert run['receipt']['management_complete']
    assert run['receipt']['deleted_video_jobs'] == 2
    for initial, previous in zip(before, old):
        current = await production.get_job(initial['id'])
        for field in ('name', 'image_prompt', 'flow_target', 'flowkit_project_id', 'video_model_key'):
            assert current.get(field) == previous.get(field)
        assert [(c['position'],c['prompt'],c['effective_prompt'],c['flowkit_scene_id']) for c in current['clips']] == [(c['position'],c['prompt'],c['effective_prompt'],c['flowkit_scene_id']) for c in previous['clips']]
        assert current['execution_target'] == 'IMAGE'
        assert current['approved_image_asset_id'] == previous['approved_image_asset_id']
        assert [a for a in current['assets'] if a['kind'] == 'GENERATED_IMAGE'] == [a for a in initial['assets'] if a['kind'] == 'GENERATED_IMAGE']
        assert [a for a in current['attempts'] if a['stage'] == 'GENERATING_IMAGE'] == [a for a in initial['attempts'] if a['stage'] == 'GENERATING_IMAGE']
        assert not set(c['id'] for c in previous['clips']) & set(c['id'] for c in current['clips'])
        for attempt in previous['attempts']:
            if attempt['stage'] == 'GENERATING_CLIPS' and attempt['request_id']:
                assert await crud.get_request(attempt['request_id']) is None
                await workflow.generation_success(attempt['request_id'], str(uuid4()), 'https://example.com/late.mp4')
                await workflow.generation_failure(attempt['request_id'], {'error': 'late'})
    after = await review(client, batch)
    assert [i['selected_asset_id'] for i in after['items']] == [i['selected_asset_id'] for i in images['items']]
    assert len(after['items'][0]['versions']) == 2
    assert [i['position'] for i in after['items']] == [i['position'] for i in images['items']]
    assert after['eligible_count'] == 2
    assert (await client.post(url, headers={'Idempotency-Key': key})).json()['receipt'] == run['receipt']
    assert (await client.get(f'{url}/{key}')).json()['receipt'] == run['receipt']
    assert not flow.videos
    await advance(client, batch)
    assert not flow.videos  # Explicit queue only; no real generation.


@pytest.mark.parametrize('status', ['PENDING', 'PROCESSING', 'UNKNOWN', 'FAILED', 'COMPLETED'])
async def test_all_request_states_fenced_before_reset_and_restart(phased, database, status):
    client, flow, runner = phased
    batch = await materialized(client, 1)
    await generate_all_images(runner, batch)
    await advance(client, batch)
    await runner.tick()
    job = await production.get_job(batch['jobs'][0]['id'])
    request = next(a['request_id'] for a in job['attempts'] if a['stage'] == 'GENERATING_CLIPS')
    await crud.update_request(request, status='PROCESSING' if status == 'UNKNOWN' else status)
    if status == 'UNKNOWN':
        await database.execute("UPDATE production_attempt SET error=?,status='PENDING' WHERE request_id=?", (workflow.UNKNOWN,request))
        await database.commit()
    key = str(uuid4())
    run = await reset.prepare(batch['id'], key)
    assert run['lifecycle'] == 'READY'
    assert not await workflow.claim_generation(request)
    assert await workflow.recover_generation(await crud.get_request(request)) is True
    assert await workflow.generation_success(request, str(uuid4()), 'https://example.com/old.mp4') is False
    from agent.sdk.services.result_handler import apply_scene_result
    from agent.sdk.models.media import GenerationResult
    scene_id = job['clips'][0]['flowkit_scene_id']
    await apply_scene_result(scene_id, 'GENERATE_VIDEO', 'HORIZONTAL',
                             GenerationResult(success=True, media_id=str(uuid4()), url='https://example.com/old.mp4'), request_id=request)
    assert not (await crud.get_scene(scene_id))['horizontal_video_url']
    await schema.close_db()
    await schema.init_db()
    done = await reset.delete(batch['id'], key)
    assert done['receipt']['deleted_video_jobs'] == 1
    assert not [a for a in (await production.get_job(job['id']))['attempts'] if a['stage'] == 'GENERATING_CLIPS']
    assert not flow.videos


async def test_late_finalizer_cannot_publish_or_change_new_round(phased):
    from agent.services import production_finalize as finalize
    client, flow, runner = phased
    batch = await materialized(client, 1)
    await generate_all_images(runner, batch)
    await advance(client, batch)
    jid = batch['jobs'][0]['id']
    directory = assets.job_dir(jid) / 'final'
    directory.mkdir(parents=True, exist_ok=True)
    part = directory / 'final.part.mp4'; part.write_bytes(b'late final')
    async with workflow.transaction() as db:
        final_id = await production._insert_asset(db, jid, ProductionAssetCreate(kind='FINAL_VIDEO'))
        attempt = await workflow._new_attempt(db, jid, 'FINALIZING', output_asset_id=final_id)
    await reset.delete(batch['id'], str(uuid4()))
    await advance(client, batch)
    before = await production.get_job(jid)
    await finalize.complete(jid, final_id, attempt, part, {})
    assert await production.get_job(jid) == before
    assert not (directory / 'final.mp4').exists()


async def test_delete_rejects_missing_key_and_hybrid_and_scopes_receipt(phased):
    client, flow, runner = phased
    batch = await materialized(client, 1)
    other = await materialized(client, 1)
    url = f"/api/production/input-batches/{batch['id']}/phased/videos/delete"
    assert (await client.post(url)).status_code == 400
    run = await reset.delete(batch['id'], str(uuid4()))
    assert (await client.get(f"/api/production/input-batches/{other['id']}/phased/videos/delete/{run['id']}")).status_code == 404
    async with workflow.transaction() as db:
        await db.execute("UPDATE production_input_batch SET review_mode='HYBRID' WHERE id=?", (batch['id'],))
    assert (await client.post(url, headers={'Idempotency-Key': str(uuid4())})).status_code == 400


async def test_owned_files_shared_residual_other_batch_and_retained_final(phased, database):
    client, flow, runner = phased
    batch = await materialized(client, 1)
    other = await materialized(client, 1)
    await generate_all_images(runner, batch)
    await generate_all_images(runner, other)
    other_before = await production.get_job(other['jobs'][0]['id'])
    jid = batch['jobs'][0]['id']
    await advance(client, batch)
    root = assets.job_dir(jid)
    root.mkdir(parents=True, exist_ok=True)
    private = root / 'private.mp4'; private.write_bytes(b'private clip')
    shared = root / 'shared.mp4'; shared.write_bytes(b'shared clip')
    final = root / 'final' / 'final.mp4'
    final.parent.mkdir(exist_ok=True)
    assets.command(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=c=blue:s=32x32:d=0.2', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(final)])
    final_bytes = final.read_bytes()
    final_meta = assets.probe(final)
    other_final = assets.job_dir(other_before['id']) / 'final.mp4'
    other_final.write_bytes(final_bytes)
    image = root / 'image.png'; image.write_bytes(b'image fixture')
    image_hash = hashlib.sha256(image.read_bytes()).hexdigest()
    async with workflow.transaction() as db:
        for path in (private, shared):
            await production._insert_asset(db, jid, ProductionAssetCreate(kind='CLIP', clip_id=batch['jobs'][0]['clips'][0]['id'], local_path=str(path), status='COMPLETED'))
        await production._insert_asset(db, other_before['id'], ProductionAssetCreate(kind='CLIP', clip_id=other_before['clips'][0]['id'], local_path=str(shared), status='COMPLETED'))
        final_id = await production._insert_asset(db, jid, ProductionAssetCreate(kind='FINAL_VIDEO', local_path=str(final), status='COMPLETED', metadata={**final_meta, 'download_status': 'COMPLETED'}))
        other_final_id = await production._insert_asset(db, other_before['id'], ProductionAssetCreate(kind='FINAL_VIDEO', local_path=str(other_final), status='COMPLETED', metadata={**final_meta, 'download_status': 'COMPLETED'}))
        await db.execute("UPDATE production_job SET final_video_asset_id=?,status='COMPLETED' WHERE id=?", (other_final_id,other_before['id']))
        await db.execute('UPDATE production_job SET final_video_asset_id=? WHERE id=?', (final_id, jid))
        current = await production._get_job(db, jid)
        await db.execute('UPDATE production_asset SET local_path=? WHERE id=?', (str(image),current['approved_image_asset_id']))
    other_before = await production.get_job(other_before['id'])
    done = await reset.delete(batch['id'], str(uuid4()))
    assert not private.exists()
    assert shared.read_bytes() == b'shared clip'
    assert hashlib.sha256(image.read_bytes()).hexdigest() == image_hash
    assert any(r['reason'] == 'SHARED_PATH' for r in done['receipt']['residual_files'])
    assert await production.get_job(other_before['id']) == other_before
    library = await production.list_jobs(status='COMPLETED', include_archived_completed=True)
    retained = next(j['final_video'] for j in library if j['final_video_asset_id'] == final_id)
    retained_path = Path(retained['local_path'])
    assert retained_path != final and retained_path.read_bytes() == final_bytes
    assert other_final.read_bytes() == final_bytes
    final.write_bytes(b'next round final')
    await advance(client, batch)
    await reset.delete(batch['id'], str(uuid4()))
    assert retained_path.read_bytes() == final_bytes
    assert (await client.get(f'/api/production/assets/{final_id}/file')).content == final_bytes
    assert (await production.list_jobs(status='COMPLETED', search='no-match', include_archived_completed=True)) == []


async def test_worker_in_flight_late_scene_publication_is_fenced(phased, monkeypatch):
    from agent.worker import processor
    from agent.sdk.services import operations
    from tests.unit.test_production_phased import all_requests
    client, flow, runner = phased
    batch = await materialized(client, 1, clip_prompts=['move'])
    await generate_all_images(runner, batch)
    await advance(client, batch)
    await runner.tick()
    req = next(r for r in await all_requests(batch['jobs']) if r['type'] == 'GENERATE_VIDEO')
    old_job = await production.get_job(batch['jobs'][0]['id'])
    old_attempt = next(a for a in old_job['attempts'] if a['request_id'] == req['id'])
    entered, release = asyncio.Event(), asyncio.Event()
    original = processor.apply_scene_result

    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(processor, 'apply_scene_result', delayed)
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)
    worker = asyncio.create_task(processor._process_one(req, no_delay))
    await asyncio.wait_for(entered.wait(), 5)
    try:
        done = await reset.delete(batch['id'], str(uuid4()))
        assert done['receipt']['management_complete']
        await advance(client, batch)
    finally:
        release.set()
        await worker
    scene = await crud.get_scene(req['scene_id'])
    assert scene['horizontal_video_url'] is None
    assert await crud.get_request(req['id']) is None
    job = await production.get_job(batch['jobs'][0]['id'])
    assert not [a for a in job['assets'] if a['kind'] == 'CLIP']
    from agent.services import production_recovery_import as recovery
    outcome = await recovery.adopt(dict(job_id=job['id'],clip_id=old_attempt['clip_id'],asset_id=old_attempt['output_asset_id']))
    assert outcome[0] == 'SKIP_JOB_FENCED'


async def test_pause_retry_config_and_pristine_batch_survive(phased):
    from tests.unit.test_production_phased_pause import set_pause
    from agent.db import production_batch
    from agent.db import production_auto_retry
    client, flow, runner = phased
    pristine = await materialized(client, 1)
    original = await production.get_job(pristine['jobs'][0]['id'])
    assert (await reset.delete(pristine['id'], str(uuid4())))['receipt']['deleted_video_jobs'] == 0
    assert await production.get_job(original['id']) == original
    batch = await materialized(client, 1)
    await generate_all_images(runner, batch)
    queue_id, _ = await production_batch.create_batch(job_ids=[batch['jobs'][0]['id']], run_all=False,
        idempotency_key=str(uuid4()), target='CLIPS', input_batch_id=batch['id'])
    await advance(client, batch)
    pause = await set_pause(client, batch, image_paused=True, video_paused=True)
    await production_auto_retry.save_config(batch['id'], video_enabled=True, max_attempts=3, interval_seconds=120)
    retry_url = f"/api/production/input-batches/{batch['id']}/phased/auto-retry"
    retry_before = (await client.get(retry_url)).json()
    await reset.delete(batch['id'], str(uuid4()))
    assert (await client.get(f"/api/production/input-batches/{batch['id']}/phased/pause")).json() == pause
    assert (await client.get(retry_url)).json() == retry_before
    assert await workflow.run_job(batch['jobs'][0]['id'], 'CLIPS', source_batch_id=queue_id) is None
    assert (await production_batch.get_batch(queue_id))['deleted_items'] == 1
    await production_auto_retry.scan(force=True)
    await production_batch.recover_batches()
    await runner.tick()
    assert not flow.videos and len(flow.images) == 1
    response = await client.post(f"/api/production/input-batches/{batch['id']}/phased/continue-clips")
    assert response.status_code == 202
    await runner.tick()
    assert not flow.videos
    await set_pause(client, batch, video_paused=False)
    await advance(client, batch)
    assert not flow.videos
