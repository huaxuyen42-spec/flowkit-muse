"""Task 11F controlled no-generation acceptance for Production Studio retention.

One integrated fixture graph exercises the approved Task 11 workflow end to end:
inventory -> persisted dry run -> ownership change -> explicit confirmed
execution -> receipt -> retry -> restart/reopen persistence. All filesystem
deletion happens only inside pytest temp roots; no Flow remote operation, no
generation, and no real runtime file is ever touched.
"""
import hashlib
import json
from pathlib import Path
from uuid import uuid4

from agent.db import production_cleanup as cleanup
from agent.db import production_preset, schema
from agent.services import production_cleanup as cleanup_service
from agent.services import production_cleanup_execution as execution
from tests.unit.test_production_cleanup_lifecycle import (
    database,  # noqa: F401  (fixture: temp DB + temp storage root)
    complete_jobs, make_plan, make_preset, materialize, overrides, picture, snapshot,
)


def kol_metadata(raw, name):
    return {"filename": name, "content_type": "image/png", "extension": ".png",
            "width": 32, "height": 24, "size_bytes": len(raw), "local_verified": True,
            "sha256": hashlib.sha256(raw).hexdigest()}


async def generation_rows(db):
    return (await (await db.execute("SELECT count(*) FROM production_attempt")).fetchone())[0]


async def local_path(db, table, row_id):
    row = await (await db.execute(f"SELECT local_path FROM {table} WHERE id=?", (row_id,))).fetchone()
    return row["local_path"] if row else None
    row = await (await db.execute(f"SELECT local_path FROM {table} WHERE id=?", (row_id,))).fetchone()
    return row["local_path"] if row else None


