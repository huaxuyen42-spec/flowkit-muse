"""Task 12C Production Studio Delivery API tests.

Every fixture lives in a pytest temp directory with a temporary SQLite
database; no real runtime media, database, Flow state, or generation is touched.
"""
import asyncio
import csv
import hashlib
import io
import json
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from agent.api.production_delivery import job_router, router
from agent.db import production_cleanup as cleanup
from agent.db import schema

PROJECT_ID = "e0000000-0000-4000-8000-000000000001"


@pytest.fixture(params=["isolated-router", "real-application"])
async def context(tmp_path, monkeypatch, request):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "delivery-api.db")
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
    await db.execute("INSERT INTO project(id,name,status) VALUES(?,?,'ACTIVE')",
                     (PROJECT_ID, "Delivery API"))
    await db.commit()
    if request.param == "real-application":
        # ASGITransport does not enter lifespan: no workers, recovery or sockets start.
        # DB_PATH and output roots above are already confined to this disposable fixture.
        from agent.main import app
    else:
        app = FastAPI()
        app.include_router(router, prefix="/api")
        app.include_router(job_router, prefix="/api")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://test") as client:
        yield client, db, tmp_path / "output"
    await schema.close_db()


async def completed_job(db, output, *, name="Final Job", status="COMPLETED", archived=False,
                        with_final=True, verify=True, corrupt_sha=False, missing_file=False,
                        preset_id=None, preset_name=None, created_at=None):
    job_id = str(uuid4())
    await db.execute(
        "INSERT INTO production_job(id,name,flowkit_project_id,orientation,material,"
        "image_prompt,status,archived_at,preset_id,preset_name_at_creation,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (job_id, name, PROJECT_ID, "VERTICAL", "realistic", "prompt",
         status, "now" if archived else None, preset_id, preset_name,
         created_at or "2026-01-01T00:00:00.000Z"))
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
            (asset_id, job_id, str(path), "COMPLETED", json.dumps(metadata)))
        await db.execute("UPDATE production_job SET final_video_asset_id=? WHERE id=?",
                         (asset_id, job_id))
    await db.commit()
    return job_id


async def intake(client, job_id, key=None):
    return await client.post("/api/production/deliveries",
                             headers={"Idempotency-Key": key or str(uuid4())},
                             json={"job_id": job_id})


async def add_preset(db, preset_id, name="Preset A"):
    await db.execute(
        "INSERT INTO production_preset(id,name,flowkit_project_id,orientation,material,"
        "image_prompt,clip_prompts) VALUES(?,?,?,?,?,?,?)",
        (preset_id, name, PROJECT_ID, "VERTICAL", "realistic", "prompt", '["clip 1"]'))
    await db.commit()
    return preset_id


async def row_count(db, table="production_delivery"):
    return (await (await db.execute(f"SELECT count(*) FROM {table}")).fetchone())[0]


def error_code(response):
    """Repository error shape lives under FastAPI's ``detail`` envelope."""
    body = response.json()
    detail = body.get("detail", body) if isinstance(body, dict) else None
    return detail.get("code") if isinstance(detail, dict) else None


def policy_snapshot(**changes):
    value = {"policy_id": "test-policy", "name": "Test policy", "description": "fail closed",
             "enabled_candidate_classes": list(cleanup.CANDIDATE_CLASSES),
             "minimum_ages": {name: 0 for name in cleanup.CANDIDATE_CLASSES}}
    value.update(changes)
    return value


async def inventory_evidence(db):
    result = {}
    for item in await cleanup.inventory(db, cleanup.validate_policy_snapshot(policy_snapshot())):
        result[item["owner_id"], item["relative_path"]] = item["decision"]
    return result


# --- LIST / SUMMARY -------------------------------------------------------


async def test_list_and_summary_empty(context):
    client, db, output = context
    response = await client.get("/api/production/deliveries")
    assert response.status_code == 200
    listing = response.json()
    assert listing["total"] == 0 and listing["items"] == []
    assert set(listing["by_status"]) == {"IN_REVIEW", "APPROVED", "REJECTED", "PUBLISHED", "ARCHIVED"}
    summary = (await client.get("/api/production/deliveries/summary")).json()
    assert summary["total"] == 0 and summary["total_bytes"] == 0
    assert all(group["count"] == 0 and group["bytes"] == 0 for group in summary["by_status"].values())


