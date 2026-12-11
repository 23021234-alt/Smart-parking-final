from __future__ import annotations

import calendar
import json
import math
import secrets
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

from .alpr import normalize_plate
from .db import Database, utc_now_iso


def add_calendar_months(dt: datetime, months: int) -> datetime:
    """Cộng chính xác số tháng lịch (không cố định 30 ngày)."""
    if months <= 0:
        return dt
    total_months = (dt.year * 12 + (dt.month - 1)) + months
    year = total_months // 12
    month = (total_months % 12) + 1
    max_day = calendar.monthrange(year, month)[1]
    day = min(dt.day, max_day)
    return dt.replace(year=year, month=month, day=day)


def calculate_guest_fee(entry_time_iso: str, exit_time_iso: str, tariff: dict[str, Any]) -> int:
    """
    Tính phí khách vãng lai theo chu kỳ 24 giờ:
    - 2 giờ đầu: first_2h (mặc định 5.000đ)
    - Mỗi giờ phát sinh: extra_h (mặc định 3.000đ), làm tròn lên
    - Tối đa mỗi chu kỳ 24h: daily_max (mặc định 30.000đ)
    Ví dụ: 5h -> 14.000đ; 25h -> 35.000đ; 48h -> 60.000đ.
    """
    try:
        t_in = datetime.fromisoformat(entry_time_iso)
        t_out = datetime.fromisoformat(exit_time_iso)
        total_hours = max(0.0, (t_out - t_in).total_seconds() / 3600.0)
    except Exception:
        return 0

    first_2h = int(float(tariff.get("fee_first_2h", 5000)))
    extra_h = int(float(tariff.get("fee_per_extra_h", 3000)))
    daily_max = int(float(tariff.get("fee_daily_max", 30000)))

    full_days = int(total_hours // 24.0)
    rem = total_hours - (full_days * 24.0)

    if full_days > 0 and rem <= 1e-9:
        rem_fee = 0
    elif rem <= 2.0:
        rem_fee = min(first_2h, daily_max)
    else:
        rem_fee = min(first_2h + math.ceil(rem - 2.0) * extra_h, daily_max)

    return full_days * daily_max + rem_fee


class PaymentService:
    """Quản lý tính phí, QR Sandbox, Tiền mặt, Vé tháng theo lịch và Doanh thu."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._lock = threading.RLock()

    def _new_tx_code(self, prefix: str = "TX") -> str:
        stamp = datetime.now().strftime("%y%m%d%H%M%S")
        rand = secrets.token_hex(2).upper()
        return f"{prefix}_{stamp}_{rand}"

    def _get_tariff_dict(self) -> dict[str, int]:
        s = self.db.get_settings()
        return {
            "fee_first_2h": int(float(s.get("fee_first_2h", "5000"))),
            "fee_per_extra_h": int(float(s.get("fee_per_extra_h", "3000"))),
            "fee_daily_max": int(float(s.get("fee_daily_max", "30000"))),
        }

    def get_active_monthly_pass(self, rfid_uid: str, at_time_iso: str | None = None) -> dict[str, Any] | None:
        """Return a currently valid ACTIVE pass for this RFID, including start/end checks."""
        uid = rfid_uid.strip().upper()
        check_iso = at_time_iso or utc_now_iso()
        with self.db.session() as conn:
            row = conn.execute(
                "SELECT * FROM monthly_passes WHERE rfid_uid=? AND status='ACTIVE'",
                (uid,),
            ).fetchone()

        if not row or not row["expires_at"]:
            return None
        try:
            chk_dt = datetime.fromisoformat(check_iso)
            exp_dt = datetime.fromisoformat(row["expires_at"])
            starts_at = row["starts_at"]
            start_dt = datetime.fromisoformat(starts_at) if starts_at else None
            if start_dt and start_dt > chk_dt:
                return None
            if exp_dt <= chk_dt:
                return None
            return dict(row)
        except (TypeError, ValueError):
            return None

    def _expire_stale_pending_txs(self, conn: Any, now_dt: datetime) -> None:
        rows = conn.execute(
            "SELECT id, expires_at FROM payment_transactions WHERE status='PENDING' AND expires_at IS NOT NULL"
        ).fetchall()
        for r in rows:
            try:
                if datetime.fromisoformat(r["expires_at"]) <= now_dt:
                    conn.execute("UPDATE payment_transactions SET status='EXPIRED' WHERE id=?", (r["id"],))
            except Exception:
                pass

    def create_or_get_exit_payment(
        self,
        session_id: int,
        method: str = "QR_SANDBOX",
        created_by: str = "SYSTEM",
        force_regenerate: bool = False,
    ) -> dict[str, Any]:
        method = method.upper()
        if method not in ("QR_SANDBOX", "CASH"):
            return {"ok": False, "error": "Phương thức thanh toán không hợp lệ"}

        with self._lock:
            now_dt = datetime.now(timezone.utc).astimezone()
            now_iso = now_dt.isoformat(timespec="seconds")
            qr_mins = int(float(self.db.get_setting("qr_expire_minutes", "10")))

            with self.db.session() as conn:
                self._expire_stale_pending_txs(conn, now_dt)
                sess = conn.execute("SELECT * FROM parking_sessions WHERE id=?", (session_id,)).fetchone()
                if not sess:
                    return {"ok": False, "error": "Không tìm thấy phiên gửi xe"}

                if sess["payment_status"] in ("PAID", "WAIVED", "FREE_MONTHLY"):
                    existing_paid = conn.execute(
                        "SELECT * FROM payment_transactions WHERE session_id=? AND status IN ('PAID','WAIVED') ORDER BY id DESC LIMIT 1",
                        (session_id,),
                    ).fetchone()
                    return {
                        "ok": True,
                        "already_paid": True,
                        "transaction": dict(existing_paid) if existing_paid else None,
                        "session": dict(sess),
                    }

                pending = conn.execute(
                    "SELECT * FROM payment_transactions WHERE session_id=? AND tx_type='GUEST_EXIT' AND status='PENDING' ORDER BY id DESC LIMIT 1",
                    (session_id,),
                ).fetchone()

                if pending and not force_regenerate:
                    return {
                        "ok": True,
                        "reused": True,
                        "transaction": dict(pending),
                        "session": dict(sess),
                    }

                if pending and force_regenerate:
                    conn.execute(
                        "UPDATE payment_transactions SET status='EXPIRED' WHERE id=?",
                        (pending["id"],),
                    )

                tariff = self._get_tariff_dict()
                if sess["tariff_snapshot"]:
                    try:
                        tariff = json.loads(sess["tariff_snapshot"])
                    except Exception:
                        pass

                amount = calculate_guest_fee(sess["entry_time"], now_iso, tariff)
                tx_code = self._new_tx_code("TX")
                expires_at = (now_dt + timedelta(minutes=qr_mins)).isoformat(timespec="seconds")
                is_sandbox = 1 if method == "QR_SANDBOX" else 0
                plate = sess["plate_out"] or sess["plate_in"] or ""

                cur = conn.execute(
                    """
                    INSERT INTO payment_transactions(
                        tx_code, tx_type, session_id, rfid_uid, plate, amount,
                        method, is_sandbox, status, expires_at, created_by, created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        tx_code,
                        "GUEST_EXIT",
                        session_id,
                        sess["rfid_uid"],
                        plate,
                        amount,
                        method,
                        is_sandbox,
                        "PENDING",
                        expires_at,
                        created_by,
                        now_iso,
                    ),
                )
                tx_row = conn.execute("SELECT * FROM payment_transactions WHERE id=?", (cur.lastrowid,)).fetchone()
                return {
                    "ok": True,
                    "created": True,
                    "transaction": dict(tx_row),
                    "session": dict(sess),
                }

    def get_transaction_by_code(self, tx_code: str) -> dict[str, Any] | None:
        with self.db.session() as conn:
            now_dt = datetime.now(timezone.utc).astimezone()
            self._expire_stale_pending_txs(conn, now_dt)
            row = conn.execute("SELECT * FROM payment_transactions WHERE tx_code=?", (tx_code,)).fetchone()
            return dict(row) if row else None

    def confirm_payment(
        self,
        tx_code: str,
        actor: str,
        actor_role: str,
        is_sandbox_confirm: bool = False,
    ) -> dict[str, Any]:
        """Confirm a pending transaction once and apply its business effect atomically."""
        with self._lock:
            now_dt = datetime.now(timezone.utc).astimezone()
            now_iso = now_dt.isoformat(timespec="seconds")
            monthly_sessions_updated = 0

            with self.db.session() as conn:
                self._expire_stale_pending_txs(conn, now_dt)
                tx = conn.execute(
                    "SELECT * FROM payment_transactions WHERE tx_code=?", (tx_code,)
                ).fetchone()
                if not tx:
                    return {
                        "ok": False,
                        "status_code": 404,
                        "error": "Không tìm thấy giao dịch thanh toán",
                    }

                if tx["status"] == "PAID":
                    return {
                        "ok": True,
                        "already_paid": True,
                        "transaction": dict(tx),
                        "session_id": tx["session_id"],
                        "monthly_sessions_updated": 0,
                    }

                if tx["status"] == "EXPIRED":
                    return {
                        "ok": False,
                        "status_code": 409,
                        "error": "Yêu cầu thanh toán đã hết hạn (10 phút), vui lòng tạo lại mã QR mới",
                    }

                if tx["status"] != "PENDING":
                    return {
                        "ok": False,
                        "status_code": 409,
                        "error": f"Giao dịch đang ở trạng thái {tx['status']}, không thể xác nhận",
                    }

                # Atomic/idempotent transition: only PENDING can become PAID.
                changed = conn.execute(
                    """
                    UPDATE payment_transactions
                    SET status='PAID', confirmed_by=?, paid_at=?
                    WHERE id=? AND status='PENDING'
                    """,
                    (actor, now_iso, tx["id"]),
                )
                if changed.rowcount != 1:
                    latest = conn.execute(
                        "SELECT * FROM payment_transactions WHERE id=?", (tx["id"],)
                    ).fetchone()
                    if latest and latest["status"] == "PAID":
                        return {
                            "ok": True,
                            "already_paid": True,
                            "transaction": dict(latest),
                            "session_id": latest["session_id"],
                            "monthly_sessions_updated": 0,
                        }
                    return {
                        "ok": False,
                        "status_code": 409,
                        "error": "Giao dịch đã thay đổi trạng thái, vui lòng tải lại",
                    }

                if tx["tx_type"] == "GUEST_EXIT" and tx["session_id"]:
                    conn.execute(
                        """
                        UPDATE parking_sessions
                        SET fee_amount=?, payment_status='PAID', payment_method=?,
                            paid_tx_code=?, exit_granted=1
                        WHERE id=?
                        """,
                        (tx["amount"], tx["method"], tx["tx_code"], tx["session_id"]),
                    )

                elif (
                    tx["tx_type"] in ("MONTHLY_REGISTER", "MONTHLY_RENEW")
                    and tx["monthly_pass_id"]
                    and tx["pass_applied"] == 0
                ):
                    mp = conn.execute(
                        "SELECT * FROM monthly_passes WHERE id=?", (tx["monthly_pass_id"],)
                    ).fetchone()
                    if mp:
                        months = max(1, int(tx["months_count"] or 1))
                        base_dt = now_dt
                        starts_at = mp["starts_at"] or now_iso

                        # Renew early: extend from old expiry. New/expired pass: start now.
                        if mp["expires_at"]:
                            try:
                                old_exp = datetime.fromisoformat(mp["expires_at"])
                                if old_exp > now_dt:
                                    base_dt = old_exp
                                else:
                                    starts_at = now_iso
                            except (TypeError, ValueError):
                                starts_at = now_iso

                        new_exp_iso = add_calendar_months(
                            base_dt, months
                        ).isoformat(timespec="seconds")

                        # The transaction's plate is authoritative. A pending renewal
                        # must not replace the plate on an existing ACTIVE pass before payment.
                        paid_plate = (tx["plate"] or mp["plate"]).strip().upper()
                        paid_plate_norm = normalize_plate(paid_plate)

                        conn.execute(
                            """
                            UPDATE monthly_passes
                            SET plate=?, plate_norm=?, status='ACTIVE',
                                starts_at=?, expires_at=?, updated_at=?
                            WHERE id=?
                            """,
                            (
                                paid_plate,
                                paid_plate_norm,
                                starts_at,
                                new_exp_iso,
                                now_iso,
                                mp["id"],
                            ),
                        )
                        conn.execute(
                            """
                            INSERT INTO rfid_cards(uid, plate_hint, card_type, status, updated_at)
                            VALUES (?,?,?,?,?)
                            ON CONFLICT(uid) DO UPDATE SET
                                plate_hint=excluded.plate_hint,
                                card_type='Khách tháng',
                                status='ACTIVE',
                                updated_at=excluded.updated_at
                            """,
                            (mp["rfid_uid"], paid_plate, "Khách tháng", "ACTIVE", now_iso),
                        )

                        # Apply the newly-paid pass to matching vehicles that are
                        # ALREADY inside. Do not mark the session paid/free yet:
                        # OUT must still verify live OCR against the registered plate.
                        open_sessions = conn.execute(
                            """
                            SELECT id, plate_in, plate_in_norm, payment_status, exit_granted
                            FROM parking_sessions
                            WHERE rfid_uid=? AND status='OPEN'
                            """,
                            (mp["rfid_uid"],),
                        ).fetchall()

                        for session in open_sessions:
                            entry_plate_norm = (
                                session["plate_in_norm"]
                                or normalize_plate(session["plate_in"] or "")
                            )
                            if entry_plate_norm and entry_plate_norm != paid_plate_norm:
                                continue
                            if session["payment_status"] in ("PAID", "WAIVED", "FREE_MONTHLY"):
                                continue
                            if session["exit_granted"]:
                                continue

                            # Invalidate an old guest QR so it cannot be paid after
                            # the monthly entitlement has already been activated.
                            conn.execute(
                                """
                                UPDATE payment_transactions
                                SET status='CANCELLED'
                                WHERE session_id=? AND tx_type='GUEST_EXIT' AND status='PENDING'
                                """,
                                (session["id"],),
                            )
                            updated = conn.execute(
                                """
                                UPDATE parking_sessions
                                SET customer_type='MONTHLY', monthly_pass_id=?
                                WHERE id=? AND status='OPEN'
                                  AND payment_status NOT IN ('PAID','WAIVED','FREE_MONTHLY')
                                  AND exit_granted=0
                                """,
                                (mp["id"], session["id"]),
                            )
                            monthly_sessions_updated += max(0, updated.rowcount)

                    conn.execute(
                        "UPDATE payment_transactions SET pass_applied=1 WHERE id=?",
                        (tx["id"],),
                    )

                updated_tx = conn.execute(
                    "SELECT * FROM payment_transactions WHERE id=?", (tx["id"],)
                ).fetchone()
                audit_details = (
                    f"tx={tx['tx_code']}, type={tx['tx_type']}, method={tx['method']}, "
                    f"amount={tx['amount']}, monthly_open_sessions_updated={monthly_sessions_updated}"
                )
                conn.execute(
                    """
                    INSERT INTO audit_logs(actor, actor_role, action, details, created_at)
                    VALUES (?,?,?,?,?)
                    """,
                    (actor, actor_role, "PAYMENT_CONFIRMED", audit_details, now_iso),
                )

                return {
                    "ok": True,
                    "already_paid": False,
                    "transaction": dict(updated_tx),
                    "session_id": tx["session_id"],
                    "monthly_sessions_updated": monthly_sessions_updated,
                }

    def confirm_cash_exit(self, session_id: int, actor: str, actor_role: str) -> dict[str, Any]:
        """Staff xác nhận thu tiền mặt cố định từ backend (không cho tự ý sửa số tiền)."""
        with self._lock:
            res = self.create_or_get_exit_payment(session_id, method="CASH", created_by=actor)
            if not res.get("ok"):
                return {"ok": False, "status_code": 404, "error": res.get("error", "Lỗi tạo giao dịch")}
            if res.get("already_paid"):
                return {"ok": True, "already_paid": True, "transaction": res.get("transaction"), "session_id": session_id}
            tx = res["transaction"]
            # Nếu trước đó có giao dịch QR_SANDBOX PENDING cùng số tiền thì chuyển method sang CASH
            if tx["method"] != "CASH":
                with self.db.session() as conn:
                    conn.execute(
                        "UPDATE payment_transactions SET method='CASH', is_sandbox=0 WHERE id=? AND status='PENDING'",
                        (tx["id"],),
                    )
            return self.confirm_payment(tx["tx_code"], actor=actor, actor_role=actor_role)

    def register_or_renew_monthly_pass(
        self,
        rfid_uid: str,
        plate: str,
        holder_name: str,
        months: int,
        method: str,
        actor: str,
        actor_role: str,
    ) -> dict[str, Any]:
        uid = rfid_uid.strip().upper()
        plate_clean = plate.strip().upper()
        method = method.upper()
        if not uid or not plate_clean:
            return {"ok": False, "status_code": 400, "error": "UID thẻ RFID và biển số xe không được để trống"}
        if months < 1 or months > 24:
            return {"ok": False, "status_code": 400, "error": "Số tháng phải từ 1 đến 24"}
        if method not in ("CASH", "QR_SANDBOX"):
            return {"ok": False, "status_code": 400, "error": "Phương thức phải là CASH hoặc QR_SANDBOX"}

        with self._lock:
            now_dt = datetime.now(timezone.utc).astimezone()
            now_iso = now_dt.isoformat(timespec="seconds")
            fee_per_month = int(float(self.db.get_setting("monthly_pass_fee", "500000")))
            qr_mins = int(float(self.db.get_setting("qr_expire_minutes", "10")))
            amount = fee_per_month * months
            expires_at = (now_dt + timedelta(minutes=qr_mins)).isoformat(timespec="seconds")

            with self.db.session() as conn:
                existing = conn.execute("SELECT * FROM monthly_passes WHERE rfid_uid=?", (uid,)).fetchone()
                if existing:
                    tx_type = "MONTHLY_RENEW"
                    pass_id = existing["id"]
                    # Do not change the plate on an ACTIVE pass before the renewal
                    # payment succeeds. The requested plate is stored in the transaction
                    # and becomes authoritative inside confirm_payment().
                    if existing["status"] != "ACTIVE":
                        conn.execute(
                            "UPDATE monthly_passes SET plate=?, plate_norm=?, holder_name=?, updated_at=? WHERE id=?",
                            (plate_clean, normalize_plate(plate_clean), holder_name.strip(), now_iso, pass_id),
                        )
                else:
                    tx_type = "MONTHLY_REGISTER"
                    cur = conn.execute(
                        """
                        INSERT INTO monthly_passes(rfid_uid, plate, plate_norm, holder_name, status, created_at, updated_at)
                        VALUES (?,?,?,?,'PENDING_PAYMENT',?,?)
                        """,
                        (uid, plate_clean, normalize_plate(plate_clean), holder_name.strip(), now_iso, now_iso),
                    )
                    pass_id = int(cur.lastrowid)

                # Hủy giao dịch PENDING cũ của vé tháng này (nếu tạo lại)
                conn.execute(
                    "UPDATE payment_transactions SET status='CANCELLED' WHERE monthly_pass_id=? AND status='PENDING'",
                    (pass_id,),
                )
                tx_code = self._new_tx_code("MP")
                is_sandbox = 1 if method == "QR_SANDBOX" else 0
                cur_tx = conn.execute(
                    """
                    INSERT INTO payment_transactions(
                        tx_code, tx_type, monthly_pass_id, rfid_uid, plate, months_count,
                        amount, method, is_sandbox, status, expires_at, created_by, created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,'PENDING',?,?,?)
                    """,
                    (tx_code, tx_type, pass_id, uid, plate_clean, months, amount, method, is_sandbox, expires_at, actor, now_iso),
                )
                tx_row = dict(conn.execute("SELECT * FROM payment_transactions WHERE id=?", (cur_tx.lastrowid,)).fetchone())
                pass_row = dict(conn.execute("SELECT * FROM monthly_passes WHERE id=?", (pass_id,)).fetchone())

            if method == "CASH":
                conf = self.confirm_payment(tx_code, actor=actor, actor_role=actor_role)
                if conf.get("ok"):
                    with self.db.session() as conn:
                        pass_row = dict(conn.execute("SELECT * FROM monthly_passes WHERE id=?", (pass_id,)).fetchone())
                    return {"ok": True, "monthly_pass": pass_row, "transaction": conf["transaction"]}
                return conf

            return {"ok": True, "monthly_pass": pass_row, "transaction": tx_row}

    def list_monthly_passes(self) -> list[dict[str, Any]]:
        now_dt = datetime.now(timezone.utc).astimezone()
        with self.db.session() as conn:
            rows = conn.execute("SELECT * FROM monthly_passes ORDER BY id DESC").fetchall()
            out = []
            for r in rows:
                d = dict(r)
                if d["status"] == "ACTIVE" and d["expires_at"]:
                    try:
                        if datetime.fromisoformat(d["expires_at"]) <= now_dt:
                            d["status"] = "EXPIRED"
                            conn.execute("UPDATE monthly_passes SET status='EXPIRED' WHERE id=?", (d["id"],))
                    except Exception:
                        pass
                out.append(d)
            return out

    def delete_monthly_pass(self, pass_id: int, actor: str, actor_role: str) -> dict[str, Any]:
        with self._lock:
            now = utc_now_iso()
            with self.db.session() as conn:
                row = conn.execute("SELECT * FROM monthly_passes WHERE id=?", (pass_id,)).fetchone()
                if not row:
                    return {"ok": False, "error": "Không tìm thấy vé tháng", "status_code": 404}
                deleted = dict(row)
                conn.execute(
                    "UPDATE payment_transactions SET status='CANCELLED', monthly_pass_id=NULL WHERE monthly_pass_id=? AND status='PENDING'",
                    (pass_id,),
                )
                conn.execute(
                    "UPDATE payment_transactions SET monthly_pass_id=NULL WHERE monthly_pass_id=?",
                    (pass_id,),
                )
                conn.execute("DELETE FROM monthly_passes WHERE id=?", (pass_id,))
                conn.execute(
                    """
                    INSERT INTO audit_logs(actor, actor_role, action, lane, turn_id, reason, details, created_at)
                    VALUES (?, ?, 'MONTHLY_PASS_DELETED', '', '', ?, ?, ?)
                    """,
                    (
                        actor,
                        actor_role,
                        f"Xóa vé tháng {deleted['rfid_uid']} ({deleted['plate']})",
                        json.dumps(
                            {
                                "pass_id": pass_id,
                                "rfid_uid": deleted["rfid_uid"],
                                "plate": deleted["plate"],
                                "holder_name": deleted.get("holder_name", ""),
                            },
                            ensure_ascii=False,
                        ),
                        now,
                    ),
                )
            return {"ok": True, "deleted": deleted}

    def list_transactions(self, limit: int = 100) -> list[dict[str, Any]]:
        now_dt = datetime.now(timezone.utc).astimezone()
        with self.db.session() as conn:
            self._expire_stale_pending_txs(conn, now_dt)
            rows = conn.execute("SELECT * FROM payment_transactions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def get_revenue_summary(self) -> dict[str, Any]:
        today = datetime.now().date()
        today_prefix = today.isoformat()
        with self.db.session() as conn:
            # Chỉ cộng giao dịch status = 'PAID' (loại trừ PENDING, EXPIRED, CANCELLED, WAIVED)
            cash_rev = int(
                conn.execute(
                    "SELECT COALESCE(SUM(amount),0) FROM payment_transactions WHERE status='PAID' AND is_sandbox=0"
                ).fetchone()[0]
            )
            sandbox_rev = int(
                conn.execute(
                    "SELECT COALESCE(SUM(amount),0) FROM payment_transactions WHERE status='PAID' AND is_sandbox=1"
                ).fetchone()[0]
            )
            guest_rev = int(
                conn.execute(
                    "SELECT COALESCE(SUM(amount),0) FROM payment_transactions WHERE status='PAID' AND tx_type='GUEST_EXIT'"
                ).fetchone()[0]
            )
            monthly_rev = int(
                conn.execute(
                    "SELECT COALESCE(SUM(amount),0) FROM payment_transactions WHERE status='PAID' AND tx_type IN ('MONTHLY_REGISTER','MONTHLY_RENEW')"
                ).fetchone()[0]
            )
            today_rev = int(
                conn.execute(
                    "SELECT COALESCE(SUM(amount),0) FROM payment_transactions WHERE status='PAID' AND paid_at LIKE ?",
                    (f"{today_prefix}%",),
                ).fetchone()[0]
            )
            paid_count = int(
                conn.execute("SELECT COUNT(*) FROM payment_transactions WHERE status='PAID'").fetchone()[0]
            )
            waived_count = int(
                conn.execute("SELECT COUNT(*) FROM payment_transactions WHERE status='WAIVED'").fetchone()[0]
            )

            days = []
            for offset in range(6, -1, -1):
                d = (today - timedelta(days=offset)).isoformat()
                in_c = int(conn.execute("SELECT COUNT(*) FROM parking_sessions WHERE entry_time LIKE ?", (f"{d}%",)).fetchone()[0])
                out_c = int(conn.execute("SELECT COUNT(*) FROM parking_sessions WHERE exit_time LIKE ?", (f"{d}%",)).fetchone()[0])
                d_cash = int(
                    conn.execute(
                        "SELECT COALESCE(SUM(amount),0) FROM payment_transactions WHERE status='PAID' AND is_sandbox=0 AND paid_at LIKE ?",
                        (f"{d}%",),
                    ).fetchone()[0]
                )
                d_sbx = int(
                    conn.execute(
                        "SELECT COALESCE(SUM(amount),0) FROM payment_transactions WHERE status='PAID' AND is_sandbox=1 AND paid_at LIKE ?",
                        (f"{d}%",),
                    ).fetchone()[0]
                )
                days.append(
                    {
                        "date": d,
                        "label": d[5:],
                        "in": in_c,
                        "out": out_c,
                        "revenue": d_cash + d_sbx,
                        "cash_revenue": d_cash,
                        "sandbox_revenue": d_sbx,
                    }
                )

        return {
            "total_revenue": cash_rev + sandbox_rev,
            "cash_revenue": cash_rev,
            "sandbox_revenue": sandbox_rev,
            "guest_revenue": guest_rev,
            "monthly_revenue": monthly_rev,
            "today_revenue": today_rev,
            "paid_count": paid_count,
            "waived_count": waived_count,
            "days": days,
        }
