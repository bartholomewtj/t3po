# t3po Setup Runbook (Agent-Driven Installation)

> **Audience:** An AI coding agent running inside **T3 Code** (Claude Code, Codex, or Antigravity) helping a user install and configure `t3po` from scratch.
>
> **Core principles:**
> 1. Detect machine facts yourself — never ask the user for facts `preflight` or T3 tools can read.
> 2. Keep the user workspace **strictly separate** from this engine repo and **never `git init` the workspace**.
> 3. Never hardcode model names — always inspect `orchestrator_capabilities` and let the user pick.
> 4. **Never print, paste, or log webhook URLs or secret values** in chat, memory, or bus messages. Pipe them directly into `secret set-wake --stdin`.

---

## Phase 0 — Automated Preflight (silent; run before asking questions)

1. Confirm you have this repo cloned locally (recommended path: `~/.t3po/engine`). Record its absolute path as `<ENGINE>`. Use `python3` on macOS/Linux and `python` on Windows (`<PY>` below).
2. Run the environment preflight check:
   ```bash
   <PY> -I "<ENGINE>/t3po_cli.py" preflight --json
   ```
   Verify:
   - `pythonOk` is `true` (Python >= 3.10). If not, stop and tell the user how to install Python 3.10+ before continuing.
   - Note `platform.platform`, `localTimezone`, `t3DbFound`, `t3DbPath`, and `defaultSecretsDir`.
3. Call `orchestrator_capabilities` once to list the providers and models enabled in the user's T3 Code instance.
4. Call `t3_thread_list` (limit 5) to detect the user's `environmentId` (from any returned thread link `https://app.t3.codes/threads/<envId>/...`). Save `<ENV_ID>` (or empty string if unavailable).
5. Check which mail MCP tools exist in this session (e.g., `mcp__claude_ai_Gmail__*`, `mcp__google-gmail__*`, `mcp__gmail__*`, or none) so you can pre-select the right default if the user wants the `emails` bot.

---

## Phase 1 — Interactive Setup Questionnaire (3 crisp parts)

Use **T3 question cards** (`ask_question` / `AskUserQuestion`, max 4 questions per card, recommended option first) when available; otherwise ask as short numbered rounds with recommended defaults clearly marked so the user can reply quickly.

### Part 1: Workspace & Schedule
Ask these together:
1. **Your name & workspace folder**
   - What name should `t3po` use for you in policy and digests (e.g. your first name)?
   - Where should your private non-git bots workspace live? *(Recommended: `~/t3po-bots`)*
2. **Timezone & quiet hours**
   - Use detected system timezone (`local`, currently `<localTimezone.label> <localTimezone.offset>`) and quiet hours **`22:00`–`07:00`** (urgent alerts and `<24h` decision deadlines still get through)? *(Options: Recommended `local` + `22:00–07:00` / No quiet hours / Custom timezone & hours)*
3. **Digest schedule**
   - When should `t3po` compile lean HTML digests (silent at 0 tokens whenever nothing is new)? *(Options: **3× daily: 08:30, 13:00, 18:30 (Recommended)** / Morning only: 08:30 / Morning & evening: 08:30, 18:30 / Custom)*
4. **Background scheduling mode**
   - How should `dispatch` (every 2 min) and zero-token gates (`health-gate`, `digest-gate`, `dashboard`) run?
   - Options:
     - **OS background scheduler (Recommended)** — installs user-level Windows Task Scheduler / macOS `launchd` / Linux `systemd --user` (or `cron`) jobs; gives true 0-token idle gates and automatic wake retries.
     - **T3-only (no OS background jobs)** — skips OS background tasks; digests and health run as regular T3 scheduled tasks and `bus send --wake now` dispatches directly on send (no 0-token idle gating or background retry).

### Part 2: Safety, Settling & Models
Ask these together:
5. **Safety & shadow mode**
   - Default hard limits block sending email/messages, spending money, destructive deletes, production changes, automatic PRs, and logging secrets without your explicit approval. Should newly created worker bots start in **shadow mode** (read-only for the first 3 runs until you approve flipping live)? *(Options: **Shadow mode on + default hard limits (Recommended)** / Start workers live + default hard limits / Customize hard limits)*