async def test_list_filters_pagination_stable_ordering_and_totals(context):
    client, db, output = context
    preset = await add_preset(db, str(uuid4()))
    alpha = await completed_job(db, output, name="Alpha job", preset_id=preset,
                                preset_name="Preset A", created_at="2026-06-01T00:00:00.000Z")
    beta = await completed_job(db, output, name="Beta job", created_at="2026-02-01T00:00:00.000Z")
    gamma = await completed_job(db, output, name="Gamma job")
    one = (await intake(client, alpha)).json()
    two = (await intake(client, beta)).json()
    three = (await intake(client, gamma)).json()
    await client.patch(f"/api/production/deliveries/{one['id']}",
                       json={"expected_updated_at": one["updated_at"], "title": "Alpha Launch",
                             "tags": ["kinh-doanh"]})
    approved = (await client.patch(f"/api/production/deliveries/{two['id']}",
                                   json={"expected_updated_at": two["updated_at"],
                                         "status": "APPROVED"})).json()
    await client.post(f"/api/production/deliveries/{two['id']}/publish",
                      json={"expected_updated_at": approved["updated_at"]})

    listing = (await client.get("/api/production/deliveries")).json()
    assert listing["total"] == 3 and len(listing["items"]) == 3
    # job_created_at DESC ordering: alpha (Jun) → beta (Feb) → gamma (default).
    assert [item["id"] for item in listing["items"]] == [one["id"], two["id"], three["id"]]
    again = (await client.get("/api/production/deliveries")).json()
    assert [item["id"] for item in again["items"]] == [item["id"] for item in listing["items"]]

    assert (await client.get("/api/production/deliveries",
                             params={"status": "PUBLISHED"})).json()["total"] == 1
    assert (await client.get("/api/production/deliveries",
                             params={"status": "REJECTED"})).json()["total"] == 0
    assert (await client.get("/api/production/deliveries",
                             params={"preset_id": preset})).json()["items"][0]["id"] == one["id"]
    assert (await client.get("/api/production/deliveries",
                             params={"material": "realistic"})).json()["total"] == 3
    assert (await client.get("/api/production/deliveries",
                             params={"material": "anime"})).json()["total"] == 0
    assert (await client.get("/api/production/deliveries",
                             params={"orientation": "VERTICAL"})).json()["total"] == 3
    assert (await client.get("/api/production/deliveries",
                             params={"search": "alpha"})).json()["items"][0]["id"] == one["id"]
    assert (await client.get("/api/production/deliveries",
                             params={"search": "kinh"})).json()["items"][0]["id"] == one["id"]
    assert (await client.get("/api/production/deliveries",
                             params={"from": "2026-05-01T00:00:00Z"})).json()["total"] == 1
    assert (await client.get("/api/production/deliveries",
                             params={"to": "2026-03-01T00:00:00Z"})).json()["total"] == 2

    page_one = (await client.get("/api/production/deliveries",
                                 params={"limit": 2, "offset": 0})).json()
    page_two = (await client.get("/api/production/deliveries",
                                 params={"limit": 2, "offset": 2})).json()
    assert page_one["total"] == 3 and len(page_one["items"]) == 2
    assert page_two["total"] == 3 and len(page_two["items"]) == 1
    assert page_one["items"][0]["id"] == one["id"]
    assert page_one["items"][1]["id"] == two["id"]
    assert page_two["items"][0]["id"] == three["id"]


async def test_list_strict_invalid_filters(context):
    client, db, output = context
    for params in ({"status": "MAYBE"}, {"orientation": "LANDSCAPE"},
                   {"material": "Bad Material"}, {"preset_id": "not-a-uuid"},
                   {"limit": 0}, {"limit": 101}, {"limit": -5}, {"offset": -1},
                   {"from": "not-a-date"}, {"to": "2026-13-45T99:00:00Z"},
                   {"search": "x" * 201}):
        response = await client.get("/api/production/deliveries", params=params)
        assert response.status_code == 422, params


async def test_summary_counts_and_bytes(context):
    client, db, output = context
    first = await completed_job(db, output, name="One")
    second = await completed_job(db, output, name="Two")
    one = (await intake(client, first)).json()
    two = (await intake(client, second)).json()
    await client.patch(f"/api/production/deliveries/{two['id']}",
                       json={"expected_updated_at": two["updated_at"], "status": "APPROVED"})
    summary = (await client.get("/api/production/deliveries/summary")).json()
    assert summary["total"] == 2
    assert summary["by_status"]["IN_REVIEW"]["count"] == 1
    assert summary["by_status"]["APPROVED"]["count"] == 1
    assert summary["total_bytes"] == one["final_size_bytes"] + two["final_size_bytes"]


# --- SINGLE INTAKE / CREATE -----------------------------------------------


async def test_create_intake_replay_and_duplicate_job(context):
    client, db, output = context
    job_id = await completed_job(db, output, name="Replay job")
    created = await intake(client, job_id, "key-one")
    assert created.status_code == 201
    record = created.json()
    assert record["job_id"] == job_id and record["status"] == "IN_REVIEW"
    assert record["title"] == "Replay job"
    assert record["file_url"].startswith("/api/production/assets/")
    assert len(record["final_sha256"]) == 64
    replay = await intake(client, job_id, "key-one")
    assert replay.status_code == 200 and replay.json()["id"] == record["id"]
    duplicate = await intake(client, job_id, "key-two")
    assert duplicate.status_code == 200 and duplicate.json()["id"] == record["id"]
    assert await row_count(db) == 1  # UNIQUE(job_id) authoritative, no duplicates


