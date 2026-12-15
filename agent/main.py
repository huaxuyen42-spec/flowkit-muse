"""Flow Kit — FastAPI + WebSocket server entry point."""
import asyncio
import json
import logging
import os
import re
import signal
from contextlib import asynccontextmanager

import websockets
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from agent.config import API_HOST, API_PORT, WS_HOST, WS_PORT
from agent.db.schema import init_db, close_db
from agent.api.characters import router as characters_router
from agent.api.projects import router as projects_router
from agent.api.production import router as production_router
from agent.api.production_delivery import router as production_delivery_router
from agent.api.production_delivery import job_router as production_delivery_job_router
from agent.api.videos import router as videos_router
from agent.api.scenes import router as scenes_router
from agent.api.requests import router as requests_router
from agent.api.flow import router as flow_router
from agent.api.reviews import router as reviews_router
from agent.api.tts import router as tts_router
from agent.api.materials import router as materials_router
from agent.api.music import router as music_router
from agent.api.models import router as models_router
from agent.api.providers import router as providers_router
from agent.api.active_project import router as active_project_router
from agent.worker.processor import get_worker_controller
from agent.services.flow_client import get_flow_client
from agent.services.event_bus import event_bus
from agent.services.production_orchestrator import ProductionOrchestrator
from agent.sdk import init_sdk
from agent.services import manual_image_acceptance, live_dispatch_safety

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger(__name__)


# ─── WebSocket Server for Extension ─────────────────────────

async def ws_handler(websocket):
    """Handle a Chrome extension WebSocket connection."""
    client = get_flow_client()
    client.set_extension(websocket)
    logger.info("Extension connected from %s", websocket.remote_address)

    # Send callback secret so extension can authenticate HTTP callbacks
    await websocket.send(json.dumps({"type": "callback_secret", "secret": _CALLBACK_SECRET}))

    try:
        async for raw in websocket:
            try:
                data = json.loads(raw)
                await client.handle_message(data, websocket)
            except json.JSONDecodeError:
                logger.warning("Invalid JSON from extension")
            except Exception as e:
                logger.exception("Error handling extension message: %s", e)
    except websockets.ConnectionClosed:
        pass
    finally:
        client.clear_extension(websocket)
        logger.info("Extension disconnected")


async def run_ws_server():
    """Run WebSocket server for extension connections."""
    async with websockets.serve(ws_handler, WS_HOST, WS_PORT):
        logger.info("WebSocket server listening on ws://%s:%d", WS_HOST, WS_PORT)
        await asyncio.Future()  # run forever


