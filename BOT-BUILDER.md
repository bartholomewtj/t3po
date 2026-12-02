# t3po Bot Builder (Day-2 Add, Customize & Remove Guide)

> Use this guide during initial setup for Custom Bots **and** anytime later when the user asks their `t3po` router to add, update, or remove a bot.

---

## Step 1 — 4-Question Bot Interview

Keep it brief (one T3 question card or 4 numbered questions):

1. **Identity & job**
   - Display name (e.g., `Site Monitor`, `Job Scout`, `GitHub Triage`), short folder slug (`a-z`, `0-9`, `-`, e.g. `site-monitor`), and a 1-sentence role.
2. **Inputs, tools & hard denies**
   - What sources, URLs, folders, or MCP servers does this bot read?
   - Which MCP tool prefixes (if any) must be **hard-denied** in `.claude/settings.json` (e.g., `*send*`, `*delete*`, `*deploy*`, unrelated MCPs)?
3. **Schedule & tracker**
   - Should it run on a schedule (e.g. `fixed_time 09:00 Mon-Fri`, `fixed_time 08:00 daily`, `interval 4h`), or on-demand via `W-WAKE` only?
   - Does it track a list/table of items (jobs, links, checks, issues)? If yes, enable `--use-tracker` to scaffold `state/tracker.md` + a Ledger HTML tracker renderer.
4. **Boundaries & shadow mode**
   - **Not my job:** what must it refuse or hand back to `t3po`?
   - **Stay quiet when:** what counts as a green/nothing-new run where it should stay silent?
   - Start in **shadow mode** (recommended — read-only for 3 runs until flipped live) or live right away?

*(If adding the **`emails`** blueprint instead of a custom bot, ask the 4 `emails` questions from [`SETUP.md`](SETUP.md#if-emails-was-selected--emails-mini-interview).)*

---

## Step 2 — Scaffold the Bot

Let `<CLI>` = `python3 -I "<WORKSPACE>/bin/t3po.py"` (on Windows: `python -I "<WORKSPACE>/bin/t3po.py"`).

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
  [--schedule "<fixed_time 09:00 Mon-Fri>"] \
  [--shadow yes|no] \
  [--use-tracker] \
  [--deny "mcp__...__*delete*"] \
  [--model "<provider/model>"]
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
  --schedule "<fixed_time 08:15 Mon-Fri>" \
  [--shadow yes|no] \
  [--model "<provider/model>"]
```

---

## Step 3 — Create T3 Project, Launch Thread & Wire `W-WAKE`

1. Call `orchestrator_capabilities` if you don't already have the user's chosen model for this bot.
2. Read `<WORKSPACE>/<slug>/t3.json` for its `scripts` array, then call `t3_project_create`:
   - `title`: `"Bot: <Display Name>"`
   - `workspaceRoot`: `"<WORKSPACE>/<slug>"`
   - `defaultModelSelection`: user's chosen `{instanceId, model, options?}`
   - `scripts`: the `scripts` array from `t3.json`
3. Save the returned `projectId`:
   ```bash
   <CLI> wire-bot --slug "<slug>" --project-id "<PROJECT_ID>" --model "<provider/model>"
   ```
4. Launch the bot's permanent thread via `t3_thread_launch` in `<PROJECT_ID>` (omitting `runtimeMode` so it inherits your current mode cleanly), instructing it to:
   - Read `AGENTS.md`, `CONTEXT.md`, `instructions.md`, `../shared/FRAMEWORK.md`, and `../POLICY.md`.
   - Create `W-WAKE` (`type: "webhook"`, `bindToCurrentThread: true`, `freshSession: true`, `filters: [{"path":"body.wake","op":"equals","value":"now"}]`, `dedupe: {"replayKey":"{{body.attemptId}}"}`, `maxDeliveryAgeMinutes: 10`) using the exact `## Prompt` block in `tasks/W-WAKE.md`.
   - Pipe `webhookUrl` directly into `<CLI> secret set-wake --bot <slug> --stdin` (**never print or log the URL**).
   - Create any active scheduled task (`EM-1` or `JOB-1`) from `tasks/*.md` (`bindToCurrentThread: true`, `freshSession: true`).
   - Run `<CLI> wire-bot --slug <slug> --thread-id "<THREAD_ID>" --wwake-task-id "<WWAKE_ID>" [--task-id JOB-1=<ID>]`.
   - Send `router` a `ready` message (`--wake digest`).
5. Verify clean wiring:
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
   - Run `<CLI> wire-bot --slug <slug> --shadow false`.
   - Update `<WORKSPACE>/<slug>/instructions.md` to reflect LIVE status.
   - Notify the worker via `<CLI> bus send --from router --to <slug> --kind reply --wake now --slug flip-live --approval "<owner exact words + thread + timestamp>"`.

---

## Step 5 — Removing a Bot Cleanly

1. List the bot's T3 scheduled tasks with `list_scheduled_tasks(projectId: "<PROJECT_ID>")` and delete each with `delete_scheduled_task`.
2. Archive the bot folder and desk file cleanly (nothing is permanently deleted):
   ```bash
   <CLI> remove-bot --slug "<slug>"
   ```
   The folder moves to `<WORKSPACE>/_archive/<slug>-YYYYMMDD-HHMMSS/`.
3. Remove the bot's old wake secret file (`~/.t3po/secrets/wake-<slug>-url`) if no longer needed, and archive/settle its old T3 thread.
4. Run `<CLI> doctor` to confirm the remaining fleet is clean.
