"""VN of the Month / Group Read — estimation, logging, status, and event lifecycle.

Provides:
* ``/vn_window`` — admin preview of the ``vn-window-2`` reading-window estimator.
* ``/manage_group_read`` — start/end/cancel/inspect group reads and automatically
  create a Discord Scheduled Event spanning the estimated reading duration.
* ``/log_group_read`` — special logging command that auto-selects the active
  group-read VN, logs sessions into ``immersion_activities``, and tracks completions.
* ``/group_read`` — view the server's active group read(s) and leaderboard.
"""

import asyncio
import calendar
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands

from utils.database import Database
from utils.helpers import (
    bangumi_subject_url,
    egs_game_url,
    extract_vndb_id,
    is_content_nsfw,
    jiten_deck_url,
)
from utils.jiten_client import JitenClient
from utils.pg_db import get_pg_db
from utils.vn_duration import (
    PARAMS_VERSION,
    DurationParams,
    WindowEstimate,
    estimate_from_sources,
    format_hours,
)
from utils.vndb_client import VNDBClient

logger = logging.getLogger(__name__)

_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.json"


def _parse_iso_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    raw = str(value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_duration_compact(seconds: Any) -> str:
    total = int(seconds or 0)
    if total <= 0:
        return "0m"
    hours, rem = divmod(total, 3600)
    minutes = rem // 60
    if hours and minutes:
        return f"{hours}h {minutes}m"
    if hours:
        return f"{hours}h"
    return f"{minutes}m"


class VnOfMonthCog(commands.Cog):
    """Group VN reading estimation, logging, status, and scheduled events."""

    def __init__(self, bot):
        self.bot = bot
        self.db = Database()

    async def cog_load(self):
        await self.db.initialize()

    # ------------------------------------------------------------------
    # Data gathering
    # ------------------------------------------------------------------

    async def _speed_stats(self, lookback_days: int) -> dict:
        immersion = self.bot.get_cog("ImmersionCog")
        repo = getattr(immersion, "activity_repo", None)
        if repo is None:
            logger.warning("VN window: ImmersionCog activity repository is unavailable")
            return {}
        return await repo.get_reading_speed_stats(lookback_days=lookback_days)

    @staticmethod
    async def _vn_data(vndb_id: str) -> dict:
        try:
            async with VNDBClient() as vndb:
                return await vndb.get_vn_by_id(vndb_id) or {}
        except Exception:
            logger.warning("VN window: VNDB lookup failed for %s", vndb_id, exc_info=True)
            return {}

    @staticmethod
    async def _jiten_data(vndb_id: str):
        try:
            async with JitenClient() as jiten:
                return await jiten.get_by_vndb_id(vndb_id)
        except Exception:
            logger.warning("VN window: jiten lookup failed for %s", vndb_id, exc_info=True)
            return None

    @staticmethod
    async def _duration_signals(vndb_id: str) -> Optional[dict]:
        pg = get_pg_db()
        if not pg.is_configured:
            return None
        try:
            return await pg.get_vn_duration_signals(vndb_id)
        except Exception:
            logger.warning("VN window: multi-DB duration signals failed for %s", vndb_id, exc_info=True)
            return None

    @staticmethod
    async def _resolve_vndb_input(raw_value: str) -> Optional[str]:
        pg = get_pg_db()
        if pg.is_configured:
            try:
                resolved = await pg.resolve_vndb_id(raw_value)
                if resolved:
                    return resolved
            except Exception as exc:
                logger.debug("PG resolve_vndb_id failed for %r: %s", raw_value, exc)
        return extract_vndb_id(raw_value) or extract_vndb_id(f"v{raw_value.strip()}")

    @staticmethod
    def _hikaru_db_path() -> Optional[str]:
        try:
            if not _CONFIG_PATH.exists():
                return None
            with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            hikaru_cfg = (cfg.get("external_databases") or {}).get("hikaru") or {}
            if not hikaru_cfg.get("enabled"):
                return None
            db_path = hikaru_cfg.get("db_path")
            if db_path and Path(db_path).exists():
                return db_path
        except Exception as exc:
            logger.debug("Could not read Hikaru config: %s", exc)
        return None

    async def _resolve_active_cycles(self, guild_id: int) -> List[Dict[str, Any]]:
        """Return active group-read cycles for *guild_id*, falling back to Hikaru's active pick."""
        cycles = await self.db.get_active_group_reads(str(guild_id))
        if cycles:
            return cycles

        hikaru_path = self._hikaru_db_path()
        if not hikaru_path:
            return []

        now = datetime.now(timezone.utc)
        ym = now.strftime("%Y-%m")
        try:
            async with aiosqlite.connect(hikaru_path) as hdb:
                hdb.row_factory = aiosqlite.Row
                async with hdb.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='vn_titles'"
                ) as cur:
                    if await cur.fetchone() is None:
                        return []
                async with hdb.execute("PRAGMA table_info(vn_titles)") as cur:
                    cols = {r["name"] for r in await cur.fetchall()}
                if not {"guild_id", "vndb_id", "status", "start_month", "end_month"}.issubset(cols):
                    return []
                title_col = "title_cache" if "title_cache" in cols else "vndb_id"
                cycle_col = "cycle_id" if "cycle_id" in cols else "NULL"
                has_gr_dates = {"start_date", "end_date", "duration_days"}.issubset(cols)
                extra_select = (
                    ", start_date, end_date, duration_days, estimated_hours, discord_event_id"
                    if has_gr_dates
                    else ", NULL AS start_date, NULL AS end_date, NULL AS duration_days, NULL AS estimated_hours, NULL AS discord_event_id"
                )
                now_iso = now.isoformat()
                if has_gr_dates:
                    date_filter = "((end_date IS NOT NULL AND end_date >= ?) OR (end_date IS NULL AND start_month <= ? AND end_month >= ?))"
                    params = (int(guild_id), now_iso, ym, ym)
                else:
                    date_filter = "(start_month <= ? AND end_month >= ?)"
                    params = (int(guild_id), ym, ym)
                async with hdb.execute(
                    f"""
                    SELECT vndb_id, {title_col} AS title, start_month, end_month, {cycle_col} AS hikaru_cycle_id
                           {extra_select}
                    FROM vn_titles
                    WHERE (guild_id = ? OR guild_id IS NULL)
                      AND status IN ('monthly', 'seasonal', 'group_read', 'active')
                      AND {date_filter}
                    ORDER BY id DESC
                    """,
                    params,
                ) as cur:
                    rows = [dict(r) for r in await cur.fetchall()]
        except Exception as exc:
            logger.warning("Failed checking Hikaru DB for active group reads: %s", exc)
            return []

        created: List[Dict[str, Any]] = []
        for row in rows:
            vndb_id = row["vndb_id"]
            title = row.get("title") or vndb_id
            start_dt = _parse_iso_dt(row.get("start_date"))
            end_dt = _parse_iso_dt(row.get("end_date"))
            dur_days = row.get("duration_days")
            if start_dt and end_dt:
                dur_days = int(dur_days or max(1, (end_dt.date() - start_dt.date()).days))
            else:
                try:
                    sy, sm = (int(p) for p in str(row["start_month"]).split("-")[:2])
                    ey, em = (int(p) for p in str(row["end_month"]).split("-")[:2])
                    start_dt = datetime(sy, sm, 1, tzinfo=timezone.utc)
                    last_day = calendar.monthrange(ey, em)[1]
                    end_dt = datetime(ey, em, last_day, 23, 59, 59, tzinfo=timezone.utc)
                    dur_days = max(1, (end_dt.date() - start_dt.date()).days + 1)
                except Exception:
                    start_dt = now
                    dur_days = int(dur_days or 30)
                    end_dt = start_dt + timedelta(days=dur_days)

            cid = await self.db.create_group_read_cycle(
                guild_id=str(guild_id),
                vndb_id=vndb_id,
                title=title,
                start_date=start_dt.isoformat(),
                end_date=end_dt.isoformat(),
                duration_days=dur_days,
                estimated_hours=row.get("estimated_hours"),
                discord_event_id=row.get("discord_event_id"),
                hikaru_cycle_id=row.get("hikaru_cycle_id"),
            )
            if cid:
                loaded = await self.db.get_group_read_cycle_by_id(cid)
                if loaded:
                    created.append(loaded)
        return created

    # ------------------------------------------------------------------
    # Discord Scheduled Events
    # ------------------------------------------------------------------

    @staticmethod
    async def _create_discord_event(
        guild: discord.Guild,
        title: str,
        vndb_id: str,
        start_dt: datetime,
        end_dt: datetime,
        duration_days: int,
        estimated_hours: Optional[float],
    ) -> Tuple[Optional[discord.ScheduledEvent], Optional[str]]:
        now = datetime.now(timezone.utc)
        event_start = max(start_dt, now + timedelta(minutes=2))
        event_end = max(end_dt, event_start + timedelta(days=1))

        desc_lines = [
            f"VNCR Group Read for {title} ({vndb_id}).",
            f"Window: {duration_days} days.",
        ]
        if estimated_hours and estimated_hours > 0:
            desc_lines.append(f"Estimated reading time: ~{format_hours(estimated_hours)}.")
        desc_lines.extend([
            f"VNDB: https://vndb.org/{vndb_id}",
            "Log your sessions with /log_group_read!",
        ])

        try:
            event = await guild.create_scheduled_event(
                name=f"Group Read: {title}"[:100],
                description="\n".join(desc_lines)[:1000],
                start_time=event_start,
                end_time=event_end,
                entity_type=discord.EntityType.external,
                privacy_level=discord.PrivacyLevel.guild_only,
                location=f"VNCR Group Read ({vndb_id})"[:100],
                reason=f"Group read started for {vndb_id}",
            )
            return event, None
        except discord.Forbidden:
            return None, "Missing 'Manage Events' permission on this server."
        except discord.HTTPException as exc:
            logger.warning("Failed to create Discord scheduled event for %s: %s", vndb_id, exc)
            return None, f"Discord API error: {exc.text or exc.status}"

    @staticmethod
    async def _close_discord_event(
        guild: discord.Guild,
        event_id: Optional[str],
        *,
        cancel: bool,
    ) -> Optional[str]:
        if not event_id:
            return None
        try:
            eid = int(event_id)
        except (TypeError, ValueError):
            return None

        try:
            event = guild.get_scheduled_event(eid) or await guild.fetch_scheduled_event(eid)
        except discord.NotFound:
            return None
        except (discord.Forbidden, discord.HTTPException) as exc:
            return f"Could not fetch event {eid}: {exc}"

        try:
            if cancel or event.status == discord.EventStatus.scheduled:
                await event.delete(reason="Group read ended/cancelled")
            elif event.status == discord.EventStatus.active:
                await event.end(reason="Group read ended")
            return None
        except discord.Forbidden:
            return "Missing 'Manage Events' permission to update the scheduled event."
        except discord.HTTPException as exc:
            return f"Could not update scheduled event: {exc.text or exc.status}"

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------

    def _build_embed(
        self,
        estimate: WindowEstimate,
        vn_data: dict,
        stats: dict,
    ) -> discord.Embed:
        title = (vn_data.get("title") or estimate.vndb_id or "Unknown VN")[:200]
        embed = discord.Embed(
            title=f"📐 Reading window — {title}",
            description=(
                f"**{estimate.days} days** · Confidence: **{estimate.confidence}**"
                + (
                    " ⚠️ *(above the maximum — see notes)*"
                    if estimate.exceeded_max else ""
                )
                + f"\n≈ {format_hours(estimate.hours_per_week)} of reading per week"
            ),
            color=discord.Color.gold() if estimate.fits else discord.Color.orange(),
        )
        if estimate.vndb_id:
            embed.url = f"https://vndb.org/{estimate.vndb_id}"

        evidence_lines: list[str] = []
        for src in estimate.sources:
            pct = int(round(src.weight_share * 100))
            flag = " *(down-weighted)*" if src.damped else ""
            evidence_lines.append(
                f"**{src.label}:** {src.raw_display} → **{format_hours(src.server_hours)}** ({pct}%{flag})"
            )
        evidence_lines.append(f"**Fused read time:** {format_hours(estimate.server_hours)}")
        if estimate.egs_fun_hours:
            evidence_lines.append(f"**EGS time until fun:** ~{estimate.egs_fun_hours:.0f}h")

        pace_lines: list[str] = [
            f"**Server pace:** {estimate.server_chars_per_hour:,.0f} moji/h"
            if estimate.server_chars_per_hour else "**Server pace:** unavailable (15,000 default)",
            f"**Difficulty m_D:** ×{estimate.difficulty_multiplier:.3f}"
            + (f" ({estimate.difficulty:.2f})" if estimate.difficulty else ""),
            f"**Daily pace d:** {estimate.daily_hours:.2f} h/day",
            f"**With slack:** {format_hours(estimate.total_hours)}",
            f"**Raw window:** {estimate.raw_days:.1f} days",
        ]
        if estimate.spread_p25_hours is not None and estimate.spread_p75_hours is not None:
            pace_lines.append(
                f"**Spread (IQR):** {format_hours(estimate.spread_p25_hours)} – "
                f"{format_hours(estimate.spread_p75_hours)}"
            )
        if estimate.stall_drop_rate is not None:
            pace_lines.append(f"**VNDB stall/drop:** {estimate.stall_drop_rate * 100:.0f}%")

        embed.add_field(
            name="🧮 Evidence & Fusion",
            value="\n".join(evidence_lines)[:1024] or "—",
            inline=True,
        )
        embed.add_field(
            name="📈 Pace & Window",
            value="\n".join(pace_lines)[:1024] or "—",
            inline=True,
        )

        if stats:
            source = (
                f"Measured over the last **{stats.get('lookback_days', 90)} days** from "
                f"**{stats.get('users', 0)} members** "
                f"({stats.get('hours', 0):.1f} h logged)."
            )
        else:
            source = "Server reading history unavailable."
        embed.add_field(name="📊 Data source", value=source, inline=False)

        if estimate.notes:
            embed.add_field(
                name="ℹ️ Notes",
                value="\n".join(f"• {note}" for note in estimate.notes)[:1024],
                inline=False,
            )

        start = datetime.now(timezone.utc).date()
        end = start + timedelta(days=estimate.days)
        embed.add_field(
            name="🗓️ If the cycle started today",
            value=f"{start:%d %b %Y} → **{end:%d %b %Y}**",
            inline=False,
        )

        ext = vn_data.get("external_ratings") or {}
        jiten_info = vn_data.get("jiten") or {}
        links = []
        if estimate.vndb_id:
            links.append(f"[VNDB](https://vndb.org/{estimate.vndb_id})")
        if ext.get("egs_id"):
            links.append(f"[EroGamescape]({ext.get('egs_url') or egs_game_url(ext['egs_id'])})")
        if ext.get("bangumi_id"):
            links.append(f"[Bangumi]({ext.get('bangumi_url') or bangumi_subject_url(ext['bangumi_id'])})")
        if jiten_info.get("deck_id"):
            links.append(f"[jiten.moe]({jiten_deck_url(jiten_info['deck_id'])})")
        if links:
            score_bits = []
            if ext.get("egs_median") is not None:
                score_bits.append(f"EGS: {ext['egs_median']} median")
            if ext.get("bangumi_score") is not None:
                score_bits.append(f"Bangumi: {ext['bangumi_score']:.1f}/10")
            if ext.get("consensus_score") is not None:
                score_bits.append(f"Consensus: {ext['consensus_score']:.2f}/10")
            value = " • ".join(links)
            if score_bits:
                value = " • ".join(score_bits) + "\n" + value
            embed.add_field(name="🔗 Multi-DB Sources", value=value[:1024], inline=False)

        embed.set_footer(
            text=f"Estimator {PARAMS_VERSION} · preview only, nothing was scheduled"
        )
        return embed

    # ------------------------------------------------------------------
    # /vn_window (admin preview)
    # ------------------------------------------------------------------

    @app_commands.command(
        name="vn_window",
        description="[ADMIN] Preview the reading window a visual novel would need",
    )
    @app_commands.describe(
        vndb_id="VNDB id or URL, e.g. v38511 or https://vndb.org/v38511",
        lookback_days="Days of server history to measure reading pace over (default 90).",
        slack="Extra headroom as a fraction, e.g. 0.25 for 25% (default 0.25).",
        max_days="Maximum acceptable window in days (default 84).",
        assume_chars_per_hour="Override the measured server pace (moji/hour).",
        assume_session_hours="Override the measured session length (hours per active day).",
        public="Post the result in the channel instead of only showing it to you (default: private).",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.guild_only()
    async def vn_window(
        self,
        interaction: discord.Interaction,
        vndb_id: str,
        lookback_days: Optional[app_commands.Range[int, 7, 365]] = None,
        slack: Optional[app_commands.Range[float, 0.0, 1.0]] = None,
        max_days: Optional[app_commands.Range[int, 7, 365]] = None,
        assume_chars_per_hour: Optional[app_commands.Range[int, 1000, 200000]] = None,
        assume_session_hours: Optional[app_commands.Range[float, 0.25, 12.0]] = None,
        public: Optional[bool] = None,
    ):
        resolved = await self._resolve_vndb_input(vndb_id)
        if not resolved:
            await interaction.response.send_message(
                "❌ That doesn't look like a VNDB, EroGamescape, or Bangumi id/URL. "
                "Try `v38511` or `https://vndb.org/v38511`.",
                ephemeral=True,
            )
            return

        ephemeral = not public
        await interaction.response.defer(ephemeral=ephemeral)

        defaults = DurationParams()
        params = DurationParams(
            slack=slack if slack is not None else defaults.slack,
            max_days=int(max_days) if max_days is not None else defaults.max_days,
        )
        stats, vn_data, jiten_info, duration_signals = await asyncio.gather(
            self._speed_stats(int(lookback_days or 90)),
            self._vn_data(resolved),
            self._jiten_data(resolved),
            self._duration_signals(resolved),
        )

        if not vn_data and not jiten_info and not duration_signals:
            await interaction.followup.send(
                f"❌ Could not find **{resolved}** on VNDB, EroGamescape, or jiten.moe.",
                ephemeral=ephemeral,
            )
            return

        try:
            estimate = estimate_from_sources(
                vndb_data=vn_data,
                jiten_info=jiten_info,
                speed_stats=stats,
                params=params,
                vndb_id=resolved,
                assume_chars_per_hour=assume_chars_per_hour,
                assume_session_hours=assume_session_hours,
                duration_signals=duration_signals,
            )
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=ephemeral)
            return

        logger.info(
            "VN window estimate (%s) for %s: %sd (raw %.1f, server=%.1fh, confidence=%s, "
            "r=%.2f, d=%.2fh, moji=%s, ja_votes=%s, egs_votes=%s, global_votes=%s)",
            estimate.params_version, resolved, estimate.days, estimate.raw_days,
            estimate.server_hours, estimate.confidence, estimate.speed_ratio,
            estimate.daily_hours, estimate.moji, estimate.vndb_ja_votes,
            estimate.egs_play_votes, estimate.length_votes,
        )

        embed = self._build_embed(estimate, vn_data, stats)
        await interaction.followup.send(
            embed=embed,
            ephemeral=ephemeral,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # ------------------------------------------------------------------
    # Autocomplete helpers for group read commands
    # ------------------------------------------------------------------

    async def _group_read_cycle_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> List[app_commands.Choice[int]]:
        if not interaction.guild_id:
            return []
        cycles = await self._resolve_active_cycles(interaction.guild_id)
        q = (current or "").strip().lower()
        choices: List[app_commands.Choice[int]] = []
        for c in cycles:
            label = f"#{c['id']} — {c['title']} ({c['vndb_id']})"[:100]
            if not q or q in label.lower():
                choices.append(app_commands.Choice(name=label, value=int(c["id"])))
        return choices[:25]

    async def _group_read_date_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> List[app_commands.Choice[str]]:
        immersion = self.bot.get_cog("ImmersionCog")
        if immersion is not None and hasattr(immersion, "_date_autocomplete"):
            return await immersion._date_autocomplete(interaction, current)
        return []

    # ------------------------------------------------------------------
    # /log_group_read (user logging + completion)
    # ------------------------------------------------------------------

    @app_commands.command(
        name="log_group_read",
        description="Log reading time or mark completion for the server's active group read",
    )
    @app_commands.describe(
        duration="Reading time (formats: 30m, 1h30m, 1.5h, or 90 for minutes)",
        characters="Number of characters read (optional)",
        completed="Mark this group read VN as completed",
        rating="Optional rating (1-10) when marking completed",
        date="Date of activity (defaults to today; last 7 days)",
        comment="Optional note or review for this log / completion",
        cycle="Active group read cycle (auto-selects the current one if omitted)",
    )
    @app_commands.autocomplete(
        cycle=_group_read_cycle_autocomplete,
        date=_group_read_date_autocomplete,
    )
    @app_commands.guild_only()
    async def log_group_read(
        self,
        interaction: discord.Interaction,
        duration: Optional[str] = None,
        characters: Optional[app_commands.Range[int, 1, 10_000_000]] = None,
        completed: Optional[bool] = False,
        rating: Optional[app_commands.Range[float, 1.0, 10.0]] = None,
        date: Optional[str] = None,
        comment: Optional[str] = None,
        cycle: Optional[int] = None,
    ):
        if duration is None and characters is None and not completed:
            await interaction.response.send_message(
                "❌ Provide `duration`, `characters`, or set `completed:true` to log a group read.",
                ephemeral=True,
            )
            return

        if comment and len(comment) > 1024:
            await interaction.response.send_message(
                f"❌ Comment is too long ({len(comment)} characters; max 1024).",
                ephemeral=True,
            )
            return

        await interaction.response.defer()

        guild_id = interaction.guild_id
        user_id = str(interaction.user.id)

        active_cycles = await self._resolve_active_cycles(guild_id)
        if not active_cycles:
            await interaction.followup.send(
                "❌ There is no active group read on this server right now. "
                "Ask an admin to start one with `/manage_group_read action:start`.",
                ephemeral=True,
            )
            return

        selected_cycle: Optional[Dict[str, Any]] = None
        if cycle is not None:
            selected_cycle = next((c for c in active_cycles if int(c["id"]) == int(cycle)), None)
            if selected_cycle is None:
                await interaction.followup.send(
                    f"❌ Group read cycle `#{cycle}` is not active in this server.",
                    ephemeral=True,
                )
                return
        else:
            selected_cycle = active_cycles[0]

        immersion = self.bot.get_cog("ImmersionCog")
        if immersion is None:
            await interaction.followup.send(
                "❌ Immersion tracking cog is currently unavailable.",
                ephemeral=True,
            )
            return

        logged_session = duration is not None or characters is not None
        view: Optional[discord.ui.View] = None
        progress_file: Optional[discord.File] = None
        completed_goals: list = []

        if logged_session:
            duration_seconds = 0
            if duration is not None:
                try:
                    duration_seconds = immersion._parse_duration(duration)
                except ValueError as exc:
                    await interaction.followup.send(f"❌ {exc}", ephemeral=True)
                    return

            activity_date = datetime.now(timezone.utc)
            if date:
                try:
                    activity_date = await immersion.time_service.parse_user_datetime(
                        user_id, str(guild_id), date
                    )
                except ValueError as exc:
                    await interaction.followup.send(f"❌ Invalid date format: {exc}", ephemeral=True)
                    return

            try:
                _, embed, view, completed_goals, progress_file = await immersion.build_vn_log(
                    user_id=user_id,
                    guild_id=str(guild_id),
                    name=selected_cycle["vndb_id"],
                    characters=characters,
                    duration_seconds=duration_seconds,
                    activity_date=activity_date,
                    comment=comment,
                    extra_meta={
                        "group_read": True,
                        "group_read_cycle_id": int(selected_cycle["id"]),
                        "group_read_title": selected_cycle["title"],
                    },
                )
            except ValueError as exc:
                await interaction.followup.send(f"❌ {exc}", ephemeral=True)
                return

            embed.title = f"📖 Group Read Logged — {selected_cycle['title']}"[:256]
        else:
            embed = discord.Embed(
                title=f"🎉 Group Read Completed — {selected_cycle['title']}"[:256],
                color=discord.Color.gold(),
                timestamp=datetime.now(timezone.utc),
            )
            if rating is not None:
                embed.add_field(name="⭐ Rating", value=f"{rating:g}/10", inline=True)
            if comment:
                embed.add_field(name="💭 Review", value=comment, inline=False)
            view = discord.ui.View(timeout=None)
            view.add_item(discord.ui.Button(
                label="VNDB",
                style=discord.ButtonStyle.link,
                url=f"https://vndb.org/{selected_cycle['vndb_id']}",
            ))

        if completed:
            await self.db.mark_group_read_completed(
                int(selected_cycle["id"]),
                str(guild_id),
                user_id,
                rating=rating,
                review=comment,
            )

        progress, completion_row, jiten_info = await asyncio.gather(
            self.db.get_group_read_progress(int(selected_cycle["id"])),
            self.db.get_group_read_completion(int(selected_cycle["id"]), user_id),
            self._jiten_data(selected_cycle["vndb_id"]),
        )

        user_entry = next(
            (r for r in progress.get("leaderboard", []) if str(r.get("user_id")) == user_id),
            None,
        )
        user_secs = int((user_entry or {}).get("duration") or 0)
        user_chars = int((user_entry or {}).get("characters") or 0)
        user_logs = int((user_entry or {}).get("logs") or 0)

        gr_lines = [
            f"**Your Cycle Total:** {_format_duration_compact(user_secs)} • {user_chars:,} chars ({user_logs} logs)"
        ]
        if jiten_info and jiten_info.character_count > 0 and user_chars > 0:
            pct = min(100.0, (user_chars / jiten_info.character_count) * 100.0)
            gr_lines.append(
                f"**Script Progress:** {pct:.1f}% of {jiten_info.character_count:,} chars"
            )

        end_dt = _parse_iso_dt(selected_cycle.get("end_date"))
        if end_dt:
            gr_lines.append(f"**Window Ends:** <t:{int(end_dt.timestamp())}:R>")

        comp_count = len(progress.get("completions") or [])
        part_count = int(progress.get("participant_count") or 0)
        gr_lines.append(f"**Group:** {part_count} reader{'s' if part_count != 1 else ''} • {comp_count} completed")

        if completed or completion_row:
            r_val = rating if rating is not None else (completion_row or {}).get("rating")
            badge = "✅ **Completed!**"
            if r_val is not None:
                badge += f" (Rated {float(r_val):g}/10)"
            gr_lines.append(badge)

        embed.add_field(
            name=f"📖 Group Read #{selected_cycle['id']}",
            value="\n".join(gr_lines)[:1024],
            inline=False,
        )

        if progress_file:
            await interaction.followup.send(embed=embed, view=view, file=progress_file)
        else:
            await interaction.followup.send(embed=embed, view=view)

        if logged_session:
            if completed_goals:
                await immersion._notify_goal_completions(interaction, completed_goals)
            await immersion._sync_roles_and_notify(
                interaction,
                source="activity_log",
                actor=interaction.user,
            )

    # ------------------------------------------------------------------
    # /group_read (public status & progress leaderboard)
    # ------------------------------------------------------------------

    @app_commands.command(
        name="group_read",
        description="View the server's active group read and progress leaderboard",
    )
    @app_commands.guild_only()
    async def group_read_status(self, interaction: discord.Interaction):
        await interaction.response.defer()

        guild = interaction.guild
        active_cycles = await self._resolve_active_cycles(guild.id)
        if not active_cycles:
            await interaction.followup.send(
                "No active group read is running right now. "
                "Admins can start one with `/manage_group_read action:start`."
            )
            return

        cycle = active_cycles[0]
        vndb_id = cycle["vndb_id"]
        vn_data, jiten_info, progress = await asyncio.gather(
            self._vn_data(vndb_id),
            self._jiten_data(vndb_id),
            self.db.get_group_read_progress(int(cycle["id"])),
        )

        title = (vn_data.get("title") or cycle["title"] or vndb_id)[:200]
        start_dt = _parse_iso_dt(cycle.get("start_date"))
        end_dt = _parse_iso_dt(cycle.get("end_date"))

        desc_lines = []
        if start_dt and end_dt:
            desc_lines.append(
                f"📅 <t:{int(start_dt.timestamp())}:d> → <t:{int(end_dt.timestamp())}:d> "
                f"(ends <t:{int(end_dt.timestamp())}:R>, **{cycle['duration_days']} days**)"
            )
        if cycle.get("estimated_hours"):
            desc_lines.append(f"⏱️ Estimated pace: ~{format_hours(cycle['estimated_hours'])} total")
        if jiten_info and jiten_info.character_count > 0:
            desc_lines.append(
                f"🔡 Script: {jiten_info.character_count:,} chars • Difficulty {jiten_info.difficulty_raw:.2f}/5"
            )
        if cycle.get("discord_event_id"):
            desc_lines.append(
                f"📣 [Scheduled Event](https://discord.com/events/{guild.id}/{cycle['discord_event_id']})"
            )

        embed = discord.Embed(
            title=f"📖 Active Group Read — {title}",
            url=f"https://vndb.org/{vndb_id}",
            description="\n".join(desc_lines)[:4096] or None,
            color=discord.Color.blurple(),
            timestamp=datetime.now(timezone.utc),
        )
        if vn_data and not is_content_nsfw(vn_data) and (vn_data.get("image") or {}).get("url"):
            embed.set_thumbnail(url=vn_data["image"]["url"])

        comp_ids = {str(c["user_id"]) for c in (progress.get("completions") or [])}
        totals_text = (
            f"**Readers:** {progress['participant_count']} • "
            f"**Completed:** {len(comp_ids)}\n"
            f"**Group Time:** {_format_duration_compact(progress['total_duration'])} • "
            f"**Characters:** {progress['total_characters']:,} ({progress['total_logs']} logs)"
        )
        embed.add_field(name="📊 Group Totals", value=totals_text, inline=False)

        lb = progress.get("leaderboard") or []
        if lb:
            lb_lines = []
            for idx, entry in enumerate(lb[:10], 1):
                uid = str(entry["user_id"])
                member = guild.get_member(int(uid)) if uid.isdigit() else None
                name = member.display_name if member else f"User {uid}"
                medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(idx, f"{idx}.")
                done_mark = " ✅" if uid in comp_ids else ""
                chars_part = f" • {int(entry['characters']):,} chars" if entry.get("characters") else ""
                lb_lines.append(
                    f"{medal} **{name}**{done_mark} — {_format_duration_compact(entry['duration'])}{chars_part}"
                )
            embed.add_field(name="🏆 Progress Leaderboard", value="\n".join(lb_lines)[:1024], inline=False)
        else:
            embed.add_field(
                name="🏆 Progress Leaderboard",
                value="No logs yet! Use `/log_group_read` to record your first session.",
                inline=False,
            )

        view = discord.ui.View(timeout=None)
        view.add_item(discord.ui.Button(
            label="VNDB",
            style=discord.ButtonStyle.link,
            url=f"https://vndb.org/{vndb_id}",
        ))
        ext = (vn_data or {}).get("external_ratings") or {}
        if ext.get("egs_id"):
            view.add_item(discord.ui.Button(
                label="EroGamescape",
                style=discord.ButtonStyle.link,
                url=ext.get("egs_url") or egs_game_url(ext["egs_id"]),
            ))
        if ext.get("bangumi_id"):
            view.add_item(discord.ui.Button(
                label="Bangumi",
                style=discord.ButtonStyle.link,
                url=ext.get("bangumi_url") or bangumi_subject_url(ext["bangumi_id"]),
            ))
        if jiten_info and jiten_info.deck_id:
            view.add_item(discord.ui.Button(
                label="jiten.moe",
                style=discord.ButtonStyle.link,
                url=jiten_deck_url(jiten_info.deck_id),
            ))

        embed.set_footer(text=f"Cycle #{cycle['id']} · Log with /log_group_read")
        await interaction.followup.send(embed=embed, view=view)

    # ------------------------------------------------------------------
    # /manage_group_read (admin lifecycle + Discord Scheduled Event)
    # ------------------------------------------------------------------

    @app_commands.command(
        name="manage_group_read",
        description="[ADMIN] Start, end, cancel, or inspect group reads and their Discord events",
    )
    @app_commands.describe(
        action="What to do",
        vndb_id="(start) VNDB, EroGamescape, or Bangumi ID/URL",
        duration_days="(start) Override estimated duration in days (7-365)",
        cycle_id="(end/cancel) Specific group read cycle ID (defaults to latest active)",
        create_event="(start) Create a Discord Scheduled Event for the reading window (default: true)",
    )
    @app_commands.choices(action=[
        app_commands.Choice(name="start", value="start"),
        app_commands.Choice(name="end", value="end"),
        app_commands.Choice(name="cancel", value="cancel"),
        app_commands.Choice(name="status", value="status"),
    ])
    @app_commands.autocomplete(cycle_id=_group_read_cycle_autocomplete)
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.guild_only()
    async def manage_group_read(
        self,
        interaction: discord.Interaction,
        action: str,
        vndb_id: Optional[str] = None,
        duration_days: Optional[app_commands.Range[int, 7, 365]] = None,
        cycle_id: Optional[int] = None,
        create_event: Optional[bool] = True,
    ):
        guild = interaction.guild
        if action == "status":
            await interaction.response.defer(ephemeral=True)
            recent = await self.db.get_recent_group_reads(str(guild.id), limit=10)
            if not recent:
                await interaction.followup.send("No group read cycles recorded for this server.", ephemeral=True)
                return
            lines = []
            for c in recent:
                prog = await self.db.get_group_read_progress(int(c["id"]))
                ev = f" • event `{c['discord_event_id']}`" if c.get("discord_event_id") else ""
                lines.append(
                    f"**#{c['id']}** [{c['status']}] **{c['title']}** (`{c['vndb_id']}`) — "
                    f"{c['duration_days']}d • {prog['participant_count']} readers • "
                    f"{len(prog['completions'])} completed{ev}"
                )
            embed = discord.Embed(
                title="📚 Group Read Cycles",
                description="\n".join(lines)[:4096],
                color=discord.Color.blue(),
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        if action in ("end", "cancel"):
            await interaction.response.defer(ephemeral=True)
            active = await self.db.get_active_group_reads(str(guild.id))
            target = None
            if cycle_id is not None:
                target = await self.db.get_group_read_cycle_by_id(cycle_id)
                if not target or str(target["guild_id"]) != str(guild.id):
                    await interaction.followup.send(
                        f"❌ Group read cycle `#{cycle_id}` not found for this server.",
                        ephemeral=True,
                    )
                    return
            elif active:
                target = active[0]

            if not target:
                await interaction.followup.send("❌ No active group read to close.", ephemeral=True)
                return

            new_status = "completed" if action == "end" else "cancelled"
            await self.db.update_group_read_cycle(int(target["id"]), status=new_status)
            event_err = await self._close_discord_event(
                guild, target.get("discord_event_id"), cancel=(action == "cancel")
            )
            msg = f"✅ Group read **#{target['id']} — {target['title']}** marked as **{new_status}**."
            if event_err:
                msg += f"\n⚠️ {event_err}"
            await interaction.followup.send(msg, ephemeral=True)
            return

        # action == "start"
        if not vndb_id:
            await interaction.response.send_message(
                "❌ Provide `vndb_id` (VNDB, EroGamescape, or Bangumi ID/URL) to start a group read.",
                ephemeral=True,
            )
            return

        resolved = await self._resolve_vndb_input(vndb_id)
        if not resolved:
            await interaction.response.send_message(
                "❌ Could not resolve that to a VNDB ID.",
                ephemeral=True,
            )
            return

        await interaction.response.defer()

        stats, vn_data, jiten_info, signals = await asyncio.gather(
            self._speed_stats(90),
            self._vn_data(resolved),
            self._jiten_data(resolved),
            self._duration_signals(resolved),
        )

        if not vn_data and not jiten_info and not signals:
            await interaction.followup.send(
                f"❌ Could not find **{resolved}** on VNDB, EroGamescape, or jiten.moe.",
                ephemeral=True,
            )
            return

        estimated_hours: Optional[float] = None
        params_version = PARAMS_VERSION
        estimate: Optional[WindowEstimate] = None
        try:
            estimate = estimate_from_sources(
                vndb_data=vn_data,
                jiten_info=jiten_info,
                speed_stats=stats,
                vndb_id=resolved,
                duration_signals=signals,
            )
            estimated_hours = round(estimate.server_hours, 2)
        except ValueError:
            if duration_days is None:
                await interaction.followup.send(
                    "❌ Not enough playtime/character data to estimate a window. "
                    "Pass `duration_days` explicitly to start anyway.",
                    ephemeral=True,
                )
                return

        days = int(duration_days) if duration_days is not None else int(estimate.days)
        title = (vn_data.get("title") or resolved)[:200]
        start_dt = datetime.now(timezone.utc)
        end_dt = start_dt + timedelta(days=days)

        cycle_row_id = await self.db.create_group_read_cycle(
            guild_id=str(guild.id),
            vndb_id=resolved,
            title=title,
            start_date=start_dt.isoformat(),
            end_date=end_dt.isoformat(),
            duration_days=days,
            estimated_hours=estimated_hours,
            params_version=params_version,
            created_by=str(interaction.user.id),
        )
        if not cycle_row_id:
            await interaction.followup.send("❌ Failed to save group read cycle.", ephemeral=True)
            return

        event = None
        event_err = None
        if create_event is not False:
            event, event_err = await self._create_discord_event(
                guild=guild,
                title=title,
                vndb_id=resolved,
                start_dt=start_dt,
                end_dt=end_dt,
                duration_days=days,
                estimated_hours=estimated_hours,
            )
            if event is not None:
                await self.db.update_group_read_cycle(
                    cycle_row_id, discord_event_id=str(event.id)
                )

        embed = discord.Embed(
            title=f"📖 Group Read Started — {title}",
            url=f"https://vndb.org/{resolved}",
            description=(
                f"**Duration:** {days} days (<t:{int(start_dt.timestamp())}:d> → "
                f"<t:{int(end_dt.timestamp())}:d>)\n"
                + (
                    f"**Estimated Read Time:** ~{format_hours(estimated_hours)} "
                    f"(Confidence: **{estimate.confidence}**)\n"
                    if estimated_hours and estimate else ""
                )
                + "Log sessions with `/log_group_read`!"
            ),
            color=discord.Color.green(),
            timestamp=start_dt,
        )
        if vn_data and not is_content_nsfw(vn_data) and (vn_data.get("image") or {}).get("url"):
            embed.set_thumbnail(url=vn_data["image"]["url"])

        if event is not None:
            embed.add_field(
                name="📣 Scheduled Event Created",
                value=f"[{event.name}]({event.url})",
                inline=False,
            )
        elif event_err:
            embed.add_field(
                name="⚠️ Scheduled Event Skipped",
                value=event_err,
                inline=False,
            )

        embed.set_footer(text=f"Cycle #{cycle_row_id} · {resolved}")
        await interaction.followup.send(embed=embed)


async def setup(bot):
    await bot.add_cog(VnOfMonthCog(bot))
