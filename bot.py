
import os
import re
import json
import time
import logging
from pathlib import Path
from datetime import timedelta
from collections import defaultdict, deque

import discord
from discord.ext import commands
from discord import app_commands
from aiohttp import web

# ==========================================
# CONFIGURATION
# ==========================================

TOKEN = os.getenv("DISCORD_TOKEN")
API_SECRET = os.getenv("DASHBOARD_API_SECRET")
PORT = int(os.getenv("SERVER_PORT", os.getenv("PORT", "8080")))

DEFAULT_PREFIX = "!"
SETTINGS_FILE = Path("guild_settings.json")

AUTHORIZED_ROLES = {
    "owner",
    "owners",
    "co-owner",
    "head management",
}

BAD_WORDS = {"fuck", "shit", "bitch", "asshole"}

LINK_PATTERN = re.compile(
    r"(https?://|www\.|discord\.gg/|discord\.com/invite/)",
    re.IGNORECASE,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)

log = logging.getLogger("RSSLeagueBot")

warnings = defaultdict(int)
recent_messages = defaultdict(deque)


# ==========================================
# SETTINGS
# ==========================================

def load_settings():
    try:
        with SETTINGS_FILE.open("r", encoding="utf-8") as file:
            data = json.load(file)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


settings = load_settings()


def save_settings():
    temporary_file = SETTINGS_FILE.with_suffix(".tmp")
    with temporary_file.open("w", encoding="utf-8") as file:
        json.dump(settings, file, indent=4)
    temporary_file.replace(SETTINGS_FILE)


def get_settings(guild_id):
    return settings.setdefault(
        str(guild_id),
        {
            "prefix": DEFAULT_PREFIX,
            "automod": True,
            "block_links": True,
            "allowed_link_channels": [],
            "modlog_channel": None,
            "spam_limit": 6,
            "mention_limit": 5,
        },
    )


async def get_prefix(bot, message):
    if message.guild is None:
        return DEFAULT_PREFIX
    return get_settings(message.guild.id).get("prefix", DEFAULT_PREFIX)


# ==========================================
# PERMISSIONS AND EMBEDS
# ==========================================

def is_authorized(member):
    if member.guild_permissions.administrator:
        return True

    return any(
        role.name.lower() in AUTHORIZED_ROLES
        for role in member.roles
    )


def make_embed(title, description, color=discord.Color.blue()):
    return discord.Embed(
        title=title,
        description=description,
        color=color,
        timestamp=discord.utils.utcnow(),
    )


async def send_log(guild, title, description, color=discord.Color.orange()):
    if guild is None:
        return

    channel_id = get_settings(guild.id).get("modlog_channel")
    if not channel_id:
        return

    channel = guild.get_channel(int(channel_id))
    if channel is None:
        return

    try:
        await channel.send(embed=make_embed(title, description, color))
    except (discord.Forbidden, discord.HTTPException):
        log.warning("Could not send moderation log in %s", guild.name)


async def respond(interaction, content=None, embed=None):
    try:
        if interaction.response.is_done():
            await interaction.followup.send(
                content=content, embed=embed, ephemeral=True
            )
        else:
            await interaction.response.send_message(
                content=content, embed=embed, ephemeral=True
            )
    except discord.HTTPException:
        log.exception("Could not respond to interaction")


# ==========================================
# AUTOMOD
# ==========================================

def contains_bad_word(content):
    normalized = re.sub(r"[^a-z]", "", content.lower())
    return any(word in normalized for word in BAD_WORDS)


async def warn_member(member, reason):
    key = (member.guild.id, member.id)
    warnings[key] += 1
    count = warnings[key]

    embed = make_embed(
        "Moderation Warning",
        f"{member.mention} received a warning.\n"
        f"**Reason:** {reason}\n"
        f"**Warnings:** {count}/2",
        discord.Color.orange(),
    )

    try:
        await member.send(embed=embed)
    except discord.HTTPException:
        pass

    await send_log(
        member.guild,
        "Warning issued",
        f"Member: {member.mention}\nReason: {reason}\nWarnings: {count}/2",
    )

    if count >= 2:
        try:
            await member.timeout(
                timedelta(hours=24),
                reason="Automatic moderation: second warning",
            )
            warnings[key] = 0

            await send_log(
                member.guild,
                "Automatic timeout",
                f"{member.mention} was timed out for 24 hours after two warnings.",
                discord.Color.red(),
            )
        except discord.Forbidden:
            log.warning("Cannot timeout %s", member)
        except discord.HTTPException:
            log.exception("Timeout failed for %s", member)


# ==========================================
# BOT
# ==========================================

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True


class RSSBot(commands.Bot):

    async def setup_hook(self):
        await self.start_api()

        if os.path.isfile("staff_tools.py"):
            try:
                await self.load_extension("staff_tools")
                log.info("Loaded staff_tools.py")
            except Exception:
                log.exception("Could not load staff_tools.py")

        try:
            synced = await self.tree.sync()
            log.info("Synced %s slash commands", len(synced))
        except discord.HTTPException:
            log.exception("Slash command sync failed")

    async def start_api(self):
        app = web.Application()

        app.router.add_get("/api/health", api_health)
        app.router.add_get("/api/guilds", api_guilds)
        app.router.add_get("/api/guilds/{guild_id}", api_guild)
        app.router.add_patch(
            "/api/guilds/{guild_id}/settings",
            api_update_settings,
        )

        self.api_runner = web.AppRunner(app)
        await self.api_runner.setup()

        site = web.TCPSite(self.api_runner, "0.0.0.0", PORT)
        await site.start()

        log.info("Dashboard API listening on port %s", PORT)


bot = RSSBot(
    command_prefix=get_prefix,
    intents=intents,
    help_command=None,
)


# ==========================================
# MESSAGE AUTOMOD
# ==========================================

