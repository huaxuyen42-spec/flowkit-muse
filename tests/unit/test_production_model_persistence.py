"""Stage 2B.1: video_model_key persistence (create/update/duplicate/bulk/Auto Batch).

Video routing by the persisted key is Stage 2B.2 (test_production_model_execution).

Every test uses an isolated tmp_path SQLite file and output directory (fixtures
from test_production_input). No live generation and no runtime database.
"""
import json
import re
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import aiosqlite
import pytest

from agent.db import crud, production, production_input, schema
from agent.models.production import ProductionBulkCreate, ProductionInputBatchCreate
from agent.sdk.services import operations
from agent.services.production_orchestrator import ProductionOrchestrator
from agent.worker import processor
from tests.unit.test_production_input import (  # isolated fixtures
    PROJECT_ID, client, database, picture, plan,
)
from tests.unit.test_production_orchestrator import REFERENCE, FakeFlow, no_delay

LITE = "veo_3_1_i2v_lite"
LOW_PRIORITY = "veo_3_1_i2v_lite_low_priority"
OMNI = "abra_i2v_8s"
ROOT = Path(__file__).parents[2]


def job_body(**overrides):
    value = {"name": "Model job", "flowkit_project_id": PROJECT_ID, "orientation": "HORIZONTAL",
             "material": "realistic", "image_prompt": "A product on a desk",
             "clips": [{"position": 1, "prompt": "Pan left"}, {"position": 2, "prompt": "Zoom in"}]}
    value.update(overrides)
    return value


def bulk_body(*models):
    jobs = []
    for index, model in enumerate(models, 1):
        row = {"client_row_id": str(uuid4()), **job_body(name=f"Video {index}")}
        if model is not None:
            row["video_model_key"] = model
        jobs.append(row)
    return {"jobs": jobs}


async def create_job(client, **overrides):
    response = await client.post("/api/production/jobs", json=job_body(**overrides))
    assert response.status_code == 201, response.text
    return response.json()


async def raw_column(_database, table, row_id):
    # Through the live connection: a simulated restart closes the fixture's one.
    db = await schema.get_db()
    row = await (await db.execute(f"SELECT video_model_key FROM {table} WHERE id=?", (row_id,))).fetchone()
    return row[0]


async def materialized(client, batch, count=2):
    files = [("files", (f"ref-{n}.png", picture(color), "image/png"))
             for n, color in enumerate(("red", "blue", "green")[:count], 1)]
    uploaded = await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files=files)
    assert uploaded.status_code == 201, uploaded.text
    result = await client.post(f"/api/production/input-batches/{batch['id']}/materialize",
                               headers={"Idempotency-Key": str(uuid4())})
    assert result.status_code == 200, result.text
    return result.json()


# --- A / B / L: additive migration, legacy rows stay NULL ---------------------

async def test_additive_migration_keeps_legacy_rows_null_and_is_idempotent(tmp_path):
    db = await aiosqlite.connect(tmp_path / "legacy.db")
    await db.executescript("""
        CREATE TABLE production_asset (id TEXT PRIMARY KEY, kind TEXT, reference_role TEXT);
        CREATE TABLE production_job (
            id TEXT PRIMARY KEY, archived_at TEXT, created_at TEXT,
            status TEXT NOT NULL, current_stage TEXT NOT NULL);
        INSERT INTO production_job VALUES ('legacy-job',NULL,'now','DRAFT','DRAFT');
        CREATE TABLE production_input_batch (id TEXT PRIMARY KEY, name TEXT);
        INSERT INTO production_input_batch VALUES ('legacy-plan','Old plan');
    """)
    for _ in range(2):  # restart-safe: the second startup is a no-op
        await production.migrate(db)
        await production_input.migrate(db)
    for table in ("production_job", "production_input_batch"):
        columns = {row[1]: row for row in await (await db.execute(f"PRAGMA table_info({table})")).fetchall()}
        assert "video_model_key" in columns
        assert columns["video_model_key"][2] == "TEXT" and columns["video_model_key"][4] is None  # no default
        values = [row[0] for row in await (await db.execute(f"SELECT video_model_key FROM {table}")).fetchall()]
        assert values == [None]  # no backfill
    await db.close()


