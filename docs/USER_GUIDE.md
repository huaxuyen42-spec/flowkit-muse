# Hướng dẫn sử dụng FlowKit Muse

Tài liệu này hướng dẫn cài đặt, cấu hình và vận hành **FlowKit Muse** cùng **Muse Gateway** trên Windows 10/11.

> **Lưu ý kiểm thử:** Hướng dẫn khớp trực tiếp với mã nguồn hiện hành (`setup.ps1`, `start_flowkit.bat`, `scripts/launch_flowkit.py`, Backend FastAPI và Dashboard React). Việc cài đặt đầu-cuối tải gói từ Internet trên máy Windows sạch hoàn toàn vẫn cần được người vận hành xác nhận thực tế ở lần cài đầu tiên.

---

## 1. Yêu cầu hệ thống

- **Hệ điều hành:** Windows 10 hoặc Windows 11 (64-bit). Không cần chạy bằng quyền Administrator nếu đặt thư mục dự án trong vùng người dùng có quyền ghi (ví dụ `D:\Apps\FlowKit`).
- **Python:** `>= 3.11` (có `venv` và `pip`, đã thêm vào `PATH`).
- **Node.js & npm:** `^20.19.0`, `^22.13.0` hoặc `>= 24` (bắt buộc để chạy Vite 8 và bộ kiểm tra của Dashboard).
- **Google Chrome:** phiên bản mới nhất, dùng để cài Chrome Extension kết nối Google Flow và phiên trình duyệt của Muse Gateway.

Kiểm tra nhanh trong PowerShell:

```powershell
python --version
node --version
npm --version
```

---

## 2. Clone hai repository và chạy `setup.ps1`

### 2.1. Bố trí thư mục khuyến nghị

Đặt hai thư mục ngang cấp nhau (đường dẫn có khoảng trắng và dấu tiếng Việt đều được hỗ trợ):

```text
D:\Work\
  flowkit-muse\
  muse2api-czg\
```

```powershell
mkdir D:\Work
cd D:\Work
git clone "<URL-repo-flowkit-muse>" flowkit-muse
git clone "<URL-repo-muse-gateway>" muse2api-czg
```

Nếu dùng thư mục mã nguồn xuất sẵn tên `muse-gateway`, đổi tên bản cài thành `muse2api-czg` cạnh `flowkit-muse`, hoặc chỉ định `-GatewayDir` khi setup lần đầu.

### 2.2. Chạy `setup.ps1`

```powershell
cd D:\Work\flowkit-muse

# Kiểm tra trước Python, Node.js, Chrome và quyền ghi
powershell -ExecutionPolicy Bypass -File ".\setup.ps1" -CheckOnly

# Chạy cài đặt đầy đủ
powershell -ExecutionPolicy Bypass -File ".\setup.ps1"
```

Nếu đặt Muse Gateway ở vị trí khác `..\muse2api-czg`, truyền rõ `-GatewayDir`:

```powershell
powershell -ExecutionPolicy Bypass -File ".\setup.ps1" -GatewayDir "D:\Services\muse-gateway"
```

`setup.ps1` thực hiện các việc sau:
1. Kiểm tra `Python >= 3.11`, `Node.js (^20.19.0 / ^22.13.0 / >=24)` + `npm`, `Google Chrome`.
2. Tạo `.venv` và cài gói cho Backend (`requirements.txt`), cài gói Dashboard (`npm ci` / `npm install`), tạo `.venv` và cài gói cho Muse Gateway (`<GatewayDir>\requirements.txt`).
3. Tạo `<FlowKit>\.env` với cấu hình bản phát hành (`FLOWKIT_MODES=MUSE`, `MUSE_ALLOW_EXTRA_TOKENS=1`, `FLOWKIT_MUSE_IMAGES=0`, `MUSE2API_DIR`, `FLOWKIT_MUSE_EXPECTED_DIR`, để trống `MUSE2API_KEY`).
4. Tạo `<GatewayDir>\.env` với khóa `MUSE2API_KEY` ngẫu nhiên an toàn (`m2a_...`, **không in khóa ra màn hình**).

**An toàn khi chạy lại:** nếu `.env` của FlowKit hoặc Gateway đã tồn tại, `setup.ps1` giữ nguyên hoàn toàn, không ghi đè khóa, cơ sở dữ liệu `flow_agent.db`, media hay cookie của bạn.

---

## 3. Cấu hình `.env` và khởi động bằng `start_flowkit.bat`

### 3.1. File `.env` cục bộ

`start_flowkit.bat` gọi `scripts/launch_flowkit.py` để đọc `<FlowKit>\.env` **thuần dữ liệu** (`KEY=VALUE`, không thực thi lệnh shell, không mở rộng `%VAR%` hay `$(...)`).

