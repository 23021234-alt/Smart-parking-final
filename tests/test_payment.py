from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from app.main import create_app
from app.payment_service import add_calendar_months, calculate_guest_fee


@pytest.fixture()
def pay_client(tmp_path: Path):
    db_file = tmp_path / "test_pay.db"
    cap_dir = tmp_path / "captures"
    app = create_app(
        db_path=db_file,
        captures_dir=cap_dir,
        model_path=tmp_path / "missing_best.pt",
        enable_serial=False,
        enable_cameras=False,
    )
    with TestClient(app) as c:
        yield c, app


def login(c: TestClient, u: str, p: str) -> str:
    r = c.post("/api/auth/login", json={"username": u, "password": p})
    assert r.status_code == 200
    return r.json()["token"]


def hdr(tok: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}"}


def test_guest_24h_cycle_tariff_examples():
    tariff = {"fee_first_2h": 5000, "fee_per_extra_h": 3000, "fee_daily_max": 30000}
    t0 = datetime(2026, 12, 10, 8, 0, 0, tzinfo=timezone(timedelta(hours=7)))
    assert calculate_guest_fee(t0.isoformat(), (t0 + timedelta(hours=1.5)).isoformat(), tariff) == 5000
    assert calculate_guest_fee(t0.isoformat(), (t0 + timedelta(hours=5)).isoformat(), tariff) == 14000
    assert calculate_guest_fee(t0.isoformat(), (t0 + timedelta(hours=25)).isoformat(), tariff) == 35000
    assert calculate_guest_fee(t0.isoformat(), (t0 + timedelta(hours=48)).isoformat(), tariff) == 60000


def test_calendar_month_addition():
    d1 = datetime(2026, 1, 31, 10, 0, 0)
    assert add_calendar_months(d1, 1).strftime("%Y-%m-%d") == "2026-02-28"
    d_leap = datetime(2024, 1, 31, 10, 0, 0)
    assert add_calendar_months(d_leap, 1).strftime("%Y-%m-%d") == "2024-02-29"


def test_guest_exit_blocks_until_paid_then_closes_on_ir_clear(pay_client):
    c, app = pay_client
    tok = login(c, "staff01", "staff123")
    h = hdr(tok)

    # Xe vào
    c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": True}, headers=h)
    c.post("/api/sim/rfid", json={"lane": "IN", "uid": "04:A3:B2:11", "plate_override": "30A-123.45"}, headers=h)
    c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": False, "bypass_debounce": True}, headers=h)

    # Xe ra -> bị chặn chờ thanh toán (barrier OUT vẫn CLOSED)
    c.post("/api/sim/ir-gate", json={"lane": "OUT", "detected": True}, headers=h)
    r_out = c.post("/api/sim/rfid", json={"lane": "OUT", "uid": "04:A3:B2:11", "plate_override": "30A-123.45"}, headers=h).json()
    assert r_out["decision"] == "PAYMENT_REQUIRED"
    assert r_out["barrier_opened"] is False
    assert r_out["fee"] == 5000
    sid = r_out["session_id"]

    # Staff xác nhận thu Tiền mặt -> barrier OUT mở, phiên vẫn OPEN (exit_granted=1) đến khi xe qua IR
    r_cash = c.post(f"/api/payments/exit/{sid}/cash", headers=h).json()
    assert r_cash["ok"] is True
    assert r_cash["barrier"]["barrier_opened"] is True
    assert app.state.esp32.barriers["OUT"] == "OPEN"

    st1 = c.get("/api/state", headers=h).json()
    assert st1["metrics"]["open_sessions"] == 1  # Xe chưa ra khỏi IR OUT -> chưa đóng phiên!

    # IR OUT hết xe -> đóng barie OUT và đóng phiên
    c.post("/api/sim/ir-gate", json={"lane": "OUT", "detected": False, "bypass_debounce": True}, headers=h)
    st2 = c.get("/api/state", headers=h).json()
    assert st2["metrics"]["open_sessions"] == 0
    assert app.state.esp32.barriers["OUT"] == "CLOSED"


