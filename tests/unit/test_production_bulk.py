"""Custom Batch draft creation is atomic, idempotent, and never generates media."""
import asyncio
import io
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image

from agent.api.production import router
from agent.db import schema

PROJECT_ID = "20000000-0000-4000-8000-000000000001"

@pytest.fixture
async def database(tmp_path, monkeypatch):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "bulk-test.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    await schema.init_db()
    db = await schema.get_db()
    await db.execute("INSERT INTO project (id,name) VALUES (?,?)", (PROJECT_ID, "Bulk project"))
    await db.commit()
    yield db
    await schema.close_db()

@pytest.fixture
async def client(database):
    app = FastAPI(); app.include_router(router, prefix="/api")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client

def payload(count=3):
    return {"jobs": [{"client_row_id": str(uuid4()), "name": f"Video {i + 1}", "flowkit_project_id": PROJECT_ID,
        "orientation": "HORIZONTAL", "material": "realistic", "image_prompt": f"Image {i + 1}",
        "clips": [{"position": n + 1, "prompt": f"V{i + 1} clip {n + 1}"} for n in range((2, 3, 1, 5, 2)[i % 5])]}
        for i in range(count)]}

@pytest.mark.parametrize("count", [1, 2, 5, 20])
async def test_bulk_create_preserves_order_and_has_no_execution(client, database, count):
    body = payload(count)
    response = await client.post("/api/production/jobs/bulk", json=body, headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 201, response.text
    result = response.json()["jobs"]
    assert [row["client_row_id"] for row in result] == [row["client_row_id"] for row in body["jobs"]]
    assert [row["job"]["name"] for row in result] == [row["name"] for row in body["jobs"]]
    assert all(row["job"]["status"] == "DRAFT" for row in result)
    assert [len(row["job"]["clips"]) for row in result] == [len(row["clips"]) for row in body["jobs"]]
    for table in ("production_attempt", "production_asset", "production_batch", "video", "scene", "request"):
        assert (await (await database.execute(f"SELECT count(*) FROM {table}")).fetchone())[0] == 0

async def test_bulk_retry_is_idempotent_and_new_key_is_new_submission(client, database):
    body, key = payload(2), str(uuid4())
    first = await client.post("/api/production/jobs/bulk", json=body, headers={"Idempotency-Key": key})
    retry = await client.post("/api/production/jobs/bulk", json=body, headers={"Idempotency-Key": key})
    fresh = await client.post("/api/production/jobs/bulk", json=body, headers={"Idempotency-Key": str(uuid4())})
    assert first.status_code == 201 and retry.status_code == 200 and fresh.status_code == 201
    assert retry.json() == first.json()
    assert (await (await database.execute("SELECT count(*) FROM production_job")).fetchone())[0] == 4

@pytest.mark.parametrize("mutation", [
    lambda body: body["jobs"][1].update(image_prompt=" "),
    lambda body: body["jobs"][1].update(clips=[]),
    lambda body: body["jobs"][1].update(clips=[{"position": i + 1, "prompt": "x"} for i in range(6)]),
    lambda body: body["jobs"][1].update(status="COMPLETED"),
    lambda body: body["jobs"][1].update(references=[{"position": 1, "local_path": "../../../etc/passwd"}]),
])
async def test_one_invalid_row_creates_zero(client, database, mutation):
    body = payload(3); mutation(body)
    response = await client.post("/api/production/jobs/bulk", json=body, headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 422
    assert (await (await database.execute("SELECT count(*) FROM production_job")).fetchone())[0] == 0

async def test_custom_preset_snapshot_overrides_kol_ownership_and_no_generation(client, database, tmp_path, monkeypatch):
    import agent.config
    import agent.services.production_assets as production_assets
    monkeypatch.setattr(agent.config, "OUTPUT_DIR", tmp_path / "output")
    # production_assets binds OUTPUT_DIR at import; patch it too so no fixture
    # byte ever lands in the real runtime output root.
    monkeypatch.setattr(production_assets, "OUTPUT_DIR", tmp_path / "output")
    preset_body = {"name": "Task10E Acceptance", "orientation": "VERTICAL",
        "material": "realistic", "image_prompt": "Image A", "clip_count": 2, "clip_prompts": ["A1", "A2"], "kol_enabled": False}
    created = await client.post("/api/production/presets", json=preset_body, headers={"Idempotency-Key": str(uuid4())})
    assert created.status_code == 201, created.text
    preset = created.json()
    image = io.BytesIO(); Image.new("RGB", (16, 16), "red").save(image, "PNG")
    uploaded = await client.put(f"/api/production/presets/{preset['id']}/kol", files={"files": ("kol.png", image.getvalue(), "image/png")}, headers={"Idempotency-Key": str(uuid4())})
    assert uploaded.status_code == 200, uploaded.text
    enabled = await client.patch(f"/api/production/presets/{preset['id']}", json={"expected_updated_at": uploaded.json()["updated_at"], "kol_enabled": True})
    preset = enabled.json(); body = payload(3)
    for item in body["jobs"]:
        item.update(orientation="VERTICAL", image_prompt="Image A", clips=[{"position": 1, "prompt": "A1"}, {"position": 2, "prompt": "A2"}],
            preset_id=preset["id"], preset_name_at_creation=preset["name"], preset_kol_asset_id=preset["kol_asset"]["id"])
    body["jobs"][1]["image_prompt"] = "Image B"
    body["jobs"][2]["clips"][1]["prompt"] = "B2"
    key = str(uuid4()); first = await client.post("/api/production/jobs/bulk", json=body, headers={"Idempotency-Key": key})
    retry = await client.post("/api/production/jobs/bulk", json=body, headers={"Idempotency-Key": key})
    assert first.status_code == 201 and retry.status_code == 200 and retry.json() == first.json()
    jobs = [row["job"] for row in first.json()["jobs"]]
    assert [job["image_prompt"] for job in jobs] == ["Image A", "Image B", "Image A"]
    assert [clip["prompt"] for clip in jobs[2]["clips"]] == ["A1", "B2"]
    assert all(job["preset_id"] == preset["id"] and job["preset_name_at_creation"] == preset["name"] for job in jobs)
    kol_paths = []
    for job in jobs:
        kol = [ref for ref in job["references"] if ref["reference_role"] == "KOL"]
        assert len(kol) == 1 and kol[0]["metadata"]["preset_asset_id"] == preset["kol_asset"]["id"]
        kol_paths.append(Path(kol[0]["local_path"]))
    assert len(set(kol_paths)) == 3 and all(path.is_file() for path in kol_paths)
    changed = await client.patch(f"/api/production/presets/{preset['id']}", json={"expected_updated_at": preset["updated_at"], "image_prompt": "Image C", "clip_count": 2, "clip_prompts": ["C1", "C2"]})
    assert changed.status_code == 200
    persisted = [(await client.get(f"/api/production/jobs/{job['id']}" )).json() for job in jobs]
    assert [job["image_prompt"] for job in persisted] == ["Image A", "Image B", "Image A"]
    for table in ("production_attempt", "production_batch", "video", "scene", "request"):
        assert (await (await database.execute(f"SELECT count(*) FROM {table}")).fetchone())[0] == 0


async def test_bulk_requires_key_rejects_conflict_and_limit(client):
    body, key = payload(1), str(uuid4())
    assert (await client.post("/api/production/jobs/bulk", json=body)).status_code == 422
    assert (await client.post("/api/production/jobs/bulk", json=body, headers={"Idempotency-Key": key})).status_code == 201
    changed = payload(1); changed["jobs"] = body["jobs"]; changed["jobs"][0]["name"] = "Changed"
    assert (await client.post("/api/production/jobs/bulk", json=changed, headers={"Idempotency-Key": key})).status_code == 409
    assert (await client.post("/api/production/jobs/bulk", json={"jobs": payload(20)["jobs"] * 6}, headers={"Idempotency-Key": str(uuid4())})).status_code == 422
