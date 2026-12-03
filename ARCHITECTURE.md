# t3po Architecture & Configuration Reference

## 1. Engine vs Workspace Separation

`t3po` deliberately separates **code** from **personal state**:

| Location | Git? | Contents |
|---|---|---|
| **Engine repo** (e.g. `~/.t3po/engine`) | Yes (public clone) | Python stdlib engine (`src/t3po/`), docs (`SETUP.md`, `BOT-BUILDER.md`), tests. Read-only during normal bot runs. |
| **User workspace** (e.g. `~/t3po-bots`) | **No** (never `git init`) | `config.json`, thin `bin/t3po.py` launcher, `POLICY.md`, `registry.md`, `shared/bus.sqlite`, `shared/FRAMEWORK.md`, and per-bot folders (`router/`, `emails/`, ...). |
| **Secrets directory** (e.g. `~/.t3po/secrets/`) | **No** (outside workspace) | `wake-<slug>-url` files (`chmod 600` on POSIX, user-only ACL on Windows). Never read by LLMs or printed to logs. |

Upgrading the engine is simply `git pull` in the engine repo followed by `python -I <workspace>/bin/t3po.py upgrade`.

---

## 2. SQLite Bus Schema (`shared/bus.sqlite`)

SQLite runs in **WAL mode** (`busy_timeout=5000`, `synchronous=NORMAL`, `foreign_keys=ON`) with six tables plus an FTS5 index:

1. **`messages`** — durable queue replacing file-per-message inboxes:
   - Wake classes:
     - `now` — immediate gated delivery via `W-WAKE` (urgent alerts, `needs_owner`, `task`, `gate`, or `reply` with `owner_approval`).
     - `digest` — router-only routine updates stored at **0 tokens** until `dashboard --view digest` renders and `bus digest-commit` stamps `digest_slot` + appends `shared/log/YYYY-MM.md`.
     - `passive` — non-urgent worker notices injected (bounded to newest 5 items / ≤1 KB, fenced) into `state/journal-auto.md` at **0 tokens**.
   - Optimistic concurrency: `dedupe_key` merges ONLY while `status='pending'` and increments `revision`. `bus ack --id <id> --revision <rev>` exits `4` on revision mismatch so bots never silently ack updated instructions.
   - Loop prevention: `bus send` exits `3` on ping-pong replies (`reply` to `reply`) or chains > 6 unless `--chain-reason` is passed.
2. **`decisions`** — permanent owner decision tracking (`D-<n>` IDs, never reused) managed via `t3po bus decision add|answer|outcome|withdraw|list|brief|view`:
   - Workers may mutate only their own rows (CWD-enforced); the router may edit any row.
   - Atomically regenerates `shared/pending-decisions.md` and feeds Claude Code's fail-open `UserPromptSubmit` hook (`t3po decision-hook --bot <slug>`), `botd snapshot`, and the action-first dashboard/digest.
   - A decision row is a record, never an approval.
3. **`wake_reservations`** — durable per-bot concurrency reservations acquired inside `BEGIN IMMEDIATE` before every webhook POST (TTL 3m on normal `200`, extended to 10m on ambiguous timeout).
4. **`probe_state`** — atomic watermarks and failure counters for deterministic gates (`digest-gate`, `health-gate`, `dispatch-dead`, and any custom local probes).
5. **`probe_runs`** — append-only time-series log written inside `probe_commit` alongside `probe_state`, preserving historical probe summaries and `metrics_json` for trend queries.
6. **`wake_log`** — wake audit trail backing the per-bot hourly circuit breaker.
7. **`messages_fts`** — SQLite FTS5 external-content index over `messages` (`subject`, `headline`, `body`, `from_bot`, `to_bot`) kept in sync via triggers.

---

## 2b. Three-Tier Memory Hierarchy (`L0` / `L1` / `L2` — `t3po log`)