async def test_integrated_retention_acceptance(database, monkeypatch):
    db, output = database
    attempts_before = await generation_rows(db)

    # A. Fixture ownership graph (plans/presets/jobs/copies/canonical/orphan/UNKNOWN)
    active_preset = await make_preset(db, name="Acceptance Active")
    archived_preset = await make_preset(db, name="Acceptance Archived")
    await production_preset.set_archived(archived_preset["id"], True)
    replaced_raw = picture("salmon")
    replaced, created = await production_preset.replace_kol(
        active_preset["id"], replaced_raw, kol_metadata(replaced_raw, "kol-new.png"), str(uuid4()))
    assert created and replaced["kol_asset"]["id"] != active_preset["kol_asset"]["id"]

    plan = await materialize(db, await make_plan(db, kol=True, refs=2, preset_id=active_preset["id"],
                                                 preset_name=active_preset["name"],
                                                 preset_kol_asset_id=active_preset["kol_asset"]["id"]))
    plan = await complete_jobs(db, plan)
    changed_plan = await complete_jobs(db, await materialize(db, await make_plan(db, refs=1)))
    edited_plan = await complete_jobs(db, await materialize(db, await make_plan(db, refs=1)))

    job_id = plan["items"][0]["job_id"]
    canonical_path = output / "production" / job_id / "canonical" / "final.mp4"
    canonical_path.parent.mkdir(parents=True, exist_ok=True)
    canonical_path.write_bytes(b"canonical-final")
    canonical_id = str(uuid4())
    await db.execute("""INSERT INTO production_asset
        (id,job_id,kind,local_path,status,metadata) VALUES (?,?,'FINAL_VIDEO',?,'COMPLETED',?)""",
        (canonical_id, job_id, str(canonical_path), json.dumps({"local_verified": True})))
    await db.execute("UPDATE production_job SET final_video_asset_id=? WHERE id=?", (canonical_id, job_id))
    await db.commit()

    stale_owner = str(uuid4())
    stale_path = output / "production" / stale_owner / "references" / "orphan.png"
    stale_path.parent.mkdir(parents=True, exist_ok=True)
    stale_path.write_bytes(b"stale-orphan-bytes")
    external = output.parent / "outside-secret.bin"
    external.write_bytes(b"secret")
    unknown_id = str(uuid4())
    await db.execute("""INSERT INTO production_asset
        (id,job_id,kind,position,local_path,status,metadata,reference_role)
        VALUES (?,?,'REFERENCE',99,?,'COMPLETED',?,'REF_A')""",
        (unknown_id, job_id, str(external), json.dumps({"local_verified": True})))
    await db.commit()

    # No lifecycle event above may delete bytes automatically.
    assert stale_path.is_file() and canonical_path.is_file() and external.is_file()

    # B. Inventory classification and exact totals.
    snapshot_value = cleanup.validate_policy_snapshot(snapshot())
    inventory = await cleanup.inventory(db, snapshot_value)
    by_id = {item["record_id"]: item for item in inventory}
    by_path = {item["relative_path"]: item for item in inventory}
    assert by_id[replaced["kol_asset"]["id"]]["reason_code"] == "LIVE_PRESET_ASSET"
    old_kol = active_preset["kol_asset"]["id"]
    assert by_id[old_kol]["decision"] == "CANDIDATE"
    assert by_id[old_kol]["reason_code"] == "REPLACED_PRESET_KOL_UNREACHABLE"
    assert by_id[archived_preset["kol_asset"]["id"]]["reason_code"] == "ARCHIVED_PRESET_ASSET"
    plan_assets = [row["id"] for row in await (await db.execute(
        "SELECT id FROM production_input_asset WHERE input_batch_id=?", (plan["id"],))).fetchall()]
    changed_asset = changed_plan["items"][0]["ref_asset_id"]
    edited_asset = edited_plan["items"][0]["ref_asset_id"]
    for asset_id in [*plan_assets, changed_asset, edited_asset]:
        assert by_id[asset_id]["decision"] == "CANDIDATE"
    assert by_id[canonical_id]["reason_code"] == "CANONICAL_OR_GENERATED_MEDIA"
    assert by_id[unknown_id]["decision"] == "UNKNOWN"
    orphan_item = by_path[f"{stale_owner}/references/orphan.png"]
    assert orphan_item["decision"] == "CANDIDATE"
    candidate_ids = [*plan_assets, changed_asset, edited_asset, old_kol]
    totals = cleanup_service._totals(inventory)
    assert totals["by_decision"]["CANDIDATE"]["count"] == len(candidate_ids) + 1
    expected_candidate_bytes = sum(by_id[key]["observed_size"] for key in candidate_ids) \
        + orphan_item["observed_size"]
    assert totals["by_decision"]["CANDIDATE"]["bytes"] == expected_candidate_bytes


    # C. Persisted dry run: immutable snapshot, fingerprint, ordered items, totals.
    run, created = await cleanup.create_run(idempotency_key=str(uuid4()), overrides=overrides())
    assert created and run["lifecycle"] == "READY" and run["candidate_fingerprint"]
    fingerprint = run["candidate_fingerprint"]
    assert [item["position"] for item in run["items"]] == list(range(1, len(run["items"]) + 1))
    snapshot_blob = json.dumps(run["policy_snapshot"], sort_keys=True)
    # Historical snapshot must not silently recompute when reality changes later.
    edited_path = Path(await local_path(db, "production_input_asset", edited_asset))
    edited_path.write_bytes(b"edited-evidence-after-dry-run")
    historical = await cleanup.get_run(run["id"])
    assert json.dumps(historical["policy_snapshot"], sort_keys=True) == snapshot_blob
    assert historical["candidate_fingerprint"] == fingerprint

    # D. Ownership/evidence change AFTER the dry run.
    await db.execute("UPDATE production_job SET status='GENERATING_CLIPS' WHERE id=?",
                     (changed_plan["items"][0]["job_id"],))
    await db.commit()

    # E. Explicit confirmed execution: only genuinely stale candidates deleted.
    result = await execution.execute_run(run["id"], candidate_fingerprint=fingerprint)
    assert result["lifecycle"] == "COMPLETED"
    receipt = result["receipt"]
    assert receipt["skipped_protected_count"] == 1
    assert receipt["skipped_changed_count"] == 1
    assert receipt["failed_retryable_count"] == 0 and receipt["failed_terminal_count"] == 0
    assert receipt["deleted_count"] == len(plan_assets) + 2  # plan sources + replaced KOL + orphan
    expected_reclaimed = sum(by_id[key]["observed_size"] for key in plan_assets) \
        + by_id[old_kol]["observed_size"] + orphan_item["observed_size"]
    assert receipt["deleted_bytes"] == expected_reclaimed
    assert not stale_path.exists()
    assert not Path(await local_path(db, "production_preset_asset", old_kol)).exists()
    for asset_id in plan_assets:
        assert not Path(await local_path(db, "production_input_asset", asset_id)).exists()
    changed_path = Path(await local_path(db, "production_input_asset", changed_asset))
    assert changed_path.is_file()
    assert edited_path.read_bytes() == b"edited-evidence-after-dry-run"
    assert canonical_path.read_bytes() == b"canonical-final"
    assert external.read_bytes() == b"secret"
    active_kol_path = Path(await local_path(db, "production_preset_asset", replaced["kol_asset"]["id"]))
    archived_kol_path = Path(await local_path(db, "production_preset_asset", archived_preset["kol_asset"]["id"]))
    assert active_kol_path.is_file() and archived_kol_path.is_file()

    # F. Repeated execution: monotonic no-op, zero new deletions.
    repeated = await execution.execute_run(run["id"], candidate_fingerprint=fingerprint)
    assert repeated["lifecycle"] == "COMPLETED"
    assert repeated["receipt"]["deleted_count"] == receipt["deleted_count"]
    assert repeated["receipt"]["executed_at"] == receipt["executed_at"]

    # G. Retry semantics: only FAILED_RETRYABLE items may be retried.
    await complete_jobs(db, await materialize(db, await make_plan(db, refs=1)))
    run2, created2 = await cleanup.create_run(idempotency_key=str(uuid4()), overrides=overrides())
    assert created2 and run2["candidate_count"] >= 1
    original_unlink = execution._unlink

    def locked(path):
        raise PermissionError("locked fixture")

    monkeypatch.setattr(execution, "_unlink", locked)
    failed = await execution.execute_run(run2["id"], candidate_fingerprint=run2["candidate_fingerprint"])
    assert failed["lifecycle"] == "COMPLETED_WITH_ERRORS"
    assert failed["receipt"]["failed_retryable_count"] == run2["candidate_count"]
    assert failed["receipt"]["deleted_count"] == 0
    monkeypatch.setattr(execution, "_unlink", original_unlink)
    recovered = await execution.retry_run(run2["id"], candidate_fingerprint=run2["candidate_fingerprint"])
    assert recovered["lifecycle"] == "COMPLETED"
    assert recovered["receipt"]["failed_retryable_count"] == 0
    # A retry on the fully-settled first run never re-deletes anything.
    settled = await execution.retry_run(run["id"], candidate_fingerprint=fingerprint)
    assert settled["lifecycle"] == "COMPLETED"
    assert settled["receipt"]["deleted_count"] == receipt["deleted_count"]
    assert await generation_rows(db) == attempts_before

    # H. Restart/reopen: operation, receipts, history and totals persist exactly.
    await schema.close_db()
    await schema.init_db()
    db = await schema.get_db()
    reopened = await cleanup.get_run(run["id"])
    assert reopened["lifecycle"] == "COMPLETED" and reopened["receipt"] == receipt
    runs, total = await cleanup.list_runs()
    assert total >= 2 and {entry["id"] for entry in runs} >= {run["id"], run2["id"]}
    post = await execution.execute_run(run["id"], candidate_fingerprint=fingerprint)
    assert post["receipt"]["deleted_count"] == receipt["deleted_count"]
    assert canonical_path.is_file() and external.is_file()
    assert await generation_rows(db) == attempts_before
