"""Regressions for MUSE_ACCOUNT_SELECTION_FIX on large pools (70–100 accounts):
- Selecting >50 accounts (e.g. 73..100 including newly imported accounts) succeeds in one PUT.
- set_accounts reuses the fetched gateway pool once instead of calling /admin/accounts twice.
- Preserves disabled, cooldown, WEEKLY_VIDEO_LIMIT, and running-batch lock semantics.
"""
import asyncio
import hashlib
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from agent.db import production_input, production_muse_scheduler as scheduler, schema
from agent.models.production import MuseBatchAccounts, MuseSchedulerLimits, ProductionInputBatchCreate
from tests.unit.test_production_muse import png_bytes


class _LargePoolGateway:
    def __init__(self, accounts: list[dict]):
        self._accounts = accounts
        self.calls = 0

    async def accounts(self):
        self.calls += 1
        return list(self._accounts)


@pytest.fixture
async def iso_db(tmp_path, monkeypatch):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "muse_sel_fix.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    import agent.config
    from agent.services import production_assets
    monkeypatch.setattr(agent.config, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(production_assets, "OUTPUT_DIR", tmp_path / "output")
    await schema.init_db()
    yield
    await schema.close_db()


def test_muse_batch_accounts_model_accepts_100_accounts_while_max_workers_keeps_50_cap():
    from pydantic import ValidationError

    ids = [f"acc-{i:03d}" for i in range(1, 101)]
    parsed = MuseBatchAccounts(account_ids=ids)
    assert len(parsed.account_ids) == 100
    # Existing parallel concurrency limit policy stays unchanged at 50.
    assert MuseSchedulerLimits(max_workers=50).max_workers == 50
    with pytest.raises(ValidationError):
        MuseSchedulerLimits(max_workers=51)


async def test_set_accounts_handles_90_accounts_single_gateway_fetch_and_preserves_states(iso_db):
    db = await schema.get_db()
    pid = str(uuid4())
    await db.execute("INSERT INTO project (id, name, status) VALUES (?, 'P', 'ACTIVE')", (pid,))
    await db.commit()

    batch, _ = await production_input.create(ProductionInputBatchCreate(
        name="Large Muse Pool", flowkit_project_id=pid, orientation="VERTICAL",
        material="realistic", image_prompt="P", review_mode="HYBRID",
        video_engine="MUSE", video_prompt_mode="COMMON", clip_prompts=["C1"],
    ), f"k-{uuid4()}")
    raw = png_bytes("red")
    meta = {
        "filename": "p1.png", "extension": ".png", "content_type": "image/png",
        "size_bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
        "width": 64, "height": 64, "local_verified": True,
    }
    await production_input.add_assets(batch["id"], [(raw, meta)], "REF_A")
    batch = await production_input.materialize(batch["id"], f"m-{uuid4()}")

    future_ts = int(time.time()) + 3600 * 6
    pool = []
    # 70 original healthy accounts + 15 newly imported healthy accounts = 85 usable
    for i in range(1, 86):
        pool.append({"id": f"acc-{i:03d}", "label": f"acc-{i:03d}@example.com", "enabled": True, "ok": True, "essential_ok": True})
    # 5 disabled accounts
    for i in range(86, 91):
        pool.append({"id": f"acc-{i:03d}", "label": f"disabled-{i}", "enabled": False, "ok": True, "essential_ok": True})
    # 5 weekly-video-limited accounts (enabled + ok, in 6h cooldown)
    for i in range(91, 96):
        pool.append({
            "id": f"acc-{i:03d}", "label": f"limit-{i}", "enabled": True, "ok": True, "essential_ok": True,
            "video_limit_kind": "WEEKLY_VIDEO_LIMIT", "video_limit_until": future_ts, "video_limit_reset_known": False,
        })
    # 5 login-error accounts
    for i in range(96, 101):
        pool.append({"id": f"acc-{i:03d}", "label": f"err-{i}", "enabled": True, "ok": False, "essential_ok": True})

    gw = _LargePoolGateway(pool)
    # Select all 90 enabled+ok accounts (85 healthy + 5 weekly-limit) in ONE call
    selected_ids = [a["id"] for a in pool if a["enabled"] and a["ok"]]
    assert len(selected_ids) == 90

    st = await scheduler.set_accounts(batch["id"], selected_ids, client=gw)
    assert gw.calls == 1, "set_accounts should fetch gateway pool only once (reused in state())"
    assert len(st["accounts"]) == 90
    assert [a["id"] for a in st["accounts"]] == selected_ids

    by_id = {a["id"]: a for a in st["accounts"]}
    assert sum(1 for a in st["accounts"] if a["usable"]) == 85
    for i in range(91, 96):
        view = by_id[f"acc-{i:03d}"]
        assert view["usable"] is False
        assert view["block_code"] == "WEEKLY_VIDEO_LIMIT"
        assert view["cooldown_until"] is not None

    # Also verify explicit cooldown in production_muse_account_state is preserved across set_accounts
    cool_until = (datetime.now(timezone.utc) + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    await db.execute(
        "UPDATE production_muse_account_state SET cooldown_until=?, cooldown_reason='Busy' WHERE account_id='acc-001'",
        (cool_until,),
    )
    await db.commit()
    st2 = await scheduler.set_accounts(batch["id"], selected_ids, client=gw)
    acc1 = next(a for a in st2["accounts"] if a["id"] == "acc-001")
    assert acc1["usable"] is False and acc1["block_code"] == "COOLDOWN"

    # Clear temporary cooldown on acc-001 so all 85 healthy accounts are usable
    await db.execute("UPDATE production_muse_account_state SET cooldown_until=NULL, cooldown_reason=NULL WHERE account_id='acc-001'")
    await db.commit()

    # Verify real scheduler concurrency (_slots, tick free_slots with open_batch, and full 85-account pool rotation):
    # - max_workers=None/0 (default): capped at DEFAULT_MAX_WORKERS (50) concurrent tasks per batch
    # - max_workers=12: 12 concurrent tasks
    # - max_workers=50: 50 concurrent tasks
    # - open_batch (PENDING+SUBMITTED) is always subtracted from the cap
    # - all 85 usable accounts remain eligible for rotation (never truncated to first 50)
    assert scheduler.DEFAULT_MAX_WORKERS == 50
    st_fresh = await scheduler.state(batch["id"], client=gw)
    usable_85 = [a for a in st_fresh["accounts"] if a["usable"]]
    assert len(usable_85) == 85
    assert scheduler._slots({"max_workers": None}, st_fresh["accounts"]) == 50
    assert scheduler._slots({"max_workers": 0}, st_fresh["accounts"]) == 50
    assert scheduler._slots({"max_workers": 12}, st_fresh["accounts"]) == 12
    assert scheduler._slots({"max_workers": 50}, st_fresh["accounts"]) == 50

    waiting_90 = [(f"job-{i}", f"clip-{i}") for i in range(90)]
    accounts_85_free = [dict(a, occupied=False) for a in st_fresh["accounts"]]
    for mw, open_batch, expected in (
        (None, 0, 50),
        (None, 20, 30),
        (None, 50, 0),
        (None, 60, 0),
        (12, 0, 12),
        (12, 5, 7),
        (50, 0, 50),
        (50, 15, 35),
    ):
        cap = scheduler._worker_cap({"max_workers": mw})
        free_slots = max(0, min(cap - open_batch, sum(a["usable"] and not a["occupied"] for a in accounts_85_free)))
        chosen = scheduler.rules.choose(waiting_90, accounts_85_free, free_slots)
        assert len(chosen) == expected, f"mw={mw} open={open_batch} expected={expected} got={len(chosen)}"

    # Full pool rotation: when first 50 accounts are occupied, accounts #51..#85 still get dispatched!
    first50_busy = [
        dict(a, occupied=(idx < 50))
        for idx, a in enumerate(accounts_85_free)
    ]
    cap = scheduler._worker_cap({"max_workers": None})
    # Suppose 20 tasks are open in this batch (others occupied elsewhere): 30 slots free,
    # and all 30 picks must come from accounts #51..#85 (proving list is NOT truncated at 50).
    free_after_busy = max(0, min(cap - 20, sum(a["usable"] and not a["occupied"] for a in first50_busy)))
    assert free_after_busy == 30
    picked_tail = scheduler.rules.choose(waiting_90, first50_busy, free_after_busy)
    assert len(picked_tail) == 30
    picked_ids = {acc_id for _, acc_id in picked_tail}
    assert all(int(acc_id.split("-")[1]) >= 51 for acc_id in picked_ids)

    # Verify scheduler.state() slots match across all 3 persisted max_workers modes
    await scheduler.set_limits(batch["id"], max_workers=12)
    assert (await scheduler.state(batch["id"], client=gw))["slots"] == 12
    await scheduler.set_limits(batch["id"], max_workers=50)
    assert (await scheduler.state(batch["id"], client=gw))["slots"] == 50
    await scheduler.set_limits(batch["id"], max_workers=0)
    assert (await scheduler.state(batch["id"], client=gw))["slots"] == 50

    # End-to-end scheduler.tick() check: 85 usable accounts, 60 clips (10 already SUBMITTED = open_batch=10)
    # -> tick() must dispatch at most 50 - 10 = 40 clips (never 50 or 85), and accounts #51..#85 participate!
    import agent.db.production_muse_pipeline as pipeline_mod
    dispatched: list[tuple[str, str]] = []

    async def fake_poll(bid, client=None):
        return []

    async def fake_generate(bid, jid, cid, aid, client=None, auto=False):
        dispatched.append((cid, aid))
        return {"ok": True}

    orig_poll, orig_gen = pipeline_mod.poll_batch, pipeline_mod.generate_clip
    pipeline_mod.poll_batch = fake_poll
    pipeline_mod.generate_clip = fake_generate
    try:
        job_id = batch["jobs"][0]["id"]
        # Seed approved image + 59 extra clips (total 60 clips), with first 10 already SUBMITTED (open_batch=10)
        img_id = str(uuid4())
        await db.execute(
            "INSERT INTO production_asset (id, job_id, kind, status, local_path, metadata) VALUES (?, ?, 'GENERATED_IMAGE', 'COMPLETED', 'x.png', '{\"local_verified\":true}')",
            (img_id, job_id),
        )
        await db.execute("UPDATE production_job SET approved_image_asset_id=?, generated_image_asset_id=? WHERE id=?", (img_id, img_id, job_id))
        for pos in range(2, 61):
            await db.execute("INSERT INTO production_clip (id, job_id, position, prompt, status) VALUES (?, ?, ?, 'P', 'PENDING')", (str(uuid4()), job_id, pos))
        clips = await (await db.execute("SELECT id FROM production_clip WHERE job_id=? ORDER BY position", (job_id,))).fetchall()
        for idx in range(10):
            cid = clips[idx][0]
            aid = f"acc-{idx + 1:03d}"
            await db.execute(
                "INSERT INTO production_muse_task (id, attempt_id, idempotency_key, job_id, clip_id, position, prompt, account_id, aspect_ratio, duration_sec, status) VALUES (?, ?, ?, ?, ?, ?, 'P', ?, '9:16', 8, 'SUBMITTED')",
                (str(uuid4()), str(uuid4()), f"open-{idx}", job_id, cid, idx + 1, aid),
            )
        await db.execute("UPDATE production_muse_batch_setting SET running=1 WHERE batch_id=?", (batch["id"],))
        await db.commit()

        res = await scheduler.tick(batch["id"], client=gw)
        assert res["skipped"] is None
        assert len(dispatched) == 40, f"Expected 50 - 10 open = 40 dispatches, got {len(dispatched)}"
        await db.execute("UPDATE production_muse_batch_setting SET running=0 WHERE batch_id=?", (batch["id"],))
        await db.commit()
    finally:
        pipeline_mod.poll_batch = orig_poll
        pipeline_mod.generate_clip = orig_gen

    # Also verify disabled account stays marked DISABLED if selected explicitly
    st3 = await scheduler.set_accounts(batch["id"], ["acc-086"], client=gw)
    assert st3["accounts"][0]["usable"] is False and st3["accounts"][0]["block_code"] == "DISABLED"