# ─── FastAPI App ─────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    worker_free_value = os.environ.get('FLOWKIT_DEV_LIVE_WORKER_FREE', '0')
    live_dispatch_safety.require(worker_free_value in ('0', '1'), 'invalid worker-free mode')
    worker_free = worker_free_value == '1'
    if worker_free:
        live_dispatch_safety.require(live_dispatch_safety.ENABLED, 'worker-free mode requires live safety')
    manual_image_acceptance.reset_session()
    if live_dispatch_safety.ENABLED:
        live_dispatch_safety.isolation()
    await init_db()
    if live_dispatch_safety.ENABLED:
        await live_dispatch_safety.start_session()

    # Load custom materials from DB into in-memory registry
    from agent.db.crud import list_materials as db_list_materials
    from agent.materials import register_material, _BUILTIN_IDS
    try:
        custom_materials = await db_list_materials()
        for m in custom_materials:
            if m["id"] not in _BUILTIN_IDS:
                register_material(m)
                logger.info("Loaded custom material from DB: %s", m["id"])
    except Exception as e:
        logger.warning("Failed to load custom materials: %s", e)

    ops = init_sdk(get_flow_client())
    logger.info("SDK initialized (OperationService ready)")
    logger.info("Flow Kit starting on %s:%d", API_HOST, API_PORT)

    controller = get_worker_controller()

    # SIGTERM handler for graceful shutdown (Unix only)
    try:
        loop = asyncio.get_event_loop()
        loop.add_signal_handler(signal.SIGTERM, controller.request_shutdown)
    except (NotImplementedError, AttributeError):
        pass

    # Start background tasks
    ws_task = asyncio.create_task(run_ws_server())
    worker_task = None
    if not worker_free:
        worker_task = asyncio.create_task(controller.start())
    production = ProductionOrchestrator()
    # Keeps auto-switch batches polling while no dashboard page is open; it uses
    # the same poll_batch as the button and never dispatches on its own.
    from agent.services.vids_background import VidsBackgroundPoller
    vids_background = VidsBackgroundPoller()
    from agent.services.muse_background import MuseBackgroundScheduler
    muse_background = MuseBackgroundScheduler()
    background_tasks = []
    if not manual_image_acceptance.ENABLED and not live_dispatch_safety.ENABLED:
        background_tasks.append(asyncio.create_task(production.start()))
        from agent.db.production_batch import recover_batches
        background_tasks.append(asyncio.create_task(recover_batches()))
        background_tasks.append(asyncio.create_task(vids_background.start()))
        background_tasks.append(asyncio.create_task(muse_background.start()))
    else:
        logger.warning('Acceptance safety mode: orchestrator and batch recovery disabled')
    if worker_free:
        logger.warning("DEV live safety: WS server started; worker disabled")
    else:
        logger.info("WS server + worker started")

    yield

    production.request_shutdown()
    vids_background.request_shutdown()
    muse_background.request_shutdown()
    for task in background_tasks:
        task.cancel()
    await asyncio.gather(*background_tasks, return_exceptions=True)
    controller.request_shutdown()
    await controller.drain()
    manual_image_acceptance.reset_session()
    ws_task.cancel()
    if worker_task is not None:
        worker_task.cancel()
    await close_db()
    logger.info("Flow Kit stopped")


app = FastAPI(title="Flow Kit", version="1.1.0", lifespan=lifespan)

@app.middleware('http')
async def acceptance_mutations(request: Request, call_next):
    if (live_dispatch_safety.ENABLED and request.method not in ('GET', 'HEAD', 'OPTIONS')
            and request.url.path != '/api/ext/callback'
            and not (request.method == 'POST' and request.url.path == '/api/production/flow-tabs/select'
                     and os.environ.get('FLOWKIT_DEV_LIVE_WORKER_FREE') == '1')
            and not (request.method == 'POST' and request.url.path == '/api/dev-live/reference-upload')):
        try:
            plan_save = live_dispatch_safety.ui_plan_write_allowed(request.method, request.url.path)
        except live_dispatch_safety.Denied:
            plan_save = False
        if not plan_save:
            return JSONResponse(status_code=423, content={'detail': 'DEV live safety: HTTP mutations locked.'})
    # Direct Flow/thumbnail endpoints bypass the queue; keep this session image-retry-only.
    if (manual_image_acceptance.ENABLED and request.method not in ('GET', 'HEAD', 'OPTIONS')
            and request.url.path != '/api/ext/callback'
            and not (request.method == 'POST' and re.fullmatch(
                r'/api/production/input-batches/[^/]+/phased/jobs/[^/]+/image/regenerate', request.url.path))):
        return JSONResponse(status_code=423, content={'detail': 'Manual image acceptance mode allows only confirmed image retries.'})
    return await call_next(request)


@app.post('/api/dev-live/reference-upload')
async def dev_live_reference_upload(request: Request):
    if not live_dispatch_safety.ENABLED:
        raise HTTPException(404, 'Not found')
    body = await request.json()
    if not isinstance(body, dict) or set(body) != {'attempt_id'} or not isinstance(body['attempt_id'], str):
        raise HTTPException(422, 'Exactly one reference attempt_id required')
    try:
        return await live_dispatch_safety.send_reference(body['attempt_id'], get_flow_client())
    except live_dispatch_safety.Denied as exc:
        raise HTTPException(423, str(exc)) from None


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(characters_router, prefix="/api")
app.include_router(projects_router, prefix="/api")
app.include_router(production_router, prefix="/api")
app.include_router(production_delivery_router, prefix="/api")
app.include_router(production_delivery_job_router, prefix="/api")
app.include_router(videos_router, prefix="/api")
app.include_router(scenes_router, prefix="/api")
app.include_router(requests_router, prefix="/api")
app.include_router(flow_router, prefix="/api")
app.include_router(reviews_router, prefix="/api")
app.include_router(tts_router, prefix="/api")
app.include_router(materials_router, prefix="/api")
app.include_router(music_router, prefix="/api")
app.include_router(models_router)
app.include_router(providers_router)
app.include_router(active_project_router)


