"""Stage 2B.2: a production job's frozen video_model_key routes its clip submits.

Isolated tmp_path SQLite/output (fixtures from test_production_input), a fake
Flow client or a FlowClient whose batch_rpc replays canned answers. No live
generation, no runtime database, no global model mutation.
"""
import copy
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from agent import config
from agent.db import crud, production, production_workflow as workflow, schema
from agent.sdk.services import operations
from agent.services import flow_batch as fb
from agent.services.flow_client import FlowClient
from agent.services.production_orchestrator import ProductionOrchestrator
from agent.worker import processor
from tests.unit.test_flow_client_batch import MEDIA, OPERATION, PROJECT, envelope
from tests.unit.test_production_input import PROJECT_ID, client, database  # isolated fixtures
from tests.unit.test_production_orchestrator import IMAGE, REFERENCE, FakeFlow, no_delay

LITE = "veo_3_1_i2v_lite"
FAST = "veo_3_1_i2v_s_fast_ultra"
OMNI = "abra_i2v_8s"
LOW_PRIORITY = "veo_3_1_i2v_lite_low_priority"
UNSUPPORTED = ["veo_3_1_i2v_quality", "veo_3_1_quality", "unknown_model", "abra_i2v_4s",
               "abra_i2v_6s", "abra_i2v_10s", "abra_r2v_8s", "omni_flash_i2v_8s_first_last"]
ASPECTS = [("VIDEO_ASPECT_RATIO_PORTRAIT", 1), ("VIDEO_ASPECT_RATIO_LANDSCAPE", 2)]


def decode(freq):
    outer = json.loads(freq)
    assert outer[0][0][0] == fb.RPC_GEN_VIDEO
    return json.loads(outer[0][0][1])[0][0]


RECEIPT = {"data": envelope(fb.RPC_GEN_VIDEO, [None, 50, [[OPERATION, PROJECT, "scene", None]]])}


@pytest.fixture
def wire(monkeypatch):
    """A real FlowClient whose transport replays canned answers and records calls."""
    import agent.services.flow_client as module
    monkeypatch.setattr(module, "USE_BATCH_RPC", True)
    monkeypatch.setattr(module, "FLOW_PROJECT_ID", PROJECT)
    monkeypatch.setattr(module, "FLOW_ALLOW_DEGRADED", False)
    c = FlowClient()
    c.responses = {fb.RPC_GEN_VIDEO: RECEIPT}
    c.calls = []

    async def fake_batch_rpc(rpcid, freq, captcha_action=None, match=None, timeout=300):
        c.calls.append({"rpcid": rpcid, "freq": freq, "captcha": captcha_action})
        return c.responses.get(rpcid, {"data": ""})
    c.batch_rpc = fake_batch_rpc
    return c


@pytest.fixture
def global_models(monkeypatch):
    """Point the global resolver at Low Priority; explicit jobs must ignore it."""
    hostile = copy.deepcopy(config.VIDEO_MODELS)
    for mode in ("frame_2_video", "start_end_frame_2_video"):
        for tier in hostile.values():
            if mode in tier:
                tier[mode] = {aspect: LOW_PRIORITY for aspect in tier[mode]}
    monkeypatch.setattr(config, "VIDEO_MODELS", hostile)
    import agent.services.flow_client as module
    monkeypatch.setattr(module, "VIDEO_MODELS", hostile)
    return hostile


# --- Wire level: explicit Veo / Omni routing and pre-RPC rejection --------------

@pytest.mark.parametrize("key", [LITE, FAST, LOW_PRIORITY])
@pytest.mark.parametrize("aspect,code", ASPECTS)
async def test_explicit_veo_key_reaches_the_veo_payload(wire, global_models, key, aspect, code):
    result = await wire.generate_video(MEDIA, "go", PROJECT, "scene", aspect_ratio=aspect, video_model_key=key)
    assert result["status"] == 200
    assert result["data"]["operations"][0]["operation"]["name"] == OPERATION
    assert len(wire.calls) == 1 and wire.calls[0]["captcha"] == fb.CAPTCHA_VIDEO
    request = decode(wire.calls[0]["freq"])
    assert request[1:3] == [key, code]
    assert request[4] == [None, MEDIA, None, None, None, fb.FULL_FRAME_CROP]  # Veo crop untouched
    assert wire._operation_projects[OPERATION] == PROJECT


