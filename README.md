# KenShield Defender v3.1.0 (`kv-cache-hud`)

Hệ sinh thái **Antigravity Plugin-Only** (Zero external Python deps · 0-LLM local parsing) giúp giám sát KV Cache, nén output dòng lệnh, cảnh báo TTL có cấu hình, kiểm toán Shadow Tax và dựng đồ thị mã nguồn cục bộ cho **Google Antigravity trên Windows 10/11 & WSL2**.

- Kiến trúc & lý thuyết chi tiết: [LY_THUYET_VA_KIEN_TRUC_KV_CACHE_HUD.md](LY_THUYET_VA_KIEN_TRUC_KV_CACHE_HUD.md)
- Bảng đối chiếu tuyên bố ↔ bằng chứng mã nguồn & kiểm thử: [docs/claims_and_evidence.md](docs/claims_and_evidence.md)
- Bộ đo ngoại tuyến tất định: [benchmarks/README.md](benchmarks/README.md)

---

## 1. Kiến Trúc Plugin Antigravity (`kv-cache-hud` v3.1.0)

`install_plugin.py` đóng gói hoàn toàn sang plugin tại `%USERPROFILE%\.gemini\config\plugins\kv-cache-hud` (không chạy Web server cổng HTTP, không tray app, không `.bat` rời):

- **MCP Server qua `stdio` JSON-RPC 2.0 ([mcp_server.py](kv_cache_hud/mcp_server.py)):**
  - **6 Tool cho Agent:**
    - `open_hud`: Mở giao diện Preact Single-File (`ui/app.html`) ngay trong Antigravity Side Pane (`aux_pane`) hoặc Sidebar (`global`).
    - `get_cache_health`: Trả về tóm tắt ngữ cảnh, `cache_pct`, TTL đếm ngược heuristic, số lần rớt cache, `hygiene_score`, `shadow_tax_tokens` và khuyến nghị hành động.
    - `code_outline` & `read_symbol` ([ast_reader.py](kv_cache_hud/ast_reader.py)): Trích xuất dàn ý và thân từng hàm/class (kèm decorator Python, comment/string đa dòng JS/TS, giới hạn an toàn `2 MiB`) trong phạm vi workspace.
    - `graph_map` & `graph_impact` ([code_graph.py](kv_cache_hud/code_graph.py)): Dựng đồ thị import/caller cục bộ **0-LLM** (không gọi API LLM ngoài; có báo `coverage` gồm `discovered_files`, `indexed_files`, `parse_failed`, `limit_truncated`, và nhãn độ tin cậy `ast_exact` / `regex_heuristic` / `name_match_heuristic`).
  - **4 App-only UI Tools:** `hud_poll_state`, `hud_control`, `hud_handoff`, `hud_preflight` phục vụ 4 tab trong UI (`Live`, `Sessions`, `Defense`, `Lab`).
- **6 Lifecycle Hooks (`hooks.json` + [hook_gate.py](kv_cache_hud/hook_gate.py) + [cmd_filter.py](kv_cache_hud/cmd_filter.py)):**
  - `SessionStart`: Chèn khung thư mục BFS cân bằng (chỉ khi ở phiên chính, bỏ qua thư mục plugin/subagent).
  - `PreInvocation`: Preflight DLP (quét bí mật, PEM block, prompt injection), `Cold-Cache Guard` (circuit breaker nguyên tử qua khóa `msvcrt`/`fcntl`, hỗ trợ vượt bằng `!go`), `Pre-Swarm Hygiene Gate`.
  - `PreToolUse`: `Bloat Shield` (giữ nguyên casing `StartLine`/`EndLine` vs `start_line`/`end_line`), `Output Diet` (PowerShell 5.1 trên Windows 10 giữ `$LASTEXITCODE` và lưu log đã che bí mật tại `cmd_logs/`), `Duplicate-Read Guard` (trừ binary, tính overhead số dòng `"123: "`, tự xóa cache khi compaction hoặc `!reread`), `Task Spend Cap` (miễn `/goal`), `Doom-Loop Breaker`.
  - `PostToolUse`, `PostInvocation`, `Stop`: Cập nhật read-cache theo khóa tệp an toàn, tóm tắt 0-token và `Stop Verification Gate`.
- **Giao Diện Side Pane (`ui_mcp/`):** Preact + Lucide + Radix Colors + `uPlot`, đóng gói thành 1 tệp `ui/app.html` (`esbuild`), hỗ trợ Dark/Light Theme theo Antigravity Host.

---

## 2. Yêu Cầu Hệ Thống & Cài Đặt (Windows 10/11)

- **Python:** `3.10+` (khuyên dùng `3.12+`) — **0 thư viện Python bên ngoài** (`stdlib-only`, [requirements.txt](requirements.txt)).
- **Node.js (tùy chọn):** `18+` chỉ cần khi sửa và build lại UI trong `ui_mcp/`.
- **Windows 10 Notes:**
  - Các wrapper lệnh dùng **Windows PowerShell 5.1** chuẩn (`-EncodedCommand`, nháy đơn thoát dấu).
  - Thông báo Toast Action Center dùng AUMID PowerShell đã đăng ký sẵn trên Windows 10 (`{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe`).
  - Tối ưu **TCP Keep-Alive (`15000 ms` / `5000 ms`)** ghi vào `HKLM\SYSTEM\CurrentControlSet\Services\Tcpip\Parameters`: tác động toàn máy chỉ lên socket có bật `SO_KEEPALIVE`, yêu cầu xác nhận 2 bước + UAC và **khởi động lại Windows 10/11**; giá trị cũ được sao lưu vào `keepalive_backup.json` để khôi phục chính xác.

```powershell
# 1. (Tùy chọn) Kiểm tra toàn bộ unit test trước khi cài
python -m unittest discover -s tests -p "test_*.py" -v

# 2. Cài đặt (hoặc nâng cấp) plugin vào Antigravity
python install_plugin.py
```

---

## 3. Thước Đo Trung Thực & Kiểm Chuẩn Ngoại Tuyến

- **Tách nguồn tiết kiệm (`SavingsTracker`):** Không cộng `cache_read_tokens` tự nhiên của model/provider vào "token tiết kiệm bởi KenShield". Chỉ báo cáo tách biệt:
  - `observed_cache_read_tokens` (`claimed_as_kenshield_savings: false`),
  - `guard_event_metrics` (`ttl_warning_followup_tokens`, `dup_read_blocked_est_tokens`, `cmd_diet_compressed_est_tokens` kèm công thức & caveat),
  - `modeled_handoff_opportunity_tokens` (trừ nền `shadow_tax_tokens` và chống claim lặp qua các lần khởi động lại).
- **Chạy kiểm chuẩn ngoại tuyến (0-LLM):**

```powershell
python benchmarks/run_benchmarks.py
```
