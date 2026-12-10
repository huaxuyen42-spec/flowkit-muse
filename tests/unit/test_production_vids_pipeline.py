"""Hybrid Task 02B: one real Clip A through the Vids pipeline — attempt/asset
creation, LAB submit via the 02A adapter, poll/ingest and canonical finalization.
The LAB is a stub; MP4s are synthesized with the installed ffmpeg. No real
generation, no Flow video dispatch."""
import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest

from agent.db import schema
from agent.db.production_vids import VidsTaskError
from agent.db.production_vids_pipeline import generate_clip, poll_batch
from agent.db.production_phased_video import review
from agent.services import production_assets, vids_adapter
from tests.unit.test_production_vids import LabStub, make_mp4, png_bytes

BATCH_ID = str(uuid4())
JOB_ID = str(uuid4())
CLIP_A = str(uuid4())
CLIP_B = str(uuid4())
APPROVED = str(uuid4())
PROFILE_ID = "prof_e1f9db5a"


@pytest.fixture
async def database(tmp_path, monkeypatch):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "vids2b.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    monkeypatch.setattr(production_assets, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(vids_adapter, "OUTPUT_DIR", tmp_path / "output")
    import agent.config
    monkeypatch.setattr(agent.config, "OUTPUT_DIR", tmp_path / "output")
    await schema.init_db()
    db = await schema.get_db()
    await db.execute("INSERT INTO project (id,name) VALUES (?,?)", (JOB_ID, "Vids2B project"))
    await db.execute("""INSERT INTO production_job
        (id,name,flowkit_project_id,orientation,material,image_prompt,review_mode,video_engine,execution_target,
         boundary_state,status,current_stage,approved_image_asset_id)
        VALUES (?,?,?,?,?,?,'HYBRID','GOOGLE_VIDS','IMAGE','IMAGE_READY','DRAFT','GENERATING_IMAGE',?)""",
        (JOB_ID, "Job 01", JOB_ID, "VERTICAL", "realistic", "prompt", APPROVED))
    for clip_id, position in ((CLIP_A, 1), (CLIP_B, 2)):
        await db.execute("INSERT INTO production_clip (id,job_id,position,prompt) VALUES (?,?,?,?)",
                         (clip_id, JOB_ID, position, f"Clip {position} motion"))
    job_dir = tmp_path / "output" / "production" / JOB_ID
    (job_dir / "generated").mkdir(parents=True)
    image = job_dir / "generated" / f"{APPROVED}.png"
    image.write_bytes(png_bytes())
    await db.execute("""INSERT INTO production_asset (id,job_id,kind,status,local_path,metadata)
        VALUES (?,?, 'GENERATED_IMAGE','COMPLETED',?,?)""",
        (APPROVED, JOB_ID, str(image), json.dumps({"local_verified": True, "content_type": "image/png",
                                                   "size_bytes": image.stat().st_size})))
    await db.execute("""INSERT INTO production_input_batch
        (id,idempotency_key,request_fingerprint,name,flowkit_project_id,orientation,material,image_prompt,clip_prompts,
         kol_enabled,review_mode,video_engine,vids_profile_id,vids_model,vids_aspect_ratio,vids_duration_sec,materialized_at)
        VALUES (?,?,'fp','Lô Vids 2B',?, 'VERTICAL','realistic','image prompt',?,0,'HYBRID','GOOGLE_VIDS',?,
                'OMNI_1080P','9:16',8, strftime('%Y-%m-%dT%H:%M:%SZ','now'))""",
        (BATCH_ID, f"key-{BATCH_ID}", JOB_ID, json.dumps(["Clip A motion", "Clip B motion"]), PROFILE_ID))
    await db.execute("INSERT INTO production_input_batch_item (input_batch_id,job_id,position,original_filename) VALUES (?,?,1,'a.png')",
                     (BATCH_ID, JOB_ID))
    await db.commit()
    yield db
    await schema.close_db()


def install_lab(monkeypatch, stub):
    """Route the adapter's default LAB client factory to the scriptable stub."""
    monkeypatch.setattr(vids_adapter, "VidsLabClient", lambda *a, **k: stub)


