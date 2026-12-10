"""Task 09B Auto Batch backend tests; no media execution is invoked."""
import asyncio
import io
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image

from agent.api.production import router
from agent.db import crud, production, production_batch, production_input, production_workflow as workflow, schema
from agent.models.production import ProductionAssetCreate
from agent.sdk.services import operations
from agent.services import production_assets
from agent.services.production_orchestrator import ProductionOrchestrator
from agent.worker import processor
from tests.unit.test_production_orchestrator import FakeFlow, no_delay

PROJECT_ID = "90000000-0000-4000-8000-000000000001"


@pytest.fixture
async def database(tmp_path, monkeypatch):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "input.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    monkeypatch.setattr(production_assets, "OUTPUT_DIR", tmp_path / "output")
    import agent.config
    monkeypatch.setattr(agent.config, "OUTPUT_DIR", tmp_path / "output")
    await schema.init_db()
    db = await schema.get_db()
    await db.execute("INSERT INTO project (id,name) VALUES (?,?)", (PROJECT_ID, "Input project"))
    await db.commit()
    yield db
    await schema.close_db()


@pytest.fixture
async def client(database):
    app = FastAPI(); app.include_router(router, prefix="/api")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as value:
        yield value


def picture(color):
    stream = io.BytesIO(); Image.new("RGB", (32, 24), color).save(stream, "PNG"); return stream.getvalue()


def plan(**overrides):
    value = {"name": "Task09B Acceptance", "flowkit_project_id": PROJECT_ID,
             "orientation": "HORIZONTAL", "material": "realistic",
             "image_prompt": "Place the product in a clean studio", "clip_prompts": ["Pan left", "Zoom in"],
             "kol_enabled": True}
    value.update(overrides); return value


async def create_plan(client, **overrides):
    response = await client.post("/api/production/input-batches", json=plan(**overrides), headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 201, response.text
    return response.json()


async def test_preset_snapshot_kol_isolated_across_two_refs_and_two_clips(client, database):
    from agent.db import production_preset
    preset_id = str(uuid4()); asset_id = str(uuid4())
    directory = production_preset.preset_dir(preset_id); directory.mkdir(parents=True)
    source = directory / f"{asset_id}.png"; source.write_bytes(picture("purple"))
    import hashlib, json
    sha = hashlib.sha256(source.read_bytes()).hexdigest()
    metadata = {"filename":"kol.png","extension":".png","size_bytes":len(source.read_bytes()),"sha256":sha,"local_verified":True,"content_type":"image/png"}
    await database.execute("""INSERT INTO production_preset(id,name,flowkit_project_id,orientation,material,image_prompt,clip_prompts,kol_enabled)
        VALUES(?,?,?,?,?,?,?,1)""", (preset_id,"Applied",""+PROJECT_ID,"HORIZONTAL","realistic","original image",json.dumps(["clip one","clip two"])))
    await database.execute("INSERT INTO production_preset_asset(id,preset_id,local_path,sha256,metadata) VALUES(?,?,?,?,?)", (asset_id,preset_id,str(source),sha,json.dumps(metadata)))
    await database.commit()
    payload = plan(image_prompt="original image", clip_prompts=["clip one","clip two"], preset_id=preset_id,
                   preset_name_at_creation="Applied", preset_kol_asset_id=asset_id)
    created = await client.post("/api/production/input-batches", json=payload, headers={"Idempotency-Key":str(uuid4())})
    assert created.status_code == 201, created.text
    batch = created.json(); assert batch["preset_id"] == preset_id and batch["preset_name_at_creation"] == "Applied"
    assert batch["kol_asset"] and Path(source) != Path(batch["kol_asset"].get("local_path", ""))
    refs = [("files", ("scissors.png", picture("red"), "image/png")), ("files", ("drill.png", picture("blue"), "image/png"))]
    batch = (await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files=refs)).json()
    changed = await client.patch(f"/api/production/presets/{preset_id}", json={"expected_updated_at": (await production_preset.get(preset_id))["updated_at"], "image_prompt":"new image", "clip_count":2, "clip_prompts":["new one","new two"]})
    assert changed.status_code == 200
    materialized = await client.post(f"/api/production/input-batches/{batch['id']}/materialize", headers={"Idempotency-Key":str(uuid4())})
    assert materialized.status_code == 200, materialized.text
    jobs = materialized.json()["jobs"]; assert len(jobs) == 2
    for job in jobs:
        assert job["image_prompt"] == "original image"
        assert [clip["prompt"] for clip in job["clips"]] == ["clip one","clip two"]
        assert [ref["reference_role"] for ref in job["references"]] == ["REF_A","KOL"]
    kol_paths = [next(ref["local_path"] for ref in job["references"] if ref["reference_role"] == "KOL") for job in jobs]
    assert len(set(kol_paths)) == 2 and all(path != str(source) for path in kol_paths)


