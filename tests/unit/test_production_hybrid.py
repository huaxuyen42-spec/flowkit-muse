"""Hybrid Task 01 foundation tests: Vids config validation/persistence and the
backend engine-isolation guards. No media execution, no LAB generation."""
import asyncio
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from agent.api.production import router
from agent.db import production_input, production_phased, production_phased_video, production_workflow as workflow, schema

PROJECT_ID = "90000000-0000-4000-8000-000000000042"
VIDS_BLOCK = "Google Vids adapter chưa sẵn sàng"


@pytest.fixture
async def database(tmp_path, monkeypatch):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "hybrid.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    await schema.init_db()
    db = await schema.get_db()
    await db.execute("INSERT INTO project (id,name) VALUES (?,?)", (PROJECT_ID, "Hybrid project"))
    await db.commit()
    yield db
    await schema.close_db()


@pytest.fixture
async def client(database):
    app = FastAPI(); app.include_router(router, prefix="/api")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as value:
        yield value


def png_bytes():
    import io
    from PIL import Image
    stream = io.BytesIO(); Image.new("RGB", (8, 8)).save(stream, "PNG"); return stream.getvalue()


def plan(**overrides):
    value = {"name": "Hybrid lô 01", "flowkit_project_id": PROJECT_ID,
             "orientation": "VERTICAL", "material": "realistic",
             "image_prompt": "Product hero shot", "clip_prompts": ["Pan left", "Zoom in"],
             "kol_enabled": False}
    value.update(overrides); return value


def vids(**overrides):
    value = {"review_mode": "HYBRID", "video_engine": "GOOGLE_VIDS", "vids_profile_id": "prof_e1f9db5a",
             "vids_model": "OMNI_1080P", "vids_aspect_ratio": "9:16", "vids_duration_sec": 8}
    value.update(overrides); return value


async def create_hybrid(client, **overrides):
    response = await client.post("/api/production/input-batches", json=plan(**vids(**overrides)),
                                 headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 201, response.text
    return response.json()


async def test_hybrid_config_requires_full_vids_configuration(client):
    header = {"Idempotency-Key": str(uuid4())}
    for payload in (vids(video_engine="FLOW"), vids(vids_profile_id=None), vids(vids_profile_id=""),
                    vids(vids_model="OMNI_4K"), vids(vids_aspect_ratio="4:3"), vids(vids_duration_sec=6)):
        response = await client.post("/api/production/input-batches", json=plan(**payload), headers=header)
        assert response.status_code == 422, (payload, response.text)
    # The symmetric guard: the Vids engine is meaningless outside a Hybrid batch.
    response = await client.post("/api/production/input-batches", json=plan(video_engine="GOOGLE_VIDS"), headers=header)
    assert response.status_code == 422, response.text
    assert "Hybrid" in response.json()["detail"]


async def test_hybrid_config_persists_and_reopens_after_update(client):
    batch = await create_hybrid(client)
    fetched = await client.get(f"/api/production/input-batches/{batch['id']}")
    stored = fetched.json()
    assert stored["review_mode"] == "HYBRID" and stored["video_engine"] == "GOOGLE_VIDS"
    assert stored["vids_profile_id"] == "prof_e1f9db5a" and stored["vids_model"] == "OMNI_1080P"
    assert stored["vids_aspect_ratio"] == "9:16" and stored["vids_duration_sec"] == 8
    changed = await client.patch(f"/api/production/input-batches/{batch['id']}",
                                 json={"expected_updated_at": stored["updated_at"], "vids_model": "OMNI_720P",
                                       "vids_duration_sec": 10, "vids_aspect_ratio": "16:9"})
    assert changed.status_code == 200, changed.text
    reopened = (await client.get(f"/api/production/input-batches/{batch['id']}")).json()
    assert reopened["vids_model"] == "OMNI_720P" and reopened["vids_duration_sec"] == 10
    assert reopened["vids_aspect_ratio"] == "16:9" and reopened["vids_profile_id"] == "prof_e1f9db5a"


async def test_engine_defaults_keep_existing_modes_flow_and_fingerprint_stable(client):
    auto = await client.post("/api/production/input-batches", json=plan(), headers={"Idempotency-Key": "stable-auto-key"})
    assert auto.status_code == 201, auto.text
    stored = auto.json()
    assert stored["review_mode"] == "AUTO" and stored["video_engine"] == "FLOW" and not stored["vids_profile_id"]
    # The same key with an explicit FLOW/default Vids payload is the SAME identity: pre-hybrid
    # payloads stay byte-identical, so this must return the batch (200), never a 409.
    explicit = plan(video_engine="FLOW", vids_model="OMNI_1080P", vids_aspect_ratio="9:16", vids_duration_sec=8)
    retry = await client.post("/api/production/input-batches", json=explicit, headers={"Idempotency-Key": "stable-auto-key"})
    assert retry.status_code == 200, retry.text
    assert retry.json()["id"] == stored["id"]
    # A real Vids config change is a different identity under the same key.
    conflicting = plan(**vids(vids_model="OMNI_720P"))
    response = await client.post("/api/production/input-batches", json=conflicting, headers={"Idempotency-Key": "stable-auto-key"})
    assert response.status_code == 409


async def test_materialize_propagates_hybrid_mode_and_engine_to_jobs(client, database):
    batch = await create_hybrid(client)
    refs = [("files", ("ref-a.png", png_bytes(), "image/png"))]
    uploaded = await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files=refs)
    assert uploaded.status_code == 201, uploaded.text
    materialized = await client.post(f"/api/production/input-batches/{batch['id']}/materialize",
                                     headers={"Idempotency-Key": str(uuid4())})
    assert materialized.status_code == 200, materialized.text
    jobs = materialized.json()["jobs"]
    assert jobs and all(job["review_mode"] == "HYBRID" and job["video_engine"] == "GOOGLE_VIDS" for job in jobs)