async def test_create_conflicting_idempotency_key(context):
    client, db, output = context
    first = await completed_job(db, output, name="One")
    second = await completed_job(db, output, name="Two")
    await intake(client, first, "shared-key")
    conflict = await intake(client, second, "shared-key")
    assert conflict.status_code == 409
    assert error_code(conflict) == "IDEMPOTENCY_CONFLICT"
    assert await row_count(db) == 1


async def test_create_requires_idempotency_key(context):
    client, db, output = context
    job_id = await completed_job(db, output)
    response = await client.post("/api/production/deliveries", json={"job_id": job_id})
    assert response.status_code == 422
    assert error_code(response) == "IDEMPOTENCY_KEY_REQUIRED"


async def test_create_ineligible_jobs(context):
    client, db, output = context
    draft = await completed_job(db, output, name="Draft", status="DRAFT")
    no_final = await completed_job(db, output, name="No final", with_final=False)
    unverified = await completed_job(db, output, name="Unverified", verify=False)
    corrupt = await completed_job(db, output, name="Corrupt", corrupt_sha=True)
    archived = await completed_job(db, output, name="Archived", archived=True)
    expected = [(draft, 409, "NOT_COMPLETED"), (no_final, 409, "NO_FINAL"),
                (unverified, 409, "FINAL_UNVERIFIED"), (corrupt, 409, "FINAL_UNVERIFIED"),
                (archived, 409, "ARCHIVED_JOB")]
    for job_id, status, code in expected:
        response = await intake(client, job_id)
        assert response.status_code == status, (job_id, code)
        assert error_code(response) == code
    assert (await intake(client, str(uuid4()))).status_code == 404
    assert await row_count(db) == 0


async def test_create_strict_body(context):
    client, db, output = context
    job_id = await completed_job(db, output)
    for key, body in (("k1", {}), ("k2", {"job_id": job_id, "final_sha256": "0" * 64}),
                      ("k3", {"job_id": "not-a-uuid"}),
                      ("k4", {"job_id": job_id, "title": "Injected"})):
        response = await client.post("/api/production/deliveries",
                                     headers={"Idempotency-Key": key}, json=body)
        assert response.status_code == 422, key


# --- BULK INTAKE ----------------------------------------------------------


async def test_bulk_mixed_report_replay_and_conflict(context):
    client, db, output = context
    first = await completed_job(db, output, name="One")
    second = await completed_job(db, output, name="Two")
    ineligible = await completed_job(db, output, name="Draft", status="DRAFT")
    unknown = str(uuid4())
    job_ids = [first, second, ineligible, unknown, first, second]
    created = await client.post("/api/production/deliveries/bulk",
                                headers={"Idempotency-Key": "bulk-key"},
                                json={"job_ids": job_ids})
    assert created.status_code == 200
    report = created.json()
    assert len(report["created"]) == 2 and report["existing"] == []
    skips = {(item["job_id"], item["reason"]) for item in report["skipped"]}
    assert skips == {(ineligible, "NOT_COMPLETED"), (unknown, "NOT_FOUND")}
    assert len(report["created"][0]["final_sha256"]) == 64
    assert await row_count(db) == 2  # duplicates collapsed, ineligible skipped

    replay = await client.post("/api/production/deliveries/bulk",
                               headers={"Idempotency-Key": "bulk-key"},
                               json={"job_ids": job_ids})
    assert replay.status_code == 200 and replay.json() == report
    assert await row_count(db) == 2

    conflict = await client.post("/api/production/deliveries/bulk",
                                 headers={"Idempotency-Key": "bulk-key"},
                                 json={"job_ids": [first]})
    assert conflict.status_code == 409
    assert error_code(conflict) == "IDEMPOTENCY_CONFLICT"

    missing = await client.post("/api/production/deliveries/bulk", json={"job_ids": [first]})
    assert missing.status_code == 422
    assert error_code(missing) == "IDEMPOTENCY_KEY_REQUIRED"
    assert (await client.post("/api/production/deliveries/bulk",
                              headers={"Idempotency-Key": "bulk-2"},
                              json={"job_ids": []})).status_code == 422
    assert (await client.post("/api/production/deliveries/bulk",
                              headers={"Idempotency-Key": "bulk-3"},
                              json={"job_ids": [str(uuid4()) for _ in range(51)]})).status_code == 422


