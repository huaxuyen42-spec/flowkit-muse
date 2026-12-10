"""Flow x Muse scheduler (M3): pure rules + multi-account ticks against a scripted gateway.

The gateway double enforces muse2api's real rule (one running video per
account) and records the peak concurrency per account, so the tests prove
the scheduler never hands one account two videos at once. No real gateway,
no Muse account, no generation.
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest

from agent.db import production_muse_scheduler as scheduler, schema
from agent.db.production_muse import MuseTaskError
from agent.db.production_muse_pipeline import generate_clip
from agent.services import muse_scheduler as rules
from agent.services.muse_client import MuseGatewayClient
from tests.unit.test_production_muse import fresh_db  # noqa: F401  (fixture)
from tests.unit.test_production_vids import make_mp4, png_bytes

KEY = "k" * 32
A, B, C = "acc-a", "acc-b", "acc-c"


# ------------------------------------------------------------- pure rules ---

def test_weekly_reset_parsing_picks_the_next_occurrence():
    now = datetime(2026, 11, 26, 10, tzinfo=timezone.utc)
    assert rules.next_weekly_reset("Nov 28", now) == datetime(2026, 11, 28, 23, 59, tzinfo=timezone.utc)
    assert rules.next_weekly_reset("Dec 3", now) == datetime(2026, 12, 3, 23, 59, tzinfo=timezone.utc)
    late = datetime(2026, 12, 30, tzinfo=timezone.utc)
    assert rules.next_weekly_reset("Jan 2", late) == datetime(2027, 1, 2, 23, 59, tzinfo=timezone.utc)
    assert rules.next_weekly_reset("soon", now) is None


def test_quota_rank_tiers_and_capacity(monkeypatch):
    monkeypatch.delenv(rules.ALLOW_EXTRA_TOKENS_ENV, raising=False)
    assert rules.quota_rank({"weekly_used_pct": 2, "found": True}) == (2, 98)
    # 10 points per clip (operator measurement) -> 9 whole clips from 98 points.
    assert rules.estimated_capacity({"weekly_used_pct": 2, "found": True}) == 9
    assert rules.quota_rank(None) == (1, 50)
    assert rules.estimated_capacity(None) is None
    exhausted_with_tokens = {"weekly_used_pct": 100, "extra_used_pct": 30, "extra_left": "697M tokens left"}
    # Paid tokens are opt-in, so by default this account leaves rotation.
    assert rules.quota_rank(exhausted_with_tokens) is None
    assert rules.estimated_capacity(exhausted_with_tokens) == 0
    assert rules.tokens_left({"extra_left": "1.5B tokens left"}) == 1_500_000_000
    assert rules.tokens_left({"extra_left": "?"}) is None
    assert rules.quota_rank({"weekly_used_pct": 100, "extra_used_pct": 100, "extra_left": "0 tokens left"}) is None


def test_paid_tokens_are_opt_in(monkeypatch):
    quota = {"weekly_used_pct": 100, "extra_used_pct": 30, "extra_left": "697M tokens left"}
    monkeypatch.delenv(rules.ALLOW_EXTRA_TOKENS_ENV, raising=False)
    assert rules.estimated_capacity({"weekly_used_pct": 2, "extra_used_pct": 0,
                                     "extra_left": "1B tokens left"}) == 9
    monkeypatch.setenv(rules.ALLOW_EXTRA_TOKENS_ENV, '1')
    assert rules.quota_rank(quota) == (0, 0)
    # L3: ~3M additional tokens per 8 s video.
    assert rules.estimated_capacity(quota) == 232
    assert rules.estimated_capacity({"weekly_used_pct": 2, "extra_used_pct": 0,
                                     "extra_left": "1B tokens left"}) == 9 + 333


def test_choose_fills_free_accounts_by_quota_then_least_recently_used():
    old = datetime(2026, 1, 1, tzinfo=timezone.utc)
    new = datetime(2026, 6, 1, tzinfo=timezone.utc)
    accounts = [
        dict(id="low", usable=True, occupied=False, rank=(0, 0), last_assigned=None),
        dict(id="busy", usable=True, occupied=True, rank=(2, 99), last_assigned=None),
        dict(id="recent", usable=True, occupied=False, rank=(2, 80), last_assigned=new),
        dict(id="idle", usable=True, occupied=False, rank=(2, 80), last_assigned=old),
        dict(id="blocked", usable=False, occupied=False, rank=(2, 100), last_assigned=None),
        dict(id="best", usable=True, occupied=False, rank=(2, 95), last_assigned=new),
    ]
    picks = rules.choose(["c1", "c2", "c3", "c4", "c5"], accounts, free_slots=10)
    assert picks == [("c1", "best"), ("c2", "idle"), ("c3", "recent"), ("c4", "low")]
    assert rules.choose(["c1", "c2"], accounts, free_slots=1) == [("c1", "best")]
    assert rules.choose(["c1"], accounts, free_slots=0) == []


def test_account_effects():
    now = datetime(2026, 11, 26, tzinfo=timezone.utc)
    quota = rules.account_effect("QUOTA_EXHAUSTED", now, {"weekly_reset": "Nov 28"})
    assert quota["cooldown_until"] == datetime(2026, 11, 28, 23, 59, tzinfo=timezone.utc)
    assert rules.account_effect("LIMIT_REACHED", now)["cooldown_until"] == now + timedelta(hours=24)
    for invalid_reset in ("2026-11-26T03:00:00", "2026-11-25T10:00:00Z", "tomorrow"):
        assert rules.account_effect("LIMIT_REACHED", now, video_limit_reset_at=invalid_reset)[
            "cooldown_until"] == now + timedelta(hours=24)
    assert rules.account_effect("AUTH", now)["blocked_reason"]
    assert rules.account_effect("REFUSAL_REGION", now)["blocked_reason"]
    assert rules.account_effect("SERVICE_BUSY", now)["batch_backoff"] is True
    assert rules.account_effect("NOT_SENT", now)["cooldown_until"] == now + rules.SHORT_COOLDOWN
    assert rules.account_effect("TIMEOUT", now) == {}


def _task(status, code=None):
    return {"status": status, "error_code": code}


def test_clip_waiting_rules():
    assert rules.clip_waiting([], 3) == (True, "waiting")
    assert rules.clip_waiting([_task("SUBMITTED")], 3) == (False, "open")
    assert rules.clip_waiting([_task("UNKNOWN", "TIMEOUT")], 3) == (False, "open")
    assert rules.clip_waiting([_task("FAILED", "QUOTA_EXHAUSTED")] * 5, 3) == (True, "waiting")
    assert rules.clip_waiting([_task("FAILED", "MUSE_DOWNLOAD_NOT_MP4")] * 3, 3) == (False, "exhausted")
    assert rules.clip_waiting([_task("FAILED", "QUOTA_EXHAUSTED")] * 10, 3) == (False, "exhausted")
    assert rules.clip_waiting([_task("FAILED", "REFUSAL_POLICY")], 3) == (False, "needs_operator")
    assert rules.clip_waiting([_task("FAILED", "X"), _task("COMPLETED")], 3) == (False, "done")


# ---------------------------------------------------------- gateway double ---

class Gateway:
    """muse2api double: one running video per account (like the real lease).
    `scripts[account]` is a list of per-task state timelines; each new task on
    that account takes the next one (default: processing, then completed)."""

    def __init__(self, video, accounts=(A, B), scripts=None):
        self.video = video
        self.accounts = {a: {"id": a, "label": f"{a}@x", "enabled": True, "ok": True} for a in accounts}
        self.scripts = {a: list(v) for a, v in (scripts or {}).items()}
        self.tasks, self.keys, self.posts = {}, {}, []
        self.peak = {}
        self.quota = {}
        self.quota_reads = []

    def client(self):
        return MuseGatewayClient(base_url="http://127.0.0.1:18610", api_key=KEY,
                                 transport=httpx.MockTransport(self.handle))

    def running(self, account):
        return [t for t in self.tasks.values() if t["account"] == account and not t["done"]]

    def handle(self, request):
        path = request.url.path
        if request.method == "GET" and path == "/admin/accounts":
            rows = [{**a, "busy": bool(self.running(a["id"])), "quota": self.quota.get(a["id"])}
                    for a in self.accounts.values()]
            return httpx.Response(200, json={"accounts": rows})
        if request.method == "POST" and path.endswith("/quota"):
            account = path.split("/")[3]
            self.quota_reads.append(account)
            return httpx.Response(200, json=self.quota.get(account) or {"found": False})
        if request.method == "POST" and path == "/v1/videos":
            body = json.loads(request.content)
            key = request.headers["idempotency-key"]
            self.posts.append(body)
            if key not in self.keys:
                account = body["account_id"]
                timeline = (self.scripts.get(account) or [None]).pop(0) if self.scripts.get(account) else None
                tid = f"t{len(self.tasks) + 1}"
                self.keys[key] = tid
                self.tasks[tid] = {"account": account, "polls": 0, "done": False,
                                   "timeline": timeline or [{"status": "processing"}, {"status": "completed"}]}
                self.peak[account] = max(self.peak.get(account, 0), len(self.running(account)))
            return httpx.Response(200, json={"id": self.keys[key], "status": "queued",
                                             "account_id": body["account_id"]})
        if request.method == "GET" and path.startswith("/v1/videos/"):
            task = self.tasks[path.rsplit("/", 1)[1]]
            state = task["timeline"][min(task["polls"], len(task["timeline"]) - 1)]
            task["polls"] += 1
            if state["status"] in ("completed", "failed"):
                task["done"] = True
            payload = {"id": path.rsplit("/", 1)[1], **state}
            if state["status"] == "completed":
                payload["result"] = {"filename": "out.mp4"}
            return httpx.Response(200, json=payload)
        if path == "/v1/media/out.mp4":
            return httpx.Response(200, content=self.video)
        return httpx.Response(404)

    def finish_all(self):
        for task in self.tasks.values():
            task["timeline"] = [task["timeline"][-1]]


@pytest.fixture
async def lot(fresh_db, tmp_path):  # noqa: F811
    """A materialized Flow x Muse batch: 3 products x 2 clips, approved images."""
    db = fresh_db
    batch_id = str(uuid4())
    project = str(uuid4())
    await db.execute("INSERT INTO project (id,name) VALUES (?,?)", (project, "p"))
    await db.execute("""INSERT INTO production_input_batch
        (id,idempotency_key,request_fingerprint,name,flowkit_project_id,orientation,material,image_prompt,clip_prompts,
         kol_enabled,review_mode,video_engine,muse_aspect_ratio,muse_duration_sec,materialized_at)
        VALUES (?,?,'fp','Lô',?,'VERTICAL','realistic','img',?,0,'HYBRID','MUSE','9:16',8,strftime('%Y-%m-%dT%H:%M:%SZ','now'))""",
        (batch_id, f"k-{batch_id}", project, json.dumps(["one", "two"])))
    jobs = []
    for position in (1, 2, 3):
        job_id, image_id = str(uuid4()), str(uuid4())
        await db.execute("""INSERT INTO production_job
            (id,name,flowkit_project_id,orientation,material,image_prompt,review_mode,video_engine,execution_target,
             boundary_state,status,current_stage,approved_image_asset_id)
            VALUES (?,?,?,'VERTICAL','realistic','img','HYBRID','MUSE','IMAGE','IMAGE_READY','DRAFT','GENERATING_IMAGE',?)""",
            (job_id, f"Job {position}", project, image_id))
        clips = []
        for clip_position in (1, 2):
            clip_id = str(uuid4())
            clips.append(clip_id)
            await db.execute("INSERT INTO production_clip (id,job_id,position,prompt) VALUES (?,?,?,?)",
                             (clip_id, job_id, clip_position, f"motion {clip_position}"))
        folder = tmp_path / "output" / "production" / job_id / "generated"
        folder.mkdir(parents=True)
        image = folder / f"{image_id}.png"
        image.write_bytes(png_bytes())
        await db.execute("""INSERT INTO production_asset (id,job_id,kind,status,local_path,metadata)
            VALUES (?,?,'GENERATED_IMAGE','COMPLETED',?,?)""", (image_id, job_id, str(image),
                                                               json.dumps({"local_verified": True})))
        # Every materialized job carries its product photo (Ref A); the default
        # include_ref_video=1 sends it as Muse image 2.
        product = folder.parent / "references" / "ref_a.png"
        product.parent.mkdir(parents=True)
        product.write_bytes(png_bytes(color="blue"))
        await db.execute("""INSERT INTO production_asset (id,job_id,kind,position,status,local_path,metadata,reference_role)
            VALUES (?,?,'REFERENCE',1,'COMPLETED',?,?,'REF_A')""",
            (str(uuid4()), job_id, str(product), json.dumps({"local_verified": True})))
        await db.execute("INSERT INTO production_input_batch_item (input_batch_id,job_id,position,original_filename) "
                         "VALUES (?,?,?,'x.png')", (batch_id, job_id, position))
        jobs.append((job_id, clips))
    await db.commit()
    return dict(db=db, batch_id=batch_id, jobs=jobs, tmp=tmp_path)


async def open_tasks(db):
    return [tuple(r) for r in await (await db.execute(
        "SELECT account_id, clip_id FROM production_muse_task WHERE status IN ('PENDING','SUBMITTED')")).fetchall()]


async def run_until_idle(batch_id, gateway, limit=30):
    for _ in range(limit):
        result = await scheduler.tick(batch_id, client=gateway.client())
        if result["skipped"] == "finished":
            return result
    raise AssertionError("batch did not finish")


# ---------------------------------------------------------------- ticks ---

async def test_weekly_quota_is_chosen_before_extra_tokens(lot, monkeypatch):
    monkeypatch.setenv(rules.ALLOW_EXTRA_TOKENS_ENV, "1")
    gateway = Gateway(b"")
    # Put the paid-only account first in the pool so order depends on quota.
    gateway.quota[A] = {"weekly_used_pct": 100, "extra_used_pct": 30, "extra_left": "697M tokens left"}
    gateway.quota[B] = {"weekly_used_pct": 10}
    batch_id = lot["batch_id"]
    await scheduler.set_accounts(batch_id, [A, B], client=gateway.client())
    await scheduler.refresh_quota(batch_id, client=gateway.client())
    await scheduler.set_running(batch_id, True)

    await scheduler.tick(batch_id, client=gateway.client())
    assert [post["account_id"] for post in gateway.posts] == [B, A]


async def test_two_accounts_six_clips_product_first_one_video_per_account(lot):
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2))
    batch_id, jobs = lot["batch_id"], lot["jobs"]
    await scheduler.set_accounts(batch_id, [A, B], client=gateway.client())
    await scheduler.set_running(batch_id, True)

    first = await scheduler.tick(batch_id, client=gateway.client())
    assert {s["account_id"] for s in first["submitted"]} == {A, B}
    # Product-first order: product 1 clip 1 and product 1 clip 2 go first.
    assert [s["clip_id"] for s in first["submitted"]] == jobs[0][1]
    # Both accounts busy: the next tick adds nothing (no second video per account).
    second = await scheduler.tick(batch_id, client=gateway.client())
    assert second["submitted"] == [] and len(await open_tasks(lot["db"])) == 2

    result = await run_until_idle(batch_id, gateway)
    assert result["counts"]["done"] == 6
    assert gateway.peak == {A: 1, B: 1}
    assert len(gateway.tasks) == 6 and len(gateway.posts) == 6
    state = await scheduler.state(batch_id, client=gateway.client())
    assert state["running"] is False and state["finished_at"] and state["counts"]["done"] == 6
    from agent.db.production_phased_video import review
    payload = await review(batch_id)
    assert payload["eligible_count"] == 3 and all(g["ready"] for g in payload["groups"])


async def test_muse_clips_assemble_into_a_real_final_video(lot):
    """Tab 4: the existing Hybrid Final admission + finalizer concatenate Muse MP4s."""
    from agent.db import production_phased_final
    from agent.services import production_finalize
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2))
    batch_id, jobs = lot["batch_id"], lot["jobs"]
    await scheduler.set_accounts(batch_id, [A, B], client=gateway.client())
    await scheduler.set_running(batch_id, True)
    await run_until_idle(batch_id, gateway)
    started = await production_phased_final.start(batch_id)
    assert sorted(started["started_job_ids"]) == sorted(j for j, _ in jobs)
    for job_id, _clips in jobs:
        await production_finalize.finalize_job(job_id, None)
    rows = await (await lot["db"].execute(
        "SELECT j.status, a.status, a.local_path, a.metadata FROM production_job j "
        "JOIN production_asset a ON a.id=j.final_video_asset_id")).fetchall()
    assert len(rows) == 3
    for job_status, asset_status, local_path, metadata in rows:
        meta = json.loads(metadata)
        assert job_status == "COMPLETED" and asset_status == "COMPLETED"
        assert local_path.endswith("final.mp4") and abs(meta["duration"] - 4.0) < 0.3


async def test_quota_exhausted_account_cools_down_and_clip_moves_to_the_other(lot, monkeypatch):
    # Paid tokens must be opted in for A to be tried at all; this test is about
    # the gateway telling us QUOTA_EXHAUSTED after that opt-in.
    monkeypatch.setenv(rules.ALLOW_EXTRA_TOKENS_ENV, "1")
    quota_fail = [{"status": "failed", "error_code": "QUOTA_EXHAUSTED", "error": "额度不足", "sent": True}]
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2), scripts={A: [quota_fail]})
    gateway.quota[A] = {"found": True, "weekly_used_pct": 100, "weekly_reset": "Dec 3",
                        "extra_used_pct": 30, "extra_left": "697M tokens left"}
    gateway.quota[B] = {"found": True, "weekly_used_pct": 10, "weekly_reset": "Nov 28"}
    batch_id = lot["batch_id"]
    await scheduler.set_accounts(batch_id, [A, B], client=gateway.client())
    results = await scheduler.refresh_quota(batch_id, client=gateway.client())
    assert results == {A: "ok", B: "ok"}
    await scheduler.set_running(batch_id, True)
    await run_until_idle(batch_id, gateway)
    a_tasks = [t for t in gateway.tasks.values() if t["account"] == A]
    assert len(a_tasks) == 1, "the exhausted account got no second video"
    state = await scheduler.state(batch_id, client=gateway.client())
    a_view = next(a for a in state["accounts"] if a["id"] == A)
    assert a_view["usable"] is False and "quota" in a_view["reason"]
    assert a_view["cooldown_until"].startswith(f"{rules.next_weekly_reset('Dec 3', rules.utcnow()).year}-12-03")
    assert state["counts"]["done"] == 6


@pytest.mark.parametrize('reported_reset', [None, '2026-12-01T16:00:00+07:00'])
async def test_daily_limit_is_global_and_survives_db_reopen(lot, monkeypatch, reported_reset):
    now = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
    monkeypatch.setattr(rules, 'utcnow', lambda: now)
    failure = {'status': 'failed', 'error_code': 'LIMIT_REACHED', 'sent': True,
               'error': 'Hết giới hạn tạo video 24 giờ', 'video_limit_reset_at': reported_reset}
    gateway = Gateway(b'', accounts=(A,), scripts={A: [[failure]]})
    batch_id = lot['batch_id']
    other = str(uuid4())
    job, (clip, _) = lot['jobs'][2]
    db = lot['db']
    await db.execute('''INSERT INTO production_input_batch
        (id,idempotency_key,request_fingerprint,name,flowkit_project_id,orientation,material,
         image_prompt,clip_prompts,review_mode,video_engine,materialized_at)
        SELECT ?,?,'fp','Other',flowkit_project_id,orientation,material,image_prompt,clip_prompts,
               review_mode,video_engine,materialized_at FROM production_input_batch WHERE id=?''',
        (other, other, batch_id))
    await db.execute('UPDATE production_input_batch_item SET input_batch_id=? WHERE job_id=?', (other, job))
    await db.commit()
    for batch in (batch_id, other):
        await scheduler.set_accounts(batch, [A], client=gateway.client())
        await scheduler.set_running(batch, True)

    assert len((await scheduler.tick(batch_id, client=gateway.client()))['submitted']) == 1
    assert (await scheduler.tick(batch_id, client=gateway.client()))['submitted'] == []
    await schema.close_db()
    until = datetime.fromisoformat(reported_reset) if reported_reset else now + timedelta(hours=24)
    view = (await scheduler.state(other, client=gateway.client()))['accounts'][0]
    assert view['block_code'] == 'LIMIT_REACHED' and not view['usable'] and not view['can_unblock']
    assert view['cooldown_until'] == rules.iso(until)
    await scheduler.unblock_account(A)
    assert (await scheduler.tick(other, client=gateway.client()))['submitted'] == []
    with pytest.raises(MuseTaskError, match='giới hạn tạo video'):
        await generate_clip(other, job, clip, A, client=gateway.client())
    with pytest.raises(MuseTaskError, match='tài khoản Muse rảnh'):
        await scheduler.regenerate_clip(other, job, clip, client=gateway.client())
    assert len(gateway.posts) == 1

    now = until
    await scheduler.regenerate_clip(other, job, clip, client=gateway.client())
    assert len(gateway.posts) == 2


async def test_exhausted_weekly_bucket_is_never_spent_without_the_flag(lot, monkeypatch):
    """Money guard: no weekly points and no opt-in means no video on that account."""
    monkeypatch.delenv(rules.ALLOW_EXTRA_TOKENS_ENV, raising=False)
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2))
    gateway.quota[A] = {"found": True, "weekly_used_pct": 100, "weekly_reset": "Dec 3",
                        "extra_used_pct": 30, "extra_left": "697M tokens left"}
    gateway.quota[B] = {"found": True, "weekly_used_pct": 10, "weekly_reset": "Nov 28"}
    batch_id = lot["batch_id"]
    await scheduler.set_accounts(batch_id, [A, B], client=gateway.client())
    await scheduler.refresh_quota(batch_id, client=gateway.client())
    await scheduler.set_running(batch_id, True)
    await run_until_idle(batch_id, gateway)
    assert not [t for t in gateway.tasks.values() if t["account"] == A]
    state = await scheduler.state(batch_id, client=gateway.client())
    a_view = next(a for a in state["accounts"] if a["id"] == A)
    assert a_view["usable"] is False and "MUSE_ALLOW_EXTRA_TOKENS" in a_view["reason"]
    assert state["counts"]["done"] == 6


async def test_auth_failure_blocks_account_until_unblocked(lot):
    auth_fail = [{"status": "failed", "error_code": "AUTH", "error": "401", "sent": False}]
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2), scripts={A: [auth_fail]})
    batch_id = lot["batch_id"]
    await scheduler.set_accounts(batch_id, [A, B], client=gateway.client())
    await scheduler.set_running(batch_id, True)
    await scheduler.tick(batch_id, client=gateway.client())
    gateway.finish_all()
    await scheduler.tick(batch_id, client=gateway.client())
    state = await scheduler.state(batch_id, client=gateway.client())
    assert next(a for a in state["accounts"] if a["id"] == A)["usable"] is False
    await scheduler.unblock_account(A)
    state = await scheduler.state(batch_id, client=gateway.client())
    assert next(a for a in state["accounts"] if a["id"] == A)["usable"] is True


async def test_service_busy_backs_off_the_whole_batch(lot):
    busy = [{"status": "failed", "error_code": "SERVICE_BUSY", "error": "503", "sent": True}]
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2), accounts=(A,), scripts={A: [busy]})
    batch_id = lot["batch_id"]
    await scheduler.set_accounts(batch_id, [A], client=gateway.client())
    await scheduler.set_running(batch_id, True)
    await scheduler.tick(batch_id, client=gateway.client())
    gateway.finish_all()
    result = await scheduler.tick(batch_id, client=gateway.client())
    assert result["skipped"] == "backoff" and len(gateway.tasks) == 1
    state = await scheduler.state(batch_id, client=gateway.client())
    assert state["backoff_until"] and state["counts"]["waiting"] == 6


async def test_pause_stops_new_work_but_keeps_polling(lot):
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2))
    batch_id = lot["batch_id"]
    await scheduler.set_accounts(batch_id, [A, B], client=gateway.client())
    await scheduler.set_running(batch_id, True)
    await scheduler.tick(batch_id, client=gateway.client())
    await scheduler.set_running(batch_id, False)
    gateway.finish_all()
    result = await scheduler.tick(batch_id, client=gateway.client())
    assert result["skipped"] == "paused" and len(gateway.tasks) == 2
    state = await scheduler.state(batch_id, client=gateway.client())
    assert state["counts"]["done"] == 2 and state["open"] == 0
    assert batch_id not in await scheduler.active_batch_ids()


async def test_unknown_is_never_requeued_until_operator_reconciles(lot):
    timeout = [{"status": "failed", "error_code": "TIMEOUT", "error": "等待生成超时", "sent": True}]
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2), accounts=(A,), scripts={A: [timeout]})
    batch_id, jobs = lot["batch_id"], lot["jobs"]
    await scheduler.set_accounts(batch_id, [A], client=gateway.client())
    await scheduler.set_limits(batch_id, max_workers=1)
    await scheduler.set_running(batch_id, True)
    await scheduler.tick(batch_id, client=gateway.client())
    gateway.finish_all()
    for _ in range(4):
        await scheduler.tick(batch_id, client=gateway.client())
        gateway.finish_all()
    first_clip = jobs[0][1][0]
    clip_tasks = [t for t in gateway.posts if t["prompt"] == "motion 1"]
    state = await scheduler.state(batch_id, client=gateway.client())
    assert state["counts"]["unknown"] == 1
    rows = await (await lot["db"].execute("SELECT status FROM production_muse_task WHERE clip_id=?",
                                          (first_clip,))).fetchall()
    assert [r[0] for r in rows] == ["UNKNOWN"]
    with pytest.raises(MuseTaskError):
        await scheduler.reconcile_unknown(batch_id, jobs[0][0], jobs[0][1][1])
    await scheduler.reconcile_unknown(batch_id, jobs[0][0], first_clip, note="checked muse.ai")
    await run_until_idle(batch_id, gateway)
    rows = await (await lot["db"].execute("SELECT status,error_code FROM production_muse_task WHERE clip_id=? "
                                          "ORDER BY created_at", (first_clip,))).fetchall()
    assert [tuple(r) for r in rows] == [("FAILED", "OPERATOR_CONFIRMED_NO_VIDEO"), ("COMPLETED", None)]
    assert clip_tasks  # the UNKNOWN clip had been sent exactly once before reconcile


async def test_policy_refusal_needs_operator_and_is_not_requeued(lot):
    refuse = [{"status": "failed", "error_code": "REFUSAL_POLICY", "error": "policy", "sent": True}]
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2), accounts=(A,), scripts={A: [refuse]})
    batch_id = lot["batch_id"]
    await scheduler.set_accounts(batch_id, [A], client=gateway.client())
    await scheduler.set_running(batch_id, True)
    result = await run_until_idle(batch_id, gateway)
    assert result["counts"]["needs_operator"] == 1 and result["counts"]["done"] == 5
    assert len(gateway.tasks) == 6


async def test_two_batches_never_share_one_account_at_the_same_time(lot, tmp_path):
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2), accounts=(A,))
    db = lot["db"]
    # Second batch reusing the first batch's job rows is not allowed (UNIQUE job),
    # so clone one product into a new batch.
    other = str(uuid4())
    await db.execute("""INSERT INTO production_input_batch
        (id,idempotency_key,request_fingerprint,name,flowkit_project_id,orientation,material,image_prompt,clip_prompts,
         kol_enabled,review_mode,video_engine,muse_aspect_ratio,muse_duration_sec,materialized_at)
        SELECT ?,'k2','fp','Lô 2',flowkit_project_id,orientation,material,image_prompt,clip_prompts,0,'HYBRID','MUSE',
               '9:16',8,materialized_at FROM production_input_batch WHERE id=?""", (other, lot["batch_id"]))
    moved_job = lot["jobs"][2][0]
    await db.execute("UPDATE production_input_batch_item SET input_batch_id=?, position=1 WHERE job_id=?",
                     (other, moved_job))
    await db.commit()
    for batch_id in (lot["batch_id"], other):
        await scheduler.set_accounts(batch_id, [A], client=gateway.client())
        await scheduler.set_running(batch_id, True)
    for _ in range(20):
        for batch_id in (lot["batch_id"], other):
            await scheduler.tick(batch_id, client=gateway.client())
            assert len(await open_tasks(db)) <= 1
    assert gateway.peak == {A: 1} and len(gateway.tasks) == 6


async def test_max_workers_above_account_count_still_one_video_per_account(lot):
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2))
    batch_id = lot["batch_id"]
    await scheduler.set_accounts(batch_id, [A, B], client=gateway.client())
    await scheduler.set_limits(batch_id, max_workers=5)
    await scheduler.set_running(batch_id, True)
    for _ in range(3):
        await scheduler.tick(batch_id, client=gateway.client())
        assert len(await open_tasks(lot["db"])) <= 2
    assert gateway.peak == {A: 1, B: 1}


async def test_max_workers_caps_parallel_videos(lot):
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2), accounts=(A, B, C))
    batch_id = lot["batch_id"]
    await scheduler.set_accounts(batch_id, [A, B, C], client=gateway.client())
    await scheduler.set_limits(batch_id, max_workers=2)
    await scheduler.set_running(batch_id, True)
    first = await scheduler.tick(batch_id, client=gateway.client())
    assert len(first["submitted"]) == 2
    state = await scheduler.state(batch_id, client=gateway.client())
    assert state["slots"] == 2 and state["open"] == 2 and state["counts"]["waiting"] == 4


async def test_state_warns_when_weekly_quota_is_short(lot):
    gateway = Gateway(b"", accounts=(A,))
    # 20 weekly points left / 10 per clip = 2 videos for 6 waiting clips.
    gateway.quota[A] = {"found": True, "weekly_used_pct": 80, "weekly_reset": "Nov 28"}
    batch_id = lot["batch_id"]
    await scheduler.set_accounts(batch_id, [A], client=gateway.client())
    await scheduler.refresh_quota(batch_id, client=gateway.client())
    state = await scheduler.state(batch_id, client=gateway.client())
    assert state["estimated_capacity"] == 2
    assert any("Quota tuần" in w for w in state["warnings"])


async def test_refresh_quota_skips_busy_accounts(lot):
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2))
    batch_id = lot["batch_id"]
    await scheduler.set_accounts(batch_id, [A, B], client=gateway.client())
    await scheduler.set_limits(batch_id, max_workers=1)
    await scheduler.set_running(batch_id, True)
    await scheduler.tick(batch_id, client=gateway.client())
    busy_account = (await open_tasks(lot["db"]))[0][0]
    results = await scheduler.refresh_quota(batch_id, client=gateway.client())
    assert results[busy_account] == "busy" and busy_account not in gateway.quota_reads


async def test_manual_regenerate_uses_a_free_account_and_select_switches_versions(lot):
    from agent.db.production_muse_pipeline import select_version
    from agent.db.production_phased_video import review
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2))
    batch_id, jobs = lot["batch_id"], lot["jobs"]
    job_id, clip_id = jobs[0][0], jobs[0][1][0]
    await scheduler.set_accounts(batch_id, [A, B], client=gateway.client())
    await scheduler.set_running(batch_id, True)
    await run_until_idle(batch_id, gateway)
    payload = await review(batch_id)
    assert payload["groups"][0]["video_engine"] == "MUSE"
    first = next(c for c in payload["groups"][0]["clips"] if c["clip_id"] == clip_id)["selected_asset_id"]
    # A READY clip gets a new version only through an explicit regenerate.
    payload = await scheduler.regenerate_clip(batch_id, job_id, clip_id, prompt="closer shot", client=gateway.client())
    assert gateway.posts[-1]["prompt"] == "closer shot"
    # The other account is free too, but a clip may hold one open task only.
    with pytest.raises(MuseTaskError, match="Chờ task Muse"):
        await scheduler.regenerate_clip(batch_id, job_id, clip_id, client=gateway.client())
    gateway.finish_all()
    from agent.db.production_muse_pipeline import poll_batch
    payload = await poll_batch(batch_id, client=gateway.client())
    clip = next(c for c in payload["groups"][0]["clips"] if c["clip_id"] == clip_id)
    assert len(clip["versions"]) == 2 and clip["selected_asset_id"] == first, "a late version never steals the slot"
    second = next(v["asset_id"] for v in clip["versions"] if v["asset_id"] != first)
    payload = await select_version(batch_id, job_id, clip_id, second)
    clip = next(c for c in payload["groups"][0]["clips"] if c["clip_id"] == clip_id)
    assert clip["selected_asset_id"] == second
    with pytest.raises(MuseTaskError):
        await select_version(batch_id, job_id, clip_id, str(uuid4()))


async def test_manual_regenerate_refuses_when_no_account_is_free(lot):
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2), accounts=(A,))
    batch_id, jobs = lot["batch_id"], lot["jobs"]
    await scheduler.set_accounts(batch_id, [A], client=gateway.client())
    await scheduler.set_running(batch_id, True)
    await scheduler.tick(batch_id, client=gateway.client())
    with pytest.raises(MuseTaskError, match="rảnh"):
        await scheduler.regenerate_clip(batch_id, jobs[1][0], jobs[1][1][0], client=gateway.client())
    assert len(gateway.tasks) == 1


async def test_tab2_start_selected_approves_only_ticked_products_and_never_runs(lot, monkeypatch):
    """Images exist but are not approved (the real L4 state): only the ticked
    products get approved, and approval never spends Muse quota by itself."""
    from agent.db import production_phased
    db, batch_id, jobs = lot["db"], lot["batch_id"], lot["jobs"]
    await db.execute("UPDATE production_job SET approved_image_asset_id=NULL")
    await db.commit()
    images = {}
    for job_id, _clips in jobs:
        row = await (await db.execute("SELECT id FROM production_asset WHERE job_id=? AND kind='GENERATED_IMAGE'",
                                      (job_id,))).fetchone()
        images[job_id] = row[0]

    async def versions(_db, job):
        asset = next(a for a in job["assets"] if a["kind"] == "GENERATED_IMAGE")
        return [{"asset_id": asset["id"], "status": "READY", "_attempt": {}, "_asset": asset, "_request": None}]

    async def approve(_batch_id, job_id, asset_id):
        await db.execute("UPDATE production_job SET approved_image_asset_id=? WHERE id=?", (asset_id, job_id))
        await db.commit()
    monkeypatch.setattr(production_phased, "_image_versions", versions)
    monkeypatch.setattr(production_phased, "select_image", approve)
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2))
    # Approval is all Tab 2 does: no accounts, no generation.
    payload = await scheduler.start_selected(batch_id, [jobs[0][0]], client=gateway.client())
    assert payload["action"]["approved"] == [jobs[0][0]] and payload["action"]["needs_accounts"] is True
    assert gateway.posts == [] and payload["action"]["running"] is False
    await scheduler.set_accounts(batch_id, [A, B], client=gateway.client())
    payload = await scheduler.start_selected(batch_id, [jobs[0][0], jobs[1][0]], client=gateway.client())
    assert payload["action"]["approved"] == [jobs[1][0]] and payload["action"]["already_approved"] == [jobs[0][0]]
    assert payload["action"]["submitted"] == [], "having accounts is not a licence to generate"
    await scheduler.set_running(batch_id, True)   # Tab 3 "Chạy lô"
    await run_until_idle(batch_id, gateway)
    state = await scheduler.state(batch_id, client=gateway.client())
    assert state["counts"]["done"] == 4 and state["counts"]["no_image"] == 2, state["counts"]
    with pytest.raises(MuseTaskError):
        await scheduler.start_selected(batch_id, [str(uuid4())], client=gateway.client())


async def test_account_selection_can_be_cleared_but_not_changed_while_running(lot):
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2))
    batch_id = lot["batch_id"]
    state = await scheduler.state(batch_id, client=gateway.client())
    assert state["estimated_capacity"] is None and state["slots"] == 0, "no accounts: no fake 0-video estimate"
    await scheduler.set_accounts(batch_id, [A, B], client=gateway.client())
    state = await scheduler.set_accounts(batch_id, [], client=gateway.client())
    assert state["accounts"] == [] and state["slots"] == 0
    await scheduler.set_accounts(batch_id, [A], client=gateway.client())
    await scheduler.set_running(batch_id, True)
    with pytest.raises(MuseTaskError, match="Tạm dừng"):
        await scheduler.set_accounts(batch_id, [A, B], client=gateway.client())


async def test_unknown_account_selection_is_rejected(lot):
    gateway = Gateway(b"")
    with pytest.raises(MuseTaskError, match="không có trong gateway"):
        await scheduler.set_accounts(lot["batch_id"], [A, "ghost"], client=gateway.client())
    with pytest.raises(MuseTaskError, match="Chọn tài khoản"):
        await scheduler.set_running(lot["batch_id"], True)


# --------------------------------------------------------- auto retry video ---
# Auto Retry video của lane Muse: mọi clip chưa có video dùng được đều được tạo
# lại — kể cả task UNKNOWN và clip bị từ chối nội dung — cho tới khi hết số lượt
# đã cấu hình. Lượt tạo đầu tiên không tính vào số lượt retry.

TIMEOUT = [{"status": "failed", "error_code": "TIMEOUT", "error": "chờ quá lâu", "sent": True}]
REFUSAL = [{"status": "failed", "error_code": "REFUSAL_POLICY", "error": "policy", "sent": True}]


def _advance(monkeypatch, seconds=6):
    """Move the scheduler clock forward. Task timestamps stay in the real past,
    so the configured retry interval counts as elapsed."""
    shifted = rules.utcnow() + timedelta(seconds=seconds)
    monkeypatch.setattr(rules, "utcnow", lambda: shifted)


async def _retry_batch(lot, gateway, **limits):
    batch_id = lot["batch_id"]
    await scheduler.set_accounts(batch_id, list(gateway.accounts), client=gateway.client())
    settings = dict(max_workers=1, retry_enabled=True, retry_interval_seconds=5)
    await scheduler.set_limits(batch_id, **(settings | limits))
    await scheduler.set_running(batch_id, True)
    return batch_id


async def _statuses(db, clip_id):
    rows = await (await db.execute("SELECT status FROM production_muse_task WHERE clip_id=? "
                                   "ORDER BY created_at,rowid", (clip_id,))).fetchall()
    return [row[0] for row in rows]


def test_retry_limits_accept_a_manual_count_without_upper_bound():
    from agent.models.production import MuseSchedulerLimits
    assert MuseSchedulerLimits().retry_enabled is None
    assert MuseSchedulerLimits(retry_max_attempts=200).retry_max_attempts == 200
    for invalid in ({"retry_max_attempts": 0}, {"retry_interval_seconds": 4}):
        with pytest.raises(ValueError):
            MuseSchedulerLimits(**invalid)


async def test_retry_config_defaults_and_is_kept_per_batch(lot, monkeypatch):
    from fastapi import FastAPI
    from agent.api.production import router
    from agent.db import production_auto_retry
    from agent.services import muse_adapter

    gateway = Gateway(b"")
    monkeypatch.setattr(muse_adapter, 'gateway_client', gateway.client)
    batch_id = lot["batch_id"]
    other = str(uuid4())
    await lot['db'].execute('''INSERT INTO production_input_batch
        (id,idempotency_key,request_fingerprint,name,flowkit_project_id,orientation,material,image_prompt,
         clip_prompts,review_mode,video_engine,materialized_at)
        SELECT ?,?,request_fingerprint,name,flowkit_project_id,orientation,material,image_prompt,
               clip_prompts,review_mode,video_engine,materialized_at FROM production_input_batch WHERE id=?''',
        (other, f'k-{other}', batch_id))
    await lot['db'].commit()

    app = FastAPI()
    app.include_router(router, prefix='/api')
    base = f'/api/production/input-batches/{batch_id}/muse'
    fields = ('retry_enabled', 'retry_max_attempts', 'retry_interval_seconds')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        initial = (await client.get(f'{base}/scheduler')).json()
        assert tuple(initial[k] for k in fields) == (False, 3, 30)
        saved = await client.put(f'{base}/limits', json=dict(zip(fields, (True, 120, 45))))
        assert saved.status_code == 200
        assert saved.json()['running'] is False
        for invalid in ({'retry_max_attempts': 0}, {'retry_interval_seconds': 4}):
            assert (await client.put(f'{base}/limits', json=invalid)).status_code == 422
        await client.put(f'{base}/limits', json={'max_workers': 2})
        current = (await client.get(f'{base}/scheduler')).json()
        assert tuple(current[k] for k in fields) == (True, 120, 45)
        separate = (await client.get(f'/api/production/input-batches/{other}/muse/scheduler')).json()
        assert tuple(separate[k] for k in fields) == (False, 3, 30)
    assert not gateway.posts
    # Auto Retry của lane ảnh/video PHASED không bị đổi theo.
    phased = await production_auto_retry.get_config(batch_id)
    assert phased['image_enabled'] is phased['video_enabled'] is False


async def test_retry_migration_preserves_old_muse_batch_settings(lot):
    from agent.db import production_muse

    db, batch_id = lot['db'], lot['batch_id']
    await db.execute('INSERT INTO production_muse_batch_setting (batch_id,running,max_workers) VALUES (?,1,2)', (batch_id,))
    for name, _ in production_muse.SETTING_COLUMNS:
        await db.execute(f'ALTER TABLE production_muse_batch_setting DROP COLUMN {name}')
    await db.commit()
    for _ in range(2):
        await production_muse.migrate(db)
    setting = await scheduler._setting(db, batch_id)
    assert (setting['running'], setting['max_workers']) == (1, 2)
    assert (setting['retry_enabled'], setting['retry_max_attempts'], setting['retry_interval_seconds']) == (0, 3, 30)


async def test_retry_video_resends_an_unknown_clip_and_keeps_its_row(lot, monkeypatch):
    from agent.db.production_phased_video import review
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2), accounts=(A,), scripts={A: [TIMEOUT]})
    batch_id = await _retry_batch(lot, gateway, retry_max_attempts=2, retry_interval_seconds=30)
    _, (clip_id, _other) = lot["jobs"][0]
    await scheduler.tick(batch_id, client=gateway.client())
    gateway.finish_all()
    await scheduler.tick(batch_id, client=gateway.client())
    assert await _statuses(lot["db"], clip_id) == ["UNKNOWN"]
    # Same clock: the configured interval has not elapsed yet.
    result = await scheduler.tick(batch_id, client=gateway.client())
    assert clip_id not in [item["clip_id"] for item in result["submitted"]]
    assert await _statuses(lot["db"], clip_id) == ["UNKNOWN"]

    _advance(monkeypatch, 31)
    result = await scheduler.tick(batch_id, client=gateway.client())
    assert clip_id in [item["clip_id"] for item in result["submitted"]]
    assert await _statuses(lot["db"], clip_id) == ["UNKNOWN", "SUBMITTED"]
    gateway.finish_all()
    await scheduler.tick(batch_id, client=gateway.client())
    assert await _statuses(lot["db"], clip_id) == ["UNKNOWN", "COMPLETED"]
    payload = await review(batch_id)
    clip = next(c for c in payload["groups"][0]["clips"] if c["clip_id"] == clip_id)
    assert clip["status"] == "READY" and clip["muse"]["status"] == "COMPLETED"
    assert clip["block_reason"] is None and clip["selected_asset_id"]
    # Có video dùng được thì dừng: không xếp thêm lượt nào, dù còn ngân sách.
    _advance(monkeypatch)
    await scheduler.tick(batch_id, client=gateway.client())
    assert await _statuses(lot["db"], clip_id) == ["UNKNOWN", "COMPLETED"]
    assert (await review(batch_id))["groups"][0]["clips"][0]["selected_asset_id"] == clip["selected_asset_id"]


async def test_retry_video_resends_a_content_refusal(lot, monkeypatch):
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2), accounts=(A,), scripts={A: [REFUSAL]})
    batch_id = await _retry_batch(lot, gateway, retry_max_attempts=1, retry_interval_seconds=30)
    clip_id = lot["jobs"][0][1][0]
    await scheduler.tick(batch_id, client=gateway.client())
    gateway.finish_all()
    await scheduler.tick(batch_id, client=gateway.client())
    state = await scheduler.state(batch_id, client=gateway.client())
    assert state["counts"]["retry_delayed"] == 1 and await _statuses(lot["db"], clip_id) == ["FAILED"]

    # Chưa hết khoảng cách: dù tài khoản rảnh trở lại, clip bị từ chối chưa chạy lại.
    for _ in range(3):
        await scheduler.tick(batch_id, client=gateway.client())
        gateway.finish_all()
    assert await _statuses(lot["db"], clip_id) == ["FAILED"]
    # Đủ khoảng cách: lượt retry tự động gửi lại clip đã bị từ chối.
    _advance(monkeypatch, 31)
    for _ in range(3):
        result = await scheduler.tick(batch_id, client=gateway.client())
        if clip_id in [item["clip_id"] for item in result["submitted"]]:
            break
        gateway.finish_all()
    assert await _statuses(lot["db"], clip_id) == ["FAILED", "SUBMITTED"]


async def test_retry_video_stops_after_the_configured_budget(lot, monkeypatch):
    fails = [TIMEOUT] * 5
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2), accounts=(A,), scripts={A: fails})
    batch_id = await _retry_batch(lot, gateway, retry_max_attempts=2)
    clip_id = lot["jobs"][0][1][0]
    for _ in range(8):
        await scheduler.tick(batch_id, client=gateway.client())
        gateway.finish_all()
        _advance(monkeypatch)
    # 1 lượt tạo đầu + đúng 2 lượt retry, rồi dừng dù clip vẫn chưa có video.
    assert await _statuses(lot["db"], clip_id) == ["UNKNOWN"] * 3
    attempts = await (await lot["db"].execute('''SELECT id, auto_retry, retry_of_attempt_id FROM production_attempt
        WHERE clip_id=? ORDER BY attempt_number''', (clip_id,))).fetchall()
    assert [(r[1], r[2]) for r in attempts] == [(0, None), (1, attempts[0][0]), (1, attempts[1][0])]


async def test_retry_video_never_runs_while_the_batch_is_paused(lot, monkeypatch):
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2), accounts=(A,), scripts={A: [TIMEOUT]})
    batch_id = lot["batch_id"]
    await scheduler.set_accounts(batch_id, [A], client=gateway.client())
    await scheduler.set_limits(batch_id, retry_enabled=True, retry_max_attempts=3, retry_interval_seconds=5)
    await scheduler.set_running(batch_id, True)
    await scheduler.tick(batch_id, client=gateway.client())
    gateway.finish_all()
    await scheduler.tick(batch_id, client=gateway.client())
    await scheduler.set_running(batch_id, False)
    _advance(monkeypatch)
    before = len(gateway.posts)
    result = await scheduler.tick(batch_id, client=gateway.client())
    assert result["skipped"] == "paused" and len(gateway.posts) == before
    state = await scheduler.state(batch_id, client=gateway.client())
    assert state["retry_enabled"] is True and state["running"] is False


async def test_enabling_retry_only_saves_then_scheduler_reopens_existing_unknown(lot, monkeypatch):
    from agent.db.production_muse_pipeline import generate_clip, poll_batch
    gateway = Gateway(make_mp4(lot["tmp"], 720, 1280, 2), accounts=(A,), scripts={A: [TIMEOUT]})
    batch_id = lot["batch_id"]
    job_id, (clip_id, _other) = lot["jobs"][0]
    await generate_clip(batch_id, job_id, clip_id, A, client=gateway.client())
    await poll_batch(batch_id, client=gateway.client())
    with pytest.raises(MuseTaskError, match="Chờ task Muse"):
        await generate_clip(batch_id, job_id, clip_id, A, client=gateway.client())
    assert len(gateway.posts) == 1
    await scheduler.set_accounts(batch_id, [A], client=gateway.client())
    await scheduler.set_limits(batch_id, retry_enabled=True, retry_interval_seconds=5)
    _advance(monkeypatch)
    assert (await scheduler.tick(batch_id, client=gateway.client()))["skipped"] == "paused"
    assert len(gateway.posts) == 1
    await scheduler.set_running(batch_id, True)
    await scheduler.tick(batch_id, client=gateway.client())
    assert len(gateway.posts) == 2


@pytest.mark.parametrize('disable', [False, True])
async def test_last_clip_stays_scheduled_until_due_or_retry_is_disabled(lot, monkeypatch, disable):
    gateway = Gateway(b'', accounts=(A,), scripts={A: [TIMEOUT, TIMEOUT]})
    batch_id = await _retry_batch(lot, gateway, retry_interval_seconds=30)
    job_id, (clip_id, _) = lot['jobs'][0]
    db = lot['db']
    await db.execute('UPDATE production_job SET approved_image_asset_id=NULL WHERE id<>?', (job_id,))
    await db.execute('DELETE FROM production_clip WHERE job_id=? AND id<>?', (job_id, clip_id))
    await db.commit()
    await scheduler.tick(batch_id, client=gateway.client())
    result = await scheduler.tick(batch_id, client=gateway.client())
    assert result['skipped'] == 'retry_delay' and result['counts']['retry_delayed'] == 1
    assert batch_id in await scheduler.active_batch_ids()
    if disable:
        await scheduler.set_limits(batch_id, retry_enabled=False)
    _advance(monkeypatch, 31)
    result = await scheduler.tick(batch_id, client=gateway.client())
    if disable:
        assert result['skipped'] == 'finished' and await _statuses(db, clip_id) == ['UNKNOWN']
    else:
        assert [item['clip_id'] for item in result['submitted']] == [clip_id]


@pytest.mark.parametrize('task_status', ['PENDING', 'SUBMITTED'])
async def test_retry_never_creates_a_second_attempt_while_task_is_open(lot, monkeypatch, task_status):
    from agent.services import muse_adapter
    gateway = Gateway(b'', accounts=(A, B))
    batch_id = await _retry_batch(lot, gateway, max_workers=2)
    job_id, (clip_id, _) = lot['jobs'][0]
    if task_status == 'PENDING':
        async def leave_pending(row, client):
            return row, False
        monkeypatch.setattr(muse_adapter, 'send_reserved_task', leave_pending)
    await generate_clip(batch_id, job_id, clip_id, A, client=gateway.client())
    _advance(monkeypatch, 31)
    result = await scheduler.tick(batch_id, client=gateway.client())
    assert clip_id not in [item['clip_id'] for item in result['submitted']]
    assert await _statuses(lot['db'], clip_id) == [task_status]
    with pytest.raises(MuseTaskError, match='Chờ task Muse'):
        await generate_clip(batch_id, job_id, clip_id, B, client=gateway.client(), auto=True)
    assert await _statuses(lot['db'], clip_id) == [task_status]
