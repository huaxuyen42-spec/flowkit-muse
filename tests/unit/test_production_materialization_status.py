"""Draft reconciliation: disposable databases, no live APIs or generation."""
import asyncio
from uuid import uuid4
import pytest
from agent.db import production_input, schema
from tests.unit.test_production_input import database, client, create_plan, picture

async def plan(client):
    b = await create_plan(client, kol_enabled=False)
    url = f"/api/production/input-batches/{b['id']}"
    await client.post(url+'/ref-a', files={'files':('ref.png',picture('red'),'image/png')})
    return b['id'],url

async def test_success_receipt_restart_and_duplicate_safety(client,database):
    bid,url=await plan(client)
    assert (await client.get(url+'/materialization-status')).json()['state']=='NOT_MATERIALIZED'
    key='production-materialize:'+bid
    first=await client.post(url+'/materialize',headers={'Idempotency-Key':key})
    assert first.status_code==200
    ids=[j['id'] for j in first.json()['jobs']]
    await schema.close_db()
    receipt=(await client.get(url+'/materialization-status')).json()
    assert receipt['state']=='MATERIALIZED'
    assert [j['id'] for j in receipt['batch']['jobs']]==ids
    again=await client.post(url+'/materialize',headers={'Idempotency-Key':key})
    assert [j['id'] for j in again.json()['jobs']]==ids
    assert (await client.get(url+'/draft-edit')).json()['editable']
    db=await schema.get_db()
    assert (await (await db.execute('SELECT count(*) FROM request')).fetchone())[0]==0

async def test_cross_batch_legacy_key_conflict_is_409_and_does_not_create(client,database):
    _,one=await plan(client); bid,two=await plan(client)
    assert (await client.post(one+'/materialize',headers={'Idempotency-Key':'old-global-key'})).status_code==200
    before=(await (await database.execute('SELECT count(*) FROM production_job')).fetchone())[0]
    conflict=await client.post(two+'/materialize',headers={'Idempotency-Key':'old-global-key'})
    assert conflict.status_code==409
    assert (await (await database.execute('SELECT count(*) FROM production_job')).fetchone())[0]==before
    assert (await client.get(two+'/materialization-status')).json()['state']=='NOT_MATERIALIZED'
    assert (await client.post(two+'/materialize',headers={'Idempotency-Key':'production-materialize:'+bid})).status_code==200

async def test_failed_transaction_is_not_materialized(client,database):
    bid,url=await plan(client)
    await database.execute("CREATE TRIGGER reject_materialize BEFORE UPDATE OF materialized_at ON production_input_batch BEGIN SELECT RAISE(ABORT,'test rollback'); END")
    await database.commit()
    with pytest.raises(Exception,match='test rollback'):
        await production_input.materialize(bid,'test-key')
    receipt=(await client.get(url+'/materialization-status')).json()
    assert receipt['state']=='NOT_MATERIALIZED' and not receipt['batch']['jobs']
    assert (await (await database.execute('SELECT count(*) FROM production_job')).fetchone())[0]==0

async def test_inconsistent_receipt_fails_closed_without_mutation(client,database):
    bid,url=await plan(client)
    await database.execute('UPDATE production_input_batch SET materialization_key=? WHERE id=?',('partial-key',bid));await database.commit()
    before=database.total_changes
    receipt=(await client.get(url+'/materialization-status')).json()
    assert receipt['state']=='UNKNOWN' and receipt['batch'] is None
    assert database.total_changes==before
    assert (await client.post(url+'/materialize',headers={'Idempotency-Key':'new-key'})).status_code==409
    assert (await (await database.execute('SELECT count(*) FROM production_job')).fetchone())[0]==0

async def test_concurrent_materialize_and_read_are_serialized(client,database):
    bid,url=await plan(client)
    key='production-materialize:'+bid
    async with schema._db_lock:
        first=asyncio.create_task(production_input.materialize(bid,key))
        read=asyncio.create_task(production_input.materialization_status(bid))
        second=asyncio.create_task(production_input.materialize(bid,key))
        await asyncio.sleep(0)
    a,r,b=await asyncio.gather(first,read,second)
    assert r['state']=='MATERIALIZED'
    assert a['jobs'][0]['id']==b['jobs'][0]['id']
    assert (await (await database.execute('SELECT count(*) FROM production_job')).fetchone())[0]==1
