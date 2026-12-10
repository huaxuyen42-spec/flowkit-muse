# FlowKit Muse (Flow x Muse)

FlowKit Muse là bản phát hành Windows tập trung vào quy trình **Flow x Muse**: tạo ảnh sản phẩm bằng Google Flow (hoặc tùy chọn ảnh Muse khi người vận hành chủ động bật đúng safety gate), tạo clip song song bằng nhiều tài khoản Muse qua **Muse Gateway** cục bộ, ghép video hoàn chỉnh và quản lý tập trung toàn bộ lô sản xuất.

> **Trạng thái kiểm thử:** Đã thử tải gói và tạo môi trường riêng trên Windows có sẵn Python, Node.js và Chrome. Chưa nghiệm thu đầu-cuối trên máy Windows trắng.

## Yêu cầu hệ thống

- **Hệ điều hành:** Windows 10 hoặc Windows 11 (không yêu cầu quyền Administrator khi đặt trong thư mục người dùng có quyền ghi).
- **Python:** `>= 3.11` (có sẵn module `venv`).
- **Node.js:** `^20.19.0`, `^22.13.0` hoặc `>= 24` kèm `npm` (khớp yêu cầu `vite@8` và `dashboard/package-lock.json`).
- **Trình duyệt:** Google Chrome (cần cho Chrome Extension kết nối Google Flow và phiên trình duyệt của Muse Gateway).
- **Media:** `ffmpeg` và `ffprobe` trong `PATH` để kiểm tra media và ghép MP4. `setup.ps1` không cài hai công cụ này.

## Bắt đầu nhanh

### 1. Clone hai repository và bố trí thư mục

Đặt hai thư mục **ngang cấp nhau** trong cùng một thư mục làm việc (hỗ trợ khoảng trắng và ký tự Unicode tiếng Việt):

```text
<ThuMucLamViec>\
  flowkit-muse\      (repository này)
  muse2api-czg\      (repository Muse Gateway)
```

```powershell
git clone https://github.com/huaxuyen42-spec/flowkit-muse.git flowkit-muse
git clone https://github.com/huaxuyen42-spec/muse2api-gateway.git muse2api-czg
```

Cả hai repository đều công khai (PUBLIC), clone trực tiếp bằng HTTPS và **không cần đăng nhập GitHub**. Giữ tên thư mục clone `muse2api-czg` dù tên repository là `muse2api-gateway` (hoặc thư mục xuất là `muse-gateway`). `setup.ps1` và launcher mặc định tìm `..\muse2api-czg`.

### 2. Cài đặt môi trường (`setup.ps1`)

Mở PowerShell tại thư mục `flowkit-muse`:

```powershell
# Kiểm tra điều kiện môi trường trước (không cài gói)
powershell -ExecutionPolicy Bypass -File ".\setup.ps1" -CheckOnly

# Cài đặt venv Backend, Dashboard, Gateway và tạo .env mặc định
powershell -ExecutionPolicy Bypass -File ".\setup.ps1"
```

Nếu đặt Muse Gateway ở thư mục khác với `..\muse2api-czg`:

```powershell
powershell -ExecutionPolicy Bypass -File ".\setup.ps1" -GatewayDir "<duong-dan-tuyet-doi-den-muse-gateway>"
```

Cài lần đầu có thể mất vài phút khi tải gói. Chạy lại `setup.ps1` **không ghi đè** `.env`, khóa `MUSE2API_KEY`, cơ sở dữ liệu `flow_agent.db`, media đã tạo hay cookie của bạn. Khi chuyển Gateway sang thư mục khác sau setup, cập nhật `MUSE2API_DIR` và khai báo riêng `FLOWKIT_MUSE_EXPECTED_DIR` nếu dùng ảnh Muse. `-GatewayDir` không sửa `.env` đã có.

### 3. Khởi động ứng dụng (`start_flowkit.bat`)

```powershell
# Kiểm tra cấu hình, khóa API và xung đột cổng trước khi chạy
.\start_flowkit.bat --check-only

# Khởi động Backend (127.0.0.1:8100) và Dashboard (127.0.0.1:5173)
.\start_flowkit.bat
```

Mở trình duyệt tới `http://127.0.0.1:5173/production` (truy cập `http://127.0.0.1:5173/` tự động chuyển vào `/production` khi `FLOWKIT_MODES=MUSE`).

Launcher chỉ bind trên địa chỉ loopback (`127.0.0.1`), không tự khởi động Google Vids LAB, không tự khởi động Muse Gateway và không tự gửi tác vụ tạo media.

### 4. Cấu hình kết nối lần đầu

