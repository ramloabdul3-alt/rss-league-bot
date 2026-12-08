import os
import re
import json
import time
import asyncio
import logging
from pathlib import Path
from collections import defaultdict, deque
from datetime import timedelta

import discord
from discord.ext import commands
from aiohttp import web
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
API_SECRET = os.getenv("RSS-8vK3mQ2xP7nL4wZ9rT6yH1cF5dJ0sB")
PORT = int(os.getenv("PORT", os.getenv("SERVER_PORT", "8080")))

if not TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN.")
if not API_SECRET:
    raise RuntimeError("a91f7c2e8b4d6a0f3c9e1b5d7a2f8c4e6d0b9a3f1e7c5d2a8b4f6c0e9a1d7b3.")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("rss-league-security")

SETTINGS_FILE = Path("guild_settings.json")

DEFAULT_SETTINGS = {
    "prefix": "!",
    "automod": True,
    "block_links": True,
    "allowed_link_channels": [],
    "allowed_swear_roles": [],
    "modlog_channel": None,
    "spam_limit": 6,
    "mention_limit": 5,
    "bad_words": [],
}

settings = {}
warning_times = defaultdict(list)
message_times = defaultdict(lambda: deque(maxlen=30))
settings_lock = asyncio.Lock()

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)


def load_settings():
    global settings
    try:
        if SETTINGS_FILE.exists():
            loaded = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            settings = loaded if isinstance(loaded, dict) else {}
        else:
            settings = {}
    except (OSError, json.JSONDecodeError):
        log.exception("Could not load guild settings.")
        settings = {}


def get_settings(guild_id):
    key = str(guild_id)
    if key not in settings:
        settings[key] = DEFAULT_SETTINGS.copy()
    else:
        for name, default in DEFAULT_SETTINGS.items():
            settings[key].setdefault(name, default)
    return settings[key]


async def save_settings():
    async with settings_lock:
        temp_file = SETTINGS_FILE.with_suffix(".tmp")
        temp_file.write_text(
            json.dumps(settings, indent=2),
            encoding="utf-8",
        )
        temp_file.replace(SETTINGS_FILE)


def is_management(member):
    if not isinstance(member, discord.Member):
        return False

    allowed_roles = {
        "owner",
        "owners",
        "co-owner",
        "head management",
    }
    return any(role.name.casefold() in allowed_roles for role in member.roles)


def has_named_role(member, role_names):
    names = {str(name).casefold() for name in role_names}
    return any(role.name.casefold() in names for role in member.roles)


async def send_modlog(guild, message):
    if guild is None:
        return

    channel_id = get_settings(guild.id).get("modlog_channel")
    if not channel_id:
        return

    channel = guild.get_channel(int(channel_id))
    if channel is None:
        try:
            channel = await guild.fetch_channel(int(channel_id))
        except (discord.HTTPException, discord.Forbidden, ValueError):
            return

    embed = discord.Embed(
        description=message[:4000],
        color=discord.Color.orange(),
        timestamp=discord.utils.utcnow(),
    )

    try:
        await channel.send(embed=embed)
    except (discord.HTTPException, discord.Forbidden):
        log.warning("Could not send mod log in guild %s", guild.id)


async def warn_member(member, reason, moderator="AutoMod"):
    key = (member.guild.id, member.id)
    now = time.time()

    warning_times[key] = [
        stamp for stamp in warning_times[key]
        if now - stamp < 30 * 24 * 60 * 60
    ]
    warning_times[key].append(now)

    count = len(warning_times[key])

    await send_modlog(
        member.guild,
        f"⚠️ Warning {count}: {member.mention}\n"
        f"Reason: {reason}\nModerator: {moderator}",
    )

    if count == 2:
        try:
            await member.timeout(
                timedelta(hours=24),
                reason="Reached two warnings",
            )
            await send_modlog(
                member.guild,
                f"🔇 {member.mention} timed out for 24 hours after two warnings.",
            )
        except (discord.Forbidden, discord.HTTPException):
            await send_modlog(
                member.guild,
                f"Could not timeout {member.mention}; check bot permissions and role order.",
            )

    elif count >= 3:
        try:
            await member.ban(reason="Reached three warnings")
            await send_modlog(
                member.guild,
                f"🔨 {member} was banned after reaching three warnings.",
            )
        except (discord.Forbidden, discord.HTTPException):
            await send_modlog(
                member.guild,
                f"Could not ban {member}; check bot permissions and role order.",
            )


LINK_PATTERN = re.compile(
    r"(https?://|www\.|discord\.gg/|discord(?:app)?\.com/invite/)",
    re.IGNORECASE,
)


def normalize_text(text):
    return re.sub(r"[^a-z0-9]", "", text.casefold())


def contains_bad_word(text, bad_words):
    normalized = normalize_text(text)
    return any(
        normalize_text(word) in normalized
        for word in bad_words
        if normalize_text(word)
    )