@bot.listen("on_message")
async def automod_listener(message):
    if message.guild is None or message.author.bot:
        return

    if not isinstance(message.author, discord.Member):
        return

    if is_authorized(message.author):
        return

    config = get_settings(message.guild.id)

    if not config.get("automod", True):
        return

    reason = None

    if contains_bad_word(message.content):
        reason = "Inappropriate language"

    elif (
        config.get("block_links", True)
        and LINK_PATTERN.search(message.content)
        and message.channel.id not in config.get("allowed_link_channels", [])
    ):
        reason = "Unauthorized link"

    key = (message.guild.id, message.author.id)
    now = time.time()

    recent_messages[key].append(now)

    while recent_messages[key] and now - recent_messages[key][0] > 8:
        recent_messages[key].popleft()

    if len(recent_messages[key]) >= config.get("spam_limit", 6):
        reason = "Spam"
        recent_messages[key].clear()

    if len(message.mentions) >= config.get("mention_limit", 5):
        reason = "Mass mentioning"

    if reason:
        try:
            await message.delete()
        except discord.HTTPException:
            pass

        await warn_member(message.author, reason)
        log.info("AutoMod action: %s | %s", message.author, reason)


# ==========================================
# PREFIX COMMANDS
# ==========================================

@bot.command()
async def ping(ctx):
    await ctx.send(f"Pong! `{round(bot.latency * 1000)}ms`")


@bot.command()
@commands.has_permissions(manage_messages=True)
async def warn(ctx, member: discord.Member, *, reason="No reason provided"):
    if is_authorized(member):
        return await ctx.send("You cannot warn an authorized management member.")
    await warn_member(member, reason)
    await ctx.send(f"Warning issued to {member.mention}.")


@bot.command()
@commands.has_permissions(administrator=True)
async def automod(ctx, mode: str):
    if mode.lower() not in ("on", "off"):
        return await ctx.send("Use `!automod on` or `!automod off`.")

    get_settings(ctx.guild.id)["automod"] = mode.lower() == "on"
    save_settings()
    await ctx.send(f"AutoMod is now **{mode.upper()}**.")


@bot.command()
@commands.has_permissions(administrator=True)
async def prefix(ctx, new_prefix: str):
    if not 1 <= len(new_prefix) <= 5:
        return await ctx.send("Prefix must be between 1 and 5 characters.")

    get_settings(ctx.guild.id)["prefix"] = new_prefix
    save_settings()
    await ctx.send(f"Prefix saved: `{new_prefix}`")


@bot.command()
@commands.has_permissions(administrator=True)
async def allowlinks(ctx, channel: discord.TextChannel):
    config = get_settings(ctx.guild.id)

    if channel.id not in config["allowed_link_channels"]:
        config["allowed_link_channels"].append(channel.id)

    save_settings()
    await ctx.send(f"Links are now allowed in {channel.mention}.")


@bot.command()
@commands.has_permissions(administrator=True)
async def blocklinks(ctx, channel: discord.TextChannel):
    config = get_settings(ctx.guild.id)

    if channel.id in config["allowed_link_channels"]:
        config["allowed_link_channels"].remove(channel.id)

    save_settings()
    await ctx.send(f"Links are now blocked in {channel.mention}.")


# ==========================================
# SLASH MODERATION COMMANDS
# ==========================================

@bot.tree.command(name="warn", description="Warn a member")
@app_commands.default_permissions(manage_messages=True)
async def slash_warn(interaction: discord.Interaction,
                     member: discord.Member,
                     reason: str = "No reason provided"):
    if not interaction.user.guild_permissions.manage_messages:
        return await respond(interaction, "Manage Messages permission required.")
    if is_authorized(member):
        return await respond(interaction, "You cannot warn an authorized management member.")

    await warn_member(member, reason)
    await respond(interaction, f"Warning issued to {member.mention}.")


@bot.tree.command(name="warnings", description="Check a member's warning count")
@app_commands.default_permissions(manage_messages=True)
async def slash_warnings(interaction: discord.Interaction, member: discord.Member):
    if not interaction.user.guild_permissions.manage_messages:
        return await respond(interaction, "Manage Messages permission required.")
    await respond(interaction, f"{member.mention} has **{warnings[(interaction.guild.id, member.id)]}** warning(s).")


@bot.tree.command(name="clearwarnings", description="Clear a member's warnings")
@app_commands.default_permissions(manage_messages=True)
async def clearwarnings(interaction: discord.Interaction, member: discord.Member):
    if not interaction.user.guild_permissions.manage_messages:
        return await respond(interaction, "Manage Messages permission required.")
    warnings[(interaction.guild.id, member.id)] = 0
    await respond(interaction, f"Warnings cleared for {member.mention}.")


@bot.tree.command(name="kick", description="Kick a member")
@app_commands.default_permissions(kick_members=True)
async def kick(interaction: discord.Interaction, member: discord.Member,
               reason: str = "No reason provided"):
    if not interaction.user.guild_permissions.kick_members:
        return await respond(interaction, "Kick Members permission required.")
    if is_authorized(member):
        return await respond(interaction, "You cannot kick an authorized management member.")

    try:
        await member.kick(reason=reason)
    except discord.Forbidden:
        return await respond(interaction, "I cannot kick that member.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the kick.")

    await respond(interaction, f"Kicked **{member}**.")
    await send_log(interaction.guild, "Member kicked",
                   f"Member: {member}\nModerator: {interaction.user.mention}\nReason: {reason}")


@bot.tree.command(name="ban", description="Ban a member")
@app_commands.default_permissions(ban_members=True)
async def ban(interaction: discord.Interaction, member: discord.Member,
              reason: str = "No reason provided"):
    if not interaction.user.guild_permissions.ban_members:
        return await respond(interaction, "Ban Members permission required.")
    if is_authorized(member):
        return await respond(interaction, "You cannot ban an authorized management member.")

    try:
        await member.ban(reason=reason)
    except discord.Forbidden:
        return await respond(interaction, "I cannot ban that member.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the ban.")

    await respond(interaction, f"Banned **{member}**.")
    await send_log(interaction.guild, "Member banned",
                   f"Member: {member}\nModerator: {interaction.user.mention}\nReason: {reason}",
                   discord.Color.red())


@bot.tree.command(name="unban", description="Unban a user by ID")
@app_commands.default_permissions(ban_members=True)
async def unban(interaction: discord.Interaction, user_id: str,
                reason: str = "No reason provided"):
    if not interaction.user.guild_permissions.ban_members:
        return await respond(interaction, "Ban Members permission required.")

    try:
        target = await bot.fetch_user(int(user_id))
        await interaction.guild.unban(target, reason=reason)
    except ValueError:
        return await respond(interaction, "Enter a valid Discord user ID.")
    except discord.NotFound:
        return await respond(interaction, "That user is not banned.")
    except discord.Forbidden:
        return await respond(interaction, "I cannot unban that user.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the unban.")

    await respond(interaction, f"Unbanned **{target}**.")
    await send_log(interaction.guild, "Member unbanned",
                   f"Member: {target}\nModerator: {interaction.user.mention}\nReason: {reason}",
                   discord.Color.green())


