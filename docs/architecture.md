# Tandem architecture

Tandem is a peer-to-peer software KVM for macOS: each machine runs the same
program, discovers its peer over mDNS, and streams captured input events to it
over a framed TCP connection. This document describes the moving parts and the
reasoning behind them.

## Component map

```
tandem/
├── __main__.py     CLI entry point and subcommand dispatch
├── config.py       Argument parsing → TandemConfig
├── app.py          TandemApp: orchestrator wiring everything below together
├── state.py        Control-mode state machine (validated transitions)
├── screen.py       DisplayLayout: multi-monitor geometry (CoreGraphics)
├── input_capture.py  CGEventTap capture + EdgeDetector
├── input_inject.py   InputInjector: synthetic CGEvents on the controlled side
├── discovery.py    mDNS advertise/browse (zeroconf)
├── network.py      PeerConnection framing/keepalive, ConnectionListener
├── protocol.py     Binary wire format, message types, codecs
├── crypto.py       Session encryption (HKDF key derivation, ChaCha20-Poly1305)
├── security.py     Pairing codes, PBKDF2 key derivation, HMAC auth, storage
├── clipboard.py    NSPasteboard read/write (text + images)
├── permissions.py  Accessibility (AXIsProcessTrusted) check
└── doctor.py       `tandem doctor` environment checks
```

## Control modes

Each peer is always in exactly one mode, managed by a thread-safe state
machine (`state.py`) that rejects invalid transitions (e.g. a stray
CONTROL_GRANT while already CONTROLLED):

```
DISCONNECTED ──auth ok──▶ LOCAL ──edge hit──▶ CONTROLLING
     ▲                    ▲   │                    │
     │                    │   └──peer's edge──▶ CONTROLLED
     └──── disconnect ────┘         (reverse transitions on release)
```

- **LOCAL** — input is yours; only mouse positions are watched for edge hits.
- **CONTROLLING** — every input event is suppressed locally and forwarded to
  the peer; the local cursor is parked at the switch edge and hidden.
- **CONTROLLED** — events from the peer are injected; local input passes
  through untouched (both keyboards work).

Transition listeners fire outside the state lock, and side effects that must
never be skipped (releasing stuck keys, restoring the cursor) hang off these
transitions rather than individual message handlers.

## Threading model

The **main thread** runs the CFRunLoop. It owns the CGEventTap (macOS requires
a runloop for tap callbacks) and receives display-reconfiguration callbacks.
Everything else runs on daemon threads:

| Thread | Role |
|---|---|
| `tandem-recv` | reads and dispatches incoming frames |
| `tandem-keepalive` | pings the peer, detects timeouts |
| `tandem-listener` | accepts incoming TCP connections |
| `tandem-reconnect` | retries a lost peer with backoff |
| `tandem-clipboard` | polls the pasteboard change counter for live sync |
| zeroconf pool | mDNS resolution callbacks |
| ad-hoc | pairing-code `input()` prompt, connection setup |

Consequences:

- Message handlers run on the recv thread; they only post CGEvents (safe from
  any thread) and mutate small guarded/atomic state.
- The event-tap callback (main thread) must stay fast: in LOCAL mode it does
  one set-membership test plus an edge-detector update per mouse move.
- `PeerConnection` serializes sends with a lock; disconnect callbacks are
  guaranteed to fire exactly once regardless of which loop noticed first.

## Display geometry (multi-monitor)

`screen.py` deliberately uses **CoreGraphics** display bounds
(`CGGetActiveDisplayList` / `CGDisplayBounds`), not `NSScreen`. CG global
coordinates (origin at the top-left of the main display, y growing downward)
are the same space CGEvent locations and `CGWarpMouseCursorPosition` use, so
positions compare directly. `NSScreen.frame` is in flipped Cocoa coordinates
and silently breaks on secondary displays.

`DisplayLayout` maintains the set of display rectangles plus their union and
answers:

- **`at_outer_edge(x, y, edge)`** — is this point on the outer boundary of the
  whole arrangement? A point on a seam between two monitors is *not* an outer
  edge, so moving between your own displays never triggers a switch. This also
  handles unequal heights: where a taller display extends past its neighbor,
  that stretch *is* an outer edge.