async def test_create_idempotency_validation_and_optimistic_update(client, database):
    key = str(uuid4())
    first = await client.post("/api/production/input-batches", json=plan(), headers={"Idempotency-Key": key})
    retry = await client.post("/api/production/input-batches", json=plan(), headers={"Idempotency-Key": key})
    assert first.status_code == 201 and retry.status_code == 200 and first.json()["id"] == retry.json()["id"]
    assert (await client.post("/api/production/input-batches", json=plan(name="Other"), headers={"Idempotency-Key": key})).status_code == 409
    for clips in ([], ["x"] * 6, [" "]):
        assert (await client.post("/api/production/input-batches", json=plan(clip_prompts=clips), headers={"Idempotency-Key": str(uuid4())})).status_code == 422
    batch = first.json()
    changed = await client.patch(f"/api/production/input-batches/{batch['id']}", json={"expected_updated_at": batch["updated_at"], "name": "Updated"})
    assert changed.status_code == 200 and changed.json()["name"] == "Updated"
    assert (await client.patch(f"/api/production/input-batches/{batch['id']}", json={"expected_updated_at": batch["updated_at"], "name": "Lost"})).status_code == 409


async def test_upload_order_reorder_kol_replace_remove_and_security(client):
    batch = await create_plan(client)
    files = [("files", (f"product-{n}.png", picture(color), "image/png")) for n, color in enumerate(("red", "blue", "green"), 1)]
    uploaded = await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files=files)
    assert uploaded.status_code == 201, uploaded.text
    value = uploaded.json(); assert [i["position"] for i in value["items"]] == [1, 2, 3]
    assert len({i["ref_asset"]["sha256"] for i in value["items"]}) == 3
    ids = [i["id"] for i in value["items"]]
    ordered = await client.patch(f"/api/production/input-batches/{batch['id']}/items/order", json={"item_ids": ids[::-1]})
    assert [i["id"] for i in ordered.json()["items"]] == ids[::-1]
    first_kol = await client.put(f"/api/production/input-batches/{batch['id']}/kol", files={"files": ("kol.png", picture("black"), "image/png")})
    second_kol = await client.put(f"/api/production/input-batches/{batch['id']}/kol", files={"files": ("kol2.png", picture("white"), "image/png")})
    assert first_kol.json()["kol_asset"]["id"] != second_kol.json()["kol_asset"]["id"]
    assert (await client.get(second_kol.json()["kol_asset"]["file_url"])).status_code == 200
    removed = await client.delete(f"/api/production/input-batches/{batch['id']}/kol")
    assert removed.json()["kol_asset"] is None
    bad = await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files={"files": ("x.png", b"bad", "image/png")})
    assert bad.status_code == 422


