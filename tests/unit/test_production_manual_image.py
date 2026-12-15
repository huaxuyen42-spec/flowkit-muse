"""Bước 1: local manual image upload publishes a MANUAL version without dispatch."""
import asyncio
import hashlib
import io
import json
import zipfile
from uuid import uuid4

import aiosqlite
import pytest
from PIL import Image

from agent.db import production, production_input, production_workflow as workflow
from tests.unit.test_production_input import plan
from tests.unit.test_production_phased import (
    client, database, generate_all_images, materialized, phased, review,  # noqa: F401
)


def image_bytes(width, height, color='purple'):
    buffer = io.BytesIO()
    Image.new('RGB', (width, height), color).save(buffer, 'PNG')
    return buffer.getvalue()


def url(batch, job):
    return f"/api/production/input-batches/{batch['id']}/phased/jobs/{job['job_id']}/image/upload"


async def upload(http, batch, item, raw, *, key=None, confirmed=False, mime='image/png', filename='manual.png', use_now=None):
    params = {'confirmed_ratio': str(confirmed)}
    if use_now is not None:
        params['use_immediately'] = str(use_now)
    if item['current_asset_id']:
        params['expected_asset_id'] = item['current_asset_id']
    return await http.post(url(batch, item), params=params, headers={'Idempotency-Key': key or str(uuid4())},
                           files={'file': (filename, raw, mime)})


async def request_count(db):
    return (await (await db.execute('SELECT count(*) FROM request')).fetchone())[0]


async def test_manual_upload_publishes_and_replays(phased, database):
    http, flow, runner = phased
    batch = await materialized(http, 1, review_mode='HYBRID', video_engine='MUSE')
    await generate_all_images(runner, batch)
    before = (await review(http, batch))['items'][0]
    dispatched = len(flow.images)

    raw = image_bytes(720, 1280)  # Exactly 9:16 for a vertical job.
    target = url(batch, before)
    assert (await http.post(target, content=raw)).status_code == 422, 'key required'
    mismatch = image_bytes(800, 600)
    response = await upload(http, batch, before, mismatch, key='manual-1')
    assert response.status_code == 422 and 'lệch tỷ lệ' in response.json()['detail']
    confirmed = await upload(http, batch, before, mismatch, key='manual-1', confirmed=True)
    assert confirmed.status_code == 200, confirmed.text

    item = confirmed.json()['items'][0]
    manual = item['versions'][-1]
    assert manual['image_engine'] == 'MANUAL' and manual['status'] == 'READY'
    assert item['selected_asset_id'] == manual['asset_id'] and item['selection'] == 'MANUAL'
    assert item['image_state'] == 'READY'
    assert item['can_upload_manual'] is True

    # Same key + same bytes: one receipt, no second version.
    replay = await upload(http, batch, before, mismatch, key='manual-1', confirmed=True)
    assert replay.status_code == 200
    assert len(replay.json()['items'][0]['versions']) == len(item['versions'])
    # Same key + different bytes: refused, nothing written.
    other = await upload(http, batch, before, raw, key='manual-1')
    assert other.status_code == 409
    # No new Flow dispatch ever happened.
    assert len(flow.images) == dispatched


async def test_manual_upload_only_for_flow_x_muse(phased, database):
    http, _, runner = phased
    batch = await materialized(http, 1)
    await generate_all_images(runner, batch)
    item = (await review(http, batch))['items'][0]
    response = await upload(http, batch, item, image_bytes(720, 1280))
    assert response.status_code == 409 and 'Flow x Muse' in response.json()['detail']


@pytest.mark.parametrize('state', ['FAILED', 'UNKNOWN'])
async def test_manual_upload_after_flow_failure_and_late_result(phased, database, state):
    http, flow, runner = phased
    batch = await materialized(http, 1, review_mode='HYBRID', video_engine='MUSE')
    await generate_all_images(runner, batch)
    job = await production.get_job(batch['jobs'][0]['id'])
    attempt = job['attempts'][-1]
    await database.execute("UPDATE request SET status='FAILED', media_id=NULL, output_url=NULL, error_message=? WHERE id=?",
                           (workflow.HOLD if state == 'UNKNOWN' else 'failed', attempt['request_id']))
    await database.execute("UPDATE production_asset SET status='FAILED',flow_media_id=NULL WHERE id=?", (attempt['output_asset_id'],))
    await database.execute("UPDATE production_attempt SET status=?,canonical_at=NULL WHERE id=?",
                           ('PROCESSING' if state == 'UNKNOWN' else 'FAILED', attempt['id']))
    await database.execute("UPDATE production_job SET status='FAILED',generated_image_asset_id=NULL,boundary_state=NULL WHERE id=?", (job['id'],))
    await database.commit()
    before = (await review(http, batch))['items'][0]
    assert before['image_state'] == state and before['can_upload_manual']
    pause_url = f"/api/production/input-batches/{batch['id']}/phased/pause"
    assert (await http.put(pause_url, json={'image_paused': True})).status_code == 200
    count = await request_count(database)
    response = await upload(http, batch, before, image_bytes(90, 160), use_now=True)
    assert response.status_code == 200, response.text
    selected = response.json()['items'][0]['selected_asset_id']
    assert not await workflow.generation_success(attempt['request_id'], str(uuid4()), 'https://example.com/late.png')
    await runner.tick()
    item = (await review(http, batch))['items'][0]
    assert [(v['version'], v['image_engine'], v['status']) for v in item['versions']] == [(1, 'FLOW', 'READY'), (2, 'MANUAL', 'READY')]
    assert item['selected_asset_id'] == selected and len(flow.images) == 1
    assert await request_count(database) == count
    assert (await http.get(pause_url)).json()['image_paused'] is True


