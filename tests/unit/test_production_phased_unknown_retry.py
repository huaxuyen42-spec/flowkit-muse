"""Image replacement keeps uncertain sends historical in all review modes."""
import asyncio
from uuid import uuid4

import pytest

from agent.db import crud, production, production_workflow as workflow
from agent.db import production_auto_retry as auto_retry
from agent.services.production_eligibility import image_guard
from tests.unit.test_production_phased import (
    phased, client, database, materialized, generate_all_images, review,
)
from tests.unit.test_production_phased_pause import IMAGE_MODES


@pytest.mark.parametrize('accept', [False, True])
@pytest.mark.parametrize('attempt_status', ['FAILED', 'PROCESSING'])
@pytest.mark.parametrize('mode', IMAGE_MODES)
async def test_unknown_requires_explicit_acceptance(phased, database, accept, attempt_status, mode):
    client, flow, runner = phased
    batch = await materialized(client, 1, **mode)
    await generate_all_images(runner, batch)
    item = (await review(client, batch))['items'][0]
    job = await production.get_job(item['job_id'])
    old = [a for a in job['attempts'] if a['stage'] == 'GENERATING_IMAGE'][-1]
    await database.execute("UPDATE request SET status='FAILED',media_id=NULL,output_url=NULL,error_message=? WHERE id=?",
                           (workflow.HOLD, old['request_id']))
    await database.execute("UPDATE production_attempt SET status=?,canonical_at=NULL WHERE id=?", (attempt_status, old['id']))
    await database.execute("UPDATE production_asset SET status='FAILED',flow_media_id=NULL WHERE id=?", (old['output_asset_id'],))
    await database.execute("UPDATE production_job SET generated_image_asset_id=NULL,approved_image_asset_id=NULL,status='FAILED' WHERE id=?", (job['id'],))
    await database.commit()
    item = (await review(client, batch))['items'][0]
    assert item['regenerate_requires_confirmation'] is True
    from agent.db.production_phased import regenerate_image, PhasedError
    with pytest.raises(PhasedError):
        await regenerate_image(batch['id'], job['id'], item['current_asset_id'], auto=True, accept_unknown=True)
    url = f"/api/production/input-batches/{batch['id']}/phased/jobs/{job['id']}/image/regenerate"
    body = {'expected_asset_id': item['current_asset_id'], 'accept_unknown': accept}
    responses = await asyncio.gather(client.post(url, json=body), client.post(url, json=body))
    assert sorted(r.status_code for r in responses) == ([202, 409] if accept else [409, 409])
    updated = await production.get_job(job['id'])
    images = [a for a in updated['attempts'] if a['stage'] == 'GENERATING_IMAGE']
    assert len(images) == (2 if accept else 1)
    if not accept:
        assert not images[0]['superseded_by_attempt_id']
        return
    new = images[-1]
    assert images[0]['superseded_by_attempt_id'] == new['id']
    assert images[0]['status'] == attempt_status
    assert 'remote cancellation is not confirmed' in images[0]['error']
    assert not (await image_guard(database, updated))[0], 'Retarget must not treat the old send as rejected'
    assert await workflow.claim_generation(old['request_id']) is False
    assert await workflow.generation_success(old['request_id'], str(uuid4()), 'https://example.com/old.png') is False
    state = (await review(client, batch))['items'][0]
    assert state['selected_asset_id'] is None, 'late old success cannot become in-use while new request runs'
    assert await workflow.generation_success(new['request_id'], str(uuid4()), 'https://example.com/new.png') is True
    await runner.tick()
    state = (await review(client, batch))['items'][0]
    assert state['selected_asset_id'] == new['output_asset_id']
    assert await workflow.generation_success(old['request_id'], str(uuid4()), 'https://example.com/late-again.png') is False
    assert (await review(client, batch))['items'][0]['selected_asset_id'] == new['output_asset_id']
    updated = await production.get_job(job['id'])
    assert updated['generated_image_asset_id'] != old['output_asset_id']
    assert len(flow.images) == 1, 'test never dispatched replacement to a live service'


async def test_unknown_auto_retry_keeps_limits_and_respects_known_operation(phased, database):
    client, _, runner = phased
    batch = await materialized(client, 1, review_mode='HYBRID', video_engine='MUSE')
    await generate_all_images(runner, batch)
    item = (await review(client, batch))['items'][0]
    from agent.db.production_phased import regenerate_image
    await regenerate_image(batch['id'], item['job_id'], item['current_asset_id'])

    async def hold_latest(*, operation_id=None):
        job = await production.get_job(item['job_id'])
        attempt = [a for a in job['attempts'] if a['stage'] == 'GENERATING_IMAGE'][-1]
        assert await workflow.claim_generation(attempt['request_id']) is True
        await workflow.generation_failure(attempt['request_id'], {'error': 'provider timed out'})
        await database.execute('''UPDATE production_attempt SET dispatched_at='2020-01-01T00:00:00Z',
            operation_started_at='2020-01-01T00:00:00Z', external_operation_id=? WHERE id=?''',
                               (operation_id, attempt['id']))
        await database.commit()
        return attempt

    old = await hold_latest(operation_id=str(uuid4()))
    await auto_retry.save_config(batch['id'], image_enabled=True, max_attempts=1)
    await auto_retry.scan(force=True)
    assert (await review(client, batch))['items'][0]['auto_count'] == 0

    await database.execute('UPDATE production_attempt SET external_operation_id=NULL WHERE id=?', (old['id'],))
    await database.commit()
    await auto_retry.scan(force=True)
    replacement = await hold_latest()
    assert replacement['auto_retry'] == 1
    assert (await crud.get_request(old['request_id']))['error_message'] == workflow.HOLD
    await auto_retry.scan(force=True)
    item_after = (await review(client, batch))['items'][0]
    assert item_after['auto_count'] == 1
    assert len(item_after['versions']) == 3
