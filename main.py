import asyncio
import discord
from discord.ext import commands
import json
import os
import platform
import logging
import sys
import threading
from pathlib import Path
import importlib.util
from dotenv import load_dotenv
from utils.bot_registry import update_bot_guilds, remove_bot_guilds
from utils.platform import PLATFORM_DISCORD, PLATFORM_FLUXER, PlatformConfigView

# Load environment variables
load_dotenv()

# Setup logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# Shared extensions loaded on both Discord and Fluxer for feature parity
EXTENSIONS = [
    'cogs.commands',
    'cogs.events',
    'cogs.vn_month',
    'cogs.vn_of_month',
    'cogs.vn_lookup',
    'cogs.backup',
    'cogs.server_backup',
    'cogs.error_logging',
    'cogs.verification',
    'cogs.onboarding',
    'cogs.immersion',
    'cogs.highlights',
    'cogs.sticky_messages',
    'cogs.kizuna',
    'cogs.daily_log_summary',
    'cogs.message_purge',
    'cogs.role_menu',
    'cogs.message_filter',
    'cogs.media_flag',
    'cogs.account_link',
]

# Bot configuration
intents = discord.Intents.default()
intents.members = True  # Required for on_member_join
intents.message_content = True  # For command processing
intents.presences = True  # Required to track online/offline status
bot = commands.Bot(command_prefix='!', intents=intents, description="Expandable Welcome Bot")
bot.platform = PLATFORM_DISCORD

# Configuration file handling
CONFIG_FILE = 'config.json'
TOKEN_FILE = 'token.json'
FLUXER_TOKEN_FILE = 'fluxer_token.json'
DEFAULT_CONFIG = {'guilds': {}, 'fluxer_guilds': {}}


def load_config():
    if not os.path.exists(CONFIG_FILE):
        logger.error(
            "%s is missing from %s; starting with an empty guild configuration. "
            "Per-guild features stay disabled until it is created. A file containing "
            "{} is enough: /manage_* commands and the web console fill it in.",
            CONFIG_FILE, os.getcwd(),
        )
        return {'guilds': {}, 'fluxer_guilds': {}}
    with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
        config = json.load(f)
    if not isinstance(config, dict):
        logger.error("%s does not contain a JSON object; ignoring its contents.", CONFIG_FILE)
        return {'guilds': {}, 'fluxer_guilds': {}}
    config.setdefault('guilds', {})
    config.setdefault('fluxer_guilds', {})
    return config


def save_config(config):
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(config, f, indent=4, ensure_ascii=False)


