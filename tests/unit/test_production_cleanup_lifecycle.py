"""Task 11E input-plan / preset lifecycle retention integration tests.

Every fixture lives in a pytest temp directory and a temporary SQLite database;
no real runtime media, database, or Flow remote state is touched.
"""
import asyncio
import hashlib
import io
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image

from agent.api.production import router
from agent.db import production_cleanup as cleanup
from agent.db import production_input, production_preset, schema
from agent.models.production import ProductionInputBatchCreate, ProductionPresetCreate
from agent.services import production_cleanup as cleanup_service

PROJECT_ID = "e0000000-0000-4000-8000-000000000001"


@pytest.fixture
async def database(tmp_path, monkeypatch):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "lifecycle.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    import agent.config
    import agent.services.production_assets as production_assets
    monkeypatch.setattr(agent.config, "OUTPUT_DIR", tmp_path / "output")
    # production_assets binds OUTPUT_DIR at import time; patch both bindings so
    # fixture bytes can never land in the real runtime output root.
    monkeypatch.setattr(production_assets, "OUTPUT_DIR", tmp_path / "output")
    await schema.init_db()
    db = await schema.get_db()
    await db.execute("INSERT INTO project(id,name,status) VALUES(?,?,'ACTIVE')", (PROJECT_ID, "Lifecycle"))
    await db.commit()
    yield db, tmp_path / "output"
    await schema.close_db()


@pytest.fixture
async def context(database):
    db, output = database
    app = FastAPI()
    app.include_router(router, prefix="/api")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client, db, output


def picture(color="red"):
    stream = io.BytesIO()
    Image.new("RGB", (32, 24), color).save(stream, "PNG")
    return stream.getvalue()


def prepared(raw, name="ref.png"):
    """Mimic production_references.decode_image output for direct plan uploads."""
    return (raw, {"filename": name, "content_type": "image/png", "extension": ".png",
                  "width": 32, "height": 24, "size_bytes": len(raw),
                  "local_verified": True, "sha256": hashlib.sha256(raw).hexdigest()})


def overrides(**changes):
    value = {
        "enabled_candidate_classes": list(cleanup.CANDIDATE_CLASSES),
        "minimum_ages": {name: 0 for name in cleanup.CANDIDATE_CLASSES},
    }
    value.update(changes)
    return value


def snapshot(**changes):
    return {"policy_id": "test-policy", "name": "Test policy", "description": "fail closed",
            **overrides(**changes)}


async def evidence(db, **kwargs):
    result = {}
    for item in await cleanup.inventory(db, cleanup.validate_policy_snapshot(snapshot(**kwargs))):
        public = cleanup_service._public_item(item)
        result[public["record_id"] or public["relative_path"]] = public
    return result


async def make_plan(db, *, kol=False, refs=2, preset_id=None, preset_name=None, preset_kol_asset_id=None):
    body = ProductionInputBatchCreate(
        name="Plan", flowkit_project_id=PROJECT_ID, image_prompt="Image A",
        clip_prompts=["A1", "A2"], kol_enabled=kol, preset_id=preset_id,
        preset_name_at_creation=preset_name, preset_kol_asset_id=preset_kol_asset_id)
    plan, created = await production_input.create(body, str(uuid4()))
    assert created
    for index in range(refs):
        await production_input.add_assets(plan["id"], [prepared(picture("blue"))], "REF_A")
    if kol and not preset_kol_asset_id:
        await production_input.add_assets(plan["id"], [prepared(picture("green"), "kol.png")], "KOL")
    return await production_input.get(plan["id"])


async def materialize(db, plan):
    result = await production_input.materialize(plan["id"], str(uuid4()))
    assert result["materialized_at"]
    return result


async def complete_jobs(db, plan):
    await db.execute("""UPDATE production_job SET status='COMPLETED',current_stage='FINALIZING'
        WHERE id IN (SELECT job_id FROM production_input_batch_item WHERE input_batch_id=? AND job_id IS NOT NULL)""",
        (plan["id"],))
    await db.commit()
    return await production_input.get(plan["id"])


