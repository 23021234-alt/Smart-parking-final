from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from .db import utc_now_iso


def list_com_ports() -> list[dict[str, str]]:
    """Quét danh sách toàn bộ cổng COM hiện có trên máy."""
    result: list[dict[str, str]] = []
    try:
        import serial.tools.list_ports as list_ports  # type: ignore

        for p in list_ports.comports():
            result.append({"port": p.device, "description": p.description or p.device})
    except Exception:
        pass
    return result


def auto_detect_esp32_port() -> str:
    """Tự động tìm cổng COM của ESP32 (CP210x / CH340 / FTDI / USB-SERIAL)."""
    try:
        import serial.tools.list_ports as list_ports  # type: ignore

        keywords = ("CP210", "CH340", "CH341", "SILICON LABS", "USB-SERIAL", "FTDI", "ESP32")
        hwids = ("10C4:EA60", "1A86:7523", "1A86:55D4", "0403:6001")
        for p in list_ports.comports():
            desc = (p.description or "").upper()
            hwid = (p.hwid or "").upper()
            if any(k in desc for k in keywords) or any(h in hwid for h in hwids):
                return p.device
    except Exception:
        pass
    return ""


@dataclass
class BarrierCommandResult:
    ok: bool
    reason: str = ""
    lane: str = ""
    action: str = ""


