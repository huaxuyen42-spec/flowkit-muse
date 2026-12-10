"""Offline delivery diagnostics: original downloader/control flow, isolated files and disposable DB."""
import asyncio
import json
import socket
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

from agent.services import production_assets as assets, production_evidence as ev
from agent.services import video_reviewer as reviewer

JOB = "11111111-1111-4111-8111-111111111111"
REQ = "22222222-2222-4222-8222-222222222222"
ATT = "33333333-3333-4333-8333-333333333333"
OP = "44444444-4444-4444-8444-444444444444"
MID = "55555555-5555-4555-8555-555555555555"
AID = "66666666-6666-4666-8666-666666666666"
CID = "77777777-7777-4777-8777-777777777777"
SECRET = "COOKIE_CAPTCHA_AUTH_AT_SECRET"
URL = f"https://flow-content.google/video/{MID}?Signature={SECRET}"


@pytest.fixture(autouse=True)
async def offline(monkeypatch, tmp_path):
    monkeypatch.setattr(ev, "ROOT", tmp_path / "evidence")
    monkeypatch.setattr(assets, "OUTPUT_DIR", tmp_path / "output")
    def forbidden(*args, **kwargs):
        raise AssertionError("Network forbidden")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(assets, "save_asset", AsyncMock())
    # Downloads now require a persisted, unfenced asset. Keep the real guard;
    # provide its valid owner in a disposable database instead of bypassing it.
    from agent.db import schema
    await schema.close_db()
    monkeypatch.setattr(schema,'DB_PATH',tmp_path/'delivery.db')
    monkeypatch.setattr(schema,'_db_lock',asyncio.Lock())
    await schema.init_db()
    db=await schema.get_db()
    await db.execute("INSERT INTO project(id,name) VALUES('fixture','fixture')")
    await db.execute("INSERT INTO production_job(id,name,flowkit_project_id,orientation,material,image_prompt) VALUES(?,'fixture','fixture','HORIZONTAL','realistic','image')",(JOB,))
    await db.execute("INSERT INTO production_clip(id,job_id,position,prompt) VALUES(?,?,1,'move')",(CID,JOB))
    await db.execute("INSERT INTO production_asset(id,job_id,kind,clip_id,status) VALUES(?,?,'CLIP',?,'COMPLETED')",(AID,JOB,CID))
    await db.commit()
    token = ev._context.set(None)
    yield
    ev._context.reset(token)
    await schema.close_db()


def inputs():
    asset = dict(id=AID, job_id=JOB, status="COMPLETED", flow_media_id=MID, remote_url=URL, metadata={})
    clip = dict(id=CID, position=1, status="COMPLETED", current_request_id=REQ,
                output_asset_id=AID, output_video=asset)
    attempt = dict(id=ATT, clip_id=CID, request_id=REQ, output_asset_id=AID, external_operation_id=OP)
    return dict(id=JOB, attempts=[attempt]), clip


def records():
    return [json.loads(line) for p in ev.ROOT.rglob("*.jsonl") for line in p.read_text().splitlines()]


def correlated():
    rows = records()
    assert rows
    for row in rows:
        assert (row["job_id"], row["generation_request_id"], row["attempt_id"], row["operation_id"],
                row["clip_id"], row["asset_id"], row["media_id"]) == (JOB, REQ, ATT, OP, CID, AID, MID)
    text = json.dumps(rows)
    assert SECRET not in text and "Signature" not in text and "https://" not in text
    assert ev._context.get() is None
    return rows


class Response:
    def __init__(self, status):
        self.status = status
        self.content = self
    async def __aenter__(self): return self
    async def __aexit__(self, *args): pass
    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientResponseError(SimpleNamespace(real_url=URL), (),
                                               status=self.status, message=SECRET, headers={"Authorization": SECRET})
    async def iter_chunked(self, size):
        assert size == 65536
        yield b"downloaded bytes"


