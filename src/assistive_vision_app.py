"""Core implementation for Real-Time AI Assistive Vision System.

This file was cleaned from the original Jupyter prototype.
For the interactive UI, use notebooks/assistive_vision_demo.ipynb.
"""

# ===========================
# ONE-CELL JUPYTER PROTOTYPE
# ESP32-S3 / WEBCAM + YOLO + OCR + AUTO VOICE
# WITH HORIZONTAL + VERTICAL FLIP OPTIONS
# ===========================

# Install once in another cell if needed:
# !pip install ultralytics easyocr pyttsx3 ipywidgets opencv-python numpy pillow sounddevice vosk requests mediapipe pywin32

# Optional depth:
# !pip install transformers accelerate timm

import os
import io
import cv2
import time
import json
import base64
import queue
import threading
import traceback
from pathlib import Path
from collections import deque, Counter

import numpy as np
from PIL import Image
import ipywidgets as widgets
from IPython.display import display


# ---------------------------
# USER SETTINGS
# ---------------------------

# ESP32-S3 stream URL
ESP32_STREAM_URL = os.getenv("ESP32_STREAM_URL", "http://<ESP32_IP>/stream")

VOSK_MODEL_PATH = os.getenv("VOSK_MODEL_PATH", r"models\vosk-model-small-en-us-0.15")

USE_DEPTH_DEFAULT = False
USE_OCR_DEFAULT = True
USE_GESTURES_DEFAULT = False
USE_OLLAMA_DEFAULT = False

# Flip settings
FLIP_HORIZONTAL_DEFAULT = True     # fixes left-right mirror
FLIP_VERTICAL_DEFAULT = False      # turn ON only if image is upside down

# Automatic behavior
AUTO_START_DEFAULT = True
AUTO_SCENE_SPEAK_DEFAULT = True
AUTO_READ_WITHOUT_CONFIRMATION = True

AUTO_SCENE_INTERVAL_S = 6.0
AUTO_TEXT_READ_INTERVAL_S = 8.0

OLLAMA_MODEL_DEFAULT = "gemma3:4b"
OLLAMA_HOST_DEFAULT = "http://localhost:11434"

YOLO_CONF = 0.35
YOLO_IMGSZ = 640
MAX_CAMERA_INDEX = 8

EMERGENCY_COOLDOWN_S = 30.0
INFO_COOLDOWN_S = 7.0
SCENE_COOLDOWN_S = 12.0
PROMPT_COOLDOWN_S = 20.0
TEXT_LOST_FRAMES = 10

OCR_EVERY_N_FRAMES = 8
DEPTH_EVERY_N_FRAMES = 10
GESTURE_EVERY_N_FRAMES = 4

MIN_TEXT_CHARS = 7
MIN_TEXT_SCORE = 0.25
TEXT_STABILITY_COUNT = 2

PREVIEW_WIDTH = 960
JPEG_QUALITY = 80

COMMANDS = [
    "describe the scene",
    "how many people are there",
    "what is in front of me",
    "what is blocking me",
    "read it",
    "stop reading",
    "repeat",
    "resume",
    "yes",
    "no",
]

NEAR_CLASSES = {
    "person", "bicycle", "car", "motorcycle", "bus", "truck",
    "chair", "bench", "couch", "potted plant", "dining table", "tv"
}

READABLE_HINT_CLASSES = {
    "book", "tv", "laptop", "cell phone", "remote", "monitor"
}


# ---------------------------
# HELPERS
# ---------------------------

def now():
    return time.time()

def region_name(x_norm: float) -> str:
    if x_norm < 0.33:
        return "left"
    if x_norm > 0.66:
        return "right"
    return "front"

def norm_text(text: str) -> str:
    return " ".join((text or "").lower().split())

def windows_backend():
    return cv2.CAP_DSHOW if hasattr(cv2, "CAP_DSHOW") else 0

def scan_cameras(max_index=8):
    cams = []
    for idx in range(max_index):
        try:
            cap = cv2.VideoCapture(idx, windows_backend())
            ok = cap.isOpened()
            if ok:
                ok, _ = cap.read()
            cap.release()
            if ok:
                cams.append((f"Camera {idx}", idx))
        except Exception:
            pass
    return cams

def jpg_bytes(frame_bgr, quality=80):
    ok, buf = cv2.imencode(
        ".jpg",
        frame_bgr,
        [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)]
    )
    return buf.tobytes() if ok else b""

def apply_flip(frame_bgr, flip_h=False, flip_v=False):
    if flip_h and flip_v:
        return cv2.flip(frame_bgr, -1)
    if flip_h:
        return cv2.flip(frame_bgr, 1)
    if flip_v:
        return cv2.flip(frame_bgr, 0)
    return frame_bgr


# ---------------------------
# TTS MANAGER
# ---------------------------

class TTSManager:
    def __init__(self):
        self.q = queue.Queue()
        self.last_text = ""
        self.thread = threading.Thread(target=self._worker, daemon=True)
        self.thread.start()

    def say(self, text, urgent=False):
        if not text:
            return
        text = " ".join(str(text).split())
        if not text:
            return
        self.last_text = text
        self.q.put((text, urgent))

    def repeat_last(self):
        if self.last_text:
            self.say(self.last_text)

    def stop(self):
        self.q.put(("__STOP__", True))

    def close(self):
        self.q.put(None)

    def _worker(self):
        import pythoncom
        import win32com.client

        pythoncom.CoInitialize()
        try:
            speaker = win32com.client.Dispatch("SAPI.SpVoice")

            while True:
                item = self.q.get()

                if item is None:
                    break

                text, urgent = item

                if text == "__STOP__":
                    try:
                        speaker.Speak("", 3)
                    except Exception:
                        pass
                    continue

                if urgent:
                    try:
                        speaker.Speak("", 3)
                    except Exception:
                        pass

                    while True:
                        try:
                            leftover = self.q.get_nowait()
                            if leftover is None:
                                break
                        except queue.Empty:
                            break

                try:
                    speaker.Speak(text, 1)
                except Exception as e:
                    print("SAPI TTS error:", e)
        finally:
            pythoncom.CoUninitialize()