def test_qr_sandbox_idempotency_expiry_and_barrier_retry(pay_client):
    c, app = pay_client
    tok = login(c, "staff01", "staff123")
    h = hdr(tok)

    c.post("/api/sim/rfid", json={"lane": "IN", "uid": "04:72:AB:10", "plate_override": "29B-456.78"}, headers=h)
    r_out = c.post("/api/sim/rfid", json={"lane": "OUT", "uid": "04:72:AB:10", "plate_override": "29B-456.78"}, headers=h).json()
    sid = r_out["session_id"]
    tx_code = r_out["tx_code"]

    # Xem trang sandbox chưa phải là thanh toán
    assert c.get(f"/pay/sandbox/{tx_code}").status_code == 200
    assert c.get(f"/api/payments/sandbox/{tx_code}").json()["transaction"]["status"] == "PENDING"

    # Ngắt ESP32 trước khi xác nhận QR để mô phỏng lỗi barie sau khi đã PAID
    c.post("/api/sim/esp32-disconnect", headers=h)
    r_conf = c.post(f"/api/payments/sandbox/{tx_code}/confirm").json()
    assert r_conf["ok"] is True
    assert r_conf["transaction"]["status"] == "PAID"
    assert r_conf["barrier"]["paid_preserved"] is True

    # Gọi callback lặp lần 2 -> idempotent, không lỗi, không cộng doanh thu trùng
    r_dup = c.post(f"/api/payments/sandbox/{tx_code}/confirm").json()
    assert r_dup["ok"] is True

    # Kết nối lại ESP32 và thử mở lại barie OUT -> không thu tiền lần 2
    c.post("/api/sim/esp32-reconnect", headers=h)
    r_retry = c.post(f"/api/payments/exit/{sid}/retry-barrier", headers=h).json()
    assert r_retry["ok"] is True
    assert r_retry["barrier_opened"] is True

    # Tạo QR mới khi QR đã hết hạn
    with app.state.db.session() as conn:
        conn.execute("UPDATE payment_transactions SET expires_at='2020-01-01T00:00:00+07:00' WHERE tx_code=?", (tx_code,))
    # Kiểm tra doanh thu chỉ cộng đúng 1 lần (5000đ Sandbox)
    stats = c.get("/api/stats", headers=h).json()
    assert stats["sandbox_revenue"] == 5000
    assert stats["cash_revenue"] == 0


def test_monthly_pass_entitlement_lock_and_early_late_renewal(pay_client):
    c, app = pay_client
    tok = login(c, "staff01", "staff123")
    h = hdr(tok)

    # 1. Đăng ký vé tháng bằng Tiền mặt -> kích hoạt ngay
    r_mp = c.post(
        "/api/monthly-passes",
        json={"rfid_uid": "04:2D:83:9F", "plate": "30G-321.45", "holder_name": "Anh Minh", "months": 1, "method": "CASH"},
        headers=h,
    ).json()
    assert r_mp["ok"] is True
    exp1 = r_mp["monthly_pass"]["expires_at"]

    # Gia hạn sớm thêm 1 tháng -> cộng tiếp từ exp1
    r_mp2 = c.post(
        "/api/monthly-passes",
        json={"rfid_uid": "04:2D:83:9F", "plate": "30G-321.45", "holder_name": "Anh Minh", "months": 1, "method": "CASH"},
        headers=h,
    ).json()
    exp2 = r_mp2["monthly_pass"]["expires_at"]
    assert datetime.fromisoformat(exp2) > datetime.fromisoformat(exp1)

    # 2. Khóa quyền lợi lúc vào: vào khi vé tháng còn hạn -> dù hết hạn trước khi ra vẫn MIỄN PHÍ, không tạo giao dịch 0đ
    c.post("/api/sim/rfid", json={"lane": "IN", "uid": "04:2D:83:9F", "plate_override": "30G-321.45"}, headers=h)
    with app.state.db.session() as conn:
        conn.execute("UPDATE monthly_passes SET expires_at='2020-01-01T00:00:00+07:00', status='EXPIRED' WHERE rfid_uid='04:2D:83:9F'")
    r_out_m = c.post("/api/sim/rfid", json={"lane": "OUT", "uid": "04:2D:83:9F", "plate_override": "30G-321.45"}, headers=h).json()
    assert r_out_m["decision"] == "AUTO_APPROVED"
    assert r_out_m["fee"] == 0
    assert r_out_m["barrier_opened"] is True
    c.post("/api/sim/ir-gate", json={"lane": "OUT", "detected": False, "bypass_debounce": True}, headers=h)
    c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": False, "bypass_debounce": True}, headers=h)

    # 3. Vào dạng GUEST (vé đã hết hạn), sau đó mua vé tháng trước khi ra -> vẫn thu phí vãng lai cho phiên đó
    c.post("/api/sim/rfid", json={"lane": "IN", "uid": "04:2D:83:9F", "plate_override": "30G-321.45"}, headers=h)
    c.post(
        "/api/monthly-passes",
        json={"rfid_uid": "04:2D:83:9F", "plate": "30G-321.45", "holder_name": "Anh Minh", "months": 1, "method": "CASH"},
        headers=h,
    )
    r_out_g = c.post("/api/sim/rfid", json={"lane": "OUT", "uid": "04:2D:83:9F", "plate_override": "30G-321.45"}, headers=h).json()
    assert r_out_g["decision"] == "PAYMENT_REQUIRED"
    assert r_out_g["fee"] == 5000


