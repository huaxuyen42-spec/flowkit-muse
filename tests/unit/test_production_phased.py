"""Phased Batch TASK 02: whole-batch images, review gate and single-image regeneration.

Real SQLite + HTTP + worker/OperationService; Google Flow is replaced by a fake.
"""
from uuid import uuid4

import aiosqlite
import pytest

from agent.db import crud, production, production_batch, production_input, production_phased, schema
from agent.sdk.services import operations
from agent.services.production_orchestrator import ProductionOrchestrator
from tests.unit.test_production_input import PROJECT_ID, client, create_plan, database, picture, _settle  # noqa: F401
from tests.unit.test_production_orchestrator import FakeFlow, no_delay


class VersionedFlow(FakeFlow):
    """Every image generation returns a distinct media id so versions are distinguishable."""

    async def generate_images(self, **kw):
        self.images.append(kw)
        media = str(uuid4())
        return {'data': {'media': [{'name': media, 'image': {'generatedImage': {
            'mediaId': media, 'fifeUrl': f'https://example.com/image/{media}'}}}]}}


@pytest.fixture
async def phased(client, database, monkeypatch):
    monkeypatch.setattr(crud, "_db_lock", schema._db_lock)
    monkeypatch.setattr("agent.services.production_finalize.finalize_job", pytest.fail)
    # A live Flow tab/connection, as the real runtime requires for manual
    # regeneration clicks; individual tests re-patch for refusal cases.
    from agent.services.flow_client import FlowClient

    async def _live_target(self, project_id, persisted=None):
        return dict(project_id=project_id, account_path='/u/2', tab_id=88,
                    connection_id='dddddddd-dddd-4eee-8fff-000000000099')
    monkeypatch.setattr(FlowClient, 'manual_regenerate_target', _live_target)
    monkeypatch.setattr(FlowClient, 'connected', property(lambda self: True))
    flow = VersionedFlow()
    # The worker resolves the P0 fail-closed binding through its own client name;
    # share the fake so recorded targets are verified by `flow.tabs` instead of
    # the real extension transport. `binding_capable=False` keeps the historical
    # unbound routing for jobs that never recorded a target, exactly like an
    # extension build that cannot report sessions. This is the live tab
    # `_live_target` returns.
    flow.tabs = [{'binding': dict(project_id=PROJECT_ID, account_path='/u/2', tab_id=88,
                                  connection_id='dddddddd-dddd-4eee-8fff-000000000099'),
                  'name': 'Flow tab'}]
    flow.binding_capable = False
    flow.has_bound_connection = lambda connection_id: True

    async def _list_flow_tabs():
        return {'tabs': list(flow.tabs), 'errors': []}
    flow.list_flow_tabs = _list_flow_tabs
    monkeypatch.setattr('agent.worker.processor.get_flow_client', lambda: flow)
    monkeypatch.setattr(operations, "_ops", operations.OperationService(flow, None))
    runner = ProductionOrchestrator(flow, rate_limiter=no_delay)
    return client, flow, runner


async def materialized(client, count=3, *, review_mode='PHASED', **overrides):
    batch = await create_plan(client, kol_enabled=False, review_mode=review_mode, **overrides)
    files = [("files", (f"product-{n}.png", picture(color), "image/png"))
             for n, color in enumerate(("red", "green", "blue", "white")[:count], 1)]
    assert (await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files=files)).status_code == 201
    response = await client.post(f"/api/production/input-batches/{batch['id']}/materialize",
                                 headers={"Idempotency-Key": f"phased-{batch['id']}"})
    assert response.status_code == 200, response.text
    return response.json()


async def generate_all_images(runner, batch):
    run = await production_input.execute(batch["id"], "IMAGE", f"phased-image-{batch['id']}")
    await production_batch.dispatch_batch(run["batch"]["id"])
    await _settle(runner, batch["jobs"])


async def review(client, batch):
    response = await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")
    assert response.status_code == 200, response.text
    return response.json()