async def materialized_hybrid(client):
    """A materialized Hybrid batch with one job: exercises the guards against real rows."""
    batch = await create_hybrid(client)
    uploaded = await client.post(f"/api/production/input-batches/{batch['id']}/ref-a",
                                 files=[("files", ("ref-a.png", png_bytes(), "image/png"))])
    assert uploaded.status_code == 201, uploaded.text
    materialized = await client.post(f"/api/production/input-batches/{batch['id']}/materialize",
                                     headers={"Idempotency-Key": str(uuid4())})
    assert materialized.status_code == 200, materialized.text
    return materialized.json()


async def test_execute_blocks_video_targets_for_hybrid_batches(client):
    batch = await materialized_hybrid(client)
    for target in ("CLIPS", "FINAL"):
        response = await client.post(f"/api/production/input-batches/{batch['id']}/execute",
                                     json={"target": target, "idempotency_key": str(uuid4())})
        assert response.status_code == 409, (target, response.text)
        assert "Google Vids" in response.json()["detail"]


async def test_continue_clips_is_blocked_for_hybrid(client):
    batch = await create_hybrid(client)
    with pytest.raises(production_phased.PhasedError, match="Google Vids"):
        await production_phased.continue_clips(batch["id"])



async def test_vids_start_rejects_an_explicit_empty_selection(client, database):
    batch = await materialized_hybrid(client)
    url = f"/api/production/input-batches/{batch['id']}/vids/start"
    job_id = batch["jobs"][0]["id"]
    # An explicit empty list is a safe refusal (422), never "every product".
    assert (await client.post(url, json={"job_ids": []})).status_code == 422
    # And job_ids is required: omitting it is not a legacy all-eligible action.
    assert (await client.post(url, json={})).status_code == 422
    cursor = await database.execute("SELECT approved_image_asset_id FROM production_job WHERE id=?", (job_id,))
    assert (await cursor.fetchone())[0] is None
    cursor = await database.execute("SELECT COUNT(*) FROM production_vids_task")
    assert (await cursor.fetchone())[0] == 0

async def test_phased_video_gates_refuse_hybrid_jobs(database):
    # Task 02B: the vids-aware _blocked gates on the approved image and the
    # one-version rule; the Flow regenerate lane still refuses HYBRID outright.
    job = {"review_mode": "HYBRID", "execution_target": "CLIPS", "assets": [], "approved_image_asset_id": None}
    assert "Chưa có ảnh đã chốt" in production_phased_video._blocked(job, clip=None, versions=[])
    assert "Google Vids" in await production_phased_video._regeneration_state(database, job, clip={"current_request_id": None}, versions=[])


