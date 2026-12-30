r"""
Remote Mouse server (Windows).

  python server.py     console mode: logs to this window, Ctrl+C stops it.
  pythonw server.py    background mode: no window, a tray icon to quit from
                       (needs: pip install pystray pillow), and logging to
                       %LOCALAPPDATA%\RemoteMouse\server.log

Run install_autostart.py once to start background mode at every login.
"""

import sys
import os
import socket
import ctypes
import ctypes.wintypes
import atexit
import hmac
import hashlib
import json
import re
import subprocess
import threading
import time

from zeroconf import Zeroconf, ServiceInfo

HOST = "0.0.0.0"
PORT = 5000
SERVICE_TYPE = "_remotemouse._tcp.local."
SERVICE_NAME = "RemoteMouse._remotemouse._tcp.local."

# Shared pairing secret. A connecting phone has to prove it knows this
# value (via the challenge-response handshake below) before any mouse/
# keyboard command is accepted from it - otherwise anyone on the same
# network who finds this service can control the PC.
#
# CHANGE THIS, then put the exact same string (case-sensitive) in the
# pairingSecret constant near the top of MainActivity.kt. The two
# sides just need to match - there's no registration step.
#
# Note on what this does and doesn't protect: it stops someone from
# connecting and sending commands without knowing the secret, and the
# secret itself is never sent over the network (only proof you know
# it, which changes every connection). It does NOT encrypt the mouse/
# keyboard traffic itself - someone already capturing packets on the
# network could still see what's sent. That would need TLS, which
# isn't set up here.
SHARED_SECRET = b"change-this-to-your-own-secret"

APP_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
    "RemoteMouse",
)

# Set in main() when running without a console (pythonw).
LOG_PATH = None

# The command layer's list of things the phone is allowed to trigger.
COMMANDS_PATH = os.path.join(APP_DIR, "commands.json")


# ======================================================================
# Announcing the server on the network (mDNS)
# ======================================================================
#
# This used to run once at startup. For a server that's meant to stay
# on, that isn't enough: at login the PC may not have Wi-Fi yet (the old
# code would just crash), and the PC's IP can change later (different
# network, DHCP renewal, wake from sleep). So a background loop keeps
# checking the local IP and re-announces whenever it changes.

ANNOUNCE_CHECK_SECONDS = 10

_zc = None
_service_info = None
_announced_ip = None
_announce_thread = None
_stop = threading.Event()


