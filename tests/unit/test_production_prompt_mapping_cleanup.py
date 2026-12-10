"""JSON image-scene cleanup against temporary SQLite/media; no external calls."""
from pathlib import Path
from uuid import uuid4

import pytest

from agent.db import production, production_batch_cleanup, production_management
from agent.db import production_input, production_workflow as workflow
from agent.services import production_cleanup_unified as legacy
from agent.services import production_cleanup_universal as policy, production_lifecycle
from tests.unit.test_production_phased import (  # noqa: F401
    client, database, phased, materialized, generate_all_images,
)
from tests.unit.test_production_cleanup_unified import plan, execute, isolation  # noqa: F401
from tests.unit.test_production_cleanup_preview import snapshot
from tests.unit.test_production_phased_zip import _promote_images


async def image_batch(phased, database):
    client, _, runner = phased
    batch = await materialized(client, 1, video_prompt_mode='JSON', clip_prompts=[])
    await generate_all_images(runner, batch)
    await _promote_images(client, database, batch)
    job = await production.get_job(batch['jobs'][0]['id'])
    assert job['image_scene_id'] and not job['clips'] and job['attempts']
    return batch, job


@pytest.mark.parametrize('scope_kind', ['job', 'batch'])
async def test_json_cleanup_removes_exclusive_graph_and_keeps_other_job(phased, database, scope_kind):
    client, flow, _ = phased
    batch, job = await image_batch(phased, database)
    await database.execute('UPDATE request SET video_id=NULL WHERE scene_id=?', (job['image_scene_id'],))
    await database.commit()
    other = await materialized(client, 1)
    other_job = await production.get_job(other['jobs'][0]['id'])
    before = await snapshot(database)
    files = {Path(a['local_path']) for a in job['assets'] if a['local_path']}
    files.update(Path(a['local_path']) for a in await production._rows(database,
        'SELECT * FROM production_input_asset WHERE input_batch_id=?', (batch['id'],)))
    other_files = {Path(a['local_path']): Path(a['local_path']).read_bytes() for a in other_job['assets'] if a['local_path']}
    calls = (len(flow.images), len(flow.videos), len(flow.uploads))
    scope = {'job_ids': [job['id']]} if scope_kind == 'job' else {'input_batch_id': batch['id']}
    preview = await policy.preview_scope(scope)
    assert await snapshot(database) == before
    assert preview['summary']['images'] == 1 and preview['summary']['clips'] == 0
    assert preview['jobs'][0]['decision'] == 'ELIGIBLE'
    assert {f['asset_id'] for f in preview['jobs'][0]['candidates']} == {a['id'] for a in job['assets']}
    _, response = await plan(client, scope)
    assert response.status_code == 200, response.text
    result = await execute(client, response.json())
    assert result.status_code == 200, result.text
    assert result.json()['receipt']['management_complete']
    assert not await production.get_job(job['id']) and not await production_input.get(batch['id'])
    for table, key in [('video', job['flowkit_video_id']), ('scene', job['image_scene_id'])]:
        assert not await production._one(database, f'SELECT id FROM {table} WHERE id=?', (key,))
    for table in ('production_asset', 'production_attempt'):
        assert not await production._rows(database, f'SELECT id FROM {table} WHERE job_id=?', (job['id'],))
    for attempt in job['attempts']:
        if attempt['request_id']:
            assert not await production._one(database, 'SELECT id FROM request WHERE id=?', (attempt['request_id'],))
            assert await production_lifecycle.fenced(database, 'REQUEST', attempt['request_id'])
    assert all(not p.exists() for p in files)
    assert await production.get_job(other_job['id']) == other_job
    assert all(p.read_bytes() == data for p, data in other_files.items())
    assert calls == (len(flow.images), len(flow.videos), len(flow.uploads))
    assert (await execute(client, response.json())).json() == result.json()
    assert not await (await database.execute('PRAGMA foreign_key_check')).fetchall()


