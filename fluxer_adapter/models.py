"""
discord.py-compatible data models for Fluxer entities.

Every model sets ``platform = "fluxer"`` and ``_fluxer_type`` so
``utils.platform.is_member`` / ``is_text_channel`` / etc. work without
circular imports.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Dict, List, Optional, Sequence, Union

try:
    import discord
    Permissions = discord.Permissions
    Colour = discord.Colour
    Status = discord.Status
except ImportError:  # pragma: no cover
    discord = None  # type: ignore
    Permissions = None  # type: ignore
    Colour = None  # type: ignore
    Status = None  # type: ignore

logger = logging.getLogger(__name__)

FLUXER_EPOCH_MS = 1420070400000


def parse_id(value: Any) -> Union[int, str]:
    """Return numeric snowflakes as int (matching discord.py), else str."""
    if value is None:
        return 0
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if s.isdigit():
        return int(s)
    return s


def parse_iso_dt(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        s = str(value).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def snowflake_created_at(snowflake_id: Union[int, str]) -> Optional[datetime]:
    if not isinstance(snowflake_id, int) or snowflake_id <= 0:
        return None
    try:
        ts_ms = (snowflake_id >> 22) + FLUXER_EPOCH_MS
        return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    except Exception:
        return None


class FluxerAsset:
    """Minimal discord.Asset replacement."""

    platform = "fluxer"

    def __init__(self, url: str, key: str = ""):
        self.url = url
        self.key = key

    def __str__(self) -> str:
        return self.url

    def __repr__(self) -> str:
        return f"<FluxerAsset url={self.url!r}>"

    def with_size(self, size: int) -> "FluxerAsset":
        sep = "&" if "?" in self.url else "?"
        return FluxerAsset(f"{self.url}{sep}size={size}", self.key)

    def with_format(self, fmt: str) -> "FluxerAsset":
        return self

    def replace(self, **kwargs: Any) -> "FluxerAsset":
        return self

    async def read(self) -> bytes:
        raise NotImplementedError("FluxerAsset.read() is not implemented.")


class FluxerPublicFlags:
    def __init__(self, value: int = 0):
        self.value = int(value or 0)


class FluxerRole:
    """discord.Role-compatible model for Fluxer."""

    platform = "fluxer"
    _fluxer_type = "role"

    def __init__(self, data: Dict[str, Any], guild: Optional["FluxerGuild"] = None):
        self._data = data
        self.guild = guild
        self.id = parse_id(data.get("id"))
        self.name: str = str(data.get("name") or "")
        self.position: int = int(data.get("position") or 0)
        color_val = int(data.get("color") or 0)
        self.color = Colour(color_val) if Colour else color_val
        self.colour = self.color
        perm_val = int(data.get("permissions") or 0)
        self.permissions = Permissions(perm_val) if Permissions else perm_val
        self.hoist: bool = bool(data.get("hoist", False))
        self.managed: bool = bool(data.get("managed", False))
        self.mentionable: bool = bool(data.get("mentionable", False))
        self.icon: Optional[FluxerAsset] = None

    @property
    def mention(self) -> str:
        if self.guild and self.id == self.guild.id:
            return "@everyone"
        return f"<@&{self.id}>"

    def is_default(self) -> bool:
        return self.guild is not None and self.id == self.guild.id

    def is_assignable(self) -> bool:
        return not self.is_default() and not self.managed

    async def edit(self, **kwargs: Any) -> "FluxerRole":
        if not self.guild:
            return self
        payload: Dict[str, Any] = {}
        if "name" in kwargs:
            payload["name"] = kwargs["name"]
        if "color" in kwargs or "colour" in kwargs:
            c = kwargs.get("color", kwargs.get("colour"))
            payload["color"] = int(getattr(c, "value", c))
        if "permissions" in kwargs:
            p = kwargs["permissions"]
            payload["permissions"] = str(int(getattr(p, "value", p)))
        if "hoist" in kwargs:
            payload["hoist"] = bool(kwargs["hoist"])
        if "mentionable" in kwargs:
            payload["mentionable"] = bool(kwargs["mentionable"])
        data = await self.guild._bot.http.modify_guild_role(
            self.guild.id, self.id, payload, reason=kwargs.get("reason")
        )
        if data:
            self.__init__(data, guild=self.guild)
        return self

    async def delete(self, *, reason: Optional[str] = None) -> None:
        if self.guild:
            await self.guild._bot.http.delete_guild_role(
                self.guild.id, self.id, reason=reason
            )

    def __lt__(self, other: Any) -> bool:
        if isinstance(other, FluxerRole):
            return (self.position, self.id) < (other.position, other.id)
        return NotImplemented

    def __eq__(self, other: Any) -> bool:
        return isinstance(other, FluxerRole) and self.id == other.id

    def __hash__(self) -> int:
        return hash(self.id)

    def __str__(self) -> str:
        return self.name

    def __repr__(self) -> str:
        return f"<FluxerRole id={self.id!r} name={self.name!r}>"


class FluxerUser:
    """discord.User-compatible model for Fluxer."""

    platform = "fluxer"
    _fluxer_type = "user"

    def __init__(self, data: Dict[str, Any], bot: Any = None):
        self._data = data
        self._bot = bot
        self.id = parse_id(data.get("id"))
        self.name: str = str(data.get("username") or data.get("name") or "")
        self.username: str = self.name
        self.discriminator: str = str(data.get("discriminator") or "0")
        self.global_name: Optional[str] = data.get("global_name")
        self.bot: bool = bool(data.get("bot", False))
        self.public_flags = FluxerPublicFlags(data.get("public_flags", 0))
        self.created_at: Optional[datetime] = parse_iso_dt(
            data.get("created_at")
        ) or snowflake_created_at(self.id)

        avatar_val = data.get("avatar_url") or data.get("avatar")
        if avatar_val and isinstance(avatar_val, str):
            if avatar_val.startswith("http"):
                self.avatar: Optional[FluxerAsset] = FluxerAsset(avatar_val)
            else:
                self.avatar = FluxerAsset(avatar_val, key=avatar_val)
        else:
            self.avatar = None

    @property
    def display_name(self) -> str:
        return self.global_name or self.name

    @property
    def display_avatar(self) -> FluxerAsset:
        if self.avatar is not None:
            return self.avatar
        return FluxerAsset("")

    @property
    def default_avatar(self) -> FluxerAsset:
        return FluxerAsset("")

    @property
    def mention(self) -> str:
        return f"<@{self.id}>"

    @property
    def mutual_guilds(self) -> List["FluxerGuild"]:
        if not self._bot:
            return []
        return [
            g for g in self._bot.guilds if g.get_member(self.id) is not None
        ]

    async def create_dm(self) -> "FluxerDMChannel":
        if not self._bot:
            raise RuntimeError("Cannot create DM without bot reference.")
        data = await self._bot.http.create_dm(self.id)
        ch = FluxerDMChannel(data, bot=self._bot, recipient=self)
        self._bot._channels[ch.id] = ch
        return ch

    async def send(self, content: Any = None, **kwargs: Any) -> "FluxerMessage":
        dm = await self.create_dm()
        return await dm.send(content, **kwargs)

    def __eq__(self, other: Any) -> bool:
        return hasattr(other, "id") and other.id == self.id

    def __hash__(self) -> int:
        return hash(self.id)

    def __str__(self) -> str:
        return self.name

    def __repr__(self) -> str:
        return f"<FluxerUser id={self.id!r} name={self.name!r}>"


class FluxerMember(FluxerUser):
    """discord.Member-compatible model for Fluxer."""

    platform = "fluxer"
    _fluxer_type = "member"

    def __init__(
        self,
        data: Dict[str, Any],
        guild: "FluxerGuild",
        bot: Any = None,
    ):
        user_data = data.get("user") if isinstance(data.get("user"), dict) else data
        super().__init__(user_data, bot=bot or getattr(guild, "_bot", None))
        self._member_data = data
        self.guild = guild
        self.nick: Optional[str] = data.get("nick")
        self.joined_at: Optional[datetime] = parse_iso_dt(data.get("joined_at"))
        self.premium_since: Optional[datetime] = parse_iso_dt(data.get("premium_since"))
        self.pending: bool = bool(data.get("pending", False))
        self.timed_out_until: Optional[datetime] = parse_iso_dt(
            data.get("communication_disabled_until")
        )
        self._role_ids: List[Union[int, str]] = [
            parse_id(r) for r in (data.get("roles") or [])
        ]
        self.status = Status.offline if Status else "offline"
        self.activities: List[Any] = []
        g_avatar = data.get("avatar_url") or data.get("avatar")
        self.guild_avatar: Optional[FluxerAsset] = (
            FluxerAsset(g_avatar) if isinstance(g_avatar, str) and g_avatar else None
        )

    @property
    def display_name(self) -> str:
        return self.nick or self.global_name or self.name

    @property
    def display_avatar(self) -> FluxerAsset:
        return self.guild_avatar or self.avatar or FluxerAsset("")

    @property
    def roles(self) -> List[FluxerRole]:
        res: List[FluxerRole] = []
        default_role = self.guild.get_role(self.guild.id)
        if default_role:
            res.append(default_role)
        for rid in self._role_ids:
            role = self.guild.get_role(rid)
            if role and role not in res:
                res.append(role)
        res.sort(key=lambda r: r.position)
        return res

    @property
    def top_role(self) -> FluxerRole:
        rs = self.roles
        if rs:
            return rs[-1]
        return FluxerRole({"id": self.guild.id, "name": "@everyone", "position": 0}, self.guild)

    @property
    def guild_permissions(self) -> Any:
        if self.guild.owner_id and self.id == self.guild.owner_id:
            return Permissions.all() if Permissions else ~0
        bits = 0
        for r in self.roles:
            val = getattr(r.permissions, "value", r.permissions)
            bits |= int(val or 0)
        if Permissions:
            perms = Permissions(bits)
            if perms.administrator:
                return Permissions.all()
            return perms
        return bits

    def is_timed_out(self) -> bool:
        if not self.timed_out_until:
            return False
        return self.timed_out_until > datetime.now(timezone.utc)

    async def add_roles(self, *roles: Any, reason: Optional[str] = None, atomic: bool = True) -> None:
        for role in roles:
            rid = getattr(role, "id", role)
            await self.guild._bot.http.add_member_role(
                self.guild.id, self.id, rid, reason=reason
            )
            parsed = parse_id(rid)
            if parsed not in self._role_ids:
                self._role_ids.append(parsed)

    async def remove_roles(self, *roles: Any, reason: Optional[str] = None, atomic: bool = True) -> None:
        for role in roles:
            rid = getattr(role, "id", role)
            await self.guild._bot.http.remove_member_role(
                self.guild.id, self.id, rid, reason=reason
            )
            parsed = parse_id(rid)
            if parsed in self._role_ids:
                self._role_ids.remove(parsed)

    async def edit(self, **kwargs: Any) -> "FluxerMember":
        payload: Dict[str, Any] = {}
        if "nick" in kwargs:
            payload["nick"] = kwargs["nick"]
        if "roles" in kwargs:
            payload["roles"] = [str(getattr(r, "id", r)) for r in kwargs["roles"]]
        if "timed_out_until" in kwargs:
            dt = kwargs["timed_out_until"]
            payload["communication_disabled_until"] = dt.isoformat() if dt else None
        if payload:
            data = await self.guild._bot.http.modify_guild_member(
                self.guild.id, self.id, payload, reason=kwargs.get("reason")
            )
            if data:
                self.__init__(data, guild=self.guild, bot=self._bot)
        return self

    async def kick(self, *, reason: Optional[str] = None) -> None:
        await self.guild._bot.http.kick_member(self.guild.id, self.id, reason=reason)

    async def ban(self, *, delete_message_seconds: int = 0, reason: Optional[str] = None) -> None:
        await self.guild._bot.http.ban_member(
            self.guild.id, self.id, delete_message_seconds=delete_message_seconds, reason=reason
        )

    def __repr__(self) -> str:
        return f"<FluxerMember id={self.id!r} name={self.name!r} guild={self.guild.id!r}>"


class FluxerAttachment:
    """discord.Attachment-compatible model."""

    platform = "fluxer"

    def __init__(self, data: Dict[str, Any], bot: Any = None):
        self._data = data
        self._bot = bot
        self.id = parse_id(data.get("id"))
        self.filename: str = str(data.get("filename") or "attachment")
        self.size: int = int(data.get("size") or 0)
        self.url: str = str(data.get("url") or "")
        self.proxy_url: str = str(data.get("proxy_url") or self.url)
        self.content_type: Optional[str] = data.get("content_type")
        self.width: Optional[int] = data.get("width")
        self.height: Optional[int] = data.get("height")
        self.description: Optional[str] = data.get("description")

    async def read(self) -> bytes:
        if not self._bot:
            raise RuntimeError("Cannot read attachment without bot HTTP session.")
        session = await self._bot.http.ensure_session()
        async with session.get(self.url) as resp:
            resp.raise_for_status()
            return await resp.read()

    def is_spoiler(self) -> bool:
        return self.filename.startswith("SPOILER_")


class FluxerEmoji:
    """discord.Emoji / PartialEmoji-compatible model."""

    platform = "fluxer"

    def __init__(self, data: Any, guild: Optional["FluxerGuild"] = None):
        if isinstance(data, str):
            self.id = None
            self.name = data
            self.animated = False
        elif isinstance(data, dict):
            raw_id = data.get("id")
            self.id = parse_id(raw_id) if raw_id else None
            self.name = str(data.get("name") or "")
            self.animated = bool(data.get("animated", False))
        else:
            self.id = getattr(data, "id", None)
            self.name = str(getattr(data, "name", str(data)))
            self.animated = bool(getattr(data, "animated", False))
        self.guild = guild

    @property
    def is_custom_emoji(self) -> bool:
        return self.id is not None

    def is_unicode_emoji(self) -> bool:
        return self.id is None

    def __str__(self) -> str:
        if self.id is not None:
            prefix = "a" if self.animated else ""
            return f"<{prefix}:{self.name}:{self.id}>"
        return self.name

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, str):
            return str(self) == other or self.name == other
        return (
            hasattr(other, "name")
            and self.name == other.name
            and getattr(other, "id", None) == self.id
        )

    def __hash__(self) -> int:
        return hash((self.id, self.name))


class FluxerReaction:
    """discord.Reaction-compatible model."""

    platform = "fluxer"

    def __init__(self, data: Dict[str, Any], message: "FluxerMessage"):
        self.message = message
        self.emoji = FluxerEmoji(data.get("emoji") or {})
        self.count: int = int(data.get("count") or 1)
        self.me: bool = bool(data.get("me", False))

    def __str__(self) -> str:
        return str(self.emoji)


class FluxerMessageReference:
    def __init__(self, data: Dict[str, Any]):
        self.message_id = parse_id(data.get("message_id")) if data.get("message_id") else None
        self.channel_id = parse_id(data.get("channel_id")) if data.get("channel_id") else None
        self.guild_id = parse_id(data.get("guild_id")) if data.get("guild_id") else None
        self.resolved = None


class FluxerMessage:
    """discord.Message-compatible model."""

    platform = "fluxer"
    _fluxer_type = "message"

    def __init__(
        self,
        data: Dict[str, Any],
        channel: Any,
        bot: Any = None,
        guild: Optional["FluxerGuild"] = None,
    ):
        self._data = data
        self._bot = bot or getattr(channel, "_bot", None)
        self.channel = channel
        self.guild = guild or getattr(channel, "guild", None)
        self.id = parse_id(data.get("id"))
        self.content: str = str(data.get("content") or "")
        self.pinned: bool = bool(data.get("pinned", False))
        self.webhook_id = parse_id(data["webhook_id"]) if data.get("webhook_id") else None
        self.created_at: datetime = parse_iso_dt(data.get("timestamp")) or snowflake_created_at(self.id) or datetime.now(timezone.utc)
        self.edited_at: Optional[datetime] = parse_iso_dt(data.get("edited_timestamp"))
        self.attachments: List[FluxerAttachment] = [
            FluxerAttachment(a, bot=self._bot) for a in (data.get("attachments") or [])
        ]
        self.embeds: List[Any] = []
        for ed in data.get("embeds") or []:
            if discord is not None and isinstance(ed, dict):
                try:
                    self.embeds.append(discord.Embed.from_dict(ed))
                except Exception:
                    self.embeds.append(ed)
            else:
                self.embeds.append(ed)
        self.reactions: List[FluxerReaction] = [
            FluxerReaction(r, self) for r in (data.get("reactions") or [])
        ]
        ref_data = data.get("message_reference")
        self.reference: Optional[FluxerMessageReference] = (
            FluxerMessageReference(ref_data) if isinstance(ref_data, dict) else None
        )

        # Author
        author_data = data.get("author") or {}
        member_data = data.get("member")
        if self.guild and isinstance(member_data, dict):
            merged = dict(member_data)
            merged["user"] = author_data
            self.author: Union[FluxerMember, FluxerUser] = FluxerMember(
                merged, guild=self.guild, bot=self._bot
            )
            self.guild._members[self.author.id] = self.author
        elif self.guild and author_data.get("id"):
            cached = self.guild.get_member(parse_id(author_data["id"]))
            if cached:
                self.author = cached
            else:
                self.author = FluxerUser(author_data, bot=self._bot)
        else:
            self.author = FluxerUser(author_data, bot=self._bot)

        # Mentions
        self.mentions: List[Union[FluxerMember, FluxerUser]] = []
        for m in data.get("mentions") or []:
            if isinstance(m, dict):
                uid = parse_id(m.get("id"))
                member = self.guild.get_member(uid) if self.guild else None
                self.mentions.append(member or FluxerUser(m, bot=self._bot))

        self.role_mentions: List[FluxerRole] = []
        if self.guild:
            for rid in data.get("mention_roles") or []:
                role = self.guild.get_role(parse_id(rid))
                if role:
                    self.role_mentions.append(role)

    @property
    def jump_url(self) -> str:
        gid = self.guild.id if self.guild else "@me"
        return f"https://fluxer.local/channels/{gid}/{self.channel.id}/{self.id}"

    async def reply(self, content: Any = None, **kwargs: Any) -> "FluxerMessage":
        kwargs["reference"] = self
        return await self.channel.send(content, **kwargs)

    async def edit(self, **kwargs: Any) -> "FluxerMessage":
        content = kwargs.get("content")
        embed = kwargs.get("embed")
        embeds = kwargs.get("embeds")
        view = kwargs.get("view")
        if view is not None and self._bot and hasattr(self._bot, "view_manager"):
            legend, _ = self._bot.view_manager.render_view_text(view)
            if legend:
                content = f"{content}\n\n{legend}" if content else legend
        data = await self._bot.http.edit_message(
            self.channel.id,
            self.id,
            content=content,
            embed=embed,
            embeds=embeds,
            file=kwargs.get("file"),
            files=kwargs.get("files"),
            allowed_mentions=kwargs.get("allowed_mentions"),
        )
        if data:
            self.__init__(data, channel=self.channel, bot=self._bot, guild=self.guild)
        if view is not None and self._bot and hasattr(self._bot, "view_manager"):
            await self._bot.view_manager.attach_view(self, view)
        return self

    async def delete(self, *, delay: Optional[float] = None) -> None:
        if delay:
            import asyncio
            await asyncio.sleep(delay)
        await self._bot.http.delete_message(self.channel.id, self.id)

    async def add_reaction(self, emoji: Any) -> None:
        await self._bot.http.add_reaction(self.channel.id, self.id, emoji)

    async def remove_reaction(self, emoji: Any, member: Any = None) -> None:
        uid = None
        if member is not None:
            mid = getattr(member, "id", member)
            if self._bot.user and mid != self._bot.user.id:
                uid = mid
        await self._bot.http.remove_reaction(self.channel.id, self.id, emoji, user_id=uid)

    async def pin(self, *, reason: Optional[str] = None) -> None:
        await self._bot.http.pin_message(self.channel.id, self.id)
        self.pinned = True

    async def unpin(self, *, reason: Optional[str] = None) -> None:
        await self._bot.http.unpin_message(self.channel.id, self.id)
        self.pinned = False

    def __repr__(self) -> str:
        return f"<FluxerMessage id={self.id!r} channel={self.channel.id!r}>"


class FluxerWebhook:
    """discord.Webhook-compatible model."""

    platform = "fluxer"

    def __init__(self, data: Dict[str, Any], bot: Any = None):
        self._data = data
        self._bot = bot
        self.id = parse_id(data.get("id"))
        self.token: str = str(data.get("token") or "")
        self.name: str = str(data.get("name") or "")
        self.channel_id = parse_id(data.get("channel_id")) if data.get("channel_id") else None
        self.guild_id = parse_id(data.get("guild_id")) if data.get("guild_id") else None
        self.url: str = str(data.get("url") or "")

    async def send(self, content: Any = None, **kwargs: Any) -> Optional[FluxerMessage]:
        data = await self._bot.http.execute_webhook(
            self.id,
            self.token,
            content=content,
            username=kwargs.get("username"),
            avatar_url=kwargs.get("avatar_url"),
            embed=kwargs.get("embed"),
            embeds=kwargs.get("embeds"),
            file=kwargs.get("file"),
            files=kwargs.get("files"),
            wait=bool(kwargs.get("wait", False)),
        )
        if data and kwargs.get("wait"):
            ch = self._bot.get_channel(self.channel_id)
            return FluxerMessage(data, channel=ch, bot=self._bot)
        return None


class FluxerChannel:
    """Base discord.abc.GuildChannel / Messageable model for Fluxer."""

    platform = "fluxer"
    _fluxer_type = "channel"

    def __init__(
        self,
        data: Dict[str, Any],
        guild: Optional["FluxerGuild"] = None,
        bot: Any = None,
    ):
        self._data = data
        self.guild = guild
        self._bot = bot or (guild._bot if guild else None)
        self.id = parse_id(data.get("id"))
        self.name: str = str(data.get("name") or "")
        self.type: int = int(data.get("type") or 0)
        self.topic: Optional[str] = data.get("topic")
        self.position: int = int(data.get("position") or 0)
        self.nsfw: bool = bool(data.get("nsfw", False))
        self.parent_id = parse_id(data["parent_id"]) if data.get("parent_id") else None
        self.category_id = self.parent_id
        self.owner_id = parse_id(data["owner_id"]) if data.get("owner_id") else None
        self.threads: List["FluxerThread"] = []

    @property
    def mention(self) -> str:
        return f"<#{self.id}>"

    @property
    def parent(self) -> Optional["FluxerChannel"]:
        if self.guild and self.parent_id:
            return self.guild.get_channel(self.parent_id)
        return None

    def permissions_for(self, member: Any) -> Any:
        base = getattr(member, "guild_permissions", None)
        if base is not None:
            return base
        return Permissions.all() if Permissions else ~0

    async def send(
        self,
        content: Any = None,
        *,
        embed: Any = None,
        embeds: Optional[Sequence[Any]] = None,
        file: Any = None,
        files: Optional[Sequence[Any]] = None,
        view: Any = None,
        reference: Any = None,
        allowed_mentions: Any = None,
        suppress_embeds: bool = False,
        delete_after: Optional[float] = None,
        silent: bool = False,
        **kwargs: Any,
    ) -> FluxerMessage:
        text = str(content) if content is not None else None
        if view is not None and self._bot and hasattr(self._bot, "view_manager"):
            legend, _ = self._bot.view_manager.render_view_text(view)
            if legend:
                text = f"{text}\n\n{legend}" if text else legend

        flags = (1 << 12) if silent else None
        data = await self._bot.http.send_message(
            self.id,
            content=text,
            embed=embed,
            embeds=embeds,
            file=file,
            files=files,
            reference=reference,
            allowed_mentions=allowed_mentions,
            suppress_embeds=suppress_embeds,
            flags=flags,
        )
        msg = FluxerMessage(data or {}, channel=self, bot=self._bot, guild=self.guild)
        if view is not None and self._bot and hasattr(self._bot, "view_manager"):
            await self._bot.view_manager.attach_view(msg, view)
        if delete_after is not None:
            import asyncio
            async def _del() -> None:
                await asyncio.sleep(delete_after)
                try:
                    await msg.delete()
                except Exception:
                    pass
            asyncio.create_task(_del())
        return msg

    async def fetch_message(self, message_id: Union[int, str]) -> FluxerMessage:
        data = await self._bot.http.get_message(self.id, message_id)
        return FluxerMessage(data, channel=self, bot=self._bot, guild=self.guild)

    async def history(
        self,
        *,
        limit: Optional[int] = 100,
        before: Any = None,
        after: Any = None,
        around: Any = None,
        oldest_first: Optional[bool] = None,
    ) -> AsyncIterator[FluxerMessage]:
        remaining = limit
        cursor_before = getattr(before, "id", before) if before else None
        cursor_after = getattr(after, "id", after) if after else None

        while remaining is None or remaining > 0:
            batch_size = min(remaining, 100) if remaining is not None else 100
            raw_list = await self._bot.http.get_messages(
                self.id,
                limit=batch_size,
                before=cursor_before,
                after=cursor_after,
                around=getattr(around, "id", around) if around else None,
            )
            if not raw_list:
                break
            msgs = [
                FluxerMessage(d, channel=self, bot=self._bot, guild=self.guild)
                for d in raw_list
            ]
            for m in msgs:
                yield m
                if remaining is not None:
                    remaining -= 1
                    if remaining <= 0:
                        return
            cursor_before = msgs[-1].id
            if len(raw_list) < batch_size:
                break

    async def purge(
        self,
        *,
        limit: Optional[int] = 100,
        check: Any = None,
        before: Any = None,
        after: Any = None,
        reason: Optional[str] = None,
    ) -> List[FluxerMessage]:
        to_delete: List[FluxerMessage] = []
        async for msg in self.history(limit=limit, before=before, after=after):
            if check is None or check(msg):
                to_delete.append(msg)
        if not to_delete:
            return []
        for i in range(0, len(to_delete), 100):
            chunk = to_delete[i : i + 100]
            if len(chunk) >= 2:
                try:
                    await self._bot.http.bulk_delete_messages(
                        self.id, [m.id for m in chunk], reason=reason
                    )
                    continue
                except Exception:
                    pass
            for m in chunk:
                try:
                    await m.delete()
                except Exception:
                    pass
        return to_delete

    async def pins(self) -> List[FluxerMessage]:
        raw = await self._bot.http.get_pins(self.id)
        return [
            FluxerMessage(d, channel=self, bot=self._bot, guild=self.guild)
            for d in raw
        ]

    async def webhooks(self) -> List[FluxerWebhook]:
        raw = await self._bot.http.get_channel_webhooks(self.id)
        return [FluxerWebhook(d, bot=self._bot) for d in raw]

    async def create_webhook(
        self, *, name: str, avatar: Any = None, reason: Optional[str] = None
    ) -> FluxerWebhook:
        data = await self._bot.http.create_webhook(
            self.id, name=name, reason=reason
        )
        return FluxerWebhook(data, bot=self._bot)

    async def create_thread(
        self, *, name: str, message: Any = None, auto_archive_duration: int = 1440, **kwargs: Any
    ) -> "FluxerThread":
        """Create a thread if supported; otherwise fall back to returning self."""
        try:
            if message is not None:
                mid = getattr(message, "id", message)
                data = await self._bot.http.request(
                    "POST",
                    f"/channels/{self.id}/messages/{mid}/threads",
                    json_data={"name": name, "auto_archive_duration": auto_archive_duration},
                )
            else:
                data = await self._bot.http.request(
                    "POST",
                    f"/channels/{self.id}/threads",
                    json_data={"name": name, "auto_archive_duration": auto_archive_duration},
                )
            if data:
                th = FluxerThread(data, guild=self.guild, bot=self._bot)
                self.threads.append(th)
                if self.guild:
                    self.guild._threads[th.id] = th
                return th
        except Exception as exc:
            logger.debug("Fluxer create_thread failed on %s: %s; using channel fallback", self.id, exc)
        return self  # type: ignore[return-value]

    async def archived_threads(self, **kwargs: Any) -> AsyncIterator["FluxerThread"]:
        return
        yield  # pragma: no cover

    async def edit(self, **kwargs: Any) -> "FluxerChannel":
        payload: Dict[str, Any] = {}
        for key in ("name", "topic", "position", "nsfw"):
            if key in kwargs:
                payload[key] = kwargs[key]
        data = await self._bot.http.modify_channel(
            self.id, payload, reason=kwargs.get("reason")
        )
        if data:
            self.__init__(data, guild=self.guild, bot=self._bot)
        return self

    async def delete(self, *, reason: Optional[str] = None) -> None:
        await self._bot.http.delete_channel(self.id, reason=reason)

    def __eq__(self, other: Any) -> bool:
        return hasattr(other, "id") and other.id == self.id

    def __hash__(self) -> int:
        return hash(self.id)

    def __str__(self) -> str:
        return self.name

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__} id={self.id!r} name={self.name!r}>"


class FluxerTextChannel(FluxerChannel):
    _fluxer_type = "text_channel"


class FluxerDMChannel(FluxerChannel):
    _fluxer_type = "dm_channel"

    def __init__(self, data: Dict[str, Any], bot: Any = None, recipient: Any = None):
        super().__init__(data, guild=None, bot=bot)
        self.recipient = recipient


class FluxerCategoryChannel(FluxerChannel):
    _fluxer_type = "category_channel"


class FluxerVoiceChannel(FluxerChannel):
    _fluxer_type = "voice_channel"


class FluxerForumChannel(FluxerChannel):
    _fluxer_type = "forum_channel"


class FluxerThread(FluxerChannel):
    _fluxer_type = "thread"


def make_channel(
    data: Dict[str, Any], guild: Optional["FluxerGuild"] = None, bot: Any = None
) -> FluxerChannel:
    ctype = int(data.get("type") or 0)
    if ctype == 1:
        return FluxerDMChannel(data, bot=bot)
    if ctype == 2:
        return FluxerVoiceChannel(data, guild=guild, bot=bot)
    if ctype == 4:
        return FluxerCategoryChannel(data, guild=guild, bot=bot)
    if ctype in (10, 11, 12):
        return FluxerThread(data, guild=guild, bot=bot)
    if ctype == 15:
        return FluxerForumChannel(data, guild=guild, bot=bot)
    return FluxerTextChannel(data, guild=guild, bot=bot)


class FluxerGuild:
    """discord.Guild-compatible model for Fluxer."""

    platform = "fluxer"
    _fluxer_type = "guild"

    def __init__(self, data: Dict[str, Any], bot: Any):
        self._data = data
        self._bot = bot
        self.id = parse_id(data.get("id"))
        self.name: str = str(data.get("name") or "")
        self.owner_id = parse_id(data["owner_id"]) if data.get("owner_id") else None
        self.member_count: int = int(data.get("member_count") or data.get("approximate_member_count") or 0)
        self.features: List[str] = list(data.get("features") or [])
        self.filesize_limit: int = int(data.get("max_upload_size") or 25 * 1024 * 1024)
        self.created_at: Optional[datetime] = parse_iso_dt(data.get("created_at")) or snowflake_created_at(self.id)
        icon_val = data.get("icon_url") or data.get("icon")
        self.icon: Optional[FluxerAsset] = (
            FluxerAsset(icon_val) if isinstance(icon_val, str) and icon_val else None
        )
        self.chunked: bool = False

        self._roles: Dict[Union[int, str], FluxerRole] = {}
        self._channels: Dict[Union[int, str], FluxerChannel] = {}
        self._threads: Dict[Union[int, str], FluxerThread] = {}
        self._members: Dict[Union[int, str], FluxerMember] = {}
        self._emojis: Dict[Union[int, str], FluxerEmoji] = {}

        for r in data.get("roles") or []:
            role = FluxerRole(r, guild=self)
            self._roles[role.id] = role
        for c in data.get("channels") or []:
            ch = make_channel(c, guild=self, bot=bot)
            self._channels[ch.id] = ch
            bot._channels[ch.id] = ch
        for t in data.get("threads") or []:
            th = FluxerThread(t, guild=self, bot=bot)
            self._threads[th.id] = th
            bot._channels[th.id] = th
        for m in data.get("members") or []:
            mem = FluxerMember(m, guild=self, bot=bot)
            self._members[mem.id] = mem
            bot._users[mem.id] = mem
        for e in data.get("emojis") or []:
            em = FluxerEmoji(e, guild=self)
            if em.id is not None:
                self._emojis[em.id] = em

    @property
    def me(self) -> Optional[FluxerMember]:
        if self._bot.user is None:
            return None
        mem = self._members.get(self._bot.user.id)
        if mem:
            return mem
        return FluxerMember(
            {"user": {"id": self._bot.user.id, "username": self._bot.user.name, "bot": True}, "roles": []},
            guild=self,
            bot=self._bot,
        )

    @property
    def roles(self) -> List[FluxerRole]:
        return sorted(self._roles.values(), key=lambda r: r.position)

    @property
    def channels(self) -> List[FluxerChannel]:
        return list(self._channels.values())

    @property
    def text_channels(self) -> List[FluxerTextChannel]:
        return [c for c in self._channels.values() if isinstance(c, FluxerTextChannel)]

    @property
    def voice_channels(self) -> List[FluxerVoiceChannel]:
        return [c for c in self._channels.values() if isinstance(c, FluxerVoiceChannel)]

    @property
    def threads(self) -> List[FluxerThread]:
        return list(self._threads.values())

    @property
    def members(self) -> List[FluxerMember]:
        return list(self._members.values())

    def get_role(self, role_id: Any) -> Optional[FluxerRole]:
        return self._roles.get(parse_id(role_id))

    async def fetch_roles(self) -> List[FluxerRole]:
        raw = await self._bot.http.get_guild_roles(self.id)
        self._roles = {}
        for r in raw:
            role = FluxerRole(r, guild=self)
            self._roles[role.id] = role
        return self.roles

    async def create_role(self, **kwargs: Any) -> FluxerRole:
        payload: Dict[str, Any] = {}
        if "name" in kwargs:
            payload["name"] = str(kwargs["name"])
        if "color" in kwargs or "colour" in kwargs:
            c = kwargs.get("color", kwargs.get("colour"))
            payload["color"] = int(getattr(c, "value", c))
        if "permissions" in kwargs:
            p = kwargs["permissions"]
            payload["permissions"] = str(int(getattr(p, "value", p)))
        if "hoist" in kwargs:
            payload["hoist"] = bool(kwargs["hoist"])
        if "mentionable" in kwargs:
            payload["mentionable"] = bool(kwargs["mentionable"])
        data = await self._bot.http.create_guild_role(
            self.id, payload, reason=kwargs.get("reason")
        )
        role = FluxerRole(data, guild=self)
        self._roles[role.id] = role
        return role

    def get_channel(self, channel_id: Any) -> Optional[FluxerChannel]:
        return self._channels.get(parse_id(channel_id))

    def get_thread(self, thread_id: Any) -> Optional[FluxerThread]:
        return self._threads.get(parse_id(thread_id))

    def get_channel_or_thread(self, channel_id: Any) -> Optional[FluxerChannel]:
        cid = parse_id(channel_id)
        return self._channels.get(cid) or self._threads.get(cid)

    async def fetch_channel(self, channel_id: Any) -> FluxerChannel:
        data = await self._bot.http.get_channel(channel_id)
        ch = make_channel(data, guild=self, bot=self._bot)
        if isinstance(ch, FluxerThread):
            self._threads[ch.id] = ch
        else:
            self._channels[ch.id] = ch
        self._bot._channels[ch.id] = ch
        return ch

    async def create_text_channel(self, name: str, **kwargs: Any) -> FluxerTextChannel:
        payload: Dict[str, Any] = {"name": name, "type": 0}
        if "topic" in kwargs and kwargs["topic"] is not None:
            payload["topic"] = kwargs["topic"]
        if "category" in kwargs and kwargs["category"] is not None:
            payload["parent_id"] = str(getattr(kwargs["category"], "id", kwargs["category"]))
        if "nsfw" in kwargs:
            payload["nsfw"] = bool(kwargs["nsfw"])
        data = await self._bot.http.create_guild_channel(
            self.id, payload, reason=kwargs.get("reason")
        )
        ch = make_channel(data, guild=self, bot=self._bot)
        self._channels[ch.id] = ch
        self._bot._channels[ch.id] = ch
        return ch  # type: ignore[return-value]

    def get_member(self, user_id: Any) -> Optional[FluxerMember]:
        return self._members.get(parse_id(user_id))

    async def fetch_member(self, user_id: Any) -> FluxerMember:
        data = await self._bot.http.get_guild_member(self.id, user_id)
        mem = FluxerMember(data, guild=self, bot=self._bot)
        self._members[mem.id] = mem
        self._bot._users[mem.id] = mem
        return mem

    def get_emoji(self, emoji_id: Any) -> Optional[FluxerEmoji]:
        return self._emojis.get(parse_id(emoji_id))

    async def chunk(self, *, cache: bool = True) -> List[FluxerMember]:
        try:
            raw = await self._bot.http.get_guild_members(self.id, limit=1000)
            for m in raw:
                mem = FluxerMember(m, guild=self, bot=self._bot)
                if cache:
                    self._members[mem.id] = mem
                    self._bot._users[mem.id] = mem
            self.chunked = True
            if self.member_count < len(self._members):
                self.member_count = len(self._members)
        except Exception as exc:
            logger.debug("Fluxer guild.chunk failed for %s: %s", self.id, exc)
        return self.members

    def get_scheduled_event(self, event_id: Any) -> None:
        return None

    async def fetch_scheduled_event(self, event_id: Any) -> None:
        return None

    async def create_scheduled_event(self, **kwargs: Any) -> None:
        return None

    def __eq__(self, other: Any) -> bool:
        return hasattr(other, "id") and other.id == self.id

    def __hash__(self) -> int:
        return hash(self.id)

    def __str__(self) -> str:
        return self.name

    def __repr__(self) -> str:
        return f"<FluxerGuild id={self.id!r} name={self.name!r}>"


class FluxerRawReactionActionEvent:
    platform = "fluxer"

    def __init__(self, data: Dict[str, Any], bot: Any):
        self.guild_id = parse_id(data["guild_id"]) if data.get("guild_id") else None
        self.channel_id = parse_id(data["channel_id"]) if data.get("channel_id") else None
        self.message_id = parse_id(data["message_id"]) if data.get("message_id") else None
        self.user_id = parse_id(data["user_id"]) if data.get("user_id") else None
        self.emoji = FluxerEmoji(data.get("emoji") or {})
        self.member: Optional[FluxerMember] = None
        if self.guild_id and isinstance(data.get("member"), dict):
            guild = bot.get_guild(self.guild_id)
            if guild:
                self.member = FluxerMember(data["member"], guild=guild, bot=bot)
                guild._members[self.member.id] = self.member
        elif self.guild_id and self.user_id:
            guild = bot.get_guild(self.guild_id)
            if guild:
                self.member = guild.get_member(self.user_id)


class FluxerRawMemberRemoveEvent:
    platform = "fluxer"

    def __init__(self, data: Dict[str, Any], bot: Any):
        self.guild_id = parse_id(data["guild_id"]) if data.get("guild_id") else None
        user_data = data.get("user") or {}
        self.user = FluxerUser(user_data, bot=bot)
