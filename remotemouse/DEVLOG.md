# Development log

The story of how RemoteMouse got to its current design: what went wrong, what was tried, and what was learned. The design itself is described in [ARCHITECTURE.md](ARCHITECTURE.md).

> **About this log.** Earlier prototype folders (roughly 15 to 16 versions) were lost when a PC "free up space" tool emptied the Downloads folder, so there is no commit history for the early work. This log was reconstructed afterwards from the notes and conversation of the development sessions. Dates are left out on purpose; add them from your own memory where you know them. The entries are in the order things happened.

## Starting point

A single-activity Compose app that:

- discovered the PC with Android's network service discovery (mDNS),
- opened one TCP socket,
- sent one text line per action (`MOVE x y`, `LEFT_CLICK`, `SCROLL n`),

and a Python script that read those lines and moved the cursor with `GetCursorPos` and `SetCursorPos`.

## 1. A merge accident that would not compile

**Problem.** The build failed. A newer version of the touchpad gesture code had been pasted inside an older copy of the same block, leaving a second `.pointerInput(Unit) { ... }` nested inside the first.

**Cause.** `pointerInput` is an extension of `Modifier`. It cannot be called from inside another `pointerInput` block, so the file did not parse.

**Fix.** Keep one clean `pointerInput` with one `sendCommand` helper.

**Lesson.** Replace whole blocks instead of pasting new code on top of old, and compile after every change.

## 2. "Restricted suspending functions" error

**Problem.** The next build failed with an error about restricted suspending functions at the call to `awaitPointerEventScope`.

**Cause.** `awaitEachGesture` already provides the low-level pointer scope. Calling `awaitPointerEventScope` inside it opens a second restricted scope from within the first, which Kotlin forbids.

**Fix.** Remove the inner wrapper and call `awaitFirstDown` and `awaitPointerEvent` directly.

**Lesson.** Read what scope a helper already hands you before wrapping it.

## 3. Hunting the lag

**Problem.** Movement did not feel smooth. The suspicion was the architecture: every touch event launched a coroutine and wrote to the socket.

**First attempt.**

- Set `tcpNoDelay` so the operating system stops batching small writes.
- Accumulate movement and send it from one writer coroutine.
- The writer ran on a timer, waking every 8 ms.

**Pushback.** The timer adds up to 8 ms of latency even when nothing needs batching, and touchscreens already report at about the same rate, so it saved little. It was replaced by an event-driven design: a conflated channel wakes the writer immediately, and batching happens only when the writer is genuinely busy.

**The real cause.** Sharing the server code showed it. The server assumed one command per `recv()`. TCP does not promise that. During fast movement several `MOVE` lines arrived glued together, the "is this exactly three words" check failed, and the whole batch was silently thrown away. Nothing was logged.

**Fix.** Buffer incoming bytes, split on newlines, and process each complete line. The result was described as "amazing".

**Smaller changes made at the same time.**

- Relative `mouse_event` moves instead of reading and then setting the cursor position (one call instead of two).
- Removed the per-move `print` from the hot path.

**Lessons.**

- Diagnose before optimising. The client changes were tidy but the server bug was the real problem.
- TCP is a byte stream. Frame your messages.
- Do not add a delay without a reason, and be willing to be challenged on it.

## 4. A pop-up keyboard

**Goal.** Type on the PC from the phone.

**Design.**

- A text field whose changes are compared with the previous value. Appended text is sent as `TYPE`, deletions as `BACKSPACE`, and anything unusual (autocorrect, paste) as "delete everything, retype everything".
- The server used to split every line on whitespace, which breaks typed text containing spaces. It now splits off only the command word.
- Text is typed with `SendInput` and `KEYEVENTF_UNICODE`, which handles any character without knowing the keyboard layout.
- The socket-writing code, which existed as three separate copies (touchpad, LEFT button, RIGHT button), was merged into one shared `sendCommand` that the keyboard reuses.

**Lesson.** Typed text and "real" key presses are different things on Windows. This choice later limited Ctrl shortcuts (see 6).

## 5. The typing field hidden by the keyboard

**Problem.** The Android keyboard covered the field that showed what was being typed.

