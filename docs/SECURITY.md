# Security Model & Threat Notes

`linux-reader-writer` is designed to be minimal, transparent, and local-first on Ubuntu Wayland (GNOME).

## 1. Execution Modes & Network Scope
- **`local`**: Strictly offline (Piper TTS + `faster-whisper` STT). No audio or text leaves the machine. (Amharic requires online STT/TTS and displays a notice.)
- **`hybrid`** *(default)*: Online-first (`edge-tts` / Google STT) with automatic offline English fallback.
- **`api`** *(BYOK)*: Sends text chunks / microphone audio only to your configured OpenAI/Groq-compatible HTTPS endpoint (`https://` required; plaintext `http://` is permitted strictly for loopback `127.0.0.1` / `localhost` / `::1`).

## 2. BYOK API Key Handling
- Keys are **never** hardcoded, never written to logs, never returned in error strings, and never passed as CLI arguments (which would be visible in `ps`/`/proc`).
- Keys are loaded strictly from:
  1. Environment variables: `LRW_API_KEY`, `GROQ_API_KEY`, `OPENAI_API_KEY`
  2. An optional user-owned file at `$LRW_API_KEY_FILE` or `~/.config/linux-reader-writer/api_key`.
- Key files **must** be owned by the current UID, must not be symlinks, and must have mode `0600` (or stricter). Group/world-readable files are refused.

## 3. Permissions & `/dev/uinput` Key-Injection Scope
- Auto-pasting dictated text on Wayland requires synthesizing `Ctrl+V` (or `Ctrl+Shift+V` for terminals).
- [`config/80-uinput-reader-writer.rules`](../config/80-uinput-reader-writer.rules) grants access only to the `input` group and active local seats (`TAG+="uaccess"`, `MODE="0660"`).
- **Threat note:** Any process running as a user in the `input` group can inject synthetic keystrokes across all desktop windows. Only add trusted desktop user accounts. If you do not want auto-paste, omit the udev rule and paste manually from the clipboard.

## 4. Runtime Directory, Sockets & Temporary Files
- All runtime artifacts (session state, prefetched audio chunks, control socket, PID files, pause flag, mode file, and browser page snapshot) live inside a **per-user `0700` directory**: `$XDG_RUNTIME_DIR/linux-reader-writer` (fallback: `/tmp/linux-reader-writer-<uid>` verified non-symlink, owned by current UID, mode `0700`).
- All runtime files and the Unix control socket (`ctl.sock`) are created with mode `0600` (owner-only). Atomic writes via `tempfile.mkstemp` + `os.replace` prevent symlink-following and partial-write races.
- Audio chunks are deleted immediately after playback. On stop/exit, session state, chunks, and sockets are removed.

## 5. Subprocess & Input Hardening
- Zero `shell=True` calls anywhere in the codebase; all subprocesses pass explicit argument lists.
- `pdftotext` is invoked with `--` before the file path so filenames beginning with `-` cannot be interpreted as CLI flags.
- Local `--file` reads verify regular files (`stat.S_ISREG`), reject symlinks, and enforce size caps (`5 MB` HTML/text, `50 MB` PDF).
- Companion HTTP fetches reject non-loopback hosts and cap response sizes at `2 MB`.

## 6. Browser Extension & Native Host
- Zero background polling and zero always-on HTTP servers.
- Uses `activeTab`, `scripting`, and `nativeMessaging` only when clicked or triggered via `Alt+Shift+R`.
- `bin/smart-read-native-host` enforces:
  - `2 MB` max message size (rejects empty/oversized frames).
  - Strict action allowlist (`save`, `save_and_read`).
  - URL scheme allowlist (`http`, `https`, `file`).
  - Field length truncation (`html` ≤ 500k, `text` ≤ 300k, `anchor` ≤ 20k chars).
  - Atomic `0600` snapshot writes into the private per-user runtime directory.
- To restrict which browser extension ID may launch the native host, set `"allowed_origins"` explicitly in your browser's `NativeMessagingHosts/com.linux_reader_writer.smart_read.json` manifest.

## 7. Wayland Window Placement & Stacking Limits
- The floating GTK 3 controls (`smart-dictate-pill`, `smart-read-bar`) request bottom-center placement, `set_keep_above(True)`, `stick()`, `skip_taskbar`, `skip_pager`, and non-focus-stealing hints without elevated privileges or compositor injection.
- Under GNOME Shell on Wayland, the compositor enforces security/focus policy and may override client `window.move()` positioning or global `keep-above` stacking over shell surfaces or fullscreen apps. Users needing strict global pinning can opt into a GNOME Shell extension rather than disabling Wayland isolation.
