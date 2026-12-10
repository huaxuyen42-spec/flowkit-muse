"""Offline polling regression: real parsing/routing context, fake transport only."""
import json

import pytest

from agent.services import flow_batch as fb
from agent.services.flow_client import FlowClient
from agent.services.flow_target import current_target, target_scope

PROJECT = "11111111-2222-3333-4444-555555555555"
OP = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
OLD = "12345678-1234-1234-1234-1234567890ab"
NEW = "22345678-1234-1234-1234-1234567890ab"
OTHER = "bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee"
TARGET = dict(project_id=PROJECT, account_path="/u/1", tab_id=123,
              connection_id="cccccccc-bbbb-cccc-dddd-eeeeeeeeeeee")


def response(rpc, payload=None, error=None):
    row = ["wrb.fr", rpc, json.dumps(payload)]
    if error is not None:
        row = ["wrb.fr", rpc, None, None, None, error]
    chunk = json.dumps([row])
    return {"status": 200, "data": ")]}'\n" + str(len(chunk)) + "\n" + chunk}


@pytest.fixture
def harness(monkeypatch):
    import agent.services.flow_client as module
    monkeypatch.setattr(module, "USE_BATCH_RPC", True)
    client = FlowClient()
    client._operation_media.update({OP: OLD, OTHER: NEW})
    client._remember_operation(OP, PROJECT)
    calls = []
    replies = []

    async def send(method, params, timeout=300, **kwargs):
        assert method == "batch_rpc"
        assert current_target.get() == TARGET
        assert "captchaAction" not in params
        # Any upload/generation or extra RPC immediately fails the test.
        assert replies, "Unexpected RPC / unbounded polling"
        rpc, result = replies.pop(0)
        assert params["rpcid"] == rpc
        calls.append((params.copy(), timeout))
        if rpc == fb.RPC_PROJECT_MEDIA:
            assert params["match"] == OP
            assert params["freq"] == fb.project_media_request(PROJECT)
        return result

    monkeypatch.setattr(client, "_send", send)
    return client, replies, calls


async def poll(client):
    with target_scope(TARGET):
        result = await client.check_video_status([{"name": OP}], project_id=PROJECT)
    assert current_target.get() is None
    return result["data"]["operations"][0]


def listing(media):
    return {"data": f'["{OP}",null,null,["t",1,2,null,null,"{media}"]' if media else ""}


async def test_refresh_then_complete_without_generation(harness):
    client, replies, calls = harness
    replies.extend([(fb.RPC_MEDIA, response(fb.RPC_MEDIA, error=[5])),
                    (fb.RPC_PROJECT_MEDIA, listing(NEW)),
                    (fb.RPC_MEDIA, response(fb.RPC_MEDIA, [f"https://flow-content.google/video/{NEW}"]))])
    assert (await poll(client))["status"] == "MEDIA_GENERATION_STATUS_PENDING"
    assert len(calls) == 2  # No immediate recursive read after refresh.
    assert client._operation_media == {OP: NEW, OTHER: NEW}
    result = await poll(client)
    assert result["status"] == "MEDIA_GENERATION_STATUS_SUCCESSFUL"
    assert result["operation"]["metadata"]["video"]["mediaId"] == NEW
    assert calls[0][0]["freq"] == fb.media_request(OLD)
    assert calls[2][0]["freq"] == fb.media_request(NEW)
    assert [timeout for _, timeout in calls] == [60, 120, 60]
    assert not replies


@pytest.mark.parametrize("media", [None, OLD])
async def test_missing_or_still_stale_listing_leaves_pending_uncached(harness, media):
    client, replies, calls = harness
    replies.extend([(fb.RPC_MEDIA, response(fb.RPC_MEDIA, error=[5])),
                    (fb.RPC_PROJECT_MEDIA, listing(media))])
    assert (await poll(client))["status"] == "MEDIA_GENERATION_STATUS_PENDING"
    assert client._operation_media == {OTHER: NEW}
    assert len(calls) == 2 and not replies


@pytest.mark.parametrize("detail", [[7], ["5"], [5.0], [], {"code": 5}])
async def test_only_exact_numeric_code_five_invalidates(harness, detail):
    client, replies, calls = harness
    replies.append((fb.RPC_MEDIA, response(fb.RPC_MEDIA, error=detail)))
    assert (await poll(client))["status"] == "MEDIA_GENERATION_STATUS_PENDING"
    assert client._operation_media == {OP: OLD, OTHER: NEW}
    assert len(calls) == 1 and not replies


async def test_listing_transport_failure_does_not_restore_stale_cache(harness):
    client, replies, calls = harness
    replies.extend([(fb.RPC_MEDIA, response(fb.RPC_MEDIA, error=[5])),
                    (fb.RPC_PROJECT_MEDIA, {"error": "FLOW_TARGET_TAB_MISMATCH"})])
    result = await poll(client)
    assert result["status"] == "MEDIA_GENERATION_STATUS_PENDING"
    assert "FLOW_TARGET_TAB_MISMATCH" in result["complaint"]
    assert client._operation_media == {OTHER: NEW}
    assert len(calls) == 2 and not replies


async def test_poster_without_video_does_not_invalidate(harness):
    client, replies, calls = harness
    replies.append((fb.RPC_MEDIA, response(fb.RPC_MEDIA, [f"https://flow-content.google/image/{OLD}"])))
    assert (await poll(client))["status"] == "MEDIA_GENERATION_STATUS_PENDING"
    assert client._operation_media == {OP: OLD, OTHER: NEW}
    assert len(calls) == 1 and not replies


async def test_replacement_also_missing_is_bounded_to_one_refresh_per_poll(harness):
    client, replies, calls = harness
    replies.extend([(fb.RPC_MEDIA, response(fb.RPC_MEDIA, error=[5])),
                    (fb.RPC_PROJECT_MEDIA, listing(NEW)),
                    (fb.RPC_MEDIA, response(fb.RPC_MEDIA, error=[5])),
                    (fb.RPC_PROJECT_MEDIA, listing(None))])
    assert (await poll(client))["status"] == "MEDIA_GENERATION_STATUS_PENDING"
    assert len(calls) == 2
    assert (await poll(client))["status"] == "MEDIA_GENERATION_STATUS_PENDING"
    assert len(calls) == 4 and not replies
    assert client._operation_media == {OTHER: NEW}
