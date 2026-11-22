
import os
import re
import io
import time
import sqlite3
import discord

from datetime import datetime, timedelta, timezone
from collections import defaultdict, deque
from discord.ext import commands
from discord import app_commands

# =====================================================
# RSS LEAGUE SECURITY
# Made by Data
# =====================================================

TOKEN = os.getenv("DISCORD_TOKEN")
DB_FILE = "rss_security.db"

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing!")

intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.moderation = True

# =====================================================
# DATABASE
# =====================================================

db = sqlite3.connect(DB_FILE)
db.execute("""
CREATE TABLE IF NOT EXISTS settings (
 guild INTEGER PRIMARY KEY,
 logs INTEGER,
 welcome INTEGER,
 verified_role INTEGER,
 automod INTEGER DEFAULT 1
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS strikes (
 guild INTEGER,
 user INTEGER,
 count INTEGER DEFAULT 0,
 PRIMARY KEY(guild,user)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS warnings (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 guild INTEGER,
 user INTEGER,
 moderator INTEGER,
 reason TEXT,
 created TEXT
)
""")
db.commit()


def settings(guild_id):
    row = db.execute(
        "SELECT logs,welcome,verified_role,automod "
        "FROM settings WHERE guild=?",
        (guild_id,)
    ).fetchone()

    if not row:
        db.execute(
            "INSERT OR IGNORE INTO settings(guild) VALUES(?)",
            (guild_id,)
        )
        db.commit()
        return (None, None, None, 1)

    return row


def set_setting(guild_id, column, value):
    allowed = {"logs", "welcome", "verified_role", "automod"}
    if column not in allowed:
        return

    db.execute(
        "INSERT OR IGNORE INTO settings(guild) VALUES(?)",
        (guild_id,)
    )
    db.execute(
        f"UPDATE settings SET {column}=? WHERE guild=?",
        (value, guild_id)
    )
    db.commit()


# =====================================================
# PROFESSIONAL EMBEDS
# =====================================================

GREEN = 0x16C75A
YELLOW = 0xF1C40F
ORANGE = 0xE67E22
RED = 0xE74C3C
BLUE = 0x3498DB


def make_embed(title, description="", color=GREEN):
    embed = discord.Embed(
        title=f"🛡️  {title}",
        description=description,
        color=color,
        timestamp=datetime.now(timezone.utc)
    )
    embed.set_footer(text="RSS League Security • Made by Data")
    return embed


async def log_action(guild, embed):
    log_id = settings(guild.id)[0]
    if not log_id:
        return

    channel = guild.get_channel(log_id)
    if channel:
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            pass


def member_details(member):
    return (
        f"**Member:** {member.mention}\n"
        f"**Username:** {member}\n"
        f"**User ID:** `{member.id}`"
    )


# =====================================================
# AUTOMOD FILTERS
# =====================================================

BAD_WORDS = {
    "fuck", "shit", "bitch", "asshole",
    "bastard", "dick", "pussy", "cunt"
}

LINK_PATTERN = re.compile(
    r"(?i)(https?://|www\.|discord\.gg/|discord\.com/invite/)"
    r"|(?:[a-z0-9-]+\.)+(?:com|net|org|gg|io|co|me|tv|"
    r"ly|app|dev|info|site|xyz|ke|uk|us)\b"
)


def normalise(text):
    text = text.lower()
    text = re.sub(r"[^a-z0-9]", "", text)
    return text


def bad_language(text):
    cleaned = normalise(text)
    return any(word in cleaned for word in BAD_WORDS)


def has_link(text):
    compact = re.sub(r"\s+", "", text.lower())
    return bool(LINK_PATTERN.search(text)) or any(
        item in compact for item in (
            "discordgg", "discordcominvite",
            "youtubedotcom", "tiktokdotcom"
        )
    )


# =====================================================
# SPAM TRACKING
# =====================================================