@pytest.mark.parametrize('approved', [False, True])
async def test_upload_selection_checkbox_preserves_or_replaces_flow_image(phased, database, approved):
    http, _, runner = phased
    batch = await materialized(http, 1, review_mode='HYBRID', video_engine='MUSE')
    await generate_all_images(runner, batch)
    item = (await review(http, batch))['items'][0]
    flow_asset_id = item['selected_asset_id']
    if approved:
        selected = await http.post(url(batch, item).removesuffix('upload') + 'select', json={'asset_id': flow_asset_id})
        assert selected.status_code == 200, selected.text
        item = selected.json()['items'][0]
    assert item['selection'] == ('MANUAL' if approved else 'AUTO')
    count = await request_count(database)
    raw = image_bytes(90, 160)
    saved = await upload(http, batch, item, raw, use_now=False, key='preserve')
    assert saved.status_code == 200, saved.text
    kept = saved.json()['items'][0]
    assert kept['selected_asset_id'] == flow_asset_id and kept['selection'] == item['selection']
    assert kept['versions'][-1]['decision'] == 'PENDING' and kept['versions'][-1]['history_only']
    assert (await upload(http, batch, item, raw, use_now=True, key='preserve')).status_code == 409
    used = await upload(http, batch, kept, image_bytes(90, 160, 'green'), use_now=True)
    assert used.status_code == 200, used.text
    updated = used.json()['items'][0]
    assert updated['selected_asset_id'] == updated['current_asset_id'] != flow_asset_id
    assert updated['selection'] == 'MANUAL'
    assert [v['decision'] for v in updated['versions']] == ['PENDING', 'PENDING', 'APPROVED']
    assert (await review(http, batch))['items'][0]['selected_asset_id'] == updated['selected_asset_id']
    assert await request_count(database) == count


async def test_upload_history_only_without_prior_image_can_be_selected_later(phased, database):
    http, _, runner = phased
    batch = await materialized(http, 1, review_mode='HYBRID', video_engine='MUSE', video_prompt_mode='JSON', clip_prompts=[])
    item = (await review(http, batch))['items'][0]
    saved = await upload(http, batch, item, image_bytes(90, 160), use_now=False)
    assert saved.status_code == 200, saved.text
    item = saved.json()['items'][0]
    assert item['selected_asset_id'] is None and item['versions'][0]['history_only']
    await workflow.run_job(item['job_id'], 'IMAGE')
    await runner.tick()
    assert await request_count(database) == 0
    selected = await http.post(url(batch, item).removesuffix('upload') + 'select', json={'asset_id': item['current_asset_id']})
    assert selected.status_code == 200 and selected.json()['items'][0]['selected_asset_id'] == item['current_asset_id']


async def test_pristine_manual_job_skipped_by_batch_and_worker(phased, database):
    http, flow, runner = phased
    batch = await materialized(http, 2, review_mode='HYBRID', video_engine='MUSE')
    first, second = (await review(http, batch))['items']
    result = await upload(http, batch, first, image_bytes(90, 160))
    assert result.status_code == 200, result.text
    assert await request_count(database) == 0
    job = await workflow.run_job(first['job_id'], 'IMAGE')
    assert job['boundary_state'] == 'IMAGE_READY'
    await generate_all_images(runner, batch)
    job = await production.get_job(first['job_id'])
    assert [(a['image_engine'], a['request_id']) for a in job['attempts']] == [('MANUAL', None)]
    assert len(flow.images) == 1 and (await production.get_job(second['job_id']))['generated_image']


