# Lý Thuyết Hệ Thống & Kiến Trúc Kỹ Thuật Của KV Cache HUD

> [!info]+ Phạm vi tài liệu
> Tài liệu này trình bày đầy đủ cơ sở lý thuyết từ tầng phần cứng suy luận LLM (Transformer, KV Cache, HBM, Prefix Caching), tầng kinh tế học token của AI Agent đa lượt, tầng mạng nhân hệ điều hành (TCP/IP, NAT Conntrack, Windows EStats), đến kiến trúc quan sát thụ động và máy trạng thái đa phiên được cài đặt thực tế trong [kv_cache_hud](README.md).

---

## 1. Tổng Quan Bài Toán: Từ "Hộp Đen" Sang Điều Khiển Vòng Kín

Khi làm việc với các AI Coding Agent (như Antigravity) trên các dự án thực tế kéo dài hàng chục đến hàng trăm bước, người dùng thường đối mặt với 4 vấn đề mang tính hệ thống:

> [!warning] 4 Điểm mù khiến Quota cạn nhanh và gián đoạn công việc
> 1. **Đốt `Fresh Input` âm thầm khi rớt KV Cache**: Nghỉ tay quá ~5 phút, đổi model giữa phiên, hoặc bị đứt socket khiến toàn bộ ngữ cảnh hàng trăm nghìn token bị tính lại từ đầu mà không có cảnh báo trước.
> 2. **Mù trạng thái khi chờ phản hồi dài (`> 60s`)**: Khi model suy luận sâu (Thinking), giao diện chỉ xoay vòng tròn; người dùng không phân biệt được là **mạng cục bộ đã đứt ngầm** (cần hủy gửi lại ngay) hay **TPU đang suy luận thật** (nên kiên nhẫn chờ để không bỏ phí công tính toán).
> 3. **Mất dấu token khi chạy đa phiên & Subagent song song**: Mở đồng thời nhiều cửa sổ dự án hoặc chạy Orchestrator/Subagent khiến mỗi tác tử ghi nhật ký vào một luồng riêng; theo dõi đơn phiên sẽ bỏ sót cảnh báo TTL và lượng Fresh Input đang tiêu thụ ở các phiên nền.
> 4. **Không có cơ sở toán học để quyết định "Tiếp tục phiên cũ" hay "Mở phiên mới"**: Cắt phiên quá sớm làm mất Cache đang ấm; giữ phiên quá muộn sau khi hết TTL lại làm nạp lại nguyên khối ngữ cảnh khổng lồ.

[kv_cache_hud](README.md) giải quyết bài toán trên bằng mô hình **Quan sát ngoài băng & Điều khiển vòng kín (Out-of-Band Closed-Loop Telemetry)**: không can thiệp vào luồng dữ liệu HTTPS, không sửa bộ nhớ của IDE, mà hợp nhất các tín hiệu thụ động ở nhịp `10 Hz` để cung cấp quyết định tối ưu theo thời gian thực.

```mermaid
flowchart TD
    T1["Tầng 1: Vật lý Transformer (Prefill Fresh Input vs KV Cache Read trên HBM)"] --> T2["Tầng 2: Agent đa lượt (Tăng trưởng ngữ cảnh O(T^2) nếu mất Prefix Match)"]
    T2 --> T3["Tầng 3: Tác nhân phá vỡ Cache (TTL ~5p, Đổi Model, Đứt TCP/NAT, Sửa Prefix)"]
    T3 --> T4["Tầng 4: Cảm biến thụ động 10Hz (JSONL Seek + SQLite RO + Process Tree + TCP EStats)"]
    T4 --> T5["Tầng 5: Máy trạng thái đa phiên (Multi-Session FSM + Multi-Session QuotaGuardian)"]
    T5 --> T6["Tầng 6: Hành động vòng kín (Giữ ấm trước 00:00 | Keep-Alive 15s | Cắt lỗ Handoff)"]
```

---

## 2. Nền Tảng 1 — Vật Lý Transformer & Cơ Chế KV Cache

### 2.1. Bản chất toán học của Self-Attention

Trong kiến trúc Decoder-only Transformer hiện đại gồm $L$ lớp, với một chuỗi đầu vào gồm $N$ token có biểu diễn ẩn $X \in \mathbb{R}^{N \times d_{\text{model}}}$, mỗi lớp chiếu $X$ qua 3 ma trận trọng số học được $W_Q, W_K, W_V$ để tạo Query ($Q$), Key ($K$) và Value ($V$):

$$Q = X W_Q, \qquad K = X W_K, \qquad V = X W_V$$

Cơ chế Scaled Dot-Product Attention với mặt nạ nhân quả (Causal Mask $M$, đảm bảo token thứ $i$ chỉ nhìn thấy các token $1 \dots i$) được tính bởi:

$$\text{Attention}(Q, K, V) = \text{softmax}\!\left(\frac{Q K^T}{\sqrt{d_k}} + M\right) V$$

### 2.2. Hai pha thực thi trên phần cứng TPU/GPU: `Prefill` vs `Decode`

Khi gửi một request lên máy chủ suy luận, phần cứng chạy 2 pha có đặc tính hoàn toàn trái ngược nhau:

