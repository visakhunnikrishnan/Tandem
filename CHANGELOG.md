# Changelog

## Unreleased

- Multi-Mac chains: control any number of Macs arranged in a row. Name each
  machine's neighbors with `--left`/`--right` (or `left`/`right` in the
  config file) and the cursor walks across all of them; middle machines
  relay input along the chain, the clipboard follows, and each adjacent pair
  keeps its own pairing and encryption. If a chain member drops out, the
  session degrades gracefully - the cursor falls back to the previous
  machine and no keys are left stuck anywhere.
- Returning control now places the cursor at the height it left the other
  screen, instead of a fixed park position.
- Protocol v4 (breaking): all machines must update together.

## 0.3.0

First public release.

- Control two Macs with one keyboard and trackpad: pair once with a 6-digit
  code, then push the cursor off the edge of one screen to control the other.
- Zero configuration: machines find each other via Bonjour, with LAN-first
  dialing across all advertised interfaces and `--connect host` for networks
  that block mDNS.
- Session encryption: PBKDF2-derived pairing key, per-connection
  challenge-response, and ChaCha20-Poly1305 on all post-handshake traffic;
  stale pairings recover automatically with a fresh code.
- Multi-monitor aware switching: only the outer edge of the whole display
  arrangement switches, never a seam between your own monitors.
- Live clipboard sync for text and images, deduplicated so nothing transfers
  twice; `--no-clipboard` to disable.
- CLI: `tandem doctor` (permissions/environment checks), `tandem pairings`,
  `tandem unpair`, config file at `~/.config/tandem/config.toml`.
- Resilience: automatic reconnection after sleep or network blips; no stuck
  keys, phantom modifiers, or hidden cursors when a connection drops
  mid-action.
- Fixed: phantom edge switches after idle time or when the other machine's
  cursor was left at the shared edge - Tandem's own injected events are now
  tagged and ignored by its capture layer, and the switch dwell must be
  observed continuously.
