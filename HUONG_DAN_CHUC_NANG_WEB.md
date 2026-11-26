# Hướng Dẫn & Giải Thích Chức Năng Web `KenShield Defender` (`kv_cache_hud`)

> [!abstract]+ Tóm tắt: Trang web & Side Pane này làm gì?
> **KenShield Defender** (chạy tại `http://127.0.0.1:3380` hoặc mở trực tiếp trong **Antigravity Side Pane / Sidebar** qua MCP App) là hệ thống giám sát và phòng vệ token chạy cục bộ trên máy bạn để làm **4 việc cốt lõi**:
> 1. **Đọc chính xác KV Cache & Quota thực tế:** Đối chiếu trực tiếp từng bước LLM xem bao nhiêu token được đọc lại từ bộ nhớ đệm trên Google TPU (`Cache Read` — rẻ/tiết kiệm) và bao nhiêu token phải nạp mới hoàn toàn (`Fresh Input` — đốt hạn mức quota).
> 2. **Theo dõi tiến độ từng pha của 1 Step theo thời gian thực (`10Hz / 100ms`):** Mổ xẻ rõ từng chặng `Tool Local` $\to$ `Gửi & First-Byte ACK / TTFB` $\to$ `TPU Thinking Stream` $\to$ `Đầu ra & Chốt sổ`.
> 3. **Phòng vệ chống rớt Cache ("Cây vàng") & Kiểm soát mạng:** Đếm ngược giới hạn giữ cache `5 phút` (`TTL 300s`), chẩn đoán mạng có đang bị nghẽn ngầm hay không, và phát cảnh báo / tạo bản tóm tắt cắt lỗ (`Smart Handoff`) trước khi mất trắng hàng trăm nghìn token.
> 4. **Chặn đốt token & rò rỉ bí mật chủ động (v3.0):** Nén log terminal (`Output Diet`), chặn đọc lặp file (`Duplicate-Read Guard`), giới hạn chi tiêu mỗi lượt (`Task Spend Cap`), phanh vòng lặp lỗi (`Doom-Loop Breaker`), bảo vệ luồng `/swarm` (`Swarm Shield`) và biên dịch prompt gọn nhẹ (`Prompt Lab`).

---

## 1. Luồng Hoạt Động Tổng Thể Của Hệ Thống

```mermaid
flowchart TD
    U["Người dùng gửi lệnh trong Antigravity IDE"]
    LS["Tiến trình language_server.exe (Gửi/nhận qua TLS cổng 443 và ghi transcript.jsonl)"]
    PROBE["Bộ thu thập HUD: Socket Win32 (iphlpapi.dll) + Cây tiến trình + Đọc file JSONL"]
    FSM["Máy trạng thái 5 Pha & Bộ bảo vệ Quota (100ms/nhịp)"]
    WEB["Giao diện Web HUD (http://127.0.0.1:3380) + Chuông + Windows Toast"]

    U --> LS
    LS --> PROBE
    PROBE --> FSM
    FSM --> WEB
```

Tổng dung lượng ngữ cảnh mà Google TPU đang giữ cho phiên tại bước thứ $k$ là:

$$N_{\text{context}}(k) = N_{\text{cache\_read}}(k) + N_{\text{fresh\_input}}(k)$$

Mỗi khi bước sau giữ được KV Cache từ bước trước, `Fresh Input` chỉ tốn vài trăm đến vài nghìn token cho câu lệnh mới. Ngược lại, nếu bị rớt cache, toàn bộ $N_{\text{context}}(k)$ bị đẩy sang `Fresh Input` (tạo ra **Cây vàng**).

---

## 2. Giải Thích Thanh Điều Khiển Trên Cùng & Khung Tiến Trình 4 Pha

### 2.1. Thanh Header (Trên cùng)