def get_local_ip():
    """The local IPv4 address used for outbound traffic, or None when
    there's no network right now."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def _unannounce():
    global _zc, _service_info

    if _zc is not None:
        try:
            if _service_info is not None:
                _zc.unregister_service(_service_info)
        except Exception as e:
            print("Un-announce failed:", e)

        try:
            _zc.close()
        except Exception as e:
            print("Zeroconf close failed:", e)

    _zc = None
    _service_info = None


def _announce(ip):
    global _zc, _service_info

    _zc = Zeroconf()

    _service_info = ServiceInfo(
        SERVICE_TYPE,
        SERVICE_NAME,
        addresses=[socket.inet_aton(ip)],
        port=PORT,
        properties={
            "version": "1",
            "name": "Remote Mouse"
        }
    )

    _zc.register_service(_service_info)


def announce_loop():
    global _announced_ip

    while not _stop.is_set():
        ip = get_local_ip()

        if ip != _announced_ip:
            _unannounce()
            _announced_ip = None

            if ip is None:
                print("Network went away - announcement withdrawn")
            else:
                try:
                    _announce(ip)
                    _announced_ip = ip
                    print(f"RemoteMouse announced at {ip}:{PORT}")
                except Exception as e:
                    # Leave _announced_ip as None so the next pass retries.
                    print("Announcing failed, will retry:", e)
                    _unannounce()

        _stop.wait(ANNOUNCE_CHECK_SECONDS)

    _unannounce()


user32 = ctypes.windll.user32

# VkKeyScanW answers "which key (and which Shift/Ctrl/Alt state) types this
# character on the PC's current keyboard layout?". It returns a SHORT, so say
# so - the default (int) would pick up unrelated bits above the low 16.
user32.VkKeyScanW.argtypes = [ctypes.c_wchar]
user32.VkKeyScanW.restype = ctypes.c_short

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800

VK_BACK = 0x08
VK_RETURN = 0x0D
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
INPUT_KEYBOARD = 1

# One-shot keys from the special-keys panel. These go through
# keybd_event with a real virtual-key code, so - unlike TYPE, which
# injects Unicode characters - they correctly combine with a modifier
# that's currently held down via KEYDOWN below (e.g. CTRL held + TAB
# pressed here reads as Ctrl+Tab, not just Tab).
SPECIAL_KEYS = {
    "ESC": 0x1B,
    "TAB": 0x09,
    "WIN": 0x5B,
    "UP": 0x26,
    "DOWN": 0x28,
    "LEFT": 0x25,
    "RIGHT": 0x27,
    "F1": 0x70, "F2": 0x71, "F3": 0x72, "F4": 0x73,
    "F5": 0x74, "F6": 0x75, "F7": 0x76, "F8": 0x77,
    "F9": 0x78, "F10": 0x79, "F11": 0x7A, "F12": 0x7B,
}

# Modifier keys the client can hold down (KEYDOWN) and later release
# (KEYUP) independently of any single keypress.
MODIFIER_KEYS = {
    "CTRL": 0x11,
    "ALT": 0x12,
    "SHIFT": 0x10,
}

# ctypes mirror of the Win32 INPUT/KEYBDINPUT structures, needed for
# SendInput. This is the standard boilerplate for it - a plain
# keybd_event() only understands virtual-key codes (fine for BACKSPACE/
# ENTER below, which are layout-independent keys), but it can't type
# arbitrary Unicode text. SendInput with KEYEVENTF_UNICODE can: it takes
# a UTF-16 code unit directly and lets Windows synthesize the keystroke,
# so no keyboard-layout/virtual-key mapping is needed for typed text.
PUL = ctypes.POINTER(ctypes.c_ulong)


class KeyBdInput(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", PUL),
    ]


class HardwareInput(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_ulong),
        ("wParamL", ctypes.c_short),
        ("wParamH", ctypes.c_ushort),
    ]


class MouseInput(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", PUL),
    ]


class InputUnion(ctypes.Union):
    _fields_ = [
        ("ki", KeyBdInput),
        ("mi", MouseInput),
        ("hi", HardwareInput),
    ]


class Input(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_ulong),
        ("union", InputUnion),
    ]


def move_mouse(dx, dy):
    # Relative move in a single syscall - no GetCursorPos round trip,
    # and no race window between reading the old position and writing
    # the new one.
    user32.mouse_event(MOUSEEVENTF_MOVE, dx, dy, 0, 0)


def click_mouse(button):
    user32.mouse_event(button, 0, 0, 0, 0)

    if button == MOUSEEVENTF_LEFTDOWN:
        user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)

    elif button == MOUSEEVENTF_RIGHTDOWN:
        user32.mouse_event(MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)


def press_key(vk):
    user32.keybd_event(vk, 0, 0, 0)
    user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)


# Bits of VkKeyScanW's high byte: which modifiers a character needs.
_SHIFT_STATE_BITS = ((1, "SHIFT"), (2, "CTRL"), (4, "ALT"))


def press_char(ch, held):
    """
    Press the physical key that produces `ch` on the PC's current keyboard
    layout, as a real key press.

    This is the difference from type_text(), which injects Unicode
    characters: an injected character does not take part in shortcuts,
    but a real key press combines with any modifier that is held down.
    That is what makes Ctrl+E, Alt+F and so on work.

    Returns False if the current layout has no key for the character.
    """
    result = user32.VkKeyScanW(ch)

    if result == -1:
        return False

    vk = result & 0xFF
    needed = (result >> 8) & 0xFF

    # Some characters need a modifier on this layout (a capital letter
    # needs Shift). Press the ones that aren't already held, and let go of
    # only those afterwards - never of something the phone is holding.
    added = []

    for bit, name in _SHIFT_STATE_BITS:
        if needed & bit and name not in held:
            user32.keybd_event(MODIFIER_KEYS[name], 0, 0, 0)
            added.append(name)

    press_key(vk)

    for name in reversed(added):
        user32.keybd_event(MODIFIER_KEYS[name], 0, KEYEVENTF_KEYUP, 0)

    return True


def _send_unicode_char(code_unit, key_up):
    extra = ctypes.c_ulong(0)
    flags = KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if key_up else 0)

    inp = Input()
    inp.type = INPUT_KEYBOARD
    inp.union.ki = KeyBdInput(0, code_unit, flags, 0, ctypes.pointer(extra))

    user32.SendInput(1, ctypes.pointer(inp), ctypes.sizeof(inp))


def type_text(text):
    for ch in text:
        code_point = ord(ch)

        if code_point > 0xFFFF:
            # Outside the Basic Multilingual Plane (most emoji, some
            # rarer scripts) - would need to be sent as a UTF-16
            # surrogate pair. Not handled here; skip rather than send
            # garbage.
            continue

        _send_unicode_char(code_point, key_up=False)
        _send_unicode_char(code_point, key_up=True)


def handle_message(message, held):
    # `held` is the set of modifier names this client currently has down,
    # so the server can release them if the phone vanishes mid-combo.
    # Only split off the command word - the rest is passed through as
    # one piece. Plain .split() would break TYPE, since typed text
    # routinely contains spaces (and MOVE/SCROLL still parse their own
    # numeric args out of "rest" below).
    if " " in message:
        command, rest = message.split(" ", 1)
    else:
        command, rest = message, ""

    if command == "MOVE":
        # No print here on purpose - this is the hottest path (can fire
        # 100+ times/sec during a fast swipe) and console I/O is slow
        # enough to show up as extra latency at that rate.
        parts = rest.split()

        if len(parts) == 2:
            move_mouse(int(parts[0]), int(parts[1]))

    elif command == "LEFT_CLICK":
        click_mouse(MOUSEEVENTF_LEFTDOWN)
        print("Received:", message)

    elif command == "RIGHT_CLICK":
        click_mouse(MOUSEEVENTF_RIGHTDOWN)
        print("Received:", message)

    elif command == "SCROLL":
        if rest:
            user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, int(rest), 0)
        print("Received:", message)

    elif command == "TYPE":
        # No print here either - fires per keystroke (or per batch of
        # keystrokes) while typing.
        type_text(rest)

    elif command == "KEYCHAR":
        # One character, given as its code point number, pressed as a real
        # key so it combines with held modifiers (Ctrl+E). The phone sends
        # this instead of TYPE while a modifier is armed.
        if not press_char(chr(int(rest)), held):
            print("No key for character code", rest, "on this keyboard layout")

    elif command == "BACKSPACE":
        count = int(rest) if rest else 1

        for _ in range(count):
            press_key(VK_BACK)

    elif command == "ENTER":
        press_key(VK_RETURN)
        print("Received:", message)

    elif command == "KEY":
        vk = SPECIAL_KEYS.get(rest)

        if vk is not None:
            press_key(vk)

        print("Received:", message)

    elif command == "KEYDOWN":
        vk = MODIFIER_KEYS.get(rest)

        if vk is not None:
            user32.keybd_event(vk, 0, 0, 0)
            held.add(rest)

        print("Received:", message)

    elif command == "KEYUP":
        vk = MODIFIER_KEYS.get(rest)

        if vk is not None:
            user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
            held.discard(rest)

        print("Received:", message)

    else:
        print("Unknown/malformed command:", message)


AUTH_TIMEOUT_SECONDS = 5.0


def authenticate(connection):
    """
    Runs on every freshly accepted connection, before any mouse/
    keyboard command is processed from it. Sends a random nonce,
    requires the client to send back HMAC-SHA256(SHARED_SECRET, nonce)
    as proof it knows the secret, without the secret itself ever
    crossing the network.

    A timeout is set for the duration of the handshake specifically, so
    a connection that never responds (malicious, or just a stale phone)
    is dropped after a few seconds instead of lingering forever.

    Returns any bytes received past the auth response line - a fast
    client could have its first real command bundled into the same
    packet as the auth response, and this makes sure those bytes feed
    into the normal command buffer instead of being silently dropped.
    Raises on any failure (bad response, timeout, disconnect); the
    caller is expected to close the connection without processing
    anything further from it.
    """
    connection.settimeout(AUTH_TIMEOUT_SECONDS)

    nonce = os.urandom(16)
    connection.sendall(b"AUTH_CHALLENGE " + nonce.hex().encode() + b"\n")

    handshake_buffer = b""

    while b"\n" not in handshake_buffer:
        chunk = connection.recv(256)

        if not chunk:
            raise ConnectionError("Disconnected during handshake")

        handshake_buffer += chunk

    line, _, leftover = handshake_buffer.partition(b"\n")

    expected = hmac.new(SHARED_SECRET, nonce, hashlib.sha256).hexdigest()
    parts = line.decode(errors="ignore").strip().split(" ", 1)

    valid = (
        len(parts) == 2
        and parts[0] == "AUTH_RESPONSE"
        and hmac.compare_digest(parts[1], expected)
    )

    if not valid:
        try:
            connection.sendall(b"AUTH_FAIL\n")
        except OSError:
            pass

        raise PermissionError("Authentication failed")

    connection.sendall(b"AUTH_OK\n")
    connection.settimeout(None)

    return leftover.decode(errors="ignore")


# ======================================================================
# Command layer: named shortcuts the phone can trigger (like KDE Connect's
# "run command")
# ======================================================================
#
# The list lives on the PC, in commands.json, and the phone can only ask
# for an entry BY ID. It cannot send a command line of its own. That is
# the whole security idea: if the pairing secret ever leaked, the worst
# anyone could do is trigger what the owner of this PC chose to list -
# not run arbitrary programs.
#
# The file is re-read on every request, so edits apply immediately with
# no restart. Each entry has an "id", a "name", and exactly ONE of:
#
#   "run":    a program and its arguments, e.g. ["notepad.exe"]
#             (a plain string is also accepted and runs through the shell)
#   "open":   a file, folder or web address to open with its default app
#   "action": a built-in - "lock", "sleep" or "hibernate"
#
# Optional: "icon" (an emoji), "confirm": true (the phone asks "are you
# sure?" and the server insists on that confirmation), "console": true
# (show a console window for "run" instead of hiding it). %VARIABLES%
# such as %USERPROFILE% are expanded in "run" and "open".

def _action_lock():
    user32.LockWorkStation()


def _action_sleep():
    # Called directly (not through rundll32) because the rundll32 route
    # hibernates instead of sleeping when hibernation is enabled.
    ctypes.windll.powrprof.SetSuspendState(False, False, False)


def _action_hibernate():
    ctypes.windll.powrprof.SetSuspendState(True, False, False)


ACTIONS = {
    "lock": _action_lock,
    "sleep": _action_sleep,
    "hibernate": _action_hibernate,
}

DEFAULT_COMMANDS = [
    {"id": "lock", "name": "Lock screen", "icon": "\U0001F512", "action": "lock"},
    {"id": "sleep", "name": "Sleep", "icon": "\U0001F634", "confirm": True, "action": "sleep"},
    {"id": "shutdown", "name": "Shut down", "icon": "\u23FB", "confirm": True,
     "run": ["shutdown", "/s", "/t", "0"]},
    {"id": "restart", "name": "Restart", "icon": "\U0001F504", "confirm": True,
     "run": ["shutdown", "/r", "/t", "0"]},
    {"id": "explorer", "name": "File Explorer", "icon": "\U0001F4C1", "run": ["explorer.exe"]},
    {"id": "taskmgr", "name": "Task Manager", "icon": "\U0001F4CA", "run": ["taskmgr.exe"]},
    {"id": "notepad", "name": "Notepad", "icon": "\U0001F4DD", "run": ["notepad.exe"]},
    {"id": "calc", "name": "Calculator", "icon": "\U0001F9EE", "run": ["calc.exe"]},
    {"id": "downloads", "name": "Downloads", "icon": "\u2B07", "open": "%USERPROFILE%\\Downloads"},
    {"id": "github", "name": "GitHub", "icon": "\U0001F310", "open": "https://github.com"},
]

_COMMAND_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_COMMAND_KINDS = ("run", "open", "action")


def ensure_default_commands():
    """Create commands.json with a starter list if there isn't one yet."""
    if os.path.exists(COMMANDS_PATH):
        return

    os.makedirs(os.path.dirname(COMMANDS_PATH), exist_ok=True)

    with open(COMMANDS_PATH, "w", encoding="utf-8") as f:
        json.dump(
            {
                "_help": "Each command needs an id and a name, and exactly one of "
                         "run, open or action. Edits apply the next time the phone "
                         "opens its Cmd panel. See the README.",
                "commands": DEFAULT_COMMANDS,
            },
            f,
            indent=2,
            ensure_ascii=False,
        )


