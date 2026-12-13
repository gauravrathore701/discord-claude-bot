# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Setup

```bash
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env  # then fill in values
```

Two venvs exist (`venv/` and `.venv/`); the systemd service uses `venv/`.

## Running

```bash
source venv/bin/activate
python bot.py
```

Service management (runs as `gaurav` on this Pi):
```bash
sudo systemctl start discord-claude
sudo systemctl status discord-claude
sudo journalctl -u discord-claude -f   # live logs
```

## Environment Variables

Defined in `.env` (see `.env.example`):
- `DISCORD_TOKEN` — bot token (required)
- `DISCORD_CHANNEL_ID` — the default/main channel id, bound to the `__DEFAULT__` entry in `.claude/channels.json` (required)
- `DISCORD_ALLOWED_IDS` — comma-separated user IDs allowed to send tasks, shared across all channels (required)
- `PROJECTS_DIR` — root directory Claude runs tasks from for project-routing channels (default: `/home/gaurav/Projects`)
- `CLAUDE_BIN` — path to the `claude` CLI binary (default: `/home/gaurav/.local/bin/claude`)
- **No task timeout** (2026-10-25, Gaurav: "only cancel command should be a single way to terminate a task"). `TASK_TIMEOUT`, `TASK_IDLE_TIMEOUT` and the per-channel `timeout_minutes` / `timeout` were removed; a task runs until the CLI exits on its own or `!cancel` / `!stop`. Leftover `TASK_*TIMEOUT` lines in `.env` are ignored.
- `CAVEMAN_SKILL_FILE` — path to the `/caveman` SKILL.md injected into every task (default: `/home/gaurav/.claude/skills/caveman/SKILL.md`)
- `CAVEMAN_LEVEL` — intensity the skill is pinned to (default: `ultra`; `off` disables the injection)
- `PONYTAIL_SKILL_FILE` — path to the `/ponytail` SKILL.md injected into every task (default: `/home/gaurav/.claude/skills/ponytail/SKILL.md`)
- `PONYTAIL_LEVEL` — level the skill is pinned to (default: `full`; `off` disables the injection)
- `STARTUP_CHANNEL_ID` — the one channel that gets the startup announcement (default: `1537133272319008798`). On `on_ready` the bot posts `**Claudy Rex online.**` there and nowhere else — no IP since 2026-11-29 (Gaurav). This channel does not need an entry in `channels.json`.
- `SHOWS_IP_CHANNEL_ID` — #rex-shows (default `1576625099942137886`). `shows_ip_loop()` keeps one bot-authored pinned `**Shows on LAN**` message on `http://<lan_ip()>:4180`, checked every 5 min; edits the pin in place, posts+pins only if missing. Needs Manage Messages (works).
- `TASKS_CHANNEL_ID` — channel the daily task list is posted to (default: `1508034882645786644`, #rex-chat)
- `TASKS_POST_TIME` — `HH:MM` local time the daily task list is posted (default: `07:00`)
- `TASKS_DIR` — Obsidian daily-notes folder holding the task lists (default: `<vault>/DailyNotes`; vault from `OBSIDIAN_VAULT`, default `/home/gaurav/Documents/ObsidianVault`)
- `SHARED_SKILLS_DIR` — shared skills folder indexed for every channel (default: `~/.claude/skills`)
- `ZH_SLACK_WEBHOOK_URL` — Slack incoming-webhook URL that zh-ai-support mirrors **every** answer to (webhook-sourced and typed alike, since 2026-09-19). The URL carries a token, so it lives only here; `channels.json` names the variable (`slack_webhook_env`), never the value.

## Multi-channel config (`.claude/channels.json`)

The bot listens on multiple Discord channels, each with its own working directory,
its own daily session/model/chat-history state, and its own extra "important points"
notes injected into every prompt. Defined as a JSON array in `.claude/channels.json`:

```json
[
  {"id": "__DEFAULT__", "name": "projects", "root_dir": null, "project_routing": true, "notes": ""},
  {"id": "1508034882645786644", "name": "obsidian", "root_dir": "/home/gaurav/Documents/ObsidianVault",
   "project_routing": false, "notes": ["...", "..."], "omit": ["history"], "replace_points": false},
  {"id": "1528641869637095444", "name": "zh-ai-support", "root_dir": "/home/gaurav/Projects/zh-ai-support",
   "project_routing": false, "notes": ["...", "..."]}
]
```

The `zh-ai-support` channel carries that project's own IMPORTANT POINTS (index/account config
files, `.claude/docs`, `.claude/skills`, `config/LOG_INFO.md`) as its `notes`, on top of the
shared base points. Same shape as the obsidian channel — a channel bound to one folder.