def clip_card(payload, clip_id):
    group = payload["groups"][0]
    return group, next(c for c in group["clips"] if c["clip_id"] == clip_id)


async def test_generate_clip_a_end_to_end_becomes_ready(database, tmp_path, monkeypatch):
    """One click: attempt + CLIP asset created, LAB task submitted, poll ingests
    the MP4 into the job's media area and Tab 3 shows Clip A READY/playable."""
    video = make_mp4(tmp_path, 1080, 1920, 8)
    install_lab(monkeypatch, LabStub(statuses=("completed",), video_bytes=video))
    payload = await generate_clip(BATCH_ID, JOB_ID, CLIP_A)
    group, card = clip_card(payload, CLIP_A)
    assert card["status"] == "GENERATING" and card["vids"]["status"] == "SUBMITTED"
    assert card["vids"]["lab_task_id"]
    # The in-flight task fences the button: no second submit while unresolved.
    assert "Chờ task Google Vids" in (card["block_reason"] or "")
    # One attempt, one CLIP asset, correct owner — and nothing leaked to Flow.
    rows = await (await database.execute("SELECT stage,status,request_id,output_asset_id FROM production_attempt WHERE job_id=?", (JOB_ID,))).fetchall()
    assert len(rows) == 1 and rows[0][0] == "GENERATING_CLIPS" and rows[0][2] is None
    asset_id = rows[0][3]
    kind = await (await database.execute("SELECT kind,status FROM production_asset WHERE id=?", (asset_id,))).fetchone()
    assert kind[0] == "CLIP"
    # Poll to completion: ingest + finalize.
    payload = await poll_batch(BATCH_ID)
    group, card = clip_card(payload, CLIP_A)
    assert card["status"] == "READY" and card["selected_asset_id"] == asset_id
    assert card["versions"][0]["status"] == "READY" and card["versions"][0]["url"].startswith("/api/production/assets/")
    finalized = await (await database.execute("SELECT status,local_path,metadata FROM production_asset WHERE id=?", (asset_id,))).fetchone()
    assert finalized[0] == "COMPLETED"
    local = Path(finalized[1])
    assert local.is_file() and local.parent == Path(tmp_path / "output" / "production" / JOB_ID / "clips")
    meta = json.loads(finalized[2])
    assert meta["provider"] == "GOOGLE_VIDS" and meta["lab_task_id"] == card["vids"]["lab_task_id"]
    assert meta["local_verified"] is True and meta["download_status"] == "COMPLETED" and meta["width"] == 1080
    # The serving contract for the file endpoint is satisfied (size + video kind).
    assert meta["size_bytes"] == local.stat().st_size
    attempt_row = await (await database.execute("SELECT status,canonical_at FROM production_attempt WHERE output_asset_id=?", (asset_id,))).fetchone()
    assert attempt_row[0] == "COMPLETED" and attempt_row[1]


async def test_second_generate_is_refused_and_never_resubmits(database, tmp_path, monkeypatch):
    install_lab(monkeypatch, LabStub(statuses=("completed",), video_bytes=make_mp4(tmp_path, 1080, 1920, 8)))
    await generate_clip(BATCH_ID, JOB_ID, CLIP_A)
    stub = LabStub()
    install_lab(monkeypatch, stub)
    with pytest.raises(VidsTaskError, match="phiên bản"):
        await generate_clip(BATCH_ID, JOB_ID, CLIP_A)
    assert stub.creates == 0