def _command_problem(entry, seen_ids):
    """Why an entry can't be used, or None if it is fine."""
    if not isinstance(entry, dict):
        return "it is not an object"

    cid = entry.get("id")

    if not isinstance(cid, str) or not _COMMAND_ID.match(cid):
        return "id must be 1-40 letters, digits, - or _"

    if cid in seen_ids:
        return f"duplicate id '{cid}'"

    name = entry.get("name")

    if not isinstance(name, str) or not name.strip():
        return "it has no name"

    kinds = [k for k in _COMMAND_KINDS if k in entry]

    if len(kinds) != 1:
        return "it needs exactly one of run, open or action"

    kind = kinds[0]
    value = entry[kind]

    if kind == "action" and value not in ACTIONS:
        return f"unknown action '{value}'"

    if kind == "open" and not (isinstance(value, str) and value.strip()):
        return "open must be text"

    if kind == "run":
        as_text = isinstance(value, str) and value.strip()
        as_list = (
            isinstance(value, list)
            and len(value) > 0
            and all(isinstance(a, str) for a in value)
        )

        if not (as_text or as_list):
            return "run must be text or a non-empty list of text"

    return None


def load_commands():
    """The usable entries of commands.json. Read fresh every time, and
    never raises: a missing or broken file just means an empty list."""
    try:
        with open(COMMANDS_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:
        print("Could not read", COMMANDS_PATH, "-", e)
        return []

    items = data.get("commands") if isinstance(data, dict) else data

    if not isinstance(items, list):
        print(COMMANDS_PATH, "must contain a list called \"commands\"")
        return []

    usable = []
    seen = set()

    for number, entry in enumerate(items, 1):
        problem = _command_problem(entry, seen)

        if problem:
            print(f"commands.json: entry {number} skipped - {problem}")
            continue

        seen.add(entry["id"])
        usable.append(entry)

    return usable


def commands_reply():
    """The one-line reply to COMMANDS. Only what the phone needs to draw a
    button - never the command lines themselves."""
    public = [
        {
            "id": c["id"],
            "name": c["name"].strip(),
            "icon": c.get("icon", "") if isinstance(c.get("icon", ""), str) else "",
            "confirm": bool(c.get("confirm", False)),
        }
        for c in load_commands()
    ]

    # json.dumps escapes newlines and non-ASCII, so this is always one line.
    return "COMMANDS " + json.dumps(public, separators=(",", ":"))


def _launch(entry):
    if "action" in entry:
        # In a thread so the reply isn't held up (sleep only returns once
        # the PC has woken up again).
        threading.Thread(
            target=ACTIONS[entry["action"]], daemon=True, name="action"
        ).start()

    elif "open" in entry:
        os.startfile(os.path.expandvars(entry["open"]))

    else:
        run = entry["run"]
        flags = (
            subprocess.CREATE_NEW_CONSOLE
            if entry.get("console")
            else getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )

        if isinstance(run, str):
            subprocess.Popen(os.path.expandvars(run), shell=True, creationflags=flags)
        else:
            subprocess.Popen([os.path.expandvars(a) for a in run], creationflags=flags)


def run_command(argument):
    """Handle "RUN <id>" or "RUN <id> CONFIRM". Returns the one-line reply."""
    parts = argument.split()

    if not parts:
        return "RUN_ERR - no command id given"

    cid = parts[0]
    confirmed = len(parts) > 1 and parts[1] == "CONFIRM"
    entry = next((c for c in load_commands() if c["id"] == cid), None)

    if entry is None:
        return f"RUN_ERR {cid} unknown command"

    # The phone asks "are you sure?" for these, but the server insists too,
    # so a buggy or hostile client can't fire one by accident.
    if entry.get("confirm") and not confirmed:
        return f"RUN_ERR {cid} needs confirmation"

    try:
        _launch(entry)
    except Exception as e:
        print("Command", cid, "failed:", e)
        return f"RUN_ERR {cid} " + str(e).replace("\n", " ")[:80]

    print("Ran command:", cid)
    return f"RUN_OK {cid}"


# ======================================================================
# Connection handling
# ======================================================================

# Only one phone is "active" at a time, and the newest authenticated
# connection wins. A phone that dropped off Wi-Fi (or went to sleep) can
# leave a dead connection the PC hasn't noticed yet; without this, that
# zombie would keep the real phone's reconnect attempts from ever being
# served. When the same phone comes back, it simply replaces its old
# connection.
_active_lock = threading.Lock()
_active_connection = None
_tray_icon = None

# The phone sends "PING" every few seconds and expects "PONG" back. The
# PONG is only ever sent from the command loop below, so receiving one
# proves this connection is registered AND the server is really reading
# it - not just that the TCP connection exists. In the other direction,
# a phone that goes quiet for this long (died, left Wi-Fi) is dropped,
# which also releases any modifier keys it was holding.
IDLE_TIMEOUT_SECONDS = 15


def _set_tray_title(text):
    if _tray_icon is not None:
        try:
            _tray_icon.title = text
        except Exception:
            pass


def _close_quietly(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass

    try:
        sock.close()
    except OSError:
        pass


def handle_client(connection, address):
    global _active_connection

    print("Connection attempt from:", address)

    try:
        # Bytes received but not yet split into a complete
        # "\n"-terminated command. A single recv() can return more
        # than one command concatenated together, or less than one
        # command if it got split across packets - this buffer is
        # what reassembles proper command lines regardless of how
        # recv() happens to chunk the stream. Seeded with anything
        # the handshake read past the auth response line.
        buffer = authenticate(connection)
    except Exception as e:
        print("Rejected", address, "-", e)
        _close_quietly(connection)
        return

    print("Authenticated:", address)

    with _active_lock:
        previous = _active_connection
        _active_connection = connection

    if previous is not None:
        print("Replacing the previous connection")
        _close_quietly(previous)

    _set_tray_title("Remote Mouse - phone connected")

    connection.settimeout(IDLE_TIMEOUT_SECONDS)

    try:
        # Probe an idle connection periodically (15s idle, then every
        # 5s) so a phone that vanished without saying goodbye is
        # noticed and cleaned up instead of lingering forever.
        connection.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 15000, 5000))
    except (AttributeError, OSError, ValueError):
        pass

    # Modifiers this client currently has held down (CTRL/ALT/SHIFT).
    held = set()

    try:
        while True:
            # Handle whatever complete lines are already buffered BEFORE
            # waiting for more - the handshake can leave a command in the
            # buffer (a fast client bundling it with its auth response),
            # and reading first would leave it sitting there until the
            # next packet happened to arrive.
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                # Only the line ending is removed. A full strip() also ate
                # spaces that are part of the command: typing a lone space
                # arrives as "TYPE " plus a space, which became just "TYPE"
                # and typed nothing.
                message = line.rstrip("\r")

                if message.strip() == "PING":
                    connection.sendall(b"PONG\n")
                    continue

                word, _, argument = message.strip().partition(" ")

                if word == "COMMANDS":
                    connection.sendall((commands_reply() + "\n").encode())
                    continue

                if word == "RUN":
                    connection.sendall((run_command(argument) + "\n").encode())
                    continue

                if message.strip():
                    try:
                        handle_message(message, held)
                    except Exception as e:
                        # One malformed command shouldn't end the session.
                        print("Bad command", repr(message), "-", e)

            data = connection.recv(4096)

            if not data:
                break

            buffer += data.decode(errors="ignore")

    except socket.timeout:
        print(f"No data from {address} for {IDLE_TIMEOUT_SECONDS}s - dropping it")

    except Exception as e:
        print("Connection error:", e)

    finally:
        # A phone that disappears mid-combo must not leave Ctrl/Alt/
        # Shift stuck down on the PC.
        for name in list(held):
            vk = MODIFIER_KEYS.get(name)

            if vk is not None:
                user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)

        with _active_lock:
            was_active = _active_connection is connection

            if was_active:
                _active_connection = None

        if was_active:
            _set_tray_title("Remote Mouse - waiting for phone")

        _close_quietly(connection)
        print("Disconnected:", address)


