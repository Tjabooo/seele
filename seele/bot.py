"""Route Discord messages to Claude Code or Codex and handle slash commands."""
from __future__ import annotations

import asyncio
import base64
import functools
import io
import json
import logging
import os
import posixpath
import shlex
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import discord
from discord import app_commands

from . import agents, claude, codex, config, credit, lights, net, usage
from .hosts import Host, HostError
from .config import (SPEAKER_NOTE, Config, Conversation, State, apply_effort, default_effort, effort_in,
                     set_default_effort,
                     tag_prompt)
from .agents import SEND_ERRORS
from .text import code_safe, duration, short_path, split_message, thread_name

log = logging.getLogger("seele")
HOME = str(Path.home())
MODEL_HINTS = ["default", "claude-opus-5-5", "opus", "sonnet", "haiku", "fable"]
AUTORESUME_PROMPT = ("The usage limit has reset (SEELE auto-resume). Continue: resume every agent the "
                     "limit stopped (SendMessage), then carry on.")
RESUME_DELAY = 300  # seconds after the limit resets before the auto-resume prompt goes in
RESUME_LISTED = 25  # stopped agents named in one auto-resume prompt
# After a network outage or API server errors: check the API every API_EVERY seconds; after two good
# checks in a row wait API_SETTLE more, then resume. A resume that fails the same way again (within
# RETRY_WINDOW) waits RETRY_BACKOFF[n] on top, the last step repeating for as long as autoresume is on.
API_EVERY = 30.0
API_SETTLE = 30.0
RETRY_BACKOFF = (60, 120, 300, 600)
RETRY_WINDOW = 900
WAITS_FOR_API = ("network", "server")
DOWN_TEXT = {"network": "network down", "server": "API server errors"}
POLL_EVERY = 3.0  # seconds between looks at the requests spool and scheduled resumes
OFF = ("", "off", "none", "no", "0")


class RequestError(Exception):
    """A `seele conv` / `seele prompt` request that can't be applied (the reason goes back to the CLI)."""


@dataclass
class Pending:
    """A prompt waiting for the conversation's current job to end."""
    prompt: str
    human: bool = True
    new_session: bool = False
    effort: str = ""  # forced by [person_effort] for whoever sent it


@dataclass
class Job:
    channel: discord.abc.Messageable
    prompt: str
    key: int = 0
    started: float = field(default_factory=time.monotonic)
    run: claude.Run | None = None
    tools: int = 0
    log: list[str] = field(default_factory=list)
    status: discord.Message | None = None
    view: discord.ui.View | None = None
    meta: str = ""
    utilization: float | None = None
    dirty: bool = True
    results: int = 0  # replies posted so far (one per turn)
    last_result: claude.Event | None = None
    limit_reset: float | None = None  # when a rejected rate limit lifts (epoch seconds)
    tracker: agents.Tracker | None = None
    resume_failed: bool = False
    account: str = ""
    effort: str = ""  # forced by [person_effort]; overrides every chat/account/default effort
    api: bool = False  # the account pays from API credit: count what the run costs
    meter: credit.Meter = field(default_factory=credit.Meter)
    cost: float = 0.0  # API spend of this run
    billed: bool = False  # counted as a run in the account's spend
    codex: bool = False  # a Codex chat (codex.Run), not Claude Code


class StopView(discord.ui.View):
    def __init__(self, bot: "Seele", key: int):
        super().__init__(timeout=None)
        self.bot, self.key = bot, key

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.danger, emoji="⏹")
    async def stop_button(self, interaction: discord.Interaction, _button):
        if not self.bot.is_owner_id(interaction.user.id):
            return await interaction.response.send_message("Not yours.", ephemeral=True)
        stopped = self.bot.stop(self.key)
        await interaction.response.send_message("Stopping." if stopped else "Nothing is running.",
                                                ephemeral=True)


class RetryView(discord.ui.View):
    """Shown when an account hits its limit: rerun the prompt on another account."""

    def __init__(self, bot: "Seele", key: int, channel, accounts: list[str]):
        super().__init__(timeout=6 * 3600)
        for name in accounts:
            button = discord.ui.Button(label=f"Retry on {name}", style=discord.ButtonStyle.primary)
            button.callback = self._make(bot, key, channel, name)
            self.add_item(button)

    @staticmethod
    def _make(bot, key, channel, name):
        async def callback(interaction: discord.Interaction):
            if not bot.is_owner_id(interaction.user.id):
                return await interaction.response.send_message("Not yours.", ephemeral=True)
            conv = bot.state.get(key)
            conv.account = name
            bot.state.save()
            await interaction.response.send_message(f"Switched this conversation to **{name}**, retrying.")
            bot.enqueue(key, channel, conv.last_prompt or "Continue.", human=True,
                        effort=bot.last_effort.get(key, ""))
        return callback


class SessionSelect(discord.ui.Select):
    def __init__(self, bot: "Seele", key: int, sessions):
        self.bot, self.key = bot, key
        options = [discord.SelectOption(label=(title or sid)[:100], value=sid,
                                        description=f"{time.strftime('%b %d %H:%M', time.localtime(mtime))} · {sid[:8]}")
                   for sid, title, mtime in sessions[:25]]
        super().__init__(placeholder="Pick a session to continue", options=options)

    async def callback(self, interaction: discord.Interaction):
        conv = self.bot.state.get(self.key)
        conv.session_id = self.values[0]
        self.bot.state.save()
        await interaction.response.edit_message(
            content=f"Next message continues session `{self.values[0]}`.", view=None)


def hm(at: float) -> str:
    return time.strftime("%H:%M", time.localtime(at))


def outage_text(kinds, since: float = 0.0, back: float = 0.0) -> str:
    """"the network outage 04:02–04:32" or "API server errors 04:05–04:07" ("" for a limit only)."""
    span = f" {hm(since)}–{hm(back)}" if since and back else ""
    if "network" in kinds:
        return "the network outage" + span
    if "server" in kinds:
        return "API server errors" + span
    return ""


def cause_text(kinds, outage: str = "") -> str:
    """What stopped the work: "the limit", the outage, or both."""
    limit = "limit" in kinds or not outage
    return " and ".join(filter(None, ["the limit" if limit else "", outage]))


def stopped_agents_note(stopped: list[dict], kinds=(), outage: str = "") -> str:
    """The list of stopped agents that goes with an auto-resume prompt."""
    lines = [f"Agents {cause_text(kinds, outage)} stopped (SendMessage to each agent id):"]
    for agent in stopped[:RESUME_LISTED]:
        kind = f" ({agent['type']})" if agent.get("type") else ""
        lines.append(f"- `{agent.get('id')}`: {agents.clip(agent.get('description') or 'agent', 120)}{kind}")
    if len(stopped) > RESUME_LISTED:
        lines.append(f"- ...and {len(stopped) - RESUME_LISTED} more")
    return "\n".join(lines)


def resume_prompt(stopped: list[dict], kinds=(), outage: str = "") -> str:
    if not outage:
        head = AUTORESUME_PROMPT
    else:
        limit = "limit" in kinds
        head = (("The usage limit has reset and the API" if limit else "The API") + f" answers again after {outage} "
                f"(SEELE auto-resume). Continue: resume every agent {'they' if limit else 'it'} stopped "
                "(SendMessage), then carry on.")
    return head + ("\n\n" + stopped_agents_note(stopped, kinds, outage) if stopped else "")


def clear_resume(conv: Conversation, everything: bool = False):
    """Drop a pending auto-resume and its list of stopped agents. `everything` also forgets the
    retry count and what the last resume sent (/stop, autoresume off, a human prompt taking over)."""
    conv.resume_at, conv.resume_guessed, conv.resume_agents, conv.resume_kinds = 0, False, [], []
    if everything:
        conv.resume_since, conv.resume_tries, conv.resume_last, conv.resume_sent = 0.0, 0, 0.0, []


def resume_pending(conv: Conversation) -> bool:
    return bool(conv.resume_at or conv.resume_agents or conv.resume_kinds)


def waits_for_api(conv: Conversation) -> bool:
    return any(k in WAITS_FOR_API for k in conv.resume_kinds)


def remember_stopped(conv: Conversation, card: agents.Card, cause: str) -> bool:
    """Put an agent on the next auto-resume's list (once). True if it was new."""
    if any(a.get("id") == card.task_id for a in conv.resume_agents):
        return False
    conv.resume_agents.append({"id": card.task_id, "description": card.description,
                               "type": card.subagent_type, "cause": cause})
    return True


def merged(*lists: list[dict]) -> list[dict]:
    out, seen = [], set()
    for agent in (a for items in lists for a in items):
        if agent.get("id") not in seen:
            seen.add(agent.get("id"))
            out.append(agent)
    return out


def split_pending(pending: list[Pending]) -> tuple[list[Pending], list[Pending]]:
    """(run now, keep queued): the waiting prompts that share the first one's forced effort run together,
    so one person's forced effort never leaks into someone else's prompt."""
    if not pending:
        return [], []
    level = pending[0].effort
    return [p for p in pending if p.effort == level], [p for p in pending if p.effort != level]


def outcome_light(job: Job | None, conv: Conversation, crashed: bool = False) -> str:
    """🟢 when the prompt's last turn went through; 🔴 when it failed, was stopped, never ran or waits
    for an auto-resume."""
    result = job.last_result if job else None
    if crashed or result is None or result.is_error or result.data.get("subtype") == "stopped":
        return lights.HALTED
    return lights.HALTED if resume_pending(conv) else lights.DONE


def when_text(at: float, now: float | None = None) -> str:
    """A Discord timestamp: every reader sees it in their own local time."""
    now = time.time() if now is None else now
    style = "f" if at - now > 20 * 3600 else "t"
    return f"<t:{int(at)}:{style}> (<t:{int(at)}:R>)"


