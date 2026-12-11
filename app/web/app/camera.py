from __future__ import annotations

import io
import os
import threading
import time
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont


class CameraManager:
    """
    Quản lý 2 webcam USB (làn IN và OUT) theo luồng nền:
    - Đọc khung hình mới nhất vào bộ nhớ để stream MJPEG lên web và chụp khi xe quẹt thẻ/IR.
    - Nếu chưa cắm webcam thật, trả về khung hình giữ chỗ sắc nét thay vì lỗi 404.
    """

    def __init__(
        self,
        enable_cameras: bool = True,
        in_index: int | None = None,
        out_index: int | None = None,
    ) -> None:
        self.enable_cameras = enable_cameras and os.environ.get("SP_SIM_ONLY", "") != "1"
        self.indices: dict[str, int] = {
            "IN": in_index if in_index is not None else int(os.environ.get("CAM_IN_INDEX", "0")),
            "OUT": out_index if out_index is not None else int(os.environ.get("CAM_OUT_INDEX", "2")),
        }
        self._frames: dict[str, np.ndarray | None] = {"IN": None, "OUT": None}
        self._jpegs: dict[str, bytes | None] = {"IN": None, "OUT": None}
        self._online: dict[str, bool] = {"IN": False, "OUT": False}
        self._locks: dict[str, threading.Lock] = {"IN": threading.Lock(), "OUT": threading.Lock()}
        self._stop_event = threading.Event()
        self._restart_flags: dict[str, bool] = {"IN": False, "OUT": False}
        self._threads: dict[str, threading.Thread | None] = {"IN": None, "OUT": None}
        self._alpr_engine = None
        self._last_boxes: dict[str, tuple[tuple[int, int, int, int] | None, float]] = {
            "IN": (None, 0.0),
            "OUT": (None, 0.0),
        }
        self._placeholders: dict[str, bytes] = {
            "IN": self._build_placeholder_jpeg("IN"),
            "OUT": self._build_placeholder_jpeg("OUT"),
        }

    def set_alpr_engine(self, alpr_engine: Any) -> None:
        self._alpr_engine = alpr_engine

    def _build_placeholder_jpeg(self, lane: str) -> bytes:
        img = Image.new("RGB", (640, 360), (14, 25, 43))
        draw = ImageDraw.Draw(img)
        draw.rectangle([(12, 12), (628, 348)], outline=(42, 60, 85), width=2)
        draw.text((28, 28), f"CAM {lane} • USB WEBCAM", fill=(79, 156, 255))
        draw.text((28, 160), f"CAMERA {lane} — CHUA KET NOI WEBCAM USB", fill=(145, 165, 189))
        draw.text((28, 190), "Cam webcam vao cong USB hoac bam Doi cam IN<->OUT", fill=(110, 130, 155))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=80)
        return buf.getvalue()

    def start(self) -> None:
        if not self.enable_cameras:
            return
        self._stop_event.clear()
        for lane in ("IN", "OUT"):
            t = self._threads[lane]
            if t is None or not t.is_alive():
                th = threading.Thread(
                    target=self._capture_loop,
                    args=(lane,),
                    name=f"cam-{lane.lower()}",
                    daemon=True,
                )
                self._threads[lane] = th
                th.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _open_capture(self, idx: int) -> cv2.VideoCapture | None:
        for backend in (cv2.CAP_DSHOW, cv2.CAP_ANY):
            try:
                cap = cv2.VideoCapture(idx, backend)
                if cap is not None and cap.isOpened():
                    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
                    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
                    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                    return cap
                if cap is not None:
                    cap.release()
            except Exception:
                pass
        return None

    def _capture_loop(self, lane: str) -> None:
        cap: cv2.VideoCapture | None = None
        current_idx = -1
        last_detect_ts = 0.0
        while not self._stop_event.is_set():
            target_idx = self.indices[lane]
            if self._restart_flags[lane] or cap is None or current_idx != target_idx:
                self._restart_flags[lane] = False
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass
                    cap = None
                with self._locks[lane]:
                    self._online[lane] = False
                    self._frames[lane] = None
                    self._jpegs[lane] = None
                    self._last_boxes[lane] = (None, 0.0)
                cap = self._open_capture(target_idx)
                current_idx = target_idx
                if cap is None:
                    time.sleep(2.5)
                    continue

            ok, frame = cap.read()
            if not ok or frame is None:
                with self._locks[lane]:
                    self._online[lane] = False
                try:
                    cap.release()
                except Exception:
                    pass
                cap = None
                time.sleep(1.5)
                continue

            now_m = time.monotonic()
            if self._alpr_engine is not None and (now_m - last_detect_ts) >= 0.35:
                last_detect_ts = now_m
                box, conf = self._alpr_engine.detect_plate_box(frame, conf=0.25)
                self._last_boxes[lane] = (box, conf)

            display = frame.copy()
            box, conf = self._last_boxes[lane]
            if box is not None:
                x1, y1, x2, y2 = box
                cv2.rectangle(display, (x1, y1), (x2, y2), (55, 214, 161), 2)
                cv2.putText(
                    display,
                    f"PLATE {conf * 100:.0f}%",
                    (x1, max(22, y1 - 8)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.65,
                    (55, 214, 161),
                    2,
                )

            ok_jpg, enc = cv2.imencode(".jpg", display, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
            with self._locks[lane]:
                self._frames[lane] = frame
                self._online[lane] = True
                if ok_jpg:
                    self._jpegs[lane] = enc.tobytes()

            time.sleep(0.06)  # ~15 fps

        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass

    def get_frame(self, lane: str) -> np.ndarray | None:
        lane = lane.upper()
        if lane not in ("IN", "OUT"):
            return None
        with self._locks[lane]:
            f = self._frames[lane]
            return f.copy() if f is not None else None

    def get_jpeg(self, lane: str) -> bytes:
        lane = lane.upper()
        if lane not in ("IN", "OUT"):
            return b""
        with self._locks[lane]:
            jpg = self._jpegs[lane]
            if jpg is not None and self._online[lane]:
                return jpg
        return self._placeholders[lane]

    def is_online(self, lane: str) -> bool:
        lane = lane.upper()
        with self._locks.get(lane, threading.Lock()):
            return bool(self._online.get(lane, False))

    def swap_cameras(self) -> dict[str, int]:
        self.indices["IN"], self.indices["OUT"] = self.indices["OUT"], self.indices["IN"]
        self._restart_flags["IN"] = True
        self._restart_flags["OUT"] = True
        return dict(self.indices)

    def set_camera_index(self, lane: str, idx: int) -> None:
        lane = lane.upper()
        if lane in ("IN", "OUT"):
            self.indices[lane] = int(idx)
            self._restart_flags[lane] = True

    def select_cameras(self, in_index: int, out_index: int) -> dict[str, int]:
        if int(in_index) != self.indices["IN"]:
            self.indices["IN"] = int(in_index)
            self._restart_flags["IN"] = True
        if int(out_index) != self.indices["OUT"]:
            self.indices["OUT"] = int(out_index)
            self._restart_flags["OUT"] = True
        return dict(self.indices)

    def scan_available_cameras(self, max_index: int = 5) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        active_indices = {self.indices["IN"]: "IN", self.indices["OUT"]: "OUT"}
        for idx in range(max_index + 1):
            if idx in active_indices:
                lane = active_indices[idx]
                if self.is_online(lane):
                    found.append({"index": idx, "label": f"Camera #{idx} (Đang dùng cho {lane})", "online": True})
                    continue
            if not self.enable_cameras:
                continue
            cap = None
            try:
                cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW)
                if cap is not None and cap.isOpened():
                    ok, _ = cap.read()
                    if ok:
                        found.append({"index": idx, "label": f"Camera #{idx} (USB Webcam)", "online": True})
            except Exception:
                pass
            finally:
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass
        return found

    def status(self) -> dict[str, Any]:
        return {
            "IN": {"index": self.indices["IN"], "online": self.is_online("IN")},
            "OUT": {"index": self.indices["OUT"], "online": self.is_online("OUT")},
        }
