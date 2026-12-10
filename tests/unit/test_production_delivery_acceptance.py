"""Task 12F Production Studio Delivery — integrated controlled acceptance.

One controlled, no-generation run over docs/production-task12-spec.md §23.
Every fixture lives in a pytest temp directory: a temporary SQLite database, a
temporary output root, and locally produced fixture finals (a real tiny
ffmpeg render when ffmpeg is on PATH, deterministic synthetic bytes otherwise
— both are sanctioned by §24; no Flow call and no generation service is ever
used). No real runtime database, runtime media, Flow state, or external
service is touched: 0 images, 0 clips, 0 finals generated, and 0 deletions
outside the disposable temp roots.
"""
import asyncio
import hashlib
import json
import shutil
import subprocess
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from agent.api.production_delivery import job_router, router
from agent.db import production_cleanup as cleanup
from agent.db import schema

PROJECT_ID = "f0000000-0000-4000-8000-000000000001"


# --- controlled environment (temporary DB + temporary output root) ---------


@pytest.fixture
async def studio(tmp_path, monkeypatch):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "delivery-acceptance.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    import agent.config
    import agent.services.production_assets as production_assets
    monkeypatch.setattr(agent.config, "OUTPUT_DIR", tmp_path / "output")
    # production_assets binds OUTPUT_DIR at import time; patch both bindings so
    # fixture bytes can never land in the real runtime output root.
    monkeypatch.setattr(production_assets, "OUTPUT_DIR", tmp_path / "output")
    await schema.init_db()
    db = await schema.get_db()
    # §23.1: seed an existing Task 09-11 shape, then prove that a repeated
    # migration is a no-op and keeps every prior table and row unchanged.
    await seed_legacy_rows(db)
    legacy = await table_evidence(db)
    await schema.init_db()
    assert await table_evidence(db) == legacy
    await db.execute("INSERT OR IGNORE INTO project(id,name,status) VALUES(?,?,'ACTIVE')",
                     (PROJECT_ID, "Delivery acceptance"))
    await db.commit()
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.include_router(job_router, prefix="/api")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://test") as client:
        yield client, db, tmp_path / "output"
    await schema.close_db()


async def table_evidence(db):
    tables = [row[0] for row in await (await db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")).fetchall()]
    counts = {name: (await (await db.execute(f"SELECT count(*) FROM {name}")).fetchone())[0]
              for name in tables}
    return tables, counts


async def row_count(db, table="production_delivery"):
    return (await (await db.execute(f"SELECT count(*) FROM {table}")).fetchone())[0]


def error_code(response):
    body = response.json()
    detail = body.get("detail", body) if isinstance(body, dict) else None
    return detail.get("code") if isinstance(detail, dict) else None


async def intake(client, job_id, key=None):
    return await client.post("/api/production/deliveries",
                             headers={"Idempotency-Key": key or str(uuid4())},
                             json={"job_id": job_id})


async def inventory_evidence(db):
    """Task 11 classification evidence (owner, relative path) → decision."""
    result = {}
    snapshot = cleanup.validate_policy_snapshot({
        "policy_id": "acceptance-policy", "name": "Acceptance policy",
        "description": "Task 12F non-interference evidence",
        "enabled_candidate_classes": list(cleanup.CANDIDATE_CLASSES),
        "minimum_ages": {name: 0 for name in cleanup.CANDIDATE_CLASSES}})
    for item in await cleanup.inventory(db, snapshot):
        result[item["owner_id"], item["relative_path"]] = item["decision"]
    return result


# --- fixture finals: locally produced media evidence (no generation) -------


def render_fixture_final(path, job_id):
    """Produce one fixture final and its verified probe evidence in a temp root.

    Uses a real tiny ffmpeg render when ffmpeg is on PATH (spec §23 fixture
    media) and falls back to deterministic synthetic bytes otherwise. Either
    way the evidence is derived from the actual bytes that land on disk, so
    intake's byte re-verification (sha256 + size) binds exactly these bytes.
    """
    ffmpeg = shutil.which("ffmpeg")
    path.parent.mkdir(parents=True, exist_ok=True)
    if ffmpeg:
        try:
            subprocess.run(
                [ffmpeg, "-y", "-loglevel", "error",
                 "-f", "lavfi", "-i", "testsrc=size=320x568:rate=24:duration=0.6",
                 "-f", "lavfi", "-i", "sine=frequency=440:duration=0.6",
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                 "-movflags", "+faststart", str(path)],
                check=True, capture_output=True, timeout=120)
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-print_format", "json",
                 "-show_format", "-show_streams", str(path)],
                check=True, capture_output=True, text=True, timeout=30)
            payload = json.loads(probe.stdout)
            video = next(s for s in payload["streams"] if s["codec_type"] == "video")
            num, _, den = video["avg_frame_rate"].partition("/")
            data = path.read_bytes()
            return {"duration": float(payload["format"]["duration"]),
                    "width": int(video["width"]), "height": int(video["height"]),
                    "fps": float(num) / float(den or 1),
                    "audio_present": any(s["codec_type"] == "audio"
                                         for s in payload["streams"]),
                    "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                    "local_verified": True, "download_status": "COMPLETED",
                    "concat_mode": "copy", "sources": []}
        except (OSError, subprocess.SubprocessError, KeyError, ValueError, StopIteration):
            pass  # the deterministic synthetic fixture below keeps the run hermetic
    data = f"fixture-final-{job_id}".encode()
    path.write_bytes(data)
    return {"duration": 30.0, "width": 720, "height": 1280, "fps": 24.0,
            "audio_present": True, "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "local_verified": True, "download_status": "COMPLETED",
            "concat_mode": "copy", "sources": []}


