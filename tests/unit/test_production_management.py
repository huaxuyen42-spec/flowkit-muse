"""UI-05B.1: all data/files are disposable; no orchestrator or live API."""
import asyncio
import json
import sqlite3
from uuid import uuid4

import pytest

from agent.db import production, production_management as management, schema
from agent.models.production import ProductionAssetCreate, ProductionAttemptCreate
from tests.unit.test_production import database, client, payload, PROJECT_ID  # noqa: F401


async def make(client):
    response = await client.post('/api/production/jobs', json=payload())
    assert response.status_code == 201
    return response.json()


async def inspect(client, job):
    response = await client.get(f"/api/production/jobs/{job['id']}/management")
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize('status', ['COMPLETED', 'FAILED'])
async def test_archive_restore_existing_semantics_and_bytes(client, database, tmp_path, status):
    job = await make(client)
    path = tmp_path / 'preserved.mp4'; path.write_bytes(b'untouched-media')
    await production.create_asset(job['id'], ProductionAssetCreate(kind='FINAL_VIDEO', local_path=str(path)))
    await database.execute('UPDATE production_job SET status=? WHERE id=?', (status, job['id']))
    await database.commit()
    before = await production.get_job(job['id'])
    assert (await inspect(client, job))['can_archive']
    assert (await client.post(f"/api/production/jobs/{job['id']}/archive")).status_code == 200
    assert [j['id'] for j in (await client.get('/api/production/jobs?status=ARCHIVED')).json()] == [job['id']]
    assert (await client.get('/api/production/jobs')).json() == []
    assert (await inspect(client, job))['can_restore']
    assert (await client.delete(f"/api/production/jobs/{job['id']}/archive")).status_code == 200
    after = await production.get_job(job['id'])
    assert after['status'] == status and after['assets'] == before['assets']
    assert path.read_bytes() == b'untouched-media'


@pytest.mark.parametrize('status', ['DRAFT', 'PREPARING', 'GENERATING_IMAGE', 'GENERATING_CLIPS', 'FINALIZING', 'WAITING_CONNECTION'])
async def test_nonterminal_cannot_archive_or_delete_active(client, database, status):
    job = await make(client)
    await database.execute('UPDATE production_job SET status=? WHERE id=?', (status, job['id']))
    await database.commit()
    assert (await client.post(f"/api/production/jobs/{job['id']}/archive")).status_code == 409
    assert (await client.delete(f"/api/production/jobs/{job['id']}/archive")).status_code == 409
    if status != 'DRAFT':
        assert (await client.delete(f"/api/production/jobs/{job['id']}")).status_code == 409
    assert await production.get_job(job['id'])


async def test_delete_local_pristine_metadata_preserves_files(client, database, tmp_path):
    job = await make(client)
    reference = tmp_path / 'reference.png'; reference.write_bytes(b'reference bytes')
    await production.create_asset(job['id'], ProductionAssetCreate(kind='REFERENCE', reference_role='LEGACY', position=1, local_path=str(reference)))
    preview = await inspect(client, job)
    assert preview['can_delete'] and not preview['batch_linked']
    response = await client.delete(f"/api/production/jobs/{job['id']}", params={'expected_revision': preview['revision']})
    assert response.status_code == 204 and not response.content
    assert reference.read_bytes() == b'reference bytes'
    for table in ('production_job', 'production_clip', 'production_asset', 'production_attempt', 'request'):
        assert (await (await database.execute(f'SELECT count(*) FROM {table}')).fetchone())[0] == 0
    assert (await client.get(f"/api/production/jobs/{job['id']}/management")).status_code == 404


