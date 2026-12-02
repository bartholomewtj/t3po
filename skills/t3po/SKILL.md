---
name: t3po
description: Set up, expand, or troubleshoot a t3po Chief-of-Staff multi-bot fleet inside T3 Code. Use when a user wants to install t3po, run the bot setup questionnaire, add or remove a worker bot, upgrade a t3po workspace, or run diagnostics.
---

# t3po Skill

Use this skill to help a user create or manage a **t3po** multi-bot setup in T3 Code.

## Routing
- **First-time installation / setup questionnaire:** Read and follow `../../SETUP.md` (relative to this skill file inside the `t3po` repo) end-to-end. Run `preflight` + `orchestrator_capabilities` before asking questions, interview the user in 3 crisp parts, confirm the summary, scaffold & wire T3 Projects / threads / `W-WAKE` webhooks, optionally install the OS scheduler, and verify with `doctor` + live `html_render` dashboard preview.
- **Adding, customizing, flipping live, or removing a bot (Day 2):** Read and follow `../../BOT-BUILDER.md`.
- **Architecture, tuning `config.json`, or troubleshooting:** Read `../../ARCHITECTURE.md` and run `python -I <workspace>/bin/t3po.py doctor --json`.
- **Upgrading an existing workspace:** Pull the `t3po` engine repo and run `python -I <workspace>/bin/t3po.py upgrade`.

## Hard Rules
1. Never initialize a git repo inside the user's bots workspace (`~/t3po-bots` or chosen folder).
2. Never hardcode or guess model IDs — always inspect `orchestrator_capabilities`.
3. Never print, paste, or log webhook URLs or secret values — always pipe webhook URLs via stdin into `secret set-wake --bot <slug> --stdin`.
4. Never skip the confirmation summary before creating T3 Projects, threads, or OS background scheduler tasks.
