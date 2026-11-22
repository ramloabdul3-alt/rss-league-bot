
import os
import re
import io
import math
import time
import struct
import zlib
import sqlite3
import discord

from datetime import datetime, timedelta, timezone
from collections import defaultdict, deque
from discord import app_commands
from discord.ext import commands


# =========================================================
# RSS LEAGUE SECURITY
# Made by Data
# =========================================================

TOKEN = os.getenv("DISCORD_TOKEN")
DATABASE = "rss_security.db"

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing from the hosting environment.")

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.moderation = True

# =========================================================
# DATABASE
# =========================================================

db = sqlite3.connect(DATABASE)
db.execute("""
CREATE TABLE IF NOT EXISTS settings (
    guild_id INTEGER PRIMARY KEY,
    log_channel INTEGER,
    welcome_channel INTEGER,
    verified_role INTEGER,
    automod INTEGER DEFAULT 1
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS automod_strikes (
    guild_id INTEGER,
    user_id INTEGER,
    strikes INTEGER DEFAULT 0,
    PRIMARY KEY (guild_id, user_id)
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS warning_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    user_id INTEGER,
    moderator_id INTEGER,
    reason TEXT,
    created_at TEXT
)
""")
db.commit()


def get_settings(guild_id):
    row = db.execute(
        "SELECT log_channel, welcome_channel, verified_role, automod "
        "FROM settings WHERE guild_id=?",
        (guild_id,)
    ).fetchone()

    if not row:
        db.execute(
            "INSERT OR IGNORE INTO settings (guild_id) VALUES (?)",
            (guild_id,)
        )
        db.commit()
        return {
            "log": None,
            "welcome": None,
            "role": None,
            "automod": 1
        }

    return {
        "log": row[0],
        "welcome": row[1],
        "role": row[2],
        "automod": row[3]
    }


def update_setting(guild_id, column, value):
    allowed = {
        "log_channel",
        "welcome_channel",
        "verified_role",
        "automod"
    }

    if column not in allowed:
        return

    db.execute(
        f"INSERT OR IGNORE INTO settings (guild_id) VALUES (?)",
        (guild_id,)
    )
    db.execute(
        f"UPDATE settings SET {column}=? WHERE guild_id=?",
        (value, guild_id)
    )
    db.commit()


# =========================================================
# GREEN RSS LOGO - GENERATED INSIDE THIS FILE
# No separate image upload required.
# =========================================================

def make_logo():
    width = 512
    height = 512
    pixels = bytearray()

    for y in range(height):
        pixels.append(0)  # PNG filter type
        for x in range(width):
            dx = x - width / 2
            dy = y - height / 2
            radius = math.sqrt(dx * dx + dy * dy)
            angle = math.degrees(math.atan2(dy, dx))

            left_arc = 110 <= angle <= 250
            right_arc = -70 <= angle <= 70

            if 185 <= radius <= 225 and (left_arc or right_arc):
                pixels.extend((0, 195, 25))
            else:
                pixels.extend((0, 0, 0))

    def chunk(kind, data):
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
        )

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(
        b"IHDR",
        struct.pack(">2I5B", width, height, 8, 2, 0, 0, 0)
    )
    png += chunk(b"IDAT", zlib.compress(bytes(pixels), 9))
    png += chunk(b"IEND", b"")
    return png


LOGO_PNG = make_logo()


def make_embed(title, description="", color=0x00C319):
    embed = discord.Embed(
        title=title,
        description=description,
        color=color,
        timestamp=datetime.now(timezone.utc)
    )
    embed.set_thumbnail(url="attachment://rss_logo.png")
    embed.set_footer(text="RSS League Security • Made by Data")
    return embed


async def send_branded(destination, embed):
    file = discord.File(
        io.BytesIO(LOGO_PNG),
        filename="rss_logo.png"
    )
    await destination.send(embed=embed, file=file)


async def send_log(guild, embed):
    settings = get_settings(guild.id)
    channel_id = settings["log"]

    if not channel_id:
        return

    channel = guild.get_channel(channel_id)
    if channel:
        try:
            await send_branded(channel, embed)
        except discord.HTTPException:
            pass


# =========================================================
# AUTOMOD FILTERS
# =========================================================