**Cause.** By default the system keyboard simply draws over the bottom of the screen and Compose is not told its height.

**Fix, in three parts that all had to be present.**

1. Edge-to-edge window insets in `onCreate`.
2. `android:windowSoftInputMode="adjustResize"` in the manifest.
3. A modifier that adds the keyboard's real height as bottom padding.

**Lesson.** Compose can only avoid the keyboard if the window actually reports it.

## 6. PC keys: Fn, Win, Ctrl

**Problem.** A phone keyboard has no Esc, Tab, Win key, function keys or modifiers.

**Design.**

- A panel of special keys (Esc, Tab, Win, arrows, F1-F12) sent as `KEY <name>` using real virtual-key codes.
- Ctrl, Alt and Shift as "armed" toggles: arming holds the key down on the PC, and the next key releases it. This matches a touchscreen and avoids stuck keys.

**Limitation found at design time.** Armed modifiers combine correctly with the special-keys panel but not reliably with letters typed in the text field, because those go through Unicode injection (see 4). This is documented in the README rather than hidden. It was fixed later; see 16.

## 7. Choosing between panels, and a compile error

**Inspiration.** A screenshot of a commercial remote-control app showed a toolbar that picks one panel at a time. The idea was adopted: a toolbar with Type, Fn and Mod, showing only the chosen panel instead of stacking everything.

**Problem.** Build error: functions that call composable functions must themselves be marked `@Composable`. A small helper that chose button colours had called `ButtonDefaults.buttonColors()` without the annotation.

**Lesson.** Anything that calls a composable becomes composable.

## 8. "The Mod button does nothing"

**Problem.** Switching to Mod made the system keyboard disappear and the panel seemed to vanish.

**Cause.** Panel position depended only on the keyboard's height. With the keyboard hidden that height is zero, so the panel dropped to the bottom of the screen, on top of the LEFT/RIGHT button row.

**Fix.** Always keep a fixed clearance above the button row. This was first added to the keyboard height, which left a dead gap, and was later changed to `max(98 dp, keyboard height)`.

**Also.** Alt was added to the Fn grid, so Alt+F4 became two taps in one panel.

**Lesson.** Test the state where the thing you rely on is absent (here, no keyboard).

## 9. A "pop-up" that floated

**Attempt.** A request for "a panel that pops" was read as a modal: a dimmed full-screen layer behind a card with a shadow.

**Result.** The panel "just floats there". It worked but felt disconnected from the screen.

**Resolution.** The dimming layer and the shadow were removed, and the panel went back to being docked flush at the bottom with the same panel switcher.

**Lesson.** A shadow is a visual signal for "floating above the surface". When a screenshot of the result is available, look at it before iterating again.

## 10. Auto-reconnect and pairing

**Chosen next.** Of four candidate features, auto-reconnect and pairing security were picked.

**Reconnect design.**

- Discovery only records the PC's address. A separate supervisor loop connects and retries. This also fixed a latent problem where repeated discovery notifications could open duplicate sockets.
- Connection attempts have a 3 s timeout, so an unreachable PC does not stall the retry loop.

**Pairing design.**

- A plaintext PIN would stop casual abuse but can be sniffed. Instead the server sends a random challenge and the phone replies with an HMAC of it, so the secret itself never goes on the wire and a recording cannot be replayed.
- The server times out an unanswered handshake. At that point it handled one connection at a time, so a silent stranger could otherwise have locked the real phone out.
- The limits were stated up front: this controls who can connect but does not encrypt the traffic.

## 11. The connect-and-drop loop

**Problem.** The server log showed the phone connecting and being dropped, over and over.

**Cause.** Not a code bug. The PC was still running the old `server.py`, which has no pairing. The new app waited 5 s for a challenge that never came, gave up, and retried. The old log line `Connected:` gave it away; the new server never prints it.

**Fix.** The app now says why it cannot connect: a rejected secret, a PC that connected but never completed the handshake ("is the latest server.py running?"), or lost contact.

**Lesson.** When two programs must be updated together, make a version mismatch visible instead of leaving it as an endless silent loop.

## 12. Making the server always on