- `id` — Discord channel ID, or the literal string `"__DEFAULT__"` which resolves to `DISCORD_CHANNEL_ID` from `.env`.
- `root_dir` — fixed working directory for the channel. `null` means use `PROJECTS_DIR`.
- `project_routing` — if `true`, a leading `projectname: task` in the message routes into `root_dir/projectname` (falls back to `root_dir` if that subdir doesn't exist). If `false`, every message runs in `root_dir` as-is.
- `notes` — extra bullets appended to the "IMPORTANT POINTS TO REMEMBER" block for that channel only. Either a single string (one bullet) or a list of strings (one bullet each).
- `omit` — list of `BASE_POINTS` keys to drop for this channel. Valid keys: `session`, `recall`, `internet`, `history`, `profile`, `personality`, `restart`, `delete`, `investigate`, `discord_format`, `send_files`, `poc`, `skills` (also drops the skills index). Default `[]`.
- **Channel scope guard** (2026-12-12) — every channel except `projects` (`MAIN_CHANNEL`) gets `SCOPE_POINT` as its first bullet, even with `replace_points`: work outside the channel's `root_dir` (other projects, pi-infra/failover/secrets, crontab, systemd, the bot, the VM) is refused with a one-line "⛔ Wrong channel … send it in #projects". Only shared skills (pc-remote, files-share, f1-phone, …) are exempt; peer-remote and restart-own-service are not. Prompt-level only, no hook. Drop per channel with `"scope"` in `omit`; allow extra folders with `"scope_dirs": [...]` (finance -> `~/Projects/finance-scripts`). Added after #rex-f1 ran push-secrets from a mis-sent alert.
- `replace_points` — if `true`, all shared base points are skipped and only `notes` are injected. Default `false`.
- `slack_webhook_env` — name of the `.env` variable holding a Slack incoming-webhook URL. When set, **every** answer in this channel is also POSTed to Slack — both webhook-sourced and typed by Gaurav (the `is_webhook` gate was dropped on 2026-09-19 so the office laptop can read along in Slack). The payload is Block Kit, not one flat string: a `header` naming the channel, a `context` line with who asked and the time, a block-quoted *Question* section, a `divider`, then the *Answer* split across `section` blocks. `to_slack_mrkdwn()` rewrites Discord markdown into Slack's dialect first (`**bold**` -> `*bold*`, `## head` -> `*head*`, `[t](u)` -> `<u|t>`, `-` bullets -> `\u2022`), leaving ``` fences alone; `chunk_for_slack()` cuts the answer on line boundaries into 2900-char pieces (Slack's section limit is 3000), reopening a fence that straddles a cut. Caps: query 1500 chars, answer 9000, 50 blocks — anything past that is marked `truncated — full text is in Discord`. `relay_to_slack()` never raises — a Slack outage or a 404 is logged to the journal and the Discord answer is unaffected.
- `webhooks` — webhook IDs whose posts in this channel are treated as tasks. A webhook ID is the number in `https://discord.com/api/webhooks/<id>/<token>` (never store the token here). Accepts a single value or a list; the literal `"any"` / `"*"` allows every webhook in that channel. Default: empty, i.e. webhook posts are ignored as before. `zh-ai-support` carries the support webhook so an external system can POST `{"content": "..."}` and get an answer in-channel.

### The shared points block