message_history = defaultdict(lambda: deque(maxlen=8))
join_history = defaultdict(lambda: deque(maxlen=30))


# =====================================================
# BOT CLASS AND PERSISTENT VIEWS
# =====================================================

class RSSBot(commands.Bot):
    async def setup_hook(self):
        self.add_view(VerifyView())
        self.add_view(TicketPanelView())
        self.add_view(TicketCloseView())

        try:
            synced = await self.tree.sync()
            print(f"Synced {len(synced)} commands.")
        except Exception as error:
            print(f"Command sync error: {error}")


bot = RSSBot(
    command_prefix="!",
    intents=intents,
    help_command=None
)


# =====================================================
# PUNISHMENT LADDER
# =====================================================

async def punish(member, reason, source="AutoMod"):
    guild = member.guild

    if member.bot or member.guild_permissions.administrator:
        return

    row = db.execute(
        "SELECT count FROM strikes WHERE guild=? AND user=?",
        (guild.id, member.id)
    ).fetchone()

    count = (row[0] if row else 0) + 1

    db.execute(
        "INSERT INTO strikes(guild,user,count) VALUES(?,?,?) "
        "ON CONFLICT(guild,user) DO UPDATE SET count=excluded.count",
        (guild.id, member.id, count)
    )
    db.commit()

    punishment = ""
    colour = YELLOW
    result = ""

    try:
        if count == 1:
            punishment = "First warning"
            result = "This is warning 1/2. Another offence will result in a 24-hour timeout."

        elif count == 2:
            punishment = "24-hour timeout"
            colour = ORANGE
            await member.timeout(
                timedelta(hours=24),
                reason=f"{source}: {reason}"
            )
            result = "The member has been timed out for 24 hours."

        else:
            punishment = "Ban"
            colour = RED
            await member.ban(reason=f"{source}: {reason}")
            result = "The member has been banned after repeated offences."

    except discord.Forbidden:
        result = "I lack permission to complete this punishment."
    except discord.HTTPException as error:
        result = f"Discord returned an error: {error}"

    embed = make_embed(
        f"{source} • {punishment}",
        member_details(member)
        + f"\n**Reason:** {reason}\n"
        + f"**Strike:** {count}\n\n{result}",
        colour
    )

    await log_action(guild, embed)

    try:
        await member.send(
            embed=make_embed(
                f"Moderation action: {punishment}",
                f"Server: **{guild.name}**\n"
                f"Reason: **{reason}**\n"
                f"Strike: **{count}**",
                colour
            )
        )
    except discord.HTTPException:
        pass


# =====================================================
# VERIFICATION PANEL
# =====================================================

class VerifyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Verify Me",
        style=discord.ButtonStyle.success,
        emoji="🛡️",
        custom_id="rss_verify"
    )
    async def verify(self, interaction, button):
        if not interaction.guild:
            return await interaction.response.send_message(
                "Use this inside a server.",
                ephemeral=True
            )

        role_id = settings(interaction.guild.id)[2]
        role = interaction.guild.get_role(role_id) if role_id else None

        if not role:
            return await interaction.response.send_message(
                "The verification role has not been configured.",
                ephemeral=True
            )

        try:
            await interaction.user.add_roles(
                role,
                reason="Verification button"
            )
            await interaction.response.send_message(
                "You are now verified!",
                ephemeral=True
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                "I cannot assign that role. Check my role position.",
                ephemeral=True
            )


# =====================================================
# TICKETS
# =====================================================