@pytest.mark.parametrize('shared', ['image_scene', 'clip_scene', 'video', 'child_scene', 'scene_request', 'scene_clip_request'])
async def test_json_cleanup_preserves_mapping_referenced_by_other_job(phased, database, shared):
    client, flow, _ = phased
    batch, job = await image_batch(phased, database)
    other = await materialized(client, 1)
    other_id = other['jobs'][0]['id']
    sid, vid = job['image_scene_id'], job['flowkit_video_id']
    if shared == 'image_scene':
        await database.execute('UPDATE production_job SET image_scene_id=? WHERE id=?', (sid, other_id))
    elif shared == 'clip_scene':
        await database.execute('UPDATE production_clip SET flowkit_scene_id=? WHERE job_id=?', (sid, other_id))
    elif shared == 'video':
        await database.execute('UPDATE production_job SET flowkit_video_id=? WHERE id=?', (vid, other_id))
    else:
        other_job = await production.get_job(other_id)
        assert await workflow._mapping(database, other_job, {c['id']: c['prompt'] for c in other_job['clips']})
        if shared == 'child_scene':
            await database.execute('UPDATE scene SET parent_scene_id=? WHERE id=?', (sid, other_job['clips'][0]['flowkit_scene_id']))
        else:
            rid = str(uuid4())
            await database.execute("INSERT INTO request(id,type,scene_id,status) VALUES(?,'GENERATE_IMAGE',?,'PENDING')", (rid, sid))
            if shared == 'scene_request':
                await workflow._new_attempt(database, other_id, 'GENERATING_IMAGE', request_id=rid)
            else:
                await database.execute('UPDATE production_clip SET current_request_id=? WHERE job_id=?', (rid, other_id))
    await database.commit()
    other_job = await production.get_job(other_id)
    scenes = await production._rows(database, 'SELECT * FROM scene ORDER BY id')
    requests = await production._rows(database, 'SELECT * FROM request WHERE id NOT IN (SELECT request_id FROM production_attempt WHERE job_id=? AND request_id IS NOT NULL) ORDER BY id', (job['id'],))
    _, response = await plan(client, {'job_ids': [job['id']]})
    assert response.status_code == 200, response.text
    result = await execute(client, response.json())
    assert result.status_code == 200, result.text
    assert not await production.get_job(job['id'])
    assert await production.get_job(other_id) == other_job
    assert await production._rows(database, 'SELECT * FROM scene ORDER BY id') == scenes
    assert await production._rows(database, 'SELECT * FROM request ORDER BY id') == requests
    assert await production._one(database, 'SELECT id FROM video WHERE id=?', (vid,))
    assert not await (await database.execute('PRAGMA foreign_key_check')).fetchall()
    assert len(flow.images) == 1 and not flow.videos


async def test_json_shared_media_file_preserved(phased, database):
    client, _, _ = phased
    batch, job = await image_batch(phased, database)
    other = await materialized(client, 1)
    other_id = other['jobs'][0]['id']
    image = Path(job['generated_image']['local_path'])
    data = image.read_bytes()
    await database.execute('UPDATE production_asset SET local_path=? WHERE job_id=?', (str(image), other_id))
    await database.commit()
    _, response = await plan(client, {'job_ids': [job['id']]})
    assert response.status_code == 200, response.text
    assert any(e['reason'] == 'SHARED_PATH' for e in response.json()['policy_snapshot']['preview']['jobs'][0]['exclusions'])
    result = await execute(client, response.json())
    assert result.status_code == 200, result.text
    assert image.read_bytes() == data and await production.get_job(other_id)


async def test_json_retarget_cleanup_preserves_noncanonical_mapping_history(phased, database, monkeypatch):
    from tests.unit.test_production_retarget import bind, live, preview, apply, prepare
    client, flow, runner = phased
    batch = await materialized(client, 1, video_prompt_mode='JSON', clip_prompts=[])
    await bind(database, batch['jobs'])
    await generate_all_images(runner, batch)
    await _promote_images(client, database, batch)
    live(monkeypatch, flow)
    view = await preview(client, batch['id'])
    assert not view['blocked']
    await apply(client, batch['id'], view['revision'], 'json-cleanup-retarget')
    await prepare(runner)
    job = await production.get_job(batch['jobs'][0]['id'])
    videos = await production._rows(database, 'SELECT * FROM video ORDER BY id')
    scenes = await production._rows(database, 'SELECT * FROM scene ORDER BY id')
    assert len(videos) == len(scenes) == 2 and job['image_scene_id']
    calls = (len(flow.images), len(flow.videos), len(flow.uploads))
    _, response = await plan(client, {'job_ids': [job['id']]})
    assert response.status_code == 200, response.text
    result = await execute(client, response.json())
    assert result.status_code == 200, result.text
    assert not await production.get_job(job['id'])
    assert await production._rows(database, 'SELECT * FROM video ORDER BY id') == videos
    assert await production._rows(database, 'SELECT * FROM scene ORDER BY id') == scenes
    for table in ('production_asset', 'production_attempt', 'production_retarget_job', 'production_target_media'):
        assert not await production._rows(database, f'SELECT * FROM {table} WHERE job_id=?', (job['id'],))
    assert calls == (len(flow.images), len(flow.videos), len(flow.uploads))
    assert not await (await database.execute('PRAGMA foreign_key_check')).fetchall()


