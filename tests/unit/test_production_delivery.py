"""Task 12B Production Studio Delivery data-foundation tests.

Every fixture lives in a pytest temp directory and a temporary SQLite database;
no real runtime media, database, Flow state, or generation is touched.
"""
import asyncio
import hashlib
import json
from uuid import uuid4

import pytest

from agent.db import production_cleanup as cleanup
from agent.db import production_delivery as delivery
from agent.db import schema

PROJECT_ID = "d0000000-0000-4000-8000-000000000001"


@pytest.fixture
async def database(tmp_path, monkeypatch):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "delivery.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    import agent.config
    import agent.services.production_assets as production_assets
    monkeypatch.setattr(agent.config, "OUTPUT_DIR", tmp_path / "output")
    # production_assets binds OUTPUT_DIR at import time; patch both bindings so
    # fixture bytes can never land in the real runtime output root.
    monkeypatch.setattr(production_assets, "OUTPUT_DIR", tmp_path / "output")
    await schema.init_db()
    await schema.init_db()
    db = await schema.get_db()
    await db.execute("INSERT INTO project(id,name,status) VALUES(?,?,'ACTIVE')", (PROJECT_ID, "Delivery"))
    await db.commit()
    yield db, tmp_path / "output"
    await schema.close_db()


async def completed_job(db, output, *, name="Final Job", status="COMPLETED", archived=False,
                        with_final=True, verify=True, corrupt_sha=False, missing_file=False,
                        asset_status="COMPLETED", preset_id=None, preset_name=None):
    job_id = str(uuid4())
    await db.execute(
        "INSERT INTO production_job(id,name,flowkit_project_id,orientation,material,image_prompt,"
        "status,archived_at,preset_id,preset_name_at_creation) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (job_id, name, PROJECT_ID, "VERTICAL", "realistic", "prompt",
         status, "now" if archived else None, preset_id, preset_name))
    await db.executemany(
        "INSERT INTO production_clip(id,job_id,position,prompt) VALUES(?,?,?,?)",
        [(str(uuid4()), job_id, position, f"clip {position}") for position in (1, 2)])
    if with_final:
        data = f"final-bytes-{job_id}".encode()
        path = output / "production" / job_id / "final" / "final.mp4"
        if not missing_file:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        sha = hashlib.sha256(b"other-bytes" if corrupt_sha else data).hexdigest()
        metadata = {"duration": 30.0, "width": 720, "height": 1280, "fps": 24.0,
                    "size_bytes": len(data), "audio_present": True, "sha256": sha,
                    "local_verified": verify, "download_status": "COMPLETED",
                    "concat_mode": "copy", "sources": []}
        asset_id = str(uuid4())
        await db.execute(
            "INSERT INTO production_asset(id,job_id,kind,local_path,status,metadata) "
            "VALUES(?,?,'FINAL_VIDEO',?,?,?)",
            (asset_id, job_id, str(path), asset_status, json.dumps(metadata)))
        await db.execute("UPDATE production_job SET final_video_asset_id=? WHERE id=?",
                         (asset_id, job_id))
    await db.commit()
    return job_id


def snapshot(**changes):
    value = {"policy_id": "test-policy", "name": "Test policy", "description": "fail closed",
             "enabled_candidate_classes": list(cleanup.CANDIDATE_CLASSES),
             "minimum_ages": {name: 0 for name in cleanup.CANDIDATE_CLASSES}}
    value.update(changes)
    return value


async def inventory_evidence(db):
    result = {}
    for item in await cleanup.inventory(db, cleanup.validate_policy_snapshot(snapshot())):
        result[item["owner_id"], item["relative_path"]] = item["decision"]
    return result


def test_state_model_is_centralized():
    assert set(delivery.ALLOWED_TRANSITIONS["IN_REVIEW"]) == {"APPROVED", "REJECTED"}
    assert set(delivery.ALLOWED_TRANSITIONS["APPROVED"]) == {"IN_REVIEW", "PUBLISHED"}
    assert set(delivery.ALLOWED_TRANSITIONS["REJECTED"]) == {"IN_REVIEW"}
    assert delivery.ALLOWED_TRANSITIONS["PUBLISHED"] == frozenset()
    assert set(delivery.STATUSES) == {"IN_REVIEW", "APPROVED", "REJECTED", "PUBLISHED", "ARCHIVED"}


