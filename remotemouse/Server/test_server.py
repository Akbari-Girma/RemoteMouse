"""
Tests for Server/server.py.

    python tests/test_server.py

Needs only Python. It starts the real server on a free local port and talks
to it over real sockets, but replaces the Windows calls (mouse, keyboard,
power, launching programs) with fakes, so nothing on your PC is touched.
Each check prints PASS; any failure stops with a traceback and a non-zero
exit code.
"""
import hashlib
import hmac
import json
import os
import socket
import sys
import tempfile
import threading
import time
import types
import ctypes
from unittest.mock import MagicMock, patch

# --- fake the parts that only exist on a real Windows PC -------------------
ctypes.windll = MagicMock()

try:
    import zeroconf  # noqa: F401  (use the real one if it is installed)
except ImportError:
    stub = types.ModuleType("zeroconf")
    stub.Zeroconf = MagicMock
    stub.ServiceInfo = MagicMock
    sys.modules["zeroconf"] = stub

HERE = os.path.dirname(os.path.abspath(__file__))
for folder in (os.path.join(HERE, "..", "Server"), os.path.join(HERE, "..")):
    if os.path.exists(os.path.join(folder, "server.py")):
        sys.path.insert(0, folder)
        break

import server as srv  # noqa: E402

u32 = srv.user32
power = ctypes.windll.powrprof
UP = srv.KEYEVENTF_KEYUP
CTRL, SHIFT, E = 0x11, 0x10, 0x45


def layout(ch):
    """A tiny US-style keyboard layout standing in for VkKeyScanW."""
    if ch.isascii() and ch.isalpha():
        return ord(ch.upper()) | (0x100 if ch.isupper() else 0)
    if ch.isdigit():
        return ord(ch)
    return {" ": 0x20, "/": 0xBF}.get(ch, -1)


u32.VkKeyScanW.side_effect = layout