**Goal.** Start with Windows and stay running in the background, like a desktop companion app.

**Decisions and discoveries.**

- **Not a Windows Service.** Services run in a session with no access to the user's desktop, so they cannot move the mouse. A Task Scheduler logon task runs the server in the user's own session instead.
- **Task defaults.** Tasks created the quick way default to "do not run on battery" and "stop after 72 hours", which is wrong for a laptop server. The installer turns both off and adds restart on failure. Two installer approaches existed (PowerShell and `schtasks.exe`); the PowerShell one was kept for these settings.
- **Tray icon and log file.** With no window, a tray icon is the way to quit and a log file is the way to see what happened.
- **Single instance.** A named mutex stops a second copy from fighting over the port.
- **Network at login.** The old code announced the PC once at startup and crashed with no network. An announcer thread now retries and re-announces when the IP changes.
- **One connection at a time was fragile.** A phone that drops off Wi-Fi can leave a dead connection the PC has not noticed, blocking the real phone's retries. Each connection now has its own thread and the newest authenticated connection replaces the old one.
- **Stuck keys.** If the phone vanished while Ctrl was armed, the PC kept it held down. Held modifiers are now released when a connection ends.

## 13. "Connected" was not proof of anything

**Observation.** The phone showed connected as soon as it received `AUTH_OK`, before the server had confirmed it was processing the connection.

**Findings.**

1. That gap is small and loses nothing, because anything sent waits in the TCP buffer.
2. It exposed a bigger mistake. An earlier note claimed a blocked read "reliably" detects a dead connection. That is only true for a clean close or a reset. If the PC loses power or Wi-Fi vanishes, nothing arrives and the read blocks forever, so the app would show connected while commands went nowhere.

**Fix.** A heartbeat. The phone sends `PING` every 3 s, and the server answers `PONG` from its command loop. The phone shows connected only after the first `PONG`, and treats 10 s of silence as a dead connection. The server drops a phone that is silent for 15 s.

**Also fixed.** A command bundled in the same packet as the auth response used to wait for the next packet before running.

**Lesson.** Measure liveness at the level you care about. "The socket exists" is not "the other side is working".

## 14. "It's not working", and a quiet failure

**Problem.** A report of "not working" with no detail.

**What helped.** The on-screen failure messages from entry 11 and the log file turned a vague report into a short checklist.

**A hole closed.** If the tray icon failed to start, the background server used to exit silently, which looks exactly like "nothing works". It now logs the error and keeps serving.

## 15. Version control, and losing the prototypes

**What happened.** The earlier prototype folders were deleted by a cleanup tool in one click, not into the Recycle Bin. Searching afterwards showed other people reporting the same behaviour.

**Moving to Git.** Several things about Git were new and are worth recording:

- Git compares file **contents**, never size or date. Files that look identical are identical, so Git sees no change.
- Downloads from the chat all gave the same file: the latest one. There was no "old" and "new" copy to compare.
- "Nothing to commit" means the working folder already matches the last commit.
- A stray copy such as `MainActivity-new.kt` inside the source folder breaks the build, because both files declare the same class. It should be deleted, not committed.
- Naming files in `git add` is safer than `git add .`.

**Lessons.**

- Do not keep a project in Downloads, where cleanup tools look.
- Commit often and **push**; the push is what makes the backup real.
- A version history in Git replaces folders called "prototype 1" to "prototype 16".

## 16. Shortcuts like Ctrl+E did not work

**Problem.** Ctrl plus a letter (Ctrl+E, and every other letter) did nothing useful.

**Cause.** Letters typed in the text field reach the PC as injected Unicode characters (entry 4). Windows treats those as text input, not as key presses, so a held Ctrl does not turn them into a shortcut. The limitation had been spotted at design time (entry 6) and written down, but it made shortcuts effectively unusable.

**Fix.** While a modifier is armed, the phone sends each typed character as `KEYCHAR <code>` instead of `TYPE`. The server asks Windows which key produces that character on the PC's current keyboard layout (`VkKeyScanW`) and presses it as a real key. If the layout needs Shift for the character (a capital), the server presses Shift itself, but only if it is not already held, and lets go of only what it pressed.

