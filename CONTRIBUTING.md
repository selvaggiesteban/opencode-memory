# Contributing

Thanks for helping improve ocmem. The project values small, reviewable changes with tests and no real data.

## Ground rules

1. **No real data, ever.** No transcripts, client names, private domains, personal emails, real session IDs or absolute paths containing a username. Examples and fixtures must be obviously fictional.
2. **No secrets.** No tokens, keys, app passwords or connection strings. Fake tokens used to test the redaction engine must be clearly synthetic.
3. **Standard library first.** The core has no required third-party dependencies. New dependencies need a strong justification and belong in an optional extra.
4. **English only** in code, comments, documentation, CLI output and commit messages.
5. **Read-only source.** Never add code that writes to the source database.
6. **Tenant isolation is not optional.** Any new query path must require and enforce `workspace`.

## Setup

```bash
git clone https://github.com/selvaggiesteban/opencode-memory.git
cd opencode-memory
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"
```

## Before opening a pull request

```bash
pytest -q
python scripts/audit_public.py
ruff check .
ruff format --check .
```

If you changed extraction or indexing, also run:

```bash
python scripts/verificar.py --require-extracted --require-indexed
```

## What makes a good PR

- One concern per PR, with a clear description of the behavior before and after.
- Tests for new behavior, using synthetic fixtures only.
- Documentation updated when a command, flag, environment variable or tool changes.
- No formatting-only changes mixed into functional changes.
- A note in `CHANGELOG.md` under *Unreleased* for user-visible changes.

## Bug reports

Include your Python version, operating system, the exact command you ran, the observed output and what you expected. **Redact** any sensitive content from logs before pasting them.

## Feature ideas

Open an issue describing the problem first, not the implementation. Especially welcome:

- new source readers (other transcript formats), keeping the canonical model unchanged;
- better redaction coverage with a low false-positive rate;
- additional MCP read-only tools;
- search quality improvements measured against reproducible control queries.

## Code of conduct

Participation is governed by [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
