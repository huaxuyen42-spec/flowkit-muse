"""FlowKit's image gateway contract and local image verification."""
import base64
import hashlib
import io
import os
import re
from pathlib import Path

from PIL import Image, ImageOps

from agent.config import API_PORT, BASE_DIR, MUSE2API_DIR, MUSE2API_URL, ROOT_DIR
from agent.services.muse_client import MuseGatewayClient, MuseGatewayConfigError
from agent.services.production_references import FORMATS, MAX_IMAGE_BYTES

LOCAL_PROJECT_ID = '71929f45-cbd6-42d7-88be-bf83131aa533'


def _pinned_dir(name):
    value = os.getenv(name, '')
    return Path(value).resolve() if value and os.path.isabs(value) else None


def enabled():
    if os.getenv('FLOWKIT_MUSE_IMAGES') != '1':
        return False
    # Each lane pairs a fixed backend port with a fixed gateway port; paths are pinned per machine via env.
    if API_PORT == 8100:
        expected = _pinned_dir('FLOWKIT_MUSE_EXPECTED_DIR')
        return (expected is not None and Path(MUSE2API_DIR).resolve() == expected
                and not os.getenv('FLOW_AGENT_DIR') and BASE_DIR.resolve() == ROOT_DIR.resolve()
                and MUSE2API_URL.rstrip('/') == 'http://127.0.0.1:18610')
    scratch = _pinned_dir('FLOWKIT_SCRATCH_ROOT')
    return (API_PORT == 28100 and bool(os.getenv('FLOW_AGENT_DIR'))
            and scratch is not None and BASE_DIR.resolve().is_relative_to(scratch)
            and MUSE2API_URL.rstrip('/') == 'http://127.0.0.1:18612'
            and os.path.basename(os.path.normpath(MUSE2API_DIR)) == 'muse2api-czg-image-dev')


def gateway():
    if not enabled() or not os.getenv('MUSE2API_KEY', '').strip():
        raise MuseGatewayConfigError('Chưa cấu hình gateway ảnh Muse DEV.')
    return MuseGatewayClient(base_url=MUSE2API_URL, api_key=os.environ['MUSE2API_KEY'].strip())


async def submit(client, *, account_id, prompt, references, key):
    images = [f'data:{mime};base64,' + base64.b64encode(raw).decode('ascii') for _, mime, raw in references]
    response = await client._request('POST', '/v1/images/tasks', headers={'Idempotency-Key': key}, json={
        'account_id': account_id, 'prompt': prompt, 'aspect_ratio': '9:16', 'n': 1,
        'images': images, 'reference_roles': [role for role, _, _ in references],
    })
    return response.json()


async def poll(client, task):
    task_id = task['gateway_task_id']
    if task_id and not re.fullmatch(r'task_[a-f0-9]{20}', task_id):
        raise ValueError('Invalid gateway task id')
    response = await client._request('GET', '/v1/images/tasks/' + (task_id or 'by-key'),
                                     headers={'Idempotency-Key': task['idempotency_key']})
    return response.json()


async def download(client, result):
    name = result.get('filename', '')
    size = result.get('bytes')
    if not re.fullmatch(r'[a-f0-9]{32}\.(png|jpg|webp)', name) or type(size) is not int or not 0 < size <= MAX_IMAGE_BYTES:
        raise ValueError('Invalid Muse image metadata')
    data = bytearray()
    async with client._client() as http, http.stream('GET', '/v1/media/' + name) as response:
        if response.status_code != 200:
            raise ValueError('Muse image not available')
        if response.headers.get('content-type', '').split(';', 1)[0] != result.get('mime'):
            raise ValueError('Unexpected image MIME')
        async for chunk in response.aiter_bytes():
            data.extend(chunk)
            if len(data) > size:
                raise ValueError('Muse image exceeds recorded size')
    if len(data) != size or hashlib.sha256(data).hexdigest() != result.get('sha256'):
        raise ValueError('Muse image hash or size mismatch')
    return bytes(data)


def normalize(raw, result):
    with Image.open(io.BytesIO(raw), formats=tuple(FORMATS)) as image:
        if ((image.width, image.height) != (result.get('width'), result.get('height'))
                or image.width * image.height > 25_000_000 or getattr(image, 'n_frames', 1) != 1
                or FORMATS[image.format][1] != result.get('mime')):
            raise ValueError('Muse image metadata mismatch')
        fitted = ImageOps.fit(ImageOps.exif_transpose(image).convert('RGB'), (768, 1376), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        fitted.save(out, 'PNG')
    data = out.getvalue()
    return data, dict(image_engine='MUSE', local_verified=True, content_type='image/png',
                      size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), width=768, height=1376,
                      original_width=result['width'], original_height=result['height'], original_sha256=result['sha256'])