> [!info]+ Ý nghĩa các huy hiệu & nút bấm ở góc trên
> - **`LIVE` (xanh lá) / `RECONNECTING` (đỏ):** Báo kết nối thời gian thực giữa trình duyệt và server Python có đang thông suốt hay đã tắt.
> - **`FULL KERNEL ESTATS` vs `STANDARD USER`:**
>   - `FULL KERNEL ESTATS` (chạy qua `run_hud_admin.bat`): Mở khóa bộ đếm tầng nhân Windows, đọc chính xác từng byte vào/ra, mốc `ACK`, độ trễ `RTT (ms)` và số gói tin rớt (`Retransmits`) trên từng socket `:443`.
>   - `STANDARD USER` (chạy qua `run_hud.bat`): Đọc đầy đủ 100% số token chuẩn, danh sách IP Google, tiến trình con và ước lượng lưu lượng qua I/O của tiến trình mà không cần quyền Admin.
> - **`RAM: XX MB`:** Mức bộ nhớ thực tế mà chính tiến trình HUD đang tiêu thụ.
> - **`Tiết kiệm: +X | Lũy kế: Y`:** Huy hiệu xanh lá đếm tổng số token đã tiết kiệm được từ lúc mở HUD (và tổng lũy kế nhiều lần mở lưu trong `hud_settings.json`).
> - **`Xuất JSON`:** Tải toàn bộ lịch sử token và độ trễ của phiên đang xem về máy dạng file `.json`.
> - **`Copy Handoff`:** Tự động gom mục tiêu, tệp vừa sửa và bước dở dang của phiên hiện tại thành một bản tóm tắt gọn (`~1.5k – 3k` token) rồi chép sẵn vào Clipboard.
> - **`Test Chuông`:** Bấm để thử ngay âm thanh cảnh báo trên trình duyệt kèm thông báo nổi Windows Toast.
> - **`Chuông: Bật` / `Chuông: Tắt`:** Bật hoặc tắt nhanh âm thanh cảnh báo.
> - **`Tắt HUD`:** Đóng sạch tiến trình HUD chạy nền và gỡ icon ở khay Taskbar.

### 2.2. Khung Tiến Trình Chu Trình 1 Step & Dock Đa Phiên Song Song

Khung này luôn nằm ở phía trên để bạn biết ngay tại giây hiện tại Agent và server Google đang làm gì:

1. **`1. Tool Local`:** Sáng đèn khi Agent đang chạy lệnh trên máy bạn (`run_command`, `edit_file`, `write_file`, `read_file` hoặc tiến trình con như `powershell.exe`, `wsl.exe`, trình biên dịch).
2. **`2. Gửi & ACK / TTFB`:** Sáng đèn ngay sau khi lệnh local xong và dữ liệu được đẩy lên Google cổng `443`. Hiển thị xác nhận `ACK` đường lên và đếm thời gian chờ phản hồi đầu tiên từ TPU (`TTFB / Prefill`).
3. **`3. TPU Thinking Stream`:** Sáng đèn khi byte dữ liệu suy luận đầu tiên (`> 320` bytes, đã lọc nhiễu gói điều khiển HTTP/2) bắt đầu đổ từ Google về máy bạn.
4. **`4. Đầu ra & Chốt sổ`:** Nháy sáng khi `transcript.jsonl` ghi xong bước mới (`DONE`), chốt chính xác số token `Output` và reset đồng hồ `TTL 5 phút`.

> [!warning]+ Ý nghĩa khi Khung Tiến Trình tự đổi màu
> - **Khung Vàng:** Phiên đang vượt ngưỡng bảo vệ (`Auto-Guard`) và bộ nhớ đệm chỉ còn `<= 60 giây` trước khi hết hạn 5 phút.
> - **Khung Đỏ:** Xảy ra 1 trong 3 tình huống khẩn cấp:
>   1. Google TPU đang chờ/suy luận lâu **`> 90s`** (hiện rõ chẩn đoán xem mạng nhà có bị đứt hay TPU đang nghĩ thật).
>   2. Phát hiện dấu hiệu **đứt/nghẽn TCP cục bộ** (`NETWORK_STALL_SUSPECTED`).
>   3. **Cache đã hết hạn (`00:00`)** trên một phiên ngữ cảnh lớn — cảnh báo để bạn không gõ nhầm câu ngắn làm đốt hết Fresh Quota.

### 2.3. Thanh Chọn Phạm Vi, Môi Trường & Phiên

- **`Đa phiên` / `Theo dự án` / `Đơn phiên`:** Chuyển phạm vi thống kê trên giao diện giữa tổng hợp nhiều phiên đang mở song song (`Đang mở 2h` / `Hôm nay` / `Tất cả`), lọc theo một Workspace cụ thể, hoặc tập trung sâu vào 1 phiên duy nhất (có tùy chọn **`Gộp subagent`**).
- **`Windows` / `WSL2`:** Chuyển nguồn giám sát socket giữa Windows và các distro WSL2 (chỉ truy vấn `ss -tin` trong WSL2 khi distro đó đang `Running`).
- **`Guard: chờ` / `Guard: ACTIVE (>=50k)`:** Báo trạng thái bộ bảo vệ tự động theo ngưỡng token (mặc định tự bật khi ngữ cảnh đạt từ `50,000` token trở lên).
- **`Tự bám` + Dropdown phiên + `Ghim` + `Đổi tên` + `Xóa`:** Cho phép bám tự động tab đang chạy, khóa cứng phiên, đặt tên gợi nhớ, hoặc ẩn/dọn lịch sử phiên cũ an toàn.

