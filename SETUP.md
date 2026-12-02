# t3po Setup Runbook (Agent-Driven Installation)

> **Audience:** An AI coding agent running inside **T3 Code** (Claude Code, Codex, or Antigravity) helping a user install and configure `t3po` from scratch.
>
> **Core principles:**
> 1. Detect machine facts yourself — never ask the user for facts `preflight` or T3 tools can read.
> 2. Keep the user workspace **strictly separate** from this engine repo and **never `git init` the workspace**.
> 3. Never hardcode model names — always inspect `orchestrator_capabilities` (filtering out disabled providers) and let the user pick.
> 4. **Never print, paste, or log webhook URLs or secret values** in chat, memory, or bus messages. Pipe them single-quoted via stdin into `secret set-wake --stdin`.

> **Note on deferred T3 tools:** `t3_environment_read`, `t3_project_list`, `t3_project_create`, `t3_thread_launch`, `t3_thread_wait`, `t3_thread_read`, `t3_thread_list`, `schedule_task`, `html_preview`, and `html_render` may be deferred in your host. Use `tool_search` to load their schemas and `tool_call` to invoke them if not directly declared.

---

## Phase 0 — Automated Preflight (silent; run before asking questions)

1. Confirm you have this repo cloned locally (recommended path: `~/.t3po/engine`). Resolve its **absolute path** and record it as `<ENGINE>` (never leave an unexpanded `~` inside quotes). Pick `<PY>`: `python` on Windows, `python3` on macOS/Linux (or the exact Python 3.10+ interpreter path if the system default `python3` is older than 3.10).
2. Run the environment preflight check:
   ```bash
   <PY> -I "<ENGINE>/t3po_cli.py" preflight --json
   ```
   Verify and handle edge cases before proceeding:
   - **`pythonOk` must be `true`** (Python >= 3.10). If `false`, stop and tell the user how to install Python 3.10+ (or pass the path to an installed Python 3.10+ binary).
   - Record `platform.platform`, `platform.t3_running`, `localTimezone`, `zoneinfoAvailable`, `suggestedOwner`, `defaultWorkspace` (already resolved to an absolute path), `checkedWorkspace`, `t3DbFound`, `t3DbPath`, `defaultSecretsDir`, and `workspaceExists`.
   - **If `workspaceExists` is `true`:** **do NOT run `init --force`** (that overwrites `POLICY.md`, `memory.md`, and task files). Ask the user whether they want to upgrade (`<CLI> upgrade`), add a bot (`BOT-BUILDER.md`), or install into a fresh workspace folder.
   - **If `t3DbFound` is `false`:** ask if T3 Code uses a custom data directory and pass `--t3-db "<path>"` on CLI commands (or confirm T3 Code is installed and has been opened at least once).
   - **If `zoneinfoAvailable` is `false`** (typical on Windows under `python -I` without `tzdata`): keep `local` or use an explicit UTC offset (e.g., `+10:00`, `-05:00`) rather than an IANA name like `America/New_York`.
