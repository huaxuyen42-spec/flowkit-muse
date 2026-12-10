# Hướng dẫn phát triển & đóng góp — FlowKit Muse

Tài liệu này dành cho lập trình viên cài đặt môi trường phát triển, chạy bộ kiểm thử và đóng góp mã nguồn cho **FlowKit Muse**.

## 1. Kiến trúc hai repository

Hệ thống được tách thành hai repository độc lập giao tiếp qua HTTP cục bộ trên `127.0.0.1`:

1. **`flowkit-muse` (repository này):**
   - `agent/`: Backend Python (FastAPI + uvicorn + aiosqlite + WebSocket server cổng `9222`), bao gồm:
     - `agent/config.py`: cấu hình tiến trình và `FLOWKIT_MODES`.
     - `agent/api/`: REST API (`production.py`, `muse.py`, `production_delivery.py`, `projects.py`, ...).
     - `agent/db/`: SQLite schema và lớp dữ liệu (`production_center.py`, `production_input.py`, `production_muse*.py`).
     - `agent/services/`: `flow_client.py`, `flow_batch.py`, `muse_client.py`, `muse_gateway_process.py`, `muse_image.py`, `muse_scheduler.py`, `muse_background.py`.
   - `dashboard/`: Giao diện React + TypeScript + Vite (`src/App.tsx`, `src/production/UiConfigProvider.tsx`, `src/production/BatchCenterPage.tsx`, `src/production/AutoBatchPage.tsx`, `src/production/MuseConfigSection.tsx`, `src/production/MuseVideoReview.tsx`).
   - `extension/`: Chrome Extension MV3 kết nối `https://flow.google.com/` với WebSocket server cục bộ.
   - `scripts/launch_flowkit.py`, `start_flowkit.bat`, `setup.ps1`: cài đặt và khởi động portable trên Windows.
   - `tests/` và `dashboard/tests/`: bộ test unit backend, frontend và extension được chọn lọc sạch cho phát triển.
2. **`muse2api-czg` (repository Muse Gateway):**
   - Dịch vụ FastAPI cục bộ (mặc định `127.0.0.1:18610`), quản lý cookie/tài khoản Muse, giao diện `/admin`, và API `/v1/videos`, `/v1/images/tasks` cho FlowKit.

## 2. Phân biệt repository phát triển chính và repository phát hành

- **Repository phát triển nội bộ (main/DEV):** nơi nhóm phát triển tổng hợp thay đổi, giữ đầy đủ lịch sử git, tài liệu nội bộ và script xuất bản.
- **Repository phát hành (bản này):** được xuất sạch theo allowlist từ một commit SHA cụ thể (ghi nhận trong `RELEASE_SOURCE`), không mang lịch sử nội bộ, dữ liệu runtime hay tài liệu nội bộ.
- Khi cần đồng bộ ngược lên nhánh phát triển chính hoặc phát hành bản mới, luôn thực hiện qua Pull Request có review và xuất lại qua quy trình kiểm soát của nhánh phát triển.

## 3. Chạy môi trường phát triển cục bộ

Sau khi chạy `setup.ps1`:

