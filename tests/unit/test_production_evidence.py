"""Offline evidence tests. All transports are canned; real sockets are forbidden."""
import asyncio
import json
import socket
import subprocess
import sys
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from agent.services import production_evidence as ev
from agent.services import flow_batch as fb
from agent.services.flow_client import FlowClient

JOB = "11111111-1111-4111-8111-111111111111"
REQ = "22222222-2222-4222-8222-222222222222"
ATT = "33333333-3333-4333-8333-333333333333"
OP = "44444444-4444-4444-8444-444444444444"
MID = "55555555-5555-4555-8555-555555555555"
PROJECT = "66666666-6666-4666-8666-666666666666"
CTX = dict(job_id=JOB, generation_request_id=REQ, attempt_id=ATT, operation_id=None)


def envelope(rpc, value):
    return json.dumps([["wrb.fr", rpc, json.dumps(value)]])


@pytest.fixture(autouse=True)
async def offline(monkeypatch, tmp_path):
    monkeypatch.setattr(ev, "ROOT", tmp_path / "evidence")
    def forbidden(*args, **kwargs):
        raise AssertionError("Network forbidden in evidence tests")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    token = ev._context.set(None)
    yield
    ev._context.reset(token)


def rows():
    return [json.loads(line) for p in ev.ROOT.rglob("*.jsonl") for line in p.read_text().splitlines()]


@pytest.mark.asyncio
async def test_durable_rpc_receipts_sanitized_and_transport_result_unchanged(monkeypatch):
    client = FlowClient()
    signed = f"https://flow-content.google/video/{MID}?token=URL_SECRET#FRAGMENT_SECRET"
    response = {"status": 200, "data": envelope("eb1hJf", [None, 50, [[OP, PROJECT, None, 1]],
        {"cookie": "COOKIE_SECRET", "at": "AT_SECRET", "captcha": "CAPTCHA_SECRET", "authorization": "AUTH_SECRET"},
        "RAW_CREDENTIAL_SECRET", signed])}
    send = AsyncMock(return_value=response)
    monkeypatch.setattr(client, "_send", send)
    fsync = ev.os.fsync
    synced = []
    monkeypatch.setattr(ev.os, "fsync", lambda fd: (synced.append(fd), fsync(fd)))
    token = ev._context.set(dict(CTX))
    freq = fb.video_request("PROMPT_SECRET", PROJECT, MID, model="veo_3_1_i2v_lite")
    result = await client.batch_rpc("eb1hJf", freq, "VIDEO_GENERATION")
    ev._context.reset(token)
    assert result is response
    send.assert_awaited_once_with("batch_rpc", {"rpcid": "eb1hJf", "freq": freq, "captchaAction": "VIDEO_GENERATION"}, timeout=300)
    recorded = rows()
    receipt = recorded[-1]
    assert receipt["operation_id"] == OP
    assert receipt["http_status"] == 200
    assert receipt["application_status"] == 1
    assert receipt["submitted_model"] == "veo_3_1_i2v_lite"
    assert receipt["classification"] == "OPERATION_RECEIPT"
    assert receipt["job_id"] == JOB and receipt["attempt_id"] == ATT
    assert len(synced) == 2
    text = json.dumps(recorded)
    for secret in ("COOKIE_SECRET", "AT_SECRET", "CAPTCHA_SECRET", "AUTH_SECRET",
                   "RAW_CREDENTIAL_SECRET", "URL_SECRET", "FRAGMENT_SECRET", "PROMPT_SECRET"):
        assert secret not in text
    path = ev.ROOT / JOB / (REQ + ".jsonl")
    # A new Python process can read already-fsynced evidence, with no agent/DB.
    code = "import pathlib,json,sys;print(len([json.loads(x) for x in pathlib.Path(sys.argv[1]).read_text().splitlines()]))"
    assert subprocess.check_output([sys.executable, "-B", "-c", code, str(path)], text=True).strip() == "2"
    ev._context.set(dict(CTX))
    await client.batch_rpc("eb1hJf", freq)
    assert len(rows()) == 4  # Append, never overwrite prior receipts.


