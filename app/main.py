from __future__ import annotations

import asyncio
import csv
import io
import os
import socket
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from app.alpr import ALPREngine
from app.auth import TOKEN_COOKIE_NAME, authenticate_user, create_token, extract_token, require_user, revoke_token
from app.camera import CameraManager
from app.db import Database, hash_password, utc_now_iso
from app.hardware import ESP32Bridge, list_com_ports
from app.parking_service import ParkingService
from app.payment_service import PaymentService
from app.qr_svg import render_qr_svg

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(
    db_path: str | Path | None = None,
    captures_dir: str | Path | None = None,
    model_path: str | Path | None = None,
    enable_serial: bool = True,
    enable_cameras: bool = True,
) -> Starlette:
    data_dir = BASE_DIR / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    STATIC_DIR.mkdir(parents=True, exist_ok=True)

    db = Database(db_path or os.environ.get("SP_DB_PATH") or (data_dir / "parking.db"))
    cap_dir = Path(captures_dir or os.environ.get("SP_CAPTURES_DIR") or (data_dir / "captures"))
    camera_manager = CameraManager(enable_cameras=enable_cameras)
    alpr = ALPREngine(
        cap_dir,
        model_path=model_path or os.environ.get("SP_MODEL_PATH") or (BASE_DIR / "best.pt"),
        camera_manager=camera_manager,
    )
    camera_manager.set_alpr_engine(alpr)
    esp32 = ESP32Bridge(enable_serial=enable_serial)
    payment_service = PaymentService(db=db)
    service = ParkingService(db=db, alpr=alpr, esp32=esp32, payment_service=payment_service)

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        service.attach_event_loop(asyncio.get_running_loop())
        camera_manager.start()
        esp32.start_reader(
            on_event=service.handle_esp32_event,
            on_disconnect=service.on_esp32_disconnect,
            on_reconnect=lambda: None,
        )
        try:
            yield
        finally:
            service.stop_timers()
            esp32.stop_reader()
            camera_manager.stop()

    # ---------- HTML Pages ----------
    async def page_login(request: Request) -> Response:
        return FileResponse(STATIC_DIR / "login.html")

    async def page_staff(request: Request) -> Response:
        return FileResponse(STATIC_DIR / "staff.html")

    async def page_admin(request: Request) -> Response:
        return FileResponse(STATIC_DIR / "admin.html")

    # ---------- Auth ----------
    async def api_login(request: Request) -> JSONResponse:
        body = await request.json()
        username = str(body.get("username", "")).strip()
        password = str(body.get("password", ""))
        user = authenticate_user(db, username, password)
        if not user:
            return JSONResponse({"detail": "Sai tên đăng nhập hoặc mật khẩu"}, status_code=401)
        token = create_token(db, user["id"])
        resp = JSONResponse({"token": token, "user": user})
        resp.set_cookie(TOKEN_COOKIE_NAME, token, httponly=False, samesite="lax", max_age=86400)
        return resp

    async def api_logout(request: Request) -> JSONResponse:
        token = extract_token(request)
        if token:
            revoke_token(db, token)
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(TOKEN_COOKIE_NAME)
        return resp

    async def api_me(request: Request) -> JSONResponse:
        user, err = require_user(request, db)
        if err:
            return err
        return JSONResponse({"user": user})

    # ---------- Protected Captures ----------
    async def api_capture_file(request: Request) -> Response:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        filename = Path(request.path_params["filename"]).name
        file_path = cap_dir / filename
        if not file_path.exists() or not file_path.is_file():
            return JSONResponse({"detail": "Không tìm thấy ảnh"}, status_code=404)
        return FileResponse(file_path, media_type="image/png")

    # ---------- Live USB Webcam Streaming & ALPR Test ----------
    async def api_camera_stream(request: Request) -> Response:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        lane = request.path_params["lane"].upper()
        if lane not in ("IN", "OUT"):
            return JSONResponse({"detail": "Làn không hợp lệ"}, status_code=400)

        async def _mjpeg_gen():
            while True:
                jpg = camera_manager.get_jpeg(lane)
                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n"
                )
                await asyncio.sleep(0.08)

        return StreamingResponse(
            _mjpeg_gen(),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-cache"},
        )

    async def api_camera_snapshot(request: Request) -> Response:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        lane = request.path_params["lane"].upper()
        if lane not in ("IN", "OUT"):
            return JSONResponse({"detail": "Làn không hợp lệ"}, status_code=400)
        return Response(content=camera_manager.get_jpeg(lane), media_type="image/jpeg")

    async def api_camera_swap(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        indices = camera_manager.swap_cameras()
        service._emit_event("camera_swapped", indices)
        return JSONResponse({"ok": True, "indices": indices})

    async def api_hardware_scan(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        return JSONResponse(
            {
                "com_ports": list_com_ports(),
                "cameras": camera_manager.scan_available_cameras(max_index=5),
                "current": {
                    "cam_in": camera_manager.indices["IN"],
                    "cam_out": camera_manager.indices["OUT"],
                    "serial_port": esp32.serial_port,
                    "esp32_connected": esp32.connected,
                },
            }
        )

    async def api_hardware_select(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        body = await request.json()
        if "cam_in" in body and "cam_out" in body:
            camera_manager.select_cameras(int(body["cam_in"]), int(body["cam_out"]))
        if body.get("serial_port"):
            esp32.select_port(str(body["serial_port"]))
        service._emit_event("hardware_updated", {})
        return JSONResponse(
            {
                "ok": True,
                "cam_in": camera_manager.indices["IN"],
                "cam_out": camera_manager.indices["OUT"],
                "serial_port": esp32.serial_port,
            }
        )

    async def api_camera_test_alpr(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        lane = request.path_params["lane"].upper()
        if lane not in ("IN", "OUT"):
            return JSONResponse({"detail": "Làn không hợp lệ"}, status_code=400)
        frame = camera_manager.get_frame(lane)
        if frame is None:
            return JSONResponse({"ok": False, "error": f"Camera {lane} chưa kết nối webcam USB"}, status_code=400)
        turn_id = service._new_turn_id(lane)
        res = alpr.detect_and_read_frame(frame, turn_id=turn_id, lane=lane)
        return JSONResponse(
            {
                "ok": True,
                "turn_id": turn_id,
                "image_saved": res.image_saved,
                "plate_read": res.plate_read,
                "plate_text": res.plate_text,
                "confidence": res.confidence,
                "image_path": res.image_path,
                "crop_path": res.crop_path,
                "error": res.error,
            }
        )

    # ---------- State & SSE ----------
    async def api_state(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        return JSONResponse(service.get_state_snapshot())

    async def api_events(request: Request) -> Response:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        return StreamingResponse(
            service.subscribe(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    # ---------- Sessions & History ----------
    async def api_active_sessions(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        with db.session() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM parking_sessions WHERE status='OPEN' ORDER BY entry_time DESC"
                ).fetchall()
            ]
        return JSONResponse({"sessions": rows})

    def _query_history(search: str, status: str) -> list[dict[str, Any]]:
        sql = "SELECT * FROM parking_sessions WHERE 1=1"
        params: list[Any] = []
        if status and status != "ALL":
            sql += " AND status = ?"
            params.append(status)
        if search:
            like = f"%{search}%"
            sql += " AND (plate_in LIKE ? OR plate_out LIKE ? OR rfid_uid LIKE ? OR session_code LIKE ?)"
            params.extend([like, like, like, like])
        sql += " ORDER BY id DESC LIMIT 500"
        with db.session() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    async def api_history(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        search = request.query_params.get("search", "").strip()
        status = request.query_params.get("status", "ALL").strip().upper()
        return JSONResponse({"items": _query_history(search, status)})

    async def api_history_csv(request: Request) -> Response:
        _, err = require_user(request, db, allowed_roles=("admin", "staff"))
        if err:
            return err
        search = request.query_params.get("search", "").strip()
        status = request.query_params.get("status", "ALL").strip().upper()
        rows = _query_history(search, status)

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "Mã phiên",
                "Biển số vào",
                "Biển số ra",
                "UID RFID",
                "Giờ vào",
                "Giờ ra",
                "Phí (VND)",
                "Trạng thái",
                "Ghi chú",
            ]
        )
        for r in rows:
            writer.writerow(
                [
                    r["session_code"],
                    r["plate_in"],
                    r["plate_out"],
                    r["rfid_uid"],
                    r["entry_time"],
                    r["exit_time"] or "",
                    r["fee_amount"],
                    r["status"],
                    r["notes"],
                ]
            )
        csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
        return Response(
            content=csv_bytes,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="smart_parking_history.csv"'},
        )

    # ---------- Gate Turns & Manual Barrier ----------
    async def api_pending_turns(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        with db.session() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM gate_turns WHERE decision='PENDING_REVIEW' ORDER BY detected_at DESC"
                ).fetchall()
            ]
        return JSONResponse({"turns": rows})

    async def api_resolve_turn(request: Request) -> JSONResponse:
        user, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        turn_id = request.path_params["turn_id"]
        body = await request.json()
        res = service.resolve_turn(
            turn_id=turn_id,
            decision=str(body.get("decision", "")),
            actor=user["username"],
            actor_role=user["role"],
            reason=str(body.get("reason", "")),
            override_plate=body.get("override_plate"),
            payment_method=str(body.get("payment_method", "")),
        )
        status_code = res.pop("status_code", 200 if res.get("ok") else 400)
        return JSONResponse(res, status_code=status_code)

    async def api_barrier(request: Request) -> JSONResponse:
        user, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        lane = request.path_params["lane"]
        body = await request.json()
        res = service.manual_barrier(
            lane=lane,
            action=str(body.get("action", "")),
            actor=user["username"],
            actor_role=user["role"],
            reason=str(body.get("reason", "")),
        )
        status_code = res.pop("status_code", 200 if res.get("ok") else 400)
        return JSONResponse(res, status_code=status_code)

    async def api_auto_mode(request: Request) -> JSONResponse:
        user, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        body = await request.json()
        enabled = bool(body.get("enabled", True))
        db.set_settings({"auto_mode": "true" if enabled else "false"})
        service._add_audit(
            actor=user["username"],
            actor_role=user["role"],
            action="AUTO_MODE_CHANGE",
            reason=str(body.get("reason", "Chuyển chế độ vận hành")),
            details=f"auto_mode={enabled}",
        )
        service._emit_event("auto_mode", {"auto_mode": enabled})
        return JSONResponse({"ok": True, "auto_mode": enabled})

    async def api_system_reset_data(request: Request) -> JSONResponse:
        user, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        res = service.reset_operational_data(actor=user["username"], actor_role=user["role"])
        return JSONResponse(res)

    # ---------- Admin: RFID, Users, Alerts, Audit, Settings, Stats ----------
    async def api_rfid_list(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("admin", "staff"))
        if err:
            return err
        with db.session() as conn:
            cards = [dict(r) for r in conn.execute("SELECT * FROM rfid_cards ORDER BY uid").fetchall()]
        return JSONResponse({"cards": cards})

    async def api_rfid_create(request: Request) -> JSONResponse:
        user, err = require_user(request, db, allowed_roles=("admin",))
        if err:
            return err
        body = await request.json()
        uid = str(body.get("uid", "")).strip().upper()
        if not uid:
            return JSONResponse({"detail": "UID thẻ không được để trống"}, status_code=400)
        plate_hint = str(body.get("plate_hint", "")).strip().upper()
        card_type = str(body.get("card_type", "Khách thường")).strip()
        status = str(body.get("status", "ACTIVE")).strip().upper()
        if status not in ("ACTIVE", "LOCKED"):
            status = "ACTIVE"
        with db.session() as conn:
            conn.execute(
                """
                INSERT INTO rfid_cards(uid, plate_hint, card_type, status, updated_at)
                VALUES (?,?,?,?,?)
                ON CONFLICT(uid) DO UPDATE SET plate_hint=excluded.plate_hint, card_type=excluded.card_type, status=excluded.status, updated_at=excluded.updated_at
                """,
                (uid, plate_hint, card_type, status, utc_now_iso()),
            )
        service._add_audit(user["username"], user["role"], "RFID_UPSERT", details=f"uid={uid}, status={status}")
        return JSONResponse({"ok": True, "uid": uid})

    async def api_rfid_patch(request: Request) -> JSONResponse:
        user, err = require_user(request, db, allowed_roles=("admin",))
        if err:
            return err
        uid = request.path_params["uid"].strip().upper()
        body = await request.json()
        status = str(body.get("status", "ACTIVE")).strip().upper()
        if status not in ("ACTIVE", "LOCKED"):
            return JSONResponse({"detail": "Trạng thái phải là ACTIVE hoặc LOCKED"}, status_code=400)
        with db.session() as conn:
            cur = conn.execute(
                "UPDATE rfid_cards SET status=?, updated_at=? WHERE uid=?",
                (status, utc_now_iso(), uid),
            )
            if cur.rowcount == 0:
                return JSONResponse({"detail": "Không tìm thấy thẻ"}, status_code=404)
        service._add_audit(user["username"], user["role"], "RFID_STATUS", details=f"uid={uid} -> {status}")
        return JSONResponse({"ok": True, "uid": uid, "status": status})

    async def api_users_list(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("admin",))
        if err:
            return err
        with db.session() as conn:
            users = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, username, full_name, role, is_active, created_at FROM users ORDER BY id"
                ).fetchall()
            ]
        return JSONResponse({"users": users})

    async def api_users_create(request: Request) -> JSONResponse:
        actor, err = require_user(request, db, allowed_roles=("admin",))
        if err:
            return err
        body = await request.json()
        username = str(body.get("username", "")).strip()
        full_name = str(body.get("full_name", username)).strip()
        password = str(body.get("password", "")).strip()
        role = str(body.get("role", "staff")).strip().lower()
        if not username or not password or role not in ("admin", "staff"):
            return JSONResponse({"detail": "Thiếu thông tin hoặc vai trò không hợp lệ"}, status_code=400)
        try:
            with db.session() as conn:
                conn.execute(
                    "INSERT INTO users(username, full_name, password_hash, role, is_active, created_at) VALUES (?,?,?,?,1,?)",
                    (username, full_name, hash_password(password), role, utc_now_iso()),
                )
        except Exception:
            return JSONResponse({"detail": "Tên đăng nhập đã tồn tại"}, status_code=409)
        service._add_audit(actor["username"], actor["role"], "USER_CREATE", details=f"username={username}, role={role}")
        return JSONResponse({"ok": True, "username": username})

    async def api_users_patch(request: Request) -> JSONResponse:
        actor, err = require_user(request, db, allowed_roles=("admin",))
        if err:
            return err
        uid = int(request.path_params["user_id"])
        body = await request.json()
        is_active = 1 if body.get("is_active", True) else 0
        with db.session() as conn:
            cur = conn.execute("UPDATE users SET is_active=? WHERE id=?", (is_active, uid))
            if cur.rowcount == 0:
                return JSONResponse({"detail": "Không tìm thấy tài khoản"}, status_code=404)
        service._add_audit(actor["username"], actor["role"], "USER_STATUS", details=f"user_id={uid}, active={is_active}")
        return JSONResponse({"ok": True})

    async def api_alerts_list(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("admin", "staff"))
        if err:
            return err
        with db.session() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT 100").fetchall()]
        return JSONResponse({"alerts": rows})

    async def api_alerts_resolve(request: Request) -> JSONResponse:
        user, err = require_user(request, db, allowed_roles=("admin", "staff"))
        if err:
            return err
        aid = int(request.path_params["alert_id"])
        with db.session() as conn:
            conn.execute(
                "UPDATE alerts SET is_resolved=1, resolved_by=?, resolved_at=? WHERE id=?",
                (user["username"], utc_now_iso(), aid),
            )
        service._emit_event("alert_resolved", {"alert_id": aid})
        return JSONResponse({"ok": True})

    async def api_audit_list(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("admin",))
        if err:
            return err
        with db.session() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 100").fetchall()]
        return JSONResponse({"logs": rows})

    async def api_settings_get(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("admin", "staff"))
        if err:
            return err
        return JSONResponse({"settings": db.get_settings()})

    async def api_settings_put(request: Request) -> JSONResponse:
        user, err = require_user(request, db, allowed_roles=("admin",))
        if err:
            return err
        body = await request.json()
        allowed_keys = {
            "auto_mode",
            "ocr_confidence_threshold",
            "ocr_out_confidence_threshold",
            "barrier_hold_seconds",
            "in_close_delay_seconds",
            "out_close_delay_seconds",
            "entry_capture_delay_seconds",
            "ir_debounce_ms",
            "capacity",
            "auto_register_rfid",
            "strict_plate_match",
            "require_ocr_pass",
            "fee_enabled",
            "fee_first_2h",
            "fee_per_extra_h",
            "fee_daily_max",
            "monthly_pass_fee",
            "qr_expire_minutes",
            "image_retention_days",
        }
        updates = {k: v for k, v in body.items() if k in allowed_keys}
        saved = db.set_settings(updates)
        service._add_audit(user["username"], user["role"], "SETTINGS_UPDATE", details=str(updates))
        service._emit_event("settings_updated", {})
        return JSONResponse({"ok": True, "settings": saved})

    def _sandbox_url(request: Request, tx_code: str) -> str:
        """Build a public Sandbox URL, including when the app is behind ngrok.

        Set SP_PUBLIC_BASE_URL to the public origin printed by ngrok, for example:
        https://example.ngrok-free.app
        Do not include a path, query string, fragment, or local port in this value.
        """
        configured_base = os.environ.get("SP_PUBLIC_BASE_URL", "").strip()
        if configured_base:
            parsed = urlsplit(configured_base.rstrip("/"))
            if (
                parsed.scheme not in ("http", "https")
                or not parsed.netloc
                or parsed.username is not None
                or parsed.password is not None
                or parsed.path not in ("", "/")
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError(
                    "SP_PUBLIC_BASE_URL phải là địa chỉ gốc hợp lệ, "
                    "ví dụ https://example.ngrok-free.app"
                )
            return f"{parsed.scheme}://{parsed.netloc}/pay/sandbox/{tx_code}"

        # Fallback: infer the public host/protocol from reverse-proxy headers.
        forwarded_host = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
        host_header = request.headers.get("host", "").split(",")[0].strip()
        public_host = forwarded_host or host_header or request.url.netloc
        request_host = (forwarded_host or request.url.hostname or host_header).split(":", 1)[0].lower()

        if request_host in ("127.0.0.1", "localhost", "0.0.0.0"):
            lan_host = request_host
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.settimeout(0.2)
                s.connect(("10.255.255.255", 1))
                lan_ip = s.getsockname()[0]
                s.close()
                if lan_ip and not lan_ip.startswith("127."):
                    lan_host = lan_ip
            except Exception:
                pass
            local_port = request.url.port or int(os.environ.get("SP_PORT", "8000"))
            return f"http://{lan_host}:{local_port}/pay/sandbox/{tx_code}"

        forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        if forwarded_proto in ("http", "https"):
            scheme = forwarded_proto
        elif ".ngrok" in public_host.lower():
            # ngrok terminates public TLS and forwards HTTP to localhost.
            scheme = "https"
        else:
            scheme = request.url.scheme
        if scheme not in ("http", "https"):
            scheme = "https"
        return f"{scheme}://{public_host}/pay/sandbox/{tx_code}"

    # ---------- Payment & Monthly Pass Endpoints ----------
    async def page_sandbox_pay(request: Request) -> Response:
        return FileResponse(STATIC_DIR / "sandbox_pay.html")

    async def api_sandbox_get(request: Request) -> JSONResponse:
        tx_code = request.path_params["tx_code"]
        tx = await run_in_threadpool(payment_service.get_transaction_by_code, tx_code)
        if not tx:
            return JSONResponse({"detail": "Không tìm thấy giao dịch"}, status_code=404)
        return JSONResponse({"transaction": tx})

    async def api_sandbox_confirm(request: Request) -> JSONResponse:
        tx_code = request.path_params["tx_code"]
        res = await run_in_threadpool(
            payment_service.confirm_payment,
            tx_code,
            actor="SANDBOX_QR",
            actor_role="sandbox",
            is_sandbox_confirm=True,
        )
        if not res.get("ok"):
            return JSONResponse(res, status_code=res.pop("status_code", 400))
        tx = res["transaction"]
        barrier_res = None
        if tx["tx_type"] == "GUEST_EXIT" and tx["session_id"]:
            barrier_res = await run_in_threadpool(
                service.grant_exit_and_open_out, tx["session_id"]
            )
        if tx["tx_type"] in ("MONTHLY_REGISTER", "MONTHLY_RENEW"):
            service._emit_event(
                "monthly_pass_updated",
                {
                    "pass_id": tx.get("monthly_pass_id"),
                    "rfid_uid": tx.get("rfid_uid"),
                },
            )
        service._emit_event("payment_confirmed", {"tx_code": tx_code, "method": "QR_SANDBOX"})
        return JSONResponse(
            {
                "ok": True,
                "transaction": tx,
                "barrier": barrier_res,
                "monthly_sessions_updated": int(res.get("monthly_sessions_updated", 0)),
            }
        )

    async def api_active_exit_payment(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        snap = service.get_state_snapshot()
        active = snap.get("active_exit_payment")
        qr_svg = ""
        pay_url = ""
        if active and active.get("tx_code"):
            pay_url = _sandbox_url(request, active["tx_code"])
            qr_svg = render_qr_svg(pay_url, size=180)
        return JSONResponse({"active_exit": active, "qr_svg": qr_svg, "pay_url": pay_url})

    async def api_exit_qr(request: Request) -> JSONResponse:
        user, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        sid = int(request.path_params["session_id"])
        body = await request.json() if (await request.body()) else {}
        force = bool(body.get("force_regenerate", True))
        res = payment_service.create_or_get_exit_payment(sid, method="QR_SANDBOX", created_by=user["username"], force_regenerate=force)
        if not res.get("ok"):
            return JSONResponse(res, status_code=404)
        tx = res.get("transaction")
        pay_url = _sandbox_url(request, tx["tx_code"]) if tx else ""
        qr_svg = render_qr_svg(pay_url, size=180) if pay_url else ""
        service._emit_event("payment_qr_updated", {"session_id": sid})
        return JSONResponse({**res, "pay_url": pay_url, "qr_svg": qr_svg})

    async def api_exit_cash(request: Request) -> JSONResponse:
        user, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        sid = int(request.path_params["session_id"])
        res = payment_service.confirm_cash_exit(sid, actor=user["username"], actor_role=user["role"])
        if not res.get("ok"):
            return JSONResponse(res, status_code=res.pop("status_code", 400))
        barrier_res = service.grant_exit_and_open_out(sid)
        service._emit_event("payment_confirmed", {"session_id": sid, "method": "CASH"})
        return JSONResponse({"ok": True, "transaction": res.get("transaction"), "barrier": barrier_res})

    async def api_exit_retry_barrier(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        sid = int(request.path_params["session_id"])
        res = service.grant_exit_and_open_out(sid)
        status_code = res.pop("status_code", 200 if res.get("ok") else 400)
        return JSONResponse(res, status_code=status_code)

    async def api_exit_confirm_exited(request: Request) -> JSONResponse:
        user, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        sid = int(request.path_params["session_id"])
        res = service.confirm_vehicle_exited(sid, actor=user["username"], actor_role=user["role"])
        status_code = res.pop("status_code", 200 if res.get("ok") else 400)
        return JSONResponse(res, status_code=status_code)

    async def api_transactions_list(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("admin", "staff"))
        if err:
            return err
        return JSONResponse({"transactions": payment_service.list_transactions()})

    async def api_monthly_passes_list(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("admin", "staff"))
        if err:
            return err
        passes = await run_in_threadpool(payment_service.list_monthly_passes)
        return JSONResponse({"passes": passes})

    async def api_monthly_passes_create(request: Request) -> JSONResponse:
        user, err = require_user(request, db, allowed_roles=("admin", "staff"))
        if err:
            return err
        body = await request.json()
        res = await run_in_threadpool(
            payment_service.register_or_renew_monthly_pass,
            rfid_uid=str(body.get("rfid_uid", "")),
            plate=str(body.get("plate", "")),
            holder_name=str(body.get("holder_name", "")),
            months=int(body.get("months", 1)),
            method=str(body.get("method", "CASH")),
            actor=user["username"],
            actor_role=user["role"],
        )
        if not res.get("ok"):
            return JSONResponse(res, status_code=res.pop("status_code", 400))
        tx = res.get("transaction")
        pay_url = _sandbox_url(request, tx["tx_code"]) if tx and tx["method"] == "QR_SANDBOX" else ""
        qr_svg = render_qr_svg(pay_url, size=180) if pay_url else ""
        service._emit_event("monthly_pass_updated", {})
        return JSONResponse({**res, "pay_url": pay_url, "qr_svg": qr_svg})

    async def api_monthly_passes_delete(request: Request) -> JSONResponse:
        user, err = require_user(request, db, allowed_roles=("admin", "staff"))
        if err:
            return err
        pass_id = int(request.path_params["pass_id"])
        res = await run_in_threadpool(
            payment_service.delete_monthly_pass,
            pass_id=pass_id,
            actor=user["username"],
            actor_role=user["role"],
        )
        if not res.get("ok"):
            return JSONResponse(res, status_code=res.pop("status_code", 400))
        service._emit_event("monthly_pass_updated", {})
        return JSONResponse(res)

    async def api_stats(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("admin", "staff"))
        if err:
            return err
        summary = payment_service.get_revenue_summary()
        with db.session() as conn:
            total_closed = int(conn.execute("SELECT COUNT(*) FROM parking_sessions WHERE status='CLOSED'").fetchone()[0])
        return JSONResponse({**summary, "total_closed": total_closed})

    # ---------- Simulation Endpoints (Offline Hardware Test) ----------
    async def api_sim_ir_gate(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        body = await request.json()
        res = service.on_gate_ir(
            lane=str(body.get("lane", "IN")),
            detected=bool(body.get("detected", True)),
            plate_hint=body.get("plate_hint"),
            camera_offline=bool(body.get("camera_offline", False)),
            bypass_debounce=bool(body.get("bypass_debounce", True)),
        )
        return JSONResponse(res)

    async def api_sim_rfid(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        body = await request.json()
        res = service.on_rfid(
            lane=str(body.get("lane", "IN")),
            uid=str(body.get("uid", "")),
            plate_override=body.get("plate_override"),
            confidence_override=body.get("confidence_override"),
            camera_offline=bool(body.get("camera_offline", False)),
            unreadable=bool(body.get("unreadable", False)),
        )
        return JSONResponse(res)

    async def api_sim_slot(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        body = await request.json()
        res = service.on_slot_ir(
            slot_id=str(body.get("slot_id", "P01")),
            occupied=bool(body.get("occupied", True)),
            bypass_debounce=bool(body.get("bypass_debounce", True)),
        )
        return JSONResponse(res)

    async def api_sim_esp32_disconnect(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        return JSONResponse(service.on_esp32_disconnect())

    async def api_sim_esp32_reconnect(request: Request) -> JSONResponse:
        _, err = require_user(request, db, allowed_roles=("staff", "admin"))
        if err:
            return err
        body = await request.json() if (await request.body()) else {}
        return JSONResponse(service.on_esp32_reconnect(body.get("slots")))

    routes = [
        Route("/", page_login, methods=["GET"]),
        Route("/staff", page_staff, methods=["GET"]),
        Route("/admin", page_admin, methods=["GET"]),
        Route("/api/auth/login", api_login, methods=["POST"]),
        Route("/api/auth/logout", api_logout, methods=["POST"]),
        Route("/api/auth/me", api_me, methods=["GET"]),
        Route("/api/captures/{filename:str}", api_capture_file, methods=["GET"]),
        Route("/api/camera/{lane:str}/stream", api_camera_stream, methods=["GET"]),
        Route("/api/camera/{lane:str}/snapshot.jpg", api_camera_snapshot, methods=["GET"]),
        Route("/api/camera/swap", api_camera_swap, methods=["POST"]),
        Route("/api/camera/{lane:str}/test-alpr", api_camera_test_alpr, methods=["POST"]),
        Route("/api/hardware/scan", api_hardware_scan, methods=["GET"]),
        Route("/api/hardware/select", api_hardware_select, methods=["POST"]),
        Route("/api/state", api_state, methods=["GET"]),
        Route("/api/events", api_events, methods=["GET"]),
        Route("/api/sessions/active", api_active_sessions, methods=["GET"]),
        Route("/api/history", api_history, methods=["GET"]),
        Route("/api/history/export.csv", api_history_csv, methods=["GET"]),
        Route("/api/turns/pending", api_pending_turns, methods=["GET"]),
        Route("/api/turns/{turn_id:str}/resolve", api_resolve_turn, methods=["POST"]),
        Route("/api/barrier/{lane:str}", api_barrier, methods=["POST"]),
        Route("/api/system/auto-mode", api_auto_mode, methods=["POST"]),
        Route("/api/system/reset-data", api_system_reset_data, methods=["POST"]),
        Route("/api/rfid", api_rfid_list, methods=["GET"]),
        Route("/api/rfid", api_rfid_create, methods=["POST"]),
        Route("/api/rfid/{uid:str}", api_rfid_patch, methods=["PATCH"]),
        Route("/api/users", api_users_list, methods=["GET"]),
        Route("/api/users", api_users_create, methods=["POST"]),
        Route("/api/users/{user_id:int}", api_users_patch, methods=["PATCH"]),
        Route("/api/alerts", api_alerts_list, methods=["GET"]),
        Route("/api/alerts/{alert_id:int}/resolve", api_alerts_resolve, methods=["POST"]),
        Route("/api/audit", api_audit_list, methods=["GET"]),
        Route("/api/settings", api_settings_get, methods=["GET"]),
        Route("/api/settings", api_settings_put, methods=["PUT"]),
        Route("/api/stats", api_stats, methods=["GET"]),
        Route("/pay/sandbox/{tx_code:str}", page_sandbox_pay, methods=["GET"]),
        Route("/api/payments/sandbox/{tx_code:str}", api_sandbox_get, methods=["GET"]),
        Route("/api/payments/sandbox/{tx_code:str}/confirm", api_sandbox_confirm, methods=["POST"]),
        Route("/api/payments/active-exit", api_active_exit_payment, methods=["GET"]),
        Route("/api/payments/exit/{session_id:int}/qr", api_exit_qr, methods=["POST"]),
        Route("/api/payments/exit/{session_id:int}/cash", api_exit_cash, methods=["POST"]),
        Route("/api/payments/exit/{session_id:int}/retry-barrier", api_exit_retry_barrier, methods=["POST"]),
        Route("/api/payments/exit/{session_id:int}/confirm-exit", api_exit_confirm_exited, methods=["POST"]),
        Route("/api/payments/transactions", api_transactions_list, methods=["GET"]),
        Route("/api/monthly-passes", api_monthly_passes_list, methods=["GET"]),
        Route("/api/monthly-passes", api_monthly_passes_create, methods=["POST"]),
        Route("/api/monthly-passes/{pass_id:int}", api_monthly_passes_delete, methods=["DELETE"]),
        Route("/api/sim/ir-gate", api_sim_ir_gate, methods=["POST"]),
        Route("/api/sim/rfid", api_sim_rfid, methods=["POST"]),
        Route("/api/sim/slot", api_sim_slot, methods=["POST"]),
        Route("/api/sim/esp32-disconnect", api_sim_esp32_disconnect, methods=["POST"]),
        Route("/api/sim/esp32-reconnect", api_sim_esp32_reconnect, methods=["POST"]),
        Mount("/static", app=StaticFiles(directory=str(STATIC_DIR)), name="static"),
    ]

    app = Starlette(debug=False, routes=routes, lifespan=lifespan)
    app.state.db = db
    app.state.service = service
    app.state.esp32 = esp32
    app.state.alpr = alpr
    app.state.camera_manager = camera_manager
    app.state.payment_service = payment_service
    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("SP_PORT", "8000"))
    uvicorn.run("app.main:app", host="0.0.0.0", port=port, reload=False)
