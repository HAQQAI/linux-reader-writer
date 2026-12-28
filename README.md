# linux-reader-writer

**Lightweight Ubuntu Wayland (GNOME) voice typing (STT) and anchor-to-end screen reader (TTS) for English and Amharic (`አማርኛ`).**

- **~192 KB repo** • **Zero PyTorch** • **Zero always-on daemons** • **Zero idle RAM** • **MIT Licensed**
- Built with Python standard library + system **GTK 3** (`PyGObject` CSS overlays — no Electron, no web UI).
- Supports **English + Amharic** (`[\u1200-\u137F]`), **anchor-to-end reading**, **HTML noise/sidebar stripping**, **rolling audio cleanup**, and a live **`local` / `hybrid` / `api` (BYOK)** mode switch.

---

## Included in Repo vs. Configured Separately

| Included in This Repo (192 KB) | Downloaded / Configured Separately |
|---|---|
| `bin/`: `smart-read`, `smart-read-ctl`, `smart-read-bar`, `smart-read-native-host`, `smart-dictate`, `smart-dictate-pill` | Python voice venv (`~/.local/share/voice-env`, via `uv`) |
| `lib/`: extraction (`smart_read_extract.py`), streaming TTS (`smart_read_engine.py`), continuous STT (`live_dictate.py`), mode manager, BYOK API client, `/dev/uinput` auto-paste | `piper-tts` + English voice model (`en_US-ryan-medium.onnx`, ~63 MB) |
| `extension/`: optional Manifest V3 browser companion (`manifest.json`, `background.js`) | `faster-whisper` (`base.en`), `edge-tts`, `SpeechRecognition`, `pyaudio` |
| `config/`: `config.example.json`, `80-uinput-reader-writer.rules`, `install-shortcuts.sh.example` | System packages: `wl-clipboard`, `poppler-utils` (`pdftotext`), `ydotool` / `/dev/uinput`, `mpg123`, `alsa-utils`, `libnotify-bin` |
| `docs/SECURITY.md`, `LICENSE` | **WhisperFlow is NOT bundled.** |

---

## Capabilities & Modes

| Feature | `local` (Offline) | `hybrid` *(default)* | `api` (BYOK) |
|---|---|---|---|
| **English TTS (`smart-read`)** | Piper (`en_US-ryan-medium`) | `edge-tts` (`en-US-BrianNeural`) → Piper fallback | OpenAI-compatible `/audio/speech` |
| **Amharic TTS (`smart-read`)** | Clean offline notice (exits `0`) | `edge-tts` (`am-ET-AmehaNeural`, online-only) | OpenAI-compatible `/audio/speech` |
| **English STT (`smart-dictate`)** | `faster-whisper` (`base.en`) | Google STT → `faster-whisper` fallback | OpenAI/Groq-compatible `/audio/transcriptions` |
| **Amharic STT (`smart-dictate`)** | Clean offline notice | Google STT (`am-ET`, online-only) | OpenAI/Groq-compatible `/audio/transcriptions` |

### Highlights
- **Anchor-to-End Reading (`smart-read`)**: Uses your Wayland selection (`wl-paste -p`, fallback `wl-paste`) as an anchor, strips `<nav>`, `<aside>`, `<footer>`, `<header>`, ads, cookie banners, and sidebars via pure-Python `HTMLParser`, and slices downward from the anchor. Falls back directly to selected text if unmatched.
- **Chunked Streaming + Rolling Cleanup**: Splits text into ~250–350 char chunks on English (`.`, `?`, `!`) and Ethiopic (`።`, `፡`, `?`, `!`, `፤`) boundaries, prefetches at most 2 chunks into a private `0700` runtime directory, and deletes each chunk immediately after playback.
- **On-Demand Floating Overlays**: Draggable GTK 3 capsules (`smart-read-bar`, `smart-dictate-pill`) launched only while active and exiting automatically when idle.
- **Wayland Auto-Paste (`uinput_paste.py`)**: Releases held modifiers and sends `Ctrl+V` (or `Ctrl+Shift+V` for terminals) via `ydotoold` if running or direct `/dev/uinput`.
- **BYOK Key Handling (`api` mode)**: Keys are never hardcoded, logged, or passed on the CLI. Provide via `LRW_API_KEY`, `GROQ_API_KEY`, `OPENAI_API_KEY`, or a user-owned `0600` file at `$LRW_API_KEY_FILE` (default `~/.config/linux-reader-writer/api_key`).

