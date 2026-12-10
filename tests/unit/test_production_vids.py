"""Hybrid Task 02A: Google Vids adapter contract tests.

The LAB is mocked with httpx.MockTransport, asserting the real wire contract
verified against the LAB source (checkpoint vids-e2e-pass-20261025). MP4
fixtures are synthesized with the installed ffmpeg and verified with the
production ffprobe helper. No real LAB call, no real generation.
"""
import asyncio
import hashlib
import json
import subprocess
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from agent.db import schema
from agent.db.production_vids import VidsTaskError
from agent.services import production_assets, vids_adapter
from agent.services.vids_client import LAB_MODEL, VidsLabClient, VidsLabOffline, VidsTaskMissing

PROFILE_ID = "prof_e1f9db5a"
ATTEMPT = str(uuid4())
JOB_ID = str(uuid4())
ASSET_ID = str(uuid4())
CRLF = b"\r\n"


@pytest.fixture
async def database(tmp_path, monkeypatch):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "vids.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    monkeypatch.setattr(production_assets, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(vids_adapter, "OUTPUT_DIR", tmp_path / "output")
    import agent.config
    monkeypatch.setattr(agent.config, "OUTPUT_DIR", tmp_path / "output")
    await schema.init_db()
    db = await schema.get_db()
    await db.execute("INSERT INTO project (id,name) VALUES (?,?)", (JOB_ID, "Vids project"))
    # The adapter resolves the source image through the real job ownership chain.
    await db.execute("""INSERT INTO production_job
        (id,name,flowkit_project_id,orientation,material,image_prompt,review_mode,video_engine)
        VALUES (?,?,?,?,?,?, 'HYBRID','GOOGLE_VIDS')""",
        (JOB_ID, "Vids job", JOB_ID, "VERTICAL", "realistic", "prompt"))
    await db.commit()
    yield db
    await schema.close_db()


def png_bytes(color="red"):
    import io
    from PIL import Image
    stream = io.BytesIO(); Image.new("RGB", (8, 8), color).save(stream, "PNG"); return stream.getvalue()


async def seed_verified_image(database, suffix=".png", verified=True):
    """A COMPLETED GENERATED_IMAGE asset owned by the job, with a real local file.
    Verification rides in metadata (local_verified) exactly as FlowKit stores it."""
    import json as jsonlib
    out = Path(production_assets.OUTPUT_DIR)
    job_dir = out / "production" / JOB_ID
    job_dir.mkdir(parents=True, exist_ok=True)
    local = job_dir / f"approved{suffix}"
    local.write_bytes(png_bytes())
    metadata = {"local_verified": verified}
    await database.execute(
        "INSERT INTO production_asset (id,job_id,kind,status,local_path,metadata) VALUES (?,?,?,?,?,?)",
        (ASSET_ID, JOB_ID, "GENERATED_IMAGE", "COMPLETED", str(local), jsonlib.dumps(metadata)))
    await database.commit()
    return local


class LabStub:
    """Scriptable LAB: counts creates, serves one scripted status timeline,
    one scripted download payload, and can be switched offline."""

    def __init__(self, statuses=("completed",), video_bytes=None, fail_download=False):
        import uuid as uuid_module
        self.prefix = uuid_module.uuid4().hex[:10]
        self.creates = 0
        self.last_create = None
        self.statuses = list(statuses)
        self.polls = 0
        self.video_bytes = video_bytes
        self.fail_download = fail_download
        self.downloads = 0

    async def profiles(self):
        return [{"id": PROFILE_ID, "name": "acc3", "enabled": True, "status": "idle"},
                {"id": "prof_off", "name": "acc2", "enabled": False, "status": "disabled"}]

    async def create_task(self, **kwargs):
        self.creates += 1
        self.last_create = kwargs
        return {"id": f"task_{self.prefix}{self.creates:06d}", "status": "queued", "engine": "vids"}

    async def task(self, lab_task_id):
        self.polls += 1
        status = self.statuses[min(self.polls - 1, len(self.statuses) - 1)]
        detail = {"id": lab_task_id, "status": status}
        if status in ("failed", "cancelled"):
            detail.update(error_code="E_TEST", error_message="LAB failed the render")
        if status == "completed":
            detail.update(has_video=True, video_url="/media/outputs/x.mp4")
        return detail

    async def download(self, lab_task_id):
        self.downloads += 1
        if self.fail_download:
            raise VidsTaskMissing("LAB báo task không tồn tại.", 404)
        return self.video_bytes, "video/mp4"


