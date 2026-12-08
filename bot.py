import os
import re
import json
import time
import logging
import hmac
from pathlib import Path
from datetime import timedelta
from collections import defaultdict, deque

import discord
from discord import app_commands
from discord.ext import commands
from aiohttp import web


# =========================================================
# CONFIG
# =========================================================

TOKEN = os.getenv("DISCORD_TOKEN")
API_SECRET = os.getenv("DASHBOARD_API_SECRET", "")
PORT = int(os.getenv("PORT", os.getenv("SERVER_PORT", "8080")))

SETTINGS_FILE = Path("guild_settings.json")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("rss-league-security")

if not TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN environment variable.")


# =========================================================
# SETTINGS
# =========================================================

DEFAULT_SETTINGS = {
    "prefix": "!",
    "automod": True,
    "block_links": True,
    "allowed_link_channels": [],
    "modlog_channel": None,
    "spam_limit": 6,
    "mention_limit": 5,
}

def load_settings():
    try:
        if SETTINGS_FILE.exists():
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        log.exception("Could not read guild settings.")
    return {}

def save_settings():
    try:
        SETTINGS_FILE.write_text(
            json.dumps(settings, indent=2),
            encoding="utf-8",
        )
    except Exception:
        log.exception("Could not save guild settings.")

settings = load_settings()

def get_settings(guild_id: int):
    key = str(guild_id)
    if key not in settings:
        settings[key] = DEFAULT_SETTINGS.copy()
        save_settings()

    current = settings[key]
    for name, value in DEFAULT_SETTINGS.items():
        current.setdefault(name, value)

    return current


# =========================================================
# DISCORD BOT
# =========================================================

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents,
    allowed_mentions=discord.AllowedMentions.none(),
)

warnings_store = defaultdict(lambda: defaultdict(list))
message_times = defaultdict(lambda: defaultdict(deque))

MANAGEMENT_ROLES = {
    "owner",
    "owners",
    "co-owner",
    "head management",
}

LINK_PATTERN = re.compile(
    r"(https?://|www\.|discord\.gg/|discord\.com/invite/)",
    re.IGNORECASE,
)


def is_management(member: discord.Member) -> bool:
    return any(
        role.name.casefold() in MANAGEMENT_ROLES
        for role in getattr(member, "roles", [])
    )


def can_moderate(member: discord.Member) -> bool:
    return (
        member.guild_permissions.manage_messages
        or member.guild_permissions.manage_guild
        or member.guild_permissions.administrator
    )


async def send_modlog(guild: discord.Guild, title: str, description: str):
    cfg = get_settings(guild.id)
    channel_id = cfg.get("modlog_channel")

    if not channel_id:
        return

    channel = guild.get_channel(int(channel_id))
    if channel is None:
        return

    embed = discord.Embed(
        title=title,
        description=description,
        color=discord.Color.dark_blue(),
        timestamp=discord.utils.utcnow(),
    )

    try:
        await channel.send(embed=embed)
    except discord.HTTPException:
        log.exception("Could not send modlog in guild %s", guild.id)


async def get_member(guild: discord.Guild, user: discord.Member):
    member = guild.get_member(user.id)
    if member is not None:
        return member

    try:
        return await guild.fetch_member(user.id)
    except discord.HTTPException:
        return None


# =========================================================
# STARTUP / SHUTDOWN
# =========================================================

@bot.event
async def setup_hook():
    # Sync slash commands with Discord.
    try:
        synced = await bot.tree.sync()
        log.info("Synced %s application commands.", len(synced))
    except Exception:
        log.exception("Slash command sync failed.")

    # Start the dashboard API server.
    app = web.Application()
    app.router.add_get("/api/health", api_health)
    app.router.add_get("/api/guilds", api_guilds)
    app.router.add_get("/api/guilds/{guild_id}", api_get_guild)
    app.router.add_patch("/api/guilds/{guild_id}/settings", api_patch_settings)

    app.middlewares.append(api_auth_middleware)

    runner = web.AppRunner(app)
    await runner.setup()

    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    bot.api_runner = runner
    log.info("Dashboard API listening on 0.0.0.0:%s", PORT)


