"""Reconnect-safe Flow binding: verified re-discovery, fail-closed, no re-submit.

Offline only: fake extension client, isolated SQLite, no Chrome, no Google Flow.
The incident these tests pin down: an extension reconnect mints a new
``flowConnectionId`` (and a recreated tab changes ``tab_id``), so the persisted
``flow_target`` became stale; dispatching without a target let the extension pick
whichever Flow tab was open and work landed in another project.
"""
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from unittest.mock import AsyncMock

from agent.db import crud, production, schema
from agent.services import flow_binding
from agent.services.flow_target import current_target, target_scope
from agent.services.production_orchestrator import ProductionOrchestrator
from tests.unit.test_production import client, database, payload
from tests.unit.test_production_input import PROJECT_ID as BATCH_PROJECT, create_plan, picture
from tests.unit.test_production_orchestrator import FakeFlow, REFERENCE, no_delay, run

PROJECT = '10000000-0000-4000-8000-000000000001'      # payload() default project
OTHER_PROJECT = '90000000-0000-4000-8000-000000000009'
OLD = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
NEW = 'bbbbbbbb-bbbb-4ccc-8ddd-eeeeeeeeeeee'


def bound(project=PROJECT, account='/u/1', tab=2, connection=OLD):
    return {'project_id': project, 'account_path': account, 'tab_id': tab,
            'connection_id': connection}


def account_unverified(project=PROJECT, tab=2, connection=OLD):
    """The opt-in explicit-tab binding: exact tab/project/connection, NO account proof."""
    return {'project_id': project, 'account_path': '', 'tab_id': tab,
            'connection_id': connection,
            'selected_url': f'https://flow.google.com/project/{project}'}


class TabsClient(FakeFlow):
    """FakeFlow plus the verified-tab contract the real extension bridge offers."""

    def __init__(self, tabs=()):
        super().__init__()
        self.tabs = [dict(tab) for tab in tabs]
        self.calls = []

    @property
    def connections(self):
        return {tab['connection_id'] for tab in self.tabs}

    def has_bound_connection(self, connection_id):
        return connection_id in self.connections

    async def list_flow_tabs(self):
        return {'tabs': [{'binding': dict(tab), 'name': 'Flow tab',
                          'url': f"https://flow.google.com{tab['account_path']}/project/{tab['project_id']}"}
                         for tab in self.tabs], 'errors': []}

    async def generate_images(self, **kwargs):
        self.calls.append(('ogiZ0b', current_target.get()))
        return await super().generate_images(**kwargs)

    async def generate_video(self, **kwargs):
        self.calls.append(('eb1hJf', current_target.get()))
        return await super().generate_video(**kwargs)

    async def check_video_status(self, *args, **kwargs):
        self.calls.append(('poll', current_target.get()))
        return await super().check_video_status(*args, **kwargs)


@pytest.fixture
def wiring(monkeypatch):
    """Route the real orchestrator/worker entry points to a fake extension."""
    from agent.sdk.services import operations

    monkeypatch.setattr(crud, '_db_lock', schema._db_lock)
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)
    monkeypatch.setattr('agent.services.production_finalize.finalize_job', AsyncMock())

    def install(flow):
        monkeypatch.setattr(operations, '_ops', operations.OperationService(flow, None))
        monkeypatch.setattr('agent.worker.processor.get_flow_client', lambda: flow)
        return flow
    return install


@pytest.fixture
def production_opt_in(monkeypatch):
    """The Production runtime acknowledgement that admits account-unverified tabs."""
    monkeypatch.delenv('FLOW_PHASED_LIVE_STAGING_EXPLICIT_TAB', raising=False)
    for key, value in dict(FLOW_PROD_EXPLICIT_TAB='ACCOUNT_UNVERIFIED_ACCEPTED',
                           API_HOST='127.0.0.1', WS_HOST='127.0.0.1',
                           API_PORT='8100', WS_PORT='9222').items():
        monkeypatch.setenv(key, value)


