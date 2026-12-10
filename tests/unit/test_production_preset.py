"""Task 10B Production Preset backend, snapshot, migration, and KOL security tests."""
import asyncio
import io
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image

from agent.api.production import router
from agent.db import production_preset, schema

PROJECT_ID = "a0000000-0000-4000-8000-000000000001"


@pytest.fixture
async def database(tmp_path, monkeypatch):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "preset.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    import agent.config
    monkeypatch.setattr(agent.config, "OUTPUT_DIR", tmp_path / "output")
    await schema.init_db(); await schema.init_db()
    db = await schema.get_db()
    await db.execute("INSERT INTO project(id,name) VALUES(?,?)", (PROJECT_ID, "Preset Project")); await db.commit()
    yield db
    await schema.close_db()


@pytest.fixture
async def client(database):
    app=FastAPI(); app.include_router(router,prefix="/api")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as value: yield value


def body(**changes):
    value={"name":"Tool Shop KOL 9:16","description":"daily",
           "orientation":"VERTICAL","material":"realistic","image_prompt":"  exact image prompt  ",
           "clip_count":3,"clip_prompts":["first", " second exact ", "third"],"kol_enabled":False}
    value.update(changes); return value


def picture(color="red"):
    stream=io.BytesIO(); Image.new("RGB",(32,24),color).save(stream,"PNG"); return stream.getvalue()


async def create(client, **changes):
    response=await client.post("/api/production/presets",json=body(**changes),headers={"Idempotency-Key":str(uuid4())})
    assert response.status_code==201,response.text
    return response.json()


async def test_create_list_get_validation_and_idempotency(client, database):
    key=str(uuid4()); payload=body()
    first=await client.post("/api/production/presets",json=payload,headers={"Idempotency-Key":key})
    retry=await client.post("/api/production/presets",json=payload,headers={"Idempotency-Key":key})
    assert first.status_code==201 and retry.status_code==200 and retry.json()==first.json()
    assert "flowkit_project_id" not in first.json() and "project_available" not in first.json()
    assert first.json()["image_prompt"] == "  exact image prompt  "
    assert first.json()["clip_prompts"]==["first"," second exact ","third"]
    assert "local_path" not in str(first.json())
    assert (await client.post("/api/production/presets",json=body(name="other"),headers={"Idempotency-Key":key})).status_code==409
    for invalid in (body(clip_count=2),body(clip_prompts=[]),body(clip_count=6,clip_prompts=["x"]*6),body(extra="bad"),body(kol_enabled=True)):
        assert (await client.post("/api/production/presets",json=invalid,headers={"Idempotency-Key":str(uuid4())})).status_code==422
    assert len((await client.get("/api/production/presets")).json())==1
    assert (await client.get(f"/api/production/presets/{first.json()['id']}")).status_code==200
    for table in ("production_job","production_input_batch","production_batch","production_attempt","request"):
        assert (await (await database.execute(f"SELECT count(*) FROM {table}")).fetchone())[0]==0


async def test_snapshot_update_archive_delete_guard(client, database):
    preset=await create(client); snap=await production_preset.snapshot(preset["id"])
    changed=await client.patch(f"/api/production/presets/{preset['id']}",json={"expected_updated_at":preset["updated_at"],"image_prompt":"new","clip_count":1,"clip_prompts":["new clip"]})
    assert changed.status_code==200 and snap["image_prompt"]=="  exact image prompt  " and snap["clip_prompts"]==["first"," second exact ","third"]
    assert (await client.patch(f"/api/production/presets/{preset['id']}",json={"expected_updated_at":preset["updated_at"],"name":"stale"})).status_code==409
    archived=await client.post(f"/api/production/presets/{preset['id']}/archive")
    assert archived.status_code==200 and archived.json()["archived_at"]
    assert (await client.get("/api/production/presets")).json()==[]
    assert len((await client.get("/api/production/presets?include_archived=true")).json())==1
    assert (await client.get(f"/api/production/presets/{preset['id']}")).status_code==200
    with pytest.raises(production_preset.PresetError): await production_preset.snapshot(preset["id"])
    restored=await client.delete(f"/api/production/presets/{preset['id']}/archive"); assert restored.status_code==200
    await database.execute("INSERT INTO production_job(id,name,flowkit_project_id,orientation,material,image_prompt,preset_id,preset_name_at_creation) VALUES(?,?,?,?,?,?,?,?)",
                           (str(uuid4()),"historic",PROJECT_ID,"HORIZONTAL","realistic","p",preset["id"],preset["name"])); await database.commit()
    assert (await client.delete(f"/api/production/presets/{preset['id']}")).status_code==409
    unused=await create(client,name="Unused")
    assert (await client.delete(f"/api/production/presets/{unused['id']}")).status_code==204


