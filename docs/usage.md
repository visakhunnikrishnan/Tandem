# Using Tandem

Tandem lets you control your Macs with one keyboard and trackpad. Run it on
every machine, pair them once with a 6-digit code, and slide your cursor off
the edge of one screen to control the next - with your clipboard following
you across. Two Macs need zero configuration; three or more form a
left-to-right chain.

## Requirements

- Two or more Macs on the same local network (Wi‑Fi or Ethernet)
- macOS with Python 3.11+
- Accessibility permission for the app you run Tandem from (see below)

## Installation

The recommended way is [pipx](https://pipx.pypa.io), which keeps Tandem in its
own environment:

```sh
pipx install tandem-kvm
```

Or with pip:

```sh
python3 -m pip install tandem-kvm
```

The PyPI package is named `tandem-kvm` (the plain `tandem` name belongs to an
unrelated project); either way, the installed command is just `tandem`.

Or from a source checkout:

```sh
git clone https://github.com/visakhunnikrishnan/Tandem.git
cd Tandem
python3 -m venv .venv
.venv/bin/pip install -e .
```

Install it on **every** Mac.

## Granting permissions

Tandem captures and injects keyboard/mouse events, which macOS gates behind
the Accessibility permission:

1. Open **System Settings → Privacy & Security → Accessibility**
2. Add and enable the app you run Tandem from - usually **Terminal** or
   **iTerm2** (if you installed with pipx/pip, it's still the terminal app
   that needs the permission, not Python itself)
3. Some setups also require **Input Monitoring** for the same app
4. Restart Tandem after granting

You can verify everything at any time with:

```sh
tandem doctor
```

which checks macOS/Python versions, displays, the Accessibility permission,
port availability, and saved pairings.

## Running

Decide where the second Mac physically sits relative to the first. On the Mac
whose peer is to the **right**:

```sh
tandem --direction right
```

On the other Mac (whose peer is to the **left**):

```sh
tandem --direction left
```

The two directions must be complementary - Tandem warns you at connect time if
both machines claim the peer is on the same side.

The machines find each other automatically via Bonjour (mDNS); no IP addresses
to type. macOS may ask to allow incoming network connections the first time -
allow it.

If your network blocks Bonjour (common on corporate or guest Wi‑Fi), skip
discovery and connect directly:

```sh
tandem --direction right --connect 192.168.1.20        # default port
tandem --direction right --connect mac-studio.local:59483
```

Only one side needs `--connect`; pairing and everything else works the same.

### Three or more Macs (chains)

Arrange any number of Macs in a row by naming each machine's neighbors with
`--left` and `--right` (the advertised hostname - run `tandem` once or check
`tandem doctor` to see a machine's name). For a MacBook Air, MacBook Pro,
and Mac mini sitting left to right:

```sh
# MacBook Air (leftmost):
tandem --right macbook-pro

# MacBook Pro (middle):
tandem --left macbook-air --right mac-mini

# Mac mini (rightmost):
tandem --left macbook-pro
```

Each adjacent pair pairs and encrypts independently - you'll type one
pairing code per hop the first time. After that, just keep pushing: the
cursor walks off the Air, across the Pro, and onto the mini, with the middle
machine relaying input along the chain. The clipboard follows the cursor
across all machines.

Notes for chains:

- Hostnames are matched case-insensitively; a machine not named in anyone's
  `--left`/`--right` is ignored.
- `--direction` and `--connect` are for two-machine mode; chains rely on
  Bonjour discovery.
- If a middle machine quits, the two ends simply can't reach each other
  until it returns - each hop reconnects automatically.

### First-time pairing

On first connection, one machine prints a **6-digit pairing code** and the
other prompts you to type it in. This proves the two machines are yours and
derives a shared secret, stored in `~/.config/tandem/pairing.json` (owner-only
permissions). Subsequent connections authenticate automatically.

If you mistype the code, the connection drops and retries with a fresh code.
If one machine forgets the pairing (reinstall, cleared config), the pair
automatically falls back to a fresh pairing code - no manual cleanup needed.

### Day-to-day use

- **Switch**: push the cursor against the outer edge facing the other Mac and
  let it rest there for a moment (50 ms by default). The cursor appears on the
  other machine at the matching height.
- **Switch back**: push the cursor against the edge facing your original Mac.
- **Clipboard**: text and images sync live - copy on one Mac, paste on the
  other, whichever machine you're currently controlling (disable with
  `--no-clipboard`).
- **Quit**: `Ctrl+C` in the terminal running Tandem.

Tandem runs in the foreground and stops when its terminal window closes, so
keep a terminal tab open on each Mac while you use it. Running it as a
background service that starts at login isn't supported yet - launchd
support is planned.

Disconnections (sleep, network blips, the other machine restarting) are
handled automatically - Tandem reconnects with backoff as soon as the peer is
reachable again, and never leaves keys or mouse buttons "stuck down" on the
other machine.

### Multiple monitors

Tandem is aware of your full display arrangement:

<img src="images/edges.png" alt="seam vs outer edge on a multi-monitor arrangement" width="820">

- Switching only triggers at the **outer** edge of the whole arrangement -
  moving between your own monitors never switches machines.
- The switch works from whichever display sits at that outer edge, including
  L-shaped and stacked arrangements.
- Plugging in or unplugging a monitor while Tandem runs is picked up
  automatically.

## Configuration file

Anything you'd pass as a flag can live in `~/.config/tandem/config.toml`
instead, so you can run bare `tandem`:

```toml
direction = "right"
# left = "macbook-air"    # chain mode: named neighbors instead of direction
# right = "mac-mini"
port = 59483
# connect = "192.168.1.20:59483"   # direct connect, skip mDNS
clipboard = true
dwell_ms = 50
cooldown_ms = 500
# log_level = "INFO"   # default WARNING; or run with --debug
# hostname = "custom-name"
```

Precedence: CLI flags override the config file, which overrides built-in
defaults. `tandem doctor` shows whether the file was found and which keys it
sets; unknown keys produce a warning, type errors are rejected.

## Command reference

```
tandem [start] [options]   Run Tandem (start is implied)
tandem pairings            List saved peer pairings
tandem unpair <hostname>   Remove a saved pairing
tandem unpair --all        Remove all saved pairings
tandem doctor              Check permissions, displays, and prerequisites
tandem --version           Show version
```

Options for `start`:

| Option | Default | Description |
|---|---|---|
| `--direction {left,right}` | `right` | Which side the peer machine is on (two-machine mode) |
| `--left NAME` | - | Hostname of the machine on your left (chain mode) |
| `--right NAME` | - | Hostname of the machine on your right (chain mode) |
| `--port PORT` | `59483` | TCP port for peer communication |
| `--connect HOST[:PORT]` | - | Connect directly, skipping mDNS discovery |
| `--hostname NAME` | system hostname | Name advertised to the peer |
| `--dwell-ms MS` | `50` | How long the cursor must rest at the edge |
| `--cooldown-ms MS` | `500` | Minimum time between switches |
| `--no-clipboard` | off | Disable clipboard sync |
| `--debug` | off | Verbose logging of every connection/control event |
| `--log-level LEVEL` | `WARNING` | `DEBUG`, `INFO`, `WARNING`, or `ERROR` |

## Troubleshooting

**"Failed to create CGEventTap" or Tandem exits immediately**
Accessibility permission is missing for your terminal app. Grant it (see
above) and restart Tandem. Run `tandem doctor` to confirm.

**The machines never find each other**
Both must be on the same network, and mDNS (Bonjour) must not be blocked.
Check that the macOS firewall allows incoming connections for your terminal /
Python, and that both machines run the same Tandem version. Corporate networks
often filter mDNS - use `--connect <ip-of-other-mac>` to bypass discovery
entirely (find the IP in System Settings → Network).

**"Could not listen on port 59483"**
Another Tandem instance is already running, or something else uses the port.
Quit the other instance or pass `--port` (the same value on both machines is
not required - each side advertises its own port).

**Switching triggers when I move between my own monitors**
This should not happen - edges between your own displays are ignored. If it
does, run with `--debug` and
[file an issue](https://github.com/visakhunnikrishnan/Tandem/issues)
including your display arrangement (`tandem doctor` prints it).

**A pairing prompt appears out of nowhere**
One side lost its saved pairing, or a different machine with the same hostname
appeared on the network. Only type the code if it's shown on your own other
Mac. See the security notes in [architecture.md](architecture.md).

**Keyboard input doesn't reach password fields on the controlled Mac**
macOS "secure input" blocks synthetic keyboard events in some password fields
and secure prompts by design. Type those directly on the target machine.

**Latency feels high**
Tandem is limited by your network. Wi‑Fi with heavy interference adds jitter;
Ethernet between the machines gives the best experience. `--debug`
logs round-trip latency measurements.

## Known limitations

- Machines form a **row** (left-to-right chain); L-shaped or grid
  arrangements of *machines* are not supported (multi-monitor arrangements
  per machine are, including L-shapes).
- macOS only.
- All machines must run the **same Tandem version** - the encrypted protocol
  refuses to talk to older releases, with a clear error telling you to update.
- Drag-and-drop of files across machines is not possible (the clipboard is
  synced instead). A drag in progress blocks switching until you release the
  button, so you never lose a drop mid-flight.