@bot.event
async def on_ready():
    log.info("Logged in as %s (%s)", bot.user, bot.user.id)


@bot.event
async def on_guild_join(guild: discord.Guild):
    embed = discord.Embed(
        title="RSS League Security",
        description=(
            "Thanks for adding RSS League Security.\n"
            "Use `/automod` to check AutoMod settings and "
            "configure the dashboard to manage your server."
        ),
        color=discord.Color.dark_blue(),
    )
    embed.set_footer(text="Made by data")

    try:
        await guild.owner.send(embed=embed)
    except (discord.Forbidden, discord.HTTPException):
        pass


# =========================================================
# AUTOMOD
# =========================================================

@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or message.guild is None:
        return

    cfg = get_settings(message.guild.id)

    if cfg.get("automod", True) and not is_management(message.author):
        allowed_channels = {
            str(channel_id)
            for channel_id in cfg.get("allowed_link_channels", [])
        }

        link_blocked = (
            cfg.get("block_links", True)
            and str(message.channel.id) not in allowed_channels
            and LINK_PATTERN.search(message.content or "")
        )

        now = time.monotonic()
        times = message_times[message.guild.id][message.author.id]
        times.append(now)

        while times and now - times[0] > 8:
            times.popleft()

        spam_limit = int(cfg.get("spam_limit", 6))
        mention_limit = int(cfg.get("mention_limit", 5))
        too_many_mentions = len(message.mentions) >= mention_limit
        spam_detected = len(times) >= spam_limit

        if link_blocked or too_many_mentions or spam_detected:
            reason = (
                "Blocked link" if link_blocked
                else "Mention limit exceeded" if too_many_mentions
                else "Spam detected"
            )

            try:
                await message.delete()
            except discord.HTTPException:
                pass

            await send_modlog(
                message.guild,
                "AutoMod action",
                f"**User:** {message.author.mention}\n"
                f"**Channel:** {message.channel.mention}\n"
                f"**Reason:** {reason}",
            )

    await bot.process_commands(message)


# =========================================================
# SLASH COMMAND ERROR HANDLING
# =========================================================

@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
):
    if isinstance(error, app_commands.MissingPermissions):
        message = "You don’t have permission to use that command."
    elif isinstance(error, app_commands.NoPrivateMessage):
        message = "This command can only be used in a server."
    else:
        log.exception(
            "Slash command failed: %s",
            error,
            exc_info=error,
        )
        message = "The command failed. Check the bot host logs for the error."

    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        log.exception("Could not send slash-command error response.")


# =========================================================
# BASIC COMMANDS
# =========================================================

@bot.tree.command(name="ping", description="Check whether the bot is responding.")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(
        f"Pong! Latency: {round(bot.latency * 1000)} ms",
        ephemeral=True,
    )


@bot.tree.command(name="automod", description="View or change AutoMod.")
@app_commands.describe(enabled="Set AutoMod on or off.")
@app_commands.checks.has_permissions(manage_guild=True)
async def automod(
    interaction: discord.Interaction,
    enabled: bool = None,
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "Use this command in a server.",
            ephemeral=True,
        )
        return

    cfg = get_settings(interaction.guild.id)

    if enabled is not None:
        cfg["automod"] = enabled
        save_settings()

    status = "enabled" if cfg.get("automod", True) else "disabled"
    await interaction.response.send_message(
        f"AutoMod is **{status}**.",
        ephemeral=True,
    )