---

## 3. Giải Thích Chi Tiết 6 Tab Chức Năng

### 3.1. Tab 1 — `Tổng quan` (Bảng điều khiển chính)

> [!info]+ Thẻ `Hiệu Quả Tiết Kiệm Token Khi Mở Tool` & 3 Thẻ chỉ số phía trên
> - **Thẻ `Hiệu Quả Tiết Kiệm Token Khi Mở Tool`:**
>   - Số `+X` màu xanh lá (cộng dồn trên từng bước mới phát sinh sau khi mở HUD, không tính lịch sử cũ trước lúc mở tool) gồm 2 phần tách bạch, chống cộng trùng:
>     1. **`Cache Read giữ ấm live`:** Tổng lượng `cache_read_tokens` đọc lại từ TPU HBM trong lúc mở HUD thay vì phải nạp lại làm Fresh Input.
>     2. **`Cắt lỗ Handoff`:** Lượng token context cắt giảm thực tế khi bấm `Copy Handoff` lúc phiên đã hết hạn `TTL 5p` (`00:00`).
>   - Mục **`Cứu qua Chuông TTL`** thống kê phần cache giữ được ngay sau khi HUD phát chuông cảnh báo `90s / 30s` (là tập con của `Cache Read giữ ấm live`, không bị cộng 2 lần vào tổng).
>   - **Huy hiệu Header & `Lũy kế nhiều lần mở`:** Cộng dồn qua các lần bật HUD (lưu vào `hud_settings.json`), có nút **`Đặt lại`** để đưa về `0` khi cần.
> - **Thẻ `% Cache Read vs % Fresh Input`:**
>   - Số màu **xanh lá** (`Cache Read`): Tỉ lệ và tổng số token đọc lại được từ bộ nhớ đệm.
>   - Số màu **đỏ** (`Fresh Input`): Tỉ lệ và tổng số token nạp mới thực sự tiêu tốn quota.
>   - Góc phải hiển thị tên Model hiện hành, tỉ lệ bước cuối cùng và tổng `Số bước LLM`.
> - **Thẻ `Tuổi thọ Cache (TTL 5p)`:**
>   - Đồng hồ `MM:SS` đếm ngược `5 phút` kể từ lần cuối bước LLM hoàn tất trên Google TPU.
>   - Thanh nhiệt độ đổi qua 4 trạng thái: **`Đang nóng`** (`> 180s`) $\to$ **`Đang nguội`** (`60s – 180s`) $\to$ **`Nguy kịch`** (`<= 60s`) $\to$ **`Đã rớt (00:00)`**.
>   - Hiển thị dung lượng **`Ngữ cảnh`** hiện tại và bộ đếm **`Rớt Cache: N lần`** kèm nguyên nhân lần gần nhất.
> - **Thẻ `Hồ sơ Độ trễ Agent (Latency Breakdown)`:**
>   - Hiển thị `Bước cuối`, `Trung vị (P50)`, `Đỉnh P95`, `TTFB TB` và tốc độ sinh token (`tok/s`).
>   - Thanh ngang 4 màu phân rã bước gần nhất theo đúng tỷ trọng thời gian: `TTFB/Prefill` (xanh lơ), `Suy luận/Gen` (tím), `Monitor` (vàng), `Tool Local` (xanh lá), kèm dòng đối chiếu tốc độ trung bình `Khi Cache HIT` vs `Khi Cache MISS`.