- **L0 Hot Cache (0 hops):** `memory.md` (<= 4 KB standing facts, replacing superseded lines) and `state/journal.md` (<= 40 lines; `SessionStart` hooks clip head + tail so newest lines are never dropped).
- **L1 Deterministic Index (1 hop, 0 LLM tokens):** `botd snapshot` appends a bounded (<= 2 KB), random-nonce-fenced recent-runs & owner-decisions index to `state/journal-auto.md`.
- **L2 Immutable Event Log (unlimited):** `<bot>/state/events.sqlite` (WAL + FTS5) incrementally mirrors strictly scoped history:
  - Worker `<slug>`: only `<slug>`'s own T3 thread(s) (active + `previous_thread_ids` / `rotation.md` lineage), bus messages involving `<slug>`, `<slug>`'s `probe_runs`, and `<slug>/state/memory-*.md` archives.
  - Router: registered bot fleet threads + all bus/probe rows + `shared/decisions-log.md` + `shared/log/*.md` (never non-bot T3 threads).
  - Query interface (`t3po log describe|search|read|query`): CWD-enforced per-bot scope, secret redaction at ingest, random-nonce `| `-prefixed untrusted output fencing, and strictly read-only SQLite authorizer (`mode=ro`, `PRAGMA query_only=ON`, single `SELECT`/`WITH` only, progress-handler timeout, row/byte caps).

---

## 3. Admission Gate & Wake Dispatch (`t3po dispatch`)

Every controlled `now` wake passes through one single admission path:

1. **Kill switch:** if `<router>/state/dispatch.disabled` exists, exit immediately without touching messages.
2. **T3 liveness & DB readability check (before lease recovery):** verifies the local T3 process is running and `statev2.sqlite` is readable strictly read-only (`mode=ro`, `PRAGMA query_only=ON`). When T3 is closed, wakes defer as `deferred_t3_down` without POSTing to the webhook relay (preventing offline replay storms) and without falsely dead-lettering leases.
3. **Lease recovery:** expires stale reservations and re-queues expired `woken` leases whose target thread is not active in `statev2.sqlite` with exponential backoff (`+10m → +20m → +40m`). After 3 failed attempts, rows move to `dead` and alert the router.
4. **Priority ordering:** `urgent` (or `<24h` `needs_owner` deadline) → `needs_owner` → oldest due `not_before <= now`.
5. **Per-bot short transaction (`BEGIN IMMEDIATE`):** re-samples live T3 activity and system RAM, enforces:
   - Quiet hours (bypassed by `urgent` and `<24h` `needs_owner` deadlines),
   - Target idle & unreserved (and no recent interactive owner chat in `freshSession` worker threads within `recent_owner_chat_min`),
   - Background automation concurrency cap counting active registered bot threads + actively running T3 durable workflows (deduplicated when a workflow step drives a registered bot thread; excluding `waiting`/`paused` workflows and interactive non-bot chats) + all pending webhooks (including unbound) + unexpired reservations,
   - System RAM headroom (`K32GetPerformanceInfo` on Windows, `/proc/meminfo` on Linux, `vm_stat` + `sysctl hw.memsize` on macOS; fail-conservative if unreadable),
   - Per-bot hourly circuit breaker (exempts `urgent` and system alerts; aged messages >2h promote once).
6. **Opaque webhook POST (outside SQLite lock):** sends ONLY `{"bot", "wake": "now", "urgency", "attemptId"}` with `User-Agent: t3po/<version>` — zero user/model text ever crosses the webhook relay.

---

## 4. Security Boundaries

- **Untrusted data fencing:** `bus inbox` wraps `Subject`, `Headline`, and `Body` inside per-call random-nonce `=== UNTRUSTED DATA (nonce=...) ===` blocks with `| `-prefixed lines. `TRUSTED_RECIPE=<ID>` is emitted only for internal `probe:*` rows.
- **CWD identity enforcement:** `bus send` and `bus ack` derive the caller's bot slug from `cwd` when invoked inside `<workspace>/<slug>` and reject spoofing another bot. Only the router may attach `--approval`, run `record-settled`, `digest-commit`, or `dismiss-dead`.
- **Relayed approval verification:** High-risk actions (lifting a hard limit, production changes, deletes) require workers to verify the owner's actual message or completed question card in the named source thread via `t3_thread_read`.
- **Least-privilege tool denies:** Each bot's `.claude/settings.json` carries least-privilege `permissions.deny` rules (e.g., hard-denying send/reply/forward/trash/spam/delete on mail MCPs). On Codex/Antigravity harnesses where `.claude/settings.json` is ignored, `AGENTS.md` + `POLICY.md` + `freshSession: true` provide defense in depth.
- **Safe HTML links:** Both `dashboard.py` and `tracker.py` strip non-`http(s)://` URL schemes before rendering any `<a href>`.