def http(monkeypatch, status):
    calls = []
    class Session:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def get(self, url):
            calls.append(url)
            return Response(status)
    monkeypatch.setattr(reviewer.aiohttp, "TCPConnector", lambda **kwargs: None)
    monkeypatch.setattr(reviewer.aiohttp, "ClientSession", Session)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 403, 500])
async def test_http_error_original_two_attempts_and_safe_status(monkeypatch, status):
    calls = http(monkeypatch, status)
    refresh = AsyncMock(return_value=URL)
    monkeypatch.setattr(assets, "refresh_url", refresh)
    with pytest.raises(assets.OutputError, match="after URL refresh"):
        await assets.ensure_clip(*inputs(), object())
    assert calls == [URL, URL]
    assert refresh.await_count == 1 and refresh.call_args.args[1] == MID
    assert assets.save_asset.call_args.kwargs["metadata"]["download_status"] == "FAILED"
    rows = correlated()
    assert any(r["failed_stage"] == "HTTP_DOWNLOAD" and r["error_category"] == "HTTP_ERROR"
               and r["http_status"] == status for r in rows)
    assert not list(assets.OUTPUT_DIR.rglob("*.mp4"))


@pytest.mark.asyncio
async def test_download_timeout_preserves_exception_policy(monkeypatch):
    download = AsyncMock(side_effect=TimeoutError(SECRET + URL))
    refresh = AsyncMock(return_value=URL)
    monkeypatch.setattr(assets, "_download_video", download)
    monkeypatch.setattr(assets, "refresh_url", refresh)
    with pytest.raises(assets.OutputError, match="after URL refresh"):
        await assets.ensure_clip(*inputs(), object())
    assert download.await_count == 2 and refresh.await_count == 1
    assert any(r["failed_stage"] == "HTTP_DOWNLOAD" and r["error_category"] == "TIMEOUT" for r in correlated())


