"""Task 11C non-destructive inventory and dry-run API tests."""
import asyncio
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from agent.api.production import router
from agent.db import production_cleanup, schema

PROJECT_ID = "c0000000-0000-4000-8000-000000000001"


@pytest.fixture
async def context(tmp_path, monkeypatch):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "cleanup-api.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    import agent.config
    monkeypatch.setattr(agent.config, "OUTPUT_DIR", tmp_path / "output")
    from agent.services import production_assets
    monkeypatch.setattr(production_assets, "OUTPUT_DIR", tmp_path / "output")
    await schema.init_db()
    db = await schema.get_db()
    await db.execute("INSERT INTO project(id,name) VALUES(?,?)", (PROJECT_ID, "Cleanup API"))
    await db.commit()
    app = FastAPI()
    app.include_router(router, prefix="/api")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client, db, tmp_path / "output", tmp_path / "cleanup-api.db"
    await schema.close_db()


def write(path: Path, content: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


async def seed_mix(db, output):
    job_id, asset_id = str(uuid4()), str(uuid4())
    protected = write(output / "production" / job_id / "references" / f"{asset_id}.png", b"protected")
    await db.execute("""INSERT INTO production_job
        (id,name,flowkit_project_id,orientation,material,image_prompt,status,current_stage)
        VALUES (?,'job',?,'HORIZONTAL','realistic','image','COMPLETED','DRAFT')""", (job_id, PROJECT_ID))
    await db.execute("""INSERT INTO production_asset
        (id,job_id,kind,position,local_path,status,metadata,reference_role)
        VALUES (?,?, 'REFERENCE',1,?,'COMPLETED',?,'REF_A')""",
        (asset_id, job_id, str(protected), json.dumps({"local_verified": True})))
    orphan_id = str(uuid4())
    candidate = write(output / "production" / orphan_id / "references" / "orphan.png", b"candidate-bytes")
    external = write(output.parent / "external-secret.txt", b"secret")
    await db.commit()
    return protected, candidate, external


async def test_summary_candidates_filters_and_safe_exposure(context):
    client, db, output, _ = context
    protected, candidate, external = await seed_mix(db, output)
    response = await client.get("/api/production/storage/summary")
    assert response.status_code == 200
    summary = response.json()
    assert summary["by_decision"]["PROTECTED"]["count"] == 2
    assert summary["by_decision"]["CANDIDATE"]["count"] == 0
    assert summary["by_decision"]["PROTECTED"]["bytes"] == protected.stat().st_size + candidate.stat().st_size
    assert summary["by_decision"]["CANDIDATE"]["bytes"] == 0
    candidates = (await client.get("/api/production/storage/candidates", params={"decision": "PROTECTED"})).json()
    assert candidates["total"] == 2
    item = next(item for item in candidates["items"] if item["relative_path"].endswith("references/orphan.png"))
    assert item["reason_code"] == "RETENTION_AGE_NOT_MET"
    raw = json.dumps(candidates)
    assert str(output) not in raw and str(external) not in raw and "external-secret" not in raw
    assert external.read_bytes() == b"secret"


async def test_strict_schema_missing_key_invalid_policy_and_no_server_fields(context):
    client, _, _, _ = context
    assert (await client.post("/api/production/cleanup/dry-runs", json={})).status_code == 422
    key = str(uuid4())
    invalid = {"overrides": {"enabled_candidate_classes": ["REPLACED_PRESET_KOL"], "minimum_ages": {}}}
    assert (await client.post("/api/production/cleanup/dry-runs", headers={"Idempotency-Key": key}, json=invalid)).status_code == 422
    injected = {"id": str(uuid4()), "items": [], "local_path": "C:/secret", "lifecycle": "COMPLETED"}
    assert (await client.post("/api/production/cleanup/dry-runs", headers={"Idempotency-Key": key}, json=injected)).status_code == 422


async def test_retry_conflict_list_detail_reopen_and_historical_snapshot(context):
    client, db, output, _ = context
    _, candidate, _ = await seed_mix(db, output)
    key = str(uuid4())
    body = {"overrides": {
        "enabled_candidate_classes": list(production_cleanup.CANDIDATE_CLASSES),
        "minimum_ages": {name: 0 for name in production_cleanup.CANDIDATE_CLASSES},
    }}
    created = await client.post("/api/production/cleanup/dry-runs", headers={"Idempotency-Key": key}, json=body)
    assert created.status_code == 201
    run = created.json()
    retry = await client.post("/api/production/cleanup/dry-runs", headers={"Idempotency-Key": key}, json=body)
    assert retry.status_code == 200 and retry.json()["id"] == run["id"]
    conflict = {"overrides": {"enabled_candidate_classes": ["REPLACED_PRESET_KOL"],
                               "minimum_ages": {"REPLACED_PRESET_KOL": 0}}}
    assert (await client.post("/api/production/cleanup/dry-runs", headers={"Idempotency-Key": key}, json=conflict)).status_code == 409
    original = json.dumps(run["items"], sort_keys=True)
    candidate.write_bytes(b"changed-after-snapshot")
    assert json.dumps((await client.get(f'/api/production/cleanup/dry-runs/{run["id"]}')).json()["items"], sort_keys=True) == original
    assert (await client.get("/api/production/cleanup/dry-runs")).json()["total"] == 1
    await schema.close_db(); await schema.init_db()
    reopened = await client.get(f'/api/production/cleanup/dry-runs/{run["id"]}')
    assert reopened.status_code == 200 and reopened.json()["candidate_fingerprint"] == run["candidate_fingerprint"]
    assert (await client.get(f"/api/production/cleanup/dry-runs/{uuid4()}")).status_code == 404


async def test_planning_failure_rolls_back_and_files_are_never_mutated(context, monkeypatch):
    client, db, output, _ = context
    protected, candidate, external = await seed_mix(db, output)
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (protected, candidate, external)}
    original = production_cleanup.inventory

    async def fail_after_inventory(database, snapshot):
        await original(database, snapshot)
        raise RuntimeError("scan failure")

    monkeypatch.setattr(production_cleanup, "inventory", fail_after_inventory)
    with pytest.raises(RuntimeError):
        await production_cleanup.create_run(idempotency_key=str(uuid4()))
    count = (await (await db.execute("SELECT count(*) FROM production_cleanup_run")).fetchone())[0]
    assert count == 0
    for path, evidence in before.items():
        assert path.exists() and (path.read_bytes(), path.stat().st_mtime_ns) == evidence
