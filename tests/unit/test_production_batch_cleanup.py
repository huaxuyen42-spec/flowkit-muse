"""Whole-batch cleanup: disposable DB/files and ASGI only; no live services."""
import json
import sqlite3
from uuid import uuid4

import pytest

from agent.db import production, production_batch, production_batch_cleanup as cleanup, production_input, schema
from agent.models.production import ProductionAssetCreate, ProductionAttemptCreate
from tests.unit.test_production_input import database, client, create_plan, picture, PROJECT_ID  # noqa: F401


async def make(client, count=2, materialized=True, kol=False):
    plan = await create_plan(client, kol_enabled=kol)
    url = f"/api/production/input-batches/{plan['id']}"
    if count:
        response = await client.post(url + '/ref-a', files=[('files', (f'{n}.png', picture(color), 'image/png')) for n, color in enumerate(['red', 'blue'][:count])])
        assert response.status_code == 201, response.text
    if kol:
        assert (await client.put(url + '/kol', files={'files': ('kol.png', picture('green'), 'image/png')})).status_code == 200
    if materialized:
        await production_input.materialize(plan['id'], 'production-materialize:' + plan['id'])
    return await production_input.get(plan['id']), url


async def preview(client, url):
    response = await client.get(url + '/deletion-preview')
    assert response.status_code == 200, response.text
    return response.json()


async def remove(client, url, revision=None):
    if revision is None:
        revision = (await preview(client, url))['revision']
    return await client.delete(url, params={'expected_revision': revision})


async def rows(db):
    tables = ['production_input_batch', 'production_input_batch_item', 'production_input_asset', 'production_job', 'production_clip', 'production_asset', 'production_attempt', 'production_delivery', 'production_batch', 'production_batch_item']
    return {t: [tuple(r) for r in await (await db.execute(f'SELECT * FROM {t} ORDER BY rowid')).fetchall()] for t in tables}


async def blocked(client, db, url):
    before = await rows(db)
    assert not (await preview(client, url))['can_delete']
    assert (await remove(client, url)).status_code == 409
    assert await rows(db) == before


@pytest.mark.parametrize('count,materialized,kol', [(2, True, True), (2, False, True), (0, False, False)])
async def test_complete_graph_atomic_delete_preserves_other_graph_and_all_file_bytes(client, database, tmp_path, count, materialized, kol):
    plan, url = await make(client, count, materialized, kol)
    other, _ = await make(client)
    files = {p: p.read_bytes() for p in (tmp_path / 'output').rglob('*') if p.is_file()}
    check = await preview(client, url)
    assert check['can_delete']
    assert check['state'] == ('MATERIALIZED' if materialized else 'NOT_MATERIALIZED')
    assert check['counts'] == dict(input_batches=1, input_items=count, input_assets=count + int(kol), jobs=count if materialized else 0, clips=count*2 if materialized else 0, references=count*(1+int(kol)) if materialized else 0)
    for job in plan['jobs']:
        assert (await client.delete(f"/api/production/jobs/{job['id']}")).status_code == 409
    response = await remove(client, url, check['revision'])
    assert response.status_code == 204 and not response.content
    assert await production_input.get(plan['id']) is None
    for job in plan['jobs']:
        assert await production.get_job(job['id']) is None
    assert await production_input.get(other['id']) == other
    assert {p: p.read_bytes() for p in (tmp_path / 'output').rglob('*') if p.is_file()} == files
    assert not await (await database.execute('PRAGMA foreign_key_check')).fetchall()
    assert (await (await database.execute('SELECT count(*) FROM request')).fetchone())[0] == 0
    assert (await client.get(url + '/deletion-preview')).json() == {'detail': {'code': 'INPUT_BATCH_NOT_FOUND'}}


@pytest.mark.parametrize('status', ['PREPARING', 'GENERATING_IMAGE', 'GENERATING_CLIPS', 'FINALIZING', 'WAITING_CONNECTION', 'COMPLETED', 'FAILED'])
async def test_nonpristine_status_blocks_entire_batch(client, database, status):
    plan, url = await make(client)
    await database.execute('UPDATE production_job SET status=? WHERE id=?', (status, plan['jobs'][1]['id']))
    await database.commit()
    await blocked(client, database, url)


