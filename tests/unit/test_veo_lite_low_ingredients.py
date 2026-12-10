"""Veo 3.1 Lite Low Ingredients 8s lane (captured 2026-12-07 from Flow web).

Sanitized capture + disposable SQLite + fake transport only; no live Flow.
"""
import copy
import json
from pathlib import Path
from uuid import uuid4

import pytest

from agent.db import crud, production_workflow as workflow
from agent.sdk.services import operations
from agent.services import flow_batch as fb, live_dispatch_safety as gate
from agent.services.flow_target import target_scope
from agent.worker import processor
from tests.unit.test_flow_client_batch import MEDIA, OPERATION, PROJECT, envelope
from tests.unit.test_production_model_execution import wire  # noqa: F401
from tests.unit.test_production_input import PROJECT_ID, client, database, plan  # noqa: F401
from tests.unit.test_production_phased import (  # noqa: F401
    phased, materialized, generate_all_images, all_requests,
)

MODEL8 = fb.VEO_LITE_LOW_INGREDIENTS_MODEL
FIXTURE = Path(__file__).parents[1] / 'fixtures/veo-lite-low-ingredients-8s.sanitized.json'


def decode(freq):
    return json.loads(json.loads(freq)[0][0][1])


def test_key_is_the_captured_web_key_and_10s_is_unchanged():
    assert MODEL8 == 'veo_3_1_r2v_lite_low_priority'
    assert fb.INGREDIENTS_MODELS == {fb.OMNI_INGREDIENTS_MODEL, MODEL8}
    assert decode(fb.omni_ingredients_request('go', PROJECT, MEDIA))[2][1] == 1
    assert decode(fb.omni_ingredients_request('go', PROJECT, MEDIA))[0][0][2] == fb.OMNI_INGREDIENTS_MODEL


def test_builder_exact_sanitized_8s_capture(monkeypatch):
    captured = json.loads(FIXTURE.read_text(encoding='utf-8'))
    inner = json.loads(captured[0][0][1])
    item = inner[0][0]
    nonces = iter([item[5][4], item[5][5], inner[2][0]])
    monkeypatch.setattr(fb, '_client_uuid', lambda: next(nonces))
    actual = json.loads(fb.omni_ingredients_request(
        item[0][2][0][0][0], inner[1][5], item[1][0][1], item[1][1][1], model=MODEL8))
    assert actual == captured


def test_builder_refuses_an_unknown_ingredients_key():
    with pytest.raises(ValueError):
        fb.omni_ingredients_request('go', PROJECT, MEDIA, model='macaron_cookie_r2v_8s')


def test_gate_accepts_8s_with_one_or_two_ingredients():
    for ref in (None, str(uuid4())):
        inner = decode(fb.omni_ingredients_request('go', PROJECT, MEDIA, ref, model=MODEL8))
        assert gate.generation_payload(fb.RPC_GEN_VIDEO_INGREDIENTS, inner, PROJECT) == 'VIDEO'


@pytest.mark.parametrize('change', ['control', 'aspect', 'third_ref', 'swap_model', 'reserved'])
def test_gate_rejects_8s_layouts_that_differ_from_capture(change):
    inner = decode(fb.omni_ingredients_request('go', PROJECT, MEDIA, str(uuid4()), model=MODEL8))
    item = inner[0][0]
    if change == 'control': inner[2][1] = 1
    elif change == 'aspect': item[3] = 2
    elif change == 'third_ref': item[1].append([None, str(uuid4())])
    elif change == 'swap_model': item[2] = fb.OMNI_INGREDIENTS_MODEL  # 10s gate stays one-ingredient
    else: item[5][0] = 'unexpected'
    with pytest.raises((RuntimeError, ValueError)):
        gate.generation_payload(fb.RPC_GEN_VIDEO_INGREDIENTS, inner, PROJECT)


async def test_transport_sends_the_8s_key_and_refuses_unknown_keys(wire):
    wire.responses[fb.RPC_GEN_VIDEO_INGREDIENTS] = {'data': envelope(
        fb.RPC_GEN_VIDEO_INGREDIENTS, [None, 50, [[OPERATION, PROJECT, 'scene', None]]])}
    target = dict(project_id=PROJECT, account_path='/u/0', tab_id=1, connection_id=str(uuid4()))
    ref = str(uuid4())
    with target_scope(target):
        bad = await wire.generate_video_ingredients(MEDIA, 'go', PROJECT, video_model_key='macaron_cookie_r2v_8s')
        assert 'error' in bad and wire.calls == []
        result = await wire.generate_video_ingredients(MEDIA, 'go', PROJECT, ref_media_id=ref,
                                                       video_model_key=MODEL8)
    assert result['data']['operations'][0]['operation']['name'] == OPERATION
    sent = decode(wire.calls[0]['freq'])
    assert sent[0][0][2] == MODEL8 and sent[0][0][1] == [[None, MEDIA], [None, ref]] and sent[2][1] == 2
    assert wire.calls[0]['captcha'] == fb.CAPTCHA_VIDEO


