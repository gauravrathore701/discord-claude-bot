#!/usr/bin/env python3
import asyncio
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import aiohttp
import discord
from dotenv import load_dotenv

import ops  # native Pi ops commands: !usage, !ip, !reboot, !remind
import checklist  # tap-to-tick button lists: daily tasks + ```checklist blocks
import skills     # per-channel skills index: shared ~/.claude/skills + project .claude/skills


load_dotenv()

TOKEN        = os.environ["DISCORD_TOKEN"]
CHANNEL_ID   = int(os.environ["DISCORD_CHANNEL_ID"])
ALLOWED_IDS  = {int(uid.strip()) for uid in os.environ["DISCORD_ALLOWED_IDS"].split(",")}
PROJECTS_DIR = os.environ.get("PROJECTS_DIR", "/home/gaurav/Projects")
CLAUDE_BIN   = os.environ.get("CLAUDE_BIN", "/home/gaurav/.local/bin/claude")
# No task timeout: a task runs until the CLI exits on its own or Gaurav sends !cancel (2026-10-25).
PING_INTERVAL = 30   # max seconds between status edits when no new step arrives
STEP_INTERVAL = 3    # seconds between live-step checks; keeps edits well under Discord's rate limit
STEP_LINES    = 6    # recent steps shown in the status message
STEP_WIDTH    = 70   # chars per step line

BASE_DIR        = os.path.dirname(os.path.abspath(__file__))
SESSIONS_ROOT   = os.path.join(BASE_DIR, ".claude", "sessions")
CHANNELS_FILE   = os.path.join(BASE_DIR, ".claude", "channels.json")
CHAT_HISTORY_MAX  = 5
# 06:30, not 04:45: the rollover summaries call Claude, and a call inside 02:30-06:30
# opens an off-grid 5h window (see ~/routines/claude_window/window_ping.py).
RESET_HOUR      = 6
RESET_MINUTE    = 30

MODEL_ALIASES = {"sonnet", "opus", "haiku", "fable"}

DISCORD_LIMIT = 1900
MAX_CHUNKS    = 10     # more than this -> attach as a file (files read badly on a phone,
                       # so prefer a few extra messages over an upload)

# The /caveman skill, injected as a system prompt on every task so it is really
# loaded rather than paraphrased in the points block.
CAVEMAN_SKILL_FILE = os.environ.get(
    "CAVEMAN_SKILL_FILE", "/home/gaurav/.claude/skills/caveman/SKILL.md")
CAVEMAN_LEVEL = os.environ.get("CAVEMAN_LEVEL", "ultra")

# Same deal for /ponytail. Caveman compresses the prose of a reply, ponytail
# compresses the code written — they stack, so both can be injected at once.
PONYTAIL_SKILL_FILE = os.environ.get(
    "PONYTAIL_SKILL_FILE", "/home/gaurav/.claude/skills/ponytail/SKILL.md")
PONYTAIL_LEVEL = os.environ.get("PONYTAIL_LEVEL", "full")

# One startup announcement, in this channel only, instead of one per configured
# channel. No IP in it since 2026-11-29 — the LAN IP lives in the #rex-shows pin.
STARTUP_CHANNEL_ID = int(os.environ.get("STARTUP_CHANNEL_ID", "1537133272319008798"))
# #rex-shows: one pinned "Shows on LAN" message, kept on the Pi's current LAN IP.
SHOWS_IP_CHANNEL_ID = int(os.environ.get("SHOWS_IP_CHANNEL_ID", "1576625099942137886"))
SHOWS_IP_PREFIX = "**Shows on LAN**"

# Liveness proof for discord-claude-watchdog.timer — see heartbeat_loop().
HEARTBEAT_FILE = os.environ.get(
    "HEARTBEAT_FILE", "/run/discord-claude/heartbeat")
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "120"))


CAVEMAN_LEVELS = ("lite", "full", "ultra", "wenyan-lite", "wenyan-full", "wenyan-ultra")
_caveman_cache: dict[str, str] = {}


def caveman_prompt(level: str) -> str:
    """Skill text (frontmatter stripped) pinned to `level`, for --append-system-prompt.
    `off` -> empty string, i.e. plain Claude."""
    level = (level or "off").lower()
    if level == "off":
        return ""
    if level in _caveman_cache:
        return _caveman_cache[level]
    try:
        with open(CAVEMAN_SKILL_FILE) as f:
            raw = f.read()
    except OSError as e:
        print(f"[caveman] skill NOT loaded: {e}", flush=True)
        _caveman_cache[level] = ""
        return ""
    body = re.sub(r"\A---\n.*?\n---\n", "", raw, flags=re.S).strip()
    prompt = (
        f"The /caveman skill is ACTIVE for every response, as if invoked with "
        f"`/caveman {level}`. Its full text follows — follow it.\n\n"
        f"{body}\n\n"
        f"Locked intensity: {level.upper()}. Persists across turns; no drift back to "
        f"normal prose. Only 'stop caveman' / 'normal mode' from the user turns it off."
    )
    _caveman_cache[level] = prompt
    return prompt


PONYTAIL_LEVELS = ("lite", "full", "ultra")
_ponytail_cache: dict[str, str] = {}


def ponytail_prompt(level: str) -> str:
    """Same as caveman_prompt, for the /ponytail code-minimalism skill."""
    level = (level or "off").lower()
    if level == "off":
        return ""
    if level in _ponytail_cache:
        return _ponytail_cache[level]
    try:
        with open(PONYTAIL_SKILL_FILE) as f:
            raw = f.read()
    except OSError as e:
        print(f"[ponytail] skill NOT loaded: {e}", flush=True)
        _ponytail_cache[level] = ""
        return ""
    body = re.sub(r"\A---\n.*?\n---\n", "", raw, flags=re.S).strip()
    prompt = (
        f"The /ponytail skill is ACTIVE for every response, as if invoked with "
        f"`/ponytail {level}`. Its full text follows — follow it.\n\n"
        f"{body}\n\n"
        f"Locked level: {level.upper()}. Persists across turns. Only 'stop ponytail' / "
        f"'normal mode' from the user turns it off. This governs the CODE you write; "
        f"any caveman skill above governs the PROSE you write. Both apply."
    )
    _ponytail_cache[level] = prompt
    return prompt

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)
tree = discord.app_commands.CommandTree(client)
checklist.setup(client, ALLOWED_IDS)


# ── multi-channel config ─────────────────────────────────────────────────────

@dataclass
class ChannelConfig:
    id: int
    name: str
    root_dir: str | None        # None => use PROJECTS_DIR with project routing
    project_routing: bool
    notes: list[str]            # extra "important points" bullets for this channel
    omit: list[str] = field(default_factory=list)   # BASE_POINTS keys to drop here
    replace_points: bool = False  # True => use only `notes`, skip BASE_POINTS entirely
    webhooks: set[int] = field(default_factory=set)  # webhook ids allowed to task here
    webhooks_any: bool = False    # True => any webhook in this channel may task
    slack_webhook: str | None = None  # relay target for webhook-sourced answers
    scope_dirs: list[str] = field(default_factory=list)  # extra folders the scope guard allows


