"""Gateway start/stop/state (Flow x Muse): no real gateway, no process spawned.

Every OS touch point (port probe, /healthz, netstat owner, command line, Popen,
taskkill) is replaced, so the tests prove the rules: never a second copy,
never a foreign kill, never a keyless gateway, never a stop while Muse works,
and the key never leaves the process.
"""
import json

import pytest

from agent.services import muse_gateway_process as gw
from agent.services.muse_client import MuseGatewayClient
from tests.unit.test_production_muse import fresh_db  # noqa: F401  (fixture)

SECRET = "m2a_" + "s" * 48


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    root = tmp_path / "muse2api"
    (root / ".venv" / "Scripts").mkdir(parents=True)
    (root / ".venv" / "Scripts" / "python.exe").write_bytes(b"")
    (root / "app.py").write_text("app = None\n", encoding="utf-8")
    (root / ".env").write_text(f"OTHER=1\nMUSE2API_KEY={SECRET}\n", encoding="utf-8")
    monkeypatch.setattr(gw, "MUSE2API_DIR", str(root))
    monkeypatch.setattr(gw, "BASE_DIR", tmp_path / "agent")
    monkeypatch.delenv("MUSE2API_KEY", raising=False)
    monkeypatch.setattr(gw, "_RUNTIME", {"proc": None, "pid": None, "log_path": None, "started_at": None})
    world = {"port": False, "health": False, "owner": None, "cmd": "", "cmds": {}, "parents": {},
             "spawned": 0, "killed": [], "gateway_tasks": []}
    monkeypatch.setattr(gw, "_port_open", lambda timeout=0.6: world["port"])
    monkeypatch.setattr(gw, "_healthz", lambda timeout=2.0: world["health"])
    monkeypatch.setattr(gw, "_port_owner", lambda: world["owner"])
    monkeypatch.setattr(gw, "_command_line", lambda pid: world["cmds"].get(pid, world["cmd"]))
    monkeypatch.setattr(gw, "_parent_pid", lambda pid: world["parents"].get(pid))

    class Proc:
        pid = 4242

        def poll(self):
            return None

    def spawn():
        world["spawned"] += 1
        world.update(port=True, health=True, owner=4242)
        gw._RUNTIME.update(proc=Proc(), pid=4242)
        return 4242

    monkeypatch.setattr(gw, "_spawn", spawn)

    class Done:
        returncode = 0

    def run(args, **_kwargs):
        assert args[0] == "taskkill"
        world["killed"].append(int(args[2]))
        world.update(port=False, health=False, owner=None)
        return Done()

    monkeypatch.setattr(gw.subprocess, "run", run)

    async def open_tasks():
        return 0, sum(1 for t in world["gateway_tasks"] if t in ("queued", "processing"))

    world["root"] = root
    world["open_tasks"] = open_tasks
    return world


def our_cmd(root):
    return f'"{root}\\.venv\\Scripts\\python.exe" -m uvicorn app:app --host 127.0.0.1 --port 18610'


def test_state_names_and_no_secret_in_payload(gateway):
    assert gw.state()["state"] == "stopped"
    gateway.update(port=True)
    assert gw.state()["state"] == "foreign"
    gateway.update(health=True, owner=99)
    payload = gw.state()
    assert payload["state"] == "running" and payload["running"] is True
    assert SECRET not in json.dumps(payload)


async def test_start_spawns_once_and_never_a_second_copy(gateway):
    first = await gw.start(start_timeout=2)
    assert first["state"] == "running" and gateway["spawned"] == 1
    again = await gw.start(start_timeout=2)
    assert again["state"] == "running" and gateway["spawned"] == 1, "a running gateway is reused"
    assert SECRET not in json.dumps(first) + json.dumps(again)


async def test_start_refuses_a_port_held_by_something_else(gateway):
    gateway.update(port=True, owner=77)
    with pytest.raises(gw.MuseGatewayProcessError, match="chương trình khác"):
        await gw.start(start_timeout=1)
    assert gateway["spawned"] == 0


async def test_start_refuses_without_a_key_so_the_gateway_never_invents_and_logs_one(gateway):
    (gateway["root"] / ".env").write_text("OTHER=1\n", encoding="utf-8")
    with pytest.raises(gw.MuseGatewayProcessError, match="MUSE2API_KEY"):
        await gw.start(start_timeout=1)
    assert gateway["spawned"] == 0