async def draft_job(client, **extra):
    body = payload(1)
    body['references'] = [{'position': 1, 'flow_media_id': REFERENCE}]
    body.update(extra)
    response = await client.post('/api/production/jobs', json=body)
    assert response.status_code == 201, response.text
    return response.json()


async def test_clone_config_keeps_the_flow_binding_through_materialization(client, database):
    """A batch created from a cloned config keeps its Flow project and binding."""
    await database.execute("INSERT OR IGNORE INTO project(id,name) VALUES(?,?)",
                           (BATCH_PROJECT, 'Batch project'))
    await database.commit()
    plan = await create_plan(client, flowkit_project_id=BATCH_PROJECT,
                             flow_target=bound(project=BATCH_PROJECT), kol_enabled=False)
    assert plan['flow_target'] == bound(project=BATCH_PROJECT)
    batch = plan['id']
    uploaded = await client.post(f'/api/production/input-batches/{batch}/ref-a',
                                 files={'files': ('ref.png', picture('red'), 'image/png')})
    assert uploaded.status_code == 201, uploaded.text
    materialized = await client.post(f'/api/production/input-batches/{batch}/materialize',
                                     headers={'Idempotency-Key': str(uuid4())})
    assert materialized.status_code == 200, materialized.text
    jobs = materialized.json()['jobs']
    # The cloned config keeps the project it was cloned from and its binding; the
    # materialized job must carry exactly that pair, not an empty/foreign one.
    assert [job['flowkit_project_id'] for job in jobs] == [BATCH_PROJECT]
    assert [job['flow_target'] for job in jobs] == [bound(project=BATCH_PROJECT)]


async def test_materialization_refuses_a_stored_mismatched_binding(client, database):
    """A row written before the create/patch validation existed cannot dispatch.

    The job's Flow project is authoritative; a mismatch is refused at
    materialization instead of being copied onto a Job that would then run in
    another project's tab.
    """
    from agent.services.flow_target import target_json
    await database.execute("INSERT OR IGNORE INTO project(id,name) VALUES(?,?)",
                           (BATCH_PROJECT, 'Batch project'))
    await database.commit()
    plan = await create_plan(client, flowkit_project_id=BATCH_PROJECT,
                             flow_target=bound(project=BATCH_PROJECT), kol_enabled=False)
    uploaded = await client.post(f'/api/production/input-batches/{plan["id"]}/ref-a',
                                 files={'files': ('ref.png', picture('red'), 'image/png')})
    assert uploaded.status_code == 201, uploaded.text
    # Simulate a legacy row: write the foreign binding directly, bypassing _validate_config.
    await database.execute('UPDATE production_input_batch SET flow_target=? WHERE id=?',
                           (target_json(bound(project=OTHER_PROJECT)), plan['id']))
    await database.commit()
    materialized = await client.post(f'/api/production/input-batches/{plan["id"]}/materialize',
                                     headers={'Idempotency-Key': str(uuid4())})
    assert materialized.status_code == 422, materialized.text
    assert 'FLOW_TARGET_PROJECT_MISMATCH' in materialized.text
    rows = await production._rows(database, 'SELECT id FROM production_job')
    assert rows == []


async def test_old_extension_build_keeps_legacy_unbound_routing():
    """An extension that never sends connection_id cannot verify; do not block it."""
    class OldBuild(TabsClient):
        binding_capable = False

        async def list_flow_tabs(self):
            return {'tabs': [], 'errors': ['Extension chua ho tro binding phien ket noi']}

    old = OldBuild([])
    assert await flow_binding.resolve(old, PROJECT) is None
    # A Job that DID record a binding is still held: it is never dispatched blind.
    with pytest.raises(flow_binding.FlowBindingError) as error:
        await flow_binding.resolve(old, PROJECT, bound())
    assert error.value.code == 'FLOW_TARGET_UNVERIFIED'