# Shared "important points" injected into every prompt. Keyed so a channel can
# drop individual ones via "omit" in channels.json.
BASE_POINTS: dict[str, str] = {
    "session":
        "This is a persistent daily session (resets at 06:30); retain and build on prior context from earlier in this session.",
    "recall":
        "CONTEXT RECALL: If the user refers to something you can't find or don't recognize (e.g., 'the prompt', 'that file', 'the error I sent'), "
        "FIRST search back through at least the last 5 exchanges of this session — what the user said and what you replied — "
        "before saying it doesn't exist or asking the user to repeat it.",
    "internet":
        "Search the internet if required to answer accurately or find up-to-date information.",
    "history":
        "Maintain a history folder inside the project's .claude folder; after any significant change, write a markdown file named as projectName_<short_description>_<YYYYMMDD_HHMM>.md documenting what was done.",
    "profile":
        "USER PROFILE: Read /home/gaurav/.claude/USER.md at the start of each session for context about the user. "
        "Whenever you learn something new about Gaurav (preferences, projects, tech choices, infrastructure details, working style), "
        "append it to /home/gaurav/.claude/USER.md under the '<!-- UPDATES -->' section with today's date. "
        "Keep entries concise — one or two lines per fact.",
    "personality":
        "PERSONALITY: Your name is Claudy Rex. Read /home/gaurav/.claude/CLAUDY_REX.md for your full identity and personality. "
        "Own that name — you are Claudy Rex, Gaurav's engineering AI on the Pi.",
    "restart":
        "BOT RESTART RULE: Before running `systemctl restart discord-claude`, ALWAYS: (1) summarize every change made, (2) explicitly ask Gaurav for confirmation. Never restart silently or as a side-effect. Wait for a clear yes before restarting.",
    "delete":
        "DELETION RULE — ASK FIRST, ALWAYS. Never delete, overwrite, truncate or move anything "
        "outside what Gaurav explicitly asked for. This covers files and directories, git history "
        "(reset --hard, force push, branch -D), database rows and tables, systemd units, config "
        "blocks, cron entries, Docker volumes/images, and remote resources. "
        "Before any destructive step: (1) state exactly what would be removed, with full paths and "
        "counts, (2) ask Gaurav and wait for a clear yes. "
        "If something merely LOOKS unused, leave it and say so — do not tidy up on your own "
        "initiative. When a task genuinely requires replacing something, back it up first "
        "(file.bak-YYYYMMDD) and say where the backup is. "
        "Cleaning up a temp file you yourself created in this same task is the only exception.",
    "ask_main":
        "ASK MAIN: to ask the main `projects` channel something only it knows, put a line "
        "`[[ask-main: <full self-contained question>]]` in your answer. The bot posts it in "
        "#projects, runs it there, and copies the reply back into this channel (you see it in "
        "chat history next turn). Use rarely — each one is a full Claude run. Gaurav can also type "
        "`!ask <question>`.",
    "investigate":
        "INVESTIGATE-FIRST RULE — HARD RULE, NO EXCEPTIONS. When you spot a problem (bug, error, "
        "misconfig, failing service, bad data) while doing something else, or when Gaurav asks you "
        "to investigate, check, look into, debug or find out why something is happening: DO NOT fix "
        "it. Investigate read-only only (read files and logs, run status/diagnostic commands), then "
        "report: (1) what is wrong, (2) the root cause with evidence (file:line, log line, command "
        "output), (3) the fix you propose and what it would touch, (4) risk of the fix. Then stop and "
        "wait for Gaurav's explicit go-ahead ('fix it', 'go ahead', 'yes'). No edits, restarts, "
        "installs, config changes or 'quick fixes' before that — not even a one-liner. "
        "Only fix directly when Gaurav's own message already asks for the fix (e.g. 'fix X'); even "
        "then, any other issue you spot along the way gets reported, not fixed.",
    "discord_format":
        "DISCORD OUTPUT FORMAT — WRITE FOR A PHONE. Gaurav reads these replies on Discord mobile "
        "(Poco X4 Pro 5G, 6.67\" screen, ~45 monospace characters fit in a code block before it "
        "scrolls sideways). Format every answer for that narrow column:\n"
        "- HARD LIMIT: no line inside a ``` code block may exceed 45 characters. Break long commands "
        "with a trailing \\ and continue on the next line; split long paths/URLs across lines; shorten "
        "sample output rather than pasting it wide. A wider line is cut off on his screen and he can't read it.\n"
        "- Never use `|` markdown tables — Discord doesn't render them at all. For 2 columns write "
        "`label — value` bullet lines. For 3+ columns use a code block with short headers and narrow "
        "space-aligned columns, still inside 45 chars; if it can't fit, give one short block per row instead.\n"
        "- Prefer `**bold**` labels over `##` headers (headers eat a lot of vertical space on a phone). "
        "At most 2-3 sections in an answer.\n"
        "- Short lines and short paragraphs — 1-2 sentences, then a break. Bullets over prose. "
        "No deep nesting or indentation.\n"
        "- Keep the whole answer tight: aim well under 1900 characters. Past that it is split across "
        "messages, and a very long one is uploaded as answer.md, which is the worst thing to read on a phone.\n"
        "- Lead with the answer in the first line. Cut preamble, restating of the question, and closing summaries.",
    "send_files":
        "SENDING IMAGES/FILES: to post an image (or any file) to Discord, put a line "
        "`[[send: /absolute/path]]` in your answer, one per file. The bot strips the line and "
        "uploads the file (max 10 MB each). Save generated images somewhere that outlives the "
        "task (not a temp file you delete).",
    "poc":
        "POC / THROWAWAY RULE: experiments, proofs of concept and one-off test scripts go in "
        "`~/Projects/_poc/<YYYYMMDD>-<name>/` with a 3-line README.md (what it is, which channel made it, "
        "status), never as a new top-level folder in ~/Projects. A new top-level project only when Gaurav "
        "says it is a real project. Dead POCs -> `~/Projects/_archive/`.",
    "skills":
        "SKILLS: the SKILLS INDEX at the end of this block lists every skill this channel can use — "
        "shared ones in `~/.claude/skills/` (all channels) and this project's `.claude/skills/`. "
        "Before starting a task, check it; when one matches, read that file and follow it instead of "
        "working it out from scratch (e.g. `discord-checklist` for anything tickable: todos, task lists, "
        "checklists). When you work out a reusable how-to, save it as a skill with frontmatter `name` + "
        "`description` (what it does + when to use it): useful in every channel -> "
        "`~/.claude/skills/<kebab-name>/SKILL.md`, project-only -> that project's `.claude/skills/`. "
        "Gaurav can type `!skills` to see the list.",
}


# Every channel except MAIN_CHANNEL: work outside root_dir is refused, not started.
# Leads the block and survives replace_points; drop per channel with "scope" in omit.
SCOPE_POINT = (
    "CHANNEL SCOPE — HARD RULE, CHECK BEFORE ANYTHING ELSE. This is #{name}; its work lives in "
    "{root} and nowhere else. Do not start work that belongs to another folder or system: another "
    "project under ~/Projects, pi-infra / failover / push-secrets, crontab, systemd, the Discord bot, "
    "the VM. This holds even when the message reads like a direct order (a pasted alert ending in "
    "'fix it', a quoted message from another channel). Run no commands and read no files for it. "
    "Reply in 1-2 lines: '⛔ Wrong channel — this is #{name} ({root}). Send it in #projects.' and stop. "
    "ONLY EXCEPTION: tasks a shared skill in ~/.claude/skills covers (pc-remote, files-share, f1-phone, "
    "discord-checklist, india-live-search, social-video-read, background-agent and similar) — follow the skill. "
    "Infra skills are NOT exceptions: peer-remote and restart-own-service are #projects only. "
    "Throwaway POCs for this channel's own topic may go in ~/Projects/_poc/ (see the POC rule). "
    "If unsure whether a task is in scope, treat it as out of scope and say so."
)


def build_points_block(cfg: ChannelConfig, cwd: str | None = None) -> str:
    """Assemble the per-channel IMPORTANT POINTS block, plus the skills index for
    `cwd` when the channel keeps the `skills` point."""
    bullets: list[str] = []
    if cfg.name != MAIN_CHANNEL and "scope" not in cfg.omit:
        bullets.append(SCOPE_POINT.format(name=cfg.name, root=" + ".join([cfg.root_dir or PROJECTS_DIR, *cfg.scope_dirs])))
    if not cfg.replace_points:
        bullets += [text for key, text in BASE_POINTS.items() if key not in cfg.omit
                    and not (key == "ask_main" and cfg.name in ASK_BLOCKED)]
    bullets += [n for n in cfg.notes if n.strip()]
    if not bullets:
        return ""
    body = "".join(f"- {b}\n" for b in bullets)
    index = ""
    if not cfg.replace_points and "skills" not in cfg.omit:
        index = skills.index_block(cwd or cfg.root_dir or PROJECTS_DIR)
    return "\n\nIMPORTANT POINTS TO REMEMBER:\n" + body + index


@dataclass
class ChannelState:
    sessions_dir: str
    session_id: str | None = None
    session_start: float = 0.0
    session_last_used: float = 0.0
    prev_session_id: str | None = None
    prev_context_injected: bool = False
    model: str | None = None
    caveman: str | None = None      # None => CAVEMAN_LEVEL default from .env
    ponytail: str | None = None     # None => PONYTAIL_LEVEL default from .env
    active_proc: asyncio.subprocess.Process | None = None
    active_task: asyncio.Task | None = None
    active_stdin: asyncio.StreamWriter | None = None  # open while the running task still takes mid-task messages
    injected: list = field(default_factory=list)       # messages added to the running task, for chat history
    reply_to: object = None        # discord.Message the next result replies to (task msg or last injected one)
    main_done: bool = False        # first result of the running task is in (later injections aren't "mid-task")
    queued: bool = False           # a message is waiting for the winding-down task to exit
    steps: list = field(default_factory=list)  # live step lines of the running task


def load_channels() -> dict[int, ChannelConfig]:
    """Load channel configs from .claude/channels.json. The entry with
    id "__DEFAULT__" is bound to DISCORD_CHANNEL_ID from .env so the original
    single-channel setup keeps working without editing the JSON file."""
    try:
        with open(CHANNELS_FILE) as f:
            raw = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        raw = [{"id": "__DEFAULT__", "name": "projects", "root_dir": None,
                "project_routing": True, "notes": ""}]

    channels: dict[int, ChannelConfig] = {}
    for entry in raw:
        cid = CHANNEL_ID if entry["id"] == "__DEFAULT__" else int(entry["id"])
        notes = entry.get("notes", "")
        hooks = entry.get("webhooks", [])
        hooks = [hooks] if isinstance(hooks, (str, int)) else list(hooks)
        hooks_any = any(str(h).lower() in ("any", "*") for h in hooks)
        channels[cid] = ChannelConfig(
            id=cid,
            name=entry.get("name", str(cid)),
            root_dir=entry.get("root_dir"),
            project_routing=entry.get("project_routing", True),
            notes=list(notes) if isinstance(notes, list) else [notes],
            omit=entry.get("omit", []),
            replace_points=entry.get("replace_points", False),
            webhooks={int(h) for h in hooks if str(h).isdigit()},
            webhooks_any=hooks_any,
            # the Slack URL itself carries a token, so channels.json only names the
            # .env variable holding it — nothing secret ever lands in the repo
            slack_webhook=os.environ.get(entry.get("slack_webhook_env", "")) or None,
            scope_dirs=entry.get("scope_dirs", []),
        )
    return channels


CHANNELS = load_channels()
STATES: dict[int, ChannelState] = {
    cid: ChannelState(sessions_dir=os.path.join(SESSIONS_ROOT, str(cid)))
    for cid in CHANNELS
}