async def completed_job(db, output, *, name="Final job", status="COMPLETED", archived=False,
                        with_final=True, verified=True, preset_id=None, preset_name=None,
                        created_at="2026-06-01T00:00:00.000Z"):
    """One locally-produced fixture job: temp-root final + verified probe metadata."""
    job_id = str(uuid4())
    await db.execute(
        "INSERT INTO production_job(id,name,flowkit_project_id,orientation,material,"
        "image_prompt,status,archived_at,preset_id,preset_name_at_creation,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (job_id, name, PROJECT_ID, "VERTICAL", "realistic", "prompt", status,
         "now" if archived else None, preset_id, preset_name, created_at))
    await db.executemany(
        "INSERT INTO production_clip(id,job_id,position,prompt) VALUES(?,?,?,?)",
        [(str(uuid4()), job_id, position, f"clip {position}") for position in (1, 2)])
    evidence = None
    if with_final:
        path = output / "production" / job_id / "final" / "final.mp4"
        evidence = render_fixture_final(path, job_id)
        if not verified:
            evidence = {**evidence, "local_verified": False}
        asset_id = str(uuid4())
        await db.execute(
            "INSERT INTO production_asset(id,job_id,kind,local_path,status,metadata) "
            "VALUES(?,?,'FINAL_VIDEO',?,?,?)",
            (asset_id, job_id, str(path), "COMPLETED", json.dumps(evidence)))
        await db.execute("UPDATE production_job SET final_video_asset_id=? WHERE id=?",
                         (asset_id, job_id))
        evidence = {**evidence, "asset_id": asset_id}
    await db.commit()
    return job_id, evidence


async def seed_legacy_rows(db):
    """A representative Task 09-11 shape the delivery migration must never disturb."""
    legacy_job, legacy_clip, legacy_asset = str(uuid4()), str(uuid4()), str(uuid4())
    await db.execute("INSERT OR IGNORE INTO project(id,name,status) VALUES(?,?,'ACTIVE')",
                     (PROJECT_ID, "Legacy project"))
    await db.execute(
        "INSERT INTO production_job(id,name,flowkit_project_id,orientation,material,"
        "image_prompt,status,created_at) VALUES(?,?,?,?,?,?,?,?)",
        (legacy_job, "Legacy job", PROJECT_ID, "VERTICAL", "realistic", "prompt",
         "COMPLETED", "2026-01-01T00:00:00.000Z"))
    await db.execute("INSERT INTO production_clip(id,job_id,position,prompt) VALUES(?,?,?,?)",
                     (legacy_clip, legacy_job, 1, "legacy clip"))
    await db.execute(
        "INSERT INTO production_asset(id,job_id,kind,local_path,status,metadata) "
        "VALUES(?,?,'FINAL_VIDEO',?,?,?)",
        (legacy_asset, legacy_job, "legacy/final.mp4", "COMPLETED",
         json.dumps({"sha256": "a" * 64})))
    await db.execute("UPDATE production_job SET final_video_asset_id=? WHERE id=?",
                     (legacy_asset, legacy_job))
    await db.execute(
        "INSERT INTO production_attempt(id,job_id,asset_id,stage,attempt_number,status) "
        "VALUES(?,?,?,?,?,?)",
        (str(uuid4()), legacy_job, legacy_asset, "FINALIZING", 1, "COMPLETED"))
    await db.execute(
        "INSERT INTO production_preset(id,name,flowkit_project_id,orientation,material,"
        "image_prompt,clip_prompts) VALUES(?,?,?,?,?,?,?)",
        (str(uuid4()), "Legacy preset", PROJECT_ID, "VERTICAL", "realistic", "prompt", '["c"]'))
    batch_id = str(uuid4())
    await db.execute(
        "INSERT INTO production_batch(id,idempotency_key,source,request_fingerprint,"
        "target,created_at) VALUES(?,?,?,?,?,?)",
        (batch_id, str(uuid4()), "SELECTED", "legacy-fingerprint", "FINAL",
         "2026-01-01T00:00:00Z"))
    await db.execute("INSERT INTO production_batch_item(batch_id,job_id,position) VALUES(?,?,?)",
                     (batch_id, legacy_job, 1))
    await db.commit()