BAD_WORDS = {
    "fuck", "shit", "bitch", "asshole",
    "bastard", "dick", "pussy", "cunt"
}

URL_PATTERN = re.compile(
    r"(?i)(https?://|www\.|discord\.gg/|discord\.com/invite/)"
    r"|(?:[a-z0-9-]+\.)+(?:com|net|org|gg|io|co|me|tv|ly|"
    r"app|dev|info|site|xyz|ke|uk|us|edu|gov)\b"
)


def compact_text(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def contains_bad_word(text):
    compact = compact_text(text)

    for word in BAD_WORDS:
        if word in compact:
            return True

    return False


def contains_link(text):
    compact = re.sub(r"\s+", "", text.lower())

    if URL_PATTERN.search(text):
        return True

    if "discordgg" in compact or "discordcominvite" in compact:
        return True

    return False


# =========================================================
# BOT AND PERSISTENT BUTTONS
# =========================================================

class RSSBot(commands.Bot):
    async def setup_hook(self):
        self.add_view(VerifyView())
        self.add_view(TicketPanelView())
        self.add_view(TicketCloseView())

        try:
            synced = await self.tree.sync()
            print(f"Synced {len(synced)} slash commands.")
        except Exception as error:
            print(f"Command sync error: {error}")


bot = RSSBot(
    command_prefix="!",
    intents=intents,
    help_command=None
)


# =========================================================
# VERIFICATION BUTTON
# =========================================================

class VerifyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Verify Me",
        style=discord.ButtonStyle.success,
        emoji="🛡️",
        custom_id="rss_verify_button"
    )
    async def verify(self, interaction, button):
        if not interaction.guild:
            return await interaction.response.send_message(
                "This button only works inside a server.",
                ephemeral=True
            )

        settings = get_settings(interaction.guild.id)
        role_id = settings["role"]

        if not role_id:
            return await interaction.response.send_message(
                "Verification has not been configured. Ask a moderator.",
                ephemeral=True
            )

        role = interaction.guild.get_role(role_id)

        if not role:
            return await interaction.response.send_message(
                "The verification role no longer exists.",
                ephemeral=True
            )

        member = interaction.user

        if role in member.roles:
            return await interaction.response.send_message(
                "You are already verified.",
                ephemeral=True
            )

        try:
            await member.add_roles(role, reason="Button verification")
            await interaction.response.send_message(
                "You have been verified successfully.",
                ephemeral=True
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                "I cannot give you the verification role. Check my role position and permissions.",
                ephemeral=True
            )


# =========================================================
# TICKET BUTTONS
# =========================================================

class TicketCloseView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Close Ticket",
        style=discord.ButtonStyle.danger,
        emoji="🔒",
        custom_id="rss_close_ticket"
    )
    async def close_ticket(self, interaction, button):
        if not interaction.channel:
            return

        await interaction.response.send_message(
            "This ticket will be closed in a moment."
        )
        await interaction.channel.delete(
            reason=f"Ticket closed by {interaction.user}"
        )


class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Create Ticket",
        style=discord.ButtonStyle.primary,
        emoji="🎫",
        custom_id="rss_create_ticket"
    )
    async def create_ticket(self, interaction, button):
        guild = interaction.guild

        if not guild:
            return await interaction.response.send_message(
                "This button only works inside a server.",
                ephemeral=True
            )

        existing = discord.utils.get(
            guild.text_channels,
            name=f"ticket-{interaction.user.id}"
        )

        if existing:
            return await interaction.response.send_message(
                f"You already have a ticket: {existing.mention}",
                ephemeral=True
            )

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(
                view_channel=False
            ),
            interaction.user: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True
            ),
            guild.me: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                manage_channels=True
            )
        }

        try:
            channel = await guild.create_text_channel(
                name=f"ticket-{interaction.user.id}",
                overwrites=overwrites,
                reason="Support ticket created"
            )

            embed = make_embed(
                "Support Ticket",
                f"Welcome {interaction.user.mention}.\n"
                "Please explain what you need help with."
            )

            await send_branded(channel, embed)
            await channel.send(view=TicketCloseView())

            await interaction.response.send_message(
                f"Your ticket has been created: {channel.mention}",
                ephemeral=True
            )

        except discord.Forbidden:
            await interaction.response.send_message(
                "I need Manage Channels permission to create tickets.",
                ephemeral=True
            )


