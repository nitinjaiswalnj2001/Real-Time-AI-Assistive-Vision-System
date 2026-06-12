# Real-Time AI Assistive Vision System

**AI-powered assistive vision prototype using YOLO, OCR, TTS, optional depth estimation, voice commands, gestures, and ESP32-S3 camera streaming.**

A real-time assistive vision prototype for visually impaired users. The system connects an **ESP32-S3 wireless camera stream** or a local webcam to a laptop-side AI pipeline for object detection, OCR-based text reading, voice output, optional depth estimation, gesture commands, and scene narration.

> **Prototype disclaimer:** This is a research/prototype assistive-technology project. It is not a certified safety device and should not be used as the only navigation or safety aid.

## Features

- ESP32-S3 wireless camera stream or local webcam input
- YOLO-based object detection using Ultralytics
- Region-aware object localization: left / front / right
- Person count updates and automatic spoken feedback
- OCR-based text reading with EasyOCR
- Offline text-to-speech using `pyttsx3`
- Offline voice command support using Vosk
- Optional hand gesture commands using MediaPipe
- Optional monocular depth estimation using Depth Anything / Hugging Face Transformers
- Optional Ollama-based scene description for richer blind-user-oriented summaries
- Interactive Jupyter UI with camera selection, toggles, live preview, logs, and manual command buttons
- Hazard-style warnings for obstacles, people ahead, stairs/drop-like cues, and blocked-path situations

## Project Structure

```text
real-time-ai-assistive-vision-system/
├── README.md
├── requirements.txt
├── app.py
├── src/
│   ├── __init__.py
│   └── assistive_vision_app.py
├── notebooks/
│   ├── assistive_vision_demo.ipynb
│   └── original_cleaned_one_cell_prototype.ipynb
├── assets/
│   ├── screenshots/
│   └── diagrams/
├── models/
│   └── .gitkeep
├── .env.example
└── .gitignore
```

## Tech Stack

Python, OpenCV, Ultralytics YOLO, EasyOCR, pyttsx3, Vosk, MediaPipe, Hugging Face Transformers, Depth Anything, Ollama, ESP32-S3 Camera, Jupyter Notebook, ipywidgets, NumPy, PIL.

## Setup

Create a virtual environment:

```bash
python -m venv .venv
```

Activate it:

```bash
# Windows
.venv\Scripts\activate

# macOS/Linux
source .venv/bin/activate
```

Install dependencies:

```bash
pip install -r requirements.txt
```

For Jupyter widgets:

```bash
pip install notebook ipywidgets
```

## Vosk Voice Model

Download a Vosk English model, for example `vosk-model-small-en-us-0.15`, and place it inside:

```text
models/vosk-model-small-en-us-0.15/
```

Then set:

```bash
VOSK_MODEL_PATH=models/vosk-model-small-en-us-0.15
```

Voice commands are optional. The app still works without Vosk if the model is not configured.

## ESP32-S3 Stream Setup

Start your ESP32-S3 camera server and copy the stream URL. It usually looks like:

```text
http://<ESP32_IP>/stream
```

You can set it through the notebook UI or via environment variable:

```bash
ESP32_STREAM_URL=http://<ESP32_IP>/stream
```

## Running the Demo

Recommended mode:

```bash
jupyter notebook notebooks/assistive_vision_demo.ipynb
```

Then run the cells and use the UI.

A small launcher is also provided:

```bash
python app.py
```

The launcher prints instructions because the full interface is designed for Jupyter/IPython widget display.

## Main Components

- `TTSManager`: queue-based text-to-speech manager with urgent speech support
- `CommandListener`: offline Vosk-based command recognition
- `GestureRecognizer`: MediaPipe hand-gesture control
- `Detector`: YOLO object detection wrapper with fallback model loading
- `DepthEstimator`: optional Hugging Face depth-estimation wrapper
- `OCRManager`: EasyOCR text extraction and stability filtering
- `OllamaSceneDescriber`: optional local vision-language scene description
- `NotebookAssistiveApp`: Jupyter UI and real-time processing loop

## Resume Summary

Built a real-time assistive AI vision prototype using ESP32-S3/webcam input, YOLO object detection, EasyOCR text reading, offline TTS, and automatic scene narration for visually impaired users. Added hazard detection, voice commands, gesture commands, optional depth estimation, and an interactive Jupyter UI for live preview and control.

## Limitations

- Prototype only; not certified for safety-critical navigation
- Laptop-side inference is used; ESP32-S3 is used as a wireless camera source
- Some optional modules require large model downloads
- Voice recognition quality depends on microphone and Vosk model setup
- Depth estimation is approximate and should not be treated as a reliable distance sensor

## Future Improvements

- Convert the Jupyter prototype into a Streamlit or desktop app
- Add a clean ESP32-S3 setup guide with firmware code
- Add screenshots and demo video
- Add unit tests for helper functions and state-management logic
- Add lightweight deployment path for edge devices
