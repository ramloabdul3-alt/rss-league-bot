import os
import re
import json
import time
import hmac
import base64
import logging
from pathlib import Path
from collections import defaultdict, deque
from datetime import timedelta

import discord
from discord import app_commands
from discord.ext import commands
from aiohttp import web

# =====================================================
# CONFIGURATION
# =====================================================

TOKEN = os.getenv("DISCORD_TOKEN")
API_SECRET = os.getenv("DASHBOARD_API_SECRET", "")
PORT = int(os.getenv("PORT", os.getenv("SERVER_PORT", "8080")))

SETTINGS_FILE = Path("guild_settings.json")
PROFILE_FILE = Path("bot_profile.json")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("RSS-League-Security")

if not TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN environment variable.")

# =====================================================
# SETTINGS
# =====================================================

DEFAULT_SETTINGS = {
    "prefix": "!",
    "automod": True,
    "block_links": True,
    "allowed_link_channels": [],
    "modlog_channel": None,
    "spam_limit": 6,
    "mention_limit": 5
}

DEFAULT_PROFILE = {
    "status": "online",
    "activity_type": "playing",
    "activity_text": "RSS League"
}


def read_json(path, fallback):
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        log.exception("Could not load %s", path)

    return fallback.copy()


settings = read_json(SETTINGS_FILE, {})
profile_settings = read_json(PROFILE_FILE, DEFAULT_PROFILE)


def save_settings():
    try:
        SETTINGS_FILE.write_text(
            json.dumps(settings, indent=4),
            encoding="utf-8"
        )
    except Exception:
        log.exception("Could not save guild settings")


def save_profile():
    try:
        PROFILE_FILE.write_text(
            json.dumps(profile_settings, indent=4),
            encoding="utf-8"
        )
    except Exception:
        log.exception("Could not save profile settings")


def get_settings(guild_id):
    key = str(guild_id)

    if key not in settings:
        settings[key] = DEFAULT_SETTINGS.copy()

    for name, value in DEFAULT_SETTINGS.items():
        settings[key].setdefault(name, value)

    return settings[key]


def get_prefix(bot, message):
    if message.guild is None:
        return "!"

    return get_settings(message.guild.id).get("prefix", "!")


# =====================================================
# BOT
# =====================================================

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True

MANAGEMENT_ROLES = {
    "owner",
    "owners",
    "co-owner",
    "head management"
}

LINK_PATTERN = re.compile(
    r"(https?://|www\.|discord\.gg/|discord\.com/invite/)",
    re.IGNORECASE
)

warnings_store = defaultdict(lambda: defaultdict(list))
message_times = defaultdict(lambda: defaultdict(deque))


def is_management(member):
    return any(
        role.name.casefold() in MANAGEMENT_ROLES
        for role in member.roles
    )


class RSSBot(commands.Bot):
    async def setup_hook(self):
        app = web.Application(middlewares=[api_auth_middleware])

        app.router.add_get("/api/health", api_health)
        app.router.add_get("/api/guilds", api_guilds)
        app.router.add_get("/api/guilds/{guild_id}", api_get_guild)
        app.router.add_patch(
            "/api/guilds/{guild_id}/settings",
            api_update_settings
        )
        app.router.add_get("/api/profile", api_get_profile)
        app.router.add_patch("/api/profile", api_update_profile)

        self.api_runner = web.AppRunner(app)
        await self.api_runner.setup()

        site = web.TCPSite(self.api_runner, "0.0.0.0", PORT)
        await site.start()

        log.info("Dashboard API started on port %s", PORT)

        try:
            synced = await self.tree.sync()
            log.info("Synced %s slash commands.", len(synced))
        except Exception:
            log.exception("Slash command synchronization failed.")


bot = RSSBot(
    command_prefix=get_prefix,
    intents=intents,
    allowed_mentions=discord.AllowedMentions.none(),
    help_command=None
)

# =====================================================
# DASHBOARD API AUTH
# =====================================================

