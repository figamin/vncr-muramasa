"""
Automated test suite for Fluxer multi-platform adapter, command tree,
view/modal emulation, database platform namespacing, and account linking.
"""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord import app_commands

from utils.platform import (
    PLATFORM_DISCORD,
    PLATFORM_FLUXER,
    PlatformConfigView,
    get_platform,
    is_custom_activity,
    is_fluxer,
    is_forum_channel,
    is_member,
    is_message,
    is_text_channel,
    is_thread,
    namespace_id,
    strip_namespace,
)
from utils.database import Database
from fluxer_adapter import (
    FluxerBot,
    FluxerCommandTree,
    FluxerGateway,
    FluxerGuild,
    FluxerHTTPClient,
    FluxerHTTPException,
    FluxerInteraction,
    FluxerMember,
    FluxerMessage,
    FluxerRawReactionActionEvent,
    FluxerTextChannel,
    FluxerUser,
    FluxerViewManager,
)


class FakeResponse:
    def __init__(self, status=200, json_data=None, text=None, headers=None):
        self.status = status
        self._json = json_data
        self._text = text if text is not None else (json.dumps(json_data) if json_data is not None else "")
        self.headers = headers or {}

    async def json(self, content_type=None):
        if self._json is not None:
            return self._json
        return json.loads(self._text) if self._text else None

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class TestPlatformHelpers(unittest.TestCase):
    def test_namespace_and_strip(self):
        self.assertEqual(namespace_id(PLATFORM_DISCORD, 12345), "12345")
        self.assertEqual(namespace_id(PLATFORM_FLUXER, 12345), "fluxer:12345")
        self.assertEqual(namespace_id(PLATFORM_FLUXER, "fluxer:12345"), "fluxer:12345")
        self.assertEqual(strip_namespace("12345"), (PLATFORM_DISCORD, "12345"))
        self.assertEqual(strip_namespace("fluxer:12345"), (PLATFORM_FLUXER, "12345"))

    def test_platform_config_view(self):
        raw = {"guilds": {"1": {"a": 1}}, "shared": True}
        view = PlatformConfigView(raw, guilds_key="fluxer_guilds")
        view["guilds"]["2"] = {"b": 2}
        self.assertEqual(raw["guilds"], {"1": {"a": 1}})
        self.assertEqual(raw["fluxer_guilds"], {"2": {"b": 2}})
        self.assertTrue(view["shared"])
        self.assertIn("guilds", list(view))
        self.assertNotIn("fluxer_guilds", list(view))

    def test_duck_type_checks(self):
        bot = FluxerBot(api_url="https://fluxer.local")
        guild = FluxerGuild({"id": "100", "name": "Test"}, bot)
        ch = FluxerTextChannel({"id": "200", "name": "general", "type": 0}, guild=guild, bot=bot)
        mem = FluxerMember({"user": {"id": "300", "username": "alice"}, "roles": []}, guild=guild, bot=bot)
        msg = FluxerMessage({"id": "400", "content": "hi", "author": {"id": "300", "username": "alice"}}, channel=ch, bot=bot, guild=guild)
        self.assertTrue(is_fluxer(bot))
        self.assertEqual(get_platform(guild), PLATFORM_FLUXER)
        self.assertTrue(is_text_channel(ch))
        self.assertTrue(is_member(mem))
        self.assertTrue(is_message(msg))
        self.assertFalse(is_thread(ch))
        self.assertFalse(is_forum_channel(ch))
        self.assertFalse(is_custom_activity(msg))


