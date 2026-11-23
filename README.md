# Cache & Latency HUD (`kv_cache_hud`)

Công cụ chạy cục bộ (Windows / WSL2) theo dõi thời gian thực **KV Cache**, chu trình **1 Step** (`Tool Local` → `Gửi & ACK / TTFB` → `TPU Thinking Stream` → `Đầu ra & Chốt sổ`), số liệu token chuẩn `Fresh Input` / `Cache Read` / `Output` từ `transcript.jsonl`, bộ đếm **Token Tiết Kiệm Khi Mở Tool**, kèm cố vấn phân tầng model và bộ lọc tiền gửi chống lộ secret.

- Hướng dẫn chi tiết từng tab & nút bấm: [HUONG_DAN_CHUC_NANG_WEB.md](HUONG_DAN_CHUC_NANG_WEB.md)
- Cơ sở lý thuyết & kiến trúc hệ thống: [LY_THUYET_VA_KIEN_TRUC_KV_CACHE_HUD.md](LY_THUYET_VA_KIEN_TRUC_KV_CACHE_HUD.md)

## Tính Năng Chính (5 Tab)

1. **Tổng quan:** Theo dõi tỉ lệ `Cache Read / Fresh Input`, đồng hồ `TTL 5 phút`, bộ đếm token tiết kiệm lũy kế, Dock các phiên đang chạy song song, biểu đồ 40 bước gần nhất và phân rã độ trễ phản hồi.
2. **Dự án & Tiến độ:** Gom phiên theo Workspace, kiểm tra tiến độ công việc, dọn/ẩn lịch sử cũ an toàn (khóa bảo vệ phiên đang chạy) và tạo **Smart Handoff Summary** cắt lỗ khi hết TTL.
3. **Từng bước:** Nhật ký chi tiết từng bước LLM với bộ lọc nhanh (`Cây vàng`, `Bloat >15k`, `Chậm >90s`).
4. **Mạng & Cảnh báo:** Đọc/tối ưu `TCP Keep-Alive` (15s) trên Windows & WSL2, cảnh báo TTL đa phiên (Web Audio + Windows Toast), đồ thị lưu lượng Socket/RTT, danh sách kết nối `:443` và tiến trình Tool Local.
5. **Điều phối & Bảo vệ:** Cố vấn chọn tầng Model xét theo trạng thái KV Cache (`Tier Advisor`), quét Rules/Skills/Hooks Antigravity + cài 1-click hook, và **Bộ lọc Tiền gửi (`Preflight Filter`)** chặn rò rỉ API key/secret & prompt rủi ro ngay trước khi gửi lên server.

## Yêu Cầu & Cài Đặt

- **Hệ điều hành:** Windows 10/11 (hỗ trợ giám sát thêm WSL2).
- **Python:** `3.10+` (khuyên dùng `3.12+`).
- **Thư viện ngoài duy nhất:** `aiohttp>=3.10.0` (icon khay hệ thống và cảm biến mạng dùng thuần Win32 `ctypes`).

```powershell
git clone https://github.com/Cammn158/Cached_reduce.git
cd Cached_reduce
pip install -r requirements.txt
```

## Cách Khởi Chạy

> [!NOTE]
> Cả hai script khởi chạy đều tự kiểm tra single-instance (nếu cổng `3380` đã chạy sẽ mở lại tab trình duyệt thay vì bật tiến trình trùng), chạy nền ẩn cửa sổ CMD bằng `pythonw.exe` và hiển thị icon tại khay hệ thống (Taskbar).

- **Chế độ Thường (`run_hud.bat`):** Nháy đúp để chạy nền và mở `http://127.0.0.1:3380` không cần quyền Admin.
- **Chế độ Toàn phần Admin (`run_hud_admin.bat`):** Yêu cầu UAC 1 lần để mở khóa `SetPerTcpConnectionEStats` (`FULL KERNEL ESTATS` — đo byte, ACK, RTT, Retransmits tầng nhân) và bật/tắt `TCP Keep-Alive 15s` trực tiếp trên Web.
- **Điều khiển & Tắt HUD:** Nháy chuột trái icon khay Taskbar để mở lại Web; chuột phải để mở menu (`Mở KV Cache HUD` / `Sao chép URL` / `Tắt HUD`), hoặc bấm nút **Tắt HUD** trên góc phải header Web.

Chạy trực tiếp từ dòng lệnh (hỗ trợ `--host`, `--port`, `--no-browser`, `--no-tray`, `--force-new`):

```powershell
python -m kv_cache_hud --no-browser --no-tray
```

Tạo Shortcut ngoài màn hình Desktop (mặc định trỏ vào `run_hud_admin.bat`):

```powershell
.\create_shortcut.bat
```

## Kiểm Thử Tự Động

```powershell
python -m unittest discover -s tests -v
```
