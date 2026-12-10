"""Late-READY products re-enter the clip phase.

Mirrors Production batch ee1b03c2 (28 products; 24 completed clips; #08/#17/#25/#28
regenerated their images after the first continue). A failed regeneration that
Google itself rejected is provably unsent, so a newer READY version may replace
it; an unresolved (HOLD) send would block instead — see
``test_unresolved_image_send_blocks_regenerate_until_reconciled``.
No live Flow: only the Fake transport runs."""
import json

import pytest

from agent.db import crud, production, schema
from agent.db import production_auto_retry as auto_retry
from agent.db import production_phased as images
from agent.db import production_workflow as workflow
from agent.sdk.services import operations
from tests.unit.test_production_phased import (  # noqa: F401
    client, database, phased, materialized, generate_all_images)
from tests.unit.test_production_phased_clips import advance
from tests.unit.test_production_input import _settle


def _patch_poll(monkeypatch):
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)


async def _materialized_n(client, count, **overrides):
    """The shared fixture only uploads 4 fixed colors; scale to N distinct products."""
    from tests.unit.test_production_input import create_plan, picture
    batch = await create_plan(client, kol_enabled=False, review_mode='PHASED', **overrides)
    files = [('files', (f'p{n}.png', picture(((n * 9) % 256, 20, 60)), 'image/png')) for n in range(1, count + 1)]
    assert (await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files=files)).status_code == 201
    response = await client.post(f"/api/production/input-batches/{batch['id']}/materialize",
                                 headers={'Idempotency-Key': f'cont-{batch["id"]}'})
    assert response.status_code == 200, response.text
    return response.json()


async def _reject_latest_image(runner, batch, item):
    """A regeneration Google itself rejected: the attempt is terminal, provably
    unsent, and a newer version may replace it without duplicate-render risk."""
    await images.regenerate_image(batch['id'], item['job_id'], item['current_asset_id'])
    job = await production.get_job(item['job_id'])
    attempt = [a for a in job['attempts'] if a['stage'] == 'GENERATING_IMAGE'][-1]
    await workflow.generation_failure(attempt['request_id'],
                                      {'error': 'PUBLIC_ERROR_USER_QUOTA_REACHED'})
    await runner.tick()


async def test_unresolved_image_send_blocks_regenerate_until_reconciled(phased, monkeypatch):
    """§2 fail-closed: an unproven send (HOLD) blocks another paid attempt."""
    from agent.db.production_phased import PhasedError
    client, flow, runner = phased
    _patch_poll(monkeypatch)
    batch = await materialized(client, 1, clip_prompts=['A'])
    await generate_all_images(runner, batch)
    review = await _review(client, batch['id'])
    item = review['items'][0]
    await images.regenerate_image(batch['id'], item['job_id'], item['current_asset_id'])
    job = await production.get_job(item['job_id'])
    attempt = [a for a in job['attempts'] if a['stage'] == 'GENERATING_IMAGE'][-1]
    await workflow.generation_failure(attempt['request_id'],
                                      {'error': 'FLOW_TARGET_CONNECTION_MISMATCH'})
    await runner.tick()
    with pytest.raises(PhasedError, match='chưa được xác định'):
        await images.regenerate_image(batch['id'], item['job_id'], item['current_asset_id'])


async def _review(client, batch_id):
    return (await client.get(f"/api/production/input-batches/{batch_id}/phased/review")).json()


async def _video_request_counts(job_ids):
    counts = {}
    async with schema._db_lock:
        db = await schema.get_db()
        for job_id in job_ids:
            cur = await db.execute("""SELECT COUNT(*) FROM request r JOIN production_attempt a
                ON a.request_id = r.id WHERE a.job_id=? AND a.stage='GENERATING_CLIPS'""", (job_id,))
            counts[job_id] = (await cur.fetchone())[0]
    return counts


