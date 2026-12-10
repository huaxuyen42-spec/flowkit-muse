"""PHASED JSON manifests and atomic prompt binding. No remote calls or execution."""
import hashlib
import io
import json
import zipfile
from uuid import UUID, uuid4, uuid5

from PIL import Image

from agent.db import crud, production, production_phased as phased, production_retarget, schema
from agent.db.production_management import assert_not_cleaning
from agent.db.production_workflow import transaction


async def migrate(db):
    await db.executescript('''
        CREATE TABLE IF NOT EXISTS production_prompt_manifest (
            id TEXT PRIMARY KEY,
            batch_id TEXT NOT NULL REFERENCES production_input_batch(id) ON DELETE CASCADE,
            manifest TEXT NOT NULL CHECK(json_valid(manifest))
        );
        CREATE TABLE IF NOT EXISTS production_prompt_receipt (
            idempotency_key TEXT PRIMARY KEY,
            batch_id TEXT NOT NULL REFERENCES production_input_batch(id) ON DELETE CASCADE,
            request_fingerprint TEXT NOT NULL,
            result TEXT NOT NULL CHECK(json_valid(result))
        );
    ''')
    columns = {r[1] for r in await (await db.execute('PRAGMA table_info(production_clip)')).fetchall()}
    for name in ('prompt_manifest_id', 'prompt_item_key', 'prompt_asset_id'):
        if name not in columns:
            await db.execute(f'ALTER TABLE production_clip ADD COLUMN {name} TEXT')
    await db.commit()


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


async def _batch(db, batch_id):
    batch = await production._one(db, 'SELECT * FROM production_input_batch WHERE id=?', (batch_id,))
    if not batch:
        raise phased.PhasedError('Không tìm thấy lô.', 404)
    from agent.models.production import json_prompts_allowed
    if (not json_prompts_allowed(batch['review_mode'], batch['video_engine'])
            or batch['video_prompt_mode'] != 'JSON' or not batch['materialized_at']):
        raise phased.PhasedError('Chỉ hỗ trợ lô PHASED hoặc Flow x Muse + JSON đã tạo job.')
    await production_retarget.require_unlocked(db, batch_id)
    return batch


async def _eligible(db, batch_id, job_id, record=None):
    item, job = await phased._phased_job(db, batch_id, job_id)
    if not item:
        raise phased.PhasedError('Job không còn thuộc lô.')
    await assert_not_cleaning(db, job_id)
    lane = (job.get('review_mode'), job['video_engine'])
    if (job.get('video_prompt_mode') != 'JSON' or lane not in (('PHASED', 'FLOW'), ('HYBRID', 'MUSE'))
            or job['execution_target'] != 'IMAGE'
            or job['status'] != 'DRAFT' or job['current_stage'] != 'GENERATING_IMAGE'
            or job['boundary_state'] != 'IMAGE_READY' or job['archived_at']
            or job['clips'] or job['final_video_asset_id']
            or any(a['stage'] == 'GENERATING_CLIPS' for a in job['attempts'])):
        raise phased.PhasedError('Job đã có prompt, đã chuyển giai đoạn hoặc không đủ điều kiện cập nhật.')
    versions = await phased._image_versions(db, job)
    selected, selection = phased._selection(job, versions)
    if not selected or phased._image_state(job, versions, selection) != 'READY':
        raise phased.PhasedError('Ảnh đang dùng chưa READY hoặc đang tạo lại.')
    for version in versions:
        attempt = version['_attempt']
        if (version['status'] in ('GENERATING', 'UNKNOWN')
                and not attempt.get('superseded_by_attempt_id')):
            raise phased.PhasedError('Còn operation ảnh chưa xác định kết quả.')
    if record and (record['selected_asset_id'] != selected['asset_id']
                   or record['image_version'] != selected['version']
                   or record['flowkit_video_id'] != job['flowkit_video_id']
                   or record['flow_target'] != job.get('flow_target')
                   or record['image_scene_id'] != job.get('image_scene_id')):
        raise phased.PhasedError('Ảnh hoặc target đã thay đổi từ lúc export; xuất gói AI mới.')
    video = await production._one(db, 'SELECT * FROM video WHERE id=?', (job['flowkit_video_id'],))
    scene = await production._one(db, 'SELECT * FROM scene WHERE id=?', (job['image_scene_id'],))
    if (not video or not scene or scene['video_id'] != video['id']
            or scene['parent_scene_id'] or scene['chain_type'] != 'ROOT'):
        raise phased.PhasedError('Mapping ảnh không còn hợp lệ.')
    external = await production._one(db, '''SELECT 1 FROM production_job WHERE id<>? AND
        (flowkit_video_id=? OR image_scene_id IN(SELECT id FROM scene WHERE video_id=?))
        UNION SELECT 1 FROM production_clip WHERE job_id<>? AND flowkit_scene_id IN(SELECT id FROM scene WHERE video_id=?)''',
        (job_id, video['id'], video['id'], job_id, video['id']))
    if external:
        raise phased.PhasedError('Mapping scene/video đang dùng chung; không thể nhập prompt.')
    requests = await production._rows(db, '''SELECT id,type FROM request WHERE
        video_id=? OR scene_id IN(SELECT id FROM scene WHERE video_id=?)''', (video['id'], video['id']))
    if any('VIDEO' in r['type'] for r in requests):
        raise phased.PhasedError('Job đã có request video; không thể gán prompt.')
    return item, job, selected