class TestFluxerHTTPClient(unittest.IsolatedAsyncioTestCase):
    async def test_well_known_discovery(self):
        client = FluxerHTTPClient("tok", "https://fluxer.example.com")
        fake_session = MagicMock()
        fake_session.closed = False
        fake_session.get.return_value = FakeResponse(
            200,
            {
                "endpoints": {
                    "api_public": "https://api.fluxer.example.com",
                    "gateway": "wss://gw.fluxer.example.com",
                }
            },
        )
        client._session = fake_session
        client._owns_session = False

        res = await client.discover()
        self.assertEqual(res["api_base"], "https://api.fluxer.example.com/v1")
        self.assertEqual(res["gateway_url"], "wss://gw.fluxer.example.com")

    async def test_429_retry_and_send_embed(self):
        client = FluxerHTTPClient("tok", "https://fluxer.example.com/v1")
        fake_session = MagicMock()
        fake_session.closed = False
        fake_session.request.side_effect = [
            FakeResponse(429, {"retry_after": 0.01}),
            FakeResponse(200, {"id": "999", "content": "ok"}),
        ]
        client._session = fake_session
        client._owns_session = False

        embed = discord.Embed(title="Hello", description="World")
        res = await client.send_message("123", content="ok", embed=embed)
        self.assertEqual(res["id"], "999")
        self.assertEqual(fake_session.request.call_count, 2)
        sent_json = fake_session.request.call_args_list[1].kwargs["json"]
        self.assertEqual(sent_json["embeds"][0]["title"], "Hello")


class TestFluxerGateway(unittest.IsolatedAsyncioTestCase):
    async def test_hello_identify_ready_dispatch(self):
        dispatched = []

        async def on_dispatch(event, data):
            dispatched.append((event, data))

        http = FluxerHTTPClient("tok", "https://fluxer.example.com/v1")
        gw = FluxerGateway(http, on_dispatch)
        gw.send_json = AsyncMock()

        await gw.handle_payload({"op": 10, "d": {"heartbeat_interval": 45000}})
        gw.send_json.assert_awaited_once()
        ident = gw.send_json.call_args.args[0]
        self.assertEqual(ident["op"], 2)
        self.assertEqual(ident["d"]["token"], "tok")
        gw._stop_heartbeat()

        await gw.handle_payload(
            {
                "op": 0,
                "s": 7,
                "t": "READY",
                "d": {"session_id": "sess-1", "user": {"id": "1", "username": "bot"}},
            }
        )
        self.assertEqual(gw.session_id, "sess-1")
        self.assertEqual(gw.sequence, 7)
        self.assertEqual(dispatched[0][0], "READY")


