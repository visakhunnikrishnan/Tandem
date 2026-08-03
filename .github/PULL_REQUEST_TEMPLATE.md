## What & why

<!-- One or two sentences: what changes, and what a user or contributor gains. -->

## Checklist

- [ ] `ruff check tandem tests` and `python -m unittest discover -s tests` pass locally
- [ ] Tests added/updated for any behavior change
- [ ] Anything touching live capture/injection/mDNS was validated between two
      real machines (say what you tested)
- [ ] `CHANGELOG.md` has a one-line user-facing entry under `## Unreleased`
      (skip for internal/CI-only changes)