@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.default_permissions(moderate_members=True)
async def timeout_member(interaction: discord.Interaction, member: discord.Member,
                         minutes: app_commands.Range[int, 1, 10080],
                         reason: str = "No reason provided"):
    if not interaction.user.guild_permissions.moderate_members:
        return await respond(interaction, "Moderate Members permission required.")
    if is_authorized(member):
        return await respond(interaction, "You cannot timeout an authorized management member.")

    try:
        await member.timeout(timedelta(minutes=minutes), reason=reason)
    except discord.Forbidden:
        return await respond(interaction, "I cannot timeout that member.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the timeout.")

    await respond(interaction, f"Timed out {member.mention} for {minutes} minutes.")
    await send_log(interaction.guild, "Member timed out",
                   f"Member: {member.mention}\nDuration: {minutes} minutes\nReason: {reason}")


@bot.tree.command(name="untimeout", description="Remove a member's timeout")
@app_commands.default_permissions(moderate_members=True)
async def untimeout(interaction: discord.Interaction, member: discord.Member):
    if not interaction.user.guild_permissions.moderate_members:
        return await respond(interaction, "Moderate Members permission required.")

    try:
        await member.timeout(None, reason=f"Timeout removed by {interaction.user}")
    except discord.Forbidden:
        return await respond(interaction, "I cannot remove that timeout.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the request.")

    await respond(interaction, f"Timeout removed for {member.mention}.")


# ==========================================
# CHANNEL COMMANDS
# ==========================================

@bot.tree.command(name="purge", description="Delete recent messages")
@app_commands.default_permissions(manage_messages=True)
async def purge(interaction: discord.Interaction,
                amount: app_commands.Range[int, 1, 100]):
    if not interaction.user.guild_permissions.manage_messages:
        return await respond(interaction, "Manage Messages permission required.")

    await interaction.response.defer(ephemeral=True)

    try:
        deleted = await interaction.channel.purge(limit=amount)
    except discord.Forbidden:
        return await respond(interaction, "I cannot delete messages in this channel.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the purge.")

    await respond(interaction, f"Deleted {len(deleted)} messages.")
    await send_log(interaction.guild, "Messages purged",
                   f"{interaction.user.mention} deleted {len(deleted)} messages in {interaction.channel.mention}.")