async def test_unknown_outcome_never_resubmits_and_poll_keeps_state(database, tmp_path, monkeypatch):
    class OfflineAfterProfiles:
        calls = 0
        async def profiles(self):
            return [{"id": PROFILE_ID, "enabled": True}]
        async def create_task(self, **kwargs):
            OfflineAfterProfiles.calls += 1
            from agent.services.vids_client import VidsLabOffline
            raise VidsLabOffline("LAB không kết nối được.")

    install_lab(monkeypatch, OfflineAfterProfiles())
    payload = await generate_clip(BATCH_ID, JOB_ID, CLIP_A)
    group, card = clip_card(payload, CLIP_A)
    assert card["status"] == "UNKNOWN" and card["vids"]["status"] == "UNKNOWN"
    assert OfflineAfterProfiles.calls == 1
    # A second click is refused (version exists) — no second submit.
    stub = LabStub()
    install_lab(monkeypatch, stub)
    with pytest.raises(VidsTaskError):
        await generate_clip(BATCH_ID, JOB_ID, CLIP_A)
    assert stub.creates == 0
    # Polling keeps UNKNOWN and reaches nothing.
    payload = await poll_batch(BATCH_ID)
    group, card = clip_card(payload, CLIP_A)
    assert card["status"] == "UNKNOWN" and stub.creates == 0


async def test_poll_recovers_unfinalized_completed_task_after_restart(database, tmp_path, monkeypatch):
    """A crash between ingest and finalize leaves a COMPLETED vids task with a
    PENDING asset; a fresh poll_batch finalizes it (idempotent)."""
    video = make_mp4(tmp_path, 1080, 1920, 8)
    install_lab(monkeypatch, LabStub(statuses=("completed",), video_bytes=video))
    payload = await generate_clip(BATCH_ID, JOB_ID, CLIP_A)
    group, card = clip_card(payload, CLIP_A)
    # Simulate the crash: the MP4 ingest finished but the finalize never ran.
    from agent.db import production_vids
    task = await production_vids.get_by_attempt(
        (await (await database.execute("SELECT id FROM production_attempt WHERE job_id=?", (JOB_ID,))).fetchone())[0])
    # Force the vids task to look COMPLETED with the staging file present.
    from agent.services.vids_adapter import _staging_path
    staged = _staging_path("clip", task["attempt_id"], ".mp4")
    staged.write_bytes(video)
    await database.execute("UPDATE production_vids_task SET status='COMPLETED',output_path=?,sha256=?,size_bytes=?,probed_duration=8.0,probed_width=1080,probed_height=1920,lab_status='completed' WHERE id=?",
                           (str(staged), __import__("hashlib").sha256(video).hexdigest(), len(video), task["id"]))
    await database.execute("UPDATE production_asset SET status='PENDING' WHERE id=?", (card["versions"][0]["asset_id"],))
    await database.commit()
    payload = await poll_batch(BATCH_ID)
    group, card = clip_card(payload, CLIP_A)
    assert card["status"] == "READY"
    local = Path((await (await database.execute("SELECT local_path FROM production_asset WHERE id=?", (card["selected_asset_id"],))).fetchone())[0])
    assert local.is_file() and local.parent.name == "clips"
    # Idempotent: polling again neither duplicates nor fails.
    await poll_batch(BATCH_ID)
    count = (await (await database.execute("SELECT COUNT(*) FROM production_asset WHERE job_id=?", (JOB_ID,))).fetchone())[0]
    assert count == 2  # approved image + one clip asset


async def test_finalize_never_overwrites_an_existing_selection(database, tmp_path, monkeypatch):
    video = make_mp4(tmp_path, 1080, 1920, 8)
    install_lab(monkeypatch, LabStub(statuses=("completed",), video_bytes=video))
    await generate_clip(BATCH_ID, JOB_ID, CLIP_A)
    payload = await poll_batch(BATCH_ID)
    group, card = clip_card(payload, CLIP_A)
    # A valid prior selection (e.g. a legacy slot value) must win over the late result.
    keeper = str(uuid4())
    await database.execute("INSERT INTO production_asset (id,job_id,clip_id,kind,status,metadata) VALUES (?,?,?, 'CLIP','COMPLETED','{}')",
                           (keeper, JOB_ID, CLIP_A))
    await database.execute("UPDATE production_clip SET output_asset_id=? WHERE id=?", (keeper, CLIP_A))
    await database.execute("UPDATE production_asset SET status='PENDING' WHERE id=?", (card["selected_asset_id"],))
    await database.commit()
    from agent.db import production_vids
    task = await production_vids.get_by_attempt(
        (await (await database.execute("SELECT id FROM production_attempt WHERE job_id=?", (JOB_ID,))).fetchone())[0])
    from agent.services.vids_adapter import _staging_path
    staged = _staging_path("clip", task["attempt_id"], ".mp4")
    staged.write_bytes(video)
    await database.execute("UPDATE production_vids_task SET status='COMPLETED',output_path=?,sha256=?,size_bytes=?,probed_duration=8.0,probed_width=1080,probed_height=1920,lab_status='completed' WHERE id=?",
                           (str(staged), __import__("hashlib").sha256(video).hexdigest(), len(video), task["id"]))
    await database.commit()
    from agent.db.production_vids_pipeline import finalize_task
    await finalize_task(await production_vids.get_by_attempt(task["attempt_id"]))
    kept = (await (await database.execute("SELECT output_asset_id FROM production_clip WHERE id=?", (CLIP_A,))).fetchone())[0]
    assert kept == keeper