def wait_for(cond, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def keys():
    return [c.args for c in u32.keybd_event.call_args_list]


passed = []


def ok(name):
    passed.append(name)
    print("PASS:", name)


# --- start the real server on a free port ----------------------------------
tmp = socket.socket()
tmp.bind(("127.0.0.1", 0))
PORT = tmp.getsockname()[1]
tmp.close()
srv.PORT, srv.HOST = PORT, "127.0.0.1"
threading.Thread(target=srv.serve_forever, daemon=True).start()

for _ in range(100):
    try:
        socket.create_connection(("127.0.0.1", PORT), timeout=0.5).close()
        break
    except OSError:
        time.sleep(0.05)


def connect(secret=None):
    """Open a connection and do the handshake. Returns (socket, reader)."""
    s = socket.create_connection(("127.0.0.1", PORT), timeout=5)
    f = s.makefile("rb")
    nonce = bytes.fromhex(f.readline().decode().split()[1])
    answer = hmac.new(secret or srv.SHARED_SECRET, nonce, hashlib.sha256).hexdigest()
    s.sendall(f"AUTH_RESPONSE {answer}\n".encode())
    return s, f


def connect_ok():
    s, f = connect()
    assert f.readline().decode().strip() == "AUTH_OK"
    return s, f


def hangup(s, f):
    f.close()  # a makefile() wrapper would otherwise keep the socket open
    try:
        s.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    s.close()


def ask(s, f, line):
    s.sendall(line.encode() + b"\n")
    return f.readline().decode().strip()


# ===========================================================================
# Connection layer
# ===========================================================================
s, f = connect_ok()

u32.reset_mock()
s.sendall(b"MOVE 3 4\nMOVE 1 1\nLEFT_CLICK\n")
assert wait_for(lambda: u32.mouse_event.call_count >= 4)
assert u32.mouse_event.call_args_list[0].args == (srv.MOUSEEVENTF_MOVE, 3, 4, 0, 0)
ok("three commands in one packet all run (framing)")

u32.reset_mock()
s.sendall(b"MOVE x y\nMOVE 2 2\n")
assert wait_for(lambda: u32.mouse_event.called)
assert u32.mouse_event.call_args.args == (srv.MOUSEEVENTF_MOVE, 2, 2, 0, 0)
ok("a malformed command is skipped and the session carries on")

assert ask(s, f, "PING") == "PONG"
ok("PING is answered with PONG")

u32.reset_mock()
s.sendall(b"MOVE 5 5\r\n")
assert wait_for(lambda: u32.mouse_event.called)
ok("Windows-style CRLF line endings parse")


def typed(payload, want):
    u32.reset_mock()
    s.sendall(payload)
    wait_for(lambda: u32.SendInput.call_count >= want, 1.0)
    time.sleep(0.15)
    return u32.SendInput.call_count


assert typed(b"TYPE a\n", 2) == 2
assert typed(b"TYPE  \n", 2) == 2, "a lone space was dropped"
assert typed(b"TYPE hi \n", 6) == 6, "a trailing space was dropped"
assert typed(b"TYPE  hi\n", 6) == 6
assert typed(b"TYPE a b\n", 6) == 6
ok("lone, trailing, leading and inner spaces are all typed")

# --- shortcuts -------------------------------------------------------------
u32.reset_mock()
s.sendall(b"KEYDOWN CTRL\nKEYCHAR 101\nKEYUP CTRL\n")
assert wait_for(lambda: len(keys()) >= 4)
assert keys() == [(CTRL, 0, 0, 0), (E, 0, 0, 0), (E, 0, UP, 0), (CTRL, 0, UP, 0)], keys()
assert u32.SendInput.call_count == 0
ok("Ctrl+E is a real key press with Ctrl held (no Unicode injection)")

u32.reset_mock()
s.sendall(b"KEYCHAR 69\n")
assert wait_for(lambda: len(keys()) >= 4)
assert keys() == [(SHIFT, 0, 0, 0), (E, 0, 0, 0), (E, 0, UP, 0), (SHIFT, 0, UP, 0)], keys()
ok("a capital letter presses Shift for itself and lets go again")

u32.reset_mock()
s.sendall(b"KEYDOWN SHIFT\nKEYCHAR 69\nKEYUP SHIFT\n")
assert wait_for(lambda: len(keys()) >= 4)
assert keys() == [(SHIFT, 0, 0, 0), (E, 0, 0, 0), (E, 0, UP, 0), (SHIFT, 0, UP, 0)], keys()
ok("with Shift already held there is no extra Shift press")

u32.reset_mock()
s.sendall(b"KEYCHAR 9731\n")
time.sleep(0.2)
assert keys() == []
assert ask(s, f, "PING") == "PONG"
ok("a character with no key is skipped and the session carries on")

u32.reset_mock()
s.sendall(b"KEYDOWN CTRL\nKEYCHAR 101\n")
assert wait_for(lambda: len(keys()) >= 3)
hangup(s, f)
assert wait_for(lambda: (CTRL, 0, UP, 0) in keys())
ok("a modifier still held is released when the phone disconnects")

# --- connections -----------------------------------------------------------
a, fa = connect_ok()
b, fb = connect_ok()
assert ask(b, fb, "PING") == "PONG"
a.settimeout(0.5)
try:
    closed = a.recv(1) == b""
except socket.timeout:
    closed = False
except OSError:
    closed = True
assert closed
ok("the newest connection wins, and its PONG only comes once the old one is gone")
hangup(b, fb)

u32.reset_mock()
c = socket.create_connection(("127.0.0.1", PORT), timeout=5)
fc = c.makefile("rb")
nonce = bytes.fromhex(fc.readline().decode().split()[1])
answer = hmac.new(srv.SHARED_SECRET, nonce, hashlib.sha256).hexdigest()
c.sendall(f"AUTH_RESPONSE {answer}\nMOVE 7 7\nPING\n".encode())
assert fc.readline().decode().strip() == "AUTH_OK"
assert fc.readline().decode().strip() == "PONG"
assert u32.mouse_event.call_args.args == (srv.MOUSEEVENTF_MOVE, 7, 7, 0, 0)
ok("a command sent together with the auth response runs at once")
hangup(c, fc)

u32.reset_mock()
x, fx = connect(b"the-wrong-secret")
assert fx.readline().decode().strip() == "AUTH_FAIL"
x.sendall(b"MOVE 50 50\n")
time.sleep(0.2)
assert not u32.mouse_event.called
ok("a wrong secret is rejected and nothing is injected")
hangup(x, fx)

silent = socket.create_connection(("127.0.0.1", PORT), timeout=5)
t0 = time.time()
d, fd = connect_ok()
assert time.time() - t0 < 2
ok("a connection that never answers doesn't block a real phone")
silent.close()
hangup(d, fd)

srv.IDLE_TIMEOUT_SECONDS = 0.5
u32.reset_mock()
g, fg = connect_ok()
g.sendall(b"KEYDOWN SHIFT\n")
assert wait_for(lambda: (SHIFT, 0, 0, 0) in keys())
assert wait_for(lambda: (SHIFT, 0, UP, 0) in keys(), 3)
ok("a silent phone is dropped after the idle timeout and its Shift released")
hangup(g, fg)
srv.IDLE_TIMEOUT_SECONDS = 15


# --- announcer -------------------------------------------------------------
events = []


class FakeZeroconf:
    def register_service(self, info):
        events.append(("register", socket.inet_ntoa(info.addresses[0])))

    def unregister_service(self, info):
        events.append(("unregister", socket.inet_ntoa(info.addresses[0])))

    def close(self):
        events.append(("close", None))


class FakeServiceInfo:
    def __init__(self, type_, name, addresses=None, port=None, properties=None):
        self.addresses = addresses


ips = iter([None, "192.168.1.4", "192.168.1.4", "10.0.0.7"])
latest = {"ip": None}


def fake_ip():
    try:
        latest["ip"] = next(ips)
    except StopIteration:
        pass
    return latest["ip"]


with patch.object(srv, "Zeroconf", FakeZeroconf), \
        patch.object(srv, "ServiceInfo", FakeServiceInfo), \
        patch.object(srv, "get_local_ip", fake_ip), \
        patch.object(srv, "ANNOUNCE_CHECK_SECONDS", 0.05):
    srv._stop.clear()
    srv._announced_ip = None
    th = threading.Thread(target=srv.announce_loop, daemon=True)
    th.start()
    assert wait_for(lambda: ("register", "10.0.0.7") in events, 3), events
    srv._stop.set()
    th.join(3)

assert events.index(("unregister", "192.168.1.4")) < events.index(("register", "10.0.0.7"))
assert events[-1] == ("close", None)
ok("the announcer survives a start with no network and follows IP changes")


# ===========================================================================
# Command layer
# ===========================================================================
workdir = tempfile.mkdtemp()
srv.COMMANDS_PATH = os.path.join(workdir, "commands.json")


def write_commands(entries):
    with open(srv.COMMANDS_PATH, "w", encoding="utf-8") as fh:
        json.dump({"commands": entries}, fh)


# the starter file is created and every entry in it is valid
srv.ensure_default_commands()
assert len(srv.load_commands()) == len(srv.DEFAULT_COMMANDS)
ok("the starter commands.json is created and every default entry is valid")

write_commands([
    {"id": "notepad", "name": "Notepad", "icon": "\U0001F4DD", "run": ["notepad.exe"]},
    {"id": "shutdown", "name": "Shut down", "confirm": True, "run": ["shutdown", "/s", "/t", "0"]},
    {"id": "site", "name": "Site", "open": "https://example.com"},
    {"id": "lock", "name": "Lock", "action": "lock"},
    {"id": "sleep", "name": "Sleep", "action": "sleep"},
    {"id": "broken", "name": "Broken", "run": ["does-not-exist.exe"]},
    {"id": "tricky", "name": "Line\nbreak \u00e9\u4e2d", "run": ["x"]},
])

s, f = connect_ok()

reply = ask(s, f, "COMMANDS")
assert reply.startswith("COMMANDS ")
listing = json.loads(reply[len("COMMANDS "):])
assert [c["id"] for c in listing] == ["notepad", "shutdown", "site", "lock", "sleep", "broken", "tricky"]
assert listing[1]["confirm"] is True and listing[0]["confirm"] is False
ok("COMMANDS returns the list as a single line of JSON")

# The id (e.g. "shutdown") is public by design; the command LINE is not.
for entry in listing:
    assert set(entry) == {"id", "name", "icon", "confirm"}, entry
for hidden in ("notepad.exe", "does-not-exist", "example.com", "/t", "\"run\"", "\"open\"", "\"action\""):
    assert hidden not in reply, hidden
ok("the list never reveals the actual command lines")

with patch.object(srv.subprocess, "Popen") as popen:
    assert ask(s, f, "RUN notepad") == "RUN_OK notepad"
    args, kwargs = popen.call_args
    assert args[0] == ["notepad.exe"] and not kwargs.get("shell")
ok("RUN launches the listed program without a shell")

with patch.object(srv.subprocess, "Popen") as popen:
    assert ask(s, f, "RUN shutdown") == "RUN_ERR shutdown needs confirmation"
    assert not popen.called
    assert ask(s, f, "RUN shutdown CONFIRM") == "RUN_OK shutdown"
    assert popen.call_args.args[0] == ["shutdown", "/s", "/t", "0"]
ok("a command marked confirm is refused unless the phone confirmed it")

with patch.object(srv.subprocess, "Popen") as popen:
    for attempt in ("RUN nope", "RUN notepad.exe", "RUN ../../windows", "RUN C:\\Windows\\notepad.exe", "RUN", "RUN   "):
        assert ask(s, f, attempt).startswith("RUN_ERR"), attempt
    assert not popen.called
    # Extra words after a valid id are ignored - never executed.
    assert ask(s, f, "RUN notepad & calc") == "RUN_OK notepad"
    assert [c.args[0] for c in popen.call_args_list] == [["notepad.exe"]]
ok("unknown ids and attempts to smuggle a command line are refused")

with patch.object(srv.os, "startfile", create=True) as startfile:
    assert ask(s, f, "RUN site") == "RUN_OK site"
    startfile.assert_called_once_with("https://example.com")
ok("'open' entries open the file, folder or address")

power.reset_mock()
u32.reset_mock()
assert ask(s, f, "RUN lock") == "RUN_OK lock"
assert wait_for(lambda: u32.LockWorkStation.called)
assert ask(s, f, "RUN sleep") == "RUN_OK sleep"
assert wait_for(lambda: power.SetSuspendState.called)
assert power.SetSuspendState.call_args.args == (False, False, False)
ok("built-in actions lock and sleep (a real sleep, not hibernate)")

with patch.object(srv.subprocess, "Popen", side_effect=FileNotFoundError("no such program\nsecond line")):
    answer = ask(s, f, "RUN broken")
    assert answer.startswith("RUN_ERR broken") and "\n" not in answer
assert ask(s, f, "PING") == "PONG"
ok("a command that fails to start gives a one-line error and the session continues")

# edits apply immediately, with no restart
write_commands([{"id": "only", "name": "Only one", "run": ["calc.exe"]}])
assert [c["id"] for c in json.loads(ask(s, f, "COMMANDS")[9:])] == ["only"]
ok("editing commands.json takes effect on the next request")

# bad files never crash anything
write_commands([
    {"id": "good", "name": "Good", "run": ["a.exe"]},
    {"id": "good", "name": "Duplicate id", "run": ["b.exe"]},
    {"id": "has space", "name": "Bad id", "run": ["c.exe"]},
    {"id": "nokind", "name": "No kind"},
    {"id": "two", "name": "Two kinds", "run": ["d.exe"], "open": "x"},
    {"id": "badaction", "name": "Bad action", "action": "format-c"},
    {"id": "emptyrun", "name": "Empty run", "run": []},
    {"id": "noname", "run": ["e.exe"]},
    "not an object",
])
assert [c["id"] for c in srv.load_commands()] == ["good"]
with open(srv.COMMANDS_PATH, "w") as fh:
    fh.write("{ this is not json")
assert srv.load_commands() == []
os.remove(srv.COMMANDS_PATH)
assert srv.load_commands() == []
assert json.loads(ask(s, f, "COMMANDS")[9:]) == []
ok("invalid entries are skipped; a broken or missing file just means an empty list")

hangup(s, f)

print(f"\n{len(passed)} checks passed")