def _verified_image(asset):
    raw, suffix = phased._zip_image(asset)
    from agent.services.production_references import FORMATS, MAX_IMAGE_BYTES
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError('LOCAL_IMAGE_TOO_LARGE')
    try:
        with Image.open(io.BytesIO(raw)) as image:
            if image.format not in FORMATS or image.width * image.height > 25_000_000 or getattr(image, 'n_frames', 1) != 1:
                raise ValueError('LOCAL_IMAGE_INVALID')
            image.verify()
    except (SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError('LOCAL_IMAGE_INVALID') from exc
    sha = hashlib.sha256(raw).hexdigest()
    if asset['metadata'].get('sha256') not in (None, sha):
        raise ValueError('LOCAL_IMAGE_CHANGED')
    return raw, suffix, sha


async def export_images(batch_id, job_ids):
    """Persist only a server-issued mapping; existing ZIP endpoint stays read-only."""
    async with transaction() as db:
        batch = await _batch(db, batch_id)
        manifest_id = str(uuid4())
        products, stored, skipped = [], [], []
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_STORED) as archive:
            for job_id in dict.fromkeys(job_ids):
                try:
                    item, job, selected = await _eligible(db, batch_id, job_id)
                    raw, suffix, sha = _verified_image(selected['_asset'])
                except (ValueError, OSError, production.ProductionValidationError) as exc:
                    skipped.append(dict(job_id=job_id, reason=str(exc)))
                    continue
                key = f'P{len(products) + 1:03d}'
                record = dict(item_key=key, job_id=job_id, selected_asset_id=selected['asset_id'],
                              image_filename=key + suffix, product_name=job['name'], image_sha256=sha,
                              image_version=selected['version'])
                products.append(record)
                stored.append(dict(record, flowkit_video_id=job['flowkit_video_id'],
                                   image_scene_id=job['image_scene_id'], flow_target=job.get('flow_target')))
                archive.writestr(record['image_filename'], raw)
            if not products:
                raise phased.PhasedError('Không có ảnh local hợp lệ để xuất.', 404)
            manifest = dict(schema_version='1.0', batch_manifest_id=manifest_id, batch_id=batch_id,
                            exported_at=crud._now(), recommended_clip_count=3, products=products)
            archive.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))
        await db.execute('INSERT INTO production_prompt_manifest(id,batch_id,manifest) VALUES(?,?,?)',
                         (manifest_id, batch_id, canonical(dict(manifest, products=stored))))
        return buffer.getvalue(), dict(batch_name=batch['name'], included=len(products), skipped=skipped,
                                       batch_manifest_id=manifest_id)