def serve_forever():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((HOST, PORT))
    server.listen(5)

    print(f"Remote mouse server listening on port {PORT}...")

    while True:
        try:
            connection, address = server.accept()
        except OSError as e:
            print("accept() failed:", e)
            time.sleep(1)
            continue

        # Each connection gets its own thread, so one that never
        # finishes its handshake can't hold up everyone behind it.
        threading.Thread(
            target=handle_client,
            args=(connection, address),
            daemon=True,
        ).start()


def run_server():
    try:
        serve_forever()
    except Exception as e:
        # Most likely the port is taken (an old copy still running).
        print("Server stopped:", e)

        if _tray_icon is not None:
            _tray_icon.stop()


# ======================================================================
# Running in the background
# ======================================================================

def already_running():
    """Named mutex, so starting a second copy (say a manual launch while
    the login-started one is up) exits quietly instead of fighting over
    port 5000."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW(None, False, "Local\\RemoteMouseServer")

    ERROR_ALREADY_EXISTS = 183
    return ctypes.get_last_error() == ERROR_ALREADY_EXISTS


def make_tray_image(Image, ImageDraw):
    # A small green mouse, drawn in code so there's no image file to ship.
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((14, 4, 50, 60), radius=18, fill=(76, 175, 80, 255))
    d.line((32, 4, 32, 28), fill=(20, 20, 20, 255), width=3)
    d.line((14, 28, 50, 28), fill=(20, 20, 20, 255), width=3)
    return img


def run_tray():
    """Shows the tray icon and blocks until the user picks Quit.
    Returns False if pystray/pillow aren't installed."""
    global _tray_icon

    try:
        import pystray
        from PIL import Image, ImageDraw
    except ImportError:
        return False

    items = [
        pystray.MenuItem(
            "Remote Mouse server - running",
            lambda icon, item: None,
            enabled=False,
        )
    ]

    if LOG_PATH:
        items.append(
            pystray.MenuItem("Open log", lambda icon, item: os.startfile(LOG_PATH))
        )

    items.append(
        pystray.MenuItem(
            "Edit commands",
            lambda icon, item: subprocess.Popen(["notepad.exe", COMMANDS_PATH]),
        )
    )

    items.append(pystray.MenuItem("Quit", lambda icon, item: icon.stop()))

    _tray_icon = pystray.Icon(
        "RemoteMouse",
        make_tray_image(Image, ImageDraw),
        "Remote Mouse - waiting for phone",
        pystray.Menu(*items),
    )

    _tray_icon.run()
    return True