async def all_requests(jobs):
    rows = []
    for job in jobs:
        video_id = (await production.get_job(job["id"]))["flowkit_video_id"]
        rows.extend(await crud.list_requests(video_id=video_id) if video_id else [])
    return rows


async def test_whole_batch_images_stop_before_any_video(phased):
    client, flow, runner = phased
    batch = await materialized(client, 3)
    assert batch["review_mode"] == "PHASED"
    assert all(job["review_mode"] == "PHASED" for job in batch["jobs"])
    assert (await review(client, batch))["phase"] == "IMAGE_GENERATION"

    await generate_all_images(runner, batch)
    jobs = [await production.get_job(job["id"]) for job in batch["jobs"]]
    assert all(j["status"] == "DRAFT" and j["boundary_state"] == "IMAGE_READY" for j in jobs)
    assert len(flow.images) == 3 and flow.videos == []
    state = await review(client, batch)
    assert state["phase"] == "IMAGES_READY" and state["counts"]["READY"] == 3
    assert [i["position"] for i in state["items"]] == [1, 2, 3]
    assert all(len(i["versions"]) == 1 and i["versions"][0]["status"] == "READY" for i in state["items"])

    # No generic path may pass the image boundary before review.
    with pytest.raises(production_input.InputValidationError, match="Phased batches only generate images"):
        await production_input.execute(batch["id"], "CLIPS", "phased-clips")
    with pytest.raises(production_input.InputValidationError, match="Phased batches only generate images"):
        await production_input.execute(batch["id"], "FINAL", "phased-final")
    rerun = await client.post(f"/api/production/jobs/{jobs[0]['id']}/run")
    assert rerun.status_code == 202 and rerun.json()["execution_target"] == "IMAGE"
    await _settle(runner, batch["jobs"])
    assert flow.videos == [] and not [r for r in await all_requests(jobs) if r["type"] == "GENERATE_VIDEO"]
    assert (await production.get_job(jobs[0]["id"]))["boundary_state"] == "IMAGE_READY"


async def test_regenerate_one_image_auto_selects_new_version_and_leaves_others_untouched(phased):
    client, flow, runner = phased
    batch = await materialized(client, 3)
    await generate_all_images(runner, batch)
    state = await review(client, batch)
    first, second, third = state["items"]
    # Every finished image is used by default; the batch may continue without any approval click.
    assert all(i["image_state"] == "READY" and i["selection"] == "AUTO" and i["ready_for_video"] for i in state["items"])
    assert state["phase"] == "IMAGES_READY" and state["can_continue"]
    url = f"/api/production/input-batches/{batch['id']}/phased"
    before = {r["id"] for r in await all_requests(batch["jobs"])}

    regen = await client.post(f"{url}/jobs/{second['job_id']}/image/regenerate",
                              json={"expected_asset_id": second["current_asset_id"], "image_prompt": "Product on a marble table"})
    assert regen.status_code == 202, regen.text
    new = [r for r in await all_requests(batch["jobs"]) if r["id"] not in before]
    scene = (await production.get_job(second["job_id"]))["clips"][0]["flowkit_scene_id"]
    assert [(r["type"], r["scene_id"]) for r in new] == [("REGENERATE_IMAGE", scene)]
    item = next(i for i in regen.json()["items"] if i["job_id"] == second["job_id"])
    assert [v["status"] for v in item["versions"]] == ["READY", "GENERATING"]
    assert [v["prompt"] for v in item["versions"]] == ["Place the product in a clean studio", "Product on a marble table"]
    assert item["image_state"] == "REGENERATING" and not item["can_regenerate"] and not item["ready_for_video"]
    # A regenerating product is never silently passed on with its old image.
    assert regen.json()["can_continue"] and regen.json()["eligible_count"] == 2
    assert regen.json()["phase"] == "IMAGE_GENERATION"

    # One active version per job: a double click, a stale view and a version switch are refused.
    again = await client.post(f"{url}/jobs/{second['job_id']}/image/regenerate", json={"expected_asset_id": item["current_asset_id"]})
    assert again.status_code == 409
    switch = await client.post(f"{url}/jobs/{second['job_id']}/image/select", json={"asset_id": second["current_asset_id"]})
    assert switch.status_code == 409

    await _settle(runner, batch["jobs"])
    assert len(flow.images) == 4 and "marble table" in flow.images[-1]["prompt"]
    state = await review(client, batch)
    after = {i["job_id"]: i for i in state["items"]}
    v1, v2 = after[second["job_id"]]["versions"]
    assert after[second["job_id"]]["selected_asset_id"] == v2["asset_id"] and after[second["job_id"]]["selection"] == "AUTO"
    assert state["can_continue"]
    stale = await client.post(f"{url}/jobs/{second['job_id']}/image/regenerate", json={"expected_asset_id": v1["asset_id"]})
    assert stale.status_code == 409
    for other in (first, third):
        assert [v["asset_id"] for v in after[other["job_id"]]["versions"]] == [other["current_asset_id"]]
        assert after[other["job_id"]]["selected_asset_id"] == other["current_asset_id"]

    # "Dùng phiên bản này": go back to v1; the exact asset is stored and old files are kept.
    chosen = await client.post(f"{url}/jobs/{second['job_id']}/image/select", json={"asset_id": v1["asset_id"]})
    assert chosen.status_code == 200, chosen.text
    item = next(i for i in chosen.json()["items"] if i["job_id"] == second["job_id"])
    assert (item["selected_asset_id"], item["selection"]) == (v1["asset_id"], "MANUAL")
    job = await production.get_job(second["job_id"])
    assert job["approved_image_asset_id"] == job["generated_image_asset_id"] == v1["asset_id"]
    assert all(a["status"] == "COMPLETED" for a in job["assets"] if a["id"] in (v1["asset_id"], v2["asset_id"]))
    assert job["image_prompt"] == "Product on a marble table"


