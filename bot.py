
import os
import re
import json
import time
import hmac
import sqlite3
import logging
import asyncio
from pathlib import Path
from collections import defaultdict, deque
from datetime import timedelta

from dotenv import load_dotenv
import discord
from discord import app_commands
from discord.ext import commands
from aiohttp import web


# =====================================================
# CONFIGURATION
# =====================================================

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
API_SECRET = os.getenv("DASHBOARD_API_SECRET", "")
PORT = int(os.getenv("PORT", os.getenv("SERVER_PORT", "8080")))
BOT_OWNER_ID = int(os.getenv("BOT_OWNER_ID", "1510670623754686514"))

SETTINGS_FILE = Path("guild_settings.json")
PROFILE_FILE = Path("bot_profile.json")
DATABASE_FILE = Path("rss_league_security.db")

WEBSITE_URL = "https://rss-league-bot-1.onrender.com"
SUPPORT_URL = "https://discord.gg/QEBmSnPQcc"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("RSS-League-Security")

if not TOKEN:
    raise RuntimeError(
        "DISCORD_TOKEN is missing. Check your host environment variables."
    )


# =====================================================
# DEFAULT SETTINGS
# =====================================================

DEFAULT_SETTINGS = {
    "prefix": "!",
    "automod": True,
    "block_links": True,
    "allowed_link_channels": [],
    "modlog_channel": None,
    "spam_limit": 6,
    "mention_limit": 5,
    "anti_spam": True,
    "anti_nuke": True,
    "slowmode_enabled": True,
    "staff_role_ids": [],
    "ticket_category_id": None,
    "ticket_log_channel": None,
    "ticket_staff_roles": []
}

DEFAULT_PROFILE = {
    "status": "online",
    "activity_type": "playing",
    "activity_text": "RSS League"
}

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


# =====================================================
# JSON STORAGE
# =====================================================

def read_json(path, fallback):
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        log.exception("Could not load %s", path)

    return dict(fallback)


def save_json(path, data):
    try:
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(data, indent=4),
            encoding="utf-8"
        )
        temporary.replace(path)
    except Exception:
        log.exception("Could not save %s", path)


settings = read_json(SETTINGS_FILE, {})
profile_settings = read_json(PROFILE_FILE, DEFAULT_PROFILE)


def save_settings():
    save_json(SETTINGS_FILE, settings)


def save_profile():
    save_json(PROFILE_FILE, profile_settings)


def get_settings(guild_id):
    key = str(guild_id)

    if key not in settings:
        settings[key] = {}

    config = settings[key]

    for name, default in DEFAULT_SETTINGS.items():
        if name not in config:
            config[name] = (
                list(default) if isinstance(default, list) else default
            )

    return config


def get_prefix(bot, message):
    if message.guild is None:
        return "!"

    return get_settings(message.guild.id).get("prefix", "!")


# =====================================================
# SQLITE DATABASE
# =====================================================

db = sqlite3.connect(DATABASE_FILE)
db.row_factory = sqlite3.Row

db.execute("""
CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    member_id INTEGER NOT NULL,
    moderator_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS tickets (
    channel_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    creator_id INTEGER NOT NULL,
    claimed_by INTEGER,
    created_at TEXT NOT NULL
)
""")

db.commit()


