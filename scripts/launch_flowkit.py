"""Portable FlowKit launcher and safe local .env loader (Phase 3b.3A).

Reads local configuration as plain data (never executes shell commands or expands
shell variables), applies safe release defaults (FLOWKIT_MODES=MUSE,
MUSE_ALLOW_EXTRA_TOKENS=1, FLOWKIT_MUSE_IMAGES=0), supplies MUSE2API_KEY from
the gateway's own .env in memory without logging secrets, runs preflight checks
(dependencies, key, pinned Muse image dir, port conflicts), and starts Backend
and Dashboard without starting Google Vids LAB or triggering any generation.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Mapping

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agent.config import parse_ui_modes  # noqa: E402

_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SECRET_TOKENS = ("KEY", "SECRET", "TOKEN", "COOKIE", "PASSWORD", "AUTH")
_NON_SECRET_NAMES = frozenset({"MUSE_ALLOW_EXTRA_TOKENS"})
PLACEHOLDER_KEYS = frozenset({
    "",
    "m2a_your_secret_admin_key_here",
    "your_key_here",
    "changeme",
})


class ConfigError(ValueError):
    """Raised when local configuration syntax or values are invalid."""


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a KEY=VALUE file strictly as plain data (no execution/expansion)."""
    if not path.is_file():
        return {}
    result: dict[str, str] = {}
    text = path.read_text(encoding="utf-8-sig")
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfigError(f"Cấu hình không hợp lệ tại {path.name}:{lineno} (thiếu dấu '=').")
        key, value = line.split("=", 1)
        key = key.strip()
        if not _KEY_RE.fullmatch(key):
            raise ConfigError(f"Tên biến cấu hình không hợp lệ tại {path.name}:{lineno}: {key!r}.")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        result[key] = value
    return result


def is_secret_name(name: str) -> bool:
    upper = name.upper()
    if upper in _NON_SECRET_NAMES:
        return False
    return any(token in upper for token in _SECRET_TOKENS)


def redact_env_summary(env: Mapping[str, str], keys: tuple[str, ...]) -> dict[str, str]:
    """Build a safe display dictionary that never exposes keys or cookies."""
    summary: dict[str, str] = {}
    for key in keys:
        val = env.get(key, "")
        if is_secret_name(key):
            summary[key] = "<set>" if val else "<empty>"
        else:
            summary[key] = val
    return summary


def _parse_port(name: str, raw: str) -> int:
    try:
        port = int(str(raw).strip())
    except ValueError as exc:
        raise ConfigError(f"Cổng {name} không hợp lệ: {raw!r} (cần số nguyên 1024..65535).") from exc
    if not 1024 <= port <= 65535:
        raise ConfigError(f"Cổng {name}={port} nằm ngoài phạm vi cho phép (1024..65535).")
    return port


def _resolve_dir(raw: str, root: Path) -> str:
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    return str(candidate.resolve())