async def test_run_job_keeps_hybrid_image_first_and_never_crosses_boundary(client, database):
    batch = await materialized_hybrid(client)
    job_id = batch["jobs"][0]["id"]
    pristine = await workflow.run_job(job_id, "FINAL")
    # Image-first: a Run All pass can only ever raise the job to IMAGE.
    assert pristine["execution_target"] == "IMAGE"
    # An advanced Vids job (boundary crossed by some legacy path) is returned untouched:
    # no reset, no state loss, no Flow video dispatch.
    await database.execute("UPDATE production_job SET execution_target='CLIPS', boundary_state='IMAGE_READY', status='DRAFT', current_stage='GENERATING_IMAGE' WHERE id=?", (job_id,))
    await database.commit()
    advanced = await workflow.run_job(job_id, "FINAL")
    assert advanced["execution_target"] == "CLIPS" and advanced["boundary_state"] == "IMAGE_READY"
    cursor = await database.execute("SELECT COUNT(*) FROM request")
    assert (await cursor.fetchone())[0] == 0


async def test_reconcile_holds_google_vids_job_without_flow_video_queue(client, database):
    batch = await materialized_hybrid(client)
    job_id = batch["jobs"][0]["id"]
    image_id = str(uuid4())
    await database.execute("INSERT INTO production_asset (id,job_id,kind,status) VALUES (?,?, 'GENERATED_IMAGE','COMPLETED')", (image_id, job_id))
    # References already uploaded: without this, reconcile returns an upload claim first.
    await database.execute("UPDATE production_asset SET status='COMPLETED', flow_media_id=? WHERE job_id=? AND kind='REFERENCE'", (str(uuid4()), job_id))
    await database.execute("UPDATE production_job SET generated_image_asset_id=?, execution_target='CLIPS', status='GENERATING_IMAGE', current_stage='GENERATING_IMAGE' WHERE id=?", (image_id, job_id))
    await database.commit()
    from agent.db.production import _get_job
    job = await _get_job(database, job_id)
    prompts = {clip["id"]: clip["prompt"] for clip in job["clips"]}
    result = await workflow.reconcile(job_id, connected=True, batch=True, effective_prompts=prompts)
    assert result is None
    cursor = await database.execute("SELECT status, error FROM production_job WHERE id=?", (job_id,))
    status, error = await cursor.fetchone()
    assert status == "WAITING_CONNECTION" and VIDS_BLOCK in error
    cursor = await database.execute("SELECT COUNT(*) FROM request")
    assert (await cursor.fetchone())[0] == 0
    # Selection and history stay untouched (no reset of the image or clips).
    cursor = await database.execute("SELECT status FROM production_asset WHERE id=?", (image_id,))
    assert (await cursor.fetchone())[0] == "COMPLETED"


async def test_regeneration_state_blocks_hybrid_before_any_eligibility(client, database):
    from agent.db.production import _get_job
    batch = await materialized_hybrid(client)
    job_id = batch["jobs"][0]["id"]
    await database.execute("UPDATE production_job SET execution_target='CLIPS' WHERE id=?", (job_id,))
    await database.commit()
    job = await _get_job(database, job_id)
    reason = await production_phased_video._regeneration_state(database, job, job["clips"][0], [])
    assert VIDS_BLOCK in reason


async def test_direct_job_creation_rejects_google_vids_engine():
    from agent.models.production import ProductionJobCreate
    from pydantic import ValidationError
    with pytest.raises(ValidationError, match="GOOGLE_VIDS"):
        ProductionJobCreate(name="direct", flowkit_project_id=PROJECT_ID, image_prompt="p",
                            clips=[{"position": 1, "prompt": "a"}], video_engine="GOOGLE_VIDS")


async def test_vids_profiles_endpoint_proxies_lab(database, client, monkeypatch):
    import agent.api.production as api_production
    class FakeResponse:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return [{"id": "prof_x", "name": "acc3", "enabled": True, "human_status": "可用 (有水印)"}]
    class FakeClient:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, **k):
            assert url.endswith("/api/profiles")
            return FakeResponse()
    import httpx as httpx_module
    monkeypatch.setattr(httpx_module, "AsyncClient", FakeClient)
    online = await client.get("/api/production/vids/profiles")
    assert online.status_code == 200 and online.json()["available"] is True
    assert online.json()["profiles"][0]["id"] == "prof_x" and online.json()["error"] is None

    def broken(*a, **k):
        raise OSError("connection refused")
    monkeypatch.setattr(httpx_module, "AsyncClient", broken)
    offline = await client.get("/api/production/vids/profiles")
    assert offline.status_code == 200
    body = offline.json()
    assert body["available"] is False and body["profiles"] == [] and "Google Vids LAB" in body["error"]
