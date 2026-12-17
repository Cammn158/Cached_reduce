# Lý Thuyết Hệ Thống & Kiến Trúc Kỹ Thuật — KenShield Defender (`kv-cache-hud`)

> [!info]+ Phạm vi tài liệu
> Tài liệu này mô tả chính xác kiến trúc **Antigravity Plugin-Only (`v3.1.0`)**, cơ sở vật lý KV Cache / Prefix Caching, cơ chế mạng TCP/IP trên Windows 10/11 & WSL2, chuỗi hook phòng vệ đồng thời không cổng (`Zero-Port File IPC`), bộ máy phân tích mã nguồn **0-LLM**, và quy chuẩn đo lường tách nguồn được cài đặt trong [README.md](README.md).

---

## 1. Tổng Quan Bài Toán: Quan Sát Ngoài Băng & Phòng Vệ Vòng Kín

Khi làm việc với Antigravity trên các phiên lập trình dài qua nhiều bước tool:
1. **Đốt `Fresh Input` khi rớt KV Cache:** Đợi quá ngưỡng TTL máy chủ, đổi model, nén ngữ cảnh hoặc đổi cụm server sau đứt socket làm mất khả năng khớp tiền tố.
2. **Mù trạng thái khi chờ suy luận lâu (`> 45s–90s`):** Ở quyền User thường trên Windows, kernel Extended TCP Statistics bị chặn ở mức quy trình nên dễ nhầm giữa phiên đang đợi phản hồi và phiên đứt kết nối ngầm.
3. **Phình ngữ cảnh đơn bước (`Bloat`) & lặp thao tác (`Doom-Loop` / `Dup-Read`):** Đọc lại cùng một tệp lớn, chạy lệnh in hàng nghìn dòng log thử nghiệm hoặc đọc toàn bộ tệp thay vì chỉ đọc 1 symbol.

`kv_cache_hud` giải quyết bài toán này bằng kiến trúc **Antigravity Plugin-Only** (không MITM proxy, không sửa SQLite DB của IDE, không chạy HTTP server nền):
- **MCP App Stdio Server ([mcp_server.py](kv_cache_hud/mcp_server.py)):** Giao tiếp JSON-RPC 2.0 qua `stdin`/`stdout`, phục vụ cả **6 Tool cho Agent** và **4 App-only Tools** cho giao diện Preact Single-File nhúng sẵn trong Side Pane.
- **Lifecycle Hooks ([hook_gate.py](kv_cache_hud/hook_gate.py)):** Can thiệp tại các điểm chạm `SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse`, `PostInvocation`, `Stop`.

```mermaid
flowchart TD
    IDE["Antigravity Host (Chat & Tool Lifecycle)"] --> HOOK["hook_gate.py (6 Lifecycle Hooks)"]
    HOOK -->|"msvcrt / fcntl lock"| IPC["hook_ipc.py (Sharded conv_state + hud_snapshot.json)"]
    IDE <-->|"JSON-RPC 2.0 stdio"| MCP["mcp_server.py (6 Agent Tools + 4 UI Tools)"]
    IPC --> ENGINE["server.py HudEngine (Adaptive 0.25s-3.0s Poll)"]
    ENGINE --> MCP
    MCP --> UI["ui/app.html (Preact Side Pane 4 Tabs)"]
```

---

## 2. Cơ Sở KV Cache & Phân Loại Rớt Cache

### 2.1. Pha `Prefill` (`Fresh Input`) vs `Decode` (`Cache Read` + `Output`)

Với chuỗi đầu vào dài $N$ token, các token khớp tiền tố tuyệt đối (Exact Prefix Match) từ bước trước được phục vụ từ bộ nhớ đệm (`cache_read_tokens`), còn phần ngữ cảnh mới phát sinh $\Delta$ (`input_tokens`) phải chạy lại pha tính toán Prefill.

### 2.2. 4 Nguyên Nhân Rớt Cache Trong `TranscriptWatcher` & `QuotaGuardian`