class TicketCloseView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Close Ticket",
        style=discord.ButtonStyle.danger,
        emoji="🔒",
        custom_id="rss_ticket_close"
    )
    async def close(self, interaction, button):
        if not interaction.channel:
            return

        if not interaction.user.guild_permissions.manage_channels:
            if not interaction.channel.name.endswith(
                str(interaction.user.id)
            ):
                return await interaction.response.send_message(
                    "Only the ticket owner or staff can close this ticket.",
                    ephemeral=True
                )

        await interaction.response.send_message("Closing ticket...")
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
        custom_id="rss_ticket_create"
    )
    async def create(self, interaction, button):
        guild = interaction.guild
        if not guild:
            return

        channel_name = f"ticket-{interaction.user.id}"
        existing = discord.utils.get(
            guild.text_channels,
            name=channel_name
        )

        if existing:
            return await interaction.response.send_message(
                f"You already have a ticket: {existing.mention}",
                ephemeral=True
            )

        bot_member = guild.me
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(
                view_channel=False
            ),
            interaction.user: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True
            ),
            bot_member: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                manage_channels=True,
                read_message_history=True
            )
        }

        try:
            channel = await guild.create_text_channel(
                channel_name,
                overwrites=overwrites,
                reason="Support ticket"
            )
            embed = make_embed(
                "Support Ticket",
                f"Welcome {interaction.user.mention}.\n"
                "Explain your issue and staff will assist you."
            )
            await channel.send(embed=embed, view=TicketCloseView())
            await interaction.response.send_message(
                f"Ticket created: {channel.mention}",
                ephemeral=True
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                "I need Manage Channels permission.",
                ephemeral=True
            )


# =====================================================
# MESSAGE AUTOMOD
# =====================================================

@bot.event
async def on_message(message):
    if message.guild and not message.author.bot:
        guild = message.guild
        member = message.author

        if settings(guild.id)[3]:
            reason = None

            if bad_language(message.content):
                reason = "Bypassing the inappropriate-language filter"

            elif has_link(message.content):
                reason = "Posting an unapproved link"

            elif len(message.mentions) >= 5:
                reason = "Mention spam"

            else:
                key = (guild.id, member.id)
                now = time.time()
                history = message_history[key]
                history.append((message.content.lower(), now))

                recent = [
                    item for item in history
                    if now - item[1] <= 8
                ]

                if len(recent) >= 5 and len({
                    item[0] for item in recent
                }) == 1:
                    reason = "Repeated-message spam"

                elif len(recent) >= 7:
                    reason = "Rapid-message spam"

            if reason:
                try:
                    await message.delete()
                except discord.HTTPException:
                    pass

                await punish(member, reason)

    await bot.process_commands(message)


# =====================================================
# THREAD PROTECTION
# =====================================================

@bot.event
async def on_thread_create(thread):
    guild = thread.guild
    if not guild:
        return

    await asyncio.sleep(1)

    creator = None

    try:
        async for entry in guild.audit_logs(
            limit=8,
            action=discord.AuditLogAction.thread_create
        ):
            if entry.target and entry.target.id == thread.id:
                if (datetime.now(timezone.utc) - entry.created_at).total_seconds() < 15:
                    creator = guild.get_member(entry.user.id)
                    break
    except discord.Forbidden:
        return

    if not creator or creator.bot:
        return

    if creator.guild_permissions.manage_threads or creator.guild_permissions.administrator:
        return

    parent = thread.parent
    if not parent:
        return

    permissions = parent.permissions_for(creator)

    if permissions.create_public_threads or permissions.create_private_threads:
        return

    try:
        await thread.delete(reason="Unauthorized thread creation")
    except discord.Forbidden:
        pass

    await punish(
        creator,
        f"Creating a thread without permission in #{parent.name}",
        "Thread Protection"
    )


# =====================================================
# MEMBER JOIN SECURITY AND WELCOME
# =====================================================

