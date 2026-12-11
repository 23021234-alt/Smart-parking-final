from __future__ import annotations

import os
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(tmp_path: Path):
    db_file = tmp_path / "test_parking.db"
    cap_dir = tmp_path / "captures"
    app = create_app(
        db_path=db_file,
        captures_dir=cap_dir,
        model_path=tmp_path / "missing_best.pt",
        enable_serial=False,
        enable_cameras=False,
    )
    app.state.db.set_settings({"fee_enabled": "false"})
    with TestClient(app) as c:
        yield c, app


def login(client: TestClient, username: str, password: str) -> str:
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()["token"]


def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_case_1_entry_waits_for_rfid_barrier_stays_closed(client):
    c, _ = client
    token = login(c, "staff01", "staff123")
    h = auth_headers(token)

    r = c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": True}, headers=h)
    assert r.status_code == 200
    data = r.json()
    assert data["decision"] == "PENDING_CARD"

    state = c.get("/api/state", headers=h).json()
    assert state["barriers"]["IN"] == "CLOSED"
    assert state["metrics"]["open_sessions"] == 0


def test_case_2_and_3_valid_entry_park_p03_and_leave_p03(client):
    c, app = client
    token = login(c, "staff01", "staff123")
    h = auth_headers(token)

    # Xe đến IN + quẹt thẻ hợp lệ
    c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": True, "plate_hint": "30A-123.45"}, headers=h)
    r_rfid = c.post(
        "/api/sim/rfid",
        json={"lane": "IN", "uid": "04:A3:B2:11", "plate_override": "30A-123.45"},
        headers=h,
    ).json()
    assert r_rfid["decision"] == "AUTO_APPROVED"
    assert r_rfid["barrier_opened"] is True

    state = c.get("/api/state", headers=h).json()
    assert state["barriers"]["IN"] == "OPEN"
    assert state["metrics"]["open_sessions"] == 1
    assert state["metrics"]["occupied_slots"] == 0

    # Ảnh IN xem lại được
    img_name = state["lanes"]["IN"]["image_path"]
    assert img_name and r_rfid["turn_id"] in img_name
    img_resp = c.get(f"/api/captures/{img_name}", headers=h)
    assert img_resp.status_code == 200
    assert img_resp.headers["content-type"] == "image/png"

    # Xe đi qua IR IN -> barie IN đóng lại
    c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": False, "bypass_debounce": True}, headers=h)
    state = c.get("/api/state", headers=h).json()
    assert state["barriers"]["IN"] == "CLOSED"

    # Xe đỗ vào P03
    c.post("/api/sim/slot", json={"slot_id": "P03", "occupied": True}, headers=h)
    state = c.get("/api/state", headers=h).json()
    p03 = next(s for s in state["slots"] if s["slot_id"] == "P03")
    assert p03["status"] == "OCCUPIED"
    assert state["metrics"]["occupied_slots"] == 1
    assert state["metrics"]["open_sessions"] == 1

    # Ca 3: Xe rời P03 nhưng chưa tới OUT -> P03 trống, phiên vẫn mở, OUT không tự mở
    c.post("/api/sim/slot", json={"slot_id": "P03", "occupied": False}, headers=h)
    state = c.get("/api/state", headers=h).json()
    p03 = next(s for s in state["slots"] if s["slot_id"] == "P03")
    assert p03["status"] == "EMPTY"
    assert state["metrics"]["occupied_slots"] == 0
    assert state["metrics"]["open_sessions"] == 1
    assert state["barriers"]["OUT"] == "CLOSED"


