import hashlib
import json
from uuid import uuid4

import httpx
import pytest

from agent.db import (production, production_batch, production_input, production_muse_image, production_muse_scheduler,
                      production_phased_pause)
from agent.services import muse_image
from agent.services.muse_client import MuseGatewayClient
from tests.unit.test_production_input import plan
from tests.unit.test_production_manual_image import image_bytes, request_count
from tests.unit.test_production_phased import client, database, phased, review  # noqa: F401


@pytest.mark.parametrize('outcome', ['success', 'lost_ack', 'unknown'])
async def test_muse_image_dispatch(phased, database, monkeypatch, outcome):
    http, flow, _ = phased
    monkeypatch.setattr(muse_image, 'enabled', lambda: True)
    base = '/api/production/input-batches'
    created = await http.post(base, json=plan(review_mode='HYBRID', video_engine='MUSE', image_engine='MUSE',
                              flowkit_project_id=None, orientation='VERTICAL', video_prompt_mode='JSON', clip_prompts=[]),
                              headers={'Idempotency-Key': str(uuid4())})
    assert created.status_code == 201, created.text
    data = created.json()
    batch_id = data['id']
    assert data['flowkit_project_id'] == muse_image.LOCAL_PROJECT_ID and data['image_engine'] == 'MUSE'
    path = f'{base}/{batch_id}'
    for lane, color in [('ref-a', 'purple'), ('kol', 'pink')]:
        uploaded = await http.request('POST' if lane == 'ref-a' else 'PUT', path + '/' + lane,
                                      files={'files': ('ref.png', image_bytes(120, 200, color), 'image/png')})
        assert uploaded.is_success, uploaded.text
    result = await http.post(path + '/materialize', headers={'Idempotency-Key': str(uuid4())})
    assert result.status_code == 200, result.text
    job_id = result.json()['items'][0]['job_id']

    posts = []
    requests = []
    output = image_bytes(300, 500, 'blue')
    receipt = {'id': 'task_' + 'a' * 20, 'account_id': 'dev-account', 'sent': False, 'status': 'queued'}
    filename = 'a' * 32 + '.png'

    def send(request):
        requests.append(request.url.path)
        if request.url.path == '/admin/accounts':
            return httpx.Response(200, json={'accounts': [{'id': 'dev-account', 'enabled': True, 'ok': True, 'busy': False}]})
        if request.method == 'POST':
            posts.append(request.headers['Idempotency-Key'])
            body = json.loads(request.content)
            assert body['account_id'] == 'dev-account' and body['reference_roles'] == ['KOL', 'REF_A']
            assert (body['n'], body['aspect_ratio']) == (1, '9:16')
            if outcome == 'lost_ack':
                raise httpx.ReadTimeout('fixture lost ACK')
            return httpx.Response(202, json=receipt)
        if request.url.path.startswith('/v1/media/'):
            return httpx.Response(200, content=output, headers={'Content-Type': 'image/png'})
        assert request.headers['Idempotency-Key'] == posts[0]
        if outcome == 'unknown':
            return httpx.Response(200, json=dict(receipt, sent=True, status='failed', error_code='UNKNOWN_AFTER_SEND'))
        return httpx.Response(200, json=dict(receipt, sent=True, status='completed', result={
            'filename': filename, 'mime': 'image/png', 'bytes': len(output), 'width': 300, 'height': 500,
            'sha256': hashlib.sha256(output).hexdigest(),
        }))

    gateway = MuseGatewayClient('http://127.0.0.1:18612', 'fixture-key', transport=httpx.MockTransport(send))
    await production_muse_scheduler.set_accounts(batch_id, ['dev-account'], client=gateway)
    execution = await production_input.execute(batch_id, 'IMAGE', str(uuid4()))
    await production_batch.dispatch_batch(execution['batch']['id'])
    await production_phased_pause.save_state(batch_id, image_paused=True)
    await production_muse_image.tick(gateway)
    assert not posts
    await production_phased_pause.save_state(batch_id, image_paused=False)
    await database.execute('''INSERT INTO production_muse_task(id,attempt_id,idempotency_key,job_id,prompt,account_id,aspect_ratio,duration_sec)
        VALUES ('fixture-video','video-attempt','video-key',?,'video','dev-account','9:16',8)''', (job_id,))
    await database.commit()
    await production_muse_image.tick(gateway)
    assert not posts
    await database.execute("UPDATE production_muse_task SET status='COMPLETED' WHERE id='fixture-video'")
    await database.commit()
    await production_muse_image.tick(gateway)
    assert await production_muse_image.busy(database) == {'dev-account'}
    assert (await production_muse_scheduler.state(batch_id, client=gateway))['accounts'][0]['occupied']
    from agent.db import production_muse_pipeline
    from agent.db.production_muse import MuseTaskError
    from agent.services import muse_adapter

    async def existing_clip(*args):
        return {}, {}, {}

    with monkeypatch.context() as lease_check:
        lease_check.setattr(muse_adapter, 'require_dispatch_allowed', lambda: None)
        lease_check.setattr(production_muse_pipeline, '_batch_and_job', existing_clip)
        with pytest.raises(MuseTaskError) as blocked:
            await production_muse_pipeline.generate_clip(batch_id, job_id, 'fixture-clip', 'dev-account', client=gateway)
        assert blocked.value.code == 'MUSE_ACCOUNT_BUSY'
    assert len(posts) == 1
    await production_phased_pause.save_state(batch_id, image_paused=True)
    await production_muse_image.tick(gateway)
    await production_muse_image.tick(gateway)
    assert len(posts) == 1 and await request_count(database) == 0 and not flow.images
    if outcome == 'lost_ack':
        assert '/v1/images/tasks/by-key' in requests
    item = (await review(http, data))['items'][0]
    assert item['versions'][0]['image_engine'] == 'MUSE'
    if outcome == 'unknown':
        assert item['image_state'] == 'UNKNOWN' and not item['can_regenerate']
        assert await production_muse_image.busy(database) == {'dev-account'}
    else:
        asset = (await production.get_job(job_id))['generated_image']
        assert asset['flow_media_id'] is None
        assert (asset['metadata']['width'], asset['metadata']['height']) == (768, 1376)
        assert item['image_state'] == 'READY'
        assert not await production_muse_image.busy(database)