async def make_preset(db, *, name="Preset", kol=True):
    body = ProductionPresetCreate(name=name, orientation="VERTICAL",
                                  material="realistic", image_prompt="Image A", clip_count=2,
                                  clip_prompts=["A1", "A2"], kol_enabled=False)
    preset, created = await production_preset.create(body, str(uuid4()))
    assert created
    if kol:
        raw = picture("orange")
        preset, created = await production_preset.replace_kol(preset["id"], raw, prepared(raw, "kol.png")[1], str(uuid4()))
        assert created and preset["kol_asset"]
    return preset


async def test_draft_plan_ref_a_and_kol_are_owner_protected(database):
    db, output = database
    plan = await make_plan(db, kol=True, refs=2)
    items = await evidence(db)
    assets = await db.execute("SELECT id,role FROM production_input_asset WHERE input_batch_id=?", (plan["id"],))
    rows = {row["id"]: row["role"] for row in await assets.fetchall()}
    assert len(rows) == 3
    for asset_id, role in rows.items():
        item = items[asset_id]
        assert item["decision"] == "PROTECTED" and item["reason_code"] == "ACTIVE_INPUT_PLAN"
        assert item["source_evidence"]["plan_lifecycle"] == "DRAFT_INPUT"
        assert item["source_evidence"]["role"] == role
        assert (output / "production-input" / plan["id"] / item["relative_path"].split("/", 1)[1]).is_file()
    assert not [item for item in items.values() if item["decision"] == "CANDIDATE"]


async def test_materialized_plan_sources_follow_job_lifecycle_and_policy(database):
    db, output = database
    plan = await materialize(db, await make_plan(db, kol=True, refs=2))
    items = await evidence(db)
    source_ids = [row["id"] for row in await (await db.execute(
        "SELECT id FROM production_input_asset WHERE input_batch_id=?", (plan["id"],))).fetchall()]
    for asset_id in source_ids:
        item = items[asset_id]
        assert item["decision"] == "PROTECTED"
        assert item["reason_code"] == "MATERIALIZED_PLAN_JOB_RECOVERABLE"
        assert item["source_evidence"]["plan_lifecycle"] == "JOBS_CREATED"
        assert item["source_evidence"]["jobs_recoverable"] == 2
    plan = await complete_jobs(db, plan)
    items = await evidence(db)
    for asset_id in source_ids:
        item = items[asset_id]
        assert item["decision"] == "CANDIDATE"
        assert item["reason_code"] == "MATERIALIZED_INPUT_ASSET_COPIED"
        assert item["candidate_class"] == "MATERIALIZED_INPUT_ASSET"
        assert item["source_evidence"]["plan_lifecycle"] == "COMPLETED"
        assert item["source_evidence"]["job_count"] == 2
    disabled = await evidence(db, enabled_candidate_classes=["REPLACED_PRESET_KOL"],
                              minimum_ages={"REPLACED_PRESET_KOL": 0})
    assert disabled[source_ids[0]]["reason_code"] == "POLICY_CLASS_DISABLED"
    assert disabled[source_ids[0]]["decision"] == "PROTECTED"
    aged = await evidence(db, enabled_candidate_classes=list(cleanup.CANDIDATE_CLASSES),
                          minimum_ages={name: 30 for name in cleanup.CANDIDATE_CLASSES})
    assert aged[source_ids[0]]["reason_code"] == "RETENTION_AGE_NOT_MET"
    for row in await (await db.execute(
        "SELECT id FROM production_input_asset WHERE input_batch_id=?", (plan["id"],))).fetchall():
        assert (output / "production-input" / plan["id"] / items[row["id"]]["relative_path"].split("/", 1)[1]).is_file()


async def test_partially_materialized_plan_is_unknown_and_never_deletable(database):
    db, output = database
    plan = await materialize(db, await make_plan(db, refs=2))
    await db.execute("""UPDATE production_input_batch_item SET job_id=NULL
        WHERE input_batch_id=? AND position=(SELECT max(position) FROM production_input_batch_item WHERE input_batch_id=?)""",
        (plan["id"], plan["id"]))
    await db.commit()
    items = await evidence(db)
    source_ids = [row["id"] for row in await (await db.execute(
        "SELECT id FROM production_input_asset WHERE input_batch_id=?", (plan["id"],))).fetchall()]
    for asset_id in source_ids:
        assert items[asset_id]["decision"] == "UNKNOWN"
        assert items[asset_id]["reason_code"] == "INCOMPLETE_MATERIALIZATION"