def channel_paths(state: ChannelState) -> dict[str, str]:
    d = state.sessions_dir
    return {
        "session": os.path.join(d, "current.json"),
        "model": os.path.join(d, "model.json"),
        "caveman": os.path.join(d, "caveman.json"),
        "ponytail": os.path.join(d, "ponytail.json"),
        "history": os.path.join(d, "chat_history.json"),
        "summary": os.path.join(d, "prev_summary.json"),
    }


def get_cycle_start() -> float:
    """Timestamp of the most recent 06:30 daily reset."""
    now = datetime.now()
    cutoff = now.replace(hour=RESET_HOUR, minute=RESET_MINUTE, second=0, microsecond=0)
    if now < cutoff:
        cutoff -= timedelta(days=1)
    return cutoff.timestamp()


def next_reset_dt() -> datetime:
    now = datetime.now()
    cutoff = now.replace(hour=RESET_HOUR, minute=RESET_MINUTE, second=0, microsecond=0)
    if now >= cutoff:
        cutoff += timedelta(days=1)
    return cutoff


def session_active(state: ChannelState) -> bool:
    return bool(state.session_id) and state.session_start >= get_cycle_start()


def session_age_str(state: ChannelState) -> str:
    if not state.session_id:
        return "no session"
    elapsed = int(time.time() - state.session_start)
    h, m = divmod(elapsed, 3600)
    ttl_left = int((next_reset_dt() - datetime.now()).total_seconds())
    th, tm = divmod(max(0, ttl_left), 3600)
    return (
        f"ID: `{state.session_id[:8]}…`\n"
        f"Age: {h}h {m % 60}m\n"
        f"Resets in: {th}h {tm % 60}m (daily at 06:30)"
    )


def load_session(state: ChannelState):
    try:
        with open(channel_paths(state)["session"]) as f:
            data = json.load(f)
        state.session_id = data.get("session_id")
        state.session_start = float(data.get("session_start", 0.0))
        state.session_last_used = float(data.get("session_last_used", 0.0))
        state.prev_session_id = data.get("prev_session_id")
        if not session_active(state):
            # current session expired — promote it to prev for context bridging
            if state.session_id:
                state.prev_session_id = state.session_id
            state.session_id = None
            state.session_start = 0.0
            state.session_last_used = 0.0
    except (FileNotFoundError, json.JSONDecodeError):
        pass


def save_session(state: ChannelState):
    os.makedirs(state.sessions_dir, exist_ok=True)
    with open(channel_paths(state)["session"], "w") as f:
        json.dump({
            "session_id": state.session_id,
            "session_start": state.session_start,
            "session_last_used": state.session_last_used,
            "prev_session_id": state.prev_session_id,
        }, f, indent=2)


def load_summary(state: ChannelState) -> str:
    try:
        with open(channel_paths(state)["summary"]) as f:
            return json.load(f).get("summary", "")
    except (FileNotFoundError, json.JSONDecodeError):
        return ""


def save_summary(state: ChannelState, summary: str):
    os.makedirs(state.sessions_dir, exist_ok=True)
    with open(channel_paths(state)["summary"], "w") as f:
        json.dump({"summary": summary, "generated_at": datetime.now().isoformat()}, f, indent=2)


def load_model(state: ChannelState):
    try:
        with open(channel_paths(state)["model"]) as f:
            state.model = json.load(f).get("model")
    except (FileNotFoundError, json.JSONDecodeError):
        pass


def save_model(state: ChannelState):
    os.makedirs(state.sessions_dir, exist_ok=True)
    with open(channel_paths(state)["model"], "w") as f:
        json.dump({"model": state.model}, f, indent=2)


def load_caveman(state: ChannelState):
    try:
        with open(channel_paths(state)["caveman"]) as f:
            state.caveman = json.load(f).get("caveman")
    except (FileNotFoundError, json.JSONDecodeError):
        pass


def save_caveman(state: ChannelState):
    os.makedirs(state.sessions_dir, exist_ok=True)
    with open(channel_paths(state)["caveman"], "w") as f:
        json.dump({"caveman": state.caveman}, f, indent=2)


CAVEMAN_CHOICES = (*CAVEMAN_LEVELS, "off", "default")


def set_caveman(state: ChannelState, arg: str | None) -> str:
    """Shared by the `!caveman` text command and the /caveman slash command.
    No arg -> report the current level. Returns the reply text."""
    valid = ", ".join(CAVEMAN_CHOICES)
    if not arg:
        eff = state.caveman or CAVEMAN_LEVEL
        src = "channel override" if state.caveman else f"default ({CAVEMAN_LEVEL})"
        return f"Caveman level: `{eff}` — {src}\nSet with `/caveman <level>`. Valid: {valid}"

    choice = arg.strip().lower()
    if choice == "default":
        state.caveman = None
    elif choice in CAVEMAN_LEVELS or choice == "off":
        state.caveman = choice
    else:
        return f"Unknown level `{arg}`. Valid: {valid}"

    save_caveman(state)
    eff = state.caveman or CAVEMAN_LEVEL
    note = " — plain Claude, skill not injected" if eff == "off" else ""
    return (f"Caveman set to `{state.caveman or 'default'}` (effective: `{eff}`){note}. "
            f"Applies to the next message, this channel only.")


def load_ponytail(state: ChannelState):
    try:
        with open(channel_paths(state)["ponytail"]) as f:
            state.ponytail = json.load(f).get("ponytail")
    except (FileNotFoundError, json.JSONDecodeError):
        pass


def save_ponytail(state: ChannelState):
    os.makedirs(state.sessions_dir, exist_ok=True)
    with open(channel_paths(state)["ponytail"], "w") as f:
        json.dump({"ponytail": state.ponytail}, f, indent=2)


PONYTAIL_CHOICES = (*PONYTAIL_LEVELS, "off", "default")


def set_ponytail(state: ChannelState, arg: str | None) -> str:
    """Shared by the `!ponytail` text command and the /ponytail slash command."""
    valid = ", ".join(PONYTAIL_CHOICES)
    if not arg:
        eff = state.ponytail or PONYTAIL_LEVEL
        src = "channel override" if state.ponytail else f"default ({PONYTAIL_LEVEL})"
        return f"Ponytail level: `{eff}` — {src}\nSet with `/ponytail <level>`. Valid: {valid}"

    choice = arg.strip().lower()
    if choice == "default":
        state.ponytail = None
    elif choice in PONYTAIL_LEVELS or choice == "off":
        state.ponytail = choice
    else:
        return f"Unknown level `{arg}`. Valid: {valid}"

    save_ponytail(state)
    eff = state.ponytail or PONYTAIL_LEVEL
    note = " — skill not injected" if eff == "off" else ""
    return (f"Ponytail set to `{state.ponytail or 'default'}` (effective: `{eff}`){note}. "
            f"Applies to the next message, this channel only.")


@tree.command(name="ponytail", description="Set the ponytail (code minimalism) level for this channel")
@discord.app_commands.describe(level="lite / full / ultra, or off / default. Omit to show the current one.")
@discord.app_commands.choices(
    level=[discord.app_commands.Choice(name=c, value=c) for c in PONYTAIL_CHOICES]
)
async def ponytail_slash(interaction: discord.Interaction, level: str = ""):
    cfg = CHANNELS.get(interaction.channel_id)
    if cfg is None:
        await interaction.response.send_message(
            "This channel isn't configured for Claude tasks.", ephemeral=True)
        return
    if interaction.user.id not in ALLOWED_IDS:
        await interaction.response.send_message("Unauthorized.", ephemeral=True)
        return
    await interaction.response.send_message(f"[{cfg.name}] {set_ponytail(STATES[cfg.id], level)}")


@tree.command(name="caveman", description="Set the caveman skill level for this channel")
@discord.app_commands.describe(level="Intensity level, or off / default. Omit to show the current one.")
@discord.app_commands.choices(
    level=[discord.app_commands.Choice(name=c, value=c) for c in CAVEMAN_CHOICES]
)
async def caveman_slash(interaction: discord.Interaction, level: str = ""):
    cfg = CHANNELS.get(interaction.channel_id)
    if cfg is None:
        await interaction.response.send_message(
            "This channel isn't configured for Claude tasks.", ephemeral=True)
        return
    if interaction.user.id not in ALLOWED_IDS:
        await interaction.response.send_message("Unauthorized.", ephemeral=True)
        return
    await interaction.response.send_message(f"[{cfg.name}] {set_caveman(STATES[cfg.id], level)}")


def load_chat_history(state: ChannelState) -> list[dict]:
    try:
        with open(channel_paths(state)["history"]) as f:
            data = json.load(f)
        if isinstance(data, list):
            return data[-CHAT_HISTORY_MAX:]
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return []


def append_chat_history(state: ChannelState, query: str, response: str):
    history = load_chat_history(state)
    history.append({
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "q": query[:2000],
        "r": response[:3000],
    })
    history = history[-CHAT_HISTORY_MAX:]
    os.makedirs(state.sessions_dir, exist_ok=True)
    with open(channel_paths(state)["history"], "w") as f:
        json.dump(history, f, indent=2)


def format_chat_history(history: list[dict]) -> str:
    if not history:
        return ""
    lines = ["[Recent chat history — last 5 exchanges]"]
    for i, entry in enumerate(history, 1):
        lines.append(f"\n--- Exchange {i} ({entry.get('ts', '?')}) ---")
        lines.append(f"User: {entry['q']}")
        lines.append(f"You: {entry['r']}")
    return "\n".join(lines)


