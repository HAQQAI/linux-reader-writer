#!/usr/bin/env python3
"""
Chunked Streaming TTS Engine for Smart Read.
- Splits text into ~250-350 char chunks (English + Ethiopic boundaries).
- Prefetches at most 2 chunks into /tmp/smart-read-session/.
- Deletes each chunk audio file immediately after playback.
- Full-hybrid TTS:
    * Amharic: edge-tts (am-ET-AmehaNeural) online-only + clean offline notice.
    * English: edge-tts (en-US-BrianNeural) online, Piper (ryan-medium) offline.
- Live speed control via Unix socket (/tmp/smart-read-session/ctl.sock).
"""

import argparse
import glob
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

LIB_DIR = os.path.dirname(os.path.abspath(__file__))
if LIB_DIR not in sys.path:
    sys.path.insert(0, LIB_DIR)

import mode_manager  # noqa: E402
import providers_api  # noqa: E402
import smart_read_extract as extract  # noqa: E402

SESSION_DIR = mode_manager.get_session_dir()
STATE_FILE = os.path.join(SESSION_DIR, "state.json")
CHUNKS_FILE = os.path.join(SESSION_DIR, "chunks.json")
SOCK_PATH = os.path.join(SESSION_DIR, "ctl.sock")
RATE_PREF_FILE = os.path.expanduser("~/.cache/smart-read-rate")

VOICE_ENV = os.path.expanduser("~/.local/share/voice-env")
EDGE_TTS = os.path.join(VOICE_ENV, "bin", "edge-tts")
PIPER_BIN = os.path.join(VOICE_ENV, "bin", "piper")
PIPER_MODEL = os.path.expanduser("~/.local/share/piper-voices/en_US-ryan-medium.onnx")

MAX_PREFETCH = 2
MIN_RATE_PCT = -50
MAX_RATE_PCT = 100
RATE_STEP = 10