@pytest.mark.parametrize("aspect,code", ASPECTS)
async def test_explicit_omni_8s_uses_the_2a_first_frame_builder(wire, global_models, aspect, code):
    result = await wire.generate_video(MEDIA, "go", PROJECT, "scene", aspect_ratio=aspect, video_model_key=OMNI)
    assert result["status"] == 200
    assert result["data"]["operations"] == [{"operation": {"name": OPERATION}, "status": "MEDIA_GENERATION_STATUS_PENDING"}]
    request = decode(wire.calls[0]["freq"])
    assert request[1:3] == [OMNI, code]
    assert request[4] == [None, MEDIA, None, None, None, [None, None, 1, 1]]
    assert len(request) == 6  # 720p: no low-resolution option slot


@pytest.mark.parametrize("key", ["veo_3_1_i2v_quality", "unknown_model", "veo_3_1_i2v_s_fast_portrait",
                                 "abra_r2v_8s", "omni_flash_i2v_8s_first_last", "abra_i2v_8s_360p", "abra_i2v_5s"])
async def test_unsupported_explicit_key_fails_before_any_rpc(wire, key):
    result = await wire.generate_video(MEDIA, "go", PROJECT, "scene", video_model_key=key)
    assert "invalid argument" in result["error"].lower()
    assert wire.calls == []


async def test_explicit_key_refuses_end_frame_and_legacy_transport(wire, monkeypatch):
    result = await wire.generate_video(MEDIA, "go", PROJECT, "scene", end_image_media_id=MEDIA, video_model_key=OMNI)
    assert "first-frame" in result["error"] and wire.calls == []
    import agent.services.flow_client as module
    monkeypatch.setattr(module, "USE_BATCH_RPC", False)
    wire._send = AsyncMock()
    result = await wire.generate_video(MEDIA, "go", PROJECT, "scene", video_model_key=LITE)
    assert "batch transport" in result["error"] and wire.calls == []
    wire._send.assert_not_called()


@pytest.mark.parametrize("tier", ["PAYGATE_TIER_ONE", "PAYGATE_TIER_TWO"])
async def test_non_production_none_keeps_the_global_resolver(wire, global_models, tier):
    """video_model_key=None is byte-for-byte the pre-2B.2 path: global config decides."""
    result = await wire.generate_video(MEDIA, "go", PROJECT, "scene",
                                       aspect_ratio="VIDEO_ASPECT_RATIO_LANDSCAPE", user_paygate_tier=tier)
    assert result["status"] == 200
    assert decode(wire.calls[0]["freq"])[1] == fb.resolve_video_model(
        global_models[tier]["frame_2_video"]["VIDEO_ASPECT_RATIO_LANDSCAPE"])
    assert decode(wire.calls[0]["freq"])[1] == LOW_PRIORITY


# --- Production flows (fake Flow) ---------------------------------------------

@pytest.fixture
async def flow_setup(client, monkeypatch):
    monkeypatch.setattr(crud, "_db_lock", schema._db_lock)
    monkeypatch.setattr("agent.services.production_finalize.finalize_job", AsyncMock())
    flow = FakeFlow()
    monkeypatch.setattr(operations, "_ops", operations.OperationService(flow, None))
    monkeypatch.setattr(operations, "VIDEO_POLL_INTERVAL", 0)
    return client, flow, ProductionOrchestrator(flow, rate_limiter=no_delay)


async def create_job(client, model=None, clips=2):
    body = {"name": f"Job {model}", "flowkit_project_id": PROJECT_ID, "orientation": "HORIZONTAL",
            "material": "realistic", "image_prompt": "A product on a desk",
            "references": [{"position": 1, "flow_media_id": REFERENCE}],
            "clips": [{"position": n, "prompt": f"Move {n}"} for n in range(1, clips + 1)]}
    if model is not None:
        body["video_model_key"] = model
    response = await client.post("/api/production/jobs", json=body)
    assert response.status_code == 201, response.text
    return response.json()


async def job_requests(job_id, kind=None):
    video_id = (await production.get_job(job_id))["flowkit_video_id"]
    rows = await crud.list_requests(video_id=video_id) if video_id else []
    return [r for r in rows if kind is None or r["type"] == kind]


async def process_pending(job_id, kind=None):
    for req in await job_requests(job_id, kind):
        if req["status"] == "PENDING":
            await processor._process_one(req)