# ---------------------------
# VOICE COMMAND LISTENER
# ---------------------------

class CommandListener:
    def __init__(self, model_path, grammar, device=None):
        self.model_path = Path(model_path)
        self.grammar = grammar
        self.device = device
        self.events = queue.Queue()
        self.audio_q = queue.Queue()
        self.running = False
        self.thread = None
        self.sample_rate = 16000

        from vosk import Model

        if not self.model_path.exists():
            raise FileNotFoundError(f"Vosk model not found at: {self.model_path}")

        self.model = Model(str(self.model_path))

    def _callback(self, indata, frames, time_info, status):
        if status:
            return
        self.audio_q.put(bytes(indata))

    def start(self):
        if self.running:
            return

        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False

        if self.thread:
            self.thread.join(timeout=2)

    def _run(self):
        import sounddevice as sd
        from vosk import KaldiRecognizer

        recognizer = KaldiRecognizer(
            self.model,
            self.sample_rate,
            json.dumps(self.grammar)
        )

        with sd.RawInputStream(
            samplerate=self.sample_rate,
            blocksize=8000,
            dtype="int16",
            channels=1,
            callback=self._callback,
            device=self.device,
        ):
            while self.running:
                try:
                    data = self.audio_q.get(timeout=0.25)
                except queue.Empty:
                    continue

                try:
                    if recognizer.AcceptWaveform(data):
                        result = json.loads(recognizer.Result())
                        text = (result.get("text") or "").strip().lower()
                        if text:
                            self.events.put(text)
                except Exception:
                    pass


# ---------------------------
# SIMPLE GESTURE RECOGNIZER
# ---------------------------

class GestureRecognizer:
    def __init__(self):
        import mediapipe as mp

        self.mp = mp
        self.hands = mp.solutions.hands.Hands(
            static_image_mode=False,
            max_num_hands=1,
            min_detection_confidence=0.5,
            min_tracking_confidence=0.5,
        )

        self.cooldown = 0
        self.last_label = None

    def _is_up(self, lm, tip, pip):
        return lm[tip].y < lm[pip].y

    def _classify(self, lm):
        thumb_up = lm[4].y < lm[3].y and lm[4].x > lm[3].x
        thumb_down = lm[4].y > lm[3].y and lm[4].x > lm[3].x

        index_up = self._is_up(lm, 8, 6)
        middle_up = self._is_up(lm, 12, 10)
        ring_up = self._is_up(lm, 16, 14)
        pinky_up = self._is_up(lm, 20, 18)

        if index_up and middle_up and ring_up and pinky_up and not thumb_up and not thumb_down:
            return "open_palm"

        if thumb_up and not index_up and not middle_up and not ring_up and not pinky_up:
            return "thumbs_up"

        if thumb_down and not index_up and not middle_up and not ring_up and not pinky_up:
            return "thumbs_down"

        return None

    def infer(self, frame_bgr):
        if self.cooldown > 0:
            self.cooldown -= 1
            return None

        rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
        results = self.hands.process(rgb)

        if not results.multi_hand_landmarks:
            self.last_label = None
            return None

        lm = results.multi_hand_landmarks[0].landmark
        label = self._classify(lm)

        if label is None or label == self.last_label:
            return None

        self.last_label = label
        self.cooldown = 12

        mapping = {
            "thumbs_up": "yes",
            "thumbs_down": "no",
            "open_palm": "stop reading",
        }

        return mapping.get(label)


# ---------------------------
# YOLO DETECTOR
# ---------------------------

class Detector:
    def __init__(self, conf=0.35, imgsz=640):
        import torch
        from ultralytics import YOLO

        self.conf = conf
        self.imgsz = imgsz
        self.device = 0 if torch.cuda.is_available() else "cpu"
        self.model = None
        self.model_name = None

        last_error = None

        for candidate in ["yolo11n.pt", "yolov8n.pt"]:
            try:
                self.model = YOLO(candidate)
                self.model_name = candidate
                break
            except Exception as exc:
                last_error = exc

        if self.model is None:
            raise RuntimeError(f"Could not load YOLO model. Last error: {last_error}")

    def infer(self, frame_bgr):
        results = self.model.predict(
            source=frame_bgr,
            conf=self.conf,
            imgsz=self.imgsz,
            device=self.device,
            verbose=False,
        )

        dets = []
        h, w = frame_bgr.shape[:2]

        for r in results:
            boxes = r.boxes
            names = r.names

            if boxes is None:
                continue

            for box in boxes:
                x1, y1, x2, y2 = box.xyxy[0].detach().cpu().numpy().astype(int).tolist()
                conf = float(box.conf[0].detach().cpu().item())
                cls_id = int(box.cls[0].detach().cpu().item())
                label = names.get(cls_id, str(cls_id)) if isinstance(names, dict) else str(cls_id)

                area_ratio = max(0.0, ((x2 - x1) * (y2 - y1)) / float(w * h))
                cx = (x1 + x2) / 2.0 / w
                cy = (y1 + y2) / 2.0 / h

                dets.append({
                    "label": label,
                    "conf": conf,
                    "bbox": (x1, y1, x2, y2),
                    "area_ratio": area_ratio,
                    "cx": cx,
                    "cy": cy,
                })

        return dets