---

## 5. `config.json` Reference

All workspace behavior is driven from `<workspace>/config.json` (no hardcoded bot specs in engine code):

| Key | Default | Description |
|---|---|---|
| `timezone` | `"local"` | `"local"` (OS timezone + DST, zero deps), IANA name (`"America/New_York"`), or fixed offset (`"+10:00"`). |
| `owner.name` | `"Owner"` | Display name used in `POLICY.md`, `FRAMEWORK.md`, and desk to-do prefix matching (`Action:` or `<Owner>:`). |
| `router.slug` / `router.name` | `"router"` / `"t3po"` | Folder slug and display name of the Chief-of-Staff router. |
| `scheduler.mode` | `"os"` | `"os"` (Task Scheduler / `launchd` / `systemd --user` / `cron`) or `"t3-only"`. |
| `scheduler.dispatch_interval_min` | `2` | Background dispatch tick interval in minutes. |
| `scheduler.health_time` | `"07:30"` | Daily zero-token `health-gate` run time (`HH:MM`). |
| `scheduler.digest_slots` | `08:30`, `13:00`, `18:30` | Zero-token `digest-gate` slots (`id`, `time`, `title`). |
| `scheduler.dashboard_times` | `["11:00", "16:00"]` | Silent zero-token full dashboard refresh times. |
| `policy.shadow_mode_default` | `true` | Start newly added worker bots in shadow mode for `shadow_runs_required` (`3`) runs. |
| `policy.auto_settle` | `true` | Enable fail-closed auto-settling of quiet worker threads idle `>= auto_settle_min_idle_min` (`5`). |
| `admission.quiet_hours_enabled` | `true` | Defer non-urgent wakes between `quiet_from` (`"22:00"`) and `quiet_until` (`"07:00"`). |
| `admission.concurrency_cap` | `2` | Max simultaneous active registered bot threads + running durable workflows + pending webhooks + reservations for non-urgent wakes. |
| `admission.concurrency_windows` | `[]` | Optional list of `{"weekday": 0..6, "from": "HH:MM", "until": "HH:MM", "cap": 3}` schedule overrides (`0`=Sun). |
| `admission.ram_gate_enabled` | `true` | Enable system RAM admission checks (`normal_commit_max: 0.85`, `normal_free_gb_min: 3.0`, `urgent_commit_max: 0.93`, `urgent_free_gb_min: 1.2`). |
| `admission.router_max_wakes_per_hr` / `worker_max_wakes_per_hr` | `8` / `4` | Hourly circuit breaker limits per bot. |
| `admission.recent_owner_chat_min` | `15` | Protects active interactive worker chats from `freshSession` wakes. |
| `admission.auto_compact_window` | `250000` | Claude Code `CLAUDE_CODE_AUTO_COMPACT_WINDOW` value in `.claude/settings.json`. |
| `bots` | `{...}` | Declarative per-bot specs driving `t3po sync` (`AGENTS.md`, `CLAUDE.md`, `t3.json`, `.claude/settings.json`, `registry.md`). |

---

## 6. OS Scheduler Backends

Run `python -I <workspace>/bin/t3po.py scheduler <plan|install|status|enable|disable|remove> [--dry-run]`:

- **Windows:** Interactive Limited Task Scheduler jobs (`t3po-<ws>-*`) via PowerShell using `pythonw.exe` (windowless, `MultipleInstances=IgnoreNew`, `StartWhenAvailable`).
- **macOS:** Per-user LaunchAgents in `~/Library/LaunchAgents/io.t3po.<ws>.*.plist` loaded with `launchctl bootstrap`.
- **Linux:** Per-user `systemd --user` `.service`/`.timer` units in `~/.config/systemd/user/t3po-<ws>-*` (`Persistent=true`), falling back automatically to a managed `# BEGIN t3po:<ws>` block in the user's `crontab` when `systemd --user` is absent.
- **`t3-only` mode:** Skips OS scheduling cleanly; `DG-*` and `RT-1` stay active T3 scheduled tasks and `bus send --wake now` triggers best-effort direct dispatch.