async def test_fresh_init_creates_column_and_legacy_insert_reads_null(client, database):
    for table in ("production_job", "production_input_batch"):
        assert "video_model_key" in {r[1] for r in await (await database.execute(f"PRAGMA table_info({table})")).fetchall()}
    job_id = str(uuid4())
    # Exactly how pre-2B.1 code inserted a job: no model column.
    await database.execute("INSERT INTO production_job (id,name,flowkit_project_id,orientation,material,image_prompt) "
                           "VALUES (?,?,?,?,?,?)", (job_id, "Legacy", PROJECT_ID, "HORIZONTAL", "realistic", "Old"))
    await database.commit()
    response = await client.get(f"/api/production/jobs/{job_id}")
    assert response.status_code == 200 and response.json()["video_model_key"] is None
    listed = {job["id"]: job for job in (await client.get("/api/production/jobs")).json()}
    assert listed[job_id]["video_model_key"] is None
    duplicate = (await client.post(f"/api/production/jobs/{job_id}/duplicate")).json()
    assert duplicate["video_model_key"] is None
    assert await raw_column(database, "production_job", duplicate["id"]) is None
    count = (await (await database.execute(
        "SELECT count(*) FROM production_job WHERE video_model_key IS NOT NULL")).fetchone())[0]
    assert count == 0


# --- C / D / K: single job create, read, list, reopen -------------------------

@pytest.mark.parametrize("model", [LITE, OMNI, LOW_PRIORITY])
async def test_create_get_list_and_reopen_preserve_model(client, database, model):
    job = await create_job(client, video_model_key=model)
    assert job["video_model_key"] == model
    assert (await client.get(f"/api/production/jobs/{job['id']}")).json() == job
    assert next(j for j in (await client.get("/api/production/jobs")).json() if j["id"] == job["id"])["video_model_key"] == model
    assert await raw_column(database, "production_job", job["id"]) == model
    await schema.close_db(); await schema.init_db()
    assert (await client.get(f"/api/production/jobs/{job['id']}")).json()["video_model_key"] == model


async def test_create_without_model_stores_null_not_a_default(client, database):
    job = await create_job(client)
    assert job["video_model_key"] is None
    assert await raw_column(database, "production_job", job["id"]) is None


@pytest.mark.parametrize("bad", ["", "   ", "Veo Lite", "../x", "a" * 129, 7])
async def test_malformed_model_keys_are_rejected(client, database, bad):
    assert (await client.post("/api/production/jobs", json=job_body(video_model_key=bad))).status_code == 422


# --- E: draft update ----------------------------------------------------------

async def test_draft_update_changes_preserves_and_clears_model(client, database):
    job = await create_job(client, video_model_key=LITE)
    changed = await client.patch(f"/api/production/jobs/{job['id']}", json={"video_model_key": OMNI})
    assert changed.status_code == 200 and changed.json()["video_model_key"] == OMNI
    untouched = await client.patch(f"/api/production/jobs/{job['id']}", json={"name": "Renamed"})
    assert untouched.json()["video_model_key"] == OMNI
    cleared = await client.patch(f"/api/production/jobs/{job['id']}", json={"video_model_key": None})
    assert cleared.json()["video_model_key"] is None
    assert await raw_column(database, "production_job", job["id"]) is None
    assert (await client.patch(f"/api/production/jobs/{job['id']}", json={"video_model_key": ""})).status_code == 422