async def test_single_bulk_convergence(context):
    client, db, output = context
    job_id = await completed_job(db, output, name="Converge")
    single = (await intake(client, job_id, "single-key")).json()
    bulk = await client.post("/api/production/deliveries/bulk",
                             headers={"Idempotency-Key": "bulk-key"},
                             json={"job_ids": [job_id]})
    report = bulk.json()
    assert len(report["created"]) == 0 and len(report["existing"]) == 1
    assert report["existing"][0]["id"] == single["id"]
    again = (await intake(client, job_id, "single-key-2")).json()
    assert again["id"] == single["id"]
    assert await row_count(db) == 1


# --- DETAIL ---------------------------------------------------------------


async def test_detail_payload_and_no_host_paths(context):
    client, db, output = context
    job_id = await completed_job(db, output, name="Detail job")
    record = (await intake(client, job_id)).json()
    response = await client.get(f"/api/production/deliveries/{record['id']}")
    assert response.status_code == 200
    detail = response.json()
    assert detail["job_id"] == job_id
    assert detail["final_sha256"] == record["final_sha256"]
    assert detail["final_size_bytes"] == record["final_size_bytes"]
    assert detail["file_url"] == f"/api/production/assets/{record['final_asset_id']}/file"
    assert detail["download_url"] == f"{detail['file_url']}?download=true"
    assert detail["job_url"] == f"/production/{job_id}"
    assert detail["batch_url"] is None
    assert detail["suggested_title"] == "Detail job"
    assert detail["format_hint"] == "SHORT"  # 30s + VERTICAL
    raw = json.dumps(detail)
    assert str(output) not in raw and ":\\" not in raw
    missing = await client.get(f"/api/production/deliveries/{uuid4()}")
    assert missing.status_code == 404
    assert error_code(missing) == "DELIVERY_NOT_FOUND"
    assert (await client.get("/api/production/deliveries/not-a-uuid")).status_code == 422


# --- PATCH / METADATA -----------------------------------------------------


async def test_patch_metadata_roundtrip_and_stale_write(context):
    client, db, output = context
    job_id = await completed_job(db, output, name="Patch job")
    record = (await intake(client, job_id)).json()
    patched = await client.patch(f"/api/production/deliveries/{record['id']}", json={
        "expected_updated_at": record["updated_at"],
        "title": "Phiên bản mới", "description": "Mô tả", "tags": ["kinh-doanh", "quảng cáo"],
        "channel": "Kênh chính", "language": "vi", "notes": "Ghi chú",
        "scheduled_for": "2026-07-01T09:00:00Z",
    })
    assert patched.status_code == 200
    body = patched.json()
    assert body["title"] == "Phiên bản mới" and body["tags"] == ["kinh-doanh", "quảng cáo"]
    assert body["channel"] == "Kênh chính" and body["language"] == "vi"
    assert body["updated_at"] != record["updated_at"]
    detail = (await client.get(f"/api/production/deliveries/{record['id']}")).json()
    assert detail["description"] == "Mô tả" and detail["notes"] == "Ghi chú"
    stale = await client.patch(f"/api/production/deliveries/{record['id']}", json={
        "expected_updated_at": record["updated_at"], "title": "Trễ"})
    assert stale.status_code == 409
    assert error_code(stale) == "STALE_UPDATE"
    cleared = await client.patch(f"/api/production/deliveries/{record['id']}", json={
        "expected_updated_at": body["updated_at"], "description": None, "channel": None})
    assert cleared.status_code == 200
    assert cleared.json()["description"] is None and cleared.json()["channel"] is None


async def test_patch_rejects_forbidden_and_invalid_fields(context):
    client, db, output = context
    job_id = await completed_job(db, output, name="Guard job")
    record = (await intake(client, job_id)).json()
    url = f"/api/production/deliveries/{record['id']}"
    stamp = {"expected_updated_at": record["updated_at"]}
    forbidden = [
        {**stamp, "job_id": str(uuid4())},                       # job reassignment
        {**stamp, "final_sha256": "a" * 64},                     # identity mutation
        {**stamp, "final_size_bytes": 1},                        # evidence mutation
        {**stamp, "preset_id": str(uuid4())},                    # provenance mutation
        {**stamp, "created_at": "2026-01-01T00:00:00Z"},         # timestamp mutation
        {**stamp, "review_note": "not a rejection"},             # review-note-only field
        {**stamp, "custom_field": "x"},                          # unknown extra field
        {**stamp, "title": ""},                                  # empty title
        {**stamp, "tags": ["ok", ""]},                           # empty tag
        {**stamp, "tags": [f"t{i}" for i in range(31)]},         # >30 tags
        {**stamp, "scheduled_for": "soon"},                      # non-ISO schedule
        {**stamp, "published_url": "gopher://x"},                # bad URL scheme
    ]
    for body in forbidden:
        response = await client.patch(url, json=body)
        assert response.status_code == 422, body
    missing = await client.patch(f"/api/production/deliveries/{uuid4()}",
                                 json={**stamp, "title": "X"})
    assert missing.status_code == 404
    no_stamp = await client.patch(url, json={"title": "X"})
    assert no_stamp.status_code == 422
    detail = (await client.get(url)).json()
    assert detail["title"] == "Guard job"  # nothing above mutated the record
    assert await row_count(db) == 1