async def test_migration_fresh_repeated_upgrade_and_restart(database):
    db, output = database
    job_id = await completed_job(db, output)
    tables = {row[0] for row in await (await db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")).fetchall()}
    assert {"production_delivery", "production_delivery_receipt"} <= tables
    indexes = {row[0] for row in await (await db.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'production_delivery%'")).fetchall()}
    assert {"production_delivery_status", "production_delivery_job",
            "production_delivery_preset", "production_delivery_created"} <= indexes
    counts_before = {table: (await (await db.execute(f"SELECT count(*) FROM {table}")).fetchone())[0]
                     for table in ("production_job", "production_clip", "production_asset")}
    # Representative pre-Task12 upgrade: drop the delivery tables, re-run init.
    await db.executescript("DROP TABLE IF EXISTS production_delivery;"
                           "DROP TABLE IF EXISTS production_delivery_receipt;")
    await schema.close_db()
    await schema.init_db()
    await schema.init_db()
    db = await schema.get_db()
    counts_after = {table: (await (await db.execute(f"SELECT count(*) FROM {table}")).fetchone())[0]
                    for table in ("production_job", "production_clip", "production_asset")}
    assert counts_before == counts_after
    assert (await (await db.execute("SELECT count(*) FROM production_delivery")).fetchone())[0] == 0
    # Reopen/restart keeps persistence working.
    await schema.close_db()
    db = await schema.get_db()
    assert (await (await db.execute("SELECT count(*) FROM production_delivery_receipt")).fetchone())[0] == 0
    assert (await (await db.execute(
        "SELECT count(*) FROM production_job WHERE id=?", (job_id,))).fetchone())[0] == 1


async def test_intake_guards_reject_ineligible_jobs(database):
    db, output = database
    cases = {
        "JOB_NOT_FOUND": None,
        "NOT_COMPLETED": await completed_job(db, output, status="DRAFT"),
        "NO_FINAL": await completed_job(db, output, with_final=False),
        "FINAL_UNVERIFIED": await completed_job(db, output, verify=False),
        "FINAL_UNVERIFIED_2": await completed_job(db, output, asset_status="PENDING"),
        "FINAL_UNVERIFIED_3": await completed_job(db, output, corrupt_sha=True),
        "FINAL_UNVERIFIED_4": await completed_job(db, output, missing_file=True),
        "ARCHIVED_JOB": await completed_job(db, output, archived=True),
    }
    for code, job_id in cases.items():
        with pytest.raises(delivery.DeliveryError) as exc:
            await delivery.create_delivery(job_id or str(uuid4()), str(uuid4()))
        assert exc.value.code == code.split("_2")[0].split("_3")[0].split("_4")[0], code
        assert (await (await db.execute("SELECT count(*) FROM production_delivery")).fetchone())[0] == 0


async def test_create_snapshot_idempotency_and_immutability(database):
    db, output = database
    await db.execute(
        "INSERT INTO production_preset(id,name,flowkit_project_id,orientation,material,image_prompt,clip_prompts)"
        " VALUES('preset-1','Preset A',?,'VERTICAL','realistic','p','[]')", (PROJECT_ID,))
    await db.commit()
    job_id = await completed_job(db, output, preset_id="preset-1", preset_name="Preset A")
    asset = dict(await (await db.execute(
        "SELECT * FROM production_asset WHERE job_id=?", (job_id,))).fetchone())
    metadata = json.loads(asset["metadata"])
    record, created = await delivery.create_delivery(job_id, "key-1")
    assert created and record["status"] == "IN_REVIEW"
    # Immutable identity snapshot equals the verified repository probe.
    assert record["final_asset_id"] == asset["id"]
    assert record["final_sha256"] == metadata["sha256"]
    assert record["final_size_bytes"] == metadata["size_bytes"]
    assert record["final_duration"] == metadata["duration"]
    assert record["final_width"] == metadata["width"] and record["final_height"] == metadata["height"]
    assert record["final_fps"] == metadata["fps"] and record["audio_present"] is True
    assert record["orientation"] == "VERTICAL" and record["material"] == "realistic"
    assert record["flowkit_project_id"] == PROJECT_ID
    assert record["preset_id"] == "preset-1" and record["preset_name_at_creation"] == "Preset A"
    assert record["clip_count"] == 2 and record["title"] == "Final Job"
    assert record["format_hint"] == "SHORT" and record["file_url"].endswith("/file")
    assert "local_path" not in record
    # Same key converges; different key still finds the same single record.
    replay, created_again = await delivery.create_delivery(job_id, "key-1")
    assert not created_again and replay == record
    other_key, _ = await delivery.create_delivery(job_id, "key-2")
    assert other_key["id"] == record["id"]
    # Same key with a different body conflicts safely.
    with pytest.raises(delivery.DeliveryError) as exc:
        await delivery.create_delivery(job_id, "key-1", title="Different")
    assert exc.value.status == 409 and exc.value.code == "IDEMPOTENCY_CONFLICT"
    assert (await (await db.execute("SELECT count(*) FROM production_delivery")).fetchone())[0] == 1
    # Later asset metadata edits never rewrite the immutable snapshot.
    metadata["sha256"] = "0" * 64
    await db.execute("UPDATE production_asset SET metadata=? WHERE id=?",
                     (json.dumps(metadata), asset["id"]))
    await db.commit()
    unchanged = await delivery.get(record["id"])
    assert unchanged["final_sha256"] == record["final_sha256"]
    assert await delivery.get_for_job(job_id) == unchanged
    assert (await (await db.execute(
        "SELECT count(*) FROM production_delivery_receipt WHERE operation='create'")).fetchone())[0] == 2


async def test_state_transition_matrix_and_archive_restore(database):
    db, output = database
    job_id = await completed_job(db, output)
    record, _ = await delivery.create_delivery(job_id, str(uuid4()))
    current = record["updated_at"]
    # IN_REVIEW -> PUBLISHED is refused (not approved).
    with pytest.raises(delivery.DeliveryError) as exc:
        await delivery.transition(record["id"], "PUBLISHED", current)
    assert exc.value.code == "DELIVERY_NOT_APPROVED" and exc.value.status == 409
    # Rejection requires a note; a noted rejection succeeds.
    with pytest.raises(delivery.DeliveryError) as exc:
        await delivery.transition(record["id"], "REJECTED", current)
    assert exc.value.code == "REVIEW_NOTE_REQUIRED"
    rejected = await delivery.transition(record["id"], "REJECTED", current, review_note="Màu sai")
    assert rejected["status"] == "REJECTED" and rejected["review_note"] == "Màu sai"
    assert rejected["reviewed_at"]
    # REJECTED -> PUBLISHED refused; re-open works; stale writes refused.
    with pytest.raises(delivery.DeliveryError) as exc:
        await delivery.transition(record["id"], "PUBLISHED", rejected["updated_at"])
    assert exc.value.code == "DELIVERY_NOT_APPROVED"
    with pytest.raises(delivery.DeliveryError) as exc:
        await delivery.transition(record["id"], "APPROVED", current)
    assert exc.value.code == "STALE_UPDATE" and exc.value.status == 409
    reopened = await delivery.transition(record["id"], "IN_REVIEW", rejected["updated_at"])
    assert reopened["status"] == "IN_REVIEW"
    approved = await delivery.transition(record["id"], "APPROVED", reopened["updated_at"])
    assert approved["status"] == "APPROVED"
    # Publish writes evidence in the same transaction as the status change.
    published = await delivery.transition(record["id"], "PUBLISHED", approved["updated_at"],
                                          published_url="https://youtube.com/watch?v=x",
                                          scheduled_for="2026-10-01T09:00:00Z")
    assert published["status"] == "PUBLISHED" and published["published_at"]
    assert published["published_url"] == "https://youtube.com/watch?v=x"
    assert published["scheduled_for"] == "2026-10-01T09:00:00Z"
    # History stays honest: PUBLISHED cannot return to IN_REVIEW but may archive.
    with pytest.raises(delivery.DeliveryError) as exc:
        await delivery.transition(record["id"], "IN_REVIEW", published["updated_at"])
    assert exc.value.code == "INVALID_TRANSITION"
    archived = await delivery.set_archived(record["id"], True, published["updated_at"])
    assert archived["status"] == "ARCHIVED" and archived["previous_status"] == "PUBLISHED"
    assert archived["archived_at"]
    # Metadata edits are refused while archived.
    with pytest.raises(delivery.DeliveryError) as exc:
        await delivery.update_metadata(record["id"], archived["updated_at"], title="New")
    assert exc.value.code == "DELIVERY_ARCHIVED"
    restored = await delivery.set_archived(record["id"], False, archived["updated_at"])
    assert restored["status"] == "PUBLISHED" and restored["previous_status"] is None
    assert restored["archived_at"] is None and restored["published_at"] == published["published_at"]
    # Same-status transition is refused.
    with pytest.raises(delivery.DeliveryError) as exc:
        await delivery.transition(record["id"], "PUBLISHED", restored["updated_at"])
    assert exc.value.code == "INVALID_TRANSITION"


async def test_metadata_validation_and_optimistic_concurrency(database):
    db, output = database
    job_id = await completed_job(db, output)
    record, _ = await delivery.create_delivery(job_id, str(uuid4()))
    updated = await delivery.update_metadata(
        record["id"], record["updated_at"], title="Tiêu đề mới", tags=["a", "b"],
        description="mô tả", channel="Kênh", language="vi",
        scheduled_for="2026-12-01T00:00:00+07:00", notes="ghi chú")
    assert updated["title"] == "Tiêu đề mới"
    assert updated["tags"] == ["a", "b"]
    assert updated["scheduled_for"] == "2026-12-01T00:00:00+07:00"
    assert updated["updated_at"] > updated["created_at"]
    # Optimistic concurrency: stale and missing expectations both fail closed.
    with pytest.raises(delivery.DeliveryError) as exc:
        await delivery.update_metadata(record["id"], record["updated_at"], title="stale")
    assert exc.value.code == "STALE_UPDATE" and exc.value.status == 409
    with pytest.raises(delivery.DeliveryError) as exc:
        await delivery.update_metadata(record["id"], None, title="missing")
    assert exc.value.code == "EXPECTED_UPDATED_AT_REQUIRED"
    # Immutable and unknown fields are rejected; review_note is decision-owned.
    for values in ({"final_sha256": "x"}, {"status": "APPROVED"}, {"preset_id": "p"},
                   {"job_created_at": "x"}, {"unknown": 1}, {"review_note": "nope"}):
        with pytest.raises(delivery.DeliveryError):
            await delivery.update_metadata(record["id"], updated["updated_at"], **values)
    # Strict validation bounds.
    for values in ({"title": " "}, {"title": "x" * 121}, {"description": "x" * 5001},
                   {"tags": [f"t{i}" for i in range(31)]}, {"tags": ["x" * 51]},
                   {"tags": "not-a-list"}, {"channel": "x" * 121}, {"language": "x"},
                   {"language": "x" * 17}, {"published_url": "ftp://bad"},
                   {"scheduled_for": "not-a-date"}, {"scheduled_for": "2026-10-01T09:00:00"},
                   {"description": "x" * 5001}, {"notes": "x" * 2001}):
        with pytest.raises(delivery.DeliveryError):
            await delivery.update_metadata(record["id"], updated["updated_at"], **values)
    # Missing delivery / filter validation fail closed.
    with pytest.raises(delivery.DeliveryError) as exc:
        await delivery.update_metadata(str(uuid4()), "anything", title="x")
    assert exc.value.code == "DELIVERY_NOT_FOUND"
    for kwargs in ({"status": "NOPE"}, {"orientation": "DIAGONAL"}, {"limit": 0},
                   {"limit": 101}, {"offset": -1}, {"date_from": "junk"}):
        with pytest.raises(delivery.DeliveryError):
            await delivery.list_deliveries(**kwargs)


async def test_restart_persistence(database):
    db, output = database
    job_id = await completed_job(db, output)
    record, _ = await delivery.create_delivery(job_id, "restart-key")
    await delivery.update_metadata(record["id"], record["updated_at"], title="Persistent", tags=["keep"])
    before = await delivery.get(record["id"])
    before_receipt = dict(await (await db.execute(
        "SELECT * FROM production_delivery_receipt WHERE operation='create' AND idempotency_key='restart-key'"
    )).fetchone())
    await schema.close_db()
    db = await schema.get_db()
    after = await delivery.get(record["id"])
    assert after == before
    after_receipt = dict(await (await db.execute(
        "SELECT * FROM production_delivery_receipt WHERE operation='create' AND idempotency_key='restart-key'"
    )).fetchone())
    assert after_receipt == before_receipt
    replay, created = await delivery.create_delivery(job_id, "restart-key")
    assert not created and replay == before


async def test_delete_is_metadata_only(database):
    db, output = database
    job_id = await completed_job(db, output)
    record, _ = await delivery.create_delivery(job_id, str(uuid4()))
    counts_before = {table: (await (await db.execute(f"SELECT count(*) FROM {table}")).fetchone())[0]
                     for table in ("production_job", "production_asset", "production_attempt",
                                   "production_clip")}
    final_path = output / "production" / job_id / "final" / "final.mp4"
    assert final_path.is_file()
    assert await delivery.delete_delivery(record["id"]) is True
    assert await delivery.delete_delivery(record["id"]) is None
    counts_after = {table: (await (await db.execute(f"SELECT count(*) FROM {table}")).fetchone())[0]
                    for table in ("production_job", "production_asset", "production_attempt",
                                  "production_clip")}
    assert counts_before == counts_after
    assert final_path.is_file()
    assert (await (await db.execute(
        "SELECT final_video_asset_id FROM production_job WHERE id=?", (job_id,))).fetchone())[0]
    assert (await (await db.execute(
        "SELECT count(*) FROM production_delivery_receipt WHERE result_id=?",
        (record["id"],))).fetchone())[0] == 0


async def test_bulk_idempotency_convergence_and_mixing(database):
    db, output = database
    first = await completed_job(db, output, name="One")
    second = await completed_job(db, output, name="Two")
    ineligible = await completed_job(db, output, name="Draft", status="DRAFT")
    unknown = str(uuid4())
    request_ids = [first, second, ineligible, unknown, first, second]
    report, created = await delivery.bulk_create(request_ids, "bulk-key")
    assert created
    assert len(report["created"]) == 2 and report["existing"] == []
    reasons = {row["reason"] for row in report["skipped"]}
    assert reasons == {"NOT_COMPLETED", "NOT_FOUND"} and len(report["skipped"]) == 2
    # Repeated call converges to the identical report from the persisted receipt.
    replay, created_again = await delivery.bulk_create(request_ids, "bulk-key")
    assert not created_again and replay == report
    # A different body with the same key conflicts safely.
    with pytest.raises(delivery.DeliveryError) as exc:
        await delivery.bulk_create([first], "bulk-key")
    assert exc.value.code == "IDEMPOTENCY_CONFLICT"
    # A racing single intake on the same job yields exactly one row.
    single, single_created = await delivery.create_delivery(first, str(uuid4()))
    assert not single_created
    assert (await (await db.execute("SELECT count(*) FROM production_delivery")).fetchone())[0] == 2
    # A new bulk key over the same jobs reports everything as existing.
    repeat, _ = await delivery.bulk_create([first, second], "bulk-key-2")
    assert repeat["created"] == [] and len(repeat["existing"]) == 2


async def test_task11_cleanup_classification_unaffected(database):
    db, output = database
    job_id = await completed_job(db, output)
    before = await inventory_evidence(db)
    record, _ = await delivery.create_delivery(job_id, str(uuid4()))
    await delivery.transition(record["id"], "APPROVED", record["updated_at"])
    after = await inventory_evidence(db)
    assert before == after
    protected = [decision for decision in after.values() if decision == "PROTECTED"]
    assert protected and set(after.values()) <= {"PROTECTED", "CANDIDATE", "UNKNOWN"}


async def test_constraints_fail_closed(database):
    db, output = database
    job_id = await completed_job(db, output)
    record, _ = await delivery.create_delivery(job_id, str(uuid4()))
    base = dict(await (await db.execute(
        "SELECT * FROM production_delivery WHERE id=?", (record["id"],))).fetchone())
    invalid_rows = [
        {**base, "id": str(uuid4()), "job_id": job_id},                      # UNIQUE(job_id)
        {**base, "id": str(uuid4()), "status": "MAYBE"},                     # invalid state
        {**base, "id": str(uuid4()), "final_size_bytes": -1},                # negative size
        {**base, "id": str(uuid4()), "final_duration": 0},                   # non-positive duration
        {**base, "id": str(uuid4()), "final_width": 0, "final_height": 0},   # bad dimensions
        {**base, "id": str(uuid4()), "audio_present": 2},                    # invalid audio flag
        {**base, "id": str(uuid4()), "title": ""},                           # empty title
        {**base, "id": str(uuid4()), "published_url": "gopher://x"},         # bad URL scheme
        {**base, "id": str(uuid4()), "tags": "not-json"},                    # invalid tags JSON
    ]
    for values in invalid_rows:
        columns = ", ".join(values)
        with pytest.raises(Exception):
            await db.execute(
                f"INSERT INTO production_delivery ({columns}) VALUES ({', '.join('?' for _ in values)})",
                tuple(values.values()))
        await db.rollback()
    assert (await (await db.execute("SELECT count(*) FROM production_delivery")).fetchone())[0] == 1


async def test_summary_list_and_export_helpers(database):
    db, output = database
    first = await completed_job(db, output, name="Short vertical")
    second = await completed_job(db, output, name="Other job")
    one, _ = await delivery.create_delivery(first, str(uuid4()), title="Ngắn, dọc \"x\"\ndòng")
    two, _ = await delivery.create_delivery(second, str(uuid4()))
    two = await delivery.transition(two["id"], "APPROVED", two["updated_at"])
    listing = await delivery.list_deliveries(status="IN_REVIEW")
    assert listing["total"] == 1 and listing["items"][0]["id"] == one["id"]
    listing = await delivery.list_deliveries(search="dọc")
    assert listing["total"] == 1 and listing["items"][0]["id"] == one["id"]
    assert (await delivery.list_deliveries(status="PUBLISHED"))["total"] == 0
    summary = await delivery.summary()
    assert summary["total"] == 2 and summary["by_status"]["APPROVED"]["count"] == 1
    assert summary["by_status"]["IN_REVIEW"]["count"] == 1
    assert summary["total_bytes"] == one["final_size_bytes"] + two["final_size_bytes"]
    # JSON manifest: versioned shape, no absolute host paths.
    payload = delivery.manifest_json([one, two])
    assert payload["version"] == delivery.MANIFEST_VERSION and payload["count"] == 2
    text = json.dumps(payload)
    assert str(output) not in text and ":\\" not in text
    assert all(row["file_url"].startswith("/api/production/assets/") for row in payload["items"])
    # CSV manifest: every field quoted; commas/quotes/newlines survive round-trip.
    import csv
    import io
    csv_text = delivery.manifest_csv([one, two])
    rows = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(rows) == 2
    assert rows[0]["title"] == one["title"]
    assert rows[1]["status"] == "APPROVED"
    assert all(row["file_url"].startswith("/api/production/assets/") for row in rows)
    assert str(output) not in csv_text

@pytest.mark.parametrize("clock", [
    "2026-12-31T23:59:59.999Z",  # same millisecond, including year rollover
    "2026-12-30T23:59:59.999Z",  # wall clock moves backwards
    "2027-01-02T00:00:00.000Z",  # wall clock advances normally
])
async def test_frozen_clock_metadata_tokens_are_monotonic_and_persistent(database, monkeypatch, clock):
    from datetime import datetime, timedelta
    db, output = database
    job_id = await completed_job(db, output)
    record, _ = await delivery.create_delivery(job_id, str(uuid4()))
    initial = "2026-12-31T23:59:59.999Z"
    await db.execute("UPDATE production_delivery SET created_at=?,updated_at=? WHERE id=?",
                     (initial, initial, record["id"]))
    await db.commit()
    monkeypatch.setattr(delivery, "_now", lambda: clock)
    # Freeze both clocks used by the original implementation; no sleeps.
    await db.create_function("strftime", -1, lambda *args: clock)
    previous = initial
    for index in range(3):
        updated = await delivery.update_metadata(record["id"], previous, title=f"Edit {index}")
        expected = max(clock, (datetime.fromisoformat(previous.replace("Z", "+00:00"))
                              + timedelta(milliseconds=1)).isoformat(timespec="milliseconds").replace("+00:00", "Z"))
        assert updated["updated_at"] == expected
        assert updated["created_at"] == initial
        with pytest.raises(delivery.DeliveryError) as exc:
            await delivery.update_metadata(record["id"], previous, title="Stale overwrite")
        assert (exc.value.status, exc.value.code) == (409, "STALE_UPDATE")
        assert (await delivery.get(record["id"]))["title"] == f"Edit {index}"
        previous = updated["updated_at"]
    await schema.close_db()
    persisted = await delivery.get(record["id"])
    assert persisted["updated_at"] == previous
    assert persisted["title"] == "Edit 2"


async def test_frozen_clock_competing_edits_reject_stale_writer(database, monkeypatch):
    db, output = database
    job_id = await completed_job(db, output)
    record, _ = await delivery.create_delivery(job_id, str(uuid4()))
    stamp = record["updated_at"]
    monkeypatch.setattr(delivery, "_now", lambda: stamp)
    await db.create_function("strftime", -1, lambda *args: stamp)
    results = await asyncio.gather(
        delivery.update_metadata(record["id"], stamp, title="Writer A"),
        delivery.update_metadata(record["id"], stamp, title="Writer B"),
        return_exceptions=True,
    )
    winners = [result for result in results if isinstance(result, dict)]
    conflicts = [result for result in results if isinstance(result, delivery.DeliveryError)]
    assert len(winners) == len(conflicts) == 1
    assert (conflicts[0].status, conflicts[0].code) == (409, "STALE_UPDATE")
    assert (await delivery.get(record["id"]))["title"] == winners[0]["title"]