# =========================================================
# MODERATION PUNISHMENT LADDER
# =========================================================

async def automod_punish(message, reason):
    guild = message.guild
    member = message.author

    if member.bot or member.guild_permissions.administrator:
        return

    row = db.execute(
        "SELECT strikes FROM automod_strikes "
        "WHERE guild_id=? AND user_id=?",
        (guild.id, member.id)
    ).fetchone()

    strikes = (row[0] if row else 0) + 1

    db.execute(
        "INSERT INTO automod_strikes (guild_id, user_id, strikes) "
        "VALUES (?, ?, ?) "
        "ON CONFLICT(guild_id, user_id) "
        "DO UPDATE SET strikes=excluded.strikes",
        (guild.id, member.id, strikes)
    )
    db.commit()

    try:
        await message.delete()
    except discord.HTTPException:
        pass

    if strikes == 1:
        punishment = "Warning 1/2"
        color = 0xF1C40F
        description = (
            f"{member.mention} received their first warning.\n"
            f"**Reason:** {reason}\n"
            "**Next offence:** 24-hour timeout."
        )

    elif strikes == 2:
        punishment = "24-hour timeout"
        color = 0xE67E22
        try:
            await member.timeout(
                timedelta(hours=24),
                reason=f"AutoMod: {reason}"
            )
            description = (
                f"{member.mention} has received a **24-hour timeout**.\n"
                f"**Reason:** {reason}\n"
                "**Next offence after the timeout:** Ban."
            )
        except discord.Forbidden:
            description = (
                f"{member.mention} triggered the timeout punishment, "
                "but I do not have permission to timeout this member."
            )

    else:
        punishment = "Ban"
        color = 0xE74C3C
        try:
            await member.ban(reason=f"AutoMod: {reason}")
            description = (
                f"{member.mention} was banned after repeated AutoMod offences.\n"
                f"**Reason:** {reason}"
            )
        except discord.Forbidden:
            description = (
                f"{member.mention} reached the ban stage, but I do not "
                "have permission to ban this member."
            )

    embed = make_embed(
        f"AutoMod • {punishment}",
        description,
        color
    )
    embed.add_field(
        name="Offence count",
        value=strikes,
        inline=True
    )
    embed.add_field(
        name="Member",
        value=f"{member} (`{member.id}`)",
        inline=True
    )

    await send_log(guild, embed)


# =========================================================
# MESSAGE MONITORING
# =========================================================

recent_messages = defaultdict(lambda: deque(maxlen=6))


@bot.event
async def on_message(message):
    if message.guild and not message.author.bot:
        settings = get_settings(message.guild.id)

        if settings["automod"]:
            reason = None

            if contains_bad_word(message.content):
                reason = "Inappropriate language"

            elif contains_link(message.content):
                reason = "Unapproved link"

            elif len(message.mentions) >= 5:
                reason = "Mention spam"

            else:
                key = (message.guild.id, message.author.id)
                now = time.time()
                recent_messages[key].append(
                    (message.content, now)
                )

                recent = list(recent_messages[key])

                if len(recent) >= 5:
                    last_five = recent[-5:]
                    same_message = all(
                        item[0].lower() == last_five[0][0].lower()
                        for item in last_five
                    )
                    within_time = (
                        last_five[-1][1] - last_five[0][1] <= 10
                    )

                    if same_message and within_time:
                        reason = "Repeated-message spam"

                if not reason:
                    recent_timestamps = [
                        item[1] for item in recent
                        if now - item[1] <= 6
                    ]
                    if len(recent_timestamps) >= 6:
                        reason = "Rapid-message spam"

            if reason:
                await automod_punish(message, reason)

    await bot.process_commands(message)


# =========================================================
# MEMBER JOIN SECURITY MONITOR
# =========================================================

join_times = defaultdict(lambda: deque(maxlen=20))