async def test_non_draft_job_model_cannot_be_edited(client, database):
    job = await create_job(client, video_model_key=LITE)
    await database.execute("UPDATE production_job SET status='COMPLETED' WHERE id=?", (job["id"],))
    await database.commit()
    # Existing guard: only an active draft can be edited (409).
    assert (await client.patch(f"/api/production/jobs/{job['id']}", json={"video_model_key": OMNI})).status_code == 409
    assert await raw_column(database, "production_job", job["id"]) == LITE


# --- F: duplicate -------------------------------------------------------------

@pytest.mark.parametrize("model", [LITE, OMNI, None])
async def test_duplicate_copies_model_exactly(client, database, model):
    job = await create_job(client, video_model_key=model)
    duplicate = await client.post(f"/api/production/jobs/{job['id']}/duplicate")
    assert duplicate.status_code == 201, duplicate.text
    assert duplicate.json()["id"] != job["id"]
    assert duplicate.json()["video_model_key"] == model
    assert await raw_column(database, "production_job", duplicate.json()["id"]) == model


# --- G: bulk with independent values ------------------------------------------

async def test_bulk_jobs_keep_independent_models(client, database):
    body = bulk_body(LITE, OMNI, None)
    response = await client.post("/api/production/jobs/bulk", json=body, headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 201, response.text
    rows = response.json()["jobs"]
    assert [row["job"]["video_model_key"] for row in rows] == [LITE, OMNI, None]
    for row, expected in zip(rows, (LITE, OMNI, None)):
        assert await raw_column(database, "production_job", row["job"]["id"]) == expected
        assert (await client.get(f"/api/production/jobs/{row['job']['id']}")).json()["video_model_key"] == expected


# --- H / I / J / K: Auto Batch ------------------------------------------------

async def test_auto_plan_save_update_reload_restart_and_materialize(client, database):
    created = await client.post("/api/production/input-batches", json=plan(kol_enabled=False, video_model_key=LITE),
                                headers={"Idempotency-Key": str(uuid4())})
    assert created.status_code == 201, created.text
    batch = created.json()
    assert batch["video_model_key"] == LITE
    changed = await client.patch(f"/api/production/input-batches/{batch['id']}",
                                 json={"expected_updated_at": batch["updated_at"], "video_model_key": OMNI})
    assert changed.status_code == 200 and changed.json()["video_model_key"] == OMNI
    await schema.close_db(); await schema.init_db()
    reloaded = (await client.get(f"/api/production/input-batches/{batch['id']}")).json()
    assert reloaded["video_model_key"] == OMNI
    assert next(b for b in (await client.get("/api/production/input-batches")).json() if b["id"] == batch["id"])["video_model_key"] == OMNI
    value = await materialized(client, reloaded, count=3)
    assert len(value["jobs"]) == 3
    assert [job["video_model_key"] for job in value["jobs"]] == [OMNI] * 3
    # A job edit is a per-job snapshot; it never writes back to the frozen plan.
    first = value["jobs"][0]["id"]
    assert (await client.patch(f"/api/production/jobs/{first}", json={"video_model_key": LITE})).json()["video_model_key"] == LITE
    assert await raw_column(database, "production_input_batch", batch["id"]) == OMNI
    assert [await raw_column(database, "production_job", j["id"]) for j in value["jobs"][1:]] == [OMNI, OMNI]


async def test_auto_plan_without_model_materializes_null(client, database):
    created = await client.post("/api/production/input-batches", json=plan(kol_enabled=False),
                                headers={"Idempotency-Key": str(uuid4())})
    batch = created.json()
    assert batch["video_model_key"] is None
    value = await materialized(client, batch)
    assert [job["video_model_key"] for job in value["jobs"]] == [None, None]


async def test_legacy_auto_plan_row_remains_compatible(client, database):
    batch_id = str(uuid4())
    # Exactly how pre-2B.1 code stored a plan: no model column.
    await database.execute("""INSERT INTO production_input_batch
        (id,idempotency_key,request_fingerprint,name,flowkit_project_id,orientation,material,image_prompt,clip_prompts,kol_enabled)
        VALUES (?,?,?,?,?,?,?,?,?,?)""", (batch_id, str(uuid4()), "{}", "Legacy plan", PROJECT_ID, "HORIZONTAL",
        "realistic", "Old image prompt", json.dumps(["Pan"]), 0))
    await database.commit()
    detail = (await client.get(f"/api/production/input-batches/{batch_id}")).json()
    assert detail["video_model_key"] is None
    value = await materialized(client, detail)
    assert [job["video_model_key"] for job in value["jobs"]] == [None, None]


# --- M: idempotency identity and legacy fingerprint compatibility ---------------

def legacy_bulk_fingerprint(body):
    """What pre-2B.1 create_jobs_bulk computed: the dump had no model field."""
    dumped = ProductionBulkCreate(**body).model_dump(mode="json")
    for job in dumped["jobs"]:
        assert job.pop("video_model_key") is None
    return json.dumps(dumped, sort_keys=True, separators=(",", ":"))


async def test_bulk_different_models_never_alias(client, database):
    key = str(uuid4())
    body = bulk_body(LITE)
    first = await client.post("/api/production/jobs/bulk", json=body, headers={"Idempotency-Key": key})
    assert first.status_code == 201
    replay = await client.post("/api/production/jobs/bulk", json=body, headers={"Idempotency-Key": key})
    assert replay.status_code == 200 and replay.json() == first.json()
    other = json.loads(json.dumps(body)); other["jobs"][0]["video_model_key"] = OMNI
    assert (await client.post("/api/production/jobs/bulk", json=other, headers={"Idempotency-Key": key})).status_code == 409
    unset = json.loads(json.dumps(body)); del unset["jobs"][0]["video_model_key"]
    assert (await client.post("/api/production/jobs/bulk", json=unset, headers={"Idempotency-Key": key})).status_code == 409
    assert (await (await database.execute("SELECT count(*) FROM production_job")).fetchone())[0] == 1


async def test_bulk_pre_upgrade_receipt_still_replays(client, database):
    body = bulk_body(None, None)
    key = str(uuid4())
    legacy_result = {"jobs": [{"client_row_id": row["client_row_id"], "job": {"id": "pre-upgrade"}} for row in body["jobs"]]}
    await database.execute("INSERT INTO production_bulk_receipt (idempotency_key,request_fingerprint,result) VALUES (?,?,?)",
                           (key, legacy_bulk_fingerprint(body), json.dumps(legacy_result)))
    await database.commit()
    retry = await client.post("/api/production/jobs/bulk", json=body, headers={"Idempotency-Key": key})
    assert retry.status_code == 200, retry.text
    assert retry.json() == legacy_result
    fresh_key = str(uuid4())
    assert (await client.post("/api/production/jobs/bulk", json=body, headers={"Idempotency-Key": fresh_key})).status_code == 201
    stored = await (await database.execute("SELECT request_fingerprint FROM production_bulk_receipt WHERE idempotency_key=?",
                                           (fresh_key,))).fetchone()
    assert stored[0] == legacy_bulk_fingerprint(body)


async def test_auto_plan_different_models_never_alias_and_legacy_fingerprint_is_stable(client, database):
    key = str(uuid4())
    first = await client.post("/api/production/input-batches", json=plan(video_model_key=LITE), headers={"Idempotency-Key": key})
    assert first.status_code == 201
    replay = await client.post("/api/production/input-batches", json=plan(video_model_key=LITE), headers={"Idempotency-Key": key})
    assert replay.status_code == 200 and replay.json()["id"] == first.json()["id"]
    for other in (plan(video_model_key=OMNI), plan()):
        assert (await client.post("/api/production/input-batches", json=other, headers={"Idempotency-Key": key})).status_code == 409
    unset_key = str(uuid4())
    unset = await client.post("/api/production/input-batches", json=plan(), headers={"Idempotency-Key": unset_key})
    stored = await (await database.execute("SELECT request_fingerprint FROM production_input_batch WHERE id=?",
                                           (unset.json()["id"],))).fetchone()
    values = ProductionInputBatchCreate(**plan()).model_dump(mode="json")
    preset_kol = values.pop("preset_kol_asset_id")
    assert values.pop("video_model_key") is None
    assert stored[0] == production_input._canonical({**values, "preset_kol_asset_id": preset_kol})


# --- N: only the Stage 2B.2 seam reads the persisted model ------------------------
# Stage 2B.2 routes video through production_workflow -> worker processor ->
# Operations -> FlowClient (see test_production_model_execution). Every other
# generation layer must still never read the persisted key.

ROUTING_SEAM = {"agent/db/production_workflow.py", "agent/worker/processor.py",
                "agent/sdk/services/operations.py", "agent/services/flow_client.py"}
GENERATION_FILES = [
    "agent/services/flow_batch.py", "agent/services/omni_flash.py",
    "agent/services/production_orchestrator.py",
    "agent/services/production_references.py", "agent/services/production_finalize.py",
    "agent/db/production_batch.py", "agent/api/flow.py",
    *sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "agent/worker").glob("*.py")
            if p.relative_to(ROOT).as_posix() not in ROUTING_SEAM),
    *sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "extension").rglob("*.js")),
]