async def test_active_coordinator_batch_protects_plan_sources(database):
    db, output = database
    plan = await complete_jobs(db, await materialize(db, await make_plan(db, refs=1)))
    batch_id = str(uuid4())
    job_id = plan["items"][0]["job_id"]
    await db.execute("""INSERT INTO production_batch(id,idempotency_key,source,request_fingerprint,target,input_batch_id)
        VALUES (?,?,'SELECTED','fp','FINAL',?)""", (batch_id, str(uuid4()), plan["id"]))
    await db.execute("INSERT INTO production_batch_item(batch_id,job_id,position) VALUES (?,?,1)", (batch_id, job_id))
    await db.commit()
    items = await evidence(db)
    asset_id = plan["items"][0]["ref_asset_id"]
    assert items[asset_id]["decision"] == "PROTECTED"
    assert items[asset_id]["reason_code"] == "ACTIVE_INPUT_BATCH_EXECUTION"


async def test_broken_job_copy_fails_closed_and_never_touches_the_copy(database):
    db, output = database
    plan = await complete_jobs(db, await materialize(db, await make_plan(db, kol=True, refs=1)))
    kol_asset_id = None
    for row in await (await db.execute(
        "SELECT id,role FROM production_input_asset WHERE input_batch_id=?", (plan["id"],))).fetchall():
        if row["role"] == "KOL":
            kol_asset_id = row["id"]
    assert kol_asset_id
    copy = await (await db.execute("""SELECT id,local_path FROM production_asset
        WHERE kind='REFERENCE' AND json_extract(metadata,'$.input_asset_id')=?""", (kol_asset_id,))).fetchone()
    Path(copy["local_path"]).unlink()
    items = await evidence(db)
    assert items[kol_asset_id]["decision"] == "UNKNOWN"
    assert items[kol_asset_id]["reason_code"] == "COPIED_OWNERSHIP_UNPROVEN"
    assert items[copy["id"]]["decision"] == "PROTECTED"
    assert items[copy["id"]]["source_evidence"]["file_absent"] is True



async def test_cleaned_plan_reports_retained_metadata_without_candidates(database):
    db, output = database
    plan = await complete_jobs(db, await materialize(db, await make_plan(db, kol=True, refs=2)))
    for asset in await (await db.execute(
        "SELECT id,local_path FROM production_input_asset WHERE input_batch_id=?", (plan["id"],))).fetchall():
        Path(asset["local_path"]).unlink()
    items = await evidence(db)
    metadata_items = [item for item in items.values()
                      if item["reason_code"] == "TERMINAL_INPUT_PLAN_METADATA_RETAINED"]
    assert len(metadata_items) == 1
    retained = metadata_items[0]
    assert retained["decision"] == "PROTECTED" and retained["relative_path"] is None
    assert retained["record_type"] == "PRODUCTION_INPUT_BATCH_METADATA"
    assert retained["source_evidence"]["metadata_only"] is True
    assert retained["source_evidence"]["plan_lifecycle"] == "COMPLETED"
    assert retained["observed_size"] is None
    for asset in await (await db.execute(
        "SELECT id FROM production_input_asset WHERE input_batch_id=?", (plan["id"],))).fetchall():
        assert items[asset["id"]]["decision"] == "PROTECTED"
        assert items[asset["id"]]["reason_code"] == "OWNER_FILE_ALREADY_ABSENT"
        assert items[asset["id"]]["source_evidence"]["file_absent"] is True
    run, created = await cleanup.create_run(idempotency_key=str(uuid4()), overrides=overrides())
    assert created and run["candidate_count"] == 0 and run["lifecycle"] == "READY"
    assert all(item["decision"] == "PROTECTED" for item in run["items"])