async def test_two_tabs_two_projects_only_the_jobs_project_is_resolved():
    two_tabs = TabsClient([bound(tab=2), bound(project=OTHER_PROJECT, tab=7)])
    assert await flow_binding.resolve(two_tabs, PROJECT) == bound(tab=2)
    assert await flow_binding.resolve(two_tabs, OTHER_PROJECT) == bound(project=OTHER_PROJECT, tab=7)


async def test_reconnect_rebinds_tab_and_connection_and_persists(client, database):
    flow = TabsClient([bound(connection=OLD)])
    job = await draft_job(client, flow_target=bound())
    # Chrome reconnected: same project and account, new connection id and tab id.
    flow.tabs = [bound(tab=11, connection=NEW)]
    target = await flow_binding.resolve_job(flow, await production.get_job(job['id']), bound())
    assert target == bound(tab=11, connection=NEW)
    assert (await production.get_job(job['id']))['flow_target'] == bound(tab=11, connection=NEW)


async def test_account_unverified_tab_binds_and_survives_a_reconnect(
        client, database, production_opt_in):
    """The /project/<uuid> opt-in binds the exact tab, and re-binds on reconnect."""
    flow = TabsClient([account_unverified(tab=2, connection=OLD)])
    job = await draft_job(client, flow_target=account_unverified())
    stored = await production.get_job(job['id'])
    # The binding is account-unverified, never rewritten as a /u/N/ account.
    assert stored['flow_target'] == account_unverified()
    assert stored['flow_target']['account_path'] == ''
    assert await flow_binding.resolve_job(flow, stored, account_unverified()) == account_unverified()
    flow.tabs = [account_unverified(tab=11, connection=NEW)]  # Chrome reconnected
    target = await flow_binding.resolve_job(flow, await production.get_job(job['id']),
                                            account_unverified())
    assert target == account_unverified(tab=11, connection=NEW)
    assert (await production.get_job(job['id']))['flow_target'] == target


async def test_two_account_unverified_tabs_for_one_project_fail_closed(
        client, database, production_opt_in):
    """Two open /project/ tabs for the same project are ambiguous: never pick one."""
    flow = TabsClient([account_unverified(tab=2, connection=NEW),
                       account_unverified(tab=5, connection=NEW)])
    job = await draft_job(client, flow_target=account_unverified())
    with pytest.raises(flow_binding.FlowBindingError) as error:
        await flow_binding.resolve_job(flow, await production.get_job(job['id']),
                                       account_unverified())
    assert error.value.code == 'FLOW_TARGET_AMBIGUOUS'
    assert (await production.get_job(job['id']))['flow_target'] == account_unverified()


async def test_verified_and_unverified_bindings_never_replace_each_other(
        client, database, production_opt_in):
    """The conditional account-unverified allowance never becomes account proof."""
    flow = TabsClient([account_unverified(tab=3, connection=NEW)])
    job = await draft_job(client, flow_target=bound())
    with pytest.raises(flow_binding.FlowBindingError) as error:
        await flow_binding.resolve_job(flow, await production.get_job(job['id']), bound())
    assert error.value.code == 'FLOW_TARGET_ACCOUNT_MISMATCH'
    assert (await production.get_job(job['id']))['flow_target'] == bound()
    assert flow.images == [] and flow.videos == []