async def test_select_rejects_foreign_or_unfinished_versions(phased):
    client, _, runner = phased
    batch = await materialized(client, 2)
    await generate_all_images(runner, batch)
    first, second = (await review(client, batch))["items"]
    url = f"/api/production/input-batches/{batch['id']}/phased/jobs"
    crossed = await client.post(f"{url}/{second['job_id']}/image/select", json={"asset_id": first["current_asset_id"]})
    assert crossed.status_code == 409
    assert (await production.get_job(second["job_id"]))["approved_image_asset_id"] is None
    foreign = await client.post(f"{url}/{uuid4()}/image/select", json={"asset_id": first["current_asset_id"]})
    assert foreign.status_code == 404


async def test_selected_version_survives_reload_and_restart(phased):
    client, _, runner = phased
    batch = await materialized(client, 2)
    await generate_all_images(runner, batch)
    first, _ = (await review(client, batch))["items"]
    url = f"/api/production/input-batches/{batch['id']}/phased/jobs/{first['job_id']}/image"
    await client.post(f"{url}/regenerate", json={"expected_asset_id": first["current_asset_id"]})
    await _settle(runner, batch["jobs"])
    await client.post(f"{url}/select", json={"asset_id": first["current_asset_id"]})
    before = await review(client, batch)
    await schema.close_db()  # a fresh connection sees only what was committed
    after = await review(client, batch)
    assert after == before
    assert (after["items"][0]["selected_asset_id"], after["items"][0]["selection"]) == (first["current_asset_id"], "MANUAL")


