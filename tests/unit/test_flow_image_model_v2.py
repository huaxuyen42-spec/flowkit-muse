"""Regressions for FLOW_IMAGE_MODEL_V2 (A1 + B2 + C + D2 + E1):
- Exact Z9cAtf payload shapes verified across 9 live Flow captures (len 18 / 15 / 14).
- Zero silent fallback on unknown models or incompatible thinking/2K combinations.
- Persists (image_model, image_thinking, image_resolution) on batch, preset, job,
  request, and attempt across DB restart without mutating historical/running batches.
- Per-image regenerate override applies ONLY to the new attempt/request and never
  leaks stale job thinking/resolution onto models that don't support them.
"""
import asyncio
import hashlib
import json
from uuid import uuid4

import pytest

from agent.db import (
    production_input,
    production_phased,
    production_preset,
    production_workflow,
    schema,
)
from agent.models.production import (
    ProductionInputBatchCreate,
    ProductionPresetCreate,
    ProductionPresetUpdate,
)
from agent.services import flow_batch as fb
from tests.unit.test_production_muse import png_bytes


def _decode_z9catf_item(freq_body: str) -> list:
    outer = json.loads(freq_body)
    rpcid, inner_str = outer[0][0][0], outer[0][0][1]
    assert rpcid == "Z9cAtf"
    inner = json.loads(inner_str)
    return inner[0][0]


def test_z9catf_payload_shapes_match_all_9_live_captures():
    pid = "11111111-1111-4111-8111-111111111111"
    ref = "22222222-2222-4222-8222-222222222222"

    # Banana 3: len 18, item[5]="BELUGA_THINKING_MED", item[14]=2|3|4, item[17]=1|2
    for level, code in (("LOW", 2), ("MEDIUM", 3), ("HIGH", 4)):
        item = _decode_z9catf_item(fb.image_async_request(
            "p", pid, aspect=fb.ASPECT_PORTRAIT, model="NANO_BANANA_3",
            ref_media_ids=[ref], thinking_level=level, resolution="1K",
        ))
        assert len(item) == 18
        assert item[4] == 2 and item[5] == "BELUGA_THINKING_MED"
        assert item[14] == code and item[15] is None and item[16] is None and item[17] == 1

    item_2k = _decode_z9catf_item(fb.image_async_request(
        "p", pid, aspect=fb.ASPECT_PORTRAIT, model="NANO_BANANA_3",
        ref_media_ids=[ref], thinking_level="LOW", resolution="2K",
    ))
    assert len(item_2k) == 18 and item_2k[5] == "BELUGA_THINKING_MED"
    assert item_2k[14] == 2 and item_2k[17] == 2

    # Banana 2.1 (and retired NANO_BANANA_2 alias): len 15, item[5]="BELUGA", item[14]=2|3|4, no item[17]
    for key in ("NANO_BANANA_2_1", "NANO_BANANA_2"):
        item_21 = _decode_z9catf_item(fb.image_async_request(
            "p", pid, aspect=fb.ASPECT_PORTRAIT, model=key,
            ref_media_ids=[ref], thinking_level="HIGH",
        ))
        assert len(item_21) == 15 and item_21[5] == "BELUGA" and item_21[14] == 4

    # Banana 2 Lite & Nano Banana Pro: len 14, no item[14..17]
    item_lite = _decode_z9catf_item(fb.image_async_request(
        "p", pid, aspect=fb.ASPECT_PORTRAIT, model="NANO_BANANA_2_LITE", ref_media_ids=[ref],
    ))
    assert len(item_lite) == 14 and item_lite[5] == "HARBOR_SEAL"

    item_pro = _decode_z9catf_item(fb.image_async_request(
        "p", pid, aspect=fb.ASPECT_PORTRAIT, model="NANO_BANANA_PRO", ref_media_ids=[ref],
    ))
    assert len(item_pro) == 14 and item_pro[5] == "GEM_PIX_2"


def test_no_silent_fallback_on_unknown_or_incompatible_model_options():
    with pytest.raises(ValueError, match="Unsupported Flow image model"):
        fb.resolve_image_model("UNKNOWN_MODEL_XYZ")
    with pytest.raises(ValueError, match="Unsupported Flow image model"):
        fb.normalize_flow_image_config("UNKNOWN_MODEL_XYZ")
    with pytest.raises(ValueError, match="2K"):
        fb.normalize_flow_image_config("NANO_BANANA_2_1", "LOW", "2K")
    with pytest.raises(ValueError, match="thinking"):
        fb.normalize_flow_image_config("NANO_BANANA_PRO", "HIGH", None)
    with pytest.raises(ValueError, match="2K"):
        fb.normalize_flow_image_config("NANO_BANANA_2_LITE", None, "2K")


