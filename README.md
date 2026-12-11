# Smart Parking 6 Chỗ — Ứng dụng Bãi đỗ xe Thông minh (Offline-First)

Hệ thống quản lý bãi đỗ xe thông minh mô hình 6 chỗ (`P01`–`P06`) với 2 làn độc lập **IN** (vào) và **OUT** (ra), thiết kế theo kiến trúc **offline-first** (vận hành liên tục tại bãi ngay cả khi mất kết nối Internet).

---

## 1. Tổng quan kiến trúc Offline-First

Hệ thống đặt toàn bộ máy chủ điều khiển, nhận diện biển số và cơ sở dữ liệu ngay trên máy tính tại bãi:

| Thành phần | Công nghệ / Module | Vai trò |
|---|---|---|
| **Web Backend & API** | **Starlette + Uvicorn** (`app/main.py`, `app/parking_service.py`) | Điều phối máy trạng thái 2 làn `IN`/`OUT` độc lập (khóa theo từng làn), xác thực token (`app/auth.py`), đẩy cập nhật thời gian thực qua SSE (`/api/events`). |
| **Cơ sở dữ liệu cục bộ** | **SQLite (WAL mode)** (`app/db.py`, `data/parking.db`) | Lưu trữ phiên gửi xe (`parking_sessions`), lượt xử lý cổng (`gate_turns`), trạng thái 6 ô (`parking_slots`), danh sách thẻ RFID (`rfid_cards`), tài khoản (`users`), cảnh báo (`alerts`), nhật ký (`audit_logs`) và cấu hình (`settings`). |
| **Nhận diện biển số (ALPR)** | **YOLO `best.pt` + Pillow** (`app/alpr.py`, `data/captures/`) | Chạy mô hình `best.pt` cục bộ tại máy trạm; lưu ảnh toàn cảnh (`<turn_id>_full.png`) và ảnh cắt biển số (`<turn_id>_crop.png`) gắn mã lượt `turn_id` để tránh ghi đè khi 2 cổng hoạt động đồng thời. Tự động sinh ảnh mô phỏng trực quan khi chưa có webcam vật lý. |
| **Giao tiếp phần cứng** | **ESP32 DevKit V1 qua UART 115200 baud** (`app/hardware.py`, `firmware/esp32_smart_parking.ino`) | Đọc 8 cảm biến IR (6 ô đỗ + 2 cổng), 2 đầu đọc RFID RC522, điều khiển 2 servo SG90. Có chế độ mô phỏng tích hợp khi chưa cắm bo ESP32 (`SERIAL_PORT` trống). |
| **Giao diện vận hành** | HTML/JS thuần (`app/static/`) | Trang đăng nhập (`/`), màn hình Nhân viên trực (`/staff`) và bảng điều khiển Quản trị viên (`/admin`). |

---

## 2. Hướng dẫn chạy nhanh

### Yêu cầu môi trường
- Python **3.10+** (khuyến nghị Python 3.11)
- Cài đặt toàn bộ thư viện cần thiết:
  ```bash
  pip install -r requirements.txt
  ```
- Đặt file trọng số YOLO `best.pt` tại thư mục gốc `best.pt` (đã đi kèm sẵn hoặc truyền qua biến môi trường `SP_MODEL_PATH`).

### Khởi chạy hệ thống (3 chế độ)

1. **Chế độ Ứng dụng Desktop (PyQt6 + giao diện độc lập):**
   Chạy file `start_app.bat` hoặc lệnh:
   ```bash
   python desktop_app.py
   ```
2. **Chế độ Web Local (truy cập qua trình duyệt hoặc mạng LAN):**
   Chạy file `start_server.bat` hoặc lệnh:
   ```bash
   python run_server.py
   ```
   Sau khi khởi động, truy cập:
   - **Đăng nhập:** `http://localhost:8000`
   - **Giao diện Nhân viên (Staff):** `http://localhost:8000/staff`
   - **Giao diện Quản trị (Admin):** `http://localhost:8000/admin`
3. **Chế độ Web Public qua ngrok (chia sẻ truy cập & quét QR từ điện thoại):**
   - Bước 1: Chạy `start_server.bat` (hoặc `python run_server.py`) ở cửa sổ 1.
   - Bước 2: Chạy `start_ngrok.bat` (hoặc `ngrok http 8000`) ở cửa sổ 2 và dùng URL HTTPS `https://...ngrok-free.app` do ngrok cấp.
   - **Lưu ý an toàn khi public:** Đổi mật khẩu mặc định của `admin` / `staff01` trước khi chia sẻ URL; không commit thư mục `data/` lên GitHub.