6. **Auto-settling quiet worker threads**
   - Should `t3po` automatically settle idle worker threads (after 5 min idle) when nothing in them waits for you? (`t3po`'s own router thread is never auto-settled.) *(Options: **Yes, auto-settle quiet worker threads (Recommended)** / No, leave threads open)*
7. **Router model (`t3po`)**
   - Present 2–4 real models from `orchestrator_capabilities` (put a strong reasoning model first as Recommended). Never invent model names not returned by `orchestrator_capabilities`.
8. **Default worker bot model**
   - Present 2–4 real models from `orchestrator_capabilities` (put a fast, capable workhorse model first as Recommended). Note that any bot's model can be changed freely anytime.

### Part 3: Choose Your Starter Bots
9. **Which bots do you want to set up now?** *(Multi-select)*
   - **Email Triage (`emails`) (Recommended)** — read/label/archive/draft-only inbox triage with hard send/delete blocks.
   - **Add a Custom Bot** — design a bespoke worker bot right now via a 4-question mini-interview.
   - **Router only (`t3po`) for now** — stand up the Chief-of-Staff router first and add workers later anytime.

#### If `emails` was selected — Emails Mini-Interview:
Ask:
1. **Target email address** (single primary mailbox to triage).
2. **Mail MCP connector** — show the connector detected in Phase 0 as `(Recommended)`:
   - `claude_ai_gmail` (`claude.ai` Gmail connector)
   - `google_gmail` (Google Workspace `google-gmail` MCP)
   - `local_gmail` (local `gmail` / `workspace-mcp` server)
   - `custom` (ask for their MCP tool prefix, e.g. `mcp__outlook__`)
   - `none` (no mail MCP connected yet — scaffold `emails` in **`paused`** state with setup instructions so they can connect a mail MCP and enable it later)
3. **Triage rules & drafts** — should `emails` follow standard triage (label & archive newsletters/receipts, star action items/bills/upcoming dates, escalate security/money/24h deadlines as urgent) and keep drafts off unless explicitly asked? *(Options: **Standard triage + drafts only on ask (Recommended)** / Standard triage + never create drafts / Custom triage rules)*
4. **Schedule** — *(Options: **Weekdays 08:15 (Recommended)** / Daily 08:15 / On-demand only via `W-WAKE` / Custom)*

#### If Custom Bot(s) were selected:
Run the **4-question Custom Bot interview** from [`BOT-BUILDER.md`](BOT-BUILDER.md#step-1--4-question-bot-interview) for each custom bot they want now.

---

## Phase 2 — Confirm Summary Before Mutating

Present a concise summary table of:
- Workspace path (`<WORKSPACE>`) and secrets path (`~/.t3po/secrets/`)
- Owner name, timezone, quiet hours, digest slots, scheduler mode (`os` or `t3-only`)
- Safety settings (shadow default, auto-settle, hard limits)
- Bots to create (Router `t3po` + selected workers, each with model, schedule, and MCP/status)

Ask the user: **"Look right — ready for me to scaffold and wire everything?"** Wait for their yes before creating projects, threads, or OS scheduler jobs.

---

## Phase 3 — Automated Scaffolding & T3 Wiring

### 3.1 Initialize the workspace
```bash
<PY> -I "<ENGINE>/t3po_cli.py" init \
  --root "<WORKSPACE>" \
  --owner "<OWNER_NAME>" \
  --router-name "t3po" \
  --router-slug "router" \
  --timezone "<TIMEZONE>" \
  --scheduler-mode "<os|t3-only>" \
  --t3-env-id "<ENV_ID>" \
  --digest-slots "<08:30,13:00,18:30>" \
  --quiet-from "<22:00>" --quiet-until "<07:00>" \
  [--no-shadow-default] [--no-auto-settle] [--no-quiet-hours]
```
From this point on, invoke everything through `<WORKSPACE>/bin/t3po.py`! Let `<CLI>` = `<PY> -I "<WORKSPACE>/bin/t3po.py"`.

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
    --schedule "<fixed_time 08:15 Mon-Fri|none>" \
    --model "<WORKER_MODEL>"
  ```
- **For each custom bot:** run `<CLI> add-bot --slug <slug> --name "<Name>" --blueprint custom ...` per [`BOT-BUILDER.md`](BOT-BUILDER.md).

### 3.3 Create dedicated T3 Projects
For **each** bot (router first, then each worker):
1. Read `<WORKSPACE>/<slug>/t3.json` for its `scripts` array (each entry already includes `id`, `name`, `command`, `icon`, `runOnWorktreeCreate`).
2. Call `t3_project_create`:
   - `title`: `"t3po (Router)"` for router, `"Bot: <Name>"` for workers
   - `workspaceRoot`: `"<WORKSPACE>/<slug>"`
   - `defaultModelSelection`: user's selected `{instanceId, model, options?}`
   - `scripts`: the `scripts` array from `<WORKSPACE>/<slug>/t3.json`
3. Record each returned `projectId`:
   ```bash
   <CLI> wire-bot --slug <slug> --project-id "<PROJECT_ID>" --model "<provider/model>"
   ```

### 3.4 Launch each bot's permanent thread & wire `W-WAKE`
Launch the **router (`router`)** first and wait for its setup turn to finish, then launch each worker bot **one at a time** (waiting for each to finish before the next), using `t3_thread_launch`:
- `projectId`: the bot's own `<PROJECT_ID>` (never launch a worker in the router's project!)
- `title`: `"t3po"` for router, `"<Name>"` for workers
- `modelSelection`: user's chosen provider/model
- Omit `runtimeMode` so each bot inherits your current mode cleanly (or pass a mode not exceeding your own).
- `message`: use the launch prompt below (filling `<Name>`, `<slug>`, `<WORKSPACE>`, `<OWNER_NAME>`, `<freshSession: false for router | true for workers>`):

```text
You are **<Name>** (`<slug>`), running in your dedicated T3 Project `<WORKSPACE>/<slug>`.
This is your initial setup launch (software prompt, not <OWNER_NAME>, no approval).

1. Read `AGENTS.md`, `CONTEXT.md`, `instructions.md`, `../shared/FRAMEWORK.md`, and `../POLICY.md`.
2. Create your `W-WAKE` webhook task using `schedule_task`:
   - title: "W-WAKE <Name> wake"
   - bindToCurrentThread: true
   - freshSession: <false for router | true for workers>
   - schedule: {
       "type": "webhook",
       "filters": [{"path": "body.wake", "op": "equals", "value": "now"}],
       "dedupe": {"replayKey": "{{body.attemptId}}"},
       "maxDeliveryAgeMinutes": 10
     }
   - prompt: copy the exact fenced text inside `## Prompt` of `tasks/W-WAKE.md` verbatim.
3. Save the returned `webhookUrl` directly into your secret store WITHOUT printing or logging it anywhere:
   pipe it via stdin to `<PY> -I "<WORKSPACE>/bin/t3po.py" secret set-wake --bot <slug> --stdin`.
4. For every other file in `tasks/*.md` whose header says `status: active`, create the matching T3 scheduled task (`bindToCurrentThread: true`, `freshSession: true` for workers / `false` for router) using its exact title, schedule, and `## Prompt` text.
5. Record your thread ID and all created `scheduledTaskId` values:
   `<PY> -I "<WORKSPACE>/bin/t3po.py" wire-bot --slug <slug> --thread-id "<your thread id>" --wwake-task-id "<W-WAKE id>" [--task-id CODE=ID ...]`
6. Confirm in 2 concise lines (never printing any webhook URL). If you are a worker bot, also send `router` a `ready` message via `<PY> -I "<WORKSPACE>/bin/t3po.py" bus send --from <slug> --to router --kind fyi --wake digest --slug ready --headline "<Name> initialized and wired"`.
```

Wait for each launched thread to complete its setup turn (or check via `t3_thread_read`).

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
2. Seed a clean welcome digest entry and render the live dashboard:
   ```bash
   <CLI> bus send --from router --to router --kind fyi --wake digest --slug setup-complete --headline "t3po fleet initialized" --body "Initial setup completed cleanly."
   <CLI> dashboard --title "t3po dashboard"
   ```
3. Check `<WORKSPACE>/router/state/dashboard.html` with `html_preview` and display it to the user with `html_render`.
4. Close with a concise handoff message containing:
   - Clickable link to the new **`t3po`** router thread (and each worker thread)
   - Path to `<WORKSPACE>` and `<WORKSPACE>/POLICY.md` (where they can edit rules anytime)
   - Reminder that new worker bots start in shadow mode (if enabled) and how to add more bots later (*"Just ask `t3po`: add a bot for ..."*)
   - Emergency pause instruction (`<WORKSPACE>/router/state/dispatch.disabled`).