> [!tip]+ Cách đọc Biểu đồ `40 bước gần nhất`
> - **Cột xanh lá (chóp đỏ nhỏ):** Bước `Cache HIT` chuẩn — phần xanh lá là ngữ cảnh đọc lại từ cache, phần đỏ nhỏ trên ngọn là kết quả tool hoặc câu hỏi mới thêm vào.
> - **Cột Vàng toàn phần ("Cây vàng"):** Bước bị **rớt KV Cache** (lượng đọc cache sụt xuống dưới `50%` ngữ cảnh trước đó) — toàn bộ ngữ cảnh cũ bị nạp lại thành Fresh Input.
> - **Vạch đứt dọc màu xám:** Dấu hiệu giữa hai bước có khoảng nghỉ dài `>= 5 phút`.
> - **Dấu `!` màu cam trên đỉnh cột:** Bước có nhãn **`[BLOAT]`** làm ngữ cảnh phình đột biến `>= 15,000` token chỉ trong 1 bước (thường do lệnh in log quá dài hoặc đọc file quá lớn).
> - **Nút `Chế độ: Token` / `Chế độ: Tỉ lệ %`:** Đổi qua lại giữa xem chiều cao cột theo tổng token tăng dần hoặc theo tỉ lệ `%` chuẩn hóa `100%`. Rê chuột vào từng cột để xem chi tiết bước đó.

### 3.2. Tab 2 — `Dự án & Tiến độ` (Quản lý Workspace, Dọn lịch sử & Handoff)

- **Dự án theo Workspace:** Tổng hợp `Fresh Đốt`, `Cache Read`, tỉ lệ Cache Hit và trạng thái chạy theo từng thư mục dự án.
- **Danh sách phiên & Dọn lịch sử cũ:** Phân loại nguyên nhân rớt cache (`TTL_TIMEOUT`, `MODEL_CHANGE`, `SOCKET_ENDPOINT_SWITCH`, `CONTEXT_TRUNCATION_OR_RESET`), hỗ trợ gắn tag/đặt tên và ẩn/dọn phiên cũ an toàn (**luôn khóa bảo vệ mọi phiên đang chạy**).
- **Chuyển ngữ cảnh (Smart Handoff Summary):** Bấm vào bất kỳ phiên nào để sinh bản tóm tắt gọn nhẹ rồi bấm **`Copy Tóm tắt`** mang sang phiên mới khi hết TTL.

### 3.3. Tab 3 — `Từng bước` (Step Inspector)

- Bảng nhật ký chi tiết toàn bộ các bước `#step_index` từ mới nhất đến cũ nhất trong phiên.
- Hỗ trợ 4 nút lọc nhanh: **`Tất cả`**, **`Chỉ Cây vàng`**, **`Bloat >15k`**, **`Chậm >90s`** để truy vết ngay lệnh `run_command` hoặc `read_file` nào làm phình ngữ cảnh và tốn Fresh Input nhất.

### 3.4. Tab 4 — `Mạng & Cảnh báo` (Kiểm soát Mạng & Công tắc Bảo vệ)

1. **`Giữ kết nối TCP (Keep-Alive)`:**
   - Đọc và hiển thị minh bạch giá trị thực tế đang lưu trong Windows Registry (`HKLM\SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\KeepAliveTime`) và WSL2.
   - Mặc định Windows là `7,200,000 ms` (2 giờ), dễ bị router Wi-Fi hoặc NAT ngắt kết nối ngầm khi TPU suy luận lâu `> 90s`.
   - Bấm **`Bật Tối Ưu (15s)`** để hạ xuống `15,000 ms` (cần mở qua `run_hud_admin.bat`, hoặc sao chép lệnh PowerShell mà giao diện hiển thị sẵn); bấm **`Khôi Phục Mặc Định (2 giờ)`** để trả Windows về nguyên bản; bấm **`Kiểm tra lại`** để đối chiếu kết quả trực tiếp từ hệ điều hành.
   - Dòng **`Chẩn đoán đường truyền live`** đối chiếu `Established`, `Stalled`, `Retransmits` và `RTT` khi chờ quá `45s` để báo rõ mạng đang sạch hay đang nghẽn.
2. **`Cảnh báo TTL đa phiên`:**
   - Cho phép chọn `Auto` (tự bật khi đạt ngưỡng, mặc định `50,000` token), `ON` (luôn bật) hoặc `OFF`, đồng thời bật/tắt riêng âm thanh Web Audio và Windows Toast Notification cho toàn bộ các phiên đang giữ cache ấm.
3. **Đồ thị & Bảng trực tiếp phía dưới:**
   - Biểu đồ đường real-time `In (KB/s)` (xanh lá), `Out (KB/s)` (xanh lơ), `RTT (ms)` (vàng).
   - Danh sách mọi kết nối TCP `:443` của `language_server.exe` tới các IP Google Edge và danh sách các tiến trình con `Tool Local` đang chạy.