async def test_patch_status_transitions(context):
    client, db, output = context
    job_id = await completed_job(db, output, name="State job")
    record = (await intake(client, job_id)).json()
    url = f"/api/production/deliveries/{record['id']}"
    approved = await client.patch(url, json={"expected_updated_at": record["updated_at"],
                                             "status": "APPROVED"})
    assert approved.status_code == 200 and approved.json()["status"] == "APPROVED"
    assert approved.json()["reviewed_at"]
    # The centralized matrix rejects APPROVED → REJECTED before note validation.
    rejected_from_approved = await client.patch(url, json={
        "expected_updated_at": approved.json()["updated_at"], "status": "REJECTED"})
    assert rejected_from_approved.status_code == 409
    assert error_code(rejected_from_approved) == "INVALID_TRANSITION"
    reopened = await client.patch(url, json={"expected_updated_at": approved.json()["updated_at"],
                                             "status": "IN_REVIEW"})
    assert reopened.status_code == 200 and reopened.json()["status"] == "IN_REVIEW"
    rejected = await client.patch(url, json={
        "expected_updated_at": reopened.json()["updated_at"], "status": "REJECTED"})
    assert rejected.status_code == 422
    assert error_code(rejected) == "REVIEW_NOTE_REQUIRED"
    rejected = await client.patch(url, json={
        "expected_updated_at": reopened.json()["updated_at"],
        "status": "REJECTED", "review_note": "Âm thanh rè"})
    assert rejected.status_code == 200 and rejected.json()["status"] == "REJECTED"
    assert rejected.json()["review_note"] == "Âm thanh rè"
    assert (await client.patch(url, json={
        "expected_updated_at": rejected.json()["updated_at"],
        "status": "APPROVED"})).status_code == 409  # REJECTED → APPROVED forbidden
    note_without_reject = await client.patch(url, json={
        "expected_updated_at": rejected.json()["updated_at"],
        "status": "IN_REVIEW", "review_note": "loose note"})
    assert note_without_reject.status_code == 422
    back = await client.patch(url, json={"expected_updated_at": rejected.json()["updated_at"],
                                         "status": "IN_REVIEW"})
    assert back.status_code == 200
    # Task12B keeps the last rejection note for history after re-open.
    assert back.json()["review_note"] == "Âm thanh rè"
    same = await client.patch(url, json={"expected_updated_at": back.json()["updated_at"],
                                         "status": "IN_REVIEW"})
    assert same.status_code == 409 and error_code(same) == "INVALID_TRANSITION"
    publish_early = await client.patch(url, json={"expected_updated_at": back.json()["updated_at"],
                                                  "status": "PUBLISHED"})
    assert publish_early.status_code == 409
    assert error_code(publish_early) == "DELIVERY_NOT_APPROVED"
    invalid = await client.patch(url, json={"expected_updated_at": back.json()["updated_at"],
                                            "status": "MAYBE"})
    assert invalid.status_code == 422


# --- PUBLISH MARKING ------------------------------------------------------


async def test_publish_marking_rules_and_terminal_state(context):
    client, db, output = context
    job_id = await completed_job(db, output, name="Publish job")
    record = (await intake(client, job_id)).json()
    url = f"/api/production/deliveries/{record['id']}"
    early = await client.post(f"{url}/publish", json={"expected_updated_at": record["updated_at"]})
    assert early.status_code == 409
    assert error_code(early) == "DELIVERY_NOT_APPROVED"
    approved = (await client.patch(url, json={"expected_updated_at": record["updated_at"],
                                              "status": "APPROVED"})).json()
    bad_url = await client.post(f"{url}/publish", json={
        "expected_updated_at": approved["updated_at"], "published_url": "gopher://x"})
    assert bad_url.status_code == 422
    no_stamp = await client.post(f"{url}/publish", json={"published_url": "https://x.example/v"})
    assert no_stamp.status_code == 422
    published = await client.post(f"{url}/publish", json={
        "expected_updated_at": approved["updated_at"],
        "published_url": "https://youtu.be/example", "scheduled_for": "2026-07-02T10:00:00Z",
        "channel": "Kênh chính"})
    assert published.status_code == 200
    body = published.json()
    assert body["status"] == "PUBLISHED" and body["published_at"]
    assert body["published_url"] == "https://youtu.be/example"
    assert body["scheduled_for"] == "2026-07-02T10:00:00Z" and body["channel"] == "Kênh chính"
    assert body["final_sha256"] == record["final_sha256"]  # identity immutable
    # PUBLISHED is terminal for review transitions; publish marking stays idempotent-strict.
    again = await client.post(f"{url}/publish", json={"expected_updated_at": body["updated_at"]})
    assert again.status_code == 409 and error_code(again) == "INVALID_TRANSITION"
    reopen = await client.patch(url, json={"expected_updated_at": body["updated_at"],
                                           "status": "IN_REVIEW"})
    assert reopen.status_code == 409
    # Metadata stays editable in non-archived states without touching evidence.
    retitled = await client.patch(url, json={"expected_updated_at": body["updated_at"],
                                             "title": "Đã xuất bản"})
    assert retitled.status_code == 200 and retitled.json()["published_at"] == body["published_at"]