@bot.event
async def on_member_join(member):
    guild = member.guild
    log_id, welcome_id, _, _ = settings(guild.id)

    age = datetime.now(timezone.utc) - member.created_at
    days = age.days

    embed = make_embed(
        "New Member Joined",
        f"**Member:** {member.mention}\n"
        f"**ID:** `{member.id}`\n"
        f"**Account age:** {days} days\n"
        f"**Account type:** {'Bot' if member.bot else 'Human'}",
        BLUE
    )

    if member.bot:
        verified = getattr(
            member.public_flags,
            "verified_bot",
            False
        )
        embed.add_field(
            name="Discord verified bot",
            value="Yes" if verified else "Not verified / unavailable",
            inline=False
        )

        if not verified:
            embed.add_field(
                name="Review required",
                value="Check this bot before granting it permissions.",
                inline=False
            )

    if days < 7:
        embed.add_field(
            name="New account notice",
            value="This account is less than seven days old.",
            inline=False
        )

    await log_action(guild, embed)

    if welcome_id:
        channel = guild.get_channel(welcome_id)
        if channel:
            await channel.send(
                embed=make_embed(
                    f"Welcome to {guild.name}",
                    f"Welcome {member.mention}! Please read the rules."
                )
            )

    now = time.time()
    join_history[guild.id].append(now)

    recent = [
        item for item in join_history[guild.id]
        if now - item <= 30
    ]

    if len(recent) >= 5:
        await log_action(
            guild,
            make_embed(
                "Possible Join Raid",
                f"{len(recent)} members joined within 30 seconds.",
                RED
            )
        )


# =====================================================
# ANTI-NUKE MONITORING
# =====================================================

async def security_alert(guild, action, target):
    embed = make_embed(
        "Server Security Alert",
        f"**Action:** {action}\n"
        f"**Target:** {target}\n"
        "Check the server audit log immediately.",
        RED
    )
    await log_action(guild, embed)


@bot.event
async def on_guild_channel_delete(channel):
    await security_alert(
        channel.guild,
        "Channel deleted",
        channel.name
    )


@bot.event
async def on_guild_role_delete(role):
    await security_alert(
        role.guild,
        "Role deleted",
        role.name
    )


@bot.event
async def on_member_ban(guild, user):
    await security_alert(
        guild,
        "Member banned",
        str(user)
    )


# =====================================================
# BOT STATUS
# =====================================================

@bot.event
async def on_ready():
    print(f"RSS League Security online: {bot.user}")
    print(f"Servers connected: {len(bot.guilds)}")


# =====================================================
# SETUP
# =====================================================

@bot.tree.command(
    name="setup",
    description="Configure RSS League Security."
)
@app_commands.checks.has_permissions(administrator=True)
async def setup(
    interaction: discord.Interaction,
    log_channel: discord.TextChannel,
    welcome_channel: discord.TextChannel = None,
    verified_role: discord.Role = None
):
    set_setting(interaction.guild.id, "logs", log_channel.id)

    if welcome_channel:
        set_setting(
            interaction.guild.id,
            "welcome",
            welcome_channel.id
        )

    if verified_role:
        set_setting(
            interaction.guild.id,
            "verified_role",
            verified_role.id
        )

    embed = make_embed(
        "Setup Complete",
        f"**Logs:** {log_channel.mention}\n"
        f"**Welcome:** {welcome_channel.mention if welcome_channel else 'Not set'}\n"
        f"**Verification role:** {verified_role.mention if verified_role else 'Not set'}"
    )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )


# =====================================================
# AUTOMOD TOGGLE
# =====================================================

@bot.tree.command(name="automod", description="Enable or disable AutoMod.")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.choices(status=[
    app_commands.Choice(name="On", value="on"),
    app_commands.Choice(name="Off", value="off")
])
async def automod(
    interaction: discord.Interaction,
    status: app_commands.Choice[str]
):
    set_setting(
        interaction.guild.id,
        "automod",
        1 if status.value == "on" else 0
    )

    await interaction.response.send_message(
        embed=make_embed(
            "AutoMod Updated",
            f"AutoMod is now **{status.value.upper()}**."
        )
    )


# =====================================================
# MANUAL MODERATION COMMANDS
# =====================================================