Các thiết lập quan trọng trong `<FlowKit>\.env`:
- `API_HOST=127.0.0.1`, `API_PORT=8100`, `WS_HOST=127.0.0.1`, `WS_PORT=9222`, `FLOW_DASHBOARD_PORT=5173`.
  - Launcher chỉ chấp nhận địa chỉ loopback (`127.0.0.1` / `localhost`) cho cả Backend API, WebSocket và Dashboard; `0.0.0.0` và IP LAN bị từ chối.
  - Có thể đổi 3 cổng nếu xung đột cổng cục bộ (lưu ý: tạo ảnh Muse chỉ hoạt động trên cặp cổng chuẩn `8100` <-> `18610`).
- `FLOWKIT_MODES=MUSE`: chỉ hiển thị giao diện Flow x Muse.
- `MUSE_ALLOW_EXTRA_TOKENS=1` mặc định khi cài mới: ưu tiên tài khoản còn quota tuần, xếp tài khoản chỉ còn token bổ sung cuối cùng. Tùy chọn này có thể phát sinh phí. Đặt `0` để bỏ qua tài khoản đã dùng hết 100% quota tuần. Setup không đổi giá trị trong `.env` đã có.
- `MUSE2API_KEY=`: **để trống** trong `.env` của FlowKit; launcher sẽ tự đọc `MUSE2API_KEY` từ `<MUSE2API_DIR>\.env` và cấp trong bộ nhớ cho tiến trình Backend (không truyền sang Dashboard, không in ra log).

### 3.2. Kiểm tra trước và khởi động

```powershell
.\start_flowkit.bat --check-only
.\start_flowkit.bat
```

Khi chạy thành công:
- Hai cửa sổ nền mở ra cho Backend (`http://127.0.0.1:8100`) và Dashboard (`http://127.0.0.1:5173`).
- Mở trình duyệt tới `http://127.0.0.1:5173/production`.
- Kiểm tra sức khỏe Backend nếu cần: `http://127.0.0.1:8100/health` và `http://127.0.0.1:8100/api/production/ui-config`.

---

## 4. Cài Chrome Extension Flow và chọn Project Flow

1. Mở Chrome -> nhập `chrome://extensions` -> bật **Developer mode** (góc trên bên phải).
2. Bấm **Load unpacked** -> chọn thư mục `extension\` bên trong `flowkit-muse`.
3. Mở một tab mới tới `https://flow.google.com/` và đăng nhập tài khoản Google của bạn.
4. Tạo hoặc mở sẵn một Project trong giao diện Google Flow (giữ tab này mở trong quá trình tạo ảnh bằng Flow).
5. Kiểm tra góc dưới bên trái giao diện FlowKit Dashboard: trạng thái chuyển sang **Extension connected** (hoặc `http://127.0.0.1:8100/health` trả `"extension_connected": true`).
6. Trong màn **Tạo nhiều video — Flow x Muse** (`/production/bulk/muse`), ở mục **Flow project**, bấm **Làm mới** và chọn đúng tab Google Flow đang mở.

> **Lưu ý URL tab Google Flow:** Trên cặp cổng mặc định `8100 / 9222`, FlowKit hỗ trợ sẵn cả URL có chỉ số tài khoản (`https://flow.google.com/u/N/project/<uuid>`) lẫn URL trực tiếp (`https://flow.google.com/project/<uuid>`) mà không cần chỉnh `.env` thủ công (áp dụng cho cả cài mới và cập nhật từ bản cũ). Nếu Chrome đăng nhập nhiều tài khoản Google, ưu tiên mở tab dạng `/u/N/project/<uuid>` để khóa đúng tài khoản; có thể đặt `FLOW_PROD_EXPLICIT_TAB=OFF` trong `.env` nếu chỉ muốn cho phép tab `/u/N/`. Khi cập nhật từ bản cũ, nhớ bấm **Reload** cho Extension Flow tại `chrome://extensions`.

*(Nếu muốn gắn mặc định một project UUID cũ cho các API CLI, có thể điền `FLOW_PROJECT_ID=<uuid>` trong `.env`, nhưng với giao diện Flow x Muse bạn chọn trực tiếp tab đang mở ở bước trên.)*

---

## 5. Thiết lập Muse Gateway bằng tài khoản của bạn

FlowKit không lưu cookie Muse; toàn bộ tài khoản và cookie do **Muse Gateway** cục bộ quản lý.

