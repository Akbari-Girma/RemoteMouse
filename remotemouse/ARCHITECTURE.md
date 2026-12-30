# Architecture

This document explains how RemoteMouse works and why it is built the way it is. For setup and usage see the [README](../README.md). For the story of how it got here see [DEVLOG.md](DEVLOG.md).

## Contents

1. [Overview](#overview)
2. [Connection lifecycle](#connection-lifecycle)
3. [Wire protocol](#wire-protocol)
4. [Android app internals](#android-app-internals)
5. [Server internals](#server-internals)
6. [Security model](#security-model)
7. [Timing reference](#timing-reference)
8. [Design decisions](#design-decisions)
9. [How failures are handled](#how-failures-are-handled)
10. [Known issues and ideas](#known-issues-and-ideas)

## Overview

Two programs talk over one TCP connection on the local network.

```mermaid
flowchart LR
  subgraph Phone["Android phone"]
    UI["Compose UI: touchpad, buttons, keyboard panels"]
    NET["Connection supervisor and writers"]
    UI --> NET
  end
  subgraph PC["Windows PC"]
    ANN["Announcer thread (mDNS)"]
    ACC["Accept loop"]
    CLI["One thread per connection"]
    INJ["Input injection (user32)"]
    ACC --> CLI --> INJ
  end
  ANN -. "_remotemouse._tcp" .-> NET
  NET -- "TCP, newline-delimited text" --> ACC
```

- **Phone:** one Kotlin activity (`MainActivity.kt`) with Jetpack Compose. It finds the PC, connects, pairs, and turns touches and key presses into text commands.
- **PC:** one Python script (`server.py`). It announces itself on the network, authenticates connections, and turns commands into real mouse and keyboard events using the Windows API through `ctypes`.

The protocol is plain text, one command per line. That keeps it easy to read in a log and easy to test with a few lines of Python.

## Connection lifecycle

### Handshake

```mermaid
sequenceDiagram
    participant Phone
    participant PC as PC server
    PC-->>Phone: announce _remotemouse._tcp (mDNS)
    Phone->>PC: TCP connect (3 s timeout)
    PC->>Phone: AUTH_CHALLENGE nonce
    Phone->>PC: AUTH_RESPONSE HMAC-SHA256(secret, nonce)
    PC->>Phone: AUTH_OK
    Note over PC: registers as the active connection, replacing any older one
    Phone->>PC: PING
    PC->>Phone: PONG
    Note over Phone: only now does it show connected
    loop every 3 s
        Phone->>PC: PING
        PC->>Phone: PONG
    end
    Phone->>PC: MOVE / TYPE / KEY ... (normal traffic)
```

`AUTH_OK` only means the secret was correct. The server sends it before it has registered the connection or started reading commands. The phone therefore waits for a `PONG`, which can only come from the server's command loop, before it treats the connection as established.

### Phone-side states

```mermaid
stateDiagram-v2
    [*] --> Searching
    Searching --> Connecting: PC located via mDNS
    Connecting --> Handshake: TCP connected
    Connecting --> Retrying: unreachable
    Handshake --> Connected: AUTH_OK then PONG
    Handshake --> Retrying: rejected, timeout or error
    Connected --> Retrying: closed, 10 s of silence, or write error
    Retrying --> Connecting: after 3 s
```

Discovery and connecting are separate jobs. Discovery only records the PC's address. A supervisor loop does the connecting and retrying. A repeated mDNS notification therefore cannot create duplicate sockets, and a changed PC address is picked up by the next retry.

## Wire protocol

Commands are UTF-8 text, one per line, terminated by `\n`. Only the first space splits the command word from its argument, so text containing spaces survives.

| Command | Direction | Meaning |
|---|---|---|
| `AUTH_CHALLENGE <hex>` | PC to phone | 16 random bytes, hex-encoded, sent on connect |
| `AUTH_RESPONSE <hex>` | phone to PC | HMAC-SHA256 of the challenge, keyed with the shared secret |
| `AUTH_OK` / `AUTH_FAIL` | PC to phone | Result of the handshake |
| `PING` / `PONG` | phone to PC / PC to phone | Liveness check and "the server is really processing us" proof |
| `MOVE <dx> <dy>` | phone to PC | Relative cursor movement in pixels |
| `LEFT_CLICK`, `RIGHT_CLICK` | phone to PC | Click |
| `SCROLL <n>` | phone to PC | Mouse wheel; sign gives direction |
| `TYPE <text>` | phone to PC | Type the text (may contain spaces) |
| `KEYCHAR <code>` | phone to PC | Press the key that types this character (a Unicode code point number) as a real key press, so it combines with held modifiers |
| `COMMANDS` | phone to PC | Ask for the list of shortcuts |
| `COMMANDS <json>` | PC to phone | The list, as one line of JSON: `id`, `name`, `icon`, `confirm` for each. Never the command lines |
| `RUN <id>` or `RUN <id> CONFIRM` | phone to PC | Run the listed command with that id. Commands marked `confirm` need the `CONFIRM` word |
| `RUN_OK <id>` / `RUN_ERR <id> <reason>` | PC to phone | The command was started, or why it was not |
| `BACKSPACE <n>` | phone to PC | Press Backspace n times |
| `ENTER` | phone to PC | Press Enter |
| `KEY <name>` | phone to PC | Press and release a special key: `ESC TAB WIN UP DOWN LEFT RIGHT F1`...`F12` |
| `KEYDOWN <mod>` / `KEYUP <mod>` | phone to PC | Hold or release a modifier: `CTRL ALT SHIFT` |

### Framing

TCP is a stream, not a list of messages. One `recv()` can return several commands glued together, or half of one. Both sides therefore keep a buffer, split it on `\n`, and handle each complete line. Early versions assumed one command per `recv()` and silently dropped fast movement; see the [development log](DEVLOG.md).

## Android app internals

### The outgoing queue

Everything the phone sends goes through one FIFO queue and one writer coroutine, so commands reach the socket in exactly the order they were issued. That matters for pairs such as `KEY F4` followed by `KEYUP ALT`, where the release must not overtake the key press.

```mermaid
flowchart LR
  K["Clicks, keys, text, heartbeat"] --> Q["outgoing queue (FIFO)"]
  T["Touch events, 60-120 per second"] --> C["pendingDx and pendingDy (atomic counters)"]
  T -- "queues at most one token" --> Q
  Q --> W["One writer coroutine"]
  C --> W
  W --> N["socket"]
```

Movement is coalesced so a fast swipe cannot flood the queue:

- Each touch event adds its movement to two atomic counters and queues at most one *move token*.
- When the writer reaches the token it takes everything accumulated and sends a single `MOVE`.
- When the network keeps up, every touch is sent almost immediately: no timer, no artificial delay. When it falls behind, the counters keep adding up, so nothing is lost; the cursor simply moves in larger steps.
- The token sits in the same queue as every other command, so movement made before a click is sent before it.

Two more rules of the writer:

- With no live connection, queued commands are dropped on purpose. A click made while disconnected must not fire seconds later, after reconnecting.
- If a write fails, the writer closes the socket. That wakes the supervisor's blocked read and it reconnects.

### Gestures

- **Tap:** a single finger whose total movement stayed under 20 px, with no second finger, counts as a left click.
- **Scroll:** two fingers; the vertical movement of their midpoint is multiplied by 3 and sent as `SCROLL`.
- Gestures use `awaitEachGesture`, which already provides the low-level pointer scope. Wrapping it in another `awaitPointerEventScope` does not compile.

### Connection supervisor

One long-lived coroutine loops forever:

1. If a PC address is known and there is no socket, connect with a 3 s timeout.
2. Run the handshake under a 5 s read timeout, then the `PING`/`PONG` confirmation.
3. Switch the read timeout to 10 s and start a heartbeat coroutine that sends `PING` every 3 s.
4. Block reading. Any `PONG` resets the 10 s timeout. EOF, an exception, or a timeout ends the session.
5. In `finally`: mark disconnected, close the socket, clear it, wait 3 s, loop.

A blocked read alone only notices a clean close or a reset. It does not notice a PC that lost power or a Wi-Fi link that vanished, because nothing arrives. The heartbeat plus the read timeout is what catches those.

When an attempt fails, the screen says why if it can tell: a rejected secret, a PC that connected but never finished the handshake (usually an old `server.py`), or lost contact.

### Keyboard

The keyboard button opens a panel docked at the bottom with a toolbar to switch between three panels.

- **Type:** a text field whose changes are diffed against the previous value. Ctrl, Alt and Shift toggles sit above it, so a shortcut is "tap Ctrl, type E" without leaving the panel.

  | Change seen | Sent |
  |---|---|
  | Characters added at the end | `TYPE <added text>` |
  | Characters added while a modifier is armed | `KEYCHAR <code>` for each, then the modifiers are released. They are not kept in the field |
  | Characters removed from the end | `BACKSPACE <count>` |
  | Anything else (autocorrect mid-word, paste, cursor edit) | `BACKSPACE <old length>`, then `TYPE <whole new text>` |

  A character typed while a modifier is armed is a shortcut key press, not text, so it is left out of the field. Otherwise a later Backspace would delete something on the PC that was never typed there.

- **Fn:** buttons for the special keys, sent as `KEY <name>`.
- **Mod:** Ctrl, Alt and Shift as toggles. Arming sends `KEYDOWN`. After the next key sent from any panel, every armed modifier is released with `KEYUP`, so none can stay stuck. Alt is also in the Fn grid so Alt+F4 does not need a panel switch.

**Layout.** The panel must stay above the on-screen keyboard. That needs three things together: edge-to-edge window insets in `onCreate`, `android:windowSoftInputMode="adjustResize"` in the manifest, and a bottom clearance of `max(98 dp, IME height)`. The 98 dp keeps it above the LEFT/RIGHT button row when the system keyboard is hidden (Fn and Mod panels). Using the maximum, instead of adding the two, avoids a dead gap above the keyboard.

### Command panel

The **Cmd** panel is a fourth panel in the same docked toolbar. The supervisor's reader no longer just waits for `PONG`: it passes every other line to a small handler, which turns `COMMANDS <json>` into the list of buttons and `RUN_OK` / `RUN_ERR` into a short message that fades after 3 s. The list is requested when the connection is established and again each time the panel opens, so edits to `commands.json` show up without reconnecting. Commands marked `confirm` open a dialog first and are then sent as `RUN <id> CONFIRM`.

## Server internals

### Threads

| Thread | Job |
|---|---|
| Main | Runs the tray icon (background mode) or waits for Ctrl+C (console mode) |
| Server | Accept loop; starts a thread per connection |
| Connection (one each) | Handshake, then the command loop for that phone |
| Announcer | Every 10 s checks the PC's IP and re-announces when it changes |

### Connections

- **Newest wins.** When a connection authenticates it becomes the active one and any older connection is closed. A phone that dropped off Wi-Fi can leave a dead connection the PC has not noticed; without this, that zombie would block the real phone's reconnects.
- **Idle timeout.** A connection that sends nothing for 15 s is dropped. The phone pings every 3 s, so a healthy one never trips it. TCP keepalive (15 s idle, 5 s interval) is set as a second safety net.
- **Held keys are released** when a connection ends, so a phone that disappears mid-combo cannot leave Ctrl, Alt or Shift stuck down on the PC.
- **A bad command does not end the session.** Parse errors are logged and the loop continues.

### Input injection

| What | How | Why |
|---|---|---|
| Cursor movement | `mouse_event` with `MOUSEEVENTF_MOVE` | One call and relative, so no read-then-write of the cursor position |
| Clicks, wheel | `mouse_event` | Simple and sufficient |
| Special keys, Backspace, Enter, modifiers | `keybd_event` with virtual-key codes | Real key codes, so they combine correctly with held modifiers |
| Typed text | `SendInput` with `KEYEVENTF_UNICODE` | Works for any character regardless of keyboard layout |
| Letters typed while a modifier is armed | `VkKeyScanW` to find the key, then `keybd_event` | A real key press, so it combines with held modifiers (Ctrl+E). It also presses Shift itself for a capital, unless Shift is already held |

Unicode injection does not behave like a physical key press, so it cannot take part in shortcuts. That is why the phone sends `KEYCHAR` instead of `TYPE` while a modifier is armed. `KEYCHAR` follows the PC's current keyboard layout; a character with no key on it is skipped.

### Command layer

A KDE Connect-style list of shortcuts the phone can trigger.

```mermaid
flowchart LR
  F["commands.json on the PC"] --> V["load and validate (on every request)"]
  P["Phone: COMMANDS"] --> V
  V --> L["COMMANDS json: id, name, icon, confirm"]
  L --> P
  P2["Phone: RUN id"] --> V
  V --> X["find the entry by id"]
  X --> R["run, open or built-in action"]
```

The key decision is **where the list lives**. It is on the PC, and the phone can only name an entry by `id`. The phone never sends a command line and never even receives one. So the pairing secret protects a list the PC's owner wrote, not arbitrary code execution.

- **Format.** Each entry has an `id`, a `name`, and exactly one of `run`, `open` or `action` (see the README for the fields). Entries with a mistake are skipped with a log line, and a missing or broken file simply means an empty list. Nothing in the file can crash the server.
- **Always fresh.** The file is read on every request, so edits apply immediately. Because the phone refers to entries by a stable `id`, not by position, editing the file while the phone is connected can never make it run a different command than the one it showed.
- **No shell by default.** `run` as a list starts the program directly, so there is no quoting to get wrong and no shell to inject into. A string is allowed and goes through the shell for people who want that.
- **Built-in actions** (`lock`, `sleep`, `hibernate`) call Windows directly. Sleep is not done through `rundll32`, because that route hibernates instead when hibernation is enabled. Actions run in a thread so the reply is not held up (sleep only returns once the PC wakes).
- **Confirmation is enforced by the server.** An entry marked `confirm` is refused unless the request carries `CONFIRM`. The phone shows a dialog and then sends it, but a buggy or hostile client cannot skip the step.
- **Fire and forget.** `RUN_OK` means the command was started. The server does not wait for it or capture its output.
- **Audit trail.** Every command that runs is written to the log.
- **Window handling.** Console programs are started without a window unless `console` is set, so a hidden background server doesn't flash windows.

### Running in the background

- Started by a Windows **Task Scheduler logon task**, not a Windows Service. A service runs in a session with no access to the user's desktop and could not move the mouse or type. The task runs `pythonw.exe` (no console window) in the user's own session.
- The task is created with battery and runtime defaults turned off (the defaults would stop it on battery power and after 72 hours) and with restart on failure.
- With no console, output goes to `%LOCALAPPDATA%\RemoteMouse\server.log`. A tray icon shows status in its tooltip and offers *Open log* and *Quit*. If the tray cannot start, the server keeps running without it.
- A named mutex makes a second copy exit quietly instead of fighting over port 5000.
- At login the PC may not have Wi-Fi yet and its IP can change later, so the announcer loop retries and re-announces instead of announcing once at startup.

## Security model

What it does:

- Every connection must answer a fresh random challenge with an HMAC-SHA256 keyed by the shared secret before any input is accepted.
- The secret is never transmitted, and each challenge is used once, so a recorded handshake cannot be replayed.
- A silent or malicious connection is dropped after 5 s and cannot hold up other connections.

What it does not do:

- It does **not encrypt** the traffic. Someone already capturing packets on the network can read keystrokes. Encryption would need TLS.
- The secret is a constant in the source on both sides. It is not entered at runtime and not stored securely.
- Anyone who has the secret can control the PC. There is no per-device approval.
- Anyone who has the secret can trigger every command in `commands.json`, including shut down and restart. The list is the real boundary, so keep it to what you are happy for a paired phone to do.
- Commands run with your normal Windows permissions, not as administrator.

## Timing reference

| Value | Where | Purpose |
|---|---|---|
| 3 s | Phone | TCP connect timeout |
| 5 s | Both | Handshake timeout |
| 3 s | Phone | Heartbeat interval; also the retry delay |
| 10 s | Phone | Silence after which the connection is declared dead |
| 15 s | Server | Silence after which a phone is dropped |
| 15 s / 5 s | Server | TCP keepalive idle time and probe interval |
| 10 s | Server | How often the announcer checks the PC's IP |

## Design decisions

| Decision | Why | Cost |
|---|---|---|
| Raw TCP with newline-delimited text | Low latency, tiny, easy to debug and to test | Framing has to be done by hand on both sides |
| One outgoing queue for every command, with coalesced movement | Guarantees order, one place to handle failed writes, and no added delay when the network is fast | A little more machinery than writing directly |
| Application-level heartbeat | Detects connections that die silently | A few bytes of traffic every 3 s |
| Phone waits for `PONG` before showing connected | `AUTH_OK` is not proof the server is processing the connection | One extra round trip when connecting |
| HMAC challenge-response, not a plain PIN | Nothing secret on the wire; replay-proof | More code than a PIN; still no encryption |
| Task Scheduler logon task, not a service | Input injection needs the user's interactive session | Starts at login, not at boot |
| Newest connection wins | A stale connection cannot block a returning phone | A second phone would kick the first one off |
| Commands defined on the PC and triggered by id | A leaked secret cannot become arbitrary code execution | Adding a command means editing a file on the PC, not on the phone |
| Server enforces `confirm`, not only the phone | A buggy or hostile client cannot fire shut down by accident | One more word in the protocol |
| Unicode `SendInput` for text, real key presses (`KEYCHAR`) while a modifier is armed | Normal typing supports any character and autocorrect; shortcuts need genuine key presses | Two code paths, and shortcuts follow the PC's keyboard layout |
| Sticky "arm then auto-release" modifiers | Fits a touchscreen; nothing stays stuck | Needs a second tap for combos |
| Docked panel, no modal or shadow | A shadowed modal read as "floating" and felt disconnected | Panel shares the screen with the touchpad |

## How failures are handled

| Situation | What happens |
|---|---|
| Server restarted | Phone sees the connection close, shows RECONNECTING, and reconnects once the PC announces again |
| Wi-Fi drops or the PC loses power silently | No `PONG` for 10 s, so the phone shows lost contact and retries every 3 s |
| Phone vanishes while Ctrl or Alt is armed | The server drops it after at most 15 s and releases the held keys |
| PC boots before Wi-Fi is ready | Announcer retries every 10 s and announces once a network appears |
| PC's IP changes | Announcer re-announces; the phone picks up the new address on its next retry |
| Old `server.py` still running | Phone times out in the handshake and says to run the latest server |
| Wrong secret | Server answers `AUTH_FAIL` and closes; phone shows the pairing message |
| A stranger connects and says nothing | Dropped after 5 s; thread per connection means nobody else waits |
| A write to the PC fails | The writer closes the socket, so the phone reconnects instead of carrying on with a dead connection |
| Malformed command | Logged and skipped; the session continues |
| Tray icon fails to start | Logged; the server keeps serving |
| Second copy launched | Exits quietly (named mutex) |

## Known issues and ideas

Known issues:

- **Commands are fire and forget.** `RUN_OK` means the program was started, not that it did what you wanted. There is no output or exit status.
- **Commands are edited on the PC.** There is no editor on the phone, on purpose (see Design decisions).
- **Secret in source.** Both sides hardcode the secret. A first-run pairing screen that stores it would be better.
- **Partial UTF-8 at packet boundaries.** The server decodes each packet separately, so a multi-byte character split across two packets could be damaged. An incremental decoder would fix it.
- **Duplicate files in the tree.** Any stray copy of `MainActivity.kt` inside the source folder breaks the build (duplicate declarations).

Ideas not built yet:

- Two-finger tap for right-click, and press-and-hold to drag.
- Media and volume keys.
- TLS for encryption, with the secret protecting enrolment.
- A `tests/` folder with the scripted server tests.
- A Linux or macOS server.