@pytest.mark.parametrize("path", GENERATION_FILES)
def test_generation_layers_never_read_persisted_model(path):
    assert "video_model_key" not in (ROOT / path).read_text(encoding="utf-8")


@pytest.fixture
async def flow_setup(client, monkeypatch):
    monkeypatch.setattr(crud, "_db_lock", schema._db_lock)
    monkeypatch.setattr("agent.services.production_finalize.finalize_job", AsyncMock())
    flow = FakeFlow()
    monkeypatch.setattr(operations, "_ops", operations.OperationService(flow, None))
    monkeypatch.setattr(operations, "VIDEO_POLL_INTERVAL", 0)
    return client, flow, ProductionOrchestrator(flow, rate_limiter=no_delay)


async def generate_clips(flow_setup, model):
    client, flow, runner = flow_setup
    job = await create_job(client, video_model_key=model, references=[{"position": 1, "flow_media_id": REFERENCE}])
    images, videos = len(flow.images), len(flow.videos)

    async def pending():
        video_id = (await production.get_job(job["id"]))["flowkit_video_id"]
        for req in await crud.list_requests(video_id=video_id):
            if req["status"] == "PENDING":
                await processor._process_one(req)

    async def run():
        assert (await client.post(f"/api/production/jobs/{job['id']}/run")).status_code == 202

    await run(); await runner.tick(); await pending(); await runner.tick()
    await run(); await runner.tick(); await pending(); await runner.tick()
    return flow.images[images:], flow.videos[videos:]


UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def shape(calls):
    """Request kwargs with per-job identifiers masked; everything else verbatim."""
    return [{k: ("<id>" if isinstance(v, str) and UUID_RE.match(v) else v) for k, v in call.items()} for call in calls]


async def test_stored_model_never_changes_image_requests(flow_setup):
    # Video routing by model is Stage 2B.2 and asserted in test_production_model_execution.
    baseline_images, baseline_videos = await generate_clips(flow_setup, None)
    omni_images, omni_videos = await generate_clips(flow_setup, OMNI)
    lite_images, lite_videos = await generate_clips(flow_setup, LITE)
    assert len(baseline_videos) == len(omni_videos) == len(lite_videos) == 2 and len(baseline_images) == 1
    assert shape(omni_images) == shape(baseline_images) == shape(lite_images)
    for call in omni_images + lite_images:
        assert not {"video_model_key", "model_family", "model", "duration_s"} & set(call)
        assert OMNI not in json.dumps(call, default=str) and LITE not in json.dumps(call, default=str)