async def test_preset_active_archived_restored_replaced_and_removed_lifecycle(database):
    db, output = database
    preset = await make_preset(db)
    original = preset["kol_asset"]["id"]
    items = await evidence(db)
    assert items[original]["decision"] == "PROTECTED"
    assert items[original]["reason_code"] == "LIVE_PRESET_ASSET"
    assert items[original]["source_evidence"]["preset_archived"] is False
    await production_preset.set_archived(preset["id"], True)
    items = await evidence(db)
    assert items[original]["decision"] == "PROTECTED"
    assert items[original]["reason_code"] == "ARCHIVED_PRESET_ASSET"
    assert items[original]["source_evidence"]["preset_archived"] is True
    await production_preset.set_archived(preset["id"], False)
    items = await evidence(db)
    assert items[original]["reason_code"] == "LIVE_PRESET_ASSET"
    raw = picture("purple")
    replaced, created = await production_preset.replace_kol(
        preset["id"], raw, prepared(raw, "kol2.png")[1], str(uuid4()))
    assert created
    current = replaced["kol_asset"]["id"]
    assert current != original
    items = await evidence(db)
    assert items[current]["reason_code"] == "LIVE_PRESET_ASSET"
    assert items[original]["decision"] == "CANDIDATE"
    assert items[original]["reason_code"] == "REPLACED_PRESET_KOL_UNREACHABLE"
    assert items[original]["candidate_class"] == "REPLACED_PRESET_KOL"
    assert (output / "production-presets" / preset["id"]
            / items[original]["relative_path"].split("/", 1)[1]).is_file()
    removed = await production_preset.remove_kol(preset["id"])
    assert removed["kol_asset"] is None
    items = await evidence(db)
    assert items[current]["decision"] == "CANDIDATE"
    assert items[current]["reason_code"] == "REPLACED_PRESET_KOL_UNREACHABLE"



async def test_preset_duplicate_owns_independent_kol_bytes(database):
    db, output = database
    preset = await make_preset(db)
    body = ProductionPresetCreate(name="Copy", orientation="VERTICAL",
                                  material="realistic", image_prompt="Image A", clip_count=1,
                                  clip_prompts=["A1"], kol_enabled=False)
    clone, created = await production_preset.duplicate(preset["id"], body, str(uuid4()))
    assert created
    items = await evidence(db)
    original = items[preset["kol_asset"]["id"]]
    copied = items[clone["kol_asset"]["id"]]
    assert copied["decision"] == "PROTECTED" and copied["reason_code"] == "LIVE_PRESET_ASSET"
    assert copied["owner_id"] == clone["id"] and copied["owner_id"] != preset["id"]
    assert copied["observed_sha256"] == original["observed_sha256"]
    assert copied["relative_path"] != original["relative_path"]
    for item in (original, copied):
        assert (output / "production-presets" / item["owner_id"]
                / item["relative_path"].split("/", 1)[1]).is_file()


async def test_preset_hard_delete_guard_and_orphan_exposure(database):
    db, output = database
    referenced = await make_preset(db, name="Referenced")
    await db.execute("""INSERT INTO production_job
        (id,name,flowkit_project_id,orientation,material,image_prompt,preset_id)
        VALUES (?,'job',?,'HORIZONTAL','realistic','image',?)""", (str(uuid4()), PROJECT_ID, referenced["id"]))
    await db.commit()
    with pytest.raises(production_preset.PresetError):
        await production_preset.delete(referenced["id"])
    assert (await production_preset.get(referenced["id"])) is not None
    disposable = await make_preset(db, name="Disposable")
    kol_id = disposable["kol_asset"]["id"]
    row = await (await db.execute("SELECT local_path FROM production_preset_asset WHERE id=?", (kol_id,))).fetchone()
    assert await production_preset.delete(disposable["id"]) is True
    items = await evidence(db)
    orphan = next(item for item in items.values() if item["owner_id"] == disposable["id"] and item["relative_path"])
    assert orphan["decision"] == "CANDIDATE"
    assert orphan["reason_code"] == "OWNER_CONFINED_ORPHAN_UNREACHABLE"
    assert orphan["candidate_class"] == "SUPERSEDED_OWNER_FILE"
    assert orphan["source_evidence"]["owner_lifecycle"]["preset_exists"] is False
    assert Path(row["local_path"]).is_file()