async def test_no_media_materialization_acceptance_restart_and_guards(client, database):
    batch = await create_plan(client)
    files = [("files", (f"different-{n}.png", picture(color), "image/png")) for n, color in enumerate(("red", "blue", "green"), 1)]
    batch = (await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files=files)).json()
    batch = (await client.put(f"/api/production/input-batches/{batch['id']}/kol", files={"files": ("kol.png", picture("yellow"), "image/png")})).json()
    assert batch["summary"] == {"production_jobs_expected": 3, "generated_images_expected": 3,
        "generated_clips_expected": 6, "final_videos_expected": 3, "kol_images": 1,
        "draft": 0, "completed": 0, "failed": 0, "waiting": 0}
    key = str(uuid4())
    result = await client.post(f"/api/production/input-batches/{batch['id']}/materialize", headers={"Idempotency-Key": key})
    assert result.status_code == 200, result.text
    value = result.json(); assert value["lifecycle"] == "JOBS_CREATED" and len(value["jobs"]) == 3
    for position, job in enumerate(value["jobs"], 1):
        assert job["name"] == f"Task09B Acceptance - {position:02d}" and job["status"] == "DRAFT"
        assert job["image_prompt"] == plan()["image_prompt"]
        assert [c["prompt"] for c in job["clips"]] == ["Pan left", "Zoom in"]
        assert [r["reference_role"] for r in job["references"]] == ["REF_A", "KOL"]
        assert len({Path(r["local_path"]).parent.parent for r in job["references"]}) == 1
        assert not job["attempts"] and job["generated_image"] is None and job["final_video"] is None
    counts = {}
    for table in ("production_job", "production_attempt", "production_batch", "request", "video", "scene"):
        counts[table] = (await (await database.execute(f"SELECT count(*) FROM {table}")).fetchone())[0]
    assert counts == {"production_job": 3, "production_attempt": 0, "production_batch": 0, "request": 0, "video": 0, "scene": 0}
    retry = await client.post(f"/api/production/input-batches/{batch['id']}/materialize", headers={"Idempotency-Key": key})
    assert [j["id"] for j in retry.json()["jobs"]] == [j["id"] for j in value["jobs"]]
    assert (await client.patch(f"/api/production/input-batches/{batch['id']}", json={"expected_updated_at": value["updated_at"], "name": "Unsafe"})).status_code == 409
    assert (await client.delete(f"/api/production/input-batches/{batch['id']}/kol")).status_code == 409
    coordinator_id = str(uuid4())
    await database.execute("""INSERT INTO production_batch
        (id,idempotency_key,source,request_fingerprint,target,input_batch_id)
        VALUES (?,?,?,?,?,?)""", (coordinator_id, str(uuid4()), "SELECTED", "{}", "CLIPS", batch["id"]))
    await database.execute("""INSERT INTO production_batch_item
        (batch_id,job_id,position,last_error) VALUES (?,?,?,?)""",
        (coordinator_id, value["jobs"][0]["id"], 1, "coordinator transport unavailable"))
    await database.commit()
    detail = (await client.get(f"/api/production/input-batches/{batch['id']}")).json()
    first_execution = next(item for item in detail["execution"] if item["job_id"] == value["jobs"][0]["id"])
    assert first_execution["coordinator_batch_id"] == coordinator_id
    assert first_execution["coordinator_target"] == "CLIPS"
    assert first_execution["coordinator_error"] == "coordinator transport unavailable"
    await schema.close_db(); await schema.init_db()
    persisted = await client.get(f"/api/production/input-batches/{batch['id']}")
    assert [j["id"] for j in persisted.json()["jobs"]] == [j["id"] for j in value["jobs"]]
    restarted_execution = next(item for item in persisted.json()["execution"] if item["job_id"] == value["jobs"][0]["id"])
    assert restarted_execution["coordinator_error"] == "coordinator transport unavailable"


async def _settle(runner, jobs):
    """Drive only fake queue work until the persisted coordinator is idle."""
    for _ in range(12):
        await runner.tick()
        pending = []
        for job in jobs:
            video_id = (await production.get_job(job["id"]))["flowkit_video_id"]
            if video_id:
                pending.extend(r for r in await crud.list_requests(video_id=video_id) if r["status"] == "PENDING")
        if pending:
            for request in pending:
                await processor._process_one(request)
            continue
        await runner.tick()
        states = [(await production.get_job(job["id"]))["status"] for job in jobs]
        if all(state in ("DRAFT", "COMPLETED") for state in states):
            return


