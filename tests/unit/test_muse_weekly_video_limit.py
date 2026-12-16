"""Regressions for MUSE_WEEKLY_VIDEO_LIMIT_HANDLING on FlowKit:
1. Immediate WEEKLY_VIDEO_LIMIT classification (never held in UNKNOWN due to Scheduled Task)
   and immediate same-tick handoff to another eligible account (both Auto Retry OFF and ON).
2. 6-hour cooldown probed only by a real waiting production job: extends cooldown by 6h if
   still limited, or reopens the account on genuine video completion (persisted across restart).
3. Image generation and quota refresh remain available on weekly-video-limited accounts.
4. Late-arriving duplicate video never overwrites a selected clip video or completed FINAL.
5. Non-limit uncertain errors (TIMEOUT / UNKNOWN_AFTER_SEND / non-limit scheduled replies)
   keep existing UNKNOWN anti-duplicate protection.
"""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from agent.db import production_muse, production_muse_image, production_muse_pipeline as pipeline
from agent.db import production_muse_scheduler as scheduler, production_phased_video as phased_video, schema
from agent.db.production_muse import MuseTaskError
from agent.services import muse_image, muse_scheduler as rules
from tests.unit.test_production_muse import fresh_db, make_mp4, png_bytes  # noqa: F401
from tests.unit.test_production_muse_scheduler import A, B, Gateway, TIMEOUT, lot  # noqa: F401


REAL_EN_WEEKLY = {
    "status": "failed",
    "error_code": "WEEKLY_VIDEO_LIMIT",
    "sent": True,
    "error": "账号触达视频生成限额 (WEEKLY_VIDEO_LIMIT): Muse: You’ve reached your weekly video generation limit. Upgrade now to create more videos. Upgrade",
}

REAL_VI_WEEKLY_SCHED = {
    "status": "failed",
    "error_code": "WEEKLY_VIDEO_LIMIT",
    "sent": True,
    "scheduled_task": True,
    "error": (
        "Bản này trùng đúng yêu cầu vali JOYWAY TROP 005 bạn gửi lúc 11:40 — cùng 2 ảnh và lời thoại, "
        "đang bị chặn bởi giới hạn tạo video trong 7 ngày. Mình giữ nguyên một hẹn chạy lại duy nhất, "
        "không tạo hẹn trùng: thử lại từ khoảng 16:10 hôm nay, cứ 3 giờ thử một lần."
    ),
}


def test_classify_failure_exempts_only_confirmed_video_limits():
    assert production_muse.classify_failure("WEEKLY_VIDEO_LIMIT", scheduled_task=False) == "FAILED"
    assert production_muse.classify_failure("WEEKLY_VIDEO_LIMIT", scheduled_task=True) == "FAILED"
    assert production_muse.classify_failure("LIMIT_REACHED", scheduled_task=True) == "FAILED"
    # Non-video-limit errors preserve existing UNKNOWN anti-duplicate semantics
    assert production_muse.classify_failure("TIMEOUT", scheduled_task=False) == "UNKNOWN"
    assert production_muse.classify_failure("UNKNOWN_AFTER_SEND", scheduled_task=False) == "UNKNOWN"
    assert production_muse.classify_failure("REFUSAL_POLICY", scheduled_task=False) == "FAILED"
    assert production_muse.classify_failure("REFUSAL_POLICY", scheduled_task=True) == "UNKNOWN"