def shutdown():
    _stop.set()

    if _announce_thread is not None:
        _announce_thread.join(timeout=5)


def main():
    global LOG_PATH, _announce_thread

    # pythonw.exe has no console, so stdout/stderr are None there.
    background = sys.stdout is None or sys.stderr is None

    if background:
        os.makedirs(APP_DIR, exist_ok=True)
        LOG_PATH = os.path.join(APP_DIR, "server.log")

        too_big = os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 1_000_000
        log = open(LOG_PATH, "w" if too_big else "a", buffering=1, encoding="utf-8")

        sys.stdout = log
        sys.stderr = log

        print(time.strftime("--- %Y-%m-%d %H:%M:%S: starting ---"))

    if already_running():
        print("Remote Mouse server is already running - exiting.")
        return

    try:
        ensure_default_commands()
        print("Commands file:", COMMANDS_PATH)
    except OSError as e:
        print("Could not create the commands file:", e)

    atexit.register(shutdown)

    _announce_thread = threading.Thread(
        target=announce_loop, daemon=True, name="announce"
    )
    _announce_thread.start()

    server_thread = threading.Thread(
        target=run_server, daemon=True, name="server"
    )
    server_thread.start()

    if background:
        try:
            if run_tray():
                return

            print(
                "pystray/pillow not installed - running without a tray icon. "
                "(pip install pystray pillow to get one; until then, stop the "
                "server from Task Manager.)"
            )
        except Exception as e:
            # A broken tray icon must never take the server down with it -
            # that would look like "nothing works" with no window to see why.
            print("Tray icon failed to start:", repr(e), "- serving without it.")
    else:
        print("Console mode - press Ctrl+C to stop.")

    try:
        while server_thread.is_alive():
            server_thread.join(0.5)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