1. Mở `/production/bulk/muse` -> mục **Muse Gateway** -> bấm **Khởi động Muse** (launcher không tự bật Gateway lúc khởi động).
2. Khi trạng thái báo Gateway đang chạy tại `http://127.0.0.1:18610`, mở trình duyệt tới `http://127.0.0.1:18610/admin`.
3. Mở file `<MUSE2API_DIR>\.env` trên máy của bạn để lấy giá trị `MUSE2API_KEY` (do `setup.ps1` tự tạo) và đăng nhập trang quản trị Gateway.
4. Thêm tài khoản Muse của chính bạn bằng một trong hai cách:
   - Tải và cài extension nhập cookie tại `http://127.0.0.1:18610/admin/extension`, đăng nhập `muse.ai` trên Chrome rồi bấm nhập cookie.
   - Hoặc chạy script hỗ trợ `tools\get_muse_cookie.py` trong thư mục Muse Gateway.
5. Quay lại Tab 1 của FlowKit (`/production/bulk/muse`) để kiểm tra danh sách **Tài khoản Muse trong gateway** hiển thị trạng thái sẵn sàng và quota tuần.

> **Ngôn ngữ giao diện `muse.ai`:** Không bắt buộc chuyển tài khoản Muse sang tiếng Anh. Muse Gateway hỗ trợ trực tiếp giao diện **tiếng Việt**, **tiếng Anh** và **tiếng Trung**.

---

## 6. Bật tạo ảnh Muse đúng safety gate (tùy chọn)

Mặc định `FLOWKIT_MUSE_IMAGES=0` (ảnh được tạo bằng Google Flow, clip tạo bằng Muse).

Để bật thêm tùy chọn **Model tạo ảnh: Muse** trên giao diện Flow x Muse, file `<FlowKit>\.env` phải thỏa **đồng thời tất cả điều kiện của safety gate cổng 8100**:

1. `FLOWKIT_MUSE_IMAGES=1`
2. `API_PORT=8100`
3. `MUSE2API_URL=http://127.0.0.1:18610`
4. `FLOW_AGENT_DIR` **không đặt** (để trống; dùng đúng thư mục cài đặt hiện tại)
5. `MUSE2API_DIR` và `FLOWKIT_MUSE_EXPECTED_DIR` đều là **đường dẫn tuyệt đối** và **trùng khớp nhau**
6. `MUSE2API_KEY` hợp lệ có sẵn trong `<MUSE2API_DIR>\.env`

Sau khi sửa `.env`, tắt hai cửa sổ Backend/Dashboard cũ và chạy lại `start_flowkit.bat`. Kiểm tra `http://127.0.0.1:8100/api/production/muse/image-capability` trả `{"enabled": true}`.

> **Phân biệt bật tính năng với tự động generation:** bật `FLOWKIT_MUSE_IMAGES=1` chỉ mở lựa chọn model ảnh Muse trên giao diện. Hệ thống **không** tự khởi động Gateway và **không** tự gửi yêu cầu tạo ảnh/video cho đến khi bạn chủ động bấm chạy.

---

## 7. Quy trình làm việc với Flow x Muse

- **Trung tâm quản lý lô (`/production`):**
  - Bấm **Tạo lô mới** để vào thẳng `/production/bulk/muse`.
  - Theo dõi tiến độ `Job`, `Ảnh`, `Clip`, `Final MP4` của từng lô; mở lại cấu hình hoặc tiếp tục xem lô mà không tự kích hoạt chạy lại.
  - Bấm **Tạo lô từ cấu hình này** để nhân bản nhanh sang bản nháp mới tại `/production/bulk/muse?clone=...` (giữ prompt/cấu hình, tự chọn lại ảnh sản phẩm và KOL mới).
  - Chọn nhiều lô để xem **Dry-run Preview** trước khi xóa dữ liệu.
- **Tạo & vận hành lô (`/production/bulk/muse`):**
  1. **Tab 1 — Cấu hình lô:** đặt tên lô, chọn `Flow project` (hoặc chọn model ảnh Muse nếu đã bật), chọn tỉ lệ khung hình (`Dọc 9:16` / `Ngang 16:9`), phong cách, tải ảnh sản phẩm (và ảnh KOL nếu dùng), nhập prompt tạo ảnh và prompt từng clip (hoặc bật chế độ JSON prompt), cấu hình thời lượng clip Muse.
  2. **Tab 2 — Quản lý ảnh:** tạo ảnh cho cả lô, duyệt ảnh hoặc tạo lại từng ảnh chưa đạt trước khi sang bước clip.
  3. **Tab 3 — Quản lý video:** chọn danh sách tài khoản Muse tham gia lô, cấu hình số luồng song song, bấm bắt đầu hoặc tạm dừng; hệ thống điều phối nhiều tài khoản chạy song song.
  4. **Tab 4 — Video đã ghép:** ghép Final MP4 từ các clip đã chốt.