- **`clamp(x, y)`** — snap a point onto the nearest real display. Clamping to
  the union rectangle would let the virtual cursor sit in the dead zone of an
  L-shaped arrangement; this never does.
- **`edge_entry_point(edge, y_pct)`** — where an arriving cursor should
  appear: `y_pct` is a fraction of the *sender's* union height, mapped onto
  ours, snapped onto whichever display actually reaches that edge.

The layout refreshes automatically via
`CGDisplayRegisterReconfigurationCallback` (with a slow-polling fallback), so
plugging in a monitor mid-session updates edge detection, cursor clamping, and
park positions everywhere at once — all components share the one layout
object.

## Wire protocol

Frames are length-prefixed binary, big-endian:

```
[length: u32][type: u8][seq: u32][payload]
        └── length covers type + seq + payload
```

`seq` is an unsigned wrapping counter. Frames above 16 MB are rejected;
malformed payloads are logged and skipped without dropping the connection.
Codecs for high-rate messages (mouse moves at ~120 Hz) are precompiled
`struct.Struct` instances.

Once the handshake completes, framing switches to the **encrypted form**:

```
[length: u32][nonce: 12 bytes][ChaCha20-Poly1305(type + seq + payload) + 16-byte tag]
```

AUTH_OK is the last plaintext frame in either direction; keepalive is held
paused across the handshake so no frame can straddle the switchover. A frame
that fails authentication drops the connection immediately — the channel
never limps along after tampering.

Message families (see `protocol.py` for exact layouts):

| Range | Messages |
|---|---|
| 0x01–0x06 | HELLO, HELLO_ACK, AUTH_CHALLENGE, AUTH_RESPONSE, AUTH_OK, AUTH_FAIL |
| 0x10–0x12 | CONTROL_REQUEST, CONTROL_GRANT, CONTROL_RELEASE |
| 0x20–0x24 | MOUSE_MOVE, MOUSE_DOWN, MOUSE_UP, MOUSE_SCROLL, MOUSE_DRAG |
| 0x30–0x32 | KEY_DOWN, KEY_UP, FLAGS_CHANGED |
| 0x35 | GESTURE_EVENT (raw serialized CGEvent for trackpad gestures) |
| 0x40 | CLIPBOARD_DATA |
| 0xF0–0xF1 | PING, PONG |

Mouse movement is transmitted as **relative deltas**, not absolute positions —
the two machines have different resolutions and arrangements, and deltas
compose naturally with the controlled side's own clamping. HELLO carries the
protocol version and the sender's `--direction` so misconfiguration (both
machines pointing the same way) is detected and reported at connect time.

## Connection lifecycle

