package com.example.remotemouse

import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.os.Bundle

import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent

import androidx.compose.foundation.background
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.ime
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions

import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton

import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalSoftwareKeyboardController
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp

import androidx.core.view.WindowCompat

import com.example.remotemouse.ui.theme.RemoteMouseTheme

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch

import java.io.IOException
import java.net.InetSocketAddress
import java.net.Socket
import java.net.SocketTimeoutException
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger

import org.json.JSONArray

import javax.crypto.Mac
import javax.crypto.spec.SecretKeySpec


// Which single panel of the pop-up keyboard is currently showing -
// only one at a time, picked from the toolbar, instead of stacking
// the text field, special keys, and modifiers all at once.
enum class KeyboardPanel { TEXT, SPECIAL, MODIFIERS, COMMANDS }


// One shortcut from the PC's commands.json. The phone only ever sees the
// name and icon - never the command line - and asks for it by id.
data class ServerCommand(
    val id: String,
    val name: String,
    val icon: String,
    val confirm: Boolean
)


// Thrown when the PC answers the pairing challenge but refuses us - kept
// separate from other IOExceptions so the screen can say what's wrong
// instead of just looping silently.
class PairingRejectedException(message: String) : IOException(message)


class MainActivity : ComponentActivity() {

    // Zeroconf / mDNS service
    private val serviceType = "_remotemouse._tcp."

    // Must exactly match SHARED_SECRET in server.py (case-sensitive).
    // Proven via a challenge-response handshake on every connection -
    // the secret itself is never sent over the network, only proof
    // you know it, which changes every time.
    private val pairingSecret = "change-this-to-your-own-secret".toByteArray()

    // Discovered PC information. @Volatile because it's written from
    // the NSD callback thread and read from the connection supervisor
    // loop's background thread - without it, the supervisor could
    // keep seeing a stale/null value indefinitely.
    @Volatile private var discoveredIp: String? = null
    @Volatile private var discoveredPort: Int = 5000

    // TCP connection
    @Volatile private var socket: Socket? = null

    // NSD manager + listener, kept so we can stop discovery in onDestroy
    private var nsdManager: NsdManager? = null
    private var discoveryListener: NsdManager.DiscoveryListener? = null

    // EVERYTHING sent to the PC goes through this one queue and one writer
    // coroutine, in the order it was queued. Movement used to be the only
    // thing with a single writer; every other command was written from its
    // own short coroutine, so two commands sent back to back (KEY F4, then
    // KEYUP ALT) could in theory reach the socket in the wrong order.
    private val outgoing = Channel<String>(Channel.UNLIMITED)

    // Movement is still coalesced so a fast swipe doesn't flood the queue:
    // touch events add to these counters and queue at most ONE token; when
    // the writer reaches that token it sends everything accumulated so far
    // as a single MOVE. If the writer is busy, deltas just keep adding up -
    // bursts coalesce under real backpressure, with no added latency
    // otherwise. A token's position in the queue also keeps movement in
    // order with the clicks and keys queued around it.
    private val pendingDx = AtomicInteger(0)
    private val pendingDy = AtomicInteger(0)
    private val moveQueued = AtomicBoolean(false)
    private val moveToken = "\u0000move"

    private fun queueMove(dx: Int, dy: Int) {
        pendingDx.addAndGet(dx)
        pendingDy.addAndGet(dy)

        if (moveQueued.compareAndSet(false, true)) {
            outgoing.trySend(moveToken)
        }
    }


    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        // Let Compose see real IME insets (so WindowInsets.ime below
        // actually reflects the on-screen keyboard's height) instead of
        // the system just drawing the keyboard as an opaque overlay
        // Compose can't see.
        WindowCompat.setDecorFitsSystemWindows(window, false)