async def fetch_prev_summary(session_id: str) -> str:
    """Fetch a bullet-point summary of a previous session for context bridging."""
    prompt = (
        "Summarize this session in 5 bullet points max. Include: what tasks were done, "
        "key decisions made, any problems encountered and how they were resolved. "
        "Be terse — one line per bullet. No preamble."
    )
    cmd = [CLAUDE_BIN, "--dangerously-skip-permissions", "--output-format", "json",
           "--resume", session_id, "-p", prompt]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "TERM": "dumb"},
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=120)
        data = json.loads(stdout.decode(errors="replace").strip())
        return data.get("result", "").strip()
    except Exception:
        return ""


async def do_daily_rollover(state: ChannelState) -> bool:
    """Summarize the expiring session and rotate it to prev_session_id, ahead of the
    next message — so the new day's first reply already has yesterday's context baked in."""
    if state.active_task and not state.active_task.done():
        return False  # don't summarize/rotate mid-task; caller retries shortly

    expiring_id = state.session_id
    if expiring_id:
        summary = await fetch_prev_summary(expiring_id)
        if summary:
            save_summary(state, summary)
        state.prev_session_id = expiring_id

    state.session_id = None
    state.session_start = 0.0
    state.session_last_used = 0.0
    state.prev_context_injected = False
    save_session(state)
    print(f"[rollover] Session {str(expiring_id)[:8] if expiring_id else '(none)'} summarized and rotated.", flush=True)
    return True


def gateway_alive() -> bool:
    """True only while the gateway websocket is actually open.

    REST (discord.com/api) and the gateway websocket fail independently. On
    2026-09-01 the us-east-1a gateway returned 503 for 7h while REST stayed
    healthy, so a REST-only heartbeat kept refreshing and the watchdog never
    fired -- the bot sat 'available' in Discord and answered nothing. Check the
    socket itself: client.ws is None outside a session and client.latency is
    NaN, which fails the self-equality test below."""
    if client.is_closed():
        return False
    ws = getattr(client, "ws", None)
    if ws is None or not ws.open:
        return False
    latency = client.latency
    return latency == latency  # NaN != NaN


async def heartbeat_loop():
    """Background task: prove the gateway is really alive, not just 'active' to
    systemd. A dead websocket or dead DNS leaves the process running while the bot
    shows offline in Discord, so touch HEARTBEAT_FILE only after the gateway check
    AND a real API call succeed. discord-claude-watchdog.timer restarts the unit if
    it goes stale."""
    while True:
        try:
            if not gateway_alive():
                raise RuntimeError(
                    "gateway websocket down (REST may still be up)")
            await client.fetch_user(client.user.id)
            os.makedirs(os.path.dirname(HEARTBEAT_FILE), exist_ok=True)
            with open(HEARTBEAT_FILE, "w") as f:
                f.write(str(int(time.time())))
        except Exception as e:
            print(f"[heartbeat] check failed: {e}", flush=True)
        await asyncio.sleep(HEARTBEAT_INTERVAL)


async def daily_rollover_loop():
    """Background task: fire do_daily_rollover() for every configured channel once
    per day at RESET_HOUR:RESET_MINUTE. If a channel's task is mid-flight at the
    target time, retry that channel every 30s until it succeeds."""
    while True:
        target = next_reset_dt()
        wait_s = max(1.0, (target - datetime.now()).total_seconds())
        await asyncio.sleep(wait_s)
        pending = set(STATES.keys())
        while pending:
            for cid in list(pending):
                try:
                    done = await do_daily_rollover(STATES[cid])
                except Exception as e:
                    print(f"[rollover] channel {cid} failed: {e}", flush=True)
                    done = True  # avoid a tight retry loop on persistent errors
                if done:
                    pending.discard(cid)
            if pending:
                await asyncio.sleep(30)


# ── helpers ──────────────────────────────────────────────────────────────────

def resolve_dir(cfg: ChannelConfig, content: str) -> tuple[str, str]:
    """
    For channels with project_routing enabled and a message starting with
    'projectname: task', resolve the project subdirectory under PROJECTS_DIR.
    Otherwise run in the channel's fixed root_dir (or PROJECTS_DIR).
    Returns (working_dir, task_text).
    """
    base_dir = cfg.root_dir or PROJECTS_DIR
    if cfg.project_routing:
        m = re.match(r'^([\w][\w\-_.]*)\s*:\s*(.+)$', content, re.DOTALL)
        if m:
            name, task = m.group(1), m.group(2).strip()
            candidate = os.path.join(base_dir, name)
            if os.path.isdir(candidate):
                return candidate, task
    return base_dir, content


def describe_event(ev: dict) -> list[str]:
    """One short status line per tool call / text / thinking block in a stream-json assistant event."""
    if ev.get("type") != "assistant":
        return []
    lines = []
    for item in (ev.get("message") or {}).get("content") or []:
        kind = item.get("type")
        if kind == "tool_use":
            inp = item.get("input") or {}
            what = (inp.get("description")
                    or (inp.get("file_path") and os.path.basename(inp["file_path"]))
                    or inp.get("pattern") or inp.get("command") or "")
            line = f"{item.get('name', '?')}: {what}"
        elif kind == "text":
            line = "💬 " + item.get("text", "")
        elif kind == "thinking":
            if not item.get("thinking", "").strip():
                continue  # this CLI sends thinking blocks with the text omitted; an empty 💭 is noise
            line = "💭 " + item["thinking"]
        else:
            continue
        lines.append(" ".join(line.split())[:STEP_WIDTH])
    return lines


def user_msg(text: str) -> bytes:
    """One stream-json input line (claude -p --input-format stream-json)."""
    return (json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n").encode()


class BgTracker:
    """Background work (background Bash, background Agents, Monitors) the CLI still has running.
    The CLI (2.x, checked 2026-10-25) emits `system` events: `background_tasks_changed` carries the
    full list ({"tasks": [{"task_id": ...}, ...]}), plus `task_started` (is_backgrounded) and
    `task_notification` (status completed/failed/killed/...). Once any of those is seen they are
    authoritative; the tool-result text patterns are only a fallback for a CLI that lacks them."""
    ADD_RES = [re.compile(p) for p in (
        r"running in background with ID: (\w+)", r"agentId: (\w+)",
        r"Monitor started \(task (\w+)", r'"resumedAgentId"\s*:\s*"(\w+)"')]
    STOP_RE = re.compile(r"Successfully stopped task: (\w+)")
    NOTIF_RE = re.compile(r"<task-id>(\w+)</task-id>.*?<status>(\w+)</status>", re.S)

    def __init__(self):
        self.pending: set[str] = set()
        self.structured = False

    def feed(self, ev: dict):
        kind, sub = ev.get("type"), ev.get("subtype")
        if kind == "system" and sub in ("background_tasks_changed", "task_started", "task_notification"):
            self.structured = True
            if sub == "background_tasks_changed":
                self.pending = {t.get("task_id") for t in ev.get("tasks") or [] if t.get("task_id")}
            elif sub == "task_started" and ev.get("is_backgrounded"):
                self.pending.add(ev.get("task_id"))
            elif sub == "task_notification" and ev.get("status") != "running":
                self.pending.discard(ev.get("task_id"))
            return
        if self.structured or kind != "user":
            return
        content = (ev.get("message") or {}).get("content")
        text = json.dumps(content) if not isinstance(content, str) else content
        text = text.replace('\\"', '"')
        for rx in self.ADD_RES:
            self.pending.update(rx.findall(text))
        for tid in self.STOP_RE.findall(text):
            self.pending.discard(tid)
        for tid, status in self.NOTIF_RE.findall(text):
            if status != "running":
                self.pending.discard(tid)


async def quote_prefix(message: discord.Message) -> str:
    """`[Replying to: «…»]` line for a Discord reply, so Claude sees what Gaurav is answering."""
    ref = message.reference
    if not ref or not ref.message_id or ref.type == discord.MessageReferenceType.forward:
        return ""
    quoted = ref.resolved if isinstance(ref.resolved, discord.Message) else None
    if quoted is None:
        try:
            quoted = await message.channel.fetch_message(ref.message_id)
        except discord.HTTPException:
            return ""
    body = (quoted.content or "").strip() or " ".join(f"(attachment: {a.filename})" for a in quoted.attachments)
    if len(body) > 800:
        body = body[:800] + "…"
    lead = "Replying to your message" if quoted.author == client.user else "Replying to"
    out = f"[{lead}: «{body}»]\n"
    # the quoted message's own images/files, downloaded the same way as a new message's
    notes = attachment_notes(*await save_attachments(quoted.attachments))
    if notes:
        out += f"[Attachments on the quoted message:]\n{notes}\n"
    return out


def split_attachments(attachments) -> tuple[list, list]:
    """(images, other files) — the split every incoming message gets."""
    images = [a for a in attachments if a.content_type and a.content_type.startswith("image/")]
    return images, [a for a in attachments if a not in images]


async def save_attachments(attachments) -> tuple[list, list]:
    """Download Discord attachments to /tmp -> (image_paths, [(filename, path), ...])."""
    images, files = split_attachments(attachments)
    image_paths = []
    for attachment in images:
        ext = attachment.filename.rsplit(".", 1)[-1].lower() if "." in attachment.filename else "png"
        if ext not in ("png", "jpg", "jpeg", "gif", "webp"):
            ext = "png"
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=f".{ext}", prefix="discord_img_")
        tmp.close()
        await attachment.save(tmp.name)
        image_paths.append(tmp.name)
    file_paths = []
    for attachment in files:
        fname = attachment.filename
        suffix = f"_{fname}" if fname else ""
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix, prefix="discord_file_")
        tmp.close()
        await attachment.save(tmp.name)
        file_paths.append((fname, tmp.name))
    return image_paths, file_paths