async def test_account_unverified_reconnect_never_resubmits_an_owned_operation(
        client, database, wiring, production_opt_in):
    """A reconnect only re-binds routing; the owned operation is polled, not submitted."""
    from agent.sdk.services import operations
    flow = wiring(TabsClient([account_unverified(connection=OLD)]))
    job = await draft_job(client, flow_target=account_unverified())
    operation_id = str(uuid4())
    db = await schema.get_db()
    request_id = await crud.insert_request(db, 'GENERATE_VIDEO', 'VERTICAL', project_id=PROJECT)
    await db.execute('UPDATE request SET request_id=? WHERE id=?', (operation_id, request_id))
    await db.commit()
    flow.tabs = [account_unverified(tab=11, connection=NEW)]
    target = await flow_binding.resolve_job(flow, await production.get_job(job['id']),
                                            account_unverified())
    assert target == account_unverified(tab=11, connection=NEW)
    scene = {'id': str(uuid4()), '_project_id': PROJECT, 'vertical_image_media_id': REFERENCE,
             'prompt': 'Pan across the desk.', 'video_prompt': '0-3s: pan. 3-6s: zoom. 6-8s: hold.',
             'character_names': None}
    with target_scope(target):
        result = await operations.get_operations().generate_scene_video(scene, 'VERTICAL',
                                                                       request_id=request_id)
    assert 'error' not in result
    assert flow.videos == []                                     # no second submit
    assert [rpc for rpc, _ in flow.calls] == ['poll']
    assert flow.polls[0][0]['operation']['name'] == operation_id
    assert all(binding == account_unverified(tab=11, connection=NEW) for _, binding in flow.calls)
    assert current_target.get() is None


async def test_two_tabs_same_project_fail_closed_and_keep_the_stored_binding(client, database):
    flow = TabsClient([bound(tab=2, connection=NEW), bound(tab=5, connection=NEW)])
    job = await draft_job(client, flow_target=bound())
    with pytest.raises(flow_binding.FlowBindingError) as error:
        await flow_binding.resolve_job(flow, await production.get_job(job['id']), bound())
    assert error.value.code == 'FLOW_TARGET_AMBIGUOUS'
    assert (await production.get_job(job['id']))['flow_target'] == bound()


async def test_other_account_is_never_adopted(client, database):
    flow = TabsClient([bound(account='/u/0', tab=3, connection=NEW)])
    job = await draft_job(client, flow_target=bound())
    with pytest.raises(flow_binding.FlowBindingError) as error:
        await flow_binding.resolve_job(flow, await production.get_job(job['id']), bound())
    assert error.value.code == 'FLOW_TARGET_ACCOUNT_MISMATCH'
    assert (await production.get_job(job['id']))['flow_target'] == bound()


async def test_foreign_project_tab_is_never_adopted(client, database):
    """Only another project's tab is open: hold the job, never re-target it."""
    flow = TabsClient([bound(project=OTHER_PROJECT, tab=9, connection=NEW)])
    job = await draft_job(client, flow_target=bound())
    with pytest.raises(flow_binding.FlowBindingError) as error:
        await flow_binding.resolve_job(flow, await production.get_job(job['id']), bound())
    assert error.value.code == 'FLOW_TARGET_UNVERIFIED'
    # A target that itself names another project is refused before any write.
    with pytest.raises(flow_binding.FlowBindingError) as error:
        await flow_binding.resolve(flow, PROJECT, bound(project=OTHER_PROJECT))
    assert error.value.code == 'FLOW_TARGET_PROJECT_MISMATCH'
    assert not await production.set_flow_target(job['id'], bound(project=OTHER_PROJECT))
    assert (await production.get_job(job['id']))['flow_target'] == bound()
    assert flow.images == [] and flow.videos == []


async def test_unverifiable_tab_holds_the_job_without_dispatching(client, database, wiring):
    flow = wiring(TabsClient([]))
    job = await draft_job(client, flow_target=bound())
    await run(client, job)
    await ProductionOrchestrator(flow, rate_limiter=no_delay).tick()
    stored = await production.get_job(job['id'])
    assert stored['status'] == 'WAITING_CONNECTION'
    assert 'FLOW_TARGET_UNVERIFIED' in stored['error']
    assert flow.images == [] and flow.videos == []


