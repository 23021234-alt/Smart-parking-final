from __future__ import annotations

from pathlib import Path
from datetime import datetime, timedelta, timezone

import pytest

from app.alpr import ALPREngine, ALPRResult
from app.db import Database, utc_now_iso
from app.hardware import ESP32Bridge
from app.parking_service import ParkingService
from app.payment_service import PaymentService


@pytest.fixture

def parking_case(tmp_path: Path):
    db = Database(tmp_path / "parking_test.db")
    # Cố tình đặt cấu hình cũ ở chế độ permissive để bảo đảm OUT vẫn kiểm tra plate.
    db.set_settings(
        {
            "strict_plate_match": "false",
            "require_ocr_pass": "false",
            "auto_mode": "true",
            "ocr_confidence_threshold": "0.85",
            "ocr_out_confidence_threshold": "0.70",
        }
    )
    now = utc_now_iso()
    with db.session() as conn:
        conn.execute(
            """
            INSERT INTO parking_sessions(
                session_code, rfid_uid, plate_in, plate_in_norm,
                entry_time, status, payment_status, customer_type
            ) VALUES (?, ?, ?, ?, ?, 'OPEN', 'UNPAID', 'GUEST')
            """,
            ("S_TEST", "04:A3:B2:11", "30A-123.45", "30A12345", now),
        )
        session_id = int(
            conn.execute(
                "SELECT id FROM parking_sessions WHERE session_code='S_TEST'"
            ).fetchone()["id"]
        )
        conn.execute(
            """
            INSERT INTO gate_turns(
                turn_id, lane, detected_at, decision, decision_reason
            ) VALUES ('T_OUT_TEST', 'OUT', ?, 'PENDING_CARD', 'test')
            """,
            (now,),
        )
        session = conn.execute(
            "SELECT * FROM parking_sessions WHERE id=?", (session_id,)
        ).fetchone()
        card = conn.execute(
            "SELECT * FROM rfid_cards WHERE uid='04:A3:B2:11'"
        ).fetchone()

    esp32 = ESP32Bridge(enable_serial=False)
    alpr = ALPREngine(tmp_path / "captures", model_path=None, camera_manager=None)
    payment = PaymentService(db)
    service = ParkingService(db, alpr, esp32, payment)
    service.active_turn_ids["OUT"] = "T_OUT_TEST"
    service._schedule_auto_close = lambda *args, **kwargs: None

    return {
        "db": db,
        "service": service,
        "esp32": esp32,
        "session": session,
        "card": card,
        "session_id": session_id,
        "tmp_path": tmp_path,
    }


def test_wrong_plate_is_blocked_even_when_strict_setting_is_false(parking_case):
    c = parking_case
    result = c["service"]._process_exit_rfid(
        "T_OUT_TEST", "04:A3:B2:11", c["card"], c["session"],
        ALPRResult(True, True, "29B-456.78", 0.98, "full.png", "crop.png"),
        True, 0.85, utc_now_iso(),
    )

    assert result["decision"] == "PENDING_REVIEW"
    assert "không khớp" in result["reason"].lower()
    with c["db"].session() as conn:
        session = conn.execute(
            "SELECT status, exit_granted FROM parking_sessions WHERE id=?",
            (c["session_id"],),
        ).fetchone()
        tx_count = conn.execute(
            "SELECT COUNT(*) FROM payment_transactions WHERE session_id=?",
            (c["session_id"],),
        ).fetchone()[0]
    assert session["status"] == "OPEN"
    assert session["exit_granted"] == 0
    assert tx_count == 0
    assert c["esp32"].barriers["OUT"] == "CLOSED"


def test_unreadable_ocr_is_blocked(parking_case):
    c = parking_case
    result = c["service"]._process_exit_rfid(
        "T_OUT_TEST", "04:A3:B2:11", c["card"], c["session"],
        ALPRResult(True, False, "", 0.0, "full.png", None, "OCR unreadable"),
        True, 0.85, utc_now_iso(),
    )
    assert result["decision"] == "PENDING_REVIEW"
    assert c["esp32"].barriers["OUT"] == "CLOSED"