async def test_hybrid_guards_still_refuse_flow_paths_and_bad_states(database, monkeypatch):
    from agent.db.production_phased import continue_clips
    from agent.db.production_phased_video import _regeneration_state
    from agent.db.production import _get_job
    from agent.db.production_vids_pipeline import generate_clip
    # continue-clips stays fenced for HYBRID (Task 03).
    with pytest.raises(Exception, match="Google Vids"):
        await continue_clips(BATCH_ID)
    # The Flow regenerate lane refuses HYBRID clips at the regeneration gate.
    job = await _get_job(database, JOB_ID)
    clip = job["clips"][0]
    reason = await _regeneration_state(database, job, clip, [])
    assert "Google Vids" in reason
    # Missing approved image refuses the vids generate before anything is created.
    await database.execute("UPDATE production_job SET approved_image_asset_id=NULL WHERE id=?", (JOB_ID,))
    await database.commit()
    with pytest.raises(VidsTaskError, match="ảnh"):
        await generate_clip(BATCH_ID, JOB_ID, CLIP_A)
    attempts = (await (await database.execute("SELECT COUNT(*) FROM production_attempt WHERE job_id=?", (JOB_ID,))).fetchone())[0]
    assert attempts == 0  # nothing new created


async def test_review_includes_hybrid_tab3_and_phased_untouched_shape(database):
    payload = await review(BATCH_ID)
    group = payload["groups"][0]
    assert group["review_mode"] == "HYBRID" and group["final_eligible"] is False
    # Task 03B: real eligibility — no clips ready yet, so final admission refuses.
    assert group["final_state"] == "Chưa đủ clip"
    for card in group["clips"]:
        assert card["status"] == "NOT_STARTED" and card["block_reason"] is None and card["vids"] is None
        assert card["versions"] == []


async def _terminal_rows(db):
    attempt = await (await db.execute(
        "SELECT id,status,error,output_asset_id FROM production_attempt WHERE job_id=? ORDER BY attempt_number",
        (JOB_ID,))).fetchall()
    asset = await (await db.execute(
        "SELECT id,status,metadata FROM production_asset WHERE job_id=? AND kind='CLIP' ORDER BY created_at,rowid",
        (JOB_ID,))).fetchall()
    clip = await (await db.execute(
        "SELECT status,error,output_asset_id FROM production_clip WHERE id=?", (CLIP_A,))).fetchone()
    task = await (await db.execute(
        "SELECT status,error_code,error_message,lab_task_id FROM production_vids_task WHERE job_id=? "
        "ORDER BY created_at DESC,rowid DESC LIMIT 1", (JOB_ID,))).fetchone()
    return attempt, asset, clip, task