def test_case_4_valid_exit_with_plate_normalization(client):
    c, _ = client
    token = login(c, "staff01", "staff123")
    h = auth_headers(token)

    # Xe vào
    c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": True}, headers=h)
    c.post("/api/sim/rfid", json={"lane": "IN", "uid": "04:A3:B2:11", "plate_override": "30A-123.45"}, headers=h)
    c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": False, "bypass_debounce": True}, headers=h)

    # Xe ra với định dạng biển số bỏ dấu chấm/gạch/khoảng trắng
    c.post("/api/sim/ir-gate", json={"lane": "OUT", "detected": True}, headers=h)
    r_out = c.post(
        "/api/sim/rfid",
        json={"lane": "OUT", "uid": "04:A3:B2:11", "plate_override": "30a 12345"},
        headers=h,
    ).json()
    assert r_out["decision"] == "AUTO_APPROVED"
    assert r_out["barrier_opened"] is True

    state = c.get("/api/state", headers=h).json()
    assert state["barriers"]["OUT"] == "OPEN"
    assert state["barriers"]["IN"] == "CLOSED"
    assert state["metrics"]["open_sessions"] == 0

    # Quẹt lại cùng thẻ sau khi phiên đã đóng -> không tạo thêm lượt đóng
    c.post("/api/sim/ir-gate", json={"lane": "OUT", "detected": False, "bypass_debounce": True}, headers=h)
    r_dup = c.post(
        "/api/sim/rfid",
        json={"lane": "OUT", "uid": "04:A3:B2:11", "plate_override": "30A-123.45"},
        headers=h,
    ).json()
    assert r_dup["decision"] == "PENDING_REVIEW"


def test_case_5_exit_mismatch_or_no_session_waits_for_staff(client):
    c, _ = client
    admin_tok = login(c, "admin", "admin123")
    c.put("/api/settings", json={"strict_plate_match": "true"}, headers=auth_headers(admin_tok))

    token = login(c, "staff01", "staff123")
    h = auth_headers(token)

    # Xe vào hợp lệ
    c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": True}, headers=h)
    c.post("/api/sim/rfid", json={"lane": "IN", "uid": "04:72:AB:10", "plate_override": "29B-456.78"}, headers=h)
    c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": False, "bypass_debounce": True}, headers=h)

    # Xe ra sai biển số
    c.post("/api/sim/ir-gate", json={"lane": "OUT", "detected": True}, headers=h)
    r_out = c.post(
        "/api/sim/rfid",
        json={"lane": "OUT", "uid": "04:72:AB:10", "plate_override": "29B-999.99"},
        headers=h,
    ).json()
    assert r_out["decision"] == "PENDING_REVIEW"
    assert "không khớp" in r_out["reason"]

    state = c.get("/api/state", headers=h).json()
    assert state["barriers"]["OUT"] == "CLOSED"
    assert len(state["pending_turns"]) == 1

    # Staff duyệt thủ công kèm lý do -> ghi audit_logs và đóng phiên
    res_manual = c.post(
        f"/api/turns/{r_out['turn_id']}/resolve",
        json={"decision": "APPROVE", "reason": "Đối chiếu camera đúng xe", "override_plate": "29B-456.78"},
        headers=h,
    )
    assert res_manual.status_code == 200
    assert res_manual.json()["decision"] == "MANUAL_APPROVED"


def test_case_6_simultaneous_in_and_out_lanes_independent(client):
    c, _ = client
    token = login(c, "staff01", "staff123")
    h = auth_headers(token)

    # Xe 1 vào trước để có phiên mở tại OUT
    c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": True}, headers=h)
    c.post("/api/sim/rfid", json={"lane": "IN", "uid": "04:A3:B2:11", "plate_override": "30A-123.45"}, headers=h)
    c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": False, "bypass_debounce": True}, headers=h)

    # Cả 2 làn IN (xe 2) và OUT (xe 1) có xe cùng lúc
    r_in_ir = c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": True}, headers=h).json()
    r_out_ir = c.post("/api/sim/ir-gate", json={"lane": "OUT", "detected": True}, headers=h).json()
    assert r_in_ir["turn_id"] != r_out_ir["turn_id"]

    r_in = c.post(
        "/api/sim/rfid",
        json={"lane": "IN", "uid": "04:72:AB:10", "plate_override": "29B-456.78"},
        headers=h,
    ).json()
    r_out = c.post(
        "/api/sim/rfid",
        json={"lane": "OUT", "uid": "04:A3:B2:11", "plate_override": "30A-123.45"},
        headers=h,
    ).json()

    assert r_in["decision"] == "AUTO_APPROVED"
    assert r_out["decision"] == "AUTO_APPROVED"

    state = c.get("/api/state", headers=h).json()
    img_in = state["lanes"]["IN"]["image_path"]
    img_out = state["lanes"]["OUT"]["image_path"]
    assert img_in != img_out
    assert r_in["turn_id"] in img_in
    assert r_out["turn_id"] in img_out