class Seele(discord.Client):
    def __init__(self, cfg: Config, state: State, message_content: bool = True):
        intents = discord.Intents.default()
        intents.message_content = message_content
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions(everyone=False, roles=False))
        self.cfg, self.state = cfg, state
        self.tree = app_commands.CommandTree(self)
        self.jobs: dict[int, Job] = {}
        self.queue: dict[int, list[Pending]] = {}
        self.last_effort: dict[int, str] = {}  # forced effort of each chat's last run (for Retry)
        self.slots = asyncio.Semaphore(int(os.environ.get("SEELE_MAX_PARALLEL", "3")))
        self.owners: set[int] = set(cfg.owners)
        self.tasks: set[asyncio.Task] = set()
        self.board = agents.Board(state, self.channel_by_id)
        self.requests_dir = config.REQUESTS_DIR
        self.net = net.ApiWatch(settle=API_SETTLE)  # is the API back after an outage?
        self.api_every = API_EVERY
        self.backoff = RETRY_BACKOFF
        self.lights = lights.Lights()  # 🟠/🟢/🔴 in front of thread names
        self._codex_models: dict[str, tuple[float, list]] = {}  # host name -> (when, models)
        self._codex_refreshing: set[str] = set()
        register_commands(self)

    # ---------- setup ----------
    async def setup_hook(self):
        for gid in self.cfg.guilds:
            guild = discord.Object(id=gid)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        await self.tree.sync()
        self.spawn(self.poll_forever())
        self.spawn(self.watch_api_forever())
        for cid in self.cfg.codex.channels:  # warm the /model list for the Codex channels' machines
            if self.state.has(cid):
                self.cached_codex_models(self.host_of(self.state.get(cid)))

    async def on_ready(self):
        if not self.owners:
            info = await self.application_info()
            if info.team:
                self.owners = {m.id for m in info.team.members}
            elif info.owner:
                self.owners = {info.owner.id}
        log.info("connected as %s; owners %s", self.user, sorted(self.owners))
        await self.greet()
        self.spawn(self.relight())
        try:
            await self.board.orphans()
        except Exception:
            log.exception("could not tidy up old agent cards")

    async def greet(self):
        """DM each owner once, so the DM channel exists. Retried until it works (needs a mutual
        server or the app added to the owner's account)."""
        flags = self.state.get(0)  # key 0 holds bot-wide flags; last_prompt lists greeted owners
        done = set(flags.last_prompt.split()) if flags.last_prompt else set()
        for uid in self.owners - {int(x) for x in done if x.isdigit()}:
            try:
                user = await self.fetch_user(uid)
                await user.send("**SEELE online.** Message me here to prompt Claude Code on this machine. "
                                "`/usage`, `/effort`, `/cd`, `/new`, `/status` and friends work here too.")
                done.add(str(uid))
            except discord.HTTPException as e:
                log.warning("could not DM owner %s yet: %s", uid, e)
        flags.last_prompt = " ".join(sorted(done))
        self.state.save()

    def mark(self, key: int, channel, light: str):
        """Show how this thread's latest prompt is doing in front of its name."""
        if not self.lights.set(channel, light):
            return
        conv = self.state.get(key)
        if conv.light != light:
            conv.light = light
            self.state.save()

    async def relight(self):
        """After a restart: threads still marked working lost their prompt with the old process."""
        for key, conv in list(self.state.convs.items()):
            if conv.light == lights.BUSY and key.isdigit() and int(key) not in self.jobs:
                channel = await self.channel_by_id(int(key))
                if channel is None:
                    conv.light = ""
                    self.state.save()
                elif int(key) not in self.jobs:
                    self.mark(int(key), channel, lights.HALTED)

    async def on_interaction(self, interaction: discord.Interaction):
        if self.is_owner_id(interaction.user.id):
            await self.greet()

    async def on_guild_join(self, _guild: discord.Guild):
        await self.greet()

    def is_owner_id(self, uid: int) -> bool:
        return uid in self.owners

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def channel_by_id(self, cid: int):
        channel = self.get_channel(cid)
        if channel is not None:
            return channel
        try:
            return await self.fetch_channel(cid)
        except (discord.HTTPException, discord.InvalidData):
            return None

    # ---------- messages ----------
    async def on_message(self, msg: discord.Message):
        if msg.author.bot or not self.is_owner_id(msg.author.id):
            return
        channel = msg.channel
        # Typing @SEELE often picks the bot's own role (same name) instead of the bot user: count both.
        role = msg.guild.self_role if msg.guild else None
        mentioned = self.user in msg.mentions or (role is not None and role in msg.role_mentions)
        content = msg.content
        if self.user:
            content = content.replace(f"<@{self.user.id}>", "").replace(f"<@!{self.user.id}>", "")
        if role is not None:
            content = content.replace(f"<@&{role.id}>", "")
        content = content.strip()

        if not content and not msg.attachments:
            return
        if isinstance(channel, discord.DMChannel):
            key = channel.id
        elif isinstance(channel, discord.Thread):
            parent = self.state.convs.get(str(channel.parent_id))
            if not (self.is_codex(channel) or self.state.has(channel.id) or mentioned or (parent and parent.listen)):
                return
            if not self.state.has(channel.id):
                self.state.convs[str(channel.id)] = parent.inherit() if parent else Conversation()
            key = channel.id
        else:
            conv = self.state.convs.get(str(channel.id))
            if not (mentioned or (conv and conv.listen and not self.is_codex(channel))):
                return
            try:  # every new prompt in a channel gets its own thread (= its own session)
                agent = "Codex" if self.is_codex(channel) else "Claude"
                thread = await msg.create_thread(name=lights.named(lights.BUSY, thread_name(content or agent)),
                                                 auto_archive_duration=1440)
                self.state.convs[str(thread.id)] = conv.inherit() if conv else Conversation()
                channel, key = thread, thread.id
            except discord.HTTPException:
                await channel.send("⚠️ Couldn't create a chat thread. Check SEELE's thread permissions and try again.")
                return

        prompt = await self.with_attachments(msg, content, key)
        if not prompt.strip():
            return
        name = self.cfg.name_for(msg.author.id, msg.author.display_name)
        where = await self.deliver(key, channel, tag_prompt(name, prompt), effort=self.cfg.effort_for(msg.author.id))
        if where != "started":
            await msg.add_reaction("📨" if where == "live" else "📥")

    async def with_attachments(self, msg: discord.Message, prompt: str, key: int = 0) -> str:
        if not msg.attachments:
            return prompt
        folder = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "seele" / "attachments"
        folder.mkdir(parents=True, exist_ok=True)
        host = self.cfg.host(self.state.get(key).host) if key else self.cfg.host()
        lines, problem = [], ""
        for att in msg.attachments:
            name = f"{att.id}-{Path(att.filename).name}"  # att.id: Discord names every paste image.png
            path = folder / name
            await att.save(path)
            where = str(path)
            if not host.local and not problem:
                try:  # Claude runs on another machine: the file goes there too (waking it if needed)
                    await host.ensure_up()
                    where = posixpath.join(host.path("~/.cache/seele/attachments"), name)
                    await host.put(path.read_bytes(), where)
                except (HostError, OSError) as e:
                    problem, where = str(e), str(path)
            lines.append(f"- {where} ({att.content_type or 'file'}, {att.size // 1024} KB)")
        note = f" (couldn't copy them to {host.name}: {problem}; these paths are on the bot's machine)" if problem else ""
        return ((prompt or "See the attached files.") + f"\n\nAttached files (saved on this machine){note}:\n"
                + "\n".join(lines))

    async def deliver(self, key: int, channel, prompt: str, human: bool = True, effort: str = "") -> str:
        """A message for a conversation: start a job, write it into the running process
        ("live"), or queue it for when the job ends. Returns which one happened. A forced `effort`
        only goes live into a run with the same forced effort; otherwise it waits for its own run."""
        job = self.jobs.get(key)
        if job is None:
            self.submit(key, channel, prompt, human=human, effort=effort)
            return "started"
        if job.effort == effort and job.run and await job.run.send(prompt):
            job.log.append("📨 " + " ".join(prompt.split())[:140])
            job.dirty = True
            return "live"
        self.queue.setdefault(key, []).append(Pending(prompt, human, effort=effort))
        return "queued"

    def enqueue(self, key: int, channel, prompt: str, *, human: bool = False, new_session: bool = False,
                effort: str = "") -> str:
        """Run a prompt once the conversation's current job (if any) has ended."""
        if key in self.jobs:
            self.queue.setdefault(key, []).append(Pending(prompt, human, new_session, effort))
            return "queued"
        self.submit(key, channel, prompt, human=human, new_session=new_session, effort=effort)
        return "started"

    def submit(self, key: int, channel, prompt: str, *, human: bool = True, new_session: bool = False,
               effort: str = ""):
        self.jobs[key] = Job(channel, prompt, key=key, effort=effort)  # placeholder: marks the chat busy right away
        self.spawn(self.run_job(key, channel, prompt, human=human, new_session=new_session, effort=effort))

    def stop(self, key: int) -> bool:
        self.queue.pop(key, None)
        conv = self.state.convs.get(str(key))
        if conv and (resume_pending(conv) or conv.resume_tries or conv.resume_sent):
            clear_resume(conv, everything=True)
            self.state.save()
        job = self.jobs.get(key)
        if job and job.run:
            job.run.stop()
            return True
        return False

    # ---------- running agents ----------
    def host_of(self, conv: Conversation) -> Host:
        return self.cfg.host(conv.host)

    def is_codex(self, channel) -> bool:
        return (getattr(channel, "id", None) in self.cfg.codex.channels
                or getattr(channel, "parent_id", None) in self.cfg.codex.channels)

    def codex_settings(self, conv: Conversation) -> tuple[str, str]:
        return conv.model or self.cfg.codex.model, conv.effort or self.cfg.codex.effort

    def codex_sandbox(self, conv: Conversation) -> str:
        return conv.mode if conv.mode in codex.SANDBOXES else self.cfg.codex.sandbox

    async def codex_models(self, host: Host) -> list:
        """[[slug, [efforts], default], ...] the Codex CLI on `host` offers (cached 10 min); [] if unknown."""
        at, models = self._codex_models.get(host.name, (0.0, []))
        if time.monotonic() - at > 600 or not models:
            try:
                models = await host.op("codex_models", timeout=10) or []
            except (HostError, OSError):
                models = models or []
            self._codex_models[host.name] = (time.monotonic(), models)
        return models

    def cached_codex_models(self, host: Host) -> list:
        """What's known right now (autocomplete has 3 s, an SSH look-up from Windows can take longer);
        a stale or missing entry is refreshed in the background for the next keystroke."""
        at, models = self._codex_models.get(host.name, (0.0, []))
        if time.monotonic() - at > 600 or not models:
            if host.name not in self._codex_refreshing:
                self._codex_refreshing.add(host.name)

                async def refresh():
                    try:
                        await self.codex_models(host)
                    finally:
                        self._codex_refreshing.discard(host.name)
                self.spawn(refresh())
        return models

    def settings_for(self, conv: Conversation):
        """(cwd, account, model, effort, mode); cwd is a path on the conversation's host."""
        host = self.host_of(conv)
        cwd = host.path(conv.cwd or host.default_cwd)
        account = self.cfg.account_for(cwd, conv.account or None, host)
        model = conv.model or self.cfg.model
        effort = conv.effort or account.effort or self.cfg.effort
        mode = conv.mode or self.cfg.permission_mode
        return cwd, account, model, effort, mode

    def child_env(self, account) -> dict[str, str]:
        return config.account_env(self.cfg, account)

    async def guard_active(self, host: Host | None = None) -> bool:
        """Is the guard process (a game, say) running on the host?"""
        if not self.cfg.guard_process:
            return False
        host = host or self.cfg.host()
        try:
            return bool(await host.op("pgrep", self.cfg.guard_process, timeout=10))
        except (HostError, OSError):
            return False

    def settings_path(self, host: Host) -> str:
        return str(self.cfg.settings_file) if host.local else host.path("~/.claude/settings.json")

    async def saved_effort(self, host: Host) -> str:
        """Claude Code's default effort on the host (its settings.json)."""
        if host.local:
            return default_effort(self.cfg.settings_file)
        try:
            return effort_in(json.loads(await host.op("read", self.settings_path(host), timeout=10) or "{}"))
        except (HostError, OSError, ValueError):
            return ""

    async def save_effort(self, host: Host, level: str) -> list[str]:
        if host.local:
            return set_default_effort(self.cfg.settings_file, level)
        await host.ensure_up()
        path = self.settings_path(host)
        real = await host.op("realpath", path)  # the file may be a symlink into a synced folder
        data = json.loads(await host.op("read", real) or "{}")
        changed = apply_effort(data, level)
        await host.put((json.dumps(data, indent=2) + "\n").encode(), real + ".seele-tmp")
        await host.op("rename", real + ".seele-tmp", real)
        return changed

    def usage_host(self, account) -> Host:
        """Where an account's login is read for /usage: its `usage_host`, else here if it's logged in
        here, else the default host."""
        if account.usage_host:
            return self.cfg.host(account.usage_host)
        local = self.cfg.hosts.get(self.cfg.local_host) if self.cfg.hosts else None
        if local and (account.config_dir / ".credentials.json").exists():
            return local
        return self.cfg.host()

    def not_a_model(self, name: str) -> str:
        """Why NAME can't be a model ("" if it can): an account name typed into /model ran every later
        prompt with --model claude2, which Claude Code rejects."""
        name = name.strip()
        if not name:
            return "Give a model id or alias, or default."
        if name in [a.name for a in self.cfg.accounts]:
            return f"`{name}` is an account, not a model: use /account {name} (model stays as it is)."
        return ""

    async def account_token(self, account) -> str | None:
        host = self.usage_host(account)
        if host.local:
            return usage.read_token(account.config_dir)
        if not await host.reachable():
            return None
        try:
            await host.fill_home()
            text = await host.op("read", posixpath.join(account.config_dir_on(host), ".credentials.json"))
        except (HostError, OSError):
            return None
        return usage.token_from_text(text)

    async def usage_text(self, account) -> str:
        if account.api:
            return credit.usage_text(account.budget, self.api_spent(account),
                                     int((self.state.spend.get(account.name) or {}).get("runs") or 0))
        host = self.usage_host(account)
        token = await self.account_token(account)
        if host.local:
            return await usage.for_account(self.cfg.claude_bin, account.config_dir, self.child_env(account), token=token)
        if not token and not await host.reachable():
            return f"{host.name} is asleep or off, so its login can't be read."

        async def cli():
            env, unset = config.host_env(self.cfg, account, host)
            argv, lenv, lcwd = host.command([host.claude_bin or self.cfg.claude_bin, "-p", "/usage"],
                                            cwd=host.path("~"), env=env, unset=unset)
            proc = await asyncio.create_subprocess_exec(*argv, env=lenv, cwd=lcwd, stdin=asyncio.subprocess.DEVNULL,
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), 90)
            except (TimeoutError, asyncio.TimeoutError):
                proc.kill()
                raise
            return out.decode(errors="replace").replace("SEELE_PID", "").strip()
        return await usage.for_account(self.cfg.claude_bin, account.config_dir, {}, token=token, cli=cli)

    def codex_usage_hosts(self, channel) -> list[Host]:
        ids = sorted(self.cfg.codex.channels)
        if self.is_codex(channel):
            key = channel.id
            if not self.state.has(key):
                key = getattr(channel, "parent_id", None) or key
            ids = [key]
        hosts = {}
        for key in ids:
            conv = self.state.convs.get(str(key))
            host = self.cfg.host(conv.host if conv else "")
            hosts[host.name] = host
        return list(hosts.values())

    async def codex_usage_text(self, host: Host) -> str:
        argv, env, cwd = host.command([self.cfg.codex.binary, "app-server"],
                                      cwd=host.path("~") if host.local else host.home or ".", env=self.cfg.env)
        try:
            limits = await codex.read_rate_limits(argv, env, cwd)
        except TimeoutError:
            return "Timed out reading Codex usage."
        except (OSError, RuntimeError, ValueError):
            return "Usage unavailable. Check that this host is reachable and Codex is signed in."
        return usage.format_codex(limits)

    async def run_job(self, key: int, channel, prompt: str, *, human: bool = True, new_session: bool = False,
                      effort: str = ""):
        crashed = False
        self.mark(key, channel, lights.BUSY)
        try:
            conv = self.state.get(key)
            if new_session:
                conv.session_id = ""
                self.state.save()
            if human and resume_pending(conv):
                stopped = [] if new_session else conv.resume_agents
                if stopped:  # the lead still needs to know which agents to pick up again
                    outage = outage_text(conv.resume_kinds, conv.resume_since, self.net.first_ok)
                    prompt += "\n\n[SEELE note] " + stopped_agents_note(stopped, conv.resume_kinds, outage)
                clear_resume(conv, everything=True)
                self.state.save()
                n = len(stopped)
                await channel.send("-# ⏸ Auto-resume cancelled: a new prompt started first"
                                   + (f" (it names the {n} stopped agent{'s' * (n != 1)})." if n else "."))
            retried = False
            while await self.attempt(key, channel, prompt, retried, effort):
                retried = True
        except Exception as e:  # never leave a conversation stuck
            crashed = True
            log.exception("job failed")
            try:
                await channel.send(f"⚠️ Bot error: `{e}`")
            except SEND_ERRORS:
                pass
        finally:
            job = self.jobs.pop(key, None)
            pending, later = split_pending(self.queue.pop(key, None) or [])
            if later:
                self.queue[key] = later
            if not pending:
                self.mark(key, channel, outcome_light(job, self.state.get(key), crashed))
            if pending:
                self.submit(key, channel, "\n\n".join(p.prompt for p in pending),
                            human=any(p.human for p in pending), new_session=any(p.new_session for p in pending),
                            effort=pending[0].effort)

    async def attempt(self, key: int, channel, prompt: str, retried: bool, forced: str = "") -> bool:
        """Run one agent process. Return True if a missing session should be retried from scratch.
        `forced` is a [person_effort] level that beats the chat's, the account's and the default effort."""
        conv = self.state.get(key)
        conv.last_prompt = prompt
        self.last_effort[key] = forced
        host = self.host_of(conv)
        if not host.local:
            async def waking():
                await channel.send(f"-# 💤 **{host.name}** is asleep: sent Wake-on-LAN, waiting up to "
                                   f"{host.wake_timeout / 60:g} min for it to boot.")
            try:
                await host.ensure_up(on_wake=waking)
            except HostError as e:
                await channel.send(f"⚠️ {e}")
                return False
        cwd, account, model, effort, mode = self.settings_for(conv)
        effort = forced or effort
        try:
            ok = (await host.op("isdir", cwd)) if not host.local else Path(cwd).is_dir()
        except HostError as e:
            await channel.send(f"⚠️ {e}")
            return False
        if not ok:
            await channel.send(f"⚠️ Working folder `{cwd}` doesn't exist on {host.name}. Use `/cd`.")
            return False
        system = self.cfg.system_prompt + "\n\n" + SPEAKER_NOTE
        if self.cfg.people:
            system += " Known people: " + ", ".join(sorted(set(self.cfg.people.values()))) + "."
        guard = await self.guard_active(host)
        if guard and self.cfg.guard_note:
            system += "\n\n" + self.cfg.guard_note
        live = self.cfg.live_input
        if self.is_codex(channel):  # Codex: same machine, folder and session handling; no accounts or billing
            live = False
            cmodel, ceffort = self.codex_settings(conv)
            ceffort = forced or ceffort
            argv = codex.build_argv(self.cfg.codex.binary, session_id=conv.session_id, model=cmodel,
                                    effort=ceffort, system_prompt=system, sandbox=self.codex_sandbox(conv))
            job = Job(channel, prompt, key=key, codex=True, effort=forced)
            job.meta = " · ".join(filter(None, [
                host.name if len(self.cfg.hosts) > 1 else "", host.short(cwd), "Codex", cmodel or "default model",
                f"effort {ceffort or 'default'}" + (" (forced)" if forced else ""), self.codex_sandbox(conv), "🎮 guard on" if guard else ""]))
            job.tracker = agents.Tracker(self.board, key, conv, getattr(channel, "jump_url", "") or "")
            env, unset = dict(self.cfg.env), ()
        else:
            cap = None
            if account.api:
                spent = self.api_spent(account)
                if account.budget > 0 and spent >= account.budget:
                    await channel.send(f"💳 **{account.name}** has used its {credit.money(account.budget)} API budget "
                                       f"({credit.money(spent)} tracked). Raise `budget` in the SEELE config or switch "
                                       "with `/account`.")
                    return False
                cap = credit.run_cap(account.budget, spent, account.max_run_usd)
            argv = claude.build_argv(host.claude_bin or self.cfg.claude_bin, session_id=conv.session_id or None,
                                     model=model or None, effort=effort or None, mode=mode, system_prompt=system,
                                     live=live, max_budget=cap)
            job = Job(channel, prompt, key=key, account=account.name, api=account.api, effort=forced)
            job.meta = " · ".join(filter(None, [
                host.name if len(self.cfg.hosts) > 1 else "", host.short(cwd), account.name, model or "default model",
                f"effort {effort or await self.saved_effort(host) or 'default'}" + (" (forced)" if forced else ""), mode,
                f"💳 API credit (cap {credit.money(cap)})" if cap else ("💳 API credit" if account.api else ""),
                "🎮 guard on" if guard else ""]))
            job.tracker = agents.Tracker(
                self.board, key, conv, getattr(channel, "jump_url", "") or "",
                on_stop=lambda card, text, kind: self.agent_stopped(key, job, card, text, kind, account))
            env, unset = config.host_env(self.cfg, account, host)
        self.jobs[key] = job
        ticker = None
        try:
            job.view = StopView(self, key)
            job.status = await channel.send(self.render(job, "⏳ **Queued**" if self.slots.locked() else None),
                                            view=job.view)
            async with self.slots:
                largv, lenv, lcwd = host.command(argv, cwd=cwd, env=env, unset=unset)
                runner = codex.Run if job.codex else claude.Run
                job.run = runner(largv, prompt, Path(lcwd) if lcwd else None, lenv, live=live,
                                 remote_stop=None if host.local else host.kill_group)
                ticker = asyncio.create_task(self.tick(job))
                async for ev in job.run.events():
                    try:
                        await self.on_event(key, job, ev, account, retried)
                    except Exception:  # a Discord hiccup must not orphan the Claude process
                        log.exception("could not handle a %s event", ev.kind)
            ticker.cancel()
            if conv.autoresume and waits_for_api(conv):  # agents still running died with the process
                cause = next(k for k in conv.resume_kinds if k in WAITS_FOR_API)
                if any([remember_stopped(conv, card, cause) for card in job.tracker.running()]):
                    self.state.save()
            await job.tracker.close()
            self.state.save()
            if job.resume_failed and not job.results:
                conv.session_id = ""
                self.state.save()
                await job.status.edit(content=self.render(job, "↻ **Old session not found, starting fresh**"),
                                      view=None)
                return True
            await self.finish(key, job)
            return False
        finally:
            if ticker:
                ticker.cancel()
            if job.view:
                job.view.stop()
            if job.run and job.run.proc and job.run.proc.returncode is None:
                job.run.stop()

    async def on_event(self, key: int, job: Job, ev: claude.Event, account, retried: bool):
        conv = self.state.get(key)
        if ev.agent or ev.kind in claude.TASK_EVENTS:  # subagents: their cards, not the main status
            if ev.kind == "task_started" and (conv.resume_agents or conv.resume_sent):  # picked up again
                tid = ev.data.get("task_id")
                left = [a for a in conv.resume_agents if a.get("id") != tid]
                sent = [a for a in conv.resume_sent if a.get("id") != tid]
                if len(left) + len(sent) != len(conv.resume_agents) + len(conv.resume_sent):
                    conv.resume_agents, conv.resume_sent = left, sent
                    self.state.save()
            await job.tracker.handle(ev)
        elif ev.kind == "init":
            if ev.session_id and ev.session_id != conv.session_id:
                conv.session_id = ev.session_id
                self.state.save()
        elif ev.kind == "tool":
            job.tools += 1
            job.log.append("▸ " + ev.text)
        elif ev.kind == "text":
            job.log.append("· " + " ".join(ev.text.split())[:140])
        elif ev.kind == "rate":
            if ev.utilization is not None:
                job.utilization = ev.utilization
            job.limit_reset = claude.limit_reset(ev.data) or job.limit_reset
        elif ev.kind == "result":
            if ev.session_id:
                conv.session_id = ev.session_id
            missing = ev.data.get("subtype") == "missing_session" or "No conversation found" in ev.text
            if not retried and not job.results and ev.is_error and missing:
                job.resume_failed = True
                return
            job.last_result = ev
            if job.api:
                await self.bill(job, ev, account)
            await self.on_result(key, job, ev, account)
        if len(job.log) > 200:
            del job.log[:-50]
        job.dirty = True

    def api_spent(self, account) -> float:
        return account.spent + self.state.spent(account.name)

    async def bill(self, job: Job, result: claude.Event, account):
        """Add what this turn cost to the API account's total; say so when it crosses 50/80/90 %."""
        new = job.meter.add(result.cost)
        if not new and job.billed:
            return
        before = self.api_spent(account)
        self.state.add_spend(account.name, new, run=not job.billed)
        job.billed = True
        job.cost += new
        self.state.save()
        share = credit.crossed(account.budget, before, before + new)
        if share:
            await self.say(job.channel, f"-# 💳 **{account.name}** has used {share:.0%} of its API credit: "
                                        f"{credit.summary(account.budget, before + new)}.")

    async def on_result(self, key: int, job: Job, result: claude.Event, account):
        """Each turn's answer goes out as soon as it arrives; the live status then moves below it
        while Claude carries on (more turns, background agents)."""
        if result.data.get("subtype") == "stopped":
            return
        if job.results and not result.is_error and not result.text.strip():
            return  # an empty follow-up turn (e.g. after a background task ended): nothing to say
        job.results += 1
        conv = self.state.get(key)
        # Codex errors are not Claude limits/outages: no Claude auto-resume for them
        kind = claude.transient_kind(result.text) if result.is_error and not job.codex else ""
        # schedule before posting: in an outage the post fails too
        if kind == "limit" and conv.autoresume:
            await self.schedule_resume(key, job, result, account)
        elif kind and conv.autoresume:  # the lead's own turn (or its process) failed on an outage
            await self.plan_transient(key, job.channel, kind)
        elif not result.is_error and conv.resume_sent:  # the last auto-resume went through
            conv.resume_sent = []
            self.state.save()
        view = None
        if result.is_error and account.api and result.data.get("subtype") == "error_max_budget_usd":
            await self.say(job.channel, "-# 💳 Stopped at this run's API spend cap "
                                        f"({credit.summary(account.budget, self.api_spent(account))}).")
        elif result.is_error and account.api and credit.OUT_OF_CREDIT_RE.search(result.text or ""):
            await self.say(job.channel, f"-# 💳 **{account.name}**'s API credit looks used up: top up at "
                                        "console.anthropic.com or switch with `/account`.")
        if kind == "limit":
            others = [a.name for a in self.cfg.accounts if a.name != account.name]
            if others:
                view = RetryView(self, key, job.channel, others)
        await self.send_long(job.channel, result.text, view=view)
        run = job.run
        if run and run.proc and run.proc.returncode is None and (run.input_open or run.tasks):
            await self.move_status(job)

    async def move_status(self, job: Job):
        """Post a fresh status below the latest reply and drop the old one."""
        old, old_view = job.status, job.view
        job.view = StopView(self, job.key)
        try:
            job.status = await job.channel.send(self.render(job), view=job.view)
        except SEND_ERRORS:
            job.view.stop()
            job.status, job.view = old, old_view
            return
        if old_view:
            old_view.stop()
        try:
            await old.delete()
        except (*SEND_ERRORS, AttributeError):
            pass

    async def tick(self, job: Job):
        last = typed = 0.0
        while True:
            await asyncio.sleep(2)
            now = time.monotonic()
            active = bool(job.run and job.run.turn_active)
            if active and now - typed > 8:  # "typing…" only while a turn runs, not while waiting on agents
                typed = now
                try:
                    await job.channel.typing()
                except Exception:
                    pass
            if job.tracker:
                try:
                    await job.tracker.flush()
                except Exception:
                    log.exception("agent cards")
            if job.dirty or now - last > (15 if active else 60):
                job.dirty = False
                last = now
                try:
                    await job.status.edit(content=self.render(job))
                except SEND_ERRORS:
                    pass

    def render(self, job: Job, head: str | None = None) -> str:
        elapsed = duration(time.monotonic() - job.started)
        run = job.run
        if head is None:
            if run and job.results and not run.turn_active and run.tasks:
                n = len(run.tasks)
                head = f"💤 **Waiting** · {elapsed} · {n} background task{'s' * (n != 1)}"
            else:
                head = f"⏳ **Working** · {elapsed} · {job.tools} tool{'s' * (job.tools != 1)}"
            if job.results:
                head += f" · {job.results} repl{'ies' if job.results != 1 else 'y'}"
        if job.utilization is not None:
            head += f" · 5 h {job.utilization * 100:.0f}%"
        tail = self.agent_lines(job)
        body = ""
        if job.log:
            lines = [code_safe(line)[:150] for line in job.log[-10:]]
            room = 1900 - len(head) - len(job.meta) - len(tail) - 20
            while lines and sum(len(x) + 1 for x in lines) > room:
                lines.pop(0)
            if lines:
                body = "\n```\n" + "\n".join(lines) + "\n```"
        return f"{head}\n-# {job.meta}{body}{tail}"[:1990]

    def agent_lines(self, job: Job) -> str:
        running = job.tracker.running() if job.tracker else []
        if not running:
            return ""
        cid = job.tracker.channel_id()
        if cid:
            return f"\n🤖 {len(running)} agent{'s' * (len(running) != 1)} running · cards in <#{cid}>"
        now = time.time()
        lines = [agents.compact_line(card, now) for card in running[:6]]
        if len(running) > 6:
            lines.append(f"…and {len(running) - 6} more")
        return "\n" + "\n".join(lines)

    async def finish(self, key: int, job: Job):
        conv = self.state.get(key)
        elapsed = duration(time.monotonic() - job.started)
        stats = f"{elapsed} · {job.tools} tool{'s' * (job.tools != 1)}"
        if job.results > 1:
            stats += f" · {job.results} replies"
        if job.utilization is not None and not job.api:
            stats += f" · 5 h {job.utilization * 100:.0f}%"
        if job.api:
            acc = next((a for a in self.cfg.accounts if a.name == job.account), None)
            total = self.api_spent(acc) if acc else self.state.spent(job.account)
            stats += f" · 💳 {credit.money(job.cost)} · {credit.summary(acc.budget if acc else 0, total)}"
        if conv.session_id:
            stats += f" · `{conv.session_id[:8]}`"
        result = job.last_result or claude.Event("result", text="No result.", is_error=True)
        if result.data.get("subtype") == "stopped":
            head = f"⏹ **Stopped** · {stats}"
        elif result.is_error:
            head = f"⚠️ **Failed** · {stats}"
        else:
            head = f"✅ **Done** · {stats}"
        try:
            await job.status.edit(content=f"{head}\n-# {job.meta}", view=None)
        except SEND_ERRORS:
            pass

    async def send_long(self, channel, text: str, view=None):
        pieces = split_message(text)
        extra = {"view": view} if view else {}
        if len(pieces) > 3:
            await channel.send(pieces[0] + "\n-# …full reply attached",
                               file=discord.File(io.BytesIO(text.encode()), "reply.md"), **extra)
            return
        for i, piece in enumerate(pieces):
            await channel.send(piece, **(extra if i == len(pieces) - 1 else {}))

    # ---------- auto-resume after a usage limit or an outage ----------
    async def say(self, channel, text: str):
        """Post a notice. In an outage Discord can be unreachable too: that must not stop anything."""
        try:
            await channel.send(text)
        except Exception as e:
            log.warning("could not post in %s: %s", getattr(channel, "id", "?"), e)

    async def schedule_resume(self, key: int, job: Job, result: claude.Event, account):
        """The run's own turn hit a usage limit."""
        reset = job.limit_reset or claude.reset_from_text(result.text) or await self.reset_from_usage(account)
        await self.plan_resume(key, job.channel, reset, "Usage limit hit")

    async def agent_stopped(self, key: int, job: Job, card: agents.Card, text: str, kind: str, account):
        """A background agent of this run was stopped by a usage limit or an outage (its
        task-notification failed with that message). Remember it for the resume prompt and plan the
        resume, whether or not the run itself goes on."""
        conv = self.state.get(key)
        if not conv.autoresume:
            return
        if kind in WAITS_FOR_API:
            await self.plan_transient(key, job.channel, kind, card)
            return
        if remember_stopped(conv, card, kind):
            self.state.save()
        reset = claude.reset_from_text(text) or job.limit_reset or await self.reset_from_usage(account)
        await self.plan_resume(key, job.channel, reset, "Background agents hit the usage limit")

    async def plan_resume(self, key: int, channel, reset: float | None, why: str) -> bool:
        """Schedule the conversation's auto-resume at `reset` + RESUME_DELAY and say so once.
        With one already scheduled, the later reset wins (work goes on only once every limit has
        reset) and a guess never replaces a known time; a wait for the API (outage) still applies on
        top. True if the schedule changed."""
        conv = self.state.get(key)
        if "limit" not in conv.resume_kinds:
            conv.resume_kinds.append("limit")
            self.state.save()
        guessed = reset is None
        now = time.time()
        at = max(reset or now + 3600, now) + RESUME_DELAY
        if conv.resume_at > now:  # one is already scheduled
            if guessed or (not conv.resume_guessed and at < conv.resume_at + 120):
                return False  # same reset (already announced), an earlier one, or only a guess
        conv.resume_at, conv.resume_guessed = at, guessed
        self.state.save()
        note = " (couldn't read the reset time, so trying in an hour)" if guessed else ""
        api = " once the API answers" if waits_for_api(conv) else ""
        await self.say(channel, f"⏸ {why}; resuming automatically at {when_text(at, now)}{api}{note}.")
        return True

    async def plan_transient(self, key: int, channel, kind: str, card: agents.Card | None = None) -> bool:
        """A network outage or API server errors ("network" / "server") stopped the lead's turn, its
        process or one of its agents (`card`): resume once the API answers again (two good checks in
        a row, then API_SETTLE). A failure soon after an auto-resume means that resume failed: it
        backs off first (RETRY_BACKOFF, no cap). Announced once per outage. True if a wait started."""
        conv = self.state.get(key)
        if not conv.autoresume:
            return False
        now = time.time()
        self.net.reset()  # the API has to answer again after this failure, whatever it did before
        if card is not None:
            remember_stopped(conv, card, kind)
        if waits_for_api(conv):  # already waiting on this outage: nothing new to say
            if kind not in conv.resume_kinds:
                conv.resume_kinds.append(kind)
            self.state.save()
            return False
        conv.resume_kinds.append(kind)
        retry = bool(conv.resume_last) and now - conv.resume_last < RETRY_WINDOW
        delay = 0
        if retry:  # the last auto-resume ran into it again
            conv.resume_tries += 1
            delay = self.backoff[min(conv.resume_tries, len(self.backoff)) - 1]
            conv.resume_at = max(conv.resume_at, now + delay)
            conv.resume_agents = merged(conv.resume_sent, conv.resume_agents)
            conv.resume_since = conv.resume_since or now
        else:  # a new outage
            conv.resume_tries, conv.resume_since = 0, now
        conv.resume_sent = []
        self.state.save()
        log.info("conversation %s: %s, resuming when the API answers%s", key, DOWN_TEXT[kind],
                 f" (retry {conv.resume_tries} in {delay:.0f} s)" if retry else "")
        if retry:
            wait = f"{delay // 60:.0f} min" if delay >= 60 else f"{delay:.0f} s"
            text = (f"⏸ The auto-resume hit {DOWN_TEXT[kind]} again: retry {conv.resume_tries} in {wait}, "
                    "once the API answers.")
        else:
            text = f"⏸ {DOWN_TEXT[kind]}: resuming when the API answers"
            if conv.resume_at > now:
                text += f", not before the limit resets ({when_text(conv.resume_at, now)})"
            text += "."
        await self.say(channel, text)
        return True

    async def reset_from_usage(self, account) -> float | None:
        token = await self.account_token(account)
        if not token:
            return None
        try:
            data = await asyncio.to_thread(usage.fetch, token)
        except Exception:
            return None
        resets = []
        for _label, pct, iso in usage.rows(data):
            if pct >= 99.5 and iso:
                try:
                    resets.append(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())
                except ValueError:
                    pass
        return max(resets) if resets else None

    async def check_api(self) -> bool | None:
        """One API check, only while some conversation waits for the API (None: nobody does)."""
        if not any(waits_for_api(c) for c in self.state.convs.values()):
            return None
        return await self.net.check()

    async def watch_api_forever(self):
        while True:
            await asyncio.sleep(self.api_every)
            try:
                await self.check_api()
            except Exception:
                log.exception("API check failed")

    async def check_resumes(self):
        now = time.time()
        for key_text, conv in list(self.state.convs.items()):
            if not (conv.resume_at or conv.resume_kinds) or conv.resume_at > now:
                continue
            if waits_for_api(conv) and not self.net.ready(now):
                continue  # still down, or not settled yet
            key = int(key_text)
            try:
                channel = await self.channel_by_id(key)
            except Exception as e:  # Discord unreachable: keep the resume for the next look
                log.warning("auto-resume: can't look up channel %s yet: %s", key, e)
                continue
            if channel is None:
                log.warning("auto-resume: channel %s is gone", key)
                clear_resume(conv, everything=True)
                self.state.save()
                continue
            if conv.autoresume and not waits_for_api(conv) and not await self.net.probe():
                await self.plan_transient(key, channel, "network")  # a limit resume never goes into a dead network
                continue
            kinds, stopped, tries = list(conv.resume_kinds), list(conv.resume_agents), conv.resume_tries
            outage = outage_text(kinds, conv.resume_since, self.net.first_ok or now)
            prompt, n = resume_prompt(stopped, kinds, outage), len(stopped)
            conv.resume_sent, conv.resume_last = stopped, now  # kept until a turn goes through (retries)
            clear_resume(conv)  # the list goes out with this prompt, once
            self.state.save()
            # a run still going (mid-turn, or waiting on other agents) gets it as live input; a run that
            # ended or died is started again on the same session
            where = await self.deliver(key, channel, prompt, human=False)
            agents_note = f" and picking up {n} stopped agent{'s' * (n != 1)}" if n else ""
            how = {"live": " (sent into the running session)", "queued": " (after the current run)"}.get(where, "")
            if not outage:
                head = "The usage limit has reset"
            else:
                head = ("The usage limit has reset and the API" if "limit" in kinds else "The API") + \
                    f" answers again after {outage}"
            log.info("conversation %s: auto-resume (%s, %d agents, %s)", key, "+".join(kinds) or "limit", n, where)
            await self.say(channel, f"▶️ {head}: resuming{agents_note}{how}" + (f" (retry {tries})" if tries else "") + ".")

    # ---------- requests from the `seele` CLI (conv / prompt) ----------
    async def poll_forever(self):
        while True:
            await asyncio.sleep(POLL_EVERY)
            try:
                await self.poll_requests()
                await self.check_resumes()
            except Exception:
                log.exception("request poll failed")

    async def poll_requests(self):
        folder = self.requests_dir
        if not folder.is_dir():
            return
        for path in sorted(folder.glob("*.json")):
            try:
                if hasattr(os, "getuid") and path.stat().st_uid != os.getuid():  # only requests written by this user
                    log.warning("ignoring %s: not ours", path.name)
                    path.rename(path.with_suffix(".rejected"))
                    continue
                data = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError) as e:
                log.warning("bad request %s: %s", path.name, e)
                try:
                    path.rename(path.with_suffix(".bad"))
                except OSError:
                    pass
                continue
            path.unlink(missing_ok=True)
            try:
                ok, message = True, await self.apply_request(data)
            except RequestError as e:
                ok, message = False, str(e)
            except Exception as e:
                log.exception("request %s failed", path.name)
                ok, message = False, f"bot error: {e}"
            log.info("request %s (%s): %s", path.name, data.get("kind"), message)
            done = folder / (path.stem + ".done")
            tmp = folder / ("." + path.stem + ".done.tmp")
            tmp.write_text(json.dumps({"ok": ok, "message": message}))
            tmp.replace(done)
        cutoff = time.time() - 3600
        for old in folder.glob("*.done"):  # answers nobody waited for
            try:
                if old.stat().st_mtime < cutoff:
                    old.unlink()
            except OSError:
                pass

    async def apply_request(self, data: dict) -> str:
        kind = data.get("kind")
        try:
            key = self.cfg.channel_id(data.get("id", ""))
        except ValueError as e:
            raise RequestError(str(e)) from None
        if kind == "conv":
            return await self.apply_conv(key, data.get("set") or {})
        if kind == "prompt":
            return await self.apply_prompt(key, data)
        raise RequestError(f"unknown request kind {kind!r}")

    async def ensure_conv(self, key: int) -> Conversation:
        """A conversation's settings; a thread seen for the first time inherits its channel's."""
        if not self.state.has(key):
            channel = await self.channel_by_id(key)
            parent = getattr(channel, "parent_id", None)
            if parent and self.state.has(parent):
                self.state.convs[str(key)] = self.state.get(parent).inherit()
        return self.state.get(key)

    async def _setting(self, name: str, value, host: Host) -> tuple[str, object]:
        """Validate one `seele conv` setting: (field, new value)."""
        text = str(value).strip()
        if name == "cwd":
            target, _checked = await check_folder(host, text)
            if target is None:
                raise RequestError(f"{text} is not a folder on {host.name}")
            return "cwd", target
        if name == "host":
            if text not in self.cfg.hosts and text != "default":
                raise RequestError(f"unknown host {text!r}; pick one of {', '.join(self.cfg.hosts)}, default")
            return "host", "" if text == "default" else text
        if name == "account":
            names = [a.name for a in self.cfg.accounts]
            if text != "auto" and text not in names:
                raise RequestError(f"unknown account {text!r}; pick one of {', '.join(names)}, auto")
            return "account", "" if text == "auto" else text
        if name == "effort":
            if text not in (*claude.EFFORTS, "default"):
                raise RequestError(f"effort must be one of {', '.join(claude.EFFORTS)}, default")
            return "effort", "" if text == "default" else text
        if name == "model":
            if (why := self.not_a_model(text)):
                raise RequestError(why)
            return "model", "" if text == "default" else text
        if name == "mode":
            if text not in (*claude.MODES, "default"):
                raise RequestError(f"mode must be one of {', '.join(claude.MODES)}, default")
            return "mode", "" if text == "default" else text
        if name == "session":
            return "session_id", "" if text.lower() in (*OFF, "new") else text
        if name == "agents_channel":
            if text.lower() in OFF:
                return "agents_channel", ""
            try:
                return "agents_channel", str(self.cfg.channel_id(text))
            except ValueError as e:
                raise RequestError(str(e)) from None
        if name in ("autoresume", "listen"):
            if isinstance(value, bool):
                return name, value
            if text.lower() in ("on", "true", "yes", "1"):
                return name, True
            if text.lower() in OFF + ("false",):
                return name, False
            raise RequestError(f"{name} must be on or off")
        raise RequestError(f"unknown setting {name!r}")

    async def apply_conv(self, key: int, changes: dict) -> str:
        if self.cfg.codex.channels and self.is_codex(await self.channel_by_id(key)):
            unsupported = changes.keys() - {"cwd", "model", "effort", "session", "host"}
            if unsupported:
                raise RequestError(f"Codex chat settings support cwd, model, effort, session and host; "
                                   f"received {', '.join(sorted(unsupported))}")
        conv = await self.ensure_conv(key)
        new = {}
        if "host" in changes:  # first: a folder in the same request is on the new host
            new.update([await self._setting("host", changes["host"], self.host_of(conv))])
        host = self.cfg.host(new.get("host", conv.host))
        for k, v in changes.items():  # validate everything before changing anything
            if k != "host":
                new.update([await self._setting(k, v, host)])
        if "host" in new and new["host"] != conv.host:
            new.setdefault("cwd", "")  # folders and sessions belong to a machine
            new.setdefault("session_id", "")
        if "cwd" in new and new["cwd"] != conv.cwd and "session_id" not in new:
            new["session_id"] = ""  # sessions belong to a folder, like /cd
        for name, value in new.items():
            setattr(conv, name, value)
        if new.get("autoresume") is False:
            clear_resume(conv, everything=True)
        self.state.save()
        shown = ", ".join(f"{k}={v!r}" for k, v in new.items()) or "nothing changed"
        return f"conversation {key}: {shown}"

    async def apply_prompt(self, key: int, data: dict) -> str:
        text = str(data.get("text") or "")
        if not text.strip():
            raise RequestError("empty prompt")
        channel = await self.channel_by_id(key)
        if channel is None:
            raise RequestError(f"SEELE can't see channel {key}")
        await self.ensure_conv(key)
        name = str(data.get("as") or "").strip()
        new_session = bool(data.get("new_session"))
        head = f"📨 **Prompt from {name or 'seele prompt'}**" + (" · fresh session" if new_session else "")
        if key in self.jobs:
            head += " · after the current run"
        try:
            if len(text) <= 1800:
                await channel.send(f"{head}\n{text}")
            else:
                await channel.send(f"{head} (attached)", file=discord.File(io.BytesIO(text.encode()), "prompt.md"))
        except discord.HTTPException as e:
            log.warning("could not show the prompt in %s: %s", key, e)
        where = self.enqueue(key, channel, tag_prompt(name, text) if name else text,
                             human=False, new_session=new_session, effort=self.cfg.effort_for(name))
        return f"conversation {key}: prompt {'started' if where == 'started' else 'queued until the current run ends'}"