@web.middleware
async def api_auth_middleware(request, handler):
    if request.path == "/api/health":
        return await handler(request)

    if not API_SECRET:
        return web.json_response(
            {"error": "API secret is not configured"},
            status=503
        )

    supplied = (
        request.headers.get("X-Dashboard-Secret")
        or request.headers.get("X-API-Secret")
        or ""
    )

    if not supplied:
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            supplied = auth[7:].strip()

    if not hmac.compare_digest(supplied, API_SECRET):
        return web.json_response({"error": "Unauthorized"}, status=401)

    return await handler(request)


# =====================================================
# DASHBOARD API
# =====================================================

async def api_health(request):
    return web.json_response({
        "status": "ok",
        "bot_ready": bot.is_ready(),
        "guild_count": len(bot.guilds)
    })


async def api_guilds(request):
    return web.json_response({
        "guilds": [
            {
                "id": str(guild.id),
                "name": guild.name,
                "icon": guild.icon.url if guild.icon else None,
                "member_count": guild.member_count,
                "settings": get_settings(guild.id)
            }
            for guild in bot.guilds
        ]
    })


async def api_get_guild(request):
    try:
        guild_id = int(request.match_info["guild_id"])
    except ValueError:
        return web.json_response({"error": "Invalid server ID"}, status=400)

    guild = bot.get_guild(guild_id)

    if guild is None:
        return web.json_response(
            {"error": "Bot is not in this server"},
            status=404
        )

    return web.json_response({
        "id": str(guild.id),
        "name": guild.name,
        "icon": guild.icon.url if guild.icon else None,
        "member_count": guild.member_count,
        "settings": get_settings(guild.id)
    })


async def api_update_settings(request):
    try:
        guild_id = int(request.match_info["guild_id"])
        payload = await request.json()
    except (ValueError, json.JSONDecodeError):
        return web.json_response({"error": "Invalid request"}, status=400)

    guild = bot.get_guild(guild_id)
    if guild is None:
        return web.json_response({"error": "Server not found"}, status=404)

    if not isinstance(payload, dict):
        return web.json_response({"error": "Expected JSON object"}, status=400)

    config = get_settings(guild.id)

    for key, value in payload.items():
        if key in ("automod", "block_links") and isinstance(value, bool):
            config[key] = value

        elif key == "prefix":
            if isinstance(value, str) and 1 <= len(value) <= 5:
                config[key] = value

        elif key in ("spam_limit", "mention_limit"):
            if isinstance(value, int) and 1 <= value <= 50:
                config[key] = value

        elif key == "modlog_channel":
            if value is None:
                config[key] = None
            elif str(value).isdigit():
                config[key] = int(value)

        elif key == "allowed_link_channels" and isinstance(value, list):
            config[key] = [
                int(item) for item in value if str(item).isdigit()
            ]

    save_settings()

    return web.json_response({
        "id": str(guild.id),
        "name": guild.name,
        "settings": config
    })


async def api_get_profile(request):
    return web.json_response({
        "profile": profile_settings,
        "bot": {
            "id": str(bot.user.id) if bot.user else None,
            "name": bot.user.name if bot.user else None,
            "avatar": bot.user.display_avatar.url if bot.user else None
        }
    })


async def api_update_profile(request):
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    if not isinstance(payload, dict):
        return web.json_response({"error": "Expected JSON object"}, status=400)

    # Change status/activity. Discord presence is controlled by the bot.
    status_value = payload.get("status", profile_settings["status"])
    activity_type = payload.get(
        "activity_type",
        profile_settings["activity_type"]
    )
    activity_text = payload.get(
        "activity_text",
        profile_settings["activity_text"]
    )

    valid_statuses = {"online", "idle", "dnd", "invisible"}
    valid_activities = {"playing", "listening", "watching", "competing"}

    if status_value not in valid_statuses:
        return web.json_response({"error": "Invalid status"}, status=400)

    if activity_type not in valid_activities:
        return web.json_response(
            {"error": "Invalid activity type"},
            status=400
        )

    if not isinstance(activity_text, str) or len(activity_text) > 128:
        return web.json_response(
            {"error": "Activity text must be 128 characters or fewer"},
            status=400
        )

    profile_settings.update({
        "status": status_value,
        "activity_type": activity_type,
        "activity_text": activity_text
    })

    await apply_profile_presence()
    save_profile()

    return web.json_response({
        "success": True,
        "profile": profile_settings
    })