```powershell
# Cài thêm công cụ test backend nếu cần (pytest, pytest-asyncio, ...)
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

Chạy Backend và Dashboard ở chế độ phát triển trên một thư mục dữ liệu tạm tách biệt để không trộn với dữ liệu làm việc:

```powershell
$env:FLOW_AGENT_DIR = "$env:TEMP\flowkit-dev-data"
$env:API_PORT = "18100"
$env:WS_PORT = "19222"
$env:FLOWKIT_MODES = "MUSE"
.\.venv\Scripts\python.exe -m uvicorn agent.main:app --host 127.0.0.1 --port 18100
```

Ở cửa sổ thứ hai:

```powershell
cd dashboard
$env:FLOW_DASHBOARD_PORT = "15173"
$env:FLOW_BACKEND_URL = "http://127.0.0.1:18100"
npm run dev -- --host 127.0.0.1 --port 15173
```

## 4. Chạy bộ kiểm thử được hỗ trợ

Chạy các nhóm dưới đây từ bản cài riêng. Đặt `TEMP`, `TMP`, `FLOW_AGENT_DIR` và `--basetemp` vào các thư mục riêng của lượt chạy. Các test media cần `ffmpeg` và `ffprobe` trong `PATH`.

```powershell
# Backend unit tests (cô lập thư mục dữ liệu test)
$run = Join-Path $env:TEMP ("fk-test-" + [guid]::NewGuid().ToString("N").Substring(0,8))
New-Item -ItemType Directory -Force "$run\tmp","$run\data","$run\basetemp" | Out-Null
$env:TEMP = "$run\tmp"; $env:TMP = "$run\tmp"
$env:FLOW_AGENT_DIR = "$run\data"
.\.venv\Scripts\python.exe -m pytest tests/unit/test_ui_modes.py tests/unit/test_flow_legacy_key.py tests/unit/test_production_center.py tests/unit/test_production_muse.py tests/unit/test_production_muse_image.py tests/unit/test_production_muse_scheduler.py tests/unit/test_muse_gateway_process.py -q --basetemp="$run\basetemp"
```

```powershell
# Kiểm tra TypeScript và test frontend
Push-Location dashboard
.\node_modules\.bin\tsc.cmd -b
node --test tests/ui-modes.test.cjs tests/batch-center.test.cjs tests/flow-x-muse.test.cjs
npm.cmd run test:production
Pop-Location
```

```powershell
# Test Chrome Extension (chạy từ thư mục gốc flowkit-muse)
node --test tests/extension_mv3_bootstrap.test.cjs tests/extension_batch_context.test.cjs tests/extension_captcha.test.cjs
```

- Các test trình duyệt `*-ui.test.cjs` và `delivery-library-ui.test.cjs` cần gói Node.js `playwright` và Google Chrome. `setup.ps1` không cài Playwright. Một số test cần bản build, số khác cần Vite chạy riêng; xem phần đầu từng file. Chỉ chạy trên môi trường cô lập với API/WebSocket giả lập.
- Không dùng toàn bộ `dashboard/tests/*.test.cjs` làm tiêu chí nghiệm thu. Baseline đã có lỗi ở `download-folder`, `hybrid-batch`, `phased-review` và `phased-video`; các test này nằm ngoài nhóm được hướng dẫn ở trên.
- Không chạy test live, không dùng tài khoản thật và không gửi tác vụ tiêu quota trong các lần kiểm thử phát hành.

## 5. Quy trình branch, Pull Request và an toàn bảo mật

1. Tạo nhánh mới từ nhánh mặc định cho mỗi thay đổi nhỏ, tập trung một mục tiêu:
   ```powershell
   git checkout -b fix/mo-ta-ngan
   ```
2. Không sửa bỏ các safety gate (`agent/services/muse_image.py`, kiểm tra loopback của launcher, cơ chế fail-closed của `UiConfigProvider`) nếu không có thiết kế và test đi kèm.
3. Trước khi mở PR, chạy `git diff --check`, `tsc -b` và các test liên quan.
4. **Tuyệt đối không commit** các tệp và dữ liệu sau:
   - `.env`, `.env.local`, khóa `MUSE2API_KEY`, `GOOGLE_API_KEY`, `ANTHROPIC_API_KEY`, `SUNO_API_KEY`.
   - Cookie trình duyệt, `accounts.json`, hồ sơ Chrome (`chrome-profile/`).
   - Cơ sở dữ liệu (`flow_agent.db`, `-wal`, `-shm`), thư mục `output/`, log, backup hoặc đường dẫn máy cá nhân.
5. Trong mô tả PR, ghi rõ phạm vi thay đổi, lệnh test đã chạy, kết quả và các phần chưa kiểm thử (không chạy generation thật trên tài khoản thật khi chưa được phép).
