# Smart Parking

Ứng dụng web cho mô hình bãi xe 6 vị trí. Staff và Admin dùng chung phiên gửi xe, thanh toán, ô đỗ, thẻ RFID, cấu hình và nhật ký. Giao diện dựa trên hai HTML Smart Parking trong dự án. Dữ liệu do máy chủ lưu và cập nhật giữa các trình duyệt qua WebSocket.

## Chạy trên Windows

1. Giải nén toàn bộ ZIP vào một thư mục. Mở PowerShell tại thư mục đó.
2. Khởi động ứng dụng bằng lệnh PowerShell:

   `.\start.cmd`

   Nếu Python chưa có các thư viện, dùng Python 3.11 và chạy hai lệnh PowerShell sau:

   ```powershell
   python -m pip install -r requirements.txt
   .\start.cmd
   ```

3. Khi terminal hiện địa chỉ máy chủ, mở [http://127.0.0.1:8765](http://127.0.0.1:8765). Giữ terminal mở khi dùng ứng dụng.
4. Mở cửa sổ ẩn danh để thử hai tài khoản đồng thời. Khi dùng chung một hồ sơ trình duyệt, các tab dùng chung cookie đăng nhập.

| Vai trò | Tài khoản mô phỏng | Mật khẩu mô phỏng |
| --- | --- | --- |
| Admin | admin | AdminDemo2026! |
| Staff | staff01 | StaffDemo2026! |

Các mật khẩu trên dành cho bản demo chạy cục bộ. Admin có thể vào màn Staff qua nút trên cùng, hoặc tạo tài khoản Staff khác. Nếu cần cấu hình mật khẩu Admin riêng, đặt biến môi trường trước lần khởi tạo cơ sở dữ liệu.

## Thử một lượt vào và ra

1. Đăng nhập Staff. Chọn **Mô phỏng lượt xe → IN**. Nhập biển số **29B-456.78** và RFID **04:72:AB:10**. Giữ OCR ở 97%. Kỳ vọng xe xuất hiện trong một ô trống và Admin thấy cùng dữ liệu.
2. Chọn **Thanh toán lượt ra**. Chọn phiên **29B-456.78** rồi nhập lại biển số và UID quan sát được. Ứng dụng lập phí theo bảng giá cho phiên này.
3. Xác nhận tiền mặt hoặc mở màn hình QR và chọn **Xác nhận thanh toán mô phỏng**. Với QR, quay lại Staff và chọn **Kiểm tra thanh toán QR**. Mã QR chứa đường dẫn tới màn hình mô phỏng, không chuyển tiền. Với URL mặc định, hãy mở màn hình QR trên cùng máy tính.
4. Chọn **Xác nhận lượt ra** khi xe mô phỏng đã qua. Kỳ vọng ô đỗ trả về trống, lịch sử có giờ ra và mục doanh thu đã thu chỉ ghi phí một lần.
5. Các nút barrier thủ công thay đổi trạng thái mô phỏng. Khi được nhắc, nhập lý do thao tác. Nút tạm dừng AUTO chặn ghi nhận lượt vào và lượt ra tự động. Staff có thể xóa phần hiển thị nhật ký gần đây, và Admin vẫn xem được lịch sử thao tác.

## Admin

- Tổng quan, xe đang gửi, lịch sử, biểu đồ 7 ngày, doanh thu và thống kê tính theo dữ liệu hệ thống.
- Tra cứu theo biển số, UID và trạng thái. CSV UTF-8 xuất các dòng đang khớp bộ lọc.
- Đăng ký, sửa, khóa và mở khóa RFID. Hỗ trợ thẻ tháng có hạn sử dụng. Trạng thái thẻ tách riêng với xác nhận đã thu phí.
- Tạo hoặc khóa Staff và đặt lại mật khẩu. Khóa tài khoản hoặc đổi mật khẩu thu hồi các phiên đăng nhập của tài khoản đó.
- Theo dõi thiết bị mô phỏng, cảnh báo, xác nhận đã xem và nhật ký thao tác.
- Lưu phí 2 giờ đầu, giờ tiếp theo, trần phí mỗi chu kỳ 24 giờ, AUTO/MANUAL và ngưỡng OCR. Một phần giờ tính thành một giờ. Bảng giá mới áp dụng cho giao dịch lập sau thời điểm lưu.

## Cấu hình lưu trữ

| Biến môi trường | Giá trị mặc định hoặc ý nghĩa |
| --- | --- |
| PARK_DB | data/parking.sqlite3, tạo trong thư mục ứng dụng |
| PARK_DATABASE_URL | DSN PostgreSQL tùy chọn. Dùng một cơ sở dữ liệu riêng và cài psycopg. |
| PARK_PORT | 8765 |
| PARK_BIND | 127.0.0.1 |
| PARK_ALLOWED_HOSTS | 127.0.0.1,localhost |
| PARK_SECURE_COOKIE | Đặt 1 khi chạy sau HTTPS |
| PARK_DEMO | 1 để tạo dữ liệu mẫu. Giá trị 0 cần cơ sở dữ liệu riêng và mật khẩu Admin trong PARK_ADMIN_PASSWORD. |
| PARK_ADMIN_PASSWORD | Mật khẩu Admin lúc tạo cơ sở dữ liệu lần đầu |
| PARK_STAFF_PASSWORD | Mật khẩu Staff mẫu lúc tạo cơ sở dữ liệu lần đầu |

SQLite là cấu hình chạy thử. Cài từ requirements.txt để chạy ứng dụng qua FastAPI và dùng tùy chọn PostgreSQL. Nếu máy đã có Starlette, Uvicorn và wsproto, ứng dụng cũng chạy trực tiếp qua Starlette. OpenCV dùng để tạo hình mã QR. Khi chưa cài OpenCV, màn thanh toán mô phỏng vẫn mở được bằng đường dẫn.

## Ranh giới tích hợp mô hình

Hai làn hiển thị camera và OCR mô phỏng. Dữ liệu theo dõi ESP32, cảm biến và barrier là trạng thái mô phỏng. Firmware ESP32, broker MQTT, webcam và script nhận diện hai camera cần được tích hợp với phần mềm sau khi có các thành phần chạy thực tế. Phiên bản này không phát lệnh đóng mở đến thiết bị vật lý.

Khi tích hợp, logic nghiệp vụ vẫn cần đối chiếu biển số và RFID, trạng thái phí và phản hồi liên động phần cứng độc lập. Giữ checkpoint nhận diện, OCR và quy trình đánh giá theo tài liệu dự án. Giao diện hiện dùng HTML/CSS và JavaScript của bố cục demo. Không cần cài Node.js để chạy ứng dụng.