async def to_clip_queue(setup, job, target=None):
    """Run until the clip requests are queued; no video has been submitted yet."""
    client, flow, runner = setup
    if target:
        await workflow.run_job(job["id"], target)
    else:
        assert (await client.post(f"/api/production/jobs/{job['id']}/run")).status_code == 202
    await runner.tick()
    await process_pending(job["id"], "GENERATE_IMAGE")
    await runner.tick()
    return await production.get_job(job["id"])


async def finish(setup, job):
    client, flow, runner = setup
    await process_pending(job["id"], "GENERATE_VIDEO")
    await runner.tick()
    return await production.get_job(job["id"])


async def raw_key(job_id):
    row = await (await (await schema.get_db()).execute(
        "SELECT video_model_key FROM production_job WHERE id=?", (job_id,))).fetchone()
    return row[0]


def videos_for(flow, job):
    scenes = {clip["flowkit_scene_id"] for clip in job["clips"]}
    return [call for call in flow.videos if call["scene_id"] in scenes]


@pytest.mark.parametrize("model", [LITE, FAST, OMNI, LOW_PRIORITY])
async def test_explicit_job_model_reaches_every_clip_submit(flow_setup, model):
    client, flow, runner = flow_setup
    job = await to_clip_queue(flow_setup, await create_job(client, model))
    assert job["video_model_key"] == model and flow.videos == []
    done = await finish(flow_setup, job)
    assert [call["video_model_key"] for call in flow.videos] == [model, model]
    assert all(clip["status"] == "COMPLETED" for clip in done["clips"])
    assert done["video_model_key"] == model


async def test_null_job_snapshots_lite_durably_before_the_first_video_submit(flow_setup):
    client, flow, runner = flow_setup
    job = await create_job(client)
    assert job["video_model_key"] is None
    await client.post(f"/api/production/jobs/{job['id']}/run")
    await runner.tick()
    assert await raw_key(job["id"]) is None  # image stage: not yet frozen
    await process_pending(job["id"], "GENERATE_IMAGE")
    await runner.tick()
    clip_requests = await job_requests(job["id"], "GENERATE_VIDEO")
    assert len(clip_requests) == 2 and all(r["status"] == "PENDING" for r in clip_requests)
    assert await raw_key(job["id"]) == LITE and flow.videos == []  # durable before any submit
    await schema.close_db(); await schema.init_db()  # E: survives restart
    assert await raw_key(job["id"]) == LITE
    await finish(flow_setup, job)
    assert [call["video_model_key"] for call in flow.videos] == [LITE, LITE]


async def test_null_never_defaults_to_low_priority_even_if_global_config_says_so(flow_setup, global_models):
    client, flow, runner = flow_setup
    job = await finish(flow_setup, await to_clip_queue(flow_setup, await create_job(client)))
    assert job["video_model_key"] == LITE
    assert {call["video_model_key"] for call in flow.videos} == {LITE}


async def test_concurrent_jobs_route_independently_without_global_mutation(flow_setup):
    client, flow, runner = flow_setup
    before = copy.deepcopy(config.VIDEO_MODELS)
    models = {model: await create_job(client, model) for model in (LITE, OMNI, FAST)}
    for job in models.values():
        assert (await client.post(f"/api/production/jobs/{job['id']}/run")).status_code == 202
    await runner.tick()
    for job in models.values():
        await process_pending(job["id"], "GENERATE_IMAGE")
    await runner.tick()
    queued = {model: await job_requests(job["id"], "GENERATE_VIDEO") for model, job in models.items()}
    # Interleave the three jobs' clip submits.
    for index in range(2):
        for model in (OMNI, LITE, FAST):
            await processor._process_one(queued[model][index])
    await runner.tick()
    for model, job in models.items():
        saved = await production.get_job(job["id"])
        assert [call["video_model_key"] for call in videos_for(flow, saved)] == [model, model]
        assert saved["video_model_key"] == model
    assert config.VIDEO_MODELS == before


@pytest.mark.parametrize("key", UNSUPPORTED)
async def test_unsupported_key_fails_before_any_reference_image_or_video_spend(flow_setup, key):
    client, flow, runner = flow_setup
    local = await client.post("/api/production/jobs", json={
        "name": "Bad model", "flowkit_project_id": PROJECT_ID, "image_prompt": "x",
        "references": [{"position": 1, "local_path": "missing.png"}],
        "clips": [{"position": 1, "prompt": "Pan"}], "video_model_key": key})
    job = local.json()
    await client.post(f"/api/production/jobs/{job['id']}/run")
    action = await workflow.reconcile(job["id"], connected=True, batch=True, effective_prompts={})
    saved = await production.get_job(job["id"])
    assert action is None  # no reference upload claimed
    assert saved["status"] == "FAILED" and key in saved["error"]
    assert saved["attempts"] == [] and await job_requests(job["id"]) == []
    await runner.tick()
    assert flow.images == flow.videos == flow.uploads == []


