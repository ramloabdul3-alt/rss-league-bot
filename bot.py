
import os
import re
import json
import time
import logging
from datetime import timedelta
from collections import defaultdict, deque

import discord
from discord.ext import commands
from aiohttp import web

# =========================
# CONFIGURATION
# =========================

TOKEN = os.getenv("DISCORD_TOKEN")
API_SECRET = os.getenv("DASHBOARD_API_SECRET")
PORT = int(os.getenv("PORT", "8080"))

PREFIX = "!"
SETTINGS_FILE = "guild_settings.json"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("RSSLeagueBot")

AUTHORIZED_ROLES = {
    "owner",
    "owners",
    "co-owner",
    "head management"
}

BAD_WORDS = {
    "fuck", "shit", "bitch", "asshole"
}

LINK_PATTERN = re.compile(
    r"(https?://|www\.|discord\.gg/|discord\.com/invite/)",
    re.IGNORECASE
)

warnings = defaultdict(int)
recent_messages = defaultdict(deque)


def load_settings():
    try:
        with open(SETTINGS_FILE, "r") as file:
            return json.load(file)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


settings = load_settings()


def save_settings():
    with open(SETTINGS_FILE, "w") as file:
        json.dump(settings, file, indent=4)


def get_settings(guild_id):
    return settings.setdefault(
        str(guild_id),
        {
            "prefix": PREFIX,
            "automod": True,
            "block_links": True,
            "allowed_link_channels": []
        }
    )


def is_authorized(member):
    if member.guild_permissions.administrator:
        return True

    return any(
        role.name.lower() in AUTHORIZED_ROLES
        for role in member.roles
    )


def normalize(text):
    return re.sub(r"[^a-z]", "", text.lower())


def contains_bad_word(content):
    normalized = normalize(content)

    return any(
        word in normalized
        for word in BAD_WORDS
    )


async def punish(member, reason):
    try:
        await member.timeout(
            timedelta(hours=24),
            reason=reason
        )
        return True
    except discord.Forbidden:
        log.warning("Cannot timeout %s", member)
    except discord.HTTPException as error:
        log.error("Timeout failed: %s", error)

    return False


async def warn_member(member, reason):
    key = (member.guild.id, member.id)
    warnings[key] += 1

    embed = discord.Embed(
        title="Moderation Warning",
        description=(
            f"{member.mention} received a warning.\n"
            f"**Reason:** {reason}\n"
            f"**Warnings:** {warnings[key]}/2"
        ),
        color=discord.Color.orange()
    )

    try:
        await member.send(embed=embed)
    except discord.HTTPException:
        pass

    if warnings[key] >= 2:
        success = await punish(
            member,
            "Automatic moderation: second warning"
        )

        if success:
            warnings[key] = 0


# =========================
# DISCORD BOT
# =========================

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True

class RSSBot(commands.Bot):

    async def setup_hook(self):
        await self.start_api()

    async def start_api(self):
        app = web.Application()

        app.router.add_get("/api/health", api_health)
        app.router.add_get("/api/guilds", api_guilds)
        app.router.add_get("/api/guilds/{guild_id}", api_guild)
        app.router.add_patch(
            "/api/guilds/{guild_id}/settings",
            api_update_settings
        )

        runner = web.AppRunner(app)
        await runner.setup()

        site = web.TCPSite(
            runner,
            "0.0.0.0",
            PORT
        )
        await site.start()

        log.info("Dashboard API listening on port %s", PORT)


bot = RSSBot(
    command_prefix=PREFIX,
    intents=intents,
    help_command=None
)


# =========================
# AUTOMOD
# =========================

@bot.listen("on_message")
async def automod(message):

    if message.author.bot or not message.guild:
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
        and message.channel.id not in config.get(
            "allowed_link_channels", []
        )
    ):
        reason = "Unauthorized link"

    # Anti-spam: 6 messages in 8 seconds
    key = (message.guild.id, message.author.id)
    now = time.time()

    recent_messages[key].append(now)

    while recent_messages[key] and now - recent_messages[key][0] > 8:
        recent_messages[key].popleft()

    if len(recent_messages[key]) >= 6:
        reason = "Spam"

    if reason:
        try:
            await message.delete()
        except discord.HTTPException:
            pass

        await warn_member(message.author, reason)

        log.info(
            "AutoMod action: %s | %s",
            message.author,
            reason
        )