def test_case_7_duplicate_swipe_and_ir_hold_barrier(client):
    c, app = client
    token = login(c, "staff01", "staff123")
    h = auth_headers(token)

    c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": True}, headers=h)
    r1 = c.post("/api/sim/rfid", json={"lane": "IN", "uid": "04:A3:B2:11", "plate_override": "30A-123.45"}, headers=h).json()
    r2 = c.post("/api/sim/rfid", json={"lane": "IN", "uid": "04:A3:B2:11", "plate_override": "30A-123.45"}, headers=h).json()
    assert r1["decision"] == "AUTO_APPROVED"
    assert r2.get("duplicate_ignored") is True

    state = c.get("/api/state", headers=h).json()
    assert state["metrics"]["open_sessions"] == 1

    # Xe còn đứng trong vùng IR -> try_close_barrier phải giữ barie mở
    close_res = app.state.service.try_close_barrier("IN")
    assert close_res["ok"] is False
    assert app.state.esp32.barriers["IN"] == "OPEN"


def test_case_8_parking_full_blocks_7th_car(client):
    c, _ = client
    token = login(c, "staff01", "staff123")
    h = auth_headers(token)

    cards = [
        ("04:A3:B2:11", "30A-123.45"),
        ("04:72:AB:10", "29B-456.78"),
        ("04:2D:83:9F", "30G-321.45"),
        ("04:C1:D4:20", "30F-789.12"),
        ("04:11:22:33", "29C-888.66"),
        ("04:44:55:66", "30H-111.22"),
    ]
    for uid, plate in cards:
        c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": True}, headers=h)
        res = c.post("/api/sim/rfid", json={"lane": "IN", "uid": uid, "plate_override": plate}, headers=h).json()
        assert res["decision"] == "AUTO_APPROVED"
        c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": False, "bypass_debounce": True}, headers=h)

    # Xe thứ 7 đến
    c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": True}, headers=h)
    res7 = c.post("/api/sim/rfid", json={"lane": "IN", "uid": "04:77:88:99", "plate_override": "30K-333.44"}, headers=h).json()
    assert res7["ok"] is False
    assert res7["decision"] == "REJECTED"
    assert "đủ 6/6" in res7["reason"]

    state = c.get("/api/state", headers=h).json()
    assert state["barriers"]["IN"] == "CLOSED"
    assert state["metrics"]["open_sessions"] == 6


def test_case_10_esp32_disconnect_and_reconnect_restores_6_slots(client):
    c, _ = client
    token = login(c, "staff01", "staff123")
    h = auth_headers(token)

    # Ngắt ESP32
    c.post("/api/sim/esp32-disconnect", headers=h)
    state = c.get("/api/state", headers=h).json()
    assert state["esp32_connected"] is False
    assert all(s["status"] == "UNKNOWN" for s in state["slots"])

    # Lệnh mở barie thủ công bị từ chối với HTTP 503
    r_bar = c.post("/api/barrier/IN", json={"action": "OPEN", "reason": "Thử khi mất kết nối"}, headers=h)
    assert r_bar.status_code == 503

    # Kết nối lại ESP32 và đồng bộ 6 ô
    c.post(
        "/api/sim/esp32-reconnect",
        json={"slots": {"P01": True, "P02": False, "P03": True, "P04": False, "P05": False, "P06": True}},
        headers=h,
    )
    state = c.get("/api/state", headers=h).json()
    assert state["esp32_connected"] is True
    slot_map = {s["slot_id"]: s["status"] for s in state["slots"]}
    assert slot_map == {
        "P01": "OCCUPIED",
        "P02": "EMPTY",
        "P03": "OCCUPIED",
        "P04": "EMPTY",
        "P05": "EMPTY",
        "P06": "OCCUPIED",
    }


