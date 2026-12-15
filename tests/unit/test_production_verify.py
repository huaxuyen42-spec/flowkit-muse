"""Regression coverage for reconciled generation that matched a callback but never completed.

Live defect, seen after the restart-recovery fix: three stalled clips were reclaimed
and re-polled their persisted remote operation id, the extension answered every round
(``ext/callback … match=yes``), and the jobs still sat at "Đang xác minh kết quả trước
đó" — 7/10 clips, 2/5 finals, 3/5 workers occupied, minutes turning into hours.

Root cause: the project listing is the authority for an operation's media id, and it
was scoped from an in-memory map (``FlowClient._operation_projects``) plus the
``FLOW_PROJECT_ID`` pin. A restart empties that map, and this deployment pins nothing,
so a *finished* render could never be located: each round burned its full timeout,
wrote ``PRODUCTION_POLL_WAIT``, was re-claimed 30s later and verified forever — holding
a generation worker for the whole window, never adopting the clip and never continuing
the persisted Run-All target.

Everything here runs on fakes: no Flow call is made and nothing is ever submitted.
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

import agent.main as main_module
import agent.services.flow_client as flow_client_module
from agent.db import crud, production, production_workflow as workflow, schema
from agent.sdk.services import operations
from agent.services import flow_batch as fb
from agent.services.flow_client import FlowClient
from agent.worker import processor
from tests.unit.test_production import database, client                     # fixtures
from tests.unit.test_production_orchestrator import setup, image_done, requests
from tests.unit.test_production_stalled import counts, make_processing, old_time, rows
from tests.unit.test_flow_client_batch import (client as batch_client, envelope,
                                               MEDIA, OPERATION, PROJECT, VIDEO_URL)

PROJECT_ID = '10000000-0000-4000-8000-000000000001'   # the job's FlowKit/Flow project
PENDING = 'MEDIA_GENERATION_STATUS_PENDING'
SUCCESS = 'MEDIA_GENERATION_STATUS_SUCCESSFUL'
FAILED = 'MEDIA_GENERATION_STATUS_FAILED'


def polling(flow, results):
    """A status poll that walks ``results``, recording the scope it was called with.

    ``results`` is one entry per round; the last entry repeats, so ``['PENDING']``
    is an operation that never resolves and ``['PENDING', 'SUCCESS']`` is an
    operation that finished while the verification round was in flight.
    """
    calls = {'rounds': 0}

    async def poll(ops, project_id=None):
        flow.polls.append(ops)
        flow.scopes.append(project_id)
        entry = results[min(calls['rounds'], len(results) - 1)]
        calls['rounds'] += 1
        name = ops[0]['operation']['name']
        if entry == SUCCESS:
            media_id = str(uuid4())
            return {'data': {'operations': [{'operation': {
                'name': name,
                'metadata': {'video': {'mediaId': media_id,
                                       'fifeUrl': f'https://example.test/video/{media_id}'}}},
                'status': SUCCESS}]}}
        return {'data': {'operations': [{'operation': {'name': name}, 'status': entry}]}}

    return poll


async def stalled_clip(setup, restarts=1, position=1):
    """A clip whose generation was submitted and then abandoned by a backend restart.

    This is the crash window the live incident sat in: a persisted remote operation
    id, a stalled attempt, and a worker that has to resume poll-only verification.
    """
    client, flow, runner = setup
    job = await image_done(setup, count=position)
    clip, attempt = await make_processing(job, position=position)
    for _ in range(restarts):
        await processor.WorkerController()._cleanup_stale_processing()
    return await production.get_job(job['id']), clip, attempt


async def verified(setup, job, attempt, results, monkeypatch):
    """Run one verification round through the real worker entry point."""
    client, flow, runner = setup
    monkeypatch.setattr(flow, 'check_video_status', polling(flow, results))
    resumed = await crud.get_request(attempt['request_id'])
    await processor._process_one(resumed)
    await runner.tick()
    return await production.get_job(job['id'])


async def test_reconciled_operation_adopts_the_existing_result_and_continues_run_all(setup, monkeypatch):
    """The live regression: a matched callback must complete the clip, once, with no resubmit.

    The listing lookup is scoped by the project persisted on the request — after a
    restart the in-memory operation→project map is empty, so without that scope the
    finished media id can never be found and the round can only time out.
    """
    client, flow, runner = setup
    finalize = AsyncMock()
    monkeypatch.setattr('agent.services.production_finalize.finalize_job', finalize)

    job, clip, attempt = await stalled_clip(setup)
    operation = (await crud.get_request(attempt['request_id']))['request_id']

    # This round is still processing; the next one has the finished media.
    final = await verified(setup, job, attempt, [PENDING, SUCCESS], monkeypatch)

    request = await crud.get_request(attempt['request_id'])
    assert request['status'] == 'COMPLETED'
    assert request['request_id'] == operation            # the same remote operation
    assert request['verification_started_at'] is None    # the campaign is over
    assert flow.scopes == [PROJECT_ID, PROJECT_ID]       # persisted scope, every round
    assert len(flow.polls) == 2
    assert flow.videos == []                             # zero new generation

    attempt_now = next(a for a in final['attempts'] if a['id'] == attempt['id'])
    assert attempt_now['canonical_at'] and not attempt_now['superseded_by_attempt_id']
    assert attempt_now['external_operation_id'] == operation
    assert final['clips'][0]['status'] == 'COMPLETED'
    assert final['clips'][0]['output_asset_id'] == attempt_now['output_asset_id']
    asset = next(a for a in final['assets'] if a['id'] == attempt_now['output_asset_id'])
    assert asset['status'] == 'COMPLETED' and asset['flow_media_id'] and asset['remote_url']

    assert final['status'] == 'FINALIZING' and final['current_stage'] == 'FINALIZING'
    await runner.tick()
    assert finalize.await_count == 1                     # Run-All continued, exactly once


async def test_a_still_processing_callback_reschedules_and_releases_the_worker(setup, monkeypatch):
    """A matched callback that is not terminal must persist poll state and give the slot back."""
    client, flow, runner = setup
    monkeypatch.setattr(operations, 'PRODUCTION_VERIFY_POLL_TIMEOUT', 0)

    job, clip, attempt = await stalled_clip(setup)
    operation = (await crud.get_request(attempt['request_id']))['request_id']
    final = await verified(setup, job, attempt, [PENDING], monkeypatch)

    request = await crud.get_request(attempt['request_id'])
    assert request['status'] == 'PENDING' and request['error_message'] == workflow.POLL_WAIT
    assert request['next_retry_at'] and request['verification_started_at']
    assert request['request_id'] == operation            # the same remote operation
    assert flow.videos == []                             # verification spent nothing

    # The worker slot is released: the durable workflow owns the next round, and the
    # backoff keeps the request out of selection until it is due.
    actionable = {row['id'] for row in await crud.list_actionable_requests()}
    assert attempt['request_id'] not in actionable
    assert final['status'] == 'WAITING_CONNECTION'
    assert final['error'] == workflow.VERIFYING           # "Đang xác minh kết quả trước đó"
    state = next(a for a in final['attempts'] if a['id'] == attempt['id'])
    assert state['processing_state'] == 'STALLED' and state['retry_eligible']


async def test_verification_past_its_budget_fails_closed_instead_of_verifying_forever(setup, monkeypatch):
    """No misleading infinite progress: a budget spent on an unresolvable operation
    becomes explicitly unknowable, with the operator-visible marker and explicit retry."""
    client, flow, runner = setup
    monkeypatch.setattr(operations, 'PRODUCTION_VERIFY_POLL_TIMEOUT', 0)

    job, clip, attempt = await stalled_clip(setup)
    await verified(setup, job, attempt, [PENDING], monkeypatch)              # campaign opens
    assert (await crud.get_request(attempt['request_id']))['verification_started_at']

    monkeypatch.setattr(workflow, 'PRODUCTION_VERIFY_TIMEOUT', 0)            # budget spent
    final = await verified(setup, job, attempt, [PENDING], monkeypatch)

    request = await crud.get_request(attempt['request_id'])
    assert request['status'] == 'FAILED' and request['error_message'] == workflow.HOLD
    assert request['request_id']                              # evidence is preserved
    assert request['request_id'] not in {r['id'] for r in await crud.list_actionable_requests()}
    assert final['status'] == 'WAITING_CONNECTION' and final['error'] == workflow.UNKNOWN
    eligible, reason = await workflow.clip_retry_eligibility(job['id'], 1)
    assert eligible is True and reason is None                # the explicit retry path
    assert flow.videos == []


async def test_repeated_terminal_callbacks_and_restarts_keep_one_canonical_clip(setup, monkeypatch):
    """Repeated callbacks, and a restart in the middle of adoption, still produce one
    canonical clip, one completion and one finalization — and never a second submission."""
    client, flow, runner = setup
    finalize = AsyncMock()
    monkeypatch.setattr('agent.services.production_finalize.finalize_job', finalize)

    job, clip, attempt = await stalled_clip(setup)
    media_id = str(uuid4())
    url = f'https://example.test/video/{media_id}'
    await crud.update_request(attempt['request_id'], status='COMPLETED',
                              media_id=media_id, output_url=url)

    # The extension may deliver the same terminal callback more than once.
    assert await workflow.generation_success(attempt['request_id'], media_id, url) is True
    assert await workflow.generation_success(attempt['request_id'], media_id, url) is True
    # ... and the backend may restart again while the result is being adopted.
    await processor.WorkerController()._cleanup_stale_processing()
    await runner.tick()                      # reconcile: the adoption is recognized

    final = await production.get_job(job['id'])
    lineage = [a for a in final['attempts'] if a['clip_id'] == clip['id']]
    assert len(lineage) == 1                                   # no replacement queued
    assert sum(bool(a['canonical_at']) for a in lineage) == 1
    assert final['clips'][0]['output_asset_id'] == lineage[0]['output_asset_id']
    cited = {a['flow_media_id'] for a in final['assets']
             if a['kind'] == 'CLIP' and a['flow_media_id']}
    assert cited == {media_id}
    assert final['status'] == 'FINALIZING'
    assert finalize.await_count == 0
    await runner.tick()                      # the persisted Run-All target continues
    assert finalize.await_count == 1         # finalization, exactly once
    assert flow.videos == [] and flow.polls == []              # no generation, no polling


async def test_one_operation_cannot_complete_another_jobs_clip(setup):
    """Verification and adoption stay per operation id, per job."""
    client, flow, runner = setup
    first, first_clip, first_attempt = await stalled_clip(setup)
    second, second_clip, second_attempt = await stalled_clip(setup)
    first_operation = (await crud.get_request(first_attempt['request_id']))['request_id']
    second_operation = (await crud.get_request(second_attempt['request_id']))['request_id']
    assert first_operation != second_operation

    media_id = str(uuid4())
    url = f'https://example.test/video/{media_id}'
    await crud.update_request(first_attempt['request_id'], status='COMPLETED',
                              media_id=media_id, output_url=url)
    assert await workflow.generation_success(first_attempt['request_id'], media_id, url) is True
    await runner.tick()

    assert (await production.get_job(first['id']))['clips'][0]['status'] == 'COMPLETED'
    other = await production.get_job(second['id'])
    assert other['clips'][0]['status'] != 'COMPLETED'
    assert other['clips'][0]['output_asset_id'] is None
    kept = next(a for a in other['attempts'] if a['id'] == second_attempt['id'])
    assert kept['external_operation_id'] == second_operation
    assert kept['canonical_at'] is None and kept['stalled_at']
    assert flow.videos == []


# ─── transport boundary: the callback and the budget ───────────────────────

class _Payload:
    """The only part of a Starlette Request the callback route reads."""

    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class _FakeExtension:
    """An extension that answers each RPC through the real pending-future path."""

    def __init__(self, client, responses):
        self.client = client
        self.responses = responses
        self.sent = []

    async def send(self, payload):
        message = json.loads(payload)
        self.sent.append(message)
        reply = self.responses.get(message['params']['rpcid'], {'status': 200, 'data': ''})
        if callable(reply):
            reply = reply(message['params'].get('match'))
        await asyncio.sleep(0)                       # a real round trip is not instant
        await self.client.handle_message({'id': message['id'], **reply})


async def test_a_restarted_operation_is_found_only_with_its_persisted_scope(batch_client, monkeypatch):
    """Before/after the fix, at the transport boundary of the live defect.

    A refreshed client is a restarted backend: it holds no operation→project note, and
    this deployment pins no FLOW_PROJECT_ID. The operation poll answers — and reports the
    operation finished — while the project listing (the authority for the media id) can
    only be consulted for a project nobody scoped. The same round resolves the media once
    the scope persisted on the request is handed in.
    """
    client = batch_client
    monkeypatch.setattr(flow_client_module, 'FLOW_PROJECT_ID', '')
    decayed = [None, 50, [[OPERATION, None, 'scene', 'CAE', None, None]]]
    client.responses[fb.RPC_OPERATION] = {'data': envelope(fb.RPC_OPERATION, decayed)}
    client.responses[fb.RPC_PROJECT_MEDIA] = {
        'data': f'["{OPERATION}",null,null,["t",1,2,null,null,"{MEDIA}"]'}
    client.responses[fb.RPC_MEDIA] = {'data': envelope(fb.RPC_MEDIA, [VIDEO_URL])}
    operations_in = [{'operation': {'name': OPERATION}}]

    # The old call shape: the operation says it is done, yet the round can only report
    # PENDING — the listing is never even asked, so verification could never end.
    for _round in range(3):
        unscoped = (await client.check_video_status(operations_in))['data']['operations'][0]
        assert unscoped['status'] == PENDING
    assert fb.RPC_PROJECT_MEDIA not in [call['rpcid'] for call in client.calls]

    scoped = (await client.check_video_status(operations_in, project_id=PROJECT))
    assert scoped['data']['operations'][0]['status'] == SUCCESS
    listing = next(call for call in client.calls if call['rpcid'] == fb.RPC_PROJECT_MEDIA)
    assert f'projects/{PROJECT}' in listing['freq']
    assert listing['match'] == OPERATION


async def test_repeated_rounds_leave_no_waiter_or_pending_entry_behind(monkeypatch):
    """One logical waiter per round: `_pending` drains however often the extension answers.

    The live logs showed the same operation answering for minutes; that is only safe if
    every round owns exactly one waiter that is released when its answer lands.
    """
    monkeypatch.setattr(flow_client_module, 'USE_BATCH_RPC', True)
    monkeypatch.setattr(flow_client_module, 'FLOW_PROJECT_ID', PROJECT)
    client = FlowClient()
    reply = [None, 50, [[OPERATION, PROJECT, 'scene', 'CAE', None, None]]]
    extension = _FakeExtension(client, {
        fb.RPC_OPERATION: {'status': 200, 'data': envelope(fb.RPC_OPERATION, reply)},
        fb.RPC_PROJECT_MEDIA: {'status': 200, 'data':
            f'["{OPERATION}",null,null,["t",1,2,null,null,"{MEDIA}"]'},
        fb.RPC_MEDIA: {'status': 200, 'data': envelope(fb.RPC_MEDIA, [VIDEO_URL])},
    })
    client.set_extension(extension)
    operations_in = [{'operation': {'name': OPERATION}}]

    for _round in range(4):
        result = await client.check_video_status(operations_in, project_id=PROJECT)
        assert result['data']['operations'][0]['status'] == SUCCESS
    assert client._pending == {} and client._pending_ws == {}
    # Round one pays for the poll, the listing and the media record; later rounds
    # only re-read the media, so every answer had exactly one owner.
    assert len(extension.sent) == 6


async def test_a_callback_without_a_waiter_is_refused_without_fabricating_state(monkeypatch):
    """Callback before any waiter exists: fail closed, never invent completion."""
    monkeypatch.setattr(main_module, 'get_flow_client', lambda: SimpleNamespace(_pending={}))
    answer = await main_module.ext_callback(_Payload(
        {'id': str(uuid4()), 'status': 200, 'data': 'x'}))
    assert answer == {'ok': False, 'reason': 'no matching pending request'}


async def test_a_re_delivered_callback_resolves_its_waiter_exactly_once(monkeypatch):
    """Callback re-delivered to a live waiter: one result, no double settlement."""
    future = asyncio.get_running_loop().create_future()
    request_id = str(uuid4())
    client = SimpleNamespace(_pending={request_id: future})
    monkeypatch.setattr(main_module, 'get_flow_client', lambda: client)
    body = {'id': request_id, 'status': 200, 'data': 'payload'}

    assert await main_module.ext_callback(_Payload(dict(body))) == {'ok': True}
    assert await main_module.ext_callback(_Payload(dict(body))) == {'ok': True}
    assert future.result() == body                   # settled with the first delivery only


@pytest.mark.parametrize('cancelled', [True, False])
async def test_callback_to_closed_waiter_is_not_acknowledged(monkeypatch, cancelled):
    future = asyncio.get_running_loop().create_future()
    if cancelled:
        future.cancel()
    else:
        future.set_exception(ConnectionError('Extension disconnected'))
    request_id = str(uuid4())
    monkeypatch.setattr(main_module, 'get_flow_client', lambda: SimpleNamespace(_pending={request_id: future}))
    answer = await main_module.ext_callback(_Payload({'id': request_id, 'status': 200, 'data': 'late result'}))
    assert answer == {'ok': False, 'reason': 'no matching pending request'}


async def test_the_verification_round_is_bounded_by_wall_clock_not_by_interval_ticks(monkeypatch):
    """A round whose transport is slow must still end at the configured budget.

    The budget used to be counted by adding the poll interval per round, so a round
    that blocked on the transport spent many times the configured value, and a
    zero-length interval could not reach the timeout at all.
    """
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)
    clock = iter([0.0, 0.0, 0.0, 200.0, 200.0, 200.0, 200.0, 200.0])
    monkeypatch.setattr(operations, 'monotonic', lambda: next(clock))
    polls = []

    class Pending:
        async def check_video_status(self, ops, project_id=None):
            polls.append(project_id)
            return {'data': {'operations': [{'operation': {'name': OPERATION},
                                             'status': PENDING}]}}

    result = await operations._poll_operations(
        Pending(), [{'operation': {'name': OPERATION}}], timeout=90, project_id=PROJECT)
    assert 'Polling timeout after 90s' in result['error']
    assert polls == [PROJECT]                        # one round, and the scope survived


async def test_the_verification_window_is_shorter_than_a_render_wait(setup, monkeypatch):
    """A resumed operation is verification, not a render wait: its round is bounded below
    VIDEO_POLL_TIMEOUT so a generation worker is not held for a whole remote render."""
    assert operations._verify_window() < operations.VIDEO_POLL_TIMEOUT
    client, flow, runner = setup
    job, clip, attempt = await stalled_clip(setup)
    windows = []

    async def poll(ops, project_id=None):
        flow.polls.append(ops)
        flow.scopes.append(project_id)
        name = ops[0]['operation']['name']
        media_id = str(uuid4())
        return {'data': {'operations': [{'operation': {'name': name, 'metadata': {'video': {
            'mediaId': media_id, 'fifeUrl': f'https://example.test/video/{media_id}'}}},
            'status': SUCCESS}]}}

    monkeypatch.setattr(flow, 'check_video_status', poll)
    original = operations._poll_operations

    async def spy(client_, operations_, timeout=None, project_id=None):
        windows.append(timeout)
        return await original(client_, operations_, timeout=timeout, project_id=project_id)

    monkeypatch.setattr(operations, '_poll_operations', spy)
    resumed = await crud.get_request(attempt['request_id'])
    await processor._process_one(resumed)

    assert windows == [operations._verify_window()]
    assert (await crud.get_request(attempt['request_id']))['status'] == 'COMPLETED'