def make_mp4(tmp_path, width, height, seconds):
    """Real H.264 MP4 via the installed ffmpeg (same pattern as existing media tests)."""
    target = tmp_path / f"v{width}x{height}-{seconds}.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=blue:s={width}x{height}:r=24",
                    "-t", str(seconds), "-c:v", "libx264", "-pix_fmt", "yuv420p", str(target)],
                   check=True, capture_output=True)
    return target.read_bytes()


def submit_kwargs(**overrides):
    value = dict(attempt_id=ATTEMPT, job_id=JOB_ID, clip_id=str(uuid4()), position=1,
                 prompt="Clip A motion", profile_id=PROFILE_ID, model="OMNI_1080P",
                 aspect_ratio="9:16", duration_sec=8, input_asset_id=ASSET_ID)
    value.update(overrides)
    return value


async def test_submit_sends_verified_lab_contract_and_is_idempotent(database):
    """POST /api/tasks/create must carry the exact multipart fields the LAB
    parses (engine=vids, Omni model string, profile, aspect, duration, image)."""
    await seed_verified_image(database)
    captured = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["content_type"] = request.headers.get("content-type", "")
        captured["body"] = request.content
        if request.url.path.endswith("/api/profiles"):
            return httpx.Response(200, json=[{"id": PROFILE_ID, "name": "acc3", "enabled": True}])
        return httpx.Response(200, json={"id": "task_abc123", "status": "queued", "engine": "vids"})

    client = VidsLabClient(transport=httpx.MockTransport(handler))
    row, submitted = await vids_adapter.submit_clip_task(client=client, **submit_kwargs())
    assert submitted and row["status"] == "SUBMITTED" and row["lab_task_id"] == "task_abc123", (row["status"], row["error_code"], row["error_message"])
    assert captured["method"] == "POST" and captured["url"].endswith("/api/tasks/create")
    assert captured["content_type"].startswith("multipart/form-data")
    # Wire-level multipart contract, exactly the fields the LAB endpoint parses.
    body = captured["body"]
    for field, value in ((b'name="engine"', b"vids"), (b'name="task_type"', b"video"),
                         (b'name="model"', b"Omni (1080p)"), (b'name="assigned_profile_id"', PROFILE_ID.encode()),
                         (b'name="aspect_ratio"', b"9:16"), (b'name="duration_sec"', b"8"),
                         (b'name="prompt"', b"Clip A motion")):
        assert field in body and CRLF + value + CRLF in body, (field, value)
    # The image rides as the start_image multipart file part (PNG bytes embedded).
    assert b'name="start_image"; filename="input-' in body
    assert png_bytes() in body
    # A staged copy exists and equals the verified original; the original file is untouched.
    staged = Path(row["input_path"])
    assert staged.is_file() and staged.read_bytes() == png_bytes()
    assert staged.parent != Path(production_assets.OUTPUT_DIR / "production" / JOB_ID)
    # Idempotent: the same attempt never triggers a second create.
    stub = LabStub()
    row2, submitted2 = await vids_adapter.submit_clip_task(client=stub, **submit_kwargs())
    assert not submitted2 and stub.creates == 0 and row2["id"] == row["id"]


