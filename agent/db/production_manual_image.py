"""Publish a local image version for one Flow x Muse product without dispatch."""

import hashlib
import io
import json
import warnings
from uuid import uuid4

from PIL import Image, ImageOps

from agent.db import crud, production_phased as phased, production_retarget
from agent.db.production_management import cleanup_pending
from agent.db.production_workflow import _mapping, _update, transaction
from agent.services.production_assets import confined, job_dir
from agent.services.production_references import FORMATS, MAX_IMAGE_BYTES


def prepare(raw):
    if len(raw) > MAX_IMAGE_BYTES:
        raise phased.PhasedError('Ảnh vượt quá 20 MB.', 413)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            # A browser may infer MIME from the extension, so trust the decoded format.
            with Image.open(io.BytesIO(raw), formats=tuple(FORMATS)) as image:
                fmt = image.format
                width, height = image.size
                if width * height > 25_000_000:
                    raise phased.PhasedError('Ảnh vượt quá 25 triệu pixel.', 422)
                if getattr(image, 'n_frames', 1) != 1:
                    raise phased.PhasedError('Chỉ hỗ trợ ảnh tĩnh, không hỗ trợ ảnh động.', 422)
                image.verify()
            with Image.open(io.BytesIO(raw), formats=(fmt,)) as image:
                image.load()
                if image.getexif().get(274, 1) in range(2, 9):
                    rotated = ImageOps.exif_transpose(image)
                    width, height = rotated.size
                    output = io.BytesIO()
                    options = {'exif': rotated.getexif().tobytes(), 'icc_profile': image.info.get('icc_profile')}
                    if fmt == 'JPEG':
                        options.update(quality=100, subsampling=0, progressive=bool(image.info.get('progressive')))
                    elif fmt == 'WEBP':
                        options['lossless'] = True
                    rotated.save(output, format=fmt, **options)
                    raw = output.getvalue()
                if len(raw) > MAX_IMAGE_BYTES:
                    raise phased.PhasedError('Ảnh vượt quá 20 MB sau khi xoay theo EXIF.', 413)
    except phased.PhasedError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise phased.PhasedError('Ảnh vượt quá 25 triệu pixel.', 422) from None
    except Exception:
        # Pillow codecs can raise different exceptions on malformed media or EXIF.
        raise phased.PhasedError('Không đọc được ảnh. Hãy chọn file JPEG, PNG hoặc WebP tĩnh còn nguyên vẹn.', 422) from None
    extension, mime = FORMATS[fmt]
    return raw, extension, dict(image_engine='MANUAL', local_verified=True, content_type=mime,
                                size_bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest(),
                                width=width, height=height, aspect_warning=width * 16 != height * 9)


async def migrate(db):
    await db.execute('''CREATE TABLE IF NOT EXISTS production_manual_image_receipt (
        job_id TEXT NOT NULL REFERENCES production_job(id) ON DELETE CASCADE,
        idempotency_key TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        PRIMARY KEY (job_id, idempotency_key)
    )''')
    await db.commit()


