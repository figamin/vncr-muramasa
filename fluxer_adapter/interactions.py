"""
Interactions, Views, Modals, and Command Tree emulation for Fluxer.

Because Fluxer does not natively support Discord application command trees,
ephemeral replies, buttons, select menus, or modals, this module provides:
- ``FluxerCommandTree``: indexes every ``@app_commands.command`` and nested
  ``app_commands.Group`` from Muramasa's cogs and dispatches them via text
  commands (default prefixes ``/`` and ``!``).
- ``FluxerViewManager``: renders ``discord.ui.View`` Buttons and Select Menus
  as numbered emoji legends, dispatches callbacks from reactions or replies,
  supports persistent views and ``DynamicItem`` (e.g. ``UndoLogButton``), and
  emulates ``discord.ui.Modal`` via guided multi-field text prompts.
- ``FluxerInteraction`` / ``FluxerInteractionResponse`` / ``FluxerFollowup``:
  matches the ``discord.Interaction`` surface used across all 19 cogs.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
import shlex
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union, get_args, get_origin, get_type_hints

import discord
from discord import app_commands

from .models import FluxerChannel, FluxerGuild, FluxerMember, FluxerMessage, FluxerRole, FluxerUser, parse_id

logger = logging.getLogger(__name__)

NUMBER_EMOJIS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]
MAX_REACTIONS = 10


def _clean_mention_id(raw: str) -> Optional[int]:
    m = re.match(r"^<(?:@!?|@&|#)(\d+)>$", raw.strip())
    if m:
        return int(m.group(1))
    if raw.strip().isdigit():
        return int(raw.strip())
    return None


def _get_item_emoji_str(item: Any) -> Optional[str]:
    em = getattr(item, "emoji", None)
    if em is None:
        return None
    return str(em)


def _get_item_label(item: Any) -> str:
    label = getattr(item, "label", None)
    if label:
        return str(label)
    placeholder = getattr(item, "placeholder", None)
    if placeholder:
        return str(placeholder)
    custom_id = getattr(item, "custom_id", None)
    if custom_id:
        return str(custom_id)
    return "Action"


class _ActiveViewSession:
    def __init__(
        self,
        view: discord.ui.View,
        message: FluxerMessage,
        bindings: List[Tuple[str, Any]],
    ):
        self.view = view
        self.message = message
        self.bindings = bindings  # [(emoji_or_key, item), ...]


class _ActiveModalSession:
    def __init__(
        self,
        interaction: "FluxerInteraction",
        modal: discord.ui.Modal,
        inputs: List[discord.ui.TextInput],
        user_id: Union[int, str],
        channel_id: Union[int, str],
    ):
        self.interaction = interaction
        self.modal = modal
        self.inputs = inputs
        self.index = 0
        self.user_id = user_id
        self.channel_id = channel_id


class FluxerViewManager:
    """Tracks interactive views, persistent views, dynamic items, and modal sessions."""

    def __init__(self, bot: Any):
        self.bot = bot
        self._sessions: Dict[Union[int, str], _ActiveViewSession] = {}
        self._persistent_views: List[discord.ui.View] = []
        self._dynamic_items: List[Any] = []
        self._modals: Dict[Tuple[Union[int, str], Union[int, str]], _ActiveModalSession] = {}

    def register_persistent_view(self, view: discord.ui.View) -> None:
        self._persistent_views.append(view)

    def register_dynamic_items(self, *items: Any) -> None:
        for item in items:
            if item not in self._dynamic_items:
                self._dynamic_items.append(item)

    def render_view_text(
        self, view: discord.ui.View
    ) -> Tuple[str, List[Tuple[str, Any]]]:
        """Render Buttons and Select Menus into a text legend + emoji bindings."""
        lines: List[str] = []
        bindings: List[Tuple[str, Any]] = []
        emoji_idx = 0

        for child in getattr(view, "children", []):
            if getattr(child, "disabled", False):
                continue

            if isinstance(child, discord.ui.DynamicItem):
                inner = child.item
                if getattr(inner, "disabled", False):
                    continue
                em = _get_item_emoji_str(inner)
                if not em and emoji_idx < len(NUMBER_EMOJIS):
                    em = NUMBER_EMOJIS[emoji_idx]
                    emoji_idx += 1
                label = _get_item_label(inner)
                if em:
                    lines.append(f"{em} {label}")
                    bindings.append((em, child))
                continue

            if isinstance(child, discord.ui.Button):
                if getattr(child, "url", None):
                    lines.append(f"🔗 {_get_item_label(child)}: {child.url}")
                    continue
                em = _get_item_emoji_str(child)
                if not em and emoji_idx < len(NUMBER_EMOJIS):
                    em = NUMBER_EMOJIS[emoji_idx]
                    emoji_idx += 1
                label = _get_item_label(child)
                if em:
                    lines.append(f"{em} {label}")
                    bindings.append((em, child))
                continue

            if isinstance(child, discord.ui.Select):
                placeholder = getattr(child, "placeholder", None) or "Select an option"
                lines.append(f"**{placeholder}** (reply with number or label):")
                for opt_i, opt in enumerate(getattr(child, "options", []), start=1):
                    opt_em = str(opt.emoji) if opt.emoji else ""
                    key = opt_em or (NUMBER_EMOJIS[emoji_idx] if emoji_idx < len(NUMBER_EMOJIS) else str(opt_i))
                    if not opt_em and emoji_idx < len(NUMBER_EMOJIS):
                        emoji_idx += 1
                    desc = f" — {opt.description}" if getattr(opt, "description", None) else ""
                    lines.append(f"  {opt_i}. {key} {opt.label}{desc}")
                    bindings.append((key, (child, opt.value)))

        return ("\n".join(lines), bindings)

    async def attach_view(self, message: FluxerMessage, view: discord.ui.View) -> None:
        """Bind a View to a sent message and best-effort add reaction triggers."""
        _, bindings = self.render_view_text(view)
        if not bindings:
            return
        self._sessions[message.id] = _ActiveViewSession(view, message, bindings)
        added = 0
        for key, _ in bindings:
            if added >= MAX_REACTIONS:
                break
            try:
                await message.add_reaction(key)
                added += 1
            except Exception as exc:
                logger.debug("Could not add reaction %s to message %s: %s", key, message.id, exc)

    async def _invoke_item(
        self,
        item_or_tuple: Any,
        message: FluxerMessage,
        user: Union[FluxerMember, FluxerUser],
        *,
        custom_id: Optional[str] = None,
    ) -> bool:
        interaction = FluxerInteraction(
            bot=self.bot,
            user=user,
            channel=message.channel,
            guild=message.guild,
            message=message,
            data={"custom_id": custom_id or getattr(item_or_tuple, "custom_id", "")},
        )
        try:
            if isinstance(item_or_tuple, tuple):
                select_item, chosen_value = item_or_tuple
                select_item._values = [str(chosen_value)]
                await select_item.callback(interaction)
                return True

            if isinstance(item_or_tuple, discord.ui.DynamicItem):
                await item_or_tuple.callback(interaction)
                return True

            await item_or_tuple.callback(interaction)
            return True
        except Exception as exc:
            logger.error("Error in Fluxer view callback: %s", exc, exc_info=True)
            if not interaction.response.is_done():
                try:
                    await interaction.response.send_message(
                        f"An error occurred: {exc}", ephemeral=True
                    )
                except Exception:
                    pass
            return True

    async def handle_reaction(self, raw_event: Any) -> bool:
        """Route a raw reaction event to an active View session if one matches."""
        if not raw_event.message_id or not raw_event.user_id:
            return False
        if self.bot.user and raw_event.user_id == self.bot.user.id:
            return False

        session = self._sessions.get(raw_event.message_id)
        if not session:
            return False

        emoji_str = str(raw_event.emoji)
        matched = None
        for key, item in session.bindings:
            if key == emoji_str or (
                getattr(raw_event.emoji, "name", None)
                and key == raw_event.emoji.name
            ):
                matched = item
                break
        if matched is None:
            return False

        guild = self.bot.get_guild(raw_event.guild_id) if raw_event.guild_id else None
        user = (
            raw_event.member
            or (guild.get_member(raw_event.user_id) if guild else None)
            or self.bot.get_user(raw_event.user_id)
            or FluxerUser({"id": raw_event.user_id, "username": str(raw_event.user_id)}, bot=self.bot)
        )
        return await self._invoke_item(matched, session.message, user)

    async def start_modal(
        self, interaction: "FluxerInteraction", modal: discord.ui.Modal
    ) -> None:
        """Emulate a Discord Modal via sequential text prompts in the channel."""
        inputs: List[discord.ui.TextInput] = [
            c for c in getattr(modal, "children", []) if isinstance(c, discord.ui.TextInput)
        ]
        if not inputs:
            await modal.on_submit(interaction)
            return

        key = (interaction.channel.id, interaction.user.id)
        session = _ActiveModalSession(
            interaction=interaction,
            modal=modal,
            inputs=inputs,
            user_id=interaction.user.id,
            channel_id=interaction.channel.id,
        )
        self._modals[key] = session
        first = inputs[0]
        title = getattr(modal, "title", "Form")
        await interaction.channel.send(
            f"**{title}** — reply with **{first.label}**"
            + (f" ({first.placeholder})" if first.placeholder else "")
            + "\n*(Type `cancel` to abort.)*"
        )

    async def handle_message(self, message: FluxerMessage) -> bool:
        """Handle active modal replies or text replies to view messages."""
        if message.author.bot:
            return False

        # 1. Active modal prompt for this (channel, user)
        modal_key = (message.channel.id, message.author.id)
        modal_session = self._modals.get(modal_key)
        if modal_session is not None:
            content = (message.content or "").strip()
            if content.lower() == "cancel":
                del self._modals[modal_key]
                await message.channel.send("Form cancelled.")
                return True

            current_input = modal_session.inputs[modal_session.index]
            current_input._value = content
            modal_session.index += 1

            if modal_session.index < len(modal_session.inputs):
                nxt = modal_session.inputs[modal_session.index]
                await message.channel.send(
                    f"Reply with **{nxt.label}**"
                    + (f" ({nxt.placeholder})" if nxt.placeholder else "")
                    + "\n*(Type `cancel` to abort.)*"
                )
                return True

            del self._modals[modal_key]
            try:
                await modal_session.modal.on_submit(modal_session.interaction)
            except Exception as exc:
                logger.error("Error in Fluxer modal on_submit: %s", exc, exc_info=True)
                await message.channel.send(f"Failed to submit form: {exc}")
            return True

        # 2. Reply targeting an active view message (number or label)
        if message.reference and message.reference.message_id:
            session = self._sessions.get(message.reference.message_id)
            if session:
                text = (message.content or "").strip()
                if text.isdigit():
                    idx = int(text) - 1
                    if 0 <= idx < len(session.bindings):
                        _, target = session.bindings[idx]
                        return await self._invoke_item(target, session.message, message.author)
                lowered = text.lower()
                for _, target in session.bindings:
                    if isinstance(target, tuple):
                        _, val = target
                        if str(val).lower() == lowered:
                            return await self._invoke_item(target, session.message, message.author)
                    elif _get_item_label(target).lower() == lowered:
                        return await self._invoke_item(target, session.message, message.author)

        return False


class FluxerInteractionResponse:
    """discord.InteractionResponse-compatible helper for Fluxer."""

    def __init__(self, interaction: "FluxerInteraction"):
        self._interaction = interaction
        self._done = False
        self._deferred = False
        self._ephemeral = False

    def is_done(self) -> bool:
        return self._done

    async def defer(self, *, ephemeral: bool = False, thinking: bool = True) -> None:
        self._done = True
        self._deferred = True
        self._ephemeral = ephemeral

    async def send_message(
        self,
        content: Any = None,
        *,
        embed: Any = None,
        embeds: Optional[Sequence[Any]] = None,
        file: Any = None,
        files: Optional[Sequence[Any]] = None,
        view: Any = None,
        ephemeral: bool = False,
        allowed_mentions: Any = None,
        delete_after: Optional[float] = None,
        silent: bool = False,
        suppress_embeds: bool = False,
        **kwargs: Any,
    ) -> Optional[FluxerMessage]:
        self._done = True
        self._ephemeral = ephemeral
        msg = await self._interaction._deliver(
            content=content,
            embed=embed,
            embeds=embeds,
            file=file,
            files=files,
            view=view,
            ephemeral=ephemeral,
            allowed_mentions=allowed_mentions,
            delete_after=delete_after,
            silent=silent,
            suppress_embeds=suppress_embeds,
        )
        self._interaction._original_message = msg
        return msg

    async def edit_message(
        self,
        *,
        content: Any = None,
        embed: Any = None,
        embeds: Optional[Sequence[Any]] = None,
        view: Any = None,
        attachments: Any = None,
        **kwargs: Any,
    ) -> Optional[FluxerMessage]:
        self._done = True
        target = self._interaction.message or self._interaction._original_message
        if target is not None:
            return await target.edit(content=content, embed=embed, embeds=embeds, view=view)
        return await self._interaction._deliver(
            content=content, embed=embed, embeds=embeds, view=view
        )

    async def send_modal(self, modal: discord.ui.Modal) -> None:
        self._done = True
        await self._interaction.client.view_manager.start_modal(
            self._interaction, modal
        )


class FluxerFollowup:
    """discord.Webhook (interaction.followup)-compatible helper for Fluxer."""

    def __init__(self, interaction: "FluxerInteraction"):
        self._interaction = interaction

    async def send(
        self,
        content: Any = None,
        *,
        embed: Any = None,
        embeds: Optional[Sequence[Any]] = None,
        file: Any = None,
        files: Optional[Sequence[Any]] = None,
        view: Any = None,
        ephemeral: bool = False,
        allowed_mentions: Any = None,
        wait: bool = False,
        delete_after: Optional[float] = None,
        silent: bool = False,
        suppress_embeds: bool = False,
        **kwargs: Any,
    ) -> Optional[FluxerMessage]:
        msg = await self._interaction._deliver(
            content=content,
            embed=embed,
            embeds=embeds,
            file=file,
            files=files,
            view=view,
            ephemeral=ephemeral,
            allowed_mentions=allowed_mentions,
            delete_after=delete_after,
            silent=silent,
            suppress_embeds=suppress_embeds,
        )
        if self._interaction._original_message is None:
            self._interaction._original_message = msg
        return msg


class FluxerInteraction:
    """discord.Interaction-compatible object for Fluxer command & view execution."""

    platform = "fluxer"
    _fluxer_type = "interaction"

    def __init__(
        self,
        bot: Any,
        user: Union[FluxerMember, FluxerUser],
        channel: FluxerChannel,
        guild: Optional[FluxerGuild] = None,
        message: Optional[FluxerMessage] = None,
        command: Any = None,
        data: Optional[Dict[str, Any]] = None,
    ):
        self.client = bot
        self.user = user
        self.channel = channel
        self.guild = guild
        self.guild_id = guild.id if guild else None
        self.message = message
        self.command = command
        self.data = data or {}
        self.type = discord.InteractionType.application_command if command else discord.InteractionType.component
        self.response = FluxerInteractionResponse(self)
        self.followup = FluxerFollowup(self)
        self._original_message: Optional[FluxerMessage] = None
        self._ephemeral_mode = os.getenv("FLUXER_EPHEMERAL_MODE", "dm_fallback").strip().lower()

    async def _deliver(
        self,
        *,
        content: Any = None,
        embed: Any = None,
        embeds: Optional[Sequence[Any]] = None,
        file: Any = None,
        files: Optional[Sequence[Any]] = None,
        view: Any = None,
        ephemeral: bool = False,
        allowed_mentions: Any = None,
        delete_after: Optional[float] = None,
        silent: bool = False,
        suppress_embeds: bool = False,
    ) -> FluxerMessage:
        # Ephemeral replies attempt DM when mode is dm_fallback and not a view in-channel
        if ephemeral and self._ephemeral_mode == "dm_fallback" and self.guild is not None:
            try:
                return await self.user.send(
                    content,
                    embed=embed,
                    embeds=embeds,
                    file=file,
                    files=files,
                    view=view,
                    allowed_mentions=allowed_mentions,
                    suppress_embeds=suppress_embeds,
                )
            except Exception as exc:
                logger.debug("Fluxer DM fallback failed for user %s: %s; sending in channel", self.user.id, exc)

        return await self.channel.send(
            content,
            embed=embed,
            embeds=embeds,
            file=file,
            files=files,
            view=view,
            allowed_mentions=allowed_mentions,
            delete_after=delete_after,
            silent=silent,
            suppress_embeds=suppress_embeds,
        )

    async def original_response(self) -> Optional[FluxerMessage]:
        return self._original_message

    async def edit_original_response(
        self,
        *,
        content: Any = None,
        embed: Any = None,
        embeds: Optional[Sequence[Any]] = None,
        file: Any = None,
        files: Optional[Sequence[Any]] = None,
        view: Any = None,
        **kwargs: Any,
    ) -> Optional[FluxerMessage]:
        if self._original_message is not None:
            return await self._original_message.edit(
                content=content,
                embed=embed,
                embeds=embeds,
                file=file,
                files=files,
                view=view,
            )
        msg = await self._deliver(
            content=content,
            embed=embed,
            embeds=embeds,
            file=file,
            files=files,
            view=view,
            ephemeral=self.response._ephemeral,
        )
        self._original_message = msg
        return msg

    async def delete_original_response(self) -> None:
        if self._original_message is not None:
            await self._original_message.delete()
            self._original_message = None


class FluxerCommandTree:
    """Indexes discord.app_commands trees and dispatches them via text messages."""

    def __init__(self, bot: Any, prefixes: Optional[Sequence[str]] = None):
        self.bot = bot
        self._commands: Dict[str, Any] = {}
        self._error_handler: Any = None
        if prefixes is not None:
            self.prefixes = list(prefixes)
        else:
            raw = os.getenv("FLUXER_COMMAND_PREFIXES", "/,!")
            self.prefixes = [p for p in (s.strip() for s in raw.split(",")) if p] or ["/", "!"]

    def add_command(self, command: Any, *, guild: Any = None, guilds: Any = None, override: bool = False) -> None:
        name = command.name.lower()
        if not override and name in self._commands:
            logger.debug("FluxerCommandTree overwriting command: %s", name)
        self._commands[name] = command

    def remove_command(self, name: str, *, guild: Any = None, type: Any = None) -> Any:
        return self._commands.pop(name.lower(), None)

    def get_command(self, name: str, *, guild: Any = None, type: Any = None) -> Any:
        return self._commands.get(name.lower())

    def get_commands(self, *, guild: Any = None, type: Any = None) -> List[Any]:
        return list(self._commands.values())

    def error(self, coro: Any) -> Any:
        self._error_handler = coro
        return coro

    async def on_error(self, interaction: FluxerInteraction, error: Exception) -> None:
        if self._error_handler:
            await self._error_handler(interaction, error)
        else:
            logger.error(
                "Unhandled Fluxer command error in /%s: %s",
                getattr(interaction.command, "qualified_name", "?"),
                error,
                exc_info=True,
            )

    async def sync(self, *, guild: Any = None) -> List[Any]:
        """Fluxer commands are dispatched from text messages; return indexed list."""
        return self.get_commands()

    def _resolve_command(self, tokens: List[str]) -> Tuple[Optional[Any], List[str]]:
        if not tokens:
            return None, []
        node = self._commands.get(tokens[0].lower())
        if node is None:
            return None, []
        idx = 1
        while isinstance(node, app_commands.Group) and idx < len(tokens):
            sub = node.get_command(tokens[idx].lower())
            if sub is None:
                break
            node = sub
            idx += 1
        return node, tokens[idx:]

    def _format_usage(self, cmd: Any, prefix: str = "/") -> str:
        if isinstance(cmd, app_commands.Group):
            subs = ", ".join(c.name for c in cmd.commands)
            return f"**{prefix}{cmd.qualified_name}** — subcommands: {subs}"
        params = []
        for p in getattr(cmd, "parameters", []):
            if p.required:
                params.append(f"<{p.name}>")
            else:
                params.append(f"[{p.name}]")
        usage = f"{prefix}{cmd.qualified_name} " + " ".join(params)
        desc = getattr(cmd, "description", "")
        return f"Usage: `{usage.strip()}`" + (f"\n{desc}" if desc else "")

    async def _coerce_value(
        self, raw: str, param: Any, message: FluxerMessage, hint: Any
    ) -> Any:
        # Handle Choice list
        choices = getattr(param, "choices", None)
        if choices:
            for ch in choices:
                if raw.lower() == ch.name.lower() or str(ch.value).lower() == raw.lower():
                    return ch.value

        # Unwrap Optional / Union / Range / Transform
        origin = get_origin(hint)
        if origin is Union:
            args = [a for a in get_args(hint) if a is not type(None)]
            if args:
                hint = args[0]

        if isinstance(hint, type) and issubclass(hint, app_commands.Choice):
            return raw

        param_type = getattr(param, "type", None)
        if param_type == discord.AppCommandOptionType.integer or hint is int:
            return int(raw)
        if param_type == discord.AppCommandOptionType.number or hint is float:
            return float(raw)
        if param_type == discord.AppCommandOptionType.boolean or hint is bool:
            low = raw.lower()
            if low in ("true", "1", "yes", "y", "on"):
                return True
            if low in ("false", "0", "no", "n", "off"):
                return False
            raise ValueError(f"Expected boolean for `{param.name}`, got `{raw}`.")
        if param_type == discord.AppCommandOptionType.user or hint in (discord.Member, discord.User):
            uid = _clean_mention_id(raw)
            if uid is not None:
                if message.guild:
                    mem = message.guild.get_member(uid)
                    if mem:
                        return mem
                usr = self.bot.get_user(uid)
                if usr:
                    return usr
                if message.guild:
                    try:
                        return await message.guild.fetch_member(uid)
                    except Exception:
                        pass
                return await self.bot.fetch_user(uid)
            if message.guild:
                for mem in message.guild.members:
                    if mem.name.lower() == raw.lower() or mem.display_name.lower() == raw.lower():
                        return mem
            raise ValueError(f"Could not find user `{raw}`.")
        if param_type == discord.AppCommandOptionType.role or hint is discord.Role:
            rid = _clean_mention_id(raw)
            if message.guild:
                if rid is not None:
                    role = message.guild.get_role(rid)
                    if role:
                        return role
                for r in message.guild.roles:
                    if r.name.lower() == raw.lower():
                        return r
            raise ValueError(f"Could not find role `{raw}`.")
        if param_type == discord.AppCommandOptionType.channel or hint in (
            discord.TextChannel,
            discord.VoiceChannel,
            discord.CategoryChannel,
            discord.Thread,
        ):
            cid = _clean_mention_id(raw)
            if cid is not None:
                ch = (message.guild.get_channel_or_thread(cid) if message.guild else None) or self.bot.get_channel(cid)
                if ch:
                    return ch
            if message.guild:
                for ch in message.guild.channels:
                    if ch.name.lower() == raw.lower().lstrip("#"):
                        return ch
            raise ValueError(f"Could not find channel `{raw}`.")
        return raw

    def _parse_args(
        self, raw_tokens: List[str]
    ) -> Tuple[List[str], Dict[str, str]]:
        positional: List[str] = []
        named: Dict[str, str] = {}
        for tok in raw_tokens:
            if "=" in tok and not tok.startswith("="):
                k, v = tok.split("=", 1)
                if re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", k):
                    named[k.lower()] = v
                    continue
            positional.append(tok)
        return positional, named

    async def dispatch_message(self, message: FluxerMessage) -> bool:
        """Parse and execute a prefixed command message against indexed app_commands."""
        if message.author.bot:
            return False
        content = (message.content or "").strip()
        if not content:
            return False

        matched_prefix = None
        for p in self.prefixes:
            if content.startswith(p):
                matched_prefix = p
                break
        if matched_prefix is None:
            return False

        body = content[len(matched_prefix) :].strip()
        if not body:
            return False

        try:
            tokens = shlex.split(body)
        except ValueError:
            tokens = body.split()

        cmd, arg_tokens = self._resolve_command(tokens)
        if cmd is None:
            return False

        if isinstance(cmd, app_commands.Group) or (arg_tokens and arg_tokens[0] in ("--help", "-h")):
            await message.channel.send(self._format_usage(cmd, matched_prefix))
            return True

        interaction = FluxerInteraction(
            bot=self.bot,
            user=message.author,
            channel=message.channel,
            guild=message.guild,
            message=message,
            command=cmd,
        )

        # Check default_permissions
        default_perms = getattr(cmd, "default_permissions", None)
        if default_perms is not None and message.guild is not None:
            author_perms = getattr(message.author, "guild_permissions", None)
            req_val = int(getattr(default_perms, "value", 0))
            has_val = int(getattr(author_perms, "value", 0)) if author_perms is not None else 0
            if req_val and not (has_val & req_val) and not (has_val & discord.Permissions.administrator.value):
                await interaction.response.send_message(
                    "You do not have permission to use this command.", ephemeral=True
                )
                return True

        # Check @app_commands.checks
        for check in getattr(cmd, "checks", []):
            try:
                res = check(interaction)
                if inspect.isawaitable(res):
                    res = await res
                if not res:
                    await interaction.response.send_message(
                        "You cannot use this command here.", ephemeral=True
                    )
                    return True
            except Exception as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
                return True

        # Build kwargs from callback signature & app_commands parameters
        callback = cmd.callback
        sig = inspect.signature(callback)
        try:
            hints = get_type_hints(callback)
        except Exception:
            hints = {}

        params_list = list(getattr(cmd, "parameters", []))
        positional, named = self._parse_args(arg_tokens)
        kwargs: Dict[str, Any] = {}
        pos_idx = 0
        attachments_used = 0

        for param in params_list:
            pname = param.name
            py_param = sig.parameters.get(pname)
            hint = hints.get(pname, str)

            if param.type == discord.AppCommandOptionType.attachment:
                if attachments_used < len(message.attachments):
                    kwargs[pname] = message.attachments[attachments_used]
                    attachments_used += 1
                    continue
                if param.required:
                    await message.channel.send(
                        f"Missing required attachment `{pname}`.\n{self._format_usage(cmd, matched_prefix)}"
                    )
                    return True
                continue

            if pname.lower() in named:
                raw_val = named[pname.lower()]
            elif pos_idx < len(positional):
                # If this is the last parameter and it's a string, consume remaining tokens
                if (
                    pos_idx < len(positional) - 1
                    and param == params_list[-1]
                    and param.type == discord.AppCommandOptionType.string
                    and not getattr(param, "choices", None)
                ):
                    raw_val = " ".join(positional[pos_idx:])
                    pos_idx = len(positional)
                else:
                    raw_val = positional[pos_idx]
                    pos_idx += 1
            else:
                if param.required:
                    await message.channel.send(
                        f"Missing required argument `{pname}`.\n{self._format_usage(cmd, matched_prefix)}"
                    )
                    return True
                if py_param is not None and py_param.default is not inspect.Parameter.empty:
                    kwargs[pname] = py_param.default
                continue

            try:
                kwargs[pname] = await self._coerce_value(raw_val, param, message, hint)
            except Exception as exc:
                await message.channel.send(
                    f"Invalid value for `{pname}`: {exc}\n{self._format_usage(cmd, matched_prefix)}"
                )
                return True

        try:
            if cmd.binding is not None:
                await callback(cmd.binding, interaction, **kwargs)
            else:
                await callback(interaction, **kwargs)
        except Exception as exc:
            await self.on_error(interaction, exc)
            if not interaction.response.is_done():
                try:
                    await interaction.response.send_message(
                        f"Command error: {exc}", ephemeral=True
                    )
                except Exception:
                    pass
        return True
