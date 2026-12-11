from __future__ import annotations

import argparse
import asyncio
import http.client
import os
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))
os.chdir(BASE_DIR)

DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
LOG_PATH = DATA_DIR / "desktop_app.log"
ICON_PATH = BASE_DIR / "app" / "static" / "app_icon.ico"
PROFILE_DIR = DATA_DIR / "desktop_profile"

_log_handle = None


def setup_stdio_redirect() -> None:
    """Redirect stdout/stderr to desktop_app.log when running under pythonw.exe."""
    global _log_handle
    needs_redirect = (
        sys.stdout is None
        or sys.stderr is None
        or os.environ.get("SP_FORCE_LOG_REDIRECT") == "1"
    )
    if not needs_redirect:
        return
    _log_handle = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
    if sys.stdout is None or os.environ.get("SP_FORCE_LOG_REDIRECT") == "1":
        sys.stdout = _log_handle
    if sys.stderr is None or os.environ.get("SP_FORCE_LOG_REDIRECT") == "1":
        sys.stderr = _log_handle


setup_stdio_redirect()

import uvicorn  # noqa: E402
from PIL import Image, ImageDraw, ImageFont  # noqa: E402


def ensure_app_icon() -> Path:
    """Create app/static/app_icon.ico if it does not exist yet."""
    if ICON_PATH.exists():
        return ICON_PATH

    ICON_PATH.parent.mkdir(parents=True, exist_ok=True)
    size = 256
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Dark navy rounded square with sky-blue accent border
    margin = 10
    radius = 48
    draw.rounded_rectangle(
        [(margin, margin), (size - margin, size - margin)],
        radius=radius,
        fill=(15, 23, 42, 255),
        outline=(56, 189, 248, 255),
        width=12,
    )

    # Bold white 'P' emblem centered
    font = None
    for font_candidate in (
        "C:/Windows/Fonts/segoeuib.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/calibrib.ttf",
    ):
        if Path(font_candidate).exists():
            try:
                font = ImageFont.truetype(font_candidate, 152)
                break
            except Exception:
                pass
    if font is None:
        font = ImageFont.load_default()

    text = "P"
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    tx = (size - tw) / 2 - bbox[0]
    ty = (size - th) / 2 - bbox[1] - 4
    draw.text((tx, ty), text, fill=(248, 250, 252, 255), font=font)

    img.save(
        ICON_PATH,
        format="ICO",
        sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    return ICON_PATH


def get_lan_ip() -> str:
    """Return local LAN IPv4 address for mobile QR payment links."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        if ip:
            return ip
    except Exception:
        pass
    finally:
        try:
            sock.close()
        except Exception:
            pass
    return "127.0.0.1"


def is_server_ready(port: int, debug: bool = False) -> bool:
    """Return True if local Smart Parking server responds HTTP 200 on /."""
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.5)
        conn.request("GET", "/")
        resp = conn.getresponse()
        resp.read()
        if debug and resp.status != 200:
            print(f"[Probe] HTTP {resp.status}", flush=True)
        return resp.status == 200
    except Exception as exc:
        if debug:
            print(f"[Probe] {type(exc).__name__}: {exc}", flush=True)
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def find_app_browser() -> str | None:
    """Locate Microsoft Edge or Google Chrome for native --app window mode."""
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for path in candidates:
        if Path(path).is_file():
            return path
    return None


class EmbeddedServer:
    """Runs FastAPI/Starlette + Uvicorn inside a dedicated background thread."""

    def __init__(self, port: int, selftest: bool = False) -> None:
        self.port = port
        self.selftest = selftest
        self.error: str | None = None
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._started_event = threading.Event()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="uvicorn-embedded", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            if self.selftest:
                from app.main import create_app

                asgi_app: Any = create_app(enable_serial=False, enable_cameras=False)
            else:
                from app.main import app as asgi_app

            config = uvicorn.Config(
                asgi_app,
                host="0.0.0.0",
                port=self.port,
                log_level="info",
                access_log=False,
                use_colors=False,
            )
            self._server = uvicorn.Server(config)
            # Disable uvicorn signal handlers when running on a worker thread
            self._server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
            self._started_event.set()
            loop.run_until_complete(self._server.serve())
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            print(f"[Desktop] EmbeddedServer error: {self.error}", flush=True)
            self._started_event.set()
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            loop.close()

    def stop(self, timeout: float = 4.0) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)


def run_selftest(port: int) -> int:
    """Headless self-test: generate icon, boot embedded server, probe /login, stop cleanly."""
    ensure_app_icon()
    server = EmbeddedServer(port=port, selftest=True)
    server.start()

    deadline = time.monotonic() + 45.0
    ready = False
    while time.monotonic() < deadline:
        if server.error:
            print(f"SELFTEST_ERROR: {server.error}", flush=True)
            server.stop(timeout=3.0)
            return 1
        if is_server_ready(port):
            ready = True
            break
        time.sleep(0.25)

    if not ready:
        is_server_ready(port, debug=True)
    server.stop(timeout=4.0)
    if not ready:
        print("SELFTEST_TIMEOUT", flush=True)
        return 1

    print("SELFTEST_OK", flush=True)
    return 0


def launch_gui(port: int) -> int:
    from PyQt6.QtCore import Qt, QTimer
    from PyQt6.QtGui import QAction, QIcon, QPixmap
    from PyQt6.QtWidgets import (
        QApplication,
        QHBoxLayout,
        QLabel,
        QMenu,
        QMessageBox,
        QProgressBar,
        QSystemTrayIcon,
        QVBoxLayout,
        QWidget,
    )

    ensure_app_icon()
    lan_ip = get_lan_ip()

    qt_app = QApplication(sys.argv)
    qt_app.setQuitOnLastWindowClosed(False)
    app_icon = QIcon(str(ICON_PATH))
    qt_app.setWindowIcon(app_icon)

    class SmartParkingController:
        def __init__(self) -> None:
            self.port = port
            self.lan_ip = lan_ip
            self.owns_server = not is_server_ready(port)
            self.server: EmbeddedServer | None = EmbeddedServer(port=port) if self.owns_server else None
            self.browser_path = find_app_browser()
            self.primary_proc: subprocess.Popen[Any] | None = None
            self.child_procs: list[subprocess.Popen[Any]] = []
            self.launched_ui = False
            self.shutting_down = False
            self.start_time = time.monotonic()

            self._build_splash()
            self._build_tray()

            self.poll_timer = QTimer()
            self.poll_timer.setInterval(250)
            self.poll_timer.timeout.connect(self._on_poll_server)

            self.watch_timer = QTimer()
            self.watch_timer.setInterval(500)
            self.watch_timer.timeout.connect(self._on_watch_browser)

        def _build_splash(self) -> None:
            self.splash = QWidget()
            self.splash.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Dialog
            )
            self.splash.setFixedSize(460, 175)
            self.splash.setStyleSheet(
                """
                QWidget#SplashRoot {
                    background-color: #0F172A;
                    border: 1px solid #334155;
                    border-radius: 12px;
                }
                QLabel#Title {
                    color: #F8FAFC;
                    font-size: 18px;
                    font-weight: 700;
                }
                QLabel#Subtitle {
                    color: #94A3B8;
                    font-size: 12px;
                }
                QProgressBar {
                    background-color: #1E293B;
                    border: 1px solid #334155;
                    border-radius: 5px;
                    height: 10px;
                    text-align: center;
                }
                QProgressBar::chunk {
                    background-color: #38BDF8;
                    border-radius: 4px;
                }
                """
            )
            self.splash.setObjectName("SplashRoot")

            root = QVBoxLayout(self.splash)
            root.setContentsMargins(22, 20, 22, 20)
            root.setSpacing(12)

            header = QHBoxLayout()
            header.setSpacing(14)

            icon_label = QLabel()
            pix = QPixmap(str(ICON_PATH)).scaled(
                52,
                52,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            icon_label.setPixmap(pix)
            header.addWidget(icon_label)

            text_col = QVBoxLayout()
            text_col.setSpacing(4)
            title = QLabel("Smart Parking Desktop")
            title.setObjectName("Title")
            subtitle = QLabel("Đang khởi động máy chủ, tải YOLO best.pt & kết nối ESP32...")
            subtitle.setObjectName("Subtitle")
            subtitle.setWordWrap(True)
            text_col.addWidget(title)
            text_col.addWidget(subtitle)
            header.addLayout(text_col, 1)

            root.addLayout(header)

            bar = QProgressBar()
            bar.setRange(0, 0)
            bar.setTextVisible(False)
            root.addWidget(bar)

            screen = qt_app.primaryScreen()
            if screen is not None:
                geo = screen.availableGeometry()
                self.splash.move(
                    geo.center().x() - self.splash.width() // 2,
                    geo.center().y() - self.splash.height() // 2,
                )

        def _build_tray(self) -> None:
            self.tray = QSystemTrayIcon(app_icon, qt_app)
            self.tray.setToolTip(f"Smart Parking Desktop — http://{self.lan_ip}:{self.port}")

            menu = QMenu()
            act_staff = QAction("Mở ứng dụng (Trực cổng / Đăng nhập)", menu)
            act_staff.triggered.connect(lambda: self.open_app_window("/"))
            menu.addAction(act_staff)

            act_admin = QAction("Mở trang Quản trị (Admin)", menu)
            act_admin.triggered.connect(lambda: self.open_app_window("/admin"))
            menu.addAction(act_admin)

            menu.addSeparator()

            act_copy = QAction(f"Sao chép link LAN quét QR (http://{self.lan_ip}:{self.port})", menu)
            act_copy.triggered.connect(self.copy_lan_url)
            menu.addAction(act_copy)

            act_log = QAction("Xem file Log", menu)
            act_log.triggered.connect(self.open_log_file)
            menu.addAction(act_log)

            menu.addSeparator()

            act_quit = QAction("Thoát Smart Parking", menu)
            act_quit.triggered.connect(self.shutdown_and_quit)
            menu.addAction(act_quit)

            self.tray.setContextMenu(menu)
            self.tray.activated.connect(self._on_tray_activated)
            self.tray.show()

        def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
            if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
                self.open_app_window("/")

        def copy_lan_url(self) -> None:
            cb = qt_app.clipboard()
            if cb is not None:
                cb.setText(f"http://{self.lan_ip}:{self.port}")
            self.tray.showMessage(
                "Smart Parking Desktop",
                f"Đã sao chép link LAN: http://{self.lan_ip}:{self.port}",
                QSystemTrayIcon.MessageIcon.Information,
                2500,
            )

        def open_log_file(self) -> None:
            if not LOG_PATH.exists():
                LOG_PATH.write_text("", encoding="utf-8")
            os.startfile(str(LOG_PATH))  # type: ignore[attr-defined]

        def open_app_window(self, path: str = "/", track_primary: bool = False) -> None:
            url = f"http://127.0.0.1:{self.port}{path}"
            if self.browser_path:
                PROFILE_DIR.mkdir(parents=True, exist_ok=True)
                proc = subprocess.Popen(
                    [
                        self.browser_path,
                        f"--app={url}",
                        f"--user-data-dir={PROFILE_DIR}",
                        "--window-size=1440,900",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--disable-features=TranslateUI",
                    ]
                )
                self.child_procs.append(proc)
                if track_primary and self.primary_proc is None:
                    self.primary_proc = proc
                    self.watch_timer.start()
            else:
                webbrowser.open(url)

        def start(self) -> None:
            if not self.owns_server:
                self.open_app_window("/", track_primary=False)
                QTimer.singleShot(500, qt_app.quit)
                return

            self.splash.show()
            assert self.server is not None
            self.server.start()
            self.poll_timer.start()

        def _on_poll_server(self) -> None:
            if self.server and self.server.error:
                self.poll_timer.stop()
                self.splash.hide()
                QMessageBox.critical(
                    None,
                    "Lỗi khởi động Smart Parking",
                    f"Không thể khởi động máy chủ nội bộ:\n{self.server.error}\n\nXem chi tiết tại:\n{LOG_PATH}",
                )
                self.shutdown_and_quit()
                return

            if is_server_ready(self.port):
                self.poll_timer.stop()
                self.splash.hide()
                if not self.launched_ui:
                    self.launched_ui = True
                    self.open_app_window("/", track_primary=True)
                return

            if time.monotonic() - self.start_time > 45.0:
                self.poll_timer.stop()
                self.splash.hide()
                QMessageBox.critical(
                    None,
                    "Quá thời gian khởi động",
                    f"Máy chủ không phản hồi sau 30 giây.\nVui lòng kiểm tra file log:\n{LOG_PATH}",
                )
                self.shutdown_and_quit()

        def _on_watch_browser(self) -> None:
            if self.primary_proc is not None and self.primary_proc.poll() is not None:
                self.watch_timer.stop()
                self.shutdown_and_quit()

        def shutdown_and_quit(self) -> None:
            if self.shutting_down:
                return
            self.shutting_down = True
            self.poll_timer.stop()
            self.watch_timer.stop()

            for proc in self.child_procs:
                try:
                    if proc.poll() is None:
                        proc.terminate()
                except Exception:
                    pass

            if self.server is not None:
                self.server.stop(timeout=4.0)

            self.tray.hide()
            qt_app.quit()

    controller = SmartParkingController()
    controller.start()
    return qt_app.exec()


def main() -> int:
    parser = argparse.ArgumentParser(description="Smart Parking Desktop Launcher")
    parser.add_argument("--make-icon", action="store_true", help="Generate app_icon.ico and exit")
    args, _ = parser.parse_known_args()

    if args.make_icon:
        icon = ensure_app_icon()
        print(f"ICON_OK: {icon}")
        return 0

    port = int(os.environ.get("SP_PORT", "8000"))
    if os.environ.get("SP_DESKTOP_SELFTEST") == "1":
        return run_selftest(port)

    return launch_gui(port)


if __name__ == "__main__":
    raise SystemExit(main())