async def test_weekly_limit_with_scheduled_task_immediately_hands_off_and_persists_across_restart(lot, monkeypatch):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    monkeypatch.setattr(rules, "utcnow", lambda: now)
    mp4 = make_mp4(lot["tmp"], 720, 1280, 2)
    # Account A hits Vietnamese 7-day limit WITH 3h Scheduled Task; Account B is healthy.
    gateway = Gateway(mp4, accounts=(A, B), scripts={A: [[REAL_VI_WEEKLY_SCHED]]})
    # Distant token weekly_reset ("Dec 23") proves video cooldown uses 6h, never token weekly_reset.
    gateway.quota[A] = {"found": True, "weekly_used_pct": 12, "weekly_reset": "Dec 23", "extra_left": "1B tokens left"}
    gateway.quota[B] = {"found": True, "weekly_used_pct": 20, "weekly_reset": "Dec 23"}

    batch_id = lot["batch_id"]
    job_id, (clip_a, _) = lot["jobs"][0]
    db = await schema.get_db()
    await db.execute("UPDATE production_job SET approved_image_asset_id=NULL WHERE id<>?", (job_id,))
    await db.execute("DELETE FROM production_clip WHERE id<>?", (clip_a,))
    await db.commit()

    await scheduler.set_accounts(batch_id, [A, B], client=gateway.client())
    await scheduler.refresh_quota(batch_id, client=gateway.client())
    # Enable Auto Retry with 30s interval & budget=1: weekly limit must NOT wait 30s or burn budget!
    await scheduler.set_limits(batch_id, retry_enabled=True, retry_max_attempts=1, retry_interval_seconds=30)
    await scheduler.set_running(batch_id, True)

    # Tick 1 submits clip_a to A (higher quota rank 88% vs 80%).
    r1 = await scheduler.tick(batch_id, client=gateway.client())
    assert len(r1["submitted"]) == 1 and r1["submitted"][0]["account_id"] == A

    # A fails with WEEKLY_VIDEO_LIMIT + scheduled_task=True -> Tick 2 IMMEDIATELY reassigns clip_a to B!
    gateway.finish_all()
    r2 = await scheduler.tick(batch_id, client=gateway.client())
    assert len(r2["submitted"]) == 1 and r2["submitted"][0]["account_id"] == B

    # Verify A's attempt is FAILED (never stuck in UNKNOWN) and B's attempt did not consume retry budget
    tasks = await production_muse.list_for_job(job_id)
    assert [t["status"] for t in tasks] == ["FAILED", "SUBMITTED"]
    assert tasks[0]["error_code"] == "WEEKLY_VIDEO_LIMIT"
    b_attempt = await (await db.execute(
        "SELECT auto_retry, retry_of_attempt_id FROM production_attempt WHERE id=?",
        (tasks[1]["attempt_id"],),
    )).fetchone()
    assert tuple(b_attempt) == (0, None)

    # Simulate restart (close & reopen DB): A's 6h weekly video cooldown persists
    await schema.close_db()
    st = await scheduler.state(batch_id, client=gateway.client())
    a_view = next(x for x in st["accounts"] if x["id"] == A)
    assert a_view["usable"] is False
    assert a_view["block_code"] == "WEEKLY_VIDEO_LIMIT"
    assert a_view["limit_reset_known"] is False
    assert rules.parse_time(a_view["cooldown_until"]) == now + timedelta(hours=6)

    # B finishes clip_a cleanly; A never received a second video request
    gateway.finish_all()
    await scheduler.tick(batch_id, client=gateway.client())
    assert len([p for p in gateway.posts if p["account_id"] == A]) == 1
    rev = await phased_video.review(batch_id)
    assert rev["groups"][0]["clips"][0]["status"] == "READY"


async def test_6h_cooldown_probed_only_by_real_production_job_extends_or_reopens(lot, monkeypatch):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    monkeypatch.setattr(rules, "utcnow", lambda: now)
    mp4 = make_mp4(lot["tmp"], 720, 1280, 2)
    # A hits WEEKLY_VIDEO_LIMIT twice (initial + 6h probe), then succeeds at 12h probe!
    gateway = Gateway(mp4, accounts=(A,), scripts={A: [[REAL_EN_WEEKLY], [REAL_EN_WEEKLY]]})

    batch_id = lot["batch_id"]
    await scheduler.set_accounts(batch_id, [A], client=gateway.client())
    await scheduler.set_running(batch_id, True)

    # Initial dispatch -> A hits WEEKLY_VIDEO_LIMIT -> cooldown until now + 6h
    await scheduler.tick(batch_id, client=gateway.client())
    gateway.finish_all()
    await scheduler.tick(batch_id, client=gateway.client())
    assert len(gateway.posts) == 1

    # During 6h cooldown: zero requests sent, no synthetic probe jobs created
    for hours in (1, 3, 5):
        monkeypatch.setattr(rules, "utcnow", lambda h=hours: now + timedelta(hours=h))
        res = await scheduler.tick(batch_id, client=gateway.client())
        assert res["submitted"] == []
    assert len(gateway.posts) == 1

    # At 6h + 1m: ONE real waiting production job tests A -> still limited -> extends cooldown to +12h!
    t_probe1 = now + timedelta(hours=6, minutes=1)
    monkeypatch.setattr(rules, "utcnow", lambda: t_probe1)
    probe1 = await scheduler.tick(batch_id, client=gateway.client())
    assert len(probe1["submitted"]) == 1 and probe1["submitted"][0]["account_id"] == A
    gateway.finish_all()
    r_after_fail = await scheduler.tick(batch_id, client=gateway.client())
    assert r_after_fail["submitted"] == []
    st1 = await scheduler.state(batch_id, client=gateway.client())
    assert rules.parse_time(st1["accounts"][0]["cooldown_until"]) == t_probe1 + timedelta(hours=6)

    # At 12h + 2m: ONE real waiting production job tests A -> succeeds -> account reopens!
    t_probe2 = t_probe1 + timedelta(hours=6, minutes=1)
    monkeypatch.setattr(rules, "utcnow", lambda: t_probe2)
    probe2 = await scheduler.tick(batch_id, client=gateway.client())
    assert len(probe2["submitted"]) == 1 and probe2["submitted"][0]["account_id"] == A
    gateway.finish_all()
    await scheduler.tick(batch_id, client=gateway.client())

    db = await schema.get_db()
    assert await production_muse.video_limit_active(db, A) is None
    st2 = await scheduler.state(batch_id, client=gateway.client())
    assert st2["accounts"][0]["usable"] is True


