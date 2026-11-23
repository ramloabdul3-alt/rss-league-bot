
import os
import re
import time
import random
import sqlite3
from collections import defaultdict, deque
from datetime import timedelta

import discord
from discord import app_commands
from discord.ext import commands, tasks

# ==========================================
# RSS LEAGUE BOT - MAIN CONFIGURATION
# ==========================================

TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = os.getenv("RSS_DB_PATH", "rss_league.sqlite3")
LOGO_URL = os.getenv("RSS_LOGO_URL", "")

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN environment variable is missing.")

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.messages = True
intents.message_content = True
intents.moderation = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents,
    help_command=None
)

# ==========================================
# DATABASE
# ==========================================

db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row

db.executescript("""
CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    moderator_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    guild_id INTEGER PRIMARY KEY,
    modlog_channel INTEGER,
    automod_enabled INTEGER DEFAULT 1,
    spam_limit INTEGER DEFAULT 6,
    mention_limit INTEGER DEFAULT 5,
    invite_filter INTEGER DEFAULT 1,
    punishment_minutes INTEGER DEFAULT 5
);
""")
db.commit()


def get_settings(guild_id):
    row = db.execute(
        "SELECT * FROM settings WHERE guild_id = ?",
        (guild_id,)
    ).fetchone()

    if row:
        return row

    db.execute(
        "INSERT OR IGNORE INTO settings (guild_id) VALUES (?)",
        (guild_id,)
    )
    db.commit()

    return db.execute(
        "SELECT * FROM settings WHERE guild_id = ?",
        (guild_id,)
    ).fetchone()


def update_setting(guild_id, setting, value):
    allowed = {
        "modlog_channel",
        "automod_enabled",
        "spam_limit",
        "mention_limit",
        "invite_filter",
        "punishment_minutes"
    }

    if setting not in allowed:
        raise ValueError("Invalid setting.")

    get_settings(guild_id)

    db.execute(
        f"UPDATE settings SET {setting} = ? WHERE guild_id = ?",
        (value, guild_id)
    )
    db.commit()


# ==========================================
# EMBEDS AND LOGGING
# ==========================================

BLUE = discord.Color.from_rgb(40, 120, 255)
GREEN = discord.Color.green()
RED = discord.Color.red()
ORANGE = discord.Color.orange()


def make_embed(title, description="", color=BLUE):
    embed = discord.Embed(
        title=title,
        description=description,
        color=color,
        timestamp=discord.utils.utcnow()
    )

    if LOGO_URL:
        embed.set_thumbnail(url=LOGO_URL)

    embed.set_footer(text="RSS League Security")

    return embed


async def send_log(guild, title, description, color=BLUE):
    if guild is None:
        return

    settings = get_settings(guild.id)
    channel_id = settings["modlog_channel"]

    if not channel_id:
        return

    channel = guild.get_channel(channel_id)

    if channel is None:
        return

    try:
        await channel.send(
            embed=make_embed(title, description, color)
        )
    except discord.HTTPException:
        pass


async def respond(interaction, message=None, embed=None):
    if interaction.response.is_done():
        await interaction.followup.send(
            content=message,
            embed=embed,
            ephemeral=True
        )
    else:
        await interaction.response.send_message(
            content=message,
            embed=embed,
            ephemeral=True
        )


def moderator_check(interaction):
    return (
        interaction.guild is not None
        and interaction.user.guild_permissions.manage_messages
    )


# ==========================================
# ONLINE PRESENCE
# ==========================================

presence_messages = [
    "RSS League | Protecting the server",
    "RSS League | Advanced AutoMod",
    "RSS League | Keeping members safe",
    "RSS League | Watching over the server"
]


@tasks.loop(minutes=2)
async def rotate_presence():
    if not bot.is_ready():
        return

    activity = discord.Activity(
        type=discord.ActivityType.watching,
        name=random.choice(presence_messages)
    )

    await bot.change_presence(
        status=discord.Status.online,
        activity=activity
    )


@rotate_presence.before_loop
async def before_presence():
    await bot.wait_until_ready()


# ==========================================
# AUTOMOD TRACKING
# ==========================================

recent_messages = defaultdict(lambda: deque(maxlen=15))
recent_content = defaultdict(lambda: deque(maxlen=10))

INVITE_PATTERN = re.compile(
    r"(discord\.gg/|discord(?:app)?\.com/invite/)",
    re.IGNORECASE
)


async def automod_timeout(member, minutes, reason):
    try:
        await member.timeout(
            timedelta(minutes=minutes),
            reason=reason
        )
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