async def test_confirmed_lab_failure_closes_attempt_asset_and_clip(database, monkeypatch):
    """A terminal LAB failure must never leave attempt/asset/clip PROCESSING:
    all three close as FAILED, the LAB identity survives, and a later explicit
    regenerate (what Auto Retry uses for confirmed failures) starts attempt 2."""
    install_lab(monkeypatch, LabStub(statuses=("failed",)))
    payload = await generate_clip(BATCH_ID, JOB_ID, CLIP_A)
    group, card = clip_card(payload, CLIP_A)
    assert card["status"] == "GENERATING"
    payload = await poll_batch(BATCH_ID)
    group, card = clip_card(payload, CLIP_A)
    assert card["status"] == "FAILED" and card["vids"]["status"] == "FAILED"
    assert card["vids"]["error_code"] == "E_TEST"
    attempts, assets, clip, task = await _terminal_rows(database)
    assert [row[1] for row in attempts] == ["FAILED"] and "E_TEST" in attempts[0][2]
    assert [row[1] for row in assets] == ["FAILED"]
    meta = json.loads(assets[0][2])
    assert meta["provider"] == "GOOGLE_VIDS" and meta["terminal_state"] == "FAILED"
    assert clip[0] == "FAILED" and "E_TEST" in clip[1] and clip[2] is None
    assert task[0] == "FAILED" and task[3]  # lab_task_id preserved
    # Idempotent: a second poll cannot rewrite the closed rows.
    before = (attempts[0][2], clip[1])
    await poll_batch(BATCH_ID)
    attempts2, _, clip2, _ = await _terminal_rows(database)
    assert (attempts2[0][2], clip2[1]) == before
    # A confirmed failure is retryable: Auto Retry (same path as manual) opens attempt 2.
    from agent.db import production
    from agent.db.production_auto_retry import _submit_one
    job = await production._get_job(database, JOB_ID)
    cfg = {"batch_id": BATCH_ID, "image_enabled": 0, "video_enabled": 1, "max_attempts": 5}
    assert await _submit_one(cfg, [job]) is True
    attempts3, _, _, tasks3 = await _terminal_rows(database)
    assert len(attempts3) == 2 and attempts3[1][1] == "PROCESSING"
    assert tasks3[0] == "SUBMITTED" and tasks3[3]


async def test_rejected_submit_closes_the_clip_instead_of_leaving_it_processing(database, monkeypatch):
    """A LAB-rejected submit is a definite failure: it must close attempt,
    asset and clip immediately (no PROCESSING remnant, no LAB task id)."""
    from agent.services.vids_client import VidsLabRejected

    class RejectingLab(LabStub):
        async def create_task(self, **kwargs):
            self.creates += 1
            raise VidsLabRejected("LAB từ chối tác vụ.", 400)

    stub = RejectingLab()
    install_lab(monkeypatch, stub)
    with pytest.raises(VidsTaskError, match="từ chối"):
        await generate_clip(BATCH_ID, JOB_ID, CLIP_A)
    attempts, assets, clip, task = await _terminal_rows(database)
    assert attempts[0][1] == "FAILED" and assets[0][1] == "FAILED"
    assert clip[0] == "FAILED" and clip[2] is None
    assert task[0] == "FAILED" and task[1] == "VIDS_LAB_REJECTED" and task[3] is None
    assert stub.creates == 1


