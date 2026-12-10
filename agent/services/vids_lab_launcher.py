"""Explicit Hybrid button only; fixed Production LAB BAT, never generation."""
import os
from pathlib import Path
import socket
import subprocess
import threading
import time

import httpx

from agent.config import LAB_ROOT

LAB_URL = 'http://127.0.0.1:8088'
LAB_BAT = Path(LAB_ROOT) / '启动视频工坊.bat'
_lock = threading.Lock()
_process = None
_started_at = 0.0


def _probe():
    # Only ECONNREFUSED means offline. Timeout/reset/wrong service fails closed.
    try:
        # Windows loopback refusal can take ~2s; shorter deadlines mask a free port.
        with socket.create_connection(('127.0.0.1', 8088), timeout=3):
            pass
    except ConnectionRefusedError:
        return 'offline'
    except OSError:
        return 'blocked'
    try:
        with httpx.Client(timeout=2, trust_env=False) as client:
            response = client.get(f'{LAB_URL}/api/health')
        data = response.json()
        if response.status_code == 200 and isinstance(data, dict) and data.get('service') == 'video_farm_studio' and data.get('status') == 'healthy':
            return 'ready'
    except (httpx.HTTPError, ValueError):
        pass
    return 'blocked'


def _result(state, message, can_start=False):
    return dict(state=state, message=message, can_start=can_start, url=f'{LAB_URL}/vids')


def _status():
    state = _probe()
    if state == 'ready':
        return _result('ready', 'LAB sẵn sàng')
    # Keep the handle even after timeout: cmd/BAT may still be starting or paused.
    # Single FlowKit backend process owns this guard; port probe also covers external LABs.
    if _process is not None and _process.poll() is None:
        if time.monotonic() - _started_at < 45:
            return _result('starting', 'Đang khởi động...')
        return _result('failed', 'LAB chưa sẵn sàng. Kiểm tra cửa sổ BAT; đóng launcher lỗi trước khi thử lại.')
    if state == 'blocked':
        return _result('failed', 'Cổng 8088 đang bận hoặc chưa xác minh được LAB. Không khởi động thêm; kiểm tra LAB rồi tải lại trạng thái.')
    if _process is not None:
        return _result('failed', 'Launcher đã dừng nhưng LAB chưa hoạt động. Kiểm tra môi trường Python rồi thử lại.', True)
    return _result('offline', 'LAB chưa chạy', True)


def status():
    with _lock:
        return _status()


def start():
    global _process, _started_at
    with _lock:
        current = _status()
        if not current['can_start']:
            return current
        if os.name != 'nt' or not LAB_BAT.is_file():
            return _result('failed', 'Không tìm thấy BAT Production hoặc môi trường không phải Windows. Kiểm tra cài đặt LAB.', True)
        try:
            # cmd /s /c needs outer quotes around a quoted BAT path containing spaces.
            # New console preserves BAT output and its existing pause; no shell input from UI.
            _process = subprocess.Popen(
                f'cmd.exe /d /s /c ""{LAB_BAT}""',
                cwd=str(LAB_BAT.parent), creationflags=subprocess.CREATE_NEW_CONSOLE)
        except OSError:
            return _result('failed', 'Không mở được BAT Production. Kiểm tra quyền chạy và môi trường LAB.', True)
        _started_at = time.monotonic()
        return _result('starting', 'Đang khởi động...')
