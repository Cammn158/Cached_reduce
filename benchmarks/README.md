# KenShield Defender — Offline Evaluation & Operator A/B Playbook

Thư mục `benchmarks/` chỉ chạy **kiểm chuẩn ngoại tuyến tất định (0-LLM)** trên các bộ dữ liệu mẫu ẩn danh để đo chính xác độ phủ AST/Code Graph, độ nhạy DLP, tỷ lệ giữ lỗi của `cmd_filter`, độ trung thực của `handoff_builder` và độ trễ IPC/hooks trên Windows 10/11.

## 1. Chạy Offline Evaluation Harness

```powershell
cd d:\01_Workspace\Personal_Dev\esp_nghich\kv_cache_hud
python benchmarks/run_benchmarks.py
```

Kết quả được ghi ra `benchmarks/results/latest_offline_eval.json` với 5 nhóm chỉ số:
- **`ast_code_graph`**: `edge_precision_pct`, `edge_recall_pct`, `parse_coverage_pct`, `missed_dependency_rate_pct`, `cold_index_ms`, `warm_index_ms`, `peak_ram_kb`, `root_test_detected`, `go_false_import_count`.
- **`dlp_preflight`**: `secret_recall_pct`, `false_positive_rate_pct`, `avg_eval_ms`.
- **`cmd_filter`**: `error_retention_pct`, `exit_code_preserved_pct`, `avg_compression_ratio`.
- **`handoff_builder`**: `requirement_retention_pct`, `constraint_retention_pct`, `modified_file_retention_pct`, `unresolved_failure_retention_pct`, `resolved_failure_filtered`, `secret_leak_count`.
- **`ipc_hooks`**: `lost_updates` (8 worker cạnh tranh khóa NTFS), `hook_p50_ms`, `hook_p95_ms`, `under_5s_budget`.

---

## 2. Operator Playbook — External Live A/B Testing (Tùy chọn, Người vận hành tự chạy)

> [!NOTE]
> Bộ harness offline **không** tự gọi LLM ngoài và **không** tự suy ra mức tiết kiệm chi phí thực tế trên mô hình thật. Nếu bạn muốn đo hiệu quả end-to-end khi dùng Antigravity thực tế trên Windows 10/11, hãy thực hiện thử nghiệm A/B ghép cặp theo quy trình sau:

1. **Chuẩn bị 4–8 tác vụ ghép cặp** cùng độ phức tạp (sửa bug đa file, thêm tính năng nhỏ có test, điều tra codebase lớn) trên cùng model (ví dụ `Gemini 4 Neon` hoặc `Hydrogen`).
2. **Nhóm Baseline (A — Tắt plugin `kv-cache-hud`)** và **Nhóm Can thiệp (B — Bật plugin KenShield Defender)**: giữ nguyên rule dự án, chạy trên nhánh Git sạch tương đương.
3. **Thu thập chỉ số chất lượng-điều-chỉnh từ `transcript.jsonl` thật** cho mỗi tác vụ hoàn thành đúng test:
   - `fresh_input_tokens_total`: tổng `input_tokens` trên mọi `PLANNER_RESPONSE`.
   - `cache_read_tokens_total` & `cache_hit_pct`.
   - `miss_count` & nguyên nhân (`TTL_TIMEOUT`, `SOCKET_ENDPOINT_SWITCH`, `PARTIAL_PREFIX_DROP`).
   - `rework_steps` / số lần thử sai lặp lại (`Doom-Loop`), thời gian hoàn thành (wall-clock), và **tỷ lệ PASS test cuối cùng**.
4. **Đánh giá trung thực:** Chỉ tính chi phí trên các tác vụ đạt điều kiện PASS kiểm thử (Quality-Adjusted Cost per Completed Task), không cộng `cache_read_tokens` tự nhiên của IDE vào "token tiết kiệm bởi KenShield".