> [!abstract]+ So sánh vật lý giữa pha Prefill (`Fresh Input`) và pha Decode (`Output` + `KV Cache`)
> - **Pha 1 — Prefill (Tương ứng `input_tokens` / Fresh Input)**:
>   - Xử lý song song toàn bộ các token đầu vào mới chưa có trong bộ nhớ đệm.
>   - Phải tính đủ các phép nhân ma trận $Q, K, V$ và ma trận tương quan $Q K^T$ kích thước $N \times N$ qua toàn bộ $L$ lớp.
>   - **Đặc tính phần cứng**: **Compute-bound** (nghẽn ở năng lực tính toán FLOPs của bộ nhân ma trận MXU/Tensor Core), độ phức tạp attention bậc hai theo chiều dài phần mới và tuyến tính theo ngữ cảnh đã có.
>   - **Hệ quả trực tiếp**: Ngốn tài nguyên tính toán lớn nhất $\rightarrow$ **chi phí Quota cao nhất** và quyết định phần lớn độ trễ **TTFB (Time To First Byte)**.
> - **Pha 2 — Decode (Tương ứng sinh `output_tokens` từng bước)**:
>   - Để sinh token thứ $t+1$, mô hình chỉ cần tính một vector đơn $q_{t+1} \in \mathbb{R}^{1 \times d_k}$ cùng cặp $(k_{t+1}, v_{t+1})$, nối vào cuối tập $(K_{1..t}, V_{1..t})$ rồi tính tích vô hướng với toàn bộ quá khứ.
>   - **Đặc tính phần cứng**: **Memory-bandwidth-bound** (nghẽn ở băng thông đọc trọng số và bộ nhớ đệm từ HBM).

### 2.3. Định nghĩa KV Cache và chi phí bộ nhớ HBM

Thay vì tính lại $K_{1..t}$ và $V_{1..t}$ ở mỗi bước sinh token và ở mỗi lượt hội thoại tiếp theo, máy chủ lưu giữ trực tiếp các tensor $(K, V)$ của toàn bộ $L$ lớp vào **High Bandwidth Memory (HBM)** trên chip TPU/GPU. Tập dữ liệu lưu tạm đó chính là **KV Cache**.

Kích thước bộ nhớ HBM để giữ KV Cache cho một chuỗi dài $N$ token (với $n_{\text{kv}}$ đầu Key-Value trong kiến trúc GQA/MQA, chiều mỗi đầu $d_h$, độ chính xác $b$ byte mỗi phần tử — thường `2` byte cho BF16 hoặc `1` byte cho FP8):

$$\text{Memory}_{\text{KV}} = 2 \cdot L \cdot n_{\text{kv}} \cdot d_h \cdot N \cdot b$$

Vì dung lượng HBM trên mỗi cụm TPU là tài nguyên vật lý khan hiếm và đắt đỏ, máy chủ **bắt buộc phải thu hồi (evict)** các khối KV Cache không được truy cập sau một khoảng thời gian nhàn rỗi (**TTL — Time-To-Live**, thực nghiệm trên cụm phục vụ rơi vào khoảng **5 phút / 300 giây**).

---

## 3. Nền Tảng 2 — Kinh Tế Học Token Trong Agentic Coding & Prefix Caching

### 3.1. Nghịch lý "Lũy thừa bậc 2" của Agent đa lượt

Các API LLM là **stateless** ở tầng giao thức: ở bước gọi tool thứ $t$, IDE Agent phải gửi lại toàn bộ:
1. System prompt, định nghĩa công cụ (`tool schemas`), các file rule toàn cục & workspace.
2. Toàn bộ lịch sử câu hỏi người dùng, câu trả lời trước đó, mã nguồn đã đọc và kết quả terminal của các bước $1 \dots t-1$.
3. Nội dung mới phát sinh $\Delta_t$ ở bước hiện tại.

Gọi $C_0$ là kích thước prompt khởi tạo ban đầu và $\Delta$ là lượng token trung bình tăng thêm sau mỗi bước gọi tool. Nếu **không có Prefix Caching**, tổng lượng `Fresh Input` phải tính Prefill qua $T$ bước sẽ là:

$$F_{\text{no-cache}}(T) = \sum_{t=0}^{T-1} (C_0 + t \cdot \Delta) = T \cdot C_0 + \frac{T(T-1)}{2}\Delta = O(T^2)$$

Ví dụ cụ thể với một phiên lập trình tiêu chuẩn ($C_0 = 25\text{k}$, $\Delta = 3.75\text{k}$, $T = 100$ bước đạt ngữ cảnh cuối $C_{100} \approx 400\text{k}$):
- Không có KV Cache: tổng `Fresh Input` phải tính toán là **~21.1 triệu token**.
- Có KV Cache ổn định (Cache Hit 100% ở mọi bước từ bước 2): mỗi bước chỉ tính Prefill phần tăng thêm $\Delta$, tổng `Fresh Input` chỉ là:

$$F_{\text{cached}}(T) = C_0 + (T - 1)\Delta = O(T)$$

Với cùng ví dụ trên, tổng `Fresh Input` giảm từ **21.1 triệu** xuống còn **~400k token** — chênh lệch hơn **50 lần** về khối lượng Prefill.

