"""One KOL upload per input batch: later jobs reuse the first verified media id.

Real SQLite + HTTP + orchestrator/worker with Google replaced by a fake; no
Flow RPC is sent. Ref A uploads deliberately stay one per job.
"""
import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from agent.db import crud, production, production_batch, production_input, production_workflow as workflow, schema
from agent.sdk.services import operations
from agent.services.production_orchestrator import ProductionOrchestrator
from tests.unit.test_production_input import _settle, client, create_plan, database, picture  # noqa: F401
from tests.unit.test_production_orchestrator import FakeFlow, no_delay


class CountingFlow(FakeFlow):
    """Unique media id per upload; optionally leaves the first KOL upload unclear."""

    def __init__(self, kol_b64=None, unclear_kol=0):
        super().__init__()
        self.kol_b64 = kol_b64
        self.unclear_kol = unclear_kol
        self.kol_uploads = []
        self.ref_uploads = []

    async def upload_image(self, encoded, **kw):
        self.uploads.append(kw)
        media_id = str(uuid4())
        if encoded == self.kol_b64:
            self.kol_uploads.append(media_id)
            if self.unclear_kol:
                self.unclear_kol -= 1
                raise TimeoutError('no acknowledgement')
        else:
            self.ref_uploads.append(media_id)
        return {'status': 200, '_mediaId': media_id}


@pytest.fixture
def flow_runtime(monkeypatch):
    monkeypatch.setattr(crud, '_db_lock', schema._db_lock)
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)

    def build(flow):
        monkeypatch.setattr(operations, '_ops', operations.OperationService(flow, None))
        return ProductionOrchestrator(flow, rate_limiter=no_delay)
    return build


async def _batch(client, refs, kol_color='yellow', name='Shared KOL'):
    batch = await create_plan(client, name=name)
    files = [('files', (f'{name}-{n}.png', picture(color), 'image/png')) for n, color in enumerate(refs, 1)]
    assert (await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files=files)).status_code == 201
    batch = (await client.put(f"/api/production/input-batches/{batch['id']}/kol",
                              files={'files': ('kol.png', picture(kol_color), 'image/png')})).json()
    kol_b64 = base64.b64encode(Path(batch['kol_asset']['local_path']).read_bytes()).decode('ascii')
    jobs = (await client.post(f"/api/production/input-batches/{batch['id']}/materialize",
                              headers={'Idempotency-Key': f'{name}-materialize'})).json()['jobs']
    return batch, jobs, kol_b64


async def _run_images(batch, jobs, runner, key):
    result = await production_input.execute(batch['id'], 'IMAGE', key)
    await production_batch.dispatch_batch(result['batch']['id'])
    await _settle(runner, jobs)


def _kol(job):
    return next(ref for ref in job['references'] if ref['reference_role'] == 'KOL')


async def test_batch_uploads_kol_once_and_every_job_reuses_it(client, database, flow_runtime):
    batch, jobs, kol_b64 = await _batch(client, ('red', 'blue', 'green'))
    flow = CountingFlow(kol_b64)
    await _run_images(batch, jobs, flow_runtime(flow), 'shared-kol-image')

    saved = [await production.get_job(job['id']) for job in jobs]
    assert len(flow.kol_uploads) == 1 and len(flow.ref_uploads) == 3
    assert len(flow.images) == 3
    assert all(job['generated_image']['status'] == 'COMPLETED' for job in saved)
    kol_assets = [_kol(job) for job in saved]
    assert {asset['flow_media_id'] for asset in kol_assets} == {flow.kol_uploads[0]}
    assert all(asset['status'] == 'COMPLETED' for asset in kol_assets)
    owners = [asset for asset in kol_assets if 'shared_kol_from_asset_id' not in asset['metadata']]
    assert len(owners) == 1
    assert all(asset['metadata']['shared_kol_from_asset_id'] == owners[0]['id']
               for asset in kol_assets if asset is not owners[0])
    # Only the owner has upload history; reusing jobs never created a KOL attempt.
    kol_attempts = [a for job in saved for a in job['attempts']
                    if a['stage'] == 'PREPARING' and a['asset_id'] in {k['id'] for k in kol_assets}]
    assert [a['asset_id'] for a in kol_attempts] == [owners[0]['id']]
    # Every image request carries the shared KOL media id as a reference input.
    assert all(flow.kol_uploads[0] in json.dumps(call, default=str) for call in flow.images)


async def test_identical_ref_a_images_still_upload_per_job(client, database, flow_runtime):
    batch, jobs, kol_b64 = await _batch(client, ('red', 'red'), name='Same product')
    flow = CountingFlow(kol_b64)
    await _run_images(batch, jobs, flow_runtime(flow), 'same-product-image')
    assert len(flow.ref_uploads) == 2 and len(flow.kol_uploads) == 1
    ref_media = {next(r for r in (await production.get_job(job['id']))['references']
                      if r['reference_role'] == 'REF_A')['flow_media_id'] for job in jobs}
    assert len(ref_media) == 2