def _binding():
    return dict(project_id=PROJECT_ID, account_path='/u/0', tab_id=1, connection_id=str(uuid4()))


async def test_api_accepts_8s_only_for_phased_portrait_with_binding(client):
    ok = await client.post('/api/production/input-batches', json=plan(
        review_mode='PHASED', orientation='VERTICAL', video_model_key=MODEL8, flow_target=_binding()),
        headers={'Idempotency-Key': str(uuid4())})
    assert ok.status_code == 201, ok.text
    assert ok.json()['video_model_key'] == MODEL8
    for changes in ({'orientation': 'HORIZONTAL'}, {'review_mode': 'AUTO'}, {'flow_target': None}):
        values = plan(review_mode='PHASED', orientation='VERTICAL', video_model_key=MODEL8, flow_target=_binding())
        values.update(changes)
        bad = await client.post('/api/production/input-batches', json=values,
                                headers={'Idempotency-Key': str(uuid4())})
        assert bad.status_code == 422, (changes, bad.text)
    direct = await client.post('/api/production/jobs', json=dict(name='direct', flowkit_project_id=PROJECT_ID,
        image_prompt='go', clips=[dict(position=1, prompt='go')], video_model_key=MODEL8))
    assert direct.status_code == 422, direct.text


async def test_guessed_8s_key_stays_disabled(client):
    values = plan(review_mode='PHASED', orientation='VERTICAL', video_model_key='macaron_cookie_r2v_8s',
                  flow_target=_binding())
    bad = await client.post('/api/production/input-batches', json=values, headers={'Idempotency-Key': str(uuid4())})
    assert bad.status_code == 422


async def test_worker_routes_8s_through_ingredients_with_both_images(phased, monkeypatch):
    client, flow, runner = phased
    batch = await materialized(client, 1, orientation='VERTICAL', flow_target=flow.tabs[0]['binding'],
                               video_model_key=MODEL8)
    assert batch['video_model_key'] == MODEL8
    await generate_all_images(runner, batch)
    await client.post(f"/api/production/input-batches/{batch['id']}/phased/continue-clips")
    await runner.tick()
    reqs = [r for r in await all_requests(batch['jobs']) if r['type'] == 'GENERATE_VIDEO']
    assert reqs and all(r['video_model_key'] == MODEL8 and r['source_media_id'] for r in reqs)
    assert await workflow.video_model_for_request(reqs[0]['id']) == MODEL8
    calls = []

    async def submit(**kwargs):
        calls.append(kwargs)
        return {'data': {'operations': [{'operation': {'name': str(uuid4())},
                                         'status': 'MEDIA_GENERATION_STATUS_PENDING'}]}}

    async def poll(client, pending, **kwargs):
        for op in pending:
            op['status'] = 'MEDIA_GENERATION_STATUS_SUCCESSFUL'
        return {'data': {'operations': pending}}

    monkeypatch.setattr(flow, 'generate_video_ingredients', submit, raising=False)
    monkeypatch.setattr(operations, '_poll_operations', poll)
    await processor._process_one(await crud.get_request(reqs[0]['id']))
    assert len(calls) == 1
    assert calls[0]['video_model_key'] == MODEL8
    assert calls[0]['source_media_id'] == reqs[0]['source_media_id']
    assert calls[0]['ref_media_id'] and calls[0]['ref_media_id'] != calls[0]['source_media_id']
    assert flow.videos == []  # never routed to the I2V path


async def test_8s_request_cannot_fall_back_to_i2v(phased):
    client, flow, runner = phased
    batch = await materialized(client, 1, orientation='VERTICAL', flow_target=flow.tabs[0]['binding'],
                               video_model_key=MODEL8)
    await generate_all_images(runner, batch)
    await client.post(f"/api/production/input-batches/{batch['id']}/phased/continue-clips")
    await runner.tick()
    req = next(r for r in await all_requests(batch['jobs']) if r['type'] == 'GENERATE_VIDEO')
    assert 'fall back' in (await processor._dispatch(copy.deepcopy(req), 'VERTICAL'))['error']
    req['source_media_id'] = None
    result = await processor._dispatch(req, 'VERTICAL', video_model_key=MODEL8)
    assert 'snapshot' in result['error'] and flow.videos == []
