#!/usr/bin/env python3
"""
Real-Time Continuous Streaming Voice Typing Engine for Smart Dictate.
- Captures phrases continuously using speech_recognition + Microphone (PipeWire / ALSA).
- pause_threshold=0.8, phrase_time_limit=15, dynamic_energy_threshold=True.
- Online-First:
    - English: recognize_google(language="en-US"), fallback to local faster-whisper (base.en).
    - Amharic: recognize_google(language="am-ET").
- Immediate auto-paste (wl-copy + uinput_paste.py with trailing space) into cursor position in real time.
"""

import sys
import os
import io
import time
import signal
import queue
import threading
import subprocess
import socket
import ctypes
import atexit

LIB_DIR = os.path.dirname(os.path.abspath(__file__))
if LIB_DIR not in sys.path:
    sys.path.insert(0, LIB_DIR)

import mode_manager  # noqa: E402
import providers_api  # noqa: E402

_PATHS = mode_manager.get_dictate_paths()
PID_FILE = _PATHS["pid"]
LANG_FILE = _PATHS["lang"]
PAUSE_FILE = _PATHS["paused"]
VOICE_ENV = os.path.expanduser("~/.local/share/voice-env")
UINPUT_PASTE = os.path.join(LIB_DIR, "uinput_paste.py")
WHISPER_MODEL_PATH = os.path.expanduser("~/.local/share/whisper-models/base.en")

# 1. Preload PortAudio library
for lib in [
    os.path.join(os.path.expanduser("~"), ".local/lib/libportaudio.so.2"),
    "/usr/lib/x86_64-linux-gnu/libportaudio.so.2",
]:
    if os.path.exists(lib):
        try:
            ctypes.CDLL(lib)
            break
        except Exception:
            pass

# 2. Suppress ALSA error output
try:
    asound = ctypes.cdll.LoadLibrary("libasound.so.2")
    ERROR_HANDLER_FUNC = ctypes.CFUNCTYPE(None, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p)
    def py_error_handler(filename, line, function, err, fmt):
        pass
    c_error_handler = ERROR_HANDLER_FUNC(py_error_handler)
    asound.snd_lib_error_set_handler(c_error_handler)
except Exception:
    pass

# 3. Suppress C-level stderr during PyAudio / ALSA / JACK initialization
devnull_fd = os.open(os.devnull, os.O_WRONLY)
saved_stderr_fd = os.dup(2)
os.dup2(devnull_fd, 2)
os.close(devnull_fd)

try:
    import speech_recognition as sr
    microphone = sr.Microphone()
finally:
    os.dup2(saved_stderr_fd, 2)
    os.close(saved_stderr_fd)

def is_online():
    """Fast check for Internet connectivity to Google/Cloud DNS."""
    for host in [("8.8.8.8", 53), ("1.1.1.1", 53)]:
        try:
            with socket.create_connection(host, timeout=1.0):
                return True
        except OSError:
            continue
    return False

_whisper_model = None

def get_whisper_model():
    """Lazily load faster-whisper only when offline or needed."""
    global _whisper_model
    if _whisper_model is None:
        from faster_whisper import WhisperModel
        _whisper_model = WhisperModel(
            WHISPER_MODEL_PATH,
            device="cpu",
            compute_type="int8",
            cpu_threads=4,
            num_workers=1
        )
    return _whisper_model

def transcribe_audio(audio, mode="en", recognizer=None):
    """
    Mode-aware Hybrid STT Engine:
    - mode_manager == "local":  faster-whisper (English only; notice for Amharic)
    - mode_manager == "api":    BYOK OpenAI/Groq-compatible Whisper API (clean notice if key missing)
    - mode_manager == "hybrid": Google STT online, fallback to faster-whisper (English)
    """
    if recognizer is None:
        recognizer = sr.Recognizer()

    exec_mode = mode_manager.get_mode()

    if exec_mode == "api":
        try:
            text, info = providers_api.transcribe_stt(audio.get_wav_data(), language=mode)
            if text is not None:
                return text
            if info == "missing_key":
                subprocess.run([
                    "notify-send", "-t", "2500", "Smart Dictate",
                    "⚠️ API mode: set LRW_API_KEY / GROQ_API_KEY / OPENAI_API_KEY"
                ], capture_output=True)
        except Exception:
            pass
        # Fall through to hybrid/local cleanly

    if exec_mode == "local":
        if mode == "am":
            subprocess.run([
                "notify-send", "-t", "2500", "Smart Dictate",
                "⚠️ Local mode does not support Amharic STT (switch to hybrid/api)"
            ], capture_output=True)
            return ""
        try:
            model = get_whisper_model()
            wav_buf = io.BytesIO(audio.get_wav_data())
            segments, _ = model.transcribe(
                wav_buf, beam_size=5, vad_filter=True, language="en"
            )
            return " ".join(seg.text for seg in segments).strip()
        except Exception:
            return ""

    if mode == "am":
        try:
            text = recognizer.recognize_google(audio, language="am-ET")
            return text.strip()
        except sr.UnknownValueError:
            return ""
        except Exception as e:
            subprocess.run([
                "notify-send", "-t", "3000", "Smart Dictate",
                f"⚠️ Amharic recognition failed: {e}"
            ], capture_output=True)
            return ""
    else:
        text = None
        if is_online():
            try:
                text = recognizer.recognize_google(audio, language="en-US")
                return text.strip()
            except sr.UnknownValueError:
                return ""
            except (sr.RequestError, Exception):
                # Network failed or disconnected during request -> trigger whisper fallback
                text = None

        # Offline fallback to faster-whisper
        try:
            model = get_whisper_model()
            wav_buf = io.BytesIO(audio.get_wav_data())
            segments, _ = model.transcribe(
                wav_buf,
                beam_size=5,
                vad_filter=True,
                language="en"
            )
            return " ".join(seg.text for seg in segments).strip()
        except Exception as e:
            print(f"Faster-whisper error: {e}", file=sys.stderr)
            return ""

