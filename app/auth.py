from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from typing import Iterable

from starlette.requests import Request
from starlette.responses import JSONResponse

from .db import Database, utc_now_iso, verify_password

TOKEN_COOKIE_NAME = "sp_token"
TOKEN_TTL_HOURS = 24


def authenticate_user(db: Database, username: str, password: str) -> dict | None:
    with db.session() as conn:
        row = conn.execute(
            "SELECT id, username, full_name, password_hash, role, is_active FROM users WHERE username=?",
            (username.strip(),),
        ).fetchone()
    if not row or not row["is_active"]:
        return None
    if not verify_password(password, row["password_hash"]):
        return None
    return {
        "id": row["id"],
        "username": row["username"],
        "full_name": row["full_name"],
        "role": row["role"],
    }


def create_token(db: Database, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc).astimezone()
    expires = now + timedelta(hours=TOKEN_TTL_HOURS)
    with db.session() as conn:
        conn.execute(
            "INSERT INTO auth_tokens(token, user_id, created_at, expires_at) VALUES (?,?,?,?)",
            (token, user_id, now.isoformat(timespec="seconds"), expires.isoformat(timespec="seconds")),
        )
    return token


def revoke_token(db: Database, token: str) -> None:
    with db.session() as conn:
        conn.execute("DELETE FROM auth_tokens WHERE token=?", (token,))


def extract_token(request: Request) -> str | None:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    cookie_token = request.cookies.get(TOKEN_COOKIE_NAME)
    if cookie_token:
        return cookie_token.strip()
    query_token = request.query_params.get("token")
    if query_token:
        return query_token.strip()
    return None


def verify_token(db: Database, token: str | None) -> dict | None:
    if not token:
        return None
    with db.session() as conn:
        row = conn.execute(
            """
            SELECT t.token, t.expires_at, u.id, u.username, u.full_name, u.role, u.is_active
            FROM auth_tokens t
            JOIN users u ON u.id = t.user_id
            WHERE t.token = ?
            """,
            (token,),
        ).fetchone()
    if not row or not row["is_active"]:
        return None
    try:
        exp = datetime.fromisoformat(row["expires_at"])
        if datetime.now(timezone.utc).astimezone() > exp:
            revoke_token(db, token)
            return None
    except ValueError:
        return None
    return {
        "id": row["id"],
        "username": row["username"],
        "full_name": row["full_name"],
        "role": row["role"],
        "token": row["token"],
    }


def require_user(
    request: Request, db: Database, allowed_roles: Iterable[str] | None = None
) -> tuple[dict | None, JSONResponse | None]:
    token = extract_token(request)
    user = verify_token(db, token)
    if not user:
        return None, JSONResponse({"detail": "Chưa đăng nhập hoặc phiên hết hạn."}, status_code=401)
    if allowed_roles is not None and user["role"] not in set(allowed_roles):
        return None, JSONResponse(
            {"detail": "Tài khoản không có quyền thực hiện thao tác này."}, status_code=403
        )
    return user, None