async def test_worker_withholds_the_request_when_no_tab_is_verified(client, database, wiring):
    from agent.worker import processor
    flow = wiring(TabsClient([bound()]))
    job = await draft_job(client, flow_target=bound())
    await run(client, job)
    await ProductionOrchestrator(flow, rate_limiter=no_delay).tick()
    pending = await production._rows(database, "SELECT * FROM request WHERE status='PENDING'")
    assert pending, 'the orchestrator should have queued the image request'
    flow.tabs = []                                  # the operator closed the tab
    await processor._process_one(pending[0])
    row = await crud.get_request(pending[0]['id'])
    assert row['status'] == 'PENDING'
    assert 'FLOW_TARGET_UNVERIFIED' in row['error_message']
    assert flow.images == [] and flow.calls == []


async def test_worker_adopts_the_verified_tab_and_persists_it(client, database, wiring):
    """The worker rebinds a stale pair before dispatch and stores the new one."""
    from agent.worker import processor
    flow = wiring(TabsClient([bound()]))
    job = await draft_job(client, flow_target=bound())
    await run(client, job)
    await ProductionOrchestrator(flow, rate_limiter=no_delay).tick()
    pending = await production._rows(database, "SELECT * FROM request WHERE status='PENDING'")
    assert pending, 'the orchestrator should have queued the image request'
    flow.tabs = [bound(tab=11, connection=NEW)]       # Chrome reconnected
    await processor._process_one(pending[0])
    stored = await production.get_job(job['id'])
    assert stored['flow_target'] == bound(tab=11, connection=NEW)
    assert ('ogiZ0b', bound(tab=11, connection=NEW)) in flow.calls


async def test_failed_job_keeps_its_failure_when_the_tab_is_gone(client, database, wiring):
    """A missing tab must not rewrite a recorded failure into 'waiting'."""
    flow = wiring(TabsClient([]))
    job = await draft_job(client, flow_target=bound())
    await database.execute("UPDATE production_job SET status='FAILED', error='clip failed' WHERE id=?",
                           (job['id'],))
    await database.commit()
    await ProductionOrchestrator(flow, rate_limiter=no_delay).tick()
    stored = await production.get_job(job['id'])
    assert stored['status'] == 'FAILED' and stored['error'] == 'clip failed'
    assert flow.images == [] and flow.videos == []


async def test_next_tick_heals_the_binding_and_resumes(client, database, wiring):
    from agent.worker import processor
    flow = wiring(TabsClient([]))
    job = await draft_job(client, flow_target=bound())
    await run(client, job)
    runner = ProductionOrchestrator(flow, rate_limiter=no_delay)
    await runner.tick()
    assert (await production.get_job(job['id']))['status'] == 'WAITING_CONNECTION'
    flow.tabs = [bound(tab=11, connection=NEW)]      # the operator reopened the project
    await runner.tick()
    stored = await production.get_job(job['id'])
    assert stored['flow_target'] == bound(tab=11, connection=NEW)
    assert stored['status'] != 'WAITING_CONNECTION'
    for request in await production._rows(database, "SELECT * FROM request WHERE status='PENDING'"):
        await processor._process_one(request)
    assert ('ogiZ0b', bound(tab=11, connection=NEW)) in flow.calls


@pytest.mark.parametrize('binding', [bound, account_unverified])
async def test_upload_rechecks_binding_after_each_slot_in_the_same_tick(
        client, database, wiring, tmp_path, monkeypatch, production_opt_in, binding):
    flow = wiring(TabsClient([binding()]))
    path = tmp_path / 'reference.png'
    path.write_bytes(b'fake image')
    jobs = [await draft_job(client, flow_target=binding(),
                            references=[{'position': 1, 'local_path': str(path)}])
            for _ in range(2)]
    for job in jobs:
        await run(client, job)
    targets = []

    @asynccontextmanager
    async def changed_slot():
        flow.tabs = [binding(tab=11 + len(targets))]
        yield

    async def upload(encoded, **kwargs):
        target = current_target.get()
        assert target == flow.tabs[0]
        stored = await production.get_job(jobs[len(targets)]['id'])
        assert stored['flow_target'] == target
        assert kwargs['project_id'] == target['project_id']
        targets.append(target)
        return await FakeFlow.upload_image(flow, encoded, **kwargs)

    monkeypatch.setattr(flow, 'upload_image', upload)
    await ProductionOrchestrator(flow, rate_limiter=changed_slot).tick()
    assert targets == [binding(tab=11), binding(tab=12)]
    assert current_target.get() is None
    for job in jobs:
        stored = await production.get_job(job['id'])
        assert stored['references'][0]['status'] == 'COMPLETED'
        assert len(stored['attempts']) == 1
        assert stored['attempts'][0]['status'] == 'COMPLETED'
    assert flow.images == flow.videos == []


