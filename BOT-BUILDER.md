# t3po Bot Builder (Day-2 Add, Customize & Remove Guide)

> Use this guide during initial setup for Custom Bots **and** anytime later when the user asks their `t3po` router to add, update, or remove a bot.

---

## Step 1 — 4-Question Bot Interview

Keep it brief: ask the open-ended items (1, 2, and boundaries) in **one short chat message** (numbered 1–4), and optionally follow up with a multiple-choice T3 question card for Schedule / Tracker / Shadow mode:

1. **Identity & job**
   - Display name (e.g., `Site Monitor`, `Job Scout`, `GitHub Triage`), short folder slug (`a-z`, `0-9`, `-`, e.g. `site-monitor`), and a 1-sentence role.
2. **Inputs, tools & hard denies**
   - What sources, URLs, folders, or MCP servers does this bot read?
   - Which MCP tool prefixes (if any) must be **hard-denied** in `.claude/settings.json` (e.g., `*send*`, `*delete*`, `*deploy*`, unrelated MCPs)?
3. **Schedule & tracker**
   - Should it run on a schedule (`fixed_time 09:00 Mon-Fri`, `fixed_time 09:00 weekdays`, `fixed_time 08:00 daily`, `interval 4h`), or on-demand via `W-WAKE` only (`none`)?
   - Does it track a list/table of items (jobs, links, checks, issues)? If yes, enable `--use-tracker` to scaffold `state/tracker.md` + a Ledger HTML tracker renderer.
4. **Boundaries & shadow mode**
   - **Not my job:** what must it refuse or hand back to `t3po`?
   - **Stay quiet when:** what counts as a green/nothing-new run where it should stay silent?
   - Start in **shadow mode** (recommended — read-only for 3 runs until flipped live) or live right away?