def resolve_runtime_env(
    root: Path = ROOT_DIR,
    *,
    base_env: Mapping[str, str] | None = None,
    env_file: Path | None = None,
) -> tuple[dict[str, str], dict[str, str], dict[str, Any]]:
    """Compute backend env, dashboard env, and safe metadata.

    Precedence: process environment > local .env > release defaults.
    MUSE2API_KEY is never copied to dashboard_env and never logged.
    FLOWKIT_MUSE_EXPECTED_DIR is never derived from MUSE2API_DIR here so the
    backend safety gate stays strictly independent.
    """
    root = Path(root).resolve()
    proc_env = dict(os.environ if base_env is None else base_env)
    dotenv_path = Path(env_file) if env_file is not None else (root / ".env")
    local_values = parse_env_file(dotenv_path)

    default_gateway = str((root.parent / "muse2api-czg").resolve())
    release_defaults = {
        "API_HOST": "127.0.0.1",
        "API_PORT": "8100",
        "WS_HOST": "127.0.0.1",
        "WS_PORT": "9222",
        "FLOW_DASHBOARD_PORT": "5173",
        "FLOWKIT_MODES": "MUSE",
        "MUSE_ALLOW_EXTRA_TOKENS": "1",
        "FLOWKIT_MUSE_IMAGES": "0",
        "MUSE2API_URL": "http://127.0.0.1:18610",
        "MUSE2API_DIR": default_gateway,
    }

    backend_env = dict(proc_env)
    # Apply local .env only where process env is unset or empty.
    for key, val in local_values.items():
        if key not in proc_env or not str(proc_env[key]).strip():
            backend_env[key] = val
    # Apply release defaults where still unset or empty.
    for key, default in release_defaults.items():
        if not str(backend_env.get(key, "")).strip():
            backend_env[key] = default

    backend_env["PYTHONUTF8"] = "1"
    backend_env["PYTHONIOENCODING"] = "utf-8"

    # Normalize MUSE2API_DIR relative to root if a relative path was entered.
    backend_env["MUSE2API_DIR"] = _resolve_dir(backend_env["MUSE2API_DIR"], root)

    # Enable account-unverified https://flow.google.com/project/<uuid> selection
    # out of the box on the pinned default Production ports (both fresh installs
    # and upgrades from older .env files), while honoring any explicit override
    # (e.g. FLOW_PROD_EXPLICIT_TAB=OFF) and never widening non-default ports.
    explicit_tab_configured = (
        "FLOW_PROD_EXPLICIT_TAB" in proc_env
        or "FLOW_PROD_EXPLICIT_TAB" in local_values
    )
    if (
        not explicit_tab_configured
        and backend_env["API_HOST"] == "127.0.0.1"
        and backend_env["WS_HOST"] == "127.0.0.1"
        and str(backend_env["API_PORT"]).strip() == "8100"
        and str(backend_env["WS_PORT"]).strip() == "9222"
    ):
        backend_env["FLOW_PROD_EXPLICIT_TAB"] = "ACCOUNT_UNVERIFIED_ACCEPTED"

    # Validate FLOWKIT_MODES early using backend's own parser.
    try:
        modes = parse_ui_modes(backend_env["FLOWKIT_MODES"])
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    backend_env["FLOWKIT_MODES"] = ",".join(modes)

    api_port = _parse_port("API_PORT", backend_env["API_PORT"])
    ws_port = _parse_port("WS_PORT", backend_env["WS_PORT"])
    ui_port = _parse_port("FLOW_DASHBOARD_PORT", backend_env["FLOW_DASHBOARD_PORT"])
    if len({api_port, ws_port, ui_port}) != 3:
        raise ConfigError(
            f"Ba cổng API_PORT={api_port}, WS_PORT={ws_port}, FLOW_DASHBOARD_PORT={ui_port} "
            "phải khác nhau."
        )

    # Safe key supply: prefer explicit env/.env, otherwise read from gateway's own .env in memory.
    key_source = "missing"
    key_value = str(backend_env.get("MUSE2API_KEY", "")).strip()
    if key_value:
        key_source = "process_or_local_env"
    else:
        gw_env_path = Path(backend_env["MUSE2API_DIR"]) / ".env"
        if gw_env_path.is_file():
            gw_values = parse_env_file(gw_env_path)
            gw_key = gw_values.get("MUSE2API_KEY", "").strip()
            if gw_key:
                key_value = gw_key
                key_source = "gateway_dotenv"
    if key_value:
        backend_env["MUSE2API_KEY"] = key_value
    else:
        backend_env.pop("MUSE2API_KEY", None)

    key_valid = bool(key_value) and key_value.lower() not in PLACEHOLDER_KEYS

    # Both backend API, WebSocket, and dashboard must bind strictly to loopback.
    # Reject 0.0.0.0 and any non-loopback host to prevent unintended LAN exposure.
    for host_key in ("API_HOST", "WS_HOST"):
        raw_host = backend_env[host_key].strip().lower()
        if raw_host not in ("127.0.0.1", "localhost"):
            raise ConfigError(
                f"{host_key}={backend_env[host_key]!r} không được phép trong launcher phát hành "
                "(chỉ cho phép loopback 127.0.0.1 hoặc localhost, không bind 0.0.0.0)."
            )
        backend_env[host_key] = "127.0.0.1"

    dashboard_env = {k: v for k, v in proc_env.items() if not is_secret_name(k)}
    dashboard_env["FLOW_DASHBOARD_PORT"] = str(ui_port)
    dashboard_env["FLOW_BACKEND_URL"] = f"http://127.0.0.1:{api_port}"
    dashboard_env["PYTHONUTF8"] = "1"
    dashboard_env["PYTHONIOENCODING"] = "utf-8"

    meta = {
        "root": str(root),
        "env_file": str(dotenv_path),
        "env_file_exists": dotenv_path.is_file(),
        "api_host": backend_env["API_HOST"],
        "api_port": api_port,
        "ws_host": backend_env["WS_HOST"],
        "ws_port": ws_port,
        "dashboard_port": ui_port,
        "modes": list(modes),
        "muse_only": modes == ("MUSE",),
        "gateway_dir": backend_env["MUSE2API_DIR"],
        "key_source": key_source,
        "key_valid": key_valid,
    }
    return backend_env, dashboard_env, meta