@bot.event
async def on_member_join(member):
    guild = member.guild
    settings = get_settings(guild.id)

    account_age = datetime.now(timezone.utc) - member.created_at
    age_days = account_age.days

    embed = make_embed(
        "New Member Joined",
        f"**Member:** {member.mention}\n"
        f"**Account age:** {age_days} days\n"
        f"**Account type:** {'Bot account' if member.bot else 'Human account'}",
        0x3498DB
    )

    if member.bot:
        verified = getattr(member.public_flags, "verified_bot", False)
        embed.add_field(
            name="Discord verified bot",
            value="Yes" if verified else "No / not verified",
            inline=True
        )

        if not verified:
            embed.add_field(
                name="Security notice",
                value="This bot is not Discord-verified. Review it before granting permissions.",
                inline=False
            )

    if age_days < 7:
        embed.add_field(
            name="Account age alert",
            value="This account is less than 7 days old. Review if suspicious.",
            inline=False
        )

    await send_log(guild, embed)

    now = time.time()
    join_times[guild.id].append(now)

    recent_joins = [
        stamp for stamp in join_times[guild.id]
        if now - stamp <= 30
    ]

    if len(recent_joins) >= 5:
        raid_embed = make_embed(
            "Possible Join Raid",
            f"**{len(recent_joins)} members** joined within 30 seconds.\n"
            "Please review the member list and server security.",
            0xE74C3C
        )
        await send_log(guild, raid_embed)


# =========================================================
# ANTI-NUKE SECURITY ALERTS
# =========================================================

async def audit_alert(guild, action, target_name):
    embed = make_embed(
        "Server Security Alert",
        f"**Action detected:** {action}\n"
        f"**Target:** {target_name}\n\n"
        "Review the audit log immediately if this action was unexpected.",
        0xE74C3C
    )

    try:
        async for entry in guild.audit_logs(limit=5):
            if entry.target and str(entry.target) == str(target_name):
                embed.add_field(
                    name="Possible actor",
                    value=f"{entry.user} (`{entry.user.id}`)",
                    inline=False
                )
                break
    except (discord.Forbidden, discord.HTTPException):
        embed.add_field(
            name="Audit log",
            value="I could not read the audit log. Check my View Audit Log permission.",
            inline=False
        )

    await send_log(guild, embed)


@bot.event
async def on_guild_channel_delete(channel):
    await audit_alert(
        channel.guild,
        "Channel deleted",
        channel.name
    )


@bot.event
async def on_guild_role_delete(role):
    await audit_alert(
        role.guild,
        "Role deleted",
        role.name
    )


@bot.event
async def on_member_ban(guild, user):
    await audit_alert(
        guild,
        "Member banned",
        str(user)
    )


# =========================================================
# WELCOME MESSAGE
# =========================================================

@bot.event
async def on_ready():
    print(f"RSS League Security is online as {bot.user}")
    print(f"Connected to {len(bot.guilds)} server(s).")


@bot.event
async def on_guild_join(guild):
    print(f"Added to server: {guild.name} ({guild.id})")


# =========================================================
# SETUP COMMAND
# =========================================================

@bot.tree.command(
    name="setup",
    description="Configure RSS League Security for this server."
)
@app_commands.checks.has_permissions(administrator=True)
async def setup(
    interaction: discord.Interaction,
    log_channel: discord.TextChannel,
    welcome_channel: discord.TextChannel = None,
    verified_role: discord.Role = None
):
    update_setting(
        interaction.guild.id,
        "log_channel",
        log_channel.id
    )

    if welcome_channel:
        update_setting(
            interaction.guild.id,
            "welcome_channel",
            welcome_channel.id
        )

    if verified_role:
        update_setting(
            interaction.guild.id,
            "verified_role",
            verified_role.id
        )

    embed = make_embed(
        "Setup Complete",
        "RSS League Security has saved your server settings.\n\n"
        f"**Moderation logs:** {log_channel.mention}\n"
        f"**Welcome channel:** "
        f"{welcome_channel.mention if welcome_channel else 'Not set'}\n"
        f"**Verified role:** "
        f"{verified_role.mention if verified_role else 'Not set'}"
    )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )


# =========================================================
# AUTOMOD ON / OFF
# =========================================================

