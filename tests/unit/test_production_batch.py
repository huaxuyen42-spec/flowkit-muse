"""Task 08A batch tests use isolated SQLite and never invoke media services."""
import asyncio
from uuid import uuid4

import pytest

from agent.db import production, production_batch, schema
from agent.models.production import ProductionJobCreate

PROJECT_ID = "20000000-0000-4000-8000-000000000001"


@pytest.fixture
async def database(tmp_path, monkeypatch):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "batch.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    await schema.init_db()
    db = await schema.get_db()
    await db.execute("INSERT INTO project (id,name) VALUES (?,?)", (PROJECT_ID, "Batch project"))
    await db.commit()
    yield db
    await schema.close_db()


async def make_jobs(count):
    jobs = []
    for number in range(count):
        jobs.append(await production.create_job(ProductionJobCreate.model_validate({
            "name": f"Video {number}", "flowkit_project_id": PROJECT_ID,
            "image_prompt": "A safe mocked batch image", "material": "realistic",
            "clips": [{"position": 1, "prompt": "Camera moves slowly"}],
        })))
    return jobs


@pytest.mark.parametrize("count", [1, 2, 5, 20])
async def test_create_preserves_order_and_scales_without_media(database, count):
    jobs = await make_jobs(count)
    ordered = [job["id"] for job in reversed(jobs)]
    batch_id, created = await production_batch.create_batch(job_ids=ordered, run_all=False, idempotency_key=str(uuid4()))
    batch = await production_batch.get_batch(batch_id)
    assert created and batch["total_items"] == count and batch["status"] == "QUEUED"
    assert [item["job_id"] for item in batch["items"]] == ordered
    assert [item["position"] for item in batch["items"]] == list(range(1, count + 1))
    assert (await (await database.execute("SELECT count(*) FROM request")).fetchone())[0] == 0


@pytest.mark.parametrize("kind", ["archived", "completed", "active", "missing", "duplicate"])
async def test_invalid_membership_rejects_whole_transaction(database, kind):
    jobs = await make_jobs(2)
    ids = [job["id"] for job in jobs]
    if kind == "archived":
        await database.execute("UPDATE production_job SET archived_at='now' WHERE id=?", (ids[1],))
    elif kind == "completed":
        await database.execute("UPDATE production_job SET status='COMPLETED' WHERE id=?", (ids[1],))
    elif kind == "active":
        await database.execute("UPDATE production_job SET status='PREPARING',current_stage='PREPARING' WHERE id=?", (ids[1],))
    elif kind == "missing":
        ids[1] = str(uuid4())
    else:
        ids[1] = ids[0]
    await database.commit()
    with pytest.raises(production_batch.BatchValidationError):
        await production_batch.create_batch(job_ids=ids, run_all=False, idempotency_key=str(uuid4()))
    assert (await (await database.execute("SELECT count(*) FROM production_batch")).fetchone())[0] == 0


async def test_idempotency_key_returns_same_batch_and_dispatch_uses_run_job(database, monkeypatch):
    jobs = await make_jobs(2)
    ids = [job["id"] for job in jobs]
    key = str(uuid4())
    first, created = await production_batch.create_batch(job_ids=ids, run_all=False, idempotency_key=key)
    second, repeated = await production_batch.create_batch(job_ids=ids, run_all=False, idempotency_key=key)
    assert created and not repeated and first == second
    calls = []
    async def fake_run(job_id):
        calls.append(job_id)
        return await production.get_job(job_id)
    monkeypatch.setattr("agent.db.production_workflow.run_job", fake_run)
    await production_batch.dispatch_batch(first)
    await production_batch.dispatch_batch(first)
    assert calls == ids
    assert (await (await database.execute("SELECT count(*) FROM production_batch")).fetchone())[0] == 1


async def test_concurrent_dispatch_is_claimed_once(database, monkeypatch):
    jobs = await make_jobs(2)
    ids = [job["id"] for job in jobs]
    batch_id, _ = await production_batch.create_batch(
        job_ids=ids, run_all=False, idempotency_key=str(uuid4()))
    calls = []

    async def slow_run(job_id):
        calls.append(job_id)
        await asyncio.sleep(0.01)
        return await production.get_job(job_id)

    monkeypatch.setattr("agent.db.production_workflow.run_job", slow_run)
    await asyncio.gather(
        production_batch.dispatch_batch(batch_id),
        production_batch.dispatch_batch(batch_id),
    )
    assert calls == ids


async def test_failure_isolated_and_aggregate_statuses(database, monkeypatch):
    jobs = await make_jobs(2)
    ids = [job["id"] for job in jobs]
    batch_id, _ = await production_batch.create_batch(job_ids=ids, run_all=False, idempotency_key=str(uuid4()))
    async def fake_run(job_id):
        if job_id == ids[0]:
            await database.execute("UPDATE production_job SET status='COMPLETED' WHERE id=?", (job_id,))
            await database.commit()
            return await production.get_job(job_id)
        raise RuntimeError("isolated failure")
    monkeypatch.setattr("agent.db.production_workflow.run_job", fake_run)
    await production_batch.dispatch_batch(batch_id)
    assert (await production_batch.get_batch(batch_id))["status"] == "RUNNING"
    await database.execute("UPDATE production_job SET status='FAILED' WHERE id=?", (ids[1],))
    await database.commit()
    batch = await production_batch.reconcile_batch(batch_id)
    assert batch["status"] == "COMPLETED_WITH_ERRORS"
    assert [item["status"] for item in batch["items"]] == ["COMPLETED", "FAILED"]


async def test_run_all_ignores_client_filters_and_recovery_is_idempotent(database, monkeypatch):
    jobs = await make_jobs(3)
    await database.execute("UPDATE production_job SET status='COMPLETED' WHERE id=?", (jobs[2]["id"],))
    await database.commit()
    batch_id, _ = await production_batch.create_batch(job_ids=[], run_all=True, idempotency_key=str(uuid4()))
    assert [item["job_id"] for item in (await production_batch.get_batch(batch_id))["items"]] == [jobs[0]["id"], jobs[1]["id"]]
    calls = []
    async def fake_run(job_id):
        calls.append(job_id)
        return await production.get_job(job_id)
    monkeypatch.setattr("agent.db.production_workflow.run_job", fake_run)
    await production_batch.recover_batches()
    await production_batch.recover_batches()
    assert calls == [jobs[0]["id"], jobs[1]["id"]]
    assert (await (await database.execute("SELECT count(*) FROM request")).fetchone())[0] == 0