def load_token():
    """Load Discord bot token from DISCORD_TOKEN env var or token.json.

    Returns None if neither is configured so the process can run Fluxer-only.
    """
    env_token = (os.getenv('DISCORD_TOKEN') or '').strip()
    if env_token:
        return env_token
    if not os.path.exists(TOKEN_FILE):
        return None
    try:
        with open(TOKEN_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
            token = (data.get('token') or '').strip()
            return token or None
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("Failed to read %s: %s", TOKEN_FILE, exc)
        return None


def load_fluxer_config():
    """Load self-hosted Fluxer settings from fluxer_token.json and/or environment variables.

    Returns dict ``{'token': ..., 'api_url': ..., 'gateway_url': ..., 'prefixes': ...}``
    or None if Fluxer is not configured.
    """
    file_data = {}
    if os.path.exists(FLUXER_TOKEN_FILE):
        try:
            with open(FLUXER_TOKEN_FILE, 'r', encoding='utf-8') as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    file_data = loaded
        except (json.JSONDecodeError, OSError) as exc:
            logger.error("Failed to read %s: %s", FLUXER_TOKEN_FILE, exc)

    token = (os.getenv('FLUXER_TOKEN') or file_data.get('token') or '').strip()
    api_url = (os.getenv('FLUXER_API_URL') or file_data.get('api_url') or '').strip()
    gateway_url = (os.getenv('FLUXER_GATEWAY_URL') or file_data.get('gateway_url') or '').strip() or None
    raw_prefixes = os.getenv('FLUXER_COMMAND_PREFIXES') or file_data.get('command_prefixes') or '/,!'
    if isinstance(raw_prefixes, str):
        prefixes = [p.strip() for p in raw_prefixes.split(',') if p.strip()]
    else:
        prefixes = list(raw_prefixes)

    if not token or not api_url:
        if token and not api_url:
            logger.warning("Fluxer token found, but FLUXER_API_URL is not set. Skipping Fluxer bot.")
        return None

    return {
        'token': token,
        'api_url': api_url,
        'gateway_url': gateway_url,
        'prefixes': prefixes or ['/', '!'],
    }


shared_config = load_config()
bot.config = shared_config


def save_bot_config():
    save_config(shared_config)


bot.save_config = save_bot_config
fluxer_bot = None
_web_console_mod = None


# Start Web Console in background thread
def start_web_console_thread():
    """Start the web console in a daemon thread"""
    global _web_console_mod
    try:
        import web_console
        _web_console_mod = web_console
        logger.info("Starting web console in background thread...")
        web_console.bot_instance = bot
        web_console.fluxer_bot_instance = fluxer_bot
        console_thread = threading.Thread(target=web_console.run_web_console, daemon=True)
        console_thread.start()
        logger.info(f"✓ Web console started - Access at http://localhost:{web_console.PORT}")
    except ImportError as e:
        logger.warning(f"Web console not available: {e}")
        logger.warning("Install Flask to enable web console: pip install flask")
    except Exception as e:
        logger.error(f"Failed to start web console: {e}")


# Start web console immediately
start_web_console_thread()


# Load cogs on a bot instance (Discord or Fluxer)
async def load_extensions(target_bot, label="Main Bot"):
    for cog in EXTENSIONS:
        try:
            await target_bot.load_extension(cog)
            logger.info(f'[{label}] Loaded cog: {cog}')
        except Exception as e:
            logger.error(f'[{label}] Failed to load cog {cog}: {e}')


# Discord bot events
@bot.event
async def on_ready():
    logger.info(f'[Discord] Logged in as {bot.user.name} ({bot.user.id})')
    update_bot_guilds("Main Bot", bot)

    await bot.change_presence(
        activity=discord.Activity(
            type=discord.ActivityType.playing,
            name="/help"
        )
    )
    logger.info('Bot status set to: /help | vnclub.figamin.net')

    try:
        synced = await bot.tree.sync()
        logger.info(f'[Discord] Synced {len(synced)} slash commands')
        for cmd in synced:
            logger.info(f'  - {cmd.name}')
    except Exception as e:
        logger.error(f'[Discord] Failed to sync slash commands: {e}')

    if not hasattr(bot, '_registry_update_task'):
        bot._registry_update_task = bot.loop.create_task(periodic_guild_update("Main Bot", bot))


async def periodic_guild_update(bot_name, target_bot):
    """Update guild registry every 5 minutes"""
    await target_bot.wait_until_ready()
    while not target_bot.is_closed():
        try:
            await asyncio.sleep(300)
            update_bot_guilds(bot_name, target_bot)
        except Exception as e:
            logger.error(f"Error updating guild registry for {bot_name}: {e}")


@bot.event
async def on_guild_join(guild):
    logger.info(f"[Discord] Joined new guild: {guild.name} ({guild.id})")
    update_bot_guilds("Main Bot", bot)


@bot.event
async def on_guild_remove(guild):
    logger.info(f"[Discord] Left guild: {guild.name} ({guild.id})")
    update_bot_guilds("Main Bot", bot)


# Main Discord bot coroutine
async def main():
    token = load_token()
    if not token:
        logger.info("No Discord token found (DISCORD_TOKEN or token.json). Skipping Discord bot.")
        return

    async with bot:
        try:
            await load_extensions(bot, "Discord")
            await bot.start(token)
        finally:
            logger.info("Cleaning up Discord guild registry...")
            remove_bot_guilds("Main Bot")


# Self-hosted Fluxer bot coroutine
async def start_fluxer_bot():
    """Start the self-hosted Fluxer bot concurrently with the same cogs."""
    global fluxer_bot
    cfg = load_fluxer_config()
    if not cfg:
        logger.info("Fluxer not configured (FLUXER_TOKEN/FLUXER_API_URL or fluxer_token.json). Skipping Fluxer bot.")
        return

    from fluxer_adapter import FluxerBot

    fluxer_bot = FluxerBot(
        api_url=cfg['api_url'],
        gateway_url=cfg['gateway_url'],
        command_prefixes=cfg['prefixes'],
        intents=intents,
        description="Expandable Welcome Bot (Fluxer)",
        config=PlatformConfigView(shared_config, guilds_key='fluxer_guilds'),
        save_config=save_bot_config,
    )
    if _web_console_mod is not None:
        _web_console_mod.fluxer_bot_instance = fluxer_bot

    @fluxer_bot.event
    async def on_ready():
        logger.info(f'[Fluxer] Logged in as {fluxer_bot.user.name} ({fluxer_bot.user.id})')
        update_bot_guilds("Fluxer Bot", fluxer_bot)
        synced = await fluxer_bot.tree.sync()
        logger.info(f'[Fluxer] Indexed {len(synced)} commands (prefixes: {fluxer_bot.tree.prefixes})')
        if not hasattr(fluxer_bot, '_registry_update_task'):
            fluxer_bot._registry_update_task = asyncio.create_task(
                periodic_guild_update("Fluxer Bot", fluxer_bot)
            )

    @fluxer_bot.event
    async def on_guild_join(guild):
        logger.info(f"[Fluxer] Joined new guild: {guild.name} ({guild.id})")
        update_bot_guilds("Fluxer Bot", fluxer_bot)

    @fluxer_bot.event
    async def on_guild_remove(guild):
        logger.info(f"[Fluxer] Left guild: {guild.name} ({guild.id})")
        update_bot_guilds("Fluxer Bot", fluxer_bot)

    async with fluxer_bot:
        try:
            await load_extensions(fluxer_bot, "Fluxer")
            await fluxer_bot.start(cfg['token'])
        finally:
            logger.info("Cleaning up Fluxer guild registry...")
            remove_bot_guilds("Fluxer Bot")


# Anime bot startup function
async def start_anime_bot():
    """Start the anime bot in a separate task"""
    try:
        anime_bot_path = Path(__file__).parent / 'sub-bots' / 'anime-bot'
        if not anime_bot_path.exists():
            logger.warning(f'Anime bot directory not found at {anime_bot_path}')
            return

        logger.info('Starting anime bot...')
        anime_token_path = anime_bot_path / 'token.json'
        anime_main_path = anime_bot_path / 'main.py'

        if not anime_token_path.exists():
            logger.warning(f'Anime bot token.json not found at {anime_token_path}. Skipping anime bot.')
            return

        if not anime_main_path.exists():
            logger.warning(f'Anime bot main.py not found at {anime_main_path}. Skipping anime bot.')
            return

        spec = importlib.util.spec_from_file_location('anime_bot_main', anime_main_path)
        if spec is None or spec.loader is None:
            logger.error('Unable to load anime bot module spec')
            return

        anime_module = importlib.util.module_from_spec(spec)
        sys.modules['anime_bot_main'] = anime_module
        spec.loader.exec_module(anime_module)

        anime_main_coroutine = getattr(anime_module, 'main', None)
        if anime_main_coroutine is None or not asyncio.iscoroutinefunction(anime_main_coroutine):
            logger.error('Anime bot module main() coroutine not found')
            return

        await anime_main_coroutine()

    except Exception as e:
        logger.error(f'Failed to start anime bot: {e}', exc_info=True)


# Combined main function to run Discord, Fluxer, and Anime bot concurrently
async def run_both_bots():
    """Run Discord bot, Fluxer bot, and anime bot concurrently (each optional)."""
    has_discord = load_token() is not None
    has_fluxer = load_fluxer_config() is not None
    if not has_discord and not has_fluxer:
        logger.error(
            "Neither Discord (token.json / DISCORD_TOKEN) nor Fluxer "
            "(fluxer_token.json / FLUXER_TOKEN + FLUXER_API_URL) is configured."
        )
        return

    try:
        tasks = [
            asyncio.create_task(main()),
            asyncio.create_task(start_fluxer_bot()),
            asyncio.create_task(start_anime_bot()),
        ]
        await asyncio.gather(*tasks)
    except Exception as e:
        logger.error(f'Error running bots: {e}', exc_info=True)
    finally:
        try:
            from utils.pg_db import get_pg_db
            await get_pg_db().close()
        except Exception as e:
            logger.debug(f"Error closing PG pools on shutdown: {e}")


# Pyodide-compatible execution
if platform.system() == "Emscripten":
    asyncio.ensure_future(run_both_bots())
else:
    if __name__ == "__main__":
        asyncio.run(run_both_bots())