@bot.tree.command(
    name="automod",
    description="Turn AutoMod on or off."
)
@app_commands.checks.has_permissions(administrator=True)
@app_commands.choices(
    status=[
        app_commands.Choice(name="On", value="on"),
        app_commands.Choice(name="Off", value="off")
    ]
)
async def automod(
    interaction: discord.Interaction,
    status: app_commands.Choice[str]
):
    enabled = 1 if status.value == "on" else 0

    update_setting(
        interaction.guild.id,
        "automod",
        enabled
    )

    embed = make_embed(
        "AutoMod Updated",
        f"AutoMod is now **{status.value.upper()}**."
    )

    await interaction.response.send_message(embed=embed)


# =========================================================
# MANUAL WARN COMMAND
# =========================================================

@bot.tree.command(
    name="warn",
    description="Warn a member."
)
@app_commands.checks.has_permissions(moderate_members=True)
async def warn(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str
):
    db.execute(
        "INSERT INTO warning_history "
        "(guild_id, user_id, moderator_id, reason, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            interaction.guild.id,
            member.id,
            interaction.user.id,
            reason,
            datetime.now(timezone.utc).isoformat()
        )
    )
    db.commit()

    embed = make_embed(
        "Member Warned",
        f"**Member:** {member.mention}\n"
        f"**Moderator:** {interaction.user.mention}\n"
        f"**Reason:** {reason}",
        0xF1C40F
    )

    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


# =========================================================
# VIEW WARNINGS
# =========================================================

@bot.tree.command(
    name="warnings",
    description="View a member's manual warning history."
)
@app_commands.checks.has_permissions(moderate_members=True)
async def warnings(
    interaction: discord.Interaction,
    member: discord.Member
):
    rows = db.execute(
        "SELECT reason, created_at FROM warning_history "
        "WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 10",
        (interaction.guild.id, member.id)
    ).fetchall()

    if not rows:
        return await interaction.response.send_message(
            "This member has no recorded manual warnings.",
            ephemeral=True
        )

    lines = []
    for index, row in enumerate(rows, start=1):
        lines.append(f"**{index}.** {row[0]}")

    embed = make_embed(
        f"Warnings • {member}",
        "\n".join(lines),
        0xF1C40F
    )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )


# =========================================================
# TIMEOUT COMMAND
# =========================================================

@bot.tree.command(
    name="timeout",
    description="Timeout a member."
)
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout_member(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 40320],
    reason: str
):
    try:
        await member.timeout(
            timedelta(minutes=minutes),
            reason=reason
        )
        embed = make_embed(
            "Member Timed Out",
            f"**Member:** {member.mention}\n"
            f"**Duration:** {minutes} minutes\n"
            f"**Reason:** {reason}",
            0xE67E22
        )
        await interaction.response.send_message(embed=embed)
        await send_log(interaction.guild, embed)

    except discord.Forbidden:
        await interaction.response.send_message(
            "I cannot timeout this member. Check my permissions and role position.",
            ephemeral=True
        )


# =========================================================
# KICK COMMAND
# =========================================================

@bot.tree.command(
    name="kick",
    description="Kick a member."
)
@app_commands.checks.has_permissions(kick_members=True)
async def kick_member(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str
):
    try:
        await member.kick(reason=reason)

        embed = make_embed(
            "Member Kicked",
            f"**Member:** {member}\n"
            f"**Moderator:** {interaction.user.mention}\n"
            f"**Reason:** {reason}",
            0xE67E22
        )
        await interaction.response.send_message(embed=embed)
        await send_log(interaction.guild, embed)

    except discord.Forbidden:
        await interaction.response.send_message(
            "I cannot kick this member. Check my permissions and role position.",
            ephemeral=True
        )


# =========================================================
# BAN COMMAND
# =========================================================

@bot.tree.command(
    name="ban",
    description="Ban a member."
)
@app_commands.checks.has_permissions(ban_members=True)
async def ban_member(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str
):
    try:
        await member.ban(reason=reason)

        embed = make_embed(
            "Member Banned",
            f"**Member:** {member}\n"
            f"**Moderator:** {interaction.user.mention}\n"
            f"**Reason:** {reason}",
            0xE74C3C
        )
        await interaction.response.send_message(embed=embed)
        await send_log(interaction.guild, embed)

    except discord.Forbidden:
        await interaction.response.send_message(
            "I cannot ban this member. Check my permissions and role position.",
            ephemeral=True
        )