### 3.5. Tab 5 — `Điều phối & Bảo vệ` (Tier Advisor, Shadow Tax, Bộ Khiên v3 & Preflight Filter)

- **Cố vấn Tầng Model & Quota (`Tier Advisor`):** Đánh giá theo thời gian thực xem model hiện hành (`HEAVY` / `MID` / `LIGHT`) có đang dư tải hoặc kẹt vòng lặp sửa lỗi hay không, đồng thời xét trạng thái **KV Cache đang ấm** để chỉ gợi ý hạ tầng khi không gây mất cache oan; cung cấp sẵn nút sao chép mẫu lệnh `/model-strategy`, `/swarm`, `/boost`, `/goal`.
- **Rules, Skills & Hooks Antigravity (`Shadow Tax Auditor`):** Quét toàn bộ cấu hình global và workspace (bao gồm Rule, Skill, Hook và Schema MCP) để đo lượng token nền cố định (`always_on` / Shadow Tax) bị nạp mỗi phiên, hỗ trợ tạo nhanh rule `model-strategy.md`, bật/tắt **1-click Hook Antigravity** (`hooks.json`) và sao chép snippet hook cho Claude Code (`UserPromptSubmit`).
- **Bộ lọc Tiền gửi & Hệ thống Khiên Chủ động v3.0:**
  - **Công tắc tổng `BẬT toàn bộ KenShield Defender`:** Bật/tắt nhanh toàn bộ lớp hook mà không cần gỡ cài đặt.
  - **Lọc DLP & Chính sách (`Preflight Filter`):** Chặn/che bí mật (API Key, Token, Private Key PEM, Database URI, JWT), Prompt Injection và từ cấm trước khi rời máy; hỗ trợ chế độ `Standard` / `Strict` / `Audit Only`, tự siết `Strict` khi gọi Anthropic/Claude, cùng danh sách chặn/cảnh báo/allowlist tùy chỉnh và **Preflight Sandbox** để thử nghiệm trước.
  - **Chống phình & chống đốt ngữ cảnh:** `Bloat Shield` (giới hạn kích thước/số dòng `read_file` và `run_command`), `Output Diet` (tự nén log `pytest`/`npm`/`cargo`/`pio` giữ lại lỗi & exit code), `Duplicate-Read Guard` (chặn đọc lặp file chưa đổi trong cửa sổ cấu hình, tự mở lại khi file bị `edit_file`/`write_file`).
  - **Phanh kinh tế & bảo vệ vòng lặp:** `Cold-Cache Guard` (phanh trước khi gửi vào phiên ngữ cảnh lớn đã hết `TTL 5p`, cho phép vượt có chủ đích bằng `!go`, có chính sách `warn_only`/`bypass` cho phiên `/goal`, `/swarm`, Worker), `Pre-Swarm Hygiene Gate` (nhắc Handoff trước khi chạy `/swarm` trên phiên nặng), `Task Spend Cap` (giới hạn số tool call & Fresh token mỗi lượt — tự miễn khi chạy `/goal`), `Doom-Loop Breaker` (phanh khi lỗi lặp liên tiếp).
  - **Đầu/cuối phiên:** `SessionStart Skeleton` (tiêm sơ đồ repo tĩnh 1 lần đầu phiên), `Stop Verify Gate` (kiểm chứng test/build sau khi sửa code với tùy chọn `Strict` ép chạy tiếp 1 lần nếu chưa test) và chốt sổ 0-token trong chat.
- **Hiệu suất theo Tầng Model & Nhật ký Chặn:** Bảng thống kê tỉ lệ Cache Hit, số lần rớt cache, Fresh Input, tốc độ trung bình (`tok/s`) theo từng model và nhật ký các sự kiện chặn/cảnh báo (đã che bí mật).

### 3.6. Tab 6 — `Prompt Lab` (Zero-Token Prompt Compiler)

- **Biên dịch Prompt cục bộ (`0-LLM Local`):** Cho phép nhập nhanh yêu cầu nháp và tự động ghép thêm ngữ cảnh đích mà không tốn lượt gọi model phụ:
  - **Chế độ Output Diet:** Chọn `Chỉ Diff & Verify` (`diff_only` — ưu tiên `code_outline`/`read_symbol`), `Gọn trực diện` (`concise`), `Lập kế hoạch ngắn trước khi sửa` (`plan_first`), hoặc `Strict Verify` (`verify_strict`).
  - **Đính kèm tự động:** Tích chọn đính kèm **Git Branch & Dirty Files** và **Symbols đang chạm (AST)** của tối đa các tệp vừa thao tác.
  - **Lọc DLP & Dự báo chi phí:** Tự động che bí mật trước khi xuất ra khung xem trước (có thể chỉnh sửa tay), đồng thời ước lượng lượng **Fresh Input** nếu gửi vào phiên hiện tại so với mở phiên mới khi cache đã nguội.
  - **Gửi trực tiếp / Copy:** Khi mở trong **Antigravity Side Pane (MCP)**, có nút gửi thẳng vào phiên hiện tại hoặc mở sang phiên mới; ở chế độ Web độc lập dùng nút **`Copy Prompt`**.

