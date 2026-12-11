# Smart Parking — Patch thanh toán Sandbox và vé tháng

## Các file thay thế

Chép đè đúng các file sau trong thư mục dự án hiện tại:

- `app/main.py`
- `app/payment_service.py`
- `app/parking_service.py`
- `app/static/staff.html`
- `app/static/sandbox_pay.html`

Không thay `app/db.py`, firmware, OCR, `best.pt`, dữ liệu SQLite hoặc cấu hình camera.

## Thay đổi

1. Sandbox confirmation chỉ cần POST; giao diện dùng transaction trả về trong POST, không gọi GET lần hai.
2. Các thao tác payment/monthly-pass đồng bộ được chạy qua Starlette threadpool để không chặn event loop.
3. URL Sandbox tôn trọng `X-Forwarded-Host` và `X-Forwarded-Proto`, tương thích HTTPS/ngrok; URL local vẫn dùng LAN IP và port local.
4. Khi thanh toán vé tháng thành công, Backend kích hoạt pass và cập nhật các phiên `OPEN` cùng RFID + biển số. Các QR guest exit đang chờ của những phiên phù hợp bị hủy.
5. Quyền miễn phí vé tháng chỉ được ghi nhận khi xe OUT: pass phải ACTIVE/còn hạn, RFID đúng, OCR đọc được, biển số OUT khớp vé tháng và biển số lúc IN (nếu có).
6. Vé hết hạn/không hợp lệ quay về luồng khách vãng lai; không có miễn phí thủ công trong giao diện hoặc API.
7. Renewal của vé tháng đang ACTIVE không đổi biển số đang có hiệu lực trước khi giao dịch mới được thanh toán.

## Sao lưu trước khi thay

Dừng Uvicorn và ngrok. Sao lưu 5 file nêu trên trước khi chép đè. Không xóa database.

## Kiểm tra

Tại thư mục gốc dự án:

```powershell
python -m py_compile app/main.py app/payment_service.py app/parking_service.py
```

Sau đó khởi động lại Backend và ngrok. Mở link Sandbox được tạo từ trang Staff; link public phải bắt đầu bằng `https://<domain-ngrok>/pay/sandbox/...` (không có `:8000`).

## Kịch bản nghiệm thu

1. Xe vào bằng GUEST, đăng ký vé tháng QR Sandbox, chưa xác nhận: phiên vẫn GUEST, không miễn phí.
2. Xác nhận Sandbox: vé ACTIVE, phiên OPEN đúng RFID/biển số chuyển customer_type=MONTHLY, QR GUEST_EXIT đang PENDING bị CANCELLED.
3. Xe ra với đúng RFID + OCR đúng biển số: `FREE_MONTHLY`, fee 0, mở OUT.
4. Xe ra sai biển số/OCR không đọc được: `PENDING_REVIEW`, không miễn phí, không mở cổng tự động.
5. Vé hết hạn hoặc giao dịch chưa PAID: không áp dụng miễn phí.
6. Khách GUEST không có vé tháng: vẫn tạo QR thanh toán phí bình thường.
7. Xác nhận Sandbox thành công: trang hiển thị kết quả ngay từ POST response, không chờ request GET thứ hai.

## Ghi chú về nguồn

Patch được tạo từ các bản mã nguồn Smart Parking đã cung cấp trong cuộc trò chuyện. Nếu bạn đã chỉnh sửa thêm các file này sau bản nguồn, hãy đối chiếu diff trước khi ghi đè.