# ---------- slash commands ----------
def register_commands(bot: Seele):
    tree = bot.tree
    installs = app_commands.allowed_installs(guilds=True, users=True)
    contexts = app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)

    def command(name: str, description: str):
        def wrap(fn):
            return tree.command(name=name, description=description)(installs(contexts(fn)))
        return wrap

    async def guard(interaction: discord.Interaction, *, claude_only: bool = False) -> bool:
        if not bot.is_owner_id(interaction.user.id):
            await interaction.response.send_message("This bot only takes orders from its owner.", ephemeral=True)
            return False
        if claude_only and bot.is_codex(interaction.channel):
            await interaction.response.send_message("This command is for Claude chats.", ephemeral=True)
            return False
        return True

    def owners_only(fn):
        """Autocomplete answers only an owner: its choices are folder, window, machine and account names
        (anyone who can see the commands could otherwise list folders through /cd)."""
        @functools.wraps(fn)
        async def wrapped(interaction, current: str):
            if not bot.is_owner_id(interaction.user.id):
                return []
            return await fn(interaction, current)
        return wrapped

    async def conv_of(interaction: discord.Interaction) -> Conversation:
        return await bot.ensure_conv(interaction.channel_id)

    @command("new", "Start a fresh session here (keeps folder, model and effort)")
    async def new(interaction: discord.Interaction):
        if not await guard(interaction):
            return
        conv = await conv_of(interaction)
        conv.session_id = ""
        bot.state.save()
        cwd, *_ = bot.settings_for(conv)
        host = bot.host_of(conv)
        await interaction.response.send_message(f"🆕 Next message starts a fresh session in `{host.short(cwd)}`"
                                                + (f" on **{host.name}**." if len(bot.cfg.hosts) > 1 else "."))

    @command("cd", "Change the working folder (starts a fresh session)")
    @app_commands.describe(path="Folder, e.g. a project name or ~/some/path")
    async def cd(interaction: discord.Interaction, path: str):
        if not await guard(interaction):
            return
        conv = await conv_of(interaction)
        host = bot.host_of(conv)
        if not host.local:
            await interaction.response.defer()
        reply = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        try:
            target, checked = await check_folder(host, path)
        except HostError as e:
            return await reply(f"⚠️ {e}", ephemeral=True)
        if target is None:
            return await reply(f"`{path}` is not a folder on {host.name}.", ephemeral=True)
        conv.cwd, conv.session_id = target, ""
        bot.state.save()
        acc = bot.cfg.account_for(target, conv.account or None, host)
        where = f" on **{host.name}**" if len(bot.cfg.hosts) > 1 else ""
        note = f" ({host.name} is asleep, so the folder isn't checked yet)" if not checked else ""
        await reply(f"📁 Working in `{host.short(conv.cwd)}`{where} (account **{acc.name}**){note}. "
                    "Fresh session next message.")

    @cd.autocomplete("path")
    @owners_only
    async def cd_complete(interaction, current: str):
        host = bot.host_of(await conv_of(interaction))
        if host.local:
            found = folder_choices(bot.cfg, current)
        else:
            try:
                found = await asyncio.wait_for(remote_folder_choices(host, current), 2.5)
            except (asyncio.TimeoutError, TimeoutError, HostError, OSError):
                found = []
        return [app_commands.Choice(name=n[:100], value=v[:100]) for n, v in found]

    @command("host", "Pick which machine runs Claude for this conversation (fresh session, its default folder)")
    @app_commands.describe(name="Machine name, or default")
    async def host_cmd(interaction: discord.Interaction, name: str):
        if not await guard(interaction):
            return
        if name != "default" and name not in bot.cfg.hosts:
            return await interaction.response.send_message(
                f"Unknown machine. Pick one of: {', '.join(bot.cfg.hosts)}, default.", ephemeral=True)
        conv = await conv_of(interaction)
        new = "" if name == "default" else name
        if new != conv.host:
            conv.host, conv.cwd, conv.session_id = new, "", ""
            bot.state.save()
        host = bot.host_of(conv)
        await interaction.response.defer()
        awake = await host.reachable()
        cwd, acc, *_ = bot.settings_for(conv)
        state = "" if host.local else (" · awake" if awake else
                                       (" · asleep: the next message wakes it" if host.mac else " · not answering"))
        await interaction.followup.send(f"🖥️ Running on **{host.name}**{' (default)' if not conv.host else ''}{state}. "
                                        f"Folder `{host.short(cwd)}`, account **{acc.name}**, fresh session next message.")

    @host_cmd.autocomplete("name")
    @owners_only
    async def host_complete(_interaction, current: str):
        return [app_commands.Choice(name=n, value=n) for n in ["default", *bot.cfg.hosts] if current.lower() in n.lower()]

    @command("effort", "Set the effort level for this conversation, or Claude Code's default")
    @app_commands.describe(level="Effort level", everywhere="Also save it as Claude Code's default (like /effort)")
    @app_commands.choices(level=[app_commands.Choice(name=x, value=x)
                                 for x in (*dict.fromkeys((*claude.EFFORTS, *codex.EFFORTS)), "default")])
    async def effort(interaction: discord.Interaction, level: app_commands.Choice[str], everywhere: bool = False):
        if not await guard(interaction):
            return
        conv = await conv_of(interaction)
        host = bot.host_of(conv)
        is_codex = bot.is_codex(interaction.channel)
        if is_codex and everywhere:
            return await interaction.response.send_message("Use /effort without everywhere for a Codex chat.",
                                                           ephemeral=True)
        await interaction.response.defer()
        if level.value != "default":
            if is_codex:
                cmodel = bot.codex_settings(conv)[0]
                known = {m[0]: m[1] for m in await bot.codex_models(host)}
                allowed = known.get(cmodel) or codex.EFFORTS
                if level.value not in allowed:
                    return await interaction.followup.send(
                        f"**{cmodel}** takes {', '.join(allowed)} (not {level.value}).", ephemeral=True)
            elif level.value not in claude.EFFORTS:
                return await interaction.followup.send(
                    f"Claude takes {', '.join(claude.EFFORTS)} (not {level.value}).", ephemeral=True)
        if everywhere and level.value != "default":
            try:
                models = await bot.save_effort(host, level.value)
            except (HostError, OSError, ValueError) as e:
                return await interaction.followup.send(f"⚠️ Couldn't save it on {host.name}: {e}")
            conv.effort = ""
            bot.state.save()
            return await interaction.followup.send(
                f"⚙️ Claude Code's default effort on {host.name} is now **{level.value}** ({', '.join(models)}), "
                "here and in the terminal.")
        conv.effort = "" if level.value == "default" else level.value
        bot.state.save()
        default = bot.cfg.codex.effort if is_codex else await bot.saved_effort(host)
        shown = conv.effort or f"default ({default or 'CLI default'})"
        await interaction.followup.send(f"⚙️ Effort here: **{shown}**.")

    @command("model", "Set the model for this conversation")
    @app_commands.describe(name="Model id or alias, or default")
    async def model(interaction: discord.Interaction, name: str):
        if not await guard(interaction):
            return
        if (why := bot.not_a_model(name)):
            return await interaction.response.send_message(why, ephemeral=True)
        conv = await conv_of(interaction)
        conv.model = "" if name == "default" else name.strip()
        note = ""
        if bot.is_codex(interaction.channel):
            known = {m[0]: m for m in await bot.codex_models(bot.host_of(conv))}
            cmodel = conv.model or bot.cfg.codex.model
            if known and cmodel not in known:
                note = f" ⚠️ Not in the Codex CLI's list ({', '.join(known)})."
            elif conv.effort and cmodel in known and known[cmodel][1] and conv.effort not in known[cmodel][1]:
                conv.effort = ""  # that model doesn't take the old effort
                note = f" Effort reset to default ({cmodel} takes {', '.join(known[cmodel][1])})."
            default = bot.cfg.codex.model or "CLI default"
        else:
            default = "default"
        bot.state.save()
        await interaction.response.send_message(f"🧠 Model here: **{conv.model or default}**.{note}")

    @model.autocomplete("name")
    @owners_only
    async def model_complete(interaction, current: str):
        if bot.is_codex(interaction.channel):
            key = next((k for k in (interaction.channel_id, getattr(interaction.channel, "parent_id", None))
                        if k and bot.state.has(k)), None)  # no state.get here: it would create a conversation
            found = bot.cached_codex_models(bot.host_of(bot.state.get(key)) if key else bot.cfg.host())
            hints = ["default", *dict.fromkeys([m[0] for m in found] or codex.MODEL_HINTS)]
        else:
            hints = MODEL_HINTS
        return [app_commands.Choice(name=m, value=m) for m in hints if current.lower() in m.lower()][:25]

    @command("sandbox", "Codex chats: what Codex may touch (read-only, workspace-write, danger-full-access)")
    @app_commands.choices(level=[app_commands.Choice(name=x, value=x) for x in (*codex.SANDBOXES, "default")])
    async def sandbox(interaction: discord.Interaction, level: app_commands.Choice[str]):
        if not await guard(interaction):
            return
        if not bot.is_codex(interaction.channel):
            return await interaction.response.send_message("This command is for Codex chats (Claude: /mode).",
                                                           ephemeral=True)
        conv = await conv_of(interaction)
        conv.mode = "" if level.value == "default" else level.value
        bot.state.save()
        shown = bot.codex_sandbox(conv)
        warn = " ⚠️ No sandbox at all." if shown == "danger-full-access" else ""
        await interaction.response.send_message(f"🔐 Sandbox here: **{shown}**.{warn}")

    @command("mode", "Set the permission mode for this conversation")
    @app_commands.choices(mode=[app_commands.Choice(name=m, value=m) for m in (*claude.MODES, "default")])
    async def mode(interaction: discord.Interaction, mode: app_commands.Choice[str]):
        if not await guard(interaction):
            return
        if bot.is_codex(interaction.channel):
            return await interaction.response.send_message("Codex chats use /sandbox instead.", ephemeral=True)
        conv = await conv_of(interaction)
        conv.mode = "" if mode.value == "default" else mode.value
        bot.state.save()
        warn = " ⚠️ No permission checks at all." if conv.mode == "bypassPermissions" else ""
        await interaction.response.send_message(f"🔐 Mode here: **{conv.mode or bot.cfg.permission_mode}**.{warn}")

    @command("account", "Pick which Claude account runs this conversation")
    @app_commands.describe(name="Account name, or auto (by folder)")
    async def account(interaction: discord.Interaction, name: str):
        if not await guard(interaction, claude_only=True):
            return
        names = [a.name for a in bot.cfg.accounts]
        if name != "auto" and name not in names:
            return await interaction.response.send_message(f"Unknown account. Pick one of: {', '.join(names)}, auto.",
                                                           ephemeral=True)
        conv = await conv_of(interaction)
        conv.account = "" if name == "auto" else name
        bot.state.save()
        cwd, acc, *_ = bot.settings_for(conv)
        await interaction.response.send_message(f"👤 Account here: **{acc.name}**{' (auto)' if not conv.account else ''}.")

    @account.autocomplete("name")
    @owners_only
    async def account_complete(_interaction, current: str):
        return [app_commands.Choice(name=n, value=n) for n in ["auto", *[a.name for a in bot.cfg.accounts]]
                if current.lower() in n.lower()]

    @command("usage", "Claude account usage and Codex rate limits")
    async def usage_cmd(interaction: discord.Interaction):
        if not await guard(interaction):
            return
        await interaction.response.defer(thinking=True)
        hosts = bot.codex_usage_hosts(interaction.channel)
        embed = discord.Embed(title="Claude & Codex usage" if hosts else "Claude usage", color=0xE8590C)
        names = [a.name for a in bot.cfg.accounts] + [f"Codex · {h.name}" for h in hosts]
        results = await asyncio.gather(*(bot.usage_text(a) for a in bot.cfg.accounts),
                                       *(bot.codex_usage_text(h) for h in hosts))
        for name, text in zip(names, results):
            embed.add_field(name=name, value=text[:1024], inline=False)
        running = len(bot.jobs)
        embed.set_footer(text=f"{running} prompt{'s' * (running != 1)} running")
        await interaction.followup.send(embed=embed)

    @command("cost", "What your Claude Code (and Codex) chats would cost at API prices")
    @app_commands.describe(days="Only the last N days")
    async def cost(interaction: discord.Interaction, days: app_commands.Range[int, 1, 365] = 7):
        if not await guard(interaction):
            return
        cmd = bot.cfg.cost_command or shutil.which("cost") or ""
        if not cmd:
            return await interaction.response.send_message("No cost command configured.", ephemeral=True)
        await interaction.response.defer(thinking=True)
        parts = [cmd] if os.path.exists(cmd) else shlex.split(cmd, posix=os.name != "nt")
        proc = await asyncio.create_subprocess_exec(*parts, "-d", str(days),
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                                                    env={**os.environ, "NO_COLOR": "1"})
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), 180)
        except TimeoutError:
            proc.kill()
            return await interaction.followup.send("cost timed out.")
        text = out.decode(errors="replace").strip()
        if len(text) < 1900:
            await interaction.followup.send(f"```\n{code_safe(text)}\n```")
        else:
            await interaction.followup.send(f"Cost, last {days} days:", file=discord.File(io.BytesIO(text.encode()), "cost.txt"))

    @command("status", "Show this conversation's settings and what's running")
    async def status(interaction: discord.Interaction):
        if not await guard(interaction):
            return
        conv = await conv_of(interaction)
        host = bot.host_of(conv)
        await interaction.response.defer(ephemeral=True)
        awake = await host.reachable()
        if awake:
            try:
                await host.fill_home()
            except HostError:
                pass
        cwd, acc, model_, effort_, mode_ = bot.settings_for(conv)
        job = bot.jobs.get(interaction.channel_id)
        lines = []
        if len(bot.cfg.hosts) > 1 or not host.local:
            lines.append(f"**Machine** {host.name}{' (default)' if not conv.host else ''}"
                         + ("" if host.local else (" · awake" if awake else " · asleep/off")))
        lines.append(f"**Folder** `{host.short(cwd)}`")
        if bot.is_codex(interaction.channel):
            model_, effort_ = bot.codex_settings(conv)
            lines += ["**Backend** Codex", f"**Model** {model_ or 'default'}", f"**Effort** {effort_ or 'default'}",
                      f"**Sandbox** {bot.codex_sandbox(conv)}"]
            resume = "codex resume"
        else:
            saved = (await bot.saved_effort(host) if awake else "") or "CLI default"
            lines += [
                f"**Account** {acc.name}{' (auto)' if not conv.account else ''}",
                f"**Model** {model_ or 'default'}",
                f"**Effort** {effort_ or 'default (' + saved + ')'}",
                f"**Mode** {mode_}",
            ]
            prefix = "" if acc.is_default_dir(host) else f"CLAUDE_CONFIG_DIR={host.short(acc.config_dir_on(host))} "
            resume = f"{prefix}claude --resume"
        if conv.session_id:
            lines.append(f"**Session** `{conv.session_id}` · terminal{'' if host.local else ' on ' + host.name}: "
                         f"`cd {host.short(cwd)} && {resume} {conv.session_id}`")
        else:
            lines.append("**Session** fresh on next message")
        if conv.agents_channel:
            lines.append(f"**Agent cards** <#{conv.agents_channel}>")
        if conv.autoresume:
            n = len(conv.resume_agents)
            waiting = next((DOWN_TEXT[k] for k in conv.resume_kinds if k in WAITS_FOR_API), "")
            lines.append("**Auto-resume** on" + (f", next at {when_text(conv.resume_at)}" if conv.resume_at else "")
                         + (f", waiting for the API ({waiting})" if waiting else "")
                         + (f", picks up {n} stopped agent{'s' * (n != 1)}" if n else "")
                         + (f", retry {conv.resume_tries}" if conv.resume_tries else ""))
        if job:
            queued = len(bot.queue.get(interaction.channel_id, []))
            running = len(job.tracker.running()) if job.tracker else 0
            lines.append(f"**Running** {duration(time.monotonic() - job.started)}, {job.tools} tools"
                         + (f", {job.results} replies" if job.results else "")
                         + (f", {running} agents" if running else "")
                         + (f", {queued} queued" if queued else ""))
        lines.append(f"**Busy here** {len(bot.jobs)} prompt(s) running across all chats")
        if awake and await bot.guard_active(host):
            lines.append(f"🎮 `{bot.cfg.guard_process}` is running on {host.name}: the agent is told to keep it light")
        await interaction.followup.send("\n".join(lines), ephemeral=True)

    @command("stop", "Stop the running prompt here, drop queued messages and any pending auto-resume")
    async def stop(interaction: discord.Interaction):
        if not await guard(interaction):
            return
        stopped = bot.stop(interaction.channel_id)
        await interaction.response.send_message("⏹ Stopping." if stopped else "Nothing is running here.")

    @command("sessions", "Continue one of the recent sessions in this folder (also terminal ones)")
    async def sessions(interaction: discord.Interaction):
        if not await guard(interaction):
            return
        conv = await conv_of(interaction)
        host = bot.host_of(conv)
        await interaction.response.defer(ephemeral=True)
        try:
            if not host.local and not await host.reachable():
                raise HostError(f"{host.name} is asleep or off: its sessions live there.")
            await host.fill_home()
            cwd, acc, *_ = bot.settings_for(conv)
            if bot.is_codex(interaction.channel):
                found = [tuple(x) for x in await host.op("codex_sessions", cwd, "25")]
            elif host.local:
                found = await asyncio.to_thread(claude.recent_sessions, acc.config_dir, Path(cwd), 25)
            else:
                found = [tuple(x) for x in await host.op("sessions", acc.config_dir_on(host), cwd, "25")]
        except HostError as e:
            return await interaction.followup.send(f"⚠️ {e}", ephemeral=True)
        if not found:
            return await interaction.followup.send(f"No sessions in `{host.short(cwd)}` yet.", ephemeral=True)
        view = discord.ui.View(timeout=600)
        view.add_item(SessionSelect(bot, interaction.channel_id, found))
        await interaction.followup.send(f"Sessions in `{host.short(cwd)}`:", view=view, ephemeral=True)

    @command("get", "Upload a file from the machine this conversation runs on")
    @app_commands.describe(path="Absolute path, ~/path, or relative to the working folder")
    async def get(interaction: discord.Interaction, path: str):
        if not await guard(interaction):
            return
        conv = await conv_of(interaction)
        host = bot.host_of(conv)
        if host.local:
            target = Path(os.path.expanduser(path))
            if not target.is_absolute():
                target = Path(bot.settings_for(conv)[0]) / target
            if not target.is_file():
                return await interaction.response.send_message(f"`{path}` is not a file.", ephemeral=True)
            if target.stat().st_size > bot.cfg.max_upload_mb * 1024 * 1024:
                return await interaction.response.send_message(f"Bigger than {bot.cfg.max_upload_mb} MB.", ephemeral=True)
            return await interaction.response.send_message(file=discord.File(target))
        await interaction.response.defer()
        try:
            if not await host.reachable():
                raise HostError(f"{host.name} is asleep or off.")
            await host.fill_home()
            text = path.strip()
            target = host.path(text) if text.startswith(("/", "~")) else posixpath.join(bot.settings_for(conv)[0], text)
            size = await host.op("size", target)
            if size is None:
                raise HostError(f"`{path}` is not a file on {host.name}.")
            if size > bot.cfg.max_upload_mb * 1024 * 1024:
                raise HostError(f"Bigger than {bot.cfg.max_upload_mb} MB.")
            data = await host.fetch(target)
        except HostError as e:
            return await interaction.followup.send(f"⚠️ {e}", ephemeral=True)
        await interaction.followup.send(file=discord.File(io.BytesIO(data), posixpath.basename(target)))

    async def take_screenshot(host: Host, workspace: str) -> tuple[str, list[discord.File]]:
        """(caption, files) for /screenshot and its Refresh button. Raises HostError."""
        if not await host.reachable():
            raise HostError(f"**{host.name}** is asleep or off.")
        shots = await host.op("screenshot", workspace, timeout=60)
        limit = bot.cfg.max_upload_mb * 1024 * 1024
        files, skipped = [], 0
        for name, data in shots[:10]:
            raw = base64.b64decode(data)
            if len(raw) > limit:
                skipped += 1
                continue
            files.append(discord.File(io.BytesIO(raw), name))
        if not files:
            raise HostError(f"The picture is bigger than {bot.cfg.max_upload_mb} MB.")
        where = f"workspace **{workspace}**" if workspace else "every monitor"
        if workspace and os.name == "nt" and host.local:
            where = "the desktop (Windows has no workspaces)"
        caption = f"📸 **{host.name}** · {where} · {datetime.now().strftime('%H:%M:%S')}"
        if skipped:
            caption += f" · {skipped} left out (over {bot.cfg.max_upload_mb} MB)"
        return caption, files

    class ShotView(discord.ui.View):
        def __init__(self, host: Host, workspace: str):
            super().__init__(timeout=6 * 3600)
            self.host, self.workspace = host, workspace

        @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary)
        async def refresh(self, interaction: discord.Interaction, _button: discord.ui.Button):
            if not bot.is_owner_id(interaction.user.id):
                return await interaction.response.send_message("This bot only takes orders from its owner.",
                                                               ephemeral=True)
            await interaction.response.defer()
            try:
                caption, files = await take_screenshot(self.host, self.workspace)
            except (HostError, OSError, ValueError) as e:
                return await interaction.followup.send(f"⚠️ {e}", ephemeral=True)
            await interaction.edit_original_response(content=caption, attachments=files, view=self)

    @command("screenshot", "Screenshot a machine: every monitor, or one workspace (also hidden ones)")
    @app_commands.describe(device="Machine (empty = this conversation's)",
                           workspace="Hyprland workspace (empty = every monitor as it looks now)")
    async def screenshot(interaction: discord.Interaction, device: str = "", workspace: str = ""):
        if not await guard(interaction):
            return
        if device and device not in bot.cfg.hosts:
            return await interaction.response.send_message(
                f"Unknown machine. Pick one of: {', '.join(bot.cfg.hosts)}.", ephemeral=True)
        host = bot.cfg.hosts[device] if device else bot.host_of(await conv_of(interaction))
        await interaction.response.defer()
        workspace = workspace.strip()
        try:
            caption, files = await take_screenshot(host, workspace)
        except (HostError, OSError, ValueError) as e:
            return await interaction.followup.send(f"⚠️ {e}", ephemeral=True)
        await interaction.followup.send(caption, files=files, view=ShotView(host, workspace))

    @screenshot.autocomplete("device")
    @owners_only
    async def screenshot_device(_interaction, current: str):
        return [app_commands.Choice(name=n, value=n) for n in bot.cfg.hosts if current.lower() in n.lower()][:25]

    @screenshot.autocomplete("workspace")
    @owners_only
    async def screenshot_workspace(interaction, current: str):
        device = getattr(interaction.namespace, "device", "") or ""
        host = bot.cfg.hosts.get(device) or bot.host_of(await conv_of(interaction))
        try:
            found = await asyncio.wait_for(host.op("workspaces"), 2.5)
        except (asyncio.TimeoutError, TimeoutError, HostError, OSError, RuntimeError):
            found = []
        return [app_commands.Choice(name=label[:100], value=name[:100]) for name, label in found
                if current.lower() in label.lower()][:25]

    @command("listen", "In a server channel: answer every message here, not only mentions")
    async def listen(interaction: discord.Interaction, on: bool = True):
        if not await guard(interaction, claude_only=True):
            return
        if interaction.guild is None:
            return await interaction.response.send_message("DMs always listen.", ephemeral=True)
        conv = await conv_of(interaction)
        conv.listen = on
        bot.state.save()
        await interaction.response.send_message(
            "👂 Every message here now becomes a prompt in its own thread." if on else "Only mentions from now on.")

    @command("agents", "Post a live card per background agent in a channel (empty = list them in the status)")
    @app_commands.describe(channel="Channel for the agent cards; leave empty to turn cards off")
    async def agents_cmd(interaction: discord.Interaction, channel: discord.TextChannel | None = None):
        if not await guard(interaction, claude_only=True):
            return
        conv = await conv_of(interaction)
        conv.agents_channel = str(channel.id) if channel else ""
        bot.state.save()
        await interaction.response.send_message(
            f"🤖 Agent cards for this conversation go to {channel.mention}." if channel
            else "🤖 Agents show up in the live status here.")

    @command("autoresume", "After a usage limit or an outage, prompt Claude again automatically once it's over")
    async def autoresume(interaction: discord.Interaction, on: bool = True):
        if not await guard(interaction, claude_only=True):
            return
        conv = await conv_of(interaction)
        conv.autoresume = on
        if not on:
            clear_resume(conv, everything=True)
        bot.state.save()
        await interaction.response.send_message(
            "⏸ Auto-resume on: after a usage limit, a network outage or API errors, this conversation "
            "carries on by itself once it's over." if on else "Auto-resume off.")

    @tree.error
    async def on_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
        log.exception("command failed", exc_info=error)
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        try:
            await send(f"⚠️ {error}", ephemeral=True)
        except discord.HTTPException:
            pass