@pytest.mark.parametrize('failure,code', [
    ('missing', 'FLOW_TARGET_UNVERIFIED'),
    ('project', 'FLOW_TARGET_UNVERIFIED'),
    ('account', 'FLOW_TARGET_ACCOUNT_MISMATCH'),
    ('ambiguous', 'FLOW_TARGET_AMBIGUOUS'),
    ('persist_refused', 'FLOW_TARGET_PERSIST_FAILED'),
    ('persist_exception', 'FLOW_TARGET_PERSIST_FAILED'),
])
async def test_upload_releases_unsent_claim_when_binding_changes_while_waiting(
        client, database, wiring, tmp_path, monkeypatch, failure, code):
    flow = wiring(TabsClient([bound()]))
    path = tmp_path / 'reference.png'
    path.write_bytes(b'fake image')
    job = await draft_job(client, flow_target=bound(),
                          references=[{'position': 1, 'local_path': str(path)}])
    await run(client, job)
    save = production.set_flow_target

    @asynccontextmanager
    async def changed_slot():
        flow.tabs = {
            'missing': [],
            'project': [bound(project=OTHER_PROJECT, tab=11, connection=NEW)],
            'account': [bound(account='/u/2', tab=11, connection=NEW)],
            'ambiguous': [bound(tab=11, connection=NEW), bound(tab=12, connection=NEW)],
        }.get(failure, [bound(tab=11, connection=NEW)])
        if failure.startswith('persist_'):
            monkeypatch.setattr(production, 'set_flow_target', AsyncMock(
                return_value=False, side_effect=RuntimeError('disk I/O error')
                if failure == 'persist_exception' else None))
        yield

    runner = ProductionOrchestrator(flow, rate_limiter=changed_slot)
    await runner.tick()
    stored = await production.get_job(job['id'])
    assert stored['status'] == 'WAITING_CONNECTION'
    assert code in stored['error']
    assert stored['flow_target'] == bound()
    assert stored['references'][0]['status'] == 'PENDING'
    assert len(stored['attempts']) == 1
    attempt = stored['attempts'][0]
    assert attempt['status'] == 'PENDING' and attempt['dispatched_at'] is None
    assert flow.uploads == flow.images == flow.videos == []
    assert current_target.get() is None

    monkeypatch.setattr(production, 'set_flow_target', save)
    flow.tabs = [bound(tab=11, connection=NEW)]
    runner.rate_limiter = no_delay
    await runner.tick()
    stored = await production.get_job(job['id'])
    assert stored['flow_target'] == bound(tab=11, connection=NEW)
    assert stored['references'][0]['status'] == 'COMPLETED'
    assert [entry['id'] for entry in stored['attempts']] == [attempt['id']]
    assert len(flow.uploads) == 1