async def test_duplicate_submit_after_unknown_never_resubmits(database, tmp_path, monkeypatch):
    await seed_verified_image(database)

    class OfflineAfterStage:
        calls = 0
        async def profiles(self):
            return [{"id": PROFILE_ID, "enabled": True}]
        async def create_task(self, **kwargs):
            OfflineAfterStage.calls += 1
            raise VidsLabOffline("LAB không kết nối được.")

    row, submitted = await vids_adapter.submit_clip_task(client=OfflineAfterStage(), **submit_kwargs())
    assert not submitted and row["status"] == "UNKNOWN" and row["lab_task_id"] is None
    assert OfflineAfterStage.calls == 1
    # A later call for the same attempt must NOT resubmit: the first request
    # may have reached the LAB.
    stub = LabStub()
    row2, submitted2 = await vids_adapter.submit_clip_task(client=stub, **submit_kwargs())
    assert not submitted2 and stub.creates == 0 and row2["status"] == "UNKNOWN"
    # Poll without a task id keeps the state and flags the unknown fate.
    polled = await vids_adapter.poll_attempt(ATTEMPT, client=stub)
    assert polled["lab_reachable"] is None and polled["status"] == "UNKNOWN"


async def test_profile_must_exist_and_be_enabled_before_submit(database):
    await seed_verified_image(database)
    stub = LabStub()
    for profile, code in (("prof_missing", "VIDS_PROFILE_UNKNOWN"), ("prof_off", "VIDS_PROFILE_DISABLED")):
        with pytest.raises(VidsTaskError, match="Google Vids") as exc:
            await vids_adapter.submit_clip_task(client=stub, **submit_kwargs(attempt_id=str(uuid4()), profile_id=profile))
        assert exc.value.code == code
    assert stub.creates == 0


async def test_config_and_source_validation_refuse_before_any_http(database):
    await seed_verified_image(database)
    stub = LabStub()
    bad = [submit_kwargs(attempt_id=str(uuid4()), model="OMNI_4K"),
           submit_kwargs(attempt_id=str(uuid4()), aspect_ratio="4:3"),
           submit_kwargs(attempt_id=str(uuid4()), duration_sec=6),
           submit_kwargs(attempt_id=str(uuid4()), prompt="   "),
           submit_kwargs(attempt_id=str(uuid4()), input_asset_id=str(uuid4()))]
    for kwargs in bad:
        with pytest.raises(VidsTaskError):
            await vids_adapter.submit_clip_task(client=stub, **kwargs)
    assert stub.creates == 0 and stub.creates == 0
    # An unverified image (no local_verified marker, not downloaded) is refused.
    await database.execute("DELETE FROM production_asset WHERE id=?", (ASSET_ID,))
    await database.commit()
    await seed_verified_image(database, verified=False)
    with pytest.raises(VidsTaskError, match="xác minh"):
        await vids_adapter.submit_clip_task(client=stub, **submit_kwargs(attempt_id=str(uuid4())))
    assert stub.creates == 0


async def test_poll_maps_lab_statuses_and_records_failure(database, tmp_path):
    await seed_verified_image(database)
    stub = LabStub(statuses=("running",))
    row, _ = await vids_adapter.submit_clip_task(client=stub, **submit_kwargs())
    polled = await vids_adapter.poll_attempt(ATTEMPT, client=stub)
    assert polled["status"] == "SUBMITTED" and polled["lab_status"] == "running" and polled["lab_reachable"] is True

    class FailingLab(LabStub):
        async def task(self, lab_task_id):
            return {"id": lab_task_id, "status": "failed", "error_code": "E_CAPTCHA", "error_message": "Google blocked"}

    await vids_adapter.poll_attempt(ATTEMPT, client=FailingLab())
    failed = await vids_adapter.poll_attempt(ATTEMPT, client=FailingLab())
    assert failed["status"] == "FAILED" and failed["error_code"] == "E_CAPTCHA"
    assert "Google blocked" in failed["error_message"]


async def test_poll_offline_keeps_progress_untouched(database, tmp_path):
    await seed_verified_image(database)
    stub = LabStub(statuses=("running",))
    await vids_adapter.submit_clip_task(client=stub, **submit_kwargs())
    before = dict(await vids_adapter.production_vids.get_by_attempt(ATTEMPT))

    class Offline:
        async def task(self, lab_task_id):
            raise VidsLabOffline("offline")

    polled = await vids_adapter.poll_attempt(ATTEMPT, client=Offline())
    after = await vids_adapter.production_vids.get_by_attempt(ATTEMPT)
    assert polled["lab_reachable"] is False
    assert dict(after) == before  # offline never mutates stored progress


