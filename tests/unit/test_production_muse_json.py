"""Flow x Muse + JSON video prompts: Flow images -> export -> JSON apply -> Muse
scheduler -> real Final. Disposable SQLite/media, fake Flow, scripted muse2api.
No real Muse account, no generation."""
import io
import json
import zipfile
from uuid import uuid4

from agent.db import production, production_muse_scheduler as scheduler, production_phased_final
from agent.services import muse_adapter, production_assets, production_finalize
from tests.unit.test_production_input import create_plan
from tests.unit.test_production_phased import (  # noqa: F401
    client, database, phased, generate_all_images, picture, review,
)
from tests.unit.test_production_phased_zip import _promote_images
from tests.unit.test_production_muse_scheduler import Gateway, run_until_idle
from tests.unit.test_production_phased_final import REAL_FINALIZE
from tests.unit.test_production_vids import make_mp4

A, B = "acc-a", "acc-b"


async def muse_json_batch(client, count=2):
    batch = await create_plan(client, kol_enabled=False, review_mode="HYBRID", video_engine="MUSE",
                              video_prompt_mode="JSON", clip_prompts=[], orientation="VERTICAL",
                              muse_aspect_ratio="9:16", muse_duration_sec=8)
    files = [("files", (f"product-{n}.png", picture(color), "image/png"))
             for n, color in enumerate(("red", "green", "blue")[:count], 1)]
    assert (await client.post(f"/api/production/input-batches/{batch['id']}/ref-a", files=files)).status_code == 201
    response = await client.post(f"/api/production/input-batches/{batch['id']}/materialize",
                                 headers={"Idempotency-Key": f"muse-json-{batch['id']}"})
    assert response.status_code == 200, response.text
    return response.json()


async def test_muse_json_end_to_end_per_product_clip_counts(phased, database, monkeypatch, tmp_path):
    client, flow, runner = phased
    monkeypatch.setattr(muse_adapter, "OUTPUT_DIR", production_assets.OUTPUT_DIR)
    batch = await muse_json_batch(client)
    assert batch["video_engine"] == "MUSE" and batch["video_prompt_mode"] == "JSON"
    assert all(j["clips"] == [] and j["video_prompt_status"] == "WAITING_JSON" for j in batch["jobs"])
    await generate_all_images(runner, batch)
    await _promote_images(client, database, batch)
    state = await review(client, batch)
    assert state["video_prompt_mode"] == "JSON" and all(i["video_block_reason"] == "Chờ nhập JSON video" for i in state["items"])

    gateway = Gateway(make_mp4(tmp_path, 720, 1280, 2))
    await scheduler.set_accounts(batch["id"], [A, B], client=gateway.client())
    view = await scheduler.state(batch["id"], client=gateway.client())
    assert view["counts"]["json_waiting"] == 2 and view["counts"]["waiting"] == 0
    blocked = await scheduler.start_selected(batch["id"], [j["id"] for j in batch["jobs"]], client=gateway.client())
    assert len(blocked["action"]["blocked"]) == 2 and "JSON" in blocked["action"]["blocked"][0]["reason"]
    assert gateway.posts == [], "no Muse call before prompts exist"

    base = f"/api/production/input-batches/{batch['id']}/phased/prompt-json"
    response = await client.post(base + "/export", json={"job_ids": [j["id"] for j in batch["jobs"]]})
    assert response.status_code == 200, response.text
    manifest = json.loads(zipfile.ZipFile(io.BytesIO(response.content)).read("manifest.json"))
    counts = {manifest["products"][0]["item_key"]: 2, manifest["products"][1]["item_key"]: 3}
    document = dict(schema_version="1.0", batch_manifest_id=manifest["batch_manifest_id"], products=[
        dict(item_key=key, clips=[dict(position=n, prompt=f"{key} motion {n}") for n in range(1, count + 1)])
        for key, count in counts.items()])
    preview = await client.post(base + "/preview", json=document)
    assert preview.status_code == 200 and preview.json()["valid"], preview.text
    applied = await client.post(base + "/apply", json=dict(document=document, confirmed=True,
        preview_fingerprint=preview.json()["preview_fingerprint"]), headers={"Idempotency-Key": str(uuid4())})
    assert applied.status_code == 200, applied.text
    assert gateway.posts == [], "importing JSON never starts a Muse generation"
    for product in manifest["products"]:
        job = await production.get_job(product["job_id"])
        assert [c["prompt"] for c in job["clips"]] == [f"{product['item_key']} motion {n}"
                                                      for n in range(1, counts[product["item_key"]] + 1)]
        assert job["approved_image_asset_id"] == product["selected_asset_id"], "prompt image becomes the clip source"

    started = await scheduler.start_selected(batch["id"], [j["id"] for j in batch["jobs"]], client=gateway.client())
    assert started["action"]["blocked"] == [] and started["action"]["submitted"] == [], "Tab 2 never generates"
    await scheduler.set_running(batch["id"], True)
    await run_until_idle(batch["id"], gateway)
    assert sorted(p["prompt"] for p in gateway.posts) == sorted(
        f"{key} motion {n}" for key, count in counts.items() for n in range(1, count + 1))
    assert gateway.peak == {A: 1, B: 1}

    final = await production_phased_final.start(batch["id"])
    assert sorted(final["started_job_ids"]) == sorted(j["id"] for j in batch["jobs"])
    # The `phased` fixture fences the finalizer; REAL_FINALIZE was captured at
    # import time, before that fence, so restoring it hands back the real one.
    monkeypatch.setattr(production_finalize, "finalize_job", REAL_FINALIZE)
    for job in batch["jobs"]:
        await production_finalize.finalize_job(job["id"], None)
    for product in manifest["products"]:
        job = await production.get_job(product["job_id"])
        assert job["status"] == "COMPLETED", job["error"]
        assert abs(job["final_video"]["metadata"]["duration"] - 2.0 * counts[product["item_key"]]) < 0.3
    assert flow.videos == [], "Flow never makes a video for a Muse batch"


async def test_json_mode_is_refused_for_google_vids_and_auto(client):
    for extra in ({"review_mode": "AUTO"}, {"review_mode": "HYBRID", "video_engine": "GOOGLE_VIDS", "vids_profile_id": "p"}):
        payload = dict(name="x", flowkit_project_id=str(uuid4()), orientation="VERTICAL", material="realistic",
                       image_prompt="img", clip_prompts=[], kol_enabled=False, video_prompt_mode="JSON", **extra)
        response = await client.post("/api/production/input-batches", json=payload, headers={"Idempotency-Key": str(uuid4())})
        assert response.status_code == 422, response.text
