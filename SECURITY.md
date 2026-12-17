# Security policy

## Supported versions

| Version | Supported |
|---|---|
| `main` | ✅ |
| Released tags | Latest only |

This project is a local tool. There is no hosted service, no account system and no telemetry endpoint to attack; the meaningful risks are **credential leakage**, **source data modification** and **cross-tenant disclosure**.

## Reporting a vulnerability

Please report vulnerabilities **privately**:

1. Use GitHub **Security Advisories** on this repository (*Security → Advisories → Report a vulnerability*).
2. If advisories are unavailable, open an issue **without any sensitive content** and request a private channel.

Include:

- the affected commit or version;
- reproduction steps;
- impact and preconditions;
- whether credentials, personal data or client data are involved.

**Never** include real secrets, transcripts, personal data or client information in a report. Redact before writing.

## Response expectations

- Acknowledgement: within a few days.
- Assessment: severity, affected scope and whether data rotation is required.
- Fix: a patch on `main`, plus a note in `CHANGELOG.md` when the change is user-visible.

## If you leaked a secret

Rotate it **first**, then clean the repository. Deleting a leaked credential is not remediation: anything pushed publicly should be considered compromised.

See [docs/SECURITY.md](docs/SECURITY.md) for the full threat model, the redaction controls and the incident checklist.