async def test_failed_image_blocks_continue_until_regenerated(phased, monkeypatch):
    client, flow, runner = phased
    batch = await materialized(client, 2)
    original = flow.generate_images
    calls = []

    async def first_fails(**kw):
        calls.append(kw)
        if len(calls) == 1:
            flow.images.append(kw)
            return {"error": "Operation failed"}
        return await original(**kw)

    monkeypatch.setattr(flow, "generate_images", first_fails)
    await generate_all_images(runner, batch)
    await runner.tick()
    state = await review(client, batch)
    failed = next(i for i in state["items"] if i["image_state"] == "FAILED")
    assert failed["error"] == "Tạo ảnh lỗi. Bấm Tạo lại để thử lại."
    assert failed["can_regenerate"] and not failed["ready_for_video"] and failed["selected_asset_id"] is None
    assert state["can_continue"] and state["eligible_count"] == 1
    assert state["phase"] == "IMAGE_REVIEW"

    url = f"/api/production/input-batches/{batch['id']}/phased"
    regen = await client.post(f"{url}/jobs/{failed['job_id']}/image/regenerate", json={"expected_asset_id": failed["current_asset_id"]})
    assert regen.status_code == 202, regen.text
    await _settle(runner, batch["jobs"])
    await runner.tick()
    state = await review(client, batch)
    item = next(i for i in state["items"] if i["job_id"] == failed["job_id"])
    assert [v["status"] for v in item["versions"]] == ["FAILED", "READY"]
    assert item["image_state"] == "READY" and item["selected_asset_id"] == item["current_asset_id"]
    assert state["can_continue"] and flow.videos == []


async def test_auto_mode_is_unchanged(phased):
    client, _, _ = phased
    key = str(uuid4())
    from tests.unit.test_production_input import plan
    omitted = await client.post("/api/production/input-batches", json=plan(kol_enabled=False), headers={"Idempotency-Key": key})
    explicit = await client.post("/api/production/input-batches", json=plan(kol_enabled=False, review_mode="AUTO"), headers={"Idempotency-Key": key})
    assert omitted.status_code == 201 and explicit.status_code == 200
    assert omitted.json()["id"] == explicit.json()["id"] and omitted.json()["review_mode"] == "AUTO"
    phased_same_key = await client.post("/api/production/input-batches", json=plan(kol_enabled=False, review_mode="PHASED"), headers={"Idempotency-Key": key})
    assert phased_same_key.status_code == 409

    batch = omitted.json()
    files = [("files", ("auto.png", picture("red"), "image/png"))]
    await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files=files)
    batch = (await client.post(f"/api/production/input-batches/{batch['id']}/materialize", headers={"Idempotency-Key": "auto-m"})).json()
    assert batch["jobs"][0]["review_mode"] == "AUTO"
    run = await client.post(f"/api/production/jobs/{batch['jobs'][0]['id']}/run")
    assert run.json()["execution_target"] == "FINAL"
    refused = await client.post(f"/api/production/input-batches/{batch['id']}/phased/jobs/{batch['jobs'][0]['id']}/image/select",
                                json={"asset_id": str(uuid4())})
    assert refused.status_code == 409


async def test_additive_migration_keeps_existing_rows_auto(tmp_path):
    db = await aiosqlite.connect(tmp_path / "legacy.db")
    await db.executescript("""
        CREATE TABLE production_job (id TEXT PRIMARY KEY, status TEXT NOT NULL);
        CREATE TABLE production_input_batch (id TEXT PRIMARY KEY);
        INSERT INTO production_job VALUES ('old-job','COMPLETED');
        INSERT INTO production_input_batch VALUES ('old-plan');
    """)
    await production_phased.migrate(db)
    await production_phased.migrate(db)  # restart-safe
    job = await (await db.execute("SELECT status,review_mode,approved_image_asset_id FROM production_job")).fetchone()
    plan = await (await db.execute("SELECT review_mode FROM production_input_batch")).fetchone()
    assert tuple(job) == ("COMPLETED", "AUTO", None) and tuple(plan) == ("AUTO",)
    await db.close()