# ---------------------------
# OPTIONAL DEPTH
# ---------------------------

class DepthEstimator:
    def __init__(self):
        self.enabled = True
        self.metric = False
        self.pipe = None
        self.error = None

        try:
            import torch
            from transformers import pipeline

            device = 0 if torch.cuda.is_available() else -1

            try:
                self.pipe = pipeline(
                    task="depth-estimation",
                    model="depth-anything/Depth-Anything-V2-Metric-Indoor-Small-hf",
                    device=device,
                )
                self.metric = True
            except Exception:
                self.pipe = pipeline(
                    task="depth-estimation",
                    model="depth-anything/Depth-Anything-V2-Small-hf",
                    device=device,
                )
                self.metric = False

        except Exception as e:
            self.enabled = False
            self.error = str(e)

    def estimate(self, frame_bgr):
        if not self.enabled or self.pipe is None:
            return {"ok": False}

        small = cv2.resize(
            cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB),
            (384, 256)
        )

        out = self.pipe(Image.fromarray(small))
        depth = np.array(out["depth"], dtype=np.float32)

        if depth.ndim == 3:
            depth = depth.squeeze()

        res = {
            "ok": True,
            "metric": self.metric,
            "depth_map": depth,
            "center_distance_m": None,
            "left_distance_m": None,
            "right_distance_m": None,
            "stairs_hint": False,
            "drop_hint": False,
            "wall_like": False,
        }

        if self.metric:
            h, w = depth.shape

            center = depth[int(h*0.58):int(h*0.95), int(w*0.35):int(w*0.65)]
            left = depth[int(h*0.58):int(h*0.95), int(w*0.08):int(w*0.32)]
            right = depth[int(h*0.58):int(h*0.95), int(w*0.68):int(w*0.92)]
            lower = depth[int(h*0.65):int(h*0.98), int(w*0.2):int(w*0.8)]
            middle = depth[int(h*0.45):int(h*0.65), int(w*0.25):int(w*0.75)]

            if center.size:
                res["center_distance_m"] = float(np.nanmedian(center))
                res["left_distance_m"] = float(np.nanmedian(left)) if left.size else None
                res["right_distance_m"] = float(np.nanmedian(right)) if right.size else None
                res["wall_like"] = bool(np.mean(center < 1.5) > 0.55)

            if lower.size and middle.size:
                lower_med = float(np.nanmedian(lower))
                middle_med = float(np.nanmedian(middle))

                if lower_med + 0.6 < middle_med:
                    res["drop_hint"] = True

                if lower_med - 0.5 > middle_med:
                    res["stairs_hint"] = True

        return res


# ---------------------------
# OCR
# ---------------------------

class OCRManager:
    def __init__(self, langs=("en",)):
        import torch
        import easyocr

        self.reader = easyocr.Reader(list(langs), gpu=torch.cuda.is_available())
        self.history = deque(maxlen=6)

    def _classify_surface(self, detections, ocr_results, shape):
        hint = next(
            (d["label"] for d in detections if d["label"] in READABLE_HINT_CLASSES),
            None
        )

        if hint == "book":
            return "book"

        if hint in {"tv", "laptop", "cell phone", "monitor"}:
            return "screen"

        h, w = shape[:2]
        xs, ys = [], []

        for item in ocr_results:
            box = np.array(item[0], dtype=np.float32)
            xs.extend([box[:, 0].min(), box[:, 0].max()])
            ys.extend([box[:, 1].min(), box[:, 1].max()])

        if not xs or not ys:
            return "text"

        bw = max(xs) - min(xs)
        bh = max(ys) - min(ys)
        coverage = (bw * bh) / float(w * h)
        aspect = bw / max(1.0, bh)

        if coverage > 0.45 and 0.7 < aspect < 1.6:
            return "page"

        if coverage > 0.25 and aspect > 1.4:
            return "board"

        if coverage < 0.10:
            return "sign"

        return "text"

    def scan(self, frame_bgr, detections):
        rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
        results = self.reader.readtext(rgb, detail=1, paragraph=False)

        parts = []
        total_score = 0.0
        kept = []

        for box, text, conf in results:
            cleaned = " ".join((text or "").strip().split())

            if len(cleaned) < 2 or conf < 0.20:
                continue

            kept.append((box, cleaned, conf))
            parts.append(cleaned)

            poly = np.array(box, dtype=np.float32)
            x1, y1 = poly.min(axis=0)
            x2, y2 = poly.max(axis=0)
            area = max(1.0, float((x2 - x1) * (y2 - y1)))
            total_score += float(conf) * area

        if not parts:
            return None

        text = " ".join(parts)
        score = total_score / float(frame_bgr.shape[0] * frame_bgr.shape[1])
        surface = self._classify_surface(detections, kept, frame_bgr.shape)

        cand = {
            "text": text,
            "norm": norm_text(text),
            "score": score,
            "frame": frame_bgr.copy(),
            "surface": surface,
            "ocr_results": kept,
        }

        self.history.append(cand)
        return cand

    def best_candidate(self):
        if not self.history:
            return None

        def quality(c):
            gray = cv2.cvtColor(c["frame"], cv2.COLOR_BGR2GRAY)
            sharpness = cv2.Laplacian(gray, cv2.CV_64F).var()
            return (
                c["score"] * 10.0
                + min(150.0, sharpness) / 150.0
                + min(120.0, len(c["text"])) / 120.0
            )

        return max(self.history, key=quality)

    def stable_candidate(self):
        valid = [
            c for c in self.history
            if len(c["text"]) >= MIN_TEXT_CHARS and c["score"] >= MIN_TEXT_SCORE
        ]

        if len(valid) < TEXT_STABILITY_COUNT:
            return None

        tail = valid[-TEXT_STABILITY_COUNT:]
        norms = [c["norm"] for c in tail]

        if len(set(norms)) <= max(1, TEXT_STABILITY_COUNT // 2):
            return self.best_candidate()

        return None


# ---------------------------
# OPTIONAL OLLAMA
# ---------------------------

class OllamaSceneDescriber:
    def __init__(self, host, model):
        self.host = host.rstrip("/")
        self.model = model

    def describe(self, frame_bgr, prompt):
        try:
            import requests

            rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
            im = Image.fromarray(rgb)

            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=85)

            b64 = base64.b64encode(buf.getvalue()).decode("utf-8")

            r = requests.post(
                f"{self.host}/api/generate",
                json={
                    "model": self.model,
                    "prompt": prompt,
                    "images": [b64],
                    "stream": False
                },
                timeout=30,
            )

            r.raise_for_status()

            return (r.json().get("response") or "").strip()

        except Exception:
            return None