1. **Extension Google Flow:** mở `chrome://extensions`, bật **Developer mode**, bấm **Load unpacked** và chọn thư mục `extension\` trong `flowkit-muse`. Mở và đăng nhập sẵn một tab `https://flow.google.com/`.
2. **Muse Gateway:** vào màn tạo lô Flow x Muse (`/production/bulk/muse`), bấm **Khởi động Muse** ở Tab 1, sau đó mở `http://127.0.0.1:18610/admin` và dùng khóa `MUSE2API_KEY` trong `<MUSE2API_DIR>\.env` để thêm tài khoản Muse của chính bạn.

Xem hướng dẫn chi tiết từng bước, xử lý lỗi và cách bật tạo ảnh Muse trong [docs/USER_GUIDE.md](docs/USER_GUIDE.md).

## Cấu hình mặc định của bản phát hành

File `.env` cục bộ do `setup.ps1` tạo (được `start_flowkit.bat` nạp thuần dữ liệu qua `scripts/launch_flowkit.py`, không thực thi mã lệnh):

| Biến | Mặc định | Ý nghĩa |
|---|---|---|
| `API_HOST` / `API_PORT` | `127.0.0.1` / `8100` | Địa chỉ Backend API (chỉ cho phép loopback) |
| `WS_HOST` / `WS_PORT` | `127.0.0.1` / `9222` | Cổng WebSocket cho Chrome Extension Flow |
| `FLOW_DASHBOARD_PORT` | `5173` | Cổng giao diện Dashboard |
| `FLOWKIT_MODES` | `MUSE` | Giới hạn giao diện chỉ hiển thị Flow x Muse |
| `MUSE_ALLOW_EXTRA_TOKENS` | `1` | Cho phép dùng token bổ sung; ưu tiên tài khoản còn quota tuần |
| `FLOWKIT_MUSE_IMAGES` | `0` | Tắt tạo ảnh Muse mặc định (chỉ bật khi opt-in đúng gate) |
| `MUSE2API_URL` | `http://127.0.0.1:18610` | Địa chỉ Muse Gateway cục bộ |
| `MUSE2API_DIR` | Đường dẫn tuyệt đối Gateway | Thư mục cài đặt Muse Gateway |
| `FLOWKIT_MUSE_EXPECTED_DIR` | Đường dẫn tuyệt đối Gateway | Ghim độc lập cho safety gate ảnh Muse |
| `MUSE2API_KEY` | *(để trống trong FlowKit `.env`)* | Launcher tự đọc từ `<MUSE2API_DIR>\.env` vào bộ nhớ tiến trình Backend |

## Giới hạn và lưu ý quan trọng

- **`FLOWKIT_MODES=MUSE` chỉ là cấu hình giới hạn giao diện (UI filter)**, không phải cơ chế phân quyền, kiểm soát truy cập hay License Key. Các API và mã nguồn chế độ khác vẫn tồn tại trong codebase.
- **`MUSE_ALLOW_EXTRA_TOKENS=1` có thể phát sinh phí.** Scheduler ưu tiên tài khoản khả dụng còn quota tuần. Tài khoản chưa rõ quota xếp tiếp theo; tài khoản chỉ còn token bổ sung xếp cuối. Đặt `MUSE_ALLOW_EXTRA_TOKENS=0` để bỏ qua nhóm cuối; lựa chọn này **không đảm bảo tuyệt đối không phát sinh phí** nếu Muse tự dùng token bổ sung khi quota tuần còn quá ít. Setup giữ nguyên giá trị đã lưu trong `.env`.
- **Điều khoản dịch vụ bên thứ ba:** người dùng tự chịu trách nhiệm quản lý tài khoản, cookie và tuân thủ điều khoản sử dụng của Google Flow, Muse và các dịch vụ bên thứ ba khi vận hành công cụ.
- **Bảo mật dữ liệu cục bộ:** không chia sẻ hoặc commit `.env`, `MUSE2API_KEY`, cookie trình duyệt, `flow_agent.db` hay thư mục `output\`.

## Tài liệu và bản quyền

- Hướng dẫn sử dụng đầy đủ: [docs/USER_GUIDE.md](docs/USER_GUIDE.md)
- Hướng dẫn lập trình viên, test được hỗ trợ và Playwright tùy chọn: [CONTRIBUTING.md](CONTRIBUTING.md)
- Ghi nhận nguồn gốc & sửa đổi: [NOTICE](NOTICE)
- Giấy phép gốc: [LICENSE](LICENSE) (MIT License)
- Commit nguồn xuất bản: [RELEASE_SOURCE](RELEASE_SOURCE)