async def automod_action(message, reason):
    guild = message.guild
    member = message.author

    if member.guild_permissions.administrator:
        return

    if member.guild_permissions.manage_messages:
        return

    settings = get_settings(guild.id)

    try:
        await message.delete()
    except discord.HTTPException:
        pass

    minutes = settings["punishment_minutes"]

    success = await automod_timeout(
        member,
        minutes,
        f"AutoMod: {reason}"
    )

    await send_log(
        guild,
        "AutoMod action",
        (
            f"**Member:** {member.mention}\n"
            f"**Reason:** {reason}\n"
            f"**Timeout:** {minutes} minutes\n"
            f"**Timeout successful:** {success}"
        ),
        ORANGE
    )


@bot.event
async def on_message(message):
    if message.author.bot or message.guild is None:
        return

    settings = get_settings(message.guild.id)

    if not settings["automod_enabled"]:
        return

    member = message.author

    if (
        member.guild_permissions.administrator
        or member.guild_permissions.manage_messages
    ):
        return

    now = time.time()
    key = (message.guild.id, member.id)

    # Anti-mass-mention
    mentions = len(message.mentions) + len(message.role_mentions)

    if mentions >= settings["mention_limit"]:
        await automod_action(
            message,
            f"Mass mentioning ({mentions} mentions)"
        )
        return

    # Anti-invite
    if (
        settings["invite_filter"]
        and INVITE_PATTERN.search(message.content)
    ):
        await automod_action(
            message,
            "Unapproved Discord invite link"
        )
        return

    # Anti-spam
    recent_messages[key].append(now)

    if len(recent_messages[key]) >= settings["spam_limit"]:
        messages = list(recent_messages[key])

        if messages[-1] - messages[0] <= 7:
            recent_messages[key].clear()

            await automod_action(
                message,
                "Sending too many messages too quickly"
            )
            return

    # Repeated-message detection
    content = message.content.strip().lower()

    if content:
        recent_content[key].append((content, now))

        repeated = [
            item for item, timestamp in recent_content[key]
            if item == content and now - timestamp <= 15
        ]

        if len(repeated) >= 4:
            recent_content[key].clear()

            await automod_action(
                message,
                "Repeated message spam"
            )
            return

    await bot.process_commands(message)


# ==========================================
# MEMBER EVENTS
# ==========================================

@bot.event
async def on_member_join(member):
    await send_log(
        member.guild,
        "Member joined",
        f"{member.mention} joined the server.",
        GREEN
    )


@bot.event
async def on_member_remove(member):
    await send_log(
        member.guild,
        "Member left",
        f"**{member}** left the server.",
        ORANGE
    )


@bot.event
async def on_member_ban(guild, user):
    await send_log(
        guild,
        "Member banned",
        f"**{user}** was banned.",
        RED
    )


# ==========================================
# MODERATION COMMANDS
# ==========================================

@bot.tree.command(name="warn", description="Warn a member")
@app_commands.default_permissions(manage_messages=True)
@app_commands.describe(member="Member to warn", reason="Reason for warning")
async def warn(interaction: discord.Interaction,
               member: discord.Member,
               reason: str):

    if not moderator_check(interaction):
        return await respond(interaction, "You need Manage Messages permission.")

    if member.id == interaction.user.id:
        return await respond(interaction, "You cannot warn yourself.")

    db.execute(
        """INSERT INTO warnings
        (guild_id, user_id, moderator_id, reason, created_at)
        VALUES (?, ?, ?, ?, ?)""",
        (
            interaction.guild.id,
            member.id,
            interaction.user.id,
            reason,
            int(time.time())
        )
    )
    db.commit()

    embed = make_embed(
        "Member warned",
        f"**Member:** {member.mention}\n"
        f"**Moderator:** {interaction.user.mention}\n"
        f"**Reason:** {reason}",
        ORANGE
    )

    await respond(interaction, embed=embed)

    await send_log(
        interaction.guild,
        "Warning issued",
        f"{member.mention} was warned.\nReason: {reason}",
        ORANGE
    )

    try:
        await member.send(
            embed=make_embed(
                "You received a warning",
                f"Server: {interaction.guild.name}\nReason: {reason}",
                ORANGE
            )
        )
    except discord.HTTPException:
        pass