async def test_start_refuses_a_missing_install(gateway):
    (gateway["root"] / "app.py").unlink()
    with pytest.raises(gw.MuseGatewayProcessError, match="app.py"):
        await gw.start(start_timeout=1)
    assert gateway["spawned"] == 0


def test_key_order_environment_then_dotenv(gateway, monkeypatch):
    assert gw.gateway_key() == SECRET
    monkeypatch.setenv("MUSE2API_KEY", "env-key")
    assert gw.gateway_key() == "env-key"
    monkeypatch.delenv("MUSE2API_KEY")
    (gateway["root"] / ".env").unlink()
    assert gw.gateway_key() == ""


def test_client_falls_back_to_the_gateway_dotenv_key(gateway):
    client = MuseGatewayClient(base_url="http://127.0.0.1:18610")
    assert client._key == SECRET


async def test_stop_kills_only_our_gateway(gateway, fresh_db):  # noqa: F811
    gateway.update(port=True, health=True, owner=555, cmd=our_cmd(gateway["root"]))
    result = await gw.stop()
    assert result["state"] == "stopped" and gateway["killed"] == [555]


async def test_stop_kills_the_venv_launch_when_the_venv_python_is_a_shim(gateway, fresh_db):  # noqa: F811
    """The venv's python.exe re-runs uvicorn from the base interpreter, so the port
    is held by a child; killing it /T from the venv process takes both down."""
    child = '"C:\\Python312\\python.exe" -m uvicorn app:app --host 127.0.0.1 --port 18610'
    gateway.update(port=True, health=True, owner=777, cmd=child, cmds={777: child, 888: our_cmd(gateway["root"])})
    gateway["parents"][777] = 888
    result = await gw.stop()
    assert gateway["killed"] == [888] and result["state"] == "stopped"


async def test_stop_never_kills_the_flowkit_backend_that_spawned_the_gateway(gateway, fresh_db):  # noqa: F811
    """The gateway is spawned BY the backend, so the backend sits above it in the
    process tree. Only the venv shim may be the target: taskkill /T kills the
    target and its children, never its parent."""
    backend = '"C:\\Python312\\python.exe" -m agent.main'
    shim = our_cmd(gateway["root"])
    child = '"C:\\Python312\\python.exe" -m uvicorn app:app --host 127.0.0.1 --port 18610'
    gateway.update(port=True, health=True, owner=111,
                   cmds={111: child, 222: shim, 333: backend}, parents={111: 222, 222: 333})
    result = await gw.stop()
    assert gateway["killed"] == [222], "the backend (333) must never be a target"
    assert result["state"] == "stopped"


async def test_stop_refuses_when_the_port_is_held_by_the_flowkit_backend(gateway, fresh_db):  # noqa: F811
    gateway.update(port=True, health=True, owner=444, cmd='"C:\\Python312\\python.exe" -m agent.main')
    with pytest.raises(gw.MuseGatewayProcessError, match="chương trình lạ"):
        await gw.stop()
    assert gateway["killed"] == []


async def test_stop_refuses_a_target_that_is_this_backend_or_its_parent(gateway, fresh_db):  # noqa: F811
    """Even if a command line matched, killing ourselves or the shell above us is refused."""
    gateway.update(port=True, health=True, owner=555, cmd=our_cmd(gateway["root"]))
    gateway["parents"][gw.os.getpid()] = 555
    with pytest.raises(gw.MuseGatewayProcessError, match="chính FlowKit"):
        await gw.stop()
    assert gateway["killed"] == []


async def test_stop_treats_a_closed_port_as_success_even_when_taskkill_says_255(gateway, fresh_db, monkeypatch):  # noqa: F811
    """Taskkill has exited 255 on this machine after a kill that did land. Judging by
    its code alone reported a failure for a gateway that was already gone."""
    gateway.update(port=True, health=True, owner=555, cmd=our_cmd(gateway["root"]))

    class Done:
        returncode = 255
        stdout = "ERROR: The process could not be terminated."
        stderr = ""

    def run(args, **_kwargs):
        gateway["killed"].append(int(args[2]))
        gateway.update(port=False, health=False, owner=None)
        return Done()

    monkeypatch.setattr(gw.subprocess, "run", run)
    result = await gw.stop()
    assert result["state"] == "stopped" and result["detail"].startswith("Đã tắt")
    assert gw._RUNTIME["pid"] is None, "a stopped gateway must not keep a pid"