`BASE_POINTS` in `bot.py` is an ordered dict of `key -> bullet text`; `build_points_block(cfg)`
assembles each channel's block as (base points minus `omit`) + `notes`. If a channel ends up
with zero bullets the header is omitted entirely. `!points` in any channel prints that
channel's resolved block for verification.

To add a new channel for a new project/folder, add another entry to this file — no code changes needed. Restart the service to pick up changes.

Per-channel state lives in `.claude/sessions/<channel_id>/` (session id, model override, chat history, prev-day summary) — fully isolated between channels.

## Architecture

The bot is `bot.py`, plus `ops.py` (native `!` ops commands), `checklist.py` (button checklists) and `skills.py` (skills index), both described below. It bridges Discord messages to the `claude` CLI:

1. **Message gating** — `on_message` looks up the channel in `CHANNELS` (built from `channels.json`) and an allowlist of user IDs; unconfigured channels or disallowed users are ignored/rejected. Webhook posts are gated separately by the channel's `webhooks` list: an allowed webhook runs a task (acked with an 👀 reaction and an "Ack — webhook request received" status line, and its prompt is prefixed with a note that the request came from a webhook rather than Gaurav), any other webhook is dropped silently. Webhook callers may ask questions only — `!`/`/` commands and `model`/`caveman <level>` switches are refused, so an unattended caller can't cancel tasks or change the model. The bot's own replies carry no `webhook_id` and are still caught by the `author.bot` check, so there is no reply loop. **Failover gate** (2026-11-11): if `/run/failover/role` exists and is not `leader` (written by `pi-infra/failover/leaderd.py`), `on_message` returns silently — the standby host never replies. No file = no leaderd = old behaviour.
2. **Project routing** — `resolve_dir()` parses the `projectname: task` prefix syntax for channels with `project_routing` enabled. If the named subdirectory exists under the channel's `root_dir`, Claude runs there; otherwise it runs in `root_dir` itself.
3. **Task execution** — `run_claude()` spawns `claude --dangerously-skip-permissions --output-format stream-json --verbose -p <task>` as an async subprocess with **no timeout** — only `!cancel` terminates it. A `pump()` reads the event stream line by line: the `result` event supplies the answer, `session_id` and `is_error`; every other event goes through `describe_event()` into `ChannelState.steps` (`Bash: <description>`, `Read: <file>`, `💬 text`, `💭 thinking`, cut to `STEP_WIDTH`). `progress_ping(status, state)` checks every `STEP_INTERVAL` (3s) and edits the status message to `⏳ <elapsed>` plus the last `STEP_LINES` (6) steps — only when a new step arrived or `PING_INTERVAL` (30s) passed, to stay under Discord's edit rate limit. `caveman_prompt(level)` reads the `/caveman` SKILL.md (frontmatter stripped, cached per level), wraps it in an "active at `<level>`" preamble, and every task passes the channel's level via `--append-system-prompt` — the real skill, not a paraphrase, on all channels. Only one task runs at a time **per channel**; concurrent requests within the same channel are rejected until the user cancels, but different channels can run tasks simultaneously.
4. **Output delivery** — written for Discord **mobile** (Gaurav reads on a Poco X4 Pro 5G; `PHONE_WIDTH = 45` monospace chars fit in a code block before it scrolls sideways).
   - `demote_tables()` rewrites every `|` markdown table outside code fences — Discord renders none of them. Narrow enough (≤ `PHONE_WIDTH`) -> aligned code block; wider -> one `**row label**` + `- column — value` block per row, so nothing is cut off.
   - `split_for_discord()` then cuts on line boundaries into ≤1900-char chunks, closing and re-opening any ``` fence that straddles a boundary.
   - `send_long()` posts the chunks as plain markdown. More than `MAX_CHUNKS` (10) chunks -> first chunk inline plus the full text as `answer.md`; the limit is deliberately high because file attachments read badly on a phone.
   - **Sending files** (2026-10-24) — a `[[send: /abs/path]]` line in Claude's answer is stripped by `extract_sends()` and the file uploaded by `send_files()` after the text (10 per message, >10 MB or missing -> listed in a ⚠️ line). Inline-code mentions are not matched (marker must be its own line). The `send_files` base point teaches Claude the marker.
   - The `discord_format` base point tells Claude to write for the same target: 45-char cap inside code blocks, no `|` tables, `**bold**` labels over `##` headers, short lines, well under 1900 chars.