# --- ARCHIVE / RESTORE ----------------------------------------------------


async def test_archive_restore_roundtrip_and_stale(context):
    client, db, output = context
    job_id = await completed_job(db, output, name="Archive job")
    record = (await intake(client, job_id)).json()
    url = f"/api/production/deliveries/{record['id']}"
    archived = await client.post(f"{url}/archive",
                                 json={"expected_updated_at": record["updated_at"]})
    assert archived.status_code == 200
    body = archived.json()
    assert body["status"] == "ARCHIVED" and body["archived_at"]
    assert body["previous_status"] == "IN_REVIEW"
    # Archived records reject metadata edits until restored.
    blocked = await client.patch(url, json={"expected_updated_at": body["updated_at"],
                                            "title": "X"})
    assert blocked.status_code == 409 and error_code(blocked) == "DELIVERY_ARCHIVED"
    stale = await client.post(f"{url}/archive",
                              json={"expected_updated_at": record["updated_at"]})
    assert stale.status_code == 409 and error_code(stale) == "STALE_UPDATE"
    restored = await client.delete(f"{url}/archive",
                                   params={"expected_updated_at": body["updated_at"]})
    assert restored.status_code == 200
    back = restored.json()
    assert back["status"] == "IN_REVIEW" and back["archived_at"] is None
    assert back["previous_status"] is None
    not_archived = await client.delete(f"{url}/archive",
                                       params={"expected_updated_at": back["updated_at"]})
    assert not_archived.status_code == 409
    assert error_code(not_archived) == "INVALID_TRANSITION"
    missing = await client.post(f"/api/production/deliveries/{uuid4()}/archive",
                                json={"expected_updated_at": "x"})
    assert missing.status_code == 404


async def test_published_archive_restore_roundtrip(context):
    client, db, output = context
    job_id = await completed_job(db, output, name="Published archive")
    record = (await intake(client, job_id)).json()
    url = f"/api/production/deliveries/{record['id']}"
    approved = (await client.patch(url, json={"expected_updated_at": record["updated_at"],
                                              "status": "APPROVED"})).json()
    published = (await client.post(f"{url}/publish",
                                   json={"expected_updated_at": approved["updated_at"]})).json()
    archived = (await client.post(f"{url}/archive",
                                  json={"expected_updated_at": published["updated_at"]})).json()
    assert archived["status"] == "ARCHIVED" and archived["previous_status"] == "PUBLISHED"
    restored = (await client.delete(f"{url}/archive", params={
        "expected_updated_at": archived["updated_at"]})).json()
    assert restored["status"] == "PUBLISHED" and restored["published_at"] == published["published_at"]
    # PUBLISHED terminal semantics survive the archive round trip.
    reopen = await client.patch(url, json={"expected_updated_at": restored["updated_at"],
                                           "status": "IN_REVIEW"})
    assert reopen.status_code == 409


# --- DELETE (metadata-only) -----------------------------------------------


async def test_delete_is_metadata_only(context):
    client, db, output = context
    job_id = await completed_job(db, output, name="Delete job")
    record = (await intake(client, job_id)).json()
    final_path = output / "production" / job_id / "final" / "final.mp4"
    before_bytes = final_path.read_bytes()
    counts = {table: await row_count(db, table) for table in
              ("production_job", "production_clip", "production_asset")}
    approved = (await client.patch(f"/api/production/deliveries/{record['id']}",
                                   json={"expected_updated_at": record["updated_at"],
                                         "status": "APPROVED"})).json()
    deleted = await client.delete(f"/api/production/deliveries/{record['id']}")
    assert deleted.status_code == 204
    assert await row_count(db) == 0
    receipts = await row_count(db, "production_delivery_receipt")
    assert receipts == 0
    assert {table: await row_count(db, table) for table in counts} == counts
    assert final_path.exists() and final_path.read_bytes() == before_bytes
    assert (await client.get(f"/api/production/deliveries/{record['id']}")).status_code == 404
    assert (await client.delete(f"/api/production/deliveries/{record['id']}")).status_code == 404
    assert approved["final_sha256"] == record["final_sha256"]  # history never mutated media


# --- MANIFEST EXPORT ------------------------------------------------------


