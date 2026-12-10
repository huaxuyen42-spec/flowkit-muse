"""Production foundation tests use isolated SQLite files and no media services."""
import asyncio
import sqlite3
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from agent.api.production import router
from agent.db import production, schema
from agent.models.production import ProductionAssetCreate, ProductionAttemptCreate, ProductionJobCreate

PROJECT_ID = "10000000-0000-4000-8000-000000000001"


@pytest.fixture
async def database(tmp_path, monkeypatch):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "production-test.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    await schema.init_db()
    db = await schema.get_db()
    await db.execute("INSERT INTO project (id, name) VALUES (?, ?)", (PROJECT_ID, "Existing project"))
    await db.commit()
    yield db
    await schema.close_db()


@pytest.fixture
async def client(database):
    app = FastAPI()
    app.include_router(router, prefix="/api")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


def payload(count=2):
    return {
        "name": "Production test", "flowkit_project_id": PROJECT_ID,
        "orientation": "LANDSCAPE", "material": "realistic",
        "image_prompt": "A cat sitting at a wooden desk",
        "clips": [{"position": n, "prompt": f"Camera movement {n}"} for n in range(count, 0, -1)],
    }


@pytest.mark.parametrize("count", [1, 2, 5])
async def test_create_order_and_get(client, database, count):
    response = await client.post("/api/production/jobs", json=payload(count))
    assert response.status_code == 201, response.text
    job = response.json()
    assert len(job["clips"]) == count
    assert [clip["position"] for clip in job["clips"]] == list(range(1, count + 1))
    assert [clip["prompt"] for clip in job["clips"]] == [f"Camera movement {n}" for n in range(1, count + 1)]
    assert job["orientation"] == "HORIZONTAL"
    assert job["status"] == job["current_stage"] == "DRAFT"
    assert job["flowkit_video_id"] is None
    assert job["generated_image"] is job["final_video"] is None
    assert all(clip["status"] == "PENDING" and clip["current_request_id"] is None for clip in job["clips"])
    assert (await client.get(f'/api/production/jobs/{job["id"]}')).json() == job
    for table in ("video", "scene", "request"):
        assert (await (await database.execute(f"SELECT count(*) FROM {table}")).fetchone())[0] == 0


@pytest.mark.parametrize("patch", [
    {"clips": []},
    {"clips": [{"position": 1, "prompt": "A"}, {"position": 1, "prompt": "B"}]},
    {"clips": [{"position": 0, "prompt": "A"}]},
    {"clips": [{"position": -1, "prompt": "A"}]},
    {"clips": [{"position": True, "prompt": "A"}]},
    {"clips": [{"position": 1.5, "prompt": "A"}]},
    {"clips": [{"position": 1, "prompt": "  "}]},
    {"image_prompt": "  "},
    {"name": ""},
    {"orientation": "SQUARE"},
    {"material": "unavailable_material"},
    {"flowkit_project_id": str(uuid4())},
    {"flowkit_project_id": "not-a-uuid"},
    {"references": [{"position": 1}, {"position": 1}]},
    {"references": [{"position": 1, "flow_media_id": "CAMSinvalid"}]},
    {"status": "COMPLETED"},
])
async def test_invalid_create_is_atomic(client, database, patch):
    body = payload()
    body.update(patch)
    response = await client.post("/api/production/jobs", json=body)
    assert response.status_code == 422, response.text
    for table in ("production_job", "production_clip", "production_asset"):
        assert (await (await database.execute(f"SELECT count(*) FROM {table}")).fetchone())[0] == 0


async def test_missing_image_prompt(client):
    body = payload()
    del body["image_prompt"]
    assert (await client.post("/api/production/jobs", json=body)).status_code == 422


@pytest.mark.parametrize("status", ["ARCHIVED", "DELETED"])
async def test_inactive_project_rejected(client, database, status):
    await database.execute("UPDATE project SET status = ? WHERE id = ?", (status, PROJECT_ID))
    await database.commit()
    response = await client.post("/api/production/jobs", json=payload())
    assert response.status_code == 422
    assert response.json()["detail"] == "Choose an existing active FlowKit project."


