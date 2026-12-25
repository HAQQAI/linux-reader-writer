#!/usr/bin/env python3
"""
Wayland uinput Keystroke Auto-Paste Injector

1. Releases any physically/logically held modifiers (Super, Alt, Shift, Ctrl).
2. Sends Ctrl+V (or Ctrl+Shift+V / Shift+Insert).
3. Uses running ydotoold daemon if present for zero-latency injection;
   otherwise creates a direct /dev/uinput virtual keyboard with pre-paste delay.
"""
import os
import sys
import time
import fcntl
import struct
import subprocess

# Linux input event constants
UI_SET_EVBIT   = 0x40045564
UI_SET_KEYBIT  = 0x40045565
UI_DEV_CREATE  = 0x5501
UI_DEV_DESTROY = 0x5502
UI_DEV_SETUP   = 0x405c5503

EV_SYN = 0
EV_KEY = 1
SYN_REPORT = 0

# Keycodes
KEY_LEFTCTRL   = 29
KEY_RIGHTCTRL  = 97
KEY_LEFTSHIFT  = 42
KEY_RIGHTSHIFT = 54
KEY_LEFTALT    = 56
KEY_RIGHTALT   = 100
KEY_LEFTMETA   = 125
KEY_RIGHTMETA  = 126
KEY_V          = 47
KEY_INSERT     = 110
BUS_USB        = 3

ALL_MODIFIERS = [
    KEY_LEFTMETA, KEY_RIGHTMETA,
    KEY_LEFTALT, KEY_RIGHTALT,
    KEY_LEFTSHIFT, KEY_RIGHTSHIFT,
    KEY_LEFTCTRL, KEY_RIGHTCTRL
]

def emit(fd, ev_type, code, val):
    now = time.time()
    sec = int(now)
    usec = int((now - sec) * 1_000_000)
    data = struct.pack("qqHHi", sec, usec, ev_type, code, val)
    os.write(fd, data)

def paste_via_ydotool(mode="ctrl-v"):
    socket_path = f"/run/user/{os.getuid()}/.ydotool_socket"
    if not (os.path.exists(socket_path) or os.environ.get("YDOTOOL_SOCKET")):
        return False

    # Build sequence: release all modifiers first
    release_mods = " ".join(f"{k}:0" for k in ALL_MODIFIERS)
    
    if mode in ("ctrl-shift-v", "terminal"):
        key_seq = f"{release_mods} 29:1 42:1 47:1 47:0 42:0 29:0"
    elif mode == "shift-insert":
        key_seq = f"{release_mods} 42:1 110:1 110:0 42:0"
    else:  # standard ctrl-v
        key_seq = f"{release_mods} 29:1 47:1 47:0 29:0"

    try:
        res = subprocess.run(
            ["ydotool", "key", "-d", "15", *key_seq.split()],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2
        )
        return res.returncode == 0
    except Exception:
        return False

def paste_via_uinput(mode="ctrl-v"):
    if not os.path.exists("/dev/uinput"):
        return False
    try:
        fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
    except Exception:
        return False

    try:
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
        for k in ALL_MODIFIERS + [KEY_V, KEY_INSERT]:
            fcntl.ioctl(fd, UI_SET_KEYBIT, k)

        name = b"WaylandVoiceAutoPaste\x00"
        name_padded = name + b"\x00" * (80 - len(name))
        setup_data = struct.pack("HHHH80sI", BUS_USB, 0x1234, 0x5678, 1, name_padded, 0)
        try:
            fcntl.ioctl(fd, UI_DEV_SETUP, setup_data)
        except OSError:
            uinput_user_dev = name_padded + struct.pack("HHHH", BUS_USB, 0x1234, 0x5678, 1) + b"\x00" * (1116 - 88)
            os.write(fd, uinput_user_dev)

        fcntl.ioctl(fd, UI_DEV_CREATE)
        # Pre-paste delay so Wayland compositor / libinput binds the device
        time.sleep(0.25)

        # 1. Release any lingering modifiers
        for m in ALL_MODIFIERS:
            emit(fd, EV_KEY, m, 0)
        emit(fd, EV_SYN, SYN_REPORT, 0)
        time.sleep(0.02)

        # 2. Press paste keys
        if mode in ("ctrl-shift-v", "terminal"):
            emit(fd, EV_KEY, KEY_LEFTCTRL, 1)
            emit(fd, EV_KEY, KEY_LEFTSHIFT, 1)
            emit(fd, EV_SYN, SYN_REPORT, 0)
            time.sleep(0.03)

            emit(fd, EV_KEY, KEY_V, 1)
            emit(fd, EV_SYN, SYN_REPORT, 0)
            time.sleep(0.04)

            emit(fd, EV_KEY, KEY_V, 0)
            emit(fd, EV_KEY, KEY_LEFTSHIFT, 0)
            emit(fd, EV_KEY, KEY_LEFTCTRL, 0)
            emit(fd, EV_SYN, SYN_REPORT, 0)
        elif mode == "shift-insert":
            emit(fd, EV_KEY, KEY_LEFTSHIFT, 1)
            emit(fd, EV_KEY, KEY_INSERT, 1)
            emit(fd, EV_SYN, SYN_REPORT, 0)
            time.sleep(0.04)
            emit(fd, EV_KEY, KEY_INSERT, 0)
            emit(fd, EV_KEY, KEY_LEFTSHIFT, 0)
            emit(fd, EV_SYN, SYN_REPORT, 0)
        else: # default Ctrl+V
            emit(fd, EV_KEY, KEY_LEFTCTRL, 1)
            emit(fd, EV_SYN, SYN_REPORT, 0)
            time.sleep(0.03)

            emit(fd, EV_KEY, KEY_V, 1)
            emit(fd, EV_SYN, SYN_REPORT, 0)
            time.sleep(0.04)

            emit(fd, EV_KEY, KEY_V, 0)
            emit(fd, EV_KEY, KEY_LEFTCTRL, 0)
            emit(fd, EV_SYN, SYN_REPORT, 0)

        time.sleep(0.05)
        fcntl.ioctl(fd, UI_DEV_DESTROY)
        os.close(fd)
        return True
    except Exception:
        try:
            os.close(fd)
        except Exception:
            pass
        return False

if __name__ == "__main__":
    mode = "ctrl-v"
    for arg in sys.argv[1:]:
        if arg in ("--terminal", "--ctrl-shift-v", "-t"):
            mode = "ctrl-shift-v"
        elif arg in ("--shift-insert", "-si"):
            mode = "shift-insert"

    # Try ydotool first (instant, running daemon)
    success = paste_via_ydotool(mode)
    if not success:
        success = paste_via_uinput(mode)

    sys.exit(0 if success else 1)
