---
name: t3po
description: Set up, expand, or troubleshoot a t3po Chief-of-Staff multi-bot fleet inside T3 Code. Use when a user wants to install t3po, run the bot setup questionnaire, add or remove a worker bot, upgrade a t3po workspace, or run diagnostics.
---

# t3po Skill

Use this skill to help a user create or manage a **t3po** multi-bot setup in T3 Code.

## Locating the `t3po` Engine & Docs
Check `<skill-dir>/../../` first (when loaded directly from a cloned `t3po` repo). If this skill was copied into `~/.claude/skills/t3po/` or `~/.agents/skills/t3po/`, resolve docs from `~/.t3po/engine/` (or clone `https://github.com/bartholomewtj/t3po` to `~/.t3po/engine` if missing). Use `python` on Windows and `python3` on macOS/Linux (`<PY>` below).

## Routing
- **First-time installation / setup questionnaire:** Read and follow `SETUP.md` (from `<skill-dir>/../../SETUP.md` or `~/.t3po/engine/SETUP.md`) end-to-end. Run `preflight --json`, `orchestrator_capabilities`, and `t3_environment_read` before asking questions, interview the user in 3 crisp parts, confirm the summary, scaffold & wire T3 Projects / threads / `W-WAKE` webhooks, optionally install the OS scheduler, and verify with `doctor` + live `html_render` dashboard preview.
- **Adding, customizing, flipping live, or removing a bot (Day 2):** Read and follow `BOT-BUILDER.md`.
- **Architecture, tuning `config.json`, or troubleshooting:** Read `ARCHITECTURE.md` and run `<PY> -I "<workspace>/bin/t3po.py" doctor --json`.
- **Upgrading an existing workspace:** Pull the `t3po` engine repo (`git -C ~/.t3po/engine pull`, using `$HOME` in Windows PowerShell) and run `<PY> -I "<workspace>/bin/t3po.py" upgrade`.

## Hard Rules
1. Never initialize a git repo inside the user's bots workspace (`~/t3po-bots` or chosen folder).
2. Never hardcode or guess model IDs — always inspect `orchestrator_capabilities` (filtering out disabled providers).
3. Never print, paste, or log webhook URLs or secret values — always pipe single-quoted webhook URLs via stdin into `secret set-wake --bot <slug> --stdin`.
4. Never skip the confirmation summary before creating T3 Projects, threads, or OS background scheduler tasks.