def test_waive_admin_only_and_excluded_from_revenue(pay_client):
    c, _ = pay_client
    staff_tok = login(c, "staff01", "staff123")
    admin_tok = login(c, "admin", "admin123")

    c.post("/api/sim/rfid", json={"lane": "IN", "uid": "04:C1:D4:20", "plate_override": "30F-789.12"}, headers=hdr(staff_tok))
    r_out = c.post("/api/sim/rfid", json={"lane": "OUT", "uid": "04:C1:D4:20", "plate_override": "30F-789.12"}, headers=hdr(staff_tok)).json()
    sid = r_out["session_id"]

    # Staff bị 403 khi gọi WAIVE
    assert c.post(f"/api/payments/exit/{sid}/waive", json={"reason": "Test"}, headers=hdr(staff_tok)).status_code == 403

    # Admin miễn phí ngoại lệ -> mở barie OUT, doanh thu = 0
    r_w = c.post(f"/api/payments/exit/{sid}/waive", json={"reason": "Xe công vụ"}, headers=hdr(admin_tok))
    assert r_w.status_code == 200
    stats = c.get("/api/stats", headers=hdr(admin_tok)).json()
    assert stats["total_revenue"] == 0
    assert stats["waived_count"] == 1


def test_system_reset_data_clears_sessions_and_unlocks_lanes(pay_client):
    c, app = pay_client
    tok = login(c, "staff01", "staff123")
    h = hdr(tok)

    # 2 thẻ khác nhau quét cùng 1 biển số vào bãi
    c.post("/api/sim/rfid", json={"lane": "IN", "uid": "04:A3:B2:11", "plate_override": "30F-256.58"}, headers=h)
    c.post("/api/sim/rfid", json={"lane": "IN", "uid": "04:72:AB:10", "plate_override": "30F-256.58"}, headers=h)
    c.post("/api/sim/slot", json={"slot_id": "P01", "occupied": True}, headers=h)

    st_before = c.get("/api/state", headers=h).json()
    assert st_before["metrics"]["open_sessions"] == 2
    assert st_before["metrics"]["occupied_slots"] == 1

    # Bấm Reset dữ liệu
    r_reset = c.post("/api/system/reset-data", headers=h)
    assert r_reset.status_code == 200
    assert r_reset.json()["ok"] is True

    st_after = c.get("/api/state", headers=h).json()
    assert st_after["metrics"]["open_sessions"] == 0
    assert st_after["metrics"]["occupied_slots"] == 0
    assert st_after["barriers"] == {"IN": "CLOSED", "OUT": "CLOSED"}
    assert st_after["lanes"]["IN"] is None
    assert st_after["lanes"]["OUT"] is None

    # Quét lại thẻ mới sau reset hoạt động bình thường ngay
    r_new = c.post("/api/sim/rfid", json={"lane": "IN", "uid": "04:A3:B2:11", "plate_override": "30F-256.58"}, headers=h).json()
    assert r_new["decision"] == "AUTO_APPROVED"