@pytest.mark.parametrize('kind', ['GENERATED_IMAGE', 'CLIP', 'FINAL_VIDEO', 'remote-reference', 'provenance'])
async def test_assets_block_delete_even_with_draft_label(client, database, kind):
    job = await make(client)
    params = {'kind': kind}
    if kind in ('remote-reference', 'provenance'):
        params = {'kind': 'REFERENCE', 'reference_role': 'LEGACY', 'position': 1}
        if kind == 'remote-reference': params['flow_media_id'] = str(uuid4())
        else: params['metadata'] = {'input_asset_id': str(uuid4())}
    if kind == 'CLIP': params['clip_id'] = job['clips'][0]['id']
    await production.create_asset(job['id'], ProductionAssetCreate(**params))
    before = await production.get_job(job['id'])
    assert not (await inspect(client, job))['can_delete']
    assert (await client.delete(f"/api/production/jobs/{job['id']}")).status_code == 409
    assert await production.get_job(job['id']) == before


@pytest.mark.parametrize('status', ['PENDING', 'PROCESSING', 'COMPLETED', 'FAILED'])
async def test_all_attempts_and_operation_ids_block(client, database, status):
    job = await make(client)
    await production.create_attempt(job['id'], ProductionAttemptCreate(stage='GENERATING_IMAGE', status=status, external_operation_id=str(uuid4())))
    assert (await client.delete(f"/api/production/jobs/{job['id']}")).status_code == 409
    assert len((await production.get_job(job['id']))['attempts']) == 1


@pytest.mark.parametrize('claim', [False, True])
async def test_coordinator_membership_blocks_even_before_dispatch(client, database, claim):
    from agent.db import production_batch
    job = await make(client)
    bid, _ = await production_batch.create_batch(job_ids=[job['id']], run_all=False, idempotency_key=str(uuid4()))
    if claim:
        await database.execute("UPDATE production_batch_item SET dispatch_started_at='claimed' WHERE batch_id=?", (bid,))
        await database.commit()
    before = [tuple(r) for r in await (await database.execute('SELECT * FROM production_batch_item')).fetchall()]
    preview = await inspect(client, job)
    assert preview['batch_linked'] and not preview['can_delete']
    assert (await client.delete(f"/api/production/jobs/{job['id']}")).status_code == 409
    assert [tuple(r) for r in await (await database.execute('SELECT * FROM production_batch_item')).fetchall()] == before


async def test_delivery_reference_blocks_without_relying_on_status(client, database):
    job = await make(client)
    await database.execute("""INSERT INTO production_delivery
        (id,job_id,final_asset_id,final_sha256,final_size_bytes,final_duration,final_width,final_height,
         final_fps,audio_present,orientation,material,flowkit_project_id,clip_count,title,job_created_at)
        VALUES(?,?,?,'sha',1,8,720,1280,24,0,'VERTICAL','realistic',?,2,'Delivery','now')""",
        (str(uuid4()), job['id'], str(uuid4()), PROJECT_ID))
    await database.commit()
    assert 'Delivery' in (await inspect(client, job))['delete_reason']
    assert (await client.delete(f"/api/production/jobs/{job['id']}")).status_code == 409
    assert (await (await database.execute('SELECT count(*) FROM production_delivery')).fetchone())[0] == 1


async def test_receipt_preserved(client, database):
    job = await make(client)
    await database.execute('INSERT INTO production_bulk_receipt(idempotency_key,request_fingerprint,result) VALUES(?,?,?)',
                           ('key', 'fp', json.dumps({'jobs': [job]})))
    await database.commit()
    assert (await client.delete(f"/api/production/jobs/{job['id']}")).status_code == 409


async def test_stale_preview_blocks_configuration_change_same_timestamp(client, database):
    job = await make(client)
    old = await inspect(client, job)
    await database.execute("UPDATE production_job SET name='new name' WHERE id=?", (job['id'],))
    await database.commit()
    response = await client.delete(f"/api/production/jobs/{job['id']}", params={'expected_revision': old['revision']})
    assert response.status_code == 409
    assert (await production.get_job(job['id']))['name'] == 'new name'


async def test_concurrent_transition_before_delete_is_rechecked(client, database):
    job = await make(client)
    preview = await inspect(client, job)
    async with schema._db_lock:
        deleting = asyncio.create_task(management.delete(job['id'], preview['revision']))
        await database.execute("UPDATE production_job SET status='PREPARING',current_stage='PREPARING' WHERE id=?", (job['id'],))
        await database.commit()
    with pytest.raises(production.ProductionValidationError): await deleting
    assert (await production.get_job(job['id']))['status'] == 'PREPARING'