async def apply_profile_presence():
    status_map = {
        "online": discord.Status.online,
        "idle": discord.Status.idle,
        "dnd": discord.Status.dnd,
        "invisible": discord.Status.invisible
    }

    activity_map = {
        "playing": discord.ActivityType.playing,
        "listening": discord.ActivityType.listening,
        "watching": discord.ActivityType.watching,
        "competing": discord.ActivityType.competing
    }

    activity_text = profile_settings.get("activity_text", "RSS League")
    activity = (
        discord.Activity(
            type=activity_map[profile_settings["activity_type"]],
            name=activity_text
        )
        if activity_text
        else None
    )

    await bot.change_presence(
        status=status_map[profile_settings["status"]],
        activity=activity
    )


# =====================================================
# MODERATION LOGS
# =====================================================

async def send_modlog(guild, title, description):
    channel_id = get_settings(guild.id).get("modlog_channel")
    if not channel_id:
        return

    channel = guild.get_channel(int(channel_id))
    if channel is None:
        return

    embed = discord.Embed(
        title=title,
        description=description,
        color=discord.Color.dark_blue(),
        timestamp=discord.utils.utcnow()
    )

    try:
        await channel.send(embed=embed)
    except discord.HTTPException:
        log.exception("Could not send moderation log")


# =====================================================
# EVENTS
# =====================================================

@bot.event
async def on_ready():
    log.info("RSS League Security is online as %s", bot.user)
    log.info("Connected to %s servers.", len(bot.guilds))
    await apply_profile_presence()


@bot.event
async def on_guild_join(guild):
    get_settings(guild.id)
    save_settings()

    embed = discord.Embed(
        title="RSS League Security",
        description=(
            "Thanks for adding RSS League Security!\n\n"
            "Use `/help` or `!help` to see the help guide.\n"
            "Use `/automod` or `!automod` to check AutoMod.\n\n"
            "Open the RSS League dashboard to configure your server."
        ),
        color=discord.Color.dark_blue()
    )
    embed.set_footer(text="Made by data")

    try:
        if guild.owner:
            await guild.owner.send(embed=embed)
    except (discord.Forbidden, discord.HTTPException):
        log.info("Could not DM the owner of %s", guild.name)


@bot.event
async def on_guild_remove(guild):
    log.info("Bot left server: %s", guild.name)


# =====================================================
# PREFIX COMMANDS
# =====================================================

@bot.command(name="help")
async def prefix_help(ctx):
    embed = discord.Embed(
        title="RSS League Security — Help",
        description=(
            f"Your server prefix is `{get_settings(ctx.guild.id)['prefix']}`.\n\n"
            "**Prefix commands**\n"
            "`help` — Show this help\n"
            "`ping` — Check bot response\n"
            "`automod` — Check AutoMod status\n\n"
            "**Slash commands**\n"
            "`/warn`, `/warnings`, `/clearwarnings`\n"
            "`/kick`, `/ban`, `/timeout`, `/untimeout`\n"
            "`/purge`, `/automod`, `/ping`"
        ),
        color=discord.Color.blurple()
    )
    await ctx.reply(embed=embed, mention_author=False)


@bot.command(name="ping")
async def prefix_ping(ctx):
    await ctx.reply(
        f"Pong! {round(bot.latency * 1000)} ms",
        mention_author=False
    )


@bot.command(name="automod")
@commands.has_guild_permissions(manage_guild=True)
async def prefix_automod(ctx):
    config = get_settings(ctx.guild.id)
    status = "ON" if config["automod"] else "OFF"
    await ctx.reply(f"AutoMod is **{status}**.", mention_author=False)


# =====================================================
# SLASH COMMANDS
# =====================================================