1. **Discovery** — each instance advertises `_tandem._tcp.local.` with a
   per-run unique instance id in its TXT record (and in the service name, so
   two machines with identical hostnames still get distinct services and never
   mistake themselves for a peer). Every usable IPv4 interface address is
   advertised; connectors dial candidates in LAN-first order (RFC 1918 before
   unknown, CGNAT/Tailscale 100.64/10 last) with a short per-address timeout,
   so a VPN interface can never mask the real LAN path. With `--connect host[:port]`, discovery is
   skipped entirely and the target is dialed directly (the listener stays up,
   so it also works when only one side knows the other's address); reconnect
   backoff gets random jitter so two manually-configured sides can't collide
   in lockstep forever.
2. **Connect** — both sides discover each other, but only the side with the
   lexicographically smaller instance id initiates the TCP connection. This
   deterministic tiebreak eliminates *connection glare* (both connecting
   simultaneously, then each rejecting the other's attempt). The non-initiator
   still connects itself after a grace period in case the initiator's
   discovery is broken.
3. **Handshake** — initiator sends HELLO; acceptor replies HELLO_ACK and
   drives authentication (below).
4. **Session** — LOCAL/CONTROLLING/CONTROLLED transitions via
   CONTROL_REQUEST/GRANT/RELEASE. If both cursors hit their edges within the
   same instant (request glare), the instance-id tiebreak decides which side
   yields, so the pair can never end up mutually CONTROLLED.
5. **Keepalive** — adaptive heartbeat: a side only sends a PING if it hasn't
   sent *anything* for the 2 s interval, because forwarded input events and
   pong replies already prove liveness. During an active session the
   heartbeat costs zero extra traffic; when fully idle it settles to one
   18-byte ping + pong exchange per interval. No traffic received for 6 s
   tears the connection down. Keepalive is paused (with a hard 120 s
   deadline) while a user is typing a pairing code, and SO_KEEPALIVE is set
   as a kernel-level backstop for half-open sockets.
6. **Reconnect** — on disconnect, a backoff loop (2 s → 10 s cap) retries the
   last known peer while mDNS re-announcements race it; whichever succeeds
   first wins. Sleep/wake and network blips heal without user action.

## Authentication and pairing

Transport-level trust comes from a **pairing code**:

1. On first contact, the challenger (HELLO receiver) generates a 6-digit code
   and displays it; the other user types it in.
2. Both sides derive a 32-byte key with **PBKDF2-HMAC-SHA256** (100k
   iterations, random 16-byte salt carried in the challenge).
3. The challenger sends a random 32-byte nonce; the responder returns
   **HMAC-SHA256(key, nonce)**; verification is constant-time.
4. On success both sides persist `{key, salt}` per peer hostname in
   `~/.config/tandem/pairing.json` (mode 0600). Later sessions skip the code.
5. Immediately after AUTH_OK, both sides derive **session keys** with
   HKDF-SHA256 from the pairing key and the fresh challenge nonce — one key
   per direction — and all further traffic is ChaCha20-Poly1305 encrypted
   with deterministic counter nonces. Fresh nonce ⇒ fresh session keys every
   connection; per-direction keys make reflected traffic undecryptable.

The challenge carries an `is_new` flag distinguishing "fresh pairing, a code
is on my screen" from "I'm using a saved pairing". That enables automatic
recovery from every stale-pairing combination:

- *Challenger has a pairing, responder doesn't* (fresh install): responder
  answers AUTH_FAIL, challenger discards its stale entry and restarts with a
  fresh code — same connection, no manual cleanup.
- *Responder's saved key is stale*: challenger rejects it, responder discards
  its entry, and the reconnect loop runs a fresh pairing.
- *Wrong code typed*: the connection drops and retries with a new code.

Until authentication completes, **only handshake/auth message types are
accepted**; input-injection and clipboard messages from an unauthenticated
peer are dropped.

## Security model

- Pairing + per-connection HMAC challenge proves the peer knows the shared
  secret; nonces prevent replaying an old handshake.
- Unauthenticated peers cannot inject input or touch the clipboard — only
  handshake message types are accepted before auth completes.
- **All post-handshake traffic is encrypted and authenticated**
  (ChaCha20-Poly1305, per-session keys, per-direction keys, counter nonces).
  A passive sniffer sees only the handshake metadata (hostnames, direction)
  and ciphertext; an active attacker who tampers with or injects a frame
  kills the connection at the first failed tag check. Protocol v3 refuses to
  interoperate with older plaintext versions rather than silently degrading.
- Remaining honest caveats:
  - The 6-digit pairing code is low-entropy; it is exchanged out-of-band
    (your eyes) and used once, but an attacker recording the *first* pairing
    handshake and brute-forcing the code offline (PBKDF2 with 100k iterations
    slows this) could recover the pairing key. Pair on a network you trust.
  - No forward secrecy: someone who obtains `pairing.json` can decrypt
    recorded past sessions of that pairing. `unpair` + re-pair rotates the
    secret.
  - A malicious LAN device can still advertise a peer's hostname and trigger
    a pairing *prompt*, but cannot complete pairing without the code from
    your screen — never type a code that isn't displayed on your own machine.
  - Denial of service (spamming connections, mDNS games) is not defended
    against.

## Resource usage and performance

- **Event tap fast path**: in LOCAL mode the per-event Python work is a
  frozenset membership test and (for mouse moves) one edge-detector update;
  keyboard events pass through untouched.
- **Network**: TCP_NODELAY for latency; reads go through a 64 KB buffered
  reader so a 9-byte mouse frame doesn't cost multiple syscalls; header and
  hot payload codecs are precompiled `struct.Struct`s.
- **Clipboard**: a watcher thread polls only the pasteboard *change counter*
  (a cheap integer) once a second; actual content is read, hashed (SHA-256),
  and sent only when the counter moves and the content genuinely changed —
  switching back and forth doesn't re-transfer a 10 MB screenshot, and
  receiving a clipboard doesn't echo it back. Transfers are capped at 10 MB.
- **Encryption cost**: ChaCha20-Poly1305 seals ~13-byte mouse frames in a few
  microseconds (it's fast in software on both Intel and Apple Silicon); the
  28-byte per-frame overhead is negligible next to TCP/IP headers.
- **Scroll fidelity**: fractional trackpad scroll deltas accumulate on the
  injecting side instead of being truncated, so slow precise scrolling works.
- **Heartbeat**: pings are suppressed whenever real traffic is flowing (see
  *Connection lifecycle*), so keeping the link healthy costs nothing during
  use and a few bytes per second when idle.
- **Idle**: when no peer is connected, cost is a 1 Hz accept-loop timeout,
  zeroconf's background browsing, and pass-through event taps.

## Failure handling

- **Stuck input**: the injector tracks held buttons, keys, and modifier flags;
  on control release, disconnect, or shutdown it force-releases everything, so
  a dropped connection mid-drag or mid-shortcut never leaves the controlled
  Mac with a phantom Cmd held down.
- **Cursor**: shown again on every path out of CONTROLLING (release,
  disconnect, shutdown), including signal-driven exits.
- **Event tap disabled by the OS** (timeout under load / user-input watchdog):
  re-enabled immediately from the tap callback.
- **Mid-drag edge hits**: switching is suppressed while a local mouse button
  is down, so drags can't tear a file drop across machines.
- **Corrupt pairing file**: detected, logged, treated as absent (re-pair).
- **Port already in use / permission missing**: clear, actionable startup
  errors (`tandem doctor` diagnoses both).

## Testing and CI

CI (GitHub Actions, `.github/workflows/ci.yml`) runs on macOS runners —
Tandem imports PyObjC everywhere, so Linux runners can't even collect the
tests. Every push and PR runs `ruff check` plus the full suite under
`coverage` on Python 3.11–3.13, with a 70% coverage floor. The uncovered
remainder is deliberate: `run()`/CFRunLoop, live CGEvent capture/forwarding,
and real zeroconf networking need a logged-in session with Accessibility
permission and a second machine, and are validated manually.

`tests/` contains stdlib-`unittest` suites that run without macOS permissions:

- `test_protocol.py` — round-trips for every message type, legacy-format
  tolerance, sequence-number regression, malformed-payload rejection.
- `test_layout.py` — outer-edge/seam/clamping/entry geometry on injected
  single, side-by-side (unequal heights), and stacked arrangements.
- `test_security_state.py` — key derivation, HMAC verify, pairing storage
  (including corruption), and state-machine transition validity.
- `test_network.py` — two live `PeerConnection`s over loopback TCP: message
  delivery, idle heartbeat survival, ping suppression under traffic, peer
  death detection, exactly-once disconnect, garbage-frame rejection, plus
  encrypted round-trips, a wire sniff proving plaintext never appears, and
  key-mismatch teardown.
- `test_crypto.py` — HKDF determinism and separation, nonce uniqueness,
  tamper/wrong-key/reflection rejection.
- `test_config.py` — CLI > config file > defaults precedence, `--connect`
  parsing, TOML validation (unknown keys, type errors, malformed files).
- `test_gesture_events.py` — the raw CGEvent serialize → wire → deserialize →
  relocate path used for trackpad gesture forwarding.
- `test_app_integration.py` — two real `TandemApp` instances over loopback
  TCP: full handshake through encrypted framing, control request/grant/
  release, clipboard handoff, stuck-input release on disconnect, and the
  unauthenticated-input gate. Cursor/pasteboard side effects are stubbed;
  the protocol path is real.
- `test_edge_detector.py` — dwell/cooldown timing under a fake clock, union-
  relative y mapping, and seam-vs-outer-edge behavior.
- `test_injector.py` — virtual-cursor clamping, fractional scroll
  accumulation, and held-input tracking with `CGEventPost` stubbed.
- `test_cli.py` / `test_misc.py` — CLI subcommands, doctor, clipboard edge
  cases, discovery helpers.

Run locally with:

```sh
python -m unittest discover -s tests            # plain
coverage run -m unittest discover -s tests && coverage report
ruff check tandem tests                          # lint (same as CI)
```

Anything touching CGEventTap, cursor warping, or the pasteboard requires a
real logged-in macOS session with Accessibility permission and is validated
manually between two machines.