async def test_late_ready_products_reenter_clip_phase(phased, monkeypatch):
    client, flow, runner = phased
    _patch_poll(monkeypatch)
    batch = await _materialized_n(client, 28, clip_prompts=['A', 'B'])
    await generate_all_images(runner, batch)
    review = await _review(client, batch['id'])
    stragglers = {review['items'][index]['job_id'] for index in (7, 16, 24, 27)}  # #08 #17 #25 #28
    healthy = [i['job_id'] for i in review['items'] if i['job_id'] not in stragglers]
    assert len(healthy) == 24

    # The 4 stragglers' regenerations are rejected → no usable image at continue time.
    for item in list(review['items']):
        if item['job_id'] in stragglers:
            await _reject_latest_image(runner, batch, item)

    # First continue: exactly the 24 healthy products transition.
    first = await advance(client, batch)
    assert len(first['transitioned_job_ids']) == 24
    assert not (set(first['transitioned_job_ids']) & stragglers)
    await _settle(runner, batch['jobs'])
    assert len(flow.videos) == 48  # 24 products × clips A/B
    blocked = await _review(client, batch['id'])
    assert blocked['eligible_count'] == 0 and not blocked['can_continue']
    late_items = [i for i in blocked['items'] if not i['clips_started']]
    assert len(late_items) == 4  # not-READY-for-video products are never included

    # Late success: the 4 regenerate their images to a NEWER READY version.
    for item in late_items:
        await images.regenerate_image(batch['id'], item['job_id'], item['current_asset_id'])
    await _settle(runner, batch['jobs'])
    recovered = await _review(client, batch['id'])
    late_items = [i for i in recovered['items'] if not i['clips_started']]
    assert len(late_items) == 4
    assert all(i['ready_for_video'] and i['image_state'] == 'READY' for i in late_items)
    assert recovered['eligible_count'] == 4 and recovered['can_continue']

    # Second continue: exactly the 4 late products transition, nothing re-runs.
    before_counts = await _video_request_counts(healthy)
    second = await advance(client, batch)
    assert set(second['transitioned_job_ids']) == stragglers
    await _settle(runner, batch['jobs'])
    assert len(flow.videos) == 56  # 48 kept + 4 × clips A/B
    assert await _video_request_counts(healthy) == before_counts  # no duplicate work

    # Third continue is a no-op: repeated clicks create no new requests.
    third = await advance(client, batch)
    assert third['transitioned_job_ids'] == []
    await _settle(runner, batch['jobs'])
    assert len(flow.videos) == 56

    # Nothing re-finalized, nothing reset: every job rests at the clip boundary.
    for job in batch['jobs']:
        detail = await production.get_job(job['id'])
        assert detail['boundary_state'] == 'CLIPS_READY' and detail['final_video'] is None


async def test_auto_retry_requeues_only_the_missing_clip(phased, monkeypatch):
    """A product missing only clip B gets exactly one new request for B; the
    finished clip A and its result are never touched."""
    client, flow, runner = phased
    _patch_poll(monkeypatch)
    batch = await materialized(client, 1, clip_prompts=['A', 'B'])
    await generate_all_images(runner, batch)
    await advance(client, batch)
    await _settle(runner, batch['jobs'])
    job_id = batch['jobs'][0]['id']
    assert len(flow.videos) == 2
    job = await production.get_job(job_id)
    clip_a, clip_b = job['clips']
    kept_request, kept_asset = clip_a['current_request_id'], clip_a['output_asset_id']

    # Clip B fails terminally with the durable named-rejection marker the real
    # failure policy writes (never a raw transport message) and loses its output.
    # All writes share the transaction's db handle: crud helpers would re-acquire
    # the same asyncio lock (the fixture aliases crud._db_lock to schema's).
    rejected = 'PRODUCTION_REJECTED: Flow rejected or failed the production generation.'
    async with workflow.transaction() as db:
        await workflow._update(db, 'request', clip_b['current_request_id'],
                               status='FAILED', error_message=rejected)
        attempt = next(a for a in (await production._get_job(db, job_id))['attempts']
                       if a['clip_id'] == clip_b['id'])
        await workflow._update(db, 'production_attempt', attempt['id'], status='FAILED', error=rejected)
        await workflow._update(db, 'production_asset', attempt['output_asset_id'], status='FAILED')
        await workflow._update(db, 'production_clip', clip_b['id'], status='FAILED', output_asset_id=None)
    await runner.tick()

    # Auto Retry ON: one scan submits exactly ONE regeneration — clip B only.
    await auto_retry.save_config(batch['id'], video_enabled=True, max_attempts=5, interval_seconds=30)
    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    counts = await _video_request_counts([job_id])
    assert counts[job_id] == 3  # A + B + one auto retry for B
    await _settle(runner, batch['jobs'])
    assert len(flow.videos) == 3  # clip A was never regenerated
    job = await production.get_job(job_id)
    assert job['clips'][0]['current_request_id'] == kept_request
    assert job['clips'][0]['output_asset_id'] == kept_asset
    assert job['clips'][1]['status'] == 'COMPLETED'
