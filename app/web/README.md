# Smart Parking — Minimal Web Redesign + ngrok

Gói này giữ nguyên backend Starlette, API, xác thực, SSE, logic Staff/Admin, thanh toán Sandbox, camera/ALPR và firmware được cung cấp. Phần thiết kế được bổ sung bằng `app/static/redesign.css`, tải sau CSS gốc để chỉ thay đổi trình bày.

## Cấu trúc

- `app/main.py` và các module backend: đặt đúng package `app` theo import `app.main:app`.
- `app/static/`: các trang `login.html`, `staff.html`, `admin.html`, `sandbox_pay.html`, CSS dùng chung và CSS redesign.
- `best.pt`: model YOLO ở thư mục gốc.
- `firmware/esp32_smart_parking.ino`: firmware đã cung cấp.
- Không đóng gói thư mục `data/` hoặc bất kỳ database nào. Khi chạy lần đầu, backend tự tạo `data/`; nếu đặt gói vào dự án đang có dữ liệu, hãy giữ nguyên `data/` hiện tại.

## Cài đặt trên Windows

Mở PowerShell tại thư mục dự án:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Nếu đã có môi trường ảo và thư viện phù hợp thì có thể bỏ qua bước tạo venv/cài đặt.

## Chạy local

PowerShell 1:

```powershell
cd "DUONG_DAN_DEN_THU_MUC_DU_AN"
.\.venv\Scripts\Activate.ps1
python run_server.py
```

Backend lắng nghe `127.0.0.1:8000`. Mở:

- `http://127.0.0.1:8000/` — đăng nhập
- `http://127.0.0.1:8000/staff` — Staff
- `http://127.0.0.1:8000/admin` — Admin

## Publish qua ngrok

PowerShell 2 (giữ PowerShell 1 đang chạy backend):

```powershell
ngrok http 8000
```

Dùng URL HTTPS ở dòng `Forwarding` mà ngrok hiển thị, ví dụ `https://....ngrok-free.app`. Truy cập URL đó để mở trang đăng nhập. URL miễn phí có thể thay đổi mỗi lần khởi chạy tunnel.

Để dừng: nhấn `Ctrl+C` ở cửa sổ ngrok, sau đó nhấn `Ctrl+C` ở cửa sổ backend.

## An toàn trước khi public

- Đổi mật khẩu mặc định của Admin/Staff trước khi chia sẻ URL.
- Không gửi `data/`, database, token thiết bị, file cấu hình bí mật hoặc mật khẩu cho người khác.
- Không chia sẻ public endpoint điều khiển phần cứng cho người không có quyền.
- Ngrok chỉ chuyển tiếp HTTP tới máy chủ local; AI, camera và ESP32 vẫn phải kết nối tới máy tính/backend tại bãi.
- Không khẳng định cảm biến, camera hoặc barie hoạt động thật chỉ từ việc trang web mở được.

## Kiểm tra sau khi chạy

1. Mở trang đăng nhập và đăng nhập đúng vai trò.
2. Kiểm tra CSS tải thành công (không lỗi 404 `/static/redesign.css`).
3. Kiểm tra Dashboard Admin, Staff, ảnh camera, trạng thái 6 ô, SSE và các thao tác cần quyền.
4. Chỉ thử điều khiển barie khi mô hình đã được đặt ở trạng thái an toàn và có người giám sát trực tiếp.