async def test_separate_batches_never_share_kol_media(client, database, flow_runtime):
    first, first_jobs, kol_b64 = await _batch(client, ('red', 'blue'), name='Batch one')
    second, second_jobs, _ = await _batch(client, ('green', 'white'), name='Batch two')
    flow = CountingFlow(kol_b64)
    runner = flow_runtime(flow)
    await _run_images(first, first_jobs, runner, 'batch-one-image')
    await _run_images(second, second_jobs, runner, 'batch-two-image')
    # Same KOL bytes, two batches: one upload each, never borrowed across batches.
    assert len(flow.kol_uploads) == 2
    first_ids = {_kol(await production.get_job(j['id']))['flow_media_id'] for j in first_jobs}
    second_ids = {_kol(await production.get_job(j['id']))['flow_media_id'] for j in second_jobs}
    assert first_ids == {flow.kol_uploads[0]} and second_ids == {flow.kol_uploads[1]}


async def test_unclear_kol_upload_holds_siblings_without_duplicate(client, database, flow_runtime):
    batch, jobs, kol_b64 = await _batch(client, ('red', 'blue', 'green'), name='Unclear KOL')
    flow = CountingFlow(kol_b64, unclear_kol=1)
    runner = flow_runtime(flow)
    result = await production_input.execute(batch['id'], 'IMAGE', 'unclear-kol-image')
    await production_batch.dispatch_batch(result['batch']['id'])
    for _ in range(6):
        await runner.tick()
    saved = [await production.get_job(job['id']) for job in jobs]
    assert len(flow.kol_uploads) == 1 and len(flow.images) == 0
    assert all(job['status'] == 'WAITING_CONNECTION' and job['current_stage'] == 'PREPARING' for job in saved)
    assert sum(job['error'] == workflow.SHARED_KOL_WAIT for job in saved) == 2
    assert all(not _kol(job).get('flow_media_id') for job in saved)

    # The bounded hold expires: the owner closes its unclear attempt and sends
    # ONE fresh upload; the siblings then reuse it.
    owner = next(job for job in saved if job['error'] != workflow.SHARED_KOL_WAIT)
    unclear = next(a for a in owner['attempts'] if a['asset_id'] == _kol(owner)['id'])
    old = (datetime.now(timezone.utc) - timedelta(seconds=workflow.UPLOAD_VERIFY_TIMEOUT + 5)).strftime('%Y-%m-%dT%H:%M:%SZ')
    async with workflow.transaction() as db:
        await db.execute('UPDATE production_attempt SET dispatched_at=? WHERE id=?', (old, unclear['id']))
    await _settle(runner, jobs)
    saved = [await production.get_job(job['id']) for job in jobs]
    assert len(flow.kol_uploads) == 2 and len(flow.images) == 3
    assert {_kol(job)['flow_media_id'] for job in saved} == {flow.kol_uploads[1]}
    history = [a for a in (await production.get_job(owner['id']))['attempts'] if a['asset_id'] == _kol(owner)['id']]
    assert [a['status'] for a in history] == ['FAILED', 'COMPLETED']


async def test_other_flow_target_or_retargeted_sibling_is_not_borrowed(client, database):
    batch, jobs, _ = await _batch(client, ('red', 'blue'), name='Scoped KOL')
    owner, other = [await production.get_job(job['id']) for job in jobs]
    media_id = str(uuid4())
    target = json.dumps({'project_id': str(uuid4()), 'account_path': '/u/1', 'tab_id': 1,
                         'connection_id': str(uuid4())})
    async with workflow.transaction() as db:
        await workflow._update(db, 'production_asset', _kol(owner)['id'], flow_media_id=media_id, status='COMPLETED')
        assert (await workflow._shared_kol(db, other, _kol(other)))[0] == 'READY'
        # A different Flow project/account must upload its own copy.
        await db.execute('UPDATE production_job SET flow_target=? WHERE id=?', (target, owner['id']))
        assert await workflow._shared_kol(db, other, _kol(other)) == (None, None)
        await db.execute('UPDATE production_job SET flow_target=NULL WHERE id=?', (owner['id'],))
        # A retargeted sibling's stored id belongs to its old project: never borrowed.
        await db.execute("""INSERT INTO production_retarget_job (batch_id,job_id,status,target_key,updated_at)
            VALUES (?,?,?,?,?)""", (batch['id'], owner['id'], 'DONE', 'x|', crud._now()))
        assert await workflow._shared_kol(db, other, _kol(other)) == (None, None)
        # Ref A is never shared, even when the sibling's media is ready.
        ref_a = next(r for r in other['references'] if r['reference_role'] == 'REF_A')
        assert await workflow._shared_kol(db, other, ref_a) == (None, None)