- **Video hoàn thành (`/production/completed`):** xem trước video cuối và tải MP4 về máy (hỗ trợ chọn thư mục tải cố định trên trình duyệt tương thích).
- **Storage & Cleanup (`/production/storage`):** quét kiểm kê dung lượng và tạo dry-run trước khi dọn tệp tạm (video cuối đã hoàn tất được bảo vệ theo chính sách).
- **Thư viện giao hàng (`/production/deliveries`):** quản lý bản ghi giao hàng gắn với các video đã hoàn thành.

---

## 8. Xử lý lỗi thường gặp

| Tình huống | Nguyên nhân & cách xử lý |
|---|---|
| `start_flowkit.bat` báo thiếu `.venv` hoặc `node_modules` | Chưa chạy cài đặt. Chạy `powershell -ExecutionPolicy Bypass -File ".\setup.ps1"`. |
| `start_flowkit.bat` báo `Xung đột cổng` (`8100`, `9222` hoặc `5173`) | Đang có một phiên FlowKit cũ hoặc ứng dụng khác giữ cổng. Đóng cửa sổ cũ hoặc đổi cổng tương ứng trong `.env`. |
| `start_flowkit.bat` báo thiếu `MUSE2API_KEY` | `<MUSE2API_DIR>\.env` chưa có khóa hoặc đang giữ giá trị mẫu. Chạy lại `setup.ps1` (nếu chưa có `.env` Gateway) hoặc điền khóa hợp lệ vào `<MUSE2API_DIR>\.env`. |
| Giao diện báo `Không mở được giao diện do chưa đọc được cấu hình chế độ hiển thị` | Backend chưa chạy hoặc chưa phản hồi `/api/production/ui-config`. Kiểm tra cửa sổ Backend rồi bấm **Thử lại**. |
| `Extension disconnected` | Extension Flow chưa nạp trong Chrome, hoặc chưa có tab `https://flow.google.com/` đăng nhập đang mở. Kiểm tra `chrome://extensions` và tải lại tab Flow. |
| Không thấy tab Project Flow trong danh sách (`Flow project`) | Đảm bảo tab đang mở đúng trang Project (`https://flow.google.com/project/<uuid>` hoặc `/u/N/project/<uuid>`, không có `?authuser=...`), chạy trên cổng mặc định `8100 / 9222` (nếu đổi cổng thì cần dùng URL `/u/N/project/<uuid>`), và bấm **Reload** cho Extension Flow tại `chrome://extensions` sau khi cập nhật. |
| Không thấy tùy chọn ảnh Muse (`Muse (chưa bật)`) | Kiểm tra đủ 6 điều kiện của safety gate mục 6 và khởi động lại qua `start_flowkit.bat`. |
| Không bật được Muse Gateway từ UI | Kiểm tra `<MUSE2API_DIR>` tồn tại `app.py`, `.venv\Scripts\python.exe`, `.env` có `MUSE2API_KEY`, và không có chương trình khác chiếm cổng `18610`. |

---

## 9. Cập nhật mã nguồn và bảo toàn dữ liệu

Trước khi cập nhật, đóng hai cửa sổ Backend/Dashboard (và dừng Muse Gateway nếu không còn tác vụ đang chạy):

1. **Sao lưu dữ liệu người dùng (khuyến nghị):**
   - Trong `flowkit-muse`: sao lưu `flow_agent.db` (cùng `-wal`/`-shm` nếu có), `.env`, và thư mục `output\`.
   - Trong `muse2api-czg`: sao lưu `.env` và thư mục `data\` (chứa tài khoản/cookie của bạn).
2. **Kéo mã nguồn mới:**
   ```powershell
   git pull --ff-only
   ```
3. **Cập nhật dependency an toàn:**
   ```powershell
   powershell -ExecutionPolicy Bypass -File ".\setup.ps1"
   ```
   `setup.ps1` cập nhật gói cài đặt mới mà **không ghi đè** `.env`, `flow_agent.db`, media hay cookie.

---

## 10. Giới hạn quan trọng cần nhớ

- **`FLOWKIT_MODES=MUSE`** chỉ ẩn các chế độ khác trên giao diện người dùng; đây **không** phải cơ chế phân quyền hay License Key.
- **`MUSE_ALLOW_EXTRA_TOKENS=0`** chỉ ngăn chọn tài khoản đã hết 100% quota tuần, **chưa đảm bảo tuyệt đối không phát sinh phí** nếu tài khoản còn ít quota và phía Muse tự bù bằng token trả phí.
- **Dịch vụ bên thứ ba:** bạn tự quản lý tài khoản Google Flow và Muse của mình và tự chịu trách nhiệm tuân thủ điều khoản sử dụng của các dịch vụ đó.
