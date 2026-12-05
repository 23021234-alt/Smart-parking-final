import asyncio
import json
import os
import time
from datetime import datetime, timedelta
from html import escape
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocketDisconnect

from parking import HOME_DIR, Problem, Store, TZ, action, authenticate, digest, need, new_id, now, snapshot, verify

WEB = HOME_DIR / "web"
COOKIE = "parking_session"
SECURE = os.environ.get("PARK_SECURE_COOKIE", "0") == "1"
HOSTS = os.environ.get("PARK_ALLOWED_HOSTS", "127.0.0.1,localhost").split(",")
PUBLIC_BASE_URL = os.environ.get("PARK_PUBLIC_BASE_URL", "").rstrip("/")
STORE = Store()
LOGIN_FAILURES = {}
DUMMY_HASH = "00" * 16 + ":" + "00" * 32


async def payload(request):
    if request.headers.get("X-Parking-Action") != "1":
        raise Problem("Yêu cầu cần được gửi từ giao diện Smart Parking.", 403)
    buffer = bytearray()
    async for chunk in request.stream():
        buffer.extend(chunk)
        if len(buffer) > 4096:
            raise Problem("Dữ liệu quá lớn.", 413)
    try:
        data = json.loads(buffer)
    except (ValueError, UnicodeError):
        raise Problem("Dữ liệu JSON không hợp lệ.")
    if not isinstance(data, dict):
        raise Problem("Dữ liệu cần là một đối tượng JSON.")
    return data


def no_cache(response):
    response.headers["Cache-Control"] = "no-store"
    return response


async def home(request):
    try:
        identity = await run_in_threadpool(STORE.apply, lambda s: authenticate(s, request.cookies.get(COOKIE)))
    except Problem:
        return no_cache(FileResponse(WEB / "login.html"))
    return no_cache(RedirectResponse("/" + identity["role"], 303))


async def asset(request):
    name = request.path_params["name"]
    if name not in {"common.css", "common.js", "staff.js", "admin.js", "login.js", "customer.js"}:
        raise HTTPException(404)
    return FileResponse(WEB / name)


async def page(request):
    try:
        identity = await run_in_threadpool(STORE.apply, lambda s: authenticate(s, request.cookies.get(COOKIE)))
    except Problem:
        return RedirectResponse("/", 303)
    role = request.path_params["role"]
    if role not in ("admin", "staff"):
        raise HTTPException(404)
    if role == "admin" and identity["role"] != "admin":
        return RedirectResponse("/staff", 303)
    return no_cache(FileResponse(WEB / (role + ".html")))


async def login(request):
    data = await payload(request)
    username, password = need(data, "username", 32).lower(), need(data, "password", 128)
    address = request.client.host if request.client else "unknown"
    moment = time.monotonic()
    for key, (expiry, _) in list(LOGIN_FAILURES.items()):
        if expiry <= moment:
            del LOGIN_FAILURES[key]
    expiry, attempts = LOGIN_FAILURES.get(address, (moment + 60, 0))
    if attempts >= 20:
        raise Problem("Đã thử quá nhiều lần. Hãy thử lại sau một phút.", 429)
    LOGIN_FAILURES[address] = (expiry, attempts + 1)
    token = new_id()

    def write(s):
        user = s["users"].get(username)
        match = verify(password, user["password"] if user else DUMMY_HASH)
        if not user or not user["active"] or not match:
            raise Problem("Thông tin đăng nhập không hợp lệ.", 401)
        s["tokens"] = {k: v for k, v in s["tokens"].items() if v["expires"] > now()}
        s["tokens"][digest(token)] = dict(user=username, expires=(datetime.now(TZ) + timedelta(hours=12)).isoformat(timespec="seconds"))
        return user["role"]

    role = await run_in_threadpool(STORE.apply, write, True)
    LOGIN_FAILURES.pop(address, None)
    response = no_cache(JSONResponse({"redirect": "/" + role}))
    response.set_cookie(COOKIE, token, max_age=43200, httponly=True, secure=SECURE, samesite="strict")
    return response


async def logout(request):
    await payload(request)
    token = request.cookies.get(COOKIE)
    if token:
        await run_in_threadpool(STORE.apply, lambda s: s["tokens"].pop(digest(token), None), True)
    response = no_cache(JSONResponse({"redirect": "/"}))
    response.delete_cookie(COOKIE)
    return response


async def state(request):
    data = await run_in_threadpool(STORE.apply, lambda s: snapshot(s, authenticate(s, request.cookies.get(COOKIE))))
    return no_cache(JSONResponse(data))