def test_rbac_audit_and_csv_bom_export(client):
    c, _ = client
    staff_tok = login(c, "staff01", "staff123")
    admin_tok = login(c, "admin", "admin123")

    # Staff bị 403 ở API admin
    assert c.get("/api/users", headers=auth_headers(staff_tok)).status_code == 403
    assert c.put("/api/settings", json={"auto_mode": False}, headers=auth_headers(staff_tok)).status_code == 403

    # Admin mở barie thủ công bắt buộc có lý do và ghi audit_logs
    r_no_reason = c.post("/api/barrier/IN", json={"action": "OPEN", "reason": ""}, headers=auth_headers(admin_tok))
    assert r_no_reason.status_code == 400
    r_ok = c.post("/api/barrier/IN", json={"action": "OPEN", "reason": "Xe ưu tiên"}, headers=auth_headers(admin_tok))
    assert r_ok.status_code == 200

    logs = c.get("/api/audit", headers=auth_headers(admin_tok)).json()["logs"]
    assert any(l["action"] == "MANUAL_BARRIER_OPEN" and l["reason"] == "Xe ưu tiên" for l in logs)

    # Xuất CSV có UTF-8 BOM
    csv_resp = c.get("/api/history/export.csv", headers=auth_headers(admin_tok))
    assert csv_resp.status_code == 200
    assert csv_resp.content.startswith(b"\xef\xbb\xbf")


def test_esp32_json_event_dispatch(client):
    c, app = client
    token = login(c, "staff01", "staff123")
    h = auth_headers(token)
    svc = app.state.service

    # SLOT_SNAPSHOT đồng bộ 6 ô
    svc.handle_esp32_event(
        {
            "event": "SLOT_SNAPSHOT",
            "slots": {"P01": True, "P02": False, "P03": False, "P04": False, "P05": False, "P06": False},
        }
    )
    state = c.get("/api/state", headers=h).json()
    assert next(s for s in state["slots"] if s["slot_id"] == "P01")["status"] == "OCCUPIED"
    assert state["metrics"]["occupied_slots"] == 1

    # SLOT_IR cập nhật ô P02 có xe
    svc.handle_esp32_event({"event": "SLOT_IR", "slot_id": "P02", "occupied": True})
    state = c.get("/api/state", headers=h).json()
    assert next(s for s in state["slots"] if s["slot_id"] == "P02")["status"] == "OCCUPIED"
    assert state["metrics"]["occupied_slots"] == 2

    # GATE_IR + RFID IN
    svc.handle_esp32_event({"event": "GATE_IR", "lane": "IN", "detected": True})
    svc.handle_esp32_event({"event": "RFID", "lane": "IN", "uid": "04:A3:B2:11"})
    state = c.get("/api/state", headers=h).json()
    assert state["metrics"]["open_sessions"] == 1
    assert state["barriers"]["IN"] == "OPEN"


def test_real_best_pt_model_loads_and_runs_inference(tmp_path: Path):
    import numpy as np
    from app.alpr import ALPREngine

    best_pt = Path(__file__).resolve().parent.parent / "best.pt"
    assert best_pt.exists(), "best.pt must exist in project root"

    engine = ALPREngine(tmp_path / "caps", model_path=best_pt)
    assert engine.model_loaded is True

    blank_frame = np.zeros((360, 640, 3), dtype=np.uint8)
    res = engine.detect_and_read_frame(blank_frame, turn_id="T_IN_TEST_BESTPT", lane="IN")
    assert res.image_saved is True
    assert res.image_path == "T_IN_TEST_BESTPT_full.png"


