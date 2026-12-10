"""Flow x Muse lane: schema, input validation, gateway adapter and one-clip pipeline.

The muse2api gateway is a scripted httpx.MockTransport that speaks the
flowkit-patch contract (pinned account, error_code/sent, Idempotency-Key).
MP4 fixtures are synthesized with the installed ffmpeg. No real gateway,
no Muse account, no generation.
"""
import asyncio
import base64
import json
from pathlib import Path
from uuid import uuid4

import aiosqlite
import httpx
import pytest

from agent.db import production_muse, schema
from agent.db.production_muse import MuseTaskError
from agent.services import muse_adapter, production_assets
from agent.services.muse_client import MuseGatewayClient
from tests.unit.test_production_vids import make_mp4, png_bytes

ACCOUNT_A, ACCOUNT_B = "acc-a-7761d37665cb", "acc-b-1234567890ab"


def test_muse_dispatch_obeys_video_brake(monkeypatch):
    from agent.services import manual_image_acceptance, render_gate

    monkeypatch.setattr(manual_image_acceptance, 'ENABLED', False)
    monkeypatch.setattr(render_gate, '_runtime', None)
    monkeypatch.setenv('FLOWKIT_BLOCK_VIDEO_SUBMIT', '1')
    with pytest.raises(MuseTaskError) as blocked:
        muse_adapter.require_dispatch_allowed()
    assert blocked.value.code == 'VIDEO_SUBMIT_BLOCKED'
    with monkeypatch.context() as approved:
        approved.setattr(render_gate, '_runtime', False)
        muse_adapter.require_dispatch_allowed()
    with pytest.raises(MuseTaskError):
        muse_adapter.require_dispatch_allowed()


class FakeGateway:
    """Scriptable muse2api (flowkit-patch). `plan[account]` is the list of task
    states served by successive polls; the last one sticks."""

    def __init__(self, video_bytes=b"", plan=None):
        self.video_bytes = video_bytes
        self.plan = plan or {}
        self.posts = []          # every POST /v1/videos body (+ key)
        self.tasks = {}          # gateway id -> {"account":, "key":, "polls":}
        self.keys = {}           # idempotency key -> gateway id
        self.offline_posts = 0   # next N POSTs fail at transport level
        self.echo_account = True
        self.post_status = None  # force an HTTP error status on POST
        self.accounts = [
            {"id": ACCOUNT_A, "label": "a@example.com", "enabled": True, "ok": True, "busy": False},
            {"id": ACCOUNT_B, "label": "b@example.com", "enabled": True, "ok": True, "busy": False},
        ]

    def client(self):
        return MuseGatewayClient(base_url="http://127.0.0.1:18610", api_key="k" * 32,
                                 transport=httpx.MockTransport(self.handle))

    def handle(self, request):
        path = request.url.path
        if path != "/v1/media/out.mp4" and request.headers.get("authorization") != "Bearer " + "k" * 32:
            return httpx.Response(401, json={"detail": "bad key"})
        if request.method == "GET" and path == "/admin/accounts":
            return httpx.Response(200, json={"accounts": self.accounts, "stats": {}})
        if request.method == "POST" and path == "/v1/videos":
            body = json.loads(request.content)
            key = request.headers.get("idempotency-key")
            self.posts.append({**body, "_key": key})
            if self.offline_posts:
                self.offline_posts -= 1
                raise httpx.ConnectError("gateway down", request=request)
            if self.post_status:
                return httpx.Response(self.post_status, json={"detail": "refused"})
            if key in self.keys:
                tid = self.keys[key]
            else:
                tid = f"task_{len(self.tasks) + 1}"
                self.keys[key] = tid
                self.tasks[tid] = {"account": body["account_id"], "key": key, "polls": 0}
            return httpx.Response(200, json={"id": tid, "status": "queued",
                                             "account_id": body["account_id"] if self.echo_account else None})
        if request.method == "GET" and path.startswith("/v1/videos/"):
            tid = path.rsplit("/", 1)[1]
            task = self.tasks.get(tid)
            if not task:
                return httpx.Response(404, json={"detail": "task 不存在"})
            states = self.plan.get(task["account"], [{"status": "completed"}])
            state = states[min(task["polls"], len(states) - 1)]
            task["polls"] += 1
            payload = {"id": tid, "account": task["account"], **state}
            if state["status"] == "completed":
                payload["result"] = {"filename": "out.mp4", "bytes": len(self.video_bytes)}
                payload["sent"] = True
            return httpx.Response(200, json=payload)
        if request.method == "GET" and path == "/v1/media/out.mp4":
            return httpx.Response(200, content=self.video_bytes, headers={"content-type": "video/mp4"})
        return httpx.Response(404, json={"detail": "not found"})