def test_low_ocr_confidence_is_blocked(parking_case):
    c = parking_case
    result = c["service"]._process_exit_rfid(
        "T_OUT_TEST", "04:A3:B2:11", c["card"], c["session"],
        ALPRResult(True, True, "30A-123.45", 0.69, "full.png", "crop.png"),
        True, 0.70, utc_now_iso(),
    )
    assert result["decision"] == "PENDING_REVIEW"
    assert "độ tin cậy" in result["reason"].lower()
    assert c["esp32"].barriers["OUT"] == "CLOSED"


def test_normalized_matching_plate_can_proceed_to_payment_but_not_open(parking_case):
    c = parking_case
    result = c["service"]._process_exit_rfid(
        "T_OUT_TEST", "04:A3:B2:11", c["card"], c["session"],
        ALPRResult(True, True, "30a 123.45", 0.98, "full.png", "crop.png"),
        True, 0.85, utc_now_iso(),
    )
    assert result["decision"] == "PAYMENT_REQUIRED"
    assert result["barrier_opened"] is False
    assert c["esp32"].barriers["OUT"] == "CLOSED"
    with c["db"].session() as conn:
        turn = conn.execute(
            "SELECT session_id, plate_text, plate_read FROM gate_turns WHERE turn_id='T_OUT_TEST'"
        ).fetchone()
    assert turn["session_id"] == c["session_id"]
    assert turn["plate_read"] == 1


def test_final_barrier_guard_rejects_paid_session_with_wrong_latest_plate(parking_case):
    c = parking_case
    with c["db"].session() as conn:
        conn.execute(
            "UPDATE parking_sessions SET payment_status='PAID' WHERE id=?",
            (c["session_id"],),
        )
        conn.execute(
            """
            UPDATE gate_turns
            SET rfid_uid=?, session_id=?, image_saved=1, plate_read=1,
                plate_text='29B-456.78', confidence=0.99
            WHERE turn_id='T_OUT_TEST'
            """,
            ("04:A3:B2:11", c["session_id"]),
        )

    result = c["service"].grant_exit_and_open_out(c["session_id"])
    assert result["ok"] is False
    assert result["status_code"] == 409
    assert c["esp32"].barriers["OUT"] == "CLOSED"


def test_final_barrier_guard_allows_matching_latest_plate(parking_case):
    c = parking_case
    with c["db"].session() as conn:
        conn.execute(
            "UPDATE parking_sessions SET payment_status='PAID' WHERE id=?",
            (c["session_id"],),
        )
        conn.execute(
            """
            UPDATE gate_turns
            SET rfid_uid=?, session_id=?, image_saved=1, plate_read=1,
                plate_text='30A 123.45', confidence=0.99
            WHERE turn_id='T_OUT_TEST'
            """,
            ("04:A3:B2:11", c["session_id"]),
        )

    result = c["service"].grant_exit_and_open_out(c["session_id"])
    assert result["ok"] is True
    assert result["barrier_opened"] is True
    assert c["esp32"].barriers["OUT"] == "OPEN"


def test_new_unlinked_out_turn_blocks_old_paid_qr_retry(parking_case):
    c = parking_case
    with c["db"].session() as conn:
        conn.execute(
            "UPDATE parking_sessions SET payment_status='PAID' WHERE id=?",
            (c["session_id"],),
        )
        conn.execute(
            """
            UPDATE gate_turns
            SET rfid_uid=?, session_id=?, image_saved=1, plate_read=1,
                plate_text='30A-123.45', confidence=0.99
            WHERE turn_id='T_OUT_TEST'
            """,
            ("04:A3:B2:11", c["session_id"]),
        )
        conn.execute(
            """
            INSERT INTO gate_turns(
                turn_id, lane, detected_at, decision, decision_reason
            ) VALUES ('T_OUT_NEW', 'OUT', ?, 'PENDING_CARD', 'new vehicle at exit')
            """,
            ("9999-12-31T23:59:59+00:00",),
        )

    result = c["service"].grant_exit_and_open_out(c["session_id"])
    assert result["ok"] is False
    assert result["status_code"] == 409
    assert c["esp32"].barriers["OUT"] == "CLOSED"