@pytest.mark.asyncio
async def test_real_video_adapter_progression_and_safe_output_url(monkeypatch):
    client = FlowClient()
    raw_listing = json.dumps([OP, None, None, ["title", [1, 2], None, None, MID]], separators=(",", ":"))
    responses = {
        "eb1hJf": {"status": 200, "data": envelope("eb1hJf", [None, 50, [[OP, PROJECT, None, 1]]])},
        "jwpduf": {"status": 200, "data": envelope("jwpduf", [None, 50, [[OP, PROJECT, None, 3]]])},
        "Zzl0ze": {"status": 200, "data": raw_listing, "matched": True},
        "as29s": {"status": 200, "data": envelope("as29s", [f"https://flow-content.google/video/{MID}?sig=PRIVATE_SIGNATURE"])},
    }
    calls = []
    async def send(method, params, timeout=300):
        calls.append(params["rpcid"])
        return responses[params["rpcid"]]
    monkeypatch.setattr(client, "_send", send)
    ev._context.set(dict(CTX))
    result = await client.generate_video(MID, "go", PROJECT, "test-scene", video_model_key="veo_3_1_i2v_lite")
    assert result["data"]["operations"][0]["operation"]["name"] == OP
    # Force the normal scheduled listing round without extra network calls.
    client._operation_polls[OP] = 2
    status = await client.check_video_status(result["data"]["operations"], project_id=PROJECT)
    assert status["data"]["operations"][0]["status"] == "MEDIA_GENERATION_STATUS_SUCCESSFUL"
    assert calls == ["eb1hJf", "jwpduf", "Zzl0ze", "as29s"]
    receipts = [r for r in rows() if r["event"] == "rpc_result"]
    assert [r["rpc"] for r in receipts] == calls
    assert all(r["operation_id"] == OP for r in receipts)
    media = receipts[-1]
    assert media["media_id"] == MID
    assert media["output_url"] == f"https://flow-content.google/video/{MID}"
    assert "PRIVATE_SIGNATURE" not in json.dumps(rows())
    assert rows()[-1]["classification"] == "MEDIA_GENERATION_STATUS_SUCCESSFUL"
    # Compare actual adapter behavior with diagnostics disabled.
    ev._context.set(None)
    other = FlowClient()
    monkeypatch.setattr(other, "_send", send)
    baseline = await other.generate_video(MID, "go", PROJECT, "test-scene", video_model_key="veo_3_1_i2v_lite")
    other._operation_polls[OP] = 2
    baseline_status = await other.check_video_status(baseline["data"]["operations"], project_id=PROJECT)
    assert baseline == result and baseline_status == status
    assert calls[4:] == calls[:4]


@pytest.mark.asyncio
@pytest.mark.parametrize("response,classification", [
    ({"status": 200, "data": json.dumps([["wrb.fr", "eb1hJf", None, None, None, [7]], ["PUBLIC_ERROR_UNUSUAL_ACTIVITY", "SECRET"]])}, "RPC_APPLICATION_ERROR"),
    ({"status": 200, "data": "broken response CAPTCHA_SECRET"}, "PARSE_UNRESOLVED"),
    ({"status": 502, "error": "AUTH_SECRET"}, "TRANSPORT_ERROR"),
])
async def test_rejections_and_unparseable_receipts_do_not_change_results(monkeypatch, response, classification):
    ev._context.set(dict(CTX))
    client = FlowClient()
    monkeypatch.setattr(client, "_send", AsyncMock(return_value=response))
    assert await client.batch_rpc("eb1hJf", fb.video_request("go", PROJECT, MID)) is response
    assert rows()[-1]["classification"] == classification
    assert "SECRET" not in json.dumps(rows())


@pytest.mark.asyncio
async def test_nonproduction_and_unrelated_rpcs_write_nothing(monkeypatch):
    client = FlowClient()
    monkeypatch.setattr(client, "_send", AsyncMock(return_value={"status": 200, "data": ""}))
    await client.batch_rpc("eb1hJf", "unused")
    ev._context.set(dict(CTX))
    await client.batch_rpc("ogiZ0b", "unused")
    assert rows() == []


@pytest.mark.asyncio
async def test_logging_io_failure_does_not_change_send_or_raise(monkeypatch, tmp_path):
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("existing")
    monkeypatch.setattr(ev, "ROOT", blocked)
    ev._context.set(dict(CTX))
    client = FlowClient()
    response = {"status": 200, "data": "malformed"}
    monkeypatch.setattr(client, "_send", AsyncMock(return_value=response))
    assert await client.batch_rpc("eb1hJf", "unused") is response
    client._send.assert_awaited_once()
    assert blocked.read_text() == "existing"