*(If adding the **`emails`** blueprint instead of a custom bot, ask the 4 `emails` questions from [`SETUP.md`](SETUP.md#if-emails-was-selected--emails-mini-interview).)*

---

## Step 2 — Scaffold the Bot

Let `<WORKSPACE>` be the resolved **absolute** workspace path (never a literal `~` inside quotes), `<PY>` be `python` on Windows or `python3` on macOS/Linux (or the exact interpreter in `config.json`), and `<CLI>` = `<PY> -I "<WORKSPACE>/bin/t3po.py"`.

### Custom bot
```bash
<CLI> add-bot \
  --slug "<slug>" \
  --name "<Display Name>" \
  --blueprint custom \
  --role "<1-sentence role>" \
  --scope "<detailed workflow & sources>" \
  --not-my-job "<what it never does>" \
  --stay-quiet-when "<quiet criteria>" \
  [--schedule "<fixed_time 09:00 Mon-Fri|fixed_time 09:00 daily|interval 4h|none>"] \
  [--shadow yes|no] \
  [--use-tracker] \
  [--deny "mcp__...__*delete*"] \
  [--model "<MODEL_LABEL>"]
```

### Email triage bot (`emails` blueprint)
```bash
<CLI> add-bot \
  --slug emails \
  --name "Emails" \
  --blueprint emails \
  --email-address "<you@example.com>" \
  --mcp-provider "<claude_ai_gmail|google_gmail|local_gmail|custom|none>" \
  [--custom-mcp-prefix "<mcp__prefix__>"] \
  [--triage-rules "<rules>"] \
  [--allow-drafts] \
  --schedule "<fixed_time 08:15 Mon-Fri|fixed_time 08:15 daily|interval 4h|none>" \
  [--shadow yes|no] \
  [--model "<MODEL_LABEL>"]
```
*(Pass `--allow-drafts` if the user wants "drafts only on ask"; omit `--allow-drafts` to hard-deny `*draft*` in `.claude/settings.json`.)*

---

## Step 3 — Create T3 Project, Launch Thread & Wire `W-WAKE`

1. Call `orchestrator_capabilities` (filtering out disabled providers) if you don't already have the user's chosen `{"instanceId", "model"}` for this worker bot.
2. Check `t3_project_list` so you don't duplicate an already-registered folder. Read `<WORKSPACE>/<slug>/t3.json` for its `scripts` array, then call `t3_project_create`:
   - `title`: `"Bot: <Display Name>"`
   - `workspaceRoot`: `"<WORKSPACE>/<slug>"` (resolved absolute path)
   - `defaultModelSelection`: `{"instanceId": "<providerInstanceId>", "model": "<model>"}` *(omit `options` for defaults, or pass `"options": [{"id": "<optionId>", "value": <val>}]`)*
   - `scripts`: the `scripts` array from `t3.json`
3. Save the returned `projectId`:
   ```bash
   <CLI> wire-bot --slug "<slug>" --project-id "<PROJECT_ID>" --model "<MODEL_LABEL>"
   ```
4. Launch the bot's permanent thread via `t3_thread_launch`:
   - `projectId`: `"<PROJECT_ID>"`
   - `title`: `"<Display Name>"` *(required)*
   - `modelSelection`: `{"instanceId": "<providerInstanceId>", "model": "<model>"}` *(same object shape as `defaultModelSelection`; explicitly set so the worker uses its chosen model rather than inheriting the router's model)*
   - Omit `runtimeMode` so it inherits your current mode cleanly.
   - Save the returned `threadId` and `link` verbatim!
   - Instruct the new thread in `message` (marking it as one-time owner-authorized bootstrap):
     - Read `AGENTS.md`, `CONTEXT.md`, `instructions.md`, `../shared/FRAMEWORK.md`, and `../POLICY.md`.
     - Create `W-WAKE` via `schedule_task` (use `tool_search`/`tool_call` if deferred: `type: "webhook"`, `bindToCurrentThread: true`, `freshSession: true`, `filters: [{"path":"body.wake","op":"equals","value":"now"}]`, `dedupe: {"replayKey":"{{body.attemptId}}"}`, `maxDeliveryAgeMinutes: 10`), copying `- **title:**` and `## Prompt` verbatim from `tasks/W-WAKE.md`.
     - Pipe `webhookUrl` directly into `<CLI> secret set-wake --bot <slug> --stdin` using single quotes — **match your actual shell** (**never print or log the URL**):
       - **PowerShell** (`pwsh` / Windows PowerShell — Codex, Antigravity on Windows): `'https://...' | <CLI> secret set-wake --bot <slug> --stdin`
       - **Bash / Zsh** (macOS, Linux, AND **Claude Code Git Bash on Windows**): `printf '%s' 'https://...' | <CLI> secret set-wake --bot <slug> --stdin`
       *(CRITICAL: Never run `'https://...' | ...` in Bash — Bash executes the URL as a command and leaks it in stderr. If `webhookUrl` is missing or piping fails, delete & recreate `W-WAKE` or ask the owner to copy it from T3 Settings.)*
     - Create any other `status: active` task (`EM-1` or `JOB-1`) from `tasks/*.md` (`bindToCurrentThread: true`, `freshSession: true`), copying its exact `- **title:**`, schedule, and `## Prompt` verbatim.
     - Run `<CLI> wire-bot --slug <slug> --wwake-task-id "<WWAKE_ID>" [--task-id JOB-1=<ID>]`.
     - Send `router` a `ready` message (`--wake digest`).
5. Wait for the launched thread's setup turn to reach `completed`/`idle` using `t3_thread_wait(threadId: "<THREAD_ID>")` (repeat if it times out before finishing), then record the exact `threadId` from the parent side:
   ```bash
   <CLI> wire-bot --slug "<slug>" --thread-id "<THREAD_ID>"
   ```
6. Verify clean wiring:
   ```bash
   <CLI> botd tasks-drift
   <CLI> secret check
   <CLI> doctor
   ```

---

## Step 4 — Flipping a Bot Out of Shadow Mode

After 3 clean shadow runs:
1. Summarize the bot's last 3 shadow runs to the owner and ask via a T3 question card: **Flip live** / **Keep shadowing** / **Pause**.
2. On explicit approval:
   - Run `<CLI> wire-bot --slug <slug> --shadow no` *(automatically updates `config.json` and `- **Mode:**` in `<WORKSPACE>/<slug>/instructions.md`)*.
   - Notify the worker via `<CLI> bus send --from router --to <slug> --kind reply --wake now --slug flip-live --approval "<owner exact words + thread + timestamp>"`.

---

## Step 5 — Removing a Bot Cleanly

1. List the bot's T3 scheduled tasks with `list_scheduled_tasks(projectId: "<PROJECT_ID>")` and delete each with `delete_scheduled_task`.
2. Archive the bot's old T3 thread via `t3_thread_organize(threadId: "<THREAD_ID>", action: "archive")`, and clean up its T3 Project so it doesn't linger as a zombie or block re-adding the same slug later:
   - Call `t3_project_delete(projectId: "<PROJECT_ID>", force: true)` (keeps files on disk; frees the folder path for future reuse), **or** `t3_project_update(projectId: "<PROJECT_ID>", archived: true)` if the owner wants to keep the archived project visible in T3 history.
3. Archive the bot folder and desk file cleanly (nothing is permanently deleted):
   ```bash
   <CLI> remove-bot --slug "<slug>"
   ```
   The folder moves to `<WORKSPACE>/_archive/<slug>-YYYYMMDD-HHMMSS/`.
4. Remove the bot's old wake secret file (`~/.t3po/secrets/wake-<slug>-url`) if no longer needed.
5. Run `<CLI> doctor` to confirm the remaining fleet is clean.