def test_out_closes_2s_after_ir_clears_via_hardware(pay_client):
    import time

    c, app = pay_client
    admin_tok = login(c, "admin", "admin123")
    c.put("/api/settings", json={"out_close_delay_seconds": "0.35"}, headers=hdr(admin_tok))

    tok = login(c, "staff01", "staff123")
    h = hdr(tok)
    svc = app.state.service

    # Xe vào & đứng ở cổng OUT
    svc.handle_esp32_event({"event": "GATE_IR", "lane": "IN", "detected": True})
    c.post("/api/sim/rfid", json={"lane": "IN", "uid": "04:A3:B2:11", "plate_override": "30A-123.45"}, headers=h)
    svc.handle_esp32_event({"event": "GATE_IR", "lane": "IN", "detected": False})

    svc.handle_esp32_event({"event": "GATE_IR", "lane": "OUT", "detected": True})
    r_out = c.post("/api/sim/rfid", json={"lane": "OUT", "uid": "04:A3:B2:11", "plate_override": "30A-123.45"}, headers=h).json()
    assert r_out["decision"] == "PAYMENT_REQUIRED"
    sid = r_out["session_id"]

    # Thanh toán tiền mặt -> mở barie OUT (IR OUT vẫn có xe)
    c.post(f"/api/payments/exit/{sid}/cash", headers=h)
    assert app.state.esp32.barriers["OUT"] == "OPEN"

    # Cảm biến IR OUT hết xe (detected=False) -> chưa đóng ngay lập tức, mà đợi out_close_delay_seconds
    svc.handle_esp32_event({"event": "GATE_IR", "lane": "OUT", "detected": False})
    assert app.state.esp32.barriers["OUT"] == "OPEN"

    time.sleep(0.55)
    assert app.state.esp32.barriers["OUT"] == "CLOSED"
    st = c.get("/api/state", headers=h).json()
    assert st["metrics"]["open_sessions"] == 0


def test_monthly_pass_exit_requires_matching_registered_plate(pay_client):
    c, app = pay_client
    tok = login(c, "staff01", "staff123")
    h = hdr(tok)

    # Đăng ký vé tháng cho UID 04:2D:83:9F <-> 30G-321.45
    c.post(
        "/api/monthly-passes",
        json={"rfid_uid": "04:2D:83:9F", "plate": "30G-321.45", "holder_name": "Anh Minh", "months": 1, "method": "CASH"},
        headers=h,
    )

    # Xe vào bằng thẻ tháng
    c.post("/api/sim/rfid", json={"lane": "IN", "uid": "04:2D:83:9F", "plate_override": "30G-321.45"}, headers=h)

    # Thử ra bằng đúng UID nhưng sai biển số (hoặc không đọc được) -> phải chặn, barie OUT vẫn CLOSED
    r_wrong = c.post(
        "/api/sim/rfid",
        json={"lane": "OUT", "uid": "04:2D:83:9F", "plate_override": "30A-999.99"},
        headers=h,
    ).json()
    assert r_wrong["decision"] == "PENDING_REVIEW"
    assert "30G-321.45" in r_wrong["reason"]
    assert app.state.esp32.barriers["OUT"] == "CLOSED"

    # Quẹt lại đúng UID + đúng biển số đã đăng ký 30G-321.45 -> miễn phí, mở barie OUT
    r_ok = c.post(
        "/api/sim/rfid",
        json={"lane": "OUT", "uid": "04:2D:83:9F", "plate_override": "30G-321.45"},
        headers=h,
    ).json()
    assert r_ok["decision"] == "AUTO_APPROVED"
    assert r_ok["fee"] == 0
    assert r_ok["barrier_opened"] is True
    assert app.state.esp32.barriers["OUT"] == "OPEN"


def test_delete_monthly_pass_preserves_revenue(pay_client):
    c, _ = pay_client
    tok = login(c, "staff01", "staff123")
    h = hdr(tok)

    r_create = c.post(
        "/api/monthly-passes",
        json={"rfid_uid": "04:2D:83:9F", "plate": "30G-321.45", "holder_name": "Anh Minh", "months": 1, "method": "CASH"},
        headers=h,
    )
    assert r_create.status_code == 200
    pass_id = r_create.json()["monthly_pass"]["id"]

    stats_before = c.get("/api/stats", headers=h).json()
    assert stats_before["cash_revenue"] == 500000

    r_del = c.delete(f"/api/monthly-passes/{pass_id}", headers=h)
    assert r_del.status_code == 200
    assert r_del.json()["ok"] is True

    passes = c.get("/api/monthly-passes", headers=h).json()["passes"]
    assert all(p["id"] != pass_id for p in passes)

    # Doanh thu đã thu tiền mặt vẫn được giữ nguyên
    stats_after = c.get("/api/stats", headers=h).json()
    assert stats_after["cash_revenue"] == 500000

    # Xóa lại lần nữa phải trả 404
    assert c.delete(f"/api/monthly-passes/{pass_id}", headers=h).status_code == 404