def auto_paste(text, paste_opt=None):
    """Auto-paste transcribed text with a trailing space into active cursor position."""
    if not text:
        return

    to_paste = text.strip() + " "

    # 1. Copy to Wayland clipboard and primary selection
    try:
        subprocess.run(["wl-copy", to_paste], check=True, timeout=2)
        subprocess.run(["wl-copy", "-p", to_paste], timeout=2)
    except Exception as e:
        print(f"wl-copy error: {e}", file=sys.stderr)

    # 2. Brief delay for Wayland compositor clipboard registration
    time.sleep(0.12)

    # 3. Inject keystroke using uinput_paste.py
    pasted = False
    if os.path.isfile(UINPUT_PASTE):
        cmd = [sys.executable, UINPUT_PASTE]
        if paste_opt:
            cmd.append(paste_opt)
        try:
            res = subprocess.run(cmd, timeout=3)
            pasted = (res.returncode == 0)
        except Exception:
            pass

    # Fallback to xdotool for XWayland windows
    if not pasted and os.environ.get("DISPLAY"):
        try:
            subprocess.run(["xdotool", "key", "--clearmodifiers", "ctrl+v"], timeout=2)
        except Exception:
            pass

    # Ephemeral notification replacement for live user feedback
    try:
        subprocess.run([
            "notify-send", "-t", "1500",
            "-h", "string:x-canonical-private-synchronous:smart-dictate",
            "Smart Dictate", f"✍️ {text.strip()}"
        ], capture_output=True)
    except Exception:
        pass

def cleanup_pid():
    if os.path.exists(PID_FILE):
        try:
            with open(PID_FILE, "r") as f:
                content = f.read().strip()
            if content == str(os.getpid()):
                os.remove(PID_FILE)
        except Exception:
            pass

def main():
    # File transcription mode (testing & batch execution)
    if len(sys.argv) > 1 and sys.argv[1] == "--transcribe-file":
        if len(sys.argv) < 3:
            print("Usage: live_dictate.py --transcribe-file <audio_path> [--am] [--terminal]")
            sys.exit(1)
        audio_file = sys.argv[2]
        mode = "en"
        paste_opt = None
        for a in sys.argv[3:]:
            if a in ("--am", "am"):
                mode = "am"
            elif a in ("--terminal", "-t"):
                paste_opt = "--terminal"

        r = sr.Recognizer()
        with sr.AudioFile(audio_file) as source:
            audio = r.record(source)
        text = transcribe_audio(audio, mode=mode, recognizer=r)
        if text:
            auto_paste(text, paste_opt)
        print(text)
        sys.exit(0)

    # Live streaming mode
    mode = "en"
    paste_opt = None
    for arg in sys.argv[1:]:
        if arg in ("--am", "am"):
            mode = "am"
        elif arg in ("--terminal", "-t"):
            paste_opt = "--terminal"

    # Write own PID to PID_FILE (0600 inside per-user 0700 runtime dir)
    try:
        mode_manager.write_private_file(PID_FILE, str(os.getpid()))
    except Exception:
        pass

    atexit.register(cleanup_pid)

    running = True

    def sig_handler(signum, frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, sig_handler)
    signal.signal(signal.SIGINT, sig_handler)

    audio_queue = queue.Queue()

    recognizer = sr.Recognizer()
    recognizer.pause_threshold = 0.8
    recognizer.dynamic_energy_threshold = True

    def worker():
        while running:
            try:
                audio = audio_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                text = transcribe_audio(audio, mode=mode, recognizer=recognizer)
                if text:
                    auto_paste(text, paste_opt)
            except Exception as e:
                print(f"Worker exception: {e}", file=sys.stderr)
            finally:
                audio_queue.task_done()

    worker_thread = threading.Thread(target=worker, daemon=True)
    worker_thread.start()

    with microphone as source:
        try:
            recognizer.adjust_for_ambient_noise(source, duration=0.6)
        except Exception:
            pass

        while running:
            if os.path.exists(PAUSE_FILE):
                time.sleep(0.15)
                continue
            try:
                # Listen continuously: timeout=1.0 checks running flag periodically if silent
                audio = recognizer.listen(source, timeout=1.0, phrase_time_limit=15)
                if not os.path.exists(PAUSE_FILE):
                    audio_queue.put(audio)
            except sr.WaitTimeoutError:
                continue
            except Exception as e:
                if not running:
                    break
                time.sleep(0.1)

    # Allow up to 2 seconds to finish pasting any final pending phrase
    t0 = time.time()
    while not audio_queue.empty() and (time.time() - t0 < 2.0):
        time.sleep(0.1)

if __name__ == "__main__":
    main()
