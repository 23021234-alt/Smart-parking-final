import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME_DIR = Path(__file__).resolve().parent
TZ = timezone(timedelta(hours=7))
CAPACITY = 6


class Problem(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def now():
    return datetime.now(TZ).isoformat(timespec="seconds")


def password_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 600_000)
    return salt + ":" + key.hex()


def verify(password, stored):
    return hmac.compare_digest(password_hash(password, stored.split(":")[0]), stored)


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def new_id():
    return secrets.token_urlsafe(18)


def log(s, actor, message, kind="info", source="system"):
    s["logs"].insert(0, dict(id=new_id(), at=now(), actor=actor, text=message,
                             kind=kind, source=source))
    s["logs"] = s["logs"][:500]


def seed(demo):
    if not demo and not os.environ.get("PARK_ADMIN_PASSWORD"):
        raise RuntimeError("Configure PARK_ADMIN_PASSWORD before first startup.")
    admin_password = os.environ.get("PARK_ADMIN_PASSWORD", "AdminDemo2026!")
    staff_password = os.environ.get("PARK_STAFF_PASSWORD", "StaffDemo2026!")
    if len(admin_password) < 10 or (demo and len(staff_password) < 10):
        raise RuntimeError("Initial passwords must have at least 10 characters.")
    s = dict(revision=0, demo=demo, users={
        "admin": dict(role="admin", active=True, password=password_hash(admin_password))
    }, tokens={}, cars=[], cards={}, payments={}, lanes={"IN": None, "OUT": None},
        gates={"IN": False, "OUT": False}, log_cutoff=None, logs=[],
        settings=dict(mode="AUTO", confidence=85, first=5000, next=3000, cap=30000))
    if demo:
        s["users"]["staff01"] = dict(role="staff", active=True, password=password_hash(staff_password))
        base = datetime.now(TZ)
        samples = (
            ("30A-123.45", "04:A3:B2:11", 1), ("30G-321.45", "04:2D:83:9F", 2),
            ("29C-888.66", "04:AB:19:70", 4), ("30F-567.89", "04:EE:21:56", 6),
            ("29B-456.78", "04:72:AB:10", None), ("30F-789.12", "04:4D:91:AC", None),
        )
        for i, (plate, uid, slot) in enumerate(samples):
            entered = (base - timedelta(minutes=(i + 1) * 27)).isoformat(timespec="seconds")
            s["cards"][uid] = dict(plate=plate, type="monthly" if i == 1 else "guest",
                                    active=True, expires=(base.date() + timedelta(days=30)).isoformat() if i == 1 else "")
            car = dict(id=new_id(), plate=plate, uid=uid, slot=slot or 3, entered=entered,
                       exited=None, fee=None, method=None)
            if slot is None:
                car.update(exited=(base - timedelta(minutes=20 + i)).isoformat(timespec="seconds"),
                           fee=15000 + 5000 * (i == 4), method="cash" if i == 4 else "sandbox")
            s["cars"].append(car)
        s["lanes"]["IN"] = evidence(s["cars"][0], "Hợp lệ", 96.8)
        s["lanes"]["OUT"] = evidence(s["cars"][4], "Đã xác nhận", 96.8)
        log(s, "Hệ thống", "Camera IN và OUT sẵn sàng mô phỏng")
        log(s, "Hệ thống", "RFID chưa đăng ký ở cổng IN", "warn", "entry")
        log(s, "Hệ thống", "OCR thấp ở cổng OUT, cần đối chiếu", "warn", "exit")
    return s