5. **Mid-task messages** (2026-10-20) — the prompt is sent on stdin as stream-json (`-p --input-format stream-json`, `user_msg()`), and `ChannelState.active_stdin` stays open while the task runs. A plain-text message from Gaurav in a busy channel is written to that stdin as `[Gaurav, mid-task] <text>` and gets a ↪️ reaction instead of the "Already running" reply; the CLI folds it in at the next tool boundary (tested: "NAS not NASA" landed in the same turn). Injected texts are appended to the chat-history entry as `[added mid-task] …`. Webhook posts still get the "Already running" reply. Since 2026-10-25 messages with images/files are injected too: `save_attachments()` downloads them (same `/tmp/discord_img_*` / `discord_file_*` helper new tasks use) and `attachment_notes()` appends the `[Image attached — …]` / `[File attached: …]` lines to the injected text.
   - **Live replies + background work** (2026-10-25). One `result` event per turn (main answer, an injected message, a background-task notification). `run_claude(..., post)` hands each result to `do_task`'s `post()` the moment it arrives — same `extract_sends` / checklist / `send_long` / `send_files` / Slack relay path as before — as a reply to `state.reply_to` (the task message, or the last injected message). At exit `run_claude` returns only what was **not** posted (`[stderr]`, `(no output)`, a post that failed); the chat-history entry still gets every result joined. The ⏳ status message is deleted at the first reply; Discord's typing… indicator covers any later background work.
   - `BgTracker` follows pending background work (background Bash, background Agents, Monitors) from the CLI's own `system` events: `background_tasks_changed` (`{"tasks":[{"task_id":…,"task_type":"local_bash"|"local_agent"|…}]}`, the full list — authoritative), `task_started` (`is_backgrounded`), `task_notification` (`status`). Tool-result text patterns (`running in background with ID:`, `agentId:`, `Monitor started (task`, `resumedAgentId`, `<task-notification>`, `Successfully stopped task:`) are a fallback used only if none of those events appear. Self-check: `./venv/bin/python .claude/tests/check_bg_tracker.py` (real trimmed stream in `.claude/tests/stream_bg_bash_agent.jsonl`).
   - On a result, stdin is closed only if nothing is pending (the CLI then exits). While work is pending stdin stays open and new messages from Gaurav are injected as `[Gaurav] <text>` (no "mid-task" once the first result is in). Safety valve (`stdin_valve()`, never kills): nothing pending + a result seen + 60s quiet -> stdin closed so the CLI exits on its own.
   - A message that arrives while the task is winding down (stdin already closed, process not yet exited) gets ⏳ and runs as the next task once it exits (`state.queued`, one at a time; a second one gets "Already running").
   - **Discord replies/quotes** — `quote_prefix()` resolves `message.reference` (`.resolved` or `fetch_message`) and prepends `[Replying to: «first 800 chars»]` (or `[Replying to your message: «…»]` if it quotes the bot) to the task — after `projectname:` routing — and to injected messages. Forwards are ignored. If the quoted message has images/files they are downloaded too and listed under `[Attachments on the quoted message:]` (no extra caps — Discord's own 10-per-message limit, same as new tasks).
6. **Cancellation** — each channel's `ChannelState.active_proc` / `active_task` track its running subprocess and asyncio task so `!cancel` in that channel kills both (`kill_tree()` on the CLI's process group, reply "Cancelled."), without affecting other channels. **`!cancel` is the only thing that terminates a running task** — no idle limit, no hard cap. Outside the bot, a restart of `discord-claude.service` (manual, `!reboot`, or `watchdog.sh` on a stale heartbeat) also takes running tasks down with the unit's cgroup.
7. **Daily rollover** — `daily_rollover_loop()` fires once per day at 06:30 (moved from 04:45 on 2026-09-17 so its Claude calls land in the 06:30 usage window) and rotates/summarizes every configured channel's session independently.