@bot.tree.command(name="lock", description="Lock the current channel")
@app_commands.default_permissions(manage_channels=True)
async def lock(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_channels:
        return await respond(interaction, "Manage Channels permission required.")

    overwrite = interaction.channel.overwrites_for(interaction.guild.default_role)
    overwrite.send_messages = False

    try:
        await interaction.channel.set_permissions(interaction.guild.default_role, overwrite=overwrite,
                                                  reason=f"Locked by {interaction.user}")
    except discord.Forbidden:
        return await respond(interaction, "I cannot change this channel's permissions.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the request.")

    await respond(interaction, "This channel has been locked.")
    await send_log(interaction.guild, "Channel locked",
                   f"{interaction.channel.mention} locked by {interaction.user.mention}.")


@bot.tree.command(name="unlock", description="Unlock the current channel")
@app_commands.default_permissions(manage_channels=True)
async def unlock(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_channels:
        return await respond(interaction, "Manage Channels permission required.")

    overwrite = interaction.channel.overwrites_for(interaction.guild.default_role)
    overwrite.send_messages = None

    try:
        await interaction.channel.set_permissions(interaction.guild.default_role, overwrite=overwrite,
                                                  reason=f"Unlocked by {interaction.user}")
    except discord.Forbidden:
        return await respond(interaction, "I cannot change this channel's permissions.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the request.")

    await respond(interaction, "This channel has been unlocked.")
    await send_log(interaction.guild, "Channel unlocked",
                   f"{interaction.channel.mention} unlocked by {interaction.user.mention}.",
                   discord.Color.green())


@bot.tree.command(name="slowmode", description="Set channel slowmode")
@app_commands.default_permissions(manage_channels=True)
async def slowmode(interaction: discord.Interaction,
                   seconds: app_commands.Range[int, 0, 21600]):
    if not interaction.user.guild_permissions.manage_channels:
        return await respond(interaction, "Manage Channels permission required.")

    try:
        await interaction.channel.edit(slowmode_delay=seconds,
                                       reason=f"Slowmode changed by {interaction.user}")
    except discord.Forbidden:
        return await respond(interaction, "I cannot edit this channel.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the request.")

    await respond(interaction, f"Slowmode set to {seconds} seconds.")
    await send_log(interaction.guild, "Slowmode updated",
                   f"{interaction.channel.mention}: {seconds} seconds.")


# ==========================================
# AUTOMOD SLASH SETTINGS
# ==========================================

@bot.tree.command(name="automod", description="Enable or disable AutoMod")
@app_commands.default_permissions(administrator=True)
@app_commands.choices(state=[
    app_commands.Choice(name="Enable", value="on"),
    app_commands.Choice(name="Disable", value="off"),
])
async def slash_automod(interaction: discord.Interaction,
                        state: app_commands.Choice[str]):
    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    enabled = state.value == "on"
    get_settings(interaction.guild.id)["automod"] = enabled
    save_settings()

    await respond(interaction, f"AutoMod is now **{'enabled' if enabled else 'disabled'}**.")


@bot.tree.command(name="setmodlog", description="Set the moderation log channel")
@app_commands.default_permissions(administrator=True)
async def setmodlog(interaction: discord.Interaction, channel: discord.TextChannel):
    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    get_settings(interaction.guild.id)["modlog_channel"] = channel.id
    save_settings()
    await respond(interaction, f"Moderation logs will go to {channel.mention}.")


@bot.tree.command(name="automodsettings", description="View AutoMod settings")
@app_commands.default_permissions(manage_guild=True)
async def automodsettings(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_guild:
        return await respond(interaction, "Manage Server permission required.")

    config = get_settings(interaction.guild.id)
    log_channel = config.get("modlog_channel")

    description = (
        f"**Enabled:** {config['automod']}\n"
        f"**Link blocking:** {config['block_links']}\n"
        f"**Spam limit:** {config['spam_limit']} messages / 8 seconds\n"
        f"**Mention limit:** {config['mention_limit']}\n"
        f"**Log channel:** {f'<#{log_channel}>' if log_channel else 'Not configured'}"
    )

    await respond(interaction, embed=make_embed("RSS League AutoMod", description))


@bot.tree.command(name="setspamlimit", description="Set AutoMod spam threshold")
@app_commands.default_permissions(administrator=True)
async def setspamlimit(interaction: discord.Interaction,
                       messages: app_commands.Range[int, 3, 15]):
    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    get_settings(interaction.guild.id)["spam_limit"] = messages
    save_settings()
    await respond(interaction, f"Spam limit set to {messages} messages in 8 seconds.")


@bot.tree.command(name="setmentionlimit", description="Set mass mention threshold")
@app_commands.default_permissions(administrator=True)
async def setmentionlimit(interaction: discord.Interaction,
                          mentions: app_commands.Range[int, 2, 15]):
    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    get_settings(interaction.guild.id)["mention_limit"] = mentions
    save_settings()
    await respond(interaction, f"Mention limit set to {mentions}.")


# ==========================================
# DASHBOARD API
# ==========================================

def api_authorized(request):
    supplied = request.headers.get("Authorization", "")
    expected = f"Bearer {API_SECRET}" if API_SECRET else ""
    return bool(API_SECRET) and supplied == expected


def unauthorized():
    return web.json_response({"error": "Unauthorized"}, status=401)


async def api_health(request):
    return web.json_response({
        "status": "online" if bot.is_ready() else "starting",
        "bot": str(bot.user) if bot.user else None,
        "guild_count": len(bot.guilds),
        "latency_ms": round(bot.latency * 1000) if bot.is_ready() else None,
    })


async def api_guilds(request):
    if not api_authorized(request):
        return unauthorized()

    return web.json_response({
        "guilds": [
            {
                "id": str(guild.id),
                "name": guild.name,
                "icon": str(guild.icon.url) if guild.icon else None,
                "member_count": guild.member_count,
            }
            for guild in bot.guilds
        ]
    })


async def api_guild(request):
    if not api_authorized(request):
        return unauthorized()

    try:
        guild_id = int(request.match_info["guild_id"])
    except ValueError:
        return web.json_response({"error": "Invalid server ID"}, status=400)

    guild = bot.get_guild(guild_id)
    if guild is None:
        return web.json_response({"error": "Bot is not in this server"}, status=404)

    return web.json_response({
        "id": str(guild.id),
        "name": guild.name,
        "member_count": guild.member_count,
        "settings": get_settings(guild.id),
    })


async def api_update_settings(request):
    if not api_authorized(request):
        return unauthorized()

    try:
        guild_id = int(request.match_info["guild_id"])
        data = await request.json()
    except (ValueError, json.JSONDecodeError):
        return web.json_response({"error": "Invalid request"}, status=400)

    if not isinstance(data, dict):
        return web.json_response({"error": "Expected a JSON object"}, status=400)

    guild = bot.get_guild(guild_id)
    if guild is None:
        return web.json_response({"error": "Server not found"}, status=404)

    config = get_settings(guild.id)

    if "prefix" in data:
        value = data["prefix"]
        if not isinstance(value, str) or not 1 <= len(value) <= 5:
            return web.json_response({"error": "Invalid prefix"}, status=400)
        config["prefix"] = value

    for key in ("automod", "block_links"):
        if key in data:
            if not isinstance(data[key], bool):
                return web.json_response({"error": f"{key} must be true or false"}, status=400)
            config[key] = data[key]

    try:
        save_settings()
    except OSError:
        log.exception("Could not save dashboard settings")
        return web.json_response({"error": "Could not save settings"}, status=500)

    return web.json_response({"success": True, "settings": config})


# ==========================================
# EVENTS
# ==========================================

@bot.event
async def on_ready():
    log.info("RSS League Bot online as %s", bot.user)

    try:
        await bot.change_presence(
            activity=discord.Activity(
                type=discord.ActivityType.watching,
                name="Server Security",
            )
        )
    except discord.HTTPException:
        log.exception("Could not update bot presence")


@bot.event
async def on_guild_join(guild):
    log.info("Joined server: %s", guild.name)


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.MissingPermissions):
        return await ctx.send("You do not have permission to use this command.")
    if isinstance(error, commands.MissingRequiredArgument):
        return await ctx.send("A required argument is missing.")
    if isinstance(error, commands.BadArgument):
        return await ctx.send("I could not understand one of the arguments.")

    log.exception("Prefix command failed", exc_info=error)

    try:
        await ctx.send("Something went wrong while running that command.")
    except discord.HTTPException:
        pass


# ==========================================
# STARTUP
# ==========================================

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing from environment variables.")

if not API_SECRET:
    raise RuntimeError("DASHBOARD_API_SECRET is missing from environment variables.")

bot.run(TOKEN)
ait ctx.send(f"Links are now allowed in {channel.mention}.")


@bot.command()
@commands.has_permissions(administrator=True)
async def blocklinks(ctx, channel: discord.TextChannel):
    config = get_settings(ctx.guild.id)

    if channel.id in config["allowed_link_channels"]:
        config["allowed_link_channels"].remove(channel.id)

    save_settings()
    await ctx.send(f"Links are now blocked in {channel.mention}.")


# ==========================================
# SLASH MODERATION COMMANDS
# ==========================================

@bot.tree.command(name="warn", description="Warn a member")
@app_commands.default_permissions(manage_messages=True)
async def slash_warn(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided",
):
    if not interaction.user.guild_permissions.manage_messages:
        return await respond(interaction, "Manage Messages permission required.")

    if is_authorized(member):
        return await respond(interaction, "You cannot warn an authorized management member.")

    await warn_member(member, reason)
    await respond(interaction, f"Warning issued to {member.mention}.")


@bot.tree.command(name="warnings", description="Check a member's warning count")
@app_commands.default_permissions(manage_messages=True)
async def slash_warnings(
    interaction: discord.Interaction,
    member: discord.Member,
):
    if not interaction.user.guild_permissions.manage_messages:
        return await respond(interaction, "Manage Messages permission required.")

    count = warnings[(interaction.guild.id, member.id)]
    await respond(interaction, f"{member.mention} has **{count}** warning(s).")


@bot.tree.command(name="clearwarnings", description="Clear a member's warnings")
@app_commands.default_permissions(manage_messages=True)
async def clearwarnings(
    interaction: discord.Interaction,
    member: discord.Member,
):
    if not interaction.user.guild_permissions.manage_messages:
        return await respond(interaction, "Manage Messages permission required.")

    warnings[(interaction.guild.id, member.id)] = 0
    await respond(interaction, f"Warnings cleared for {member.mention}.")


@bot.tree.command(name="kick", description="Kick a member")
@app_commands.default_permissions(kick_members=True)
async def kick(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided",
):
    if not interaction.user.guild_permissions.kick_members:
        return await respond(interaction, "Kick Members permission required.")

    if is_authorized(member):
        return await respond(interaction, "You cannot kick an authorized management member.")

    try:
        await member.kick(reason=reason)
    except discord.Forbidden:
        return await respond(interaction, "I cannot kick that member.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the kick.")

    await respond(interaction, f"Kicked **{member}**.")
    await send_log(
        interaction.guild,
        "Member kicked",
        f"Member: {member}\nModerator: {interaction.user.mention}\nReason: {reason}",
    )


@bot.tree.command(name="ban", description="Ban a member")
@app_commands.default_permissions(ban_members=True)
async def ban(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided",
):
    if not interaction.user.guild_permissions.ban_members:
        return await respond(interaction, "Ban Members permission required.")

    if is_authorized(member):
        return await respond(interaction, "You cannot ban an authorized management member.")

    try:
        await member.ban(reason=reason)
    except discord.Forbidden:
        return await respond(interaction, "I cannot ban that member.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the ban.")

    await respond(interaction, f"Banned **{member}**.")
    await send_log(
        interaction.guild,
        "Member banned",
        f"Member: {member}\nModerator: {interaction.user.mention}\nReason: {reason}",
        discord.Color.red(),
    )


@bot.tree.command(name="unban", description="Unban a user by ID")
@app_commands.default_permissions(ban_members=True)
async def unban(
    interaction: discord.Interaction,
    user_id: str,
    reason: str = "No reason provided",
):
    if not interaction.user.guild_permissions.ban_members:
        return await respond(interaction, "Ban Members permission required.")

    try:
        target_id = int(user_id)
        target = await bot.fetch_user(target_id)
        await interaction.guild.unban(target, reason=reason)
    except ValueError:
        return await respond(interaction, "Enter a valid Discord user ID.")
    except discord.NotFound:
        return await respond(interaction, "That user is not banned.")
    except discord.Forbidden:
        return await respond(interaction, "I cannot unban that user.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the unban.")

    await respond(interaction, f"Unbanned **{target}**.")
    await send_log(
        interaction.guild,
        "Member unbanned",
        f"Member: {target}\nModerator: {interaction.user.mention}\nReason: {reason}",
        discord.Color.green(),
    )


@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.default_permissions(moderate_members=True)
async def timeout_member(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 10080],
    reason: str = "No reason provided",
):
    if not interaction.user.guild_permissions.moderate_members:
        return await respond(interaction, "Moderate Members permission required.")

    if is_authorized(member):
        return await respond(interaction, "You cannot timeout an authorized management member.")

    try:
        await member.timeout(timedelta(minutes=minutes), reason=reason)
    except discord.Forbidden:
        return await respond(interaction, "I cannot timeout that member.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the timeout.")

    await respond(interaction, f"Timed out {member.mention} for {minutes} minutes.")
    await send_log(
        interaction.guild,
        "Member timed out",
        f"Member: {member.mention}\nDuration: {minutes} minutes\nReason: {reason}",
    )


@bot.tree.command(name="untimeout", description="Remove a member's timeout")
@app_commands.default_permissions(moderate_members=True)
async def untimeout(
    interaction: discord.Interaction,
    member: discord.Member,
):
    if not interaction.user.guild_permissions.moderate_members:
        return await respond(interaction, "Moderate Members permission required.")

    try:
        await member.timeout(None, reason=f"Timeout removed by {interaction.user}")
    except discord.Forbidden:
        return await respond(interaction, "I cannot remove that timeout.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the request.")

    await respond(interaction, f"Timeout removed for {member.mention}.")


# ==========================================
# CHANNEL COMMANDS
# ==========================================

@bot.tree.command(name="purge", description="Delete recent messages")
@app_commands.default_permissions(manage_messages=True)
async def purge(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, 1, 100],
):
    if not interaction.user.guild_permissions.manage_messages:
        return await respond(interaction, "Manage Messages permission required.")

    await interaction.response.defer(ephemeral=True)

    try:
        deleted = await interaction.channel.purge(limit=amount)
    except discord.Forbidden:
        return await respond(interaction, "I cannot delete messages in this channel.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the purge.")

    await respond(interaction, f"Deleted {len(deleted)} messages.")
    await send_log(
        interaction.guild,
        "Messages purged",
        f"{interaction.user.mention} deleted {len(deleted)} messages in {interaction.channel.mention}.",
    )


