# How Tandem works

Tandem is a peer-to-peer software KVM (keyboard, video, mouse) for macOS.
Every machine runs the same program - there is no server and no client.
Machines discover each other on the local network, prove they are *your*
Macs with a one-time pairing code, and stream input to each other over
encrypted TCP connections.

Two machines need zero configuration. Three or more form a **chain**, and
the cursor walks from one end to the other.

This document explains the mechanisms. For day-to-day usage see the
[usage guide](usage.md).

**Contents:**

- [Control modes](#control-modes)
- [Switching at the edge](#switching-at-the-edge)
- [Chains](#chains)
- [Finding each other](#finding-each-other)
- [Pairing and encryption](#pairing-and-encryption)
- [On the wire](#on-the-wire)
- [Staying healthy](#staying-healthy)
- [Security model](#security-model)
- [Testing](#testing)

## Control modes

**In short:** every machine is always in exactly one of five modes, and only
valid transitions between them are allowed.

<img src="images/modes.png" alt="control mode state machine" width="860">

| Mode | Meaning |
|---|---|
| **LOCAL** | Input is yours. Only cursor positions are watched, for edge hits. |
| **CONTROLLING** | Your input is captured and forwarded to a neighbor. Your cursor is parked and hidden. |
| **CONTROLLED** | A neighbor's input is injected here. Your own keyboard still works. |
| **RELAYING** | The cursor has walked across this machine onto the next one. Input passes straight through. |
| **DISCONNECTED** | No peer is connected. |

Control messages can arrive late, duplicated, or out of order. Each machine
therefore validates every requested mode change against its current mode and
discards invalid ones. This makes inconsistent states unreachable - for
example, both machines simultaneously in CONTROLLED, each waiting for input
from the other.

Safety-critical side effects - releasing held keys, restoring the cursor -
are attached to these transitions, not to individual network messages. That
way they run on *every* path out of a mode, including disconnects and
crashes.

## Switching at the edge

**In short:** a switch happens only when the cursor deliberately rests
against the outer boundary of your whole display arrangement.

<img src="images/edges.png" alt="seam vs outer edge on a multi-monitor arrangement" width="860">

When a switch triggers:

- Only the **outer boundary** of the entire arrangement counts. A seam
  between two of your own monitors never switches - including L-shaped and
  stacked arrangements.
- The cursor must **rest at the edge briefly** (50 ms by default,
  continuously observed). Grazing the edge in passing does nothing, and a
  cursor merely parked at the edge cannot trigger a switch later.

What happens when it does:

- The cursor **enters at the matching height**: it appears on the other
  machine at about the same height it left from, and if that spot falls in
  an empty gap of the monitor arrangement where there is no screen, it is
  nudged onto the nearest real display so the cursor never disappears.
- Movement crosses the wire as **relative deltas**, not positions, so
  different resolutions and layouts compose naturally.

Two reliability details: you can plug in or unplug a monitor while Tandem is
running and it adjusts immediately, and Tandem marks the synthetic input
events it creates so it never mistakes its own injected input for you
pushing the cursor against an edge - which would cause accidental switches.

## Chains

**In short:** with three or more Macs, each machine knows only its immediate
neighbors; the middle machines relay input along, hop by hop.

<img src="images/chain.png" alt="a three-machine chain: controlling, relaying, controlled" width="860">

Each machine names its neighbors (`--left`/`--right`). Adjacent machines
pair and encrypt exactly like a two-machine setup - there is no
coordinator, only pairs.

A walk-through works by **hop-by-hop handoff**:

1. The remote cursor reaches a controlled machine's *far* edge.
2. That machine requests control of its next neighbor and hands the cursor
   over.
3. It drops into RELAYING and forwards the controller's input verbatim.

The controller never needs to know how long the chain is - it keeps sending
events to its adjacent neighbor exactly as in a two-machine session.
Releases unwind the same way, hop by hop, carrying the cursor height so
re-entry lands at the matching position.

Failure handling favors the person at the keyboard:

| Who disappears | What happens |
|---|---|
| A **middle** machine (relaying) | The remaining machines are told one after another that the session is over; each returns to controlling itself, and any keys held down remotely are released instead of staying pressed. |
| The **end** machine (controlled) | The cursor falls back onto the relay's screen; the session continues unnoticed. |
| The **controller** | The release propagates down the chain; every machine cleans up its injected input. |

The clipboard travels the chain the same way: each machine applies an
incoming clipboard and forwards it one hop onward, so every Mac converges on
the same content. Each machine also remembers a fingerprint (hash) of the
last clipboard content it saw, so it can tell "I already have this" and
won't send it back or pass it around again - the same copy never bounces
between machines forever.

## Finding each other

**In short:** machines find each other over
[Bonjour](https://en.wikipedia.org/wiki/Bonjour_%28software%29), decide
deterministically who connects to whom, and reconnect on their own after any
interruption.

**Discovery.** Each instance advertises itself over Bonjour (mDNS) with a
per-run unique instance id, so two machines with identical hostnames can
never mistake themselves for a peer. In two-machine mode, any discovered
Tandem peer is accepted on the configured side. In chain mode, hostnames are
authoritative: a machine not named as a neighbor is ignored. Every usable
interface address is advertised, and LAN addresses are dialed before
VPN/overlay ones. Where mDNS is blocked, `--connect host` skips discovery
(two-machine mode only).

**Avoiding connection glare.** Both sides discover each other at the same
time, so both could connect at once and each reject the other's attempt. The
tiebreak is deterministic: the smaller instance id initiates; the other
waits, and dials itself only after a grace period. The same tiebreak
resolves the race when both cursors hit their edges in the same instant, so
a pair can never end up mutually controlled.

**Reconnection.** After sleep, a network blip, or a restart, a backoff loop
retries the last known peer while mDNS re-announcements race it. Whichever
succeeds first wins - no user action needed.

## Pairing and encryption

**In short:** a one-time 6-digit code establishes trust; every connection
after that authenticates automatically and gets fresh encryption keys.

<img src="images/pairing.png" alt="pairing and session key derivation" width="860">

**First pairing.** The code is shown on one screen and typed on the other -
it never crosses the network. A machine you *can't* see can therefore never
complete a pairing.

**Every connection after.** The peer proves it still holds the pairing key
via HMAC challenge-response with a fresh nonce (verified in constant time).
Both sides then derive **fresh session keys** - one per direction - from the
pairing key and that nonce. All further traffic is ChaCha20-Poly1305
encrypted and authenticated.

**Stale pairings heal themselves.** The challenge distinguishes "fresh
pairing, a code is on my screen" from "I'm using a saved pairing". If one
machine was reinstalled, it answers "I don't know you", the stale side
discards its entry, and a fresh code appears on the same connection - no
manual cleanup on either machine.

## On the wire

**In short:** length-prefixed binary frames over TCP; plaintext only during
the handshake, sealed forever after.

<img src="images/framing.png" alt="plaintext and encrypted frame formats" width="860">

Connections use `TCP_NODELAY` for latency. The moment authentication
succeeds, framing switches to the sealed form and never goes back.

A frame that fails its authentication tag drops the connection immediately -
the channel never limps along after tampering. A malformed payload inside a
valid frame is logged and skipped.

The very first message carries the protocol version and the sender's
direction, so an incompatible version - or two machines pointing the same
way - is reported clearly at connect time instead of failing strangely
later.

## Staying healthy

**In short:** the connection maintains itself, and no failure may ever leave
stuck keys or a hidden cursor behind.

- **Keepalive that costs nothing during use.** A ping is sent only after 2 s
  of complete silence; forwarded input already proves liveness. Six seconds
  of no traffic tears the connection down. Pairing-code entry pauses the
  clock (with a hard deadline).
- **No stuck input, ever.** The controlled side tracks every held button,
  key, and modifier, and force-releases them on release, disconnect, or
  shutdown.
- **Drags never tear.** Switching is suppressed while a mouse button is
  down, so a file drop cannot be ripped across machines mid-flight.
- **Clipboard without re-sends.** Content is read, hashed, and sent only
  when it genuinely changed - switching back and forth never re-transfers a
  10 MB screenshot. Text and images sync; transfers cap at 10 MB.
- **Scroll fidelity.** Fractional trackpad deltas accumulate instead of
  being truncated, so slow precise scrolling works remotely.

## Security model

What the design guarantees:

- Pairing plus the per-connection challenge proves the peer knows the shared
  secret; nonces prevent replaying an old handshake.
- An unauthenticated peer cannot inject input or touch the clipboard - only
  handshake messages are accepted before authentication completes.
- All post-handshake traffic is encrypted and authenticated. A passive
  sniffer sees hostnames, direction, and ciphertext. An active attacker who
  tampers with a frame kills the connection at the first failed tag check.
- The protocol refuses to talk to older plaintext versions rather than
  silently degrading.

Honest caveats:

- The 6-digit code is low-entropy. It is used once and never sent over the
  network, but an attacker who records the *first* pairing handshake could
  brute-force the code offline (PBKDF2 with 100k iterations slows this).
  Pair on a network you trust.
- No forward secrecy: someone who obtains the saved pairing file can decrypt
  recorded past sessions of that pairing. `tandem unpair` + re-pair rotates
  the secret.
- A malicious LAN device can trigger a pairing *prompt* by advertising your
  peer's hostname, but cannot complete it without the code from your screen.
  Never type a code that isn't displayed on your own Mac.
- Denial of service (connection spam, mDNS games) is not defended against.

## Testing

Everything that doesn't need real input permissions runs in CI on macOS
runners, across Python 3.11-3.13:

- Protocol round-trips for every message type.
- Multi-monitor geometry on injected arrangements.
- The full handshake-to-encrypted-session path between real instances over
  loopback TCP, including a wire sniff proving plaintext never appears after
  AUTH_OK.
- A three-instance chain exercising walk-through relay, clipboard
  propagation, and mid-chain failure.
- Edge-detection timing under a fake clock, and stuck-input release on
  disconnect.

What requires a logged-in session with Accessibility permission - live event
capture, cursor warping, real mDNS - is validated manually between real
machines.