# ---------------------------
# MAIN APP
# ---------------------------

class NotebookAssistiveApp:
    def __init__(self):
        self.detector = None
        self.depth = None
        self.ocr = None
        self.ollama = None

        self.tts = TTSManager()
        self.voice = None
        self.gesture = None

        self.cap = None
        self.thread = None
        self.running = False
        self.stop_event = threading.Event()

        self.frame_idx = 0
        self.latest_frame = None
        self.latest_dets = []
        self.latest_depth = None

        self.last_scene_sig = None
        self.last_scene_time = 0
        self.last_auto_scene_time = 0
        self.last_auto_text_time = 0
        self.last_info_time = 0
        self.last_people_count = None
        self.last_person_time = 0

        self.awaiting_confirmation = False
        self.pending_ocr = None
        self.prompt_suppression = {}
        self.reading_active = False
        self.reading_missing = 0
        self.last_read_candidate_norm = None

        self.emergency_until = 0
        self.last_hazard_score = 0.0
        self.hazard_active = False
        self.resumable_action = None

        self.manual_commands = queue.Queue()

        self._build_ui()
        self._display_ui()

    # ---------- UI ----------

    def _build_ui(self):
        cam_options = scan_cameras(MAX_CAMERA_INDEX)

        if not cam_options:
            cam_options = [("Camera 0", 0), ("Camera 1", 1)]

        cam_options = [("ESP32-S3 Wireless Camera", "esp32")] + cam_options
        cam_options = cam_options + [("Custom URL / stream / camera index", "custom")]

        self.source_dd = widgets.Dropdown(
            options=cam_options,
            value="esp32",
            description="Input:",
            layout=widgets.Layout(width="420px"),
        )

        self.source_text = widgets.Text(
            value=ESP32_STREAM_URL,
            placeholder="Optional: http://..., rtsp://..., or 0 / 1",
            description="Custom:",
            layout=widgets.Layout(width="520px"),
        )

        self.use_depth_cb = widgets.Checkbox(
            value=USE_DEPTH_DEFAULT,
            description="Use depth"
        )

        self.use_ocr_cb = widgets.Checkbox(
            value=USE_OCR_DEFAULT,
            description="Use OCR"
        )

        self.use_gesture_cb = widgets.Checkbox(
            value=USE_GESTURES_DEFAULT,
            description="Use gestures"
        )

        self.use_ollama_cb = widgets.Checkbox(
            value=USE_OLLAMA_DEFAULT,
            description="Use Ollama"
        )

        self.flip_h_cb = widgets.Checkbox(
            value=FLIP_HORIZONTAL_DEFAULT,
            description="Flip horizontal"
        )

        self.flip_v_cb = widgets.Checkbox(
            value=FLIP_VERTICAL_DEFAULT,
            description="Flip vertical"
        )

        self.auto_scene_cb = widgets.Checkbox(
            value=AUTO_SCENE_SPEAK_DEFAULT,
            description="Auto speak"
        )

        self.auto_read_cb = widgets.Checkbox(
            value=AUTO_READ_WITHOUT_CONFIRMATION,
            description="Auto read text"
        )

        self.ollama_model_text = widgets.Text(
            value=OLLAMA_MODEL_DEFAULT,
            description="Ollama:"
        )

        self.status = widgets.HTML("<b>Status:</b> idle")

        self.preview = widgets.Image(
            format="jpeg",
            layout=widgets.Layout(width=f"{PREVIEW_WIDTH}px")
        )

        self.log_out = widgets.Output(
            layout={
                "border": "1px solid #bbb",
                "max_height": "220px",
                "overflow_y": "auto"
            }
        )

        self.cmd_out = widgets.Output(
            layout={
                "border": "1px solid #bbb",
                "max_height": "120px",
                "overflow_y": "auto"
            }
        )

        self.start_btn = widgets.Button(description="Start", button_style="success")
        self.stop_btn = widgets.Button(description="Stop", button_style="danger")
        self.describe_btn = widgets.Button(description="Describe")
        self.front_btn = widgets.Button(description="What is in front?")
        self.count_btn = widgets.Button(description="How many people?")
        self.read_btn = widgets.Button(description="Read it")
        self.yes_btn = widgets.Button(description="Yes")
        self.no_btn = widgets.Button(description="No")
        self.stop_read_btn = widgets.Button(description="Stop reading")
        self.repeat_btn = widgets.Button(description="Repeat")

        self.start_btn.on_click(lambda b: self.start())
        self.stop_btn.on_click(lambda b: self.stop())
        self.describe_btn.on_click(lambda b: self.queue_command("describe the scene"))
        self.front_btn.on_click(lambda b: self.queue_command("what is in front of me"))
        self.count_btn.on_click(lambda b: self.queue_command("how many people are there"))
        self.read_btn.on_click(lambda b: self.queue_command("read it"))
        self.yes_btn.on_click(lambda b: self.queue_command("yes"))
        self.no_btn.on_click(lambda b: self.queue_command("no"))
        self.stop_read_btn.on_click(lambda b: self.queue_command("stop reading"))
        self.repeat_btn.on_click(lambda b: self.queue_command("repeat"))

    def _display_ui(self):
        controls1 = widgets.HBox([
            self.source_dd,
            self.source_text
        ])

        controls2 = widgets.HBox([
            self.use_depth_cb,
            self.use_ocr_cb,
            self.use_gesture_cb,
            self.use_ollama_cb,
            self.flip_h_cb,
            self.flip_v_cb,
            self.auto_scene_cb,
            self.auto_read_cb,
            self.ollama_model_text
        ])

        controls3 = widgets.HBox([
            self.start_btn,
            self.stop_btn,
            self.describe_btn,
            self.front_btn,
            self.count_btn,
            self.read_btn,
            self.yes_btn,
            self.no_btn,
            self.stop_read_btn,
            self.repeat_btn
        ])

        display(widgets.VBox([
            widgets.HTML("<h3>Assistive Vision Notebook Prototype</h3>"),
            controls1,
            controls2,
            controls3,
            self.status,
            self.preview,
            widgets.HTML("<b>Command log</b>"),
            self.cmd_out,
            widgets.HTML("<b>Runtime log</b>"),
            self.log_out,
        ]))

    def log(self, msg):
        with self.log_out:
            print(msg)

    def command_log(self, msg):
        with self.cmd_out:
            print(msg)

    def set_status(self, msg):
        self.status.value = f"<b>Status:</b> {msg}"

    def queue_command(self, cmd):
        self.manual_commands.put(cmd)

    # ---------- MODEL LOAD ----------

    def _load_models(self):
        self.set_status("loading models...")

        self.log("Loading YOLO...")
        self.detector = Detector(conf=YOLO_CONF, imgsz=YOLO_IMGSZ)
        self.log(f"YOLO loaded: {self.detector.model_name}")

        if self.use_ocr_cb.value:
            self.log("Loading EasyOCR...")
            self.ocr = OCRManager(langs=("en",))
            self.log("EasyOCR loaded.")
        else:
            self.ocr = None

        if self.use_depth_cb.value:
            self.log("Loading depth estimator...")
            self.depth = DepthEstimator()

            if self.depth.enabled:
                self.log("Depth estimator loaded.")
            else:
                self.log(f"Depth disabled automatically: {self.depth.error}")
        else:
            self.depth = None

        if self.use_ollama_cb.value:
            self.ollama = OllamaSceneDescriber(
                OLLAMA_HOST_DEFAULT,
                self.ollama_model_text.value.strip() or OLLAMA_MODEL_DEFAULT
            )
            self.log(f"Ollama enabled: {self.ollama.model}")
        else:
            self.ollama = None

        if self.use_gesture_cb.value:
            try:
                self.gesture = GestureRecognizer()
                self.log("Gesture recognizer loaded.")
            except Exception as e:
                self.gesture = None
                self.log(f"Gesture recognizer disabled: {e}")
        else:
            self.gesture = None

        # Vosk voice commands
        try:
            self.voice = CommandListener(VOSK_MODEL_PATH, COMMANDS)
            self.voice.start()
            self.log("Voice commands enabled.")
        except Exception as e:
            self.voice = None
            self.log(f"Voice commands disabled: {e}")

    # ---------- START / STOP ----------

    def _resolve_source(self):
        source = self.source_dd.value

        if source == "esp32":
            return ESP32_STREAM_URL

        if source != "custom":
            return source

        txt = self.source_text.value.strip()

        if txt == "":
            return ESP32_STREAM_URL

        if txt.isdigit():
            return int(txt)

        return txt

    def start(self):
        if self.running:
            self.log("Already running.")
            return

        try:
            self._load_models()

            source = self._resolve_source()

            if isinstance(source, int):
                self.cap = cv2.VideoCapture(source, windows_backend())
            else:
                self.cap = cv2.VideoCapture(source)

            if not self.cap.isOpened():
                raise RuntimeError(f"Could not open source: {source}")

            self.running = True
            self.stop_event.clear()

            self.frame_idx = 0
            self.latest_frame = None
            self.latest_dets = []
            self.latest_depth = None

            self.last_scene_sig = None
            self.last_scene_time = 0
            self.last_auto_scene_time = 0
            self.last_auto_text_time = 0
            self.last_info_time = 0
            self.last_people_count = None
            self.last_person_time = 0

            self.awaiting_confirmation = False
            self.pending_ocr = None
            self.prompt_suppression = {}
            self.reading_active = False
            self.reading_missing = 0
            self.last_read_candidate_norm = None

            self.emergency_until = 0
            self.last_hazard_score = 0.0
            self.hazard_active = False
            self.resumable_action = None

            self.thread = threading.Thread(target=self._loop, daemon=True)
            self.thread.start()

            self.set_status("running")
            self.speak("Assistive vision system started.")
            self.log("Started.")

        except Exception as e:
            self.set_status("error")
            self.log(f"Start failed: {e}")
            traceback.print_exc()

    def stop(self):
        self.running = False
        self.stop_event.set()

        try:
            if self.thread and self.thread.is_alive():
                self.thread.join(timeout=2)
        except Exception:
            pass

        try:
            if self.cap is not None:
                self.cap.release()
                self.cap = None
        except Exception:
            pass

        try:
            if self.voice is not None:
                self.voice.stop()
                self.voice = None
        except Exception:
            pass

        self.set_status("stopped")
        self.speak("System stopped.", urgent=True)
        self.log("Stopped.")

    # ---------- SPEAK ----------

    def speak(self, text, urgent=False):
        self.set_status(text)
        self.tts.say(text, urgent=urgent)

    # ---------- SCENE / HAZARD ----------

    def build_scene(self, dets, depth_res=None):
        people = [d for d in dets if d["label"] == "person"]
        people_count = len(people)

        ordered = sorted(dets, key=lambda d: d["area_ratio"] * d["conf"], reverse=True)

        prominent = []
        seen = set()

        for d in ordered:
            if d["label"] in seen:
                continue

            seen.add(d["label"])
            prominent.append(f'{d["label"]} {region_name(d["cx"])}')

            if len(prominent) >= 3:
                break

        bits = []

        if people_count == 1:
            bits.append(f'one person {region_name(people[0]["cx"])}')
        elif people_count > 1:
            bits.append(f"{people_count} people ahead")

        if depth_res and depth_res.get("ok") and depth_res.get("metric"):
            cd = depth_res.get("center_distance_m")

            if cd is not None and cd < 1.6:
                bits.append("something close ahead")

            if depth_res.get("stairs_hint"):
                bits.append("stairs ahead")

            if depth_res.get("drop_hint"):
                bits.append("possible drop ahead")

        bits.extend(prominent)

        summary = ". ".join(bits) if bits else "No major objects detected"

        center_items = [d for d in dets if 0.34 <= d["cx"] <= 0.66]

        if center_items:
            center_items = sorted(center_items, key=lambda d: d["area_ratio"], reverse=True)[:3]
            front_summary = "In front of you: " + ", ".join([d["label"] for d in center_items])
        else:
            front_summary = "The path in front looks open"

        sig = tuple(sorted(Counter([d["label"] for d in dets]).items()))

        return {
            "people_count": people_count,
            "summary": summary,
            "front_summary": front_summary,
            "signature": sig,
        }

    def detect_hazard(self, dets, depth_res):
        emergency = False
        info_msg = None
        hazard_type = None
        score = 0.0

        for d in dets:
            label = d["label"]
            area = d["area_ratio"]
            cx, cy = d["cx"], d["cy"]

            central = 0.30 <= cx <= 0.70
            near_bottom = cy > 0.45

            if label == "person" and central and area > 0.08:
                info_msg = "Person ahead"

            if label in NEAR_CLASSES and central and near_bottom:
                local_score = area + (0.15 if label == "person" else 0.0)
                score = max(score, local_score)

                if area > 0.22:
                    emergency = True
                    hazard_type = label

        if depth_res and depth_res.get("ok") and depth_res.get("metric"):
            cd = depth_res.get("center_distance_m")

            if cd is not None:
                if cd < 1.15:
                    emergency = True
                    score = max(score, 1.0 + (1.15 - cd))
                    hazard_type = hazard_type or "obstacle"
                elif cd < 1.6:
                    info_msg = info_msg or "Obstacle ahead"

            if depth_res.get("stairs_hint"):
                emergency = True
                hazard_type = "stairs"
                score = max(score, 1.2)

            if depth_res.get("drop_hint"):
                emergency = True
                hazard_type = "drop"
                score = max(score, 1.3)

        return emergency, info_msg, hazard_type, score

    # ---------- COMMANDS ----------

    def _drain_commands(self):
        while True:
            got_one = False

            if self.voice is not None:
                try:
                    cmd = self.voice.events.get_nowait()
                    self.command_log(f"[voice] {cmd}")
                    self.handle_command(cmd)
                    got_one = True
                except queue.Empty:
                    pass

            try:
                cmd = self.manual_commands.get_nowait()
                self.command_log(f"[manual] {cmd}")
                self.handle_command(cmd)
                got_one = True
            except queue.Empty:
                pass

            if not got_one:
                break

    def handle_command(self, cmd):
        cmd = (cmd or "").strip().lower()

        if not cmd:
            return

        if cmd in ("yes", "read it") and self.awaiting_confirmation and self.pending_ocr is not None:
            self.awaiting_confirmation = False
            self.reading_active = True
            self.reading_missing = 0
            self.last_read_candidate_norm = self.pending_ocr["norm"]
            self.resumable_action = ("read", dict(self.pending_ocr))
            self.speak(self.pending_ocr["text"], urgent=True)
            return

        if cmd == "no" and self.awaiting_confirmation and self.pending_ocr is not None:
            key = self.pending_ocr["surface"] + ":" + self.pending_ocr["norm"][:80]
            self.prompt_suppression[key] = now() + PROMPT_COOLDOWN_S
            self.awaiting_confirmation = False
            self.pending_ocr = None
            self.speak("Okay.", urgent=False)
            return

        if cmd == "describe the scene":
            if self.latest_frame is None:
                self.speak("No frame available yet.")
                return

            if self.ollama is not None:
                desc = self.ollama.describe(
                    self.latest_frame,
                    "Describe this scene for a blind user in 1 or 2 short practical sentences. Mention people, obstacles, and readable items."
                )

                if desc:
                    self.speak(desc, urgent=False)
                    return

            scene = self.build_scene(self.latest_dets, self.latest_depth)
            self.speak(scene["summary"], urgent=False)
            return

        if cmd == "how many people are there":
            scene = self.build_scene(self.latest_dets, self.latest_depth)
            n = scene["people_count"]

            if n == 0:
                self.speak("I do not see any people.")
            elif n == 1:
                self.speak("I see one person.")
            else:
                self.speak(f"I see {n} people.")

            return

        if cmd == "what is in front of me":
            scene = self.build_scene(self.latest_dets, self.latest_depth)
            self.speak(scene["front_summary"])
            return

        if cmd == "what is blocking me":
            emergency, info_msg, hazard_type, score = self.detect_hazard(
                self.latest_dets,
                self.latest_depth
            )

            if emergency:
                if hazard_type in ("stairs", "drop"):
                    self.speak(f"Stop, stop, stop. {hazard_type} ahead.", urgent=True)
                else:
                    self.speak("Stop, stop, stop. Something is blocking you.", urgent=True)
            elif info_msg:
                self.speak(info_msg)
            else:
                self.speak("I do not detect a major blockage right now.")

            return

        if cmd == "read it":
            if self.ocr is None:
                self.speak("OCR is disabled.")
                return

            cand = self.ocr.best_candidate()

            if cand is None:
                self.speak("I do not have readable text right now.")
                return

            self.reading_active = True
            self.reading_missing = 0
            self.last_read_candidate_norm = cand["norm"]
            self.resumable_action = ("read", dict(cand))
            self.speak(cand["text"], urgent=True)
            return

        if cmd == "stop reading":
            self.reading_active = False
            self.awaiting_confirmation = False
            self.pending_ocr = None
            self.tts.stop()
            self.speak("Stopped reading.")
            return

        if cmd == "repeat":
            self.tts.repeat_last()
            return

        if cmd == "resume":
            if self.resumable_action and self.resumable_action[0] == "read":
                cand = self.resumable_action[1]
                self.reading_active = True
                self.reading_missing = 0
                self.speak(cand["text"], urgent=True)
            else:
                self.speak("Nothing to resume.")
            return

    # ---------- DRAW ----------

    def draw_overlay(self, frame_bgr, dets, scene, depth_res):
        out = frame_bgr.copy()
        h, w = out.shape[:2]

        cv2.rectangle(
            out,
            (int(0.30*w), int(0.10*h)),
            (int(0.70*w), int(0.95*h)),
            (80, 180, 255),
            2
        )

        for d in dets:
            x1, y1, x2, y2 = d["bbox"]
            label = f'{d["label"]} {d["conf"]:.2f}'
            color = (0, 255, 0) if d["label"] != "person" else (0, 200, 255)

            cv2.rectangle(out, (x1, y1), (x2, y2), color, 2)

            cv2.putText(
                out,
                label,
                (x1, max(18, y1 - 6)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                color,
                2
            )

        top_lines = []

        if depth_res and depth_res.get("ok") and depth_res.get("metric") and depth_res.get("center_distance_m") is not None:
            top_lines.append(f'Center dist: {depth_res["center_distance_m"]:.2f} m')

        if self.detector is not None:
            top_lines.append(f"Detector: {self.detector.model_name}")

        top_lines.append(f'People: {scene["people_count"]}')

        top_lines.append(
            f'Flip H: {"ON" if self.flip_h_cb.value else "OFF"} | Flip V: {"ON" if self.flip_v_cb.value else "OFF"}'
        )

        if self.awaiting_confirmation:
            top_lines.append("Waiting: yes / no")

        if self.reading_active:
            top_lines.append("Reading: ON")

        y = 28

        for line in top_lines:
            cv2.putText(
                out,
                line,
                (12, y),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.72,
                (255, 255, 255),
                2
            )
            y += 28

        summary = scene["summary"][:120]

        cv2.rectangle(out, (0, h-42), (w, h), (0, 0, 0), -1)

        cv2.putText(
            out,
            summary,
            (12, h-14),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            (255, 255, 255),
            2
        )

        return out

    # ---------- LOOP ----------

    def _loop(self):
        try:
            while self.running and not self.stop_event.is_set():
                ok, frame = self.cap.read()

                if not ok or frame is None:
                    time.sleep(0.05)
                    continue

                # Apply horizontal / vertical flip from UI checkboxes
                frame = apply_flip(
                    frame,
                    flip_h=self.flip_h_cb.value,
                    flip_v=self.flip_v_cb.value
                )

                self.frame_idx += 1
                self.latest_frame = frame.copy()

                # Commands
                self._drain_commands()

                # Detections
                dets = self.detector.infer(frame)
                self.latest_dets = dets

                # Gestures
                if self.gesture is not None and self.frame_idx % GESTURE_EVERY_N_FRAMES == 0:
                    try:
                        gcmd = self.gesture.infer(frame)

                        if gcmd:
                            self.command_log(f"[gesture] {gcmd}")
                            self.handle_command(gcmd)

                    except Exception:
                        pass

                # Depth
                depth_res = None

                if self.depth is not None and self.depth.enabled and self.frame_idx % DEPTH_EVERY_N_FRAMES == 0:
                    try:
                        depth_res = self.depth.estimate(frame)
                    except Exception:
                        depth_res = {"ok": False}
                elif self.latest_depth is not None:
                    depth_res = self.latest_depth
                else:
                    depth_res = {"ok": False}

                self.latest_depth = depth_res

                # Scene state
                scene = self.build_scene(dets, depth_res)

                # People auto-update on change
                if scene["people_count"] != self.last_people_count and now() - self.last_person_time > 3:
                    self.last_people_count = scene["people_count"]
                    self.last_person_time = now()

                    if scene["people_count"] == 1:
                        self.speak("One person ahead.")
                    elif scene["people_count"] > 1:
                        self.speak(f'{scene["people_count"]} people ahead.')

                # Hazard logic
                emergency, info_msg, hazard_type, score = self.detect_hazard(dets, depth_res)

                if emergency:
                    if now() >= self.emergency_until:
                        if self.reading_active:
                            self.reading_active = False

                            if self.ocr and self.ocr.best_candidate():
                                self.resumable_action = ("read", dict(self.ocr.best_candidate()))

                        if hazard_type in ("stairs", "drop"):
                            msg = f"Stop, stop, stop. {hazard_type} ahead."
                        else:
                            msg = "Stop, stop, stop. Something is blocking you."

                        self.speak(msg, urgent=True)
                        self.emergency_until = now() + EMERGENCY_COOLDOWN_S
                        self.hazard_active = True
                        self.last_hazard_score = score

                    else:
                        if score > self.last_hazard_score + 0.15:
                            self.speak("Obstacle getting closer.", urgent=True)
                            self.last_hazard_score = score
                            self.hazard_active = True

                else:
                    if self.hazard_active:
                        self.hazard_active = False
                        self.last_hazard_score = 0.0
                        self.speak("Clear now.", urgent=True)

                        if self.resumable_action and self.resumable_action[0] == "read":
                            cand = self.resumable_action[1]

                            if cand and "text" in cand:
                                self.reading_active = True
                                self.reading_missing = 0
                                self.speak(cand["text"], urgent=False)

                    elif info_msg and now() - self.last_info_time > INFO_COOLDOWN_S:
                        self.last_info_time = now()
                        self.speak(info_msg, urgent=False)

                # Automatic scene narration
                if self.auto_scene_cb.value:
                    changed = scene["signature"] != self.last_scene_sig
                    time_ok = now() - self.last_auto_scene_time > AUTO_SCENE_INTERVAL_S

                    if changed or time_ok:
                        self.last_scene_sig = scene["signature"]
                        self.last_scene_time = now()
                        self.last_auto_scene_time = now()

                        if not emergency and not self.awaiting_confirmation and not self.reading_active:
                            self.speak(scene["summary"], urgent=False)

                # OCR scan and automatic reading
                if self.ocr is not None and self.frame_idx % OCR_EVERY_N_FRAMES == 0:
                    try:
                        self.ocr.scan(frame, dets)
                        stable = self.ocr.stable_candidate()
                    except Exception:
                        stable = None

                    if stable is not None:
                        self.pending_ocr = stable
                        key = stable["surface"] + ":" + stable["norm"][:80]
                        suppressed_until = self.prompt_suppression.get(key, 0)

                        if self.auto_read_cb.value:
                            can_read = (
                                not self.reading_active
                                and now() >= suppressed_until
                                and now() - self.last_auto_text_time > AUTO_TEXT_READ_INTERVAL_S
                                and not emergency
                            )

                            if can_read:
                                self.awaiting_confirmation = False
                                self.reading_active = True
                                self.reading_missing = 0
                                self.last_read_candidate_norm = stable["norm"]
                                self.resumable_action = ("read", dict(stable))
                                self.last_auto_text_time = now()

                                surface = stable["surface"]

                                if surface in ("book", "page"):
                                    self.speak("Reading page. " + stable["text"], urgent=False)
                                elif surface in ("sign", "board"):
                                    self.speak("Sign reads. " + stable["text"], urgent=False)
                                elif surface == "screen":
                                    self.speak("Screen reads. " + stable["text"], urgent=False)
                                else:
                                    self.speak("Text reads. " + stable["text"], urgent=False)

                        else:
                            if (
                                not self.awaiting_confirmation
                                and not self.reading_active
                                and now() >= suppressed_until
                                and not emergency
                            ):
                                self.awaiting_confirmation = True
                                self.speak(f'I see {stable["surface"]}. Should I read it?')

                    else:
                        if self.awaiting_confirmation:
                            pass

                # Active reading stop when text disappears
                if self.reading_active:
                    stable = self.ocr.stable_candidate() if self.ocr is not None else None

                    if stable is not None and stable["norm"] == self.last_read_candidate_norm:
                        self.reading_missing = 0
                    else:
                        self.reading_missing += 1

                        if self.reading_missing >= TEXT_LOST_FRAMES:
                            self.reading_active = False
                            self.speak("Text disappeared. Stopping reading.")

                # Draw + preview
                vis = self.draw_overlay(frame, dets, scene, depth_res)

                vis = cv2.resize(
                    vis,
                    (PREVIEW_WIDTH, int(vis.shape[0] * PREVIEW_WIDTH / vis.shape[1]))
                )

                self.preview.value = jpg_bytes(vis, quality=JPEG_QUALITY)

                time.sleep(0.01)

        except Exception as e:
            self.log(f"Loop crashed: {e}")
            traceback.print_exc()
            self.set_status("loop crashed")

        finally:
            self.running = False

            try:
                if self.cap is not None:
                    self.cap.release()
                    self.cap = None
            except Exception:
                pass


def launch():
    """Launch the Jupyter widget application. Run this from a notebook cell."""
    app = NotebookAssistiveApp()
    print("Real-Time AI Assistive Vision System prototype ready.")
    print("Select ESP32-S3 stream/webcam source, then click Start.")
    return app
