"""Start, stop and inspect the local muse2api gateway from the Flow x Muse tab.

The gateway is deliberately NOT started with FlowKit: the user presses a button.
Only one fixed command is ever run — `<MUSE2API_DIR>/.venv/Scripts/python.exe -m
uvicorn app:app --host 127.0.0.1 --port <port>` — detached from the backend so it
survives a FlowKit restart.

Safety rules encoded here:
- Never a second copy: start is refused while /healthz answers, while the port is
  held by something else, or while a start is still in flight.
- Never stop a foreign process: stop only kills a PID whose command line is the
  gateway venv running app:app; anything else is reported and left alone.
- Never a gateway without a key: the gateway invents (and logs) a key when
  .env has none, so start refuses instead.
- Stopping is refused while Muse work is still running, on either side.
- The API key is read from the environment or the gateway's own .env and never
  returned, logged or written anywhere.
"""
import asyncio
import os
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

from agent.config import BASE_DIR, MUSE2API_DIR, MUSE2API_URL

_PORT = urlsplit(MUSE2API_URL).port or 18610
_BASE_URL = f'http://127.0.0.1:{_PORT}'
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
# How long a stopped gateway may keep the port before stop() calls it a failure.
_STOP_WAIT = 20.0
_RUNTIME = {'proc': None, 'pid': None, 'log_path': None, 'started_at': None}
_START_LOCK = asyncio.Lock()


