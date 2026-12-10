"""Unified whole-batch cleanup on temporary DB/media; no live services."""
from pathlib import Path
import pytest
from agent.db import production, production_input, production_input_edit
from tests.unit.test_production_input import database,client  # noqa: F401
from tests.unit.test_production_batch_cleanup import make
from tests.unit.test_production_cleanup_unified import plan,execute,isolation  # noqa: F401

@pytest.mark.parametrize('count', [1, 2])
async def test_whole_pristine_batch_deletes_owned_copies_and_preserves_other_batch(client,database,tmp_path,count):
    batch,_=await make(client,count=count,kol=True);other,_=await make(client)
    owned={Path(a['local_path']) for j in batch['jobs'] for a in j['references']}
    owned.update(Path(a['local_path']) for a in await production._rows(database,'SELECT * FROM production_input_asset WHERE input_batch_id=?',(batch['id'],)))
    untouched={p:p.read_bytes() for p in (tmp_path/'output').rglob('*') if p.is_file() and p not in owned}
    p,r=await plan(client,{'job_ids':[batch['jobs'][0]['id']]});assert r.status_code==200,r.text
    assert p['batch_action']=='DELETE_WHOLE_BATCHES' and p['summary']['selected_jobs']==count
    expected=sum(p.stat().st_size for p in owned)
    res=await execute(client,r.json());assert res.status_code==200,res.text
    assert res.json()['receipt']['management_complete'] and res.json()['receipt']['deleted_bytes']==expected
    assert not await production_input.get(batch['id']) and await production_input.get(other['id'])==other
    assert all(not p.exists() for p in owned)
    assert all(p.read_bytes()==b for p,b in untouched.items())
    assert not await (await database.execute('PRAGMA foreign_key_check')).fetchall()
    for j in batch['jobs']: assert not await production.get_job(j['id'])

async def test_mixed_inactive_batch_deletes_whole_scope(client,database):
    batch,_=await make(client)
    await database.execute("UPDATE production_job SET status='WAITING_CONNECTION' WHERE id=?",(batch['jobs'][1]['id'],));await database.commit()
    p,r=await plan(client,{'input_batch_id':batch['id']})
    assert r.status_code==200 and p['summary']['blocked_jobs']==0
    res=await execute(client,r.json());assert res.status_code==200,res.text
    assert not await production_input.get(batch['id'])

async def test_partial_batch_file_failure_blocks_edits_and_preserves_mappings(client,database,monkeypatch):
    from agent.services import production_cleanup_execution as executor
    batch,_=await make(client);_,r=await plan(client,{'input_batch_id':batch['id']});assert r.status_code==200,r.text
    original=executor._unlink
    def fail(path): raise PermissionError('disposable fixture')
    monkeypatch.setattr(executor,'_unlink',fail)
    res=await execute(client,r.json());assert res.status_code==200,res.text
    assert not res.json()['receipt']['management_complete']
    assert (await production_input.get(batch['id']))['materialized_at']==batch['materialized_at']
    assert not (await production_input_edit.inspect(batch['id']))['editable']
    monkeypatch.setattr(executor,'_unlink',original)
    res=await execute(client,r.json(),'retry');assert res.status_code==200,res.text
    assert not await production_input.get(batch['id'])
