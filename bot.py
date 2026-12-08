import os
import re
import json
import time
import asyncio
from pathlib import Path
from collections import defaultdict, deque
from datetime import timedelta

import discord
from discord.ext import commands
from aiohttp import web

# =========================
# ENVIRONMENT
# =========================

TOKEN = os.getenv("DISCORD_TOKEN")
API_SECRET = os.getenv("DASHBOARD_API_SECRET")
PORT = int(os.getenv("PORT", os.getenv("SERVER_PORT", "8080")))

if not TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN environment variable")

if not API_SECRET:
    raise RuntimeError("Missing DASHBOARD_API_SECRET environment variable")

# =========================
# BOT SETUP
# =========================

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True

bot = commands.Bot(command_prefix="!", intents=intents)

SETTINGS_FILE = Path("guild_settings.json")
settings_lock = asyncio.Lock()

DEFAULT_SETTINGS = {
    "prefix": "!",
    "automod": True,
    "block_links": True,
    "allowed_link_channels": [],
    "modlog_channel": None,
    "spam_limit": 6,
    "mention_limit": 5,
}

guild_settings = {}
warnings = defaultdict(list)
recent_messages = defaultdict(lambda: deque(maxlen=20))


def load_settings():
    global guild_settings
    if SETTINGS_FILE.exists():
        try:
            guild_settings = json.loads(SETTINGS_FILE.read_text())
        except (json.JSONDecodeError, OSError):
            guild_settings = {}
    else:
        guild_settings = {}


async def save_settings():
    async with settings_lock:
        SETTINGS_FILE.write_text(json.dumps(guild_settings, indent=2))


def get_settings(guild_id):
    key = str(guild_id)
    if key not in guild_settings:
        guild_settings[key] = DEFAULT_SETTINGS.copy()
    else:
        for name, value in DEFAULT_SETTINGS.items():
            guild_settings[key].setdefault(name, value)
    return guild_settings[key]


def is_management(member):
    if not isinstance(member, discord.Member):
        return False

    allowed_names = {
        "owner",
        "owners",
        "co-owner",
        "head management",
    }
    return any(role.name.lower() in allowed_names for role in member.roles)


async def send_modlog(guild, message):
    settings = get_settings(guild.id)
    channel_id = settings.get("modlog_channel")
    if not channel_id:
        return

    channel = guild.get_channel(int(channel_id))
    if channel:
        try:
            await channel.send(embed=discord.Embed(
                description=message,
                color=discord.Color.orange()
            ))
        except discord.HTTPException:
            pass


async def warn_member(member, reason, moderator="AutoMod"):
    guild = member.guild
    entries = warnings[(guild.id, member.id)]
    now = time.time()

    # Keep warnings from the last 30 days
    entries[:] = [stamp for stamp in entries if now - stamp < 30 * 24 * 60 * 60]
    entries.append(now)

    count = len(entries)
    await send_modlog(
        guild,
        f"⚠️ **Warning {count}** — {member.mention}\n"
        f"Reason: {reason}\nModerator: {moderator}"
    )

    if count == 2:
        try:
            await member.timeout(
                timedelta(hours=24),
                reason="Reached 2 warnings"
            )
            await send_modlog(guild, f"🔇 {member.mention} timed out for 24 hours.")
        except discord.Forbidden:
            await send_modlog(guild, f"Could not timeout {member.mention}: missing permissions.")
    elif count >= 3:
        try:
            await member.ban(reason="Reached 3 warnings")
            await send_modlog(guild, f"🔨 {member} was banned after 3 warnings.")
        except discord.Forbidden:
            await send_modlog(guild, f"Could not ban {member}: missing permissions.")


# =========================
# AUTOMOD
# =========================

LINK_PATTERN = re.compile(
    r"(https?://|www\.|discord\.gg/|discord\.com/invite/)",
    re.IGNORECASE
)