# --- §23.1 migration & persistence -----------------------------------------


async def test_migration_is_idempotent_and_legacy_safe(studio):
    client, db, output = studio
    tables, counts = await table_evidence(db)
    assert "production_delivery" in tables and "production_delivery_receipt" in tables
    assert counts["production_job"] >= 1 and counts["production_attempt"] >= 1
    await schema.init_db()
    await schema.init_db()
    assert await table_evidence(db) == (tables, counts)


# --- §23.2 intake guards (operator-facing reason codes) --------------------


async def test_intake_rejects_ineligible_jobs_with_spec_reasons(studio):
    client, db, output = studio
    job_unverified, _ = await completed_job(db, output, name="Chưa xác minh", verified=False)
    job_failed, _ = await completed_job(db, output, name="Thất bại", status="FAILED")
    job_nofinal, _ = await completed_job(db, output, name="Chưa có final", with_final=False)
    job_archived, _ = await completed_job(db, output, name="Đã lưu trữ", archived=True)
    unknown_job = str(uuid4())
    # Job-page helper reports eligibility server-side without creating anything.
    for job_id, reason in ((job_unverified, "FINAL_UNVERIFIED"),
                           (job_failed, "NOT_COMPLETED"),
                           (job_nofinal, "NO_FINAL"),
                           (job_archived, "ARCHIVED_JOB")):
        state = (await client.get(f"/api/production/jobs/{job_id}/delivery")).json()
        assert state["eligible"] is False and state["reason"] == reason
        assert state["delivery_id"] is None and state["delivery"] is None
        rejected = await intake(client, job_id, f"ineligible-{reason}")
        assert rejected.status_code == 409 and error_code(rejected) == reason
    missing = await client.get(f"/api/production/jobs/{unknown_job}/delivery")
    assert missing.status_code == 404 and error_code(missing) == "JOB_NOT_FOUND"
    missing_intake = await intake(client, unknown_job, "ineligible-missing")
    assert missing_intake.status_code == 404 and error_code(missing_intake) == "JOB_NOT_FOUND"
    assert await row_count(db) == 0  # nothing was created by ineligible attempts


# --- §23.2-§23.10 one integrated controlled run ----------------------------