@bot.event
async def on_ready():
    log.info("Logged in as %s (%s)", bot.user, bot.user.id)


@bot.event
async def on_message(message):
    if message.author.bot or message.guild is None:
        await bot.process_commands(message)
        return

    member = message.author
    config = get_settings(message.guild.id)

    if is_management(member):
        await bot.process_commands(message)
        return

    if config.get("automod", True):
        reason = None

        allowed_channels = {
            int(channel_id)
            for channel_id in config.get("allowed_link_channels", [])
        }

        if (
            config.get("block_links", True)
            and message.channel.id not in allowed_channels
            and LINK_PATTERN.search(message.content)
        ):
            reason = "Link posting is blocked in this channel."

        if (
            reason is None
            and not has_named_role(member, config.get("allowed_swear_roles", []))
            and contains_bad_word(message.content, config.get("bad_words", []))
        ):
            reason = "Prohibited language."

        bucket = message_times[(message.guild.id, member.id)]
        now = time.time()
        bucket.append(now)

        while bucket and now - bucket[0] > 10:
            bucket.popleft()

        if reason is None and len(bucket) >= int(config.get("spam_limit", 6)):
            reason = "Spam."

        if (
            reason is None
            and len(message.mentions) >= int(config.get("mention_limit", 5))
        ):
            reason = "Excessive mentions."

        if reason:
            try:
                await message.delete()
            except (discord.Forbidden, discord.HTTPException):
                pass

            await warn_member(member, reason)

    await bot.process_commands(message)


# -------------------- Commands --------------------

@bot.command(name="help")
async def help_command(ctx):
    embed = discord.Embed(
        title="RSS League Security",
        description=(
            "`!warn @member reason`\n"
            "`!warnings @member`\n"
            "`!clearwarnings @member`\n"
            "`!kick @member reason`\n"
            "`!ban @member reason`\n"
            "`!timeout @member minutes reason`\n"
            "`!untimeout @member`\n"
            "`!purge amount`\n"
            "`!automod on/off`"
        ),
        color=discord.Color.blurple(),
    )
    await ctx.send(embed=embed)


@bot.command(name="warn")
@commands.has_permissions(moderate_members=True)
async def warn_command(ctx, member: discord.Member, *, reason="No reason provided"):
    await warn_member(member, reason, str(ctx.author))
    await ctx.send(f"Warned {member.mention}.", delete_after=8)


@bot.command(name="warnings")
@commands.has_permissions(moderate_members=True)
async def warnings_command(ctx, member: discord.Member):
    key = (ctx.guild.id, member.id)
    now = time.time()

    warning_times[key] = [
        stamp for stamp in warning_times[key]
        if now - stamp < 30 * 24 * 60 * 60
    ]

    await ctx.send(f"{member.mention} has {len(warning_times[key])} warning(s).")


@bot.command(name="clearwarnings")
@commands.has_permissions(moderate_members=True)
async def clearwarnings_command(ctx, member: discord.Member):
    warning_times[(ctx.guild.id, member.id)].clear()
    await ctx.send(f"Cleared warnings for {member.mention}.")


@bot.command(name="kick")
@commands.has_permissions(kick_members=True)
async def kick_command(ctx, member: discord.Member, *, reason="No reason provided"):
    await member.kick(reason=reason)
    await ctx.send(f"Kicked {member.mention}.")
    await send_modlog(ctx.guild, f"👢 {member} was kicked by {ctx.author}. Reason: {reason}")


@bot.command(name="ban")
@commands.has_permissions(ban_members=True)
async def ban_command(ctx, member: discord.Member, *, reason="No reason provided"):
    await member.ban(reason=reason)
    await ctx.send(f"Banned {member.mention}.")
    await send_modlog(ctx.guild, f"🔨 {member} was banned by {ctx.author}. Reason: {reason}")


@bot.command(name="timeout")
@commands.has_permissions(moderate_members=True)
async def timeout_command(
    ctx,
    member: discord.Member,
    minutes: int,
    *,
    reason="No reason provided",
):
    if not 1 <= minutes <= 40320:
        await ctx.send("Duration must be from 1 minute to 28 days.")
        return

    await member.timeout(timedelta(minutes=minutes), reason=reason)
    await ctx.send(f"Timed out {member.mention} for {minutes} minute(s).")
    await send_modlog(
        ctx.guild,
        f"🔇 {member} timed out by {ctx.author} for {minutes} minute(s). Reason: {reason}",
    )


@bot.command(name="untimeout")
@commands.has_permissions(moderate_members=True)
async def untimeout_command(ctx, member: discord.Member):
    await member.timeout(None)
    await ctx.send(f"Removed timeout from {member.mention}.")