async def test_preset_claiming_kol_without_owner_row_fails_closed(database):
    db, output = database
    preset = await make_preset(db)
    asset_id = preset["kol_asset"]["id"]
    row = await (await db.execute("SELECT local_path FROM production_preset_asset WHERE id=?", (asset_id,))).fetchone()
    await db.execute("DELETE FROM production_preset_asset WHERE id=?", (asset_id,))
    await db.commit()
    items = await evidence(db)
    orphan = next(item for item in items.values()
                  if item["owner_id"] == preset["id"] and item["relative_path"] and item["observed_size"])
    assert orphan["decision"] == "PROTECTED"
    assert orphan["reason_code"] == "PRESET_KOL_OWNERSHIP_INCONSISTENT"
    assert Path(row["local_path"]).is_file()



async def test_archived_and_active_job_media_stay_protected(database):
    db, output = database
    job_id = str(uuid4())
    await db.execute("""INSERT INTO production_job
        (id,name,flowkit_project_id,orientation,material,image_prompt,status,current_stage)
        VALUES (?,'job',?,'HORIZONTAL','realistic','image','COMPLETED','FINALIZING')""", (job_id, PROJECT_ID))
    kinds, ids = ("REFERENCE", "GENERATED_IMAGE", "CLIP", "FINAL_VIDEO"), {}
    for kind in kinds:
        asset_id = str(uuid4())
        path = output / "production" / job_id / f"{asset_id}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(picture())
        ids[kind] = asset_id
        clip_id = None
        if kind == "CLIP":
            clip_id = str(uuid4())
            await db.execute("INSERT INTO production_clip(id,job_id,position,prompt) VALUES (?,?,1,'clip')",
                             (clip_id, job_id))
        await db.execute("""INSERT INTO production_asset
            (id,job_id,kind,clip_id,position,local_path,status,metadata) VALUES (?,?,?,?,?,?,'COMPLETED',?)""",
            (asset_id, job_id, kind, clip_id, 1 if kind == "REFERENCE" else None,
             str(path), json.dumps({"local_verified": True})))
    await db.execute("UPDATE production_job SET archived_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?", (job_id,))
    await db.commit()
    items = await evidence(db)
    assert items[ids["REFERENCE"]]["reason_code"] == "LIVE_REFERENCE"
    assert items[ids["GENERATED_IMAGE"]]["reason_code"] == "CANONICAL_OR_GENERATED_MEDIA"
    assert items[ids["CLIP"]]["reason_code"] == "CANONICAL_OR_GENERATED_MEDIA"
    assert items[ids["FINAL_VIDEO"]]["reason_code"] == "CANONICAL_OR_GENERATED_MEDIA"
    for asset_id in ids.values():
        assert items[asset_id]["decision"] == "PROTECTED"
        assert items[asset_id]["source_evidence"]["owner_lifecycle"]["job_archived"] is True
        assert items[asset_id]["source_evidence"]["owner_lifecycle"]["job_status"] == "COMPLETED"
    assert not [item for item in items.values() if item["decision"] == "CANDIDATE"]


async def test_execution_revalidation_after_plan_lifecycle_change(database):
    db, output = database
    from agent.services import production_cleanup_execution as execution
    plan = await complete_jobs(db, await materialize(db, await make_plan(db, refs=1)))
    asset_id = plan["items"][0]["ref_asset_id"]
    row = await (await db.execute("SELECT local_path FROM production_input_asset WHERE id=?", (asset_id,))).fetchone()
    run, created = await cleanup.create_run(idempotency_key=str(uuid4()), overrides=overrides())
    assert created and run["candidate_count"] == 1
    relative = next(item["relative_path"] for item in run["items"] if item["record_id"] == asset_id)
    assert Path(row["local_path"]).is_file()
    # The destination job resumes generation after the dry run was persisted.
    await db.execute("UPDATE production_job SET status='GENERATING_CLIPS' WHERE id=?", (plan["items"][0]["job_id"],))
    await db.commit()
    result = await execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    assert result["receipt"]["deleted_count"] == 0
    assert result["receipt"]["skipped_protected_count"] == 1
    outcome = next(item for item in result["receipt"]["items"] if item["relative_path"] == relative)
    assert outcome["result_status"] == "SKIPPED_PROTECTED"
    assert outcome["error_code"] == "MATERIALIZED_PLAN_JOB_RECOVERABLE"
    assert Path(row["local_path"]).is_file()



