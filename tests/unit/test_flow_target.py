"""Offline target binding: isolated SQLite, fake WebSockets, no live Chrome/Google."""
import asyncio
import json
from uuid import uuid4
from unittest.mock import AsyncMock

import httpx
import pytest

from agent.db import production, schema, crud
from agent.services.flow_client import FlowClient
from agent.services.flow_target import current_target, target_scope
from tests.unit.test_production_input import database, client, PROJECT_ID, create_plan, picture

CONNECTION = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
OTHER = 'bbbbbbbb-bbbb-4ccc-8ddd-eeeeeeeeeeee'
TARGET = dict(project_id=PROJECT_ID, account_path='/u/1', tab_id=2, connection_id=CONNECTION)


class Socket:
    def __init__(self, client, result=None):
        self.client, self.sent, self.result = client, [], result
        self.wrong_sender = None

    async def send(self, raw):
        message = json.loads(raw)
        self.sent.append(message)
        await asyncio.sleep(0)
        if self.wrong_sender:
            await self.client.handle_message({'id': message['id'], 'data': 'wrong'}, self.wrong_sender)
            assert not self.client._pending[message['id']].done()
            await self.client.handle_message({'id': message['id'], 'data': 'unknown'}, None)
            assert not self.client._pending[message['id']].done()
        await self.client.handle_message({'id': message['id'], **(self.result or {'status': 200, 'data': 'ok'})}, self)


async def bridge(monkeypatch, result=None):
    monkeypatch.setattr('agent.services.flow_client.USE_BATCH_RPC', True)
    flow = FlowClient()
    flow._sync_tier = AsyncMock()
    a, b = Socket(flow), Socket(flow, result)
    for ws, connection in [(a, OTHER), (b, CONNECTION)]:
        flow.set_extension(ws)
        await flow.handle_message({'type': 'extension_ready', 'targetBindingVersion': 1,
                                   'flowConnectionId': connection, 'flowUrlSupported': True}, ws)
    return flow, a, b


@pytest.mark.parametrize('rpc', ['maseQ', 'ogiZ0b', 'eb1hJf', 'Zzl0ze', 'as29s', 'jwpduf'])
async def test_bound_rpc_exact_connection_and_unchanged_payload(monkeypatch, rpc):
    flow, a, b = await bridge(monkeypatch)
    b.wrong_sender = a
    with target_scope(TARGET):
        result = await flow.batch_rpc(rpc, 'unchanged-envelope')
    assert result['data'] == 'ok'
    assert a.sent == [] and len(b.sent) == 1
    assert b.sent[0]['params'] == {'rpcid': rpc, 'freq': 'unchanged-envelope', 'flowTarget': TARGET}
    assert current_target.get() is None
    assert not flow._pending and not flow._pending_bound


@pytest.mark.parametrize('failure', ['NO_AT_TOKEN', 'NO_FLOW_TAB', 'Extension disconnected', 'Timeout (300s)'])
async def test_bound_error_never_failovers_or_duplicates(monkeypatch, failure):
    flow, a, b = await bridge(monkeypatch, {'error': failure})
    with target_scope(TARGET):
        assert (await flow.batch_rpc('ogiZ0b', 'payload'))['error'] == failure
    assert len(b.sent) == 1 and a.sent == []


@pytest.mark.parametrize('change', ['closed', 'unknown', 'duplicate', 'reconnected'])
async def test_connection_unverifiable_stops_before_send(monkeypatch, change):
    flow, a, b = await bridge(monkeypatch)
    if change == 'closed': flow.clear_extension(b)
    if change == 'unknown': flow._extensions[b]['connection_id'] = None
    if change == 'duplicate': flow._extensions[a]['connection_id'] = CONNECTION
    if change == 'reconnected': flow._extensions[b]['connection_id'] = str(uuid4())
    with target_scope(TARGET):
        assert (await flow.batch_rpc('maseQ', 'payload'))['error'] == 'FLOW_TARGET_CONNECTION_MISMATCH'
    assert a.sent == b.sent == []