async def test_missing_job(client):
    response = await client.get(f"/api/production/jobs/{uuid4()}")
    assert response.status_code == 404
    assert response.json() == {"detail": "Production job not found."}


async def test_list_filters_and_pagination(client):
    first = (await client.post("/api/production/jobs", json=payload(2))).json()
    second = (await client.post("/api/production/jobs", json=payload(5))).json()
    assert [j["id"] for j in (await client.get("/api/production/jobs")).json()] == [second["id"], first["id"]]
    assert (await client.get("/api/production/jobs?status=DRAFT&limit=1&offset=1")).json() == [first]
    assert (await client.get("/api/production/jobs?status=COMPLETED")).json() == []
    assert (await client.get("/api/production/jobs?limit=101")).status_code == 422
    assert (await client.get("/api/production/jobs?status=INVALID")).status_code == 422


async def test_daily_management_search_update_duplicate_archive_delete(client, database, tmp_path, monkeypatch):
    from agent import config
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path / "output")
    import agent.services.production_assets as assets
    monkeypatch.setattr(assets, "OUTPUT_DIR", tmp_path / "output")
    job = (await client.post("/api/production/jobs", json=payload())).json()
    assert [j["id"] for j in (await client.get("/api/production/jobs?search=wooden")).json()] == [job["id"]]
    changed = (await client.patch(f"/api/production/jobs/{job['id']}", json={"name": "Edited", "clips": [{"position": 1, "prompt": "Only"}]})).json()
    assert changed["name"] == "Edited" and [c["prompt"] for c in changed["clips"]] == ["Only"]
    duplicate = (await client.post(f"/api/production/jobs/{job['id']}/duplicate")).json()
    assert duplicate["status"] == "DRAFT" and duplicate["clips"][0]["prompt"] == "Only"
    assert not duplicate["attempts"] and not duplicate["assets"]
    assert (await client.delete(f"/api/production/jobs/{duplicate['id']}")).status_code == 204
    assert (await client.get(f"/api/production/jobs/{duplicate['id']}")).status_code == 404
    await database.execute("UPDATE production_job SET status='COMPLETED', current_stage='FINALIZING' WHERE id=?", (job["id"],))
    await database.commit()
    archived = (await client.post(f"/api/production/jobs/{job['id']}/archive")).json()
    assert archived["archived_at"] and (await client.get("/api/production/jobs?status=ARCHIVED")).json()[0]["id"] == job["id"]
    restored = (await client.delete(f"/api/production/jobs/{job['id']}/archive")).json()
    assert restored["archived_at"] is None


async def test_create_rejects_more_than_five_but_legacy_loads(client, database):
    assert (await client.post("/api/production/jobs", json=payload(6))).status_code == 422
    job = (await client.post("/api/production/jobs", json=payload(5))).json()
    await database.execute("INSERT INTO production_clip (id,job_id,position,prompt) VALUES (?,?,6,'Legacy')", (str(uuid4()), job['id']))
    await database.commit()
    assert len((await client.get(f"/api/production/jobs/{job['id']}")).json()["clips"]) == 6