Hàm `classify_cache_miss()` trong [quota_guardian.py](kv_cache_hud/quota_guardian.py) và parser trong [transcript_watcher.py](kv_cache_hud/transcript_watcher.py) gắn cờ Cache Miss khi ngữ cảnh trước đủ lớn ($C_{t-1} \ge 10\,000$) và tỷ lệ đọc lại sụt dưới ngưỡng cấu hình (`0.50` mặc định; đồng thời bắt rớt tiền tố một phần `PARTIAL_PREFIX_DROP` khi sụt $\ge 15\%$ và $\ge 5\,000$ token):

> [!abstract]+ Nhãn nguyên nhân rớt Cache (ưu tiên nhân–quả)
> - **`MODEL_CHANGE`**: Đổi mô hình suy luận giữa phiên (`model` hoặc `Model Selection` đổi).
> - **`TTL_TIMEOUT`**: Khoảng cách giữa hai bước $\Delta t \ge \text{ttl\_seconds}$ (mặc định cấu hình `300s`). Lưu ý: đây là đồng hồ heuristic cấu hình cục bộ (`ttl_basis: configurable_heuristic_not_tpu_hbm_telemetry`), không đọc trực tiếp thanh ghi HBM trên cụm TPU từ xa.
> - **`SOCKET_ENDPOINT_SWITCH`**: $\Delta t < \text{ttl\_seconds}$, không đổi model, nhưng IP máy chủ `:443` đổi trong chu kỳ bước đó.
> - **`PARTIAL_PREFIX_DROP` / `CONTEXT_TRUNCATION_OR_RESET`**: Tiền tố bị nén, cắt hoặc sửa đổi một phần/toàn bộ làm lệch Exact Prefix Match.

---

## 3. Tầng Mạng Windows 10/11 & WSL2 (`net_probe_win.py`, `net_probe_wsl.py`, `network_tuner.py`)

### 3.1. Giám sát Socket & Giới hạn Quyền (`User` vs `Administrator`)

- **Windows ([net_probe_win.py](kv_cache_hud/net_probe_win.py)):** Lọc socket TCP IPv4/IPv6 tới dải Google CIDR trên cổng `:443` thuộc tiến trình đích Antigravity (`language_server*.exe`), loại trừ sidecar/MCP và kiểm tra `creation_time` chống tái sử dụng PID.
  - Ở chế độ `Administrator`: bật Windows EStats (`GetPerTcpConnectionEStats` / `GetPerTcp6ConnectionEStats`) để đọc RTT làm mượt, byte gửi/nhận/ACK và gói truyền lại.
  - Ở chế độ `STANDARD_USER`: tự đặt `byte_telemetry_available = False` và `diagnose_network_health()` trả về **`UNAVAILABLE_USER_MODE`** thay vì suy đoán sai trạng thái TPU.
- **Chẩn đoán nghẽn cục bộ (`retrans_window_10s`):** Khi có EStats và chờ `>= 45s`, `HudEngine` cộng dồn retransmit trên cửa sổ trượt 10 giây; chỉ báo `NETWORK_STALL_SUSPECTED` khi `Estab == 0`, có socket treo, `retrans_window_10s >= 5`, hoặc `RTT >= 1500 ms`. Nếu không có bất thường TCP cục bộ, hệ thống ghi rõ *"Không phát hiện bất thường TCP cục bộ (trạng thái TPU từ xa không quan sát trực tiếp được)"*.

### 3.2. Tối ưu TCP Keep-Alive Trên Windows 10/11 Có Sao Lưu Khôi Phục

Module [network_tuner.py](kv_cache_hud/network_tuner.py) điều chỉnh Registry tại `HKLM\SYSTEM\CurrentControlSet\Services\Tcpip\Parameters`:
- Đặt `KeepAliveTime = 15000 ms` và **`KeepAliveInterval = 5000 ms`**.
- **Ràng buộc kỹ thuật bắt buộc (Windows 10/11):**
  - Phạm vi toàn máy (`HKLM`), chỉ tác dụng lên các socket ứng dụng có bật cờ `SO_KEEPALIVE`.
  - **Cần khởi động lại Windows 10/11** sau khi ghi Registry để stack TCP/IP nạp đầy đủ.
  - Trước khi ghi, giá trị gốc (kể cả `None` hay DWORD tùy chỉnh) được sao lưu vào `keepalive_backup.json` trong `PLUGIN_DATA` để khôi phục đúng nguyên trạng. Wrapper nâng quyền UAC dùng PowerShell 5.1 `-EncodedCommand` + khối `try/catch` trả mã `1223` khi người dùng bấm Hủy (tránh lỗi exit `0` giả của `Start-Process`).