async def test_manual_retry_upload_for_failed_reference(phased, database):
    """FAILED@PREPARING with the 5-attempt automatic chain exhausted: the review
    offers exactly one manual upload retry per click, the server re-checks
    eligibility (double-click refused), the orchestrator claims the attempt on
    the current connection and a successful upload continues into the first
    image generation. History is preserved; the automatic chain is not reset."""
    from agent.db import production_workflow as workflow
    client, flow, runner = phased
    batch = await materialized(client, 1)
    job_id = batch['jobs'][0]['id']
    # First reconcile runs for real (mapping + first upload claim); the upload
    # answers unclear exactly like the Production incident.
    original_upload = flow.upload_image
    calls = []

    async def flaky_upload(encoded=None, **kw):
        calls.append(kw)
        if len(calls) == 1:
            return {'error': 'RPC MASEQ: CAPTCHA_TIMEOUT'}
        return await original_upload(encoded, **kw)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(flow, 'upload_image', flaky_upload)
    run = await production_input.execute(batch['id'], 'IMAGE', f'manualup-{batch["id"]}')
    await production_batch.dispatch_batch(run['batch']['id'])
    await runner.tick()
    assert len(calls) == 1
    job = await production.get_job(job_id)
    ref = job['references'][0]
    assert [a['status'] for a in job['attempts'] if a['stage'] == 'PREPARING'] == ['PROCESSING']

    # Surgery to the exhausted-chain shape: close attempt 1 and add four more
    # terminally-failed attempts (history style of the automatic recovery).
    async with workflow.transaction() as db:
        first = [a for a in (await production._get_job(db, job_id))['attempts']
                 if a['stage'] == 'PREPARING'][-1]
        await workflow._update(db, 'production_attempt', first['id'], status='FAILED')
        for _ in range(4):
            await workflow._new_attempt(db, job_id, 'PREPARING', asset_id=ref['id'], dispatched=True)
            last = [a for a in (await production._get_job(db, job_id))['attempts']
                    if a['stage'] == 'PREPARING'][-1]
            await workflow._update(db, 'production_attempt', last['id'], status='FAILED')
        await workflow._update(db, 'production_job', job_id, status='FAILED',
                               current_stage='PREPARING', boundary_state=None)

    review = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()
    assert review['items'][0]['can_retry_upload'] is True

    url = f"/api/production/input-batches/{batch['id']}/phased/jobs/{job_id}/retry-upload"
    assert (await client.post(url)).status_code == 202
    job = await production.get_job(job_id)
    attempts = [a for a in job['attempts'] if a['stage'] == 'PREPARING']
    assert len(attempts) == 6
    assert attempts[-1]['status'] == 'PENDING' and not attempts[-1]['dispatched_at']
    assert [a['status'] for a in attempts[:5]] == ['FAILED'] * 5  # history intact
    # While the queued attempt exists, the button state and the API both refuse.
    mid = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()['items'][0]
    assert mid['can_retry_upload'] is False
    duplicate = await client.post(url)
    assert duplicate.status_code == 409
    assert len([a for a in (await production.get_job(job_id))['attempts']
                if a['stage'] == 'PREPARING']) == 6

    # The orchestrator claims it exactly once; success continues the workflow.
    assert flow.uploads == []
    await runner.tick()
    assert len(calls) == 2 and len(flow.uploads) == 1
    monkeypatch.undo()
    job = await production.get_job(job_id)
    assert job['references'][0]['flow_media_id']
    await runner.tick()
    await _settle(runner, batch['jobs'])
    final = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()['items'][0]
    assert final['image_state'] == 'READY'
    assert final['can_retry_upload'] is False


async def test_manual_retry_upload_hidden_for_other_states(phased, database):
    """READY image jobs and image-generation failures never offer the manual
    upload retry; the API refuses them too."""
    from agent.db import production_workflow as workflow
    client, flow, runner = phased
    batch = await materialized(client, 1)
    job_id = batch['jobs'][0]['id']
    url = f"/api/production/input-batches/{batch['id']}/phased/jobs/{job_id}/retry-upload"

    await generate_all_images(runner, batch)
    ready = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()['items'][0]
    assert ready['image_state'] == 'READY' and ready['can_retry_upload'] is False

    async with workflow.transaction() as db:
        await workflow._update(db, 'production_job', job_id, execution_target='IMAGE',
                               status='FAILED', current_stage='GENERATING_IMAGE')
    generating = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()['items'][0]
    assert generating['can_retry_upload'] is False
    assert (await client.post(url)).status_code == 409