class ESP32Bridge:
    """
    Cầu nối giao tiếp UART với ESP32 DevKit V1 (tự động nhận diện cổng COM thật qua pyserial
    hoặc chạy chế độ mô phỏng tích hợp khi không có mạch / trong kiểm thử).
    """

    def __init__(
        self,
        serial_port: str | None = None,
        baudrate: int = 115200,
        enable_serial: bool = True,
    ) -> None:
        self.baudrate = baudrate
        self.enable_serial = enable_serial and os.environ.get("SP_SIM_ONLY", "") != "1"
        explicit_port = serial_port if serial_port is not None else os.environ.get("SERIAL_PORT", "")
        self._explicit_port = explicit_port.strip()

        if not self.enable_serial or self._explicit_port.upper() == "SIM":
            self.enable_serial = False
            self.serial_port = ""
        elif self._explicit_port:
            self.serial_port = self._explicit_port
        else:
            self.serial_port = auto_detect_esp32_port()

        self._serial = None
        self._serial_lock = threading.Lock()
        self._reader_thread: threading.Thread | None = None
        self._stop_event = threading.Event()

        self.connected: bool = True
        self.barriers: dict[str, str] = {"IN": "CLOSED", "OUT": "CLOSED"}
        self.barrier_opened_at: dict[str, float | None] = {"IN": None, "OUT": None}
        self.ir_gates: dict[str, bool] = {"IN": False, "OUT": False}
        self.command_history: list[dict[str, Any]] = []
        self.last_heartbeat: str = utc_now_iso()
        self.last_error: str = ""

    @property
    def mode(self) -> str:
        if self.enable_serial and self.serial_port:
            return f"UART ({self.serial_port})"
        return "SIMULATOR"

    def _try_open_serial(self) -> bool:
        if not self.enable_serial:
            return False
        if not self._explicit_port:
            detected = auto_detect_esp32_port()
            if detected:
                self.serial_port = detected
        if not self.serial_port:
            return False
        try:
            import serial  # type: ignore

            ser = serial.Serial()
            ser.port = self.serial_port
            ser.baudrate = self.baudrate
            ser.timeout = 0.5
            ser.dtr = False
            ser.rts = False
            ser.open()
            with self._serial_lock:
                self._serial = ser
            self.connected = True
            self.last_error = ""
            self.last_heartbeat = utc_now_iso()
            # Yêu cầu ESP32 gửi ngay snapshot 6 ô đỗ
            self._write_line(json.dumps({"cmd": "SNAPSHOT"}))
            print(f"[ESP32] Connected on {self.serial_port} @ {self.baudrate} baud")
            return True
        except Exception as exc:
            self.last_error = str(exc)
            print(f"[ESP32] Failed to open {self.serial_port}: {exc}")
            with self._serial_lock:
                self._serial = None
            return False

    def _write_line(self, line: str) -> bool:
        with self._serial_lock:
            if self._serial is None:
                return False
            self._serial.write((line + "\n").encode("utf-8"))
            self._serial.flush()
            return True

    def start_reader(
        self,
        on_event: Callable[[dict[str, Any]], None],
        on_disconnect: Callable[[], Any] | None = None,
        on_reconnect: Callable[[], Any] | None = None,
    ) -> None:
        if not self.enable_serial:
            return
        if self._reader_thread and self._reader_thread.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            was_opened_once = False
            while not self._stop_event.is_set():
                if self._serial is None:
                    opened = self._try_open_serial()
                    if not opened:
                        if was_opened_once and self.connected and on_disconnect:
                            on_disconnect()
                        time.sleep(2.0)
                        continue
                    if was_opened_once and on_reconnect:
                        on_reconnect()
                    was_opened_once = True

                try:
                    raw = self._serial.readline() if self._serial is not None else b""
                    if not raw:
                        continue
                    text = raw.decode("utf-8", errors="ignore").strip()
                    if not text.startswith("{"):
                        continue
                    msg = json.loads(text)
                    if isinstance(msg, dict) and "event" in msg:
                        on_event(msg)
                except json.JSONDecodeError:
                    continue
                except Exception as exc:
                    self.last_error = str(exc)
                    print(f"[ESP32] Serial read error: {exc}")
                    with self._serial_lock:
                        try:
                            if self._serial is not None:
                                self._serial.close()
                        except Exception:
                            pass
                        self._serial = None
                    if self.connected and on_disconnect:
                        on_disconnect()
                    time.sleep(2.0)

        self._reader_thread = threading.Thread(target=_loop, name="esp32-uart-reader", daemon=True)
        self._reader_thread.start()

    def stop_reader(self) -> None:
        self._stop_event.set()
        with self._serial_lock:
            if self._serial is not None:
                try:
                    self._serial.close()
                except Exception:
                    pass
                self._serial = None

    def select_port(self, new_port: str) -> None:
        new_port = (new_port or "").strip()
        if not new_port:
            return
        upper = new_port.upper()
        if upper == "SIM":
            self.enable_serial = False
            self._explicit_port = "SIM"
            self.serial_port = ""
            self.connected = True
        elif upper == "AUTO":
            self._explicit_port = ""
            self.serial_port = auto_detect_esp32_port()
            self.enable_serial = True
        else:
            self._explicit_port = new_port
            self.serial_port = new_port
            self.enable_serial = True
        with self._serial_lock:
            if self._serial is not None:
                try:
                    self._serial.close()
                except Exception:
                    pass
                self._serial = None

    def send_barrier_command(
        self,
        lane: str,
        action: str,
        turn_id: str | None = None,
        issued_at_monotonic: float | None = None,
        ttl_seconds: float = 10.0,
    ) -> BarrierCommandResult:
        lane = lane.upper()
        action = action.upper()
        if lane not in ("IN", "OUT") or action not in ("OPEN", "CLOSE"):
            return BarrierCommandResult(ok=False, reason="Lệnh làn hoặc thao tác không hợp lệ", lane=lane, action=action)

        if not self.connected:
            return BarrierCommandResult(
                ok=False,
                reason="Mất kết nối ESP32 — ngừng nhận lệnh điều khiển cổng",
                lane=lane,
                action=action,
            )

        if issued_at_monotonic is not None and (time.monotonic() - issued_at_monotonic) > ttl_seconds:
            return BarrierCommandResult(
                ok=False,
                reason="Lệnh mở cổng đã quá hạn — bỏ qua, không phát lại",
                lane=lane,
                action=action,
            )

        out_inverted = os.environ.get("SERVO_OUT_INVERTED", "true").lower() == "true"
        if lane == "OUT" and out_inverted:
            angle = 0 if action == "OPEN" else 90
        else:
            angle = 90 if action == "OPEN" else 0

        payload = {
            "cmd": "BARRIER",
            "lane": lane,
            "action": action,
            "angle": angle,
            "turn_id": turn_id or "",
            "ts": utc_now_iso(),
        }
        if self._serial is not None:
            try:
                self._write_line(json.dumps(payload))
            except Exception as exc:
                self.connected = False
                self.last_error = str(exc)
                return BarrierCommandResult(
                    ok=False,
                    reason=f"Lỗi ghi UART ESP32: {exc}",
                    lane=lane,
                    action=action,
                )

        self.barriers[lane] = "OPEN" if action == "OPEN" else "CLOSED"
        self.barrier_opened_at[lane] = time.monotonic() if action == "OPEN" else None
        self.last_heartbeat = utc_now_iso()
        self.command_history.append(payload)
        if len(self.command_history) > 100:
            self.command_history = self.command_history[-100:]

        return BarrierCommandResult(ok=True, reason="OK", lane=lane, action=action)

    def disconnect(self) -> None:
        self.connected = False
        with self._serial_lock:
            if self._serial is not None:
                try:
                    self._serial.close()
                except Exception:
                    pass
                self._serial = None

    def reconnect(self) -> None:
        if self.enable_serial:
            self._try_open_serial()
        self.connected = True
        self.last_heartbeat = utc_now_iso()
