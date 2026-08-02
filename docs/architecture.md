# How Tandem works

Tandem is a peer-to-peer software KVM (keyboard, video, mouse) for macOS.
Every machine runs the same program - there is no server and no client. Each
instance discovers its neighbors on the local network, proves it is talking
to *your* Macs, and then streams captured keyboard/mouse input over
encrypted TCP connections. Two machines pair up with zero configuration;
three or more form a **chain**, and the cursor walks from one end to the
other. This document explains the mechanisms; for day-to-day usage see the
[usage guide](usage.md).

## Control modes

Each machine is always in exactly one mode, and every transition is validated -
a stray or duplicated control message can never leave both machines controlled
or neither in charge:

<img src="images/modes.png" alt="control mode state machine" width="860">

- **LOCAL** - input is yours; only cursor positions are watched for edge hits.
- **CONTROLLING** - every input event is suppressed locally and forwarded to
  a neighbor; the local cursor is parked and hidden.
- **CONTROLLED** - a neighbor's events are injected; your own input still
  works.
- **RELAYING** - the cursor has walked across this machine onto the next one
  in the chain; the controller's events pass straight through, one hop along.

Side effects that must never be skipped - releasing held keys, restoring the
cursor - hang off these transitions rather than individual network messages, so
they run on every path out of a mode, including disconnects and crashes.

## Chains

With three or more Macs, each machine is configured with a named neighbor
per edge (`--left`/`--right`); adjacent machines pair and encrypt exactly as
a two-machine setup does - there is no coordinator, only pairs:

<img src="images/chain.png" alt="a three-machine chain: controlling, relaying, controlled" width="860">

The mechanism is **hop-by-hop handoff**. When the remote cursor reaches a
controlled machine's *far* edge, that machine requests control of its next
neighbor, hands the cursor over, and drops into RELAYING - from then on it
forwards the controller's input verbatim, without injecting anything
locally. The controller never needs to know how long the chain is: it keeps
sending events to its adjacent neighbor exactly as in a two-machine session.
Releases unwind the same way, hop by hop, and the release message carries
the cursor height so re-entry lands at the matching position.

Failure handling favors the person at the keyboard:

- If a machine in the *middle* dies while relaying, its upstream neighbor
  forwards a release down the remaining chain and everyone returns to LOCAL
  cleanly - no stuck keys anywhere.
- If the machine at the *end* dies while being controlled, the cursor simply
  falls back onto the relay's screen; the controller's session continues
  without noticing.
- If the *controller* dies, the release propagates down the chain and every
  machine cleans up its injected input.

Clipboard changes travel the whole chain the same way: each machine applies
an incoming clipboard and forwards it one hop away from where it came, so
every Mac converges on the same clipboard while the content-hash dedup
prevents echoes and re-sends.

## Switching at the edge

Tandem understands your whole display arrangement, not just "the screen":

<img src="images/edges.png" alt="seam vs outer edge on a multi-monitor arrangement" width="860">

- A switch triggers only at the **outer boundary** of the entire arrangement.
  A seam between two of your own monitors is never an outer edge, so moving
  between your own displays never switches machines - including L-shaped and
  stacked arrangements, and the stretch where a taller display extends past
  its neighbor.
- The cursor must **rest against the edge briefly** (50 ms by default,
  continuously observed) - grazing the edge in passing does nothing, and a
  cursor merely parked at the edge cannot trigger a switch later.
- The arriving cursor **enters at the matching height** on the other machine,
  mapped between the two arrangements and snapped onto a display that actually
  reaches that edge - never into the dead zone of an L-shaped layout.
- Mouse movement crosses the wire as **relative deltas**, not positions - the
  machines have different resolutions and layouts, and deltas compose
  naturally with the receiving side's own geometry.
- Plugging in or unplugging a monitor mid-session is picked up automatically.
- Tandem's own injected events are tagged and ignored by its capture layer, so
  the input it synthesizes can never re-trigger its own edge detection.

## Finding each other

Each instance advertises itself over Bonjour (mDNS) with a per-run unique
instance id, so two machines with identical hostnames can never mistake
themselves for a peer. In two-machine mode any discovered Tandem peer is
accepted on the configured side; in chain mode a discovered machine is
matched against the configured neighbor names, and hostnames are
authoritative - an unknown machine is ignored. Every usable interface
address is advertised, and the connecting side dials LAN addresses before
VPN/overlay ones - a VPN interface can never mask the real local path. Where
mDNS is blocked, `--connect host` skips discovery and dials directly
(two-machine mode only).