async def test_manual_zip_json_stale_export_and_clip_lock(phased, database):
    http, flow, _ = phased
    batch = await materialized(http, 1, review_mode='HYBRID', video_engine='MUSE',
                               video_prompt_mode='JSON', clip_prompts=[])
    item = (await review(http, batch))['items'][0]
    raw = image_bytes(90, 160)
    first = await upload(http, batch, item, raw)
    assert first.status_code == 200, first.text
    item = first.json()['items'][0]
    base = f"/api/production/input-batches/{batch['id']}/phased"
    zipped = await http.get(base + '/images/zip', params={'job_ids': item['job_id']})
    assert zipped.status_code == 200, zipped.text
    with zipfile.ZipFile(io.BytesIO(zipped.content)) as archive:
        assert archive.read(archive.namelist()[0]) == raw
    prompts = base + '/prompt-json'

    async def export_and_preview(expected):
        response = await http.post(prompts + '/export', json={'job_ids': [item['job_id']]})
        assert response.status_code == 200, response.text
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            product = manifest['products'][0]
            assert archive.read(product['image_filename']) == expected
            assert product['image_sha256'] == hashlib.sha256(expected).hexdigest()
        document = dict(schema_version='1.0', batch_manifest_id=manifest['batch_manifest_id'], products=[
            dict(item_key=product['item_key'], clips=[dict(position=1, prompt='Pan left')])])
        preview = await http.post(prompts + '/preview', json=document)
        assert preview.status_code == 200 and preview.json()['valid'], preview.text
        return dict(document=document, confirmed=True, preview_fingerprint=preview.json()['preview_fingerprint'])

    stale = await export_and_preview(raw)
    replacement = image_bytes(90, 160, 'green')
    historical = await upload(http, batch, item, image_bytes(90, 160, 'red'), use_now=False)
    assert historical.status_code == 200, historical.text
    assert not historical.json()['items'][0].get('ai_export_stale')
    second = await upload(http, batch, historical.json()['items'][0], replacement)
    assert second.status_code == 200, second.text
    item = second.json()['items'][0]
    assert item['selected_asset_id'] == item['current_asset_id'] and item['ai_export_stale']
    apply = lambda payload: http.post(prompts + '/apply', json=payload, headers={'Idempotency-Key': str(uuid4())})
    rejected = await apply(stale)
    assert rejected.status_code == 409, rejected.text
    fresh = await export_and_preview(replacement)
    assert not (await review(http, batch))['items'][0].get('ai_export_stale')
    applied = await apply(fresh)
    assert applied.status_code == 200, applied.text
    assert (await upload(http, batch, item, raw)).status_code == 409
    job = await production.get_job(item['job_id'])
    assert job['clips'][0]['prompt_asset_id'] == item['selected_asset_id']
    assert job['generated_image']['flow_media_id'] is None
    assert await request_count(database) == 0 and not flow.images


async def test_upload_rejects_other_batch_invalid_file_and_concurrent_duplicates(phased):
    http, _, _ = phased
    options = dict(review_mode='HYBRID', video_engine='MUSE')
    batch = await materialized(http, 1, **options)
    other = await materialized(http, 1, **options)
    item = (await review(http, batch))['items'][0]
    raw = image_bytes(90, 160)
    assert (await upload(http, other, item, raw)).status_code == 404
    corrupt = await upload(http, batch, item, b'corrupt', filename='Ảnh lỗi.jpg', mime='image/jpeg')
    assert corrupt.status_code == 422 and 'Không đọc được ảnh' in corrupt.json()['detail']
    assert (await upload(http, batch, item, b'x' * (20 * 1024 * 1024 + 1))).status_code == 413
    assert (await review(http, batch))['items'][0]['versions'] == []
    first, replay = await asyncio.gather(*(upload(http, batch, item, raw, key='same') for _ in range(2)))
    assert first.status_code == replay.status_code == 200
    assert len((await review(http, batch))['items'][0]['versions']) == 1
    assert (await upload(http, batch, item, raw)).status_code == 409  # Stale expected version, new key.


def test_manual_exif_rotation_only():
    from agent.db.production_manual_image import prepare
    original = Image.new('RGB', (160, 90), 'red')
    exif = original.getexif()
    exif[274] = 6
    output = io.BytesIO()
    original.save(output, 'PNG', exif=exif)
    rotated, _, metadata = prepare(output.getvalue())
    with Image.open(io.BytesIO(rotated)) as result:
        assert result.size == (90, 160) and result.getexif().get(274) is None
    assert not metadata['aspect_warning']