async def _preview(db, batch_id, document):
    await _batch(db, batch_id)
    row = await production._one(db, 'SELECT * FROM production_prompt_manifest WHERE id=? AND batch_id=?',
                                (str(document.batch_manifest_id), batch_id))
    if not row:
        raise phased.PhasedError('Manifest không tồn tại hoặc thuộc lô khác.')
    manifest = json.loads(row['manifest'])
    records = {r['item_key']: r for r in manifest['products']}
    seen, rows, guards = set(), [], []
    for product in document.products:
        record = records.get(product.item_key)
        error = None
        if product.item_key in seen:
            error = 'Mã sản phẩm bị trùng.'
        elif not record:
            error = 'Mã sản phẩm không thuộc manifest.'
        seen.add(product.item_key)
        if not error:
            try:
                _, job, selected = await _eligible(db, batch_id, record['job_id'], record)
                _, _, sha = _verified_image(selected['_asset'])
                if sha != record['image_sha256']:
                    raise phased.PhasedError('Nội dung ảnh đã thay đổi từ lúc export.')
                guards.append(dict(job=job, image_sha256=sha))
            except (ValueError, OSError, production.ProductionValidationError) as exc:
                error = str(exc)
        rows.append(dict(item_key=product.item_key, job_id=record['job_id'] if record else None,
                         product_name=record['product_name'] if record else None,
                         selected_asset_id=record['selected_asset_id'] if record else None,
                         clips=[c.model_dump() for c in product.clips], error=error))
    missing = [dict(item_key=r['item_key'], job_id=r['job_id'], product_name=r['product_name'])
               for r in manifest['products'] if r['item_key'] not in seen]
    # This guard binds the exact document and current job history, not array order.
    fingerprint = digest(dict(document=document.model_dump(mode='json'), guards=guards, rows=rows))
    return dict(valid=all(not r['error'] for r in rows), preview_fingerprint=fingerprint,
                batch_manifest_id=manifest['batch_manifest_id'], products=rows, missing=missing)


async def preview(batch_id, document):
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute('BEGIN')
        try:
            return await _preview(db, batch_id, document)
        finally:
            await db.rollback()


async def receipt(batch_id, key):
    async with schema._db_lock:
        row = await production._one(await schema.get_db(),
            'SELECT result FROM production_prompt_receipt WHERE batch_id=? AND idempotency_key=?', (batch_id, key))
        return json.loads(row['result']) if row else None


async def apply(batch_id, body, key):
    request_hash = digest(body.model_dump(mode='json'))
    async with transaction() as db:
        saved = await production._one(db, 'SELECT * FROM production_prompt_receipt WHERE idempotency_key=?', (key,))
        if saved:
            if saved['batch_id'] != batch_id or saved['request_fingerprint'] != request_hash:
                raise phased.PhasedError('Idempotency key đã dùng cho nội dung khác.')
            return json.loads(saved['result'])
        current = await _preview(db, batch_id, body.document)
        if not current['valid'] or current['preview_fingerprint'] != body.preview_fingerprint:
            raise phased.PhasedError('Dữ liệu đã đổi hoặc JSON không hợp lệ. Kiểm tra và xem trước lại.')
        for product in current['products']:
            job_id = product['job_id']
            job = await production._get_job(db, job_id)
            image_scene = await production._one(db, 'SELECT * FROM scene WHERE id=?', (job['image_scene_id'],))
            for clip in product['clips']:
                clip_id = str(uuid4())
                scene_id = str(uuid5(UUID(job_id), clip_id))
                await db.execute('''INSERT INTO scene
                    (id,video_id,display_order,prompt,image_prompt,video_prompt,chain_type,source)
                    VALUES(?,?,?,?,?,?,'ROOT','root')''', (scene_id, job['flowkit_video_id'],
                        clip['position'] + 1, job['image_prompt'], image_scene['image_prompt'], clip['prompt']))
                await db.execute('''INSERT INTO production_clip
                    (id,job_id,position,prompt,flowkit_scene_id,prompt_manifest_id,prompt_item_key,prompt_asset_id)
                    VALUES(?,?,?,?,?,?,?,?)''', (clip_id, job_id, clip['position'], clip['prompt'], scene_id,
                        str(body.document.batch_manifest_id), product['item_key'], product['selected_asset_id']))
        result = dict(batch_id=batch_id, batch_manifest_id=str(body.document.batch_manifest_id),
                      applied_job_ids=[r['job_id'] for r in current['products']], idempotency_key=key)
        await db.execute('INSERT INTO production_prompt_receipt VALUES(?,?,?,?)',
                         (key, batch_id, request_hash, canonical(result)))
        muse = (await _batch(db, batch_id))['video_engine'] == 'MUSE'
        chosen = [(r['job_id'], r['selected_asset_id']) for r in current['products']]
    if muse:
        # Flow x Muse: the prompts were written for these exact exported images, so
        # they become the clips' source. Import never starts a Muse generation.
        for job_id, asset_id in chosen:
            await phased.select_image(batch_id, job_id, asset_id)
    return result