async def test_legacy_delete_limits_and_json_pristine_batch(phased, database):
    client, _, _ = phased
    batch, job = await image_batch(phased, database)
    assert not (await production_management.inspect(job['id']))['can_delete']
    assert not (await production_batch_cleanup.inspect(batch['id']))['can_delete']
    untouched = await snapshot(database)
    with pytest.raises(production.ProductionValidationError):
        await production_management.delete(job['id'])
    check = await production_batch_cleanup.inspect(batch['id'])
    with pytest.raises(production_input.InputValidationError):
        await production_batch_cleanup.delete(batch['id'], check['revision'])
    assert await snapshot(database) == untouched
    pristine = await materialized(client, 1, video_prompt_mode='JSON', clip_prompts=[])
    check = await production_batch_cleanup.inspect(pristine['id'])
    assert check['can_delete'] and check['counts']['clips'] == 0
    assert await production_batch_cleanup.delete(pristine['id'], check['revision'])
    assert await production.get_job(job['id']) == job


@pytest.mark.parametrize('shared', [None, 'image_scene', 'scene_request'])
async def test_v1_json_ownership_keeps_fail_closed_contract(phased, database, shared):
    client, _, _ = phased
    _, job = await image_batch(phased, database)
    # V1 only permits terminal jobs without execution-batch history.
    await database.execute('DELETE FROM production_batch_item WHERE job_id=?', (job['id'],))
    await database.execute("UPDATE production_job SET status='FAILED' WHERE id=?", (job['id'],))
    await database.commit()
    if shared:
        other = await materialized(client, 1)
        if shared == 'image_scene':
            await database.execute('UPDATE production_job SET image_scene_id=? WHERE id=?',
                                   (job['image_scene_id'], other['jobs'][0]['id']))
        else:
            await database.execute("INSERT INTO request(id,type,scene_id,status) VALUES(?,'GENERATE_IMAGE',?,'PENDING')",
                                   (str(uuid4()), job['image_scene_id']))
    await database.commit()
    job = await production.get_job(job['id'])
    before = await snapshot(database)
    reason, proof = await legacy._relations(database, job, True, None)
    assert reason == {None: None, 'image_scene': 'SHARED_MAPPING', 'scene_request': 'UNOWNED_REQUEST'}[shared]
    assert proof['scenes'][0]['id'] == job['image_scene_id']
    assert await snapshot(database) == before


@pytest.mark.parametrize('shared', ['image_scene', 'scene_request'])
async def test_json_cleanup_rejects_new_external_owner_after_plan(phased, database, shared):
    client, flow, _ = phased
    _, job = await image_batch(phased, database)
    other = await materialized(client, 1)
    other_id = other['jobs'][0]['id']
    _, response = await plan(client, {'job_ids': [job['id']]})
    assert response.status_code == 200, response.text
    if shared == 'image_scene':
        await database.execute('UPDATE production_job SET image_scene_id=? WHERE id=?',
                               (job['image_scene_id'], other_id))
    else:
        rid = str(uuid4())
        await database.execute("INSERT INTO request(id,type,scene_id,status) VALUES(?,'GENERATE_IMAGE',?,'PENDING')",
                               (rid, job['image_scene_id']))
        await workflow._new_attempt(database, other_id, 'GENERATING_IMAGE', request_id=rid)
    await database.commit()
    before = await snapshot(database)
    files = {Path(a['local_path']): Path(a['local_path']).read_bytes() for a in job['assets'] if a['local_path']}
    result = await execute(client, response.json())
    assert result.status_code == 409, result.text
    assert result.json()['detail']['code'] == 'SCOPED_PREVIEW_CHANGED'
    after = await snapshot(database)
    assert after['production_cleanup_run'][0]['lifecycle'] == 'STALE'
    assert {k: v for k, v in after.items() if k != 'production_cleanup_run'} == {
        k: v for k, v in before.items() if k != 'production_cleanup_run'}
    assert all(p.read_bytes() == data for p, data in files.items())
    assert not await production_lifecycle.fenced(database, 'JOB', job['id'])
    assert len(flow.images) == 1 and not flow.videos