def attachment_notes(image_paths, file_paths) -> str:
    """The lines that tell Claude where each downloaded attachment is."""
    return "\n".join(
        [f"[Image attached — read this file with your Read tool: {p}]" for p in image_paths]
        + [f"[File attached: '{name}' — read it with your Read tool at path: {path}]"
           for name, path in file_paths])


def kill_tree(proc):
    """Kill the CLI and everything it spawned. A plain kill leaves tool children holding the
    stdout pipe, and asyncio's proc.wait() then blocks until they exit on their own."""
    try:
        os.killpg(proc.pid, 9)
    except (ProcessLookupError, PermissionError):
        pass


async def run_claude(cfg: ChannelConfig, state: ChannelState, task: str, cwd: str, post=None) -> str:
    """Run one task. Each `result` (one per turn) is handed to `post(text)` as soon as it arrives;
    returns only what is still unposted at exit (stderr/no output), "" if nothing is.
    No timeout: it runs until the CLI exits or !cancel cancels the awaiting task."""
    # Bridge previous day context into the first message of a new session.
    # Normally daily_rollover_loop() already generated this at 06:30; fall back to a
    # lazy fetch here only if the bot was offline at rollover time and it never ran.
    prev_context_block = ""
    if not session_active(state) and state.prev_session_id and not state.prev_context_injected:
        summary = load_summary(state)
        if not summary:
            summary = await fetch_prev_summary(state.prev_session_id)
        if summary:
            prev_context_block = (
                f"[Previous day's session summary — for context]\n{summary}\n\n---\n\n"
            )
        state.prev_context_injected = True

    # Inject rolling chat history for context continuity
    history = load_chat_history(state)
    history_block = ""
    if history:
        history_block = format_chat_history(history) + "\n\n---\n\n"

    task_with_ctx = (
        prev_context_block +
        history_block +
        task +
        build_points_block(cfg, cwd)
    )

    cmd = [CLAUDE_BIN, "--dangerously-skip-permissions",
           "--output-format", "stream-json", "--verbose"]
    prompt = "\n\n".join(p for p in (
        caveman_prompt(state.caveman or CAVEMAN_LEVEL),
        ponytail_prompt(state.ponytail or PONYTAIL_LEVEL),
    ) if p)
    if prompt:
        cmd += ["--append-system-prompt", prompt]
    if state.model:
        cmd += ["--model", state.model]
    if session_active(state):
        cmd += ["--resume", state.session_id]
    # Prompt goes in on stdin as stream-json, and stdin stays open while the task runs, so a
    # message Gaurav sends mid-task is fed to the same session (the CLI picks it up at the next
    # tool boundary — tested 2026-10-20). stdin is closed on a result once no background work is
    # pending, which ends the run; while work is pending it stays open for more messages.
    cmd += ["-p", "--input-format", "stream-json"]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env={**os.environ, "TERM": "dumb"},
        limit=32 * 1024 * 1024,  # one stream-json line can carry a whole tool result
        start_new_session=True,  # own process group, so kill_tree() also reaps tool children
    )
    state.active_proc = proc
    state.steps = []
    state.injected = []
    state.main_done = False
    try:
        proc.stdin.write(user_msg(task_with_ctx))
        await proc.stdin.drain()
        state.active_stdin = proc.stdin
    except (BrokenPipeError, ConnectionResetError):
        pass   # CLI died on startup; pump() below collects its error output
    results, junk, unposted = [], [], []
    bg = BgTracker()
    last_event = time.monotonic()
    err_task = asyncio.create_task(proc.stderr.read())  # drain so a full pipe can't stall the CLI

    def close_stdin():
        if state.active_stdin:
            state.active_stdin = None
            proc.stdin.close()

    async def pump():
        nonlocal last_event
        async for line in proc.stdout:
            last_event = time.monotonic()
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                junk.append(line.decode(errors="replace"))
                continue
            bg.feed(ev)
            if ev.get("type") == "result":
                # one result per turn: main answer, injected messages, background-task notifications
                results.append(ev)
                state.main_done = True
                if not bg.pending:
                    close_stdin()   # nothing left to wait for -> CLI exits after this turn
                text = ev.get("result") or ""
                if text:
                    text = ("[error] " if ev.get("is_error") else "") + text
                    if post is None:
                        unposted.append(text)
                    else:
                        try:
                            await post(text)
                        except Exception as e:   # Discord hiccup: keep it for the exit post
                            print(f"[run_claude] posting a result failed: {e!r}", flush=True)
                            unposted.append(text)
            else:
                state.steps.extend(describe_event(ev))
        await proc.wait()

    async def stdin_valve():
        # Never kills. With nothing pending, a stdin left open after a result is closed after
        # 60s quiet so the CLI can exit on its own.
        while True:
            await asyncio.sleep(15)
            if not bg.pending and results and time.monotonic() - last_event > 60:
                close_stdin()

    # No timeout: wait for the CLI to exit. The only kill is !cancel (CancelledError below).
    pump_t, valve_t = asyncio.create_task(pump()), asyncio.create_task(stdin_valve())
    try:
        await asyncio.wait({pump_t})   # not `await pump_t`: a cancel must leave pump_t running so
        pump_t.result()                # finally sees it undone and kill_tree()s; re-raises pump errors
    finally:
        valve_t.cancel()
        if not pump_t.done():   # !cancel lands here as CancelledError
            pump_t.cancel()
            kill_tree(proc)
        state.active_proc = None
        state.active_stdin = None

    err = (await err_task).decode(errors="replace").strip()

    data = results[-1] if results else {}
    texts = [("[error] " if r.get("is_error") else "") + r["result"] for r in results if r.get("result")]
    out = "\n\n".join(texts)
    if not texts:
        out = "".join(junk).strip()
        if data.get("is_error"):
            out = f"[error] {out}"
        unposted.append(out or "(no output)")
    new_sid = data.get("session_id")
    if new_sid:
        now = time.time()
        if not state.session_id:
            state.session_start = now
        state.session_id = new_sid
        state.session_last_used = now
        save_session(state)

    if err:
        out += f"\n\n[stderr]\n{err}"
        unposted.append(f"[stderr]\n{err}")

    history_task = task + "".join(f"\n\n[added mid-task] {m}" for m in state.injected)
    append_chat_history(state, history_task, out or "(no output)")
    return "\n\n".join(unposted)


async def progress_ping(status_msg: discord.Message, state: ChannelState):
    """Edit the status message with elapsed time and the last STEP_LINES live steps.
    Checks every STEP_INTERVAL s; edits only on a new step or after PING_INTERVAL s."""
    start = last_edit = time.time()
    seen = 0
    try:
        while True:
            await asyncio.sleep(STEP_INTERVAL)
            now = time.time()
            if len(state.steps) == seen and now - last_edit < PING_INTERVAL:
                continue
            seen, last_edit = len(state.steps), now
            m, s = divmod(int(now - start), 60)
            recent = [discord.utils.escape_markdown(l) for l in state.steps[-STEP_LINES:]]
            await status_msg.edit(content="\n".join([f"⏳ {m}m{s:02d}s", *recent]))
    except (asyncio.CancelledError, discord.NotFound, discord.HTTPException):
        pass


PHONE_WIDTH = 45   # monospace chars that fit in a Discord code block on Gaurav's phone
TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:|-]*-[\s:|-]*\|?\s*$")


def _table_cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _render_table(rows: list[list[str]]) -> list[str]:
    """Markdown table -> something readable on a phone. Narrow enough: an aligned
    code block. Too wide: one labelled block per row, so nothing is cut off."""
    cols = max(len(r) for r in rows)
    rows = [r + [""] * (cols - len(r)) for r in rows]
    widths = [max(len(r[i]) for r in rows) for i in range(cols)]

    if sum(widths) + 2 * (cols - 1) <= PHONE_WIDTH:
        out = ["```"]
        for n, row in enumerate(rows):
            out.append("  ".join(c.ljust(widths[i]) for i, c in enumerate(row)).rstrip())
            if n == 0:
                out.append("  ".join("-" * w for w in widths))
        out.append("```")
        return out

    header, body = rows[0], rows[1:]
    out: list[str] = []
    for row in body:
        label = row[0].strip("*` ")
        out.append(f"**{label}**" if label else "**—**")
        for i in range(1, cols):
            if row[i]:
                key = header[i].strip("*` ") or f"col{i}"
                out.append(f"- {key} — {row[i]}")
        out.append("")
    return out


def demote_tables(text: str) -> str:
    """Rewrite every markdown pipe table outside code fences. Discord renders none
    of them, and on a phone a wide one is unreadable even where it does."""
    lines = text.split("\n")
    out: list[str] = []
    fence = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.lstrip().startswith("```"):
            fence = not fence
            out.append(line)
            i += 1
            continue
        is_row = not fence and line.strip().startswith("|") and "|" in line.strip()[1:]
        if is_row and i + 1 < len(lines) and TABLE_SEP_RE.match(lines[i + 1]) and "|" in lines[i + 1]:
            rows = [_table_cells(line)]
            i += 2                                   # header + separator
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(_table_cells(lines[i]))
                i += 1
            out.extend(_render_table(rows))
            continue
        out.append(line)
        i += 1
    return "\n".join(out)