@bot.command(name="purge")
@commands.has_permissions(manage_messages=True)
async def purge_command(ctx, amount: int):
    if not 1 <= amount <= 100:
        await ctx.send("Choose an amount from 1 to 100.")
        return

    deleted = await ctx.channel.purge(limit=amount + 1)
    await ctx.send(f"Deleted {max(0, len(deleted) - 1)} message(s).", delete_after=5)


@bot.command(name="automod")
@commands.has_permissions(manage_guild=True)
async def automod_command(ctx, mode: str):
    mode = mode.casefold()

    if mode not in {"on", "off"}:
        await ctx.send("Use `!automod on` or `!automod off`.")
        return

    get_settings(ctx.guild.id)["automod"] = mode == "on"
    await save_settings()
    await ctx.send(f"AutoMod is now **{mode}**.")


# -------------------- Dashboard API --------------------

def valid_api_secret(request):
    supplied = (
        request.headers.get("X-Dashboard-API-Secret")
        or request.headers.get("X-API-Secret")
        or request.headers.get("Authorization", "").removeprefix("Bearer ")
    )
    return bool(supplied) and supplied == API_SECRET


def api_json(data, status=200):
    return web.json_response(data, status=status)


@web.middleware
async def api_middleware(request, handler):
    if request.method == "OPTIONS":
        response = web.Response(status=204)
    elif not valid_api_secret(request):
        response = api_json({"error": "Unauthorized"}, 401)
    else:
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            response = api_json({"error": exc.reason}, exc.status)
        except Exception:
            log.exception("Dashboard API request failed")
            response = api_json({"error": "Internal server error"}, 500)

    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = (
        "Content-Type, X-Dashboard-API-Secret, X-API-Secret, Authorization"
    )
    response.headers["Access-Control-Allow-Methods"] = "GET, PATCH, OPTIONS"
    return response


async def api_health(request):
    return api_json({"ok": True, "bot_ready": bot.is_ready()})


async def api_guilds(request):
    return api_json({
        "guilds": [
            {
                "id": str(guild.id),
                "name": guild.name,
                "icon": guild.icon.url if guild.icon else None,
                "member_count": guild.member_count,
            }
            for guild in bot.guilds
        ]
    })


async def api_get_guild(request):
    guild_id = int(request.match_info["guild_id"])
    guild = bot.get_guild(guild_id)

    if guild is None:
        return api_json({"error": "Guild not found"}, 404)

    return api_json({
        "id": str(guild.id),
        "name": guild.name,
        "settings": get_settings(guild_id),
    })


async def api_update_settings(request):
    guild_id = int(request.match_info["guild_id"])

    if bot.get_guild(guild_id) is None:
        return api_json({"error": "Guild not found"}, 404)

    try:
        data = await request.json()
    except (json.JSONDecodeError, ValueError):
        return api_json({"error": "Invalid JSON"}, 400)

    if not isinstance(data, dict):
        return api_json({"error": "JSON body must be an object"}, 400)

    editable = {
        "prefix",
        "automod",
        "block_links",
        "allowed_link_channels",
        "allowed_swear_roles",
        "modlog_channel",
        "spam_limit",
        "mention_limit",
        "bad_words",
    }

    config = get_settings(guild_id)

    for key, value in data.items():
        if key not in editable:
            continue

        if key in {"automod", "block_links"} and not isinstance(value, bool):
            return api_json({"error": f"{key} must be true or false"}, 400)

        if key in {"spam_limit", "mention_limit"}:
            try:
                value = int(value)
            except (TypeError, ValueError):
                return api_json({"error": f"{key} must be an integer"}, 400)

            if not 1 <= value <= 50:
                return api_json({"error": f"{key} must be between 1 and 50"}, 400)

        if key in {"allowed_link_channels", "allowed_swear_roles", "bad_words"}:
            if not isinstance(value, list):
                return api_json({"error": f"{key} must be a list"}, 400)
            value = [str(item) for item in value]

        if key == "modlog_channel" and value is not None:
            value = str(value)

        if key == "prefix":
            if not isinstance(value, str) or not 1 <= len(value) <= 5:
                return api_json({"error": "prefix must be 1–5 characters"}, 400)

        config[key] = value

    await save_settings()
    return api_json({"ok": True, "settings": config})


async def start_api():
    app = web.Application(middlewares=[api_middleware])
    app.router.add_get("/api/health", api_health)
    app.router.add_get("/api/guilds", api_guilds)
    app.router.add_get("/api/guilds/{guild_id}", api_get_guild)
    app.router.add_patch("/api/guilds/{guild_id}/settings", api_update_settings)

    runner = web.AppRunner(app)
    await runner.setup()

    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    log.info("Dashboard API listening on 0.0.0.0:%s", PORT)


async def setup_hook():
    load_settings()
    await start_api()


bot.setup_hook = setup_hook


if __name__ == "__main__":
    bot.run(TOKEN)