---

## 4. Hạch Toán Tiết Kiệm Tách Nguồn & Phân Tích Nhân Quả

> [!important]+ Chống lạm phát số liệu (`SavingsTracker`, `analytics.py`)
> - **`observed_cache_read_tokens` (`claimed_as_kenshield_savings = False`)**: Token cache read do Antigravity/TPU tự tái sử dụng. Không bao giờ cộng vào tổng "token tiết kiệm bởi KenShield".
> - **`guard_event_metrics`**: Gồm `ttl_warning_followup_tokens` (chỉ tính bước ấm ngay sau cảnh báo 30s/90s), `dup_read_blocked_est_tokens` và `cmd_diet_compressed_est_tokens` (đều gắn kèm công thức ước tính `~4 bytes/token` và `caveat`).
> - **`modeled_handoff_opportunity_tokens`**: Tính bằng $\max\big(0,\; C - H - S_{\text{shadow\_tax}}\big)$, trừ đi chi phí nền `shadow_tax_tokens` thực tế và lưu khóa chu kỳ đã claim (`claimed_handoff_cycles`) vào `hud_settings.json` để tránh cộng lại sau restart.
> - **Phân tích nhân quả (`build_cost_analytics`):** Quy kết `input_tokens` và `delta_context` của bước `N` cho các công cụ và `touched_files` được gọi ở bước **`N - 1`** trong cùng cửa sổ `days`; loại bước cold đầu phiên khỏi `median_warm_fresh_per_step`.
> - **Áp lực ngữ cảnh sau nén (`compute_context_hygiene`):** Phát hiện ranh giới nén (`delta_context < -25,000` hoặc sụt `< 60%`) để tính `noise_ratio_pct` và xuất từ điển `factors` minh bạch.

---

## 5. Phòng Vệ Đồng Thời Không Cổng & Công Cụ 0-LLM

- **Khóa NTFS & POSIX (`hook_ipc.py`):** Mọi thao tác đọc-sửa-ghi trên shard `conv_state/` (circuit breaker Cold-Cache, read-cache, task budget, post-invocation dedup) và nhật ký `hook_events.jsonl` / `filter_events.jsonl` đều đi qua `_file_lock()` (`msvcrt.locking` trên Windows / `fcntl.flock` trên POSIX), kèm dọn `.tmp`/`.lock` mồ côi quá hạn.
- **Duplicate-Read & Output Diet:** `hook_ipc.py` cộng thêm chi phí tiêu đề dòng (`"123: "`) khi mô phỏng giới hạn `46,080` bytes của `read_file`, bỏ qua tệp nhị phân, tự vô hiệu hóa khi compaction hoặc có từ khóa `!reread`. `cmd_filter.py` thoát chuỗi an toàn cho PowerShell 5.1/POSIX, bảo toàn khối traceback nhiều dòng, giữ log đầy đủ đã che secret ở `cmd_logs/` và trả đúng mã thoát (hoặc `124` khi timeout).
- **AST & Code Graph 0-LLM (`ast_reader.py`, `code_graph.py`, `handoff_builder.py`):** Quét có giới hạn `2 MiB` (AST) / `512 KiB` (Graph), chống vòng lặp symlink bằng tập `(st_dev, st_ino)`, phân tách cạnh import tĩnh khỏi heuristic trùng tên gọi hàm, truyền chỉ số phủ quét (`coverage`) để không kết luận oan `"Isolated leaf node"` khi quét bị cắt trần hay lỗi cú pháp, và trích xuất yêu cầu/ràng buộc/quyết định/staged diff/lỗi chưa khắc phục cho Smart Handoff.