@bot.tree.command(name="help", description="Show the bot help guide.")
async def slash_help(interaction: discord.Interaction):
    embed = discord.Embed(
        title="RSS League Security — Help",
        description=(
            "**Moderation**\n"
            "`/warn`, `/warnings`, `/clearwarnings`\n"
            "`/kick`, `/ban`, `/timeout`, `/untimeout`, `/purge`\n\n"
            "**Security**\n"
            "`/automod` — View or change AutoMod\n"
            "`/ping` — Check bot response\n\n"
            "Change the server prefix in the dashboard."
        ),
        color=discord.Color.blurple()
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="ping", description="Check if the bot is responding.")
async def slash_ping(interaction: discord.Interaction):
    await interaction.response.send_message(
        f"Pong! {round(bot.latency * 1000)} ms",
        ephemeral=True
    )


@bot.tree.command(name="automod", description="View or change AutoMod.")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(enabled="Turn AutoMod on or off.")
async def automod(
    interaction: discord.Interaction,
    enabled: bool = None
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "Use this command in a server.",
            ephemeral=True
        )
        return

    config = get_settings(interaction.guild.id)

    if enabled is not None:
        config["automod"] = enabled
        save_settings()

    status = "ON" if config["automod"] else "OFF"
    await interaction.response.send_message(
        f"AutoMod is **{status}**.",
        ephemeral=True
    )


@bot.tree.command(name="warn", description="Warn a server member.")
@app_commands.checks.has_permissions(manage_messages=True)
async def warn(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if member.bot or member.id == interaction.user.id:
        await interaction.response.send_message(
            "You cannot warn that member.",
            ephemeral=True
        )
        return

    entries = warnings_store[interaction.guild.id][member.id]
    entries.append({
        "reason": reason,
        "moderator": interaction.user.id,
        "time": discord.utils.utcnow().isoformat()
    })

    count = len(entries)
    action = ""

    try:
        if count == 2:
            await member.timeout(
                timedelta(hours=24),
                reason="Reached two warnings"
            )
            action = "\nAction: 24-hour timeout"
        elif count >= 3:
            await interaction.guild.ban(
                member,
                reason="Reached three warnings",
                delete_message_seconds=0
            )
            action = "\nAction: Ban"
    except discord.HTTPException:
        action = "\nAutomatic punishment failed."

    embed = discord.Embed(
        title="Member Warned",
        description=(
            f"Member: {member.mention}\n"
            f"Moderator: {interaction.user.mention}\n"
            f"Reason: {reason}\n"
            f"Warnings: {count}{action}"
        ),
        color=discord.Color.orange()
    )

    await interaction.response.send_message(embed=embed)
    await send_modlog(interaction.guild, "Warning Issued", embed.description)


@bot.tree.command(name="warnings", description="Check a member's warnings.")
@app_commands.checks.has_permissions(manage_messages=True)
async def warnings(interaction: discord.Interaction, member: discord.Member):
    count = len(warnings_store[interaction.guild.id][member.id])
    await interaction.response.send_message(
        f"{member.mention} has **{count}** warning(s).",
        ephemeral=True
    )


@bot.tree.command(name="clearwarnings", description="Clear a member's warnings.")
@app_commands.checks.has_permissions(manage_messages=True)
async def clearwarnings(interaction: discord.Interaction, member: discord.Member):
    warnings_store[interaction.guild.id][member.id].clear()
    await interaction.response.send_message(
        f"Cleared warnings for {member.mention}.",
        ephemeral=True
    )


@bot.tree.command(name="kick", description="Kick a server member.")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if member.top_role >= interaction.user.top_role:
        await interaction.response.send_message(
            "You cannot kick someone with an equal or higher role.",
            ephemeral=True
        )
        return

    await member.kick(reason=reason)
    await interaction.response.send_message(
        f"Kicked **{member}**. Reason: {reason}"
    )
    await send_modlog(
        interaction.guild,
        "Member Kicked",
        f"Member: {member}\nModerator: {interaction.user}\nReason: {reason}"
    )


@bot.tree.command(name="ban", description="Ban a server member.")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if member.top_role >= interaction.user.top_role:
        await interaction.response.send_message(
            "You cannot ban someone with an equal or higher role.",
            ephemeral=True
        )
        return

    await interaction.guild.ban(
        member,
        reason=reason,
        delete_message_seconds=0
    )
    await interaction.response.send_message(
        f"Banned **{member}**. Reason: {reason}"
    )
    await send_modlog(
        interaction.guild,
        "Member Banned",
        f"Member: {member}\nModerator: {interaction.user}\nReason: {reason}"
    )


@bot.tree.command(name="timeout", description="Timeout a server member.")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 40320],
    reason: str = "No reason provided"
):
    if member.top_role >= interaction.user.top_role:
        await interaction.response.send_message(
            "You cannot timeout someone with an equal or higher role.",
            ephemeral=True
        )
        return

    await member.timeout(timedelta(minutes=minutes), reason=reason)
    await interaction.response.send_message(
        f"Timed out **{member}** for {minutes} minutes."
    )
    await send_modlog(
        interaction.guild,
        "Member Timed Out",
        f"Member: {member}\nModerator: {interaction.user}\n"
        f"Duration: {minutes} minutes\nReason: {reason}"
    )