### 3.2. Nguyên lý Exact Prefix Match (Khớp tiền tố tuyệt đối)

Do phép tính Self-Attention mang tính nhân quả (mỗi token thứ $i$ phụ thuộc vào toàn bộ các token $1 \dots i-1$ đứng trước nó), tensor $(K_i, V_i)$ chỉ giữ nguyên giá trị toán học nếu **toàn bộ chuỗi token từ vị trí $0$ đến vị trí $i$ trùng khớp tuyệt đối từng token một** với chuỗi đã được tính trước đó.

- **Khớp tiền tố (Cache Hit)**: Nếu bước $t$ có tiền tố `[0 .. k]` giống hệt bước $t-1$, máy chủ lấy thẳng KV Cache của `[0 .. k]` (`cache_read_tokens`) và chỉ chạy Prefill cho đoạn đuôi `[k+1 .. N]` (`input_tokens`).
- **Phá vỡ tiền tố tại vị trí $j$**: Chỉ cần thay đổi 1 token duy nhất tại vị trí $j$ (ví dụ: sửa câu prompt cũ, nén lịch sử, thay đổi thứ tự định nghĩa tool), toàn bộ đoạn `[j .. N]` bị thay đổi trạng thái ẩn và mất hoàn toàn khả năng tái sử dụng KV Cache.

---

## 4. Nền Tảng 3 — 4 Cơ Chế Làm Rớt KV Cache & Toán Học Cắt Lỗ

### 4.1. Phân loại 4 nguyên nhân rớt Cache ("Cột vàng")