import secrets as _secrets
_CALLBACK_SECRET = _secrets.token_urlsafe(32)


@app.post("/api/ext/callback")
async def ext_callback(request: Request):
    """HTTP callback for extension to deliver API responses.

    Replaces ws.send() for response delivery — immune to WS disconnect.
    Extension POSTs {id, status, data, error} here instead of sending via WS.
    Requires X-Callback-Secret header matching the secret sent to extension on WS connect.
    """
    data = await request.json()
    client = get_flow_client()
    req_id = data.get("id")
    logger.info("ext/callback: id=%s pending=%d match=%s",
                str(req_id)[:8] if req_id else "none",
                len(client._pending),
                "yes" if req_id and req_id in client._pending else "no")
    future = client._pending.get(req_id) if req_id else None
    if future is None or future.cancelled():
        return {"ok": False, "reason": "no matching pending request"}
    if not future.done():
        future.set_result(data)
    elif future.exception() is not None:
        return {"ok": False, "reason": "no matching pending request"}
    return {"ok": True}


@app.get("/health")
async def health():
    client = get_flow_client()
    return {
        "status": "ok",
        "version": "0.2.0",
        "extension_connected": client.connected,
        "manual_image_acceptance": manual_image_acceptance.ENABLED,
        "dev_live_dispatch_safety": live_dispatch_safety.ENABLED,
        "ws": client.ws_stats,
    }


# ─── Dashboard WebSocket ──────────────────────────────────────

@app.websocket("/ws/dashboard")
async def dashboard_ws(websocket: WebSocket):
    """WebSocket endpoint for dashboard clients (Chrome extension side panel)."""
    # Reject cross-origin connections (only allow localhost)
    origin = (websocket.headers.get("origin") or "").lower()
    if origin and not any(origin.startswith(p) for p in (
        "http://127.0.0.1", "http://localhost", "chrome-extension://",
    )):
        await websocket.close(code=4003, reason="Origin not allowed")
        return
    await websocket.accept()

    q = event_bus.subscribe()
    try:
        # Send initial snapshot
        client = get_flow_client()
        controller = get_worker_controller()
        from agent.db import crud
        pending_requests = await crud.list_requests(status="PENDING")
        processing_requests = await crud.list_requests(status="PROCESSING")
        snapshot = {
            "type": "snapshot",
            "health": {
                "status": "ok",
                "extension_connected": client.connected,
            },
            "requests": pending_requests + processing_requests,
            "worker": {
                "active": controller.active_count,
                "slots": max(0, 5 - controller.active_count),
            },
        }
        await websocket.send_text(json.dumps(snapshot))

        # Forward events from event_bus to this client
        while True:
            try:
                msg = await asyncio.wait_for(q.get(), timeout=30.0)
                await websocket.send_text(msg)
            except asyncio.TimeoutError:
                # Send keepalive ping
                await websocket.send_text(json.dumps({"type": "ping"}))
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.debug("Dashboard WS client disconnected: %s", e)
    finally:
        event_bus.unsubscribe(q)


if __name__ == "__main__":
    import uvicorn
    reload_enabled = os.environ.get("GLA_RELOAD", "0") == "1"
    uvicorn.run(
        "agent.main:app",
        host=API_HOST,
        port=API_PORT,
        reload=reload_enabled,
        reload_excludes=["*.db", "*.db-wal", "*.db-shm", "output/*"],
    )