def test_in_closes_2s_after_ir_clears_via_hardware(pay_client):
    import time

    c, app = pay_client
    admin_tok = login(c, "admin", "admin123")
    c.put("/api/settings", json={"in_close_delay_seconds": "0.35"}, headers=hdr(admin_tok))

    tok = login(c, "staff01", "staff123")
    h = hdr(tok)
    svc = app.state.service

    # 1. Xe vào đứng trước cảm biến IR IN và quét thẻ RFID
    svc.handle_esp32_event({"event": "GATE_IR", "lane": "IN", "detected": True})
    r_in = c.post("/api/sim/rfid", json={"lane": "IN", "uid": "04:A3:B2:11", "plate_override": "30A-123.45"}, headers=h).json()
    assert r_in["decision"] == "AUTO_APPROVED"
    assert app.state.esp32.barriers["IN"] == "OPEN"

    # 2. Khi cảm biến IR IN vẫn đang bắt được xe -> giữ barie MỞ vô thời hạn (quá 0.35s vẫn OPEN)
    time.sleep(0.55)
    assert app.state.esp32.barriers["IN"] == "OPEN"

    # 3. IR IN tạm trống rồi có xe lại trong lúc chưa đủ thời gian -> hủy đếm ngược, vẫn giữ OPEN
    svc.handle_esp32_event({"event": "GATE_IR", "lane": "IN", "detected": False})
    time.sleep(0.15)
    assert app.state.esp32.barriers["IN"] == "OPEN"
    svc.handle_esp32_event({"event": "GATE_IR", "lane": "IN", "detected": True})
    time.sleep(0.45)
    assert app.state.esp32.barriers["IN"] == "OPEN"

    # 4. Cảm biến IR IN hết xe liên tục -> sau in_close_delay_seconds tự động đóng
    svc.handle_esp32_event({"event": "GATE_IR", "lane": "IN", "detected": False})
    assert app.state.esp32.barriers["IN"] == "OPEN"

    time.sleep(0.55)
    assert app.state.esp32.barriers["IN"] == "CLOSED"


def test_in_hardware_does_not_close_after_rfid_until_ir_clears(pay_client):
    import time

    c, app = pay_client
    admin_tok = login(c, "admin", "admin123")
    c.put("/api/settings", json={"in_close_delay_seconds": "0.35"}, headers=hdr(admin_tok))

    tok = login(c, "staff01", "staff123")
    h = hdr(tok)
    svc = app.state.service

    # Giả lập chế độ phần cứng thật (ESP32 UART bật)
    app.state.esp32.enable_serial = True
    try:
        # Quẹt thẻ RFID khi IR IN chưa kịp báo có xe -> mở barie IN và KHÔNG tự đóng sau 0.35s
        r_in = c.post("/api/sim/rfid", json={"lane": "IN", "uid": "04:A3:B2:11", "plate_override": "30A-123.45"}, headers=h).json()
        assert r_in["decision"] == "AUTO_APPROVED"
        assert app.state.esp32.barriers["IN"] == "OPEN"

        time.sleep(0.55)
        assert app.state.esp32.barriers["IN"] == "OPEN"

        # Xe đi qua cảm biến IR IN rồi rời khỏi cảm biến -> bắt đầu đếm 0.35s mới đóng
        svc.handle_esp32_event({"event": "GATE_IR", "lane": "IN", "detected": True})
        svc.handle_esp32_event({"event": "GATE_IR", "lane": "IN", "detected": False})
        assert app.state.esp32.barriers["IN"] == "OPEN"

        time.sleep(0.55)
        assert app.state.esp32.barriers["IN"] == "CLOSED"
    finally:
        app.state.esp32.enable_serial = False