# ---------------------------------------------------------------- schema ----

async def test_relax_video_engine_check_rebuilds_legacy_tables(tmp_path):
    async with aiosqlite.connect(tmp_path / "legacy.db") as db:
        await db.execute("PRAGMA foreign_keys=ON")
        await db.executescript("""
            CREATE TABLE production_job (id TEXT PRIMARY KEY, name TEXT,
                video_engine TEXT NOT NULL DEFAULT 'FLOW' CHECK(video_engine IN ('FLOW','GOOGLE_VIDS')));
            CREATE INDEX production_job_name ON production_job(name);
            CREATE TABLE production_input_batch (id TEXT PRIMARY KEY,
                video_engine TEXT NOT NULL DEFAULT 'FLOW' CHECK(video_engine IN ('FLOW','GOOGLE_VIDS')));
            CREATE TABLE child (id TEXT PRIMARY KEY, job_id TEXT REFERENCES production_job(id));
            INSERT INTO production_job (id,name,video_engine) VALUES ('j1','one','FLOW'),('j2','two','GOOGLE_VIDS');
            INSERT INTO production_input_batch (id) VALUES ('b1');
            INSERT INTO child VALUES ('c1','j1');
        """)
        await db.commit()
        with pytest.raises(aiosqlite.IntegrityError):
            await db.execute("INSERT INTO production_job (id,video_engine) VALUES ('x','MUSE')")
        rebuilt = await production_muse.relax_video_engine_checks(db)
        assert sorted(rebuilt) == ["production_input_batch", "production_job"]
        await db.execute("INSERT INTO production_job (id,name,video_engine) VALUES ('j3','three','MUSE')")
        await db.execute("UPDATE production_input_batch SET video_engine='MUSE' WHERE id='b1'")
        rows = await (await db.execute("SELECT id,video_engine FROM production_job ORDER BY id")).fetchall()
        assert rows == [("j1", "FLOW"), ("j2", "GOOGLE_VIDS"), ("j3", "MUSE")]
        index = await (await db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='production_job_name'")).fetchone()
        assert index is not None
        assert (await (await db.execute("PRAGMA foreign_keys")).fetchone())[0] == 1
        with pytest.raises(aiosqlite.IntegrityError):
            await db.execute("INSERT INTO child VALUES ('c2','missing-job')")
        with pytest.raises(aiosqlite.IntegrityError):
            await db.execute("INSERT INTO production_job (id,video_engine) VALUES ('y','OTHER')")
        # A second run is a no-op.
        assert await production_muse.relax_video_engine_checks(db) == []


@pytest.fixture
async def fresh_db(tmp_path, monkeypatch):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "muse.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    monkeypatch.setattr(production_assets, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(muse_adapter, "OUTPUT_DIR", tmp_path / "output")
    import agent.config
    monkeypatch.setattr(agent.config, "OUTPUT_DIR", tmp_path / "output")
    await schema.init_db()
    db = await schema.get_db()
    yield db
    await schema.close_db()


async def test_fresh_schema_admits_muse_and_muse_columns(fresh_db):
    job_sql = (await (await fresh_db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='production_job'")).fetchone())[0]
    assert not production_muse.rejects_muse(job_sql)
    columns = {row[1] for row in await (await fresh_db.execute("PRAGMA table_info(production_input_batch)")).fetchall()}
    assert {"muse_aspect_ratio", "muse_duration_sec", "video_engine"} <= columns
    task_columns = {row[1] for row in await (await fresh_db.execute("PRAGMA table_info(production_muse_task)")).fetchall()}
    assert {"idempotency_key", "gateway_task_id", "account_id", "sent", "error_code"} <= task_columns


# ---------------------------------------------------------- input batch ----

async def _input_body(**overrides):
    from agent.models.production import ProductionInputBatchCreate
    values = dict(name="Lô", flowkit_project_id=PROJECT, orientation="VERTICAL", material="realistic",
                  image_prompt="hand holds product", clip_prompts=["clip one"], review_mode="PHASED")
    values.update(overrides)
    return ProductionInputBatchCreate(**values)


PROJECT = str(uuid4())


async def test_input_batch_muse_validation_and_fingerprints(fresh_db):
    from agent.db import production_input
    await fresh_db.execute("INSERT INTO project (id,name,status) VALUES (?,?, 'ACTIVE')", (PROJECT, "p"))
    await fresh_db.commit()
    with pytest.raises(production_input.InputValidationError, match="Muse engine requires"):
        await production_input.create(await _input_body(video_engine="MUSE"), "k-phased-muse")
    muse, created = await production_input.create(
        await _input_body(review_mode="HYBRID", video_engine="MUSE", muse_aspect_ratio="16:9",
                          muse_duration_sec=10), "k-muse")
    assert created
    flow, _ = await production_input.create(await _input_body(), "k-flow")
    rows = {row[0]: row for row in await (await fresh_db.execute(
        "SELECT id,request_fingerprint,video_engine,muse_aspect_ratio,muse_duration_sec FROM production_input_batch")).fetchall()}
    muse_row, flow_row = rows[muse["id"]], rows[flow["id"]]
    assert muse_row[2:] == ("MUSE", "16:9", 10)
    assert "muse_duration_sec" in muse_row[1] and "vids_" not in muse_row[1]
    # FLOW/GOOGLE_VIDS fingerprints never gain Muse fields (byte-identical to before).
    assert "muse_" not in flow_row[1]
    vids, _ = await production_input.create(
        await _input_body(review_mode="HYBRID", video_engine="GOOGLE_VIDS", vids_profile_id="prof"), "k-vids")
    vids_fp = (await (await fresh_db.execute(
        "SELECT request_fingerprint FROM production_input_batch WHERE id=?", (vids["id"],))).fetchone())[0]
    assert "muse_" not in vids_fp and "vids_profile_id" in vids_fp


def test_direct_jobs_cannot_claim_muse():
    from pydantic import ValidationError
    from agent.models.production import ProductionJobCreate
    with pytest.raises(ValidationError, match="MUSE jobs"):
        ProductionJobCreate(name="x", flowkit_project_id=PROJECT, image_prompt="p",
                            clips=[{"position": 1, "prompt": "c"}], video_engine="MUSE")


def test_failure_classification_is_fail_closed():
    for code in ("NOT_SENT", "QUOTA_EXHAUSTED", "LIMIT_REACHED", "REFUSAL_REGION", "SERVICE_BUSY", "AUTH"):
        assert production_muse.classify_failure(code) == "FAILED"
    for code in ("TIMEOUT", "UNKNOWN_AFTER_SEND", "INTERRUPTED", None, "", "SOMETHING_NEW"):
        assert production_muse.classify_failure(code) == "UNKNOWN"


# --------------------------------------------------------------- pipeline ----

BATCH_ID, JOB_ID, CLIP_A, CLIP_B, APPROVED, PRODUCT_REF = (str(uuid4()) for _ in range(6))


@pytest.fixture
async def muse_batch(fresh_db, tmp_path):
    db = fresh_db
    await db.execute("INSERT INTO project (id,name) VALUES (?,?)", (JOB_ID, "Muse project"))
    await db.execute("""INSERT INTO production_job
        (id,name,flowkit_project_id,orientation,material,image_prompt,review_mode,video_engine,execution_target,
         boundary_state,status,current_stage,approved_image_asset_id)
        VALUES (?,?,?,?,?,?,'HYBRID','MUSE','IMAGE','IMAGE_READY','DRAFT','GENERATING_IMAGE',?)""",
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
        (APPROVED, JOB_ID, str(image), json.dumps({"local_verified": True, "content_type": "image/png"})))
    # The original product photo (Ref A). The batch switch include_ref_video
    # defaults to 1, so Muse sends this as the second image, same as the Flow lane.
    product = job_dir / "references" / "ref_a.png"
    product.parent.mkdir(parents=True, exist_ok=True)
    product.write_bytes(png_bytes(color="blue"))
    await db.execute("""INSERT INTO production_asset (id,job_id,kind,position,status,local_path,metadata,reference_role)
        VALUES (?,?, 'REFERENCE',1,'COMPLETED',?,?,'REF_A')""",
        (PRODUCT_REF, JOB_ID, str(product), json.dumps({"local_verified": True})))
    await db.execute("""INSERT INTO production_input_batch
        (id,idempotency_key,request_fingerprint,name,flowkit_project_id,orientation,material,image_prompt,clip_prompts,
         kol_enabled,review_mode,video_engine,muse_aspect_ratio,muse_duration_sec,materialized_at)
        VALUES (?,?,'fp','Lô Muse',?, 'VERTICAL','realistic','image prompt',?,0,'HYBRID','MUSE','9:16',8,
                strftime('%Y-%m-%dT%H:%M:%SZ','now'))""",
        (BATCH_ID, f"key-{BATCH_ID}", JOB_ID, json.dumps(["Clip A motion", "Clip B motion"])))
    await db.execute("INSERT INTO production_input_batch_item (input_batch_id,job_id,position,original_filename) "
                     "VALUES (?,?,1,'a.png')", (BATCH_ID, JOB_ID))
    await db.commit()
    return db


def card(payload, clip_id):
    group = payload["groups"][0]
    return group, next(c for c in group["clips"] if c["clip_id"] == clip_id)


async def test_one_clip_end_to_end_on_the_pinned_account(muse_batch, tmp_path):
    from agent.db.production_muse_pipeline import generate_clip, poll_batch
    gateway = FakeGateway(video_bytes=make_mp4(tmp_path, 720, 1280, 2),
                          plan={ACCOUNT_B: [{"status": "processing"}, {"status": "completed"}]})
    payload = await generate_clip(BATCH_ID, JOB_ID, CLIP_A, ACCOUNT_B, client=gateway.client())
    _, clip = card(payload, CLIP_A)
    assert clip["status"] == "GENERATING" and clip["muse"]["status"] == "SUBMITTED"
    assert clip["muse"]["account"]["account_id"] == ACCOUNT_B and clip["vids"] is None
    assert clip["block_reason"] == "Chờ task Muse hiện tại hoàn tất."
    post = gateway.posts[0]
    assert post["account_id"] == ACCOUNT_B and post["size"] == "9:16" and post["duration"] == 8
    assert post["prompt"] == "Clip 1 motion" and post["_key"].startswith("flowkit-muse-")
    assert post["images"][0].startswith("data:image/png;base64,")
    assert base64.b64decode(post["images"][0].split(",", 1)[1]) == png_bytes()
    # Switch on (default): image 2 is the original product photo, never the KOL.
    assert len(post["images"]) == 2
    assert base64.b64decode(post["images"][1].split(",", 1)[1]) == png_bytes(color="blue")
    # Nothing reached the Flow request queue.
    attempts = await (await muse_batch.execute(
        "SELECT stage,request_id,status FROM production_attempt WHERE job_id=?", (JOB_ID,))).fetchall()
    assert [tuple(r) for r in attempts] == [("GENERATING_CLIPS", None, "PROCESSING")]
    assert (await (await muse_batch.execute("SELECT count(*) FROM request")).fetchone())[0] == 0

    payload = await poll_batch(BATCH_ID, client=gateway.client())
    assert card(payload, CLIP_A)[1]["status"] == "GENERATING"
    payload = await poll_batch(BATCH_ID, client=gateway.client())
    _, clip = card(payload, CLIP_A)
    assert clip["status"] == "READY" and clip["versions"][0]["url"].endswith("/file")
    asset = await (await muse_batch.execute(
        "SELECT status,local_path,metadata FROM production_asset WHERE id=?", (clip["selected_asset_id"],))).fetchone()
    meta = json.loads(asset[2])
    assert asset[0] == "COMPLETED" and Path(asset[1]).is_file()
    assert Path(asset[1]).parent == tmp_path / "output" / "production" / JOB_ID / "clips"
    assert meta["provider"] == "MUSE" and meta["account_id"] == ACCOUNT_B and meta["width"] == 720
    assert len(gateway.posts) == 1


async def test_switch_off_sends_only_the_approved_image(muse_batch):
    from agent.db.production_muse_pipeline import generate_clip
    await muse_batch.execute("UPDATE production_input_batch SET include_ref_video=0 WHERE id=?", (BATCH_ID,))
    await muse_batch.commit()
    gateway = FakeGateway(plan={ACCOUNT_A: [{"status": "processing"}]})
    await generate_clip(BATCH_ID, JOB_ID, CLIP_A, ACCOUNT_A, client=gateway.client())
    images = gateway.posts[0]["images"]
    assert len(images) == 1 and base64.b64decode(images[0].split(",", 1)[1]) == png_bytes()


async def test_switch_on_without_product_photo_fails_before_any_post(muse_batch):
    # Never fall back to one image silently: the operator asked for two.
    from agent.db.production_muse_pipeline import generate_clip
    await muse_batch.execute("DELETE FROM production_asset WHERE id=?", (PRODUCT_REF,))
    await muse_batch.commit()
    gateway = FakeGateway()
    with pytest.raises(MuseTaskError) as caught:
        await generate_clip(BATCH_ID, JOB_ID, CLIP_A, ACCOUNT_A, client=gateway.client())
    assert caught.value.code == "MUSE_REFERENCE_MISSING"
    assert gateway.posts == []


async def test_unresolved_clip_refuses_second_submit_without_posting(muse_batch):
    from agent.db.production_muse_pipeline import generate_clip
    gateway = FakeGateway(plan={ACCOUNT_A: [{"status": "processing"}]})
    await generate_clip(BATCH_ID, JOB_ID, CLIP_A, ACCOUNT_A, client=gateway.client())
    with pytest.raises(MuseTaskError, match="Chờ task Muse"):
        await generate_clip(BATCH_ID, JOB_ID, CLIP_A, ACCOUNT_B, client=gateway.client())
    assert len(gateway.posts) == 1


async def test_lost_post_is_replayed_with_the_same_key_never_twice(muse_batch, tmp_path):
    from agent.db.production_muse_pipeline import generate_clip, poll_batch
    gateway = FakeGateway(video_bytes=make_mp4(tmp_path, 720, 1280, 2))
    gateway.offline_posts = 1
    payload = await generate_clip(BATCH_ID, JOB_ID, CLIP_A, ACCOUNT_A, client=gateway.client())
    _, clip = card(payload, CLIP_A)
    assert clip["muse"]["status"] == "PENDING" and clip["muse"]["error_code"] == "GATEWAY_UNREACHABLE"
    assert clip["block_reason"] == "Chờ task Muse hiện tại hoàn tất."
    await poll_batch(BATCH_ID, client=gateway.client())   # replay -> SUBMITTED
    payload = await poll_batch(BATCH_ID, client=gateway.client())   # completed
    assert card(payload, CLIP_A)[1]["status"] == "READY"
    assert len(gateway.posts) == 2 and gateway.posts[0]["_key"] == gateway.posts[1]["_key"]
    assert len(gateway.tasks) == 1


@pytest.mark.parametrize("code,expected_task,expected_clip", [
    ("QUOTA_EXHAUSTED", "FAILED", "FAILED"),
    ("REFUSAL_REGION", "FAILED", "FAILED"),
    ("TIMEOUT", "UNKNOWN", "UNKNOWN"),
    ("UNKNOWN_AFTER_SEND", "UNKNOWN", "UNKNOWN"),
    (None, "UNKNOWN", "UNKNOWN"),
])
async def test_gateway_failures_map_fail_closed(muse_batch, code, expected_task, expected_clip):
    from agent.db.production_muse_pipeline import generate_clip, poll_batch
    state = {"status": "failed", "error": "x", "sent": True}
    if code:
        state["error_code"] = code
    gateway = FakeGateway(plan={ACCOUNT_A: [state]})
    await generate_clip(BATCH_ID, JOB_ID, CLIP_A, ACCOUNT_A, client=gateway.client())
    payload = await poll_batch(BATCH_ID, client=gateway.client())
    _, clip = card(payload, CLIP_A)
    assert clip["muse"]["status"] == expected_task and clip["status"] == expected_clip
    if expected_task == "FAILED":
        # Muse produced nothing: an explicit new version is allowed (another account).
        assert clip["block_reason"] is None
        await generate_clip(BATCH_ID, JOB_ID, CLIP_A, ACCOUNT_B, client=gateway.client())
        assert len(gateway.posts) == 2
    else:
        assert clip["block_reason"] == "Chờ task Muse hiện tại hoàn tất."
        with pytest.raises(MuseTaskError):
            await generate_clip(BATCH_ID, JOB_ID, CLIP_A, ACCOUNT_B, client=gateway.client())
        assert len(gateway.posts) == 1


async def test_task_missing_at_gateway_becomes_unknown(muse_batch):
    from agent.db.production_muse_pipeline import generate_clip, poll_batch
    gateway = FakeGateway(plan={ACCOUNT_A: [{"status": "processing"}]})
    await generate_clip(BATCH_ID, JOB_ID, CLIP_A, ACCOUNT_A, client=gateway.client())
    gateway.tasks.clear()
    payload = await poll_batch(BATCH_ID, client=gateway.client())
    _, clip = card(payload, CLIP_A)
    assert clip["muse"]["status"] == "UNKNOWN" and clip["muse"]["error_code"] == "GATEWAY_TASK_MISSING"


async def test_refused_post_and_unknown_account_create_nothing_live(muse_batch):
    from agent.db.production_muse_pipeline import generate_clip
    gateway = FakeGateway()
    with pytest.raises(MuseTaskError, match="không có trong gateway"):
        await generate_clip(BATCH_ID, JOB_ID, CLIP_A, "no-such-account", client=gateway.client())
    assert gateway.posts == []
    count = (await (await muse_batch.execute("SELECT count(*) FROM production_attempt")).fetchone())[0]
    assert count == 0
    gateway.post_status = 409
    with pytest.raises(MuseTaskError, match="HTTP 409"):
        await generate_clip(BATCH_ID, JOB_ID, CLIP_A, ACCOUNT_A, client=gateway.client())
    row = await (await muse_batch.execute("SELECT status,error_code,sent FROM production_muse_task")).fetchone()
    assert tuple(row) == ("FAILED", "GATEWAY_REJECTED", 0)


async def test_manual_image_acceptance_mode_never_dispatches_muse(muse_batch, monkeypatch):
    from agent.db.production_muse_pipeline import generate_clip
    from agent.services import manual_image_acceptance
    monkeypatch.setattr(manual_image_acceptance, "ENABLED", True)
    gateway = FakeGateway()
    with pytest.raises(MuseTaskError, match="manual image acceptance"):
        await generate_clip(BATCH_ID, JOB_ID, CLIP_A, ACCOUNT_A, client=gateway.client())
    assert gateway.posts == []
    assert (await (await muse_batch.execute("SELECT count(*) FROM production_attempt")).fetchone())[0] == 0


async def test_unpatched_gateway_is_unknown_and_never_replayed(muse_batch):
    from agent.db.production_muse_pipeline import generate_clip, poll_batch
    gateway = FakeGateway()
    gateway.echo_account = False
    with pytest.raises(MuseTaskError, match="flowkit-patch"):
        await generate_clip(BATCH_ID, JOB_ID, CLIP_A, ACCOUNT_A, client=gateway.client())
    await poll_batch(BATCH_ID, client=gateway.client())
    row = await (await muse_batch.execute("SELECT status,error_code FROM production_muse_task")).fetchone()
    assert tuple(row) == ("UNKNOWN", "GATEWAY_CONTRACT_MISMATCH") and len(gateway.posts) == 1


async def test_completed_but_not_mp4_is_failed_and_kept_out_of_the_job(muse_batch):
    from agent.db.production_muse_pipeline import generate_clip, poll_batch
    gateway = FakeGateway(video_bytes=b"<html>" + b"x" * 4096)
    await generate_clip(BATCH_ID, JOB_ID, CLIP_A, ACCOUNT_A, client=gateway.client())
    payload = await poll_batch(BATCH_ID, client=gateway.client())
    _, clip = card(payload, CLIP_A)
    assert clip["status"] == "FAILED" and clip["muse"]["error_code"] == "MUSE_DOWNLOAD_NOT_MP4"
    assert clip["selected_asset_id"] is None


async def test_both_clips_ready_on_two_accounts_makes_the_job_final_eligible(muse_batch, tmp_path):
    from agent.db.production_muse_pipeline import generate_clip, poll_batch
    gateway = FakeGateway(video_bytes=make_mp4(tmp_path, 720, 1280, 2))
    await generate_clip(BATCH_ID, JOB_ID, CLIP_A, ACCOUNT_A, client=gateway.client())
    await generate_clip(BATCH_ID, JOB_ID, CLIP_B, ACCOUNT_B, client=gateway.client())
    assert {p["account_id"] for p in gateway.posts} == {ACCOUNT_A, ACCOUNT_B}
    payload = await poll_batch(BATCH_ID, client=gateway.client())
    group = payload["groups"][0]
    assert group["ready"] is True and group["final_eligible"] is True
    assert payload["eligible_count"] == 1


async def test_flow_workflow_holds_muse_job_without_flow_video_queue(muse_batch):
    """Even a job pushed past the image boundary never becomes a Flow video request."""
    from agent.db import production_workflow as workflow
    from agent.db.production import _get_job
    await muse_batch.execute("UPDATE production_asset SET flow_media_id=? WHERE id IN (?,?)",
                             (str(uuid4()), APPROVED, PRODUCT_REF))
    await muse_batch.execute("UPDATE production_job SET generated_image_asset_id=?, execution_target='CLIPS', "
                             "status='GENERATING_IMAGE', current_stage='GENERATING_IMAGE' WHERE id=?",
                             (APPROVED, JOB_ID))
    await muse_batch.commit()
    job = await _get_job(muse_batch, JOB_ID)
    prompts = {clip["id"]: clip["prompt"] for clip in job["clips"]}
    assert await workflow.reconcile(JOB_ID, connected=True, batch=True, effective_prompts=prompts) is None
    status, error = await (await muse_batch.execute(
        "SELECT status,error FROM production_job WHERE id=?", (JOB_ID,))).fetchone()
    assert status == "WAITING_CONNECTION" and "lane Muse" in error
    assert (await (await muse_batch.execute("SELECT count(*) FROM request")).fetchone())[0] == 0
