# t3po
Public standalone multi-bot orchestration engine for T3 Code (Win/macOS/Linux; Python 3.10+ stdlib only).

## Map
- Docs: `README.md`, `SETUP.md`, `BOT-BUILDER.md`, `ARCHITECTURE.md`, `skills/t3po/SKILL.md`.
- Code: `t3po_cli.py`, `src/t3po/` (`config`, `core`, `platform_ops`, `bus`, `decisions`, `t3db`, `botd`, `memlog`, `dispatch`, `dashboard`, `tracker`, `scheduler`, `scaffold`, `cli`), `tests/`.

## Rules
- **Stdlib Python 3.10+ only** (zero third-party runtime deps).
- **Zero personal data or local paths:** `tests/test_privacy_hygiene.py` must pass.
- **Fail-closed:** open `statev2.sqlite` strictly read-only (`mode=ro`, `PRAGMA query_only=ON`); webhooks stay opaque; `--dry-run`/`--preflight` never mutate state.
- **Separation:** engine stays here; user workspaces live in a separate non-git folder via `config.json`.
- **Tests:** `python -m unittest discover -s tests -v`.
