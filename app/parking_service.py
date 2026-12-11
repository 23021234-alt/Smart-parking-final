from __future__ import annotations

import asyncio
import json
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Any, AsyncIterator

from .alpr import ALPREngine, ALPRResult, normalize_plate
from .db import Database, utc_now_iso
from .hardware import ESP32Bridge
from .payment_service import PaymentService, calculate_guest_fee


class ParkingService:
    """
    Bộ máy trạng thái trung tâm của bãi đỗ xe thông minh 6 chỗ (P01-P06), 2 làn IN/OUT độc lập.
    """

    def __init__(
        self,
        db: Database,
        alpr: ALPREngine,
        esp32: ESP32Bridge,
        payment_service: PaymentService | None = None,
    ) -> None:
        self.db = db
        self.alpr = alpr
        self.esp32 = esp32
        self.payment = payment_service or PaymentService(db)

        # Khóa riêng từng làn để 2 cổng IN và OUT xử lý song song không xung đột
        self._lane_locks: dict[str, threading.RLock] = {
            "IN": threading.RLock(),
            "OUT": threading.RLock(),
        }
        self._slot_lock = threading.RLock()

        # Trạng thái lượt hiện tại theo làn
        self.active_turn_ids: dict[str, str | None] = {"IN": None, "OUT": None}
        # Bộ đếm thời gian tự động đóng barie sau khi mở
        self._close_timers: dict[str, threading.Timer | None] = {"IN": None, "OUT": None}
        self._timer_lock = threading.Lock()
        # Theo dõi debounce IR (cổng & ô)
        self._last_ir_ts: dict[str, float] = {}

        # SSE subscribers
        self._subscribers: set[asyncio.Queue[str]] = set()
        self._sub_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None

    def attach_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def stop_timers(self) -> None:
        with self._timer_lock:
            for lane in ("IN", "OUT"):
                t = self._close_timers.get(lane)
                if t is not None:
                    t.cancel()
                    self._close_timers[lane] = None

    def _schedule_auto_close(self, lane: str, delay_override: float | None = None) -> None:
        if self.esp32.ir_gates.get(lane, False):
            # Xe vẫn đang trong vùng cảm biến IR -> giữ barie mở, chỉ bắt đầu đếm khi IR trống
            with self._timer_lock:
                old = self._close_timers.get(lane)
                if old is not None:
                    old.cancel()
                    self._close_timers[lane] = None
            return

        if delay_override is not None:
            hold_sec = float(delay_override)
        elif lane == "OUT":
            hold_sec = float(self.db.get_setting("out_close_delay_seconds", "2.0"))
        else:
            hold_sec = float(self.db.get_setting("in_close_delay_seconds", "2.0"))
        if hold_sec <= 0:
            return

        def _try_close() -> None:
            with self._lane_locks[lane]:
                if self.esp32.barriers.get(lane) != "OPEN":
                    return
                if self.esp32.ir_gates.get(lane, False):
                    # Xe đã vào lại vùng IR -> giữ mở, chờ sự kiện IR trống tiếp theo đếm lại đủ 2 giây
                    return
                res = self.esp32.send_barrier_command(lane, "CLOSE", turn_id=self.active_turn_ids.get(lane))
                if res.ok:
                    if lane == "OUT":
                        self._finalize_exit_granted_sessions()
                    self.active_turn_ids[lane] = None
                    with self._timer_lock:
                        self._close_timers[lane] = None
                    self._emit_event("barrier", {"lane": lane, "state": "CLOSED", "auto_closed": True})

        self._schedule_timer_delay(lane, hold_sec, _try_close)

    def _schedule_timer_delay(self, lane: str, delay_sec: float, fn: Any) -> None:
        with self._timer_lock:
            old = self._close_timers.get(lane)
            if old is not None:
                old.cancel()
            t = threading.Timer(delay_sec, fn)
            t.daemon = True
            self._close_timers[lane] = t
            t.start()

    def _emit_event(self, event_type: str = "state_update", extra: dict[str, Any] | None = None) -> None:
        payload = json.dumps({"type": event_type, "ts": utc_now_iso(), **(extra or {})}, ensure_ascii=False)
        with self._sub_lock:
            queues = list(self._subscribers)
        for q in queues:
            if self._loop and not self._loop.is_closed():
                self._loop.call_soon_threadsafe(self._safe_put, q, payload)
            else:
                self._safe_put(q, payload)

    @staticmethod
    def _safe_put(q: asyncio.Queue[str], payload: str) -> None:
        try:
            if q.full():
                q.get_nowait()
            q.put_nowait(payload)
        except Exception:
            pass

    async def subscribe(self) -> AsyncIterator[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=32)
        with self._sub_lock:
            self._subscribers.add(q)
        try:
            # Gửi snapshot ban đầu ngay khi kết nối
            yield f"data: {json.dumps({'type': 'connected', 'ts': utc_now_iso()})}\n\n"
            while True:
                msg = await q.get()
                yield f"data: {msg}\n\n"
        finally:
            with self._sub_lock:
                self._subscribers.discard(q)

    # ---------- Helpers ----------
    def _new_turn_id(self, lane: str) -> str:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        rand = secrets.token_hex(2).upper()
        return f"T_{lane}_{stamp}_{rand}"

    def _new_session_code(self) -> str:
        stamp = datetime.now().strftime("%y%m%d%H%M%S")
        rand = secrets.token_hex(2).upper()
        return f"S_{stamp}_{rand}"

    def _add_audit(
        self,
        actor: str,
        actor_role: str,
        action: str,
        lane: str = "",
        turn_id: str = "",
        reason: str = "",
        details: str = "",
    ) -> None:
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO audit_logs(actor, actor_role, action, lane, turn_id, reason, details, created_at)
                VALUES (?,?,?,?,?,?,?,?)
                """,
                (actor, actor_role, action, lane, turn_id, reason, details, utc_now_iso()),
            )

    def _add_alert(
        self,
        severity: str,
        code: str,
        message: str,
        lane: str = "",
        turn_id: str = "",
    ) -> int:
        with self.db.session() as conn:
            cur = conn.execute(
                """
                INSERT INTO alerts(severity, code, lane, message, turn_id, is_resolved, created_at)
                VALUES (?,?,?,?,?,0,?)
                """,
                (severity, code, lane, message, turn_id, utc_now_iso()),
            )
            return int(cur.lastrowid)

    def _get_open_sessions_count(self) -> int:
        with self.db.session() as conn:
            return int(
                conn.execute("SELECT COUNT(*) FROM parking_sessions WHERE status='OPEN'").fetchone()[0]
            )

    def _check_debounce(self, sensor_key: str, bypass_debounce: bool = False) -> bool:
        if bypass_debounce:
            return True
        debounce_ms = float(self.db.get_setting("ir_debounce_ms", "400"))
        now = time.monotonic()
        last = self._last_ir_ts.get(sensor_key, 0.0)
        if (now - last) * 1000.0 < debounce_ms:
            return False
        self._last_ir_ts[sensor_key] = now
        return True

    def _calculate_fee(self, entry_time_iso: str, exit_time_iso: str) -> int:
        settings = self.db.get_settings()
        if settings.get("fee_enabled", "false").lower() != "true":
            return 0
        return calculate_guest_fee(entry_time_iso, exit_time_iso, settings)

    def _finalize_exit_granted_sessions(self) -> int:
        """Đóng các phiên đã được cấp quyền ra (exit_granted=1) khi xe thực sự rời cổng OUT."""
        now = utc_now_iso()
        with self.db.session() as conn:
            cur = conn.execute(
                """
                UPDATE parking_sessions
                SET status='CLOSED', exit_time=COALESCE(exit_time, ?)
                WHERE status='OPEN' AND exit_granted=1
                """,
                (now,),
            )
            return int(cur.rowcount)

    def grant_exit_and_open_out(self, session_id: int) -> dict[str, Any]:
        """Cấp quyền mở barie OUT cho phiên đã thanh toán/miễn phí. Giữ PAID nếu barie lỗi."""
        with self._lane_locks["OUT"]:
            with self.db.session() as conn:
                sess = conn.execute("SELECT * FROM parking_sessions WHERE id=?", (session_id,)).fetchone()
                if not sess:
                    return {"ok": False, "status_code": 404, "error": "Không tìm thấy phiên gửi xe"}
                if sess["status"] == "CLOSED":
                    return {"ok": True, "already_closed": True}
                if sess["payment_status"] not in ("PAID", "WAIVED", "FREE_MONTHLY"):
                    return {"ok": False, "status_code": 402, "error": "Phiên chưa hoàn tất thanh toán"}

                # Chốt an toàn lần cuối ngay trước khi mở barrier. Điều này ngăn QR cũ,
                # thanh toán tiền mặt hoặc thao tác retry mở cổng nếu lượt OUT mới nhất
                # không có OCR hợp lệ hoặc biển số không khớp phiên gửi xe.
                latest_out_turn = conn.execute(
                    """
                    SELECT * FROM gate_turns
                    WHERE lane='OUT'
                    ORDER BY detected_at DESC, rowid DESC
                    LIMIT 1
                    """
                ).fetchone()
                plate_in_norm = normalize_plate(
                    sess["plate_in_norm"] or sess["plate_in"]
                )
                plate_out_norm = normalize_plate(
                    latest_out_turn["plate_text"] if latest_out_turn else ""
                )
                ocr_threshold = float(self.db.get_setting("ocr_out_confidence_threshold", "0.70"))
                if (
                    latest_out_turn is None
                    or latest_out_turn["session_id"] != session_id
                    or not latest_out_turn["image_saved"]
                    or not latest_out_turn["plate_read"]
                    or not plate_in_norm
                    or not plate_out_norm
                    or plate_out_norm != plate_in_norm
                    or float(latest_out_turn["confidence"] or 0.0) < ocr_threshold
                ):
                    return {
                        "ok": False,
                        "status_code": 409,
                        "error": "Không thể mở barrier OUT: lượt nhận diện biển số mới nhất không hợp lệ hoặc không khớp biển số lúc vào. Cần nhân viên kiểm tra.",
                    }

                conn.execute("UPDATE parking_sessions SET exit_granted=1 WHERE id=?", (session_id,))

            tid = self.active_turn_ids.get("OUT")
            barrier_res = self.esp32.send_barrier_command("OUT", "OPEN", turn_id=tid)
            if not barrier_res.ok:
                self._add_alert(
                    "ERROR",
                    "BARRIER_OUT_ERROR",
                    f"Đã thanh toán nhưng lỗi mở barie OUT: {barrier_res.reason}",
                    lane="OUT",
                    turn_id=tid or "",
                )
                self._emit_event("barrier_error", {"lane": "OUT", "session_id": session_id, "error": barrier_res.reason})
                return {
                    "ok": False,
                    "status_code": 503,
                    "paid_preserved": True,
                    "error": barrier_res.reason,
                }

            if tid:
                with self.db.session() as conn:
                    conn.execute(
                        "UPDATE gate_turns SET decision='AUTO_APPROVED', decision_reason='Đã thanh toán — mở barie OUT' WHERE turn_id=?",
                        (tid,),
                    )
            self._schedule_auto_close("OUT")
            self._emit_event("exit_approved", {"lane": "OUT", "session_id": session_id})
            return {"ok": True, "barrier_opened": True, "session_id": session_id}

    def confirm_vehicle_exited(self, session_id: int, actor: str, actor_role: str) -> dict[str, Any]:
        """Cho phép Staff xác nhận xe đã qua cổng OUT khi test không có cảm biến IR OUT."""
        with self._lane_locks["OUT"]:
            now = utc_now_iso()
            with self.db.session() as conn:
                sess = conn.execute("SELECT * FROM parking_sessions WHERE id=?", (session_id,)).fetchone()
                if not sess:
                    return {"ok": False, "status_code": 404, "error": "Không tìm thấy phiên"}
                if sess["status"] == "CLOSED":
                    return {"ok": True, "already_closed": True}
                if not sess["exit_granted"]:
                    return {"ok": False, "status_code": 402, "error": "Phiên chưa được cấp quyền ra"}
                conn.execute(
                    "UPDATE parking_sessions SET status='CLOSED', exit_time=COALESCE(exit_time, ?) WHERE id=?",
                    (now, session_id),
                )
            self._add_audit(actor, actor_role, "CONFIRM_VEHICLE_EXITED", lane="OUT", details=f"session_id={session_id}")
            self._emit_event("session_closed", {"session_id": session_id})
            return {"ok": True, "session_id": session_id, "status": "CLOSED"}

    # ---------- Gate IR ----------
    def on_gate_ir(
        self,
        lane: str,
        detected: bool,
        plate_hint: str | None = None,
        camera_offline: bool = False,
        bypass_debounce: bool = False,
        immediate_close: bool = True,
    ) -> dict[str, Any]:
        lane = lane.upper()
        if lane not in ("IN", "OUT"):
            return {"ok": False, "error": "Làn không hợp lệ"}

        with self._lane_locks[lane]:
            if not self._check_debounce(f"GATE_{lane}", bypass_debounce=bypass_debounce):
                return {"ok": True, "debounced": True, "lane": lane}

            self.esp32.ir_gates[lane] = detected

            if detected:
                # Nếu barie đang mở và vẫn còn xe trong vùng IR, hủy timer đóng để giữ barie mở
                if self.esp32.barriers.get(lane) == "OPEN":
                    with self._timer_lock:
                        t = self._close_timers.get(lane)
                        if t is not None:
                            t.cancel()
                            self._close_timers[lane] = None
                    self._emit_event("gate_ir", {"lane": lane, "detected": True, "turn_id": self.active_turn_ids.get(lane)})
                    return {"ok": True, "detected": True, "barrier_kept_open": True}
                # Nếu đang có lượt chưa hoàn tất trên làn này, không tạo lượt mới đè lên
                current_tid = self.active_turn_ids[lane]
                if current_tid:
                    with self.db.session() as conn:
                        row = conn.execute(
                            "SELECT turn_id, decision FROM gate_turns WHERE turn_id=?", (current_tid,)
                        ).fetchone()
                    if row and row["decision"] == "PENDING_CARD":
                        self._emit_event("gate_ir", {"lane": lane, "detected": True, "turn_id": current_tid})
                        return {"ok": True, "turn_id": current_tid, "existing": True}

                turn_id = self._new_turn_id(lane)
                now = utc_now_iso()
                live_cam_online = (
                    self.alpr.camera_manager is not None and self.alpr.camera_manager.is_online(lane)
                )
                if live_cam_online and not plate_hint:
                    # Webcam thật đang chạy: chờ quẹt thẻ mới chụp & cắt biển số bằng best.pt
                    alpr_res = ALPRResult(
                        image_saved=False,
                        plate_read=False,
                        plate_text="",
                        confidence=0.0,
                        image_path=None,
                        crop_path=None,
                    )
                else:
                    alpr_res = self.alpr.capture_and_recognize(
                        turn_id=turn_id,
                        lane=lane,
                        plate_override=plate_hint or "",
                        confidence_override=0.0 if not plate_hint else 0.96,
                        camera_offline=camera_offline,
                        unreadable=not bool(plate_hint),
                    )
                with self.db.session() as conn:
                    conn.execute(
                        """
                        INSERT INTO gate_turns(
                            turn_id, lane, detected_at, image_saved, plate_read,
                            plate_text, confidence, image_path, crop_path, decision, decision_reason
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            turn_id,
                            lane,
                            now,
                            1 if alpr_res.image_saved else 0,
                            1 if alpr_res.plate_read else 0,
                            alpr_res.plate_text,
                            alpr_res.confidence,
                            alpr_res.image_path,
                            alpr_res.crop_path,
                            "PENDING_CARD",
                            "Chờ khách quẹt thẻ RFID",
                        ),
                    )
                self.active_turn_ids[lane] = turn_id
                self._emit_event("gate_ir", {"lane": lane, "detected": True, "turn_id": turn_id})
                return {"ok": True, "turn_id": turn_id, "decision": "PENDING_CARD"}

            else:
                # IR trống trở lại -> nếu barrier đang mở:
                # Khi chạy phần cứng thật (immediate_close=False), đợi 2 giây (in_close_delay_seconds / out_close_delay_seconds) rồi mới đóng
                closed = False
                if self.esp32.barriers[lane] == "OPEN":
                    if lane in ("IN", "OUT") and not immediate_close:
                        delay_key = "out_close_delay_seconds" if lane == "OUT" else "in_close_delay_seconds"
                        close_delay = float(self.db.get_setting(delay_key, "2.0"))
                        if close_delay > 0:
                            self._schedule_auto_close(lane, delay_override=close_delay)
                            self._emit_event("gate_ir", {"lane": lane, "detected": False, "closing_in_seconds": close_delay})
                            return {"ok": True, "detected": False, "barrier_closed": False, "closing_in_seconds": close_delay}
                    hold_sec = float(self.db.get_setting("barrier_hold_seconds", "5.0"))
                    opened_at = self.esp32.barrier_opened_at.get(lane)
                    if bypass_debounce or opened_at is None or (time.monotonic() - opened_at) >= hold_sec:
                        res = self.esp32.send_barrier_command(lane, "CLOSE", turn_id=self.active_turn_ids[lane])
                        closed = res.ok
                        if closed:
                            if lane == "OUT":
                                self._finalize_exit_granted_sessions()
                            self.active_turn_ids[lane] = None
                else:
                    # Xe lùi khỏi vùng quan sát khi chưa quẹt thẻ -> giữ lịch sử hoặc hủy lượt PENDING_CARD
                    tid = self.active_turn_ids[lane]
                    if tid:
                        with self.db.session() as conn:
                            row = conn.execute(
                                "SELECT decision FROM gate_turns WHERE turn_id=?", (tid,)
                            ).fetchone()
                            if row and row["decision"] == "PENDING_CARD":
                                conn.execute(
                                    "UPDATE gate_turns SET decision='CANCELLED', decision_reason=? WHERE turn_id=?",
                                    ("Xe rời vùng cảm biến trước khi quẹt thẻ", tid),
                                )
                                self.active_turn_ids[lane] = None

                self._emit_event("gate_ir", {"lane": lane, "detected": False, "barrier_closed": closed})
                return {"ok": True, "detected": False, "barrier_closed": closed}

    def try_close_barrier(self, lane: str) -> dict[str, Any]:
        lane = lane.upper()
        with self._lane_locks[lane]:
            if self.esp32.ir_gates.get(lane, False):
                return {"ok": False, "reason": "Cảm biến IR vẫn phát hiện xe trong vùng cổng — giữ barie mở"}
            res = self.esp32.send_barrier_command(lane, "CLOSE", turn_id=self.active_turn_ids[lane])
            if res.ok:
                self.active_turn_ids[lane] = None
                self._emit_event("barrier", {"lane": lane, "state": "CLOSED"})
            return {"ok": res.ok, "reason": res.reason}

    # ---------- RFID Swipe ----------
    def on_rfid(
        self,
        lane: str,
        uid: str,
        plate_override: str | None = None,
        confidence_override: float | None = None,
        camera_offline: bool = False,
        unreadable: bool = False,
    ) -> dict[str, Any]:
        lane = lane.upper()
        uid = uid.strip().upper()
        if lane not in ("IN", "OUT"):
            return {"ok": False, "error": "Làn không hợp lệ"}

        with self._lane_locks[lane]:
            # Kiểm tra lượt hiện tại: chỉ bỏ qua nếu cùng 1 thẻ quẹt lặp ngay sau khi đã duyệt mở cổng;
            # mọi trường hợp thẻ mới hoặc lượt cũ bị PENDING_REVIEW/REJECTED đều tự động làm mới phiên!
            tid = self.active_turn_ids[lane]
            if tid:
                with self.db.session() as conn:
                    existing_turn = conn.execute(
                        "SELECT * FROM gate_turns WHERE turn_id=?", (tid,)
                    ).fetchone()
                if existing_turn and existing_turn["decision"] in ("AUTO_APPROVED", "MANUAL_APPROVED"):
                    if existing_turn["rfid_uid"] == uid:
                        return {
                            "ok": True,
                            "duplicate_ignored": True,
                            "turn_id": tid,
                            "decision": existing_turn["decision"],
                            "reason": "Lượt hiện tại đã xác thực — bỏ qua quẹt thẻ lặp",
                        }
                    tid = None
                elif existing_turn and existing_turn["decision"] != "PENDING_CARD":
                    tid = None

            # Nếu chưa có turn_id (khách quẹt thẻ trực tiếp mà chưa kích IR trước), tạo turn mới
            if not tid:
                tid = self._new_turn_id(lane)
                with self.db.session() as conn:
                    conn.execute(
                        """
                        INSERT INTO gate_turns(turn_id, lane, detected_at, decision, decision_reason)
                        VALUES (?,?,?,?,?)
                        """,
                        (tid, lane, utc_now_iso(), "PENDING_CARD", "Tạo lượt khi quẹt thẻ"),
                    )
                self.active_turn_ids[lane] = tid

            # Lấy thông tin thẻ và phiên đang mở.
            with self.db.session() as conn:
                card = conn.execute("SELECT * FROM rfid_cards WHERE uid=?", (uid,)).fetchone()
                open_session_for_uid = conn.execute(
                    "SELECT * FROM parking_sessions WHERE rfid_uid=? AND status='OPEN' ORDER BY id DESC LIMIT 1",
                    (uid,),
                ).fetchone()

            live_cam_online = (
                self.alpr.camera_manager is not None and self.alpr.camera_manager.is_online(lane)
            )
            if plate_override is None and not unreadable and not live_cam_online:
                # Chỉ cho phép dùng plate_hint để mô phỏng luồng IN.
                # Với OUT tuyệt đối KHÔNG lấy plate_in/plate_hint làm kết quả OCR,
                # vì như vậy sẽ tự tạo ra một kết quả khớp giả dù camera OUT không đọc xe.
                if lane == "IN" and card and card["plate_hint"] and card["plate_hint"] != "—":
                    plate_override = card["plate_hint"]

            settings = self.db.get_settings()
            auto_mode = settings.get("auto_mode", "true").lower() == "true"
            # Ngưỡng OCR riêng cho OUT.
            conf_threshold = (
                float(settings.get("ocr_out_confidence_threshold", "0.70"))
                if lane == "OUT"
                else float(settings.get("ocr_confidence_threshold", "0.85"))
            )
            capacity = int(float(settings.get("capacity", "6")))
            now = utc_now_iso()

            if lane == "IN":
                return self._process_entry_rfid(
                    tid=tid,
                    uid=uid,
                    card=card,
                    open_session_for_uid=open_session_for_uid,
                    plate_override=plate_override,
                    confidence_override=confidence_override,
                    camera_offline=camera_offline,
                    unreadable=unreadable,
                    settings=settings,
                    auto_mode=auto_mode,
                    conf_threshold=conf_threshold,
                    capacity=capacity,
                    now=now,
                )
            else:
                # Làn OUT: chụp ảnh & chạy ALPR trước khi đối chiếu
                alpr_res: ALPRResult = self.alpr.capture_and_recognize(
                    turn_id=tid,
                    lane=lane,
                    plate_override=plate_override,
                    confidence_override=confidence_override,
                    camera_offline=camera_offline,
                    unreadable=unreadable,
                )
                return self._process_exit_rfid(
                    tid=tid,
                    uid=uid,
                    card=card,
                    open_session_for_uid=open_session_for_uid,
                    alpr_res=alpr_res,
                    auto_mode=auto_mode,
                    conf_threshold=conf_threshold,
                    now=now,
                )

    def _process_entry_rfid(
        self,
        tid: str,
        uid: str,
        card: Any,
        open_session_for_uid: Any,
        plate_override: str | None,
        confidence_override: float | None,
        camera_offline: bool,
        unreadable: bool,
        settings: dict[str, str],
        auto_mode: bool,
        conf_threshold: float,
        capacity: int,
        now: str,
    ) -> dict[str, Any]:
        open_count = self._get_open_sessions_count()

        # Kiểm tra bãi đầy (tính theo số phiên đang mở, gồm cả xe đang di chuyển vào ô)
        if open_count >= capacity:
            alpr_res = self.alpr.capture_and_recognize(
                turn_id=tid,
                lane="IN",
                plate_override=plate_override,
                confidence_override=confidence_override,
                camera_offline=camera_offline,
                unreadable=unreadable,
            )
            reason = f"Bãi đã đủ {open_count}/{capacity} xe — không cấp thêm lượt vào"
            with self.db.session() as conn:
                conn.execute(
                    """
                    UPDATE gate_turns
                    SET rfid_uid=?, swiped_at=?, image_saved=?, plate_read=?, plate_text=?,
                        confidence=?, image_path=?, crop_path=?, decision='REJECTED', decision_reason=?
                    WHERE turn_id=?
                    """,
                    (
                        uid,
                        now,
                        1 if alpr_res.image_saved else 0,
                        1 if alpr_res.plate_read else 0,
                        alpr_res.plate_text,
                        alpr_res.confidence,
                        alpr_res.image_path,
                        alpr_res.crop_path,
                        reason,
                        tid,
                    ),
                )
            self._add_alert("WARN", "PARKING_FULL", reason, lane="IN", turn_id=tid)
            self._emit_event("turn_rejected", {"lane": "IN", "turn_id": tid, "reason": reason})
            return {"ok": False, "turn_id": tid, "decision": "REJECTED", "reason": reason}

        # Kiểm tra thẻ & điều kiện mở cổng TRƯỚC khi chụp (vì barie đang che biển số)
        auto_register = settings.get("auto_register_rfid", "true").lower() == "true"

        if not card and auto_register:
            with self.db.session() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO rfid_cards(uid, plate_hint, card_type, status, updated_at) VALUES (?,?,?,?,?)",
                    (uid, plate_override or "—", "Khách vãng lai", "ACTIVE", now),
                )
                card = conn.execute("SELECT * FROM rfid_cards WHERE uid=?", (uid,)).fetchone()

        review_reason = ""
        alert_code = ""
        if not card:
            review_reason = f"Thẻ RFID {uid} chưa đăng ký trong hệ thống"
            alert_code = "UNKNOWN_RFID"
        elif card["status"] != "ACTIVE":
            review_reason = f"Thẻ RFID {uid} đang bị khóa"
            alert_code = "LOCKED_RFID"
        elif open_session_for_uid is not None:
            review_reason = f"Thẻ {uid} đang có phiên gửi xe chưa đóng ({open_session_for_uid['session_code']})"
            alert_code = "DUPLICATE_OPEN_SESSION"
        elif not auto_mode:
            review_reason = "Chế độ AUTO đang tạm dừng — chờ nhân viên xác nhận mở cổng"
            alert_code = "AUTO_PAUSED"

        if review_reason:
            alpr_res = self.alpr.capture_and_recognize(
                turn_id=tid,
                lane="IN",
                plate_override=plate_override,
                confidence_override=confidence_override,
                camera_offline=camera_offline,
                unreadable=unreadable,
            )
            with self.db.session() as conn:
                conn.execute(
                    """
                    UPDATE gate_turns
                    SET rfid_uid=?, swiped_at=?, image_saved=?, plate_read=?, plate_text=?,
                        confidence=?, image_path=?, crop_path=?, decision='PENDING_REVIEW', decision_reason=?
                    WHERE turn_id=?
                    """,
                    (
                        uid,
                        now,
                        1 if alpr_res.image_saved else 0,
                        1 if alpr_res.plate_read else 0,
                        alpr_res.plate_text,
                        alpr_res.confidence,
                        alpr_res.image_path,
                        alpr_res.crop_path,
                        review_reason,
                        tid,
                    ),
                )
            self._add_alert("WARN", alert_code, review_reason, lane="IN", turn_id=tid)
            self._emit_event("turn_review", {"lane": "IN", "turn_id": tid, "reason": review_reason})
            return {"ok": True, "turn_id": tid, "decision": "PENDING_REVIEW", "reason": review_reason}

        # 1. Hợp lệ -> MỞ BARIE IN TRƯỚC để không che biển số
        barrier_res = self.esp32.send_barrier_command("IN", "OPEN", turn_id=tid)
        if barrier_res.ok:
            # Chờ thanh barie nâng lên hết khi đang dùng camera USB thật
            using_live_cam = (
                plate_override is None
                and not unreadable
                and not camera_offline
                and self.alpr.camera_manager is not None
                and self.alpr.camera_manager.is_online("IN")
            )
            if using_live_cam:
                delay_s = float(settings.get("entry_capture_delay_seconds", "0.8"))
                if delay_s > 0:
                    time.sleep(delay_s)

        # 2. Chụp ảnh & nhận diện biển số (best.pt + OCR) SAU KHI barie đã mở
        alpr_res = self.alpr.capture_and_recognize(
            turn_id=tid,
            lane="IN",
            plate_override=plate_override,
            confidence_override=confidence_override,
            camera_offline=camera_offline,
            unreadable=unreadable,
        )

        # Cập nhật plate_hint nếu đọc được biển số mới
        if alpr_res.plate_read and alpr_res.plate_text:
            with self.db.session() as conn:
                conn.execute(
                    "UPDATE rfid_cards SET plate_hint=? WHERE uid=? AND (plate_hint='' OR plate_hint='—')",
                    (alpr_res.plate_text, uid),
                )

        # 3. Xác minh vé tháng bằng CẢ UID và biển số OCR tại cổng IN.
        # Barie IN đã được mở ở trên để camera có thể chụp biển số; nếu UID tháng
        # được dùng cho xe khác, vẫn ghi nhận lượt vào nhưng KHÔNG cấp quyền lợi MONTHLY.
        active_pass = self.payment.get_active_monthly_pass(uid, now)
        customer_type = "GUEST"
        monthly_pass_id = None
        monthly_warning = ""
        monthly_warning_code = ""

        if active_pass:
            registered_plate = str(active_pass.get("plate") or "").strip()
            registered_plate_norm = normalize_plate(
                active_pass.get("plate_norm") or registered_plate
            )
            detected_plate = (
                normalize_plate(alpr_res.plate_text)
                if alpr_res.plate_read and alpr_res.plate_text
                else ""
            )

            if not registered_plate_norm:
                monthly_warning = (
                    f"UID vé tháng {uid} chưa có biển số đăng ký hợp lệ; "
                    "không áp dụng quyền lợi vé tháng cho lượt vào này."
                )
                monthly_warning_code = "MONTHLY_PASS_PLATE_MISSING"
            elif not detected_plate:
                monthly_warning = (
                    f"Không đọc được biển số tại cổng IN cho UID vé tháng {uid} "
                    f"(biển số đăng ký: {registered_plate}); cần nhân viên kiểm tra. "
                    "Tạm thời không áp dụng quyền lợi vé tháng."
                )
                monthly_warning_code = "MONTHLY_ENTRY_OCR_UNREADABLE"
            elif detected_plate != registered_plate_norm:
                monthly_warning = (
                    f"CẢNH BÁO SAI LỆCH THẺ THÁNG: UID {uid} đã đăng ký cho biển số "
                    f"{registered_plate}, nhưng camera IN nhận diện {alpr_res.plate_text}. "
                    "Barie IN đã mở để xe đi qua và ghi nhận lượt gửi, nhưng lượt này "
                    "được tính là khách vãng lai, không hưởng quyền lợi vé tháng. "
                    "Yêu cầu nhân viên kiểm tra."
                )
                monthly_warning_code = "MONTHLY_CARD_PLATE_MISMATCH"
            else:
                customer_type = "MONTHLY"
                monthly_pass_id = active_pass["id"]

        tariff_snapshot = json.dumps(
            {
                "fee_first_2h": int(float(settings.get("fee_first_2h", "5000"))),
                "fee_per_extra_h": int(float(settings.get("fee_per_extra_h", "3000"))),
                "fee_daily_max": int(float(settings.get("fee_daily_max", "30000"))),
            }
        )

        # Mở 1 phiên gửi xe & lên lịch tự đóng barie sau khi giữ xe đi qua
        session_code = self._new_session_code()
        with self.db.session() as conn:
            cur = conn.execute(
                """
                INSERT INTO parking_sessions(
                    session_code, rfid_uid, plate_in, plate_in_norm,
                    image_in_path, crop_in_path, entry_time, status,
                    customer_type, monthly_pass_id, tariff_snapshot, notes
                ) VALUES (?,?,?,?,?,?,?,'OPEN',?,?,?,?)
                """,
                (
                    session_code,
                    uid,
                    alpr_res.plate_text,
                    normalize_plate(alpr_res.plate_text),
                    alpr_res.image_path,
                    alpr_res.crop_path,
                    now,
                    customer_type,
                    monthly_pass_id,
                    tariff_snapshot,
                    monthly_warning,
                ),
            )
            session_id = int(cur.lastrowid)
            entry_decision_reason = (
                monthly_warning
                if monthly_warning
                else "Đã mở barie IN rồi chụp nhận diện biển số; UID và biển số vé tháng hợp lệ"
                if customer_type == "MONTHLY"
                else "Đã mở barie IN rồi chụp nhận diện biển số"
            )
            conn.execute(
                """
                UPDATE gate_turns
                SET rfid_uid=?, swiped_at=?, image_saved=?, plate_read=?, plate_text=?,
                    confidence=?, image_path=?, crop_path=?, decision='AUTO_APPROVED',
                    decision_reason=?, session_id=?
                WHERE turn_id=?
                """,
                (
                    uid,
                    now,
                    1 if alpr_res.image_saved else 0,
                    1 if alpr_res.plate_read else 0,
                    alpr_res.plate_text,
                    alpr_res.confidence,
                    alpr_res.image_path,
                    alpr_res.crop_path,
                    entry_decision_reason,
                    session_id,
                    tid,
                ),
            )

        if monthly_warning:
            alert_id = self._add_alert(
                "WARN",
                monthly_warning_code,
                monthly_warning,
                lane="IN",
                turn_id=tid,
            )
            self._add_audit(
                actor="SYSTEM",
                actor_role="system",
                action=monthly_warning_code,
                lane="IN",
                turn_id=tid,
                reason="UID vé tháng không khớp biển số OCR tại cổng IN",
                details=(
                    f"uid={uid}; registered_plate={active_pass.get('plate', '') if active_pass else ''}; "
                    f"detected_plate={alpr_res.plate_text}; session_id={session_id}; alert_id={alert_id}"
                ),
            )
            self._emit_event(
                "monthly_card_plate_mismatch",
                {
                    "lane": "IN",
                    "turn_id": tid,
                    "session_id": session_id,
                    "uid": uid,
                    "registered_plate": active_pass.get("plate", "") if active_pass else "",
                    "detected_plate": alpr_res.plate_text,
                    "customer_type": "GUEST",
                    "warning": monthly_warning,
                },
            )

        if barrier_res.ok:
            # Với phần cứng thật (ESP32 UART): KHÔNG đóng theo thời gian kể từ lúc quẹt thẻ.
            # Chỉ bắt đầu đếm 2 giây để đóng khi cảm biến IR IN báo hết xe (GATE_IR detected=False).
            if not self.esp32.enable_serial:
                self._schedule_auto_close("IN")
        self._emit_event(
            "entry_approved",
            {
                "lane": "IN",
                "turn_id": tid,
                "session_code": session_code,
                "plate": alpr_res.plate_text,
                "customer_type": customer_type,
                "warning": monthly_warning,
            },
        )
        return {
            "ok": True,
            "turn_id": tid,
            "decision": "AUTO_APPROVED",
            "session_code": session_code,
            "plate": alpr_res.plate_text,
            "customer_type": customer_type,
            "monthly_pass_applied": customer_type == "MONTHLY",
            "warning": monthly_warning or None,
            "barrier_opened": barrier_res.ok,
        }

    def _process_exit_rfid(
        self,
        tid: str,
        uid: str,
        card: Any,
        open_session_for_uid: Any,
        alpr_res: ALPRResult,
        auto_mode: bool,
        conf_threshold: float,
        now: str,
    ) -> dict[str, Any]:
        settings = self.db.get_settings()

        review_reason = ""
        alert_code = ""

        # OUT luôn phải xác thực cả RFID lẫn biển số. Không phụ thuộc cấu hình
        # strict_plate_match/require_ocr_pass vì đây là điều kiện an toàn cốt lõi.
        if open_session_for_uid is None:
            review_reason = f"Thẻ {uid} không có phiên gửi xe đang mở"
            alert_code = "NO_OPEN_SESSION"
        elif not alpr_res.image_saved:
            review_reason = alpr_res.error or "Không chụp được ảnh từ camera OUT"
            alert_code = "CAMERA_ERROR"
        elif not alpr_res.plate_read or not normalize_plate(alpr_res.plate_text):
            review_reason = alpr_res.error or "Camera OUT không đọc được biển số — từ chối mở barrier tự động"
            alert_code = "OUT_PLATE_UNREADABLE"
        elif alpr_res.confidence < conf_threshold:
            review_reason = (
                f"Độ tin cậy OCR cổng OUT thấp "
                f"({alpr_res.confidence * 100:.1f}% < {conf_threshold * 100:.1f}%)"
            )
            alert_code = "LOW_OCR_CONFIDENCE"
        else:
            # So sánh với biển số đã được ghi nhận ở thời điểm xe vào.
            # Không fallback sang plate_hint của thẻ: phiên xe phải có biển số IN.
            plate_in_raw = open_session_for_uid["plate_in"] or ""
            plate_in_norm = normalize_plate(
                open_session_for_uid["plate_in_norm"] or plate_in_raw
            )
            plate_out_norm = normalize_plate(alpr_res.plate_text)

            if not plate_in_norm:
                review_reason = (
                    "Phiên gửi xe không có biển số IN hợp lệ — cần nhân viên kiểm tra"
                )
                alert_code = "ENTRY_PLATE_MISSING"
            elif plate_out_norm != plate_in_norm:
                review_reason = (
                    f"Biển số OUT ({alpr_res.plate_text}) không khớp "
                    f"biển số IN ({plate_in_raw}) của phiên gửi xe"
                )
                alert_code = "PLATE_MISMATCH"

        # Vé tháng cũng phải khớp biển số đã đăng ký; không được dùng vé tháng
        # để bỏ qua kiểm tra biển số IN/OUT.
        if not review_reason and open_session_for_uid is not None:
            customer_type = (
                open_session_for_uid["customer_type"]
                if "customer_type" in open_session_for_uid.keys()
                else "GUEST"
            )
            if customer_type == "MONTHLY":
                mp_id = (
                    open_session_for_uid["monthly_pass_id"]
                    if "monthly_pass_id" in open_session_for_uid.keys()
                    else None
                )
                with self.db.session() as conn:
                    mp = (
                        conn.execute("SELECT * FROM monthly_passes WHERE id=?", (mp_id,)).fetchone()
                        if mp_id
                        else conn.execute("SELECT * FROM monthly_passes WHERE rfid_uid=?", (uid,)).fetchone()
                    )
                if not mp:
                    review_reason = f"Không tìm thấy thông tin vé tháng đang liên kết với thẻ {uid}"
                    alert_code = "MONTHLY_PASS_NOT_FOUND"
                else:
                    mp_plate_norm = mp["plate_norm"] or normalize_plate(mp["plate"])
                    if normalize_plate(alpr_res.plate_text) != mp_plate_norm:
                        review_reason = (
                            f"Thẻ tháng {uid} đăng ký biển số {mp['plate']} — "
                            f"biển số OUT ({alpr_res.plate_text}) không khớp"
                        )
                        alert_code = "MONTHLY_PLATE_MISMATCH"

        if not review_reason and not auto_mode:
            review_reason = "Chế độ AUTO đang tạm dừng — chờ nhân viên xác nhận mở cổng OUT"
            alert_code = "AUTO_PAUSED"

        if review_reason:
            with self.db.session() as conn:
                conn.execute(
                    """
                    UPDATE gate_turns
                    SET rfid_uid=?, swiped_at=?, image_saved=?, plate_read=?, plate_text=?,
                        confidence=?, image_path=?, crop_path=?, decision='PENDING_REVIEW',
                        decision_reason=?, session_id=?
                    WHERE turn_id=?
                    """,
                    (
                        uid,
                        now,
                        1 if alpr_res.image_saved else 0,
                        1 if alpr_res.plate_read else 0,
                        alpr_res.plate_text,
                        alpr_res.confidence,
                        alpr_res.image_path,
                        alpr_res.crop_path,
                        review_reason,
                        open_session_for_uid["id"] if open_session_for_uid else None,
                        tid,
                    ),
                )
            self._add_alert("WARN", alert_code, review_reason, lane="OUT", turn_id=tid)
            self._emit_event("turn_review", {"lane": "OUT", "turn_id": tid, "reason": review_reason})
            return {"ok": True, "turn_id": tid, "decision": "PENDING_REVIEW", "reason": review_reason}

        fee_enabled = settings.get("fee_enabled", "true").lower() == "true"
        customer_type = open_session_for_uid["customer_type"] if "customer_type" in open_session_for_uid.keys() else "GUEST"

        # Chỉ lưu biển số OUT sau khi đã vượt qua toàn bộ kiểm tra.
        # Đồng thời gắn turn_id với session để bước cấp quyền mở barrier có thể
        # kiểm tra lại kết quả OCR mới nhất, kể cả khi thanh toán diễn ra sau đó.
        with self.db.session() as conn:
            conn.execute(
                """
                UPDATE parking_sessions
                SET plate_out=?, plate_out_norm=?, image_out_path=?, crop_out_path=?
                WHERE id=? AND status='OPEN'
                """,
                (
                    alpr_res.plate_text,
                    normalize_plate(alpr_res.plate_text),
                    alpr_res.image_path,
                    alpr_res.crop_path,
                    open_session_for_uid["id"],
                ),
            )
            conn.execute(
                """
                UPDATE gate_turns
                SET rfid_uid=?, swiped_at=?, image_saved=?, plate_read=?, plate_text=?,
                    confidence=?, image_path=?, crop_path=?, session_id=?
                WHERE turn_id=?
                """,
                (
                    uid,
                    now,
                    1 if alpr_res.image_saved else 0,
                    1 if alpr_res.plate_read else 0,
                    alpr_res.plate_text,
                    alpr_res.confidence,
                    alpr_res.image_path,
                    alpr_res.crop_path,
                    open_session_for_uid["id"],
                    tid,
                ),
            )

        # Trường hợp 1: Vé tháng hợp lệ lúc vào (miễn phí, không tạo giao dịch 0đ) hoặc đang tắt thu phí
        if customer_type == "MONTHLY" or not fee_enabled:
            pay_status = "FREE_MONTHLY" if customer_type == "MONTHLY" else "PAID"
            reason_txt = "Vé tháng hợp lệ — miễn phí, mở barie OUT" if customer_type == "MONTHLY" else "Hợp lệ — tự động mở barie OUT"
            with self.db.session() as conn:
                conn.execute(
                    """
                    UPDATE parking_sessions
                    SET exit_time=?, fee_amount=0, payment_status=?, exit_granted=1, status='CLOSED'
                    WHERE id=? AND status='OPEN'
                    """,
                    (now, pay_status, open_session_for_uid["id"]),
                )
                conn.execute(
                    """
                    UPDATE gate_turns
                    SET rfid_uid=?, swiped_at=?, image_saved=?, plate_read=?, plate_text=?,
                        confidence=?, image_path=?, crop_path=?, decision='AUTO_APPROVED',
                        decision_reason=?, session_id=?
                    WHERE turn_id=?
                    """,
                    (
                        uid,
                        now,
                        1 if alpr_res.image_saved else 0,
                        1 if alpr_res.plate_read else 0,
                        alpr_res.plate_text,
                        alpr_res.confidence,
                        alpr_res.image_path,
                        alpr_res.crop_path,
                        reason_txt,
                        open_session_for_uid["id"],
                        tid,
                    ),
                )
            barrier_res = self.esp32.send_barrier_command("OUT", "OPEN", turn_id=tid)
            if barrier_res.ok:
                self._schedule_auto_close("OUT")
            self._emit_event(
                "exit_approved",
                {
                    "lane": "OUT",
                    "turn_id": tid,
                    "session_code": open_session_for_uid["session_code"],
                    "plate": alpr_res.plate_text,
                    "customer_type": customer_type,
                },
            )
            return {
                "ok": True,
                "turn_id": tid,
                "decision": "AUTO_APPROVED",
                "session_code": open_session_for_uid["session_code"],
                "plate": alpr_res.plate_text,
                "fee": 0,
                "customer_type": customer_type,
                "barrier_opened": barrier_res.ok,
            }

        # Trường hợp 2: Khách vãng lai đã thanh toán / miễn phí trước đó (ví dụ thử mở lại barie khi lỗi)
        if open_session_for_uid["payment_status"] in ("PAID", "WAIVED"):
            grant_res = self.grant_exit_and_open_out(open_session_for_uid["id"])
            return {
                "ok": grant_res.get("ok", False),
                "turn_id": tid,
                "decision": "AUTO_APPROVED",
                "session_code": open_session_for_uid["session_code"],
                "plate": alpr_res.plate_text,
                "fee": open_session_for_uid["fee_amount"],
                "already_paid": True,
                "barrier_opened": grant_res.get("barrier_opened", False),
                "error": grant_res.get("error"),
            }

        # Trường hợp 3: Khách vãng lai chưa thanh toán -> Tạo yêu cầu QR Sandbox, CHƯA mở barie OUT
        pay_res = self.payment.create_or_get_exit_payment(open_session_for_uid["id"], method="QR_SANDBOX")
        tx = pay_res.get("transaction") or {}
        fee = int(tx.get("amount", 0))
        with self.db.session() as conn:
            conn.execute(
                """
                UPDATE gate_turns
                SET rfid_uid=?, swiped_at=?, image_saved=?, plate_read=?, plate_text=?,
                    confidence=?, image_path=?, crop_path=?, decision='PENDING_REVIEW',
                    decision_reason=?, session_id=?
                WHERE turn_id=?
                """,
                (
                    uid,
                    now,
                    1 if alpr_res.image_saved else 0,
                    1 if alpr_res.plate_read else 0,
                    alpr_res.plate_text,
                    alpr_res.confidence,
                    alpr_res.image_path,
                    alpr_res.crop_path,
                    f"Chờ thanh toán phí gửi xe: {fee:,}đ",
                    open_session_for_uid["id"],
                    tid,
                ),
            )
        self._emit_event(
            "payment_required",
            {
                "lane": "OUT",
                "turn_id": tid,
                "session_id": open_session_for_uid["id"],
                "tx_code": tx.get("tx_code"),
                "amount": fee,
            },
        )
        return {
            "ok": True,
            "turn_id": tid,
            "decision": "PAYMENT_REQUIRED",
            "session_id": open_session_for_uid["id"],
            "session_code": open_session_for_uid["session_code"],
            "plate": alpr_res.plate_text,
            "fee": fee,
            "tx_code": tx.get("tx_code"),
            "barrier_opened": False,
        }

    # ---------- Parking Slots P01-P06 ----------
    def on_slot_ir(self, slot_id: str, occupied: bool, bypass_debounce: bool = False) -> dict[str, Any]:
        slot_id = slot_id.upper()
        if slot_id not in ("P01", "P02", "P03", "P04", "P05", "P06"):
            return {"ok": False, "error": "Mã ô đỗ không hợp lệ"}

        with self._slot_lock:
            if not self._check_debounce(f"SLOT_{slot_id}", bypass_debounce=bypass_debounce):
                return {"ok": True, "debounced": True, "slot_id": slot_id}

            new_status = "OCCUPIED" if occupied else "EMPTY"
            with self.db.session() as conn:
                conn.execute(
                    "UPDATE parking_slots SET status=?, updated_at=? WHERE slot_id=?",
                    (new_status, utc_now_iso(), slot_id),
                )
            self._emit_event("slot_update", {"slot_id": slot_id, "status": new_status})
            return {"ok": True, "slot_id": slot_id, "status": new_status}

    # ---------- Manual Control & Turn Resolution ----------
    def manual_barrier(
        self, lane: str, action: str, actor: str, actor_role: str, reason: str
    ) -> dict[str, Any]:
        lane = lane.upper()
        action = action.upper()
        if not reason or not reason.strip():
            return {"ok": False, "status_code": 400, "error": "Bắt buộc nhập lý do thao tác thủ công"}

        if not self.esp32.connected:
            return {
                "ok": False,
                "status_code": 503,
                "error": "Mất kết nối ESP32 — ngừng nhận lệnh điều khiển cổng",
            }

        if action == "CLOSE" and self.esp32.ir_gates.get(lane, False):
            return {
                "ok": False,
                "status_code": 409,
                "error": f"Cảm biến IR cổng {lane} vẫn đang phát hiện xe — không thể đóng barie",
            }

        res = self.esp32.send_barrier_command(lane, action, turn_id=self.active_turn_ids.get(lane))
        if not res.ok:
            return {"ok": False, "status_code": 503, "error": res.reason}

        if action == "CLOSE":
            self.active_turn_ids[lane] = None

        self._add_audit(
            actor=actor,
            actor_role=actor_role,
            action=f"MANUAL_BARRIER_{action}",
            lane=lane,
            turn_id=self.active_turn_ids.get(lane) or "",
            reason=reason.strip(),
        )
        self._emit_event("manual_barrier", {"lane": lane, "action": action, "actor": actor})
        return {"ok": True, "lane": lane, "barrier_state": self.esp32.barriers[lane]}

    def resolve_turn(
        self,
        turn_id: str,
        decision: str,
        actor: str,
        actor_role: str,
        reason: str,
        override_plate: str | None = None,
        payment_method: str = "",
    ) -> dict[str, Any]:
        decision = decision.upper()
        if decision not in ("APPROVE", "REJECT", "CANCEL"):
            return {"ok": False, "status_code": 400, "error": "Quyết định không hợp lệ (APPROVE/REJECT/CANCEL)"}
        if not reason or not reason.strip():
            return {"ok": False, "status_code": 400, "error": "Bắt buộc nhập lý do xử lý lượt"}

        with self.db.session() as conn:
            turn = conn.execute("SELECT * FROM gate_turns WHERE turn_id=?", (turn_id,)).fetchone()
        if not turn:
            return {"ok": False, "status_code": 404, "error": "Không tìm thấy lượt"}

        lane = turn["lane"]
        with self._lane_locks[lane]:
            now = utc_now_iso()
            plate_final = (override_plate or turn["plate_text"] or "").strip().upper()

            if decision in ("REJECT", "CANCEL"):
                db_decision = "REJECTED" if decision == "REJECT" else "CANCELLED"
                with self.db.session() as conn:
                    conn.execute(
                        """
                        UPDATE gate_turns
                        SET decision=?, decision_reason=?, resolved_by=?, resolved_at=?
                        WHERE turn_id=?
                        """,
                        (db_decision, reason.strip(), actor, now, turn_id),
                    )
                    conn.execute(
                        "UPDATE alerts SET is_resolved=1, resolved_by=?, resolved_at=? WHERE turn_id=?",
                        (actor, now, turn_id),
                    )
                if self.active_turn_ids[lane] == turn_id:
                    self.active_turn_ids[lane] = None
                self._add_audit(actor, actor_role, f"TURN_{db_decision}", lane=lane, turn_id=turn_id, reason=reason.strip())
                self._emit_event("turn_resolved", {"turn_id": turn_id, "decision": db_decision})
                return {"ok": True, "turn_id": turn_id, "decision": db_decision}

            # APPROVE
            if not self.esp32.connected:
                return {
                    "ok": False,
                    "status_code": 503,
                    "error": "Mất kết nối ESP32 — không thể mở barie",
                }

            session_id = turn["session_id"]
            if lane == "IN":
                capacity = int(float(self.db.get_setting("capacity", "6")))
                if self._get_open_sessions_count() >= capacity:
                    return {"ok": False, "status_code": 409, "error": "Bãi đã đầy (6/6), không thể duyệt vào"}
                session_code = self._new_session_code()
                with self.db.session() as conn:
                    cur = conn.execute(
                        """
                        INSERT INTO parking_sessions(
                            session_code, rfid_uid, plate_in, plate_in_norm,
                            image_in_path, crop_in_path, entry_time, status, notes
                        ) VALUES (?,?,?,?,?,?,?,'OPEN',?)
                        """,
                        (
                            session_code,
                            turn["rfid_uid"] or f"MANUAL_{turn_id[-6:]}",
                            plate_final,
                            normalize_plate(plate_final),
                            turn["image_path"],
                            turn["crop_path"],
                            now,
                            f"Duyệt thủ công bởi {actor}: {reason.strip()}",
                        ),
                    )
                    session_id = int(cur.lastrowid)
            else:
                # OUT
                with self.db.session() as conn:
                    if session_id:
                        sess = conn.execute("SELECT * FROM parking_sessions WHERE id=?", (session_id,)).fetchone()
                    elif turn["rfid_uid"]:
                        sess = conn.execute(
                            "SELECT * FROM parking_sessions WHERE rfid_uid=? AND status='OPEN' ORDER BY id DESC LIMIT 1",
                            (turn["rfid_uid"],),
                        ).fetchone()
                    else:
                        sess = None

                    if sess and sess["status"] == "OPEN":
                        session_id = sess["id"]
                        fee = self._calculate_fee(sess["entry_time"], now)
                        conn.execute(
                            """
                            UPDATE parking_sessions
                            SET plate_out=?, plate_out_norm=?, image_out_path=?, crop_out_path=?,
                                exit_time=?, fee_amount=?, payment_status='CONFIRMED',
                                payment_method=?, status='CLOSED', notes=?
                            WHERE id=?
                            """,
                            (
                                plate_final,
                                normalize_plate(plate_final),
                                turn["image_path"],
                                turn["crop_path"],
                                now,
                                fee,
                                payment_method or "Thủ công",
                                f"Duyệt ra bởi {actor}: {reason.strip()}",
                                session_id,
                            ),
                        )

            with self.db.session() as conn:
                conn.execute(
                    """
                    UPDATE gate_turns
                    SET plate_text=?, decision='MANUAL_APPROVED', decision_reason=?,
                        session_id=?, resolved_by=?, resolved_at=?
                    WHERE turn_id=?
                    """,
                    (plate_final, reason.strip(), session_id, actor, now, turn_id),
                )
                conn.execute(
                    "UPDATE alerts SET is_resolved=1, resolved_by=?, resolved_at=? WHERE turn_id=?",
                    (actor, now, turn_id),
                )

            self.esp32.send_barrier_command(lane, "OPEN", turn_id=turn_id)
            self._add_audit(
                actor,
                actor_role,
                "TURN_MANUAL_APPROVED",
                lane=lane,
                turn_id=turn_id,
                reason=reason.strip(),
                details=f"plate={plate_final}",
            )
            self._emit_event("turn_resolved", {"turn_id": turn_id, "decision": "MANUAL_APPROVED"})
            return {"ok": True, "turn_id": turn_id, "decision": "MANUAL_APPROVED", "session_id": session_id}

    # ---------- ESP32 Disconnect / Reconnect ----------
    def on_esp32_disconnect(self) -> dict[str, Any]:
        self.esp32.disconnect()
        now = utc_now_iso()
        with self.db.session() as conn:
            conn.execute("UPDATE parking_slots SET status='UNKNOWN', updated_at=?", (now,))
        self._add_alert(
            "ERROR",
            "ESP32_DISCONNECTED",
            "Mất tín hiệu ESP32 — các ô chuyển sang Chưa xác định và khóa lệnh barie",
        )
        self._emit_event("esp32_disconnected", {})
        return {"ok": True, "esp32_connected": False}

    def on_esp32_reconnect(self, slot_states: dict[str, bool] | None = None, from_hardware: bool = False) -> dict[str, Any]:
        if not from_hardware:
            self.esp32.reconnect()
        else:
            self.esp32.connected = True
            self.esp32.last_heartbeat = utc_now_iso()
        now = utc_now_iso()
        states = slot_states or {f"P0{i}": False for i in range(1, 7)}
        with self.db.session() as conn:
            for slot_id in [f"P0{i}" for i in range(1, 7)]:
                occ = bool(states.get(slot_id, False))
                conn.execute(
                    "UPDATE parking_slots SET status=?, updated_at=? WHERE slot_id=?",
                    ("OCCUPIED" if occ else "EMPTY", now, slot_id),
                )
            conn.execute(
                "UPDATE alerts SET is_resolved=1, resolved_by='SYSTEM', resolved_at=? WHERE code='ESP32_DISCONNECTED' AND is_resolved=0",
                (now,),
            )
        self._emit_event("esp32_reconnected", {"slots": states})
        return {"ok": True, "esp32_connected": True, "slots": states}

    # ---------- UART Event Ingestion ----------
    def handle_esp32_event(self, msg: dict[str, Any]) -> None:
        ev = str(msg.get("event", "")).upper()
        if ev == "SLOT_IR":
            slot_id = str(msg.get("slot_id", "")).upper()
            occupied = bool(msg.get("occupied", False))
            self.on_slot_ir(slot_id, occupied, bypass_debounce=True)
        elif ev == "GATE_IR":
            lane = str(msg.get("lane", "")).upper()
            detected = bool(msg.get("detected", False))
            self.on_gate_ir(lane, detected, bypass_debounce=True, immediate_close=False)
        elif ev == "RFID":
            lane = str(msg.get("lane", "")).upper()
            uid = str(msg.get("uid", "")).strip().upper()
            if uid:
                self.on_rfid(lane, uid)
        elif ev == "SLOT_SNAPSHOT":
            slots = msg.get("slots")
            if isinstance(slots, dict):
                self.on_esp32_reconnect(slots, from_hardware=True)
        elif ev == "HEARTBEAT":
            self.esp32.last_heartbeat = utc_now_iso()
            if not self.esp32.connected:
                self.esp32.connected = True
                self._emit_event("esp32_heartbeat", {"connected": True})
        elif ev == "BARRIER_ACK":
            lane = str(msg.get("lane", "")).upper()
            action = str(msg.get("action", "")).upper()
            if lane in ("IN", "OUT") and action in ("OPEN", "CLOSE"):
                self.esp32.barriers[lane] = "OPEN" if action == "OPEN" else "CLOSED"
                self._emit_event("barrier_ack", {"lane": lane, "state": self.esp32.barriers[lane]})

    # ---------- Snapshot ----------
    def get_state_snapshot(self) -> dict[str, Any]:
        settings = self.db.get_settings()
        with self.db.session() as conn:
            slots = [
                dict(r)
                for r in conn.execute("SELECT slot_id, status, updated_at FROM parking_slots ORDER BY slot_id").fetchall()
            ]
            open_sessions = int(
                conn.execute("SELECT COUNT(*) FROM parking_sessions WHERE status='OPEN'").fetchone()[0]
            )
            today_prefix = datetime.now().strftime("%Y-%m-%d")
            in_today = int(
                conn.execute(
                    "SELECT COUNT(*) FROM parking_sessions WHERE entry_time LIKE ?", (f"{today_prefix}%",)
                ).fetchone()[0]
            )
            out_today = int(
                conn.execute(
                    "SELECT COUNT(*) FROM parking_sessions WHERE exit_time LIKE ?", (f"{today_prefix}%",)
                ).fetchone()[0]
            )
            revenue_today = self.payment.get_revenue_summary()["today_revenue"]
            active_exit_row = conn.execute(
                """
                SELECT s.*, t.tx_code, t.amount AS tx_amount, t.method AS tx_method,
                       t.status AS tx_status, t.expires_at AS tx_expires_at, t.is_sandbox AS tx_is_sandbox
                FROM parking_sessions s
                LEFT JOIN payment_transactions t
                    ON t.session_id = s.id AND t.tx_type = 'GUEST_EXIT'
                    AND t.id = (SELECT MAX(id) FROM payment_transactions WHERE session_id = s.id AND tx_type = 'GUEST_EXIT')
                WHERE s.status = 'OPEN'
                  AND (
                      s.exit_granted = 1
                      OR t.status IN ('PENDING', 'EXPIRED', 'PAID')
                  )
                ORDER BY COALESCE(t.id, 0) DESC, s.id DESC LIMIT 1
                """
            ).fetchone()
            latest_in = conn.execute(
                "SELECT * FROM gate_turns WHERE lane='IN' ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            latest_out = conn.execute(
                "SELECT * FROM gate_turns WHERE lane='OUT' ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            pending_turns = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM gate_turns WHERE decision='PENDING_REVIEW' ORDER BY detected_at DESC LIMIT 20"
                ).fetchall()
            ]
            recent_alerts = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM alerts ORDER BY id DESC LIMIT 15"
                ).fetchall()
            ]

        occupied_slots = sum(1 for s in slots if s["status"] == "OCCUPIED")
        empty_slots = sum(1 for s in slots if s["status"] == "EMPTY")
        unknown_slots = sum(1 for s in slots if s["status"] == "UNKNOWN")

        return {
            "ts": utc_now_iso(),
            "esp32_connected": self.esp32.connected,
            "esp32_port": self.esp32.serial_port,
            "esp32_mode": self.esp32.mode,
            "auto_mode": settings.get("auto_mode", "true").lower() == "true",
            "capacity": int(float(settings.get("capacity", "6"))),
            "fee_enabled": settings.get("fee_enabled", "false").lower() == "true",
            "barriers": dict(self.esp32.barriers),
            "ir_gates": dict(self.esp32.ir_gates),
            "metrics": {
                "occupied_slots": occupied_slots,
                "empty_slots": empty_slots,
                "unknown_slots": unknown_slots,
                "open_sessions": open_sessions,
                "in_today": in_today,
                "out_today": out_today,
                "revenue_today": revenue_today,
            },
            "slots": slots,
            "lanes": {
                "IN": dict(latest_in) if latest_in else None,
                "OUT": dict(latest_out) if latest_out else None,
            },
            "pending_turns": pending_turns,
            "recent_alerts": recent_alerts,
            "alpr_model_loaded": self.alpr.model_loaded,
            "active_exit_payment": dict(active_exit_row) if active_exit_row else None,
            "cameras": self.alpr.camera_manager.status() if self.alpr.camera_manager else {"IN": {"index": 0, "online": False}, "OUT": {"index": 2, "online": False}},
        }

    def reset_operational_data(self, actor: str, actor_role: str) -> dict[str, Any]:
        """Làm sạch toàn bộ phiên gửi xe, lượt xe, giao dịch thanh toán, cảnh báo và đặt lại trạng thái ban đầu."""
        self.stop_timers()
        now = utc_now_iso()
        with self._lane_locks["IN"], self._lane_locks["OUT"], self._slot_lock:
            with self.db.session() as conn:
                conn.execute("DELETE FROM payment_transactions")
                conn.execute("DELETE FROM gate_turns")
                conn.execute("DELETE FROM parking_sessions")
                conn.execute("DELETE FROM alerts")
                conn.execute("DELETE FROM audit_logs")
                conn.execute("UPDATE parking_slots SET status='EMPTY', updated_at=?", (now,))
                conn.execute(
                    """
                    INSERT INTO audit_logs(actor, actor_role, action, reason, details, created_at)
                    VALUES (?,?,?,?,?,?)
                    """,
                    (actor, actor_role, "SYSTEM_DATA_RESET", "Reset dữ liệu hệ thống", "Cleared sessions, turns, transactions, alerts", now),
                )

            self.active_turn_ids = {"IN": None, "OUT": None}
            self._last_ir_ts.clear()
            self.esp32.ir_gates = {"IN": False, "OUT": False}
            if self.esp32.connected:
                self.esp32.send_barrier_command("IN", "CLOSE")
                self.esp32.send_barrier_command("OUT", "CLOSE")
                try:
                    self.esp32._write_line('{"cmd":"SNAPSHOT"}')
                except Exception:
                    pass

        self._emit_event("system_reset", {"actor": actor})
        return {"ok": True, "ts": now}