async def test_retry_reuses_the_frozen_model(flow_setup):
    client, flow, runner = flow_setup
    job = await to_clip_queue(flow_setup, await create_job(client, FAST))
    first = (await job_requests(job["id"], "GENERATE_VIDEO"))[0]
    await crud.update_request(first["id"], status="FAILED", error_message="Flow rejected or failed the production generation.")
    await runner.tick()
    assert (await production.get_job(job["id"]))["status"] == "FAILED"
    retried = await client.post(f"/api/production/jobs/{job['id']}/clips/1/retry")
    assert retried.status_code == 202, retried.text
    await process_pending(job["id"], "GENERATE_VIDEO")
    assert [call["video_model_key"] for call in flow.videos] == [FAST, FAST]
    attempts = [a for a in (await production.get_job(job["id"]))["attempts"] if a["stage"] == "GENERATING_CLIPS"]
    assert sorted(a["attempt_number"] for a in attempts) == [1, 1, 2]
    assert await raw_key(job["id"]) == FAST


async def test_legacy_null_job_with_clip_attempts_fails_closed_on_retry(flow_setup):
    client, flow, runner = flow_setup
    job = await to_clip_queue(flow_setup, await create_job(client))
    db = await schema.get_db()
    await db.execute("UPDATE production_job SET video_model_key=NULL WHERE id=?", (job["id"],))  # pre-2B.2 job
    await db.commit()
    first = (await job_requests(job["id"], "GENERATE_VIDEO"))[0]
    await crud.update_request(first["id"], status="FAILED", error_message="Flow rejected or failed the production generation.")
    await runner.tick()
    retried = await client.post(f"/api/production/jobs/{job['id']}/clips/1/retry")
    assert retried.status_code == 409 and "before its video model was recorded" in retried.text
    assert len(await job_requests(job["id"], "GENERATE_VIDEO")) == 2
    assert await raw_key(job["id"]) is None


async def test_legacy_null_request_queued_before_upgrade_keeps_old_resolution(flow_setup):
    client, flow, runner = flow_setup
    job = await to_clip_queue(flow_setup, await create_job(client))
    db = await schema.get_db()
    await db.execute("UPDATE production_job SET video_model_key=NULL WHERE id=?", (job["id"],))
    await db.commit()
    await finish(flow_setup, job)
    assert len(flow.videos) == 2
    assert all("video_model_key" not in call for call in flow.videos)  # global resolver, as before
    assert await raw_key(job["id"]) is None  # history is not rewritten


@pytest.mark.parametrize("stored", [OMNI, None])
async def test_existing_operation_is_poll_only_and_keeps_the_model(flow_setup, stored):
    client, flow, runner = flow_setup
    job = await to_clip_queue(flow_setup, await create_job(client, OMNI))
    if stored is None:  # legacy NULL job that already has a receipt
        db = await schema.get_db()
        await db.execute("UPDATE production_job SET video_model_key=NULL WHERE id=?", (job["id"],))
        await db.commit()
    req = (await job_requests(job["id"], "GENERATE_VIDEO"))[0]
    await workflow.claim_generation(req["id"])
    op = str(uuid4())
    await crud.update_request(req["id"], request_id=op)
    await schema.close_db(); await schema.init_db()
    await processor.WorkerController()._cleanup_stale_processing()
    resumed = await crud.get_request(req["id"])
    assert resumed["status"] == "PENDING" and resumed["request_id"] == op
    await processor._process_one(resumed)
    assert flow.videos == []  # no resubmit under any model
    assert flow.polls[0][0]["operation"]["name"] == op
    assert await raw_key(job["id"]) == stored  # recovery never resolves or switches a model
    attempts = [a for a in (await production.get_job(job["id"]))["attempts"] if a["stage"] == "GENERATING_CLIPS"]
    assert len(attempts) == 2 and all(a["attempt_number"] == 1 for a in attempts)


