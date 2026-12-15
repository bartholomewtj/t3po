# t3po

**A Chief-of-Staff multi-bot orchestration engine for [T3 Code](https://t3.codes).**

`t3po` turns T3 Code into a quiet, disciplined personal bot fleet: one **Chief-of-Staff router** (`t3po`) coordinates specialist worker bots (starting with an optional **Email Triage** blueprint plus any custom bots you design), backed by a zero-token local SQLite message bus, an admission-gated webhook wake dispatcher, rendered HTML digests/dashboards, and least-privilege safety rails.

Works with **any model provider inside T3 Code** (Claude Code, Codex, Antigravity/Gemini) on **Windows, macOS, and Linux** using **Python 3.10+ stdlib only** (zero third-party dependencies).

> **Platform maturity note:** Windows Task Scheduler + T3 Code is live battle-tested; macOS (`launchd`) and Linux (`systemd --user` / `cron`) are covered by automated 3-OS CI tests.

---

## Install in 3 minutes (point your agent at `t3po`)

**Prerequisites:**
- **Python 3.10+** (stdlib only — no `pip install` required)
- **T3 Code** with **T3 Connect enabled** (required so `schedule_task` returns `W-WAKE` webhook URLs)
- Start setup from a thread in **`auto`** or **`full-access`** runtime mode (avoid `approval-required`, which pauses initial bot wiring and unattended wakes)

You don't have to hand-edit config files. Open any thread in **T3 Code** and paste this prompt:

```text
Clone https://github.com/bartholomewtj/t3po to ~/.t3po/engine (or pull latest if it already exists) and follow SETUP.md to set up my t3po bot fleet.
```

Your agent will:
1. Run an automated **preflight check** (Python version, T3 Code `statev2.sqlite`, available providers/models).
2. Walk you through a short **3-part setup questionnaire** (workspace path, timezone/quiet hours, digest schedule, safety/shadow-mode defaults, your model picks, and whether to include `emails` and/or custom bots).
3. Scaffold your **private, non-git workspace** (separate from the engine repo so personal memory, desks, and `bus.sqlite` can never be pushed to git).
4. Create each bot's dedicated T3 Project, launch its permanent thread, wire `W-WAKE` webhooks (secrets stored outside the workspace with strict user-only permissions), optionally install OS background gates, and verify everything with a live dashboard preview.

Want to install it as an agent skill too? See [`skills/t3po/SKILL.md`](skills/t3po/SKILL.md).

---

## How it works

```mermaid
flowchart TD
    subgraph Producers["Producers (0-token Gates & Active Bots)"]
        P1["OS Scheduler Gates: dispatch (2m), health-gate, digest-gate, dashboard"]
        P2["Worker Bots & Router (t3po bus send)"]
    end

    subgraph ControlPlane["Local Control Plane (Python Stdlib + SQLite WAL)"]
        BUS[("shared/bus.sqlite: messages · decisions · messages_fts · wake_reservations · probe_state · probe_runs · wake_log")]
        LOG[("<bot>/state/events.sqlite: isolated L2 log + FTS5")]
        DESK["router/state/desk/<bot>.md (router-owned)"]
        SNAP["botd snapshot -> state/journal-auto.md (fenced + L1 index)"]
        REND["dashboard renderer (--preflight read-only | HTML)"]
        DISP["t3po dispatch (BEGIN IMMEDIATE reserve + admission gate)"]
    end

    subgraph Gate["Admission Gate"]
        G1["T3 alive · Quiet hours · Concurrency cap · RAM headroom · Recent-chat guard · Circuit breaker"]
    end

    subgraph Agents["T3 Code Bot Projects"]
        WH["W-WAKE Webhook (opaque slug-free payload)"]
        BOTS["t3po Router (freshSession: false) & Workers (freshSession: true)"]
    end

    P1 --> BUS
    P2 --> BUS
    BUS -- "passive (0 tokens)" --> SNAP
    LOG -- "L1 index (0 tokens)" --> SNAP
    BUS -- "digest (0 tokens)" --> REND
    DESK --> REND
    BUS -- "now" --> DISP
    DISP --> G1
    G1 -- "admitted" --> WH
    WH --> BOTS
    BOTS -- "bus inbox / ack (--revision)" --> BUS
    BOTS -- "t3po log (read-only FTS5/SQL)" --> LOG
```

### Why `t3po` stays quiet and safe
- **Zero-token routine traffic:** Routine updates (`--wake digest`) and shared-rule updates (`--wake passive`) sit in `bus.sqlite` at **0 LLM tokens**. Digests and daily health checks preflight locally and only wake `t3po` when there is real content or an issue.
- **Admission-gated wakes:** Prevents wake storms, offline webhook replay bursts, and RAM exhaustion by checking T3 liveness, active registered bot threads + running T3 durable workflows (without letting interactive coding chats starve wakes), system memory, quiet hours, recent interactive chat, and per-bot hourly circuit breakers before POSTing an **opaque, slug-free** webhook payload.
- **Structured owner decisions (`bus decision` + fail-open hook):** Tracks every open/resolved decision (`D-<n>`) in `shared/bus.sqlite`, generates `shared/pending-decisions.md` automatically, surfaces open questions in Claude Code's `UserPromptSubmit` hook (`decision-hook`, strictly fail-open) and `state/journal-auto.md`, and leads every dashboard/digest with a unified **Needs you & Decisions** box (workflow approvals, open decisions, and deduplicated action items).
- **Hardened safety defaults:**
  - Universal hard limits (never send mail/messages, spend money, delete, deploy, auto-PR, or log secrets without explicit owner approval).
  - **Shadow mode on by default** for new worker bots (read-only for 3 runs until you approve flipping live via a question card).
  - Random-nonce `=== UNTRUSTED DATA ===` fences on all bus inbox messages, cwd sender verification, `t3_thread_read` verification for relayed high-risk approvals, and per-bot `.claude/settings.json` tool deny lists.
- **Auto-settling quiet threads:** Fail-closed sweep settles idle worker threads when nothing waits for you, keeping your T3 sidebar calm (`t3po` itself is never auto-settled).
- **Three-tier memory over immutable logs (`t3po log`):** Keeps `memory.md` tiny (<=4 KB L0 hot cache) while indexing each bot's own T3 runs, tool outputs, owner card answers, bus messages, and append-only `probe_runs` into a strictly isolated `<bot>/state/events.sqlite` (WAL + FTS5) with a 0-token L1 index in `state/journal-auto.md` and a read-only SQLite authorizer for agentic search/SQL.

---

## Day-2: Growing & maintaining your fleet

Once set up, just ask your **`t3po`** router thread in plain English:
- *"Add a new bot to watch my site uptime"* → follows [`BOT-BUILDER.md`](BOT-BUILDER.md)
- *"Show my dashboard"* → renders the live Ledger HTML dashboard inline via `html_render`
- *"Remove the scout bot"* → archives its folder safely to `_archive/` and cleans up config/registry

### Updating the engine
```bash
git -C ~/.t3po/engine pull
python3 -I ~/t3po-bots/bin/t3po.py upgrade   # Windows PowerShell: python -I "$HOME\t3po-bots\bin\t3po.py" upgrade
```

### Emergency pause (kill switch)
Create an empty file at `<workspace>/router/state/dispatch.disabled` to pause all outgoing webhook wakes immediately without losing queued bus messages. Delete the file to resume.

---

## Manual CLI quickstart (optional)

If you prefer setting up manually instead of using your agent (use `python` on Windows, `python3` on macOS/Linux; on Windows replace `~` with `$HOME` in PowerShell or `%USERPROFILE%` in `cmd.exe`):

```bash
git clone https://github.com/bartholomewtj/t3po.git ~/.t3po/engine
python3 -I ~/.t3po/engine/t3po_cli.py preflight
python3 -I ~/.t3po/engine/t3po_cli.py init --root ~/t3po-bots --owner "Alex"
python3 -I ~/t3po-bots/bin/t3po.py add-bot --slug emails --name "Emails" --blueprint emails --email-address "you@example.com"
python3 -I ~/t3po-bots/bin/t3po.py scheduler plan --dry-run
python3 -I ~/t3po-bots/bin/t3po.py doctor
```

> Note: `doctor` exits `1` until each bot's T3 Project, thread (`wire-bot --thread-id`), and `W-WAKE` webhook secret (`secret set-wake --stdin`) are wired (see [`SETUP.md`](SETUP.md) Phase 3).

You can also install the CLI into an environment with `pip install -e ~/.t3po/engine` (still zero external dependencies).

---

## Documentation
- [`SETUP.md`](SETUP.md) — Agent installation runbook & interactive 3-part setup questionnaire
- [`BOT-BUILDER.md`](BOT-BUILDER.md) — Adding, customizing, flipping live, and removing bots
- [`ARCHITECTURE.md`](ARCHITECTURE.md) — Bus schema, admission gate, security model, and `config.json` reference
- [`skills/t3po/SKILL.md`](skills/t3po/SKILL.md) — Optional agent skill wrapper

## Development history
t3po began as the bot tooling inside a private personal-automation workspace. It was extracted as this standalone, de-personalised engine on 2 December 2026, which is why the history starts with one large commit. All changes since then are made here, through pull requests.

## License
MIT — see [`LICENSE`](LICENSE).
