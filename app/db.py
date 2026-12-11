from __future__ import annotations

import hashlib
import os
import secrets
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def hash_password(password: str, salt: str | None = None) -> str:
    if salt is None:
        salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000
    ).hex()
    return f"{salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    if "$" not in stored:
        return False
    salt, _ = stored.split("$", 1)
    return secrets.compare_digest(hash_password(password, salt), stored)


DEFAULT_SETTINGS: dict[str, str] = {
    "auto_mode": "true",
    "ocr_confidence_threshold": "0.85",
    "ocr_out_confidence_threshold": "0.70",
    "barrier_hold_seconds": "4.0",
    "in_close_delay_seconds": "2.0",
    "out_close_delay_seconds": "2.0",
    "entry_capture_delay_seconds": "0.8",
    "ir_debounce_ms": "400",
    "capacity": "6",
    "auto_register_rfid": "true",
    "strict_plate_match": "true",
    "require_ocr_pass": "false",
    "fee_enabled": "true",
    "fee_first_2h": "5000",
    "fee_per_extra_h": "3000",
    "fee_daily_max": "30000",
    "monthly_pass_fee": "500000",
    "qr_expire_minutes": "10",
    "image_retention_days": "30",
}

DEFAULT_SLOTS = [f"P0{i}" for i in range(1, 7)]

DEFAULT_CARDS = [
    ("04:A3:B2:11", "30A-123.45", "Khách thường", "ACTIVE"),
    ("04:72:AB:10", "29B-456.78", "Khách thường", "ACTIVE"),
    ("04:2D:83:9F", "30G-321.45", "Khách tháng", "ACTIVE"),
    ("04:C1:D4:20", "30F-789.12", "Khách thường", "ACTIVE"),
    ("04:11:22:33", "29C-888.66", "Khách thường", "ACTIVE"),
    ("04:44:55:66", "30H-111.22", "Khách thường", "ACTIVE"),
    ("04:77:88:99", "30K-333.44", "Khách tháng", "ACTIVE"),
    ("04:AA:BB:CC", "30M-555.66", "Khách thường", "ACTIVE"),
    ("04:XX:00:99", "—", "Chưa xác minh", "LOCKED"),
]