async def test_final_accepts_fresh_drafts_idempotently_and_runs_end_to_end(client, database, monkeypatch):
    """Run All/FINAL owns the full IMAGE -> CLIPS -> FINAL path from fresh DRAFTs."""
    monkeypatch.setattr(crud, "_db_lock", schema._db_lock)
    flow = FakeFlow()
    monkeypatch.setattr(operations, "_ops", operations.OperationService(flow, None))
    monkeypatch.setattr(operations, "VIDEO_POLL_INTERVAL", 0)
    finalized = []

    async def fake_finalize(job_id, _client, *, require_bound=False):
        job = await production.get_job(job_id)
        assert job["generated_image"]["status"] == "COMPLETED"
        assert all(clip["status"] == "COMPLETED" for clip in job["clips"])
        if job["status"] != "COMPLETED":
            finalized.append(job_id)
            async with workflow.transaction() as db:
                final_id = await production._insert_asset(db, job_id, ProductionAssetCreate(kind="FINAL_VIDEO"))
                await workflow._update(db, "production_asset", final_id, status="COMPLETED")
                await workflow._update(db, "production_job", job_id, final_video_asset_id=final_id)
                await workflow._state(db, job_id, "COMPLETED", "FINALIZING")
        return await production.get_job(job_id)

    monkeypatch.setattr("agent.services.production_finalize.finalize_job", fake_finalize)
    runner = ProductionOrchestrator(flow, rate_limiter=no_delay)
    batch = await create_plan(client, kol_enabled=False)
    files = [("files", (f"fresh-{n}.png", picture(color), "image/png"))
             for n, color in enumerate(("red", "blue"), 1)]
    await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files=files)
    materialized = (await client.post(
        f"/api/production/input-batches/{batch['id']}/materialize",
        headers={"Idempotency-Key": "fresh-final-materialize"},
    )).json()
    jobs = materialized["jobs"]
    assert all(job["status"] == "DRAFT" and job["generated_image"] is None for job in jobs)

    first = await production_input.execute(batch["id"], "FINAL", "fresh-final-run-all")
    repeated = await production_input.execute(batch["id"], "FINAL", "fresh-final-run-all")
    assert first["eligible_count"] == 2 and first["excluded_count"] == 0
    assert first["created"] is True and repeated["created"] is False
    assert first["batch"]["id"] == repeated["batch"]["id"]
    assert (await (await database.execute(
        "SELECT count(*) FROM production_batch WHERE input_batch_id=?", (batch["id"],)
    )).fetchone())[0] == 1

    await production_batch.dispatch_batch(first["batch"]["id"])
    await _settle(runner, jobs)
    completed = [await production.get_job(job["id"]) for job in jobs]
    assert all(job["status"] == "COMPLETED" for job in completed)
    assert all(job["execution_target"] == "FINAL" for job in completed)
    assert (len(flow.images), len(flow.videos), len(finalized)) == (2, 4, 2)

    with pytest.raises(production_input.InputValidationError, match="No eligible safe jobs"):
        await production_input.execute(batch["id"], "FINAL", "fresh-final-run-all")
    await production_batch.dispatch_batch(first["batch"]["id"])
    assert (len(flow.images), len(flow.videos), len(finalized)) == (2, 4, 2)
    assert (await (await database.execute(
        "SELECT count(*) FROM production_batch WHERE input_batch_id=?", (batch["id"],)
    )).fetchone())[0] == 1


async def test_final_keeps_archived_and_unsafe_failed_jobs_excluded(client, database):
    batch = await create_plan(client, kol_enabled=False)
    files = [("files", (f"guard-{n}.png", picture(color), "image/png"))
             for n, color in enumerate(("red", "blue", "green"), 1)]
    await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files=files)
    jobs = (await client.post(
        f"/api/production/input-batches/{batch['id']}/materialize",
        headers={"Idempotency-Key": "guard-final-materialize"},
    )).json()["jobs"]
    await database.execute("UPDATE production_job SET archived_at='now' WHERE id=?", (jobs[1]["id"],))
    await database.execute(
        "UPDATE production_job SET status='FAILED',current_stage='GENERATING_IMAGE' WHERE id=?",
        (jobs[2]["id"],),
    )
    await database.commit()

    result = await production_input.execute(batch["id"], "FINAL", "guard-final-run-all")
    assert result["eligible_count"] == 1 and result["excluded_count"] == 2
    assert [item["job_id"] for item in result["batch"]["items"]] == [jobs[0]["id"]]
    assert {item["reason"] for item in result["excluded"]} == {"archived", "cannot be retried safely"}
    assert all(item["job"]["status"] == "DRAFT" for item in result["batch"]["items"])
    assert (await (await database.execute("SELECT count(*) FROM request")).fetchone())[0] == 0