async def test_concurrent_jobs_keep_independent_binding_and_legacy_route(monkeypatch):
    flow, a, b = await bridge(monkeypatch)
    async def run(target):
        with target_scope(target):
            return await flow.batch_rpc('ogiZ0b', target['account_path'])
    ta = {**TARGET, 'connection_id': OTHER, 'account_path': '/u/0', 'tab_id': 1}
    await asyncio.gather(run(ta), run(TARGET))
    assert a.sent[0]['params']['flowTarget'] == ta
    assert b.sent[0]['params']['flowTarget'] == TARGET
    await flow.batch_rpc('maseQ', 'legacy')
    assert 'flowTarget' not in a.sent[-1]['params']
    assert len(a.sent) == 2 and len(b.sent) == 1


async def test_old_extension_stays_legacy_and_bound_transport_cannot_fallback(monkeypatch):
    flow, a, b = await bridge(monkeypatch)
    flow._extensions[a]['connection_id'] = None
    assert (await flow.batch_rpc('maseQ', 'legacy'))['data'] == 'ok'
    with target_scope(TARGET):
        assert (await flow._send('api_request', {}))['error'] == 'FLOW_TARGET_UNSUPPORTED_TRANSPORT'
    assert len(a.sent) == 1 and b.sent == []


@pytest.mark.parametrize('scope', [TARGET, {**TARGET, 'connection_id': str(uuid4()), 'tab_id': 99}])
async def test_tab_discovery_ignores_outer_target_and_restores_it(monkeypatch, scope):
    flow, a, b = await bridge(monkeypatch)
    a.result = {'tabs': []}
    b.result = {'tabs': [{'binding': TARGET, 'name': 'Flow', 'url': 'https://flow.google.com/u/1/project/' + PROJECT_ID}]}
    with target_scope(scope):
        listing = await flow.list_flow_tabs()
        assert current_target.get() == scope
        assert listing['errors'] == []
        assert [tab['binding'] for tab in listing['tabs']] == [TARGET]
        assert len(a.sent) == len(b.sent) == 1
        assert all(message['method'] == 'list_flow_tabs' and message['params'] == {}
                   for message in a.sent + b.sent)
        assert (await flow._send('api_request', {}))['error'] == 'FLOW_TARGET_UNSUPPORTED_TRANSPORT'
    assert current_target.get() is None


async def test_identity_cannot_be_established_without_source_socket(monkeypatch):
    flow, a, b = await bridge(monkeypatch)
    await flow.handle_message({'type': 'extension_ready', 'targetBindingVersion': 1,
                              'flowConnectionId': CONNECTION}, None)
    assert flow._extensions[a]['connection_id'] is None


def job_body(**overrides):
    return {'name': 'Bound draft', 'flowkit_project_id': PROJECT_ID, 'image_prompt': 'Move product',
            'clips': [{'position': 1, 'prompt': 'Pan left'}], **overrides}


async def test_job_binding_persisted_duplicate_patch_and_legacy(client, database):
    response = await client.post('/api/production/jobs', json=job_body(flow_target=TARGET))
    assert response.status_code == 201, response.text
    job = response.json()
    assert job['flow_target'] == TARGET
    assert (await client.get('/api/production/jobs/' + job['id'])).json()['flow_target'] == TARGET
    clone = await client.post(f"/api/production/jobs/{job['id']}/duplicate")
    assert clone.status_code == 201, clone.text
    assert clone.json()['flow_target'] == TARGET
    changed = {**TARGET, 'tab_id': 3}
    response = await client.patch('/api/production/jobs/' + job['id'], json={'flow_target': changed})
    assert response.status_code == 200, response.text
    assert response.json()['flow_target'] == changed
    response = await client.post('/api/production/jobs', json=job_body())
    assert response.status_code == 201 and response.json()['flow_target'] is None
    response = await client.post('/api/production/jobs', json=job_body(flow_target={**TARGET, 'project_id': OTHER}))
    assert response.status_code == 422
    await database.execute("UPDATE production_job SET current_stage='GENERATING_IMAGE' WHERE id=?", (job['id'],))
    await database.commit()
    response = await client.patch('/api/production/jobs/' + job['id'], json={'flow_target': None})
    assert response.status_code == 409, response.text
    assert (await production.get_job(job['id']))['flow_target'] == changed