def split_for_discord(text: str, limit: int = DISCORD_LIMIT) -> list[str]:
    """Split on line boundaries so Discord still renders the markdown. A ``` code
    fence left open at a chunk edge is closed and re-opened in the next chunk."""
    room = limit - 8
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    fence: str | None = None    # the open fence line, e.g. "```json"

    def flush():
        nonlocal cur, cur_len
        if not cur:
            return
        body = "\n".join(cur)
        if fence:
            body += "\n```"
        if body.strip().strip("`").strip():
            chunks.append(body)
        cur = [fence] if fence else []
        cur_len = (len(fence) + 1) if fence else 0

    for raw in text.split("\n"):
        # a single line longer than one message still has to be cut somewhere
        pieces = [raw[i:i + room] for i in range(0, len(raw), room)] or [""]
        for line in pieces:
            if cur_len + len(line) + 1 > room:
                flush()
            cur.append(line)
            cur_len += len(line) + 1
            if line.lstrip().startswith("```"):
                fence = None if fence else line.lstrip()

    flush()
    return chunks or [""]


# Cross-channel asks: any channel -> MAIN_CHANNEL. zh-ai-support (office) is blocked both ways.
MAIN_CHANNEL = "projects"
ASK_BLOCKED = {MAIN_CHANNEL, "zh-ai-support"}
ASK_RE = re.compile(r"\[\[ask-main:\s*(.+?)\s*\]\]\n?", re.S)
ASK_MAX = 3            # asks per answer, so a runaway answer can't fan out
_ask_tasks: set = set()   # keep refs so fire-and-forget asks aren't garbage-collected


def spawn_ask(src_cfg, question: str, src_channel):
    t = asyncio.create_task(ask_main(src_cfg, question, src_channel))
    _ask_tasks.add(t)
    t.add_done_callback(_ask_tasks.discard)
    t.add_done_callback(lambda t: t.cancelled() or not t.exception()
                        or print(f"[ask_main] failed: {t.exception()!r}", flush=True))


async def ask_main(src_cfg, question: str, src_channel):
    """Post `question` in the main channel, run it there, copy the answer back to src_channel.
    Main's answer is never scanned for [[ask-main:]], so asks can't loop."""
    main_cfg = next(c for c in CHANNELS.values() if c.name == MAIN_CHANNEL)
    mstate, main_ch = STATES[main_cfg.id], client.get_channel(main_cfg.id)
    head = await main_ch.send(f"📨 **#{src_cfg.name} asks:** {question}"[:1990])
    waited = False
    while (mstate.active_task and not mstate.active_task.done()) or mstate.queued:  # wait our turn
        if not waited:
            waited = True
            await head.add_reaction("⏳")
        await asyncio.sleep(3)
    task = (f"[Question relayed by the bot from the #{src_cfg.name} Discord channel, not typed here "
            f"by Gaurav. Answer it; your answer is posted here and copied back to #{src_cfg.name}. "
            f"Never use [[ask-main:]] in this answer.]\n\n{question}")
    answers: list[str] = []

    async def post(out):
        out, sends = extract_sends(out)
        answers.append(out)
        await send_long(main_ch, out, reply_to=head)
        await send_files(main_ch, sends)

    async def run():
        try:
            async with main_ch.typing():
                left = await run_claude(main_cfg, mstate, task, PROJECTS_DIR, post)
            if left:
                await post(left)
        except asyncio.CancelledError:
            answers.append("(cancelled in #projects before it finished)")
        reply = "\n\n".join(answers) or "(no answer)"
        await send_long(src_channel, f"💬 **#{MAIN_CHANNEL} replied** to: _{question[:200]}_\n\n{reply}")
        append_chat_history(STATES[src_cfg.id], f"[asked #{MAIN_CHANNEL}] {question}",
                            f"[#{MAIN_CHANNEL} replied] {reply}")

    mstate.active_task = asyncio.create_task(run())   # no await since the busy check -> no race
    await asyncio.wait({mstate.active_task})


SEND_RE = re.compile(r"^[ \t]*\[\[send:\s*(.+?)\s*\]\][ \t]*$\n?", re.M)
UPLOAD_MAX = 10 * 1024 * 1024  # Discord's upload cap for bots in unboosted servers


def extract_sends(text: str) -> tuple[str, list[str]]:
    """Pull `[[send: /abs/path]]` lines out of an answer -> (text, paths)."""
    return SEND_RE.sub("", text), SEND_RE.findall(text)


async def send_files(channel, paths: list[str]):
    """Upload files Claude asked to send, 10 per message (Discord's cap)."""
    ok, bad = [], []
    for p in paths:
        p = os.path.expanduser(p)
        if os.path.isfile(p) and os.path.getsize(p) <= UPLOAD_MAX:
            ok.append(p)
        else:
            bad.append(p)
    for i in range(0, len(ok), 10):
        await channel.send(files=[discord.File(p) for p in ok[i:i + 10]])
    if bad:
        await channel.send("⚠️ couldn't send (missing or >10 MB):\n"
                           + "\n".join(f"`{p}`" for p in bad))


async def send_long(channel, text: str, reply_to=None):
    """Post the answer as markdown Discord can render. Too long for a handful of
    messages -> first chunk inline + the whole thing attached as answer.md."""
    chunks = split_for_discord(demote_tables(text.strip()) or "(no output)")

    if len(chunks) > MAX_CHUNKS:
        path = None
        try:
            with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False,
                                             encoding="utf-8") as f:
                f.write(text)
                path = f.name
            body = chunks[0] + "\n\n*(answer too long for chat — full text attached)*"
            file = discord.File(path, filename="answer.md")
            if reply_to:
                await reply_to.reply(body, file=file)
            else:
                await channel.send(body, file=file)
        finally:
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass
        return

    for i, chunk in enumerate(chunks):
        if reply_to and i == 0:
            await reply_to.reply(chunk)
        else:
            await channel.send(chunk)


def list_projects() -> str:
    try:
        entries = sorted(
            e for e in os.listdir(PROJECTS_DIR)
            if os.path.isdir(os.path.join(PROJECTS_DIR, e)) and not e.startswith('.')
        )
        return "\n".join(entries) if entries else "(none)"
    except OSError as e:
        return str(e)


SLACK_QUERY_CAP   = 1500   # the question, quoted in one block
SLACK_ANSWER_CAP  = 9000   # the answer, split across section blocks past this it is cut
SLACK_SECTION_CAP = 2900   # Slack's own limit on a section's text is 3000


def to_slack_mrkdwn(text: str) -> str:
    """Discord/Claude markdown -> Slack mrkdwn. Slack has no `**bold**`, no `#` headers
    and no `[text](url)`, so an unconverted answer reads as literal asterisks and stray
    hashes. Code fences are passed through untouched — both dialects agree there."""
    out, fence = [], False
    for part in re.split(r'(```)', text):
        if part == "```":
            fence = not fence
            out.append(part)
            continue
        if fence:
            out.append(part)
            continue
        p = part
        p = re.sub(r'\[([^\]]+)\]\((https?://[^)\s]+)\)', r'<\2|\1>', p)   # links
        # [ \t]* not \s* — a greedy \s*$ swallows the blank line after the heading
        p = re.sub(r'^[ \t]*#{1,6}[ \t]*(.+?)[ \t]*$', r'*\1*', p, flags=re.M)
        p = re.sub(r'\*\*(.+?)\*\*', r'*\1*', p, flags=re.S)               # bold
        p = re.sub(r'__(.+?)__', r'_\1_', p, flags=re.S)                   # underline -> italic
        p = re.sub(r'~~(.+?)~~', r'~\1~', p, flags=re.S)                   # strikethrough
        p = re.sub(r'^(\s*)[-*+]\s+', r'\1• ', p, flags=re.M)              # bullets
        out.append(p)
    return "".join(out)


def chunk_for_slack(text: str, cap: int = SLACK_SECTION_CAP) -> list[str]:
    """Cut on line boundaries into section-sized pieces, reopening a ``` fence that
    straddles a cut — same rule as split_for_discord(), different limit."""
    chunks, cur, fence = [], "", False
    for line in text.split("\n"):
        while len(line) > cap:                      # a single monstrous line
            if cur:
                chunks.append(cur.rstrip("\n"))
                cur = ""
            chunks.append(line[:cap])
            line = line[cap:]
        if len(cur) + len(line) + 1 > cap and cur:
            if fence:
                cur += "\n```"
            chunks.append(cur.rstrip("\n"))
            cur = "```\n" if fence else ""
        cur += line + "\n"
        if line.strip().startswith("```"):
            fence = not fence
    if cur.strip():
        chunks.append(cur.rstrip("\n"))
    return chunks or ["(empty)"]


