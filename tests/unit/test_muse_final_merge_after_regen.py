"""Regressions for MUSE_FINAL_MERGE_AFTER_REGEN:
After N-1/N products in a Flow x Muse batch already merged Final, regenerating
the remaining product's missing clip must make ONLY that product eligible for
Final without affecting already-completed Finals.
"""
import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest

from agent.db import production_muse_pipeline as pipeline
from agent.db import production_muse_scheduler as scheduler
from agent.db import production_phased_final as phased_final
from agent.db import production_phased_video as phased_video
from agent.db import schema
from agent.db.production_muse import MuseTaskError
from agent.services import muse_adapter, production_assets, production_finalize
from tests.unit.test_production_muse import make_mp4, png_bytes
from tests.unit.test_production_muse_scheduler import A, B, Gateway, REFUSAL, TIMEOUT, run_until_idle


@pytest.fixture
async def muse_lot(tmp_path, monkeypatch):
    """3-product x 2-clip Flow x Muse JSON batch where products 1-2 will finish first."""
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "muse_final_regen.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    monkeypatch.setattr(production_assets, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(muse_adapter, "OUTPUT_DIR", tmp_path / "output")
    import agent.config
    monkeypatch.setattr(agent.config, "OUTPUT_DIR", tmp_path / "output")
    await schema.init_db()
    db = await schema.get_db()
    batch_id, project_id = str(uuid4()), str(uuid4())
    await db.execute("INSERT INTO project (id,name) VALUES (?,?)", (project_id, "Muse Final Regen"))
    await db.execute(
        """INSERT INTO production_input_batch
        (id,idempotency_key,request_fingerprint,name,flowkit_project_id,orientation,material,
         image_prompt,clip_prompts,kol_enabled,include_ref_video,review_mode,video_engine,
         video_prompt_mode,muse_aspect_ratio,muse_duration_sec,materialized_at)
        VALUES (?,?,'fp','Batch 3SP',?,'VERTICAL','realistic','img','[]',0,0,'HYBRID','MUSE',
                'JSON','9:16',8,strftime('%Y-%m-%dT%H:%M:%SZ','now'))""",
        (batch_id, f"key-{batch_id}", project_id),
    )
    jobs = []
    for pos in (1, 2, 3):
        job_id, img_id = str(uuid4()), str(uuid4())
        await db.execute(
            """INSERT INTO production_job
            (id,name,flowkit_project_id,orientation,material,image_prompt,review_mode,video_engine,
             video_prompt_mode,execution_target,boundary_state,status,current_stage)
            VALUES (?,?,?,?,?,?,'HYBRID','MUSE','JSON','IMAGE','IMAGE_READY','DRAFT',
                    'GENERATING_IMAGE')""",
            (job_id, f"SP {pos:02d}", project_id, "VERTICAL", "realistic", "img"),
        )
        gen_dir = tmp_path / "output" / "production" / job_id / "generated"
        gen_dir.mkdir(parents=True)
        img = gen_dir / f"{img_id}.png"
        img.write_bytes(png_bytes())
        await db.execute(
            """INSERT INTO production_asset (id,job_id,kind,status,local_path,metadata)
            VALUES (?,?,'GENERATED_IMAGE','COMPLETED',?,?)""",
            (img_id, job_id, str(img), json.dumps({
                "local_verified": True, "content_type": "image/png", "size_bytes": img.stat().st_size,
            })),
        )
        await db.execute(
            "UPDATE production_job SET generated_image_asset_id=?, approved_image_asset_id=? WHERE id=?",
            (img_id, img_id, job_id),
        )
        clip_ids = []
        for cpos in (1, 2):
            cid = str(uuid4())
            await db.execute(
                "INSERT INTO production_clip (id,job_id,position,prompt) VALUES (?,?,?,?)",
                (cid, job_id, cpos, f"SP{pos} clip {cpos}"),
            )
            clip_ids.append(cid)
        await db.execute(
            "INSERT INTO production_input_batch_item (input_batch_id,job_id,position,original_filename) VALUES (?,?,?,?)",
            (batch_id, job_id, pos, f"sp{pos}.png"),
        )
        jobs.append((job_id, clip_ids))
    await db.commit()
    yield {"db": db, "batch_id": batch_id, "jobs": jobs, "tmp": tmp_path}
    await schema.close_db()


async def _finalize_first_two(lot, gateway):
    """Run batch where SP01 & SP02 succeed and merge Final, while SP03 clip 2 is left pending."""
    batch_id = lot["batch_id"]
    sp1, sp2, sp3 = [j for j, _ in lot["jobs"]]
    sp3_c1, sp3_c2 = lot["jobs"][2][1]
    await scheduler.set_accounts(batch_id, [A, B], client=gateway.client())
    for jid, (c1, c2) in lot["jobs"][:2]:
        await pipeline.generate_clip(batch_id, jid, c1, A, client=gateway.client())
        await pipeline.generate_clip(batch_id, jid, c2, B, client=gateway.client())
        gateway.finish_all()
        await pipeline.poll_batch(batch_id, client=gateway.client())
    await pipeline.generate_clip(batch_id, sp3, sp3_c1, A, client=gateway.client())
    gateway.finish_all()
    await pipeline.poll_batch(batch_id, client=gateway.client())

    started = await phased_final.start(batch_id)
    assert sorted(started["started_job_ids"]) == sorted([sp1, sp2])
    for jid in (sp1, sp2):
        await production_finalize.finalize_job(jid, None)
    return sp1, sp2, sp3, sp3_c1, sp3_c2


