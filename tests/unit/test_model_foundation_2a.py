"""Offline contracts for the scoped manual port from upstream b09e783.

Only batch_rpc is faked in integration tests: builders, receipt decoding,
service/API dispatch and operation polling run their real implementations.
No live generation or runtime database is used.
"""
import json
from pathlib import Path

import pytest

from agent.services import flow_batch as fb, omni_flash
from agent.services.flow_client import FlowClient
from agent.sdk.services.operations import _extract_operations
from agent.worker._parsing import _extract_media_id, _extract_output_url
from tests.unit.test_flow_client_batch import (
    client, envelope, PROJECT, MEDIA, OPERATION, VIDEO_URL,
)

LITE = "veo_3_1_i2v_lite"
LOW_PRIORITY = "veo_3_1_i2v_lite_low_priority"
ASPECTS = [("VIDEO_ASPECT_RATIO_PORTRAIT", 1), ("VIDEO_ASPECT_RATIO_LANDSCAPE", 2)]


def decode(freq):
    outer = json.loads(freq)
    assert outer[0][0][0] == "eb1hJf"
    assert outer[0][0][2:] == [None, "generic"]
    return json.loads(outer[0][0][1])


@pytest.mark.parametrize("key", [None, "", "unknown", "veo_3_1_i2v_s_fast",
                                  "veo_3_1_i2v_s_fast_portrait"])
def test_normal_veo_fallback_is_lite(key):
    assert fb.resolve_video_model(key) == LITE
    assert decode(fb.video_request("go", PROJECT, MEDIA))[0][0][1] == LITE


def test_legacy_explicit_low_priority_is_preserved():
    assert fb.resolve_video_model(LOW_PRIORITY) == LOW_PRIORITY
    assert decode(fb.video_request("go", PROJECT, MEDIA, model=LOW_PRIORITY))[0][0][1] == LOW_PRIORITY


def test_normal_configuration_is_lite():
    config = json.loads((Path(__file__).parents[2] / "agent/models.json").read_text())
    assert config["batch_video_models"]["default"] == LITE
    assert LOW_PRIORITY in config["batch_video_models"]["accepted"]
    for mode in ("frame_2_video", "start_end_frame_2_video"):
        assert set(config["video_models"]["PAYGATE_TIER_TWO"][mode].values()) == {LITE}


@pytest.mark.parametrize("tier", ["PAYGATE_TIER_ONE", "PAYGATE_TIER_TWO", "UNKNOWN"])
@pytest.mark.parametrize("aspect,code", ASPECTS)
async def test_veo_submit_uses_lite_for_normal_tiers(client, tier, aspect, code):
    client.responses[fb.RPC_GEN_VIDEO] = {
        "data": envelope(fb.RPC_GEN_VIDEO, [None, 50, [[OPERATION, PROJECT, "scene", None]]])}
    result = await client.generate_video(MEDIA, "go", PROJECT, "scene",
                                         aspect_ratio=aspect, user_paygate_tier=tier)
    assert result["status"] == 200
    assert len(client.calls) == 1
    request = decode(client.calls[0]["freq"])[0][0]
    assert request[1:3] == [LITE, code]


@pytest.mark.parametrize("tier", ["PAYGATE_TIER_ONE", "PAYGATE_TIER_TWO"])
async def test_failed_veo_submit_does_not_retry_low_priority(client, tier):
    client.responses[fb.RPC_GEN_VIDEO] = {"error": "CAPTCHA_FAILED"}
    result = await client.generate_video(MEDIA, "go", PROJECT, "scene", user_paygate_tier=tier)
    assert result["error"]
    assert len(client.calls) == 1
    assert decode(client.calls[0]["freq"])[0][0][1] == LITE
    assert client._operation_projects == {}


@pytest.mark.parametrize("duration", [4, 6, 8, 10])
@pytest.mark.parametrize("aspect,code", ASPECTS)
@pytest.mark.parametrize("resolution", ["720p", "360p"])
def test_omni_audited_full_envelope(monkeypatch, duration, aspect, code, resolution):
    ids = [f"00000000-0000-4000-8000-{i:012d}" for i in (1, 2, 3)]
    sequence = iter(ids)
    monkeypatch.setattr(fb, "_client_uuid", lambda: next(sequence))
    freq = fb.omni_first_frame_request("go", PROJECT, MEDIA, duration_s=duration,
                                      aspect=aspect, resolution=resolution)
    model = f"abra_i2v_{duration}s" + ("_360p" if resolution == "360p" else "")
    # Full independent expected structure from the audited upstream capture.
    request = [[None, None, [[["go"]]]], model, code, None,
               [None, MEDIA, None, None, None, [None, None, 1, 1]],
               [None, None, None, None, ids[0], ids[1]]]
    if resolution == "360p":
        request += [None, None, None, [4]]
    expected = [[request],
                [None, 22, None, None, None, PROJECT, None, None, None, None,
                 ["__CAPTCHA__", 1]], [ids[2], 2]]
    assert decode(freq) == expected


def test_omni_custom_crop_is_preserved():
    crop = [0.1, 0.2, 0.8, 0.9]
    assert decode(fb.omni_first_frame_request("go", PROJECT, MEDIA, crop=crop))[0][0][4][5] == crop


@pytest.mark.parametrize("kwargs", [{"duration_s": 5}, {"resolution": "1080p"},
                                    {"aspect": "SQUARE"}])
def test_omni_invalid_builder_inputs_raise(kwargs):
    with pytest.raises(ValueError):
        fb.omni_first_frame_request("go", PROJECT, MEDIA, **kwargs)


