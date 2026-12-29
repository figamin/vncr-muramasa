"""
Cross-platform account linking cog (Discord <-> Fluxer).

Commands:
- /account link [code]  — generate a one-time code or redeem one from the other platform
- /account status       — show linked accounts and canonical immersion user ID
- /account unlink       — unlink the current platform account
"""

import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from utils.database import Database
from utils.platform import PLATFORM_DISCORD, PLATFORM_FLUXER, get_platform

logger = logging.getLogger(__name__)


class AccountLinkCog(commands.Cog):
    """Link Discord and Fluxer accounts to unify immersion stats."""

    def __init__(self, bot):
        self.bot = bot
        self.platform = get_platform(bot)
        self.db = Database(platform=self.platform)

    async def cog_load(self):
        await self.db.initialize()

    account_group = app_commands.Group(
        name="account",
        description="Link your Discord and Fluxer accounts to share immersion stats",
    )

    @account_group.command(
        name="link",
        description="Generate a link code or redeem a code from the other platform",
    )
    @app_commands.describe(code="Optional 6-character code generated on the other platform")
    async def account_link(
        self, interaction: discord.Interaction, code: Optional[str] = None
    ):
        other_platform = (
            PLATFORM_FLUXER if self.platform == PLATFORM_DISCORD else PLATFORM_DISCORD
        )

        if not code:
            generated = await self.db.create_account_link_code(
                self.platform, interaction.user.id
            )
            embed = discord.Embed(
                title="Account Link Code",
                description=(
                    f"Run the following command on **{other_platform.title()}** "
                    f"within **15 minutes**:\n\n"
                    f"```/account link {generated}```\n"
                    f"Once redeemed, your immersion logs, goals, and profile stats "
                    f"will be unified across Discord and Fluxer."
                ),
                color=discord.Color.blurple(),
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        result = await self.db.redeem_account_link_code(
            self.platform, interaction.user.id, code
        )
        if not result.get("ok"):
            await interaction.response.send_message(
                f"Could not link accounts: {result.get('error', 'Unknown error')}",
                ephemeral=True,
            )
            return

        migrated = int(result.get("migrated_activities") or 0)
        extra = f"\nMerged **{migrated}** existing immersion log(s)." if migrated else ""
        embed = discord.Embed(
            title="Accounts Linked!",
            description=(
                f"Your **Discord** and **Fluxer** accounts are now linked.\n"
                f"Canonical ID: `{result['canonical_user_id']}`{extra}"
            ),
            color=discord.Color.green(),
        )
        # Invalidate immersion repository caches if loaded
        immersion_cog = self.bot.get_cog("ImmersionCog")
        if immersion_cog and hasattr(immersion_cog, "repo"):
            try:
                immersion_cog.repo._stats_cache.clear()
                immersion_cog.repo._library_cache.clear()
            except Exception:
                pass
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @account_group.command(
        name="status",
        description="Check your linked Discord / Fluxer account status",
    )
    async def account_status(self, interaction: discord.Interaction):
        status = await self.db.get_account_link_status(
            self.platform, interaction.user.id
        )
        lines = [
            f"- **{acc['platform'].title()}**: `{acc['platform_user_id']}`"
            for acc in status["accounts"]
        ]
        embed = discord.Embed(
            title="Account Link Status",
            description=(
                f"**Linked:** {'Yes' if status['linked'] else 'No'}\n"
                f"**Canonical ID:** `{status['canonical_user_id']}`\n\n"
                + "\n".join(lines)
            ),
            color=discord.Color.green() if status["linked"] else discord.Color.orange(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @account_group.command(
        name="unlink",
        description="Unlink this platform account from your linked identity",
    )
    async def account_unlink(self, interaction: discord.Interaction):
        removed = await self.db.unlink_account(self.platform, interaction.user.id)
        if removed:
            msg = (
                f"Unlinked your **{self.platform.title()}** account. "
                "Existing immersion history was kept under the canonical ID."
            )
        else:
            msg = "This account is not currently linked to another platform."
        await interaction.response.send_message(msg, ephemeral=True)


async def setup(bot):
    await bot.add_cog(AccountLinkCog(bot))