async def test_assets_attempt_history_and_reopen(client, database):
    media_id = str(uuid4())
    body = payload()
    body["references"] = [
        {"position": 2, "local_path": "reference/two.png"},
        {"position": 1, "flow_media_id": media_id, "remote_url": "https://example.com/reference.png",
         "metadata": {"label": "Mèo", "dimensions": [1280, 720]}},
    ]
    job = (await client.post("/api/production/jobs", json=body)).json()
    assert [asset["position"] for asset in job["references"]] == [1, 2]
    generated = await production.create_asset(job["id"], ProductionAssetCreate(
        kind="GENERATED_IMAGE", flow_media_id=media_id, status="COMPLETED", local_path="generated/image.png"))
    clip = await production.create_asset(job["id"], ProductionAssetCreate(
        kind="CLIP", clip_id=job["clips"][0]["id"], local_path="clips/01.mp4", status="COMPLETED"))
    final = await production.create_asset(job["id"], ProductionAssetCreate(
        kind="FINAL_VIDEO", local_path="final/final.mp4", status="COMPLETED", metadata={"duration": 16.04}))
    request_id = str(uuid4())
    await database.execute("INSERT INTO request (id, project_id, type, status) VALUES (?, ?, 'GENERATE_VIDEO', 'COMPLETED')",
                           (request_id, PROJECT_ID))
    # Select current outputs without implementing an execution/state engine.
    await database.execute("UPDATE production_job SET generated_image_asset_id = ?, final_video_asset_id = ? WHERE id = ?",
                           (generated["id"], final["id"], job["id"]))
    await database.execute("UPDATE production_clip SET output_asset_id = ? WHERE id = ?", (clip["id"], job["clips"][0]["id"]))
    await database.commit()
    failed = await production.create_attempt(job["id"], ProductionAttemptCreate(
        stage="GENERATING_CLIPS", clip_id=job["clips"][0]["id"], status="FAILED", error="Connection interrupted"))
    completed = await production.create_attempt(job["id"], ProductionAttemptCreate(
        stage="GENERATING_CLIPS", clip_id=job["clips"][0]["id"], status="COMPLETED",
        request_id=request_id, external_operation_id="operations/test-1", output_asset_id=clip["id"]))
    assert (failed["attempt_number"], completed["attempt_number"]) == (1, 2)
    for stage in ("PREPARING", "GENERATING_IMAGE", "FINALIZING"):
        await production.create_attempt(job["id"], ProductionAttemptCreate(stage=stage, status="COMPLETED"))
    before = (await client.get(f'/api/production/jobs/{job["id"]}')).json()
    await schema.close_db()
    await schema.init_db()
    await schema.init_db()
    after = (await client.get(f'/api/production/jobs/{job["id"]}')).json()
    assert after == before
    assert after["generated_image"] == generated
    assert after["clips"][0]["output_video"] == clip
    assert after["final_video"] == final
    assert after["attempts"][0]["error"] == "Connection interrupted"
    assert after["attempts"][1]["request_id"] == request_id
    assert after["references"][0]["metadata"]["label"] == "Mèo"


async def test_cross_job_links_rejected(client):
    first = (await client.post("/api/production/jobs", json=payload())).json()
    second = (await client.post("/api/production/jobs", json=payload())).json()
    with pytest.raises(production.ProductionValidationError):
        await production.create_asset(first["id"], ProductionAssetCreate(kind="CLIP", clip_id=second["clips"][0]["id"]))
    with pytest.raises(production.ProductionValidationError):
        await production.create_attempt(first["id"], ProductionAttemptCreate(stage="GENERATING_CLIPS", clip_id=second["clips"][0]["id"]))
    asset = await production.create_asset(second["id"], ProductionAssetCreate(kind="GENERATED_IMAGE"))
    with pytest.raises(production.ProductionValidationError):
        await production.create_attempt(first["id"], ProductionAttemptCreate(stage="GENERATING_IMAGE", output_asset_id=asset["id"]))
    with pytest.raises(production.ProductionValidationError):
        await production.create_attempt(first["id"], ProductionAttemptCreate(stage="GENERATING_IMAGE", request_id=uuid4()))
    job = await production.get_job(first["id"])
    assert job["assets"] == job["attempts"] == []


