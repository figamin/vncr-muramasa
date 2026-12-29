"""
Platform abstraction helpers for multi-platform (Discord + Fluxer) support.

Provides:
- Platform constants and detection helpers.
- ID namespacing helpers for shared tables (immersion_*, kizuna_links, etc.).
- Duck-type checks matching both discord.py classes and Fluxer adapter models
  without introducing circular imports.
- PlatformConfigView for exposing `config['fluxer_guilds']` as `bot.config['guilds']`.
"""

from __future__ import annotations

from collections.abc import Iterator, MutableMapping
from typing import Any, Tuple, Union

try:
    import discord
except ImportError:  # pragma: no cover - discord.py is required in runtime env
    discord = None  # type: ignore

PLATFORM_DISCORD = "discord"
PLATFORM_FLUXER = "fluxer"

FLUXER_PREFIX = f"{PLATFORM_FLUXER}:"


def get_platform(obj: Any) -> str:
    """Return the platform identifier for a bot, guild, channel, message, or interaction."""
    platform = getattr(obj, "platform", None)
    if platform in (PLATFORM_DISCORD, PLATFORM_FLUXER):
        return platform
    return PLATFORM_DISCORD


def is_fluxer(obj: Any) -> bool:
    """Return True if the object belongs to the Fluxer platform."""
    return get_platform(obj) == PLATFORM_FLUXER


def namespace_id(platform: str, raw_id: Union[int, str, None]) -> str:
    """Namespace a user or guild ID for storage in shared tables.

    Discord IDs remain plain numeric strings for full backwards compatibility.
    Fluxer IDs are prefixed with ``fluxer:``. Idempotent if already prefixed.
    """
    if raw_id is None:
        return ""
    s = str(raw_id).strip()
    if not s:
        return ""
    if s.startswith(FLUXER_PREFIX):
        return s
    if platform == PLATFORM_FLUXER:
        return f"{FLUXER_PREFIX}{s}"
    return s


def strip_namespace(namespaced_id: Union[int, str]) -> Tuple[str, str]:
    """Split a possibly namespaced ID into ``(platform, raw_id)``."""
    s = str(namespaced_id).strip()
    if s.startswith(FLUXER_PREFIX):
        return PLATFORM_FLUXER, s[len(FLUXER_PREFIX):]
    return PLATFORM_DISCORD, s


def _has_fluxer_type(obj: Any, expected: Union[str, Tuple[str, ...]]) -> bool:
    marker = getattr(obj, "_fluxer_type", None)
    if marker is None:
        return False
    if isinstance(expected, str):
        return marker == expected
    return marker in expected


def is_member(obj: Any) -> bool:
    """Return True for discord.Member or FluxerMember."""
    if discord is not None and isinstance(obj, discord.Member):
        return True
    return _has_fluxer_type(obj, "member")


def is_text_channel(obj: Any) -> bool:
    """Return True for discord.TextChannel or FluxerTextChannel."""
    if discord is not None and isinstance(obj, discord.TextChannel):
        return True
    return _has_fluxer_type(obj, "text_channel")


def is_message(obj: Any) -> bool:
    """Return True for discord.Message or FluxerMessage."""
    if discord is not None and isinstance(obj, discord.Message):
        return True
    return _has_fluxer_type(obj, "message")


def is_thread(obj: Any) -> bool:
    """Return True for discord.Thread or FluxerThread."""
    if discord is not None and isinstance(obj, discord.Thread):
        return True
    return _has_fluxer_type(obj, "thread")


def is_forum_channel(obj: Any) -> bool:
    """Return True for discord.ForumChannel or FluxerForumChannel."""
    if discord is not None and isinstance(obj, discord.ForumChannel):
        return True
    return _has_fluxer_type(obj, "forum_channel")


def is_custom_activity(obj: Any) -> bool:
    """Return True for discord.CustomActivity or Fluxer custom activity."""
    if discord is not None and isinstance(obj, discord.CustomActivity):
        return True
    return _has_fluxer_type(obj, "custom_activity")


class PlatformConfigView(MutableMapping):
    """Dict-like view over the shared config.json dict for a non-Discord platform.

    Reading/writing ``view['guilds']`` transparently maps to ``raw[guilds_key]``
    (e.g. ``'fluxer_guilds'``), while all other top-level keys pass through to
    ``raw`` so shared settings remain unified across platforms.
    """

    def __init__(self, raw_config: dict, guilds_key: str = "fluxer_guilds"):
        self._raw = raw_config
        self._guilds_key = guilds_key
        self._raw.setdefault(self._guilds_key, {})

    @property
    def raw(self) -> dict:
        return self._raw

    def _map_key(self, key: Any) -> Any:
        if key == "guilds":
            return self._guilds_key
        return key

    def __getitem__(self, key: Any) -> Any:
        mapped = self._map_key(key)
        if mapped == self._guilds_key:
            return self._raw.setdefault(self._guilds_key, {})
        return self._raw[mapped]

    def __setitem__(self, key: Any, value: Any) -> None:
        self._raw[self._map_key(key)] = value

    def __delitem__(self, key: Any) -> None:
        del self._raw[self._map_key(key)]

    def __iter__(self) -> Iterator[Any]:
        yield "guilds"
        for k in self._raw:
            if k not in ("guilds", self._guilds_key):
                yield k

    def __len__(self) -> int:
        extra = sum(1 for k in self._raw if k not in ("guilds", self._guilds_key))
        return 1 + extra

    def copy(self) -> dict:
        return {k: self[k] for k in self}