BAD_WORDS = {
    # Add your server's prohibited words here.
}


def contains_bad_word(content):
    normalized = re.sub(r"[^a-z0-9]", "", content.lower())
    return any(
        re.sub(r"[^a-z0-9]", "", word.lower()) in normalized
        for word in BAD_WORDS
        if word
    )


@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        await bot.process_commands(message)
        return

    member = message.author
    settings = get_settings(message.guild.id)

    if is_management(member):
        await bot.process_commands(message)
        return

    if settings.get("automod", True):
        reason = None

        if settings.get("block_links", True):
            allowed_channels = {
                int(channel_id)
                for channel_id in settings.get("allowed_link_channels", [])
            }
            if message.channel.id not in allowed_channels and LINK_PATTERN.search(message.content):
                reason = "Posting links is not allowed in this channel."

        if not reason and contains_bad_word(message.content):
            reason = "Prohibited language."

        recent = recent_messages[(message.guild.id, member.id)]
        now = time.time()
        recent.append(now)
        while recent and now - recent[0] > 10:
            recent.popleft()

        if not reason and len(recent) >= int(settings.get("spam_limit", 6)):
            reason = "Spam."

        if not reason and len(message.mentions) >= int(settings.get("mention_limit", 5)):
            reason = "Excessive mentions."

        if reason:
            try:
                await message.delete()
            except discord.HTTPException:
                pass
            await warn_member(member, reason)

    await bot.process_commands(message)


# =========================
# MODERATION COMMANDS
# =========================

@bot.command()
@commands.has_permissions(moderate_members=True)
async def warn(ctx, member: discord.Member, *, reason="No reason provided"):
    await warn_member(member, reason, str(ctx.author))
    await ctx.send(f"Warned {member.mention}.", delete_after=8)


@bot.command()
@commands.has_permissions(moderate_members=True)
async def warnings_cmd(ctx, member: discord.Member):
    count = len(warnings[(ctx.guild.id, member.id)])
    await ctx.send(f"{member.mention} has {count} warning(s).")


@bot.command()
@commands.has_permissions(moderate_members=True)
async def clearwarnings(ctx, member: discord.Member):
    warnings[(ctx.guild.id, member.id)].clear()
    await ctx.send(f"Cleared warnings for {member.mention}.")


@bot.command()
@commands.has_permissions(kick_members=True)
async def kick(ctx, member: discord.Member, *, reason="No reason provided"):
    await member.kick(reason=reason)
    await ctx.send(f"Kicked {member.mention}.")
    await send_modlog(ctx.guild, f"👢 {member} was kicked by {ctx.author}. Reason: {reason}")


@bot.command()
@commands.has_permissions(ban_members=True)
async def ban(ctx, member: discord.Member, *, reason="No reason provided"):
    await member.ban(reason=reason)
    await ctx.send(f"Banned {member.mention}.")
    await send_modlog(ctx.guild, f"🔨 {member} was banned by {ctx.author}. Reason: {reason}")


@bot.command()
@commands.has_permissions(moderate_members=True)
async def timeout(ctx, member: discord.Member, minutes: int, *, reason="No reason provided"):
    if minutes < 1 or minutes > 40320:
        await ctx.send("Choose a duration from 1 minute to 28 days.")
        return

    await member.timeout(timedelta(minutes=minutes), reason=reason)
    await ctx.send(f"Timed out {member.mention} for {minutes} minute(s).")
    await send_modlog(ctx.guild, f"🔇 {member} timed out by {ctx.author} for {minutes} minute(s).")


@bot.command()
@commands.has_permissions(moderate_members=True)
async def untimeout(ctx, member: discord.Member):
    await member.timeout(None)
    await ctx.send(f"Removed timeout from {member.mention}.")