Built-in bot commands (per-channel): `!help`, `!projects`, `!points`, `!cancel` / `!stop`, `!status`, `!session`, `!newsession`, `!skills [project]`, `!tasks` / `!task add <text>` / `!task rm <n>`, `model <name>`, `/caveman <level>`, `/ponytail <level>`.

## Caveman level

`caveman_prompt(level)` builds the `--append-system-prompt` text from `CAVEMAN_SKILL_FILE`
(cached per level). Each channel's level is `ChannelState.caveman or CAVEMAN_LEVEL`, so the
`.env` value is only a default — `/caveman <level>` sets it for that channel and persists to
`.claude/sessions/<channel_id>/caveman.json`. `/caveman` is a real Discord application command
(`discord.app_commands.CommandTree`, synced per guild in `on_ready` — guild syncs are instant,
global ones take ~1h) because a `/name` typed in Discord is dispatched to whichever app owns that
command and never reaches `on_message`. `!caveman <level>` and a bare `caveman <level>` go through
the text handler; all three call the same `set_caveman()`. Valid levels:
`lite`, `full`, `ultra`, `wenyan-lite`, `wenyan-full`, `wenyan-ultra`, plus `off` (no skill
injected at all) and `default` (fall back to `CAVEMAN_LEVEL`). No argument prints the current
level and where it came from.

## Ponytail level

Same machinery as caveman, second dial. `ponytail_prompt(level)` builds its
`--append-system-prompt` text from `PONYTAIL_SKILL_FILE` (cached per level), and
`run_claude()` joins the caveman and ponytail prompts with a blank line into **one**
`--append-system-prompt` argument. They are orthogonal: caveman compresses the PROSE of a
reply, ponytail compresses the CODE written, and the ponytail preamble says so explicitly so
neither skill is read as overriding the other.

Per-channel level is `ChannelState.ponytail or PONYTAIL_LEVEL`, persisted to
`.claude/sessions/<channel_id>/ponytail.json`. `/ponytail <level>` (application command),
`!ponytail <level>` and a bare `ponytail <level>` all call `set_ponytail()`. Valid levels:
`lite`, `full`, `ultra`, plus `off` and `default`. Webhook callers are refused, same as
`model` and `caveman`.

Levels, from the skill: **lite** builds what was asked and names the smaller option;
**full** is the 6-rung ladder (does it need to exist -> reuse in-codebase -> stdlib/platform
-> installed dep -> one line -> minimum code); **ultra** also pushes back on parts of the
request the need does not justify. Safety is never traded: validation at trust boundaries,
error handling, security and accessibility stay mandatory at every level.

Sub-skills installed alongside it in `~/.claude/skills/`, so every channel sees them in the
index: `ponytail-review` (review a change), `ponytail-audit` (whole-repo bloat scan),
`ponytail-debt` (list `shortcut:` comments as a ledger), `ponytail-gain`, `ponytail-help`.

## Interactive checklists (`checklist.py`)

A message with one tap-to-tick button per item (✅ green / ⬜ grey). The source of truth is
always a markdown file of `- [ ]` / `- [x]` lines; the Discord message is just a view of it.

- **Daily task list** — the `## Tasks` section of the vault's own daily note,
  `DailyNotes/MMM DD, YYYY.md` (Obsidian daily-notes folder + format, `%b %d, %Y`). It syncs to
  the phone, so ticking in Obsidian or in Discord hits the same file. `ensure_today()` adds the
  section once per day — creating the note from `Templates/Default.md` if Obsidian hasn't, or
  appending to a note already journalled in — from `DailyNotes/Recurring Tasks.md` plus the
  unticked items of the latest earlier daily note (last 7 days, deduped against recurring).
  `!task add` inserts at the end of that section, so journal text around it is untouched. `daily_loop()` posts it to `TASKS_CHANNEL_ID` at `TASKS_POST_TIME`,
  or right after startup if the bot was down then and today's list isn't posted yet.