@bot.tree.command(name="warnings", description="View a member's warnings")
@app_commands.default_permissions(manage_messages=True)
async def warnings(interaction: discord.Interaction,
                   member: discord.Member):

    if not moderator_check(interaction):
        return await respond(interaction, "You need Manage Messages permission.")

    rows = db.execute(
        """SELECT * FROM warnings
        WHERE guild_id = ? AND user_id = ?
        ORDER BY id DESC LIMIT 10""",
        (interaction.guild.id, member.id)
    ).fetchall()

    if not rows:
        return await respond(
            interaction,
            f"{member.mention} has no recorded warnings."
        )

    lines = []

    for row in rows:
        lines.append(
            f"**#{row['id']}** — {row['reason']}\n"
            f"<t:{row['created_at']}:R>"
        )

    embed = make_embed(
        f"Warnings for {member}",
        "\n\n".join(lines),
        ORANGE
    )

    await respond(interaction, embed=embed)


@bot.tree.command(name="clearwarnings", description="Clear a member's warnings")
@app_commands.default_permissions(administrator=True)
async def clearwarnings(interaction: discord.Interaction,
                        member: discord.Member):

    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    db.execute(
        "DELETE FROM warnings WHERE guild_id = ? AND user_id = ?",
        (interaction.guild.id, member.id)
    )
    db.commit()

    await respond(
        interaction,
        f"Cleared all warnings for {member.mention}."
    )

    await send_log(
        interaction.guild,
        "Warnings cleared",
        f"{member.mention}'s warnings were cleared by {interaction.user.mention}.",
        GREEN
    )


@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.default_permissions(moderate_members=True)
@app_commands.describe(minutes="Timeout duration in minutes", reason="Reason")
async def timeout(interaction: discord.Interaction,
                  member: discord.Member,
                  minutes: app_commands.Range[int, 1, 40320],
                  reason: str):

    if not interaction.user.guild_permissions.moderate_members:
        return await respond(interaction, "You need Moderate Members permission.")

    if member.top_role >= interaction.user.top_role:
        return await respond(interaction, "That member has an equal or higher role.")

    try:
        await member.timeout(
            timedelta(minutes=minutes),
            reason=reason
        )
    except discord.Forbidden:
        return await respond(interaction, "I cannot timeout that member. Check my role.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the timeout.")

    await respond(
        interaction,
        f"Timed out {member.mention} for {minutes} minutes."
    )

    await send_log(
        interaction.guild,
        "Member timed out",
        f"{member.mention}\nModerator: {interaction.user.mention}\n"
        f"Duration: {minutes} minutes\nReason: {reason}",
        ORANGE
    )


@bot.tree.command(name="untimeout", description="Remove a member's timeout")
@app_commands.default_permissions(moderate_members=True)
async def untimeout(interaction: discord.Interaction,
                    member: discord.Member,
                    reason: str = "Timeout removed by moderator"):

    if not interaction.user.guild_permissions.moderate_members:
        return await respond(interaction, "You need Moderate Members permission.")

    try:
        await member.timeout(None, reason=reason)
    except discord.Forbidden:
        return await respond(interaction, "I cannot remove this timeout.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the request.")

    await respond(interaction, f"Removed timeout from {member.mention}.")

    await send_log(
        interaction.guild,
        "Timeout removed",
        f"{member.mention}\nModerator: {interaction.user.mention}\nReason: {reason}",
        GREEN
    )


@bot.tree.command(name="kick", description="Kick a member")
@app_commands.default_permissions(kick_members=True)
async def kick(interaction: discord.Interaction,
               member: discord.Member,
               reason: str):

    if not interaction.user.guild_permissions.kick_members:
        return await respond(interaction, "You need Kick Members permission.")

    if member.top_role >= interaction.user.top_role:
        return await respond(interaction, "That member has an equal or higher role.")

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
        f"**{member}**\nModerator: {interaction.user.mention}\nReason: {reason}",
        RED
    )


@bot.tree.command(name="ban", description="Ban a member")
@app_commands.default_permissions(ban_members=True)
async def ban(interaction: discord.Interaction,
              member: discord.Member,
              reason: str):

    if not interaction.user.guild_permissions.ban_members:
        return await respond(interaction, "You need Ban Members permission.")

    if member.top_role >= interaction.user.top_role:
        return await respond(interaction, "That member has an equal or higher role.")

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
        f"**{member}**\nModerator: {interaction.user.mention}\nReason: {reason}",
        RED
    )


@bot.tree.command(name="unban", description="Unban a user by ID")
@app_commands.default_permissions(ban_members=True)
async def unban(interaction: discord.Interaction,
                user_id: str,
                reason: str = "Unbanned by moderator"):

    if not interaction.user.guild_permissions.ban_members:
        return await respond(interaction, "You need Ban Members permission.")

    try:
        target = await bot.fetch_user(int(user_id))
        await interaction.guild.unban(target, reason=reason)
    except ValueError:
        return await respond(interaction, "Enter a valid numeric user ID.")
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