def is_port_in_use(host: str, port: int) -> bool:
    """Return True if a listener already holds host:port."""
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "", "localhost") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        if sock.connect_ex((probe_host, port)) == 0:
            return True
    # Also check bindability to catch listeners bound to wildcard or IPv6/IPv4 edge cases.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((probe_host, port))
        except OSError:
            return True
    return False


def _find_npm(which: Callable[[str], str | None]) -> str | None:
    for name in ("npm.cmd", "npm"):
        found = which(name)
        if found:
            return found
    return None


def preflight(
    root: Path,
    backend_env: Mapping[str, str],
    meta: Mapping[str, Any],
    *,
    port_checker: Callable[[str, int], bool] = is_port_in_use,
    which: Callable[[str], str | None] = shutil.which,
) -> list[str]:
    """Validate dependencies, key, pinned Muse image gate, and free ports."""
    root = Path(root).resolve()
    errors: list[str] = []

    venv_python = root / ".venv" / "Scripts" / "python.exe"
    if not venv_python.is_file():
        errors.append(f"Thiếu môi trường Python (.venv): {venv_python}. Hãy chạy setup.ps1.")

    dashboard_dir = root / "dashboard"
    if not (dashboard_dir / "package.json").is_file():
        errors.append(f"Thiếu mã nguồn dashboard: {dashboard_dir / 'package.json'}.")
    elif not (dashboard_dir / "node_modules").exists():
        errors.append(f"Thiếu thư viện dashboard (node_modules): {dashboard_dir / 'node_modules'}. Hãy chạy setup.ps1.")

    if not which("node"):
        errors.append("Không tìm thấy Node.js (node) trong PATH. Hãy cài Node.js (^20.19.0, ^22.13.0 hoặc >=24) rồi chạy lại.")
    if not _find_npm(which):
        errors.append("Không tìm thấy npm trong PATH. Hãy cài Node.js (^20.19.0, ^22.13.0 hoặc >=24) rồi chạy lại.")

    gw_dir = Path(meta["gateway_dir"])
    if not gw_dir.is_dir():
        errors.append(f"Không tìm thấy thư mục Muse gateway (MUSE2API_DIR): {gw_dir}. "
                      "Đặt muse2api-czg cạnh FlowKit hoặc cấu hình MUSE2API_DIR trong .env.")
    else:
        if not (gw_dir / "app.py").is_file():
            errors.append(f"Thiếu app.py trong Muse gateway: {gw_dir}.")
        gw_python = gw_dir / ".venv" / "Scripts" / "python.exe"
        if not gw_python.is_file():
            errors.append(f"Thiếu môi trường Python của Muse gateway: {gw_python}. Hãy chạy setup.ps1.")

    if not meta["key_valid"]:
        errors.append(
            f"Thiếu hoặc chưa thay đổi MUSE2API_KEY (kiểm tra {gw_dir / '.env'} hoặc chạy setup.ps1). "
            "Không ghi key trực tiếp vào launcher hay Git."
        )

    if backend_env.get("FLOWKIT_MUSE_IMAGES") == "1":
        expected = backend_env.get("FLOWKIT_MUSE_EXPECTED_DIR", "").strip()
        if not expected or not os.path.isabs(expected):
            errors.append(
                "FLOWKIT_MUSE_IMAGES=1 yêu cầu khai báo đường dẫn tuyệt đối FLOWKIT_MUSE_EXPECTED_DIR "
                "trùng khớp MUSE2API_DIR."
            )
        elif Path(expected).resolve() != gw_dir.resolve():
            errors.append(
                f"FLOWKIT_MUSE_EXPECTED_DIR ({expected}) không khớp MUSE2API_DIR ({gw_dir})."
            )
        if meta["api_port"] != 8100 or backend_env.get("MUSE2API_URL", "").rstrip("/") != "http://127.0.0.1:18610":
            errors.append(
                "FLOWKIT_MUSE_IMAGES=1 trên bản phát hành yêu cầu API_PORT=8100 và "
                "MUSE2API_URL=http://127.0.0.1:18610 để khớp safety gate."
            )
        if backend_env.get("FLOW_AGENT_DIR", "").strip():
            errors.append(
                "FLOWKIT_MUSE_IMAGES=1 trên cổng 8100 yêu cầu để trống FLOW_AGENT_DIR."
            )

    for label, host, port in (
        ("Backend API (API_PORT)", meta["api_host"], meta["api_port"]),
        ("Extension WebSocket (WS_PORT)", meta["ws_host"], meta["ws_port"]),
        ("Dashboard (FLOW_DASHBOARD_PORT)", "127.0.0.1", meta["dashboard_port"]),
    ):
        if port_checker(host, port):
            errors.append(
                f"Xung đột cổng: {label} tại {host}:{port} đang bị tiến trình khác sử dụng. "
                "Hãy đóng ứng dụng chiếm cổng hoặc đổi cổng trong file .env."
            )

    return errors