@pytest.mark.parametrize('status', ['PENDING', 'PROCESSING', 'COMPLETED', 'FAILED'])
async def test_any_attempt_or_operation_blocks(client, database, status):
    plan, url = await make(client)
    await production.create_attempt(plan['jobs'][0]['id'], ProductionAttemptCreate(stage='GENERATING_CLIPS', clip_id=plan['jobs'][0]['clips'][0]['id'], status=status, external_operation_id=str(uuid4())))
    await blocked(client, database, url)


@pytest.mark.parametrize('kind', ['GENERATED_IMAGE', 'CLIP', 'FINAL_VIDEO', 'uploaded-reference'])
async def test_any_generated_or_remote_media_blocks(client, database, kind):
    plan, url = await make(client)
    job = plan['jobs'][0]
    if kind == 'uploaded-reference':
        await database.execute('UPDATE production_asset SET flow_media_id=? WHERE id=?', (str(uuid4()), job['references'][0]['id']))
        await database.commit()
    else:
        params = {'kind': kind}
        if kind == 'CLIP': params['clip_id'] = job['clips'][0]['id']
        await production.create_asset(job['id'], ProductionAssetCreate(**params))
    await blocked(client, database, url)


async def test_delivery_reference_blocks(client, database):
    plan, url = await make(client)
    await database.execute("""INSERT INTO production_delivery
        (id,job_id,final_asset_id,final_sha256,final_size_bytes,final_duration,final_width,final_height,
         final_fps,audio_present,orientation,material,flowkit_project_id,clip_count,title,job_created_at)
        VALUES(?,?,?,'sha',1,8,720,1280,24,0,'VERTICAL','realistic',?,2,'Delivery','now')""",
        (str(uuid4()), plan['jobs'][0]['id'], str(uuid4()), PROJECT_ID))
    await database.commit()
    await blocked(client, database, url)


@pytest.mark.parametrize('input_link', [True, False])
async def test_queued_or_claimed_execution_intent_blocks(client, database, input_link):
    plan, url = await make(client)
    bid, _ = await production_batch.create_batch(job_ids=[plan['jobs'][0]['id']], run_all=False, idempotency_key=str(uuid4()), input_batch_id=plan['id'] if input_link else None)
    await database.execute("UPDATE production_batch_item SET dispatch_started_at='claimed' WHERE batch_id=?", (bid,))
    await database.commit()
    await blocked(client, database, url)


@pytest.mark.parametrize('materialized', [True, False])
async def test_unknown_materialization_blocks(client, database, materialized):
    plan, url = await make(client, materialized=materialized)
    if materialized:
        await database.execute('UPDATE production_input_batch_item SET job_id=NULL WHERE id=?', (plan['items'][0]['id'],))
    else:
        await database.execute("UPDATE production_input_batch SET materialization_key='partial' WHERE id=?", (plan['id'],))
    await database.commit()
    assert (await preview(client, url))['state'] == 'UNKNOWN'
    await blocked(client, database, url)


async def test_inflight_transaction_rejected_without_waiting(client, database):
    _, url = await make(client)
    old = await preview(client, url)
    before = await rows(database)
    async with schema._db_lock:
        assert (await client.get(url + '/deletion-preview')).status_code == 409
        assert (await remove(client, url, old['revision'])).status_code == 409
    assert await rows(database) == before


@pytest.mark.parametrize('change', ['name', 'materialize', 'attempt'])
async def test_stale_confirmation_rejected_preserves_new_state(client, database, change):
    plan, url = await make(client, materialized=change != 'materialize')
    old = await preview(client, url)
    if change == 'name':
        await database.execute("UPDATE production_input_batch SET name='New name' WHERE id=?", (plan['id'],))
        await database.commit()
    elif change == 'materialize':
        await production_input.materialize(plan['id'], 'production-materialize:' + plan['id'])
    else:
        await production.create_attempt(plan['jobs'][0]['id'], ProductionAttemptCreate(stage='PREPARING'))
    before = await rows(database)
    assert (await remove(client, url, old['revision'])).status_code == 409
    assert await rows(database) == before


