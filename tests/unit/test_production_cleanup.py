"""Task 11B cleanup persistence, reachability, evidence, and confinement tests."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from agent.db import production_cleanup as cleanup, schema
from agent.utils.production_paths import PathConfinementError, confined_regular_file, normalize_relative_path

PROJECT_ID = "b0000000-0000-4000-8000-000000000001"


@pytest.fixture
async def database(tmp_path, monkeypatch):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "cleanup.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    import agent.config
    monkeypatch.setattr(agent.config, "OUTPUT_DIR", tmp_path / "output")
    await schema.init_db()
    await schema.init_db()
    db = await schema.get_db()
    await db.execute("INSERT INTO project(id,name) VALUES(?,?)", (PROJECT_ID, "Cleanup Project"))
    await db.commit()
    yield db, tmp_path / "output"
    await schema.close_db()


def policy(**changes):
    value = {
        "policy_id": "test", "name": "Test", "description": "safe",
        "enabled_candidate_classes": list(cleanup.CANDIDATE_CLASSES),
        "minimum_ages": {name: 0 for name in cleanup.CANDIDATE_CLASSES},
    }
    value.update(changes)
    return value


def write(path, content=b"evidence"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


async def insert_job(db, output, *, status="COMPLETED", boundary=None, kind="REFERENCE", attempt=False):
    job_id, asset_id = str(uuid4()), str(uuid4())
    path = write(output / "production" / job_id / "references" / f"{asset_id}.png")
    await db.execute("""INSERT INTO production_job
        (id,name,flowkit_project_id,orientation,material,image_prompt,status,current_stage,boundary_state)
        VALUES (?,?,?,'HORIZONTAL','realistic','image',?,'DRAFT',?)""",
        (job_id, "job", PROJECT_ID, status, boundary))
    await db.execute("""INSERT INTO production_asset
        (id,job_id,kind,position,local_path,status,metadata,reference_role)
        VALUES (?,?,?,?,?,'COMPLETED',?,?)""",
        (asset_id, job_id, kind, 1 if kind == "REFERENCE" else None, str(path),
         json.dumps({"local_verified": True}), "REF_A" if kind == "REFERENCE" else None))
    if kind == "GENERATED_IMAGE":
        await db.execute("UPDATE production_job SET generated_image_asset_id=? WHERE id=?", (asset_id, job_id))
    if kind == "FINAL_VIDEO":
        await db.execute("UPDATE production_job SET final_video_asset_id=? WHERE id=?", (asset_id, job_id))
    if attempt:
        await db.execute("""INSERT INTO production_attempt
            (id,job_id,asset_id,stage,attempt_number,status) VALUES (?,?,?,'PREPARING',1,'COMPLETED')""",
            (str(uuid4()), job_id, asset_id))
    await db.commit()
    return job_id, asset_id, path


async def insert_materialized_input(db, output, *, copied=True, active=False, changed=False):
    batch_id, item_id, input_id, job_id = map(lambda _: str(uuid4()), range(4))
    raw = b"source"
    source = write(output / "production-input" / batch_id / f"{input_id}.png", raw)
    digest = hashlib.sha256(raw).hexdigest()
    await db.execute("""INSERT INTO production_input_batch
        (id,idempotency_key,request_fingerprint,name,flowkit_project_id,orientation,material,image_prompt,
         clip_prompts,materialized_at,materialization_key) VALUES (?,?,?,?,?,'HORIZONTAL','realistic','image','[\"clip\"]',datetime('now'),?)""",
        (batch_id, str(uuid4()), "fp", "plan", PROJECT_ID, str(uuid4())))
    await db.execute("""INSERT INTO production_job
        (id,name,flowkit_project_id,orientation,material,image_prompt,status,current_stage)
        VALUES (?, 'copy',?,'HORIZONTAL','realistic','image','COMPLETED','DRAFT')""", (job_id, PROJECT_ID))
    await db.execute("""INSERT INTO production_input_batch_item
        (id,input_batch_id,position,ref_asset_id,job_id,original_filename)
        VALUES (?,?,1,NULL,?,'source.png')""", (item_id, batch_id, job_id))
    await db.execute("""INSERT INTO production_input_asset
        (id,input_batch_id,item_id,role,local_path,sha256,metadata)
        VALUES (?,?,?,'REF_A',?,?,?)""", (input_id, batch_id, item_id, str(source), digest,
                                           json.dumps({"local_verified": True, "sha256": digest})))
    await db.execute("UPDATE production_input_batch_item SET ref_asset_id=? WHERE id=?", (input_id, item_id))
    if copied:
        copy_id = str(uuid4())
        copied_path = write(output / "production" / job_id / "references" / f"{copy_id}.png",
                            b"changed" if changed else raw)
        await db.execute("""INSERT INTO production_asset
            (id,job_id,kind,position,local_path,status,metadata,reference_role)
            VALUES (?,?,'REFERENCE',1,?,'PENDING',?,'REF_A')""",
            (copy_id, job_id, str(copied_path), json.dumps({"input_asset_id": input_id, "sha256": digest})))
    if active:
        coordinator = str(uuid4())
        await db.execute("""INSERT INTO production_batch(id,idempotency_key,source,request_fingerprint,target,input_batch_id)
            VALUES (?,?,'SELECTED','fp','FINAL',?)""", (coordinator, str(uuid4()), batch_id))
        await db.execute("INSERT INTO production_batch_item(batch_id,job_id,position) VALUES (?,?,1)",
                         (coordinator, job_id))
    await db.commit()
    return batch_id, input_id, source


async def test_migration_fresh_current_idempotent_and_no_scan(database):
    db, output = database
    tables = {row[0] for row in await (await db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'production_%cleanup%' OR name='production_retention_policy'"
    )).fetchall()}
    assert {"production_retention_policy", "production_cleanup_run", "production_cleanup_item"} <= tables
    before = list(output.rglob("*")) if output.exists() else []
    await cleanup.migrate(db); await cleanup.migrate(db); await db.commit()
    after = list(output.rglob("*")) if output.exists() else []
    assert before == after
    assert (await (await db.execute("SELECT count(*) FROM production_retention_policy")).fetchone())[0] == 1


def test_policy_validation_and_immutable_detach():
    original = policy()
    snap = cleanup.validate_policy_snapshot(original)
    original["minimum_ages"][cleanup.CANDIDATE_CLASSES[0]] = 999
    assert snap["minimum_ages"][cleanup.CANDIDATE_CLASSES[0]] == 0
    for invalid in (
        policy(enabled_candidate_classes=[]),
        policy(enabled_candidate_classes=["BAD"], minimum_ages={"BAD": 0}),
        policy(minimum_ages={}),
        policy(minimum_ages={name: -1 for name in cleanup.CANDIDATE_CLASSES}),
        {**policy(), "server_field": "spoof"},
    ):
        with pytest.raises(cleanup.CleanupValidationError):
            cleanup.validate_policy_snapshot(invalid)


async def test_classification_matrix_canonical_active_attempt_orphan(database):
    db, output = database
    await insert_job(db, output, kind="GENERATED_IMAGE")
    await insert_job(db, output, status="GENERATING_IMAGE")
    await insert_job(db, output, attempt=True)
    orphan_owner = str(uuid4())
    orphan = write(output / "production" / orphan_owner / "references" / "detached.png")
    evidence = await cleanup.inventory(db, policy())
    reasons = {item["reason_code"] for item in evidence}
    assert "CANONICAL_OR_GENERATED_MEDIA" in reasons
    assert "ACTIVE_OR_RECOVERABLE_JOB" in reasons
    assert "ATTEMPT_PROVENANCE" in reasons
    orphan_item = next(item for item in evidence if item["relative_path"] == f"{orphan_owner}/references/detached.png")
    assert orphan_item["decision"] == "CANDIDATE"
    assert orphan.exists()


async def test_untracked_reference_under_active_job_is_protected(database):
    db, output = database
    job_id, _, _ = await insert_job(db, output, status="GENERATING_IMAGE")
    untracked = write(output / "production" / job_id / "references" / "detached.png")

    evidence = await cleanup.inventory(db, policy())
    item = next(value for value in evidence if value["relative_path"] == f"{job_id}/references/detached.png")

    assert item["decision"] == "PROTECTED"
    assert item["reason_code"] == "ACTIVE_OR_RECOVERABLE_OWNER"
    assert untracked.exists()


async def test_materialized_copy_candidate_and_changed_unknown(database):
    db, output = database
    _, candidate_id, _ = await insert_materialized_input(db, output)
    _, unknown_id, _ = await insert_materialized_input(db, output, changed=True)
    evidence = await cleanup.inventory(db, policy())
    by_id = {item["record_id"]: item for item in evidence}
    assert by_id[candidate_id]["decision"] == "CANDIDATE"
    assert by_id[candidate_id]["reason_code"] == "MATERIALIZED_INPUT_ASSET_COPIED"
    assert by_id[unknown_id]["decision"] == "UNKNOWN"
    assert by_id[unknown_id]["reason_code"] == "COPIED_OWNERSHIP_HASH_MISMATCH"


async def test_materialized_missing_copy_active_batch_and_boundary_protected(database):
    db, output = database
    _, missing_id, _ = await insert_materialized_input(db, output, copied=False)
    _, active_id, _ = await insert_materialized_input(db, output, active=True)
    job_id, asset_id, _ = await insert_job(db, output, boundary="IMAGE_READY")
    evidence = await cleanup.inventory(db, policy())
    by_id = {item["record_id"]: item for item in evidence}
    assert by_id[missing_id]["decision"] == "UNKNOWN"
    assert by_id[active_id]["reason_code"] == "ACTIVE_INPUT_BATCH_EXECUTION"
    assert by_id[asset_id]["reason_code"] == "ACTIVE_OR_RECOVERABLE_JOB"


async def test_preset_live_and_replaced_classification(database):
    db, output = database
    preset_id = str(uuid4())
    await db.execute("""INSERT INTO production_preset
        (id,name,flowkit_project_id,orientation,material,image_prompt,clip_prompts)
        VALUES (?, 'preset',?,'HORIZONTAL','realistic','image','[\"clip\"]')""", (preset_id, PROJECT_ID))
    ids = []
    for active in (1, 0):
        asset_id = str(uuid4()); ids.append(asset_id)
        path = write(output / "production-presets" / preset_id / f"{asset_id}.png", str(active).encode())
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        await db.execute("""INSERT INTO production_preset_asset
            (id,preset_id,local_path,sha256,metadata,active) VALUES (?,?,?,?,?,?)""",
            (asset_id, preset_id, str(path), digest, json.dumps({"sha256": digest}), active))
    await db.commit()
    evidence = {item["record_id"]: item for item in await cleanup.inventory(db, policy())}
    assert evidence[ids[0]]["decision"] == "PROTECTED"
    assert evidence[ids[1]]["decision"] == "CANDIDATE"


async def test_deterministic_evidence_fingerprint_order_persistence_reopen(database):
    db, output = database
    a = str(uuid4()); b = str(uuid4())
    write(output / "production" / b / "references" / "b.png", b"b")
    write(output / "production" / a / "references" / "a.png", b"a")
    run, created = await cleanup.create_run(idempotency_key=str(uuid4()), overrides={
        "enabled_candidate_classes": list(cleanup.CANDIDATE_CLASSES),
        "minimum_ages": {name: 0 for name in cleanup.CANDIDATE_CLASSES},
    })
    assert created and run["lifecycle"] == "READY"
    assert [item["position"] for item in run["items"]] == list(range(1, len(run["items"]) + 1))
    assert [item["owner_id"] for item in run["items"]] == sorted(item["owner_id"] for item in run["items"])
    fingerprint = run["candidate_fingerprint"]
    await schema.close_db(); await schema.init_db()
    reopened = await cleanup.get_run(run["id"])
    assert reopened["candidate_fingerprint"] == fingerprint
    assert reopened["items"] == run["items"]


async def test_idempotency_policy_snapshot_not_mutated_and_invalid_transitions(database):
    db, _ = database
    key = str(uuid4())
    first, created = await cleanup.create_run(idempotency_key=key)
    retry, recreated = await cleanup.create_run(idempotency_key=key)
    assert created and not recreated and retry["id"] == first["id"]
    await db.execute("UPDATE production_retention_policy SET name='Changed mutable policy' WHERE id=?",
                     (cleanup.DEFAULT_POLICY_ID,)); await db.commit()
    assert (await cleanup.get_run(first["id"]))["policy_snapshot"]["name"] != "Changed mutable policy"
    with pytest.raises(cleanup.CleanupValidationError):
        await cleanup.create_run(idempotency_key=key, overrides={
            "enabled_candidate_classes": ["REPLACED_PRESET_KOL"],
            "minimum_ages": {"REPLACED_PRESET_KOL": 0},
        })
    with pytest.raises(cleanup.CleanupValidationError):
        await cleanup.transition_run_with_db(db, first["id"], "READY", "COMPLETED")
    assert (await cleanup.get_run(first["id"]))["lifecycle"] == "READY"


def test_path_confinement_traversal_absolute_windows_symlink_and_directory(tmp_path):
    root = tmp_path / "root"; root.mkdir()
    write(root / "owner" / "ok.bin")
    assert confined_regular_file(root, "owner/ok.bin").read_bytes() == b"evidence"
    for value in ("../outside", "owner/../outside", "/etc/passwd", r"C:\Windows\win.ini",
                  r"\\server\share\file", "owner/file:stream", "./owner/file"):
        with pytest.raises(PathConfinementError):
            normalize_relative_path(value)
    with pytest.raises(PathConfinementError):
        confined_regular_file(root, "owner")
    target = write(tmp_path / "outside.bin")
    link = root / "owner" / "link.bin"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable on this platform")
    with pytest.raises(PathConfinementError):
        confined_regular_file(root, "owner/link.bin")


async def test_arbitrary_external_record_is_unknown_owner_spoofing_and_no_deletion(database, tmp_path):
    db, output = database
    job_id, asset_id, owned = await insert_job(db, output)
    external = write(tmp_path / "external-secret.bin", b"secret")
    await db.execute("UPDATE production_asset SET local_path=? WHERE id=?", (str(external), asset_id)); await db.commit()
    before = {str(path): path.read_bytes() for path in (external, owned) if path.exists()}
    evidence = await cleanup.inventory(db, policy())
    item = next(item for item in evidence if item["record_id"] == asset_id)
    assert item["decision"] == "UNKNOWN" and item["reason_code"] == "UNCONFINED_OR_INVALID_PATH"
    await cleanup.create_run(idempotency_key=str(uuid4()))
    after = {str(path): path.read_bytes() for path in (external, owned) if path.exists()}
    assert after == before
    assert not hasattr(cleanup, "delete") and not hasattr(cleanup, "execute") and not hasattr(cleanup, "unlink")