async def check_folder(host: Host, text: str) -> tuple[str | None, bool]:
    """(the folder's path on `host`, or None if it isn't one; whether it was checked). A host that's
    asleep can't be asked, so its folder is taken as given (the run checks it after the wake-up)."""
    if host.local:
        p = Path(host.path(text))
        return (str(p.resolve()), True) if p.is_dir() else (None, True)
    if not await host.reachable():
        return host.path(text), False
    await host.fill_home()
    real = await host.op("isdir", host.path(text))
    return (real, True) if real else (None, True)


async def remote_folder_choices(host: Host, current: str, limit: int = 25) -> list[tuple[str, str]]:
    """/cd autocomplete on another machine (needs it awake)."""
    current = current.strip()
    if not await host.reachable(timeout=2):
        return []
    await host.fill_home()
    if "/" in current or current.startswith("~"):
        typed = host.path(current)
        base, stem = (typed, "") if current.endswith("/") else (posixpath.dirname(typed), posixpath.basename(typed))
        return [(host.short(p), p) for p in await host.op("dirs", base, stem, str(limit), timeout=2.5)]
    out = [("~ (home)", host.home)] if "home".startswith(current.lower()) or not current else []
    projects = await host.op("dirs", host.path(host.projects_root), "", "200", timeout=2.5)
    out += [(posixpath.basename(p), p) for p in projects if current.lower() in posixpath.basename(p).lower()]
    return out[:limit]


def folder_choices(cfg: Config, current: str, limit: int = 25) -> list[tuple[str, str]]:
    """Autocomplete for /cd: project names, or path completion for anything with a slash or ~."""
    current = current.strip()
    if "/" in current or current.startswith("~"):
        typed = Path(os.path.expanduser(current))
        base, stem = (typed, "") if current.endswith("/") else (typed.parent, typed.name)
        try:
            dirs = sorted(p for p in base.iterdir() if p.is_dir() and p.name.lower().startswith(stem.lower())
                          and (stem.startswith(".") or not p.name.startswith(".")))
        except OSError:
            return []
        return [(short_path(str(p), HOME), str(p)) for p in dirs[:limit]]
    out = [("~ (home)", HOME)] if "home".startswith(current.lower()) or not current else []
    try:
        projects = sorted(p for p in cfg.projects_root.iterdir() if p.is_dir() and not p.name.startswith("."))
    except OSError:
        projects = []
    out += [(p.name, str(p)) for p in projects if current.lower() in p.name.lower()]
    return out[:limit]