class TestFluxerCommandTreeAndViews(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = FluxerBot(api_url="https://fluxer.example.com/v1", command_prefixes=["/", "!"])
        self.bot.user = FluxerUser({"id": "1", "username": "muramasa", "bot": True}, bot=self.bot)
        self.bot.http.send_message = AsyncMock(return_value={"id": "500", "content": "sent"})
        self.bot.http.add_reaction = AsyncMock()
        self.guild = FluxerGuild({"id": "10", "name": "Club", "roles": [{"id": "10", "name": "@everyone", "position": 0}]}, self.bot)
        self.bot._guilds[self.guild.id] = self.guild
        self.channel = FluxerTextChannel({"id": "20", "name": "general", "type": 0}, guild=self.guild, bot=self.bot)
        self.guild._channels[self.channel.id] = self.channel
        self.bot._channels[self.channel.id] = self.channel
        self.member = FluxerMember({"user": {"id": "30", "username": "bob"}, "roles": []}, guild=self.guild, bot=self.bot)
        self.guild._members[self.member.id] = self.member

    async def test_group_subcommand_dispatch_and_coercion(self):
        calls = []

        grp = app_commands.Group(name="stats", description="Stats group")

        @grp.command(name="show", description="Show stats")
        async def show(interaction: discord.Interaction, days: int, label: str = "all"):
            calls.append((interaction.user.id, days, label))
            await interaction.response.send_message(f"{days}:{label}")

        self.bot.tree.add_command(grp)
        msg = FluxerMessage(
            {"id": "100", "content": "/stats show 30 label=\"reading time\"", "author": {"id": "30", "username": "bob"}},
            channel=self.channel,
            bot=self.bot,
            guild=self.guild,
        )
        handled = await self.bot.tree.dispatch_message(msg)
        self.assertTrue(handled)
        self.assertEqual(calls, [(30, 30, "reading time")])

    async def test_view_button_reaction_and_modal(self):
        clicked = []
        submitted = []

        class TestModal(discord.ui.Modal, title="Apply"):
            answer = discord.ui.TextInput(label="Your name")

            async def on_submit(self, interaction: discord.Interaction):
                submitted.append(self.answer.value)

        class TestView(discord.ui.View):
            @discord.ui.button(label="Open Form", emoji="📝")
            async def open_form(self, interaction: discord.Interaction, button: discord.ui.Button):
                clicked.append(interaction.user.id)
                await interaction.response.send_modal(TestModal())

        view = TestView()
        sent = await self.channel.send("Menu", view=view)
        self.bot.http.add_reaction.assert_awaited()

        raw_ev = FluxerRawReactionActionEvent(
            {
                "guild_id": str(self.guild.id),
                "channel_id": str(self.channel.id),
                "message_id": str(sent.id),
                "user_id": str(self.member.id),
                "emoji": {"name": "📝"},
            },
            self.bot,
        )
        await self.bot.view_manager.handle_reaction(raw_ev)
        self.assertEqual(clicked, [30])

        reply = FluxerMessage(
            {"id": "101", "content": "Alice", "author": {"id": "30", "username": "bob"}},
            channel=self.channel,
            bot=self.bot,
            guild=self.guild,
        )
        await self.bot.view_manager.handle_message(reply)
        self.assertEqual(submitted, ["Alice"])


class TestDatabaseAccountLinking(unittest.IsolatedAsyncioTestCase):
    async def test_platform_migration_and_account_link_merge(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            discord_db = Database(db_path=db_path, platform=PLATFORM_DISCORD)
            fluxer_db = Database(db_path=db_path, platform=PLATFORM_FLUXER)
            await discord_db.initialize()

            # Insert a Fluxer-namespaced activity before linking
            act_id = await fluxer_db.create_immersion_activity(
                user_id=namespace_id(PLATFORM_FLUXER, "999"),
                guild_id=namespace_id(PLATFORM_FLUXER, "777"),
                name="Test VN",
                primary_type="Reading",
                duration=45,
                media_type="visual_novel",
            )
            self.assertIsNotNone(act_id)

            # Before linking: separate canonical IDs
            self.assertEqual(
                await fluxer_db.resolve_canonical_user_id(PLATFORM_FLUXER, "999"),
                "fluxer:999",
            )
            self.assertEqual(
                await discord_db.resolve_canonical_user_id(PLATFORM_DISCORD, "123"),
                "123",
            )

            # Generate code on Discord, redeem on Fluxer
            code = await discord_db.create_account_link_code(PLATFORM_DISCORD, "123")
            res = await fluxer_db.redeem_account_link_code(PLATFORM_FLUXER, "999", code)
            self.assertTrue(res["ok"])
            self.assertEqual(res["canonical_user_id"], "123")
            self.assertEqual(res["migrated_activities"], 1)

            # After linking: both resolve to canonical Discord ID "123"
            self.assertEqual(
                await fluxer_db.resolve_canonical_user_id(PLATFORM_FLUXER, "999"),
                "123",
            )
            status = await fluxer_db.get_account_link_status(PLATFORM_FLUXER, "999")
            self.assertTrue(status["linked"])
            self.assertEqual(len(status["accounts"]), 2)

            # Unlink
            removed = await fluxer_db.unlink_account(PLATFORM_FLUXER, "999")
            self.assertTrue(removed)
            self.assertEqual(
                await fluxer_db.resolve_canonical_user_id(PLATFORM_FLUXER, "999"),
                "fluxer:999",
            )


if __name__ == "__main__":
    unittest.main()
