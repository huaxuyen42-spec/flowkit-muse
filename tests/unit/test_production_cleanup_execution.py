"""Task 11D idempotent confined cleanup execution tests (disposable fixtures only).

Every destructive assertion below runs inside pytest temp directories and a
temporary SQLite database; no real runtime storage is ever touched.
"""
import asyncio
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from agent.api.production import router
from agent.db import production_cleanup as cleanup
from agent.db import production_cleanup_execution as execution_db
from agent.db import schema
from agent.services import production_cleanup_execution as execution

PROJECT_ID = "d0000000-0000-4000-8000-000000000001"


@pytest.fixture
async def database(tmp_path, monkeypatch):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "cleanup-exec.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    import agent.config
    monkeypatch.setattr(agent.config, "OUTPUT_DIR", tmp_path / "output")
    await schema.init_db()
    db = await schema.get_db()
    await db.execute("INSERT INTO project(id,name) VALUES(?,?)", (PROJECT_ID, "Cleanup Exec"))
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


def write(path: Path, content: bytes = b"evidence"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def overrides():
    return {
        "enabled_candidate_classes": list(cleanup.CANDIDATE_CLASSES),
        "minimum_ages": {name: 0 for name in cleanup.CANDIDATE_CLASSES},
    }


async def ready_run():
    run, created = await cleanup.create_run(idempotency_key=str(uuid4()), overrides=overrides())
    assert created and run["lifecycle"] == "READY"
    return run


async def candidate(output, content: bytes, owner: str | None = None):
    owner = owner or str(uuid4())
    return write(output / "production" / owner / "references" / f"{uuid4()}.png", content)


async def insert_terminal_job(db, job_id):
    await db.execute("""INSERT INTO production_job
        (id,name,flowkit_project_id,orientation,material,image_prompt,status,current_stage)
        VALUES (?,'job',?,'HORIZONTAL','realistic','image','COMPLETED','DRAFT')""", (job_id, PROJECT_ID))


async def protected_reference(db, output):
    job_id, asset_id = str(uuid4()), str(uuid4())
    path = write(output / "production" / job_id / "references" / f"{asset_id}.png", b"protected")
    await insert_terminal_job(db, job_id)
    await db.execute("""INSERT INTO production_asset
        (id,job_id,kind,position,local_path,status,metadata,reference_role)
        VALUES (?,?,'REFERENCE',1,?,'COMPLETED',?,'REF_A')""",
        (asset_id, job_id, str(path), json.dumps({"local_verified": True})))
    await db.commit()
    return job_id, asset_id, path


async def unknown_external(db, output):
    job_id, asset_id = str(uuid4()), str(uuid4())
    external = write(output.parent / f"external-{uuid4()}.bin", b"secret")
    await insert_terminal_job(db, job_id)
    await db.execute("""INSERT INTO production_asset
        (id,job_id,kind,position,local_path,status,metadata,reference_role)
        VALUES (?,?,'REFERENCE',1,?,'COMPLETED',?,'REF_A')""",
        (asset_id, job_id, str(external), json.dumps({"local_verified": True})))
    await db.commit()
    return external


async def insert_materialized_input(db, output):
    batch_id, item_id, input_id, job_id = map(lambda _: str(uuid4()), range(4))
    raw = b"source"
    source = write(output / "production-input" / batch_id / f"{input_id}.png", raw)
    digest = hashlib.sha256(raw).hexdigest()
    await db.execute("""INSERT INTO production_input_batch
        (id,idempotency_key,request_fingerprint,name,flowkit_project_id,orientation,material,image_prompt,
         clip_prompts,materialized_at,materialization_key) VALUES (?,?,?,?,?,'HORIZONTAL','realistic','image','["clip"]',datetime('now'),?)""",
        (batch_id, str(uuid4()), "fp", "plan", PROJECT_ID, str(uuid4())))
    await insert_terminal_job(db, job_id)
    await db.execute("""INSERT INTO production_input_batch_item
        (id,input_batch_id,position,ref_asset_id,job_id,original_filename)
        VALUES (?,?,1,NULL,?,'source.png')""", (item_id, batch_id, job_id))
    await db.execute("""INSERT INTO production_input_asset
        (id,input_batch_id,item_id,role,local_path,sha256,metadata)
        VALUES (?,?,?,'REF_A',?,?,?)""", (input_id, batch_id, item_id, str(source), digest,
                                           json.dumps({"local_verified": True, "sha256": digest})))
    await db.execute("UPDATE production_input_batch_item SET ref_asset_id=? WHERE id=?", (input_id, item_id))
    copy_id = str(uuid4())
    copied = write(output / "production" / job_id / "references" / f"{copy_id}.png", raw)
    await db.execute("""INSERT INTO production_asset
        (id,job_id,kind,position,local_path,status,metadata,reference_role)
        VALUES (?,?,'REFERENCE',1,?,'PENDING',?,'REF_A')""",
        (copy_id, job_id, str(copied), json.dumps({"input_asset_id": input_id, "sha256": digest})))
    await db.commit()
    return batch_id, job_id, source, copied


def receipt_items(result):
    return {item["relative_path"]: item for item in result["receipt"]["items"]}


def relative(output, path):
    return path.relative_to(output / "production").as_posix()


async def test_controlled_temp_acceptance_and_idempotent_repeat(database):
    """Task 11D controlled destructive acceptance inside disposable fixtures."""
    db, output = database
    candidate_a = await candidate(output, b"alpha-bytes")
    candidate_b = await candidate(output, b"beta")
    _, _, protected_c = await protected_reference(db, output)
    unknown_d = await unknown_external(db, output)
    candidate_e = await candidate(output, b"epsilon")
    run = await ready_run()
    assert run["candidate_count"] == 3 and run["protected_count"] >= 1 and run["unknown_count"] >= 1
    candidate_e.write_bytes(b"epsilon-changed-after-scan")
    result = await execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    assert result["lifecycle"] == "COMPLETED"
    receipt = result["receipt"]
    assert receipt["deleted_count"] == 2
    assert receipt["deleted_bytes"] == len(b"alpha-bytes") + len(b"beta")
    assert receipt["skipped_changed_count"] == 1 and receipt["already_absent_count"] == 0
    assert not candidate_a.exists() and not candidate_b.exists()
    assert protected_c.read_bytes() == b"protected"
    assert unknown_d.read_bytes() == b"secret"
    assert candidate_e.read_bytes() == b"epsilon-changed-after-scan"
    items = receipt_items(result)
    assert items[relative(output, candidate_a)]["result_status"] == "DELETED"
    assert items[relative(output, candidate_b)]["result_status"] == "DELETED"
    assert items[relative(output, candidate_e)]["result_status"] == "SKIPPED_CHANGED"
    positions = [item["position"] for item in receipt["items"]]
    assert positions == sorted(set(positions))
    # Repeated execution is a monotonic no-op with zero new deletions.
    repeated = await execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    assert repeated["receipt"]["deleted_count"] == 2 and repeated["receipt"]["executed_at"] == receipt["executed_at"]
    assert candidate_e.exists() and protected_c.exists() and unknown_d.exists()
    # Restart/reopen preserves run, receipts, and item outcomes exactly.
    await schema.close_db()
    await schema.init_db()
    reopened = await cleanup.get_run(run["id"])
    assert reopened["lifecycle"] == "COMPLETED" and reopened["receipt"] == receipt
    persisted = {item["relative_path"]: item["result_status"] for item in reopened["items"]}
    assert persisted[relative(output, candidate_e)] == "SKIPPED_CHANGED"
    # Retry on a completed run never revives SKIPPED_CHANGED items.
    retried = await execution.retry_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    assert retried["lifecycle"] == "COMPLETED" and candidate_e.exists()


async def test_execute_observes_executing_lifecycle_and_orders_items(database, monkeypatch):
    db, output = database
    paths = [await candidate(output, bytes([65 + index]) * (index + 2)) for index in range(3)]
    run = await ready_run()
    observed, unlinked = [], []
    original_record, original_unlink = execution_db.record_item_outcome, execution._unlink

    async def recording(db_conn, *args, **kwargs):
        row = await cleanup._one(
            db_conn, "SELECT lifecycle FROM production_cleanup_run WHERE id=?", (run["id"],))
        observed.append(row["lifecycle"])
        return await original_record(db_conn, *args, **kwargs)

    def counting(path):
        unlinked.append(Path(path).name)
        return original_unlink(path)

    monkeypatch.setattr(execution_db, "record_item_outcome", recording)
    monkeypatch.setattr(execution, "_unlink", counting)
    result = await execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    assert observed == ["EXECUTING"] * 3
    assert len(unlinked) == 3 and all(not path.exists() for path in paths)
    assert result["lifecycle"] == "COMPLETED" and result["completed_at"]
    expected = sum(len(bytes([65 + index]) * (index + 2)) for index in range(3))
    assert result["receipt"]["deleted_bytes"] == expected


async def test_missing_file_is_already_absent_without_touching_ownership(database):
    db, output = database
    _, _, protected_path = await protected_reference(db, output)
    path = await candidate(output, b"gone")
    run = await ready_run()
    path.unlink()
    assets_before = (await (await db.execute("SELECT count(*) FROM production_asset")).fetchone())[0]
    jobs_before = (await (await db.execute("SELECT count(*) FROM production_job")).fetchone())[0]
    result = await execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    receipt = result["receipt"]
    assert result["lifecycle"] == "COMPLETED"
    assert receipt["already_absent_count"] == 1 and receipt["deleted_count"] == 0
    assert receipt["deleted_bytes"] == 0
    assert receipt_items(result)[relative(output, path)]["actual_reclaimed_bytes"] == 0
    assets_after = (await (await db.execute("SELECT count(*) FROM production_asset")).fetchone())[0]
    jobs_after = (await (await db.execute("SELECT count(*) FROM production_job")).fetchone())[0]
    assert (assets_before, jobs_before) == (assets_after, jobs_after)
    assert protected_path.read_bytes() == b"protected"



async def test_candidate_becoming_active_canonical_or_changed_is_preserved(database):
    db, output = database
    active_job, canonical_job = str(uuid4()), str(uuid4())
    await insert_terminal_job(db, active_job)
    await insert_terminal_job(db, canonical_job)
    await db.commit()
    active_path = write(output / "production" / active_job / "references" / "orphan.png", b"active")
    canonical_path = write(output / "production" / canonical_job / "references" / "orphan.png", b"canonical")
    changed_path = await candidate(output, b"before")
    run = await ready_run()
    await db.execute("UPDATE production_job SET status='GENERATING_IMAGE' WHERE id=?", (active_job,))
    asset_id = str(uuid4())
    await db.execute("""INSERT INTO production_asset
        (id,job_id,kind,position,local_path,status,metadata) VALUES (?,?,'GENERATED_IMAGE',NULL,?,'COMPLETED',?)""",
        (asset_id, canonical_job, str(canonical_path), json.dumps({"local_verified": True})))
    await db.execute("UPDATE production_job SET generated_image_asset_id=? WHERE id=?", (asset_id, canonical_job))
    changed_path.write_bytes(b"after-with-different-size")
    await db.commit()
    result = await execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    items = receipt_items(result)
    assert items[relative(output, active_path)]["result_status"] == "SKIPPED_PROTECTED"
    assert items[relative(output, canonical_path)]["result_status"] == "SKIPPED_PROTECTED"
    assert items[relative(output, changed_path)]["result_status"] == "SKIPPED_CHANGED"
    assert result["receipt"]["deleted_count"] == 0 and result["lifecycle"] == "COMPLETED"
    assert active_path.read_bytes() == b"active"
    assert canonical_path.read_bytes() == b"canonical"
    assert changed_path.read_bytes() == b"after-with-different-size"


async def test_materialized_copy_becoming_active_batch_is_preserved(database):
    db, output = database
    batch_id, job_id, source, copied = await insert_materialized_input(db, output)
    run = await ready_run()
    source_rel = source.relative_to(output / "production-input").as_posix()
    candidates = [item for item in run["items"] if item["decision"] == "CANDIDATE"]
    assert any(item["expected_root"] == "production-input" and item["relative_path"] == source_rel
               for item in candidates)
    coordinator = str(uuid4())
    await db.execute("""INSERT INTO production_batch(id,idempotency_key,source,request_fingerprint,target,input_batch_id)
        VALUES (?,?,'SELECTED','fp','FINAL',?)""", (coordinator, str(uuid4()), batch_id))
    await db.execute("INSERT INTO production_batch_item(batch_id,job_id,position) VALUES (?,?,1)",
                     (coordinator, job_id))
    await db.commit()
    result = await execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    assert result["receipt"]["deleted_count"] == 0
    assert receipt_items(result)[source_rel]["result_status"] == "SKIPPED_PROTECTED"
    assert copied.read_bytes() == b"source" and source.read_bytes() == b"source"


async def test_partial_failure_retry_and_restart_recovery(database, monkeypatch):
    db, output = database
    paths = [await candidate(output, f"payload-{index}".encode()) for index in range(3)]
    run = await ready_run()
    original = execution._unlink

    def flaky(path):
        if Path(path).name == paths[1].name:
            raise PermissionError("locked")
        return original(path)

    monkeypatch.setattr(execution, "_unlink", flaky)
    result = await execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    assert result["lifecycle"] == "COMPLETED_WITH_ERRORS" and result["error_code"] == "PARTIAL_EXECUTION"
    receipt = result["receipt"]
    assert receipt["deleted_count"] == 2 and receipt["failed_retryable_count"] == 1
    assert not paths[0].exists() and paths[1].exists() and not paths[2].exists()
    # Restart between partial failure and retry.
    await schema.close_db()
    await schema.init_db()
    calls = []

    def counting(path):
        calls.append(Path(path).name)
        return original(path)

    monkeypatch.setattr(execution, "_unlink", counting)
    retried = await execution.retry_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    assert retried["lifecycle"] == "COMPLETED"
    assert calls == [paths[1].name]  # retry only re-attempts the FAILED_RETRYABLE item
    assert not paths[1].exists()
    reopened = await cleanup.get_run(run["id"])
    by_name = {Path(item["relative_path"]).name: item for item in reopened["items"]}
    assert by_name[paths[1].name]["attempts"] == 2
    assert by_name[paths[0].name]["attempts"] == 1
    assert all(item["result_status"] == "DELETED" for item in by_name.values())
    # A further retry is a safe no-op; already-DELETED items are never re-unlinked.
    again = await execution.retry_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    assert again["lifecycle"] == "COMPLETED" and calls == [paths[1].name]


async def test_retry_rejected_for_ready_run(database):
    db, output = database
    await candidate(output, b"waiting")
    run = await ready_run()
    with pytest.raises(cleanup.CleanupValidationError) as exc:
        await execution.retry_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    assert exc.value.code == "INVALID_RETRY_STATE"



async def test_duplicate_and_concurrent_execute_converge(database, monkeypatch):
    db, output = database
    path = await candidate(output, b"duplicate")
    run = await ready_run()
    calls = []
    original = execution._unlink

    def counting(value):
        calls.append(value)
        return original(value)

    monkeypatch.setattr(execution, "_unlink", counting)
    first, second = await asyncio.gather(
        execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"]),
        execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"]))
    assert first["id"] == second["id"] == run["id"]
    assert len(calls) == 1 and not path.exists()
    assert first["receipt"]["deleted_count"] == 1 and second["receipt"]["deleted_count"] == 1
    again = await execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    assert again["lifecycle"] == "COMPLETED" and len(calls) == 1


async def test_active_claim_conflict_and_expired_claim_resume(database):
    db, output = database
    path = await candidate(output, b"claimed")
    run = await ready_run()
    claimed, action = await execution_db.claim_execution(
        db, run["id"], action="execute", fingerprint=run["candidate_fingerprint"],
        source_lifecycles=execution_db.EXECUTE_SOURCE_LIFECYCLES)
    assert claimed["lifecycle"] == "EXECUTING" and action == "execute"
    with pytest.raises(cleanup.CleanupValidationError) as conflict:
        await execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    assert conflict.value.code == "CLEANUP_CLAIM_ACTIVE"
    assert path.exists()
    # Simulated crash: claim persisted, process died before any delete; restart.
    await db.execute("UPDATE production_cleanup_run SET claim_expires_at='2000-01-01T00:00:00.000000Z' WHERE id=?",
                     (run["id"],))
    await db.commit()
    await schema.close_db()
    await schema.init_db()
    resumed = await execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    assert resumed["lifecycle"] == "COMPLETED" and resumed["receipt"]["deleted_count"] == 1
    assert not path.exists()


async def test_crash_after_delete_before_receipt_reconciles_already_absent(database, monkeypatch):
    db, output = database
    path = await candidate(output, b"crash-window")
    run = await ready_run()
    original = execution_db.record_item_outcome

    async def crash(*args, **kwargs):
        raise RuntimeError("simulated crash after unlink before receipt commit")

    monkeypatch.setattr(execution_db, "record_item_outcome", crash)
    with pytest.raises(RuntimeError):
        await execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    assert not path.exists()
    crashed = await cleanup.get_run(run["id"])
    assert crashed["lifecycle"] == "EXECUTING" and crashed["error_code"] == "EXECUTION_INTERRUPTED"
    monkeypatch.setattr(execution_db, "record_item_outcome", original)
    await schema.close_db()
    await schema.init_db()
    resumed = await execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    assert resumed["lifecycle"] == "COMPLETED"
    receipt = resumed["receipt"]
    # Conservative reconciliation: no fabricated reclaimed bytes, no second delete.
    assert receipt["already_absent_count"] == 1 and receipt["deleted_bytes"] == 0
    assert receipt["deleted_count"] == 0


async def test_cross_operation_fingerprint_and_no_cross_operation_deletion(database):
    db, output = database
    path_a = await candidate(output, b"run-a")
    run_a = await ready_run()
    path_b = await candidate(output, b"run-b")
    run_b = await ready_run()
    with pytest.raises(cleanup.CleanupValidationError) as exc:
        await execution.execute_run(run_b["id"], candidate_fingerprint=run_a["candidate_fingerprint"])
    assert exc.value.code == "STALE_CANDIDATE_FINGERPRINT"
    assert path_a.exists() and path_b.exists()
    # Executing run A only ever touches run A's persisted candidates.
    result = await execution.execute_run(run_a["id"], candidate_fingerprint=run_a["candidate_fingerprint"])
    assert result["receipt"]["deleted_count"] == 1
    assert not path_a.exists() and path_b.exists()


async def test_execution_never_touches_generation_or_canonical_media(database):
    db, output = database
    job_id, asset_id, protected_path = await protected_reference(db, output)
    path = await candidate(output, b"free")
    run = await ready_run()
    await execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    attempts = (await (await db.execute("SELECT count(*) FROM production_attempt")).fetchone())[0]
    job = await cleanup._one(db, "SELECT status,generated_image_asset_id FROM production_job WHERE id=?", (job_id,))
    asset = await cleanup._one(db, "SELECT status,local_path FROM production_asset WHERE id=?", (asset_id,))
    assert attempts == 0
    assert job["status"] == "COMPLETED" and asset["status"] == "COMPLETED"
    assert protected_path.read_bytes() == b"protected" and not path.exists()



async def _inject_malicious_item(db, run_id, position, relative_path, owner_id="spoofed"):
    await db.execute("""INSERT INTO production_cleanup_item
        (id,run_id,position,owner_type,owner_id,record_type,record_id,relative_path,expected_root,
         reason_code,decision,observed_size,observed_sha256,observed_mtime_ns,source_updated_at,source_evidence)
        VALUES (?,?,?,'PRODUCTION_JOB',?,NULL,NULL,?,'production','OWNER_CONFINED_ORPHAN_UNREACHABLE',
                'CANDIDATE',1,?,1,NULL,'{}')""",
        (str(uuid4()), run_id, position, owner_id, relative_path, "0" * 64))
    await db.commit()


async def test_malicious_persisted_items_never_escape_confinement(database, tmp_path):
    db, output = database
    good = await candidate(output, b"good")
    run = await ready_run()
    external = write(output.parent / "outside-root.txt", b"secret")
    payloads = ["../outside-root.txt", "owner/../../outside-root.txt", "/etc/passwd",
                "C:/Windows/win.ini", "owner/file:stream", "//server/share/file"]
    for index, payload in enumerate(payloads, 1):
        await _inject_malicious_item(db, run["id"], 100 + index, payload)
    # Owner spoofing: a crafted row pointing at another owner's canonical file.
    job_id, _, protected_path = await protected_reference(db, output)
    await _inject_malicious_item(db, run["id"], 200, relative(output, protected_path), owner_id=job_id)
    result = await execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    assert not good.exists()  # the one legitimate candidate still executed
    items = result["receipt"]["items"]
    hostile = [item for item in items if item["result_status"] != "DELETED"]
    assert len(hostile) == len(payloads) + 1
    assert all(item["result_status"] in ("FAILED_TERMINAL", "SKIPPED_PROTECTED", "SKIPPED_CHANGED")
               for item in hostile)
    assert external.read_bytes() == b"secret" and protected_path.read_bytes() == b"protected"
    # Terminal failures are never destructively retried.
    retried = await execution.retry_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    assert retried["lifecycle"] == "COMPLETED_WITH_ERRORS"
    assert external.read_bytes() == b"secret" and protected_path.read_bytes() == b"protected"


async def test_symlink_swap_after_dry_run_is_rejected(database, tmp_path):
    db, output = database
    path = await candidate(output, b"linkme")
    run = await ready_run()
    external = write(tmp_path / "swap-target.bin", b"swap-target-content")
    path.unlink()
    try:
        os.symlink(external, path)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable on this platform")
    result = await execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
    status = receipt_items(result)[relative(output, path)]["result_status"]
    assert status in ("SKIPPED_CHANGED", "SKIPPED_PROTECTED", "FAILED_TERMINAL")
    assert external.read_bytes() == b"swap-target-content"



async def test_storage_root_replacement_is_rejected(database, tmp_path):
    db, output = database
    path = await candidate(output, b"rooted")
    run = await ready_run()
    moved = output / "production-real"
    os.rename(output / "production", moved)
    external_root = tmp_path / "external-root"
    target = write(external_root / relative(output, path), b"external-bytes")
    try:
        os.symlink(external_root, output / "production", target_is_directory=True)
    except (OSError, NotImplementedError):
        os.rename(moved, output / "production")
        pytest.skip("Symlink creation is unavailable on this platform")
    try:
        result = await execution.execute_run(run["id"], candidate_fingerprint=run["candidate_fingerprint"])
        statuses = {item["result_status"] for item in result["receipt"]["items"]}
        assert "DELETED" not in statuses
        assert target.read_bytes() == b"external-bytes"
        assert (moved / relative(output, path)).read_bytes() == b"rooted"
    finally:
        (output / "production").unlink()
        os.rename(moved, output / "production")


async def test_api_execute_retry_validation_idempotency_and_safe_exposure(context):
    client, db, output = context
    path = await candidate(output, b"api-bytes")
    created = await client.post("/api/production/cleanup/dry-runs",
                                headers={"Idempotency-Key": str(uuid4())}, json={"overrides": overrides()})
    assert created.status_code == 201
    run = created.json()
    url = f"/api/production/cleanup/dry-runs/{run['id']}/execute"
    assert (await client.post(url, json={})).status_code == 422
    assert (await client.post(url, json={"candidate_fingerprint": "short"})).status_code == 422
    injected = {"candidate_fingerprint": "0" * 64, "local_path": "C:/secret", "classification": "CANDIDATE"}
    assert (await client.post(url, json=injected)).status_code == 422
    assert (await client.post(url, json={"candidate_fingerprint": "0" * 64})).status_code == 409
    missing = await client.post(f"/api/production/cleanup/dry-runs/{uuid4()}/execute",
                                json={"candidate_fingerprint": "0" * 64})
    assert missing.status_code == 404
    retry_url = f"/api/production/cleanup/dry-runs/{run['id']}/retry"
    fingerprint = {"candidate_fingerprint": run["candidate_fingerprint"]}
    assert (await client.post(retry_url, json=fingerprint)).status_code == 409
    assert path.exists()
    executed = await client.post(url, json=fingerprint)
    assert executed.status_code == 200
    payload = executed.json()
    assert payload["lifecycle"] == "COMPLETED" and payload["receipt"]["deleted_count"] == 1
    assert payload["receipt"]["deleted_bytes"] == len(b"api-bytes")
    assert not path.exists()
    repeated = await client.post(url, json=fingerprint)
    assert repeated.status_code == 200 and repeated.json()["receipt"]["deleted_count"] == 1
    detail = (await client.get(f"/api/production/cleanup/dry-runs/{run['id']}")).json()
    assert detail["receipt"]["deleted_count"] == 1
    raw = json.dumps(detail)
    assert str(output) not in raw and "claim_token" not in raw
    settled = await client.post(retry_url, json=fingerprint)
    assert settled.status_code == 200 and settled.json()["lifecycle"] == "COMPLETED"
