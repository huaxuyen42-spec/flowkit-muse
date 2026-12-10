"""New-batch-only cutover protection.

Proves the fenced() dispatch guards added for new-batch-only mode: a fenced
(old) Job/Request never advances through run_job / reconcile / claim_generation,
while brand-new (unfenced) work still flows normally. Isolated tmp SQLite via the
shared `database`/`client` fixtures; no live generation, no runtime DB, no network.
"""
import pytest

from agent.db import crud, production, production_workflow as workflow, schema
from agent.db.production import ProductionValidationError
from agent.services import production_lifecycle as lifecycle
from tests.unit.test_production_input import PROJECT_ID, client, database  # noqa: F401

JOB_BODY = {
    "name": "fence-case",
    "flowkit_project_id": PROJECT_ID,
    "image_prompt": "x",
    "references": [{"position": 1, "local_path": "missing.png"}],
    "clips": [{"position": 1, "prompt": "Pan"}],
    "video_model_key": "veo_3_1_i2v_lite",
}


async def _make_job(client):
    response = await client.post("/api/production/jobs", json=JOB_BODY)
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _fence(kind, entity_id):
    db = await schema.get_db()
    await lifecycle.remember(db, kind, entity_id, "newbatch-cutover-test")
    await db.commit()
    assert await lifecycle.fenced(db, kind, entity_id) is True


async def _job_status(job_id):
    return (await production.get_job(job_id))["status"]


async def _col(table, col, rid):
    db = await schema.get_db()
    cur = await db.execute("SELECT %s FROM %s WHERE id=?" % (col, table), (rid,))
    return (await cur.fetchone())[0]


async def test_run_job_blocks_fenced_job_but_runs_new(client):
    old = await _make_job(client)
    new = await _make_job(client)
    await _fence("JOB", old)

    with pytest.raises(ProductionValidationError):
        await workflow.run_job(old)   # fenced old job: blocked by existing cleanup-pending guard
    await workflow.run_job(new)       # new batch: must advance

    assert await _job_status(old) == "DRAFT"
    assert await _job_status(new) == "PREPARING"


async def test_reconcile_skips_fenced_waiting_job_but_processes_new(client):
    old = await _make_job(client)
    new = await _make_job(client)
    db = await schema.get_db()
    for jid in (old, new):
        await db.execute(
            "UPDATE production_job SET status='WAITING_CONNECTION', "
            "current_stage='GENERATING_CLIPS', error='SENTINEL' WHERE id=?",
            (jid,),
        )
    await db.commit()
    await _fence("JOB", old)

    assert await workflow.reconcile(old, connected=False, batch=True, effective_prompts={}) is None
    assert await workflow.reconcile(new, connected=False, batch=True, effective_prompts={}) is None

    assert await _col("production_job", "error", old) == "SENTINEL"   # fence short-circuits before any write
    assert await _col("production_job", "error", new) != "SENTINEL"   # new job processed normally


async def test_claim_generation_blocks_fenced_request_but_allows_new(client):
    old_job = await _make_job(client)
    new_job = await _make_job(client)
    old_clip = (await production.get_job(old_job))["clips"][0]["id"]
    new_clip = (await production.get_job(new_job))["clips"][0]["id"]
    db = await schema.get_db()
    old_rid = await crud.insert_request(db, "GENERATE_VIDEO", project_id=PROJECT_ID)
    new_rid = await crud.insert_request(db, "GENERATE_VIDEO", project_id=PROJECT_ID)
    await workflow._new_attempt(db, old_job, "GENERATING_CLIPS", clip_id=old_clip, request_id=old_rid)
    await workflow._new_attempt(db, new_job, "GENERATING_CLIPS", clip_id=new_clip, request_id=new_rid)
    await db.commit()
    await _fence("REQUEST", old_rid)

    assert await workflow.claim_generation(old_rid) is False       # fenced request: no dispatch
    assert await workflow.claim_generation(new_rid) is not False   # new request: proceeds

    assert await _col("request", "status", old_rid) == "PENDING"     # never set PROCESSING
    assert await _col("request", "status", new_rid) == "PROCESSING"