async def mutate(request):
    data = await payload(request)
    verb = request.path_params["verb"]
    token = request.cookies.get(COOKIE)

    def write(s):
        user = authenticate(s, token)
        return action(s, user, verb, data)

    result = await run_in_threadpool(STORE.apply, write, True)
    return no_cache(JSONResponse(result))


async def realtime(ws):
    origin = urlsplit(ws.headers.get("origin", ""))
    if origin.scheme not in ("http", "https") or origin.netloc != ws.headers.get("host"):
        await ws.close(code=1008)
        return
    await ws.accept()
    last = None
    try:
        while True:
            token = ws.cookies.get(COOKIE)
            revision = await run_in_threadpool(STORE.apply, lambda s: (authenticate(s, token), s["revision"])[1])
            if revision != last:
                await ws.send_json({"revision": revision})
                last = revision
            try:
                if (await asyncio.wait_for(ws.receive(), timeout=0.6))["type"] == "websocket.disconnect":
                    return
            except asyncio.TimeoutError:
                continue
    except Problem:
        await ws.close(code=1008)
    except WebSocketDisconnect:
        return


def public_payment(s, token):
    payment = s["payments"].get(token)
    if not s["demo"] or not payment or payment["covered"]:
        raise Problem("Giao dịch mô phỏng không tồn tại.", 404)
    car = next(v for v in s["cars"] if v["id"] == payment["car"])
    if car["exited"]:
        raise Problem("Phiên gửi xe đã kết thúc.", 410)
    return payment


async def customer(request):
    token = request.path_params["token"]
    payment = await run_in_threadpool(STORE.apply, lambda s: public_payment(s, token))
    status = "Đã xác nhận" if payment["status"] == "paid" else "Chờ xác nhận"
    button = "" if payment["status"] == "paid" else '<button id="pay">Xác nhận thanh toán mô phỏng</button>'
    html = (WEB / "customer.html").read_text("utf-8").replace("{{amount}}", f"{payment['fee']:,}".replace(",", "."))
    return no_cache(HTMLResponse(html.replace("{{status}}", status).replace("{{button}}", button)))


async def pay(request):
    await payload(request)
    token = request.path_params["token"]

    def write(s):
        public_payment(s, token)
        return action(s, {"username": "QR sandbox", "role": "customer"}, "settle",
                      {"token": token, "method": "sandbox"})

    return no_cache(JSONResponse(await run_in_threadpool(STORE.apply, write, True)))


async def qr(request):
    token = request.path_params["token"]
    await run_in_threadpool(STORE.apply, lambda s: public_payment(s, token))

    def barcode():
        try:
            import cv2
        except ImportError:
            raise Problem("Thiếu OpenCV để tạo mã QR. Có thể dùng đường dẫn thanh toán.", 503)
        link = (
            f"{PUBLIC_BASE_URL}/pay/{token}"
            if PUBLIC_BASE_URL
            else str(request.url_for("customer", token=token))
        )
        image = cv2.QRCodeEncoder_create().encode(link)
        image = cv2.copyMakeBorder(image, 4, 4, 4, 4, cv2.BORDER_CONSTANT, value=255)
        image = cv2.resize(image, None, fx=8, fy=8, interpolation=cv2.INTER_NEAREST)
        ok, data = cv2.imencode(".png", image)
        if not ok:
            raise Problem("Không tạo được mã QR.", 503)
        return data.tobytes()

    return no_cache(Response(await run_in_threadpool(barcode), media_type="image/png"))


async def failure(request, exc):
    if request.url.path.startswith("/pay/") and request.method == "GET":
        return no_cache(HTMLResponse(f'<meta charset="utf-8"><p>{escape(str(exc))}</p>', status_code=exc.status))
    return no_cache(JSONResponse({"error": str(exc)}, status_code=exc.status))


routes = [
    Route("/", home), Route("/api/login", login, methods=["POST"]),
    Route("/api/logout", logout, methods=["POST"]), Route("/api/state", state),
    Route("/api/actions/{verb}", mutate, methods=["POST"]),
    Route("/pay/{token}", customer, name="customer"), Route("/pay/{token}/confirm", pay, methods=["POST"]),
    Route("/pay/{token}/qr.png", qr), WebSocketRoute("/ws", realtime),
    Route("/assets/{name}", asset), Route("/{role}", page),
]

try:
    from fastapi import FastAPI
except ImportError:
    from starlette.applications import Starlette
    app = Starlette(routes=routes, exception_handlers={Problem: failure})
else:
    app = FastAPI(routes=routes, docs_url=None, redoc_url=None, openapi_url=None,
                  exception_handlers={Problem: failure})
app.add_middleware(TrustedHostMiddleware, allowed_hosts=HOSTS)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=os.environ.get("PARK_BIND", "127.0.0.1"),
                port=int(os.environ.get("PARK_PORT", "8765")), ws="wsproto")