async def test_kol_upload_replace_duplicate_remove_and_copy_isolation(client,tmp_path):
    preset=await create(client); key=str(uuid4()); files={"files":("../kol.png",picture("red"),"image/png")}
    uploaded=await client.put(f"/api/production/presets/{preset['id']}/kol",files=files,headers={"Idempotency-Key":key})
    retry=await client.put(f"/api/production/presets/{preset['id']}/kol",files=files,headers={"Idempotency-Key":key})
    assert uploaded.status_code==200 and retry.status_code==200 and uploaded.json()["kol_asset"]==retry.json()["kol_asset"]
    asset=uploaded.json()["kol_asset"]; assert ".." not in asset["metadata"]["filename"] and "local_path" not in asset
    assert (await client.get(asset["file_url"])).status_code==200
    copied=await production_preset.copy_kol(preset["id"],tmp_path/"owner"); old=Path(copied["local_path"]).read_bytes()
    duplicate=await client.post(f"/api/production/presets/{preset['id']}/duplicate",json={"name":"Copy"},headers={"Idempotency-Key":str(uuid4())})
    assert duplicate.status_code==201 and duplicate.json()["kol_asset"]["id"]!=asset["id"]
    replaced=await client.put(f"/api/production/presets/{preset['id']}/kol",files={"files":("q.png",picture("blue"),"image/png")},headers={"Idempotency-Key":str(uuid4())})
    assert replaced.status_code==200 and replaced.json()["kol_asset"]["id"]!=asset["id"] and Path(copied["local_path"]).read_bytes()==old
    assert (await client.delete(f"/api/production/presets/{preset['id']}/kol")).json()["kol_asset"] is None
    assert (await client.delete(f"/api/production/presets/{preset['id']}/kol")).status_code==200
    for name,data in (("bad.txt",b"bad"),("bad.png",b"not image")):
        response=await client.put(f"/api/production/presets/{preset['id']}/kol",files={"files":(name,data,"image/png")},headers={"Idempotency-Key":str(uuid4())})
        assert response.status_code==422


async def test_migration_additive_repeated_and_columns(database):
    await schema.init_db(); await schema.init_db(); db=await schema.get_db()
    tables={r[0] for r in await (await db.execute("SELECT name FROM sqlite_master WHERE type='table'")).fetchall()}
    assert {"production_preset","production_preset_asset","production_preset_receipt"}<=tables
    columns={r[1] for r in await (await db.execute("PRAGMA table_info(production_preset)")).fetchall()}
    assert {"video_model_key","vids_model","vids_aspect_ratio","vids_duration_sec"}<=columns
    for table in ("production_job","production_input_batch"):
        columns={r[1] for r in await (await db.execute(f"PRAGMA table_info({table})")).fetchall()}
        assert {"preset_id","preset_name_at_creation"}<=columns


FORBIDDEN_FIELDS = ("flowkit_project_id", "flow_project_name_snapshot", "flow_target", "account_path",
                    "account_id", "project_id", "tab_id", "connection_id", "vids_profile_id", "execution_mode",
                    "input_batch_id", "job_id", "attempt_id", "status", "references", "files", "local_path")


@pytest.mark.parametrize("field", FORBIDDEN_FIELDS)
async def test_create_and_update_reject_target_runtime_and_product_fields(client, field):
    response=await client.post("/api/production/presets",json=body(**{field:"forbidden"}),headers={"Idempotency-Key":str(uuid4())})
    assert response.status_code==422, response.text
    preset=await create(client)
    response=await client.patch(f"/api/production/presets/{preset['id']}",json={"expected_updated_at":preset["updated_at"],field:"forbidden"})
    assert response.status_code==422, response.text
    assert (await client.get(f"/api/production/presets/{preset['id']}")).json()==preset