async def test_weekly_video_limit_keeps_image_generation_and_quota_refresh_unlocked(lot, monkeypatch):
    mp4 = make_mp4(lot["tmp"], 720, 1280, 2)
    gateway = Gateway(mp4, accounts=(A,), scripts={A: [[REAL_EN_WEEKLY]]})
    gateway.quota[A] = {"found": True, "weekly_used_pct": 35, "weekly_reset": "Dec 23"}
    batch_id = lot["batch_id"]
    job0, (clip0, _) = lot["jobs"][0]

    await scheduler.set_accounts(batch_id, [A], client=gateway.client())
    await pipeline.generate_clip(batch_id, job0, clip0, A, client=gateway.client())
    gateway.finish_all()
    await pipeline.poll_batch(batch_id, client=gateway.client())

    db = await schema.get_db()
    assert await production_muse.video_limit_active(db, A) == "WEEKLY_VIDEO_LIMIT"
    with pytest.raises(MuseTaskError, match="video tuần"):
        await pipeline.generate_clip(batch_id, job0, clip0, A, client=gateway.client())

    # 1) Quota reading remains available on A
    q_res = await scheduler.refresh_quota(batch_id, client=gateway.client())
    assert q_res[A] == "ok"

    # 2) Muse image generation remains available on A
    monkeypatch.setattr(muse_image, "enabled", lambda: True)
    img_job, ref_id = str(uuid4()), str(uuid4())
    ref_dir = lot["tmp"] / "output" / "production" / img_job / "references"
    ref_dir.mkdir(parents=True)
    raw = png_bytes()
    ref_file = ref_dir / f"{ref_id}.png"
    ref_file.write_bytes(raw)
    await db.execute("UPDATE production_input_batch SET image_engine='MUSE' WHERE id=?", (batch_id,))
    proj_id = (await (await db.execute("SELECT flowkit_project_id FROM production_job WHERE id=?", (job0,))).fetchone())[0]
    await db.execute(
        """INSERT INTO production_job
        (id,name,flowkit_project_id,orientation,material,image_prompt,review_mode,video_engine,
         execution_target,status,current_stage)
        VALUES (?,?,?,'VERTICAL','realistic','create product photo','HYBRID','MUSE',
                'IMAGE','GENERATING_IMAGE','GENERATING_IMAGE')""",
        (img_job, "Img SP", proj_id),
    )
    await db.execute(
        """INSERT INTO production_asset (id,job_id,kind,reference_role,position,status,local_path,metadata)
        VALUES (?,?,'REFERENCE','REF_A',1,'COMPLETED',?,?)""",
        (ref_id, img_job, str(ref_file), json.dumps({
            "local_verified": True,
            "content_type": "image/png",
            "size_bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
        })),
    )
    await db.execute(
        "INSERT INTO production_input_batch_item (input_batch_id,job_id,position,original_filename) VALUES (?,?,99,'ref.png')",
        (batch_id, img_job),
    )
    await db.commit()

    reserved = await production_muse_image.reserve(batch_id, img_job, {A})
    assert reserved is not None and reserved[0]["account_id"] == A