async def test_regen_missing_clip_after_partial_final_enables_only_missing_product(muse_lot):
    mp4 = make_mp4(muse_lot["tmp"], 720, 1280, 2)
    gateway = Gateway(mp4, accounts=(A, B))
    sp1, sp2, sp3, _c1, sp3_c2 = await _finalize_first_two(muse_lot, gateway)
    batch_id = muse_lot["batch_id"]

    # Fail SP03 clip 2 first, then succeed on manual regenerate.
    gateway.scripts.setdefault(A, []).append(REFUSAL)
    await pipeline.generate_clip(batch_id, sp3, sp3_c2, A, client=gateway.client())
    gateway.finish_all()
    await pipeline.poll_batch(batch_id, client=gateway.client())
    rev_before = await phased_video.review(batch_id)
    assert rev_before["eligible_count"] == 0

    # Manual regenerate of SP03 clip 2 succeeds -> ONLY SP03 becomes eligible!
    await scheduler.regenerate_clip(batch_id, sp3, sp3_c2, prompt="fixed prompt", client=gateway.client())
    gateway.finish_all()
    await pipeline.poll_batch(batch_id, client=gateway.client())

    rev_after = await phased_video.review(batch_id)
    assert rev_after["eligible_count"] == 1
    by_job = {g["job_id"]: g for g in rev_after["groups"]}
    assert by_job[sp1]["final_eligible"] is False and by_job[sp1]["final_state"] == "Đã hoàn thành"
    assert by_job[sp2]["final_eligible"] is False and by_job[sp2]["final_state"] == "Đã hoàn thành"
    assert by_job[sp3]["final_eligible"] is True and by_job[sp3]["final_state"] == "Sẵn sàng ghép"

    # Finalize starts ONLY SP03; SP01 & SP02 Finals remain untouched.
    sp1_fin_before = (await (await muse_lot["db"].execute(
        "SELECT final_video_asset_id FROM production_job WHERE id=?", (sp1,))).fetchone())[0]
    started = await phased_final.start(batch_id)
    assert started["started_job_ids"] == [sp3]
    assert started["retried_job_ids"] == []
    await production_finalize.finalize_job(sp3, None)
    sp1_fin_after, sp1_st = await (await muse_lot["db"].execute(
        "SELECT final_video_asset_id, status FROM production_job WHERE id=?", (sp1,))).fetchone()
    sp3_st = (await (await muse_lot["db"].execute(
        "SELECT status FROM production_job WHERE id=?", (sp3,))).fetchone())[0]
    assert sp1_fin_after == sp1_fin_before and sp1_st == "COMPLETED"
    assert sp3_st == "COMPLETED"

    # Completed Final jobs refuse clip regeneration.
    with pytest.raises(MuseTaskError, match="Final"):
        await pipeline.generate_clip(batch_id, sp1, muse_lot["jobs"][0][1][0], A, client=gateway.client())


async def test_stale_earlier_unknown_never_blocks_final_when_newer_regen_is_ready(muse_lot):
    """If an older UNKNOWN attempt was left unsuperseded before a newer READY version,
    the clip must still be READY and Final-eligible; a NEWER UNKNOWN still blocks."""
    mp4 = make_mp4(muse_lot["tmp"], 720, 1280, 2)
    gateway = Gateway(mp4, accounts=(A, B))
    _sp1, _sp2, sp3, _c1, sp3_c2 = await _finalize_first_two(muse_lot, gateway)
    batch_id, db = muse_lot["batch_id"], muse_lot["db"]

    gateway.scripts.setdefault(A, []).append(TIMEOUT)
    await pipeline.generate_clip(batch_id, sp3, sp3_c2, A, client=gateway.client())
    gateway.finish_all()
    await pipeline.poll_batch(batch_id, client=gateway.client())
    att1 = (await (await db.execute(
        "SELECT id FROM production_attempt WHERE clip_id=? ORDER BY attempt_number LIMIT 1", (sp3_c2,))).fetchone())[0]
    await scheduler.reconcile_unknown(batch_id, sp3, sp3_c2)
    await scheduler.regenerate_clip(batch_id, sp3, sp3_c2, client=gateway.client())
    gateway.finish_all()
    await pipeline.poll_batch(batch_id, client=gateway.client())
    # Simulate legacy rows where older Attempt #1 stayed UNKNOWN + unsuperseded while v2 is READY.
    await db.execute("UPDATE production_muse_task SET status='UNKNOWN' WHERE attempt_id=?", (att1,))
    await db.execute("UPDATE production_attempt SET superseded_by_attempt_id=NULL WHERE id=?", (att1,))
    await db.commit()

    rev = await phased_video.review(batch_id)
    assert rev["eligible_count"] == 1
    sp3_group = next(g for g in rev["groups"] if g["job_id"] == sp3)
    assert sp3_group["final_eligible"] is True
    assert sp3_group["clips"][1]["status"] == "READY"
    assert sp3_group["clips"][1]["block_reason"] is None

    # In contrast, a NEWER unsuperseded UNKNOWN (v3 > chosen v2) MUST still block Final!
    gateway.scripts.setdefault(A, []).append(TIMEOUT)
    await pipeline.generate_clip(batch_id, sp3, sp3_c2, A, client=gateway.client())
    gateway.finish_all()
    await pipeline.poll_batch(batch_id, client=gateway.client())
    rev_blocked = await phased_video.review(batch_id)
    assert rev_blocked["eligible_count"] == 0
    sp3_blocked = next(g for g in rev_blocked["groups"] if g["job_id"] == sp3)
    assert sp3_blocked["final_eligible"] is False
    assert sp3_blocked["clips"][1]["status"] == "UNKNOWN"

    # reconcile_unknown closes ALL unsuperseded UNKNOWN tasks on that clip (both v1 and v3).
    rev_reconciled = await scheduler.reconcile_unknown(batch_id, sp3, sp3_c2)
    assert rev_reconciled["eligible_count"] == 1


