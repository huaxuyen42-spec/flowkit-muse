"""UI-02.1: disposable DBs only. No live worker, backend or Flow traffic."""
import asyncio
import json
from uuid import uuid4

import pytest
from agent.db import production_input_edit as edits, production_input, production_batch, production_workflow as workflow, schema
from agent.models.production import ProductionDraftBatchUpdate
from tests.unit.test_production_input import database, client, create_plan, picture, PROJECT_ID


async def drafts(client, kol=True):
    plan = await create_plan(client, kol_enabled=kol, video_model_key="veo_3_1_i2v_lite")
    url = f"/api/production/input-batches/{plan['id']}"
    await client.post(url + "/ref-a", files=[("files", (f"ref{i}.png", picture(color), "image/png")) for i, color in enumerate(("red", "blue"))])
    if kol:
        await client.put(url + "/kol", files={"files": ("kol.png", picture("white"), "image/png")})
    response = await client.post(url + "/materialize", headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 200, response.text
    return url, (await client.get(url + "/draft-edit")).json()


def body(snapshot, **overrides):
    b = snapshot["batch"]
    return {**{k: b[k] for k in ("name", "flowkit_project_id", "orientation", "material", "image_prompt", "clip_prompts", "kol_enabled", "video_model_key", "preset_id", "preset_name_at_creation")},
            "expected_revision": snapshot["revision"], **overrides}


async def test_atomic_edit_preserves_jobs_assets_mappings_and_reopen(client, database):
    url, before = await drafts(client)
    assert before["editable"]
    response = await client.patch(url + "/draft-edit", json=body(before, name="Edited", image_prompt="New image", clip_prompts=["Changed first", before["batch"]["clip_prompts"][1]], video_model_key="abra_i2v_8s", orientation="VERTICAL", material="anime"))
    assert response.status_code == 200, response.text
    after = response.json(); assert after["editable"] and after["revision"] != before["revision"]
    assert after["batch"]["items"] == before["batch"]["items"]
    assert after["batch"]["kol_asset"] == before["batch"]["kol_asset"]
    for old, job in zip(before["batch"]["jobs"], after["batch"]["jobs"]):
        assert job["id"] == old["id"] and job["assets"] == old["assets"]
        assert [c["id"] for c in job["clips"]] == [c["id"] for c in old["clips"]]
        assert [c["prompt"] for c in job["clips"]] == ["Changed first", old["clips"][1]["prompt"]]
        assert job["video_model_key"] == "abra_i2v_8s" and job["orientation"] == "VERTICAL"
        assert job["material"] == "anime" and job["image_prompt"] == "New image"
        assert job["status"] == "DRAFT" and not job["attempts"] and not job["flowkit_video_id"]
    assert (await (await database.execute("SELECT count(*) FROM request")).fetchone())[0] == 0
    await schema.close_db()
    reopened = (await client.get(url + "/draft-edit")).json()
    assert reopened == after


async def test_clip_resize_preserves_surviving_ids_and_never_creates_jobs(client):
    url, before = await drafts(client, kol=False)
    grow = (await client.patch(url + "/draft-edit", json=body(before, clip_prompts=["a", "b", "c", "d", "e"]))).json()
    assert grow["editable"] and len(grow["batch"]["jobs"]) == 2
    for old, job in zip(before["batch"]["jobs"], grow["batch"]["jobs"]):
        assert [c["id"] for c in job["clips"][:2]] == [c["id"] for c in old["clips"]]
        assert [c["position"] for c in job["clips"]] == [1, 2, 3, 4, 5]
    shrink = (await client.patch(url + "/draft-edit", json=body(grow, clip_prompts=["a"]))).json()
    assert shrink["batch"]["summary"]["generated_clips_expected"] == 2
    assert all(j["clips"][0]["id"] == old["clips"][0]["id"] for j, old in zip(shrink["batch"]["jobs"], before["batch"]["jobs"]))


async def test_stale_revision_and_kol_mutation_fail_without_partial_updates(client):
    url, before = await drafts(client)
    for overrides in ({"expected_revision": "0" * 64}, {"kol_enabled": False}, {"preset_kol_asset_id": str(uuid4())}, {"clip_prompts": []}):
        response = await client.patch(url + "/draft-edit", json=body(before, **overrides))
        assert response.status_code in (409, 422)
        assert (await client.get(url + "/draft-edit")).json() == before


async def test_failure_mid_transaction_rolls_back_every_snapshot(client, database):
    url, before = await drafts(client)
    second = before["batch"]["jobs"][1]["id"]
    await database.execute(f"CREATE TRIGGER reject_second BEFORE UPDATE ON production_job WHEN OLD.id='{second}' BEGIN SELECT RAISE(ABORT, 'test failure'); END")
    await database.commit()
    with pytest.raises(Exception, match="test failure"):
        await edits.update(before["batch"]["id"], ProductionDraftBatchUpdate(**body(before, image_prompt="Must rollback")))
    assert (await client.get(url + "/draft-edit")).json() == before


@pytest.mark.parametrize("evidence", ["attempt", "coordinator", "clip_claim", "output", "reference_upload", "mapped_video", "started", "completed", "divergent"])
async def test_draft_label_is_insufficient_and_whole_batch_fails_closed(client, database, evidence):
    url, before = await drafts(client)
    job = before["batch"]["jobs"][1]; jid = job["id"]
    if evidence == "attempt":
        await database.execute("INSERT INTO production_attempt(id,job_id,stage,attempt_number,status,external_operation_id) VALUES(?,?,'PREPARING',1,'FAILED',?)", (str(uuid4()), jid, str(uuid4())))
    elif evidence == "coordinator":
        await production_batch.create_batch(job_ids=[jid], run_all=False, idempotency_key=str(uuid4()))
    elif evidence == "clip_claim":
        await database.execute("UPDATE production_clip SET status='PROCESSING' WHERE id=?", (job["clips"][0]["id"],))
    elif evidence == "output":
        await database.execute("INSERT INTO production_asset(id,job_id,kind) VALUES(?,?,'GENERATED_IMAGE')", (str(uuid4()), jid))
    elif evidence == "reference_upload":
        await database.execute("UPDATE production_asset SET flow_media_id=? WHERE id=?", (str(uuid4()), job["references"][0]["id"]))
    elif evidence == "mapped_video":
        # A populated effective prompt is workflow preparation evidence, even without status advancement.
        await database.execute("UPDATE production_clip SET effective_prompt='mapped' WHERE job_id=?", (jid,))
    elif evidence == "divergent":
        await database.execute("UPDATE production_job SET image_prompt='single job edit' WHERE id=?", (jid,))
    else:
        await database.execute("UPDATE production_job SET status=? WHERE id=?", ("PREPARING" if evidence == "started" else "COMPLETED", jid))
    await database.commit()
    current = (await client.get(url + "/draft-edit")).json()
    assert not current["editable"]
    response = await client.patch(url + "/draft-edit", json=body(current, image_prompt="Rejected"))
    assert response.status_code == 409
    assert (await client.get(url + "/draft-edit")).json() == current


async def test_start_wins_edit_rejected_and_edit_wins_start_sees_complete_snapshot(client, database):
    url, before = await drafts(client)
    jid = before["batch"]["jobs"][0]["id"]
    async with schema._db_lock:
        start = asyncio.create_task(workflow.run_job(jid))
        edit = asyncio.create_task(edits.update(before["batch"]["id"], ProductionDraftBatchUpdate(**body(before, image_prompt="Too late"))))
        await asyncio.sleep(0)
    await start
    with pytest.raises(production_input.InputValidationError): await edit
    assert (await production_input.get(before["batch"]["id"]))["image_prompt"] == before["batch"]["image_prompt"]
    _, fresh = await drafts(client)
    jid = fresh["batch"]["jobs"][0]["id"]
    async with schema._db_lock:
        edit = asyncio.create_task(edits.update(fresh["batch"]["id"], ProductionDraftBatchUpdate(**body(fresh, image_prompt="Atomic new prompt"))))
        start = asyncio.create_task(workflow.run_job(jid))
        await asyncio.sleep(0)
    saved, started = await asyncio.gather(edit, start)
    assert saved["editable"] and started["image_prompt"] == "Atomic new prompt"
    assert not (await edits.inspect(fresh["batch"]["id"]))["editable"]
    assert (await (await database.execute("SELECT count(*) FROM request")).fetchone())[0] == 0


async def test_migrated_final_default_is_pristine_not_execution_evidence(client, database):
    from agent.db import production
    # Reproduce the real legacy migration, before creating any test job.
    await database.execute("ALTER TABLE production_job DROP COLUMN execution_target")
    await production.migrate(database)
    columns = await (await database.execute("PRAGMA table_info(production_job)")).fetchall()
    assert next(r[4] for r in columns if r[1] == "execution_target") == "'FINAL'"
    url, before = await drafts(client)
    assert all(j["execution_target"] == "FINAL" for j in before["batch"]["jobs"])
    assert before["editable"], before["reason"]
    after = await client.patch(url + "/draft-edit", json=body(before, image_prompt="Edited legacy draft"))
    assert after.status_code == 200, after.text
    assert all(j["execution_target"] == "FINAL" and j["image_prompt"] == "Edited legacy draft" for j in after.json()["batch"]["jobs"])
    assert (await (await database.execute("SELECT count(*) FROM request")).fetchone())[0] == 0
    # Even a failed attempt on a DRAFT/FINAL job still blocks the entire batch.
    jid = before["batch"]["jobs"][0]["id"]
    await database.execute("INSERT INTO production_attempt(id,job_id,stage,attempt_number,status) VALUES(?,?,'PREPARING',1,'FAILED')", (str(uuid4()), jid))
    await database.commit()
    blocked = (await client.get(url + "/draft-edit")).json()
    assert not blocked["editable"]
    assert (await client.patch(url + "/draft-edit", json=body(blocked))).status_code == 409