# =========================================================
# PURGE COMMAND
# =========================================================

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

    deleted = await interaction.channel.purge(limit=amount)

    await interaction.followup.send(
        f"Deleted {len(deleted)} messages.",
        ephemeral=True
    )


# =========================================================
# VERIFICATION PANEL
# =========================================================

@bot.tree.command(
    name="verifypanel",
    description="Post the verification button."
)
@app_commands.checks.has_permissions(administrator=True)
async def verifypanel(interaction: discord.Interaction):
    embed = make_embed(
        "Server Verification",
        "Press the button below to receive the verified role."
    )

    await interaction.response.send_message(
        "Verification panel posted.",
        ephemeral=True
    )

    await send_branded(interaction.channel, embed)
    await interaction.channel.send(view=VerifyView())


# =========================================================
# TICKET PANEL
# =========================================================

@bot.tree.command(
    name="ticketpanel",
    description="Post the support ticket panel."
)
@app_commands.checks.has_permissions(administrator=True)
async def ticketpanel(interaction: discord.Interaction):
    embed = make_embed(
        "Support Centre",
        "Need help from the server staff?\n"
        "Press the button below to create a private support ticket."
    )

    await interaction.response.send_message(
        "Ticket panel posted.",
        ephemeral=True
    )

    await send_branded(interaction.channel, embed)
    await interaction.channel.send(view=TicketPanelView())


# =========================================================
# SERVER INFORMATION
# =========================================================

@bot.tree.command(
    name="serverinfo",
    description="Show server information."
)
async def serverinfo(interaction: discord.Interaction):
    guild = interaction.guild

    embed = make_embed(
        "Server Information",
        f"**Server:** {guild.name}\n"
        f"**Members:** {guild.member_count}\n"
        f"**Channels:** {len(guild.channels)}\n"
        f"**Roles:** {len(guild.roles)}\n"
        f"**Created:** {guild.created_at.strftime('%d %B %Y')}"
    )

    await interaction.response.send_message(embed=embed)


# =========================================================
# WELCOME MESSAGE
# =========================================================

@bot.event
async def on_member_join(member):
    guild = member.guild
    settings = get_settings(guild.id)

    account_age = datetime.now(timezone.utc) - member.created_at
    age_days = account_age.days

    embed = make_embed(
        "New Member Joined",
        f"**Member:** {member.mention}\n"
        f"**Account age:** {age_days} days\n"
        f"**Account type:** {'Bot account' if member.bot else 'Human account'}",
        0x3498DB
    )

    if member.bot:
        verified = getattr(member.public_flags, "verified_bot", False)
        embed.add_field(
            name="Discord verified bot",
            value="Yes" if verified else "No / not verified",
            inline=True
        )

        if not verified:
            embed.add_field(
                name="Security notice",
                value="This bot is not Discord-verified. Review it before granting permissions.",
                inline=False
            )

    if age_days < 7:
        embed.add_field(
            name="Account age alert",
            value="This account is less than 7 days old. Review if suspicious.",
            inline=False
        )

    await send_log(guild, embed)

    if settings["welcome"]:
        welcome = guild.get_channel(settings["welcome"])
        if welcome:
            welcome_embed = make_embed(
                "Welcome!",
                f"Welcome to **{guild.name}**, {member.mention}!\n"
                "Please read the server rules and enjoy your stay."
            )
            await send_branded(welcome, welcome_embed)

    now = time.time()
    join_times[guild.id].append(now)

    recent_joins = [
        stamp for stamp in join_times[guild.id]
        if now - stamp <= 30
    ]

    if len(recent_joins) >= 5:
        raid_embed = make_embed(
            "Possible Join Raid",
            f"**{len(recent_joins)} members** joined within 30 seconds.\n"
            "Please review the member list and server security.",
            0xE74C3C
        )
        await send_log(guild, raid_embed)


# =========================================================
# ERROR HANDLING
# =========================================================

@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError
):
    message = "Something went wrong while running that command."

    if isinstance(error, app_commands.MissingPermissions):
        message = "You do not have permission to use this command."
    elif isinstance(error, app_commands.CommandOnCooldown):
        message = "Please wait before using this command again."
    else:
        print(f"Slash command error: {error}")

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
        pass


# =========================================================
# START BOT
# =========================================================

bot.run(TOKEN)
