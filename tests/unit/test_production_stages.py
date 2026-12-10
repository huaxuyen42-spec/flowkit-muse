"""Task 09D staged execution tests. All Flow generation is mocked."""
import aiosqlite

from agent.db import production, production_batch, production_workflow as workflow, schema
from tests.unit.test_production import database, client
from tests.unit.test_production_orchestrator import (
    setup, draft, process_pending, requests,
)


async def test_image_and_clip_boundaries_are_durable_and_monotonic(setup):
    client, flow, runner = setup
    job = await draft(client, count=2)

    await workflow.run_job(job["id"], "IMAGE")
    await runner.tick()
    await process_pending(job)
    await runner.tick()

    image_ready = await production.get_job(job["id"])
    assert image_ready["execution_target"] == "IMAGE"
    assert image_ready["boundary_state"] == "IMAGE_READY"
    assert image_ready["status"] == "DRAFT"
    assert image_ready["generated_image"]["status"] == "COMPLETED"
    assert not [r for r in await requests(job) if r["type"] == "GENERATE_VIDEO"]

    await workflow.run_job(job["id"], "CLIPS")
    await runner.tick()
    await process_pending(job)
    await runner.tick()

    clips_ready = await production.get_job(job["id"])
    assert clips_ready["execution_target"] == "CLIPS"
    assert clips_ready["boundary_state"] == "CLIPS_READY"
    assert clips_ready["status"] == "DRAFT"
    assert all(clip["status"] == "COMPLETED" for clip in clips_ready["clips"])
    assert clips_ready["final_video"] is None

    # Lower-target retries cannot move the persisted target backwards or duplicate work.
    before = len(await requests(job))
    await workflow.run_job(job["id"], "IMAGE")
    await runner.tick()
    assert (await production.get_job(job["id"]))["execution_target"] == "CLIPS"
    assert len(await requests(job)) == before


async def test_image_only_from_fresh_default_final_job_never_queues_clips_or_finalization(setup):
    _, _, runner = setup
    job = await draft(setup[0], count=2)
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute("UPDATE production_job SET execution_target='FINAL' WHERE id=?", (job["id"],))
        await db.commit()
    assert (await production.get_job(job["id"]))["execution_target"] == "FINAL"

    started = await workflow.run_job(job["id"], "IMAGE")
    assert started["execution_target"] == "IMAGE"
    await runner.tick()
    await process_pending(job)
    await runner.tick()
    await runner.tick()

    saved = await production.get_job(job["id"])
    assert saved["status"] == "DRAFT"
    assert saved["boundary_state"] == "IMAGE_READY"
    assert saved["current_stage"] == "GENERATING_IMAGE"
    assert [r["type"] for r in await requests(job)] == ["GENERATE_IMAGE"]
    assert saved["final_video"] is None


async def test_explicit_final_target_from_fresh_job_runs_full_pipeline(setup):
    _, _, runner = setup
    job = await draft(setup[0], count=2)

    await workflow.run_job(job["id"], "FINAL")
    await runner.tick()
    await process_pending(job)
    await runner.tick()

    after_image = await production.get_job(job["id"])
    assert after_image["execution_target"] == "FINAL"
    assert after_image["status"] == "GENERATING_CLIPS"
    assert after_image["boundary_state"] is None
    assert [r["type"] for r in await requests(job)].count("GENERATE_VIDEO") == 2

    await process_pending(job)
    await runner.tick()
    finalizing = await production.get_job(job["id"])
    assert finalizing["status"] == finalizing["current_stage"] == "FINALIZING"


async def test_legacy_run_endpoint_still_raises_target_to_final(setup):
    client, _, _ = setup
    job = await draft(client, count=1)
    response = await client.post(f'/api/production/jobs/{job["id"]}/run')
    assert response.status_code == 202
    assert response.json()["execution_target"] == "FINAL"


async def test_additive_target_migration_defaults_existing_rows_to_final(tmp_path):
    path = tmp_path / "legacy.db"
    db = await aiosqlite.connect(path)
    db.row_factory = aiosqlite.Row
    await db.executescript("""
        PRAGMA foreign_keys=ON;
        CREATE TABLE production_asset (id TEXT PRIMARY KEY, kind TEXT, reference_role TEXT);
        CREATE TABLE production_job (
            id TEXT PRIMARY KEY, archived_at TEXT, created_at TEXT,
            status TEXT NOT NULL, current_stage TEXT NOT NULL
        );
        INSERT INTO production_job VALUES ('legacy-job',NULL,'now','DRAFT','DRAFT');
        CREATE TABLE production_batch (
            id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE,
            source TEXT NOT NULL, request_fingerprint TEXT NOT NULL,
            created_at TEXT, started_at TEXT, completed_at TEXT
        );
        INSERT INTO production_batch VALUES ('legacy-batch','legacy-key','SELECTED','{}','now',NULL,NULL);
        CREATE TABLE production_input_batch (id TEXT PRIMARY KEY);
    """)
    await production.migrate(db)
    await production_batch.migrate(db)

    job = await (await db.execute("SELECT execution_target,boundary_state FROM production_job")).fetchone()
    batch = await (await db.execute("SELECT target,input_batch_id FROM production_batch")).fetchone()
    indexes = {row[1] for row in await (await db.execute("PRAGMA index_list(production_batch)")).fetchall()}
    assert tuple(job) == ("FINAL", None)
    assert tuple(batch) == ("FINAL", None)
    assert "production_batch_input" in indexes
    await db.close()