async def upload(batch_id, job_id, prepared, expected, key, confirmed_ratio, use_immediately):
    raw, extension, metadata = prepared
    fingerprint = f"{metadata['sha256']}:{int(use_immediately)}"
    part = final = None
    try:
        async with transaction() as db:
            item, job = await phased._phased_job(db, batch_id, job_id)
            if not item:
                raise phased.PhasedError('Không tìm thấy sản phẩm trong lô.', 404)
            receipt = await phased._one(db, '''SELECT fingerprint FROM production_manual_image_receipt
                WHERE job_id=? AND idempotency_key=?''', (job_id, key))
            if receipt:
                # Legacy receipts had no selection flag. Replaying never changes the selection.
                if receipt['fingerprint'] not in (fingerprint, metadata['sha256']):
                    raise phased.PhasedError('Khóa tải ảnh đã dùng cho nội dung khác.')
                return
            await production_retarget.require_unlocked(db, batch_id)
            versions = await phased._image_versions(db, job)
            reason = phased.manual_upload_block(job, versions, await cleanup_pending(db, job_id))
            if reason:
                raise phased.PhasedError(reason)
            if expected != (versions[-1]['asset_id'] if versions else None):
                raise phased.PhasedError('Phiên bản ảnh đã thay đổi. Làm mới rồi thử lại.')
            if metadata['aspect_warning'] and not confirmed_ratio:
                raise phased.PhasedError(
                    'Ảnh lệch tỷ lệ 9:16. Xác nhận giữ nguyên tỷ lệ trước khi tải lên.', 422)
            if not await _mapping(db, job, {c['id']: c['prompt'] for c in job['clips']}):
                raise phased.PhasedError('Không chuẩn bị được cảnh cục bộ cho ảnh.')

            asset_id, attempt_id = str(uuid4()), str(uuid4())
            number = 1 + max((a['attempt_number'] for a in job['attempts']
                              if a['stage'] == 'GENERATING_IMAGE'), default=0)
            directory = confined(job_id, job_dir(job_id) / 'generated')
            directory.mkdir(parents=True, exist_ok=True)
            path = confined(job_id, directory / (asset_id + extension))
            part = path.with_suffix('.part')
            with part.open('xb') as output:
                output.write(raw)
            part.replace(path)
            final = path
            chosen, _ = phased._selection(job, versions)
            metadata = dict(metadata, history_only=not use_immediately)
            await db.execute('''INSERT INTO production_asset(id,job_id,kind,status,local_path,metadata)
                VALUES (?,?,'GENERATED_IMAGE','COMPLETED',?,?)''', (asset_id, job_id, str(path), json.dumps(metadata)))
            now = crud._now()
            await db.execute('''INSERT INTO production_attempt
                (id,job_id,stage,attempt_number,output_asset_id,status,canonical_at,image_engine)
                VALUES (?,?,'GENERATING_IMAGE',?,?,'COMPLETED',?,'MANUAL')''',
                (attempt_id, job_id, number, asset_id, now if use_immediately else None))
            # Retire the old slot without rewriting remote evidence. A late reply
            # may still complete its own asset, but cannot update the chosen scene.
            for version in versions:
                old = version['_attempt']
                if version['status'] in ('FAILED', 'UNKNOWN') and not old.get('superseded_by_attempt_id'):
                    await _update(db, 'production_attempt', old['id'], superseded_by_attempt_id=attempt_id,
                                  canonical_at=None)
            await phased._ensure_reviews(db, job, versions)
            if use_immediately:
                await db.execute("""UPDATE production_media_review SET decision='PENDING',decided_at=NULL,updated_at=?
                    WHERE job_id=? AND kind='IMAGE' AND decision='APPROVED'""", (now, job_id))
            await db.execute('''INSERT INTO production_media_review
                (id,job_id,kind,decision,asset_id,version_no,decided_at) VALUES (?,?,'IMAGE',?,?,?,?)''',
                (str(uuid4()), job_id, 'APPROVED' if use_immediately else 'PENDING', asset_id, number,
                 now if use_immediately else None))
            selected_id = asset_id if use_immediately else chosen['asset_id'] if chosen else None
            await _update(db, 'production_job', job_id, generated_image_asset_id=selected_id,
                          approved_image_asset_id=asset_id if use_immediately else job['approved_image_asset_id'],
                          status='DRAFT', current_stage='GENERATING_IMAGE',
                          execution_target='IMAGE', boundary_state='IMAGE_READY', error=None)
            await db.execute('INSERT INTO production_manual_image_receipt VALUES (?,?,?)', (job_id, key, fingerprint))
    except BaseException:
        # Only paths allocated for this upload; leave every prior version alone.
        if part is not None:
            part.unlink(missing_ok=True)
        if final is not None:
            final.unlink(missing_ok=True)
        raise