@bot.tree.command(name="warn", description="Warn a member.")
@app_commands.describe(member="Member to warn.", reason="Reason for the warning.")
@app_commands.checks.has_permissions(manage_messages=True)
async def warn(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided",
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "Use this command in a server.",
            ephemeral=True,
        )
        return

    if member.bot or member.id == interaction.user.id:
        await interaction.response.send_message(
            "You can’t warn that member.",
            ephemeral=True,
        )
        return

    entries = warnings_store[interaction.guild.id][member.id]
    entries.append({
        "reason": reason,
        "moderator": interaction.user.id,
        "time": discord.utils.utcnow().isoformat(),
    })

    count = len(entries)
    punishment = ""

    try:
        if count == 2:
            await member.timeout(
                timedelta(hours=24),
                reason="Reached two warnings",
            )
            punishment = "\n**Action:** 24-hour timeout"
        elif count >= 3:
            await interaction.guild.ban(
                member,
                reason="Reached three or more warnings",
                delete_message_seconds=0,
            )
            punishment = "\n**Action:** Ban"
    except discord.HTTPException:
        punishment = "\n**Note:** The warning was saved, but the automatic action failed."

    embed = discord.Embed(
        title="Member warned",
        description=(
            f"**Member:** {member.mention}\n"
            f"**Moderator:** {interaction.user.mention}\n"
            f"**Reason:** {reason}\n"
            f"**Total warnings:** {count}"
            f"{punishment}"
        ),
        color=discord.Color.orange(),
    )

    await interaction.response.send_message(embed=embed)
    await send_modlog(interaction.guild, "Warning issued", embed.description)


@bot.tree.command(name="warnings", description="View a member's warning count.")
@app_commands.checks.has_permissions(manage_messages=True)
async def warnings(
    interaction: discord.Interaction,
    member: discord.Member,
):
    entries = warnings_store[interaction.guild.id][member.id]
    await interaction.response.send_message(
        f"{member.mention} has **{len(entries)}** warning(s).",
        ephemeral=True,
    )


@bot.tree.command(name="clearwarnings", description="Clear a member's warnings.")
@app_commands.checks.has_permissions(manage_messages=True)
async def clearwarnings(
    interaction: discord.Interaction,
    member: discord.Member,
):
    warnings_store[interaction.guild.id][member.id].clear()
    await interaction.response.send_message(
        f"Cleared warnings for {member.mention}.",
        ephemeral=True,
    )


@bot.tree.command(name="kick", description="Kick a member.")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided",
):
    if member.top_role >= interaction.user.top_role:
        await interaction.response.send_message(
            "You can’t kick a member with an equal or higher role.",
            ephemeral=True,
        )
        return

    await member.kick(reason=reason)
    await interaction.response.send_message(
        f"Kicked **{member}**. Reason: {reason}",
    )
    await send_modlog(
        interaction.guild,
        "Member kicked",
        f"**Member:** {member}\n**Moderator:** {interaction.user}\n**Reason:** {reason}",
    )


@bot.tree.command(name="ban", description="Ban a member.")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided",
):
    if member.top_role >= interaction.user.top_role:
        await interaction.response.send_message(
            "You can’t ban a member with an equal or higher role.",
            ephemeral=True,
        )
        return

    await interaction.guild.ban(
        member,
        reason=reason,
        delete_message_seconds=0,
    )
    await interaction.response.send_message(
        f"Banned **{member}**. Reason: {reason}",
    )
    await send_modlog(
        interaction.guild,
        "Member banned",
        f"**Member:** {member}\n**Moderator:** {interaction.user}\n**Reason:** {reason}",
    )


@bot.tree.command(name="timeout", description="Timeout a member.")
@app_commands.describe(minutes="Timeout duration in minutes.")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 40320],
    reason: str = "No reason provided",
):
    if member.top_role >= interaction.user.top_role:
        await interaction.response.send_message(
            "You can’t timeout a member with an equal or higher role.",
            ephemeral=True,
        )
        return

    await member.timeout(timedelta(minutes=minutes), reason=reason)
    await interaction.response.send_message(
        f"Timed out **{member}** for {minutes} minute(s). Reason: {reason}",
    )
    await send_modlog(
        interaction.guild,
        "Member timed out",
        f"**Member:** {member}\n**Moderator:** {interaction.user}\n"
        f"**Duration:** {minutes} minute(s)\n**Reason:** {reason}",
    )


@bot.tree.command(name="untimeout", description="Remove a member's timeout.")
@app_commands.checks.has_permissions(moderate_members=True)
async def untimeout(
    interaction: discord.Interaction,
    member: discord.Member,
):
    await member.timeout(None, reason=f"Removed by {interaction.user}")
    await interaction.response.send_message(
        f"Removed timeout for **{member}**.",
    )