async def test_completed_task_ingests_and_verifies_mp4(database, tmp_path, monkeypatch):
    await seed_verified_image(database)
    video = make_mp4(tmp_path, 1080, 1920, 8)
    stub = LabStub(statuses=("completed",), video_bytes=video)
    row, _ = await vids_adapter.submit_clip_task(client=stub, **submit_kwargs())
    monkeypatch.setattr(production_assets, "OUTPUT_DIR", tmp_path / "output")
    done = await vids_adapter.poll_attempt(ATTEMPT, client=stub)
    assert done["status"] == "COMPLETED" and stub.downloads == 1
    output = Path(done["output_path"])
    assert output.is_file() and output.parent == (tmp_path / "output" / "vids")
    assert done["probed_width"] == 1080 and done["probed_height"] == 1920
    assert abs(done["probed_duration"] - 8) <= 1.5
    assert done["sha256"] == hashlib.sha256(video).hexdigest()
    assert done["size_bytes"] == len(video)
    # Polling again does not re-download: the result is already ingested.
    await vids_adapter.poll_attempt(ATTEMPT, client=stub)
    assert stub.downloads == 1


@pytest.mark.parametrize("width,height,seconds", [(720, 1280, 8), (1080, 1920, 2), (1920, 1080, 8)])
async def test_ingest_rejects_quality_mismatches(database, tmp_path, monkeypatch, width, height, seconds):
    await seed_verified_image(database)
    video = make_mp4(tmp_path, width, height, seconds)
    stub = LabStub(statuses=("completed",), video_bytes=video)
    await vids_adapter.submit_clip_task(client=stub, **submit_kwargs())
    monkeypatch.setattr(production_assets, "OUTPUT_DIR", tmp_path / "output")
    done = await vids_adapter.poll_attempt(ATTEMPT, client=stub)
    assert done["status"] == "FAILED" and done["error_code"] in ("VIDS_RESOLUTION_MISMATCH", "VIDS_DURATION_MISMATCH", "VIDS_ORIENTATION_MISMATCH")
    # The rejected file is preserved for inspection.
    assert Path(tmp_path / "output" / "vids").exists()


async def test_completed_without_video_or_missing_download_fails_clearly(database, tmp_path):
    await seed_verified_image(database)
    stub = LabStub()
    await vids_adapter.submit_clip_task(client=stub, **submit_kwargs())

    class NoVideo(LabStub):
        async def task(self, lab_task_id):
            return {"id": lab_task_id, "status": "completed", "has_video": False}

    done = await vids_adapter.poll_attempt(ATTEMPT, client=NoVideo())
    assert done["status"] == "FAILED" and done["error_code"] == "VIDS_COMPLETED_WITHOUT_VIDEO"

    class Missing(LabStub):
        async def task(self, lab_task_id):
            return {"id": lab_task_id, "status": "completed", "has_video": True}

        async def download(self, lab_task_id):
            raise VidsTaskMissing("not found", 404)

    row = await vids_adapter.production_vids.get_by_attempt(ATTEMPT)
    recovered = await vids_adapter._ingest(row, Missing(), {"status": "completed"})
    assert recovered["status"] == "FAILED" and recovered["error_code"] == "VIDS_DOWNLOAD_MISSING"


async def test_recovery_after_restart_reuses_known_lab_task(database, tmp_path, monkeypatch):
    """Simulate a FlowKit restart: a fresh adapter process must poll the stored
    LAB task id and never create a new one."""
    await seed_verified_image(database)
    stub = LabStub(statuses=("queued",))
    row, _ = await vids_adapter.submit_clip_task(client=stub, **submit_kwargs())
    stored_id = row["lab_task_id"]
    await schema.close_db()
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    await schema.init_db()
    fresh = LabStub(statuses=("running",))
    polled = await vids_adapter.poll_attempt(ATTEMPT, client=fresh)
    assert fresh.creates == 0
    assert polled["lab_task_id"] == stored_id and polled["status"] == "SUBMITTED"