@pytest.mark.parametrize('filename,format,mode,progressive,rotation,mime', [
    ('vn-11134207-81ztc-mkfah6jqrvum27.jpg', 'JPEG', 'RGB', False, False, 'image/jpeg'),
    ('Ảnh chân dung có dấu.webp', 'WEBP', 'RGB', False, False, 'image/webp'),
    ('CMYK.jpg', 'JPEG', 'CMYK', False, False, 'image/jpeg'),
    ('Progressive.jpeg', 'JPEG', 'RGB', True, False, 'image/jpeg'),
    ('EXIF.jpg', 'JPEG', 'CMYK', False, True, 'image/jpeg'),
    ('WebP đội đuôi JPG.jpg', 'WEBP', 'RGB', False, False, 'image/jpeg'),
    ('PNG có khoảng trắng.png', 'PNG', 'RGB', False, False, 'application/octet-stream'),
])
async def test_upload_reads_real_image_bytes(phased, filename, format, mode, progressive, rotation, mime):
    http, _, _ = phased
    batch = await materialized(http, 1, review_mode='HYBRID', video_engine='MUSE')
    item = (await review(http, batch))['items'][0]
    original = Image.new(mode, (160, 90) if rotation else (90, 160))
    output = io.BytesIO()
    options = {}
    if progressive:
        options['progressive'] = True
    if rotation:
        exif = original.getexif()
        exif[274] = 6
        options['exif'] = exif
    original.save(output, format, **options)
    raw = output.getvalue()
    uploaded = await upload(http, batch, item, raw, mime=mime, filename=filename)
    assert uploaded.status_code == 200, uploaded.text
    version = uploaded.json()['items'][0]['versions'][0]
    assert not version['aspect_warning']
    stored = await http.get(version['preview_url'])
    assert stored.status_code == 200 and stored.headers['Content-Type'] == f'image/{format.lower()}'
    if not rotation:
        assert stored.content == raw
    with Image.open(io.BytesIO(stored.content)) as image:
        assert (image.format, image.mode, image.size) == (format, mode, (90, 160))
        assert image.getexif().get(274) is None
        assert bool(image.info.get('progressive')) == progressive


async def test_manual_upload_handles_bad_multipart_and_storage_failure(phased, monkeypatch):
    from agent.db import production_manual_image

    http, _, _ = phased
    batch = await materialized(http, 1, review_mode='HYBRID', video_engine='MUSE')
    item = (await review(http, batch))['items'][0]
    invalid = await http.post(url(batch, item), content=b'bad multipart', headers={
        'Idempotency-Key': 'bad-form', 'Content-Type': 'multipart/form-data; boundary=test'})
    assert invalid.status_code == 400 and 'không hợp lệ' in invalid.json()['detail']

    def storage_failure(_):
        raise OSError('simulated disk failure')

    monkeypatch.setattr(production_manual_image, 'job_dir', storage_failure)
    response = await upload(http, batch, item, image_bytes(90, 160))
    assert response.status_code == 503 and 'Làm mới' in response.json()['detail']
    assert not (await review(http, batch))['items'][0]['versions']


async def test_image_engine_old_batch_migration_defaults_flow(tmp_path):
    async with aiosqlite.connect(tmp_path / 'legacy.db') as db:
        await db.executescript("CREATE TABLE production_input_batch(id TEXT); INSERT INTO production_input_batch VALUES ('old');")
        await production_input.migrate(db)
        await production_input.migrate(db)
        assert (await (await db.execute('SELECT id,image_engine FROM production_input_batch')).fetchone()) == ('old', 'FLOW')


async def test_tab1_engine_config_create_patch_draft_edit_and_list(client):
    base = '/api/production/input-batches'
    values = plan(review_mode='HYBRID', video_engine='MUSE', kol_enabled=False, material='anime')
    response = await client.post(base, json={**values, 'image_engine': 'MUSE'}, headers={'Idempotency-Key': 'muse'})
    assert response.status_code == 422 and 'chỉ hỗ trợ Flow' in response.json()['detail']
    created = await client.post(base, json=values, headers={'Idempotency-Key': 'flow'})
    assert created.status_code == 201, created.text
    batch = created.json()
    path = base + '/' + batch['id']
    assert batch['image_engine'] == 'FLOW' and batch['material'] == 'realistic'
    for engine in ('MUSE', 'FLOW'):
        response = await client.patch(path, json={'image_engine': engine, 'expected_updated_at': batch['updated_at']})
        assert response.status_code == (422 if engine == 'MUSE' else 200), response.text
    assert (await client.get(path)).json()['image_engine'] == 'FLOW'
    assert any(b['id'] == batch['id'] and b['image_engine'] == 'FLOW' for b in (await client.get(base)).json())
    assert (await client.post(path + '/ref-a', files={'files': ('ref.png', image_bytes(90, 160), 'image/png')})).status_code == 201
    assert (await client.post(path + '/materialize', headers={'Idempotency-Key': 'materialize'})).status_code == 200
    edit = path + '/draft-edit'
    snapshot = (await client.get(edit)).json()
    assert snapshot['editable']
    for engine in ('MUSE', 'FLOW'):
        response = await client.patch(edit, json={**values, 'image_engine': engine, 'expected_revision': snapshot['revision']})
        assert response.status_code == (422 if engine == 'MUSE' else 200), response.text
    assert response.json()['batch']['image_engine'] == 'FLOW'