@bot.tree.command(name="untimeout", description="Remove a member's timeout.")
@app_commands.checks.has_permissions(moderate_members=True)
async def untimeout(interaction: discord.Interaction, member: discord.Member):
    await member.timeout(None, reason=f"Removed by {interaction.user}")
    await interaction.response.send_message(
        f"Timeout removed for **{member}**."
    )


@bot.tree.command(name="purge", description="Delete recent messages.")
@app_commands.checks.has_permissions(manage_messages=True)
async def purge(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, 1, 100]
):
    await interaction.response.defer(ephemeral=True)

    if not isinstance(interaction.channel, discord.TextChannel):
        await interaction.followup.send(
            "This command only works in a text channel.",
            ephemeral=True
        )
        return

    deleted = await interaction.channel.purge(
        limit=amount,
        reason=f"Purge by {interaction.user}"
    )
    await interaction.followup.send(
        f"Deleted {len(deleted)} messages.",
        ephemeral=True
    )


# =====================================================
# AUTOMOD MESSAGE EVENT
# =====================================================

@bot.event
async def on_message(message):
    if message.author.bot or message.guild is None:
        return

    config = get_settings(message.guild.id)

    if config.get("automod", True) and not is_management(message.author):
        allowed_channels = {
            str(channel_id)
            for channel_id in config.get("allowed_link_channels", [])
        }

        blocked_link = (
            config.get("block_links", True)
            and str(message.channel.id) not in allowed_channels
            and bool(LINK_PATTERN.search(message.content or ""))
        )

        now = time.monotonic()
        times = message_times[message.guild.id][message.author.id]
        times.append(now)

        while times and now - times[0] > 8:
            times.popleft()

        spam = len(times) >= config.get("spam_limit", 6)
        mentions = len(message.mentions) >= config.get("mention_limit", 5)

        if blocked_link or spam or mentions:
            reason = (
                "Blocked link" if blocked_link
                else "Spam detected" if spam
                else "Mention limit exceeded"
            )

            try:
                await message.delete()
            except discord.HTTPException:
                pass

            await send_modlog(
                message.guild,
                "AutoMod Action",
                f"Member: {message.author.mention}\n"
                f"Channel: {message.channel.mention}\n"
                f"Reason: {reason}"
            )

    await bot.process_commands(message)


# =====================================================
# ERROR HANDLING
# =====================================================

@bot.tree.error
async def command_error(interaction, error):
    if isinstance(error, app_commands.MissingPermissions):
        message = "You do not have permission to use this command."
    else:
        log.error("Slash command error: %s", error)
        message = "The command failed. Check the bot host logs."

    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        log.exception("Could not send command error response")


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return

    if isinstance(error, commands.MissingPermissions):
        await ctx.reply("You do not have permission to use this command.")
        return

    log.error("Prefix command error: %s", error)
    await ctx.reply("That command failed. Check the bot host logs.")


# =====================================================
# START
# =====================================================

bot.run(TOKEN, log_handler=None)
