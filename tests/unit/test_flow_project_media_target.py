"""Read-only routing through real FlowClient with offline Extension sockets."""
import json
import sqlite3

import aiosqlite
import httpx
import pytest
from fastapi import FastAPI

from agent.api import flow as api
from agent.services import flow_batch as fb
from agent.services.flow_target import current_target
from tests.unit.test_flow_target import bridge, TARGET, CONNECTION, OTHER


@pytest.fixture
async def routed(monkeypatch):
    flow, other, selected = await bridge(monkeypatch)
    original_send = selected.send
    selected.rpc_error = None
    selected.validation_result = None
    flow._extensions[selected]['project_media_validation'] = True
    selected.stale_after_listing = False

    async def send(raw):
        message = json.loads(raw)
        if message['method'] == 'list_flow_tabs':
            selected.result = {'tabs': [{'binding': dict(TARGET)}]}
            await original_send(raw)
            if selected.stale_after_listing:
                flow.clear_extension(selected)
        else:
            selected.result = ({'error': selected.rpc_error} if selected.rpc_error
                               else selected.validation_result or {'status': 200, 'data': 'listing-window'})
            await original_send(raw)

    selected.send = send
    other.result = {'tabs': []}
    monkeypatch.setattr(api, 'get_flow_client', lambda: flow)

    def no_db(*args, **kwargs):
        raise AssertionError('Read-only endpoint must not open a database')

    monkeypatch.setattr(sqlite3, 'connect', no_db)
    monkeypatch.setattr(aiosqlite, 'connect', no_db)
    app = FastAPI()
    app.include_router(api.router, prefix='/api')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        yield client, flow, other, selected
    assert current_target.get() is None


def url(project=TARGET['project_id']):
    return f'/api/flow/project-media/{project}'


def params(**changes):
    return dict(match='operation-id', connection_id=CONNECTION, tab_id=TARGET['tab_id'], **changes)


async def test_target_sends_exact_read_rpc_and_restores_generation_upload_context(routed):
    client, flow, other, selected = routed
    response = await client.get(url(), params=params())
    assert response.status_code == 200, response.text
    assert response.json() == dict(project_id=TARGET['project_id'], match='operation-id',
                                   status=200, data='listing-window')
    assert all(x['method'] == 'list_flow_tabs' for x in other.sent)
    rpc = selected.sent[-1]
    assert rpc['method'] == 'batch_rpc'
    assert rpc['params'] == dict(rpcid=fb.RPC_PROJECT_MEDIA,
                                 freq=fb.project_media_request(TARGET['project_id']),
                                 match='operation-id', flowTarget=TARGET)
    # Probe unchanged transport envelopes, never call real generation/upload.
    for rpcid in (fb.RPC_GEN_VIDEO, fb.RPC_UPLOAD_IMAGE):
        counts = len(other.sent), len(selected.sent)
        await flow.batch_rpc(rpcid, 'offline-envelope')
        messages = other.sent[counts[0]:] + selected.sent[counts[1]:]
        assert len(messages) == 1
        assert messages[0]['params'] == dict(rpcid=rpcid, freq='offline-envelope')
        assert current_target.get() is None


@pytest.mark.parametrize('change', ['project', 'connection', 'tab'])
async def test_wrong_project_or_stale_target_rejected_before_rpc(routed, change):
    client, _, other, selected = routed
    query = params()
    project = TARGET['project_id']
    if change == 'project':
        project = OTHER
    elif change == 'connection':
        query['connection_id'] = OTHER
    else:
        query['tab_id'] += 1
    response = await client.get(url(project), params=query)
    assert response.status_code == 409
    assert all(x['method'] == 'list_flow_tabs' for x in other.sent + selected.sent)


@pytest.mark.parametrize('failure', ['NO_AT_TOKEN', 'FLOW_TARGET_TAB_MISMATCH', 'disconnected'])
async def test_stale_after_validation_or_rpc_error_never_falls_back(routed, failure):
    client, _, other, selected = routed
    selected.rpc_error = failure
    selected.stale_after_listing = failure == 'disconnected'
    response = await client.get(url(), params=params())
    assert response.status_code == 502
    assert response.json()['detail'] == ('FLOW_TARGET_CONNECTION_MISMATCH'
                                        if failure == 'disconnected' else failure)
    assert all(x['method'] == 'list_flow_tabs' for x in other.sent)
    assert sum(x['method'] == 'batch_rpc' for x in selected.sent) == (failure != 'disconnected')


async def test_legacy_endpoint_does_not_discover_or_bind(routed):
    client, _, other, selected = routed
    other.result = {'status': 200, 'data': 'legacy-window'}
    response = await client.get(url(), params={'match': 'operation-id'})
    assert response.status_code == 200 and response.json()['data'] == 'legacy-window'
    assert selected.sent == []
    assert len(other.sent) == 1
    assert other.sent[0]['params'] == dict(rpcid=fb.RPC_PROJECT_MEDIA,
                                          freq=fb.project_media_request(TARGET['project_id']),
                                          match='operation-id')