@bot.tree.command(name="warn", description="Warn a member.")
@app_commands.checks.has_permissions(moderate_members=True)
async def warn(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str
):
    db.execute(
        "INSERT INTO warnings(guild,user,moderator,reason,created) "
        "VALUES(?,?,?,?,?)",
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
        member_details(member)
        + f"\n**Moderator:** {interaction.user.mention}\n"
        + f"**Reason:** {reason}",
        YELLOW
    )

    await interaction.response.send_message(embed=embed)
    await log_action(interaction.guild, embed)


@bot.tree.command(name="warnings", description="View manual warnings.")
@app_commands.checks.has_permissions(moderate_members=True)
async def warnings(
    interaction: discord.Interaction,
    member: discord.Member
):
    rows = db.execute(
        "SELECT reason,created FROM warnings "
        "WHERE guild=? AND user=? ORDER BY id DESC LIMIT 10",
        (interaction.guild.id, member.id)
    ).fetchall()

    if not rows:
        return await interaction.response.send_message(
            "No manual warnings found.",
            ephemeral=True
        )

    description = "\n".join(
        f"**{index}.** {row[0]}"
        for index, row in enumerate(rows, 1)
    )

    await interaction.response.send_message(
        embed=make_embed(f"Warnings • {member}", description),
        ephemeral=True
    )


@bot.tree.command(name="timeout", description="Timeout a member.")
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
            member_details(member)
            + f"\n**Duration:** {minutes} minutes\n"
            + f"**Reason:** {reason}",
            ORANGE
        )
        await interaction.response.send_message(embed=embed)
        await log_action(interaction.guild, embed)
    except discord.Forbidden:
        await interaction.response.send_message(
            "I cannot timeout that member.",
            ephemeral=True
        )


@bot.tree.command(name="kick", description="Kick a member.")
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
            member_details(member)
            + f"\n**Moderator:** {interaction.user.mention}\n"
            + f"**Reason:** {reason}",
            ORANGE
        )
        await interaction.response.send_message(embed=embed)
        await log_action(interaction.guild, embed)
    except discord.Forbidden:
        await interaction.response.send_message(
            "I cannot kick that member.",
            ephemeral=True
        )


@bot.tree.command(name="ban", description="Ban a member.")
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
            member_details(member)
            + f"\n**Moderator:** {interaction.user.mention}\n"
            + f"**Reason:** {reason}",
            RED
        )
        await interaction.response.send_message(embed=embed)
        await log_action(interaction.guild, embed)
    except discord.Forbidden:
        await interaction.response.send_message(
            "I cannot ban that member.",
            ephemeral=True
        )


@bot.tree.command(name="purge", description="Delete recent messages.")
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


# =====================================================
# VERIFICATION PANEL COMMAND
# =====================================================

@bot.tree.command(name="verifypanel", description="Post verification panel.")
@app_commands.checks.has_permissions(administrator=True)
async def verifypanel(interaction: discord.Interaction):
    await interaction.response.send_message(
        "Verification panel posted.",
        ephemeral=True
    )
    await interaction.channel.send(
        embed=make_embed(
            "Server Verification",
            "Press the button below to receive your verified role."
        ),
        view=VerifyView()
    )


# =====================================================
# TICKET PANEL COMMAND
# =====================================================

@bot.tree.command(name="ticketpanel", description="Post support panel.")
@app_commands.checks.has_permissions(administrator=True)
async def ticketpanel(interaction: discord.Interaction):
    await interaction.response.send_message(
        "Ticket panel posted.",
        ephemeral=True
    )
    await interaction.channel.send(
        embed=make_embed(
            "Support Centre",
            "Need help? Press the button below to open a private ticket."
        ),
        view=TicketPanelView()
    )


# =====================================================
# ERROR HANDLER
# =====================================================

@bot.tree.error
async def command_error(interaction, error):
    if isinstance(error, app_commands.MissingPermissions):
        message = "You do not have permission to use this command."
    else:
        print(f"Command error: {error}")
        message = "Something went wrong. Check the bot console."

    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        pass


# =====================================================
# START
# =====================================================

import asyncio

bot.run(TOKEN)