async def test_auto_materialization_and_pristine_edit_keep_binding(client, database):
    plan = await create_plan(client, flow_target=TARGET, kol_enabled=False)
    assert plan['flow_target'] == TARGET
    bid = plan['id']
    r = await client.post(f'/api/production/input-batches/{bid}/ref-a', files={'files': ('ref.png', picture('red'), 'image/png')})
    assert r.status_code == 201, r.text
    r = await client.post(f'/api/production/input-batches/{bid}/materialize', headers={'Idempotency-Key': str(uuid4())})
    assert r.status_code == 200, r.text
    materialized = r.json()
    assert materialized['jobs'][0]['flow_target'] == TARGET
    from agent.db import production_input_edit
    from agent.models.production import ProductionDraftBatchUpdate
    snapshot = await production_input_edit.inspect(bid)
    changed = {**TARGET, 'account_path': '/u/0', 'tab_id': 8}
    from tests.unit.test_production_input import plan as plan_body
    edited = await production_input_edit.update(bid, ProductionDraftBatchUpdate(**plan_body(
        kol_enabled=False, flow_target=changed, expected_revision=snapshot['revision'])))
    assert edited['batch']['flow_target'] == edited['batch']['jobs'][0]['flow_target'] == changed
    # An older client editing other fields must not silently remove the binding.
    preserved = await production_input_edit.update(bid, ProductionDraftBatchUpdate(**plan_body(
        kol_enabled=False, expected_revision=edited['revision'])))
    assert preserved['batch']['flow_target'] == preserved['batch']['jobs'][0]['flow_target'] == changed


async def test_bulk_binding_in_receipt_and_legacy_idempotency(client, database):
    rows = [job_body(client_row_id=str(uuid4()), flow_target=TARGET), job_body(client_row_id=str(uuid4()))]
    key = str(uuid4())
    r = await client.post('/api/production/jobs/bulk', json={'jobs': rows}, headers={'Idempotency-Key': key})
    assert r.status_code == 201, r.text
    jobs = r.json()['jobs']
    assert jobs[0]['job']['flow_target'] == TARGET and jobs[1]['job']['flow_target'] is None
    retry = await client.post('/api/production/jobs/bulk', json={'jobs': rows}, headers={'Idempotency-Key': key})
    assert retry.status_code == 200 and retry.json() == r.json()
    rows[0]['flow_target'] = {**TARGET, 'tab_id': 3}
    assert (await client.post('/api/production/jobs/bulk', json={'jobs': rows}, headers={'Idempotency-Key': key})).status_code == 409


async def test_discovery_and_selection_only_register_local_project(client, database, monkeypatch):
    flow, a, b = await bridge(monkeypatch)
    a.result = {'tabs': []}
    target = {**TARGET, 'project_id': str(uuid4())}
    b.result = {'tabs': [{'binding': target, 'name': 'Tab title', 'url': 'https://flow.google.com/u/1/project/' + target['project_id']}]}
    monkeypatch.setattr('agent.services.flow_client.get_flow_client', lambda: flow)
    tabs = await client.get('/api/production/flow-tabs')
    assert tabs.status_code == 200 and tabs.json()['tabs'][0]['binding'] == target
    selected = await client.post('/api/production/flow-tabs/select', json=target)
    assert selected.status_code == 200, selected.text
    assert selected.json()['project']['name'] == 'Tab title'
    assert all(message['method'] == 'list_flow_tabs' for message in a.sent + b.sent)
    b.result = {'tabs': []}
    assert (await client.post('/api/production/flow-tabs/select', json=target)).status_code == 409
    assert (await (await database.execute('SELECT count(*) FROM production_job')).fetchone())[0] == 0


