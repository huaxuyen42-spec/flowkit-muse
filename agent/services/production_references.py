"""Browser reference intake: decoded images only, draft-only atomic asset attachment."""
import io
import hashlib
import json
import re
import warnings
from uuid import uuid4

from fastapi import HTTPException, Request
from starlette.datastructures import UploadFile
from PIL import Image, ImageOps

from agent.db import production
from agent.db.production_management import cleanup_pending
from agent.db.production_workflow import transaction
from agent.models.production import ProductionAssetCreate
from agent.services.production_assets import job_dir, confined, blocking

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_BODY_BYTES = 400 * 1024 * 1024
MAX_FILES = 100
FORMATS = {'JPEG': ('.jpg', 'image/jpeg'), 'PNG': ('.png', 'image/png'), 'WEBP': ('.webp', 'image/webp')}


def decode_image(raw, filename):
    # Content is authoritative: the filename is only a display hint. Real users
    # receive valid JPEG/PNG/WebP bytes under mismatched or differently-cased
    # names (e.g. IMG_2478.PNG holding JPEG data), so the verified decoded
    # format decides acceptance and the stored extension/content_type below.
    name = re.sub(r'[^\w .()-]', '_', (filename or 'image').replace('\\', '/').rsplit('/', 1)[-1])[:120]
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        raise ValueError(f'{name}: Ảnh rỗng hoặc vượt quá 20 MB.')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as img:
                fmt = img.format
                if fmt not in FORMATS or img.width * img.height > 25_000_000 or getattr(img, 'n_frames', 1) != 1:
                    raise ValueError('Unsupported image')
                img.verify()
            with Image.open(io.BytesIO(raw)) as img:
                clean = ImageOps.exif_transpose(img).convert('RGBA' if fmt != 'JPEG' and 'A' in img.getbands() else 'RGB')
                output = io.BytesIO()
                clean.save(output, format=fmt, **({'quality': 95} if fmt in ('JPEG', 'WEBP') else {}))
                encoded = output.getvalue()
                if len(encoded) > MAX_IMAGE_BYTES:
                    raise ValueError('Decoded image too large')
                return encoded, dict(filename=name, content_type=FORMATS[fmt][1], extension=FORMATS[fmt][0],
                                     width=clean.width, height=clean.height, size_bytes=len(encoded), local_verified=True, sha256=hashlib.sha256(encoded).hexdigest())
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombWarning, Image.DecompressionBombError):
        # Pillow raises SyntaxError (not OSError/ValueError) for broken PNG data.
        raise ValueError(f'{name}: Ảnh không hợp lệ, bị hỏng hoặc không phải JPEG/PNG/WebP. Hãy chọn ảnh khác.') from None


async def attach_references(job_id, request: Request):
    job = await production.get_job(job_id)
    if not job:
        raise HTTPException(404, 'Không tìm thấy video.')
    if job['status'] != 'DRAFT':
        raise HTTPException(409, 'Chỉ thêm ảnh mẫu khi video còn ở trạng thái Nháp.')
    stream = request.stream()
    total = 0
    async def receive():
        nonlocal total
        chunk = await anext(stream, b'')
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise HTTPException(413, 'Mỗi lần tải lên tối đa 400 MB.')
        return {'type': 'http.request', 'body': chunk, 'more_body': bool(chunk)}
    bounded = Request(request.scope, receive)
    prepared = []
    async with bounded.form(max_files=MAX_FILES, max_fields=0) as form:
        files = form.getlist('files')
        if not files or len(files) != len(form.multi_items()) or any(not isinstance(f, UploadFile) for f in files):
            raise HTTPException(422, 'Hãy chọn từ 1 đến 100 ảnh mẫu.')
        try:
            for file in files:
                raw = await file.read(MAX_IMAGE_BYTES + 1)
                prepared.append(await blocking(decode_image, raw, file.filename))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
    paths = []
    try:
        async with transaction() as db:
            job = await production._get_job(db, job_id)
            if job is None:
                raise HTTPException(404, 'Không tìm thấy video.')
            if await cleanup_pending(db,job_id):
                raise HTTPException(409, 'Job đang có phiên Xóa & Dọn dẹp chưa kết thúc.')
            if job['status'] != 'DRAFT':
                raise HTTPException(409, 'Video đã bắt đầu chạy; không thể thay đổi ảnh mẫu.')
            position = max((r['position'] for r in job['references']), default=0)
            directory = confined(job_id, job_dir(job_id) / 'references')
            directory.mkdir(parents=True, exist_ok=True)
            known = {a['metadata'].get('sha256') for a in job['references']}
            for raw, meta in prepared:
                if meta['sha256'] in known:
                    continue
                known.add(meta['sha256'])
                path = confined(job_id, directory / (str(uuid4()) + meta.pop('extension')))
                temp = confined(job_id, path.with_suffix('.part'))
                paths.extend([temp, path])
                temp.write_bytes(raw)
                temp.replace(path)
                position += 1
                await production._insert_asset(db, job_id, ProductionAssetCreate(kind='REFERENCE', position=position,
                    local_path=str(path), metadata=meta, reference_role='LEGACY'))
            return await production._get_job(db, job_id)
    except BaseException:
        # Only newly-created, server-generated files from this failed transaction.
        for path in paths:
            path.unlink(missing_ok=True)
        raise


async def delete_reference(job_id, asset_id):
    async with transaction() as db:
        job = await production._get_job(db, job_id)
        if not job:
            raise HTTPException(404, 'Không tìm thấy video.')
        if await cleanup_pending(db,job_id):
            raise HTTPException(409, 'Job đang có phiên Xóa & Dọn dẹp chưa kết thúc.')
        if job['status'] != 'DRAFT':
            raise HTTPException(409, 'Không thể xoá ảnh mẫu khi video đã bắt đầu chạy.')
        asset = next((a for a in job['references'] if a['id'] == asset_id), None)
        if not asset:
            raise HTTPException(404, 'Không tìm thấy ảnh mẫu của video này.')
        await db.execute('DELETE FROM production_asset WHERE id=? AND job_id=?', (asset_id, job_id))
        # Keep bytes on disk: removing a draft reference never deletes an existing local file.
        return await production._get_job(db, job_id)
