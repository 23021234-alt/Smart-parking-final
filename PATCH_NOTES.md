# Smart Parking – Bản sửa đối chiếu UID vé tháng tại IN và ngưỡng OCR OUT 70%

## Hành vi sau sửa

### 1. Thẻ tháng dùng cho xe khác tại cổng IN
- Không đổi trình tự mở barie IN: RFID hợp lệ và các điều kiện hiện có vẫn cho phép mở barie trước khi OCR để camera chụp được biển số.
- Sau khi OCR, Backend lấy vé tháng ACTIVE theo UID và so sánh biển số OCR IN với `monthly_passes.plate_norm` (hoặc chuẩn hóa `plate`).
- Nếu UID không có vé tháng ACTIVE: giữ luồng khách thường.
- Nếu UID có vé tháng và biển số khớp: phiên được ghi `customer_type='MONTHLY'`, liên kết `monthly_pass_id`.
- Nếu UID có vé tháng nhưng biển số khác, biển đăng ký thiếu hoặc OCR IN không đọc được: lượt vào vẫn được ghi nhận vì barrier đã mở, nhưng phiên được ghi là `GUEST`, `monthly_pass_id=NULL`; không cấp quyền lợi vé tháng. Backend tạo cảnh báo WARN, ghi audit log, đưa nội dung cảnh báo vào `parking_sessions.notes` và `gate_turns.decision_reason`, đồng thời phát SSE để Admin/Staff cập nhật.

### 2. Ngưỡng OCR OUT
- Tạo setting riêng `ocr_out_confidence_threshold`, mặc định `0.70`.
- Admin > Cấu hình hiển thị trường “Ngưỡng tin cậy OCR OUT (%)”, mặc định 70%.
- OUT yêu cầu confidence >= 70%, ảnh được lưu, OCR đọc được và biển số OUT sau chuẩn hóa phải khớp biển số IN. Với vé tháng, biển OUT còn phải khớp biển số đã đăng ký vé tháng.
- 69% hoặc OCR rỗng: PENDING_REVIEW, không tạo thanh toán tự động, không mở barrier, không đóng phiên.
- 70% nhưng biển số sai: PENDING_REVIEW, không mở barrier.
- 70% và biển số khớp: tiếp tục quy trình hiện tại (khách thường thấy thanh toán; vé tháng hợp lệ được miễn phí theo chính sách hiện tại).
- `grant_exit_and_open_out()` cũng dùng ngưỡng OUT 70% và xác thực lượt OUT mới nhất trước khi mở barrier sau thanh toán/retry.

## File cần thay
Giải nén ZIP vào thư mục gốc `smart_parking_app`, cho phép ghi đè:
- `app/parking_service.py`
- `app/db.py`
- `app/main.py`
- `app/static/admin.html`
- `tests/test_exit_plate_guard.py`

Các file khác giữ nguyên.

## Áp dụng
1. Dừng Uvicorn bằng Ctrl+C.
2. Sao lưu các file nêu trên.
3. Giải nén ZIP vào thư mục gốc `smart_parking_app`.
4. Chạy `python -m py_compile app/parking_service.py app/db.py app/main.py`.
5. Chạy `python -m pytest -q`.
6. Khởi động lại `python -m uvicorn app.main:app --host 127.0.0.1 --port 8000`.
7. Nếu dùng ngrok, giữ nguyên tunnel và URL public như trước; không cần thay firmware ESP32.

## Kiểm thử
- `python -m py_compile`: PASS.
- `python -m pytest -q`: 15 passed.
- Bao gồm UID vé tháng xe A dùng cho xe B: barrier IN vẫn mở, cảnh báo được tạo, phiên không hưởng MONTHLY.
- UID và biển số vé tháng khớp: vẫn được áp dụng MONTHLY.
- OCR IN không đọc được: không tự động cấp MONTHLY.
- OUT 69%: bị chặn tự động.
- OUT 70% + biển khớp: tiếp tục thanh toán.
- OUT 70% + biển sai: bị chặn.
- Kiểm tra mở barrier lần cuối sau thanh toán với ngưỡng 70%.

## Lưu ý
Bộ kiểm thử chạy trên SQLite và ESP32 simulator. Cần thử thực tế với camera IN/OUT, thẻ RFID và servo trước khi đưa vào vận hành thật.