async def test_manual_retry_upload_closes_expired_unclear_hold(phased, database):
    """The REAL incident shape: reconcile's FAILED early-exit parks the job
    before the upload block, leaving the last unclear upload PROCESSING forever.
    Eligibility treats an unclear hold past 180s as actionable; the click closes
    it fail-closed (evidence kept) and queues exactly one fresh attempt. A young
    hold is never eligible."""
    from datetime import datetime, timedelta, timezone
    from agent.db import production_workflow as workflow
    from agent.db.production_workflow import UPLOAD_VERIFY_TIMEOUT
    client, flow, runner = phased
    batch = await materialized(client, 1)
    job_id = batch['jobs'][0]['id']
    original_upload = flow.upload_image
    calls = []

    async def flaky_upload(encoded=None, **kw):
        calls.append(kw)
        if len(calls) == 1:
            return {'error': 'RPC MASEQ: CAPTCHA_TIMEOUT'}
        return await original_upload(encoded, **kw)
    import pytest as _pytest
    patch = _pytest.MonkeyPatch()
    patch.setattr(flow, 'upload_image', flaky_upload)
    run = await production_input.execute(batch['id'], 'IMAGE', f'expired-hold-{batch["id"]}')
    await production_batch.dispatch_batch(run['batch']['id'])
    await runner.tick()          # first upload, unclear
    aged = (datetime.now(timezone.utc) - timedelta(seconds=UPLOAD_VERIFY_TIMEOUT + 60)).isoformat()
    fresh = datetime.now(timezone.utc).isoformat()

    async with workflow.transaction() as db:
        first = [a for a in (await production._get_job(db, job_id))['attempts']
                 if a['stage'] == 'PREPARING'][-1]
        await workflow._update(db, 'production_attempt', first['id'], status='FAILED')
        # Attempt 2 is the stuck unclear hold: young first, then aged.
        await workflow._new_attempt(db, job_id, 'PREPARING', asset_id=(await production._get_job(db, job_id))['references'][0]['id'], dispatched=True)
        second = [a for a in (await production._get_job(db, job_id))['attempts']
                  if a['stage'] == 'PREPARING'][-1]
        await workflow._update(db, 'production_attempt', second['id'],
                               error='Reference upload unconfirmed (CAPTCHA_TIMEOUT). Outcome unclear.')
        await workflow._update(db, 'production_job', job_id, status='FAILED',
                               current_stage='PREPARING', boundary_state=None)
    url = f"/api/production/input-batches/{batch['id']}/phased/jobs/{job_id}/retry-upload"

    async def set_age(attempt_id, iso):
        await database.execute('UPDATE production_attempt SET dispatched_at=? WHERE id=?', (iso, attempt_id))
        await database.commit()

    # Young unclear hold: not eligible, the API refuses, no third upload.
    await set_age(second['id'], fresh)
    review = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()['items'][0]
    assert review['can_retry_upload'] is False
    assert (await client.post(url)).status_code == 409
    assert len(calls) == 1

    # The same hold aged past 180s: eligible; the click closes it and queues one.
    await set_age(second['id'], aged)
    review = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()['items'][0]
    assert review['can_retry_upload'] is True
    assert (await client.post(url)).status_code == 202
    job = await production.get_job(job_id)
    attempts = [a for a in job['attempts'] if a['stage'] == 'PREPARING']
    assert [a['status'] for a in attempts] == ['FAILED', 'FAILED', 'PENDING']
    assert 'CAPTCHA_TIMEOUT' in attempts[1]['error']  # evidence kept

    # The orchestrator claims it and the workflow continues into generation.
    await runner.tick()
    assert len(calls) == 2 and len(flow.uploads) == 1  # exactly one retry upload
    await runner.tick()
    await _settle(runner, batch['jobs'])
    final = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()['items'][0]
    assert final['image_state'] == 'READY'
    patch.undo()