@pytest.mark.asyncio
async def test_refresh_timeout_is_distinct(monkeypatch):
    job, clip = inputs(); clip["output_video"]["remote_url"] = None
    refresh = AsyncMock(side_effect=TimeoutError(SECRET))
    download = AsyncMock()
    monkeypatch.setattr(assets, "refresh_url", refresh)
    monkeypatch.setattr(assets, "_download_video", download)
    with pytest.raises(assets.OutputError):
        await assets.ensure_clip(job, clip, object())
    assert refresh.await_count == 2
    download.assert_not_awaited()
    assert any(r["failed_stage"] == "URL_REFRESH" and r["error_category"] == "TIMEOUT" for r in correlated())


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["invalid_json", "ffprobe_exit", "ffprobe_timeout", "empty_file", "ffmpeg_exit"])
async def test_file_verification_diagnostics_preserve_failure(monkeypatch, failure):
    http(monkeypatch, 200)
    monkeypatch.setattr(assets, "refresh_url", AsyncMock(return_value=URL))
    if failure == "empty_file":
        async def empty(url, dest): dest.write_bytes(b"")
        monkeypatch.setattr(assets, "_download_video", empty)
    valid = json.dumps({"streams": [{"codec_type":"video", "duration":"8", "avg_frame_rate":"24/1", "width":720,"height":1280}], "format":{}}).encode()
    def run(args, **kwargs):
        if failure == "ffprobe_timeout": raise subprocess.TimeoutExpired([SECRET], 30, stderr=SECRET)
        code = 7 if failure == "ffprobe_exit" or (failure == "ffmpeg_exit" and args[0] == "ffmpeg") else 0
        return subprocess.CompletedProcess(args, code, b"invalid " + SECRET.encode() if failure == "invalid_json" else valid, SECRET.encode())
    monkeypatch.setattr(assets.subprocess, "run", run)
    with pytest.raises(assets.OutputError): await assets.ensure_clip(*inputs(), object())
    rows = correlated()
    if failure == "ffprobe_exit":
        assert any(r["ffprobe_returncode"] == 7 and r["error_category"] == "TOOL_EXIT" for r in rows)
    elif failure == "ffmpeg_exit":
        assert any(r["tool"] == "ffmpeg" and r["tool_returncode"] == 7 for r in rows)
    else:
        category = "TIMEOUT" if failure == "ffprobe_timeout" else "INVALID_FILE"
        assert any(r["failed_stage"] == "FILE_VERIFY" and r["error_category"] == category for r in rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("broken_evidence", [False, True])
async def test_success_and_logging_failure_do_not_change_download(monkeypatch, broken_evidence):
    calls = http(monkeypatch, 200)
    if broken_evidence:
        def broken(*args, **kwargs): raise OSError(SECRET)
        monkeypatch.setattr(ev, "write", broken)
    def run(args, **kwargs):
        data = {"streams":[{"codec_type":"video","duration":"8","avg_frame_rate":"24/1","width":720,"height":1280}],"format":{}}
        return subprocess.CompletedProcess(args, 0, json.dumps(data).encode(), SECRET.encode())
    monkeypatch.setattr(assets.subprocess, "run", run)
    refresh = AsyncMock()
    monkeypatch.setattr(assets, "refresh_url", refresh)
    path, meta = await assets.ensure_clip(*inputs(), object())
    assert path.read_bytes() == b"downloaded bytes" and meta["duration"] == 8
    assert calls == [URL]
    refresh.assert_not_awaited()
    assert assets.save_asset.call_args.kwargs["metadata"]["download_status"] == "COMPLETED"
    if not broken_evidence:
        rows = correlated()
        assert any(r["ffprobe_returncode"] == 0 for r in rows)
        assert rows[-1]["stage"] == "LOCAL_PUBLISH" and rows[-1]["classification"] == "COMPLETED"
    assert ev._context.get() is None


@pytest.mark.asyncio
async def test_cancel_is_not_retried(monkeypatch):
    download = AsyncMock(side_effect=asyncio.CancelledError())
    monkeypatch.setattr(assets, "_download_video", download)
    with pytest.raises(asyncio.CancelledError): await assets.ensure_clip(*inputs(), object())
    assert download.await_count == 1
    assert assets.save_asset.call_args.kwargs["metadata"]["download_status"] == "PENDING"
    assert any(r["error_category"] == "CANCELLED" for r in correlated())


@pytest.mark.asyncio
async def test_no_context_no_evidence_for_shared_downloader(monkeypatch, tmp_path):
    http(monkeypatch, 200)
    await reviewer._download_video(URL, tmp_path / "clip.mp4")
    assert records() == []


@pytest.mark.asyncio
async def test_refresh_response_and_nonfatal_disk_write_failure(monkeypatch):
    from contextlib import asynccontextmanager
    from agent.worker.processor import get_worker_controller
    @asynccontextmanager
    async def slot(): yield
    monkeypatch.setattr(get_worker_controller(), "api_slot", slot)
    client = SimpleNamespace(connected=True, get_media=AsyncMock(return_value={
        "status": 200, "data": {"video": {"fifeUrl": URL}}, "headers": {"Authorization": SECRET}}))
    job, clip = inputs()
    @ev.delivery_clip
    async def refresh(job, clip, client): return await assets.refresh_url(client, MID)
    assert await refresh(job, clip, client) == URL
    assert any(r["stage"] == "URL_REFRESH" and r["http_status"] == 200 for r in correlated())
    # Real writer fails opening its directory; operation still returns unchanged.
    ev.ROOT = ev.ROOT / "not-a-directory"
    ev.ROOT.write_text("occupied")
    assert await refresh(job, clip, client) == URL
    assert client.get_media.await_count == 2


@pytest.mark.asyncio
async def test_missing_request_id_uses_asset_evidence_without_fake_ids():
    job, clip = inputs(); clip["current_request_id"] = None
    @ev.delivery_clip
    async def observe(job, clip, client):
        ev.delivery_event("URL_REFRESH", "STARTED")
    await observe(job, clip, None)
    r = records()[0]
    assert r["generation_request_id"] is None and r["attempt_id"] is None
    assert (ev.ROOT / JOB / ("delivery-" + AID + ".jsonl")).is_file()
