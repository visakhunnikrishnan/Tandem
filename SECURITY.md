# Security Policy

## Supported versions

| Version | Supported |
|---|---|
| 0.3.x | ✅ |
| < 0.3 | ❌ |

## Reporting a vulnerability

Please do not open a public issue for security problems.

Report privately via [GitHub's private vulnerability reporting](https://github.com/visakhunnikrishnan/Tandem/security/advisories/new).

You can expect an acknowledgement within 7 days. Please include reproduction
steps if possible.

Tandem's threat model - what the encryption does and doesn't protect against -
is documented in the
[security model](docs/architecture.md#security-model). Known, documented
limitations (offline brute-force of a recorded first pairing, no forward
secrecy, LAN denial of service) are accepted trade-offs rather than
vulnerabilities, but reports that show them to be worse than documented are
very welcome.