async def test_export_json_deterministic_and_filtered(context):
    client, db, output = context
    first = await completed_job(db, output, name="One")
    second = await completed_job(db, output, name="Two")
    (await intake(client, first)).json()
    two = (await intake(client, second)).json()
    await client.patch(f"/api/production/deliveries/{two['id']}",
                       json={"expected_updated_at": two["updated_at"], "status": "APPROVED"})
    response = await client.get("/api/production/deliveries/export",
                                params={"format": "json", "status": "IN_REVIEW"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    payload = response.json()
    assert payload["version"] == "1" and payload["count"] == 1
    assert payload["items"][0]["job_id"] == first
    again = await client.get("/api/production/deliveries/export",
                             params={"format": "json", "status": "IN_REVIEW"})
    assert again.text == response.text  # deterministic output
    raw = json.dumps(payload)
    assert str(output) not in raw and ":\\" not in raw
    assert payload["items"][0]["file_url"].startswith("/api/production/assets/")
    unfiltered = (await client.get("/api/production/deliveries/export",
                                   params={"format": "json"})).json()
    assert unfiltered["count"] == 2
    assert (await client.get("/api/production/deliveries/export",
                             params={"format": "xml"})).status_code == 422


async def test_export_csv_escaping_formula_defense_and_content_type(context):
    client, db, output = context
    first = await completed_job(db, output, name="One")
    second = await completed_job(db, output, name="Two")
    one = (await intake(client, first)).json()
    await intake(client, second)
    await client.patch(f"/api/production/deliveries/{one['id']}", json={
        "expected_updated_at": one["updated_at"],
        "title": "Dòng \"x\", cần escape\ndòng mới"})
    record = (await client.get(f"/api/production/deliveries/{one['id']}")).json()
    formula = await client.patch(f"/api/production/deliveries/{one['id']}", json={
        "expected_updated_at": record["updated_at"], "channel": "=1+1@cmd"})
    assert formula.status_code == 200
    response = await client.get("/api/production/deliveries/export", params={"format": "csv"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"] == 'attachment; filename="delivery-manifest.csv"'
    rows = list(csv.DictReader(io.StringIO(response.text)))
    assert len(rows) == 2
    row = next(item for item in rows if item["id"] == one["id"])
    assert row["title"] == "Dòng \"x\", cần escape\ndòng mới"
    assert row["channel"] == "'=1+1@cmd"  # formula injection neutralized
    again = await client.get("/api/production/deliveries/export", params={"format": "csv"})
    assert again.text == response.text
    assert str(output) not in response.text
    assert all(item["file_url"].startswith("/api/production/assets/") for item in rows)


# --- JOB DELIVERY HELPER --------------------------------------------------


async def test_job_delivery_helper(context):
    client, db, output = context
    job_id = await completed_job(db, output, name="Helper job")
    draft = await completed_job(db, output, name="Draft", status="DRAFT")
    archived = await completed_job(db, output, name="Archived", archived=True)
    unverified = await completed_job(db, output, name="Unverified", verify=False)

    eligible = (await client.get(f"/api/production/jobs/{job_id}/delivery")).json()
    assert eligible["eligible"] is True and eligible["delivery"] is None
    assert eligible["reason"] is None and eligible["delivery_id"] is None

    record = (await intake(client, job_id)).json()
    existing = (await client.get(f"/api/production/jobs/{job_id}/delivery")).json()
    assert existing["eligible"] is True
    assert existing["delivery_id"] == record["id"]
    assert existing["delivery_status"] == "IN_REVIEW"
    assert existing["delivery"]["id"] == record["id"]

    assert (await client.get(f"/api/production/jobs/{draft}/delivery")).json()["reason"] == "NOT_COMPLETED"
    assert (await client.get(f"/api/production/jobs/{archived}/delivery")).json()["reason"] == "ARCHIVED_JOB"
    assert (await client.get(f"/api/production/jobs/{unverified}/delivery")).json()["reason"] == "FINAL_UNVERIFIED"
    missing = await client.get(f"/api/production/jobs/{uuid4()}/delivery")
    assert missing.status_code == 404 and error_code(missing) == "JOB_NOT_FOUND"


# --- OWNERSHIP / TASK 11 SAFETY ------------------------------------------


async def test_delivery_api_never_touches_media_or_task11_classification(context):
    client, db, output = context
    job_id = await completed_job(db, output, name="Safety job")
    final_path = output / "production" / job_id / "final" / "final.mp4"
    media_evidence = (final_path.read_bytes(), final_path.stat().st_mtime_ns)
    before_inventory = await inventory_evidence(db)
    classes_before = set(cleanup.CANDIDATE_CLASSES)

    record = (await intake(client, job_id)).json()
    url = f"/api/production/deliveries/{record['id']}"
    current = record
    for payload in ({"status": "APPROVED"}, {"status": "PUBLISHED"}):
        current = (await client.patch(url, json={
            "expected_updated_at": current["updated_at"], **payload})).json()
    await client.post(f"{url}/archive", json={"expected_updated_at": current["updated_at"]})
    archived = (await client.get(url)).json()
    current = (await client.delete(f"{url}/archive", params={
        "expected_updated_at": archived["updated_at"]})).json()
    await client.patch(url, json={"expected_updated_at": current["updated_at"],
                                  "title": "Vẫn an toàn"})
    await client.delete(url)

    after_inventory = await inventory_evidence(db)
    assert after_inventory == before_inventory
    decisions = set(after_inventory.values())
    assert "PROTECTED" in decisions and decisions <= {"PROTECTED", "CANDIDATE", "UNKNOWN"}
    assert set(cleanup.CANDIDATE_CLASSES) == classes_before
    assert final_path.exists()
    assert (final_path.read_bytes(), final_path.stat().st_mtime_ns) == media_evidence
    assert await row_count(db) == 0

def test_real_application_registers_delivery_routes_and_preserves_job_routes():
    from agent.main import app
    paths = app.openapi()["paths"]
    assert set(paths["/api/production/deliveries"]) == {"get", "post"}
    assert set(paths["/api/production/deliveries/summary"]) == {"get"}
    assert set(paths["/api/production/deliveries/export"]) == {"get"}
    assert set(paths["/api/production/jobs/{job_id}/delivery"]) == {"get"}
    assert set(paths["/api/production/jobs"]) == {"get", "post"}
    assert "get" in paths["/api/production/assets/{asset_id}/file"]


async def test_missing_and_invalid_delivery_resources_are_not_missing_routes(context):
    client, _, _ = context
    missing = await client.get(f"/api/production/deliveries/{uuid4()}")
    assert missing.status_code == 404
    assert error_code(missing) == "DELIVERY_NOT_FOUND"
    invalid = await client.get("/api/production/deliveries/not-a-uuid")
    assert invalid.status_code == 422
    assert (await client.put("/api/production/deliveries")).status_code == 405

async def test_real_app_delivery_links_keep_job_and_confined_playback_working(context):
    _, db, output = context
    from agent.main import app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        job_id = await completed_job(db, output)
        record = (await intake(client, job_id)).json()
        assert (await client.get(f"/api/production/jobs/{job_id}")).status_code == 200
        body = (output / "production" / job_id / "final" / "final.mp4").read_bytes()
        media = await client.get(record["file_url"])
        assert media.status_code == 200 and media.content == body
        assert media.headers["content-type"].startswith("video/mp4")
        partial = await client.get(record["file_url"], headers={"Range": "bytes=0-3"})
        assert partial.status_code == 206 and partial.content == body[:4]
        assert (await client.get("/api/production/assets/not-a-uuid/file")).status_code == 404
        # A path belonging to another job must stay unavailable through this asset.
        other = await completed_job(db, output)
        await db.execute("UPDATE production_asset SET local_path=? WHERE id=?",
                         (str(output / "production" / other / "final" / "final.mp4"), record["final_asset_id"]))
        await db.commit()
        assert (await client.get(record["file_url"])).status_code == 404

async def test_frozen_clock_archive_stale_conflict_and_restore(context, monkeypatch):
    from agent.db import production_delivery as delivery
    client, db, output = context
    record = (await intake(client, await completed_job(db, output))).json()
    stamp = record["updated_at"]
    monkeypatch.setattr(delivery, "_now", lambda: stamp)
    await db.create_function("strftime", -1, lambda *args: stamp)
    url = f"/api/production/deliveries/{record['id']}"
    archived = await client.post(f"{url}/archive", json={"expected_updated_at": stamp})
    assert archived.status_code == 200
    stale = await client.post(f"{url}/archive", json={"expected_updated_at": stamp})
    assert stale.status_code == 409 and error_code(stale) == "STALE_UPDATE"
    assert archived.json()["updated_at"] > stamp
    current = archived.json()["updated_at"]
    unchanged = await client.post(f"{url}/archive", json={"expected_updated_at": current})
    assert unchanged.status_code == 409 and error_code(unchanged) == "INVALID_TRANSITION"
    stale_restore = await client.delete(f"{url}/archive", params={"expected_updated_at": stamp})
    assert stale_restore.status_code == 409 and error_code(stale_restore) == "STALE_UPDATE"
    restored = await client.delete(f"{url}/archive", params={"expected_updated_at": current})
    assert restored.status_code == 200
    assert restored.json()["updated_at"] > current
    assert restored.json()["status"] == "IN_REVIEW"
    assert (await client.get(url)).json()["updated_at"] == restored.json()["updated_at"]
    stale_edit = await client.patch(url, json={"expected_updated_at": stamp, "title": "Stale"})
    assert stale_edit.status_code == 409 and error_code(stale_edit) == "STALE_UPDATE"
    assert (await client.get(url)).json()["title"] == record["title"]