async def test_adopted_target_only_polls_the_submitted_operation(client, database, wiring):
    """A reconnect never re-submits: the known operation id is polled again."""
    from agent.sdk.services import operations
    flow = wiring(TabsClient([bound(connection=OLD)]))
    job = await draft_job(client, flow_target=bound())
    operation_id = str(uuid4())
    db = await schema.get_db()
    request_id = await crud.insert_request(db, 'GENERATE_VIDEO', 'VERTICAL', project_id=PROJECT)
    await db.execute('UPDATE request SET request_id=? WHERE id=?', (operation_id, request_id))
    await db.commit()
    flow.tabs = [bound(tab=11, connection=NEW)]      # reconnected after the submit
    target = await flow_binding.resolve_job(flow, await production.get_job(job['id']), bound())
    assert target == bound(tab=11, connection=NEW)
    scene = {'id': str(uuid4()), '_project_id': PROJECT, 'vertical_image_media_id': REFERENCE,
             'prompt': 'Pan across the desk.', 'video_prompt': '0-3s: pan. 3-6s: zoom. 6-8s: hold.',
             'character_names': None}
    with target_scope(target):
        result = await operations.get_operations().generate_scene_video(scene, 'VERTICAL', request_id=request_id)
    assert 'error' not in result
    assert flow.videos == []                                     # no second submit
    assert ['eb1hJf' for rpc, _ in flow.calls if rpc == 'eb1hJf'] == []
    assert [rpc for rpc, _ in flow.calls] == ['poll']
    assert flow.polls[0][0]['operation']['name'] == operation_id
    assert all(binding == bound(tab=11, connection=NEW) for _, binding in flow.calls)
    assert current_target.get() is None


async def test_persist_exception_fails_closed_and_carries_the_verified_target(
        client, database, monkeypatch):
    """A binding that cannot be stored is not safe dispatch state."""
    flow = TabsClient([bound(tab=11, connection=NEW)])
    job = await draft_job(client, flow_target=bound())
    async def broken(*args, **kwargs):
        raise RuntimeError('database is locked')
    monkeypatch.setattr(production, 'set_flow_target', broken)
    with pytest.raises(flow_binding.FlowBindingError) as error:
        await flow_binding.resolve_job(flow, await production.get_job(job['id']), bound())
    assert error.value.code == 'FLOW_TARGET_PERSIST_FAILED'
    assert 'database is locked' in error.value.detail
    assert error.value.target == bound(tab=11, connection=NEW)
    assert (await production.get_job(job['id']))['flow_target'] == bound()


async def test_persist_refusal_fails_closed_while_the_row_is_still_stale(
        client, database, monkeypatch):
    """"No change" only means safe when the stored row really is the verified pair."""
    flow = TabsClient([bound(tab=11, connection=NEW)])
    job = await draft_job(client, flow_target=bound())
    monkeypatch.setattr(production, 'set_flow_target', AsyncMock(return_value=False))
    with pytest.raises(flow_binding.FlowBindingError) as error:
        await flow_binding.resolve_job(flow, await production.get_job(job['id']), bound())
    assert error.value.code == 'FLOW_TARGET_PERSIST_FAILED'
    assert error.value.target == bound(tab=11, connection=NEW)
    assert (await production.get_job(job['id']))['flow_target'] == bound()


async def test_an_already_stored_binding_is_not_rewritten(client, database, monkeypatch):
    """Re-resolving the stored pair must not look like a failed persistence."""
    flow = TabsClient([bound()])
    job = await draft_job(client, flow_target=bound())
    async def forbidden(*args, **kwargs):
        pytest.fail('an unchanged binding must not be rewritten')
    monkeypatch.setattr(production, 'set_flow_target', forbidden)
    target = await flow_binding.resolve_job(flow, await production.get_job(job['id']), bound())
    assert target == bound()


async def test_worker_holds_a_new_submit_when_the_binding_cannot_be_saved(
        client, database, wiring, monkeypatch):
    """A new generation is never submitted on a binding that was not persisted."""
    from agent.worker import processor
    flow = wiring(TabsClient([bound()]))
    job = await draft_job(client, flow_target=bound())
    await run(client, job)
    await ProductionOrchestrator(flow, rate_limiter=no_delay).tick()
    pending = await production._rows(database, "SELECT * FROM request WHERE status='PENDING'")
    assert pending, 'the orchestrator should have queued the image request'
    flow.tabs = [bound(tab=11, connection=NEW)]      # Chrome reconnected: stale pair
    async def broken(*args, **kwargs):
        raise RuntimeError('disk I/O error')
    monkeypatch.setattr(production, 'set_flow_target', broken)
    await processor._process_one(pending[0])
    row = await crud.get_request(pending[0]['id'])
    assert row['status'] == 'PENDING'
    assert 'FLOW_TARGET_PERSIST_FAILED' in row['error_message']
    assert flow.images == [] and flow.calls == []     # nothing was submitted
    assert (await production.get_job(job['id']))['flow_target'] == bound()