        setContent {
            RemoteMouseTheme {

                var connected by remember {
                    mutableStateOf(false)
                }

                // Flips true the first time we connect, and stays true -
                // lets the label say RECONNECTING after a drop instead
                // of looking identical to the very first connect.
                var hasConnectedOnce by remember {
                    mutableStateOf(false)
                }

                // Why the last connection attempt failed, when we can tell
                // (shown under the status text). Null = nothing specific.
                var connectionHint by remember {
                    mutableStateOf<String?>(null)
                }

                // The PC's list of shortcuts (fetched when connected and
                // whenever the Cmd panel opens), a short result message,
                // and a command waiting for the user to confirm it.
                var commandList by remember {
                    mutableStateOf<List<ServerCommand>>(emptyList())
                }

                var commandStatus by remember {
                    mutableStateOf<String?>(null)
                }

                var pendingCommand by remember {
                    mutableStateOf<ServerCommand?>(null)
                }

                var showKeyboard by remember {
                    mutableStateOf(false)
                }

                var typedText by remember {
                    mutableStateOf("")
                }

                var keyboardPanel by remember {
                    mutableStateOf(KeyboardPanel.TEXT)
                }

                val keyboardFocusRequester = remember { FocusRequester() }
                val softKeyboardController = LocalSoftwareKeyboardController.current

                val scope = rememberCoroutineScope()

                // Shared by the touchpad, the mouse buttons, and the
                // keyboard field - one place that writes to the socket.
                fun sendCommand(command: String) {
                    // Queued, not written here: the single writer below
                    // sends commands in exactly the order they arrive.
                    outgoing.trySend(command)
                }

                // Lines the PC sends back besides PONG: the list of shortcuts
                // and the result of running one.
                fun handleServerLine(line: String) {
                    when {

                        line.startsWith("COMMANDS ") -> {
                            try {
                                val array = JSONArray(line.removePrefix("COMMANDS "))

                                val parsed = (0 until array.length()).map { i ->
                                    val o = array.getJSONObject(i)

                                    ServerCommand(
                                        id = o.getString("id"),
                                        name = o.getString("name"),
                                        icon = o.optString("icon", ""),
                                        confirm = o.optBoolean("confirm", false)
                                    )
                                }

                                runOnUiThread { commandList = parsed }

                            } catch (e: Exception) {
                                e.printStackTrace()
                            }
                        }

                        line.startsWith("RUN_OK ") -> {
                            val id = line.removePrefix("RUN_OK ").trim()
                            val name = commandList.firstOrNull { it.id == id }?.name ?: id

                            runOnUiThread { commandStatus = "Sent: $name" }
                        }

                        line.startsWith("RUN_ERR ") -> {
                            val detail = line.removePrefix("RUN_ERR ")

                            runOnUiThread { commandStatus = "Failed: $detail" }
                        }
                    }
                }

                // Let the result message disappear by itself.
                LaunchedEffect(commandStatus) {
                    if (commandStatus != null) {
                        delay(3000)
                        commandStatus = null
                    }
                }

                // Modifier keys currently "held down" on the PC (CTRL /
                // ALT / SHIFT). These combine correctly with the special
                // keys panel below, since both go through real Windows
                // virtual-key codes - but NOT reliably with letters typed
                // in the text field, since that path injects Unicode
                // characters directly rather than going through the
                // normal key-combo pathway most apps listen for. Either
                // way, they always get released after the next keypress
                // so nothing is ever left stuck down.
                val armedModifiers = remember { mutableStateListOf<String>() }

                fun releaseArmedModifiers() {
                    if (armedModifiers.isNotEmpty()) {
                        for (mod in armedModifiers) {
                            sendCommand("KEYUP $mod")
                        }
                        armedModifiers.clear()
                    }
                }

                fun toggleModifier(name: String) {
                    if (armedModifiers.contains(name)) {
                        armedModifiers.remove(name)
                        sendCommand("KEYUP $name")
                    } else {
                        armedModifiers.add(name)
                        sendCommand("KEYDOWN $name")
                    }
                }

                fun sendSpecialKey(name: String) {
                    sendCommand("KEY $name")
                    releaseArmedModifiers()
                }


                LaunchedEffect(Unit) {

                    // Discovery only records where the PC currently is.
                    // It no longer dials a connection itself - that's the
                    // supervisor's job below - so a repeated NSD
                    // notification just overwrites two fields instead of
                    // spawning duplicate competing sockets, and an IP
                    // change (e.g. DHCP renewal) gets picked up by the
                    // next reconnect automatically.
                    discoverRemoteMouse { ip, port ->
                        println("RemoteMouse located at $ip:$port")
                        discoveredIp = ip
                        discoveredPort = port
                    }

                    // The one writer: a long-lived loop, independent of any
                    // single connection, that sends everything in the order
                    // it was queued (clicks, keys, text, pings and the
                    // coalesced movement).
                    //
                    // With no live socket (never connected yet, or between
                    // a drop and the next reconnect) queued commands are
                    // dropped on purpose: a click made while disconnected
                    // must not fire seconds later after reconnecting.
                    //
                    // If a write fails the connection is dead, so the socket
                    // is closed. That wakes the supervisor's blocked read
                    // and it reconnects - previously a failed write was
                    // only printed and ignored.
                    scope.launch(Dispatchers.IO) {

                        for (cmd in outgoing) {

                            val line: String? =
                                if (cmd == moveToken) {

                                    // Must happen even when disconnected, or
                                    // the flag would stay set and movement
                                    // would never be queued again.
                                    moveQueued.set(false)

                                    val dx = pendingDx.getAndSet(0)
                                    val dy = pendingDy.getAndSet(0)

                                    if (dx != 0 || dy != 0) "MOVE $dx $dy" else null

                                } else {
                                    cmd
                                }

                            if (line == null) continue

                            val sock = socket ?: continue

                            try {

                                sock.getOutputStream().write("$line\n".toByteArray())

                            } catch (e: Exception) {

                                e.printStackTrace()

                                try {
                                    sock.close()
                                } catch (e2: Exception) {
                                    e2.printStackTrace()
                                }
                            }
                        }
                    }

                    // Connection supervisor: keeps retrying forever, so a
                    // dropped connection (PC asleep, Wi-Fi blip, server
                    // restarted) recovers on its own instead of needing
                    // the app force-closed and reopened.
                    scope.launch(Dispatchers.IO) {

                        while (isActive) {

                            val ip = discoveredIp
                            val port = discoveredPort

                            if (ip != null && socket == null) {

                                val sock = Socket()
                                var tcpConnected = false
                                var paired = false

                                try {

                                    // Bounded connect: an unreachable host
                                    // would otherwise block for the OS
                                    // default (potentially very long),
                                    // making "retry every few seconds"
                                    // much slower than it sounds.
                                    sock.connect(InetSocketAddress(ip, port), 3000)
                                    tcpConnected = true

                                    // Disable Nagle's algorithm: without
                                    // this, small writes like our MOVE/CLICK
                                    // commands get batched/delayed by the OS
                                    // instead of going out immediately.
                                    sock.tcpNoDelay = true

                                    // Handshake must finish quickly or it's
                                    // treated as a failed attempt.
                                    sock.soTimeout = 5000

                                    val reader = sock.getInputStream().bufferedReader()
                                    val output = sock.getOutputStream()

                                    // --- Pairing handshake ---
                                    // Server sends a random nonce; we prove we
                                    // know the shared secret by signing it.
                                    // The secret itself never goes on the wire.
                                    val challengeLine = reader.readLine()
                                        ?: throw IOException("Connection closed during handshake")

                                    val challengeParts = challengeLine.split(" ")

                                    if (challengeParts.size != 2 ||
                                        challengeParts[0] != "AUTH_CHALLENGE"
                                    ) {
                                        throw IOException(
                                            "Unexpected handshake message: $challengeLine"
                                        )
                                    }

                                    val response = hmacSha256Hex(
                                        pairingSecret,
                                        hexToBytes(challengeParts[1])
                                    )

                                    output.write("AUTH_RESPONSE $response\n".toByteArray())
                                    output.flush()

                                    val authResult = reader.readLine()

                                    if (authResult != "AUTH_OK") {
                                        throw PairingRejectedException(
                                            "Pairing rejected (got: $authResult) - " +
                                                "check pairingSecret matches SHARED_SECRET in server.py"
                                        )
                                    }

                                    // AUTH_OK only means the password was
                                    // accepted. The server sends it BEFORE it has
                                    // registered this connection or started reading
                                    // commands, so it isn't proof anyone is
                                    // processing us yet. Don't call it connected
                                    // until the server answers a PING - a PONG can
                                    // only come from its command loop. (Still under
                                    // the 5s handshake timeout.)
                                    output.write("PING\n".toByteArray())
                                    output.flush()

                                    val pong = reader.readLine()

                                    if (pong != "PONG") {
                                        throw IOException(
                                            "Server didn't confirm the session (got: $pong)"
                                        )
                                    }

                                    paired = true

                                    // From here silence means trouble: the
                                    // heartbeat below makes the server answer every
                                    // few seconds, so 10s of nothing = the
                                    // connection is dead, even if the OS hasn't
                                    // noticed. (A blocked read alone only wakes up
                                    // for a clean close or a reset - not when the PC
                                    // loses power or Wi-Fi vanishes.)
                                    sock.soTimeout = 10000

                                    socket = sock

                                    runOnUiThread {
                                        connected = true
                                        hasConnectedOnce = true
                                        connectionHint = null
                                    }

                                    println("Connected and paired with RemoteMouse at $ip:$port")

                                    // Heartbeat: the server replies PONG to
                                    // each PING, which is what keeps the read
                                    // timeout below from firing on a healthy
                                    // connection.
                                    val heartbeat = launch {
                                        while (isActive) {
                                            delay(3000)

                                            // Same ordered queue as everything
                                            // else. If the write fails, the
                                            // writer closes the socket, which
                                            // wakes the blocked read below.
                                            outgoing.trySend("PING")
                                        }
                                    }

                                    // Fetch the PC's shortcut list now, so the
                                    // Cmd panel is ready the first time it opens.
                                    sendCommand("COMMANDS")

                                    try {
                                        // null = server closed it cleanly; an
                                        // exception (incl. the 10s timeout) = it
                                        // died or went silent. PONGs just prove
                                        // it's alive; other lines are replies.
                                        while (true) {
                                            val line = reader.readLine() ?: break
                                            handleServerLine(line)
                                        }
                                    } finally {
                                        heartbeat.cancel()
                                    }

                                    println("RemoteMouse connection closed")

                                } catch (e: Exception) {

                                    e.printStackTrace()

                                    val hint = when {
                                        e is PairingRejectedException ->
                                            "Pairing rejected - the secret on the phone " +
                                                "and the PC don't match"

                                        // TCP connected but the handshake never completed:
                                        // the classic sign of an OLD server.py that doesn't
                                        // speak pairing / PING yet.
                                        e is SocketTimeoutException && tcpConnected && !paired ->
                                            "PC connected but didn't finish the handshake - " +
                                                "is the latest server.py running?"

                                        // Was working, then 10s with no reply.
                                        e is SocketTimeoutException && paired ->
                                            "Lost contact with the PC (no reply for 10s)"

                                        else -> null
                                    }

                                    runOnUiThread {
                                        connectionHint = hint
                                    }

                                } finally {

                                    runOnUiThread {
                                        connected = false
                                    }

                                    try {
                                        sock.close()
                                    } catch (e: Exception) {
                                        e.printStackTrace()
                                    }

                                    socket = null
                                }
                            }

                            // Runs after a failed attempt, after a drop,
                            // and while still waiting on discovery.
                            delay(3000)
                        }
                    }
                }


                Box(
                    modifier = Modifier
                        .fillMaxSize()
                        .background(Color.DarkGray)
                ) {


                    // =========================
                    // TOUCHPAD AREA
                    // =========================

                    Box(
                        modifier = Modifier
                            .fillMaxSize()
                            .padding(bottom = 90.dp)
                            .pointerInput(Unit) {

                                awaitEachGesture {

                                    var totalMovement = 0f
                                    var twoFingerGesture = false
                                    var previousPressedCount = 0

                                    awaitFirstDown(requireUnconsumed = false)

                                        while (true) {

                                            val event = awaitPointerEvent()

                                            val activePointers =
                                                event.changes.filter { it.pressed }

                                            val pointerCount = activePointers.size

                                            if (pointerCount >= 2) {

                                                twoFingerGesture = true

                                                if (previousPressedCount >= 2) {

                                                    val first = activePointers[0]
                                                    val second = activePointers[1]

                                                    val previousY =
                                                        (first.previousPosition.y +
                                                         second.previousPosition.y) / 2f

                                                    val currentY =
                                                        (first.position.y +
                                                         second.position.y) / 2f

                                                    val movementY =
                                                        currentY - previousY

                                                    if (kotlin.math.abs(movementY) > 1f) {

                                                        val scrollAmount =
                                                            (-movementY * 3).toInt()

                                                        if (scrollAmount != 0) {
                                                            sendCommand(
                                                                "SCROLL $scrollAmount"
                                                            )
                                                        }
                                                    }

                                                    first.consume()
                                                    second.consume()
                                                }

                                            } else if (
                                                pointerCount == 1 &&
                                                !twoFingerGesture
                                            ) {

                                                val change = activePointers[0]

                                                val dx =
                                                    change.position.x -
                                                    change.previousPosition.x

                                                val dy =
                                                    change.position.y -
                                                    change.previousPosition.y

                                                totalMovement +=
                                                    kotlin.math.abs(dx) +
                                                    kotlin.math.abs(dy)

                                                if (dx != 0f || dy != 0f) {

                                                    change.consume()

                                                    val moveX = dx.toInt()
                                                    val moveY = dy.toInt()

                                                    if (moveX != 0 || moveY != 0) {
                                                        queueMove(moveX, moveY)
                                                    }
                                                }

                                            } else if (pointerCount == 0) {
                                                break
                                            }

                                            previousPressedCount = pointerCount
                                        }

                                    if (
                                        !twoFingerGesture &&
                                        totalMovement < 20f
                                    ) {
                                        sendCommand("LEFT_CLICK")
                                    }
                                }
                            },
                    ) {

                        Text(
                            text =
                                if (connected)
                                    "TOUCHPAD"
                                else
                                    (if (hasConnectedOnce) "RECONNECTING..." else "CONNECTING...") +
                                        (connectionHint?.let { "\n$it" } ?: ""),

                            color = Color.White
                        )
                    }


                    // =========================
                    // MOUSE BUTTONS
                    // =========================

                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .height(90.dp)
                            .align(Alignment.BottomCenter)
                            .padding(8.dp),

                        horizontalArrangement =
                            Arrangement.spacedBy(8.dp)
                    ) {


                        // LEFT BUTTON

                        Button(

                            onClick = {
                                sendCommand("LEFT_CLICK")
                            },

                            modifier =
                                Modifier.weight(1f),

                            enabled = connected

                        ) {

                            Text("LEFT")
                        }


                        // KEYBOARD TOGGLE BUTTON

                        Button(

                            onClick = {
                                showKeyboard = !showKeyboard

                                if (showKeyboard) {
                                    keyboardPanel = KeyboardPanel.TEXT
                                } else {
                                    typedText = ""
                                    releaseArmedModifiers()
                                    softKeyboardController?.hide()
                                }
                            },

                            modifier =
                                Modifier.weight(1f),

                            enabled = connected

                        ) {

                            Text("⌨")
                        }


                        // RIGHT BUTTON

                        Button(

                            onClick = {
                                sendCommand("RIGHT_CLICK")
                            },

                            modifier =
                                Modifier.weight(1f),

                            enabled = connected

                        ) {

                            Text("RIGHT")
                        }
                    }


                    // =========================
                    // POP-UP KEYBOARD
                    // =========================

                    if (showKeyboard) {

                        val panelShape = RoundedCornerShape(
                            topStart = 16.dp,
                            topEnd = 16.dp
                        )

                        // Docked, not floating: clearance is whichever is
                        // bigger of (a) enough to clear the LEFT/KEYBOARD/
                        // RIGHT row below (Fn/Mod panels, no real keyboard
                        // showing) or (b) the real keyboard's height (TEXT
                        // panel). Taking the max - instead of the previous
                        // "98dp + keyboard height" stacking - means the
                        // panel sits flush against whichever is actually
                        // there, with no dead gap above it.
                        val imeBottomPx = WindowInsets.ime.getBottom(LocalDensity.current)
                        val imeBottomDp = with(LocalDensity.current) { imeBottomPx.toDp() }
                        val panelClearance = maxOf(98.dp, imeBottomDp)

                        Column(
                            modifier = Modifier
                                .fillMaxWidth()
                                .align(Alignment.BottomCenter)
                                .padding(bottom = panelClearance)
                                .padding(start = 8.dp, end = 8.dp)
                                .clip(panelShape)
                                .background(Color(0xFF1C1C1E))
                                .padding(8.dp)
                        ) {

                            // Toolbar: pick ONE panel to show below,
                            // instead of stacking the text field, special
                            // keys, and modifiers all at once.
                            Row(
                                modifier = Modifier.fillMaxWidth(),

                                horizontalArrangement = Arrangement.spacedBy(4.dp)
                            ) {

                                @Composable
                                fun panelColors(panel: KeyboardPanel) =
                                    if (keyboardPanel == panel) {
                                        ButtonDefaults.buttonColors(
                                            containerColor = Color(0xFF4CAF50)
                                        )
                                    } else {
                                        ButtonDefaults.buttonColors()
                                    }

                                Button(
                                    onClick = { keyboardPanel = KeyboardPanel.TEXT },
                                    modifier = Modifier.weight(1f),
                                    enabled = connected,
                                    colors = panelColors(KeyboardPanel.TEXT),
                                    contentPadding = PaddingValues(horizontal = 4.dp, vertical = 8.dp)
                                ) {
                                    Text("⌨")
                                }

                                Button(
                                    onClick = { keyboardPanel = KeyboardPanel.SPECIAL },
                                    modifier = Modifier.weight(1f),
                                    enabled = connected,
                                    colors = panelColors(KeyboardPanel.SPECIAL),
                                    contentPadding = PaddingValues(horizontal = 4.dp, vertical = 8.dp)
                                ) {
                                    Text("Fn")
                                }

                                Button(
                                    onClick = { keyboardPanel = KeyboardPanel.MODIFIERS },
                                    modifier = Modifier.weight(1f),
                                    enabled = connected,
                                    colors = panelColors(KeyboardPanel.MODIFIERS),
                                    contentPadding = PaddingValues(horizontal = 4.dp, vertical = 8.dp)
                                ) {
                                    Text("Mod")
                                }

                                Button(
                                    onClick = { keyboardPanel = KeyboardPanel.COMMANDS },
                                    modifier = Modifier.weight(1f),
                                    enabled = connected,
                                    colors = panelColors(KeyboardPanel.COMMANDS),
                                    contentPadding = PaddingValues(horizontal = 4.dp, vertical = 8.dp)
                                ) {
                                    Text("Cmd")
                                }

                                Button(

                                    onClick = {
                                        showKeyboard = false
                                        typedText = ""
                                        releaseArmedModifiers()
                                        softKeyboardController?.hide()
                                    },

                                    enabled = connected,

                                    contentPadding = PaddingValues(horizontal = 12.dp, vertical = 8.dp)

                                ) {

                                    Text("✕")
                                }
                            }

                            Spacer(modifier = Modifier.height(8.dp))

                            Box(
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .height(1.dp)
                                    .background(Color.White.copy(alpha = 0.08f))
                            )

                            Spacer(modifier = Modifier.height(8.dp))

                            when (keyboardPanel) {

                                KeyboardPanel.TEXT -> {

                                    // Ctrl/Alt/Shift live here too, so a
                                    // shortcut like Ctrl+E is "tap Ctrl,
                                    // then type E" without leaving the
                                    // panel (leaving it would hide the
                                    // keyboard). While one is armed, typed
                                    // characters go out as real key presses.
                                    Row(
                                        modifier = Modifier
                                            .fillMaxWidth()
                                            .padding(bottom = 6.dp),

                                        horizontalArrangement = Arrangement.spacedBy(4.dp)
                                    ) {

                                        listOf("CTRL", "ALT", "SHIFT").forEach { mod ->

                                            val armed = armedModifiers.contains(mod)

                                            Button(
                                                onClick = { toggleModifier(mod) },
                                                modifier = Modifier.weight(1f),
                                                enabled = connected,
                                                contentPadding = PaddingValues(
                                                    horizontal = 4.dp,
                                                    vertical = 4.dp
                                                ),
                                                colors = if (armed) {
                                                    ButtonDefaults.buttonColors(
                                                        containerColor = Color(0xFF4CAF50)
                                                    )
                                                } else {
                                                    ButtonDefaults.buttonColors()
                                                }
                                            ) {
                                                Text(mod, fontSize = 12.sp)
                                            }
                                        }
                                    }

                                    Row(
                                        modifier = Modifier.fillMaxWidth(),

                                        verticalAlignment = Alignment.CenterVertically
                                    ) {

                                        BasicTextField(
                                            value = typedText,

                                            onValueChange = { newValue ->

                                                val old = typedText

                                                // Whether the field should end up
                                                // showing newValue. A character
                                                // typed while a modifier is armed
                                                // is a shortcut key press, not
                                                // text, so it is NOT kept in the
                                                // field - otherwise a later
                                                // Backspace would delete something
                                                // on the PC that was never typed.
                                                var keepNewValue = true

                                                when {

                                                    // Characters appended at the
                                                    // end - the common case
                                                    // while typing.
                                                    newValue.length > old.length &&
                                                        newValue.startsWith(old) -> {

                                                        val appended =
                                                            newValue.substring(old.length)

                                                        if (armedModifiers.isNotEmpty()) {

                                                            // Send real key presses so
                                                            // they combine with the held
                                                            // modifier (Ctrl+E). Plain
                                                            // TYPE injects Unicode text,
                                                            // which shortcuts ignore.
                                                            appended.forEach { ch ->
                                                                if (!ch.isSurrogate()) {
                                                                    sendCommand("KEYCHAR ${ch.code}")
                                                                }
                                                            }

                                                            keepNewValue = false

                                                        } else {

                                                            sendCommand("TYPE $appended")
                                                        }

                                                        releaseArmedModifiers()
                                                    }

                                                    // Characters removed from the
                                                    // end - the common case for
                                                    // backspace.
                                                    newValue.length < old.length &&
                                                        old.startsWith(newValue) -> {

                                                        val removed =
                                                            old.length - newValue.length

                                                        sendCommand("BACKSPACE $removed")
                                                        releaseArmedModifiers()
                                                    }

                                                    // Anything else (autocorrect
                                                    // changed something
                                                    // mid-string, cursor moved
                                                    // and edited elsewhere,
                                                    // paste, etc.) - clear what
                                                    // we'd sent and retype the
                                                    // whole field so the PC
                                                    // stays in sync.
                                                    else -> {

                                                        if (old.isNotEmpty()) {
                                                            sendCommand("BACKSPACE ${old.length}")
                                                        }

                                                        if (newValue.isNotEmpty()) {
                                                            sendCommand("TYPE $newValue")
                                                        }

                                                        releaseArmedModifiers()
                                                    }
                                                }

                                                if (keepNewValue) {
                                                    typedText = newValue
                                                }
                                            },

                                            singleLine = true,

                                            textStyle = TextStyle(color = Color.White),

                                            keyboardOptions = KeyboardOptions(
                                                imeAction = ImeAction.Send
                                            ),

                                            keyboardActions = KeyboardActions(
                                                onSend = {
                                                    sendCommand("ENTER")
                                                    releaseArmedModifiers()
                                                }
                                            ),

                                            modifier = Modifier
                                                .weight(1f)
                                                .focusRequester(keyboardFocusRequester)
                                        )
                                    }
                                }

                                KeyboardPanel.SPECIAL -> {

                                    // Esc, Tab, Win, arrows, F1-F12 as a
                                    // compact grid (4 per row) instead of
                                    // one long scrolling strip, now that
                                    // this panel has the screen to itself.
                                    // Real virtual-key codes, so these
                                    // combine correctly with an armed
                                    // modifier from the Mod panel.
                                    // ALT lives here too (not just the Mod
                                    // panel) so a combo like Alt+F4 is tap,
                                    // tap - no panel switching needed. It's
                                    // the same armedModifiers toggle as the
                                    // Mod panel's Alt button, just a second
                                    // entry point to it.
                                    val keyRows = listOf(
                                        listOf("ESC", "TAB", "WIN", "F1"),
                                        listOf("LEFT", "UP", "DOWN", "RIGHT"),
                                        listOf("F2", "F3", "F4", "F5"),
                                        listOf("F6", "F7", "F8", "F9"),
                                        listOf("F10", "F11", "F12", "ALT")
                                    )

                                    Column(
                                        modifier = Modifier.fillMaxWidth()
                                    ) {

                                        keyRows.forEach { row ->

                                            Row(
                                                modifier = Modifier
                                                    .fillMaxWidth()
                                                    .padding(vertical = 2.dp),

                                                horizontalArrangement = Arrangement.spacedBy(4.dp)
                                            ) {

                                                row.forEach { key ->

                                                    if (key == "ALT") {

                                                        val armed =
                                                            armedModifiers.contains("ALT")

                                                        Button(
                                                            onClick = { toggleModifier("ALT") },
                                                            modifier = Modifier.weight(1f),
                                                            enabled = connected,
                                                            contentPadding = PaddingValues(
                                                                horizontal = 4.dp,
                                                                vertical = 6.dp
                                                            ),
                                                            colors = if (armed) {
                                                                ButtonDefaults.buttonColors(
                                                                    containerColor = Color(0xFF4CAF50)
                                                                )
                                                            } else {
                                                                ButtonDefaults.buttonColors()
                                                            }
                                                        ) {
                                                            Text("ALT", fontSize = 12.sp)
                                                        }

                                                    } else {

                                                        Button(
                                                            onClick = { sendSpecialKey(key) },
                                                            modifier = Modifier.weight(1f),
                                                            enabled = connected,
                                                            contentPadding = PaddingValues(
                                                                horizontal = 4.dp,
                                                                vertical = 6.dp
                                                            )
                                                        ) {
                                                            Text(
                                                                text = when (key) {
                                                                    "LEFT" -> "←"
                                                                    "UP" -> "↑"
                                                                    "DOWN" -> "↓"
                                                                    "RIGHT" -> "→"
                                                                    else -> key
                                                                },
                                                                fontSize = 12.sp
                                                            )
                                                        }
                                                    }
                                                }

                                                // Pad any row shorter than 4
                                                // so buttons stay aligned
                                                // with the rows above.
                                                repeat(4 - row.size) {
                                                    Spacer(modifier = Modifier.weight(1f))
                                                }
                                            }
                                        }
                                    }
                                }

                                KeyboardPanel.MODIFIERS -> {

                                    // Tap to arm (held down on the PC,
                                    // highlighted here), tap again to
                                    // cancel. An armed modifier
                                    // auto-releases after the next key
                                    // you send from any panel.
                                    Row(
                                        modifier = Modifier.fillMaxWidth(),

                                        horizontalArrangement = Arrangement.spacedBy(4.dp)
                                    ) {

                                        listOf("CTRL", "ALT", "SHIFT").forEach { mod ->

                                            val armed = armedModifiers.contains(mod)

                                            Button(
                                                onClick = { toggleModifier(mod) },
                                                modifier = Modifier.weight(1f),
                                                enabled = connected,
                                                colors = if (armed) {
                                                    ButtonDefaults.buttonColors(
                                                        containerColor = Color(0xFF4CAF50)
                                                    )
                                                } else {
                                                    ButtonDefaults.buttonColors()
                                                }
                                            ) {
                                                Text(mod)
                                            }
                                        }
                                    }
                                }

                                KeyboardPanel.COMMANDS -> {

                                    // Shortcuts defined on the PC in
                                    // commands.json. The phone only gets names
                                    // and icons and asks for one by id, so it
                                    // can never run anything the PC's owner
                                    // didn't list.
                                    commandStatus?.let { message ->
                                        Text(
                                            text = message,
                                            color = Color.White,
                                            fontSize = 12.sp,
                                            modifier = Modifier.padding(bottom = 6.dp)
                                        )
                                    }

                                    if (commandList.isEmpty()) {

                                        Text(
                                            text = if (connected)
                                                "No commands yet. Edit commands.json on the PC " +
                                                    "(tray icon > Edit commands)."
                                            else
                                                "Connect to the PC to load its commands.",
                                            color = Color.White,
                                            fontSize = 12.sp
                                        )

                                    } else {

                                        Column(
                                            modifier = Modifier
                                                .fillMaxWidth()
                                                .heightIn(max = 260.dp)
                                                .verticalScroll(rememberScrollState())
                                        ) {

                                            commandList.chunked(3).forEach { row ->

                                                Row(
                                                    modifier = Modifier
                                                        .fillMaxWidth()
                                                        .padding(vertical = 2.dp),

                                                    horizontalArrangement = Arrangement.spacedBy(4.dp)
                                                ) {

                                                    row.forEach { cmd ->

                                                        Button(
                                                            onClick = {
                                                                if (cmd.confirm) {
                                                                    pendingCommand = cmd
                                                                } else {
                                                                    sendCommand("RUN ${cmd.id}")
                                                                }
                                                            },
                                                            modifier = Modifier.weight(1f),
                                                            enabled = connected,
                                                            contentPadding = PaddingValues(
                                                                horizontal = 4.dp,
                                                                vertical = 8.dp
                                                            )
                                                        ) {
                                                            Text(
                                                                text = if (cmd.icon.isNotEmpty())
                                                                    "${cmd.icon} ${cmd.name}"
                                                                else
                                                                    cmd.name,
                                                                fontSize = 12.sp,
                                                                maxLines = 2
                                                            )
                                                        }
                                                    }

                                                    // Keep a short last row aligned with the rest.
                                                    repeat(3 - row.size) {
                                                        Spacer(modifier = Modifier.weight(1f))
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }

                        LaunchedEffect(keyboardPanel) {
                            if (keyboardPanel == KeyboardPanel.TEXT) {
                                keyboardFocusRequester.requestFocus()
                                softKeyboardController?.show()
                            } else {
                                softKeyboardController?.hide()
                            }

                            if (keyboardPanel == KeyboardPanel.COMMANDS) {
                                // Ask again every time the panel opens, so
                                // edits made to commands.json on the PC show
                                // up without reconnecting.
                                sendCommand("COMMANDS")
                            }
                        }
                    }

                    // "Are you sure?" for commands marked confirm (shut down,
                    // restart...). The server refuses these unless the
                    // confirmation is sent, so this isn't only cosmetic.
                    pendingCommand?.let { cmd ->
                        AlertDialog(
                            onDismissRequest = { pendingCommand = null },
                            title = { Text(cmd.name) },
                            text = { Text("Run \"${cmd.name}\" on the PC?") },
                            confirmButton = {
                                TextButton(
                                    onClick = {
                                        sendCommand("RUN ${cmd.id} CONFIRM")
                                        pendingCommand = null
                                    }
                                ) {
                                    Text("Confirm")
                                }
                            },
                            dismissButton = {
                                TextButton(onClick = { pendingCommand = null }) {
                                    Text("Cancel")
                                }
                            }
                        )
                    }
                }
            }
        }
    }


    // ==================================================
    // PAIRING HANDSHAKE HELPERS
    // ==================================================

    private fun hexToBytes(hex: String): ByteArray {
        return ByteArray(hex.length / 2) { i ->
            hex.substring(i * 2, i * 2 + 2).toInt(16).toByte()
        }
    }

    private fun hmacSha256Hex(secret: ByteArray, message: ByteArray): String {
        val mac = Mac.getInstance("HmacSHA256")
        mac.init(SecretKeySpec(secret, "HmacSHA256"))

        return mac.doFinal(message).joinToString("") { "%02x".format(it) }
    }


    // ==================================================
    // ZEROCONF / mDNS DISCOVERY
    // ==================================================

    private fun discoverRemoteMouse(
        onDiscovered: (String, Int) -> Unit
    ) {

        val manager =
            getSystemService(NSD_SERVICE) as NsdManager

        nsdManager = manager


        val listener =
            object : NsdManager.DiscoveryListener {


                override fun onDiscoveryStarted(
                    serviceType: String
                ) {

                    println(
                        "RemoteMouse discovery started"
                    )
                }


                override fun onServiceFound(
                    serviceInfo: NsdServiceInfo
                ) {

                    println(
                        "Service found: " +
                            serviceInfo.serviceName
                    )


                    if (
                        serviceInfo.serviceType
                            .contains("_remotemouse._tcp")
                    ) {

                        manager.resolveService(
                            serviceInfo,

                            object :
                                NsdManager.ResolveListener {


                                override fun onResolveFailed(
                                    serviceInfo: NsdServiceInfo,
                                    errorCode: Int
                                ) {

                                    println(
                                        "Resolve failed: " +
                                            errorCode
                                    )
                                }


                                override fun onServiceResolved(
                                    resolvedInfo: NsdServiceInfo
                                ) {

                                    val host =
                                        resolvedInfo
                                            .host
                                            .hostAddress


                                    val port =
                                        resolvedInfo.port


                                    println(
                                        "RemoteMouse found at " +
                                            "$host:$port"
                                    )


                                    if (
                                        host != null
                                    ) {

                                        discoveredIp =
                                            host

                                        discoveredPort =
                                            port

                                        onDiscovered(
                                            host,
                                            port
                                        )
                                    }
                                }
                            }
                        )
                    }
                }


                override fun onServiceLost(
                    serviceInfo: NsdServiceInfo
                ) {

                    println(
                        "RemoteMouse service lost"
                    )
                }


                override fun onDiscoveryStopped(
                    serviceType: String
                ) {

                    println(
                        "RemoteMouse discovery stopped"
                    )
                }


                override fun onStartDiscoveryFailed(
                    serviceType: String,
                    errorCode: Int
                ) {

                    println(
                        "Discovery start failed: " +
                            errorCode
                    )

                    manager.stopServiceDiscovery(
                        this
                    )
                }


                override fun onStopDiscoveryFailed(
                    serviceType: String,
                    errorCode: Int
                ) {

                    println(
                        "Discovery stop failed: " +
                            errorCode
                    )
                }
            }

        discoveryListener = listener

        manager.discoverServices(
            serviceType,
            NsdManager.PROTOCOL_DNS_SD,
            listener
        )
    }


    override fun onDestroy() {

        super.onDestroy()

        try {

            discoveryListener?.let {
                nsdManager?.stopServiceDiscovery(it)
            }

        } catch (e: Exception) {

            e.printStackTrace()
        }

        try {

            socket?.close()

        } catch (e: Exception) {

            e.printStackTrace()
        }
    }
}