async def test_validation_opt_in_sends_flag_and_returns_only_metadata(routed):
    client, _, other, selected = routed
    summary = dict(google_http_status=200, rpc_id='Zzl0ze', outcome='success', reason='validated')
    selected.validation_result = dict(validation={**summary, 'secret': 'synthetic-private'}, data='synthetic-private')
    response = await client.get(url(), params={**params(), 'validation_only': True})
    assert response.json() == summary
    assert selected.sent[-1]['params']['validationOnly'] is True
    assert all(x['method'] == 'list_flow_tabs' for x in other.sent)


@pytest.mark.parametrize('result', [
    {'data': 'synthetic-private-old-extension'},
    {'error': 'synthetic-private-error'},
    {'validation': {'google_http_status': 200, 'rpc_id': 'wrong', 'outcome': 'success', 'reason': 'validated'}},
    {'validation': {'google_http_status': 200, 'rpc_id': 'Zzl0ze', 'outcome': 'success', 'reason': 'synthetic-private'}},
    {'validation': {'google_http_status': 403, 'rpc_id': 'Zzl0ze', 'outcome': 'success', 'reason': 'validated'}},
])
async def test_validation_missing_or_invalid_metadata_never_exposes_raw_result(routed, result):
    client, _, _, selected = routed
    selected.validation_result = result
    response = await client.get(url(), params={**params(), 'validation_only': True})
    assert response.json() == dict(google_http_status=None, rpc_id='Zzl0ze', outcome='unknown', reason='invalid_metadata')
    assert 'synthetic-private' not in response.text


async def test_explicit_validation_off_preserves_existing_envelope(routed):
    client, _, _, selected = routed
    response = await client.get(url(), params={**params(), 'validation_only': False})
    assert response.json()['data'] == 'listing-window'
    assert 'validationOnly' not in selected.sent[-1]['params']


async def test_validation_old_extension_stops_before_rpc(routed):
    client, flow, _, selected = routed
    flow._extensions[selected].pop('project_media_validation')
    response = await client.get(url(), params={**params(), 'validation_only': True})
    assert response.json()['outcome'] == 'unknown'
    assert all(x['method'] == 'list_flow_tabs' for x in selected.sent)


async def test_validation_requires_explicit_binding(routed):
    client, _, other, selected = routed
    response = await client.get(url(), params={'match': 'Zzl0ze', 'validation_only': True})
    assert response.status_code == 422
    assert other.sent == selected.sent == []


@pytest.mark.parametrize('outcome,reason,status', [
    ('error', 'rpc_error', 200), ('error', 'http_error', 403),
    ('unknown', 'invalid_response', 200), ('unknown', 'transport_error', None),
])
async def test_validation_preserves_safe_failure_metadata(routed, outcome, reason, status):
    client, _, _, selected = routed
    summary = dict(google_http_status=status, rpc_id='Zzl0ze', outcome=outcome, reason=reason)
    selected.validation_result = {'validation': summary}
    response = await client.get(url(), params={**params(), 'validation_only': True})
    assert response.json() == summary


async def test_validation_capability_is_negotiated_and_not_assumed(routed):
    _, flow, _, selected = routed
    for version, expected in [(None, False), (1, True), (2, False)]:
        await flow.handle_message(dict(type='extension_ready', targetBindingVersion=1,
                                       flowConnectionId=CONNECTION, projectMediaValidationVersion=version), selected)
        assert flow._extensions[selected]['project_media_validation'] is expected


async def test_validation_rejects_non_reader_and_captcha_before_send(routed):
    _, flow, other, selected = routed
    for rpc, captcha in [('ogiZ0b', None), ('Zzl0ze', 'IMAGE_GENERATION')]:
        result = await flow.batch_rpc(rpc, 'offline', captcha_action=captcha, validation_only=True)
        assert result == {'error': 'INVALID_RPC_VALIDATION'}
    assert other.sent == selected.sent == []


@pytest.mark.parametrize('query', [dict(connection_id=CONNECTION), dict(tab_id=2),
                                  dict(connection_id='invalid', tab_id=2),
                                  dict(connection_id=CONNECTION, tab_id=-1)])
async def test_invalid_or_partial_target_rejected(routed, query):
    client, _, other, selected = routed
    response = await client.get(url(), params={'match': 'operation-id', **query})
    assert response.status_code == 422
    assert other.sent == selected.sent == []


@pytest.mark.parametrize('allowed', [False, True])
async def test_accountless_target_preserves_existing_opt_in_guard(routed, monkeypatch, allowed):
    client, _, other, selected = routed
    target = {**TARGET, 'account_path': '',
              'selected_url': f"https://flow.google.com/project/{TARGET['project_id']}"}
    original_send = selected.send

    async def send(raw):
        if json.loads(raw)['method'] == 'list_flow_tabs':
            selected.sent.append(json.loads(raw))
            await selected.client.handle_message(
                {'id': json.loads(raw)['id'], 'tabs': [{'binding': target}]}, selected)
        else:
            await original_send(raw)

    selected.send = send
    monkeypatch.setattr('agent.services.flow_target.explicit_tab_enabled', lambda: allowed)
    response = await client.get(url(), params=params())
    assert response.status_code == (200 if allowed else 409)
    assert all(x['method'] == 'list_flow_tabs' for x in other.sent)
    if allowed:
        assert selected.sent[-1]['params']['flowTarget'] == target
    else:
        assert all(x['method'] == 'list_flow_tabs' for x in selected.sent)
