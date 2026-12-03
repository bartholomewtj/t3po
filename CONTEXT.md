# t3po — Repo Map & Standing Rules

Public standalone multi-bot orchestration engine for T3 Code (Windows, macOS, Linux; Python 3.10+ stdlib only).

## Map
- `README.md` — human overview + copy-paste prompt to point a T3 Code agent at `SETUP.md`.
- `SETUP.md` — agent-facing installation runbook + interactive 3-part setup questionnaire.
- `BOT-BUILDER.md` — reusable Day-2 guide to add, customize, or remove bots.
- `ARCHITECTURE.md` — bus schema, wake admission gate, security model, and `config.json` reference.
- `skills/t3po/SKILL.md` — optional agent skill wrapper pointing to `SETUP.md` and `BOT-BUILDER.md`.
- `t3po_cli.py` — zero-install CLI entry point (`python -I /path/to/t3po/t3po_cli.py ...`).
- `src/t3po/` — pure Python stdlib engine:
  - `config.py`, `core.py`, `platform_ops.py` — workspace config, helpers, Win/macOS/Linux adapters.
  - `bus.py`, `decisions.py` — WAL SQLite message bus (`now`/`digest`/`passive`, dedupe, revision-checked `ack`, loop guard, untrusted fences, append-only `probe_runs`, FTS5 `messages_fts`) plus `decisions` table (`D-<n>` tracking, CWD isolation, generated `pending-decisions.md`, fail-open `decision-hook`).
  - `t3db.py`, `botd.py` — read-only T3 `statev2.sqlite` inspection (threads, scheduled tasks, durable workflows), fail-closed `settle-candidates`, `tasks-drift`, `snapshot` (head+tail journal clipping + open decisions + 0-token L1 history index).
  - `memlog.py` — per-bot isolated immutable event log (`<bot>/state/events.sqlite`, WAL + FTS5) with strictly read-only SQL authorizer, CWD isolation, secret scrubbing, and `t3po log` (`sync`, `describe`, `search`, `read`, `query`).
  - `dispatch.py` — workflow-aware admission-gated wake dispatcher, 0-token `digest-gate` and `health-gate` (including paused durable workflows).
  - `dashboard.py`, `tracker.py` — action-first lean digest + full compact dashboard (unified Needs you & Decisions, closed-decision filtering, cross-bot todo dedupe, workflows strip) + generic markdown-table HTML tracker.
  - `scheduler.py` — Windows Task Scheduler, macOS `launchd`, Linux `systemd --user` / `cron`, and `t3-only` mode.
  - `scaffold.py`, `cli.py` — `init`, `add-bot`, `remove-bot`, `sync`, `upgrade`, `doctor`, `preflight`, `secret`.
- `tests/` — stdlib `unittest` suite including 3-OS mocked adapters, temp-workspace e2e smoke test, and PII-leak gate.

## Standing rules
- **Zero third-party runtime dependencies:** stdlib Python 3.10+ only.
- **No personal data or hardcoded local paths:** `tests/test_privacy_hygiene.py` must pass on every change.
- **Fail-closed safety:** `statev2.sqlite` is opened strictly read-only (`mode=ro`, `PRAGMA query_only=ON`); webhook payloads stay opaque (no subjects, slugs, or bodies); `--dry-run` and `--preflight` never mutate state.
- **Separate engine vs workspace:** engine code lives here; user workspaces live in a separate non-git folder configured via `config.json` and invoked via `<workspace>/bin/t3po.py`.
- **Tests:** run `python -m unittest discover -s tests -v` from this repo root.
