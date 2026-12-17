# KenShield Defender — Bảng Đối Chiếu Tuyên Bố & Bằng Chứng (`Claims & Evidence`)

Tài liệu này ánh xạ từng tuyên bố kỹ thuật của `kv_cache_hud` v3.1.0 tới vị trí cài đặt thực tế, trạng thái kiểm chứng và giới hạn đã biết. Không có tuyên bố nào dựa trên suy đoán LLM trực tiếp hoặc đo chưa chạy.

## 1. Kiến Trúc Plugin & Đóng Gói

- **Plugin-Only (không Web HUD, không phụ thuộc Python ngoài):**
  - *Bằng chứng:* [install_plugin.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/install_plugin.py), [requirements.txt](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/requirements.txt), [mcp_server.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/kv_cache_hud/mcp_server.py).
  - *Kiểm chứng:* [test_wave0_packaging.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/tests/test_wave0_packaging.py), `install_plugin.py --target-dir <temp>` (`exit 0`).
  - *Giới hạn:* Cần Node.js `18+` nếu build lại UI Preact (`ui_mcp/`), còn runtime plugin chạy 100% Python stdlib.

## 2. Bảo Mật, DLP & Lọc Lệnh

- **Chặn rò rỉ secret (kể cả PEM block đa dòng, tham số tool edit/write, tệp `.env` qua MCP lồng nhau) và cô lập đường dẫn AST trong workspace:**
  - *Bằng chứng:* `PreflightFilter.evaluate()`, `evaluate_tool_call()`, `_validate_ast_read_path()` trong [preflight_filter.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/kv_cache_hud/preflight_filter.py) và [mcp_server.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/kv_cache_hud/mcp_server.py).
  - *Kiểm chứng:* [test_preflight_filter.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/tests/test_preflight_filter.py), [test_wave1_security_runtime_ui.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/tests/test_wave1_security_runtime_ui.py), `benchmarks/run_benchmarks.py` (`dlp_preflight`).
- **Output Diet giữ nguyên `$LASTEXITCODE`, bảo toàn traceback đa dòng và che secret trong log lưu ổ đĩa:**
  - *Bằng chứng:* [cmd_filter.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/kv_cache_hud/cmd_filter.py).
  - *Kiểm chứng:* [test_wave1_security_runtime_ui.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/tests/test_wave1_security_runtime_ui.py), `benchmarks/run_benchmarks.py` (`cmd_filter`).

## 3. Hạch Toán Tiết Kiệm, FSM & Mạng Windows 10/11

- **Không cộng gộp `cache_read_tokens` của provider vào tiết kiệm do KenShield tạo ra:**
  - *Bằng chứng:* `SavingsTracker` trong [quota_guardian.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/kv_cache_hud/quota_guardian.py), [LiveTab.jsx](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/ui_mcp/src/tabs/LiveTab.jsx).
  - *Kiểm chứng:* [test_quota_guardian.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/tests/test_quota_guardian.py), [test_wave2_accounting_concurrency_tuning.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/tests/test_wave2_accounting_concurrency_tuning.py).
- **Đồng hồ TTL là heuristic cấu hình (`ttl_seconds`), không quan sát trực tiếp HBM của TPU; User mode báo `UNAVAILABLE_USER_MODE`:**
  - *Bằng chứng:* `diagnose_network_health()`, `TTL_BASIS_NOTE` trong [quota_guardian.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/kv_cache_hud/quota_guardian.py), `telemetry_confidence` trong [step_fsm.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/kv_cache_hud/step_fsm.py).
  - *Kiểm chứng:* [test_wave2_accounting_concurrency_tuning.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/tests/test_wave2_accounting_concurrency_tuning.py).
- **Tối ưu Keep-Alive (`15000ms` / `5000ms`), sao lưu DWORD gốc và xử lý Hủy UAC PowerShell 5.1 (`exit 1223`):**
  - *Bằng chứng:* [network_tuner.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/kv_cache_hud/network_tuner.py), [DefenseTab.jsx](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/ui_mcp/src/tabs/DefenseTab.jsx).
  - *Kiểm chứng:* Mô phỏng `winreg` và `subprocess.run` trong [test_wave2_accounting_concurrency_tuning.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/tests/test_wave2_accounting_concurrency_tuning.py).
  - *Giới hạn:* Cần khởi động lại Windows 10/11 và chỉ có hiệu lực với socket bật `SO_KEEPALIVE`; chưa chạy thử interactive với hộp thoại UAC & Action Center trên máy Windows 10 GUI thật.

## 4. Đồng Thời IPC, AST/Code Graph & Smart Handoff

- **Khóa shard/JSONL chống ghi đè khi 8 worker chạy song song:**
  - *Bằng chứng:* `_file_lock()`, `try_trip_cold_cache_circuit_breaker()` trong [hook_ipc.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/kv_cache_hud/hook_ipc.py).
  - *Kiểm chứng:* [test_v3_swarm_shield.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/tests/test_v3_swarm_shield.py), [test_wave2_accounting_concurrency_tuning.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/tests/test_wave2_accounting_concurrency_tuning.py), `benchmarks/run_benchmarks.py` (`ipc_hooks`).
- **0-LLM AST / Code Graph có báo cáo phủ quét, provenance và bảo vệ vòng lặp symlink:**
  - *Bằng chứng:* [ast_reader.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/kv_cache_hud/ast_reader.py), [code_graph.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/kv_cache_hud/code_graph.py).
  - *Kiểm chứng:* [test_v31_phase2_graph.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/tests/test_v31_phase2_graph.py), [test_wave3_graph_handoff_bench.py](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/tests/test_wave3_graph_handoff_bench.py), `benchmarks/run_benchmarks.py` (`ast_code_graph`).
- **Hiệu quả tiết kiệm quota thực tế trên các tác vụ LLM ngoài đời:**
  - *Trạng thái:* `operator-only` (chưa đo trực tiếp bằng phiên LLM thật từ harness tự động; xem hướng dẫn A/B ghép cặp trong [benchmarks/README.md](file:///d:/01_Workspace/Personal_Dev/esp_nghich/kv_cache_hud/benchmarks/README.md)).