async def test_legacy_read_duplicate_snapshot_and_update_are_target_free(client, database):
    options={"video_model_key":"veo_3_1_i2v_lite","vids_model":"OMNI_720P","vids_aspect_ratio":"16:9","vids_duration_sec":8}
    preset=await create(client, name="Trang", **options)
    untouched=await create(client, name="Other legacy")
    await database.execute("UPDATE production_preset SET flowkit_project_id=?,flow_project_name_snapshot='Old project'",(PROJECT_ID,))
    await database.commit()
    await production_preset.migrate(database)
    # Additive schema migration must not rewrite existing preset data.
    assert (await (await database.execute("SELECT flowkit_project_id FROM production_preset WHERE id=?",(preset["id"],))).fetchone())[0]==PROJECT_ID
    legacy=(await client.get(f"/api/production/presets/{preset['id']}")).json()
    snap=await production_preset.snapshot(preset["id"])
    copy=await client.post(f"/api/production/presets/{preset['id']}/duplicate",json={"name":"Trang copy"},headers={"Idempotency-Key":str(uuid4())})
    assert copy.status_code==201, copy.text
    for value in (legacy, snap, copy.json()):
        assert not set(FORBIDDEN_FIELDS)&value.keys()
        assert all(value[k]==v for k,v in options.items())
        assert value["clip_prompts"]==["first"," second exact ","third"]
    updated=await client.patch(f"/api/production/presets/{preset['id']}",json={"expected_updated_at":legacy["updated_at"],"video_model_key":"abra_i2v_8s","vids_aspect_ratio":"9:16"})
    assert updated.status_code==200, updated.text
    assert updated.json()["video_model_key"]=="abra_i2v_8s" and updated.json()["vids_aspect_ratio"]=="9:16"
    for identifier in (preset["id"],copy.json()["id"]):
        row=await (await database.execute("SELECT flowkit_project_id,flow_project_name_snapshot FROM production_preset WHERE id=?",(identifier,))).fetchone()
        assert tuple(row)==("",None)
    assert (await (await database.execute("SELECT flowkit_project_id FROM production_preset WHERE id=?",(untouched["id"],))).fetchone())[0]==PROJECT_ID
    assert not set(FORBIDDEN_FIELDS)&updated.json().keys()


@pytest.mark.parametrize("mode", ["AUTO", "PHASED", "HYBRID"])
@pytest.mark.parametrize("account", [1, 2, 3])
async def test_same_legacy_preset_accepts_current_account_project_and_tab(client, database, mode, account):
    preset=await create(client, name="Trang", video_model_key="abra_i2v_8s")
    await database.execute("UPDATE production_preset SET flowkit_project_id=? WHERE id=?",(str(uuid4()),preset["id"]))
    await database.commit()
    project_id=str(uuid4())
    await database.execute("INSERT INTO project(id,name) VALUES(?,?)",(project_id,f"Account {account} project"))
    await database.commit()
    binding={"project_id":project_id,"account_path":f"/u/{account}","tab_id":account,"connection_id":str(uuid4())}
    config=await production_preset.snapshot(preset["id"])
    payload={k:config[k] for k in ("orientation","material","image_prompt","clip_prompts","kol_enabled","video_model_key")}
    payload.update(name="Draft batch",flowkit_project_id=project_id,flow_target=binding,review_mode=mode,
                   preset_id=preset["id"],preset_name_at_creation="Trang")
    if mode=="HYBRID": payload.update(video_engine="GOOGLE_VIDS",vids_profile_id="current-profile")
    response=await client.post("/api/production/input-batches",json=payload,headers={"Idempotency-Key":str(uuid4())})
    assert response.status_code==201,response.text
    assert response.json()["flowkit_project_id"]==project_id and response.json()["flow_target"]==binding
    assert response.json()["video_model_key"]=="abra_i2v_8s"
    assert response.json()["clip_prompts"]==[prompt.strip() for prompt in config["clip_prompts"]]
    payload["flowkit_project_id"]=str(uuid4())
    mismatch=await client.post("/api/production/input-batches",json=payload,headers={"Idempotency-Key":str(uuid4())})
    assert mismatch.status_code==422 and "FLOW_TARGET_PROJECT_MISMATCH" in mismatch.text
    assert (await (await database.execute("SELECT count(*) FROM production_job")).fetchone())[0]==0