---

## Quickstart (Ubuntu / Debian Wayland)

### 1. System Packages
```bash
sudo apt update
sudo apt install -y \
  python3-gi gir1.2-gtk-3.0 \
  wl-clipboard poppler-utils mpg123 alsa-utils libnotify-bin \
  portaudio19-dev ydotool
```

### 2. Install Scripts & Libraries
```bash
mkdir -p ~/.local/bin ~/.local/lib
cp bin/* ~/.local/bin/
cp lib/*.py ~/.local/lib/
chmod +x ~/.local/bin/smart-* ~/.local/lib/*.py
```

### 3. Lightweight Voice Environment (with `uv`, no PyTorch)
```bash
uv venv --python 3.11 ~/.local/share/voice-env
uv pip install --python ~/.local/share/voice-env/bin/python \
  edge-tts piper-tts SpeechRecognition pyaudio faster-whisper
```

### 4. Local Offline Models (Optional for `local` / fallback)
```bash
mkdir -p ~/.local/share/piper-voices ~/.local/share/whisper-models

# Piper English voice (en_US-ryan-medium, ~63 MB)
curl -L -o ~/.local/share/piper-voices/en_US-ryan-medium.onnx \
  https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/ryan/medium/en_US-ryan-medium.onnx
curl -L -o ~/.local/share/piper-voices/en_US-ryan-medium.onnx.json \
  https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/ryan/medium/en_US-ryan-medium.onnx.json
```
> `faster-whisper` (`base.en`) downloads automatically on first offline use or can be placed under `~/.local/share/whisper-models/base.en`.

### 5. Optional `/dev/uinput` Rule (Hands-Free Auto-Paste)
```bash
sudo cp config/80-uinput-reader-writer.rules /etc/udev/rules.d/
sudo usermod -aG input "$USER"
sudo udevadm control --reload-rules && sudo udevadm trigger /dev/uinput
# Re-log in once for the `input` group membership to take effect.
```

### 6. GNOME Keyboard Shortcuts
Review and adapt [`config/install-shortcuts.sh.example`](config/install-shortcuts.sh.example):
- `<Super>h` → `~/.local/bin/smart-dictate` (English dictation toggle)
- `<Super><Alt>h` → `~/.local/bin/smart-dictate --am` (Amharic dictation toggle)
- `<Super><Alt>r` → `~/.local/bin/smart-read` (Anchor-to-end reader toggle)
- `<Control><Shift>m` *(optional)* → `~/.local/bin/smart-read-ctl mode cycle`

### 7. Optional Browser Companion Extension (Zero Idle RAM)
Load `extension/` as an unpacked Manifest V3 extension in Chrome/Chromium/Brave (`Alt+Shift+R` sends cleaned active-tab DOM + selection to `bin/smart-read-native-host`), then register `NativeMessagingHosts/com.linux_reader_writer.smart_read.json` with your extension's `"allowed_origins"`.

---

## CLI Usage

```bash
smart-read                          # Toggle read from selection / clipboard
smart-read --file article.html      # Read local HTML, PDF, or TXT from anchor
smart-read --file paper.pdf --anchor "Introduction"
smart-read --speed-up               # Live +10% speed (updates edge-tts & Piper)
smart-read --speed-down             # Live -10% speed
smart-read --mode local             # Start in local / hybrid / api mode
smart-read-ctl toggle|prev|next|slower|faster|stop|status [--json]
smart-read-ctl mode local|hybrid|api|cycle [--json]
smart-dictate                       # Toggle continuous English dictation
smart-dictate --am                  # Toggle continuous Amharic dictation

# Optional: route floating overlays through XWayland for bottom-center workarea placement
LRW_GDK_BACKEND=x11 smart-read
LRW_GDK_BACKEND=x11 smart-dictate
```

