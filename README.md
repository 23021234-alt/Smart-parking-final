# Smart Parking · Bãi đỗ xe thông minh 6 chỗ

Ứng dụng quản lý bãi xe mô hình với sáu vị trí P01–P06 và hai làn IN/OUT. Máy tính tại bãi chạy máy chủ Starlette, lưu phiên gửi xe trong SQLite và kết nối ESP32 qua UART. Nhân viên dùng giao diện web để theo dõi từng lượt xe. Quản trị viên quản lý người dùng, thẻ, vé tháng và cấu hình bãi.

## Chạy thử trên Windows

Từ thư mục chứa `run_server.py`, mở PowerShell. Các lệnh dưới đây dùng Python 3.11 và chạy ở chế độ mô phỏng để có thể thử ứng dụng khi chưa nối ESP32 hoặc camera.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:SP_SIM_ONLY = "1"
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Mở [trang đăng nhập](http://127.0.0.1:8000). Khi tạo cơ sở dữ liệu mới, ứng dụng khởi tạo hai tài khoản demo đang hoạt động.

| Vai trò | Tên đăng nhập | Mật khẩu ban đầu | Giao diện |
|---|---|---|---|
| Quản trị viên | `admin` | `admin123` | `/admin` |
| Nhân viên | `staff01` | `staff123` | `/staff` |

Dùng tài khoản demo trên máy cục bộ. Đổi mật khẩu trước khi mở dịch vụ cho người khác truy cập. Để dùng giao diện desktop trên Windows, dừng máy chủ đang chạy bằng Ctrl+C, rồi chạy `.\.venv\Scripts\python.exe desktop_app.py`. Một số tệp khởi động `.bat` trong gói gốc chứa đường dẫn Python riêng của máy phát triển.

## Luồng xe vào và ra

- **Làn IN** đọc thẻ RFID và ghi nhận biển số của lượt vào. Hệ thống đối chiếu UID cùng biển số đăng ký khi xác định quyền lợi vé tháng.
- **Làn OUT** so sánh biển số nhận diện với phiên đang mở. Ngưỡng tin cậy OCR mặc định là 70%. Khi thiếu bằng chứng hoặc biển số không khớp, hệ thống chuyển lượt xe sang trạng thái chờ nhân viên kiểm tra.
- **Thanh toán** hỗ trợ quy trình QR sandbox để thử luồng thu phí và đăng ký vé tháng. Xác nhận sandbox là giao dịch mô phỏng.

## Kết nối thiết bị thật

Firmware [esp32_smart_parking.ino](firmware/esp32_smart_parking/esp32_smart_parking.ino) dành cho ESP32 DevKit. PC trao đổi với ESP32 qua UART ở 115200 baud. Hai đầu đọc RC522 dùng SPI theo cấu hình trong sketch. Camera IN/OUT được ứng dụng trên PC mở bằng OpenCV.

Đặt trọng số nhận diện tương thích tại `best.pt` ở gốc dự án hoặc chỉ định đường dẫn bằng `SP_MODEL_PATH`. Trọng số, ảnh chụp và dữ liệu vận hành được quản lý riêng. Ví dụ với ESP32 tại COM3 và camera ở chỉ số 0, 2:

```powershell
Remove-Item Env:SP_SIM_ONLY -ErrorAction SilentlyContinue
$env:SERIAL_PORT = "COM3"
$env:CAM_IN_INDEX = "0"
$env:CAM_OUT_INDEX = "2"
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

| Biến môi trường | Công dụng |
|---|---|
| `SP_SIM_ONLY` | Đặt bằng `1` để chạy mô phỏng thiết bị. |
| `SERIAL_PORT` | Chọn cổng nối ESP32. |
| `CAM_IN_INDEX`, `CAM_OUT_INDEX` | Chọn camera làn vào và ra. |
| `SP_MODEL_PATH` | Vị trí tệp trọng số YOLO, mặc định `best.pt`. |
| `SP_DB_PATH` | Vị trí SQLite, mặc định `data/parking.db`. |
| `SP_CAPTURES_DIR` | Thư mục ảnh lượt xe, mặc định `data/captures/`. |

## Cấu trúc mã nguồn

| Đường dẫn | Nội dung |
|---|---|
| `app/main.py`, `app/static/` | API, giao diện đăng nhập, nhân viên và quản trị. |
| `app/parking_service.py`, `app/payment_service.py` | Xử lý lượt xe, vé tháng và thanh toán. |
| `app/camera.py`, `app/alpr.py`, `app/hardware.py` | Thu hình, nhận diện biển số và giao tiếp với ESP32. |
| `app/db.py`, `app/auth.py` | Khởi tạo cơ sở dữ liệu và xác thực. |
| `firmware/` | Sketch Arduino của bộ điều khiển bãi xe. |
| `tests/` | Kiểm thử quy trình vào/ra, đối chiếu biển số và thanh toán. |
| `app/web/` | Bản ứng dụng đi kèm trong ZIP, có mã nguồn và README riêng. Các lệnh trên dùng bản ở gốc repo. |

## Kiểm thử

```powershell
$env:SP_SIM_ONLY = "1"
.\.venv\Scripts\python.exe -m pytest -q
```

Các bài kiểm thử dùng dữ liệu thử và thiết bị mô phỏng. Để nghiệm thu phần cứng, kiểm tra thêm hai camera, thẻ RFID, cảm biến vị trí và hành trình barie tại mô hình.

Trên bản công khai, lần chạy kiểm thử ngày 11/12/2026 đạt 39/42 bài. Bài kiểm thử suy luận thật yêu cầu tệp `best.pt` tại gốc repo. Trong hai bài thanh toán còn lại, một bài kỳ vọng thu phí lượt xe mua vé tháng sau khi vào bãi, nhưng ứng dụng trả về `AUTO_APPROVED`. Bài kia kỳ vọng HTTP 403 cho thao tác miễn phí thủ công của nhân viên, nhưng ứng dụng trả về HTTP 404.