@bot.tree.command(name="purge", description="Delete recent messages.")
@app_commands.checks.has_permissions(manage_messages=True)
async def purge(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, 1, 100],
):
    await interaction.response.defer(ephemeral=True)

    if not isinstance(interaction.channel, discord.TextChannel):
        await interaction.followup.send(
            "This command only works in a text channel.",
            ephemeral=True,
        )
        return

    deleted = await interaction.channel.purge(
        limit=amount,
        reason=f"Purge by {interaction.user}",
    )

    await interaction.followup.send(
        f"Deleted {len(deleted)} message(s).",
        ephemeral=True,
    )


# =========================================================
# DASHBOARD API
# =========================================================

@web.middleware
async def api_auth_middleware(request: web.Request, handler):
    # Health check is public so the host/browser can test reachability.
    if request.path == "/api/health":
        return await handler(request)

    if not API_SECRET:
        return web.json_response(
            {"error": "Dashboard API secret is not configured."},
            status=503,
        )

    supplied = (
        request.headers.get("X-Dashboard-Secret")
        or request.headers.get("X-API-Secret")
        or ""
    )

    if not supplied:
        authorization = request.headers.get("Authorization", "")
        if authorization.lower().startswith("bearer "):
            supplied = authorization[7:].strip()

    if not hmac.compare_digest(supplied, API_SECRET):
        return web.json_response(
            {"error": "Unauthorized"},
            status=401,
        )

    return await handler(request)


async def api_health(request: web.Request):
    return web.json_response({
        "status": "ok",
        "bot_ready": bot.is_ready(),
        "guild_count": len(bot.guilds),
    })


async def api_guilds(request: web.Request):
    guild_list = []

    for guild in bot.guilds:
        guild_list.append({
            "id": str(guild.id),
            "name": guild.name,
            "member_count": guild.member_count,
            "settings": get_settings(guild.id),
        })

    return web.json_response({"guilds": guild_list})


async def api_get_guild(request: web.Request):
    guild_id = request.match_info["guild_id"]

    try:
        guild = bot.get_guild(int(guild_id))
    except ValueError:
        guild = None

    if guild is None:
        return web.json_response(
            {"error": "Guild not found"},
            status=404,
        )

    return web.json_response({
        "guild_id": str(guild.id),
        "name": guild.name,
        "settings": get_settings(guild.id),
    })


async def api_patch_settings(request: web.Request):
    guild_id = request.match_info["guild_id"]

    try:
        guild = bot.get_guild(int(guild_id))
    except ValueError:
        guild = None

    if guild is None:
        return web.json_response(
            {"error": "Guild not found"},
            status=404,
        )

    try:
        payload = await request.json()
    except Exception:
        return web.json_response(
            {"error": "Request body must be valid JSON"},
            status=400,
        )

    if not isinstance(payload, dict):
        return web.json_response(
            {"error": "Request body must be a JSON object"},
            status=400,
        )

    allowed_keys = set(DEFAULT_SETTINGS.keys())
    cfg = get_settings(guild.id)

    for key, value in payload.items():
        if key not in allowed_keys:
            continue

        if key in {"automod", "block_links"}:
            if isinstance(value, bool):
                cfg[key] = value

        elif key in {"prefix"}:
            if isinstance(value, str) and 1 <= len(value) <= 5:
                cfg[key] = value

        elif key in {"spam_limit", "mention_limit"}:
            if isinstance(value, int) and 1 <= value <= 50:
                cfg[key] = value

        elif key == "modlog_channel":
            if value is None:
                cfg[key] = None
            elif str(value).isdigit():
                cfg[key] = int(value)

        elif key == "allowed_link_channels":
            if isinstance(value, list):
                valid_ids = [
                    int(item)
                    for item in value
                    if str(item).isdigit()
                ]
                cfg[key] = valid_ids

    save_settings()

    return web.json_response({
        "guild_id": str(guild.id),
        "settings": cfg,
    })


# =========================================================
# RUN
# =========================================================

bot.run(TOKEN, log_handler=None)
