[![CI](https://github.com/visakhunnikrishnan/Tandem/actions/workflows/ci.yml/badge.svg)](https://github.com/visakhunnikrishnan/Tandem/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/tandem-kvm)](https://pypi.org/project/tandem-kvm/)
[![Python versions](https://img.shields.io/pypi/pyversions/tandem-kvm)](https://pypi.org/project/tandem-kvm/)
[![License](https://img.shields.io/pypi/l/tandem-kvm)](https://github.com/visakhunnikrishnan/Tandem/blob/main/LICENSE)

<img src="https://raw.githubusercontent.com/visakhunnikrishnan/Tandem/main/docs/images/banner.jpg" alt="Tandem - one keyboard and trackpad, all your Macs" width="100%">

Run `tandem` on two Macs sitting side by side, pair them once with a 6-digit
code, then just push your cursor off the edge of one screen to control the
other machine - clipboard included.

Tandem exists because macOS's built-in Universal Control is flaky in daily
use: devices stop seeing each other after sleep, reconnection is
hit-or-miss, and when it silently fails there is nothing to inspect or
restart. Tandem is the dependable alternative - explicit pairing, automatic
reconnection, `tandem doctor` to diagnose, and logs you can actually read
when something goes wrong.

- **Zero configuration** - machines find each other via Bonjour; no IPs, no
  server (and `--connect host` for networks that block mDNS).
- **Multi-monitor aware** - switching only happens at the outer edge of your
  whole display arrangement, never between your own monitors.
- **Live clipboard sync** - copy on one Mac, paste on the other; text and
  images, deduplicated so nothing is transferred twice.
- **Encrypted** - a one-time pairing code, per-connection challenge–response,
  and ChaCha20-Poly1305 session encryption on everything that follows.
- **Resilient** - automatic reconnection after sleep or network blips, and no
  stuck keys or hidden cursors if a connection drops mid-action.

<img src="https://raw.githubusercontent.com/visakhunnikrishnan/Tandem/main/docs/images/demo.gif" alt="two Macs pairing in the terminal, then one cursor sliding across both" width="820">

## Quick start

Requires macOS with Python 3.11+. On both Macs:

```sh
pipx install tandem-kvm   # or: pip install tandem-kvm
tandem doctor             # verify permissions & environment
```

(The package is named `tandem-kvm` on PyPI - KVM (keyboard, video, mouse);
the command it installs is just `tandem`.)

Then, with the second Mac to the right of the first:

```sh
# Mac on the left:
tandem --direction right

# Mac on the right:
tandem --direction left
```

Type the pairing code when prompted, and slide your cursor across.

**Three or more Macs?** Name each machine's neighbors instead and they form
a chain the cursor walks across:

```sh
tandem --right macbook-pro                       # leftmost Mac
tandem --left macbook-air --right mac-mini       # middle Mac
tandem --left macbook-pro                        # rightmost Mac
```

macOS will require the **Accessibility** permission for your terminal app
(System Settings → Privacy & Security → Accessibility). `tandem doctor` tells
you if anything is missing.

## How it works

<img src="https://raw.githubusercontent.com/visakhunnikrishnan/Tandem/main/docs/images/edges.png" alt="switching happens at the outer edge of the whole arrangement, never between your own monitors" width="820">

Every machine runs the identical program - no server, no client. They find
each other over Bonjour, prove themselves with a one-time pairing code, and
stream input over encrypted connections. Switching triggers only at the
outer edge of your whole display arrangement, so moving between your own
monitors never switches machines. With three or more Macs in a chain, the
middle machines relay input along, so the cursor walks from one end to the
other. The mechanisms - control modes, edge geometry, chains and relay,
pairing and encryption, the wire protocol - are explained in
[docs/architecture.md](docs/architecture.md).

## Documentation

- [Usage guide](docs/usage.md)
- [How Tandem works](docs/architecture.md)

## Status & limitations

Tandem is beta software and macOS-only. Machines connect in a left-to-right
chain (two Macs need zero configuration; more just name their neighbors),
and all machines must run the same version. See the
[security model](docs/architecture.md#security-model) for the honest fine
print on what the encryption does and doesn't protect against.

## Development

Requires Python 3.11+.

```sh
git clone https://github.com/visakhunnikrishnan/Tandem.git && cd Tandem
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m unittest discover -s tests   # run the test suite
.venv/bin/ruff check tandem tests                # lint
```

## License

[MIT](LICENSE)