async def test_stop_reports_the_port_still_held_with_what_taskkill_said(gateway, fresh_db, monkeypatch):  # noqa: F811
    gateway.update(port=True, health=True, owner=555, cmd=our_cmd(gateway["root"]))

    class Done:
        returncode = 1
        stdout = "ERROR: Access is denied."
        stderr = ""

    def run(args, **_kwargs):
        gateway["killed"].append(int(args[2]))
        return Done()

    monkeypatch.setattr(gw.subprocess, "run", run)
    monkeypatch.setattr(gw, "_STOP_WAIT", 0.6)
    with pytest.raises(gw.MuseGatewayProcessError, match="Access is denied"):
        await gw.stop()


async def test_stop_never_kills_a_foreign_process(gateway, fresh_db):  # noqa: F811
    gateway.update(port=True, health=True, owner=556,
                   cmd='"C:\\other\\python.exe" -m uvicorn app:app --port 18610')
    with pytest.raises(gw.MuseGatewayProcessError, match="chương trình lạ"):
        await gw.stop()
    assert gateway["killed"] == []


async def test_stop_is_blocked_while_flowkit_muse_tasks_are_open(gateway, fresh_db):  # noqa: F811
    gateway.update(port=True, health=True, owner=557, cmd=our_cmd(gateway["root"]))
    await fresh_db.execute("PRAGMA foreign_keys=OFF")
    await fresh_db.execute(
        "INSERT INTO production_muse_task (id,attempt_id,job_id,clip_id,position,prompt,account_id,"
        "aspect_ratio,duration_sec,idempotency_key,status) "
        "VALUES ('t1','a1','j1','c1',1,'p','acc','9:16',8,'k1','SUBMITTED')")
    await fresh_db.commit()
    with pytest.raises(gw.MuseGatewayProcessError, match="1 clip Muse"):
        await gw.stop()
    assert gateway["killed"] == []


async def test_stop_is_blocked_while_the_gateway_has_running_tasks(gateway, fresh_db, monkeypatch):  # noqa: F811
    gateway.update(port=True, health=True, owner=558, cmd=our_cmd(gateway["root"]),
                   gateway_tasks=["processing", "completed"])
    monkeypatch.setattr(gw, "_open_work", gateway["open_tasks"])
    with pytest.raises(gw.MuseGatewayProcessError, match="1 task của gateway"):
        await gw.stop()
    assert gateway["killed"] == []


async def test_stop_on_a_stopped_gateway_is_a_no_op(gateway, fresh_db):  # noqa: F811
    result = await gw.stop()
    assert result["state"] == "stopped" and gateway["killed"] == []


async def test_snapshot_reports_open_work_for_the_ui(gateway, fresh_db, monkeypatch):  # noqa: F811
    gateway.update(port=True, health=True, owner=559)
    monkeypatch.setattr(gw, "_gateway_open_tasks", lambda: 2)
    payload = await gw.snapshot()
    assert payload["state"] == "running" and payload["open_tasks"] == 2
    assert SECRET not in json.dumps(payload)


def test_spawn_runs_the_fixed_command_without_inherited_muse_env(tmp_path, monkeypatch):
    root = tmp_path / "gw"
    (root / ".venv" / "Scripts").mkdir(parents=True)
    monkeypatch.setattr(gw, "MUSE2API_DIR", str(root))
    monkeypatch.setattr(gw, "BASE_DIR", tmp_path / "agent")
    monkeypatch.setattr(gw, "_RUNTIME", {"proc": None, "pid": None, "log_path": None, "started_at": None})
    monkeypatch.setenv("MUSE2API_KEY", SECRET)
    monkeypatch.setenv("MUSE2API_URL", "http://127.0.0.1:18610")
    seen = {}

    class Proc:
        pid = 31

    def popen(args, **kwargs):
        seen.update(args=args, **kwargs)
        return Proc()

    monkeypatch.setattr(gw.subprocess, "Popen", popen)
    assert gw._spawn() == 31
    assert seen["args"][1:] == ["-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", "18610"]
    assert seen["args"][0].endswith("python.exe") and seen["cwd"] == str(root)
    assert seen["env"]["PYTHONUTF8"] == "1"
    assert not [k for k in seen["env"] if k.startswith("MUSE2API_")], "the key never reaches the child env"
    assert gw.log_path().parent.is_dir()