async def test_unconfirmed_result_is_terminal_but_never_auto_retried(database, monkeypatch):
    """VIDS_RESULT_UNCONFIRMED closes the rows yet stays distinct from a
    confirmed failure — and no automatic path (Auto Retry) may resubmit a
    generation whose video may already exist unclaimed."""
    class UnconfirmedLab(LabStub):
        async def task(self, lab_task_id):
            self.polls += 1
            return {"id": lab_task_id, "status": "failed",
                    "error_code": "VIDS_RESULT_UNCONFIRMED",
                    "error_message": "Không đủ bằng chứng ghép kết quả với task."}

    stub = UnconfirmedLab(statuses=("failed",))
    install_lab(monkeypatch, stub)
    await generate_clip(BATCH_ID, JOB_ID, CLIP_A)
    payload = await poll_batch(BATCH_ID)
    group, card = clip_card(payload, CLIP_A)
    assert card["status"] == "FAILED"
    assert card["vids"]["error_code"] == "VIDS_RESULT_UNCONFIRMED"
    attempts, assets, clip, task = await _terminal_rows(database)
    assert attempts[0][1] == "FAILED" and attempts[0][2].startswith("VIDS_RESULT_UNCONFIRMED")
    assert "không tự tạo lại" in attempts[0][2]
    meta = json.loads(assets[0][2])
    assert assets[0][1] == "FAILED" and meta["terminal_state"] == "UNCONFIRMED"
    assert meta["error_code"] == "VIDS_RESULT_UNCONFIRMED"
    assert clip[0] == "FAILED" and clip[2] is None  # terminal, never back to PENDING
    assert task[0] == "FAILED" and task[1] == "VIDS_RESULT_UNCONFIRMED" and task[3]
    from agent.db import production, production_vids
    from agent.db.production_auto_retry import _submit_one
    assert production_vids.result_unconfirmed(task) is True
    job = await production._get_job(database, JOB_ID)
    cfg = {"batch_id": BATCH_ID, "image_enabled": 0, "video_enabled": 1, "max_attempts": 5}
    assert await _submit_one(cfg, [job]) is False
    attempts2, _, _, _ = await _terminal_rows(database)
    assert len(attempts2) == 1 and stub.creates == 1  # nothing resubmitted


async def test_poll_closes_rows_left_stuck_by_an_earlier_terminal_task(database, monkeypatch):
    """Rows stuck PROCESSING before this fix (LAB task already terminal) are
    closed by the next poll without contacting the LAB or resubmitting."""
    stub = LabStub(statuses=("running",))
    install_lab(monkeypatch, stub)
    await generate_clip(BATCH_ID, JOB_ID, CLIP_A)
    from agent.db import production_vids
    from agent.db.production_workflow import transaction
    task = (await (await database.execute(
        "SELECT id,lab_task_id FROM production_vids_task WHERE job_id=?", (JOB_ID,))).fetchone())
    lab_task_id = task[1]
    async with transaction() as db:
        await production_vids.mark(db, task[0], "FAILED", lab_status="failed",
                                   error_code="VIDS_RESULT_UNCONFIRMED",
                                   error_message="Mất liên kết kết quả.")
    polls_before = stub.polls
    payload = await poll_batch(BATCH_ID)
    group, card = clip_card(payload, CLIP_A)
    assert card["status"] == "FAILED"
    assert stub.polls == polls_before  # terminal: the LAB was never asked again
    attempts, assets, clip, task = await _terminal_rows(database)
    assert attempts[0][1] == "FAILED" and assets[0][1] == "FAILED" and clip[0] == "FAILED"
    assert task[3] == lab_task_id and stub.creates == 1


async def test_terminal_failure_never_touches_a_canonical_completed_clip(database, tmp_path, monkeypatch):
    """A failed regeneration leaves the verified MP4 and the clip's canonical
    selection exactly as they were; only the new attempt/asset become FAILED."""
    video = make_mp4(tmp_path, 1080, 1920, 8)
    install_lab(monkeypatch, LabStub(statuses=("completed", "failed"), video_bytes=video))
    await generate_clip(BATCH_ID, JOB_ID, CLIP_A)
    payload = await poll_batch(BATCH_ID)
    group, card = clip_card(payload, CLIP_A)
    assert card["status"] == "READY"
    keeper = card["selected_asset_id"]
    await generate_clip(BATCH_ID, JOB_ID, CLIP_A)  # explicit regeneration into a new version
    payload = await poll_batch(BATCH_ID)
    group, card = clip_card(payload, CLIP_A)
    assert card["status"] == "READY" and card["selected_asset_id"] == keeper
    attempts, assets, clip, _ = await _terminal_rows(database)
    assert len(attempts) == 2 and attempts[0][1] == "COMPLETED" and attempts[1][1] == "FAILED"
    assert [row[1] for row in assets] == ["COMPLETED", "FAILED"]
    assert clip[0] == "COMPLETED" and clip[2] == keeper
    kept = (await (await database.execute("SELECT local_path,status FROM production_asset WHERE id=?", (keeper,))).fetchone())
    assert kept[1] == "COMPLETED" and Path(kept[0]).is_file()