---

## 4. Ba Tình Huống Vận Hành Thực Tế Để Tiết Kiệm Tối Đa Quota

> [!tip]+ Cách phản ứng chuẩn theo tín hiệu HUD
> 1. **Khi thấy đồng hồ TTL tụt xuống dưới `01:00` và có chuông nhắc:** Nếu bạn vẫn định làm tiếp trong phiên đó, hãy gửi câu lệnh kế tiếp ngay trước khi đồng hồ về `00:00` để giữ toàn bộ KV Cache cũ (chỉ tốn vài trăm đến vài nghìn Fresh token thay vì nạp lại cả trăm nghìn token).
> 2. **Khi thấy đồng hồ đã về `00:00` (`Đã rớt`) trên phiên `> 100k` token:** Tránh gõ thêm câu hỏi ngắn lẻ tẻ (vì sẽ lập tức tạo Cây vàng nạp lại toàn bộ `100k+` token). Hãy bấm **`Copy Handoff`** trên HUD (hoặc **`Sang phiên mới`** trong Side Pane) để mở một cuộc hội thoại mới tinh chỉ tốn ~`2k` token khởi tạo, hoặc dùng `/compact`.
> 3. **Khi khung trên cùng báo đỏ `> 90s` đang chờ Google TPU:** Nhìn dòng **`Chẩn đoán đường truyền live`** ở banner:
>    - Nếu báo **đường truyền ổn định** (`Estab > 0`, `Retrans = 0`): Giữ nguyên, tuyệt đối **không** bấm Cancel kẻo mất oan lượng token suy luận TPU đã chạy gần xong.
>    - Nếu báo **nghi đứt/nghẽn TCP cục bộ** (`Stalled > 0` hoặc `Retrans` tăng vọt): Nên hủy và gửi lại sớm trước khi trôi quá mốc `TTL 5 phút`.

---

## 5. Vận Hành Chế Độ Plugin Antigravity (`install_plugin.py` & MCP App)

1. **Cài đặt & Đồng bộ Plugin:** Chạy `python install_plugin.py` (cần Node.js `18+` để `build.mjs` đóng gói `ui_mcp/dist/app.html`, hoặc truyền `--skip-ui-build` nếu đã có file bundle sẵn). Lệnh sẽ xuất `plugin.json`, `mcp_config.json`, `hooks.json`, `skills/kv-cache-ops/SKILL.md`, `rules/AGENTS.md` và mã nguồn vào `%USERPROFILE%\.gemini\config\plugins\kv-cache-hud`.
2. **4 Công cụ MCP hiển thị cho Agent (`mcp_server.py`):**
   - `open_hud(tab)`: Mở trực tiếp panel `KenShield Defender` trong Side Pane tại tab mong muốn.
   - `get_cache_health(session_id, include_handoff_hint)`: Trả về chỉ số `context_tokens`, `cache_pct`, `ttl_remaining_s`, `shadow_tax_tokens`, `miss_count`, `bloat_steps` và khuyến nghị (`HEALTHY`, `KEEP_WARM_SOON`, `WATCH_BLOAT`, `HANDOFF_NOW`).
   - `code_outline(path, max_lines)`: Lấy danh sách symbol/cấu trúc của file để định vị trước khi đọc chi tiết.
   - `read_symbol(path, symbol_name, context_lines)`: Đọc đúng khối mã nguồn của symbol cần thiết, tránh nạp toàn bộ file lớn.
3. **Liên thông Zero-Port IPC (`hook_ipc.py`):** Các lệnh hook (`SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse`, `PostInvocation`, `Stop`) giao tiếp qua file trạng thái phân mảnh theo từng `conversationId` và `hud_snapshot.json` trong thư mục dữ liệu plugin — vẫn hoạt động đầy đủ kể cả khi bạn không bật Web server cổng `3380`.