@pytest.fixture
def omni_client(client, monkeypatch):
    monkeypatch.setattr(omni_flash, "USE_BATCH_RPC", True)
    monkeypatch.setattr(omni_flash, "get_flow_client", lambda: client)
    client.responses[fb.RPC_GEN_VIDEO] = {
        "data": envelope(fb.RPC_GEN_VIDEO, [None, 50, [[OPERATION, PROJECT, "scene", None]]])}
    return client


@pytest.mark.parametrize("duration", [4, 6, 8, 10])
@pytest.mark.parametrize("aspect,code", ASPECTS)
async def test_omni_submit_receipt_and_existing_poller(omni_client, duration, aspect, code):
    c = omni_client
    result = await omni_flash.generate_omni_flash_first_frame_video(
        MEDIA, "go", PROJECT, duration_s=duration, aspect_ratio=aspect)
    assert result["status"] == 200 and "error" not in result
    data = result["data"]
    pending = {"operation": {"name": OPERATION}, "status": "MEDIA_GENERATION_STATUS_PENDING"}
    assert data == {"operations": [pending], "model": f"abra_i2v_{duration}s",
                    "duration_s": duration, "resolution": "720p",
                    "flowkitPolling": {"mode": "batch_operation", "project_id": PROJECT,
                                       "operations": [pending]}}
    assert _extract_operations(result) == [pending]
    assert not pending.get("_workflow_mode")
    assert c._operation_projects[OPERATION] == PROJECT
    assert len(c.calls) == 1 and c.calls[0]["captcha"] == fb.CAPTCHA_VIDEO
    request = decode(c.calls[0]["freq"])[0][0]
    assert request[1:3] == [f"abra_i2v_{duration}s", code]
    assert request[4] == [None, MEDIA, None, None, None, [None, None, 1, 1]]
    c.responses[fb.RPC_OPERATION] = {
        "data": envelope(fb.RPC_OPERATION, [None, 50, [[OPERATION, PROJECT, "scene", "CAE", None, None]]])}
    c.responses[fb.RPC_PROJECT_MEDIA] = {
        "data": f'["{OPERATION}",null,null,["t",1,2,null,null,"{MEDIA}"]'}
    c.responses[fb.RPC_MEDIA] = {"data": envelope(fb.RPC_MEDIA, [VIDEO_URL])}
    completed = await c.check_video_status(data["operations"])
    assert completed["data"]["operations"][0]["status"] == "MEDIA_GENERATION_STATUS_SUCCESSFUL"
    assert _extract_media_id(completed, "GENERATE_VIDEO") == MEDIA
    assert _extract_output_url(completed, "GENERATE_VIDEO") == VIDEO_URL
    # Recreate the client with empty caches, as on restart. Restore only the
    # caller's serialized receipt/project, not a new model or a submit call.
    saved = json.loads(json.dumps(data["flowkitPolling"]))
    restarted = FlowClient()
    restarted.batch_rpc = c.batch_rpc
    c.responses[fb.RPC_OPERATION] = {"data": envelope(fb.RPC_OPERATION, [[OPERATION]])}
    again = await restarted.check_video_status(saved["operations"], project_id=saved["project_id"])
    assert _extract_output_url(again, "GENERATE_VIDEO") == VIDEO_URL
    assert len([call for call in c.calls if call["rpcid"] == "eb1hJf"]) == 1
    assert restarted._operation_projects[OPERATION] == PROJECT


@pytest.mark.parametrize("response", [{"error": "CAPTCHA_FAILED"},
                                       {"data": envelope(fb.RPC_GEN_VIDEO, [])}])
async def test_failed_omni_submit_does_not_retry_or_switch_models(omni_client, response):
    c = omni_client
    c.responses[fb.RPC_GEN_VIDEO] = response
    result = await omni_flash.generate_omni_flash_first_frame_video(MEDIA, "go", PROJECT)
    assert result["status"] == 502 and result["error"]
    assert c._operation_projects == {}
    assert len(c.calls) == 1
    assert decode(c.calls[0]["freq"])[0][0][1] == "abra_i2v_8s"


@pytest.mark.parametrize("kwargs", [{"duration_s": 5}, {"aspect_ratio": "SQUARE"},
                                    {"start_image_media_id": ""}])
async def test_invalid_service_inputs_never_submit(omni_client, kwargs):
    args = dict(start_image_media_id=MEDIA, prompt="go", project_id=PROJECT)
    args.update(kwargs)
    with pytest.raises(ValueError):
        await omni_flash.generate_omni_flash_first_frame_video(**args)
    assert omni_client.calls == []


async def test_existing_api_dispatches_omni_and_polls_operation(omni_client, monkeypatch):
    from agent.api import flow
    c = omni_client
    c._extensions[object()] = {}
    monkeypatch.setattr(flow, "get_flow_client", lambda: c)
    data = await flow.generate_video(flow.GenerateVideoRequest(
        start_image_media_id=MEDIA, prompt="go", project_id=PROJECT,
        model_family="omni_flash", duration_s=8, scene_id="scene"))
    assert data["model"] == "abra_i2v_8s"
    c.responses[fb.RPC_OPERATION] = {
        "data": envelope(fb.RPC_OPERATION, [None, 50, [[OPERATION, PROJECT, "scene", None]]])}
    status = await flow.check_status(flow.CheckStatusRequest(operations=data["operations"]))
    assert status["operations"][0]["operation"]["name"] == OPERATION
    assert status["operations"][0]["status"] == "MEDIA_GENERATION_STATUS_PENDING"
    assert [call["rpcid"] for call in c.calls] == [fb.RPC_GEN_VIDEO, fb.RPC_OPERATION]
