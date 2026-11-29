RemoteMouse 🖱️

Turn your Android phone into a wireless mouse and keyboard for your Windows PC.

RemoteMouse is a personal Android-to-PC remote control project built with Kotlin, Jetpack Compose, and Python. It uses a local network connection to let your phone control your computer through a touchpad, mouse buttons, and an on-screen keyboard.

The project focuses on automatic device discovery, reliable communication, and a lightweight user experience without relying on third-party subscription services.

✨ Features

Touchpad

- One-finger movement for controlling the PC cursor.
- Two-finger gestures for vertical scrolling.
- Tap-to-click functionality.
- Separate left and right mouse buttons.
- Movement events are accumulated and coalesced to reduce unnecessary network writes.

Keyboard

- Text input from the Android keyboard.
- Special keys including Esc, Tab, Windows, arrow keys, and F1–F12.
- Modifier keys: Ctrl, Alt, and Shift.
- Modifier combinations such as Alt + F4.
- Automatic modifier release to prevent stuck keys.

Connectivity

- Automatic PC discovery using mDNS / Android Network Service Discovery (NSD).
- TCP communication over the local network.
- Automatic reconnection when the connection drops.
- Connection heartbeat using PING/PONG messages.
- Challenge-response authentication using HMAC-SHA256.
- Supports changing PC IP addresses through rediscovery.

🏗️ Architecture

RemoteMouse uses a client-server architecture.

          ANDROID PHONE
        ┌─────────────────┐
        │  Kotlin /       │
        │  Jetpack Compose│
        │                 │
        │  Touchpad       │
        │  Mouse Buttons  │
        │  Keyboard       │
        └────────┬────────┘
                 │
           mDNS Discovery
                 │
                 ▼
        ┌─────────────────┐
        │   Local Network │
        │    TCP : 5000   │
        └────────┬────────┘
                 │
                 ▼
             WINDOWS PC
        ┌─────────────────┐
        │   Python Server │
        │                 │
        │  Authentication│
        │  Command Parser │
        │  Input Control  │
        └─────────────────┘

Communication protocol

The Android client sends newline-delimited commands over TCP.

Command| Purpose
"MOVE dx dy"| Move the mouse cursor
"SCROLL amount"| Scroll vertically
"LEFT_CLICK"| Left mouse click
"RIGHT_CLICK"| Right mouse click
"TYPE text"| Type text
"BACKSPACE count"| Delete characters
"KEY key"| Press a special key
"KEYDOWN key"| Hold a modifier
"KEYUP key"| Release a modifier
"ENTER"| Press Enter
"PING"| Check connection health

The server responds to heartbeat requests with "PONG".

🔐 Authentication

The connection uses a challenge-response authentication mechanism.

1. The PC server generates a random challenge.
2. The Android client signs the challenge using HMAC-SHA256.
3. The server verifies the response.
4. The connection is accepted only when authentication succeeds.

The shared secret is never transmitted directly over the network.

Important: Change the placeholder secret in both the Android application and Python server before using the project. Both values must match.

This authentication mechanism does not encrypt the TCP connection. Use RemoteMouse on a trusted local network.

🛠️ Technologies

Android

- Kotlin
- Jetpack Compose
- Android Network Service Discovery (NSD)
- Kotlin Coroutines
- Java TCP Sockets
- HMAC-SHA256

PC Server

- Python
- TCP Sockets
- Windows input control

🚀 Getting Started

Requirements

- Android device.
- Windows PC.
- Both devices connected to the same local network.
- Android Studio for building the application.
- Python installed on the PC.

1. Clone the repository

git clone https://github.com/Akbari-Girma/RemoteMouse.git
cd RemoteMouse

2. Configure authentication

Set your own shared secret in:

- Android: "MainActivity.kt" → "pairingSecret"
- Python: "server.py" → "SHARED_SECRET"

Both values must match.

3. Start the PC server

Run the Python server on your Windows PC:

python server.py

Make sure Windows Firewall allows the server to accept connections on TCP port "5000".

4. Run the Android application

1. Open the project in Android Studio.
2. Allow Gradle to synchronize.
3. Build and install the application on your Android device.
4. Connect both devices to the same local network.
5. Start the PC server.
6. Open RemoteMouse and wait for automatic discovery and connection.

📌 Project Status

RemoteMouse is an actively developed personal project.

The current prototype implements the core remote-control experience, including touchpad gestures, keyboard input, automatic discovery, authentication, and connection recovery.

Future development may include:

- Improved touchpad gesture handling.
- Additional keyboard functionality.
- Better connection and error handling.
- UI and usability improvements.
- Further security enhancements.

🎯 Project Goal

The goal of RemoteMouse is to build a lightweight, practical remote-control tool while exploring real-world networking concepts such as TCP communication, service discovery, authentication, concurrency, and client-server architecture.

---

Built with Kotlin, Jetpack Compose, and Python.