@bot.command()
@commands.has_permissions(manage_messages=True)
async def purge(ctx, amount: int):
    if amount < 1 or amount > 100:
        await ctx.send("Choose a number from 1 to 100.")
        return

    deleted = await ctx.channel.purge(limit=amount + 1)
    await ctx.send(f"Deleted {len(deleted) - 1} message(s).", delete_after=5)


@bot.command()
@commands.has_permissions(manage_guild=True)
async def automod(ctx, mode: str):
    if mode.lower() not in {"on", "off"}:
        await ctx.send("Use `!automod on` or `!automod off`.")
        return

    get_settings(ctx.guild.id)["automod"] = mode.lower() == "on"
    await save_settings()
    await ctx.send(f"AutoMod is now **{mode.lower()}**.")


# =========================
# DASHBOARD API
# =========================

def check_api_secret(request):
    supplied = (
        request.headers.get("X-Dashboard-API-Secret")
        or request.headers.get("X-API-Secret")
        or request.headers.get("Authorization", "").removeprefix("Bearer ")
    )
    return supplied == API_SECRET


def api_response(data, status=200):
    return web.json_response(
        data,
        status=status,
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "Content-Type, X-Dashboard-API-Secret, X-API-Secret, Authorization",
            "Access-Control-Allow-Methods": "GET, PATCH, OPTIONS",
        },
    )


async def api_options(request):
    return api_response({"ok": True})


@web.middleware
async def api_auth_middleware(request, handler):
    if request.method == "OPTIONS":
        return await api_options(request)

    if not check_api_secret(request):
        return api_response({"error": "Unauthorized"}, 401)

    try:
        response = await handler(request)
    except web.HTTPException as exc:
        response = api_response({"error": exc.text}, exc.status)

    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = (
        "Content-Type, X-Dashboard-API-Secret, X-API-Secret, Authorization"
    )
    response.headers["Access-Control-Allow-Methods"] = "GET, PATCH, OPTIONS"
    return response


async def api_health(request):
    return api_response({"ok": True, "bot_ready": bot.is_ready()})


async def api_guilds(request):
    guilds = []
    for guild in bot.guilds:
        guilds.append({
            "id": str(guild.id),
            "name": guild.name,
            "icon": str(guild.icon.url) if guild.icon else None,
            "member_count": guild.member_count,
        })
    return api_response({"guilds": guilds})


async def api_get_guild(request):
    guild_id = int(request.match_info["guild_id"])
    guild = bot.get_guild(guild_id)

    if not guild:
        return api_response({"error": "Guild not found"}, 404)

    return api_response({
        "id": str(guild.id),
        "name": guild.name,
        "settings": get_settings(guild.id),
    })


async def api_patch_settings(request):
    guild_id = int(request.match_info["guild_id"])
    guild = bot.get_guild(guild_id)

    if not guild:
        return api_response({"error": "Guild not found"}, 404)

    try:
        data = await request.json()
    except Exception:
        return api_response({"error": "Invalid JSON"}, 400)

    allowed = {
        "prefix",
        "automod",
        "block_links",
        "allowed_link_channels",
        "modlog_channel",
        "spam_limit",
        "mention_limit",
    }

    settings = get_settings(guild_id)
    for key, value in data.items():
        if key in allowed:
            settings[key] = value

    await save_settings()
    return api_response({"ok": True, "settings": settings})


async def start_api():
    app = web.Application(middlewares=[api_auth_middleware])
    app.router.add_get("/api/health", api_health)
    app.router.add_get("/api/guilds", api_guilds)
    app.router.add_get("/api/guilds/{guild_id}", api_get_guild)
    app.router.add_patch("/api/guilds/{guild_id}/settings", api_patch_settings)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"Dashboard API listening on 0.0.0.0:{PORT}")


# =========================
# STARTUP
# =========================

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} ({bot.user.id})")


async def main():
    load_settings()
    async with bot:
        await start_api()
        await bot.start(TOKEN)


if __name__ == "__main__":
    asyncio.run(main().id)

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