async def test_reason_catalog_and_operator_totals_stay_consistent(database):
    db, output = database
    plan = await complete_jobs(db, await materialize(db, await make_plan(db, kol=True, refs=1)))
    preset = await make_preset(db)
    raw = picture("purple")
    await production_preset.replace_kol(preset["id"], raw, prepared(raw, "k2.png")[1], str(uuid4()))
    job_id, asset_id = str(uuid4()), str(uuid4())
    path = output / "production" / job_id / "references" / f"{asset_id}.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"evidence")
    await db.execute("""INSERT INTO production_job
        (id,name,flowkit_project_id,orientation,material,image_prompt,status,current_stage)
        VALUES (?,'job',?,'HORIZONTAL','realistic','image','COMPLETED','FINALIZING')""", (job_id, PROJECT_ID))
    await db.execute("""INSERT INTO production_asset
        (id,job_id,kind,position,local_path,status,metadata,reference_role)
        VALUES (?,?,'REFERENCE',1,?,'COMPLETED',?,'REF_A')""",
        (asset_id, job_id, str(path), json.dumps({"local_verified": True})))
    await db.commit()
    summary = await cleanup_service.storage_summary()
    assert set(summary["by_owner_type"]) <= {"PRODUCTION_JOB", "PRODUCTION_INPUT_BATCH", "PRODUCTION_PRESET"}
    assert summary["by_owner_type"]["PRODUCTION_INPUT_BATCH"]["count"] >= 2
    assert summary["by_reason"]["LIVE_REFERENCE"]["count"] == 3  # 2 job-owned plan copies + 1 direct reference
    assert summary["by_candidate_class"]["REPLACED_PRESET_KOL"]["count"] == 1
    assert summary["by_candidate_class"]["NOT_A_CLEANUP_CANDIDATE"]["count"] >= 3
    page = await cleanup_service.storage_candidates(candidate_class="REPLACED_PRESET_KOL")
    assert page["total"] == 1 and page["items"][0]["candidate_class"] == "REPLACED_PRESET_KOL"
    assert page["items"][0]["age_days"] is not None
    emitted = {item["reason_code"]
               for item in await cleanup.inventory(db, cleanup.validate_policy_snapshot(snapshot()))}
    assert emitted and emitted <= set(cleanup.REASON_CODES)
    assert str(output) not in json.dumps({"summary": summary, "page": page})


async def test_api_candidate_class_filter_totals_and_strict_validation(context):
    client, db, output = context
    plan = await complete_jobs(db, await materialize(db, await make_plan(db, refs=1)))
    asset_id = plan["items"][0]["ref_asset_id"]
    summary = (await client.get("/api/production/storage/summary")).json()
    assert summary["by_owner_type"]["PRODUCTION_INPUT_BATCH"]["count"] >= 1
    assert "by_reason" in summary and "by_candidate_class" in summary
    created = await client.post("/api/production/cleanup/dry-runs",
                                headers={"Idempotency-Key": str(uuid4())}, json={"overrides": overrides()})
    assert created.status_code == 201
    run = created.json()
    item = next(value for value in run["items"] if value["record_id"] == asset_id)
    assert item["candidate_class"] == "MATERIALIZED_INPUT_ASSET" and item["age_days"] is not None
    filtered = (await client.get("/api/production/storage/candidates",
                                 params={"candidate_class": "MATERIALIZED_INPUT_ASSET"})).json()
    assert filtered["total"] >= 1
    assert all(value["candidate_class"] == "MATERIALIZED_INPUT_ASSET" for value in filtered["items"])
    assert (await client.get("/api/production/storage/candidates",
                             params={"candidate_class": "NOT_A_CLASS"})).status_code == 422
    assert (await client.get("/api/production/storage/candidates",
                             params={"candidate_class": "MATERIALIZED_INPUT_ASSET", "limit": 0})).status_code == 422