async def test_stale_image_error_job_status_does_not_block_muse_final_after_clips_ready(muse_lot):
    """A HYBRID/MUSE job carrying stale FAILED/WAITING_CONNECTION from Tab 2 (with approved
    image and all verified clips READY) must still be eligible for Final, whereas an active
    GENERATING_IMAGE attempt must still block."""
    mp4 = make_mp4(muse_lot["tmp"], 720, 1280, 2)
    gateway = Gateway(mp4, accounts=(A, B))
    _sp1, _sp2, sp3, _c1, sp3_c2 = await _finalize_first_two(muse_lot, gateway)
    batch_id, db = muse_lot["batch_id"], muse_lot["db"]

    await scheduler.regenerate_clip(batch_id, sp3, sp3_c2, client=gateway.client())
    gateway.finish_all()
    await pipeline.poll_batch(batch_id, client=gateway.client())

    for stale_status in ("FAILED", "WAITING_CONNECTION"):
        await db.execute("UPDATE production_job SET status=?, error='old image error' WHERE id=?", (stale_status, sp3))
        await db.commit()
        rev = await phased_video.review(batch_id)
        assert rev["eligible_count"] == 1, f"stale {stale_status} must not block Final"

    # An active unsuperseded GENERATING_IMAGE attempt MUST still block Final.
    active_att = str(uuid4())
    await db.execute(
        """INSERT INTO production_attempt (id,job_id,stage,attempt_number,status)
        VALUES (?,?,'GENERATING_IMAGE',9,'PROCESSING')""",
        (active_att, sp3),
    )
    await db.commit()
    assert (await phased_video.review(batch_id))["eligible_count"] == 0

    await db.execute("UPDATE production_attempt SET status='COMPLETED' WHERE id=?", (active_att,))
    await db.commit()
    started = await phased_final.start(batch_id)
    assert started["started_job_ids"] == [sp3]


async def test_paused_batch_recovers_interrupted_clip_finalization_and_unlocks_final(muse_lot):
    """If a regenerated clip's Muse task reached COMPLETED right before a crash (before
    clip.output_asset_id/status was written) on a paused batch (running=0), active_batch_ids()
    and tick() recover it so Final becomes eligible."""
    mp4 = make_mp4(muse_lot["tmp"], 720, 1280, 2)
    gateway = Gateway(mp4, accounts=(A, B))
    _sp1, _sp2, sp3, _c1, sp3_c2 = await _finalize_first_two(muse_lot, gateway)
    batch_id, db = muse_lot["batch_id"], muse_lot["db"]

    await scheduler.regenerate_clip(batch_id, sp3, sp3_c2, client=gateway.client())
    gateway.finish_all()
    await pipeline.poll_batch(batch_id, client=gateway.client())

    # Simulate interrupted finalize_task after asset became COMPLETED: clip still PROCESSING with NULL output_asset_id.
    await db.execute(
        "UPDATE production_clip SET output_asset_id=NULL, status='PROCESSING' WHERE id=?",
        (sp3_c2,),
    )
    await db.execute(
        "UPDATE production_attempt SET canonical_at=NULL WHERE clip_id=?",
        (sp3_c2,),
    )
    await db.commit()
    assert (await phased_video.review(batch_id))["eligible_count"] == 0
    assert batch_id in await scheduler.active_batch_ids()

    await scheduler.tick(batch_id, client=gateway.client())
    rev = await phased_video.review(batch_id)
    assert rev["eligible_count"] == 1
    assert batch_id not in await scheduler.active_batch_ids()
