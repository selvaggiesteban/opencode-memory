# Security and privacy model

ocmem processes material that is sensitive by nature: transcripts that may contain credentials, local paths, client names and commercial decisions. This document describes the controls and the boundaries of the public repository.

## 1. Assets and threats

| Asset | Threat | Primary control |
|---|---|---|
| Credentials in transcripts | Committed to a repository, sent to a model, or written to logs | Deterministic redaction before indexing and before egress |
| Source database | Accidental modification or corruption | Read-only access or snapshots only |
| Client/personal separation | Cross-tenant leakage in answers | `workspace_id` on every row, mandatory query filter |
| Local paths and identities | Disclosure of usernames, directory layouts, private domains | Path normalization, fictional examples, publishable-content audit |
| Model spend | Unexpected network calls and cost | Offline mock by default, explicit network opt-in, batch cost ceiling |

## 2. Controls in the code

- **Read-only source.** The source is opened with `mode=ro` or copied through SQLite's backup API. The pipeline never writes to it.
- **Redaction before indexing.** Secrets are replaced by `«SECRETO:sha8»` placeholders. Only the hash prefix is retained for audit purposes.
- **Redaction before egress.** `RedactingProvider` redacts and revalidates every outbound payload; `assert_safe` raises if a secret survives.
- **Network disabled by default.** `OCMEM_ENRICH_ALLOW_NETWORK` must be `1`, and an endpoint must be configured explicitly.
- **Tenant enforcement.** The MCP server and query layer require `workspace` and filter in SQL. Quarantined sessions are excluded from search.
- **Audit without disclosure.** Substitutions and MCP calls are logged by hash, never by content.
- **Verification.** `scripts/verificar.py` rescans the canonical store and fails on residue. `scripts/extraer.py --check-secrets` does the same during extraction.

## 3. What is never published

The public repository must never contain:

- real transcripts, messages or session exports;
- generated reports, dashboards built from real data, or inventories of real sessions;
- databases, snapshots, WAL/SHM files or migration payloads;
- real client names, private domains, personal email addresses or phone numbers;
- credentials, tokens, app passwords, private keys or `.env` files (`.env.example` is the only exception and contains placeholders);
- local absolute paths containing a username;
- screenshots, recordings or any personal media.

`.gitignore` excludes these categories, and `scripts/audit_public.py` fails the release if any of them slips through.

## 4. Reporting a vulnerability

Please report security issues **privately**:

1. Open a new **security advisory** in the repository (GitHub → Security → Advisories → *Report a vulnerability*).
2. If advisories are not enabled, open an issue **without** including the sensitive content, and ask for a private channel.
3. Include: affected version or commit, reproduction steps, impact, and whether credentials are involved. **Never** paste a real secret into a report; redact it first.

Do not open a public issue containing secrets, personal data or client information.

## 5. If a secret is committed by accident

1. Rotate or revoke the credential **immediately** — deletion alone is not remediation.
2. Remove it from the branch and from history (a single-commit release makes this simple: reset and force-push the clean state).
3. Assume anything already pushed has been read: GitHub caches views and third parties mirror public repositories.
4. Re-run `python scripts/audit_public.py` and the secret-scanning workflow before pushing again.
5. Record the incident and the control that failed, and extend the auditor so it cannot happen again.

## 6. Responsible use

- Only import history you are entitled to process.
- Respect the licenses and confidentiality of the material being indexed.
- Do not use the tool to build distributable datasets of other people's conversations.
- Delete local data on request and keep a record of its provenance.