async def test_delete_holds_sqlite_write_reservation_during_validation(client, database, monkeypatch):
    job = await make(client)
    original = management._snapshot
    async def paused(db, jid):
        # A separate connection cannot start execution between check and DELETE.
        other = sqlite3.connect(schema.DB_PATH, timeout=0)
        try:
            with pytest.raises(sqlite3.OperationalError, match='locked'):
                other.execute("UPDATE production_job SET status='PREPARING' WHERE id=?", (jid,))
        finally: other.close()
        return await original(db, jid)
    monkeypatch.setattr(management, '_snapshot', paused)
    assert await management.delete(job['id']) is True


async def test_input_batch_materialization_invariants(client, database, tmp_path, monkeypatch):
    import io
    from PIL import Image
    from agent import config
    from agent.services import production_assets
    from agent.db import production_input
    monkeypatch.setattr(config, 'OUTPUT_DIR', tmp_path / 'output')
    monkeypatch.setattr(production_assets, 'OUTPUT_DIR', tmp_path / 'output')
    body = dict(name='Plan',flowkit_project_id=PROJECT_ID,orientation='HORIZONTAL',material='realistic',image_prompt='Mock',clip_prompts=['Pan'],kol_enabled=False)
    plan = (await client.post('/api/production/input-batches', json=body, headers={'Idempotency-Key':str(uuid4())})).json()
    stream = io.BytesIO(); Image.new('RGB',(32,32),'red').save(stream,'PNG')
    assert (await client.post(f"/api/production/input-batches/{plan['id']}/ref-a",files={'files':('ref.png',stream.getvalue(),'image/png')})).status_code == 201
    batch = await production_input.materialize(plan['id'], str(uuid4()))
    before = await production_input.materialization_status(plan['id'])
    job = batch['jobs'][0]
    assert (await inspect(client, job))['batch_linked']
    assert (await client.delete(f"/api/production/jobs/{job['id']}")).status_code == 409
    assert await production_input.materialization_status(plan['id']) == before
    assert before['state'] == 'MATERIALIZED'


async def test_cleanup_inventory_reference_blocks(client, database):
    job = await make(client)
    rid = str(uuid4())
    await database.execute("INSERT INTO production_cleanup_run(id,idempotency_key,request_fingerprint,policy_snapshot,scan_started_at) VALUES(?,'cleanup-key','fingerprint','{}','now')", (rid,))
    await database.execute("""INSERT INTO production_cleanup_item
        (id,run_id,position,owner_type,owner_id,expected_root,reason_code,decision)
        VALUES(?,?,1,'PRODUCTION_JOB',?,'production','PROTECTED','PROTECTED')""", (str(uuid4()), rid, job['id']))
    await database.commit()
    assert not (await inspect(client, job))['can_delete']
    assert (await client.delete(f"/api/production/jobs/{job['id']}")).status_code == 409
    assert await production.get_job(job['id'])


async def test_unexpected_restrictive_relationship_rolls_back(client, database):
    job = await make(client)
    await database.execute('CREATE TABLE test_link(job_id TEXT REFERENCES production_job(id) ON DELETE RESTRICT)')
    await database.execute('INSERT INTO test_link(job_id) VALUES(?)', (job['id'],))
    await database.commit()
    before = await production.get_job(job['id'])
    assert (await client.delete(f"/api/production/jobs/{job['id']}")).status_code == 409
    assert await production.get_job(job['id']) == before
    assert not database.in_transaction


async def test_stale_attempt_insert_after_preview_blocks(client, database):
    job = await make(client)
    old = await inspect(client, job)
    await production.create_attempt(job['id'], ProductionAttemptCreate(stage='GENERATING_IMAGE'))
    assert (await client.delete(f"/api/production/jobs/{job['id']}", params={'expected_revision':old['revision']})).status_code == 409
    assert len((await production.get_job(job['id']))['attempts']) == 1