def start_services(
    root: Path,
    backend_env: Mapping[str, str],
    dashboard_env: Mapping[str, str],
    meta: Mapping[str, Any],
    *,
    popen: Callable[..., Any] = subprocess.Popen,
    which: Callable[[str], str | None] = shutil.which,
) -> tuple[Any, Any]:
    """Start Backend and Dashboard via argument lists (no shell=True, no LAB, no generation)."""
    root = Path(root).resolve()
    venv_python = str(root / ".venv" / "Scripts" / "python.exe")
    npm_cmd = _find_npm(which) or "npm.cmd"

    flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0) if os.name == "nt" else 0

    backend_proc = popen(
        [
            venv_python,
            "-m",
            "uvicorn",
            "agent.main:app",
            "--host",
            str(meta["api_host"]),
            "--port",
            str(meta["api_port"]),
        ],
        cwd=str(root),
        env=dict(backend_env),
        creationflags=flags,
    )
    dashboard_proc = popen(
        [
            npm_cmd,
            "run",
            "dev",
            "--",
            "--host",
            "127.0.0.1",
            "--port",
            str(meta["dashboard_port"]),
        ],
        cwd=str(root / "dashboard"),
        env=dict(dashboard_env),
        creationflags=flags,
    )
    return backend_proc, dashboard_proc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Portable FlowKit launcher")
    parser.add_argument("--root", type=Path, default=ROOT_DIR, help="FlowKit install directory")
    parser.add_argument("--env-file", type=Path, default=None, help="Optional local .env path")
    parser.add_argument("--check-only", action="store_true", help="Validate config and preflight only")
    args = parser.parse_args(argv)

    try:
        backend_env, dashboard_env, meta = resolve_runtime_env(args.root, env_file=args.env_file)
    except ConfigError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    safe = redact_env_summary(
        backend_env,
        (
            "API_HOST",
            "API_PORT",
            "WS_PORT",
            "FLOW_DASHBOARD_PORT",
            "FLOWKIT_MODES",
            "MUSE_ALLOW_EXTRA_TOKENS",
            "FLOWKIT_MUSE_IMAGES",
            "MUSE2API_URL",
            "MUSE2API_DIR",
            "FLOWKIT_MUSE_EXPECTED_DIR",
            "MUSE2API_KEY",
        ),
    )

    print("============================================================")
    print("  FLOWKIT LAUNCHER (PORTABLE)")
    print("============================================================")
    print(f"  Root       : {meta['root']}")
    print(f"  Config     : {meta['env_file']} ({'loaded' if meta['env_file_exists'] else 'defaults'})")
    print(f"  UI Modes   : {safe['FLOWKIT_MODES']}")
    print(f"  Extra Token: {safe['MUSE_ALLOW_EXTRA_TOKENS']}")
    print(f"  Muse Images: {safe['FLOWKIT_MUSE_IMAGES']}")
    print(f"  Gateway Dir: {safe['MUSE2API_DIR']}")
    print(f"  Gateway Key: {safe['MUSE2API_KEY']} (source: {meta['key_source']})")
    print("============================================================")

    errors = preflight(args.root, backend_env, meta)
    if errors:
        for err in errors:
            print(f"[ERROR] {err}", file=sys.stderr)
        return 1

    if args.check_only:
        print("[OK] Preflight dat. Khong khoi dong tien trinh (--check-only).")
        return 0

    start_services(args.root, backend_env, dashboard_env, meta)
    print(f"[OK] Backend  : http://{meta['api_host']}:{meta['api_port']}")
    print(f"[OK] Dashboard: http://127.0.0.1:{meta['dashboard_port']}/production")
    print("[INFO] Muse gateway giu trang thai tat; bam 'Khoi dong Muse' trong giao dien khi can.")
    print("[INFO] Khong tu dong khoi dong Google Vids LAB hay gui generation.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
