"""Image tab "Tải ảnh đã chọn": one ZIP, exactly the in-use image per product."""
import asyncio
import io
import json
import uuid
import zipfile
from datetime import datetime, timezone
from urllib.parse import unquote
from uuid import uuid4

import pytest
from fastapi import FastAPI
import httpx

from agent.api import production as production_api
from agent.api.production import router
from agent.db import schema
from agent.services import production_assets
from tests.unit.test_production_phased import (
    client, database, phased, generate_all_images, review,
)
from tests.unit.test_production_input import PROJECT_ID, picture, _settle

async def _materialized(client, review_mode="PHASED"):
    plan = {"name": "Zip lô 01", "flowkit_project_id": PROJECT_ID,
            "orientation": "VERTICAL", "material": "realistic",
            "image_prompt": "Product hero shot", "clip_prompts": ["Pan left", "Zoom in"],
            "kol_enabled": False, "review_mode": review_mode}
    if review_mode == "HYBRID":
        plan.update(video_engine="GOOGLE_VIDS", vids_profile_id="prof_e1f9db5a",
                    vids_model="OMNI_1080P", vids_aspect_ratio="9:16", vids_duration_sec=8)
    response = await client.post("/api/production/input-batches", json=plan,
                                 headers={"Idempotency-Key": f"zip-{uuid4()}"})
    assert response.status_code == 201, response.text
    batch = response.json()
    files = [("files", (f"product-{n}.png", picture(color), "image/png"))
             for n, color in enumerate(("red", "green", "blue"), 1)]
    assert (await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files=files)).status_code == 201
    response = await client.post(f"/api/production/input-batches/{batch['id']}/materialize",
                                 headers={"Idempotency-Key": f"zip-mat-{batch['id']}"})
    assert response.status_code == 200, response.text
    return response.json()


async def _promote_images(client, database, batch):
    """FakeFlow returns remote media only; make each in-use image a verified
    local file exactly as the runtime's lazy cache would leave it."""
    state = await review(client, batch)
    for item in state["items"]:
        asset_id = item["selected_asset_id"] or item["current_asset_id"]
        if not asset_id:
            continue
        from agent.db.production import _one
        row = await _one(database, "SELECT job_id FROM production_asset WHERE id=?", (asset_id,))
        directory = production_assets.job_dir(row["job_id"]) / "generated"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{asset_id}.png"
        path.write_bytes(picture("red"))
        await database.execute(
            "UPDATE production_asset SET local_path=?, metadata=? WHERE id=?",
            (str(path), json.dumps({"local_verified": True, "content_type": "image/png",
                                    "size_bytes": path.stat().st_size}), asset_id))
    await database.commit()


async def test_zip_packs_exactly_the_in_use_image_per_selected_product(phased, database, monkeypatch):
    client, flow, runner = phased
    monkeypatch.setattr(production_assets, "OUTPUT_DIR", schema.DB_PATH.parent / "output")
    batch = await _materialized(client)
    await generate_all_images(runner, batch)
    await _promote_images(client, database, batch)
    state = await review(client, batch)
    two = [i for i in state["items"] if i["selected_asset_id"]][:2]
    unknown = str(uuid.uuid4())
    # A repeated id must still yield one entry; an unknown id is skipped.
    response = await client.get(
        f"/api/production/input-batches/{batch['id']}/phased/images/zip"
        f"?job_ids={two[0]['job_id']},{two[1]['job_id']},{two[0]['job_id']},{unknown}")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/zip")
    assert response.headers["X-Included-Count"] == "2"
    assert response.headers["X-Skipped-Jobs"] == unknown
    assert ' - 2 ảnh - ' in unquote(response.headers['Content-Disposition'].split("filename*=UTF-8''", 1)[1])
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    names = archive.namelist()
    assert len(names) == 2 == len(set(names))
    assert archive.testzip() is None
    for item in two:
        (entry,) = [n for n in names if n.startswith(f"{item['position']:02d} - ")]
        expected = await client.get(f"/api/production/assets/{item['selected_asset_id']}/file")
        assert expected.status_code == 200, expected.text
        assert archive.read(entry) == expected.content