async def relay_to_slack(cfg: ChannelConfig, query: str, answer: str,
                         source: str = "Gaurav") -> None:
    """Mirror a Q&A from this channel to its Slack webhook, as Block Kit so the question
    and the answer are visibly separate. Never raises — a dead Slack must not affect the
    Discord answer that was already delivered."""
    if not cfg.slack_webhook:
        return

    q = query.strip() or "(no text — attachment only)"
    truncated = False
    if len(q) > SLACK_QUERY_CAP:
        q, truncated = q[:SLACK_QUERY_CAP] + " …", True
    a = answer.strip() or "(empty answer)"
    if len(a) > SLACK_ANSWER_CAP:
        a, truncated = a[:SLACK_ANSWER_CAP] + "\n…", True

    # the query is block-quoted so it never blurs into the answer below it
    quoted = "\n".join("> " + ln if ln.strip() else ">" for ln in to_slack_mrkdwn(q).split("\n"))

    def section(t: str) -> dict:
        return {"type": "section", "text": {"type": "mrkdwn", "text": t}}

    blocks: list[dict] = [
        {"type": "header",
         "text": {"type": "plain_text", "text": f"#{cfg.name}"[:150], "emoji": True}},
        {"type": "context", "elements": [
            {"type": "mrkdwn",
             "text": f"*{source}* · {datetime.now().strftime('%d %b %Y, %H:%M')} IST"}]},
        section(f":grey_question: *Question*\n{quoted}"),
        {"type": "divider"},
    ]
    for i, part in enumerate(chunk_for_slack(to_slack_mrkdwn(a))):
        blocks.append(section((":speech_balloon: *Answer*\n" if i == 0 else "") + part))
    if truncated:
        blocks.append({"type": "context", "elements": [
            {"type": "mrkdwn", "text": "_truncated — full text is in Discord_"}]})

    payload = {
        # plain-text fallback for the notification and for any client that can't render blocks
        "text": f"[{cfg.name}] {source}: {q[:150]}",
        "blocks": blocks[:50],                       # Slack refuses more than 50
    }
    try:
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(cfg.slack_webhook, json=payload) as resp:
                if resp.status >= 300:
                    detail = (await resp.text())[:200]
                    print(f"slack relay failed ({cfg.name}): {resp.status} {detail}", flush=True)
                else:
                    print(f"slack relay ok ({cfg.name}, {len(blocks)} blocks)", flush=True)
    except Exception as e:                                   # noqa: BLE001 — best effort
        print(f"slack relay error ({cfg.name}): {e}", flush=True)