@pytest.mark.parametrize('worker_free', ['0', '1'])
async def test_safety_allows_only_worker_free_project_selection(database, monkeypatch, worker_free):
    from agent import main

    monkeypatch.setattr(main.live_dispatch_safety, 'ENABLED', True)
    monkeypatch.setattr(main.manual_image_acceptance, 'ENABLED', False)
    monkeypatch.setenv('FLOWKIT_DEV_LIVE_WORKER_FREE', worker_free)
    target = {**TARGET, 'project_id': str(uuid4())}
    flow = FlowClient()
    listing = {'tabs': [{'binding': target, 'name': 'Manual DEV project'}], 'errors': []}
    monkeypatch.setattr(flow, 'list_flow_tabs', AsyncMock(return_value=listing))
    monkeypatch.setattr('agent.services.flow_client.get_flow_client', lambda: flow)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://test') as http:
        response = await http.post('/api/production/flow-tabs/select', json=target)
        assert response.status_code == (200 if worker_free == '1' else 423), response.text
        project = await production._one(database, 'SELECT id FROM project WHERE id=?', (target['project_id'],))
        assert bool(project) == (worker_free == '1')
        if worker_free == '1':
            assert response.json()['binding'] == target
            flow.list_flow_tabs.return_value = {'tabs': [], 'errors': []}
            assert (await http.post('/api/production/flow-tabs/select', json=target)).status_code == 409
            assert (await http.post('/api/production/flow-tabs/select', json={})).status_code == 422
        else:
            flow.list_flow_tabs.assert_not_awaited()

        batch = str(uuid4())
        for path in (
            '/api/production/input-batches',
            '/api/production/flow-tabs/select/extra',
            '/api/upload-image', '/api/requests/batch',
            f'/api/production/input-batches/{batch}/ref-a',
            f'/api/production/input-batches/{batch}/materialize',
            f'/api/production/input-batches/{batch}/phased/continue-clips',
            f'/api/production/input-batches/{batch}/phased/jobs/{batch}/retry-upload',
            f'/api/production/input-batches/{batch}/phased/jobs/{batch}/image/regenerate',
            *(f'/api/production/input-batches/{batch}/phased/prompt-json/{action}'
              for action in ('export', 'preview', 'apply')),
        ):
            assert (await http.post(path, json={})).status_code == 423, path
        assert (await http.patch('/api/production/flow-tabs/select', json=target)).status_code == 423
    for table in ('production_job', 'production_attempt', 'request'):
        assert (await (await database.execute(f'SELECT count(*) FROM {table}')).fetchone())[0] == 0


async def test_worker_and_upload_use_saved_job_binding(client, database, monkeypatch, tmp_path):
    from tests.unit.test_production_orchestrator import FakeFlow, no_delay, REFERENCE
    from agent.services.production_orchestrator import ProductionOrchestrator
    from agent.sdk.services import operations
    from agent.worker import processor
    from agent.db import production_workflow as workflow
    seen = []
    class BoundFlow(FakeFlow):
        # The extension side of the contract: only tabs it verified on a live
        # connection are reported. The Job's saved binding is one of them, which
        # is exactly what makes it dispatchable after the reconnect rule landed.
        def has_bound_connection(self, connection_id):
            return connection_id == TARGET['connection_id']
        async def list_flow_tabs(self):
            return {'tabs': [{'binding': dict(TARGET), 'name': 'Flow tab',
                              'url': f"https://flow.google.com{TARGET['account_path']}/project/{TARGET['project_id']}"}],
                    'errors': []}
        async def upload_image(self, *args, **kwargs):
            seen.append(('maseQ', current_target.get()))
            return await super().upload_image(*args, **kwargs)
        async def generate_images(self, **kwargs):
            seen.append(('ogiZ0b', current_target.get()))
            return await super().generate_images(**kwargs)
        async def generate_video(self, **kwargs):
            seen.append(('eb1hJf', current_target.get()))
            return await super().generate_video(**kwargs)
        async def check_video_status(self, *args, **kwargs):
            seen.append(('poll', current_target.get()))
            return await super().check_video_status(*args, **kwargs)
    flow = BoundFlow()
    monkeypatch.setattr(crud, '_db_lock', schema._db_lock)
    monkeypatch.setattr(operations, '_ops', operations.OperationService(flow, None))
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)
    monkeypatch.setattr('agent.worker.processor.get_flow_client', lambda: flow)
    monkeypatch.setattr('agent.services.production_finalize.finalize_job', AsyncMock())
    runner = ProductionOrchestrator(flow, rate_limiter=no_delay)
    image = tmp_path / 'ref.png'; image.write_bytes(picture('blue'))
    body = job_body(flow_target=TARGET, references=[{'position': 1, 'local_path': str(image)}])
    response = await client.post('/api/production/jobs', json=body)
    assert response.status_code == 201, response.text
    job = response.json()
    assert (await client.post(f"/api/production/jobs/{job['id']}/run")).status_code == 202
    for _ in range(8):
        await runner.tick()
        requests = await production._rows(database, "SELECT * FROM request WHERE status='PENDING'")
        for request in requests:
            await processor._process_one(request)
    assert {'maseQ', 'ogiZ0b', 'eb1hJf', 'poll'} <= {rpc for rpc, _ in seen}
    assert all(binding == TARGET for _, binding in seen)
    assert len([rpc for rpc, _ in seen if rpc == 'ogiZ0b']) == 1
    assert len([rpc for rpc, _ in seen if rpc == 'eb1hJf']) == 1
    assert current_target.get() is None