async def test_owned_operation_keeps_its_id_and_polls_when_the_binding_cannot_be_saved(
        client, database, wiring, monkeypatch):
    """An already-submitted operation is polled read-only; it is never re-submitted."""
    from agent.worker import processor
    flow = wiring(TabsClient([bound()]))
    job = await draft_job(client, flow_target=bound())
    await run(client, job)
    await ProductionOrchestrator(flow, rate_limiter=no_delay).tick()
    pending = await production._rows(database, "SELECT * FROM request WHERE status='PENDING'")
    assert pending and pending[0]['scene_id']
    request_id = pending[0]['id']
    operation_id = str(uuid4())
    await database.execute('UPDATE scene SET horizontal_image_media_id=? WHERE id=?',
                           (REFERENCE, pending[0]['scene_id']))
    await database.execute("UPDATE request SET type='GENERATE_VIDEO', request_id=? WHERE id=?",
                           (operation_id, request_id))
    await database.commit()
    flow.tabs = [bound(tab=11, connection=NEW)]      # Chrome reconnected: stale pair
    async def broken(*args, **kwargs):
        raise RuntimeError('database is locked')
    monkeypatch.setattr(production, 'set_flow_target', broken)
    await processor._process_one(await crud.get_request(request_id))
    row = await crud.get_request(request_id)
    assert row['request_id'] == operation_id         # the owned id is kept as-is
    assert row['status'] == 'COMPLETED'
    assert flow.videos == []                         # no second submit
    assert [rpc for rpc, _ in flow.calls] == ['poll']
    assert flow.polls[0][0]['operation']['name'] == operation_id
    assert all(value == bound(tab=11, connection=NEW) for _, value in flow.calls)
    assert current_target.get() is None
    assert (await production.get_job(job['id']))['flow_target'] == bound()


async def test_persist_failure_holds_then_a_restart_heals_and_resumes(
        client, database, wiring, monkeypatch):
    """Nothing was persisted, so a restart re-resolves the live tab and resumes."""
    from agent.worker import processor
    flow = wiring(TabsClient([bound()]))
    job = await draft_job(client, flow_target=bound())
    await run(client, job)
    flow.tabs = [bound(tab=11, connection=NEW)]      # reconnect before any submit
    original = production.set_flow_target
    broken = {'on': True}
    async def flaky(job_id, target):
        if broken['on']:
            raise RuntimeError('database is locked')
        return await original(job_id, target)
    monkeypatch.setattr(production, 'set_flow_target', flaky)
    runner = ProductionOrchestrator(flow, rate_limiter=no_delay)
    await runner.tick()
    held = await production.get_job(job['id'])
    assert held['status'] == 'WAITING_CONNECTION'
    assert 'FLOW_TARGET_PERSIST_FAILED' in held['error']
    assert held['flow_target'] == bound()            # the stale row is untouched
    assert flow.images == [] and flow.videos == []
    await schema.close_db()
    await schema.init_db()
    broken['on'] = False
    await runner.tick()
    healed = await production.get_job(job['id'])
    assert healed['flow_target'] == bound(tab=11, connection=NEW)
    assert healed['status'] != 'WAITING_CONNECTION'
    for request in await production._rows(await schema.get_db(),
                                          "SELECT * FROM request WHERE status='PENDING'"):
        await processor._process_one(request)
    assert ('ogiZ0b', bound(tab=11, connection=NEW)) in flow.calls
    assert flow.images and flow.videos == []