@pytest.mark.parametrize(('name', 'display_name', 'ascii_name'), [
    ('  Đồ  /\\:*?"<>|\r\n\x7f  nghề  ', 'Đồ ------------ nghề', 'Do ------------ nghe'),
    ('Á' * 70, 'Á' * 60, 'A' * 60),
    ('   ', 'Lô {id}', 'Lo {id}'),
    (None, 'Lô {id}', 'Lo {id}'),
])
def test_image_zip_disposition_unicode_and_ascii(name, display_name, ascii_name, monkeypatch):
    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 1, 18, 30, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(production_api, 'datetime', FrozenClock)
    batch_id = uuid.UUID('123abc00-1234-5678-9abc-123456789abc')
    header = production_api._image_zip_disposition('Ảnh đã chọn', batch_id, name, 2)
    fallback, encoded = header.split("; filename*=UTF-8''")
    assert header.isascii()
    assert fallback == f'attachment; filename="Anh da chon - {ascii_name.format(id="123abc")} - 2 anh - 02-12 01h30.zip"'
    assert unquote(encoded) == f'Ảnh đã chọn - {display_name.format(id="123abc")} - 2 ảnh - 02-12 01h30.zip'
    assert ' ' not in encoded


async def test_zip_skips_products_without_a_usable_image(phased):
    client, flow, runner = phased
    batch = await _materialized(client)
    # No image generated yet: every product lacks a usable image.
    state = await review(client, batch)
    ids = ",".join(i["job_id"] for i in state["items"])
    response = await client.get(f"/api/production/input-batches/{batch['id']}/phased/images/zip?job_ids={ids}")
    assert response.status_code == 404, response.text
    assert "Không có ảnh hợp lệ" in response.text


async def test_zip_packs_one_image_even_when_versions_multiply(phased, database, monkeypatch):
    client, flow, runner = phased
    monkeypatch.setattr(production_assets, "OUTPUT_DIR", schema.DB_PATH.parent / "output")
    batch = await _materialized(client)
    await generate_all_images(runner, batch)
    await _promote_images(client, database, batch)
    target = (await review(client, batch))["items"][0]
    assert (await client.post(
        f"/api/production/input-batches/{batch['id']}/phased/jobs/{target['job_id']}/image/regenerate",
        json={"expected_asset_id": target["current_asset_id"]})).status_code == 202
    await _settle(runner, batch["jobs"])
    item = next(i for i in (await review(client, batch))["items"] if i["job_id"] == target["job_id"])
    assert len(item["versions"]) >= 2
    await _promote_images(client, database, batch)
    response = await client.get(f"/api/production/input-batches/{batch['id']}/phased/images/zip"
                                f"?job_ids={item['job_id']}")
    assert response.status_code == 200, response.text
    names = zipfile.ZipFile(io.BytesIO(response.content)).namelist()
    # Exactly one entry even with several versions — the one in use.
    assert len(names) == 1
    assert names[0].startswith(f"{item['position']:02d} - ")
    assert " - v" in names[0]


async def test_hybrid_image_tab_zip(phased, database, monkeypatch):
    client, flow, runner = phased
    monkeypatch.setattr(production_assets, "OUTPUT_DIR", schema.DB_PATH.parent / "output")
    batch = await _materialized(client, review_mode="HYBRID")
    await generate_all_images(runner, batch)
    await _promote_images(client, database, batch)
    state = await review(client, batch)
    ids = ",".join(i["job_id"] for i in state["items"] if i["selected_asset_id"])
    assert ids
    response = await client.get(f"/api/production/input-batches/{batch['id']}/phased/images/zip?job_ids={ids}")
    assert response.status_code == 200, response.text
    names = zipfile.ZipFile(io.BytesIO(response.content)).namelist()
    assert len(names) == 3 == len(set(names))


async def test_zip_rejects_empty_or_malformed_selection(phased):
    client, flow, runner = phased
    batch = await _materialized(client)
    for query in ("", "   ", "not-a-uuid"):
        response = await client.get(f"/api/production/input-batches/{batch['id']}/phased/images/zip?job_ids={query}")
        assert response.status_code == 422, response.text