@bot.tree.command(name="lock", description="Lock the current channel")
@app_commands.default_permissions(manage_channels=True)
async def lock(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_channels:
        return await respond(interaction, "Manage Channels permission required.")

    overwrite = interaction.channel.overwrites_for(
        interaction.guild.default_role
    )
    overwrite.send_messages = False

    try:
        await interaction.channel.set_permissions(
            interaction.guild.default_role,
            overwrite=overwrite,
            reason=f"Locked by {interaction.user}",
        )
    except discord.Forbidden:
        return await respond(interaction, "I cannot change this channel's permissions.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the request.")

    await respond(interaction, "This channel has been locked.")
    await send_log(
        interaction.guild,
        "Channel locked",
        f"{interaction.channel.mention} locked by {interaction.user.mention}.",
    )


@bot.tree.command(name="unlock", description="Unlock the current channel")
@app_commands.default_permissions(manage_channels=True)
async def unlock(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_channels:
        return await respond(interaction, "Manage Channels permission required.")

    overwrite = interaction.channel.overwrites_for(
        interaction.guild.default_role
    )
    overwrite.send_messages = None

    try:
        await interaction.channel.set_permissions(
            interaction.guild.default_role,
            overwrite=overwrite,
            reason=f"Unlocked by {interaction.user}",
        )
    except discord.Forbidden:
        return await respond(interaction, "I cannot change this channel's permissions.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the request.")

    await respond(interaction, "This channel has been unlocked.")
    await send_log(
        interaction.guild,
        "Channel unlocked",
        f"{interaction.channel.mention} unlocked by {interaction.user.mention}.",
        discord.Color.green(),
    )


@bot.tree.command(name="slowmode", description="Set channel slowmode")
@app_commands.default_permissions(manage_channels=True)
async def slowmode(
    interaction: discord.Interaction,
    seconds: app_commands.Range[int, 0, 21600],
):
    if not interaction.user.guild_permissions.manage_channels:
        return await respond(interaction, "Manage Channels permission required.")

    try:
        await interaction.channel.edit(
            slowmode_delay=seconds,
            reason=f"Slowmode changed by {interaction.user}",
        )
    except discord.Forbidden:
        return await respond(interaction, "I cannot edit this channel.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the request.")

    await respond(interaction, f"Slowmode set to {seconds} seconds.")
    await send_log(
        interaction.guild,
        "Slowmode updated",
        f"{interaction.channel.mention}: {seconds} seconds.",
    )


# ==========================================
# AUTOMOD SLASH SETTINGS
# ==========================================

@bot.tree.command(name="automod", description="Enable or disable AutoMod")
@app_commands.default_permissions(administrator=True)
@app_commands.choices(
    state=[
        app_commands.Choice(name="Enable", value="on"),
        app_commands.Choice(name="Disable", value="off"),
    ]
)
async def slash_automod(
    interaction: discord.Interaction,
    state: app_commands.Choice[str],
):
    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    enabled = state.value == "on"
    get_settings(interaction.guild.id)["automod"] = enabled
    save_settings()

    await respond(
        interaction,
        f"AutoMod is now **{'enabled' if enabled else 'disabled'}**.",
    )


@bot.tree.command(name="setmodlog", description="Set the moderation log channel")
@app_commands.default_permissions(administrator=True)
async def setmodlog(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
):
    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    get_settings(interaction.guild.id)["modlog_channel"] = channel.id
    save_settings()

    await respond(interaction, f"Moderation logs will go to {channel.mention}.")


@bot.tree.command(name="automodsettings", description="View AutoMod settings")
@app_commands.default_permissions(manage_guild=True)
async def automodsettings(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_guild:
        return await respond(interaction, "Manage Server permission required.")

    config = get_settings(interaction.guild.id)
    log_channel = config.get("modlog_channel")

    description = (
        f"**Enabled:** {config['automod']}\n"
        f"**Link blocking:** {config['block_links']}\n"
        f"**Spam limit:** {config['spam_limit']} messages / 8 seconds\n"
        f"**Mention limit:** {config['mention_limit']}\n"
        f"**Log channel:** {f'<#{log_channel}>' if log_channel else 'Not configured'}"
    )

    await respond(
        interaction,
        embed=make_embed("RSS League AutoMod", description),
    )


@bot.tree.command(name="setspamlimit", description="Set AutoMod spam threshold")
@app_commands.default_permissions(administrator=True)
async def setspamlimit(
    interaction: discord.Interaction,
    messages: app_commands.Range[int, 3, 15],
):
    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    get_settings(interaction.guild.id)["spam_limit"] = messages
    save_settings()

    await respond(interaction, f"Spam limit set to {messages} messages in 8 seconds.")


@bot.tree.command(name="setmentionlimit", description="Set mass mention threshold")
@app_commands.default_permissions(administrator=True)
async def setmentionlimit(
    interaction: discord.Interaction,
    mentions: app_commands.Range[int, 2, 15],
):
    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    get_settings(interaction.guild.id)["mention_limit"] = mentions
    save_settings()

    await respond(interaction, f"Mention limit set to {mentions}.")


# ==========================================
# DASHBOARD API
# ==========================================

def api_authorized(request):
    supplied = request.headers.get("Authorization", "")
    return bool(API_SECRET) and supplied == f"Bearer {API_SECRET}"


def unauthorized():
    return web.json_response(
        {"error": "Unauthorized"},
        status=401,
    )


async def api_health(request):
    return web.json_response({
        "status": "online" if bot.is_ready() else "starting",
        "bot": str(bot.user) if bot.user else None,
        "guild_count": len(bot.guilds),
        "latency_ms": round(bot.latency * 1000) if bot.is_ready() else None,
    })


async def api_guilds(request):
    if not api_authorized(request):
        return unauthorized()

    return web.json_response({
        "guilds": [
            {
                "id": str(guild.id),
                "name": guild.name,
                "icon": str(guild.icon.url) if guild.icon else None,
                "member_count": guild.member_count,
            }
            for guild in bot.guilds
        ]
    })


async def api_guild(request):
    if not api_authorized(request):
        return unauthorized()

    try:
        guild_id = int(request.match_info["guild_id"])
    except ValueError:
        return web.json_response({"error": "Invalid server ID"}, status=400)

    guild = bot.get_guild(guild_id)

    if guild is None:
        return web.json_response(
            {"error": "Bot is not in this server"},
            status=404,
        )

    return web.json_response({
        "id": str(guild.id),
        "name": guild.name,
        "member_count": guild.member_count,
        "settings": get_settings(guild.id),
    })


async def api_update_settings(request):
    if not api_authorized(request):
        return unauthorized()

    try:
        guild_id = int(request.match_info["guild_id"])
        data = await request.json()
    except (ValueError, json.JSONDecodeError):
        return web.json_response({"error": "Invalid request"}, status=400)

    if not isinstance(data, dict):
        return web.json_response({"error": "Expected a JSON object"}, status=400)

    guild = bot.get_guild(guild_id)

    if guild is None:
        return web.json_response({"error": "Server not found"}, status=404)

    config = get_settings(guild.id)

    if "prefix" in data:
        value = data["prefix"]
        if not isinstance(value, str) or not 1 <= len(value) <= 5:
            return web.json_response({"error": "Invalid prefix"}, status=400)
        config["prefix"] = value

    for key in ("automod", "block_links"):
        if key in data:
            if not isinstance(data[key], bool):
                return web.json_response(
                    {"error": f"{key} must be true or false"},
                    status=400,
                )
            config[key] = data[key]

    try:
        save_settings()
    except OSError:
        log.exception("Could not save dashboard settings")
        return web.json_response({"error": "Could not save settings"}, status=500)

    return web.json_response({
        "success": True,
        "settings": config,
    })


# ==========================================
# EVENTS
# ==========================================

@bot.event
async def on_ready():
    log.info("RSS League Bot online as %s", bot.user)

    try:
        await bot.change_presence(
            activity=discord.Activity(
                type=discord.ActivityType.watching,
                name="Server Security",
            )
        )
    except discord.HTTPException:
        log.exception("Could not update bot presence")


@bot.event
async def on_guild_join(guild):
    log.info("Joined server: %s", guild.name)


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return

    if isinstance(error, commands.MissingPermissions):
        await ctx.send("You do not have permission to use this command.")
        return

    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send("A required argument is missing.")
        return

    if isinstance(error, commands.BadArgument):
        await ctx.send("I could not understand one of the arguments.")
        return

    log.exception("Prefix command failed", exc_info=error)

    try:
        await ctx.send("Something went wrong while running that command.")
    except discord.HTTPException:
        pass


# ==========================================
# STARTUP
# ==========================================

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing from environment variables.")

if not API_SECRET:
    raise RuntimeError("DASHBOARD_API_SECRET is missing from environment variables.")


bot.run(TOKEN)     type=discord.ActivityType.watching,
            name="Server Security"
        )
    )


@bot.event
async def on_guild_join(guild):
    log.info("Joined server: %s", guild.name)


# =========================
# START
# =========================

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN environment variable is missing")

if not API_SECRET:
    raise RuntimeError("DASHBOARD_API_SECRET environment variable is missing")

bot.run(TOKEN)
t banned.")
    except discord.Forbidden:
        return await respond(interaction, "I cannot unban that user.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the unban.")

    await respond(interaction, f"Unbanned **{target}**.")

    await send_log(
        interaction.guild,
        "Member unbanned",
        f"**{target}**\nModerator: {interaction.user.mention}\nReason: {reason}",
        GREEN
    )


# ==========================================
# CHANNEL MODERATION
# ==========================================

@bot.tree.command(name="purge", description="Delete recent messages")
@app_commands.default_permissions(manage_messages=True)
async def purge(interaction: discord.Interaction,
                amount: app_commands.Range[int, 1, 100]):

    if not interaction.user.guild_permissions.manage_messages:
        return await respond(interaction, "Manage Messages permission required.")

    await interaction.response.defer(ephemeral=True)

    try:
        deleted = await interaction.channel.purge(limit=amount)
    except discord.Forbidden:
        return await respond(interaction, "I cannot delete messages in this channel.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the purge.")

    await respond(
        interaction,
        f"Deleted {len(deleted)} messages."
    )

    await send_log(
        interaction.guild,
        "Messages purged",
        f"{interaction.user.mention} deleted {len(deleted)} messages "
        f"in {interaction.channel.mention}.",
        ORANGE
    )


@bot.tree.command(name="lock", description="Lock the current channel")
@app_commands.default_permissions(manage_channels=True)
async def lock(interaction: discord.Interaction):

    if not interaction.user.guild_permissions.manage_channels:
        return await respond(interaction, "Manage Channels permission required.")

    overwrite = interaction.channel.overwrites_for(interaction.guild.default_role)
    overwrite.send_messages = False

    try:
        await interaction.channel.set_permissions(
            interaction.guild.default_role,
            overwrite=overwrite,
            reason=f"Locked by {interaction.user}"
        )
    except discord.Forbidden:
        return await respond(interaction, "I cannot change this channel's permissions.")

    await respond(interaction, "This channel has been locked.")

    await send_log(
        interaction.guild,
        "Channel locked",
        f"{interaction.channel.mention} locked by {interaction.user.mention}.",
        ORANGE
    )


@bot.tree.command(name="unlock", description="Unlock the current channel")
@app_commands.default_permissions(manage_channels=True)
async def unlock(interaction: discord.Interaction):

    if not interaction.user.guild_permissions.manage_channels:
        return await respond(interaction, "Manage Channels permission required.")

    overwrite = interaction.channel.overwrites_for(interaction.guild.default_role)
    overwrite.send_messages = None

    try:
        await interaction.channel.set_permissions(
            interaction.guild.default_role,
            overwrite=overwrite,
            reason=f"Unlocked by {interaction.user}"
        )
    except discord.Forbidden:
        return await respond(interaction, "I cannot change this channel's permissions.")

    await respond(interaction, "This channel has been unlocked.")

    await send_log(
        interaction.guild,
        "Channel unlocked",
        f"{interaction.channel.mention} unlocked by {interaction.user.mention}.",
        GREEN
    )


@bot.tree.command(name="slowmode", description="Set channel slowmode")
@app_commands.default_permissions(manage_channels=True)
async def slowmode(interaction: discord.Interaction,
                   seconds: app_commands.Range[int, 0, 21600]):

    if not interaction.user.guild_permissions.manage_channels:
        return await respond(interaction, "Manage Channels permission required.")

    try:
        await interaction.channel.edit(
            slowmode_delay=seconds,
            reason=f"Slowmode changed by {interaction.user}"
        )
    except discord.Forbidden:
        return await respond(interaction, "I cannot edit this channel.")

    await respond(interaction, f"Slowmode set to {seconds} seconds.")

    await send_log(
        interaction.guild,
        "Slowmode updated",
        f"{interaction.channel.mention}: {seconds} seconds.",
        BLUE
    )


# ==========================================
# AUTOMOD CONFIGURATION
# ==========================================

@bot.tree.command(name="automod", description="Enable or disable AutoMod")
@app_commands.default_permissions(administrator=True)
@app_commands.choices(
    state=[
        app_commands.Choice(name="Enable", value="on"),
        app_commands.Choice(name="Disable", value="off")
    ]
)
async def automod(interaction: discord.Interaction,
                  state: app_commands.Choice[str]):

    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    enabled = 1 if state.value == "on" else 0

    update_setting(
        interaction.guild.id,
        "automod_enabled",
        enabled
    )

    await respond(
        interaction,
        f"AutoMod is now **{'enabled' if enabled else 'disabled'}**."
    )

    await send_log(
        interaction.guild,
        "AutoMod settings changed",
        f"AutoMod {'enabled' if enabled else 'disabled'} by {interaction.user.mention}.",
        GREEN if enabled else ORANGE
    )


@bot.tree.command(name="setmodlog", description="Set the moderation log channel")
@app_commands.default_permissions(administrator=True)
async def setmodlog(interaction: discord.Interaction,
                    channel: discord.TextChannel):

    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    update_setting(
        interaction.guild.id,
        "modlog_channel",
        channel.id
    )

    await respond(
        interaction,
        f"Moderation logs will now go to {channel.mention}."
    )

    await send_log(
        interaction.guild,
        "Moderation log configured",
        f"Log channel set to {channel.mention}.",
        GREEN
    )


@bot.tree.command(name="automodsettings", description="View AutoMod settings")
@app_commands.default_permissions(manage_guild=True)
async def automodsettings(interaction: discord.Interaction):

    if not interaction.user.guild_permissions.manage_guild:
        return await respond(interaction, "Manage Server permission required.")

    settings = get_settings(interaction.guild.id)

    embed = make_embed(
        "RSS League AutoMod",
        (
            f"**Enabled:** {'Yes' if settings['automod_enabled'] else 'No'}\n"
            f"**Spam limit:** {settings['spam_limit']} messages / 7 seconds\n"
            f"**Mention limit:** {settings['mention_limit']}\n"
            f"**Invite filter:** {'On' if settings['invite_filter'] else 'Off'}\n"
            f"**Timeout:** {settings['punishment_minutes']} minutes\n"
            f"**Log channel:** "
            f"<#{settings['modlog_channel']}>"
            if settings["modlog_channel"] else
            f"**Enabled:** {'Yes' if settings['automod_enabled'] else 'No'}\n"
            f"**Spam limit:** {settings['spam_limit']} messages / 7 seconds\n"
            f"**Mention limit:** {settings['mention_limit']}\n"
            f"**Invite filter:** {'On' if settings['invite_filter'] else 'Off'}\n"
            f"**Timeout:** {settings['punishment_minutes']} minutes\n"
            f"**Log channel:** Not configured"
        ),
        BLUE
    )

    await respond(interaction, embed=embed)


@bot.tree.command(name="setspamlimit", description="Set AutoMod spam threshold")
@app_commands.default_permissions(administrator=True)
async def setspamlimit(interaction: discord.Interaction,
                       messages: app_commands.Range[int, 3, 15]):

    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    update_setting(interaction.guild.id, "spam_limit", messages)

    await respond(
        interaction,
        f"AutoMod spam threshold set to {messages} messages in 7 seconds."
    )


@bot.tree.command(name="setmentionlimit", description="Set mass mention threshold")
@app_commands.default_permissions(administrator=True)
async def setmentionlimit(interaction: discord.Interaction,
                          mentions: app_commands.Range[int, 2, 15]):

    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    update_setting(interaction.guild.id, "mention_limit", mentions)

    await respond(
        interaction,
        f"AutoMod mention threshold set to {mentions}."
    )


@bot.tree.command(name="setpunishment", description="Set AutoMod timeout duration")
@app_commands.default_permissions(administrator=True)
async def setpunishment(interaction: discord.Interaction,
                        minutes: app_commands.Range[int, 1, 1440]):

    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    update_setting(interaction.guild.id, "punishment_minutes", minutes)

    await respond(
        interaction,
        f"AutoMod timeout duration set to {minutes} minutes."
    )


# ==========================================
# SERVER INFORMATION
# ==========================================

@bot.tree.command(name="botstatus", description="View RSS League Bot status")
async def botstatus(interaction: discord.Interaction):

    embed = make_embed(
        "RSS League Bot — Online",
        (
            "<a:online:0> **System:** Operational\n"
            f"**Servers:** {len(bot.guilds)}\n"
            f"**Latency:** {round(bot.latency * 1000)} ms\n"
            f"**Python:** {os.sys.version.split()[0]}\n"
            "**Security:** AutoMod enabled where configured"
        ),
        GREEN
    )

    await respond(interaction, embed=embed)


@bot.tree.command(name="help", description="View bot commands")
async def help_command(interaction: discord.Interaction):

    embed = make_embed(
        "RSS League Bot Commands",
        (
            "**Moderation**\n"
            "`/warn` `/warnings` `/clearwarnings`\n"
            "`/timeout` `/untimeout` `/kick`\n"
            "`/ban` `/unban` `/purge`\n\n"
            "**Channel management**\n"
            "`/lock` `/unlock` `/slowmode`\n\n"
            "**AutoMod**\n"
            "`/automod` `/automodsettings`\n"
            "`/setmodlog` `/setspamlimit`\n"
            "`/setmentionlimit` `/setpunishment`\n\n"
            "**Information**\n"
            "`/botstatus` `/help`"
        ),
        BLUE
    )

    await respond(interaction, embed=embed)


# ==========================================
# STARTUP
# ==========================================

@bot.event
async def on_ready():
    print("=" * 45)
    print("RSS LEAGUE BOT IS ONLINE")
    print(f"Logged in as: {bot.user}")
    print(f"Bot ID: {bot.user.id}")
    print(f"Servers: {len(bot.guilds)}")
    print(f"Latency: {round(bot.latency * 1000)} ms")
    print("=" * 45)

    if not rotate_presence.is_running():
        rotate_presence.start()


@bot.event
async def setup_hook():
    # Keep staff_tools.py separate.
    if os.path.isfile("staff_tools.py"):
        try:
            await bot.load_extension("staff_tools")
            print("Loaded staff_tools.py")
        except Exception as error:
            print(f"Could not load staff_tools.py: {error}")

    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as error:
        print(f"Slash command sync failed: {error}")


@bot.event
async def on_error(event, *args, **kwargs):
    import traceback
    print(f"Error in event: {event}")
    traceback.print_exc()


# ONLY ONE BOT STARTUP CALL
bot.run(TOKEN)