def test_auto_open_and_auto_close_timer(client):
    import time

    c, app = client
    admin_tok = login(c, "admin", "admin123")
    c.put("/api/settings", json={"barrier_hold_seconds": "0.25", "in_close_delay_seconds": "0.25"}, headers=auth_headers(admin_tok))

    token = login(c, "staff01", "staff123")
    h = auth_headers(token)

    # Thẻ mới chưa từng đăng ký vẫn tự động đăng ký & mở barie IN
    r = c.post(
        "/api/sim/rfid",
        json={"lane": "IN", "uid": "04:DE:AD:BE", "unreadable": True},
        headers=h,
    ).json()
    assert r["decision"] == "AUTO_APPROVED"
    assert r["barrier_opened"] is True
    assert app.state.esp32.barriers["IN"] == "OPEN"

    # Sau thời gian giữ barie và IR trống -> tự động đóng barie về CLOSED
    time.sleep(0.55)
    assert app.state.esp32.barriers["IN"] == "CLOSED"


def test_ocr_reads_synthetic_plate_offline(tmp_path: Path):
    import cv2
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont
    from app.alpr import ALPREngine, normalize_plate

    img = Image.new("RGB", (340, 120), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    font = ImageFont.truetype("C:/Windows/Fonts/arialbd.ttf", 54)
    draw.text((20, 25), "30A-123.45", fill=(0, 0, 0), font=font)
    arr = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)

    engine = ALPREngine(tmp_path / "caps", model_path=tmp_path / "missing.pt")
    plate, conf = engine._run_ocr_on_crop(arr)
    assert normalize_plate(plate) == "30A12345"
    assert conf > 0.5


def test_entry_opens_barrier_before_capturing_plate(client):
    c, app = client
    token = login(c, "staff01", "staff123")
    h = auth_headers(token)

    observed_barrier_states = []
    orig_capture = app.state.alpr.capture_and_recognize

    def spy_capture(*args, **kwargs):
        if kwargs.get("lane") == "IN":
            observed_barrier_states.append(app.state.esp32.barriers["IN"])
        return orig_capture(*args, **kwargs)

    app.state.alpr.capture_and_recognize = spy_capture
    c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": True}, headers=h)
    res = c.post(
        "/api/sim/rfid",
        json={"lane": "IN", "uid": "04:A3:B2:11", "plate_override": "30A-123.45"},
        headers=h,
    ).json()
    assert res["decision"] == "AUTO_APPROVED"
    # Lúc chụp ảnh sau khi quẹt thẻ, barie IN phải đang ở trạng thái OPEN rồi
    assert observed_barrier_states[-1] == "OPEN"


def test_new_rfid_refreshes_stuck_pending_review_turn(client):
    c, _ = client
    token = login(c, "staff01", "staff123")
    h = auth_headers(token)

    # 1. Thẻ A vào thành công
    r1 = c.post(
        "/api/sim/rfid",
        json={"lane": "IN", "uid": "04:A3:B2:11", "plate_override": "30A-123.45"},
        headers=h,
    ).json()
    assert r1["decision"] == "AUTO_APPROVED"

    # 2. Xe rời cổng, sau đó quẹt lại Thẻ A -> bị PENDING_REVIEW (đang có phiên chưa đóng)
    c.post("/api/sim/ir-gate", json={"lane": "IN", "detected": False, "bypass_debounce": True}, headers=h)
    r2 = c.post(
        "/api/sim/rfid",
        json={"lane": "IN", "uid": "04:A3:B2:11", "plate_override": "30A-123.45"},
        headers=h,
    ).json()
    assert r2["decision"] == "PENDING_REVIEW"

    # 3. Quẹt Thẻ B mới -> phải tự động làm mới lượt (không bị kẹt ở lượt r2) và mở barie IN
    r3 = c.post(
        "/api/sim/rfid",
        json={"lane": "IN", "uid": "04:72:AB:10", "plate_override": "29B-456.78"},
        headers=h,
    ).json()
    assert r3["decision"] == "AUTO_APPROVED"
    assert r3["turn_id"] != r2["turn_id"]
    assert r3["barrier_opened"] is True