**Details that mattered.**

- A character typed as a shortcut is not kept in the text field. Otherwise a later Backspace would delete something on the PC that was never typed there.
- Ctrl, Alt and Shift toggles were added to the Type panel. Switching to the Mod panel hides the on-screen keyboard, so "arm Ctrl, then type E" would have meant switching panels and back.

**Lesson.** Writing a limitation down is not the same as fixing it. Revisit the ones that block real use.

## 17. Commands could be sent out of order

**Problem.** Movement had a single writer, but every other command was written from its own short coroutine. Two commands sent back to back, such as `KEY F4` followed by `KEYUP ALT` for Alt+F4, were almost always written in order but nothing guaranteed it. A failed write was also only printed and ignored.

**Fix.** One FIFO queue and one writer coroutine for everything, including the heartbeat. Movement still coalesces: touch events add to counters and queue at most one token, and the writer turns the token into a single `MOVE`. Commands queued while disconnected are dropped on purpose, and a failed write closes the socket so the phone reconnects.

**Lesson.** If order matters, make it a property of the design (one queue) instead of something that is usually true.

## 18. Typed spaces were being thrown away

**Problem.** Found while designing entry 16, not reported by anyone. The server removed whitespace from both ends of every received line. Typing a space on its own arrives as `TYPE` followed by a space, which became just `TYPE` and typed nothing. A trailing space was lost the same way. Phone keyboards usually send a space as its own keystroke, so words typed one at a time would have run together.

**Why it was missed.** The earlier test sent text with a space in the middle, which worked. Nobody tested a lone space or a trailing space.

**Fix.** Only the line ending is removed. A new test covers lone, leading, trailing and inner spaces, and Windows-style line endings.

**Lesson.** Test the edges of text: empty, a single space, and spaces at the start and end.

## 19. A command layer

**Request.** A collection of shortcuts to open things, shut down and so on, like KDE Connect's "run command".

**The decision that shaped it.** Where does the list live? If the phone could send command lines, anyone who got the pairing secret could run anything on the PC. So the list lives in a file on the PC and the phone can only ask for an entry by `id`. It never even receives the command lines. With that, a leaked secret can only do what the PC's owner chose to list.

**Details that mattered.**

- Entries are referenced by a stable `id`, not by position, so editing the file while the phone is connected cannot make the phone run a different command from the one it showed.
- The file is re-read on every request, and a bad entry or a broken file is skipped, never fatal.
- Dangerous entries are marked `confirm`. The phone shows a dialog, but the server also refuses them without the confirmation, so the check does not depend on the phone behaving.
- Programs start from a list of arguments, not through a shell, so there is no quoting to get wrong.
- Sleep calls Windows directly. The well-known `rundll32` shortcut hibernates instead of sleeping when hibernation is enabled.
- The toolbar needed tighter buttons to fit a fifth entry.

**A test that was wrong.** The first version of the "list never reveals the command lines" check failed on the word `shutdown`. That is the command's *id*, which is meant to be visible. The check was rewritten to say what actually matters: each entry has exactly the four public fields, and none of the command lines appear.

**Lesson.** Decide who holds the power before building the feature. And when a test fails, ask whether the test or the code is wrong before changing either.

## Lessons, in short

1. Diagnose before optimising. The biggest speed-up was a server bug, not a client rewrite.
2. TCP is a stream. Frame your messages.
3. Make failures visible. A silent loop costs hours; an on-screen reason costs a minute.
4. Test the state where something you rely on is missing: no keyboard, no network, no old server.
5. Measure liveness where it matters, with a heartbeat, and do not trust a socket that merely exists.
6. Keep two programs that must match easy to tell apart, so a version mismatch is obvious.
7. Back up with Git from the start, and push.
8. Test the boundaries of text input (empty, one space, leading and trailing whitespace), and fix limitations that block real use instead of only documenting them.
9. When the phone is given power over the PC, keep the list of what it may do on the PC, so the pairing secret is not the only protection.

## Open items

See [Known issues and ideas](ARCHITECTURE.md#known-issues-and-ideas) in the architecture document.
