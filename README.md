# KenShield Defender v3.0 (`kv_cache_hud`)

Công cụ chạy cục bộ trên **Windows / WSL2** giúp giám sát thời gian thực **KV Cache**, chu trình **1 Step** (`Tool Local` $\to$ `Gửi & ACK / TTFB` $\to$ `TPU Thinking Stream` $\to$ `Đầu ra & Chốt sổ`), số liệu token chuẩn từ `transcript.jsonl`, đồng thời hoạt động như **Antigravity Plugin** (`KenShield Defender`) với Side Pane MCP, 4 công cụ tiết kiệm token và hệ thống Hook chặn đốt quota chủ động.

- Hướng dẫn chi tiết 6 Tab & chế độ Plugin: [HUONG_DAN_CHUC_NANG_WEB.md](HUONG_DAN_CHUC_NANG_WEB.md)
- Cơ sở lý thuyết & kiến trúc hệ thống: [LY_THUYET_VA_KIEN_TRUC_KV_CACHE_HUD.md](LY_THUYET_VA_KIEN_TRUC_KV_CACHE_HUD.md)

## Tính Năng Chính (6 Tab)

1. **Tổng quan:** Tỉ lệ `Cache Read / Fresh Input`, đồng hồ `TTL 5 phút`, bộ đếm token tiết kiệm lũy kế, Dock các phiên chạy song song, biểu đồ 40 bước gần nhất và phân rã độ trễ phản hồi.
2. **Dự án & Tiến độ:** Gom phiên theo Workspace, kiểm tra Context Hygiene Score, dọn/ẩn lịch sử cũ an toàn (luôn khóa bảo vệ phiên đang chạy) và tạo **Smart Handoff Summary** (kèm `git diff`, checklist, failed attempts, touched symbols).
3. **Từng bước:** Nhật ký chi tiết từng bước LLM với bộ lọc nhanh (`Cây vàng`, `Bloat >15k`, `Chậm >90s`).
4. **Mạng & Cảnh báo:** Đọc/tối ưu `TCP Keep-Alive` (15s) trên Windows & WSL2, cảnh báo TTL đa phiên (Web Audio + Windows Toast), đồ thị lưu lượng Socket/RTT, danh sách kết nối `:443` và tiến trình Tool Local.
5. **Điều phối & Bảo vệ:** Cố vấn chọn tầng Model (`Tier Advisor`), Shadow Tax Auditor (đo token nền từ Rules/Skills/MCP schemas), bật/tắt 1-click bộ khiên `hooks.json` (`Bloat Shield`, `Cold-Cache Guard`, `Output Diet`, `Duplicate-Read Guard`, `Task Spend Cap`, `Doom-Loop Breaker`, `Pre-Swarm Hygiene Gate`, `SessionStart Skeleton`, `Stop Verify Gate`), lọc bí mật DLP (`Preflight Filter`) và Preflight Sandbox.
6. **Prompt Lab:** Bộ biên dịch Prompt 0-LLM (`prompt_compiler.py`) tự động đính kèm Git Branch/Dirty Files, AST Symbols đang chạm, chỉ thị Output Diet (`diff_only`, `concise`, `plan_first`, `verify_strict`), che bí mật DLP và dự báo Fresh Input trước khi gửi.

## Chế độ Plugin Antigravity (`KenShield Defender v3.0`)

Ngoài giao diện Web độc lập (`http://127.0.0.1:3380`), `install_plugin.py` đóng gói và cài đặt plugin `kv-cache-hud` vào `%USERPROFILE%\.gemini\config\plugins\kv-cache-hud`:

- **MCP App Side Pane (`ui_mcp/` + `mcp_server.py`):** Mở giao diện HUD 6 Tab trực tiếp trong Side Pane hoặc Sidebar của Antigravity qua giao thức MCP (`stdio`), dùng chung bridge với phiên bản Web.
- **4 công cụ MCP (`mcp_server.py`):**
  - `open_hud`: Mở HUD tại tab chỉ định (`overview`, `projects`, `steps`, `network`, `agent`, `promptlab`).
  - `get_cache_health`: Kiểm tra nhanh `context_tokens`, `cache_pct`, `ttl_remaining_s`, `shadow_tax_tokens`, `miss_count`, `bloat_steps`, `recommended_action` và gợi ý Handoff.
  - `code_outline`: Đọc cấu trúc/outline AST của file (Python, JS/TS, C/C++, Go, Rust, C#, Markdown) với chi phí token tối thiểu.
  - `read_symbol`: Đọc đúng phần thân của một hàm/class/symbol theo tên thay vì đọc cả file.
- **6 sự kiện Hook (`hook_gate.py` + `hook_ipc.py`):**
  - `SessionStart`: Tiêm khung sườn repo tĩnh (`build_repo_skeleton`) một lần đầu phiên, bỏ qua `node_modules`/`.git`/`__pycache__`.
  - `PreInvocation`: Chạy DLP `PreflightFilter`, `Cold-Cache Guard` (hỗ trợ vượt bằng `!go`), `Pre-Swarm Hygiene Gate` và miễn trừ an toàn cho tiến trình `/swarm` worker.
  - `PreToolUse`: Áp dụng `Bloat Shield`, `Output Diet` (`cmd_filter`), `Duplicate-Read Guard`, `Task Spend Cap` (tự miễn khi chạy `/goal`) và `Doom-Loop Breaker`.
  - `PostToolUse`: Cập nhật cache đọc file và theo dõi FSM/lỗi lệnh.
  - `PostInvocation`: Chốt sổ 0-token trong chat khi có rớt cache/bloat và kiểm tra ngưỡng cảnh báo.
  - `Stop`: `Stop Verify Gate` nhắc kiểm chứng test/build sau khi sửa code và reset turn budget.

## Yêu Cầu & Cài Đặt

- **Hệ điều hành:** Windows 10/11 (hỗ trợ giám sát thêm WSL2).
- **Python:** `3.10+` (khuyên dùng `3.12+`), thư viện ngoài duy nhất: `aiohttp>=3.10.0` (Win32 Tray & Socket Probe dùng thuần `ctypes`).
- **Node.js (tùy chọn khi build lại MCP Side Pane UI):** `18+` (dùng cho `ui_mcp/`). Khi chạy `python install_plugin.py`, script tự cài dependencies bằng `npm ci`/`npm install` nếu thiếu `ui_mcp/node_modules` và bundle `ui_mcp/dist/app.html` qua `esbuild`.

```powershell
git clone https://github.com/Cammn158/Cached_reduce.git
cd Cached_reduce
pip install -r requirements.txt

# Cài đặt Plugin KenShield Defender vào Antigravity (tùy chọn --skip-ui-build nếu đã có ui_mcp/dist/app.html)
python install_plugin.py
```

## Cách Khởi Chạy Standalone Web HUD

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
python -m unittest discover -s tests -p "test_*.py" -v
```
