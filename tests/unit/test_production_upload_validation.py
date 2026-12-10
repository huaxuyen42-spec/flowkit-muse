"""Focused upload-validation regression for the PNG Ref A smoke-test bugfix.

Real operators received valid JPEG/PNG/WebP bytes under mismatched or differently
cased filenames (e.g. IMG_2478.PNG holding JPEG data). Validation is now
content-authoritative; these tests fix that contract without any media execution.
"""
import io
import struct
import zlib

import pytest
from PIL import Image

from agent.services import production_references as refs
from tests.unit.test_production_input import client, create_plan, database  # noqa: F401


def image_bytes(fmt, color):
    stream = io.BytesIO(); Image.new('RGB', (32, 24), color).save(stream, format=fmt); return stream.getvalue()


def jpeg_bytes(color='red'):
    return image_bytes('JPEG', color)


def png_bytes(color='blue'):
    return image_bytes('PNG', color)


def webp_bytes(color='green'):
    return image_bytes('WEBP', color)


def png_with_bad_crc():
    stream = io.BytesIO(); Image.new('RGB', (8, 8)).save(stream, 'PNG'); raw = stream.getvalue()
    end = raw.rindex(b'IEND') - 4
    chunk = struct.pack('>I', 13) + b'tEXt' + b'Comment\x00hello'
    broken = chunk + struct.pack('>I', 0)
    return raw[:end] + broken + raw[end:]


def test_valid_formats_and_cases_accepted():
    for raw, name, mime in [(png_bytes(), 'photo.png', 'image/png'), (png_bytes(), 'IMG_2478.PNG', 'image/png'),
                            (jpeg_bytes(), 'product.jpg', 'image/jpeg'), (jpeg_bytes(), 'PRODUCT.JPG', 'image/jpeg'),
                            (webp_bytes(), 'pic.webp', 'image/webp'), (webp_bytes(), 'PIC.WEBP', 'image/webp')]:
        encoded, meta = refs.decode_image(raw, name)
        assert meta['content_type'] == mime and meta['local_verified'] is True and len(encoded) > 0


def test_content_decides_when_filename_extension_disagrees():
    """The exact smoke-test failure: JPEG bytes inside a .PNG name."""
    encoded, meta = refs.decode_image(jpeg_bytes(), 'IMG_2478.PNG')
    assert meta['content_type'] == 'image/jpeg' and meta['extension'] == '.jpg'
    assert Image.open(io.BytesIO(encoded)).format == 'JPEG'
    encoded, meta = refs.decode_image(png_bytes(), 'mislabeled.jpg')
    assert meta['content_type'] == 'image/png' and meta['extension'] == '.png'


def test_extension_is_irrelevant_and_optional():
    _, meta = refs.decode_image(png_bytes(), 'IMG_2478')
    assert meta['content_type'] == 'image/png'


@pytest.mark.parametrize('kind,name', [('garbage', 'fake.png'), ('empty', 'empty.png'),
                                       ('oversize', 'oversize.png'), ('bad-crc', 'broken-crc.PNG')])
def test_invalid_content_rejected_with_filename(kind, name):
    raw = {'garbage': b'not a picture at all', 'empty': b'',
           'oversize': b'\x00' * (20 * 1024 * 1024 + 1), 'bad-crc': png_with_bad_crc()}[kind]
    with pytest.raises(ValueError) as exc:
        refs.decode_image(raw, name)
    assert name in str(exc.value)


def test_unsupported_and_animated_content_rejected():
    bmp = io.BytesIO(); Image.new('RGB', (16, 16)).save(bmp, 'BMP')
    with pytest.raises(ValueError):
        refs.decode_image(bmp.getvalue(), 'drawing.bmp')
    apng = io.BytesIO()
    frame = Image.new('RGB', (64, 64), (1, 2, 3))
    frame.save(apng, 'PNG', save_all=True, append_images=[Image.new('RGB', (64, 64), (4, 5, 6))], duration=100)
    with pytest.raises(ValueError):
        refs.decode_image(apng.getvalue(), 'anim.png')


def test_pixel_cap_rejects_oversized_dimensions():
    stream = io.BytesIO(); Image.new('RGB', (1080, 26000), (250, 250, 250)).save(stream, 'PNG')
    with pytest.raises(ValueError):
        refs.decode_image(stream.getvalue(), 'long-screenshot.png')


async def test_ref_a_accepts_five_mixed_products_without_kol(client):
    batch = await create_plan(client, kol_enabled=False)
    files = [('files', (name, raw, 'application/octet-stream')) for name, raw in [
        ('IMG_2478.PNG', jpeg_bytes('red')), ('IMG_2486.PNG', png_bytes('blue')), ('IMG_2496.PNG', webp_bytes('green')),
        ('IMG_2503.PNG', jpeg_bytes('purple')), ('IMG_2511.PNG', png_bytes('orange'))]]
    response = await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files=files)
    assert response.status_code == 201, response.text
    items = response.json()['items']
    assert [item['position'] for item in items] == [1, 2, 3, 4, 5]
    assert items[0]['ref_asset']['metadata']['content_type'] == 'image/jpeg'
    assert items[1]['ref_asset']['metadata']['content_type'] == 'image/png'
    assert len({item['ref_asset']['sha256'] for item in items}) == 5


async def test_one_invalid_file_rejects_whole_request_with_filename(client):
    batch = await create_plan(client, kol_enabled=False)
    files = [('files', (name, raw, 'application/octet-stream')) for name, raw in [
        ('IMG_2478.PNG', jpeg_bytes()), ('IMG_2486.PNG', png_bytes()), ('broken.png', b'not a picture'),
        ('IMG_2503.PNG', jpeg_bytes()), ('IMG_2511.PNG', png_bytes())]]
    response = await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files=files)
    assert response.status_code == 422
    assert 'broken.png' in response.json()['detail']
    after = (await client.get(f"/api/production/input-batches/{batch['id']}")).json()
    assert after['items'] == []


async def test_oversize_rejected_at_ref_a_endpoint(client, monkeypatch):
    batch = await create_plan(client, kol_enabled=False)
    monkeypatch.setattr(refs, 'MAX_IMAGE_BYTES', 100)
    response = await client.post(f"/api/production/input-batches/{batch['id']}/ref-a",
                                 files={'files': ('big.png', png_bytes(), 'image/png')})
    assert response.status_code == 422
    assert 'big.png' in response.json()['detail']