async def test_generation_counts_are_unchanged(flow_setup):
    client, flow, runner = flow_setup
    job = await finish(flow_setup, await to_clip_queue(flow_setup, await create_job(client, OMNI, clips=3)))
    for _ in range(3):
        await runner.tick()
        await process_pending(job["id"])
    saved = await production.get_job(job["id"])
    assert len(flow.images) == 1 and len(flow.videos) == 3
    assert len(await job_requests(job["id"])) == 4
    clip_attempts = [a for a in saved["attempts"] if a["stage"] == "GENERATING_CLIPS"]
    assert len(clip_attempts) == 3 and all(a["attempt_number"] == 1 for a in clip_attempts)
    assert saved["status"] == "FINALIZING"


async def test_completed_historical_null_job_is_never_backfilled(flow_setup):
    client, flow, runner = flow_setup
    job_id = str(uuid4())
    db = await schema.get_db()
    await db.execute("""INSERT INTO production_job (id,name,flowkit_project_id,orientation,material,image_prompt,status,current_stage)
        VALUES (?,?,?,?,?,?,'COMPLETED','FINALIZING')""", (job_id, "Old", PROJECT_ID, "HORIZONTAL", "realistic", "x"))
    await db.commit()
    assert (await client.get(f"/api/production/jobs/{job_id}")).json()["video_model_key"] is None
    await client.get("/api/production/jobs")
    await runner.tick()
    assert await workflow.reconcile(job_id, connected=True, batch=True, effective_prompts={}) is None
    assert await raw_key(job_id) is None


# --- PATCH freeze ---------------------------------------------------------------

async def test_model_is_editable_at_image_boundary_before_any_clip(flow_setup):
    client, flow, runner = flow_setup
    job = await to_clip_queue(flow_setup, await create_job(client, LITE), target="IMAGE")
    assert job["status"] == "DRAFT" and job["boundary_state"] == "IMAGE_READY"
    changed = await client.patch(f"/api/production/jobs/{job['id']}", json={"video_model_key": OMNI})
    assert changed.status_code == 200 and changed.json()["video_model_key"] == OMNI
    await finish(flow_setup, await to_clip_queue(flow_setup, changed.json()))
    assert [call["video_model_key"] for call in flow.videos] == [OMNI, OMNI]


async def test_model_is_frozen_after_clips_but_other_patches_still_work(flow_setup):
    client, flow, runner = flow_setup
    job = await finish(flow_setup, await to_clip_queue(flow_setup, await create_job(client, FAST), target="CLIPS"))
    assert job["status"] == "DRAFT" and job["boundary_state"] == "CLIPS_READY"
    url = f"/api/production/jobs/{job['id']}"
    for change in (OMNI, LITE, None):
        response = await client.patch(url, json={"video_model_key": change})
        assert response.status_code == 409 and "cannot change" in response.text
    same = await client.patch(url, json={"video_model_key": FAST})  # unchanged value is not a change
    assert same.status_code == 200
    renamed = await client.patch(url, json={"name": "Renamed after clips"})
    assert renamed.status_code == 200 and renamed.json()["name"] == "Renamed after clips"
    assert renamed.json()["video_model_key"] == FAST and await raw_key(job["id"]) == FAST


# --- End to end through the real FlowClient wire (Omni) ---------------------------

async def test_omni_job_end_to_end_reaches_eb1hjf_and_completes(client, database, wire, monkeypatch):
    monkeypatch.setattr(crud, "_db_lock", schema._db_lock)
    monkeypatch.setattr("agent.services.production_finalize.finalize_job", AsyncMock())
    fake = FakeFlow()
    wire.generate_images = fake.generate_images
    wire.check_video_status = fake.check_video_status
    wire._extensions[object()] = {}
    monkeypatch.setattr(operations, "_ops", operations.OperationService(wire, None))
    monkeypatch.setattr(operations, "VIDEO_POLL_INTERVAL", 0)
    setup = (client, wire, ProductionOrchestrator(wire, rate_limiter=no_delay))
    job = await finish(setup, await to_clip_queue(setup, await create_job(client, OMNI)))
    assert [call["rpcid"] for call in wire.calls] == [fb.RPC_GEN_VIDEO, fb.RPC_GEN_VIDEO]
    for call in wire.calls:
        request = decode(call["freq"])
        assert request[1:3] == [OMNI, 2] and request[4][1] == IMAGE and request[4][5] == [None, None, 1, 1]
    assert all(clip["status"] == "COMPLETED" for clip in job["clips"])
    assert {r["request_id"] for r in await job_requests(job["id"], "GENERATE_VIDEO")} == {OPERATION}