async def test_write_reservation_prevents_concurrent_start_during_validation(client, database, monkeypatch):
    plan, url = await make(client)
    old = await preview(client, url)
    original = cleanup._snapshot
    async def snapshot(db, bid):
        other = sqlite3.connect(schema.DB_PATH, timeout=0)
        try:
            with pytest.raises(sqlite3.OperationalError, match='locked'):
                other.execute("UPDATE production_job SET status='PREPARING' WHERE id=?", (plan['jobs'][0]['id'],))
        finally:
            other.close()
        return await original(db, bid)
    monkeypatch.setattr(cleanup, '_snapshot', snapshot)
    assert (await remove(client, url, old['revision'])).status_code == 204


@pytest.mark.parametrize('late_fk', [False, True])
async def test_failure_after_partial_deletes_rolls_back_every_record(client, database, late_fk):
    plan, url = await make(client)
    if late_fk:
        await database.execute('CREATE TABLE protected_test(id TEXT REFERENCES production_input_batch(id) ON DELETE RESTRICT)')
        await database.execute('INSERT INTO protected_test VALUES(?)', (plan['id'],))
    else:
        # Fail on the second job: input graph and first job have already been deleted.
        await database.execute("CREATE TRIGGER reject_cleanup BEFORE DELETE ON production_job WHEN OLD.id='" + plan['jobs'][1]['id'] + "' BEGIN SELECT RAISE(ABORT,'protected'); END")
    await database.commit()
    assert (await preview(client, url))['can_delete']
    before = await rows(database)
    assert (await remove(client, url)).status_code == 409
    assert await rows(database) == before


@pytest.mark.parametrize('owner', ['batch', 'job'])
async def test_json_receipts_block(client, database, owner):
    plan, url = await make(client)
    oid = plan['id'] if owner == 'batch' else plan['jobs'][0]['id']
    await database.execute('INSERT INTO production_bulk_receipt(idempotency_key,request_fingerprint,result) VALUES(?,?,?)', ('key', 'fp', json.dumps({'owners': [oid]})))
    await database.commit()
    await blocked(client, database, url)


async def test_external_job_provenance_blocks(client, database):
    plan, url = await make(client)
    await production.duplicate_job(plan['jobs'][0]['id'])
    await blocked(client, database, url)


async def test_readonly_preview_and_required_revision(client, database):
    _, url = await make(client)
    changes = database.total_changes
    assert (await preview(client, url))['can_delete']
    assert database.total_changes == changes
    assert (await client.delete(url)).status_code == 422
    assert (await client.delete(url, params={'expected_revision': 'bad'})).status_code == 422
    assert database.total_changes == changes


@pytest.mark.parametrize('owner', ['batch', 'job'])
async def test_cleanup_inventory_blocks(client, database, owner):
    plan, url = await make(client)
    run_id = str(uuid4())
    await database.execute("INSERT INTO production_cleanup_run(id,idempotency_key,request_fingerprint,policy_snapshot,scan_started_at) VALUES(?,?,?,'{}','now')", (run_id, run_id, 'fp'))
    await database.execute("""INSERT INTO production_cleanup_item(id,run_id,position,owner_type,owner_id,expected_root,reason_code,decision)
        VALUES(?,?,1,?,?,?,'test','PROTECTED')""", (str(uuid4()), run_id,
        'PRODUCTION_INPUT_BATCH' if owner == 'batch' else 'PRODUCTION_JOB',
        plan['id'] if owner == 'batch' else plan['jobs'][0]['id'],
        'production-input' if owner == 'batch' else 'production'))
    await database.commit()
    await blocked(client, database, url)


async def test_cross_owner_input_asset_reference_blocks(client, database):
    plan, url = await make(client, materialized=False)
    other, _ = await make(client, materialized=False)
    await database.execute('UPDATE production_input_batch_item SET ref_asset_id=NULL WHERE id=?', (plan['items'][0]['id'],))
    await database.execute('UPDATE production_input_batch_item SET ref_asset_id=? WHERE id=?', (plan['items'][0]['ref_asset']['id'], other['items'][0]['id']))
    await database.commit()
    await blocked(client, database, url)
