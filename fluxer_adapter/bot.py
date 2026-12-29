"""
FluxerBot - discord.ext.commands.Bot-compatible runtime for self-hosted Fluxer.

Loads Muramasa's existing cogs without modification by implementing:
- ``load_extension`` / ``add_cog`` / ``get_cog``
- ``tree`` (``FluxerCommandTree``)
- ``view_manager`` (``FluxerViewManager``) for ``add_view`` / ``add_dynamic_items``
- Gateway event routing & local caches (``guilds``, ``users``, ``_channels``)
- Standard event listeners (``@bot.event``, ``@commands.Cog.listener()``)
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
from typing import Any, Callable, Dict, List, Optional, Sequence, Union

import discord
from discord import app_commands

from .gateway import FluxerGateway
from .http import FluxerHTTPClient
from .interactions import FluxerCommandTree, FluxerInteraction, FluxerViewManager
from .models import (
    FluxerChannel,
    FluxerGuild,
    FluxerMember,
    FluxerMessage,
    FluxerRawMemberRemoveEvent,
    FluxerRawReactionActionEvent,
    FluxerRole,
    FluxerThread,
    FluxerUser,
    make_channel,
    parse_id,
)

logger = logging.getLogger(__name__)


class FluxerBot:
    """Async bot runtime compatible with discord.ext.commands.Bot cogs."""

    platform = "fluxer"

    def __init__(
        self,
        *,
        api_url: str,
        gateway_url: Optional[str] = None,
        command_prefixes: Optional[Sequence[str]] = None,
        intents: Any = None,
        description: str = "",
        config: Any = None,
        save_config: Optional[Callable[[], None]] = None,
    ):
        self.description = description
        self.intents = intents or discord.Intents.default()
        self.config = config if config is not None else {"guilds": {}}
        self.save_config = save_config or (lambda: None)

        self.http = FluxerHTTPClient(
            token="",
            api_url=api_url,
            gateway_url=gateway_url,
        )
        self.tree = FluxerCommandTree(self, prefixes=command_prefixes)
        self.view_manager = FluxerViewManager(self)

        self.user: Optional[FluxerUser] = None
        self._guilds: Dict[Union[int, str], FluxerGuild] = {}
        self._channels: Dict[Union[int, str], FluxerChannel] = {}
        self._users: Dict[Union[int, str], FluxerUser] = {}
        self._cogs: Dict[str, Any] = {}
        self._extensions: Dict[str, Any] = {}
        self._listeners: Dict[str, List[Callable[..., Any]]] = {}
        self._events: Dict[str, Callable[..., Any]] = {}

        self._ready = asyncio.Event()
        self._closed = False
        self._gateway: Optional[FluxerGateway] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self.purge_manager: Any = None

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        return self._loop

    @property
    def guilds(self) -> List[FluxerGuild]:
        return list(self._guilds.values())

    @property
    def users(self) -> List[FluxerUser]:
        return list(self._users.values())

    def is_ready(self) -> bool:
        return self._ready.is_set()

    def is_closed(self) -> bool:
        return self._closed

    async def wait_until_ready(self) -> None:
        await self._ready.wait()

    def event(self, coro: Callable[..., Any]) -> Callable[..., Any]:
        self._events[coro.__name__] = coro
        return coro

    def add_listener(self, func: Callable[..., Any], name: Optional[str] = None) -> None:
        ev_name = name or func.__name__
        self._listeners.setdefault(ev_name, []).append(func)

    def remove_listener(self, func: Callable[..., Any], name: Optional[str] = None) -> None:
        ev_name = name or func.__name__
        if ev_name in self._listeners and func in self._listeners[ev_name]:
            self._listeners[ev_name].remove(func)

    def dispatch(self, event_name: str, *args: Any, **kwargs: Any) -> None:
        method_name = f"on_{event_name}"
        coros: List[Callable[..., Any]] = []
        if method_name in self._events:
            coros.append(self._events[method_name])
        coros.extend(self._listeners.get(method_name, []))
        for coro in coros:
            try:
                task_coro = coro(*args, **kwargs)
                if inspect.isawaitable(task_coro):
                    asyncio.create_task(self._run_listener(method_name, task_coro))
            except Exception as exc:
                logger.error("Error invoking Fluxer listener %s: %s", method_name, exc, exc_info=True)

    async def _run_listener(self, name: str, awaitable: Any) -> None:
        try:
            await awaitable
        except Exception as exc:
            logger.error("Error in Fluxer event %s: %s", name, exc, exc_info=True)

    # ── Cogs & Extensions ────────────────────────────────────────────────────

    def get_cog(self, name: str) -> Any:
        return self._cogs.get(name)

    async def add_cog(self, cog: Any, *, override: bool = False) -> None:
        cog_name = cog.__class__.__name__
        if cog_name in self._cogs and not override:
            raise ValueError(f"Cog {cog_name} is already loaded.")
        self._cogs[cog_name] = cog

        # Register Cog listeners
        if hasattr(cog, "get_listeners"):
            for name, func in cog.get_listeners():
                self.add_listener(func, name=name)

        # Register @app_commands.command and app_commands.Group defined on cog
        for cmd in getattr(cog, "__cog_app_commands__", []):
            self.tree.add_command(cmd, override=True)

        # Also catch Group attributes placed directly on the cog class/instance
        for attr_name in dir(cog):
            if attr_name.startswith("__"):
                continue
            try:
                attr = getattr(cog, attr_name)
            except Exception:
                continue
            if isinstance(attr, (app_commands.Command, app_commands.Group)):
                if attr.parent is None and attr.name.lower() not in self.tree._commands:
                    self.tree.add_command(attr, override=True)

        if hasattr(cog, "cog_load") and inspect.iscoroutinefunction(cog.cog_load):
            await cog.cog_load()

    async def load_extension(self, name: str) -> None:
        module = importlib.import_module(name)
        setup_fn = getattr(module, "setup", None)
        if setup_fn is None:
            raise ValueError(f"Extension {name} has no setup() function.")
        await setup_fn(self)
        self._extensions[name] = module

    # ── Views & Presence ─────────────────────────────────────────────────────

    def add_view(self, view: discord.ui.View, *, message_id: Optional[int] = None) -> None:
        self.view_manager.register_persistent_view(view)

    def add_dynamic_items(self, *items: Any) -> None:
        self.view_manager.register_dynamic_items(*items)

    async def change_presence(self, *, activity: Any = None, status: Any = None) -> None:
        if self._gateway and self._gateway._ws and not self._gateway._ws.closed:
            payload: Dict[str, Any] = {
                "since": None,
                "activities": [],
                "status": str(status or "online"),
                "afk": False,
            }
            if activity is not None:
                payload["activities"].append(
                    {
                        "name": str(getattr(activity, "name", str(activity))),
                        "type": int(getattr(getattr(activity, "type", None), "value", 0)),
                    }
                )
            try:
                await self._gateway.send_json({"op": 3, "d": payload})
            except Exception as exc:
                logger.debug("Fluxer change_presence failed: %s", exc)

    # ── Lookups & Fetches ────────────────────────────────────────────────────

    def get_guild(self, guild_id: Any) -> Optional[FluxerGuild]:
        return self._guilds.get(parse_id(guild_id))

    async def fetch_guild(self, guild_id: Any) -> FluxerGuild:
        data = await self.http.get_guild(guild_id)
        guild = FluxerGuild(data, self)
        self._guilds[guild.id] = guild
        return guild

    def get_channel(self, channel_id: Any) -> Optional[FluxerChannel]:
        cid = parse_id(channel_id)
        ch = self._channels.get(cid)
        if ch:
            return ch
        for g in self._guilds.values():
            found = g.get_channel_or_thread(cid)
            if found:
                return found
        return None

    async def fetch_channel(self, channel_id: Any) -> FluxerChannel:
        data = await self.http.get_channel(channel_id)
        guild = self.get_guild(data["guild_id"]) if data.get("guild_id") else None
        ch = make_channel(data, guild=guild, bot=self)
        self._channels[ch.id] = ch
        if guild:
            if isinstance(ch, FluxerThread):
                guild._threads[ch.id] = ch
            else:
                guild._channels[ch.id] = ch
        return ch

    def get_user(self, user_id: Any) -> Optional[FluxerUser]:
        uid = parse_id(user_id)
        usr = self._users.get(uid)
        if usr:
            return usr
        for g in self._guilds.values():
            mem = g.get_member(uid)
            if mem:
                return mem
        return None

    async def fetch_user(self, user_id: Any) -> FluxerUser:
        data = await self.http.get_user(user_id)
        usr = FluxerUser(data, bot=self)
        self._users[usr.id] = usr
        return usr

    # ── Gateway Dispatch ─────────────────────────────────────────────────────

    async def _handle_dispatch(self, event: str, data: Any) -> None:
        if not isinstance(data, dict):
            return

        if event == "READY":
            user_data = data.get("user") or {}
            self.user = FluxerUser(user_data, bot=self)
            self._users[self.user.id] = self.user
            # Populate stub guilds if provided; full data arrives in GUILD_CREATE
            for g in data.get("guilds") or []:
                if isinstance(g, dict) and g.get("id"):
                    gid = parse_id(g["id"])
                    if gid not in self._guilds:
                        self._guilds[gid] = FluxerGuild(g, self)
            self._ready.set()
            self.dispatch("ready")
            return

        if event == "GUILD_CREATE":
            guild = FluxerGuild(data, self)
            is_new = guild.id not in self._guilds
            self._guilds[guild.id] = guild
            if is_new and self._ready.is_set():
                self.dispatch("guild_join", guild)
            return

        if event == "GUILD_UPDATE":
            gid = parse_id(data.get("id"))
            existing = self._guilds.get(gid)
            guild = FluxerGuild(data, self)
            if existing:
                guild._members = existing._members
                guild._channels = existing._channels or guild._channels
                guild._roles = existing._roles or guild._roles
            self._guilds[gid] = guild
            return

        if event == "GUILD_DELETE":
            gid = parse_id(data.get("id"))
            guild = self._guilds.pop(gid, None)
            if guild:
                self.dispatch("guild_remove", guild)
            return

        if event in ("CHANNEL_CREATE", "CHANNEL_UPDATE"):
            guild = self.get_guild(data["guild_id"]) if data.get("guild_id") else None
            ch = make_channel(data, guild=guild, bot=self)
            self._channels[ch.id] = ch
            if guild:
                guild._channels[ch.id] = ch
            return

        if event == "CHANNEL_DELETE":
            cid = parse_id(data.get("id"))
            ch = self._channels.pop(cid, None)
            if ch and ch.guild:
                ch.guild._channels.pop(cid, None)
            return

        if event in ("GUILD_ROLE_CREATE", "GUILD_ROLE_UPDATE"):
            guild = self.get_guild(data.get("guild_id"))
            role_data = data.get("role") or {}
            if guild and role_data.get("id"):
                role = FluxerRole(role_data, guild=guild)
                guild._roles[role.id] = role
            return

        if event == "GUILD_ROLE_DELETE":
            guild = self.get_guild(data.get("guild_id"))
            if guild:
                guild._roles.pop(parse_id(data.get("role_id")), None)
            return

        if event == "GUILD_MEMBER_ADD":
            guild = self.get_guild(data.get("guild_id"))
            if guild:
                mem = FluxerMember(data, guild=guild, bot=self)
                guild._members[mem.id] = mem
                guild.member_count = max(guild.member_count, len(guild._members))
                self._users[mem.id] = mem
                self.dispatch("member_join", mem)
            return

        if event == "GUILD_MEMBER_UPDATE":
            guild = self.get_guild(data.get("guild_id"))
            if guild:
                uid = parse_id((data.get("user") or {}).get("id"))
                before = guild.get_member(uid)
                after = FluxerMember(data, guild=guild, bot=self)
                guild._members[after.id] = after
                self._users[after.id] = after
                self.dispatch("member_update", before or after, after)
            return

        if event == "GUILD_MEMBER_REMOVE":
            guild = self.get_guild(data.get("guild_id"))
            uid = parse_id((data.get("user") or {}).get("id"))
            if guild:
                guild._members.pop(uid, None)
            self.dispatch("raw_member_remove", FluxerRawMemberRemoveEvent(data, self))
            return

        if event == "MESSAGE_CREATE":
            cid = parse_id(data.get("channel_id"))
            channel = self.get_channel(cid)
            guild = self.get_guild(data["guild_id"]) if data.get("guild_id") else None
            if channel is None:
                try:
                    channel = await self.fetch_channel(cid)
                except Exception:
                    channel = make_channel({"id": cid, "type": 0}, guild=guild, bot=self)
            msg = FluxerMessage(data, channel=channel, bot=self, guild=guild)
            # Route active modal replies / view replies first
            handled = await self.view_manager.handle_message(msg)
            if not handled:
                # Route prefixed commands to FluxerCommandTree
                await self.tree.dispatch_message(msg)
            self.dispatch("message", msg)
            return

        if event == "MESSAGE_UPDATE":
            cid = parse_id(data.get("channel_id"))
            channel = self.get_channel(cid)
            guild = self.get_guild(data["guild_id"]) if data.get("guild_id") else None
            if channel is None:
                return
            msg = FluxerMessage(data, channel=channel, bot=self, guild=guild)
            self.dispatch("message_edit", msg, msg)
            return

        if event == "MESSAGE_REACTION_ADD":
            raw_ev = FluxerRawReactionActionEvent(data, self)
            await self.view_manager.handle_reaction(raw_ev)
            self.dispatch("raw_reaction_add", raw_ev)
            return

        if event == "MESSAGE_REACTION_REMOVE":
            raw_ev = FluxerRawReactionActionEvent(data, self)
            self.dispatch("raw_reaction_remove", raw_ev)
            return

    # ── Lifecycle ────────────────────────────────────────────────────────────

    async def start(self, token: str) -> None:
        self._loop = asyncio.get_running_loop()
        self.http.token = token.strip()
        self._closed = False
        intent_bits = int(getattr(self.intents, "value", 0) or 0)
        self._gateway = FluxerGateway(self.http, self._handle_dispatch, intents=intent_bits)
        await self._gateway.run()

    async def close(self) -> None:
        self._closed = True
        if self._gateway:
            await self._gateway.close()
        await self.http.close()

    async def __aenter__(self) -> "FluxerBot":
        self._loop = asyncio.get_running_loop()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()