class MuseGatewayProcessError(RuntimeError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def gateway_dir():
    return Path(MUSE2API_DIR)


def _python():
    return gateway_dir() / '.venv' / 'Scripts' / 'python.exe'


def log_path():
    return Path(BASE_DIR) / 'logs' / 'muse2api-gateway.log'


def dotenv_key():
    """The gateway's own API key from its .env; empty when absent. Never logged."""
    path = gateway_dir() / '.env'
    try:
        for line in path.read_text(encoding='utf-8').splitlines():
            if line.startswith('MUSE2API_KEY='):
                return line.split('=', 1)[1].strip()
    except OSError:
        return ''
    return ''


def gateway_key():
    """Key FlowKit talks with: the environment wins, then the gateway's .env."""
    return (os.environ.get('MUSE2API_KEY') or '').strip() or dotenv_key()


def _port_open(timeout=0.6):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex(('127.0.0.1', _PORT)) == 0


def _healthz(timeout=2.0):
    import json
    from urllib.error import URLError
    from urllib.request import urlopen
    try:
        with urlopen(f'{_BASE_URL}/healthz', timeout=timeout) as response:
            return json.loads(response.read().decode('utf-8')).get('status') == 'ok'
    except (URLError, OSError, ValueError):
        return False


def _port_owner():
    if os.name != 'nt':
        return None
    try:
        out = subprocess.run(['netstat', '-ano', '-p', 'TCP'], capture_output=True, text=True,
                             timeout=20, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in (out.stdout or '').splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[3] == 'LISTENING' and parts[1].endswith(f':{_PORT}'):
            try:
                return int(parts[4])
            except ValueError:
                return None
    return None


def _command_line(pid):
    if os.name != 'nt' or not pid:
        return ''
    try:
        out = subprocess.run(
            ['powershell', '-NoProfile', '-NonInteractive', '-Command',
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"],
            capture_output=True, text=True, timeout=25, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return ''
    return (out.stdout or '').strip()


def _parent_pid(pid):
    if os.name != 'nt' or not pid:
        return None
    try:
        out = subprocess.run(
            ['powershell', '-NoProfile', '-NonInteractive', '-Command',
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').ParentProcessId"],
            capture_output=True, text=True, timeout=25, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return None
    try:
        return int((out.stdout or '').strip())
    except ValueError:
        return None


def _is_our_gateway(pid):
    """True only for this gateway venv running app:app; a foreign listener is never killed.

    The venv's python.exe is a shim on this machine: it re-runs uvicorn from the
    base interpreter, so the process holding the port is a child of ours and its
    own command line names the base python. Hence the walk up the parent chain.
    """
    seen = set()
    while pid and pid not in seen and len(seen) < 4:
        seen.add(pid)
        command = _command_line(pid).lower()
        if command and (str(_python()).lower() in command and str(gateway_dir()).lower() in command
                        and 'uvicorn' in command and 'app:app' in command):
            return True
        pid = _parent_pid(pid)
    return False


def _gateway_pid(pid):
    """Topmost process of this gateway's launch chain, so killing it /T takes the child down too."""
    top, seen = None, set()
    while pid and pid not in seen and len(seen) < 4:
        seen.add(pid)
        if _is_our_gateway(pid):
            top = pid
        pid = _parent_pid(pid)
    return top


def _kills_ourselves(pid):
    """True when the target is this backend or one of its ancestors.

    A command line is the only thing that identifies the gateway, and a command
    line is a string: this check is structural instead. Killing ourselves (or the
    shell above us) is never a valid way to stop a gateway.
    """
    me, seen = os.getpid(), set()
    while me and me not in seen and len(seen) < 8:
        if me == pid:
            return True
        seen.add(me)
        me = _parent_pid(me)
    return False


def _reap():
    proc = _RUNTIME['proc']
    if proc is not None and proc.poll() is not None:
        _RUNTIME.update(proc=None, pid=None)


def state():
    """{'state': stopped|starting|running|foreign, 'url', 'pid', 'detail', 'log_path'}."""
    _reap()
    running = _healthz()
    pid = _RUNTIME['pid']
    if running:
        return _result('running', pid or _port_owner(), 'Gateway Muse đang chạy.', running=True)
    if _RUNTIME['proc'] is not None and _port_open():
        return _result('starting', pid, 'Gateway Muse đang khởi động.', running=False)
    if _port_open():
        return _result('foreign', _port_owner(), f'Cổng {_PORT} đang bị một chương trình khác giữ.', running=False)
    return _result('stopped', None, 'Gateway Muse đang tắt.', running=False)


def _result(state_name, pid, detail, running):
    return {'state': state_name, 'url': _BASE_URL, 'pid': pid, 'detail': detail,
            'running': running, 'log_path': str(log_path()), 'log_tail': _log_tail()}


def _log_tail(lines=8):
    try:
        text = log_path().read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return []
    return [line for line in text[-lines:] if line.strip()]


def _spawn():
    target = log_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    stream = open(target, 'ab')
    env = os.environ.copy()
    # The gateway reads its own .env; an inherited URL/key/port would silently
    # point a second install at this one's key.
    for name in [k for k in env if k.startswith('MUSE2API_')]:
        env.pop(name, None)
    env['PYTHONUTF8'] = '1'
    flags = _NO_WINDOW
    if os.name == 'nt':
        flags |= subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        proc = subprocess.Popen(
            [str(_python()), '-m', 'uvicorn', 'app:app', '--host', '127.0.0.1', '--port', str(_PORT)],
            cwd=str(gateway_dir()), env=env, stdin=subprocess.DEVNULL, stdout=stream,
            stderr=subprocess.STDOUT, creationflags=flags, close_fds=True)
    finally:
        stream.close()
    _RUNTIME.update(proc=proc, pid=proc.pid, log_path=str(target), started_at=time.time())
    return proc.pid


async def start(start_timeout=90.0):
    """Start the gateway once; returns the state after /healthz answers."""
    async with _START_LOCK:
        current = await asyncio.to_thread(state)
        if current['state'] in ('running', 'starting'):
            return {**current, 'detail': 'Gateway Muse đã chạy; không bật thêm bản thứ hai.'}
        if current['state'] == 'foreign':
            raise MuseGatewayProcessError(
                f"Cổng {_PORT} đang bị một chương trình khác giữ; không bật gateway để tránh trùng.")
        if not _python().is_file():
            raise MuseGatewayProcessError(f'Không thấy python của gateway tại {_python()}.')
        if not (gateway_dir() / 'app.py').is_file():
            raise MuseGatewayProcessError(f'Không thấy app.py trong {gateway_dir()}.')
        if not gateway_key():
            raise MuseGatewayProcessError(
                f'Gateway chưa có MUSE2API_KEY trong .env ({gateway_dir()}); hãy tạo khóa trước khi bật.')
        await asyncio.to_thread(_spawn)
        deadline = time.monotonic() + start_timeout
        while time.monotonic() < deadline:
            if await asyncio.to_thread(_healthz, 1.0):
                return {**await asyncio.to_thread(state), 'detail': 'Đã khởi động gateway Muse.'}
            if _RUNTIME['proc'] is not None and _RUNTIME['proc'].poll() is not None:
                break
            await asyncio.sleep(1.0)
        _reap()
        tail = ' | '.join(_log_tail(3))
        raise MuseGatewayProcessError(
            'Gateway Muse không trả lời /healthz kịp.' + (f' Log: {tail}' if tail else ''), 504)


async def _open_work():
    """Muse work still running on either side: FlowKit tasks and gateway tasks."""
    from agent.db import schema
    async with schema._db_lock:
        db = await schema.get_db()
        row = await (await db.execute(
            "SELECT (SELECT count(*) FROM production_muse_task WHERE status IN ('PENDING','SUBMITTED')) "
            "+ (SELECT count(*) FROM production_muse_image_task WHERE status IN ('PENDING','SUBMITTED'))")).fetchone()
    ours = int(row[0]) if row else 0
    return ours, await asyncio.to_thread(_gateway_open_tasks)


def _gateway_open_tasks():
    if not _healthz():
        return 0
    import json
    from urllib.error import URLError
    from urllib.request import Request, urlopen
    key = gateway_key()
    if not key:
        return 0
    try:
        request = Request(f'{_BASE_URL}/admin/tasks?limit=200', headers={'Authorization': f'Bearer {key}'})
        with urlopen(request, timeout=10) as response:
            tasks = json.loads(response.read().decode('utf-8')).get('tasks') or []
    except (URLError, OSError, ValueError):
        return 0
    return sum(1 for t in tasks if str(t.get('status')) in ('queued', 'processing'))


async def snapshot():
    """state() plus how much Muse work is open (the UI blocks "Tắt Muse" on it)."""
    current = await asyncio.to_thread(state)
    ours, theirs = await _open_work()
    return {**current, 'open_tasks': ours + theirs}


async def stop():
    """Stop the gateway, but only our own process and only when nothing is running."""
    ours, theirs = await _open_work()
    if ours or theirs:
        raise MuseGatewayProcessError(
            f'Còn {ours} clip Muse của FlowKit và {theirs} task của gateway đang chạy; '
            'đợi xong hoặc tạm dừng lô rồi mới tắt gateway.')
    current = await asyncio.to_thread(state)
    if current['state'] == 'stopped':
        return {**current, 'detail': 'Gateway Muse đã tắt sẵn.'}
    pid = await asyncio.to_thread(_gateway_pid, _RUNTIME['pid'] or await asyncio.to_thread(_port_owner))
    if pid and await asyncio.to_thread(_kills_ourselves, pid):
        raise MuseGatewayProcessError('Không tắt tiến trình của chính FlowKit; chỉ tắt gateway muse2api.')
    if not pid:
        raise MuseGatewayProcessError(
            f'Cổng {_PORT} không do gateway muse2api của FlowKit giữ; không tắt chương trình lạ.')
    done = await asyncio.to_thread(subprocess.run, ['taskkill', '/PID', str(pid), '/T', '/F'],
                                   capture_output=True, text=True, timeout=30, creationflags=_NO_WINDOW)
    # taskkill's exit code is not a verdict: it has answered 255 after a kill that
    # did land, and 0 for a tree where only the parent died. The closed port is
    # the evidence; the message is only worth quoting when the port stays open.
    deadline = time.monotonic() + _STOP_WAIT
    while time.monotonic() < deadline:
        if not await asyncio.to_thread(_port_open):
            _RUNTIME.update(proc=None, pid=None, log_path=None, started_at=None)
            return {**await asyncio.to_thread(state), 'detail': 'Đã tắt gateway Muse.'}
        await asyncio.sleep(0.5)
    said = ' '.join(str(getattr(done, 'stdout', '') or getattr(done, 'stderr', '') or '').split())
    raise MuseGatewayProcessError(
        f'Gateway vẫn giữ cổng {_PORT} sau khi tắt (mã {done.returncode}'
        + (f': {said}' if said else '') + ').', 500)