@pytest.fixture
async def iso_db(tmp_path, monkeypatch):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "flow_img_v2.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    import agent.config
    from agent.services import production_assets
    monkeypatch.setattr(agent.config, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(production_assets, "OUTPUT_DIR", tmp_path / "output")
    await schema.init_db()
    yield tmp_path
    await schema.close_db()


async def test_batch_preset_and_per_image_regenerate_persistence_across_restart(iso_db, monkeypatch):
    db = await schema.get_db()
    project_id = str(uuid4())
    await db.execute("INSERT INTO project (id, name) VALUES (?, ?)", (project_id, "Flow Img V2"))
    await db.commit()

    # 1) Preset saves & updates Flow image model/thinking/resolution cleanly
    preset, created = await production_preset.create(
        ProductionPresetCreate(
            name="Banana3 2K Preset",
            orientation="VERTICAL",
            material="realistic",
            image_prompt="Product on wooden desk",
            clip_count=1,
            clip_prompts=["Smooth orbit"],
            image_model="NANO_BANANA_3",
            image_thinking="HIGH",
            image_resolution="2K",
        ),
        key="preset-k1",
    )
    assert created is True
    assert (preset["image_model"], preset["image_thinking"], preset["image_resolution"]) == ("NANO_BANANA_3", "HIGH", "2K")

    updated_preset = await production_preset.update(
        preset["id"],
        ProductionPresetUpdate(expected_updated_at=preset["updated_at"], image_model="NANO_BANANA_PRO"),
    )
    assert (updated_preset["image_model"], updated_preset["image_thinking"], updated_preset["image_resolution"]) == ("NANO_BANANA_PRO", None, None)

    # 2) Input batch persists Flow image config across DB close/reopen
    batch, _ = await production_input.create(
        ProductionInputBatchCreate(
            name="Phased Banana 3",
            flowkit_project_id=project_id,
            orientation="VERTICAL",
            material="realistic",
            image_prompt="Studio product shot",
            clip_prompts=["Slow zoom"],
            review_mode="PHASED",
            image_model="NANO_BANANA_3",
            image_thinking="LOW",
            image_resolution="2K",
        ),
        key="batch-k1",
    )
    assert (batch["image_model"], batch["image_thinking"], batch["image_resolution"]) == ("NANO_BANANA_3", "LOW", "2K")

    # Add 2 product images & materialize -> both jobs inherit batch Flow image config
    raw1 = png_bytes("red")
    raw2 = png_bytes("blue")
    meta1 = {"filename": "sp1.png", "extension": ".png", "content_type": "image/png", "size_bytes": len(raw1), "sha256": hashlib.sha256(raw1).hexdigest(), "width": 64, "height": 64, "local_verified": True}
    meta2 = {"filename": "sp2.png", "extension": ".png", "content_type": "image/png", "size_bytes": len(raw2), "sha256": hashlib.sha256(raw2).hexdigest(), "width": 64, "height": 64, "local_verified": True}
    await production_input.add_assets(batch["id"], [(raw1, meta1), (raw2, meta2)], "REF_A")
    mat = await production_input.materialize(batch["id"], "mat-k1")
    assert len(mat["jobs"]) == 2
    for j in mat["jobs"]:
        assert (j["image_model"], j["image_thinking"], j["image_resolution"]) == ("NANO_BANANA_3", "LOW", "2K")

    # Simulate restart: close and reopen SQLite
    await schema.close_db()
    reloaded = await production_input.get(batch["id"])
    assert (reloaded["image_model"], reloaded["image_thinking"], reloaded["image_resolution"]) == ("NANO_BANANA_3", "LOW", "2K")

    # 3) Per-image regenerate override on job 1 ONLY: switch to NANO_BANANA_PRO without touching job 1/job 2/batch!
    job1, job2 = reloaded["jobs"][0], reloaded["jobs"][1]
    db = await schema.get_db()
    video1, scene1 = str(uuid4()), str(uuid4())
    await db.execute("INSERT INTO video (id, project_id, title) VALUES (?,?,?)", (video1, project_id, "V1"))
    await db.execute("INSERT INTO scene (id, video_id, display_order, prompt, image_prompt) VALUES (?,?,1,?,?)",
                     (scene1, video1, "Studio product shot", "Studio product shot"))
    asset1 = str(uuid4())
    att1 = str(uuid4())
    req1 = str(uuid4())
    await db.execute("INSERT INTO request (id, type, status, project_id, video_id, scene_id, orientation, image_model, image_thinking, image_resolution) VALUES (?,'GENERATE_IMAGE','COMPLETED',?,?,?,?,'NANO_BANANA_3','LOW','2K')",
                     (req1, project_id, video1, scene1, "VERTICAL"))
    await db.execute("INSERT INTO production_asset (id, job_id, kind, status, flow_media_id) VALUES (?,?,'GENERATED_IMAGE','COMPLETED',?)",
                     (asset1, job1["id"], str(uuid4())))
    await db.execute("INSERT INTO production_attempt (id, job_id, stage, attempt_number, request_id, output_asset_id, status, image_model, image_thinking, image_resolution) VALUES (?,?,'GENERATING_IMAGE',1,?,?,'COMPLETED','NANO_BANANA_3','LOW','2K')",
                     (att1, job1["id"], req1, asset1))
    await db.execute("UPDATE production_asset SET status='COMPLETED', flow_media_id=? WHERE job_id=? AND kind='REFERENCE'",
                     (str(uuid4()), job1["id"]))
    await db.execute("UPDATE production_job SET status='DRAFT', boundary_state='IMAGE_READY', current_stage='GENERATING_IMAGE', execution_target='IMAGE', flowkit_video_id=?, image_scene_id=? WHERE id=?",
                     (video1, scene1, job1["id"]))
    await db.commit()

    from agent.services import flow_client as fc_mod
    class _FakeClient:
        async def manual_regenerate_target(self, pid, existing):
            return existing
    monkeypatch.setattr(fc_mod, "get_flow_client", lambda: _FakeClient())

    rev = await production_phased.regenerate_image(
        batch["id"], job1["id"], asset1,
        image_model="NANO_BANANA_PRO",
    )
    j1_item = next(it for it in rev["items"] if it["job_id"] == job1["id"])
    assert len(j1_item["versions"]) == 2
    v1, v2 = j1_item["versions"][0], j1_item["versions"][1]
    assert (v1["image_model"], v1["image_thinking"], v1["image_resolution"]) == ("NANO_BANANA_3", "LOW", "2K")
    assert (v2["image_model"], v2["image_thinking"], v2["image_resolution"]) == ("NANO_BANANA_PRO", None, None)

    # Verify worker image_config_for_request for v2 returns ONLY (NANO_BANANA_PRO, None, None) — NO stale LOW/2K from job1!
    v2_req_id = (await (await db.execute(
        "SELECT request_id FROM production_attempt WHERE job_id=? AND attempt_number=2", (job1["id"],)
    )).fetchone())[0]
    assert await production_workflow.image_config_for_request(v2_req_id) == ("NANO_BANANA_PRO", None, None)

    # Verify batch, job1, and job2 stored defaults were NOT mutated by the single-image override!
    after = await production_input.get(batch["id"])
    assert (after["image_model"], after["image_thinking"], after["image_resolution"]) == ("NANO_BANANA_3", "LOW", "2K")
    for j in after["jobs"]:
        assert (j["image_model"], j["image_thinking"], j["image_resolution"]) == ("NANO_BANANA_3", "LOW", "2K")


def test_log_image_response_records_public_and_rpc_error_without_leaking_urls(caplog):
    from agent.services import flow_client as fc_mod

    raw = ')]}\'\n[["wrb.fr","Z9cAtf",null,null,null,[7],"PUBLIC_ERROR_MODEL_ACCESS_DENIED","https://secret.example/token=abc"]]'
    cause = fb.RpcError("Z9cAtf", [7])
    err = fb.FlowBatchError("PUBLIC_ERROR_MODEL_ACCESS_DENIED: Z9cAtf failed: [7]")
    err.__cause__ = cause
    with caplog.at_level("WARNING", logger="agent.services.flow_client"):
        fc_mod._log_image_response("envelope", {"id": "11111111-1111-4111-8111-111111111111", "status": 200}, raw, exc=err)
    msg = caplog.records[-1].getMessage()
    assert "public_error=PUBLIC_ERROR_MODEL_ACCESS_DENIED" in msg
    assert "rpc_error=[7]" in msg
    assert "secret.example" not in msg and "token=abc" not in msg


def test_read_image_actual_config_and_downgrade_warning_keeps_image():
    # Exact as29s shape when Flow Free account clamps Banana 3 HIGH/2K -> MEDIUM/1K (756x1344)
    clamped_record = [
        "7362ab19-7659-479d-927a-0e8d193cda06", "0bccde8b-4de1-4306-ba27-320286e2d678",
        "op", None, None,
        [None, None, None, None, None, None, [None, None, None, [[], None, None, 3, None, None, 1]]],
        [[None], None, [756, 1344]],
    ]
    actual_clamped = fb.read_image_actual_config(clamped_record)
    assert actual_clamped == {"image_thinking": "MEDIUM", "image_resolution": "1K", "width": 756, "height": 1344}
    warn = fb.detect_image_downgrade("BELUGA_THINKING_MED", "HIGH", "2K", actual_clamped)
    assert warn is not None
    assert "Cao → Trung bình" in warn and "2K → 1K" in warn and "giữ nguyên ảnh" in warn

    # Exact as29s shape when Pro/Ultra honors Banana 3 HIGH/2K (1530x2720) -> no warning
    honored_record = [
        "9ae81cdd-b39b-42ae-89e6-070537723c5c", "a5718cd0-afc0-423a-afca-e0539313f7d3",
        "op", None, None,
        [None, None, None, None, None, None, [None, None, None, [[], None, None, 4, None, None, 2]]],
        [[None], None, [1530, 2720]],
    ]
    actual_honored = fb.read_image_actual_config(honored_record)
    assert actual_honored == {"image_thinking": "HIGH", "image_resolution": "2K", "width": 1530, "height": 2720}
    assert fb.detect_image_downgrade("BELUGA_THINKING_MED", "HIGH", "2K", actual_honored) is None


async def test_generation_success_persists_config_warning_and_keeps_image_ready(iso_db):
    db = await schema.get_db()
    project_id = str(uuid4())
    await db.execute("INSERT INTO project (id, name, status) VALUES (?, 'P', 'ACTIVE')", (project_id,))
    await db.commit()

    batch, _ = await production_input.create(ProductionInputBatchCreate(
        name="Warn Test", flowkit_project_id=project_id, orientation="VERTICAL",
        material="realistic", image_prompt="P", review_mode="PHASED",
        video_engine="FLOW", video_prompt_mode="JSON", clip_prompts=[],
        image_model="NANO_BANANA_3", image_thinking="HIGH", image_resolution="2K",
    ), f"k-{uuid4()}")
    raw = png_bytes("green")
    meta = {"filename": "a.png", "extension": ".png", "content_type": "image/png", "size_bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(), "width": 64, "height": 64, "local_verified": True}
    await production_input.add_assets(batch["id"], [(raw, meta)], "REF_A")
    batch = await production_input.materialize(batch["id"], f"m-{uuid4()}")
    job = batch["jobs"][0]

    req_id, asset_id, att_id = str(uuid4()), str(uuid4()), str(uuid4())
    vid_id, scn_id = str(uuid4()), str(uuid4())
    await db.execute("INSERT INTO video (id, project_id, title) VALUES (?, ?, 'V')", (vid_id, project_id))
    await db.execute("INSERT INTO scene (id, video_id, display_order, prompt, image_prompt) VALUES (?, ?, 1, 'P', 'P')", (scn_id, vid_id))
    await db.execute(
        "INSERT INTO request (id, type, status, project_id, video_id, scene_id, orientation, image_model, image_thinking, image_resolution) VALUES (?,'GENERATE_IMAGE','PROCESSING',?,?,?,?,'NANO_BANANA_3','HIGH','2K')",
        (req_id, project_id, vid_id, scn_id, "VERTICAL"),
    )
    await db.execute(
        "INSERT INTO production_asset (id, job_id, kind, status, metadata) VALUES (?, ?, 'GENERATED_IMAGE', 'PENDING', '{}')",
        (asset_id, job["id"]),
    )
    await db.execute(
        "INSERT INTO production_attempt (id, job_id, stage, attempt_number, request_id, output_asset_id, status, image_model, image_thinking, image_resolution) VALUES (?, ?, 'GENERATING_IMAGE', 1, ?, ?, 'PROCESSING', 'NANO_BANANA_3', 'HIGH', '2K')",
        (att_id, job["id"], req_id, asset_id),
    )
    await db.execute("UPDATE production_job SET status='GENERATING_IMAGE', generated_image_asset_id=? WHERE id=?", (asset_id, job["id"]))
    await db.commit()

    warn = fb.detect_image_downgrade(
        "BELUGA_THINKING_MED", "HIGH", "2K",
        {"image_thinking": "MEDIUM", "image_resolution": "1K", "width": 756, "height": 1344},
    )
    ok = await production_workflow.generation_success(
        req_id, str(uuid4()), "https://flow-content.google/image/x",
        metadata_patch={"config_warning": warn, "actual_image_config": {"image_thinking": "MEDIUM", "image_resolution": "1K"}},
    )
    assert ok is True

    rev = await production_phased.review(batch["id"])
    ver = rev["items"][0]["versions"][0]
    assert ver["status"] == "READY"
    assert ver["config_warning"] == warn
    assert ver["image_model"] == "NANO_BANANA_3" and ver["image_thinking"] == "HIGH" and ver["image_resolution"] == "2K"
