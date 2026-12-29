"""
Fluxer Adapter - discord.py-compatible runtime adapter for self-hosted Fluxer instances.

Allows Muramasa's existing cogs (slash commands, groups, views, modals, listeners,
background tasks) to run on Fluxer with feature parity alongside Discord.
"""

from .http import FluxerHTTPClient, FluxerHTTPException
from .gateway import FluxerGateway
from .models import (
    FluxerAsset,
    FluxerAttachment,
    FluxerCategoryChannel,
    FluxerChannel,
    FluxerDMChannel,
    FluxerEmoji,
    FluxerForumChannel,
    FluxerGuild,
    FluxerMember,
    FluxerMessage,
    FluxerRawMemberRemoveEvent,
    FluxerRawReactionActionEvent,
    FluxerReaction,
    FluxerRole,
    FluxerTextChannel,
    FluxerThread,
    FluxerUser,
    FluxerVoiceChannel,
    FluxerWebhook,
)
from .interactions import (
    FluxerCommandTree,
    FluxerFollowup,
    FluxerInteraction,
    FluxerInteractionResponse,
    FluxerViewManager,
)
from .bot import FluxerBot

__all__ = [
    "FluxerAsset",
    "FluxerAttachment",
    "FluxerBot",
    "FluxerCategoryChannel",
    "FluxerChannel",
    "FluxerCommandTree",
    "FluxerDMChannel",
    "FluxerEmoji",
    "FluxerFollowup",
    "FluxerForumChannel",
    "FluxerGateway",
    "FluxerGuild",
    "FluxerHTTPClient",
    "FluxerHTTPException",
    "FluxerInteraction",
    "FluxerInteractionResponse",
    "FluxerMember",
    "FluxerMessage",
    "FluxerRawMemberRemoveEvent",
    "FluxerRawReactionActionEvent",
    "FluxerReaction",
    "FluxerRole",
    "FluxerTextChannel",
    "FluxerThread",
    "FluxerUser",
    "FluxerViewManager",
    "FluxerVoiceChannel",
    "FluxerWebhook",
]