Trong [transcript_watcher.py](kv_cache_hud/transcript_watcher.py#L486-L501) và hàm `classify_cache_miss()` tại [quota_guardian.py](kv_cache_hud/quota_guardian.py#L12-L33), một bước được gắn cờ **Cache Miss (Cột vàng)** khi ngữ cảnh bước trước đủ lớn ($\ge 10\text{k}$ token) nhưng lượng `cache_read_tokens` rơi xuống dưới $50\%$ ngữ cảnh bước trước:

$$\text{is\_cache\_miss} \iff (C_{t-1} \ge 10\,000) \land (\text{cache\_read}_t < 0.5 \cdot C_{t-1})$$

Hệ thống phân loại nguyên nhân theo thứ tự ưu tiên nhân–quả chặt chẽ:

> [!abstract]+ 4 Nhãn nguyên nhân rớt Cache và bản chất kỹ thuật
> 1. **`MODEL_CHANGE` (Đổi mô hình suy luận)**:
>    - *Tín hiệu nhận diện*: Phát hiện dòng `<USER_SETTINGS_CHANGE>` đổi `Model Selection` trong `transcript.jsonl`.
>    - *Bản chất*: Ma trận trọng số $(W_Q, W_K, W_V)$ và cấu trúc lớp của model mới khác hoàn toàn model cũ $\rightarrow$ KV Cache cũ vô hiệu 100%.
> 2. **`TTL_TIMEOUT` (Hết hạn nhàn rỗi ~5 phút)**:
>    - *Tín hiệu nhận diện*: Khoảng cách thời gian giữa hai bước LLM liên tiếp $\Delta t = t_i - t_{i-1} \ge 300\text{s}$.
>    - *Bản chất*: HBM trên cụm TPU đã thu hồi khối KV Cache do hết thời gian sống nhàn rỗi.
> 3. **`SOCKET_ENDPOINT_SWITCH` (Đứt kết nối TCP / Đổi máy chủ biên)**:
>    - *Tín hiệu nhận diện*: Không đổi model, $\Delta t < 300\text{s}$, nhưng cảm biến mạng ghi nhận địa chỉ IP máy chủ Google Edge `:443` thay đổi trong chu kỳ bước đó (`endpoint_switched_in_cycle = True`).
>    - *Bản chất*: Prefix Cache có tính định vị theo cụm/replica (cache affinity). Rớt socket khiến yêu cầu bị điều tuyến sang cụm khác không chứa KV Cache cũ trong HBM.
> 4. **`CONTEXT_TRUNCATION_OR_RESET` (Nén ngữ cảnh / Sửa Prefix)**:
>    - *Tín hiệu nhận diện*: Loại trừ 3 nguyên nhân trên khi đo trực tiếp (live step).
>    - *Bản chất*: Hệ thống tự cắt tỉa/nén ngữ cảnh (compaction) hoặc thay đổi prompt đầu phiên làm gãy điều kiện Exact Prefix Match.

### 4.2. Hiện tượng Context Bloat (Phình ngữ cảnh đột biến)

Ngoài rớt Cache, một tác nhân đốt Fresh Input phổ biến khác là **Context Bloat** (được đánh dấu khi $\Delta C_t = C_t - C_{t-1} \ge 15\,000$ token trong một bước đơn lẻ): ví dụ đọc nguyên một file log/JSON khổng lồ hoặc in output terminal không cắt bớt. Không chỉ tốn $15\text{k}+$ Fresh Input ngay bước đó, khối rác này còn **bám theo toàn bộ các bước sau**, nhân chi phí mỗi khi có bất kỳ lần rớt Cache nào xảy ra về sau.

### 4.3. Mô hình toán học Cắt Lỗ (Giữ Ấm vs Handoff)

Xét một phiên đang có ngữ cảnh $C$ token. Gọi:
- $S_0$: Chi phí Fresh Input nền khi mở phiên mới (system prompt + tool schema + rules, thường khoảng `10k – 20k` token).
- $H$: Kích thước bản tóm tắt chuyển ngữ cảnh sinh bởi [handoff_builder.py](kv_cache_hud/handoff_builder.py) (thường chỉ `~400 – 1.500` token).
- $\Delta$: Lượng Fresh Input tăng thêm cho bước tiếp theo nếu tiếp tục phiên cũ khi Cache còn ấm.

Bài toán ra quyết định có 2 vùng rạch ròi:

> [!tip]+ Luật quyết định tối ưu Quota
> - **Vùng 1 — Khi $\text{TTL} > 0$ (Cache còn ấm)**:
>   - Tiếp tục phiên cũ tốn $\Delta$ Fresh Input (thường `1k – 5k`).
>   - Mở phiên mới tốn $S_0 + H$ Fresh Input (thường `12k – 22k`) và mất luôn ngữ cảnh chi tiết.
>   - Vì $\Delta < S_0 + H$, **hành động tối ưu là giữ ấm phiên trước khi TTL chạm `00:00`**. Đây là lý do [quota_guardian.py](kv_cache_hud/quota_guardian.py) đặt 2 mốc cảnh báo sớm ở `90s` (`INFO`) và `30s` (`WARNING`) cho các phiên có $C \ge 50\text{k}$.
> - **Vùng 2 — Khi $\text{TTL} = 0$ (Cache đã bay hơi) và $C > S_0 + H$**:
>   - Gửi thêm một tin nhắn vào phiên cũ sẽ lập tức trả toàn bộ $C + \Delta$ Fresh Input.
>   - Dùng `Copy Handoff` mở phiên mới chỉ trả $S_0 + H$ Fresh Input, đồng thời đưa ngữ cảnh về mức gọn nhẹ giúp tốc độ phản hồi (TTFB) nhanh hơn hẳn.
>   - Lượng Fresh Input cắt lỗ ròng ngay tại thời điểm chuyển phiên:

$$\text{Saved}_{\text{handoff}} = \max\big(0,\; C - (S_0 + H)\big)$$

---

## 5. Nền Tảng 4 — Lý Thuyết Mạng OS: TCP Keep-Alive, NAT Conntrack & Blackhole

### 5.1. Cơ chế gây "Treo im lặng" (TCP Blackhole / Half-Open Connection)

Một phiên giao tiếp giữa Antigravity (`language_server.exe`) và máy chủ Google sử dụng kết nối TCP/TLS bền vững trên cổng `:443` (HTTP/2 hoặc SSE stream). Trong các lượt suy luận sâu (`Thinking High / XHigh`), kịch bản sau thường xuyên xảy ra:

1. Client gửi xong toàn bộ payload prompt lên Google Edge và nhận gói xác nhận `TCP ACK`.
2. Google TPU bắt đầu suy luận nội bộ kéo dài `60s – 180s`. Trong suốt khoảng này, **không có gói dữ liệu ứng dụng nào chạy qua dây mạng**.
3. Các thiết bị trung gian (Router Wi-Fi gia đình, CGNAT của nhà mạng, hoặc lớp NAT ảo của Hyper-V/WSL2) duy trì bảng trạng thái kết nối (**NAT Conntrack Table**). Để tránh tràn RAM, router thường đặt **Idle Timeout cho phiên TCP khoảng `60s – 120s`**.
4. Khi quá ngưỡng im lặng, router **âm thầm xóa mục NAT** mà không gửi gói `RST` hay `FIN` về máy tính. Windows vẫn hiển thị socket ở trạng thái `ESTABLISHED`, nhưng thực tế đường về đã bị chặn — tạo ra một **Half-Open Connection (TCP Blackhole)**.
5. Khi TPU suy luận xong và đẩy kết quả về, router vứt bỏ gói tin; client chờ đến khi hết timeout ứng dụng rồi báo lỗi mạng hoặc tạo socket mới $\rightarrow$ mất trắng bước suy luận và dễ gây thêm `SOCKET_ENDPOINT_SWITCH`.

### 5.2. Giải pháp ở tầng nhân OS: Hạ `KeepAliveTime` xuống `15s`

Theo chuẩn RFC 1122, Windows TCP/IP stack mặc định đặt tham số `KeepAliveTime` tại Registry:
`HKLM\SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\KeepAliveTime` bằng **`7.200.000 ms` (2 giờ)**. Con số 2 giờ này hoàn toàn vô tác dụng đối với bảng NAT chỉ sống `60s – 120s`.

Module [network_tuner.py](kv_cache_hud/network_tuner.py) can thiệp đúng vào tầng chuẩn của hệ điều hành:
- Đặt `KeepAliveTime = 15000` (`15 giây`) và `KeepAliveInterval = 1000` (`1 giây`).
- Cứ mỗi 15 giây kết nối im lặng, nhân Windows tự phát một gói TCP Keep-Alive 0-byte mang số thứ tự `SEQ - 1`. Máy chủ Google trả về gói `ACK` siêu nhẹ, làm mới bộ đếm thời gian trên mọi router NAT và cầu mạng WSL2 dọc đường đi.

### 5.3. Phân biệt "Đứt mạng cục bộ" vs "TPU đang suy luận thật"

Khi thời gian chờ vượt quá `45s`, hàm `diagnose_network_health()` ([quota_guardian.py](kv_cache_hud/quota_guardian.py#L35-L58)) đọc chỉ số trực tiếp từ tầng kernel để đưa ra chẩn đoán phân nhánh:

> [!info]+ Luật chẩn đoán đường truyền live (`> 45s`)
> - **Báo `NETWORK_STALL_SUSPECTED` (Nghi nghẽn/đứt TCP cục bộ)** khi thỏa bất kỳ điều kiện nào:
>   - Số socket `ESTABLISHED` tới Google `:443` bằng `0` (`estab == 0`), HOẶC
>   - Phát hiện socket treo (`stalled > 0`), HOẶC
>   - Số gói truyền lại tăng đột biến (`retrans_delta >= 5`), HOẶC
>   - Độ trễ vòng làm mượt vượt ngưỡng bất thường (`smoothed_rtt_ms >= 1500 ms`).
>   - *Khuyến nghị*: Hủy bước bị treo và gửi lại sớm trước khi hết TTL 5 phút.
> - **Báo `HEALTHY_TPU_THINKING` (TPU đang suy luận thật)** khi `estab > 0`, không có gói truyền lại bất thường và RTT ổn định:
>   - *Khuyến nghị*: Giữ nguyên kết nối, không hủy ngang để tránh mất lượng token đã tính.

---

## 6. Nền Tảng 5 — Kiến Trúc Quan Sát Thụ Động Không Xâm Lấn (Out-of-Band Sensor Fusion)

Một nguyên tắc thiết kế cốt lõi của [kv_cache_hud](README.md) là **tuyệt đối không dùng Proxy MITM** (tránh phá vỡ TLS pinning, không thêm độ trễ đường truyền) và **không ghi đè vào cơ sở dữ liệu của IDE**.

Thay vào đó, vòng lặp `HudEngine.loop()` trong [server.py](kv_cache_hud/server.py#L510-L532) hợp nhất **3 cảm biến thụ động** ở tần số `10 Hz` (`100 ms`):

> [!abstract]+ 3 Lớp Cảm Biến Độc Lập Trong Backend
> 1. **Cảm biến Nhật ký & Siêu dữ liệu ([transcript_watcher.py](kv_cache_hud/transcript_watcher.py))**:
>    - **Đọc tăng dần (Incremental Tail)**: Mỗi phiên lưu một con trỏ byte `file_offset`. Mỗi chu kỳ quét chỉ gọi `seek(file_offset)` và đọc các dòng kết thúc bằng `\n` mới ghi thêm $\rightarrow$ độ phức tạp thời gian $O(\text{bytes mới})$, đảm bảo RAM nhỏ (`< 80 MB`) ngay cả khi máy có hơn 50 phiên dài.
>    - **Đọc SQLite an toàn với WAL**: Mở `conversation_summaries.db` bằng URI `file:...?mode=ro` để chỉ lấy khóa đọc, không bao giờ gây `database is locked` cho tiến trình `language_server.exe`. Trích xuất thêm `workspace_uris` (giải mã URL thành `project_name`), `parent_conversation_id`, `agent_name`, `nesting_depth` để dựng cây cha–con của Subagent/Swarm.
>    - **Trích xuất tiến độ công việc**: Phân tích `tool_calls` thành chuỗi thao tác đọc được (`Sửa`, `Tạo`, `Đọc`, `Chạy lệnh`, `Gọi tác tử`) và quét có bộ đệm `mtime` các mục checklist `- [x]` / `- [ ]` trong file `.md`.
> 2. **Cảm biến Cây Tiến Trình ([process_watcher.py](kv_cache_hud/process_watcher.py))**:
>    - Tìm các PID của `language_server.exe` và duyệt cây tiến trình con (`powershell.exe`, `cmd.exe`, `python.exe`, `node.exe`...) để xác định thời điểm Agent đang thực thi công cụ cục bộ trên máy người dùng.
> 3. **Cảm biến Nhân Mạng ([net_probe_win.py](kv_cache_hud/net_probe_win.py), [net_probe_wsl.py](kv_cache_hud/net_probe_wsl.py))**:
>    - Lọc các socket TCP cổng `:443` của `language_server.exe` đi tới các dải CIDR của Google ([config.py](kv_cache_hud/config.py#L13-L35)).
>    - Khi chạy quyền Administrator, kích hoạt Windows Extended TCP Statistics (`GetPerTcpConnectionEStats`) để đo chính xác đến từng byte `DataBytesOut`, `DataBytesIn`, `BytesAcked`, `SmoothedRtt` và `PktsRetrans` ở tầng kernel (`FULL_KERNEL_ESTATS`). Ở chế độ `STANDARD USER`, tự hạ cấp an toàn sang theo dõi trạng thái socket + tín hiệu log.
>    - Với môi trường WSL2, đọc thông số trực tiếp từ `ss -tinp` bên trong distro Linux.

---

## 7. Nền Tảng 6 — Máy Trạng Thái Đa Phiên (`StepLifecycleFSM`) & Gom Dữ Liệu Song Song

### 7.1. Vì sao cần Máy Trạng Thái Hữu Hạn (FSM)?

Tệp `transcript.jsonl` có một giới hạn cố hữu: **Antigravity chỉ ghi bản ghi `PLANNER_RESPONSE (DONE)` chứa số token SAU KHI bước suy luận đã hoàn tất**. Trong suốt `10s – 120s` đang chạy, chỉ nhìn vào file log sẽ không biết hệ thống đang kẹt ở đâu.

Lớp `StepLifecycleFSM` trong [step_fsm.py](kv_cache_hud/step_fsm.py) giải bài toán này bằng cách tổng hợp `pending_hint` từ log + cây tiến trình + delta byte mạng thành 5 trạng thái nối tiếp:

```mermaid
stateDiagram-v2
    [*] --> IDLE_COOLING
    IDLE_COOLING --> TOOL_LOCAL: "pending_hint=TOOL_LOCAL hoặc có tiến trình con"
    IDLE_COOLING --> UPLOAD_WAIT_TTFB: "pending_hint=WAITING_TPU hoặc delta_out >= 1024B"
    TOOL_LOCAL --> UPLOAD_WAIT_TTFB: "Tool xong (GENERIC) hoặc bắt đầu đẩy payload"
    UPLOAD_WAIT_TTFB --> TPU_THINKING_STREAM: "delta_in > 320B (vượt bộ lọc HTTP/2 control frame)"
    TPU_THINKING_STREAM --> DISPATCH_COMMIT: "Ghi xong PLANNER_RESPONSE vào transcript.jsonl"
    UPLOAD_WAIT_TTFB --> DISPATCH_COMMIT: "Phản hồi nhanh ghi thẳng vào transcript.jsonl"
    DISPATCH_COMMIT --> TOOL_LOCAL: "Bước vừa chốt có gọi tool_calls mới"
    DISPATCH_COMMIT --> IDLE_COOLING: "Bước vừa chốt kết thúc lượt trả lời"
```

> [!info]+ Kỹ thuật lọc nhiễu giao thức trong FSM
> - **Bộ lọc khung điều khiển HTTP/2 (`CONTROL_FRAME_FILTER_BYTES = 320` bytes)**: Các gói `HTTP/2 PING`, `WINDOW_UPDATE`, `SETTINGS` chỉ nặng vài chục byte. Chỉ khi `delta_in > 320` bytes thì FSM mới chuyển từ `UPLOAD_WAIT_TTFB` sang `TPU_THINKING_STREAM`, giúp đo **TTFB thật** thay vì bị đánh lừa bởi gói điều khiển.
> - **Ghi nhận đo thực tế (`historical = False`)**: Khi `PLANNER_RESPONSE` xuất hiện ở pha cuối, FSM gắn trực tiếp thời gian đo thực tế (`tool_local_s`, `ttfb_s`, `thinking_gen_s`, `tok_per_s`) vào `StepRecord` thay vì dùng hệ số ước lượng thô.

### 7.2. Kiến trúc Đa Phiên Song Song & Cây Subagent

Khi người dùng mở nhiều cửa sổ làm việc song song hoặc gọi Subagent (`DeepCoder`, `research`, `browser`...), một FSM đơn lẻ sẽ bị nhiễu khi nhảy tab. Phiên bản tối ưu giải quyết triệt để qua 3 cơ chế:

1. **Đa trạng thái độc lập (`self.states: Dict[str, ActivePhaseState]`)**: Hàm `StepLifecycleFSM.update_all()` duy trì bộ đếm pha và đồng hồ TTL riêng biệt cho **từng `session_id`**. Chuyển tiêu điểm trên UI không bao giờ xóa mất thời gian đang chạy của các phiên nền.
2. **Canh gác TTL toàn cục (`QuotaGuardian.evaluate_all()`)**: Quét đồng thời toàn bộ các phiên đang giữ Cache ấm, bắn cảnh báo `90s / 30s / 0s` kèm định danh `[Dự án · Phiên]`, đồng thời loại trừ các phiên cũ đã hết hạn từ trước lúc mở HUD (`now - last_touch_ts > ttl + 120s`) để không tạo bão thông báo.
3. **Tổng hợp 3 tầng phạm vi (`Scope Aggregation`)**:
   - **`Đa phiên (Parallel)`**: Gộp toàn bộ token và ghép dòng thời gian các bước LLM của mọi phiên đang chạy/còn ấm (cùng toàn bộ Subagent con qua BFS `get_descendant_ids()`), đảm bảo không bỏ sót bất kỳ token nào trên máy.
   - **`Theo dự án (Workspace)`**: Gom nhóm tất cả phiên thuộc cùng một thư mục dự án.
   - **`Đơn phiên (+Subagent)`**: Phân tích sâu 1 phiên cụ thể với tùy chọn cộng dồn token các tác tử con.

### 7.3. Cơ chế Dọn Lịch Sử 2 Tầng An Toàn Với SQLite WAL

Vì tiến trình Antigravity giữ kết nối ghi WAL trên `conversation_summaries.db`, việc tự chạy lệnh SQL `DELETE` lên DB khi IDE đang mở tiềm ẩn nguy cơ tranh chấp khóa. Do đó, tính năng dọn lịch sử trong [transcript_watcher.py](kv_cache_hud/transcript_watcher.py#L696-L755) tách làm 2 mức an toàn và **luôn khóa bảo vệ mọi phiên đang `RUNNING`**:
- **Mức 1 — `hide` (Mặc định)**: Lưu vào `hidden_session_ids` trong `hud_settings.json`, giải phóng khỏi RAM ngay lập tức, không đụng file gốc của IDE và khôi phục được 1 chạm.
- **Mức 2 — `purge_disk` (Tùy chọn xác nhận)**: Xác thực đường dẫn nghiêm ngặt (`target.parent == brain_dir.resolve()`, chống path traversal), xóa thư mục `brain/<session_id>` của phiên đã nghỉ để giải phóng dung lượng đĩa mà không cần ghi đè SQLite.

---

## 8. Nền Tảng 7 — Cách Kiểm Chứng Hiệu Quả Thật (Không Ảo Giác Số Liệu)

Để đánh giá tool có thực sự tiết kiệm Quota hay không, cần tách bạch rạch ròi giữa **hiệu suất tự nhiên của Antigravity** và **giá trị nhân–quả trực tiếp do HUD mang lại**:

> [!abstract]+ Phân tách chỉ số trong `SavingsTracker` ([quota_guardian.py](kv_cache_hud/quota_guardian.py#L290-L390))
> - **`Cache Read giữ ấm live` (`run_live_cache_tokens`)**: Tổng `cache_read_tokens` đạt được khi HUD mở. Con số này bao gồm cả những lần Antigravity tự hit Cache tự nhiên — nên hiểu là *tổng lượng token đã tận dụng được KV Cache*, không phải 100% do HUD tạo ra.
> - **`Cứu qua Chuông TTL` (`run_guard_rescued_tokens`) — Giá trị thật #1**: Chỉ ghi nhận khi HUD đã phát cảnh báo mốc `90s` hoặc `30s` cho chu kỳ đó, sau đó người dùng kịp tương tác trước `00:00` và bước kế tiếp hit Cache thành công (`consume_cycle_rescue`).
> - **`Cắt lỗ Handoff` (`run_handoff_rescued_tokens`) — Giá trị thật #2**: Chỉ ghi nhận 1 lần cho mỗi chu kỳ đã hết hạn (`ttl <= 0`) khi người dùng bấm `Copy Handoff` để cắt lỗ sang phiên mới gọn nhẹ.

> [!tip]+ 4 Thước đo định lượng kiểm chứng từ log gốc `transcript.jsonl`
> 1. **Giảm số lần rớt `TTL_TIMEOUT`**: Theo dõi mục tổng hợp nguyên nhân rớt Cache trong tab `Dự án & Tiến độ` — nếu số lần rớt do quên quá 5 phút giảm về sát `0` trên các phiên lớn (`> 100k`), chuông TTL đang phát huy tác dụng trực tiếp.
> 2. **Giảm số lần rớt `SOCKET_ENDPOINT_SWITCH`**: Sau khi bật `TCP Keep-Alive 15s`, các lỗi đứt kết nối/rớt cache ở bước suy luận lâu (`> 90s`) giảm rõ rệt.
> 3. **Giảm `Fresh Input trung bình / bước`**: Tính bằng $\frac{\text{total\_fresh\_input}}{\text{llm\_steps}}$ trên các tác vụ có độ phức tạp tương đương. Duy trì tỷ lệ `Cache Read >= 85% - 92%` trên các phiên dài là dấu hiệu hệ thống đang vận hành gần ngưỡng tối ưu vật lý của Prefix Caching.
> 4. **Độ trễ trung bình `HIT` vs `MISS`**: So sánh trực tiếp `HIT TB` và `MISS TB` trên thanh *Độ trễ phản hồi* để thấy rõ mỗi cú rớt Cache không chỉ tốn thêm Quota mà còn kéo dài thời gian Prefill.

---

## 9. Kiến Trúc Phòng Vệ Chủ Động v3.0 — KenShield Defender & Swarm Shield

Từ phiên bản v3.0, hệ thống chuyển từ quan sát thụ động sang **phòng vệ vòng kín tại điểm chạm công cụ và phiên làm việc**, vận hành song song qua cả Web HUD (`server.py`) lẫn Antigravity Plugin (`mcp_server.py` + `hook_gate.py`).

### 9.1. Giao tiếp Không Cổng (`Zero-Port File IPC`) & MCP App Side Pane

```mermaid
flowchart TD
    IDE["Antigravity IDE (Chat & Tool Lifecycle)"]
    HOOK["hook_gate.py (6 Hook Events)"]
    IPC["hook_ipc.py (Sharded per-conv JSON + hud_snapshot.json)"]
    MCP["mcp_server.py (stdio MCP + 4 Tools)"]
    UI["ui_mcp/dist/app.html (Single-file esbuild Side Pane)"]

    IDE -- "Pre/Post Events" --> HOOK
    HOOK <-- "Atomic Read/Write" --> IPC
    IDE <-- "JSON-RPC stdio" --> MCP
    IPC --> MCP
    MCP --> UI
```

- **Zero-Port File IPC ([hook_ipc.py](kv_cache_hud/hook_ipc.py)):** Mọi trạng thái theo từng `conversationId` (bộ đếm đọc lặp, turn budget, circuit breaker Cold-Cache, trạng thái swarm topology) được lưu phân mảnh theo từng shard JSON với cơ chế ghi nguyên tử (`_write_json_atomic`), tránh tranh chấp ghi khi nhiều tiến trình chạy song song và không phụ thuộc vào cổng HTTP `3380`.
- **MCP App Side Pane ([mcp_server.py](kv_cache_hud/mcp_server.py) & [entry.js](ui_mcp/entry.js)):** Giao diện 6 Tab được `esbuild` ([build.mjs](ui_mcp/build.mjs)) đóng gói thành một tệp HTML duy nhất (`ui_mcp/dist/app.html`) nhúng inline CSS, JS và logo để render trực tiếp trong Antigravity Side Pane/Sidebar, ánh xạ các route `/api/*` sang `hud_poll_state`, `hud_control`, `hud_handoff` và `hud_preflight`.

### 9.2. Chuỗi Phòng Vệ Đa Tầng (`Defense-in-Depth Pipeline`)

> [!abstract]+ 6 Lớp Khiên Kiểm Soát Token Trong Chu Trình Agent
> - **`SessionStart` — Static Repo Skeleton (`ast_reader.py`):** Tiêm bản đồ cấu trúc mã nguồn tĩnh một lần đầu phiên (bỏ qua `.git`, `node_modules`, `__pycache__`, `dist`, `build`) để giảm số bước dò tìm thư mục thừa.
> - **`PreInvocation` — Cold-Cache, DLP & Pre-Swarm (`preflight_filter.py`, `hook_gate.py`):** Quét và che bí mật/injection; chặn tin nhắn ngắn gửi vào phiên nặng (`>= 80k` tok) khi `TTL == 00:00` (mỗi prompt chặn tối đa 1 lần, vượt qua bằng `!go`); nhắc Handoff trước khi kích hoạt `/swarm` trên phiên nặng.
> - **`PreToolUse` — Diet & Intercept (`cmd_filter.py`, `ast_reader.py`, `hook_gate.py`):**
>   - `Bloat Shield` & `Duplicate-Read Guard`: Giới hạn kích thước/dòng đọc file lớn (khuyến nghị `code_outline`/`read_symbol`) và chặn đọc lại cùng tệp chưa đổi trong cửa sổ thời gian (tự xóa dấu khi có `edit_file`/`write_file`).
>   - `Output Diet` (`cmd_filter.py`): Bọc lệnh ồn (`pytest`, `npm`, `cargo`, `pio`, ...) để lọc ANSI/thanh tiến trình, nén dòng lặp và giữ nguyên đoạn lỗi + mã thoát.
>   - `Task Spend Cap` & `Doom-Loop Breaker`: Phanh khi một lượt vượt ngưỡng tool call / Fresh token (tự động miễn trừ cho `/goal`) hoặc lặp lỗi liên tiếp.
> - **`PostToolUse` & `PostInvocation`:** Cập nhật read-cache, ghi nhận token tiết kiệm vào `analytics.py` và chèn tóm tắt 0-token khi có sự kiện rớt cache/bloat.
> - **`Stop` — Verification Gate:** Nhắc kiểm chứng test/build tối thiểu sau khi sửa mã nguồn (tùy chọn `strict` ép chạy tiếp tối đa 1 lần nếu chưa có bằng chứng kiểm thử) và đặt lại ngân sách lượt.

### 9.3. Kiến Trúc `Swarm Shield` Cho Phiên Đa Tác Tử (`/swarm`, Subagents)

Để tránh lỗi cắt ngang phiên tự trị hoặc ngắt nhầm khi TPU đang suy luận sâu ở chế độ đa tác tử, hệ thống áp dụng 4 nguyên tắc bảo vệ đồng thời:
1. **Nhận diện Topology Coordinator / Worker:** Theo dõi cấu trúc cha–con từ log và sự kiện swarm để phân biệt phiên điều phối (`coordinator`) với các `worker` chạy song song.
2. **Miễn trừ suy luận dài giữa lượt (`Mid-Turn Long Thinking`):** Chỉ áp dụng phanh ở lượt người dùng mới (`_is_fresh_user_turn`), tuyệt đối không cắt ngang giữa chừng khi TPU đang stream hoặc chờ kết quả subagent.
3. **Cô lập shard đồng thời:** Tách trạng thái theo `conversationId` và ghi nguyên tử giúp nhiều worker (đã kiểm thử tới 8 worker chạy đồng thời) cập nhật độc lập mà không mất dữ liệu (`zero lost updates`).
4. **Hạ nhiễu cảnh báo trong `QuotaGuardian`:** Tự động kìm cảnh báo TTL gây nhiễu đối với tiến trình TPU worker thuộc swarm đang hoạt động (`active_swarm`) và tự khôi phục theo dõi ngay khi phiên chuyển sang trạng thái nghỉ (`idle`).