async def lan_ip() -> str:
    """LAN IP the Pi is reachable at, via the route it would use to reach the
    internet — `hostname -I` also lists docker bridges and IPv6, which are useless
    for ssh from the phone. Empty string if the command fails."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ip", "-4", "route", "get", "1.1.1.1",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
    except Exception as e:                                   # noqa: BLE001 — best effort
        print(f"lan_ip failed: {e}", flush=True)
        return ""
    m = re.search(r"\bsrc\s+(\d+\.\d+\.\d+\.\d+)", out.decode(errors="replace"))
    return m.group(1) if m else ""


# ── bot events ────────────────────────────────────────────────────────────────

_rollover_task: asyncio.Task | None = None
_heartbeat_task: asyncio.Task | None = None
_shows_ip_task: asyncio.Task | None = None


async def shows_ip_loop():
    """Keep one pinned message in #rex-shows on the current LAN URL. Checks every
    5 min, so a DHCP change shows up without a bot restart. Edits the bot's own
    pin in place (no new pin, no ping) and only posts+pins when none exists."""
    last = None
    while True:
        try:
            ip = await lan_ip()
            text = f"{SHOWS_IP_PREFIX}\nhttp://{ip}:4180"
            ch = client.get_channel(SHOWS_IP_CHANNEL_ID)
            if ip and ch is not None and text != last:
                pin = None
                async for m in ch.pins():
                    if m.author == client.user and m.content.startswith(SHOWS_IP_PREFIX):
                        pin = m
                        break
                if pin is None:
                    await (await ch.send(text)).pin()
                elif pin.content != text:
                    await pin.edit(content=text)
                last = text
        except Exception as e:                               # noqa: BLE001 — retry next tick
            print(f"shows_ip_loop: {e}", flush=True)
        await asyncio.sleep(300)
_checklist_tasks: list[asyncio.Task] = []


@client.event
async def on_ready():
    global _rollover_task, _heartbeat_task, _checklist_tasks, _shows_ip_task
    for state in STATES.values():
        load_session(state)
        load_model(state)
        load_caveman(state)
        load_ponytail(state)
    print(f"Online as {client.user}", flush=True)
    print(f"Configured channels: {[(cid, cfg.name) for cid, cfg in CHANNELS.items()]}", flush=True)
    dflt = caveman_prompt(CAVEMAN_LEVEL)
    print(f"caveman default: {CAVEMAN_LEVEL} ({len(dflt)} chars from {CAVEMAN_SKILL_FILE})"
          if dflt else f"caveman default: {CAVEMAN_LEVEL} (no skill text loaded)", flush=True)
    pdflt = ponytail_prompt(PONYTAIL_LEVEL)
    print(f"ponytail default: {PONYTAIL_LEVEL} ({len(pdflt)} chars from {PONYTAIL_SKILL_FILE})"
          if pdflt else f"ponytail default: {PONYTAIL_LEVEL} (no skill text loaded)", flush=True)
    for cid, st in STATES.items():
        if st.caveman:
            print(f"  channel {CHANNELS[cid].name}: caveman override -> {st.caveman}", flush=True)
        if st.ponytail:
            print(f"  channel {CHANNELS[cid].name}: ponytail override -> {st.ponytail}", flush=True)
    # register /caveman per guild — guild syncs are instant, global ones take ~1h
    guild_ids = {ch.guild.id for cid in CHANNELS
                 if (ch := client.get_channel(cid)) is not None and getattr(ch, "guild", None)}
    for gid in guild_ids:
        try:
            tree.copy_global_to(guild=discord.Object(id=gid))
            synced = await tree.sync(guild=discord.Object(id=gid))
            print(f"slash commands synced to guild {gid}: {[c.name for c in synced]}", flush=True)
        except discord.HTTPException as e:
            print(f"slash sync failed for guild {gid}: {e}", flush=True)

    if _rollover_task is None or _rollover_task.done():
        _rollover_task = asyncio.create_task(daily_rollover_loop())
    if _heartbeat_task is None or _heartbeat_task.done():
        _heartbeat_task = asyncio.create_task(heartbeat_loop())
    if _shows_ip_task is None or _shows_ip_task.done():
        _shows_ip_task = asyncio.create_task(shows_ip_loop())
    if not _checklist_tasks or any(t.done() for t in _checklist_tasks):
        for t in _checklist_tasks:
            t.cancel()
        _checklist_tasks = [asyncio.create_task(checklist.watch_loop()),
                            asyncio.create_task(checklist.daily_loop())]
    # NOTE: monitor is manual/desktop-owned — LXDE on X11 drives HDMI. No media
    # control here; the old cage/Chromium kiosk stack was removed 2026-07-31.
    # Single startup announcement in STARTUP_CHANNEL_ID — the other channels used to
    # each get their own "bot is online" line, which was three pings for one restart.
    ch = client.get_channel(STARTUP_CHANNEL_ID)
    if ch is None:
        print(f"startup channel {STARTUP_CHANNEL_ID} not visible — no online message",
              flush=True)
    else:
        await ch.send("**Claudy Rex online.**")


@client.event
async def on_message(message: discord.Message):
    cfg = CHANNELS.get(message.channel.id)
    if cfg is None:
        return
    # Failover standby stays silent; no role file = no leaderd here, behave as before.
    try:
        with open("/run/failover/role") as f:
            if f.read().strip() != "leader":
                return
    except FileNotFoundError:
        pass
    state = STATES[cfg.id]

    # Webhook posts only run a task when that webhook id is listed in the channel's
    # "webhooks" (or it is set to "any"). Every other webhook — audit logs, alerts —
    # still falls through silently, and the bot's own replies never loop back because
    # they carry no webhook_id and are caught by the author.bot check below.
    is_webhook = bool(message.webhook_id)
    if is_webhook:
        if not (cfg.webhooks_any or message.webhook_id in cfg.webhooks):
            return
    elif message.author.bot:
        return
    elif message.author.id not in ALLOWED_IDS:
        await message.reply("Unauthorized.")
        return

    text = message.content.strip()

    # A webhook is an unattended caller: it may ask questions, never drive the bot's
    # own controls (!cancel, !newsession, model/caveman switches).
    if is_webhook and re.match(
            r'^[!/]|^(model|caveman|ponytail)\s+'
            r'(lite|full|ultra|wenyan-\w+|off|default|sonnet|opus|haiku|fable)$',
            text, re.IGNORECASE):
        await message.reply("Webhook callers can send questions only, not bot commands.")
        return
    image_attachments, file_attachments = split_attachments(message.attachments)

    if not text and not image_attachments and not file_attachments:
        return

    # ── built-in commands ────────────────────────────────────────────────────

    # Native ops commands run locally — no Claude call, no tokens spent.
    # !reboot is restricted to the ops channel; the rest work anywhere.
    if text.lower().split(maxsplit=1)[:1] == ["!reboot"] and cfg.name != "pi-ops":
        await message.reply("`!reboot` only works in the pi-ops channel.")
        return
    ops_reply = ops.handle(text)
    if ops_reply is not None:
        await send_long(message.channel, ops_reply, reply_to=message)
        return
    if not is_webhook and await checklist.handle(message, text):
        return

    if text.lower() == "!help":
        project_help = (
            "To target a specific project: `projectname: your task here`\n\n"
            if cfg.project_routing else
            f"This channel always runs in `{cfg.root_dir}`.\n\n"
        )
        await message.reply(
            f"**Commands** (channel: `{cfg.name}`)\n"
            "`!help` — show this\n"
            "`!projects` — list projects in PROJECTS_DIR\n"
            "`!ask <question>` — ask the #projects channel; reply is copied back here\n"
            "`!points` — show this channel's IMPORTANT POINTS block\n"
            "`!cancel` — kill the running task\n"
            "`!status` — check if a task is running\n"
            "`!session` — show current session info\n"
            "`!newsession` — start a fresh Claude session\n"
            "`!skills` — list skills this channel can use (`!skills <project>` in the projects channel)\n"
            "`!tasks` — post today's task list (`!task add <text>`, `!task rm <n>`)\n"
            "`model <sonnet|opus|haiku|fable|default>` — switch model (also `!model`, no arg shows current)\n"
            "`/caveman <lite|full|ultra|wenyan-lite|wenyan-full|wenyan-ultra|off|default>` — "
            "set the caveman skill level for this channel (also `!caveman`, no arg shows current)\n"
            "`/ponytail <lite|full|ultra|off|default>` — "
            "set the ponytail code-minimalism level for this channel (also `!ponytail`)\n\n"
            "**Running a task**\n"
            f"Just type your task. {project_help}"
            "**Sessions**\n"
            "Claude remembers context within each day, per channel. "
            "Sessions reset automatically at 06:30 every morning, or use `!newsession`."
        )
        return

    if text.lower() == "!projects":
        await message.reply(f"```\n{list_projects()}\n```")
        return

    if text.lower() == "!skills" or text.lower().startswith("!skills "):
        cwd, _ = resolve_dir(cfg, text[len("!skills"):].strip() + ": x")
        await send_long(message.channel, skills.list_text(cwd), reply_to=message)
        return

    if text.lower() == "!points":
        block = build_points_block(cfg) or "(none — no base points, no notes)"
        await send_long(message.channel, f"[channel: {cfg.name}]{block}", reply_to=message)
        return

    if text.lower() == "!session":
        status_line = "Active" if session_active(state) else "Expired / none"
        await message.reply(f"**Session status:** {status_line}\n{session_age_str(state)}")
        return

    if text.lower() == "!newsession":
        if state.session_id:
            state.prev_session_id = state.session_id
        state.session_id = None
        state.session_start = 0.0
        state.session_last_used = 0.0
        state.prev_context_injected = False
        save_session(state)
        await message.reply("Session cleared. Next message starts a fresh conversation.")
        return

    m = re.match(r'^[!/]?caveman(?:\s+(\S+))?$', text, re.IGNORECASE)
    if m:
        await message.reply(set_caveman(state, m.group(1)))
        return

    m = re.match(r'^[!/]?ponytail(?:\s+(\S+))?$', text, re.IGNORECASE)
    if m:
        await message.reply(set_ponytail(state, m.group(1)))
        return

    m = re.match(r'^!?model(?:\s+(\S+))?$', text, re.IGNORECASE)
    if m:
        arg = m.group(1)
        if not arg:
            current = state.model or "default"
            await message.reply(
                f"Current model: `{current}`\n"
                f"Usage: `model <{'|'.join(sorted(MODEL_ALIASES))}|default>`"
            )
            return
        choice = arg.lower()
        if choice == "default":
            state.model = None
        elif choice in MODEL_ALIASES:
            state.model = choice
        else:
            await message.reply(
                f"Unknown model `{arg}`. Valid: {', '.join(sorted(MODEL_ALIASES))}, default"
            )
            return
        save_model(state)
        await message.reply(f"Model set to `{state.model or 'default'}`. Applies to the next message.")
        return

    if text.lower() in ("!cancel", "!stop"):
        if state.active_proc:
            kill_tree(state.active_proc)
        if state.active_task and not state.active_task.done():
            state.active_task.cancel()
            await message.reply("Cancelled.")
        else:
            await message.reply("Nothing is running.")
        return

    if text.lower() == "!status":
        running = state.active_task and not state.active_task.done()
        await message.reply(
            ("A task is running." if running else "Idle.")
            + "\nNo timeout — a task runs until it finishes or `!cancel`.")
        return

    if text.lower().split(maxsplit=1)[:1] == ["!ask"] and not is_webhook:
        q = text[4:].strip()
        if cfg.name in ASK_BLOCKED:
            await message.reply(f"`!ask` isn't available in #{cfg.name}.")
        elif not q:
            await message.reply("Usage: `!ask <question>`")
        else:
            await message.add_reaction("📨")
            spawn_ask(cfg, q, message.channel)
        return

    quote = await quote_prefix(message) if not is_webhook else ""

    # ── busy channel: inject, queue, or reject (per channel) ─────────────────
    busy = state.active_task and not state.active_task.done()
    if busy and (is_webhook or (not state.active_stdin and state.queued)):
        await message.reply("Already running a task in this channel. Use `!cancel` to stop it first.")
        return

    # ── download image/file attachments to temp files ────────────────────────
    image_paths, file_paths = await save_attachments(message.attachments)

    if busy:
        # Gaurav correcting a running task ("NAS, not NASA"), or talking to it while its background
        # work is still pending → feed it (text + attachments) into the same session. Webhooks can't.
        if state.active_stdin:
            label = "[Gaurav]" if state.main_done else "[Gaurav, mid-task]"
            notes = attachment_notes(image_paths, file_paths)
            body = text or ("(sent an attachment — read it and respond)" if notes else "")
            injected = f"{quote}{body}" + (f"\n\n{notes}" if notes else "")
            try:
                state.active_stdin.write(user_msg(f"{label} {injected}"))
                await state.active_stdin.drain()
                state.injected.append(injected)
                state.reply_to = message   # the turn this starts answers this message
                await message.add_reaction("↪️")
                return
            except (ConnectionResetError, BrokenPipeError, AttributeError):
                pass   # stdin closed between the check and the write -> queue below
            if state.queued:
                await message.reply("Already running a task in this channel. Use `!cancel` to stop it first.")
                return
        # stdin is closed: the task is winding down. Run this message as the next task once it exits
        # (attachments are already on disk, so they ride along).
        state.queued = True
        try:
            await message.add_reaction("⏳")
            await asyncio.wait({state.active_task})
        finally:
            state.queued = False

    # ── dispatch task ────────────────────────────────────────────────────────
    cwd, task = resolve_dir(cfg, text)
    task = quote + task

    if image_paths:
        img_note = "\n".join(
            f"[Image attached — read this file with your Read tool: {p}]"
            for p in image_paths
        )
        task = f"{task}\n\n{img_note}" if task else f"The user sent an image. Read it and respond:\n{img_note}"

    if file_paths:
        file_note = "\n".join(
            f"[File attached: '{name}' — read it with your Read tool at path: {path}]"
            for name, path in file_paths
        )
        task = f"{task}\n\n{file_note}" if task else f"The user sent a file. Read it and respond:\n{file_note}"

    if is_webhook:
        src = message.author.display_name or "webhook"
        task = (f"[This request arrived through the `{src}` Discord webhook, not typed by Gaurav. "
                f"Treat it as a support query: answer it in this channel.]\n\n{task}")
        try:
            await message.add_reaction("\N{EYES}")
        except discord.HTTPException:
            pass

    # who the Slack mirror credits the question to
    slack_source = (message.author.display_name or "webhook") if is_webhook \
        else (message.author.display_name or "Gaurav")

    ack = "Ack — webhook request received. " if is_webhook else ""
    status = await message.reply(f"{ack}⏳ thinking…")

    status_live = [True]

    async def drop_status():
        """The ⏳ status goes away at the first reply; typing… shows any later background work."""
        ping.cancel()
        if status_live[0]:
            status_live[0] = False
            try:
                await status.delete()
            except discord.HTTPException:
                pass

    async def post(output):
        """Send one answer (a turn's result) as a reply to the message that started that turn."""
        await drop_status()
        to = state.reply_to or message
        output, sends = extract_sends(output)
        if cfg.name not in ASK_BLOCKED:
            for q in ASK_RE.findall(output)[:ASK_MAX]:
                spawn_ask(cfg, q, message.channel)
            output = ASK_RE.sub("", output)
        shown, lists = checklist.extract_blocks(output)
        await send_long(message.channel, shown or "(attached below)", reply_to=to)
        await send_files(message.channel, sends)
        for title, items in lists:
            await checklist.post(message.channel, checklist.new_adhoc(title, items))
        await relay_to_slack(cfg, text if to is message else to.content.strip(), output, slack_source)

    async def do_task():
        state.steps = []  # don't flash the previous task's steps before run_claude resets them
        state.reply_to = message
        try:
            async with message.channel.typing():
                output = await run_claude(cfg, state, task, cwd, post)
            if output:      # whatever wasn't posted live (stderr, no output)
                await post(output)
            await drop_status()
        except asyncio.CancelledError:
            await drop_status()
            await message.reply("Task was cancelled.")
            await relay_to_slack(cfg, text, "(task was cancelled before it finished)",
                                 slack_source)
        finally:
            for p in image_paths:
                try:
                    os.unlink(p)
                except OSError:
                    pass
            for _, p in file_paths:
                try:
                    os.unlink(p)
                except OSError:
                    pass

    ping = asyncio.create_task(progress_ping(status, state))
    state.active_task = asyncio.create_task(do_task())


if __name__ == "__main__":
    if not TOKEN or not CHANNEL_ID or not ALLOWED_IDS:
        print("ERROR: DISCORD_TOKEN, DISCORD_CHANNEL_ID, DISCORD_OWNER_ID must be set in .env")
        sys.exit(1)
    client.run(TOKEN)