async def test_task09d_mixed_three_job_staged_acceptance(client, database, monkeypatch):
    """Explicit 3x2 acceptance: exact fake operation deltas, repeats, Run All and restart."""
    monkeypatch.setattr(crud, "_db_lock", schema._db_lock)
    flow = FakeFlow()
    monkeypatch.setattr(operations, "_ops", operations.OperationService(flow, None))
    monkeypatch.setattr(operations, "VIDEO_POLL_INTERVAL", 0)
    counters = {"finals": 0}

    async def fake_finalize(job_id, _client, *, require_bound=False):
        job = await production.get_job(job_id)
        assert job["generated_image"]["status"] == "COMPLETED"
        assert all(clip["status"] == "COMPLETED" for clip in job["clips"])
        if job["status"] == "COMPLETED":
            return job
        counters["finals"] += 1
        async with workflow.transaction() as db:
            final_id = await production._insert_asset(db, job_id, ProductionAssetCreate(kind="FINAL_VIDEO"))
            await workflow._update(db, "production_asset", final_id, status="COMPLETED")
            await workflow._update(db, "production_job", job_id, final_video_asset_id=final_id)
            await workflow._state(db, job_id, "COMPLETED", "FINALIZING")
        return await production.get_job(job_id)

    monkeypatch.setattr("agent.services.production_finalize.finalize_job", fake_finalize)
    runner = ProductionOrchestrator(flow, rate_limiter=no_delay)
    batch = await create_plan(client)
    files = [("files", (f"accept-{n}.png", picture(color), "image/png"))
             for n, color in enumerate(("red", "blue", "green"), 1)]
    await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files=files)
    await client.put(f"/api/production/input-batches/{batch['id']}/kol",
                     files={"files": ("kol.png", picture("yellow"), "image/png")})
    materialized = (await client.post(f"/api/production/input-batches/{batch['id']}/materialize",
                                      headers={"Idempotency-Key": "09d-materialize"})).json()
    jobs = materialized["jobs"]
    assert len(jobs) == 3 and all(len(job["clips"]) == 2 for job in jobs)

    # Persist mixed initial state through the real staged coordinator: fresh / image / image+clip1.
    await workflow.run_job(jobs[1]["id"], "IMAGE")
    await _settle(runner, [jobs[1]])
    await workflow.run_job(jobs[2]["id"], "IMAGE")
    await _settle(runner, [jobs[2]])
    # Seed one already-successful clip as persisted pre-existing work (no transport call).
    seeded = await production.get_job(jobs[2]["id"])
    first_clip = seeded["clips"][0]
    async with workflow.transaction() as db:
        clip_asset = await production._insert_asset(
            db, jobs[2]["id"], ProductionAssetCreate(kind="CLIP", clip_id=first_clip["id"])
        )
        await workflow._update(db, "production_asset", clip_asset, status="COMPLETED")
        await workflow._update(db, "production_clip", first_clip["id"], status="COMPLETED", output_asset_id=clip_asset)
    assert (len(flow.images), len(flow.videos), counters["finals"]) == (2, 0, 0)

    async def execute(target, key, selected_jobs=jobs):
        result = await production_input.execute(batch["id"], target, key)
        await production_batch.dispatch_batch(result["batch"]["id"])
        await _settle(runner, selected_jobs)
        return result

    # IMAGE adds only job1 image. Identical request/action is idempotent and does no work.
    image = await execute("IMAGE", "09d-image")
    assert image["eligible_count"] == 1 and image["excluded_count"] == 2
    assert (len(flow.images), len(flow.videos), counters["finals"]) == (3, 0, 0)
    with pytest.raises(production_input.InputValidationError):
        await production_input.execute(batch["id"], "IMAGE", "09d-image")
    assert (len(flow.images), len(flow.videos), counters["finals"]) == (3, 0, 0)

    # CLIPS generates exactly the five missing clips and neither images nor finals.
    clips = await execute("CLIPS", "09d-clips")
    assert clips["eligible_count"] == 3
    assert (len(flow.images), len(flow.videos), counters["finals"]) == (3, 5, 0)
    with pytest.raises(production_input.InputValidationError):
        await production_input.execute(batch["id"], "CLIPS", "09d-clips-repeat")
    assert (len(flow.images), len(flow.videos), counters["finals"]) == (3, 5, 0)

    # FINAL never generates; it only finalizes the three fully clip-complete jobs.
    final = await execute("FINAL", "09d-final")
    assert final["eligible_count"] == 3
    assert (len(flow.images), len(flow.videos), counters["finals"]) == (3, 5, 3)
    with pytest.raises(production_input.InputValidationError):
        await production_input.execute(batch["id"], "FINAL", "09d-final-repeat")

    # Reopen SQLite and reconcile coordinators: targets/boundaries survive; no duplicates.
    before = [(job["id"], job["execution_target"], job["boundary_state"], job["status"])
              for job in [await production.get_job(j["id"]) for j in jobs]]
    await schema.close_db(); await schema.init_db()
    await production_batch.recover_batches()
    await ProductionOrchestrator(flow, rate_limiter=no_delay).tick()
    after = [(job["id"], job["execution_target"], job["boundary_state"], job["status"])
             for job in [await production.get_job(j["id"]) for j in jobs]]
    assert after == before
    assert (len(flow.images), len(flow.videos), counters["finals"]) == (3, 5, 3)

    # A separate intentionally mixed persisted set proves ordinary Run All/FINAL compatibility.
    extra = []
    for count in (1, 5):
        response = await client.post("/api/production/jobs", json={
            "name": f"edge-{count}", "flowkit_project_id": PROJECT_ID,
            "orientation": "HORIZONTAL", "material": "realistic", "image_prompt": "safe fake",
            "clips": [{"position": n, "prompt": f"clip {n}"} for n in range(1, count + 1)],
            "references": [{"position": 1, "flow_media_id": "20000000-0000-4000-8000-000000000002"}],
        })
        assert response.status_code == 201
        extra.append(response.json())
    run_all_id, _ = await production_batch.create_batch(
        job_ids=[], run_all=True, idempotency_key="09d-run-all", target="FINAL"
    )
    await production_batch.dispatch_batch(run_all_id)
    await _settle(runner, extra)
    completed_extra = [await production.get_job(job["id"]) for job in extra]
    assert [len(job["clips"]) for job in completed_extra] == [1, 5]
    assert all(job["status"] == "COMPLETED" for job in completed_extra)
    assert (len(flow.images), len(flow.videos), counters["finals"]) == (5, 11, 5)
    await production_batch.dispatch_batch(run_all_id)
    assert (len(flow.images), len(flow.videos), counters["finals"]) == (5, 11, 5)


async def test_kol_required_and_materialization_concurrency(client):
    batch = await create_plan(client)
    batch = (await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files={"files": ("p.png", picture("red"), "image/png")})).json()
    assert (await client.post(f"/api/production/input-batches/{batch['id']}/materialize", headers={"Idempotency-Key": "same"})).status_code == 422
    await client.put(f"/api/production/input-batches/{batch['id']}/kol", files={"files": ("k.png", picture("blue"), "image/png")})
    responses = await asyncio.gather(*[client.post(f"/api/production/input-batches/{batch['id']}/materialize", headers={"Idempotency-Key": "same"}) for _ in range(2)])
    assert [r.status_code for r in responses] == [200, 200]
    assert responses[0].json()["jobs"][0]["id"] == responses[1].json()["jobs"][0]["id"]
