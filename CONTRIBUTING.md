# Contributing to Tandem

Thanks for your interest! Issues, discussions, and pull requests are all
welcome.

## Development setup

Tandem is macOS-only (CoreGraphics, PyObjC) - development requires a Mac.

```bash
git clone https://github.com/visakhunnikrishnan/Tandem.git
cd Tandem
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

Python 3.11+ is required; CI tests 3.11-3.13 on macOS runners.

## Checks

Run these before opening a PR - CI enforces both:

```bash
ruff check tandem tests                          # lint
python -m unittest discover -s tests             # tests
coverage run -m unittest discover -s tests && coverage report   # CI floor: 70%
```

The test suite runs without Accessibility permission - it never creates event
taps or posts real input. Anything touching live capture, cursor warping, or
real mDNS must be validated manually between two machines; say in the PR what
you tested that way.

## Guidelines

- **Keep PRs small and focused** - one concern per PR, with tests for any
  behavior change.
- **Never break the safety invariants**: no stuck keys/buttons/modifiers on
  any disconnect path, the cursor is always restored, and unauthenticated
  peers can never inject input. Tests guard these; keep them passing.
- **Both machines run the same version** - protocol changes bump
  `PROTOCOL_VERSION` and refuse older peers rather than degrading silently.
- **Comments** state constraints the code can't express - not what the next
  line does.
- **CHANGELOG.md**: if your change is visible to users, add one short line
  under `## Unreleased` describing the effect from the user's perspective.

## Releases

Maintainer-only: bump `version` in `pyproject.toml`, rename `## Unreleased`
in `CHANGELOG.md` to the version, merge, then push a `v*` tag - the release
workflow tests, builds, publishes to PyPI, and creates the GitHub release
from the changelog.
