"""Google's HTTP-200 PUBLIC_ERROR_UNUSUAL_ACTIVITY rejection is a known, final,
user-action-required failure of that submit, never PRODUCTION_OUTCOME_UNKNOWN.

Isolated tmp_path SQLite/output (fixtures from test_production_input); a fake
Flow client, or a FlowClient whose batch_rpc replays a canned body. No live
generation, no runtime database.
"""
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from agent.db import crud, production, production_workflow as workflow, schema
from agent.sdk.services import operations
from agent.services import flow_batch as fb
from agent.services.production_orchestrator import ProductionOrchestrator
from agent.worker import processor
from tests.unit.test_flow_client_batch import _raw
from tests.unit.test_production_input import PROJECT_ID, client, database  # isolated fixtures
from tests.unit.test_production_model_execution import wire  # FlowClient with canned batch_rpc
from tests.unit.test_production_orchestrator import REFERENCE, FakeFlow, no_delay

UNUSUAL = "PUBLIC_ERROR_UNUSUAL_ACTIVITY"
IMAGE_REJECTION = f"{UNUSUAL}: Google Flow rejected the image request because unusual activity was detected."
CLIENT_ERROR = {"status": 502, "error": f"FlowBatchError: {UNUSUAL}: ogiZ0b failed: [7]"}


@pytest.fixture
async def flow_setup(client, monkeypatch):
    monkeypatch.setattr(crud, "_db_lock", schema._db_lock)
    monkeypatch.setattr("agent.services.production_finalize.finalize_job", AsyncMock())
    flow = FakeFlow()
    monkeypatch.setattr(operations, "_ops", operations.OperationService(flow, None))
    monkeypatch.setattr(operations, "VIDEO_POLL_INTERVAL", 0)
    return client, flow, ProductionOrchestrator(flow, rate_limiter=no_delay)


async def create_job(client):
    response = await client.post("/api/production/jobs", json={
        "name": "Unusual activity", "flowkit_project_id": PROJECT_ID, "image_prompt": "A product on a desk",
        "references": [{"position": 1, "flow_media_id": REFERENCE}],
        "clips": [{"position": 1, "prompt": "Pan"}, {"position": 2, "prompt": "Zoom"}]})
    assert response.status_code == 201, response.text
    return response.json()


async def requests_for(job_id):
    video_id = (await production.get_job(job_id))["flowkit_video_id"]
    return await crud.list_requests(video_id=video_id) if video_id else []


async def process_pending(job_id):
    for req in await requests_for(job_id):
        if req["status"] == "PENDING":
            await processor._process_one(req)


async def run_image(setup, job):
    client, flow, runner = setup
    assert (await client.post(f"/api/production/jobs/{job['id']}/run")).status_code == 202
    await runner.tick()
    await process_pending(job["id"])
    await runner.tick()
    return await production.get_job(job["id"])


async def test_unusual_activity_image_rejection_is_final_and_never_resubmitted(flow_setup):
    client, flow, runner = flow_setup
    flow.generate_images = AsyncMock(return_value=CLIENT_ERROR)
    job = await run_image(flow_setup, await create_job(client))

    [req] = await requests_for(job["id"])
    assert req["type"] == "GENERATE_IMAGE"
    assert req["status"] == "FAILED" and req["error_message"] == IMAGE_REJECTION       # E
    assert not req["error_message"].startswith(workflow.HOLD) and req["retry_count"] == 0
    assert req["next_retry_at"] is None and req["request_id"] is None
    [attempt] = [a for a in job["attempts"] if a["stage"] == "GENERATING_IMAGE"]
    assert attempt["status"] == "FAILED" and attempt["error"] == IMAGE_REJECTION       # F
    assert job["status"] == "FAILED" and job["current_stage"] == "GENERATING_IMAGE"    # G
    assert job["error"] == IMAGE_REJECTION and job["generated_image"]["status"] == "FAILED"

    # H: further reconciliation and worker passes neither requeue nor resubmit.
    for _ in range(3):
        await runner.tick()
        await process_pending(job["id"])
    assert flow.generate_images.await_count == 1
    assert len(await requests_for(job["id"])) == 1
    assert await crud.list_actionable_requests() == []

    # I: "run" again does not resubmit the failed image attempt (no image retry path).
    assert (await client.post(f"/api/production/jobs/{job['id']}/run")).status_code == 202
    await runner.tick()
    await process_pending(job["id"])
    saved = await production.get_job(job["id"])
    assert flow.generate_images.await_count == 1 and len(await requests_for(job["id"])) == 1
    assert [a["attempt_number"] for a in saved["attempts"] if a["stage"] == "GENERATING_IMAGE"] == [1]
    assert saved["status"] == "FAILED" and saved["error"] == IMAGE_REJECTION
    assert (await crud.get_request(req["id"]))["status"] == "FAILED"


async def test_end_to_end_raw_body_through_the_real_flow_client(client, database, wire, monkeypatch):
    """Shape B (code only in a later raw chunk) all the way to the job error."""
    monkeypatch.setenv("FLOW_IMAGE_ASYNC_RPC", "0")
    monkeypatch.setattr(crud, "_db_lock", schema._db_lock)
    wire._extensions[object()] = {}
    wire.responses[fb.RPC_GEN_IMAGE] = _raw(
        [["wrb.fr", fb.RPC_GEN_IMAGE, None, None, None, [7], "generic"]],
        [["e", 4, None, None, 300, UNUSUAL]])
    monkeypatch.setattr(operations, "_ops", operations.OperationService(wire, None))
    setup = (client, wire, ProductionOrchestrator(wire, rate_limiter=no_delay))
    job = await run_image(setup, await create_job(client))
    assert [call["rpcid"] for call in wire.calls] == [fb.RPC_GEN_IMAGE]
    assert job["status"] == "FAILED" and job["error"] == IMAGE_REJECTION
    assert (await requests_for(job["id"]))[0]["error_message"] == IMAGE_REJECTION


@pytest.mark.parametrize("error", [
    "FlowBatchError: PUBLIC_ERROR_SOMETHING_NEW: ogiZ0b failed: [3]",
    "Image generation returned no media url",
])
async def test_other_codes_keep_the_existing_outcome_unknown_behavior(flow_setup, error):
    client, flow, runner = flow_setup
    flow.generate_images = AsyncMock(return_value={"status": 502, "error": error})
    job = await run_image(flow_setup, await create_job(client))
    [req] = await requests_for(job["id"])
    assert req["status"] == "FAILED" and req["error_message"] == workflow.HOLD           # J: unchanged
    assert job["status"] == "WAITING_CONNECTION" and job["error"] == workflow.UNKNOWN
    assert UNUSUAL not in (job["error"] or "")


async def test_a_persisted_operation_keeps_poll_only_verification(flow_setup):
    """The rule applies to a rejected submit only: with an operation id, behavior is unchanged."""
    client, flow, runner = flow_setup
    job = await run_image(flow_setup, await create_job(client))
    req = next(r for r in await requests_for(job["id"]) if r["type"] == "GENERATE_VIDEO")
    await workflow.claim_generation(req["id"])
    op = str(uuid4())
    await crud.update_request(req["id"], request_id=op)
    await workflow.generation_failure(req["id"], {"error": f"FlowBatchError: {UNUSUAL}: x"})
    saved = await crud.get_request(req["id"])
    assert saved["status"] == "PENDING" and saved["request_id"] == op
    assert saved["error_message"] == workflow.POLL_WAIT