def test_missing_out_camera_does_not_reuse_entry_plate(parking_case):
    c = parking_case
    result = c["service"].on_rfid("OUT", "04:A3:B2:11")
    assert result["decision"] == "PENDING_REVIEW"
    assert "không đọc được" in result["reason"].lower()
    assert c["esp32"].barriers["OUT"] == "CLOSED"


def _create_active_monthly_pass(db: Database, uid: str, plate: str) -> None:
    now = datetime.now(timezone.utc).astimezone()
    now_iso = now.isoformat(timespec="seconds")
    expires = (now + timedelta(days=30)).isoformat(timespec="seconds")
    with db.session() as conn:
        conn.execute(
            "INSERT INTO rfid_cards(uid, plate_hint, card_type, status, updated_at) VALUES (?,?,?,?,?)",
            (uid, plate, "Khách tháng", "ACTIVE", now_iso),
        )
        conn.execute(
            """
            INSERT INTO monthly_passes(
                rfid_uid, plate, plate_norm, holder_name, status,
                starts_at, expires_at, created_at, updated_at
            ) VALUES (?,?,?,?, 'ACTIVE', ?,?,?,?)
            """,
            (uid, plate, plate.replace("-", "").replace(".", ""), "Chủ xe A", now_iso, expires, now_iso, now_iso),
        )


def test_monthly_uid_used_by_other_vehicle_opens_in_but_warns_and_downgrades(parking_case):
    c = parking_case
    uid = "AA:BB:CC:DD"
    _create_active_monthly_pass(c["db"], uid, "30A-123.45")

    result = c["service"].on_rfid(
        "IN", uid, plate_override="30B-678.90", confidence_override=0.96
    )

    assert result["ok"] is True
    assert result["barrier_opened"] is True
    assert result["customer_type"] == "GUEST"
    assert result["monthly_pass_applied"] is False
    assert "sai lệch" in result["warning"].lower()
    assert c["esp32"].barriers["IN"] == "OPEN"

    with c["db"].session() as conn:
        session = conn.execute(
            "SELECT customer_type, monthly_pass_id, plate_in, notes FROM parking_sessions WHERE rfid_uid=? ORDER BY id DESC LIMIT 1",
            (uid,),
        ).fetchone()
        alert = conn.execute(
            "SELECT code, message FROM alerts WHERE turn_id=? ORDER BY id DESC LIMIT 1",
            (result["turn_id"],),
        ).fetchone()
        turn = conn.execute(
            "SELECT decision, decision_reason FROM gate_turns WHERE turn_id=?",
            (result["turn_id"],),
        ).fetchone()

    assert session["customer_type"] == "GUEST"
    assert session["monthly_pass_id"] is None
    assert session["plate_in"] == "30B-678.90"
    assert "CẢNH BÁO SAI LỆCH THẺ THÁNG" in session["notes"]
    assert alert["code"] == "MONTHLY_CARD_PLATE_MISMATCH"
    assert "30A-123.45" in alert["message"]
    assert "30B-678.90" in alert["message"]
    assert turn["decision"] == "AUTO_APPROVED"
    assert "CẢNH BÁO SAI LỆCH THẺ THÁNG" in turn["decision_reason"]


def test_monthly_uid_and_entry_plate_match_applies_monthly_benefit(parking_case):
    c = parking_case
    uid = "AA:BB:CC:DE"
    _create_active_monthly_pass(c["db"], uid, "30A-123.45")

    result = c["service"].on_rfid(
        "IN", uid, plate_override="30A 123.45", confidence_override=0.96
    )

    assert result["ok"] is True
    assert result["barrier_opened"] is True
    assert result["customer_type"] == "MONTHLY"
    assert result["monthly_pass_applied"] is True
    assert result["warning"] is None
    with c["db"].session() as conn:
        session = conn.execute(
            "SELECT customer_type, monthly_pass_id FROM parking_sessions WHERE rfid_uid=? ORDER BY id DESC LIMIT 1",
            (uid,),
        ).fetchone()
        alerts = conn.execute(
            "SELECT COUNT(*) FROM alerts WHERE turn_id=? AND code LIKE 'MONTHLY_%'",
            (result["turn_id"],),
        ).fetchone()[0]
    assert session["customer_type"] == "MONTHLY"
    assert session["monthly_pass_id"] is not None
    assert alerts == 0