---

## Known Platform Limits

- **GNOME Wayland overlay placement & stacking:**
  - Native GNOME Wayland ignores client `move()` and `keep_above` requests for floating windows (`get_position()` remains `(0, 0)`).
  - Setting `LRW_GDK_BACKEND=x11` (valid values: `x11` | `wayland`; unset by default) routes `smart-read-bar` and `smart-dictate-pill` through XWayland where workarea-aware bottom-center placement works.
  - A small GNOME Shell extension is the only Wayland-native way to force exact bottom-center pinning and global stacking over shell UI or fullscreen apps.
- **Embedded browser PDF viewers:**
  - `chrome.scripting.executeScript` cannot access Chrome/Brave's built-in PDF viewer DOM (`extension/background.js` catches this cleanly). For PDFs, either select text and press `smart-read` (clipboard fallback) or pass the local file via `smart-read --file path/to/file.pdf`.
- **Brave Snap native-messaging confinement:**
  - Under Snap confinement, Brave may restrict executing host binaries outside allowed snap paths. If native messaging fails to launch `~/.local/bin/smart-read-native-host`, use a `.deb`/APT browser build or place the host wrapper in a snap-accessible path.
- **Offline Amharic & non-GNOME shortcuts:**
  - Amharic STT/TTS requires internet access (online-only in `hybrid`/`api`).
  - X11/non-GNOME desktop shortcut registration is not automated.

---

## For AI Agents (Install Spec)

- **Repository contents (192 KB):** Pure Python stdlib + GTK 3 scripts (`bin/`, `lib/`), optional Manifest V3 browser extension (`extension/`), example configs (`config/`), and security notes (`docs/SECURITY.md`).
- **Not bundled (must be installed/downloaded separately):** Python voice venv (`~/.local/share/voice-env`), `piper-tts` + `en_US-ryan-medium.onnx`, `faster-whisper` (`base.en`), `edge-tts`, `wl-clipboard`, `ydotool`/uinput, `pdftotext`. **WhisperFlow is NOT bundled.**
- **Environment variables:**
  - `LRW_MODE` (`local` | `hybrid` | `api`)
  - `LRW_GDK_BACKEND` (`x11` | `wayland`, optional; default unset)
  - `LRW_API_KEY`, `GROQ_API_KEY`, `OPENAI_API_KEY` (BYOK, never hardcoded or logged)
  - `LRW_API_KEY_FILE` (optional user-owned `0600` file; default `~/.config/linux-reader-writer/api_key`)
  - `LRW_TTS_BASE_URL`, `LRW_TTS_MODEL`, `LRW_TTS_VOICE`
  - `LRW_STT_BASE_URL`, `LRW_STT_MODEL`
  - `LRW_COMPANION_URL` (loopback `http://` only)
- **Config file (optional, non-secret defaults):** `~/.config/linux-reader-writer/config.json` (see [`config/config.example.json`](config/config.example.json)).
- **Runtime dir:** `$XDG_RUNTIME_DIR/linux-reader-writer` (`0700`; fallback `/tmp/linux-reader-writer-<uid>` verified non-symlink and `0700`).
- **Non-goals:** No PyTorch, no GPU requirement, no Electron/web UI, no background daemon.

---

## Security

See [`docs/SECURITY.md`](docs/SECURITY.md) for the full threat model, per-user `0700` runtime isolation, BYOK HTTPS/key-file rules, native host size/scheme limits, `/dev/uinput` key-injection notes, and Wayland stacking limits.

## License

[MIT](LICENSE)