def notify(msg: str, timeout_ms: int = 2000):
    try:
        subprocess.run(
            [
                "notify-send",
                "-t", str(timeout_ms),
                "-h", "string:x-canonical-private-synchronous:smart-read",
                "Smart Read", msg,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
    except Exception:
        pass


def check_online() -> bool:
    for host, port in (("speech.platform.bing.com", 443), ("1.1.1.1", 53), ("8.8.8.8", 53)):
        try:
            with socket.create_connection((host, port), timeout=1.2):
                return True
        except OSError:
            continue
    return False


def rate_pct_to_edge(rate_pct: int) -> str:
    return f"{rate_pct:+d}%"


def rate_pct_to_piper_scale(rate_pct: int) -> float:
    # Faster (+50%) => shorter length scale (~0.67); slower (-50%) => longer (~2.0)
    factor = max(0.5, 1.0 + (rate_pct / 100.0))
    return round(max(0.5, min(2.0, 1.0 / factor)), 3)


def load_saved_rate(default_pct: int = 0) -> int:
    try:
        if os.path.isfile(RATE_PREF_FILE):
            val = int(open(RATE_PREF_FILE, "r").read().strip())
            return max(MIN_RATE_PCT, min(MAX_RATE_PCT, val))
    except Exception:
        pass
    return default_pct


def save_rate(rate_pct: int):
    try:
        os.makedirs(os.path.dirname(RATE_PREF_FILE), exist_ok=True)
        with open(RATE_PREF_FILE, "w") as f:
            f.write(str(int(rate_pct)))
    except Exception:
        pass


def _unlink_quiet(path: str):
    try:
        if path and os.path.exists(path):
            os.unlink(path)
    except OSError:
        pass


def _find_playback_cmd(path: str):
    if path.endswith(".mp3"):
        if shutil.which("mpg123"):
            return ["mpg123", "-q", path]
        if shutil.which("ffplay"):
            return ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", path]
    if shutil.which("aplay"):
        return ["aplay", "-q", path]
    if shutil.which("pw-play"):
        return ["pw-play", path]
    return None


class SmartReadEngine:
    def __init__(self, chunks, lang, online, rate_pct, source, mode="hybrid", no_audio=False):
        self.chunks = chunks
        self.total = len(chunks)
        self.lang = lang
        self.online = online
        self.mode = mode if mode in mode_manager.MODES else mode_manager.get_mode()
        self.rate_pct = max(MIN_RATE_PCT, min(MAX_RATE_PCT, rate_pct))
        self.source = source
        self.no_audio = no_audio

        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)

        self.index = 0
        self.status = "playing"  # playing | paused | stopped
        self.stopping = False
        self.speed_gen = 0
        self.skip_token = 0

        # Active subprocesses for instant stop/skip
        self.player_proc = None
        self.synth_proc = None

        # Prefetched audio cache: idx -> {"path": str, "gen": int, "engine": str}
        self.cache = {}
        self.synth_retries = {}
        self.play_retries = {}
        self.consecutive_net_fails = 0
        self.api_warned = False
        self.active_engine = self._pick_engine()

        os.makedirs(SESSION_DIR, mode=0o700, exist_ok=True)
        os.chmod(SESSION_DIR, 0o700)
        self._clean_stale_audio()
        mode_manager.write_private_file(CHUNKS_FILE, json.dumps(self.chunks, ensure_ascii=False))
        self._write_state()

    def _pick_engine(self) -> str:
        if self.mode == "local":
            return "offline-notice" if self.lang == "am" else "piper (en_US-ryan)"
        if self.mode == "api":
            if providers_api.get_api_key("tts"):
                return "api (openai-compat)"
            return "api-missing-key"
        if self.lang == "am":
            return "edge-tts (am-ET-AmehaNeural)" if self.online else "offline-notice"
        return "edge-tts (en-US-BrianNeural)" if self.online else "piper (en_US-ryan)"

    def _clean_stale_audio(self):
        for pattern in ("chunk_*.mp3", "chunk_*.wav", "chunk_*.tmp"):
            for p in glob.glob(os.path.join(SESSION_DIR, pattern)):
                _unlink_quiet(p)

    def _write_state(self):
        idx = max(0, min(self.index, max(0, self.total - 1)))
        preview = self.chunks[idx][:80] if self.chunks else ""
        speed_mult = round(max(0.5, 1.0 + self.rate_pct / 100.0), 2)
        state = {
            "pid": os.getpid(),
            "status": self.status,
            "mode": self.mode,
            "lang": self.lang,
            "engine": self.active_engine,
            "online": self.online,
            "index": self.index,
            "total": self.total,
            "rate_pct": self.rate_pct,
            "speed_mult": speed_mult,
            "piper_length_scale": rate_pct_to_piper_scale(self.rate_pct),
            "source": self.source,
            "cached_chunks": sorted(self.cache.keys()),
            "preview": preview,
            "updated_at": time.time(),
        }
        try:
            mode_manager.write_private_json(STATE_FILE, state)
        except OSError:
            pass
        return state

    def _kill_player(self):
        proc = self.player_proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def _kill_synth(self):
        proc = self.synth_proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def _invalidate_cache_locked(self, keep_idx=None):
        to_remove = [k for k in list(self.cache.keys()) if k != keep_idx]
        for k in to_remove:
            item = self.cache.pop(k, None)
            if item:
                _unlink_quiet(item["path"])

    def _prune_old_cache_locked(self):
        # Never keep chunks behind current index or beyond MAX_PREFETCH ahead
        max_idx = self.index + MAX_PREFETCH
        for k in list(self.cache.keys()):
            if k < self.index or k > max_idx:
                item = self.cache.pop(k, None)
                if item:
                    _unlink_quiet(item["path"])

    def _synthesize_chunk(self, idx: int, text: str, rate_pct: int, gen: int):
        if self.no_audio:
            path = os.path.join(SESSION_DIR, f"chunk_{idx}_{gen}.wav")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(b"RIFFtest")
            return path, self._pick_engine()

        cur_mode = self.mode

        # Mode: API (BYOK OpenAI-compatible TTS)
        if cur_mode == "api":
            out_path = os.path.join(SESSION_DIR, f"chunk_{idx}_{gen}.mp3")
            ok, info = providers_api.synthesize_tts(text, out_path, rate_pct=rate_pct)
            if ok:
                return out_path, info
            _unlink_quiet(out_path)
            if not self.api_warned:
                self.api_warned = True
                if info == "missing_key":
                    notify("⚠️ API mode: missing key, falling back to hybrid", 2400)
                else:
                    notify("⚠️ API TTS error, falling back to hybrid", 2200)
            # Fall through to hybrid/local cleanly

        # Online edge-tts (used in hybrid mode, or api fallback) with brief retry
        if cur_mode != "local" and self.online and os.path.isfile(EDGE_TTS):
            voice = "am-ET-AmehaNeural" if self.lang == "am" else "en-US-BrianNeural"
            out_path = os.path.join(SESSION_DIR, f"chunk_{idx}_{gen}.mp3")
            cmd = [
                EDGE_TTS,
                "--voice", voice,
                f"--rate={rate_pct_to_edge(rate_pct)}",
                "--text", text,
                "--write-media", out_path,
            ]
            for attempt in range(2):
                with self.lock:
                    if self.stopping or gen != self.speed_gen:
                        _unlink_quiet(out_path)
                        return None, "cancelled"
                try:
                    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    with self.lock:
                        self.synth_proc = proc
                    rc = proc.wait(timeout=25)
                    with self.lock:
                        if self.synth_proc is proc:
                            self.synth_proc = None
                    if rc == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
                        with self.lock:
                            self.consecutive_net_fails = 0
                        return out_path, f"edge-tts ({voice})"
                    _unlink_quiet(out_path)
                except Exception:
                    _unlink_quiet(out_path)
                    with self.lock:
                        if self.synth_proc is not None:
                            try:
                                self.synth_proc.terminate()
                            except OSError:
                                pass
                            self.synth_proc = None
                if attempt == 0:
                    time.sleep(0.45)

            # Confirm whether network dropped mid-session
            if not check_online():
                with self.lock:
                    self.online = False
                    self.consecutive_net_fails += 1
            else:
                with self.lock:
                    self.consecutive_net_fails = 0

        # Amharic is online-only
        if self.lang == "am":
            return None, "offline-notice" if not self.online else "error"

        # English offline fallback: Piper ryan-medium
        if os.path.isfile(PIPER_BIN) and os.path.isfile(PIPER_MODEL):
            out_path = os.path.join(SESSION_DIR, f"chunk_{idx}_{gen}.wav")
            scale = str(rate_pct_to_piper_scale(rate_pct))
            cmd = [
                PIPER_BIN,
                "--model", PIPER_MODEL,
                "--length-scale", scale,
                "--output_file", out_path,
            ]
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                with self.lock:
                    self.synth_proc = proc
                proc.communicate(input=text.encode("utf-8"), timeout=30)
                with self.lock:
                    if self.synth_proc is proc:
                        self.synth_proc = None
                if proc.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
                    return out_path, "piper (en_US-ryan)"
                _unlink_quiet(out_path)
            except Exception:
                _unlink_quiet(out_path)
                with self.lock:
                    self.synth_proc = None

        return None, "error"

    def _prefetch_loop(self):
        while True:
            with self.cond:
                while not self.stopping:
                    self._prune_old_cache_locked()
                    # Choose next chunk in [index, min(total-1, index+MAX_PREFETCH)] not yet cached
                    target = None
                    end = min(self.total, self.index + MAX_PREFETCH + 1)
                    for i in range(max(0, self.index), end):
                        item = self.cache.get(i)
                        if not item or item["gen"] != self.speed_gen:
                            target = i
                            break
                    # Enforce at most MAX_PREFETCH+1 files total (current + 2 ahead)
                    if target is not None and len(self.cache) <= MAX_PREFETCH:
                        gen = self.speed_gen
                        rate_pct = self.rate_pct
                        text = self.chunks[target]
                        break
                    self.cond.wait(timeout=0.2)
                if self.stopping:
                    return

            path, engine_used = self._synthesize_chunk(target, text, rate_pct, gen)

            with self.cond:
                if self.stopping or gen != self.speed_gen or target < self.index or target > self.index + MAX_PREFETCH:
                    _unlink_quiet(path)
                elif path is None:
                    if engine_used == "cancelled":
                        continue
                    if engine_used == "offline-notice":
                        self.active_engine = "offline-notice"
                        if self.lang == "am" and self.consecutive_net_fails >= 3:
                            notify("⚠️ Lost connection — Amharic reading stopped", 3000)
                            self.stopping = True
                            self.status = "stopped"
                            self.cond.notify_all()
                            return
                        # Re-check connectivity briefly before giving up on this chunk
                        if self.lang == "am" and not self.online:
                            self.cond.wait(timeout=0.5)
                            if check_online():
                                self.online = True
                                self.consecutive_net_fails = 0
                                continue
                            retries = self.synth_retries.get(target, 0) + 1
                            self.synth_retries[target] = retries
                            if retries < 2:
                                continue
                            if target == self.index:
                                notify(f"⚠️ Skipped chunk {target + 1}/{self.total} (offline)", 2200)
                                self.index += 1
                                self._write_state()
                                self.cond.notify_all()
                            continue
                    # Transient synth error: retry briefly, then skip chunk cleanly
                    retries = self.synth_retries.get(target, 0) + 1
                    self.synth_retries[target] = retries
                    if retries >= 2:
                        if target == self.index:
                            notify(f"⚠️ Skipped chunk {target + 1}/{self.total} (TTS error)", 2200)
                            self.index += 1
                            self._write_state()
                            self.cond.notify_all()
                        else:
                            # Mark as skipped sentinel so we don't spin forever
                            self.cache[target] = {"path": "", "gen": gen, "engine": "skipped"}
                            self.cond.notify_all()
                    else:
                        self.cond.wait(timeout=0.45)
                else:
                    self.synth_retries.pop(target, None)
                    old = self.cache.pop(target, None)
                    if old:
                        _unlink_quiet(old["path"])
                    self.cache[target] = {"path": path, "gen": gen, "engine": engine_used}
                    self.active_engine = engine_used
                    self._write_state()
                    self.cond.notify_all()

    def _play_file(self, path: str, expected_skip: int):
        if self.no_audio:
            deadline = time.time() + 0.35
            while time.time() < deadline:
                with self.lock:
                    if self.stopping or self.status == "paused" or self.skip_token != expected_skip:
                        return False
                time.sleep(0.03)
            return True

        cmd = _find_playback_cmd(path)
        if not cmd:
            return False

        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            return False

        with self.lock:
            if self.stopping or self.status == "paused" or self.skip_token != expected_skip:
                try:
                    proc.terminate()
                except OSError:
                    pass
                return False
            self.player_proc = proc

        rc = proc.wait()
        with self.lock:
            if self.player_proc is proc:
                self.player_proc = None
            interrupted = self.stopping or self.status == "paused" or self.skip_token != expected_skip
        return (rc == 0) and not interrupted

    def handle_command(self, raw_cmd: str) -> dict:
        cmd = (raw_cmd or "").strip().lower()
        with self.cond:
            if cmd == "stop":
                self.stopping = True
                self.status = "stopped"
                self.skip_token += 1
                self._kill_player()
                self._kill_synth()
                self.cond.notify_all()
                return self._write_state()

            elif cmd == "toggle":
                if self.status == "playing":
                    self.status = "paused"
                    self.skip_token += 1
                    self._kill_player()
                else:
                    self.status = "playing"
                self.cond.notify_all()
                return self._write_state()

            elif cmd == "pause":
                self.status = "paused"
                self.skip_token += 1
                self._kill_player()
                self.cond.notify_all()
                return self._write_state()

            elif cmd == "resume":
                self.status = "playing"
                self.cond.notify_all()
                return self._write_state()

            elif cmd == "next":
                if self.index < self.total - 1:
                    self.index += 1
                self.skip_token += 1
                self._kill_player()
                self._prune_old_cache_locked()
                self.cond.notify_all()
                return self._write_state()

            elif cmd == "prev":
                if self.index > 0:
                    self.index -= 1
                self.skip_token += 1
                self._kill_player()
                self._prune_old_cache_locked()
                self.cond.notify_all()
                return self._write_state()

            elif cmd in ("faster", "speed-up"):
                new_rate = min(MAX_RATE_PCT, self.rate_pct + RATE_STEP)
                if new_rate != self.rate_pct:
                    self.rate_pct = new_rate
                    self.speed_gen += 1
                    keep = self.index if self.player_proc is not None else None
                    self._invalidate_cache_locked(keep_idx=keep)
                    self._kill_synth()
                    save_rate(self.rate_pct)
                self.cond.notify_all()
                return self._write_state()

            elif cmd in ("slower", "speed-down"):
                new_rate = max(MIN_RATE_PCT, self.rate_pct - RATE_STEP)
                if new_rate != self.rate_pct:
                    self.rate_pct = new_rate
                    self.speed_gen += 1
                    keep = self.index if self.player_proc is not None else None
                    self._invalidate_cache_locked(keep_idx=keep)
                    self._kill_synth()
                    save_rate(self.rate_pct)
                self.cond.notify_all()
                return self._write_state()

            elif cmd == "status":
                return self._write_state()

            elif cmd.startswith("mode"):
                parts = cmd.split()
                target_mode = parts[1] if len(parts) > 1 else "cycle"
                if target_mode == "cycle":
                    new_mode = mode_manager.cycle_mode()
                elif target_mode in mode_manager.MODES:
                    new_mode = mode_manager.set_mode(target_mode)
                else:
                    return {"error": f"invalid mode: {target_mode}"}
                if new_mode != self.mode:
                    self.mode = new_mode
                    self.speed_gen += 1
                    self.active_engine = self._pick_engine()
                    self.api_warned = False
                    keep = self.index if self.player_proc is not None else None
                    self._invalidate_cache_locked(keep_idx=keep)
                    self._kill_synth()
                    notify(f"Mode: {mode_manager.mode_label(new_mode)}", 1200)
                self.cond.notify_all()
                return self._write_state()

            else:
                return {"error": f"unknown command: {cmd}"}

    def _ctl_server(self):
        _unlink_quiet(SOCK_PATH)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(SOCK_PATH)
        os.chmod(SOCK_PATH, 0o600)
        srv.listen(8)
        srv.settimeout(0.25)
        try:
            while True:
                with self.lock:
                    if self.stopping:
                        break
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    try:
                        data = conn.recv(256).decode("utf-8", errors="replace").strip()
                        resp = self.handle_command(data)
                        conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                    except Exception:
                        pass
        finally:
            srv.close()
            _unlink_quiet(SOCK_PATH)

    def run(self):
        if self.lang == "am" and self.mode == "local":
            notify("⚠️ Local mode does not support Amharic audio (switch to hybrid/api)", 3000)
            self.cleanup()
            return 0
        if self.lang == "am" and not self.online:
            notify("⚠️ Internet required for Amharic audio", 3000)
            self.cleanup()
            return 0

        if self.lang == "am":
            notify("🔊 Reading (Amharic HD)...", 1800)
        elif self.online:
            notify("🔊 Reading (English HD Brian)...", 1800)
        else:
            notify("🔊 Reading (Offline Piper Ryan)...", 1800)

        ctl_thread = threading.Thread(target=self._ctl_server, daemon=True)
        ctl_thread.start()

        pf_thread = threading.Thread(target=self._prefetch_loop, daemon=True)
        pf_thread.start()

        try:
            while True:
                with self.cond:
                    while not self.stopping and self.status == "paused":
                        self.cond.wait(timeout=0.2)
                    if self.stopping or self.index >= self.total:
                        break
                    cur_idx = self.index
                    cur_skip = self.skip_token
                    item = self.cache.get(cur_idx)
                    if not item:
                        self.cond.wait(timeout=0.2)
                        continue
                    audio_path = item["path"]
                    self.active_engine = item["engine"]
                    if not audio_path and item["engine"] == "skipped":
                        self.cache.pop(cur_idx, None)
                        notify(f"⚠️ Skipped chunk {cur_idx + 1}/{self.total} (TTS error)", 2200)
                        self.index += 1
                        self._write_state()
                        self.cond.notify_all()
                        continue
                    self._write_state()

                completed = self._play_file(audio_path, cur_skip)

                with self.cond:
                    interrupted = self.stopping or self.status == "paused" or self.skip_token != cur_skip
                    # Delete chunk audio immediately after playback finishes or fails un-interrupted
                    if completed or not interrupted or self.stopping or self.index != cur_idx:
                        popped = self.cache.pop(cur_idx, None)
                        if popped:
                            _unlink_quiet(popped["path"])
                        else:
                            _unlink_quiet(audio_path)

                    if self.stopping:
                        break
                    if completed and not interrupted:
                        self.play_retries.pop(cur_idx, None)
                        self.index += 1
                        self._prune_old_cache_locked()
                        self._write_state()
                        self.cond.notify_all()
                    elif not interrupted:
                        # Player error on a bad/corrupted file: re-synth once, then skip cleanly
                        tries = self.play_retries.get(cur_idx, 0) + 1
                        self.play_retries[cur_idx] = tries
                        if tries >= 2:
                            notify(f"⚠️ Skipped chunk {cur_idx + 1}/{self.total} (playback error)", 2200)
                            self.index += 1
                            self._prune_old_cache_locked()
                            self._write_state()
                        self.cond.notify_all()
        finally:
            self.cleanup()
        return 0

    def cleanup(self):
        with self.cond:
            self.stopping = True
            self.status = "stopped"
            self._kill_player()
            self._kill_synth()
            self._invalidate_cache_locked()
            self.cond.notify_all()
        self._clean_stale_audio()
        _unlink_quiet(SOCK_PATH)
        _unlink_quiet(CHUNKS_FILE)
        _unlink_quiet(STATE_FILE)


def main():
    ap = argparse.ArgumentParser(description="Smart Read chunked streaming engine")
    ap.add_argument("--chunks-file", required=True, help="JSON list of chunks")
    ap.add_argument("--lang", default="en", choices=["en", "am"])
    ap.add_argument("--source", default="selection")
    ap.add_argument("--mode", default=None, choices=list(mode_manager.MODES))
    ap.add_argument("--rate", type=int, default=None)
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--no-audio", action="store_true")
    args = ap.parse_args()

    with open(args.chunks_file, "r", encoding="utf-8") as f:
        chunks = json.load(f)
    if args.chunks_file.startswith(SESSION_DIR + "/input_"):
        _unlink_quiet(args.chunks_file)
    if not chunks:
        return 0

    online = False if args.offline else check_online()
    default_rate = 10 if args.lang == "am" else 0
    rate_pct = args.rate if args.rate is not None else load_saved_rate(default_rate)

    engine = SmartReadEngine(
        chunks=chunks,
        lang=args.lang,
        online=online,
        rate_pct=rate_pct,
        source=args.source,
        mode=args.mode or mode_manager.get_mode(),
        no_audio=args.no_audio,
    )

    def _sig_handler(_sig, _frame):
        engine.handle_command("stop")

    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)

    return engine.run()


if __name__ == "__main__":
    sys.exit(main())