- **Three task types** (2026-09-24). *Every day* -> `DailyNotes/Recurring Tasks.md`, copied into
  every note. *One-off* -> a plain line in today's `## Tasks`; unticked items carry over, a ticked
  one is gone. *A specific date* -> `DailyNotes/Scheduled Tasks.md`, one `- [ ] YYYY-MM-DD | task`
  per line. `_take_due()` pulls everything dated on or before today into the note and ticks the
  source line so it is never injected twice; from then on the normal carry-over gives the
  "unticked on 1 Oct shows again on 2 Oct, ticked does not" behaviour for free. `ensure_today()`
  also runs `_take_due()` on the early-return path, so a task scheduled for today after 07:00
  still lands on today's list. `parse_when()` reads `1 oct`, `oct 1`, `1st oct`, `2026-10-01`,
  `1/10`, `today`, `tomorrow` and weekday names, taking the next occurrence when no year is given.
  Commands: `!task add <text> on <date>`, `!task every <text>`, `!task sched`.
- **Section scoping** (2026-09-24) — `read_items(path, section)` / `read_tasks(key)` read only the
  `## Tasks` section of a daily note. A `- [ ]` Gaurav writes in his own journal prose no longer
  leaks into the Discord list.
- **Ad-hoc lists** — the shared `discord-checklist` skill tells Claude to emit a fenced ```` ```checklist ````
  block (`# Title` + `- [ ] item` lines). `do_task` strips it with `extract_blocks()`, sends the
  rest of the answer, then posts each list backed by `.claude/checklists/<key>.md`.
- **Buttons** are `discord.ui.DynamicItem`s registered in `checklist.setup()`, custom_id
  `ck:<key>:<line>:<sha1[:8] of text>` — they survive restarts with no stored view. A tap
  toggles the line (line number first, hash fallback if the file was edited) and edits the
  message. Only `DISCORD_ALLOWED_IDS` may tap; others get an ephemeral "Unauthorized.".
- **Live refresh** — `watch_loop()` checks every 15s whether a tracked list's file mtime
  changed (Claude appended a task, a tick in Obsidian) and re-renders the message. Tracking
  (`key -> channel, message, mtime`) is in `.claude/checklists/messages.json` (gitignored);
  entries drop after 14 days or when the message is deleted. `!tasks` re-posts and moves tracking.
- **Failover gate** (2026-11-12) — `daily_loop()` posts only when `_is_leader()` (`/run/failover/role` = `leader`, or no file); standby re-checks every 60s. `messages.json` syncs via Syncthing, so the list is posted once by whichever host leads.
- Limits: 25 buttons (extra items listed as text), labels cut at 80 chars, markdown stripped.
- How Claude should use all of this is the shared skill `~/.claude/skills/discord-checklist/SKILL.md`.

## Skills index (`skills.py`)

Every channel is told which skills exist, so a how-to written once is found from any channel.

- `scan(cwd)` reads **shared** skills (`~/.claude/skills/<name>/SKILL.md`) and **project** skills
  under `<cwd>/.claude/skills/` — native `<name>/SKILL.md` folders and loose `category/<name>.md`
  files (zh-ai-support's layout, which Claude Code does not auto-list). Name/description come
  from frontmatter (folded `>` YAML handled), else the first prose line of the body.
- `build_points_block(cfg, cwd)` appends `index_block(cwd)` after the points: one line per skill,
  `name — first sentence of description (≤90 chars) — path`. The `skills` base point tells Claude
  to check it before a task, read the matching file, and save new reusable how-tos as skills
  (every-channel -> `~/.claude/skills/`, project-only -> `.claude/skills/`). Scanned per task,
  so a new skill shows up on the next message with no restart.
- `!skills` lists the same for Gaurav; in the project-routing channel `!skills <project>` shows
  that project's. `omit: ["skills"]` drops both the point and the index for a channel.
