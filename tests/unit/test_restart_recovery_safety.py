"""Staging verification (3b.4C.2A): Restart recovery never auto-retries or double-sends
WAITING_CONNECTION Flow jobs or UNKNOWN Muse tasks."""
from __future__ import annotations

import json
from uuid import uuid4

import httpx

from agent.db import production_batch, production_muse_scheduler as muse_sched, schema
from agent.services.muse_background import MuseBackgroundScheduler
from agent.services.muse_client import MuseGatewayClient
from agent.services.production_orchestrator import ProductionOrchestrator
from tests.unit.test_production_muse import fresh_db  # noqa: F401
from tests.unit.test_production_vids import png_bytes


class NoSendFlowClient:
    """Fake Flow client whose extension is disconnected; any submit call fails the test."""

    def __init__(self):
        self.connected = False
        self.calls = []

    async def list_flow_tabs(self):
        return {"tabs": [], "errors": ["NOT_CONNECTED"]}

    async def _send(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        raise AssertionError("Restart recovery must never dispatch Flow requests for WAITING_CONNECTION jobs")


async def test_restart_recovery_holds_waiting_connection_and_unknown_muse_tasks_without_resending(fresh_db, tmp_path, monkeypatch):  # noqa: F811
    db = fresh_db
    project_id = str(uuid4())
    await db.execute("INSERT INTO project (id, name, status) VALUES (?, 'P', 'ACTIVE')", (project_id,))

    # 1. Flow PHASED job parked in WAITING_CONNECTION before restart.
    waiting_job_id = str(uuid4())
    await db.execute(
        """INSERT INTO production_job
           (id, name, flowkit_project_id, orientation, material, image_prompt, review_mode,
            video_engine, execution_target, status, current_stage, error)
           VALUES (?, 'Waiting job', ?, 'VERTICAL', 'realistic', 'img', 'PHASED',
                   'FLOW', 'IMAGE', 'WAITING_CONNECTION', 'GENERATING_IMAGE',
                   'Chờ kết nối Extension')""",
        (waiting_job_id, project_id),
    )

    # 2. Flow x Muse batch (running=1) with 1 UNKNOWN clip task (unclear if gateway accepted POST).
    muse_batch_id = str(uuid4())
    muse_job_id = str(uuid4())
    img_id = str(uuid4())
    clip_unknown_id = str(uuid4())
    clip_done_id = str(uuid4())
    task_unknown_id = str(uuid4())

    await db.execute(
        """INSERT INTO production_input_batch
           (id, idempotency_key, request_fingerprint, name, flowkit_project_id, orientation, material,
            image_prompt, clip_prompts, kol_enabled, review_mode, video_engine, muse_aspect_ratio,
            muse_duration_sec, materialized_at)
           VALUES (?, 'k-restart', 'fp-restart', 'Muse Restart', ?, 'VERTICAL', 'realistic',
                   'img', ?, 0, 'HYBRID', 'MUSE', '9:16', 8, strftime('%Y-%m-%dT%H:%M:%SZ','now'))""",
        (muse_batch_id, project_id, json.dumps(["clip 1", "clip 2"])),
    )
    await db.execute(
        """INSERT INTO production_job
           (id, name, flowkit_project_id, orientation, material, image_prompt, review_mode,
            video_engine, execution_target, boundary_state, status, current_stage, approved_image_asset_id)
           VALUES (?, 'Muse Job', ?, 'VERTICAL', 'realistic', 'img', 'HYBRID',
                   'MUSE', 'CLIPS', 'IMAGE_READY', 'DRAFT', 'GENERATING_CLIPS', ?)""",
        (muse_job_id, project_id, img_id),
    )
    img_path = tmp_path / "approved.png"
    img_path.write_bytes(png_bytes())
    await db.execute(
        """INSERT INTO production_asset (id, job_id, kind, status, local_path, metadata)
           VALUES (?, ?, 'GENERATED_IMAGE', 'COMPLETED', ?, ?)""",
        (img_id, muse_job_id, str(img_path), json.dumps({"local_verified": True})),
    )
    await db.execute(
        "INSERT INTO production_input_batch_item (input_batch_id, job_id, position, original_filename) VALUES (?, ?, 1, 'a.png')",
        (muse_batch_id, muse_job_id),
    )
    await db.execute(
        "INSERT INTO production_clip (id, job_id, position, prompt, status) VALUES (?, ?, 1, 'clip 1', 'FAILED')",
        (clip_unknown_id, muse_job_id),
    )
    await db.execute(
        "INSERT INTO production_clip (id, job_id, position, prompt, status) VALUES (?, ?, 2, 'clip 2', 'COMPLETED')",
        (clip_done_id, muse_job_id),
    )
    await db.execute(
        """INSERT INTO production_muse_task
           (id, attempt_id, idempotency_key, job_id, clip_id, position, prompt, account_id,
            aspect_ratio, duration_sec, status, error_message, error_code)
           VALUES (?, 'att-unknown-1', 'idem-unknown-1', ?, ?, 1, 'clip 1', 'acc-1',
                   '9:16', 8, 'UNKNOWN', 'Timeout after POST', 'TIMEOUT')""",
        (task_unknown_id, muse_job_id, clip_unknown_id),
    )
    await db.commit()

    # Mock Muse Gateway: record EVERY request; POST /v1/videos MUST NEVER be called.
    gw_posts = []
    gw_gets = []

    def gw_handler(request: httpx.Request):
        if request.method == "POST" and request.url.path == "/v1/videos":
            gw_posts.append(request.url.path)
            return httpx.Response(500, json={"detail": "unexpected resend"})
        if request.method == "GET" and request.url.path == "/admin/accounts":
            gw_gets.append(request.url.path)
            return httpx.Response(200, json={"accounts": [
                {"id": "acc-1", "label": "acc-1@test", "enabled": True, "ok": True, "busy": False,
                 "quota": {"found": True, "weekly_used_pct": 10}}
            ]})
        gw_gets.append(f"{request.method} {request.url.path}")
        return httpx.Response(404, json={"detail": "not found"})

    gw_client = MuseGatewayClient(
        base_url="http://127.0.0.1:18610",
        api_key="k" * 32,
        transport=httpx.MockTransport(gw_handler),
    )
    await muse_sched.set_accounts(muse_batch_id, ["acc-1"], client=gw_client)
    await muse_sched.set_running(muse_batch_id, True)
    import agent.services.muse_client as muse_client_mod
    monkeypatch.setattr(muse_client_mod, "MuseGatewayClient", lambda *a, **kw: gw_client)

    # Simulate backend restart: close & reopen DB, run batch recovery, orchestrator tick, and Muse background tick.
    await schema.close_db()
    flow_client = NoSendFlowClient()
    await production_batch.recover_batches()
    await ProductionOrchestrator(client=flow_client).tick()
    await MuseBackgroundScheduler().tick()
    await muse_sched.tick(muse_batch_id, client=gw_client)

    # Assertions: ZERO duplicate sends to Flow or Muse; WAITING_CONNECTION and UNKNOWN are preserved.
    assert flow_client.calls == []
    assert gw_posts == [], f"UNKNOWN Muse clip must never be auto-retried/resent; got POSTs={gw_posts}"

    db2 = await schema.get_db()
    job_row = await (await db2.execute("SELECT status FROM production_job WHERE id=?", (waiting_job_id,))).fetchone()
    assert job_row[0] == "WAITING_CONNECTION"

    task_rows = await (await db2.execute(
        "SELECT id, status FROM production_muse_task WHERE clip_id=?", (clip_unknown_id,)
    )).fetchall()
    assert [(r[0], r[1]) for r in task_rows] == [(task_unknown_id, "UNKNOWN")]


async def test_real_backend_lifespan_startup_never_resends_waiting_connection_or_unknown_muse(fresh_db, tmp_path, monkeypatch):  # noqa: F811
    """Boot the real FastAPI lifespan (WS server + worker + orchestrator + recover_batches
    + VidsBackgroundPoller + MuseBackgroundScheduler) against an isolated DB and mock HTTP
    gateway on random localhost ports; prove ZERO resend/retry occurs on startup."""
    import asyncio
    import socket
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    import agent.main as main_mod
    import agent.config as cfg_mod
    import agent.services.flow_client as fc_mod
    import agent.services.muse_client as mc_mod
    import agent.services.vids_background as vb_mod

    db = fresh_db
    project_id = str(uuid4())
    await db.execute("INSERT INTO project (id, name, status) VALUES (?, 'P-Life', 'ACTIVE')", (project_id,))

    waiting_job_id = str(uuid4())
    await db.execute(
        """INSERT INTO production_job
           (id, name, flowkit_project_id, orientation, material, image_prompt, review_mode,
            video_engine, execution_target, status, current_stage, error)
           VALUES (?, 'Waiting lifespan', ?, 'VERTICAL', 'realistic', 'img', 'PHASED',
                   'FLOW', 'IMAGE', 'WAITING_CONNECTION', 'GENERATING_IMAGE',
                   'Chờ kết nối Extension')""",
        (waiting_job_id, project_id),
    )

    muse_batch_id = str(uuid4())
    muse_job_id = str(uuid4())
    img_id = str(uuid4())
    clip_unknown_id = str(uuid4())
    task_unknown_id = str(uuid4())
    await db.execute(
        """INSERT INTO production_input_batch
           (id, idempotency_key, request_fingerprint, name, flowkit_project_id, orientation, material,
            image_prompt, clip_prompts, kol_enabled, review_mode, video_engine, muse_aspect_ratio,
            muse_duration_sec, materialized_at)
           VALUES (?, 'k-life', 'fp-life', 'Muse Lifespan', ?, 'VERTICAL', 'realistic',
                   'img', ?, 0, 'HYBRID', 'MUSE', '9:16', 8, strftime('%Y-%m-%dT%H:%M:%SZ','now'))""",
        (muse_batch_id, project_id, json.dumps(["clip 1"])),
    )
    await db.execute(
        """INSERT INTO production_job
           (id, name, flowkit_project_id, orientation, material, image_prompt, review_mode,
            video_engine, execution_target, boundary_state, status, current_stage, approved_image_asset_id)
           VALUES (?, 'Muse Lifespan Job', ?, 'VERTICAL', 'realistic', 'img', 'HYBRID',
                   'MUSE', 'CLIPS', 'IMAGE_READY', 'DRAFT', 'GENERATING_CLIPS', ?)""",
        (muse_job_id, project_id, img_id),
    )
    img_path = tmp_path / "approved_life.png"
    img_path.write_bytes(png_bytes())
    await db.execute(
        """INSERT INTO production_asset (id, job_id, kind, status, local_path, metadata)
           VALUES (?, ?, 'GENERATED_IMAGE', 'COMPLETED', ?, ?)""",
        (img_id, muse_job_id, str(img_path), json.dumps({"local_verified": True})),
    )
    await db.execute(
        "INSERT INTO production_input_batch_item (input_batch_id, job_id, position, original_filename) VALUES (?, ?, 1, 'a.png')",
        (muse_batch_id, muse_job_id),
    )
    await db.execute(
        "INSERT INTO production_clip (id, job_id, position, prompt, status) VALUES (?, ?, 1, 'clip 1', 'FAILED')",
        (clip_unknown_id, muse_job_id),
    )
    await db.execute(
        """INSERT INTO production_muse_task
           (id, attempt_id, idempotency_key, job_id, clip_id, position, prompt, account_id,
            aspect_ratio, duration_sec, status, error_message, error_code)
           VALUES (?, 'att-life-1', 'idem-life-1', ?, ?, 1, 'clip 1', 'acc-life',
                   '9:16', 8, 'UNKNOWN', 'Timeout after POST', 'TIMEOUT')""",
        (task_unknown_id, muse_job_id, clip_unknown_id),
    )
    await db.commit()

    # Local mock HTTP Muse Gateway on an ephemeral loopback port (no real gateway/accounts).
    gw_posts = []
    gw_requests = []

    class MockGwHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            gw_requests.append(("GET", self.path))
            if self.path == "/admin/accounts":
                body = json.dumps({"accounts": [
                    {"id": "acc-life", "label": "mock@local", "enabled": True, "ok": True,
                     "busy": False, "quota": {"found": True, "weekly_used_pct": 10}}
                ]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            gw_requests.append(("POST", self.path))
            if self.path == "/v1/videos":
                gw_posts.append(self.path)
            self.send_response(500)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), MockGwHandler)
    gw_port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        ws_port = s.getsockname()[1]

    try:
        gw_url = f"http://127.0.0.1:{gw_port}"
        fake_key = "k" * 32
        monkeypatch.setenv("MUSE2API_KEY", fake_key)
        monkeypatch.setenv("FLOWKIT_MUSE_IMAGES", "0")
        monkeypatch.setattr(cfg_mod, "MUSE2API_URL", gw_url)
        monkeypatch.setattr(mc_mod, "MUSE2API_URL", gw_url)
        monkeypatch.setattr(main_mod, "WS_PORT", ws_port)
        monkeypatch.setattr(main_mod, "WS_HOST", "127.0.0.1")

        # Seed scheduler running=1 via mock gateway client, then close DB to simulate cold restart.
        init_client = MuseGatewayClient(base_url=gw_url, api_key=fake_key)
        await muse_sched.set_accounts(muse_batch_id, ["acc-life"], client=init_client)
        await muse_sched.set_running(muse_batch_id, True)
        await schema.close_db()

        flow_client = NoSendFlowClient()
        monkeypatch.setattr(main_mod, "get_flow_client", lambda: flow_client)
        monkeypatch.setattr(fc_mod, "get_flow_client", lambda: flow_client)

        # Keep VidsBackgroundPoller inert so it doesn't touch port 8088 during isolated test.
        async def _noop_vids(self):
            await self._stop.wait()
        monkeypatch.setattr(vb_mod.VidsBackgroundPoller, "start", _noop_vids)

        # Run the REAL FastAPI lifespan startup, let background tasks execute initial ticks, then shut down cleanly.
        async with main_mod.lifespan(main_mod.app):
            await asyncio.sleep(1.5)

        assert flow_client.calls == [], f"Unexpected Flow send on startup: {flow_client.calls}"
        assert gw_posts == [], f"Unexpected Muse POST resend on startup: {gw_posts}"

        # Re-open DB and confirm both WAITING_CONNECTION and UNKNOWN remain untouched.
        await schema.init_db()
        db2 = await schema.get_db()
        job_row = await (await db2.execute("SELECT status FROM production_job WHERE id=?", (waiting_job_id,))).fetchone()
        assert job_row[0] == "WAITING_CONNECTION"
        task_rows = await (await db2.execute(
            "SELECT id, status FROM production_muse_task WHERE clip_id=?", (clip_unknown_id,)
        )).fetchall()
        assert [(r[0], r[1]) for r in task_rows] == [(task_unknown_id, "UNKNOWN")]
    finally:
        server.shutdown()
        server.server_close()