@pytest.mark.asyncio
async def test_snapshot_is_read_only_and_does_not_initialize_runtime_db(monkeypatch, tmp_path):
    from agent.db import schema
    monkeypatch.setattr(schema, "_db_connection", None)
    assert await ev.snapshot(REQ) is None
    async with aiosqlite.connect(tmp_path / "test.db") as db:
        db.row_factory = aiosqlite.Row
        await db.executescript("""
            CREATE TABLE request(id,type,request_id,status,error_message,media_id,output_url);
            CREATE TABLE production_attempt(id,job_id,request_id,stage);
        """)
        await db.execute("INSERT INTO request VALUES (?,?,?,?,?,?,?)", (REQ, "GENERATE_VIDEO", OP, "PROCESSING", None, None, None))
        await db.execute("INSERT INTO production_attempt VALUES (?,?,?,?)", (ATT, JOB, REQ, "GENERATING_CLIPS"))
        await db.commit()
        await db.execute("PRAGMA query_only=ON")
        monkeypatch.setattr(schema, "_db_connection", db)
        changes = db.total_changes
        assert (await ev.snapshot(REQ))["operation_id"] == OP
        assert db.total_changes == changes


@pytest.mark.asyncio
@pytest.mark.parametrize("status,error,classification", [
    ("COMPLETED", None, "COMPLETED"), ("FAILED", "PRODUCTION_OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN"),
    ("PENDING", "PRODUCTION_POLL_WAIT", "VERIFYING_EXISTING_OPERATION"), ("FAILED", "rejected SECRET", "FAILED"),
])
async def test_worker_records_actual_persisted_classification_and_resets_context(monkeypatch, status, error, classification):
    state = {**CTX, "status": status, "error_message": error, "operation_id": OP}
    monkeypatch.setattr(ev, "snapshot", AsyncMock(return_value=state))
    returned = object()
    @ev.production_video
    async def worker(req):
        assert ev._context.get()["job_id"] == JOB
        return returned
    assert await worker({"id": REQ, "type": "GENERATE_VIDEO"}) is returned
    assert rows()[-1]["classification"] == classification
    assert rows()[-1]["operation_id"] == OP
    assert "SECRET" not in json.dumps(rows())
    assert ev._context.get() is None


@pytest.mark.asyncio
async def test_concurrent_jobs_and_cancellation_do_not_leak_context(monkeypatch):
    job2 = "77777777-7777-4777-8777-777777777777"
    req2 = "88888888-8888-4888-8888-888888888888"
    async def snapshot(rid):
        return {**CTX, "job_id": JOB if rid == REQ else job2, "generation_request_id": rid, "status": "PROCESSING"}
    monkeypatch.setattr(ev, "snapshot", snapshot)
    @ev.production_video
    async def worker(req):
        await asyncio.sleep(0)
        ev.write("checkpoint", classification="OBSERVED")
        if req["id"] == req2:
            raise asyncio.CancelledError()
        return "ok"
    result = await asyncio.gather(worker({"id": REQ, "type": "GENERATE_VIDEO"}),
                                  worker({"id": req2, "type": "GENERATE_VIDEO"}), return_exceptions=True)
    assert result[0] == "ok" and isinstance(result[1], asyncio.CancelledError)
    assert ev._context.get() is None
    assert all(r["job_id"] == (JOB if r["generation_request_id"] == REQ else job2) for r in rows())

@pytest.mark.asyncio
async def test_operation_complaint_retained_without_free_form_secret(monkeypatch):
    client = FlowClient()
    detail = [None] * 8 + [[4, [None, "Video generation under high demand SECRET_COOKIE"], []]]
    reply = {"status": 200, "data": envelope("jwpduf", [None, 50, [[OP, PROJECT, None, 4, None, detail]]])}
    monkeypatch.setattr(client, "_send", AsyncMock(return_value=reply))
    ev._context.set(dict(CTX))
    assert await client.batch_rpc("jwpduf", fb.operation_request(OP)) is reply
    record = rows()[-1]
    assert record["operation_error_present"] is True
    assert record["application_status"] == 4
    assert record["application_error_category"] == "HIGH_DEMAND"
    assert record["returned_operation_id"] == OP
    assert "SECRET_COOKIE" not in json.dumps(rows())


@pytest.mark.asyncio
async def test_rpc_exception_unchanged_and_recorded(monkeypatch):
    client = FlowClient()
    failure = RuntimeError("AUTH_SECRET")
    monkeypatch.setattr(client, "_send", AsyncMock(side_effect=failure))
    ev._context.set(dict(CTX))
    with pytest.raises(RuntimeError) as error:
        await client.batch_rpc("jwpduf", fb.operation_request(OP))
    assert error.value is failure
    assert rows()[-1]["classification"] == "RPC_EXCEPTION_OR_CANCELLED"
    assert "AUTH_SECRET" not in json.dumps(rows())