Because both sides discover each other at the same time, both could connect
simultaneously and each reject the other's attempt - *connection glare*. The
tiebreak is deterministic: the side with the lexicographically smaller
instance id initiates; the other waits (and dials itself only after a grace
period, in case the initiator's discovery is broken). The same tiebreak
resolves the control-request race when both cursors hit their edges in the
same instant, so the pair can never end up mutually controlled.

After a disconnect - sleep, network blip, the other machine restarting - a
backoff loop retries the last known peer while mDNS re-announcements race it;
whichever succeeds first wins, with no user action.

## Pairing and encryption

Trust comes from a one-time 6-digit code, exchanged out of band - it is shown
on one screen and typed on the other, so a machine on the network that you
*can't* see can never complete a pairing:

<img src="images/pairing.png" alt="pairing and session key derivation" width="860">

On every later connection the peer proves it still holds the pairing key
(HMAC challenge-response with a fresh nonce, verified in constant time), and
both sides derive **fresh session keys** - one per direction - from the
pairing key and that nonce. Everything after the handshake is
ChaCha20-Poly1305 encrypted and authenticated.

Stale pairings heal themselves. The challenge carries a flag distinguishing
"fresh pairing, a code is on my screen" from "I'm using a saved pairing", which
lets every mismatch recover automatically: a peer that was reinstalled answers
"I don't know you", the stale side discards its entry, and a fresh pairing
code appears on the same connection - no manual cleanup on either machine.

## On the wire

Frames are length-prefixed binary over TCP (with `TCP_NODELAY` for latency).
The handshake runs in plaintext; the moment authentication succeeds, framing
switches to the sealed form and never goes back:

<img src="images/framing.png" alt="plaintext and encrypted frame formats" width="860">

A frame that fails its authentication tag drops the connection immediately -
the channel never limps along after tampering. Malformed payloads inside a
valid frame are logged and skipped. The very first message carries the
protocol version and the sender's `--direction`, so an incompatible version or
two machines pointing the same way is reported clearly at connect time instead
of failing strangely later.

## Staying healthy

- **Keepalive that costs nothing during use**: a ping is sent only after 2 s
  of complete silence - forwarded input already proves liveness. Six seconds
  with no traffic tears the connection down; pairing-code entry pauses the
  clock (with a hard deadline) so a slow typist isn't disconnected.
- **No stuck input, ever**: the controlled side tracks every held button, key,
  and modifier, and force-releases them on control release, disconnect, or
  shutdown - a connection dropping mid-drag or mid-shortcut never leaves a
  phantom Cmd held down.
- **Drags never tear**: switching is suppressed while a mouse button is down,
  so a file drop cannot be ripped across machines mid-flight.
- **Clipboard without re-sends**: the pasteboard's cheap change counter is
  polled; content is read, hashed, and sent only when it genuinely changed.
  Switching back and forth never re-transfers a 10 MB screenshot, and a
  received clipboard is never echoed back. Text and images sync; transfers
  cap at 10 MB.
- **Scroll fidelity**: fractional trackpad deltas accumulate instead of being
  truncated, so slow precise scrolling still works on the other machine.

## Security model

- Pairing plus the per-connection challenge proves the peer knows the shared
  secret; nonces prevent replaying an old handshake.
- An unauthenticated peer cannot inject input or touch the clipboard - only
  handshake messages are accepted before authentication completes.
- All post-handshake traffic is encrypted and authenticated. A passive sniffer
  sees hostnames, direction, and ciphertext; an active attacker who tampers
  with a frame kills the connection at the first failed tag check. The
  protocol refuses to talk to older plaintext versions rather than silently
  degrading.
- Honest caveats:
  - The 6-digit code is low-entropy. It is used once and never sent over the
    network, but an attacker who records the *first* pairing handshake could
    brute-force the code offline (PBKDF2 with 100k iterations slows this).
    Pair on a network you trust.
  - No forward secrecy: someone who obtains the saved pairing file can decrypt
    recorded past sessions of that pairing. `tandem unpair` + re-pair rotates
    the secret.
  - A malicious device on the LAN can trigger a pairing *prompt* by
    advertising your peer's hostname, but cannot complete it without the code
    from your screen - never type a code that isn't displayed on your own
    other Mac.
  - Denial of service (connection spam, mDNS games) is not defended against.

## Testing

Everything that doesn't need real input permissions runs in CI on macOS
runners across Python 3.11-3.13: protocol round-trips for every message type,
multi-monitor geometry on injected arrangements, the full
handshake-to-encrypted-session path between real instances over loopback
TCP (including a wire sniff proving plaintext never appears after AUTH_OK,
and a three-instance chain exercising walk-through relay, clipboard
propagation, and mid-chain failure), edge-detection timing under a fake
clock, and stuck-input release on disconnect. What requires a logged-in session with Accessibility permission -
live event capture, cursor warping, real mDNS - is validated manually between
two machines.