async def test_task12_integrated_delivery_acceptance(studio, tmp_path):
    client, db, output = studio

    # Fixture graph: two completed jobs with valid canonical fixture finals,
    # plus one ineligible job per spec reason and one shared batch context.
    preset = str(uuid4())
    await db.execute(
        "INSERT INTO production_preset(id,name,flowkit_project_id,orientation,material,"
        "image_prompt,clip_prompts) VALUES(?,?,?,?,?,?,?)",
        (preset, "Tin nhanh", PROJECT_ID, "VERTICAL", "realistic", "prompt", '["clip 1"]'))
    batch_id = str(uuid4())
    await db.execute(
        "INSERT INTO production_batch(id,idempotency_key,source,request_fingerprint,"
        "target,created_at) VALUES(?,?,?,?,?,?)",
        (batch_id, str(uuid4()), "SELECTED", "acceptance-fingerprint", "FINAL",
         "2026-06-01T00:00:00Z"))
    job_a, evidence_a = await completed_job(db, output, name="Bản tin sáng",
                                            preset_id=preset, preset_name="Tin nhanh",
                                            created_at="2026-06-01T00:00:00.000Z")
    job_b, _ = await completed_job(db, output, name="Hỏi đáp tuần",
                                   created_at="2026-05-01T00:00:00.000Z")
    for position, job_id in ((1, job_a), (2, job_b)):
        await db.execute("INSERT INTO production_batch_item(batch_id,job_id,position) "
                         "VALUES(?,?,?)", (batch_id, job_id, position))
    job_unverified, _ = await completed_job(db, output, name="Chưa xác minh", verified=False)
    job_failed, _ = await completed_job(db, output, name="Thất bại", status="FAILED")
    job_nofinal, _ = await completed_job(db, output, name="Chưa có final", with_final=False)
    # The race job exists before the Task 11 baseline so the later inventory
    # comparison sees identical filesystem content (only delivery rows change).
    job_race, _ = await completed_job(db, output, name="Cuộc đua")
    await db.commit()
    unknown_job = str(uuid4())
    bulk_ids = [job_a, job_b, job_unverified, job_nofinal, job_failed, unknown_job]

    # Task 11 baseline evidence before any delivery exists (§23.10).
    inventory_before = await inventory_evidence(db)

    # Operator workflow: the job page asks the server-authoritative helper first.
    state = (await client.get(f"/api/production/jobs/{job_a}/delivery")).json()
    assert state == {"job_id": job_a, "eligible": True, "reason": None,
                     "delivery_id": None, "delivery_status": None, "delivery": None}

    # §23.2 single intake → exactly one delivery bound to the verified bytes.
    created = await intake(client, job_a, "acceptance-single-a")
    assert created.status_code == 201
    record_a = created.json()
    assert record_a["job_id"] == job_a and record_a["status"] == "IN_REVIEW"
    assert record_a["title"] == "Bản tin sáng"
    assert record_a["final_sha256"] == evidence_a["sha256"]
    assert record_a["final_size_bytes"] == evidence_a["size_bytes"]
    assert record_a["final_duration"] == pytest.approx(evidence_a["duration"])
    assert record_a["final_width"] == evidence_a["width"]
    assert record_a["final_height"] == evidence_a["height"]
    assert record_a["final_fps"] == pytest.approx(evidence_a["fps"])
    assert record_a["audio_present"] == evidence_a["audio_present"]
    assert record_a["clip_count"] == 2
    assert record_a["preset_id"] == preset
    assert record_a["preset_name_at_creation"] == "Tin nhanh"
    assert record_a["job_created_at"] == "2026-06-01T00:00:00.000Z"
    assert record_a["orientation"] == "VERTICAL" and record_a["material"] == "realistic"
    assert record_a["format_hint"] == "SHORT"  # VERTICAL + ≤61s
    assert record_a["file_url"] == f"/api/production/assets/{record_a['final_asset_id']}/file"
    await asyncio.sleep(0.002)  # ms-stamped timestamps stay distinguishable

    # Repeat intake converges on the same record; receipt replay is exact;
    # the same key on a different request conflicts; the key header is mandatory.
    replay_key = await intake(client, job_a, "acceptance-single-a")
    assert replay_key.status_code == 200 and replay_key.json() == record_a
    replay_new = await intake(client, job_a, "acceptance-single-a-2")
    assert replay_new.status_code == 200 and replay_new.json()["id"] == record_a["id"]
    conflict = await intake(client, job_b, "acceptance-single-a")
    assert conflict.status_code == 409 and error_code(conflict) == "IDEMPOTENCY_CONFLICT"
    missing_key = await client.post("/api/production/deliveries", json={"job_id": job_b})
    assert missing_key.status_code == 422
    assert error_code(missing_key) == "IDEMPOTENCY_KEY_REQUIRED"

    # §23.3 one bulk call over eligible + ineligible jobs → deterministic report.
    bulk = await client.post("/api/production/deliveries/bulk",
                             headers={"Idempotency-Key": "acceptance-bulk"},
                             json={"job_ids": bulk_ids})
    assert bulk.status_code == 200
    report = bulk.json()
    assert [item["job_id"] for item in report["created"]] == [job_b]
    assert [item["job_id"] for item in report["existing"]] == [job_a]
    assert report["skipped"] == [
        {"job_id": job_unverified, "reason": "FINAL_UNVERIFIED"},
        {"job_id": job_nofinal, "reason": "NO_FINAL"},
        {"job_id": job_failed, "reason": "NOT_COMPLETED"},
        {"job_id": unknown_job, "reason": "NOT_FOUND"},
    ]
    assert await row_count(db) == 2
    record_b = report["created"][0]
    assert record_b["id"] != record_a["id"]
    url_b = f"/api/production/deliveries/{record_b['id']}"
    replay_bulk = await client.post("/api/production/deliveries/bulk",
                                    headers={"Idempotency-Key": "acceptance-bulk"},
                                    json={"job_ids": bulk_ids})
    assert replay_bulk.status_code == 200 and replay_bulk.json() == report
    again_bulk = await client.post("/api/production/deliveries/bulk",
                                   headers={"Idempotency-Key": "acceptance-bulk-2"},
                                   json={"job_ids": bulk_ids})
    assert again_bulk.json()["created"] == []
    assert [item["job_id"] for item in again_bulk.json()["existing"]] == [job_a, job_b]
    assert again_bulk.json()["skipped"] == report["skipped"]
    assert await row_count(db) == 2  # a deliberate repeat never duplicates

    # §23.3 racing single + bulk intake on one job still yields exactly one row.
    single_task = intake(client, job_race, "race-single")
    bulk_task = client.post("/api/production/deliveries/bulk",
                            headers={"Idempotency-Key": "race-bulk"},
                            json={"job_ids": [job_race]})
    single, race_bulk = await asyncio.gather(single_task, bulk_task)
    assert single.status_code in (200, 201) and race_bulk.status_code == 200
    race_report = race_bulk.json()
    assert len(race_report["created"]) + len(race_report["existing"]) == 1
    assert await row_count(db) == 3
    race_state = (await client.get(f"/api/production/jobs/{job_race}/delivery")).json()
    assert race_state["delivery_id"] == single.json()["id"]

    # §23.5 identity/provenance snapshots never follow later source edits.
    detail_url = f"/api/production/deliveries/{record_a['id']}"
    before_detail = (await client.get(detail_url)).json()
    await db.execute("UPDATE production_job SET name=?, preset_name_at_creation=? WHERE id=?",
                     ("Bản tin sáng (đổi tên)", "Tin nhanh v2", job_a))
    await db.commit()
    after_detail = (await client.get(detail_url)).json()
    for field in ("final_sha256", "final_size_bytes", "final_duration", "final_width",
                  "final_height", "final_fps", "audio_present", "clip_count", "preset_id",
                  "preset_name_at_creation", "title", "job_created_at", "created_at"):
        assert after_detail[field] == before_detail[field], field
    assert after_detail["suggested_title"] == "Bản tin sáng (đổi tên)"  # hint follows, snapshot does not

    # §23.4 review workflow on the bulk-created delivery.
    await asyncio.sleep(0.002)
    reject_no_note = await client.patch(url_b, json={
        "expected_updated_at": record_b["updated_at"], "status": "REJECTED"})
    assert reject_no_note.status_code == 422
    assert error_code(reject_no_note) == "REVIEW_NOTE_REQUIRED"
    rejected = await client.patch(url_b, json={
        "expected_updated_at": record_b["updated_at"], "status": "REJECTED",
        "review_note": "Âm thanh rè"})
    assert rejected.status_code == 200 and rejected.json()["status"] == "REJECTED"
    assert rejected.json()["review_note"] == "Âm thanh rè" and rejected.json()["reviewed_at"]
    back = await client.patch(url_b, json={
        "expected_updated_at": rejected.json()["updated_at"], "status": "IN_REVIEW"})
    assert back.status_code == 200 and back.json()["status"] == "IN_REVIEW"
    approved = await client.patch(url_b, json={
        "expected_updated_at": back.json()["updated_at"], "status": "APPROVED"})
    assert approved.status_code == 200 and approved.json()["status"] == "APPROVED"

    # Metadata validations fail closed on invalid or forbidden writes.
    stamp = {"expected_updated_at": approved.json()["updated_at"]}
    for body in ({**stamp, "title": "x" * 121}, {**stamp, "tags": [f"t{i}" for i in range(31)]},
                 {**stamp, "tags": ["ok", ""]}, {**stamp, "language": "x"},
                 {**stamp, "published_url": "gopher://x"}, {**stamp, "scheduled_for": "soon"},
                 {**stamp, "unknown_field": "x"}, {**stamp, "final_sha256": "a" * 64},
                 {**stamp, "job_id": str(uuid4())}, {**stamp, "review_note": "not a rejection"},
                 {**stamp, "title": ""}):
        response = await client.patch(url_b, json=body)
        assert response.status_code == 422, body
    prepared = await client.patch(url_b, json={
        "expected_updated_at": approved.json()["updated_at"],
        "title": "Hỏi đáp tuần #12", "description": "Mô tả xuất bản",
        "tags": ["hoi-dap"], "channel": "Kênh chính", "language": "vi",
        "scheduled_for": "2026-07-01T09:00:00Z", "notes": "Chuẩn bị xuất bản"})
    assert prepared.status_code == 200
    assert prepared.json()["tags"] == ["hoi-dap"] and prepared.json()["language"] == "vi"
    await asyncio.sleep(0.002)

    # §23.6 optimistic concurrency: stale stamps are rejected, newer data survives.
    stale = await client.patch(url_b, json={
        "expected_updated_at": record_b["updated_at"], "title": "Ghi đè trễ"})
    assert stale.status_code == 409 and error_code(stale) == "STALE_UPDATE"
    stale_transition = await client.patch(url_b, json={
        "expected_updated_at": record_b["updated_at"], "status": "PUBLISHED"})
    assert stale_transition.status_code == 409 and error_code(stale_transition) == "STALE_UPDATE"
    current = (await client.get(url_b)).json()
    assert current["title"] == "Hỏi đáp tuần #12"  # newer operator data preserved

    # Publish evidence is APPROVED-only, metadata-only, and terminal afterwards.
    early_publish = await client.patch(detail_url, json={
        "expected_updated_at": record_a["updated_at"], "status": "PUBLISHED"})
    assert early_publish.status_code == 409
    assert error_code(early_publish) == "DELIVERY_NOT_APPROVED"
    published = await client.post(f"{url_b}/publish", json={
        "expected_updated_at": current["updated_at"],
        "published_url": "https://youtu.be/example",
        "scheduled_for": "2026-07-01T09:00:00Z", "channel": "Kênh chính"})
    assert published.status_code == 200
    published_body = published.json()
    assert published_body["status"] == "PUBLISHED" and published_body["published_at"]
    assert published_body["published_url"] == "https://youtu.be/example"
    assert published_body["final_sha256"] == record_b["final_sha256"]  # evidence untouched
    reopen = await client.patch(url_b, json={
        "expected_updated_at": published_body["updated_at"], "status": "IN_REVIEW"})
    assert reopen.status_code == 409  # PUBLISHED is terminal for review transitions
    again = await client.post(f"{url_b}/publish",
                              json={"expected_updated_at": published_body["updated_at"]})
    assert again.status_code == 409 and error_code(again) == "INVALID_TRANSITION"

    # Archive/restore round trips restore previous_status, including PUBLISHED.
    approved_a = await client.patch(detail_url, json={
        "expected_updated_at": record_a["updated_at"], "status": "APPROVED"})
    assert approved_a.status_code == 200 and approved_a.json()["status"] == "APPROVED"
    archived_a = await client.post(f"{detail_url}/archive", json={
        "expected_updated_at": approved_a.json()["updated_at"]})
    assert archived_a.status_code == 200 and archived_a.json()["status"] == "ARCHIVED"
    assert archived_a.json()["previous_status"] == "APPROVED" and archived_a.json()["archived_at"]
    edit_archived = await client.patch(detail_url, json={
        "expected_updated_at": archived_a.json()["updated_at"], "title": "Sửa khi lưu trữ"})
    assert edit_archived.status_code == 409 and error_code(edit_archived) == "DELIVERY_ARCHIVED"
    stale_archive = await client.post(f"{detail_url}/archive", json={
        "expected_updated_at": record_a["updated_at"]})
    assert stale_archive.status_code == 409 and error_code(stale_archive) == "STALE_UPDATE"
    restored_a = await client.delete(f"{detail_url}/archive", params={
        "expected_updated_at": archived_a.json()["updated_at"]})
    assert restored_a.status_code == 200 and restored_a.json()["status"] == "APPROVED"
    assert restored_a.json()["archived_at"] is None
    assert restored_a.json()["previous_status"] is None
    archived_b = await client.post(f"{url_b}/archive", json={
        "expected_updated_at": published_body["updated_at"]})
    assert archived_b.json()["previous_status"] == "PUBLISHED"
    restored_b = await client.delete(f"{url_b}/archive", params={
        "expected_updated_at": archived_b.json()["updated_at"]})
    assert restored_b.json()["status"] == "PUBLISHED"
    assert restored_b.json()["published_at"] == published_body["published_at"]
    await asyncio.sleep(0.002)

    # §23.7 manifests: deterministic, filtered, quoting-safe, path-free.
    approved_listing = (await client.get("/api/production/deliveries",
                                         params={"status": "APPROVED"})).json()
    assert {item["id"] for item in approved_listing["items"]} == {record_a["id"]}
    json_one = await client.get("/api/production/deliveries/export",
                                params={"format": "json", "status": "APPROVED"})
    json_two = await client.get("/api/production/deliveries/export",
                                params={"format": "json", "status": "APPROVED"})
    assert json_one.status_code == 200 and json_one.text == json_two.text
    payload = json_one.json()
    assert payload["version"] == "1" and payload["count"] == 1
    assert payload["items"][0]["id"] == record_a["id"]
    csv_one = await client.get("/api/production/deliveries/export", params={"format": "csv"})
    csv_two = await client.get("/api/production/deliveries/export", params={"format": "csv"})
    assert csv_one.status_code == 200 and csv_one.text == csv_two.text
    assert csv_one.headers["content-type"].startswith("text/csv")
    assert csv_one.headers["content-disposition"] == 'attachment; filename="delivery-manifest.csv"'
    assert csv_one.text.splitlines()[0].startswith('"id","job_id","title"')
    risky = await client.patch(detail_url, json={
        "expected_updated_at": restored_a.json()["updated_at"], "channel": "=1+1@cmd"})
    assert risky.status_code == 200
    csv_final = (await client.get("/api/production/deliveries/export",
                                  params={"format": "csv"})).text
    assert '"\'=1+1@cmd"' in csv_final  # formula injection neutralized
    for text in (json_one.text, json_two.text, csv_one.text, csv_final):
        assert str(tmp_path) not in text and str(output) not in text and ":\\" not in text

    # §23.8 metadata-only delete: record + intake receipts only, bytes intact.
    final_path = output / "production" / job_a / "final" / "final.mp4"
    final_bytes = final_path.read_bytes()
    counts = {table: await row_count(db, table) for table in
              ("production_job", "production_clip", "production_asset", "production_attempt")}
    delivery_rows = await row_count(db)
    deleted = await client.delete(detail_url)
    assert deleted.status_code == 204
    assert await row_count(db) == delivery_rows - 1
    for table, count in counts.items():
        assert await row_count(db, table) == count
    assert final_path.exists() and final_path.read_bytes() == final_bytes
    assert (await client.get(detail_url)).status_code == 404
    assert (await client.delete(detail_url)).status_code == 404

    # §23.10 Task 11 classification is byte-for-byte unchanged by deliveries;
    # the canonical finals stay PROTECTED and Delivery remains a non-owner.
    inventory_after = await inventory_evidence(db)
    assert inventory_after == inventory_before
    finals = {decision for (owner, relative), decision in inventory_after.items()
              if relative and relative.endswith("final.mp4")}
    assert finals and finals <= {"PROTECTED"}

    # §23.9 restart: close and reopen the DB — everything persists exactly.
    records_before = (await client.get("/api/production/deliveries",
                                       params={"limit": 100})).json()
    summary_before = (await client.get("/api/production/deliveries/summary")).json()
    receipts_before = await row_count(db, "production_delivery_receipt")
    await schema.close_db()
    await schema.init_db()
    db = await schema.get_db()  # rebind: the restart closed the shared connection
    assert (await client.get("/api/production/deliveries",
                             params={"limit": 100})).json() == records_before
    assert (await client.get("/api/production/deliveries/summary")).json() == summary_before
    assert await row_count(db, "production_delivery_receipt") == receipts_before
    replayed = await client.post("/api/production/deliveries/bulk",
                                 headers={"Idempotency-Key": "acceptance-bulk"},
                                 json={"job_ids": bulk_ids})
    assert replayed.status_code == 200 and replayed.json() == report  # receipt truth persists
    still_existing = await intake(client, job_b, "acceptance-after-restart")
    assert still_existing.status_code == 200
    assert still_existing.json()["id"] == record_b["id"]
    assert await row_count(db) == 2  # race delivery + the surviving published record

    # Zero Flow activity: the acceptance run created no media request at all.
    assert await row_count(db, "request") == 0