3. Call `orchestrator_capabilities` once:
   - **Filter out disabled providers** (skip entries where `canRunChildTask` is `false` or constraints note the provider is disabled). Record each enabled provider's `providerInstanceId` (used as `instanceId` in `modelSelection` / `defaultModelSelection`) and its selectable models.
   - **Check `runtimeMode`:** if this thread is in `approval-required`, warn the user to switch the thread to **`auto`** or **`full-access`** before Phase 3 (launched bot threads cannot exceed the parent thread's mode, and `approval-required` stalls initial wiring and unattended wakes). Also confirm **T3 Connect** is enabled in T3 Code (required for `schedule_task(type="webhook")` to return a `webhookUrl`).
4. Detect `<ENV_ID>` directly via **`t3_environment_read`** (returns `{"environmentId": "..."}`). Only if `t3_environment_read` is unavailable, fall back to `t3_thread_list(limit: 5, allProjects: true)` and extract `<envId>` from `t3-thread://v2/<envId>/<threadId>` (or leave empty string).
5. Check which mail MCP integration is available in this session — check both direct tool names (`mcp__claude_ai_Gmail__*` → `claude_ai_gmail`, `mcp__google-gmail__*` → `google_gmail`, `mcp__gmail__*` → `local_gmail`) and lazy MCP server catalogs (e.g., `google-gmail` → `google_gmail`), or `none` — so you can pre-select the right default if the user wants the `emails` bot.

---

## Phase 1 — Interactive Setup Questionnaire (3 crisp parts)

Use **T3 question cards** (`ask_question` / `AskUserQuestion`, max 4 questions per card, ≥2 explicit options per question, recommended option first) for multiple-choice questions; ask open-ended free-text values (like an email address, or custom name/path) directly in plain chat.

### Part 1: Workspace & Schedule (1 card, 4 questions)
Ask these 4 questions together:
1. **Owner name & workspace folder**
   - If `preflight.suggestedOwner` is non-empty, combine into one 2-option question:
     - **Use `<suggestedOwner>` and `<defaultWorkspace>` (Recommended)** *(private non-git folder)*
     - **Customize my name and/or workspace folder** *(if chosen, ask their preferred name/path in chat before Phase 2)*
   - If `preflight.suggestedOwner` is empty, ask their first name in a 1-line chat prompt alongside the card and offer `<defaultWorkspace> (Recommended)` vs `Choose a custom workspace folder` on the card.
2. **Timezone & quiet hours**
   - Use detected system timezone (`local`, currently `<localTimezone.label> <localTimezone.offset>`) and quiet hours **`22:00`–`07:00`** (urgent alerts and `<24h` decision deadlines still get through)? *(Options: **Recommended `local` + `22:00–07:00`** / No quiet hours / Custom timezone & hours — if `zoneinfoAvailable` is `false`, recommend `local` or an explicit UTC offset like `-05:00` or `+10:00`)*
3. **Digest schedule**
   - When should `t3po` compile lean HTML digests (silent at 0 tokens whenever nothing is new)? *(Options: **3× daily: 08:30, 13:00, 18:30 (Recommended)** / Morning only: 08:30 / Morning & evening: 08:30, 18:30 / Custom — titles auto-label Morning/Midday/Evening by hour, or use `HH:MM=Title`)*
4. **Background scheduling mode**
   - How should `dispatch` (every 2 min) and zero-token gates (`health-gate`, `digest-gate`, `dashboard`) run?
   - Options:
     - **OS background scheduler (Recommended)** — installs user-level Windows Task Scheduler / macOS `launchd` / Linux `systemd --user` (or `cron`) jobs; gives true 0-token idle gates and automatic wake retries.
     - **T3-only (no OS background jobs)** — skips OS background tasks; digests and health run as regular T3 scheduled tasks and `bus send --wake now` dispatches directly on send (no 0-token idle gating or background retry).

### Part 2: Safety, Settling & Models (1 card, 4 questions)
Ask these 4 questions together:
5. **Safety & shadow mode**
   - Default hard limits block sending email/messages, spending money, destructive deletes, production changes, automatic PRs, and logging secrets without your explicit approval. Should newly created worker bots start in **shadow mode** (read-only for the first 3 runs until you approve flipping live)? *(Options: **Shadow mode on + default hard limits (Recommended)** / Start workers live + default hard limits / Customize hard limits)*
6. **Auto-settling quiet worker threads**
   - Should `t3po` automatically settle idle worker threads (after 5 min idle) when nothing in them waits for you? (`t3po`'s own router thread is never auto-settled.) *(Options: **Yes, auto-settle quiet worker threads (Recommended)** / No, leave threads open)*
7. **Router model (`t3po`)**
   - Present 2–4 real enabled models from `orchestrator_capabilities` (put a strong reasoning model first as `(Recommended)`). Label each option `<providerDisplayName>: <model>` when multiple enabled providers expose the same model ID. Never invent model names not returned by `orchestrator_capabilities`.
8. **Default worker bot model**
   - Present 2–4 real enabled models from `orchestrator_capabilities` (put a fast, capable workhorse model first as `(Recommended)`), also labeled `<providerDisplayName>: <model>` when ambiguous. Note that any bot's model can be changed freely anytime.

### Part 3: Choose Your Starter Bots
9. **Which bots do you want to set up now?** *(Single-select)*
   - **Email Triage (`emails`) (Recommended)** — `t3po` router + read/label/archive/draft-only inbox triage with hard send/delete blocks.
   - **Email Triage (`emails`) + Custom Bot(s)** — `t3po` router + `emails` + one or more bespoke workers.
   - **Custom Bot(s) only** — `t3po` router + bespoke worker(s) designed via a short interview.
   - **Router only (`t3po`) for now** — stand up the Chief-of-Staff router first and add workers later anytime.

#### If `emails` was selected — Emails Mini-Interview:
1. **Target email address** — ask in chat for the single primary mailbox to triage (unless already known).
2. **Mail MCP connector** — show the connector detected in Phase 0 as `(Recommended)`:
   - `claude_ai_gmail` (`claude.ai` Gmail connector)
   - `google_gmail` (Google Workspace `google-gmail` MCP)
   - `local_gmail` (local `gmail` / `workspace-mcp` server)
   - `custom` (ask for their MCP tool prefix, e.g. `mcp__outlook__` — required when `custom` is selected)
   - `none` (no mail MCP connected yet — scaffolds `emails` in **`paused`** state with `EM-1.md` paused; still wires its T3 project, thread, and `W-WAKE` so `doctor` stays green until they connect a mail MCP later)
3. **Triage rules & drafts** — should `emails` follow standard triage (label & archive newsletters/receipts, star action items/bills/upcoming dates, escalate security/money/24h deadlines as urgent) and keep drafts off unless explicitly asked?
   - **Standard triage + drafts only on ask (Recommended)** → pass **`--allow-drafts`** to `add-bot` (keeps send/reply/forward/trash/spam hard-denied; allows creating drafts only when explicitly asked)
   - **Standard triage + never create drafts** → **omit `--allow-drafts`** (hard-denies `*draft*` in `.claude/settings.json`)
   - **Custom triage rules** (ask for rules and whether drafts-on-ask is allowed)
4. **Schedule** — *(Options: **Weekdays 08:15 (`fixed_time 08:15 Mon-Fri`, Recommended)** / Daily 08:15 (`fixed_time 08:15 daily`) / Every 4 hours (`interval 4h`) / On-demand only via `W-WAKE` (`none`) / Custom)*

#### If Custom Bot(s) were selected:
Run the **4-question Custom Bot interview** from [`BOT-BUILDER.md`](BOT-BUILDER.md#step-1--4-question-bot-interview) for each custom bot they want now.

---

## Phase 2 — Confirm Summary Before Mutating

Present a concise summary table of:
- Workspace path (resolved absolute path) and secrets path (`~/.t3po/secrets/`)
- Owner name, timezone, quiet hours, digest slots, scheduler mode (`os` or `t3-only`)
- Safety settings (shadow default, auto-settle, hard limits)
- Prerequisites verified: T3 Connect enabled & thread runtime mode (`auto` / `full-access`)
- Bots to create (Router `t3po` + selected workers, each with model, schedule, and MCP/status)

Ask the user: **"Look right — ready for me to scaffold and wire everything?"** Wait for their yes before creating projects, threads, or OS scheduler jobs.

---

## Phase 3 — Automated Scaffolding & T3 Wiring

### 3.1 Initialize the workspace
Run `init --json` and omit `--quiet-from` / `--quiet-until` when passing `--no-quiet-hours`:
```bash
<PY> -I "<ENGINE>/t3po_cli.py" init \
  --root "<CHOSEN_WORKSPACE>" \
  --owner "<OWNER_NAME>" \
  --router-name "t3po" \
  --router-slug "router" \
  --timezone "<TIMEZONE>" \
  --scheduler-mode "<os|t3-only>" \
  --t3-env-id "<ENV_ID>" \
  --digest-slots "<08:30,13:00,18:30>" \
  [--quiet-from "<22:00>" --quiet-until "<07:00>" | --no-quiet-hours] \
  [--no-shadow-default] [--no-auto-settle] \
  --json
```
- **Set `<WORKSPACE>` to the exact resolved absolute path in `res["root"]`** returned by `init --json` (never leave a literal `~` inside quotes — quotes suppress tilde expansion on all OSes).
- Surface any `res["warnings"]` (e.g., Windows IANA fallback notice) to the user.
- From this point on, invoke everything through `<WORKSPACE>/bin/t3po.py`! Let `<CLI>` = `<PY> -I "<WORKSPACE>/bin/t3po.py"`.

If the user customized hard limits or standing approvals, edit `<WORKSPACE>/config.json` (`policy.hard_limits` / `policy.standing_approvals`) and `<WORKSPACE>/POLICY.md` to match.

### 3.2 Add selected worker bots
- **For `emails`:**
  ```bash
  <CLI> add-bot --slug emails --name "Emails" --blueprint emails \
    --email-address "<EMAIL>" \
    --mcp-provider "<claude_ai_gmail|google_gmail|local_gmail|custom|none>" \
    [--custom-mcp-prefix "<PREFIX>"] \
    [--triage-rules "<RULES>"] \
    [--allow-drafts] \
    --schedule "<fixed_time 08:15 Mon-Fri|fixed_time 08:15 daily|interval 4h|none>" \
    --model "<MODEL_LABEL>"
  ```
  *(Pass `--allow-drafts` if the user chose "Standard triage + drafts only on ask (Recommended)"; omit it if they chose "never create drafts". Valid `--schedule` formats: `fixed_time HH:MM Mon-Fri|weekdays|daily`, `interval 4h`, or `none`.)*
- **For each custom bot:** run `<CLI> add-bot --slug <slug> --name "<Name>" --blueprint custom ...` per [`BOT-BUILDER.md`](BOT-BUILDER.md).

### 3.3 Create dedicated T3 Projects
Call `t3_project_list` first (so on a partial re-run you reuse any already-registered project whose `workspaceRoot` matches `<WORKSPACE>/<slug>` instead of colliding).

Then for **each** bot (router first, then each worker — including a `paused` `emails` bot):
1. Read `<WORKSPACE>/<slug>/t3.json` for its `scripts` array (each entry already includes `id`, `name`, `command`, `icon`, `runOnWorktreeCreate`).
2. Call `t3_project_create` (unless already registered):
   - `title`: `"t3po (Router)"` for router, `"Bot: <Name>"` for workers
   - `workspaceRoot`: `"<WORKSPACE>/<slug>"` (resolved absolute path!)
   - `defaultModelSelection`: `{"instanceId": "<providerInstanceId>", "model": "<model>"}` from `orchestrator_capabilities` *(omit `options` for provider defaults; if customizing, pass `"options": [{"id": "<optionId>", "value": <val>}]`, never the descriptor objects from `models[].options`)*
   - `scripts`: the `scripts` array from `<WORKSPACE>/<slug>/t3.json`
3. Record each `projectId`:
   ```bash
   <CLI> wire-bot --slug <slug> --project-id "<PROJECT_ID>" --model "<MODEL_LABEL>"
   ```

### 3.4 Launch each bot's permanent thread & wire `W-WAKE`
Launch the **router (`router`)** first and wait for its setup turn to finish, then launch each worker bot **one at a time** (including a `paused` `emails` bot — its `EM-1.md` is `paused` so Step 4 skips `EM-1` while still wiring `W-WAKE`), using `t3_thread_launch`:
- `projectId`: the bot's own `<PROJECT_ID>` (never launch a worker in the router's project!)
- `title`: `"t3po"` for router, `"<Name>"` for workers *(required)*
- `modelSelection`: `{"instanceId": "<providerInstanceId>", "model": "<model>"}` *(same object shape as `defaultModelSelection` — omit `options` for defaults, or pass `[{"id": "<optionId>", "value": <val>}]`; never a bare string)*
- Omit `runtimeMode` so each bot inherits your current mode cleanly (or pass a mode not exceeding your own).
- Record the returned `threadId` and `link` verbatim!
- `message`: use the launch prompt below (substituting **every** placeholder: `<Name>`, `<slug>`, `<WORKSPACE>` as an absolute path, `<PY>`, `<OWNER_NAME>`, `<freshSession: false for router | true for workers>`):

```text
You are **<Name>** (`<slug>`), running in your dedicated T3 Project `<WORKSPACE>/<slug>`.
This is your one-time initial workspace bootstrap authorized by <OWNER_NAME> during t3po setup. Normal Day-2 policy (`POLICY.md`) and write rules (`AGENTS.md`) govern every run after this turn; for this initial setup turn only, you are explicitly authorized to create your T3 scheduled tasks, store your W-WAKE webhook URL via `secret set-wake --stdin`, and record task IDs via `wire-bot`.

1. Read `AGENTS.md`, `CONTEXT.md`, `instructions.md`, `../shared/FRAMEWORK.md`, and `../POLICY.md`.
2. Create your `W-WAKE` webhook task using `schedule_task` (via `tool_search` / `tool_call` if deferred):
   - title: copy `- **title:**` verbatim from `tasks/W-WAKE.md` (e.g., `"W-WAKE <Name> wake"`)
   - bindToCurrentThread: true
   - freshSession: <false for router | true for workers>
   - schedule: {
       "type": "webhook",
       "filters": [{"path": "body.wake", "op": "equals", "value": "now"}],
       "dedupe": {"replayKey": "{{body.attemptId}}"},
       "maxDeliveryAgeMinutes": 10
     }
   - prompt: copy the exact fenced text inside `## Prompt` of `tasks/W-WAKE.md` verbatim.
3. Save the returned `webhookUrl` directly into your secret store WITHOUT printing or logging it anywhere — **match your actual shell** and always single-quote the URL:
   - **PowerShell** (`pwsh` / Windows PowerShell — e.g. Codex, Antigravity on Windows):
     `'https://...' | <PY> -I "<WORKSPACE>/bin/t3po.py" secret set-wake --bot <slug> --stdin`
   - **Bash / Zsh** (macOS, Linux, AND **Claude Code Git Bash on Windows**):
     `printf '%s' 'https://...' | <PY> -I "<WORKSPACE>/bin/t3po.py" secret set-wake --bot <slug> --stdin`
   *(CRITICAL: NEVER run `'https://...' | ...` in Bash — Bash tries to execute the URL as a command name and leaks the secret in stderr! Note also: `schedule_task` returns `webhookUrl` only once on creation and requires T3 Connect. If `webhookUrl` was missing or piping failed, report the failure without printing any URL; to recover, delete & recreate `W-WAKE` or have <OWNER_NAME> copy the URL from T3 Settings.)*
4. For every other file in `tasks/*.md` whose header says `status: active` (skip `status: paused` and `status: retired`), create the matching T3 scheduled task (`bindToCurrentThread: true`, `freshSession: true` for workers / `false` for router) copying its exact `- **title:**`, schedule, and `## Prompt` text verbatim.
5. Record all created `scheduledTaskId` values (the setup parent will record your `threadId`):
   `<PY> -I "<WORKSPACE>/bin/t3po.py" wire-bot --slug <slug> --wwake-task-id "<W-WAKE id>" [--task-id CODE=ID ...]`
6. Confirm in 2 concise lines (never printing any webhook URL). If you are a worker bot, also send `router` a `ready` message via `<PY> -I "<WORKSPACE>/bin/t3po.py" bus send --from <slug> --to router --kind fyi --wake digest --slug ready --headline "<Name> initialized and wired"`.
```

After each `t3_thread_launch`:
1. Wait for the launched thread's setup turn to reach `completed`/`idle` using **`t3_thread_wait(threadId: "<THREAD_ID>")`** (if `t3_thread_wait` times out before the child finishes `schedule_task` + `secret set-wake` + `wire-bot`, follow its `next` hint or call `t3_thread_wait` again until done — don't race into Phase 4 `doctor` while a worker is still wiring). Inspect with `t3_thread_read` only if you need to check an error.
2. Immediately record the exact T3 `threadId` returned by `t3_thread_launch` from the parent setup agent (never ask the child to guess its thread ID):
   ```bash
   <CLI> wire-bot --slug <slug> --thread-id "<THREAD_ID>"
   ```

### 3.5 Install OS background scheduler (only when `scheduler.mode == "os"`)
1. Preview the exact jobs first:
   ```bash
   <CLI> scheduler plan --dry-run
   ```
2. Install the user-level background jobs:
   ```bash
   <CLI> scheduler install
   ```
   *(On Windows this registers Interactive Limited Task Scheduler jobs using `pythonw.exe`; on macOS it installs LaunchAgents in `~/Library/LaunchAgents/`; on Linux it installs `systemd --user` timers or a managed user `crontab` block.)*

---

## Phase 4 — Verification Smoke Test & Live Dashboard Handoff

1. Run the full workspace health audit:
   ```bash
   <CLI> doctor --json
   <CLI> botd tasks-drift
   <CLI> secret check
   <CLI> dispatch --dry-run
   ```
   Resolve any drift or missing secret before finishing.
2. Seed a clean welcome digest entry (renders under **System** in `dashboard.html` and queues for the first digest) and render the live dashboard:
   ```bash
   <CLI> bus send --from router --to router --kind fyi --wake digest --slug setup-complete --headline "t3po fleet initialized" --body "Initial setup completed cleanly."
   <CLI> dashboard --title "t3po dashboard"
   ```
3. Check `<WORKSPACE>/router/state/dashboard.html` with `html_preview(path: "<WORKSPACE>/router/state/dashboard.html")`, then display it inline with `html_render(path: "<WORKSPACE>/router/state/dashboard.html", title: "t3po dashboard", height: <min(max(contentHeight, 80), 2000)>)`.
4. Close with a concise handoff message containing:
   - Each new bot thread's exact `link` returned by `t3_thread_launch`, verbatim (`t3po` router + each worker)
   - Path to `<WORKSPACE>` and `<WORKSPACE>/POLICY.md` (where they can edit rules anytime)
   - Reminder that new worker bots start in shadow mode (if enabled) and how to add more bots later (*"Just ask `t3po`: add a bot for ..."*)
   - Emergency pause instruction (`<WORKSPACE>/router/state/dispatch.disabled`).