### Biến môi trường tùy chọn
| Biến | Mặc định | Ý nghĩa |
|---|---|---|
| `SERIAL_PORT` | *(rỗng — chế độ mô phỏng)* | Cổng COM/UART nối tới ESP32 DevKit V1 (ví dụ `COM3` trên Windows hoặc `/dev/ttyUSB0` trên Linux). |
| `SP_DB_PATH` | `data/parking.db` | Đường dẫn file cơ sở dữ liệu SQLite. |
| `SP_CAPTURES_DIR` | `data/captures` | Thư mục lưu ảnh chụp toàn cảnh và ảnh cắt biển số. |
| `SP_MODEL_PATH` | `best.pt` | Đường dẫn file trọng số nhận diện biển số. |

---

## 3. Tài khoản mặc định & Thẻ RFID mẫu

Dữ liệu mặc định được khởi tạo tự động trong `app/db.py` khi chạy lần đầu:

### Tài khoản mặc định
| Tên đăng nhập | Mật khẩu | Vai trò | Trạng thái |
|---|---|---|---|
| `admin` | `admin123` | `admin` (Quản trị viên) | Hoạt động |
| `staff01` | `staff123` | `staff` (Nhân viên trực) | Hoạt động |
| `staff02` | `staff123` | `staff` (Nhân viên trực) | Tạm khóa (`is_active = 0`) |

### Danh sách thẻ RFID mẫu (`DEFAULT_CARDS`)
| UID thẻ | Biển số gợi ý | Loại thẻ | Trạng thái |
|---|---|---|---|
| `04:A3:B2:11` | `30A-123.45` | Khách thường | `ACTIVE` |
| `04:72:AB:10` | `29B-456.78` | Khách thường | `ACTIVE` |
| `04:2D:83:9F` | `30G-321.45` | Khách tháng | `ACTIVE` |
| `04:C1:D4:20` | `30F-789.12` | Khách thường | `ACTIVE` |
| `04:11:22:33` | `29C-888.66` | Khách thường | `ACTIVE` |
| `04:44:55:66` | `30H-111.22` | Khách thường | `ACTIVE` |
| `04:77:88:99` | `30K-333.44` | Khách tháng | `ACTIVE` |
| `04:AA:BB:CC` | `30M-555.66` | Khách thường | `ACTIVE` |
| `04:XX:00:99` | `—` | Chưa xác minh | `LOCKED` |

---

## 4. Phần cứng ESP32 DevKit V1: Bảng chân GPIO & Giao thức UART

Firmware nằm tại [`firmware/esp32_smart_parking/esp32_smart_parking.ino`](firmware/esp32_smart_parking/esp32_smart_parking.ino) dành cho phương án cơ sở **1 bo ESP32 DevKit V1** (**không cần cài thêm thư viện ngoài**, chỉ dùng `<Arduino.h>` và `<SPI.h>` có sẵn trong ESP32 Arduino Core).

### Bảng chân GPIO gợi ý
| Nhóm thiết bị | Tín hiệu / Định danh | GPIO ESP32 | Ghi chú |
|---|---|---|---|
| **SPI dùng chung (2× RC522)** | `SCK` | `GPIO 18` | VSPI Clock |
| | `MISO` | `GPIO 19` | VSPI MISO |
| | `MOSI` | `GPIO 23` | VSPI MOSI |
| **RFID RC522 Cổng IN** | `SDA (SS)` | `GPIO 5` | Chip Select riêng cho đầu đọc `IN` |
| | `RST` | `GPIO 21` | Reset riêng cho đầu đọc `IN` |
| **RFID RC522 Cổng OUT** | `SDA (SS)` | `GPIO 17` | Chip Select riêng cho đầu đọc `OUT` |
| | `RST` | `GPIO 22` | Reset riêng cho đầu đọc `OUT` |
| **Servo Barie SG90** | `SERVO_IN` | `GPIO 13` | PWM 50Hz (`0°` đóng ↔ `90°` mở) |
| | `SERVO_OUT` | `GPIO 14` | PWM 50Hz (`0°` đóng ↔ `90°` mở) |
| **IR Cổng** | `IR_GATE_IN` | `GPIO 32` | Debounce 400ms, active-low |
| | `IR_GATE_OUT` | `GPIO 33` | Debounce 400ms, active-low |
| **IR Ô đỗ (`P01`–`P06`)** | `IR_SLOT_P01` | `GPIO 25` | Debounce 400ms |
| | `IR_SLOT_P02` | `GPIO 26` | Debounce 400ms |
| | `IR_SLOT_P03` | `GPIO 27` | Debounce 400ms |
| | `IR_SLOT_P04` | `GPIO 16` | Debounce 400ms |
| | `IR_SLOT_P05` | `GPIO 4` | Debounce 400ms |
| | `IR_SLOT_P06` | `GPIO 34` | Input-only (không có pull-up nội; dùng với module IR có LM393/kéo lên ngoài) |