async def test_late_duplicate_video_never_overwrites_selected_clip_or_completed_final_and_non_limit_stays_unknown(lot):
    mp4_chosen = make_mp4(lot["tmp"], 720, 1280, 2)
    mp4_late = make_mp4(lot["tmp"], 720, 1280, 3)
    gateway = Gateway(mp4_chosen, accounts=(A, B), scripts={A: [[REAL_VI_WEEKLY_SCHED], TIMEOUT]})
    batch_id = lot["batch_id"]
    job0, (clip0, clip1) = lot["jobs"][0]

    # 1) Clip0 fails on A (WEEKLY_VIDEO_LIMIT + Scheduled Task), then succeeds on B and gets selected
    await pipeline.generate_clip(batch_id, job0, clip0, A, client=gateway.client())
    gateway.finish_all()
    await pipeline.poll_batch(batch_id, client=gateway.client())
    await pipeline.generate_clip(batch_id, job0, clip0, B, client=gateway.client())
    gateway.finish_all()
    await pipeline.poll_batch(batch_id, client=gateway.client())

    db = await schema.get_db()
    chosen_clip = await (await db.execute(
        "SELECT output_asset_id, status FROM production_clip WHERE id=?", (clip0,)
    )).fetchone()
    chosen_asset_id = chosen_clip[0]
    assert chosen_asset_id and chosen_clip[1] == "COMPLETED"

    # Simulate a late duplicate MP4 arriving for A's earlier attempt:
    # must NEVER overwrite chosen_asset_id or set canonical_at on A's attempt!
    tasks_clip0 = [t for t in await production_muse.list_for_job(job0) if t["clip_id"] == clip0]
    late_task = tasks_clip0[0]
    late_staged = lot["tmp"] / "late_dup.mp4"
    late_staged.write_bytes(mp4_late)
    await production_muse.save_result(
        db, late_task["id"], output_path=str(late_staged),
        sha256=hashlib.sha256(mp4_late).hexdigest(), size_bytes=len(mp4_late),
        probed_duration=3.0, probed_width=720, probed_height=1280,
    )
    await db.commit()
    await pipeline.finalize_task(await production_muse.get_by_attempt(late_task["attempt_id"]))

    after_late_clip = await (await db.execute(
        "SELECT output_asset_id, status FROM production_clip WHERE id=?", (clip0,)
    )).fetchone()
    assert after_late_clip[0] == chosen_asset_id
    late_att = await (await db.execute(
        "SELECT status, canonical_at FROM production_attempt WHERE id=?", (late_task["attempt_id"],)
    )).fetchone()
    assert late_att[0] == "COMPLETED" and late_att[1] is None

    # Lock job0 as FINAL and re-run finalize_task on late attempt: FINAL stays untouched
    fake_final_id = str(uuid4())
    await db.execute(
        "INSERT INTO production_asset (id,job_id,kind,status) VALUES (?,?,'FINAL_VIDEO','COMPLETED')",
        (fake_final_id, job0),
    )
    await db.execute(
        "UPDATE production_job SET execution_target='FINAL', status='COMPLETED', final_video_asset_id=? WHERE id=?",
        (fake_final_id, job0),
    )
    await db.commit()
    await pipeline.finalize_task(await production_muse.get_by_attempt(late_task["attempt_id"]))
    job_after = await (await db.execute(
        "SELECT execution_target, final_video_asset_id FROM production_job WHERE id=?", (job0,)
    )).fetchone()
    assert tuple(job_after) == ("FINAL", fake_final_id)

    # 2) Non-limit TIMEOUT on clip1 (after clearing A's limit) still stays UNKNOWN and blocks duplicate send
    job1, (job1_clip0, _) = lot["jobs"][1]
    await production_muse.clear_video_limits(db, A)
    await db.commit()
    await pipeline.generate_clip(batch_id, job1, job1_clip0, A, client=gateway.client())
    gateway.finish_all()
    await pipeline.poll_batch(batch_id, client=gateway.client())
    t_timeout = (await production_muse.list_for_job(job1))[0]
    assert t_timeout["status"] == "UNKNOWN"
    with pytest.raises(MuseTaskError, match="Chờ task Muse"):
        await pipeline.generate_clip(batch_id, job1, job1_clip0, B, client=gateway.client())