class Store:
    def __init__(self):
        self.dsn = os.environ.get("PARK_DATABASE_URL")
        self.path = os.environ.get("PARK_DB", str(HOME_DIR / "data" / "parking.sqlite3"))
        if self.dsn:
            import psycopg
            self.pg = psycopg
        else:
            Path(self.path).resolve().parent.mkdir(parents=True, exist_ok=True)
        demo = os.environ.get("PARK_DEMO", "1") == "1"
        with self.connection() as db:
            db.execute("CREATE TABLE IF NOT EXISTS parking_state (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
            if not db.execute("SELECT id FROM parking_state WHERE id=1").fetchone():
                statement = "INSERT INTO parking_state (id,payload) VALUES (1,%s) ON CONFLICT DO NOTHING"
                db.execute(statement if self.dsn else statement.replace("%s", "?"), (json.dumps(seed(demo)),))
            saved = json.loads(db.execute("SELECT payload FROM parking_state WHERE id=1").fetchone()[0])
            if saved["demo"] != demo:
                raise RuntimeError("Use a separate database for PARK_DEMO=0.")

    @contextmanager
    def connection(self):
        db = self.pg.connect(self.dsn) if self.dsn else sqlite3.connect(self.path, timeout=15)
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def apply(self, fn, write=False):
        with self.connection() as db:
            sql = "SELECT payload FROM parking_state WHERE id=1"
            if write and not self.dsn:
                db.execute("BEGIN IMMEDIATE")
            if write and self.dsn:
                sql += " FOR UPDATE"
            s = json.loads(db.execute(sql).fetchone()[0])
            answer = fn(s)
            if write:
                s["revision"] += 1
                update = "UPDATE parking_state SET payload=%s WHERE id=1"
                db.execute(update if self.dsn else update.replace("%s", "?"), (json.dumps(s),))
            return answer


def authenticate(s, token):
    session = s["tokens"].get(digest(token)) if token else None
    if session and session["expires"] > now():
        user = s["users"].get(session["user"])
        if user and user["active"]:
            return dict(username=session["user"], role=user["role"])
    raise Problem("Phiên đăng nhập đã hết hạn.", 401)


def need(data, key, maxlen=80):
    value = data.get(key, "")
    if not isinstance(value, str) or not (0 < len(value.strip()) <= maxlen):
        raise Problem(f"Giá trị không hợp lệ: {key}.")
    return value.strip()


def num(data, key, maxvalue):
    value = data.get(key)
    if type(value) is not int or not 0 <= value <= maxvalue:
        raise Problem(f"{key} phải là số nguyên từ 0 đến {maxvalue}.")
    return value


def normalize(value):
    return re.sub(r"[^A-Z0-9]", "", unicodedata.normalize("NFKC", value).upper())


def card_uid(value):
    uid = re.sub(r"[\s:-]", "", value.upper())
    if not re.fullmatch(r"(?:[0-9A-F]{8}|[0-9A-F]{14}|[0-9A-F]{20})", uid):
        raise Problem("UID cần có 4, 7 hoặc 10 byte hệ hex, ví dụ 04:A3:B2:11.")
    return ":".join(uid[i:i+2] for i in range(0, len(uid), 2))


def evidence(car, result, confidence=None):
    return dict(plate=car["plate"], uid=car["uid"], confidence=confidence, result=result,
                fee=car.get("fee"))


def active_cars(s):
    return [car for car in s["cars"] if not car["exited"]]


def ensure_demo(s):
    if not s["demo"]:
        raise Problem("Thao tác này cần chế độ mô phỏng.", 403)


def pricing(s, car):
    cfg = s["settings"]
    start = datetime.fromisoformat(car["entered"])
    seconds = max(1, (datetime.now(TZ) - start).total_seconds())
    hours = int((seconds + 3599) // 3600) or 1
    days, remaining = divmod(hours, 24)

    def amount(block):
        return min(cfg["cap"], cfg["first"] + cfg["next"] * max(0, block - 2))
    return days * amount(24) + (amount(remaining) if remaining else 0)


def active_subscription(s, car):
    card = s["cards"].get(car["uid"], {})
    return (card.get("active") and card.get("type") == "monthly"
            and card.get("expires", "") >= datetime.now(TZ).date().isoformat())


ADMIN_ACTIONS = {"add-card", "edit-card", "toggle-card", "add-user", "toggle-user",
                 "reset-user", "fees", "settings", "ack"}


def action(s, user, name, data):
    actor = user["username"]
    if name in ADMIN_ACTIONS and user["role"] != "admin":
        raise Problem("Chức năng này dành cho quản trị viên.", 403)
    if name == "mode":
        s["settings"]["mode"] = "MANUAL" if s["settings"]["mode"] == "AUTO" else "AUTO"
        log(s, actor, "Chế độ " + s["settings"]["mode"], source="settings")
    elif name == "gate":
        ensure_demo(s)
        lane, command = data.get("lane"), data.get("command")
        if lane not in ("IN", "OUT") or command not in ("open", "close"):
            raise Problem("Lệnh barrier không hợp lệ.")
        reason = need(data, "reason", 160)
        s["gates"][lane] = command == "open"
        log(s, actor, f"Barrier {lane}: {'mở' if command == 'open' else 'đóng'} mô phỏng · {reason}",
            "warn" if command == "open" else "info", "gate")
    elif name == "clear-log":
        log(s, actor, "Đã xóa hiển thị nhật ký Staff")
        s["log_cutoff"] = s["logs"][0]["id"]
    elif name == "entry":
        ensure_demo(s)
        if s["settings"]["mode"] != "AUTO":
            raise Problem("Hãy bật AUTO trước khi mô phỏng lượt vào.", 409)
        plate = need(data, "plate", 16).upper()
        if not re.fullmatch(r"[A-Z0-9 .-]{5,16}", plate) or len(normalize(plate)) < 5:
            raise Problem("Hãy nhập biển số hợp lệ.")
        uid = card_uid(need(data, "uid", 40))
        used = active_cars(s)
        card = s["cards"].get(uid)
        conf = num(data, "confidence", 100)
        candidate = dict(plate=plate, uid=uid)
        reason = None
        if not card or not card["active"]:
            reason = "Thẻ RFID chưa đăng ký hoặc đã khóa"
        elif normalize(card["plate"]) != normalize(plate):
            reason = "Biển số không khớp thẻ RFID"
        elif conf < s["settings"]["confidence"] and data.get("reviewed") is not True:
            reason = "OCR dưới ngưỡng, cần nhân viên đối chiếu"
        elif any(c["uid"] == uid or normalize(c["plate"]) == normalize(plate) for c in used):
            reason = "Xe hoặc thẻ đã có phiên đang gửi"
        free = next((i for i in range(1, CAPACITY + 1) if all(c["slot"] != i for c in used)), None)
        if reason is None and free is None:
            reason = "Bãi đã đầy"
        if reason:
            s["lanes"]["IN"] = evidence(candidate, reason, conf)
            log(s, actor, f"{plate} · {reason}", "warn", "entry")
            return dict(message=reason, denied=True)
        car = dict(id=new_id(), **candidate, slot=free, entered=now(), exited=None, fee=None, method=None)
        s["cars"].append(car)
        s["lanes"]["IN"] = evidence(car, "Đã đối chiếu" if data.get("reviewed") is True else "Hợp lệ", conf)
        log(s, actor, f"{plate} vào bãi · Ô P{free}", "ok", "entry")
    elif name == "quote":
        ensure_demo(s)
        if s["settings"]["mode"] != "AUTO":
            raise Problem("Hãy bật AUTO trước khi mô phỏng lượt ra.", 409)
        car = next((v for v in active_cars(s) if v["id"] == data.get("car")), None)
        if not car:
            raise Problem("Phiên gửi xe đã kết thúc hoặc không tồn tại.", 404)
        if (normalize(need(data, "plate", 16)) != normalize(car["plate"])
                or card_uid(need(data, "uid", 40)) != car["uid"]):
            log(s, actor, f"{car['plate']} · Bằng chứng cổng ra không khớp", "warn", "exit")
            return dict(message="Biển số hoặc RFID cổng ra không khớp.", denied=True)
        card = s["cards"].get(car["uid"])
        if not card or not card["active"]:
            log(s, actor, f"{car['plate']} · Thẻ bị khóa ở cổng ra", "warn", "exit")
            return dict(message="Thẻ RFID đã khóa. Liên hệ Admin.", denied=True)
        existing = next((k for k, p in s["payments"].items() if p["car"] == car["id"]), None)
        if existing:
            return dict(payment=existing)
        token = new_id()
        fee = 0 if active_subscription(s, car) else pricing(s, car)
        s["payments"][token] = dict(car=car["id"], fee=fee, status="pending", covered=active_subscription(s, car))
        s["lanes"]["OUT"] = evidence({**car, "fee": fee}, "Chờ xác nhận")
        log(s, actor, f"{car['plate']} · Đã lập phí {fee:,} đ", "info", "payment")
        return dict(payment=token)
    elif name == "cancel-payment":
        ensure_demo(s)
        token = need(data, "token", 100)
        payment = s["payments"].get(token)
        if not payment or payment["status"] != "pending":
            raise Problem("Chỉ hủy được giao dịch đang chờ.", 409)
        del s["payments"][token]
        s["lanes"]["OUT"] = None
        log(s, actor, "Đã hủy giao dịch đang chờ", "info", "payment")
    elif name == "settle":
        ensure_demo(s)
        token = need(data, "token", 100)
        payment = s["payments"].get(token)
        if not payment:
            raise Problem("Không tìm thấy giao dịch.", 404)
        if payment["status"] == "paid":
            return dict(message="Giao dịch đã được xác nhận trước đó.")
        method = data.get("method")
        if method not in ("cash", "sandbox", "monthly") or (method == "monthly") != payment["covered"]:
            raise Problem("Phương thức thanh toán không phù hợp.")
        payment.update(status="paid", method=method, paid_at=now())
        car = next(v for v in s["cars"] if v["id"] == payment["car"])
        s["lanes"]["OUT"] = evidence({**car, "fee": payment["fee"]}, "Đã xác nhận phí · Chờ xe qua")
        log(s, actor, f"{car['plate']} · Xác nhận phí {payment['fee']:,} đ", "ok", "payment")
    elif name == "exit":
        ensure_demo(s)
        payment = s["payments"].get(need(data, "token", 100))
        if not payment or payment["status"] != "paid":
            raise Problem("Cần xác nhận phí trước khi ghi nhận xe qua.", 409)
        car = next(v for v in s["cars"] if v["id"] == payment["car"])
        if car["exited"]:
            return dict(message="Lượt ra đã được ghi nhận trước đó.")
        if s["settings"]["mode"] != "AUTO":
            raise Problem("Hãy bật AUTO trước khi mô phỏng xe qua.", 409)
        car.update(exited=now(), fee=payment["fee"], method=payment["method"])
        s["lanes"]["OUT"] = evidence(car, "Xe đã ra")
        log(s, actor, f"{car['plate']} ra bãi · Trả ô P{car['slot']}", "ok", "exit")
    elif name in ("add-card", "edit-card"):
        uid = card_uid(need(data, "uid", 40))
        if (uid in s["cards"]) == (name == "add-card"):
            raise Problem("UID đã tồn tại." if name == "add-card" else "Không tìm thấy thẻ.", 409)
        current = s["cards"].get(uid, {})
        plate = need(data, "plate", 16).upper()
        if not re.fullmatch(r"[A-Z0-9 .-]{5,16}", plate) or len(normalize(plate)) < 5:
            raise Problem("Biển số không hợp lệ.")
        if any(c["uid"] == uid and normalize(c["plate"]) != normalize(plate) for c in active_cars(s)):
            raise Problem("Không đổi biển số liên kết khi thẻ có phiên đang gửi.", 409)
        kind = data.get("type")
        if kind not in ("guest", "monthly"):
            raise Problem("Loại thẻ không hợp lệ.")
        expires = ""
        if kind == "monthly":
            try:
                expires = datetime.strptime(need(data, "expires", 10), "%Y-%m-%d").date().isoformat()
            except ValueError:
                raise Problem("Cần ngày hết hạn thẻ tháng.")
        s["cards"][uid] = dict(plate=plate, type=kind, active=current.get("active", True), expires=expires)
        log(s, actor, f"{'Đăng ký' if name == 'add-card' else 'Cập nhật'} RFID {uid} · {plate}", source="rfid")
    elif name == "toggle-card":
        uid = card_uid(need(data, "uid", 40))
        if uid not in s["cards"] or type(data.get("active")) is not bool:
            raise Problem("Thẻ hoặc trạng thái không hợp lệ.", 404)
        s["cards"][uid]["active"] = data["active"]
        log(s, actor, f"{'Mở khóa' if data['active'] else 'Khóa'} RFID {uid}", "warn", "rfid")
    elif name in ("add-user", "toggle-user", "reset-user"):
        username = need(data, "username", 32).lower()
        if not re.fullmatch(r"[a-z0-9_.-]{3,32}", username):
            raise Problem("Tên tài khoản cần 3–32 ký tự a-z, 0-9, dấu gạch hoặc dấu chấm.")
        existing = s["users"].get(username)
        if name == "add-user" and existing:
            raise Problem("Tên tài khoản đã tồn tại.", 409)
        if name != "add-user" and (not existing or existing["role"] != "staff"):
            raise Problem("Chỉ quản lý trạng thái và mật khẩu tài khoản Staff tại đây.", 403)
        if name == "toggle-user":
            if type(data.get("active")) is not bool:
                raise Problem("Trạng thái tài khoản không hợp lệ.")
            existing["active"] = data["active"]
        else:
            pwd = need(data, "password", 128)
            if len(pwd) < 10:
                raise Problem("Mật khẩu cần ít nhất 10 ký tự.")
            if name == "add-user":
                s["users"][username] = dict(role="staff", active=True, password=password_hash(pwd))
            else:
                existing["password"] = password_hash(pwd)
        if name != "add-user":
            s["tokens"] = {k: v for k, v in s["tokens"].items() if v["user"] != username}
        log(s, actor, f"{ {'add-user':'Tạo tài khoản', 'toggle-user':'Đổi trạng thái', 'reset-user':'Đặt lại mật khẩu'}[name]} {username}", source="user")
    elif name == "fees":
        s["settings"].update({k: num(data, k, 100_000_000) for k in ("first", "next", "cap")})
        log(s, actor, "Cập nhật bảng giá gửi xe", source="settings")
    elif name == "settings":
        mode = data.get("mode")
        if mode not in ("AUTO", "MANUAL"):
            raise Problem("Chế độ vận hành không hợp lệ.")
        s["settings"].update(mode=mode, confidence=num(data, "confidence", 100))
        log(s, actor, "Cập nhật chế độ và ngưỡng OCR", source="settings")
    elif name == "ack":
        item = next((v for v in s["logs"] if v["id"] == data.get("id") and v["kind"] == "warn"), None)
        if not item:
            raise Problem("Cảnh báo không tồn tại.", 404)
        if not item.get("ack"):
            item["ack"] = dict(by=actor, at=now())
            log(s, actor, f"Đã xem cảnh báo · {item['text']}", source="alert")
    else:
        raise Problem("Chức năng không tồn tại.", 404)
    return dict(message="Đã lưu.")


def snapshot(s, user):
    today = datetime.now(TZ).date()
    active = active_cars(s)
    history = sorted(s["cars"], key=lambda row: row["entered"], reverse=True)
    slots = [next((c["plate"] for c in active if c["slot"] == i), None) for i in range(1, CAPACITY + 1)]
    payments = [dict(token=k, plate=next(c["plate"] for c in s["cars"] if c["id"] == p["car"]), **p)
                for k, p in s["payments"].items()
                if any(c["id"] == p["car"] and not c["exited"] for c in active)]
    cutoff = s["log_cutoff"]
    visible_count = next((i + 1 for i, row in enumerate(s["logs"]) if row["id"] == cutoff),
                         0 if cutoff else len(s["logs"]))
    series = []
    for n in range(6, -1, -1):
        date = (today - timedelta(days=n)).isoformat()
        # Seeded finished rows have no separate payment record.
        paid = [p["fee"] for p in s["payments"].values()
                if p["status"] == "paid" and p["paid_at"][:10] == date]
        recorded = {p["car"] for p in s["payments"].values()}
        paid += [c["fee"] for c in history if c["exited"] and c["exited"][:10] == date and c["id"] not in recorded]
        series.append(dict(date=date, entered=sum(c["entered"][:10] == date for c in history),
                           exited=sum(bool(c["exited"] and c["exited"][:10] == date) for c in history),
                           revenue=sum(paid)))
    result = dict(revision=s["revision"], user=user, demo=s["demo"], lanes=s["lanes"], gates=s["gates"],
                  settings=s["settings"], slots=slots, active=active, payments=payments, today=series[-1],
                  staff_logs=s["logs"][:min(visible_count, 30)])
    if user["role"] == "admin":
        recorded = {p["car"] for p in s["payments"].values()}
        ledger = list(s["payments"].values()) + [
            dict(status="paid", method=c["method"], fee=c["fee"])
            for c in history if c["exited"] and c["id"] not in recorded]
        result.update(history=history, series=series, ledger=ledger, cards=s["cards"], logs=s["logs"],
                      users=[dict(username=k, role=v["role"], active=v["active"]) for k, v in s["users"].items()])
    return result