> **Lưu ý phần cứng:**
> - RC522 dùng nguồn **3.3V** (không cấp 5V vào VCC của RC522).
> - Hai servo SG90 nên cấp nguồn **5V** riêng đủ dòng và **nối chung GND** với ESP32 để tránh sụt áp gây reset bo mạch.

### Giao thức UART JSON-Lines (`115200 baud`, `\n` kết thúc mỗi dòng)

#### Chiều lên: ESP32 → PC
1. **Snapshot 6 ô khi khởi động / kết nối lại (`SLOT_SNAPSHOT`)**:
   ```json
   {"event":"SLOT_SNAPSHOT","source":"esp32","slots":{"P01":"EMPTY","P02":"EMPTY","P03":"OCCUPIED","P04":"EMPTY","P05":"EMPTY","P06":"EMPTY"},"gate_ir":{"IN":false,"OUT":false},"barriers":{"IN":"CLOSED","OUT":"CLOSED"},"ts_ms":210}
   ```
2. **Sự kiện IR cổng (`GATE_IR`)** — chỉ phát sau khi ổn định qua bộ lọc debounce 400ms:
   ```json
   {"event":"GATE_IR","source":"esp32","lane":"IN","detected":true,"state":"DETECTED","ts_ms":12450}
   ```
3. **Sự kiện IR ô đỗ (`SLOT_IR`)** — chỉ phát sau khi ổn định qua bộ lọc debounce 400ms:
   ```json
   {"event":"SLOT_IR","source":"esp32","slot_id":"P03","occupied":true,"status":"OCCUPIED","ts_ms":18900}
   ```
4. **Sự kiện quẹt thẻ RFID (`RFID`)** — kèm chống lặp 1500ms trên cùng đầu đọc:
   ```json
   {"event":"RFID","source":"esp32","lane":"IN","uid":"04:A3:B2:11","ts_ms":13120}
   ```
5. **Nhịp tim thiết bị (`HEARTBEAT`)** — gửi định kỳ mỗi 5 giây:
   ```json
   {"event":"HEARTBEAT","source":"esp32","uptime_ms":20000,"barriers":{"IN":"CLOSED","OUT":"CLOSED"},"gate_ir":{"IN":false,"OUT":false},"slots_occupied":1}
   ```
6. **Xác nhận lệnh barie (`BARRIER_ACK`)**:
   ```json
   {"event":"BARRIER_ACK","source":"esp32","lane":"IN","action":"OPEN","angle":90,"ok":true,"turn_id":"T_IN_20261210_001","ts_ms":13200}
   ```

#### Chiều xuống: PC → ESP32
1. **Điều khiển barie (`BARRIER`)**:
   ```json
   {"cmd":"BARRIER","lane":"IN","action":"OPEN","angle":90}
   ```
   - `lane`: `"IN"` hoặc `"OUT"`
   - `action`: `"OPEN"` (`angle: 90`) hoặc `"CLOSE"` (`angle: 0`)
   - Có thể kèm `"turn_id"` và `"ts"` (firmware tự đọc `turn_id` để gắn lại vào `BARRIER_ACK`).
2. **Yêu cầu đồng bộ trạng thái 6 ô (`SNAPSHOT`)**:
   ```json
   {"cmd":"SNAPSHOT"}
   ```

*(Hệ thống đã tích hợp sẵn toàn bộ bộ máy chủ, giao diện Desktop PyQt6, Web Local/ngrok và firmware ESP32 trong một cấu trúc gọn nhẹ sẵn sàng triển khai.)*