async def test_sql_constraints_and_rollback(client, database):
    job = (await client.post("/api/production/jobs", json=payload())).json()
    with pytest.raises(sqlite3.IntegrityError):
        await database.execute("INSERT INTO production_clip (id, job_id, position, prompt) VALUES (?, ?, 1, 'Duplicate')", (str(uuid4()), job["id"]))
    await database.rollback()
    # Failure after the parent/children inserts must roll the entire create back.
    await database.execute("CREATE TRIGGER fail_reference BEFORE INSERT ON production_asset BEGIN SELECT RAISE(ABORT, 'test failure'); END")
    await database.commit()
    body = payload()
    body["references"] = [{"position": 1, "local_path": "test.png"}]
    with pytest.raises(sqlite3.IntegrityError):
        await production.create_job(ProductionJobCreate(**body))
    assert len(await production.list_jobs()) == 1
    assert len((await production.get_job(job["id"]))["clips"]) == 2


async def test_concurrent_attempt_numbers(client):
    job = (await client.post("/api/production/jobs", json=payload())).json()
    attempts = await asyncio.gather(*[
        production.create_attempt(job["id"], ProductionAttemptCreate(stage="GENERATING_IMAGE")) for _ in range(5)
    ])
    assert sorted(a["attempt_number"] for a in attempts) == [1, 2, 3, 4, 5]


async def test_additive_migration_preserves_legacy_rows(tmp_path, monkeypatch):
    await schema.close_db()
    path = tmp_path / "legacy.db"
    monkeypatch.setattr(schema, "DB_PATH", path)
    with sqlite3.connect(path) as db:
        db.executescript(schema.SCHEMA)
        db.execute("INSERT INTO project (id, name) VALUES (?, 'Keep this project')", (PROJECT_ID,))
        db.execute("INSERT INTO video (id, project_id, title) VALUES ('v', ?, 'Keep video')", (PROJECT_ID,))
        db.execute("INSERT INTO scene (id, video_id, prompt) VALUES ('s', 'v', 'Keep prompt')")
        db.execute("INSERT INTO request (id, project_id, video_id, scene_id, type, status, output_url) VALUES ('r', ?, 'v', 's', 'GENERATE_VIDEO', 'COMPLETED', 'https://example.com/video.mp4')", (PROJECT_ID,))
        db.commit()
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        before = {t: db.execute(f'SELECT * FROM "{t}" ORDER BY rowid').fetchall() for t in tables}
    await schema.init_db()
    await schema.init_db()
    with sqlite3.connect(path) as db:
        after = {t: db.execute(f'SELECT * FROM "{t}" ORDER BY rowid').fetchall() for t in tables}
        # Existing legacy migrations can add columns; original column values stay identical.
        for table in tables:
            assert [row[:len(old)] for row, old in zip(after[table], before[table])] == before[table]
            assert len(after[table]) == len(before[table])
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        production_tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'production_%'")}
        assert {"production_job", "production_clip", "production_asset", "production_attempt",
                "production_bulk_receipt", "production_batch", "production_batch_item",
                "production_input_batch", "production_input_batch_item", "production_input_asset",
                "production_preset", "production_preset_asset", "production_preset_receipt"} <= production_tables


async def test_custom_material_and_portrait(client, database):
    await database.execute("INSERT INTO material (id, name, style_instruction) VALUES ('test_custom', 'Test', 'Test style')")
    await database.commit()
    body = payload(1)
    body.update(material="test_custom", orientation="PORTRAIT")
    response = await client.post("/api/production/jobs", json=body)
    assert response.status_code == 201
    assert response.json()["orientation"] == "VERTICAL"


def test_production_routes_registered_on_real_app():
    from agent.main import app
    # Inspect OpenAPI because current FastAPI may use nested router wrappers.
    paths = app.openapi()["paths"]
    assert set(paths["/api/production/jobs"]) == {"get", "post"}
    assert set(paths["/api/production/jobs/{job_id}"]) == {"get", "patch", "delete"}
    assert set(paths["/api/production/jobs/{job_id}/duplicate"]) == {"post"}
    assert set(paths["/api/production/jobs/{job_id}/archive"]) == {"post", "delete"}
    assert set(paths["/api/production/jobs/{job_id}/run"]) == {"post"}