def add_warning(guild_id, member_id, moderator_id, reason):
    cursor = db.execute(
        """
        INSERT INTO warnings
        (guild_id, member_id, moderator_id, reason, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            guild_id,
            member_id,
            moderator_id,
            reason[:1000],
            discord.utils.utcnow().isoformat()
        )
    )
    db.commit()
    return cursor.lastrowid


def get_warnings(guild_id, member_id):
    return db.execute(
        """
        SELECT * FROM warnings
        WHERE guild_id = ? AND member_id = ?
        ORDER BY id ASC
        """,
        (guild_id, member_id)
    ).fetchall()


def clear_warnings(guild_id, member_id):
    db.execute(
        "DELETE FROM warnings WHERE guild_id = ? AND member_id = ?",
        (guild_id, member_id)
    )
    db.commit()


# =====================================================
# BOT AND INTENTS
# =====================================================

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True


def is_management(member):
    if not isinstance(member, discord.Member):
        return False

    if member.id == member.guild.owner_id:
        return True

    if member.guild_permissions.administrator:
        return True

    configured_roles = {
        int(role_id)
        for role_id in get_settings(member.guild.id).get(
            "staff_role_ids", []
        )
        if str(role_id).isdigit()
    }

    return any(
        role.id in configured_roles
        or role.name.casefold() in MANAGEMENT_ROLES
        for role in member.roles
    )


def can_moderate(moderator, target):
    if not isinstance(moderator, discord.Member):
        return False

    if moderator.id == target.id:
        return False

    if target.id == target.guild.owner_id:
        return False

    if moderator.id == target.guild.owner_id:
        return True

    return moderator.top_role > target.top_role


def bot_can_moderate(guild, target):
    me = guild.me

    if me is None or target.id == guild.owner_id:
        return False

    return me.top_role > target.top_role


class RSSBot(commands.Bot):
    async def setup_hook(self):
        # Register the persistent ticket buttons once per process.
        self.add_view(TicketView())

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

    async def close(self):
        runner = getattr(self, "api_runner", None)

        if runner:
            await runner.cleanup()

        await super().close()


bot = RSSBot(
    command_prefix=get_prefix,
    intents=intents,
    allowed_mentions=discord.AllowedMentions.none(),
    help_command=None
)


# =====================================================
# DASHBOARD API AUTHENTICATION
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
        return web.json_response(
            {"error": "Unauthorized"},
            status=401
        )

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
        return web.json_response(
            {"error": "Invalid server ID"},
            status=400
        )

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
        return web.json_response(
            {"error": "Invalid request"},
            status=400
        )

    if not isinstance(payload, dict):
        return web.json_response(
            {"error": "Expected JSON object"},
            status=400
        )

    guild = bot.get_guild(guild_id)

    if guild is None:
        return web.json_response(
            {"error": "Server not found"},
            status=404
        )

    config = get_settings(guild.id)

    boolean_keys = {
        "automod",
        "block_links",
        "anti_spam",
        "anti_nuke",
        "slowmode_enabled"
    }

    for key, value in payload.items():
        if key in boolean_keys and isinstance(value, bool):
            config[key] = value

        elif key == "prefix":
            if isinstance(value, str) and 1 <= len(value) <= 5:
                config[key] = value

        elif key in ("spam_limit", "mention_limit"):
            if (
                isinstance(value, int)
                and not isinstance(value, bool)
                and 1 <= value <= 50
            ):
                config[key] = value

        elif key in (
            "modlog_channel",
            "ticket_category_id",
            "ticket_log_channel"
        ):
            if value is None:
                config[key] = None
            elif str(value).isdigit():
                config[key] = int(value)

        elif key in (
            "allowed_link_channels",
            "staff_role_ids",
            "ticket_staff_roles"
        ) and isinstance(value, list):
            valid_ids = []

            for item in value[:100]:
                if str(item).isdigit():
                    item_id = int(item)

                    if key == "allowed_link_channels":
                        channel = guild.get_channel(item_id)
                        if isinstance(channel, discord.TextChannel):
                            valid_ids.append(item_id)
                    else:
                        role = guild.get_role(item_id)
                        if role:
                            valid_ids.append(item_id)

            config[key] = valid_ids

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
            "avatar": (
                bot.user.display_avatar.url if bot.user else None
            )
        }
    })


async def api_update_profile(request):
    try:
        payload = await request.json()
    except Exception:
        return web.json_response(
            {"error": "Invalid JSON"},
            status=400
        )

    if not isinstance(payload, dict):
        return web.json_response(
            {"error": "Expected JSON object"},
            status=400
        )

    status_value = payload.get(
        "status",
        profile_settings["status"]
    )

    activity_type = payload.get(
        "activity_type",
        profile_settings["activity_type"]
    )

    # Accept both names for compatibility with the existing dashboard.
    activity_text = payload.get(
        "activity_text",
        payload.get("activity", profile_settings["activity_text"])
    )

    valid_statuses = {"online", "idle", "dnd", "invisible"}
    valid_activities = {
        "playing", "listening", "watching", "competing"
    }

    if status_value not in valid_statuses:
        return web.json_response(
            {"error": "Invalid status"},
            status=400
        )

    if activity_type not in valid_activities:
        return web.json_response(
            {"error": "Invalid activity type"},
            status=400
        )

    if (
        not isinstance(activity_text, str)
        or len(activity_text) > 128
    ):
        return web.json_response(
            {"error": "Activity text must be 128 characters or fewer"},
            status=400
        )

    profile_settings.update({
        "status": status_value,
        "activity_type": activity_type,
        "activity_text": activity_text
    })

    save_profile()

    if bot.is_ready():
        await apply_profile_presence()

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

    activity_text = profile_settings.get(
        "activity_text",
        "RSS League"
    )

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

    if not isinstance(channel, discord.TextChannel):
        return

    embed = discord.Embed(
        title=title,
        description=description[:4000],
        color=discord.Color.dark_blue(),
        timestamp=discord.utils.utcnow()
    )

    embed.set_footer(text="RSS League Security")

    try:
        await channel.send(embed=embed)
    except discord.HTTPException:
        log.exception("Could not send moderation log")


async def notify_owner(guild, title, description):
    owner = guild.get_member(guild.owner_id)

    if owner is None:
        try:
            owner = await guild.fetch_member(guild.owner_id)
        except discord.HTTPException:
            owner = None

    if owner is None:
        return

    embed = discord.Embed(
        title=title,
        description=description[:4000],
        color=discord.Color.orange(),
        timestamp=discord.utils.utcnow()
    )

    try:
        await owner.send(embed=embed)
    except discord.HTTPException:
        log.info("Could not DM the owner of %s", guild.name)


# =====================================================
# TEMPORARY SLOWMODE
# =====================================================

slowmode_tasks = {}


async def temporary_slowmode(channel, seconds=5, duration=30):
    if not isinstance(channel, discord.TextChannel):
        return

    if channel.id in slowmode_tasks:
        return

    async def reset():
        try:
            await channel.edit(
                slowmode_delay=seconds,
                reason="RSS League Security temporary spam protection"
            )

            await asyncio.sleep(duration)

            await channel.edit(
                slowmode_delay=0,
                reason="RSS League Security temporary slowmode ended"
            )

        except discord.Forbidden:
            log.warning(
                "Missing Manage Channels permission for slowmode."
            )
        except discord.HTTPException:
            log.exception("Could not update temporary slowmode.")
        finally:
            slowmode_tasks.pop(channel.id, None)

    slowmode_tasks[channel.id] = asyncio.create_task(reset())


# =====================================================
# TICKET SYSTEM
# =====================================================

class TicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Claim",
        style=discord.ButtonStyle.primary,
        custom_id="rss_ticket_claim"
    )
    async def claim(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        if interaction.guild is None:
            return

        if not isinstance(interaction.channel, discord.TextChannel):
            return

        if not isinstance(interaction.user, discord.Member):
            return

        if not is_management(interaction.user):
            await interaction.response.send_message(
                "You do not have permission to claim tickets.",
                ephemeral=True
            )
            return

        db.execute(
            "UPDATE tickets SET claimed_by = ? WHERE channel_id = ?",
            (interaction.user.id, interaction.channel.id)
        )
        db.commit()

        await interaction.response.send_message(
            f"Ticket claimed by {interaction.user.mention}."
        )

    @discord.ui.button(
        label="Close",
        style=discord.ButtonStyle.danger,
        custom_id="rss_ticket_close"
    )
    async def close(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        if interaction.guild is None:
            return

        if not isinstance(interaction.channel, discord.TextChannel):
            return

        row = db.execute(
            "SELECT * FROM tickets WHERE channel_id = ?",
            (interaction.channel.id,)
        ).fetchone()

        if row is None:
            await interaction.response.send_message(
                "Ticket record not found.",
                ephemeral=True
            )
            return

        is_creator = interaction.user.id == row["creator_id"]

        is_staff = (
            isinstance(interaction.user, discord.Member)
            and is_management(interaction.user)
        )

        if not is_creator and not is_staff:
            await interaction.response.send_message(
                "Only the ticket creator or staff can close this ticket.",
                ephemeral=True
            )
            return

        await interaction.response.send_message(
            "This ticket will now be closed."
        )

        await send_ticket_transcript(
            interaction.guild,
            interaction.channel,
            row
        )

        db.execute(
            "DELETE FROM tickets WHERE channel_id = ?",
            (interaction.channel.id,)
        )
        db.commit()

        await asyncio.sleep(2)

        try:
            await interaction.channel.delete(
                reason=f"Ticket closed by {interaction.user}"
            )
        except discord.HTTPException:
            log.exception("Could not delete ticket channel")


async def send_ticket_transcript(guild, channel, ticket_row):
    config = get_settings(guild.id)
    log_channel_id = config.get("ticket_log_channel")

    if not log_channel_id:
        return

    log_channel = guild.get_channel(int(log_channel_id))

    if not isinstance(log_channel, discord.TextChannel):
        return

    lines = []

    try:
        async for message in channel.history(
            limit=500,
            oldest_first=True
        ):
            content = message.content or "[No text content]"

            lines.append(
                f"[{message.created_at.isoformat()}] "
                f"{message.author}: {content}"
            )

    except discord.HTTPException:
        lines.append("Transcript could not be fully retrieved.")

    transcript = "\n".join(lines) or "No messages."

    file = discord.File(
        fp=__import__("io").BytesIO(transcript.encode("utf-8")),
        filename=f"ticket-{channel.id}.txt"
    )

    embed = discord.Embed(
        title="Ticket Closed",
        description=(
            f"Channel: #{channel.name}\n"
            f"Creator ID: {ticket_row['creator_id']}\n"
            f"Ticket ID: {channel.id}"
        ),
        color=discord.Color.dark_blue()
    )

    try:
        await log_channel.send(embed=embed, file=file)
    except discord.HTTPException:
        log.exception("Could not send ticket transcript")


@bot.tree.command(
    name="ticket",
    description="Create a private support ticket."
)
async def ticket(interaction: discord.Interaction):
    guild = interaction.guild

    if guild is None:
        await interaction.response.send_message(
            "Use this command inside a server.",
            ephemeral=True
        )
        return

    existing = db.execute(
        """
        SELECT channel_id FROM tickets
        WHERE guild_id = ? AND creator_id = ?
        """,
        (guild.id, interaction.user.id)
    ).fetchone()

    if existing:
        existing_channel = guild.get_channel(existing["channel_id"])

        if existing_channel:
            await interaction.response.send_message(
                f"You already have an open ticket: {existing_channel.mention}",
                ephemeral=True
            )
            return

        db.execute(
            "DELETE FROM tickets WHERE channel_id = ?",
            (existing["channel_id"],)
        )
        db.commit()

    config = get_settings(guild.id)

    category = None
    category_id = config.get("ticket_category_id")

    if category_id:
        category = guild.get_channel(int(category_id))

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(
            view_channel=False
        ),
        interaction.user: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True
        )
    }

    bot_member = guild.me

    if bot_member:
        overwrites[bot_member] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            manage_channels=True
        )

    staff_role_ids = config.get("ticket_staff_roles", [])

    for role_id in staff_role_ids:
        role = guild.get_role(int(role_id))

        if role:
            overwrites[role] = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True
            )

    safe_name = re.sub(
        r"[^a-z0-9-]",
        "-",
        interaction.user.name.lower()
    )[:20]

    try:
        channel = await guild.create_text_channel(
            name=f"ticket-{safe_name}",
            category=category if isinstance(
                category, discord.CategoryChannel
            ) else None,
            overwrites=overwrites,
            topic=f"RSS ticket owner:{interaction.user.id}",
            reason="Support ticket created"
        )

        db.execute(
            """
            INSERT INTO tickets
            (channel_id, guild_id, creator_id, claimed_by, created_at)
            VALUES (?, ?, ?, NULL, ?)
            """,
            (
                channel.id,
                guild.id,
                interaction.user.id,
                discord.utils.utcnow().isoformat()
            )
        )
        db.commit()

        embed = discord.Embed(
            title="Support Ticket",
            description=(
                f"Hello {interaction.user.mention}.\n\n"
                "Please explain what you need help with. "
                "A staff member will assist you."
            ),
            color=discord.Color.dark_blue()
        )

        embed.set_footer(text="RSS League Security")

        await channel.send(
            content=interaction.user.mention,
            embed=embed,
            view=TicketView()
        )

        await interaction.response.send_message(
            f"Your ticket has been created: {channel.mention}",
            ephemeral=True
        )

    except discord.Forbidden:
        await interaction.response.send_message(
            "The bot needs Manage Channels permission to create tickets.",
            ephemeral=True
        )
    except discord.HTTPException:
        log.exception("Ticket creation failed")
        await interaction.response.send_message(
            "Could not create your ticket. Please try again later.",
            ephemeral=True
        )


# =====================================================
# EVENTS
# =====================================================

@bot.event
async def on_ready():
    log.info("RSS League Security is online as %s", bot.user)
    log.info("Connected to %s servers.", len(bot.guilds))

    try:
        await apply_profile_presence()
    except discord.HTTPException:
        log.exception("Could not apply bot presence")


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
            f"Dashboard: {WEBSITE_URL}\n"
            f"Support: {SUPPORT_URL}"
        ),
        color=discord.Color.dark_blue()
    )

    embed.set_footer(text="Made by data")

    try:
        if guild.owner:
            await guild.owner.send(embed=embed)
    except discord.HTTPException:
        log.info("Could not DM the owner of %s", guild.name)


@bot.event
async def on_guild_remove(guild):
    log.info("Bot left server: %s", guild.name)


# =====================================================
# ANTI-NUKE ALERTS
# =====================================================

channel_deletions = defaultdict(deque)
antinuke_alert_cooldown = defaultdict(float)


@bot.event
async def on_guild_channel_delete(channel):
    guild = channel.guild
    config = get_settings(guild.id)

    if not config.get("anti_nuke", True):
        return

    now = time.monotonic()
    events = channel_deletions[guild.id]

    events.append(now)

    while events and now - events[0] > 15:
        events.popleft()

    if len(events) < 3:
        return

    if now - antinuke_alert_cooldown[guild.id] < 60:
        return

    antinuke_alert_cooldown[guild.id] = now

    await notify_owner(
        guild,
        "Security Alert — Unusual Channel Deletions",
        (
            "RSS League Security detected several channel deletions "
            "within a short period.\n\n"
            "Please check your server audit log and verify that "
            "the activity was authorized.\n\n"
            "The bot has not automatically banned anyone."
        )
    )

    await send_modlog(
        guild,
        "Anti-Nuke Alert",
        "Several channel deletions were detected in a short period."
    )


# =====================================================
# PREFIX COMMANDS
# =====================================================

@bot.command(name="help")
async def prefix_help(ctx):
    prefix = get_settings(ctx.guild.id)["prefix"] if ctx.guild else "!"

    embed = discord.Embed(
        title="RSS League Security — Help",
        description=(
            f"Your server prefix is `{prefix}`.\n\n"
            "**Prefix commands**\n"
            "`help` — Show this help\n"
            "`ping` — Check bot response\n"
            "`automod` — Check AutoMod status\n\n"
            "**Slash commands**\n"
            "`/warn`, `/warnings`, `/clearwarnings`\n"
            "`/kick`, `/ban`, `/timeout`, `/untimeout`\n"
            "`/purge`, `/automod`, `/ping`, `/ticket`"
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

    await ctx.reply(
        f"AutoMod is **{status}**.",
        mention_author=False
    )


# =====================================================
# SLASH COMMANDS
# =====================================================

@bot.tree.command(
    name="help",
    description="Show the bot help guide."
)
async def slash_help(interaction: discord.Interaction):
    embed = discord.Embed(
        title="RSS League Security — Help",
        description=(
            "**Moderation**\n"
            "`/warn`, `/warnings`, `/clearwarnings`\n"
            "`/kick`, `/ban`, `/timeout`, `/untimeout`, `/purge`\n\n"
            "**Security**\n"
            "`/automod` — View or change AutoMod\n"
            "`/ticket` — Create a support ticket\n"
            "`/ping` — Check bot response\n\n"
            "Change the server prefix in the dashboard."
        ),
        color=discord.Color.blurple()
    )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )


@bot.tree.command(
    name="ping",
    description="Check if the bot is responding."
)
async def slash_ping(interaction: discord.Interaction):
    await interaction.response.send_message(
        f"Pong! {round(bot.latency * 1000)} ms",
        ephemeral=True
    )


@bot.tree.command(
    name="automod",
    description="View or change AutoMod."
)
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


# =====================================================
# WARNING COMMANDS
# =====================================================

@bot.tree.command(
    name="warn",
    description="Warn a server member."
)
@app_commands.checks.has_permissions(manage_messages=True)
async def warn(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    guild = interaction.guild

    if guild is None:
        await interaction.response.send_message(
            "Use this command in a server.",
            ephemeral=True
        )
        return

    if member.bot or member.id == interaction.user.id:
        await interaction.response.send_message(
            "You cannot warn that member.",
            ephemeral=True
        )
        return

    if not can_moderate(interaction.user, member):
        await interaction.response.send_message(
            "You cannot moderate a member with an equal or higher role.",
            ephemeral=True
        )
        return

    if not bot_can_moderate(guild, member):
        await interaction.response.send_message(
            "The bot's role must be higher than that member's role.",
            ephemeral=True
        )
        return

    add_warning(
        guild.id,
        member.id,
        interaction.user.id,
        reason
    )

    count = len(get_warnings(guild.id, member.id))
    action = ""

    try:
        if count == 2:
            await member.timeout(
                timedelta(hours=24),
                reason="Reached two warnings"
            )
            action = "\nAutomatic action: 24-hour timeout."

        elif count >= 3:
            await guild.ban(
                member,
                reason="Reached three warnings",
                delete_message_seconds=0
            )
            action = "\nAutomatic action: Ban."

    except discord.HTTPException:
        action = "\nAutomatic punishment could not be completed."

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

    try:
        await member.send(
            f"You received a warning in **{guild.name}**.\n"
            f"Reason: {reason}\n"
            f"Total warnings: {count}"
            f"{action}"
        )
    except discord.HTTPException:
        pass

    await send_modlog(
        guild,
        "Warning Issued",
        embed.description
    )


@bot.tree.command(
    name="warnings",
    description="Check a member's warnings."
)
@app_commands.checks.has_permissions(manage_messages=True)
async def warnings(
    interaction: discord.Interaction,
    member: discord.Member
):
    rows = get_warnings(interaction.guild.id, member.id)

    if not rows:
        await interaction.response.send_message(
            f"{member.mention} has no warnings.",
            ephemeral=True
        )
        return

    lines = [
        f"**{index}.** {row['reason'][:300]} "
        f"— <@{row['moderator_id']}>"
        for index, row in enumerate(rows, start=1)
    ]

    embed = discord.Embed(
        title=f"Warnings for {member}",
        description="\n".join(lines)[:4000],
        color=discord.Color.orange()
    )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )


@bot.tree.command(
    name="clearwarnings",
    description="Clear a member's warnings."
)
@app_commands.checks.has_permissions(manage_messages=True)
async def clearwarnings(
    interaction: discord.Interaction,
    member: discord.Member
):
    clear_warnings(interaction.guild.id, member.id)

    await interaction.response.send_message(
        f"Cleared warnings for {member.mention}.",
        ephemeral=True
    )


# =====================================================
# MODERATION COMMANDS
# =====================================================

@bot.tree.command(
    name="kick",
    description="Kick a server member."
)
@app_commands.checks.has_permissions(kick_members=True)
async def kick(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if not can_moderate(interaction.user, member):
        await interaction.response.send_message(
            "You cannot moderate that member.",
            ephemeral=True
        )
        return

    if not bot_can_moderate(interaction.guild, member):
        await interaction.response.send_message(
            "The bot's role must be higher than the target's role.",
            ephemeral=True
        )
        return

    try:
        await member.kick(reason=reason)
    except discord.HTTPException:
        await interaction.response.send_message(
            "Could not kick that member.",
            ephemeral=True
        )
        return

    await interaction.response.send_message(
        f"Kicked **{member}**. Reason: {reason}"
    )

    await send_modlog(
        interaction.guild,
        "Member Kicked",
        f"Member: {member}\nModerator: {interaction.user}\nReason: {reason}"
    )


@bot.tree.command(
    name="ban",
    description="Ban a server member."
)
@app_commands.checks.has_permissions(ban_members=True)
async def ban(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if not can_moderate(interaction.user, member):
        await interaction.response.send_message(
            "You cannot moderate that member.",
            ephemeral=True
        )
        return

    if not bot_can_moderate(interaction.guild, member):
        await interaction.response.send_message(
            "The bot's role must be higher than the target's role.",
            ephemeral=True
        )
        return

    try:
        await interaction.guild.ban(
            member,
            reason=reason,
            delete_message_seconds=0
        )
    except discord.HTTPException:
        await interaction.response.send_message(
            "Could not ban that member.",
            ephemeral=True
        )
        return

    await interaction.response.send_message(
        f"Banned **{member}**. Reason: {reason}"
    )

    await send_modlog(
        interaction.guild,
        "Member Banned",
        f"Member: {member}\nModerator: {interaction.user}\nReason: {reason}"
    )


@bot.tree.command(
    name="timeout",
    description="Timeout a server member."
)
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 40320],
    reason: str = "No reason provided"
):
    if not can_moderate(interaction.user, member):
        await interaction.response.send_message(
            "You cannot moderate that member.",
            ephemeral=True
        )
        return

    if not bot_can_moderate(interaction.guild, member):
        await interaction.response.send_message(
            "The bot's role must be higher than the target's role.",
            ephemeral=True
        )
        return

    try:
        await member.timeout(
            timedelta(minutes=minutes),
            reason=reason
        )
    except discord.HTTPException:
        await interaction.response.send_message(
            "Could not timeout that member.",
            ephemeral=True
        )
        return

    await interaction.response.send_message(
        f"Timed out **{member}** for {minutes} minutes."
    )

    await send_modlog(
        interaction.guild,
        "Member Timed Out",
        f"Member: {member}\nModerator: {interaction.user}\n"
        f"Duration: {minutes} minutes\nReason: {reason}"
    )


@bot.tree.command(
    name="untimeout",
    description="Remove a member's timeout."
)
@app_commands.checks.has_permissions(moderate_members=True)
async def untimeout(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not can_moderate(interaction.user, member):
        await interaction.response.send_message(
            "You cannot moderate that member.",
            ephemeral=True
        )
        return

    if not bot_can_moderate(interaction.guild, member):
        await interaction.response.send_message(
            "The bot's role must be higher than the target's role.",
            ephemeral=True
        )
        return

    try:
        await member.timeout(
            None,
            reason=f"Removed by {interaction.user}"
        )
    except discord.HTTPException:
        await interaction.response.send_message(
            "Could not remove that timeout.",
            ephemeral=True
        )
        return

    await interaction.response.send_message(
        f"Timeout removed for **{member}**."
    )


@bot.tree.command(
    name="purge",
    description="Delete recent messages."
)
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

    try:
        deleted = await interaction.channel.purge(
            limit=amount,
            reason=f"Purge by {interaction.user}"
        )
    except discord.HTTPException:
        await interaction.followup.send(
            "Could not delete those messages.",
            ephemeral=True
        )
        return

    await interaction.followup.send(
        f"Deleted {len(deleted)} messages.",
        ephemeral=True
    )


# =====================================================
# AUTOMOD AND ANTI-SPAM
# =====================================================

message_times = defaultdict(lambda: defaultdict(deque))
channel_message_times = defaultdict(deque)
spam_strikes = defaultdict(int)
spam_cooldowns = defaultdict(float)


async def warn_for_automod(message, reason):
    guild = message.guild
    member = message.author

    try:
        await message.delete()
    except discord.HTTPException:
        pass

    try:
        await message.channel.send(
            f"{member.mention}, your message was removed: **{reason}**.",
            delete_after=8
        )
    except discord.HTTPException:
        pass

    try:
        await member.send(
            f"Your message in **{guild.name}** was removed.\n"
            f"Reason: {reason}"
        )
    except discord.HTTPException:
        pass

    await send_modlog(
        guild,
        "AutoMod Action",
        f"Member: {member.mention}\n"
        f"Channel: {message.channel.mention}\n"
        f"Reason: {reason}"
    )


async def handle_spam(message, config):
    guild = message.guild
    member = message.author

    now = time.monotonic()

    user_times = message_times[guild.id][member.id]
    user_times.append(now)

    while user_times and now - user_times[0] > 8:
        user_times.popleft()

    channel_times = channel_message_times[
        (guild.id, message.channel.id)
    ]

    channel_times.append(now)

    while channel_times and now - channel_times[0] > 5:
        channel_times.popleft()

    user_spam = len(user_times) >= config.get("spam_limit", 6)
    channel_flood = len(channel_times) >= 20

    if not user_spam and not channel_flood:
        return False

    key = (guild.id, member.id)

    if now - spam_cooldowns[key] < 20:
        return True

    spam_cooldowns[key] = now
    spam_strikes[key] += 1

    try:
        await message.delete()
    except discord.HTTPException:
        pass

    reason = (
        "Repeated messages detected"
        if user_spam
        else "High message activity detected in this channel"
    )

    try:
        await message.channel.send(
            f"{member.mention}, please slow down. {reason}.",
            delete_after=8
        )
    except discord.HTTPException:
        pass

    try:
        await member.send(
            f"RSS League Security detected spam activity in "
            f"**{guild.name}**. Please slow down."
        )
    except discord.HTTPException:
        pass

    if config.get("slowmode_enabled", True):
        await temporary_slowmode(message.channel)

    if user_spam and spam_strikes[key] >= 2:
        if bot_can_moderate(guild, member):
            try:
                await member.timeout(
                    timedelta(minutes=5),
                    reason="Repeated spam detected by AutoMod"
                )
            except discord.HTTPException:
                pass

    await send_modlog(
        guild,
        "Anti-Spam Action",
        f"Member: {member.mention}\n"
        f"Channel: {message.channel.mention}\n"
        f"Reason: {reason}\n"
        f"Spam strikes: {spam_strikes[key]}"
    )

    return True


@bot.event
async def on_message(message):
    if message.guild is None or message.author.bot:
        return

    config = get_settings(message.guild.id)

    if not is_management(message.author):
        if config.get("automod", True):
            allowed_channels = {
                str(channel_id)
                for channel_id in config.get(
                    "allowed_link_channels", []
                )
            }

            blocked_link = (
                config.get("block_links", True)
                and str(message.channel.id) not in allowed_channels
                and bool(LINK_PATTERN.search(message.content or ""))
            )

            mentions_exceeded = (
                len(message.mentions)
                >= config.get("mention_limit", 5)
            )

            if blocked_link:
                await warn_for_automod(message, "Links are not allowed here")

            elif mentions_exceeded:
                await warn_for_automod(
                    message,
                    "Mention limit exceeded"
                )

        if (
            config.get("automod", True)
            and config.get("anti_spam", True)
        ):
            await handle_spam(message, config)

    await bot.process_commands(message)


# =====================================================
# ERROR HANDLING
# =====================================================

@bot.tree.error
async def command_error(interaction, error):
    if isinstance(error, app_commands.MissingPermissions):
        message = "You do not have permission to use this command."

    elif isinstance(error, app_commands.CommandOnCooldown):
        message = "Please wait before using this command again."

    else:
        log.error(
            "Slash command error",
            exc_info=(type(error), error, error.__traceback__)
        )
        message = "The command failed. Check the bot host logs."

    try:
        if interaction.response.is_done():
            await interaction.followup.send(
                message,
                ephemeral=True
            )
        else:
            await interaction.response.send_message(
                message,
                ephemeral=True
            )
    except discord.HTTPException:
        log.exception("Could not send command error response")


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return

    if isinstance(error, commands.MissingPermissions):
        await ctx.reply(
            "You do not have permission to use this command."
        )
        return

    log.error(
        "Prefix command error",
        exc_info=(type(error), error, error.__traceback__)
    )

    try:
        await ctx.reply(
            "That command failed. Check the bot host logs."
        )
    except discord.HTTPException:
        pass


# =====================================================
# START BOT
# =====================================================

log.info("Starting RSS League Security...")
log.info("Dashboard API port: %s", PORT)

bot.run(TOKEN, log_handler=None)
