# RemoteMouse

Use an Android phone as a wireless touchpad and keyboard for a Windows PC.

A small Python server runs on the PC and listens on the local network. The Android app finds it automatically, pairs with a shared secret, and sends mouse and keyboard input to it.

> **Status:** personal project, working on its author's home network. The server is Windows-only. See [Limitations](#limitations).

## Features

- **Touchpad:** one finger moves the cursor, a quick tap is a left click, two fingers scroll. Separate LEFT and RIGHT buttons.
- **Keyboard panel** (the keyboard button), with three panels you switch between:
  - **Type:** a text field that uses the phone's normal keyboard, so autocorrect and other languages work. Ctrl, Alt and Shift toggles sit above it for shortcuts.
  - **Fn:** Esc, Tab, Win, arrow keys, F1-F12, and Alt (so Alt+F4 is two taps).
  - **Mod:** Ctrl, Alt and Shift as "armed" toggles that release automatically after the next key.
- **Automatic discovery** over the local network (mDNS / Zeroconf). No IP addresses to type.
- **Pairing:** a shared secret proved with an HMAC challenge-response. The secret itself never crosses the network.
- **Auto-reconnect:** recovers from PC sleep, Wi-Fi drops and server restarts. A heartbeat notices a dead connection within about 10 seconds.
- **Background server:** starts at Windows login, has a tray icon, and logs to a file.

## How it works

```mermaid
flowchart LR
  A["Android app (Kotlin, Jetpack Compose)"] -- "TCP, one text line per command" --> B["Python server on the PC"]
  B -- "Windows input APIs" --> C["Mouse and keyboard of the PC"]
  B -. "announces _remotemouse._tcp (mDNS)" .-> A
```

The full design, wire protocol and the reasons behind each decision are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). How it got there, including the bugs and dead ends, is in [docs/DEVLOG.md](docs/DEVLOG.md).

## Requirements

- A Windows PC and an Android phone on the **same Wi-Fi network**.
- On the PC: Python 3 for Windows (from python.org) and `pip install zeroconf`. Optional, for the tray icon: `pip install pystray pillow`.
- To build the app: Android Studio.

## Setup

### 1. Choose a secret

The same string must be in both places (case-sensitive):

| Where | Name |
|---|---|
| `Server/server.py` | `SHARED_SECRET` |
| `app/src/main/java/com/example/remotemouse/MainActivity.kt` | `pairingSecret` |

Both ship with the placeholder `change-this-to-your-own-secret`. Change it. If you publish your fork, do not commit your real secret.

### 2. PC (server)

Try it in a console first:

```
python Server/server.py
```

You should see `RemoteMouse announced at <your PC's IP>:5000`. Press Ctrl+C to stop.

To start it automatically at every login, hidden, with a tray icon, run this with the same Python you used above:

```
python Server/install_autostart.py
```

Remove it again with `python Server/install_autostart.py --uninstall`. The log file is at `%LOCALAPPDATA%\RemoteMouse\server.log`.

If the phone cannot connect once the server runs in the background, allow `pythonw.exe` through Windows Firewall on Private networks. It is a different program from `python.exe`.

### 3. Phone (app)

1. Open the project in Android Studio.
2. Set `pairingSecret` (step 1).
3. Make sure `AndroidManifest.xml` has the `INTERNET` permission and the activity has `android:windowSoftInputMode="adjustResize"` (this keeps the typing field above the on-screen keyboard).
4. Run it on a phone connected to the same Wi-Fi as the PC.

## Using it

| Do this | To get this |
|---|---|
| Drag one finger on the touchpad | Move the cursor |
| Tap once | Left click |
| Drag two fingers up or down | Scroll |
| LEFT / RIGHT buttons | Left and right click |
| Keyboard button, then **Type** | Type with the phone's keyboard. Enter is the keyboard's send key |
| In **Type**, tap Ctrl, Alt or Shift, then type a letter | A shortcut such as Ctrl+E or Alt+F. The modifier lets go by itself afterwards |
| **Fn** panel | Esc, Tab, Win, arrows, F1-F12, Alt |
| **Mod** panel | Arm Ctrl, Alt or Shift, then press a key in the Fn panel (for example Alt, then F4) |

## Troubleshooting

The phone shows the reason under the status text when it can tell.

| Phone shows | Likely cause | Fix |
|---|---|---|
| "PC connected but didn't finish the handshake - is the latest server.py running?" | An older `server.py` is still running | Quit the tray icon (or close the old console), then start the current server |
| "Pairing rejected - the secret on the phone and the PC don't match" | `SHARED_SECRET` and `pairingSecret` differ | Make them identical |
| "Lost contact with the PC (no reply for 10s)" | The connection died silently | It retries on its own. If it never recovers, the server has stopped |
| CONNECTING... or RECONNECTING... with no extra text | The phone cannot reach the PC | Check that the server is running, the firewall rule for `pythonw.exe`, and that the router does not isolate Wi-Fi clients |

To see what the server is doing, open `%LOCALAPPDATA%\RemoteMouse\server.log`, or run `python Server/server.py` in a console.

## Security

- Anyone who can reach the server must prove they know the shared secret before any input is accepted.
- The secret is never sent. The server sends a random challenge and the phone replies with an HMAC-SHA256 of it, so a recorded handshake cannot be replayed.
- **The input traffic itself is not encrypted.** Someone capturing packets on your network could read what you type. Use it on networks you trust.
- The secret lives in the source code. Do not commit a real one.

## Limitations

- Windows server only (it uses Windows input APIs).
- One phone at a time. A newer connection replaces the older one.
- No encryption of the traffic (see Security).
- Shortcut letters follow the PC's current keyboard layout. A character with no key on that layout is skipped.
- Characters outside the Basic Multilingual Plane (many emoji) are skipped when typing.
- The app has to be open to stay connected. There is no Android background service.
- Known issues and ideas are listed in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#known-issues-and-ideas).

## Project layout

```
Server/
  server.py              the PC server
  install_autostart.py   registers (or removes) the start-at-login task
app/src/main/java/com/example/remotemouse/
  MainActivity.kt        the whole Android app (one activity, Jetpack Compose)
docs/
  ARCHITECTURE.md        how it works and why
  DEVLOG.md              the build history: problems, dead ends, fixes
```

## Testing status

The server's networking logic (handshake, framing, reconnect behaviour, heartbeat, key release) was checked with scripted tests that use real sockets and fake Windows calls. Those scripts are not in the repository yet. The Android app and the Windows-specific parts (input injection, tray icon, login task) have been tested by hand on a real phone and PC.

## How this was built

Built iteratively with AI assistance (Claude, by Anthropic) for design discussion, code and debugging. The author chose the features, tested the builds on a real phone and PC, and reported the bugs that shaped the design. [docs/DEVLOG.md](docs/DEVLOG.md) tells that story.

## License

No license has been chosen yet. Add a `LICENSE` file if you want others to be able to reuse the code.