async def test_manual_retry_upload_dispatches_rpc_with_stale_job_binding(phased, database):
    """The REAL #06 incident, end to end: the job's frozen flow_target points at
    a dead connection (extension reconnected), so the orchestrator's upload used
    to be rejected instantly (FLOW_TARGET_CONNECTION_MISMATCH classified as
    UNCONFIRMED_RESPONSE) with ZERO RPC sent. With the dead-binding fallback the
    retry click's upload is actually dispatched on the CURRENT connection and
    the workflow continues into first-image generation."""
    from agent.db import production_workflow as workflow
    client, flow, runner = phased
    batch = await materialized(client, 1)
    job_id = batch['jobs'][0]['id']
    original_upload = flow.upload_image
    calls = []

    async def flaky_upload(encoded=None, **kw):
        calls.append(kw)
        if len(calls) == 1:
            return {'error': 'RPC MASEQ: CAPTCHA_TIMEOUT'}
        return await original_upload(encoded, **kw)
    import pytest as _pytest
    patch = _pytest.MonkeyPatch()
    patch.setattr(flow, 'upload_image', flaky_upload)

    fresh = '31000000-0000-4000-8000-000000000031'

    async def fresh_target(project_id, persisted=None):
        return dict(project_id=project_id, account_path='/u/2', tab_id=42, connection_id=fresh)
    flow.has_bound_connection = lambda connection_id: connection_id == fresh
    flow.manual_regenerate_target = fresh_target
    flow.tabs = [{'binding': dict(project_id=PROJECT_ID, account_path='/u/2', tab_id=42,
                                  connection_id=fresh), 'name': 'Flow tab'}]

    # Real first tick: mapping + first upload claim, answering unclear.
    run = await production_input.execute(batch['id'], 'IMAGE', f'stale-bind-{batch["id"]}')
    await production_batch.dispatch_batch(run['batch']['id'])
    await runner.tick()
    assert len(calls) == 1

    # The exhausted stuck chain + a dead frozen job binding (the incident shape).
    async with workflow.transaction() as db:
        first = [a for a in (await production._get_job(db, job_id))['attempts']
                 if a['stage'] == 'PREPARING'][-1]
        await workflow._update(db, 'production_attempt', first['id'], status='FAILED')
        ref = (await production._get_job(db, job_id))['references'][0]
        for _ in range(4):
            await workflow._new_attempt(db, job_id, 'PREPARING', asset_id=ref['id'], dispatched=True)
            last = [a for a in (await production._get_job(db, job_id))['attempts']
                    if a['stage'] == 'PREPARING'][-1]
            await workflow._update(db, 'production_attempt', last['id'], status='FAILED')
        await workflow._update(db, 'production_job', job_id, status='FAILED',
                               current_stage='PREPARING', boundary_state=None,
                               flow_target=__import__('json').dumps(dict(
                                   project_id=ref and (await production._get_job(db, job_id))['flowkit_project_id'],
                                   account_path='/u/2', tab_id=1,
                                   connection_id='31000000-0000-4000-8000-00000000dead')))

    url = f"/api/production/input-batches/{batch['id']}/phased/jobs/{job_id}/retry-upload"
    assert (await client.post(url)).status_code == 202
    assert len(flow.uploads) == 0  # nothing sent yet: the orchestrator must claim it
    await runner.tick()
    # The upload RPC was ACTUALLY dispatched (not just an attempt row), through
    # the freshly resolved same-project target on the current connection.
    assert len(calls) == 2 and len(flow.uploads) == 1
    job = await production.get_job(job_id)
    assert job['references'][0]['flow_media_id']
    # P0 self-heals a dead frozen binding to the verified same-project tab.
    row = await (await database.execute('SELECT flow_target FROM production_job WHERE id=?', (job_id,))).fetchone()
    assert fresh in row['flow_target']
    # Success continues into the first image generation.
    await runner.tick()
    await _settle(runner, batch['jobs'])
    final = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()['items'][0]
    assert final['image_state'] == 'READY'
    patch.undo()