class Database:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._backup_before_migration_if_needed()
        self._init_schema()
        self._migrate_schema()
        self._seed_defaults()

    def _backup_before_migration_if_needed(self) -> None:
        if not self.db_path.exists() or self.db_path.stat().st_size == 0:
            return
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        try:
            has_mp = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='monthly_passes'"
            ).fetchone()
            has_users = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'"
            ).fetchone()
            if has_users and not has_mp:
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                bak = self.db_path.with_name(f"{self.db_path.stem}.bak_{stamp}.db")
                shutil.copy2(self.db_path, bak)
        finally:
            conn.close()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.session() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    full_name TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('admin', 'staff')),
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS auth_tokens (
                    token TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS rfid_cards (
                    uid TEXT PRIMARY KEY,
                    plate_hint TEXT NOT NULL DEFAULT '',
                    card_type TEXT NOT NULL DEFAULT 'Khách thường',
                    status TEXT NOT NULL CHECK(status IN ('ACTIVE', 'LOCKED')) DEFAULT 'ACTIVE',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS parking_slots (
                    slot_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL CHECK(status IN ('EMPTY', 'OCCUPIED', 'UNKNOWN')) DEFAULT 'EMPTY',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS parking_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_code TEXT UNIQUE NOT NULL,
                    rfid_uid TEXT NOT NULL,
                    plate_in TEXT NOT NULL DEFAULT '',
                    plate_in_norm TEXT NOT NULL DEFAULT '',
                    plate_out TEXT NOT NULL DEFAULT '',
                    plate_out_norm TEXT NOT NULL DEFAULT '',
                    image_in_path TEXT,
                    crop_in_path TEXT,
                    image_out_path TEXT,
                    crop_out_path TEXT,
                    entry_time TEXT NOT NULL,
                    exit_time TEXT,
                    fee_amount INTEGER NOT NULL DEFAULT 0,
                    payment_status TEXT NOT NULL DEFAULT 'UNPAID',
                    payment_method TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL CHECK(status IN ('OPEN', 'CLOSED', 'CANCELLED')) DEFAULT 'OPEN',
                    notes TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS gate_turns (
                    turn_id TEXT PRIMARY KEY,
                    lane TEXT NOT NULL CHECK(lane IN ('IN', 'OUT')),
                    rfid_uid TEXT NOT NULL DEFAULT '',
                    detected_at TEXT NOT NULL,
                    swiped_at TEXT,
                    image_saved INTEGER NOT NULL DEFAULT 0,
                    plate_read INTEGER NOT NULL DEFAULT 0,
                    plate_text TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 0.0,
                    image_path TEXT,
                    crop_path TEXT,
                    decision TEXT NOT NULL CHECK(decision IN ('PENDING_CARD', 'AUTO_APPROVED', 'PENDING_REVIEW', 'MANUAL_APPROVED', 'REJECTED', 'CANCELLED')),
                    decision_reason TEXT NOT NULL DEFAULT '',
                    session_id INTEGER REFERENCES parking_sessions(id),
                    resolved_by TEXT,
                    resolved_at TEXT
                );

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor TEXT NOT NULL,
                    actor_role TEXT NOT NULL,
                    action TEXT NOT NULL,
                    lane TEXT NOT NULL DEFAULT '',
                    turn_id TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    details TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    severity TEXT NOT NULL CHECK(severity IN ('INFO', 'WARN', 'ERROR')),
                    code TEXT NOT NULL,
                    lane TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL,
                    turn_id TEXT NOT NULL DEFAULT '',
                    is_resolved INTEGER NOT NULL DEFAULT 0,
                    resolved_by TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    resolved_at TEXT
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS monthly_passes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rfid_uid TEXT UNIQUE NOT NULL,
                    plate TEXT NOT NULL,
                    plate_norm TEXT NOT NULL,
                    holder_name TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL CHECK(status IN ('PENDING_PAYMENT', 'ACTIVE', 'EXPIRED', 'CANCELLED')) DEFAULT 'PENDING_PAYMENT',
                    starts_at TEXT,
                    expires_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS payment_transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tx_code TEXT UNIQUE NOT NULL,
                    tx_type TEXT NOT NULL CHECK(tx_type IN ('GUEST_EXIT', 'MONTHLY_REGISTER', 'MONTHLY_RENEW')),
                    session_id INTEGER REFERENCES parking_sessions(id),
                    monthly_pass_id INTEGER REFERENCES monthly_passes(id),
                    rfid_uid TEXT NOT NULL DEFAULT '',
                    plate TEXT NOT NULL DEFAULT '',
                    months_count INTEGER NOT NULL DEFAULT 0,
                    amount INTEGER NOT NULL,
                    method TEXT NOT NULL CHECK(method IN ('QR_SANDBOX', 'CASH', 'WAIVE')),
                    is_sandbox INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL CHECK(status IN ('PENDING', 'PAID', 'EXPIRED', 'CANCELLED', 'WAIVED')) DEFAULT 'PENDING',
                    expires_at TEXT,
                    created_by TEXT NOT NULL DEFAULT 'SYSTEM',
                    confirmed_by TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    pass_applied INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    paid_at TEXT
                );
                """
            )

    def _migrate_schema(self) -> None:
        with self.session() as conn:
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(parking_sessions)").fetchall()
            }
            migrations = [
                ("customer_type", "TEXT NOT NULL DEFAULT 'GUEST'"),
                ("monthly_pass_id", "INTEGER"),
                ("tariff_snapshot", "TEXT NOT NULL DEFAULT ''"),
                ("exit_granted", "INTEGER NOT NULL DEFAULT 0"),
                ("paid_tx_code", "TEXT NOT NULL DEFAULT ''"),
            ]
            migrated_now = False
            for col_name, col_def in migrations:
                if col_name not in cols:
                    conn.execute(f"ALTER TABLE parking_sessions ADD COLUMN {col_name} {col_def}")
                    migrated_now = True
            if migrated_now:
                # Tự động bật thu phí khi nâng cấp từ bản cũ
                conn.execute(
                    "INSERT INTO settings(key, value, updated_at) VALUES ('fee_enabled', 'true', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value='true', updated_at=excluded.updated_at",
                    (utc_now_iso(),),
                )

    def _seed_defaults(self) -> None:
        now = utc_now_iso()
        with self.session() as conn:
            # Users
            existing_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            if existing_users == 0:
                users = [
                    ("admin", "Quản trị viên", hash_password("admin123"), "admin", 1, now),
                    ("staff01", "Nhân viên Trực 01", hash_password("staff123"), "staff", 1, now),
                    ("staff02", "Nhân viên Trực 02", hash_password("staff123"), "staff", 0, now),
                ]
                conn.executemany(
                    "INSERT INTO users(username, full_name, password_hash, role, is_active, created_at) VALUES (?,?,?,?,?,?)",
                    users,
                )

            # Slots
            for slot_id in DEFAULT_SLOTS:
                conn.execute(
                    "INSERT OR IGNORE INTO parking_slots(slot_id, status, updated_at) VALUES (?,?,?)",
                    (slot_id, "EMPTY", now),
                )

            # RFID cards
            existing_cards = conn.execute("SELECT COUNT(*) FROM rfid_cards").fetchone()[0]
            if existing_cards == 0:
                conn.executemany(
                    "INSERT INTO rfid_cards(uid, plate_hint, card_type, status, updated_at) VALUES (?,?,?,?,?)",
                    [(uid, hint, ctype, st, now) for uid, hint, ctype, st in DEFAULT_CARDS],
                )

            # Settings
            for k, v in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings(key, value, updated_at) VALUES (?,?,?)",
                    (k, v, now),
                )

    def get_settings(self) -> dict[str, str]:
        with self.session() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            return {r["key"]: r["value"] for r in rows}

    def get_setting(self, key: str, default: str = "") -> str:
        with self.session() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return row["value"] if row else default

    def set_settings(self, updates: dict[str, Any]) -> dict[str, str]:
        now = utc_now_iso()
        with self.session() as conn:
            for k, v in updates.items():
                val = str(v).lower() if isinstance(v, bool) else str(v)
                conn.execute(
                    """
                    INSERT INTO settings(key, value, updated_at) VALUES (?,?,?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                    """,
                    (k, val, now),
                )
        return self.get_settings()