def test_monthly_uid_with_unreadable_entry_ocr_is_not_granted_monthly_benefit(parking_case):
    c = parking_case
    uid = "AA:BB:CC:DF"
    _create_active_monthly_pass(c["db"], uid, "30A-123.45")

    result = c["service"].on_rfid("IN", uid, unreadable=True)

    assert result["ok"] is True
    assert result["barrier_opened"] is True
    assert result["customer_type"] == "GUEST"
    assert result["monthly_pass_applied"] is False
    with c["db"].session() as conn:
        session = conn.execute(
            "SELECT customer_type, monthly_pass_id FROM parking_sessions WHERE rfid_uid=? ORDER BY id DESC LIMIT 1",
            (uid,),
        ).fetchone()
        alert = conn.execute(
            "SELECT code FROM alerts WHERE turn_id=? ORDER BY id DESC LIMIT 1",
            (result["turn_id"],),
        ).fetchone()
    assert session["customer_type"] == "GUEST"
    assert session["monthly_pass_id"] is None
    assert alert["code"] == "MONTHLY_ENTRY_OCR_UNREADABLE"


def test_out_confidence_exactly_70_with_matching_plate_proceeds(parking_case):
    c = parking_case
    result = c["service"]._process_exit_rfid(
        "T_OUT_TEST", "04:A3:B2:11", c["card"], c["session"],
        ALPRResult(True, True, "30A 123.45", 0.70, "full.png", "crop.png"),
        True, 0.70, utc_now_iso(),
    )
    assert result["decision"] == "PAYMENT_REQUIRED"
    assert result["plate"] == "30A 123.45"
    assert c["esp32"].barriers["OUT"] == "CLOSED"


def test_out_confidence_70_with_wrong_plate_is_still_blocked(parking_case):
    c = parking_case
    result = c["service"]._process_exit_rfid(
        "T_OUT_TEST", "04:A3:B2:11", c["card"], c["session"],
        ALPRResult(True, True, "29B-456.78", 0.70, "full.png", "crop.png"),
        True, 0.70, utc_now_iso(),
    )
    assert result["decision"] == "PENDING_REVIEW"
    assert "không khớp" in result["reason"].lower()
    assert c["esp32"].barriers["OUT"] == "CLOSED"


def test_on_rfid_uses_70_percent_out_threshold_from_setting(parking_case):
    c = parking_case
    result = c["service"].on_rfid(
        "OUT",
        "04:A3:B2:11",
        plate_override="30A-123.45",
        confidence_override=0.70,
    )
    assert result["decision"] == "PAYMENT_REQUIRED"
    assert result["fee"] >= 0
    assert c["esp32"].barriers["OUT"] == "CLOSED"


def test_final_barrier_guard_accepts_exactly_70_percent_matching_ocr(parking_case):
    c = parking_case
    with c["db"].session() as conn:
        conn.execute(
            "UPDATE parking_sessions SET payment_status='PAID' WHERE id=?",
            (c["session_id"],),
        )
        conn.execute(
            """
            UPDATE gate_turns
            SET rfid_uid=?, session_id=?, image_saved=1, plate_read=1,
                plate_text='30A-123.45', confidence=0.70
            WHERE turn_id='T_OUT_TEST'
            """,
            ("04:A3:B2:11", c["session_id"]),
        )

    result = c["service"].grant_exit_and_open_out(c["session_id"])
    assert result["ok"] is True
    assert result["barrier_opened"] is True
    assert c["esp32"].barriers["OUT"] == "OPEN"