# =========================
# PREFIX COMMANDS
# =========================

@bot.command()
async def ping(ctx):
    await ctx.send(
        f"Pong! `{round(bot.latency * 1000)}ms`"
    )


@bot.command()
@commands.has_permissions(manage_messages=True)
async def warn(ctx, member: discord.Member, *, reason="No reason provided"):
    if is_authorized(member):
        await ctx.send("You cannot warn an authorized management member.")
        return

    await warn_member(member, reason)

    await ctx.send(
        embed=discord.Embed(
            title="Warning Issued",
            description=f"{member.mention}\nReason: {reason}",
            color=discord.Color.orange()
        )
    )


@bot.command()
@commands.has_permissions(administrator=True)
async def automod(ctx, mode: str):
    config = get_settings(ctx.guild.id)

    if mode.lower() not in ("on", "off"):
        await ctx.send("Use `!automod on` or `!automod off`.")
        return

    config["automod"] = mode.lower() == "on"
    save_settings()

    await ctx.send(
        f"AutoMod is now **{mode.upper()}**."
    )


@bot.command()
@commands.has_permissions(administrator=True)
async def prefix(ctx, new_prefix: str):
    if len(new_prefix) > 5:
        await ctx.send("Prefix must be 5 characters or fewer.")
        return

    config = get_settings(ctx.guild.id)
    config["prefix"] = new_prefix
    save_settings()

    bot.command_prefix = new_prefix

    await ctx.send(f"Prefix saved: `{new_prefix}`")


# =========================
# DASHBOARD API SECURITY
# =========================

def api_authorized(request):
    supplied = request.headers.get("Authorization", "")
    return bool(API_SECRET) and supplied == f"Bearer {API_SECRET}"


def unauthorized():
    return web.json_response(
        {"error": "Unauthorized"},
        status=401
    )


async def api_health(request):
    return web.json_response({
        "status": "online" if bot.is_ready() else "starting",
        "bot": str(bot.user) if bot.user else None,
        "guild_count": len(bot.guilds),
        "latency_ms": round(bot.latency * 1000) if bot.is_ready() else None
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
                "member_count": guild.member_count
            }
            for guild in bot.guilds
        ]
    })


async def api_guild(request):
    if not api_authorized(request):
        return unauthorized()

    guild = bot.get_guild(int(request.match_info["guild_id"]))

    if guild is None:
        return web.json_response(
            {"error": "Bot is not in this server"},
            status=404
        )

    return web.json_response({
        "id": str(guild.id),
        "name": guild.name,
        "member_count": guild.member_count,
        "settings": get_settings(guild.id)
    })


async def api_update_settings(request):
    if not api_authorized(request):
        return unauthorized()

    guild = bot.get_guild(int(request.match_info["guild_id"]))

    if guild is None:
        return web.json_response(
            {"error": "Server not found"},
            status=404
        )

    try:
        data = await request.json()
    except Exception:
        return web.json_response(
            {"error": "Invalid JSON"},
            status=400
        )

    config = get_settings(guild.id)

    if "prefix" in data:
        value = data["prefix"]
        if not isinstance(value, str) or not 1 <= len(value) <= 5:
            return web.json_response(
                {"error": "Invalid prefix"},
                status=400
            )
        config["prefix"] = value

    if "automod" in data:
        if not isinstance(data["automod"], bool):
            return web.json_response(
                {"error": "automod must be true or false"},
                status=400
            )
        config["automod"] = data["automod"]

    if "block_links" in data:
        if not isinstance(data["block_links"], bool):
            return web.json_response(
                {"error": "block_links must be true or false"},
                status=400
            )
        config["block_links"] = data["block_links"]

    save_settings()

    return web.json_response({
        "success": True,
        "settings": config
    })


# =========================
# EVENTS
# =========================

@bot.event
async def on_ready():
    log.info("RSS League Bot is online as %s", bot.user)

    await bot.change_presence(
        activity=discord.Activity(
            type=discord.ActivityType.watching,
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
