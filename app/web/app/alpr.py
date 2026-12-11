from __future__ import annotations

import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

if TYPE_CHECKING:
    from .camera import CameraManager


def normalize_plate(plate: str | None) -> str:
    """Chuẩn hóa biển số: in hoa, bỏ khoảng trắng, dấu chấm và dấu gạch."""
    if not plate:
        return ""
    return re.sub(r"[\s.\-]", "", plate.strip().upper())


def sanitize_ocr_plate(raw_text: str | None) -> str:
    """Làm sạch chuỗi OCR thô thành ký tự biển số hợp lệ."""
    if not raw_text:
        return ""
    cleaned = raw_text.strip().upper()
    cleaned = cleaned.replace("\n", "-").replace("\r", "")
    cleaned = re.sub(r"[^A-Z0-9.\-]", "", cleaned)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip(".-")
    return cleaned


@dataclass
class ALPRResult:
    image_saved: bool
    plate_read: bool
    plate_text: str
    confidence: float
    image_path: str | None
    crop_path: str | None
    error: str | None = None


class ALPREngine:
    """
    Bộ nhận diện biển số cục bộ (offline-first):
    - Tự động nạp model `best.pt` bằng Ultralytics YOLO để phát hiện & cắt vùng biển số.
    - Đọc ký tự biển số từ ảnh cắt bằng OCR offline (Windows.Media.Ocr tích hợp sẵn hoặc easyocr/pytesseract).
    - Khi có webcam USB thật và không truyền `plate_override`, tự động lấy khung hình thực tế từ CameraManager.
    """

    def __init__(
        self,
        captures_dir: str | Path,
        model_path: str | Path | None = None,
        camera_manager: Optional["CameraManager"] = None,
    ) -> None:
        self.captures_dir = Path(captures_dir)
        self.captures_dir.mkdir(parents=True, exist_ok=True)
        self.camera_manager = camera_manager
        self.model_path = Path(model_path) if model_path else None
        self.model = None
        self.model_loaded = False
        self._easyocr_reader = None

        if self.model_path and self.model_path.exists():
            try:
                yolo_cfg = self.captures_dir.parent / "yolo_cfg"
                yolo_cfg.mkdir(parents=True, exist_ok=True)
                os.environ.setdefault("YOLO_CONFIG_DIR", str(yolo_cfg))
                from ultralytics import YOLO  # type: ignore

                self.model = YOLO(str(self.model_path))
                self.model_loaded = True
                print(f"[ALPR] Loaded YOLO model: {self.model_path}")
            except Exception as exc:
                self.model = None
                self.model_loaded = False
                print(f"[ALPR] Failed to load {self.model_path}: {exc}")

    def _load_font(self, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        for candidate in (
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "C:/Windows/Fonts/segoeui.ttf",
        ):
            p = Path(candidate)
            if p.exists():
                try:
                    return ImageFont.truetype(str(p), size)
                except Exception:
                    pass
        return ImageFont.load_default()

    def _preprocess_crop_for_ocr(self, crop_bgr: np.ndarray) -> np.ndarray:
        h, w = crop_bgr.shape[:2]
        if h < 100 and h > 0:
            scale = 120.0 / float(h)
            crop_bgr = cv2.resize(crop_bgr, (max(1, int(w * scale)), 120), interpolation=cv2.INTER_LINEAR)
        return cv2.copyMakeBorder(crop_bgr, 20, 20, 20, 20, cv2.BORDER_CONSTANT, value=(255, 255, 255))

    def _run_ocr_on_crop(self, crop_bgr: np.ndarray) -> tuple[str, float]:
        if crop_bgr is None or crop_bgr.size == 0:
            return "", 0.0
        proc = self._preprocess_crop_for_ocr(crop_bgr)

        # 1. Thử EasyOCR nếu đã cài
        try:
            import easyocr  # type: ignore

            if self._easyocr_reader is None:
                self._easyocr_reader = easyocr.Reader(["en"], gpu=False, verbose=False)
            results = self._easyocr_reader.readtext(proc)
            if results:
                texts = [r[1] for r in results]
                confs = [float(r[2]) for r in results]
                plate = sanitize_ocr_plate("-".join(texts))
                if plate:
                    return plate, sum(confs) / len(confs)
        except Exception:
            pass

        # 2. Thử pytesseract nếu đã cài
        try:
            import pytesseract  # type: ignore

            txt = pytesseract.image_to_string(
                proc,
                config="--psm 7 -c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-",
            )
            plate = sanitize_ocr_plate(txt)
            if plate:
                return plate, 0.88
        except Exception:
            pass

        # 3. Fallback offline có sẵn trên Windows: gọi app/win_ocr.ps1
        win_ocr_ps = Path(__file__).resolve().parent / "win_ocr.ps1"
        if win_ocr_ps.exists():
            gray = cv2.cvtColor(proc, cv2.COLOR_BGR2GRAY)
            _, otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            candidates = [proc, cv2.cvtColor(otsu, cv2.COLOR_GRAY2BGR)]
            for cand in candidates:
                tmp_path = None
                try:
                    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                        tmp_path = tf.name
                    cv2.imwrite(tmp_path, cand)
                    proc_res = subprocess.run(
                        [
                            "powershell",
                            "-NoProfile",
                            "-ExecutionPolicy",
                            "Bypass",
                            "-File",
                            str(win_ocr_ps),
                            "-ImagePath",
                            tmp_path,
                        ],
                        capture_output=True,
                        text=True,
                        timeout=6,
                    )
                    if proc_res.returncode == 0 and proc_res.stdout:
                        plate = sanitize_ocr_plate(proc_res.stdout)
                        if plate:
                            return plate, 0.90
                except Exception:
                    pass
                finally:
                    if tmp_path and os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except Exception:
                            pass

        return "", 0.0

    def detect_plate_box(self, frame_bgr: np.ndarray, conf: float = 0.25) -> tuple[tuple[int, int, int, int] | None, float]:
        """Chạy best.pt tìm khung biển số trên khung hình BGR, trả về ((x1, y1, x2, y2), conf)."""
        if not self.model_loaded or self.model is None or frame_bgr is None:
            return None, 0.0
        h, w = frame_bgr.shape[:2]
        try:
            preds = self.model.predict(frame_bgr, conf=conf, verbose=False)
            if preds and len(preds) > 0 and preds[0].boxes is not None and len(preds[0].boxes) > 0:
                boxes = preds[0].boxes
                confs = boxes.conf.cpu().numpy()
                top_idx = int(np.argmax(confs))
                det_conf = float(confs[top_idx])
                xyxy = boxes.xyxy[top_idx].cpu().numpy().astype(int)
                x1, y1, x2, y2 = int(xyxy[0]), int(xyxy[1]), int(xyxy[2]), int(xyxy[3])
                pad_x = max(4, int((x2 - x1) * 0.06))
                pad_y = max(4, int((y2 - y1) * 0.08))
                return (
                    max(0, x1 - pad_x),
                    max(0, y1 - pad_y),
                    min(w, x2 + pad_x),
                    min(h, y2 + pad_y),
                ), det_conf
        except Exception:
            pass
        return None, 0.0

    def detect_and_read_frame(self, frame_bgr: np.ndarray, turn_id: str, lane: str) -> ALPRResult:
        """Chạy model best.pt + OCR trực tiếp trên một khung hình BGR thực tế."""
        full_name = f"{turn_id}_full.png"
        crop_name = f"{turn_id}_crop.png"
        full_file = self.captures_dir / full_name
        crop_file = self.captures_dir / crop_name

        annotated = frame_bgr.copy()
        best_box, det_conf = self.detect_plate_box(frame_bgr)

        if best_box is None:
            cv2.imwrite(str(full_file), annotated)
            return ALPRResult(
                image_saved=True,
                plate_read=False,
                plate_text="",
                confidence=0.0,
                image_path=full_name,
                crop_path=None,
                error="Không phát hiện vùng biển số trong khung hình camera",
            )

        x1, y1, x2, y2 = best_box
        crop_bgr = frame_bgr[y1:y2, x1:x2]
        cv2.imwrite(str(crop_file), crop_bgr)

        plate_text, ocr_conf = self._run_ocr_on_crop(crop_bgr)
        combined_conf = round(min(det_conf, ocr_conf) if plate_text else det_conf, 3)

        cv2.rectangle(annotated, (x1, y1), (x2, y2), (55, 214, 161), 3)
        label = f"{plate_text or 'PLATE'} ({combined_conf * 100:.1f}%)"
        cv2.putText(annotated, label, (x1, max(24, y1 - 8)), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (55, 214, 161), 2)
        cv2.imwrite(str(full_file), annotated)

        if not plate_text:
            return ALPRResult(
                image_saved=True,
                plate_read=False,
                plate_text="",
                confidence=det_conf,
                image_path=full_name,
                crop_path=crop_name,
                error="Đã cắt vùng biển số nhưng OCR chưa đọc được ký tự",
            )

        return ALPRResult(
            image_saved=True,
            plate_read=True,
            plate_text=plate_text,
            confidence=combined_conf,
            image_path=full_name,
            crop_path=crop_name,
            error=None,
        )

    def _render_synthetic_images(
        self,
        turn_id: str,
        lane: str,
        plate_text: str,
        confidence: float,
        unreadable: bool = False,
    ) -> tuple[str, str]:
        full_name = f"{turn_id}_full.png"
        crop_name = f"{turn_id}_crop.png"
        full_file = self.captures_dir / full_name
        crop_file = self.captures_dir / crop_name

        img = Image.new("RGB", (640, 360), (14, 25, 43))
        draw = ImageDraw.Draw(img)

        draw.polygon([(80, 360), (220, 140), (420, 140), (560, 360)], fill=(26, 39, 64))
        draw.line([(320, 150), (320, 350)], fill=(79, 156, 255), width=3)

        car_color = (42, 85, 140) if lane == "IN" else (46, 118, 96)
        draw.rounded_rectangle([(200, 150), (440, 295)], radius=18, fill=car_color, outline=(145, 165, 189), width=2)
        draw.rounded_rectangle([(230, 165), (410, 215)], radius=10, fill=(18, 30, 50))

        plate_bg = (242, 246, 251) if not unreadable else (120, 128, 138)
        draw.rounded_rectangle([(248, 245), (392, 282)], radius=5, fill=plate_bg, outline=(55, 214, 161), width=3)

        font_sm = self._load_font(16)
        font_md = self._load_font(22)
        font_lg = self._load_font(34)

        display_plate = plate_text if (plate_text and not unreadable) else "???-???.??"
        draw.text((258, 252), display_plate, fill=(17, 24, 39), font=font_md)

        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        draw.rectangle([(0, 0), (640, 34)], fill=(9, 17, 31))
        draw.text((12, 8), f"CAM {lane} | {turn_id} | {ts}", fill=(232, 238, 248), font=font_sm)
        conf_pct = f"{confidence * 100:.1f}%"
        draw.text((12, 332), f"ALPR: {display_plate} ({conf_pct})", fill=(114, 226, 186), font=font_sm)

        img.save(full_file, format="PNG")

        crop = Image.new("RGB", (280, 96), (242, 246, 251) if not unreadable else (110, 118, 130))
        cdraw = ImageDraw.Draw(crop)
        cdraw.rounded_rectangle([(4, 4), (275, 91)], radius=10, outline=(17, 24, 39), width=3)
        cdraw.text((34, 26), display_plate, fill=(17, 24, 39), font=font_lg)
        crop.save(crop_file, format="PNG")

        return full_name, crop_name

    def capture_and_recognize(
        self,
        turn_id: str,
        lane: str,
        plate_override: str | None = None,
        confidence_override: float | None = None,
        camera_offline: bool = False,
        unreadable: bool = False,
    ) -> ALPRResult:
        if camera_offline:
            return ALPRResult(
                image_saved=False,
                plate_read=False,
                plate_text="",
                confidence=0.0,
                image_path=None,
                crop_path=None,
                error=f"Mất kết nối camera làn {lane}",
            )

        # Nếu không ép giá trị mô phỏng và có webcam thật đang chạy -> thử tối đa 3 khung hình liên tiếp để cắt chuẩn
        if plate_override is None and not unreadable and self.camera_manager is not None:
            last_res: ALPRResult | None = None
            for attempt in range(3):
                live_frame = self.camera_manager.get_frame(lane)
                if live_frame is None:
                    break
                last_res = self.detect_and_read_frame(live_frame, turn_id=turn_id, lane=lane)
                if last_res.crop_path is not None:
                    return last_res
                if attempt < 2:
                    time.sleep(0.12)
            if last_res is not None:
                return last_res

        plate = (plate_override or "").strip().upper()
        conf = float(confidence_override) if confidence_override is not None else (0.42 if unreadable else 0.968)

        if unreadable or not plate:
            full_name, crop_name = self._render_synthetic_images(
                turn_id=turn_id,
                lane=lane,
                plate_text="",
                confidence=conf,
                unreadable=True,
            )
            return ALPRResult(
                image_saved=True,
                plate_read=False,
                plate_text="",
                confidence=conf,
                image_path=full_name,
                crop_path=crop_name,
                error="Ảnh mờ hoặc không đọc được ký tự biển số",
            )

        full_name, crop_name = self._render_synthetic_images(
            turn_id=turn_id,
            lane=lane,
            plate_text=plate,
            confidence=conf,
            unreadable=False,
        )
        return ALPRResult(
            image_saved=True,
            plate_read=True,
            plate_text=plate,
            confidence=conf,
            image_path=full_name,
            crop_path=crop_name,
            error=None,
        )
