# KenShield Defender v3.1.0 (`kv_cache_hud`)

Hệ sinh thái **Anti-Burn, Context Diet, 0-LLM Code Graph & Giám sát KV Cache thời gian thực** cho Google Antigravity trên **Windows 10/11 & WSL2** — tối ưu hóa đặc biệt cho phiên Agent dài và hạn mức gói Free.

- Báo cáo kỹ thuật & Hướng dẫn sử dụng chi tiết (PDF 8 trang): [KenShield_Defender_v3.1_Report_va_Huong_Dan.pdf](KenShield_Defender_v3.1_Report_va_Huong_Dan.pdf)
- Cơ sở lý thuyết & kiến trúc hệ thống: [LY_THUYET_VA_KIEN_TRUC_KV_CACHE_HUD.md](LY_THUYET_VA_KIEN_TRUC_KV_CACHE_HUD.md)

## Giao Diện HUD Dual-Viewport (Preact + Lucide + Radix Colors + uPlot)

Dùng chung kiến trúc nhẹ (`app.html` 451 KB / Web JS 126.7 KB) với `@container` queries thích ứng mượt cho cả **Antigravity Side Pane (360–480px)** lẫn **Standalone Web HUD (`127.0.0.1:3380`)**, hỗ trợ đầy đủ Dark/Light Theme theo Host và hộp thoại `<dialog>` chuẩn sandbox:

1. **Live (`overview` / `steps`):** Thanh Sticky Health Header 44px (đồng hồ TTL 5 phút, `Cache %`, nút `Handoff / Sang phiên mới`), 4 thẻ KPI, vòng đời 1 Step (`Tool Local` -> `Gửi & TTFB` -> `TPU Stream` -> `Chốt sổ`), biểu đồ 40 bước (`ResizeObserver`), và nhật ký từng bước lọc nhanh (`Rớt Cache`, `Bloat`, `>90s`).
2. **Sessions (`projects`):** Phân tích **Context Hygiene Score** chi tiết, gom phiên theo Workspace, quản lý phiên an toàn (đổi tên, gắn tag, ẩn/khôi phục, xuất JSON) và tạo **Smart Handoff 1-Click** (tự gom `git diff`, AST symbols, 1-hop Graph Impact, checklist và negative memory).
3. **Defense (`agent` / `network`):** Lưới 8 khiên 1-click, cố vấn tầng model (`Tier Advisor`), **Shadow Tax Auditor** (hiển thị đầy đủ `RULE_BLOAT`, `DYNAMIC_PREFIX_RISK`, `MCP_SCHEMA_TAX`), biểu đồ mạng `uPlot` HiDPI + bật/tắt `TCP Keep-Alive 15s`, cảnh báo TTL đa phiên (Web Audio + Windows Toast), Accordion cấu hình ngưỡng và DLP Sandbox.
4. **Lab (`promptlab`):** Trình biên dịch Prompt **0-LLM** tự đính kèm nhánh Git/dirty files, AST symbols, **Graph Impact callers & related tests**, dự báo Fresh Input, che bí mật DLP và khóa nút gửi khi vi phạm.

## Chế Độ Plugin Antigravity (`KenShield Defender v3.1.0`)

`install_plugin.py` đóng gói và cài đặt plugin `kv-cache-hud` vào `%USERPROFILE%\.gemini\config\plugins\kv-cache-hud`:

- **6 Công cụ MCP cho Agent (`mcp_server.py`) + 4 App-only UI Tools:**
  - `open_hud`: Mở HUD trong Side Pane (`aux_pane`) hoặc Sidebar (`global`).
  - `get_cache_health`: Kiểm tra nhanh ngữ cảnh, `cache_pct`, `ttl_remaining_s`, `miss_count`, `shadow_tax_tokens`, `hygiene_score` và khuyến nghị hành động.
  - `graph_map` *(mới v3.1 — 0-LLM)*: Bản đồ kiến trúc cụm module + top god nodes (~300 tok, cache tăng dần theo `mtime` ~40 ms).
  - `graph_impact` *(mới v3.1 — 0-LLM)*: Truy vết `callers`, `dependents` (1–3 hops) và danh sách `related_tests` cho một file hoặc symbol.
  - `code_outline` & `read_symbol`: Đọc dàn ý AST và thân từng hàm/class cho Python, JS/TS, C/C++, Go, Rust, C#, Markdown.
- **6 Lifecycle Hooks (`hooks.json` + `hook_gate.py` + `cmd_filter.py`):**
  - `SessionStart`: Tiêm khung thư mục BFS cân bằng (tự lọc nhiễu & bỏ qua subagent).
  - `PreInvocation`: Preflight DLP, `Cold-Cache Guard` (hỗ trợ `!go`), `Pre-Swarm Hygiene Gate`.
  - `PreToolUse` *(matcher tinh gọn)*: `Bloat Shield`, `Output Diet` (PowerShell 5.1 giữ `$LASTEXITCODE`), `Duplicate-Read Guard` (hỗ trợ phân trang >800 dòng & `ByteOffset`), `Task Spend Cap` (miễn `/goal`), `Doom-Loop Breaker`.
  - `PostToolUse`: Cập nhật read-cache có khóa `msvcrt`/`fcntl` và đọc mã thoát shell thật.
  - `PostInvocation` & `Stop`: Ghi nhận chốt sổ 0-token, `Stop Verification Gate` và reset ngân sách lượt.
- **2 Skills & Rule tích hợp sẵn:** `kv-cache-ops`, `systematic-debugging-lite` (on-demand khi gặp bug lì hoặc Doom-Loop) và `rules/AGENTS.md` (<220 tokens).

## Yêu Cầu & Cài Đặt

- **Hệ điều hành:** Windows 10/11 (hỗ trợ giám sát thêm WSL2).
- **Python:** `3.10+` (khuyên dùng `3.12+`), thư viện ngoài duy nhất: `aiohttp>=3.10.0`.
- **Node.js (tùy chọn khi build lại UI Preact):** `18+`.

```powershell
git clone https://github.com/Cammn158/Cached_reduce.git
cd Cached_reduce
pip install -r requirements.txt

# Build UI và cài đặt Plugin KenShield Defender vào Antigravity
python install_plugin.py
```

## Khởi Chạy Standalone Web HUD

- **Chế độ Thường (`run_hud.bat`):** Chạy nền ẩn CMD, mở `http://127.0.0.1:3380` kèm icon khay Taskbar và tự dùng chung dữ liệu `PLUGIN_DATA` với plugin.
- **Chế độ Admin (`run_hud_admin.bat`):** Mở khóa `FULL KERNEL ESTATS` (RTT/Retransmits tầng nhân) và bật/tắt `TCP Keep-Alive 15s`.
- **Tạo Shortcut Desktop:** Chạy `.\create_shortcut.bat`.

## Kiểm Thử Tự Động

```powershell
python -m unittest discover -s tests -p "test_*.py" -v
```
