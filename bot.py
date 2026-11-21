
import os
import re
import time
import sqlite3
from datetime import timedelta
from collections import defaultdict, deque

import discord
from discord import app_commands
from discord.ext import commands

# ======================================
# RSS LEAGUE BOT - MODERATION SYSTEM
# ======================================

TOKEN = os.getenv("BOT_TOKEN")
DATABASE = "rss_moderation.db"

if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing from Render.")

SPAM_LIMIT = 5
SPAM_WINDOW = 6
DUPLICATE_LIMIT = 3
DUPLICATE_WINDOW = 30
MENTION_LIMIT = 5

BLOCKED_WORDS = [
    word.strip().lower()
    for word in os.getenv("BLOCKED_WORDS", "").split(",")
    if word.strip()
]

# ======================================
# DATABASE
# ======================================

def connect():
    return sqlite3.connect(DATABASE)

def setup_database():
    with connect() as con:
        con.execute("""
        CREATE TABLE IF NOT EXISTS warnings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            moderator_id INTEGER NOT NULL,
            reason TEXT NOT NULL,
            created INTEGER NOT NULL
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            guild_id INTEGER PRIMARY KEY,
            modlog_channel INTEGER
        )
        """)

setup_database()

def add_warning(guild_id, user_id, moderator_id, reason):
    with connect() as con:
        con.execute("""
        INSERT INTO warnings
        (guild_id, user_id, moderator_id, reason, created)
        VALUES (?, ?, ?, ?, ?)
        """, (
            guild_id,
            user_id,
            moderator_id,
            reason,
            int(time.time())
        ))

def count_warnings(guild_id, user_id):
    with connect() as con:
        result = con.execute("""
        SELECT COUNT(*) FROM warnings
        WHERE guild_id=? AND user_id=?
        """, (guild_id, user_id)).fetchone()
    return result[0]

def fetch_warnings(guild_id, user_id):
    with connect() as con:
        return con.execute("""
        SELECT reason, moderator_id, created
        FROM warnings
        WHERE guild_id=? AND user_id=?
        ORDER BY id DESC LIMIT 15
        """, (guild_id, user_id)).fetchall()

def get_log_channel(guild_id):
    with connect() as con:
        result = con.execute("""
        SELECT modlog_channel FROM settings
        WHERE guild_id=?
        """, (guild_id,)).fetchone()
    return result[0] if result else None

# ======================================
# BOT SETUP
# ======================================

intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.messages = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)

# ======================================
# MODERATION LOGS
# ======================================

async def send_log(guild, message):
    channel_id = get_log_channel(guild.id)

    if not channel_id:
        return

    channel = guild.get_channel(channel_id)

    if channel:
        try:
            await channel.send(message)
        except discord.HTTPException:
            print("Could not send moderation log.")

# ======================================
# AUTOMATIC WARNINGS
# ======================================

async def automatic_warning(member, reason):
    add_warning(
        member.guild.id,
        member.id,
        bot.user.id,
        reason
    )

    total = count_warnings(member.guild.id, member.id)

    try:
        await member.send(
            f"⚠️ You received an automatic warning in "
            f"**{member.guild.name}**.\nReason: {reason}"
        )
    except discord.HTTPException:
        pass

    await send_log(
        member.guild,
        f"⚠️ **AUTOMOD WARNING**\n"
        f"Member: {member} ({member.id})\n"
        f"Reason: {reason}\n"
        f"Total warnings: {total}"
    )

async def delete_and_warn(message, reason):
    try:
        await message.delete()
    except discord.Forbidden:
        print("Missing Manage Messages permission.")
        return
    except discord.HTTPException:
        return

    await automatic_warning(message.author, reason)

    try:
        notice = await message.channel.send(
            f"⚠️ {message.author.mention}, your message was deleted. "
            f"Reason: {reason}. You received a warning."
        )
        await notice.delete(delay=6)
    except discord.HTTPException:
        pass

# ======================================
# AUTOMOD DETECTION
# ======================================

spam_history = defaultdict(deque)
duplicate_history = defaultdict(deque)

invite_regex = re.compile(
    r"(discord\.gg/|discord(?:app)?\.com/invite/)",
    re.IGNORECASE
)

@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return

    member = message.author

    # Staff with Manage Messages are exempt.
    if member.guild_permissions.manage_messages:
        return

    now = time.time()
    key = (message.guild.id, member.id)
    content = message.content.strip().lower()

    # Excessive mentions
    if len(message.mentions) > MENTION_LIMIT:
        await delete_and_warn(message, "Excessive mentions")
        return

    # Discord invite links
    if invite_regex.search(message.content):
        await delete_and_warn(message, "Unauthorized Discord invite")
        return

    # Configured blocked words
    if any(
        re.search(rf"(?<!\w){re.escape(word)}(?!\w)", content)
        for word in BLOCKED_WORDS
    ):
        await delete_and_warn(message, "Inappropriate language")
        return

    # Repeated messages
    duplicates = duplicate_history[key]
    duplicates.append((now, content))

    while duplicates and now - duplicates[0][0] > DUPLICATE_WINDOW:
        duplicates.popleft()

    repeated = sum(
        1 for timestamp, text in duplicates
        if text == content
    )

    if content and repeated >= DUPLICATE_LIMIT:
        duplicates.clear()
        await delete_and_warn(message, "Repeated messages")
        return

    # Message flooding
    history = spam_history[key]
    history.append(now)

    while history and now - history[0] > SPAM_WINDOW:
        history.popleft()

    if len(history) >= SPAM_LIMIT:
        history.clear()
        await delete_and_warn(message, "Message flooding / spam")
        return

    await bot.process_commands(message)

# ======================================
# ROLE HIERARCHY CHECK
# ======================================

def check_hierarchy(interaction, member):
    if member.id == interaction.user.id:
        return "You cannot moderate yourself."

    if member.id == interaction.guild.owner_id:
        return "You cannot moderate the server owner."

    if member.top_role >= interaction.user.top_role:
        return "That member has an equal or higher role than yours."

    if member.top_role >= interaction.guild.me.top_role:
        return "My bot role must be higher than that member's role."

    return None

# ======================================
# BAN COMMAND
# ======================================

@bot.tree.command(name="ban", description="Ban a member")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    problem = check_hierarchy(interaction, member)

    if problem:
        await interaction.response.send_message(problem, ephemeral=True)
        return

    try:
        await member.ban(reason=reason)

        await interaction.response.send_message(
            f"🔨 **{member}** has been banned.\nReason: {reason}"
        )

        await send_log(
            interaction.guild,
            f"🔨 **BAN** | {member} | By: {interaction.user} | {reason}"
        )

    except discord.Forbidden:
        await interaction.response.send_message(
            "I don't have permission to ban this member.",
            ephemeral=True
        )

# ======================================
# KICK COMMAND
# ======================================

@bot.tree.command(name="kick", description="Kick a member")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    problem = check_hierarchy(interaction, member)

    if problem:
        await interaction.response.send_message(problem, ephemeral=True)
        return

    try:
        await member.kick(reason=reason)

        await interaction.response.send_message(
            f"👢 **{member}** has been kicked.\nReason: {reason}"
        )

        await send_log(
            interaction.guild,
            f"👢 **KICK** | {member} | By: {interaction.user} | {reason}"
        )

    except discord.Forbidden:
        await interaction.response.send_message(
            "I don't have permission to kick this member.",
            ephemeral=True
        )

# ======================================
# TIMEOUT COMMAND
# ======================================

@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 40320],
    reason: str = "No reason provided"
):
    problem = check_hierarchy(interaction, member)

    if problem:
        await interaction.response.send_message(problem, ephemeral=True)
        return

    try:
        await member.timeout(
            timedelta(minutes=minutes),
            reason=reason
        )

        await interaction.response.send_message(
            f"⏳ **{member}** timed out for {minutes} minutes."
        )

        await send_log(
            interaction.guild,
            f"⏳ **TIMEOUT** | {member} | {minutes} minutes | "
            f"By: {interaction.user} | {reason}"
        )

    except discord.Forbidden:
        await interaction.response.send_message(
            "I cannot timeout this member.",
            ephemeral=True
        )

# ======================================
# WARN COMMAND
# ======================================

@bot.tree.command(name="warn", description="Warn a member")
@app_commands.checks.has_permissions(manage_messages=True)
async def warn(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str
):
    problem = check_hierarchy(interaction, member)

    if problem:
        await interaction.response.send_message(problem, ephemeral=True)
        return

    add_warning(
        interaction.guild.id,
        member.id,
        interaction.user.id,
        reason
    )

    total = count_warnings(interaction.guild.id, member.id)

    await interaction.response.send_message(
        f"⚠️ {member.mention} has been warned.\n"
        f"Reason: {reason}\nTotal warnings: {total}"
    )

    await send_log(
        interaction.guild,
        f"⚠️ **WARNING** | {member} | By: {interaction.user} | "
        f"{reason} | Total: {total}"
    )

# ======================================
# WARNINGS COMMAND
# ======================================

@bot.tree.command(name="warnings", description="View a member's warnings")
@app_commands.checks.has_permissions(manage_messages=True)
async def warnings(
    interaction: discord.Interaction,
    member: discord.Member
):
    rows = fetch_warnings(interaction.guild.id, member.id)

    if not rows:
        await interaction.response.send_message(
            f"{member.mention} has no warnings.",
            ephemeral=True
        )
        return

    lines = []

    for reason, moderator_id, created in rows:
        lines.append(
            f"• {reason} | <@{moderator_id}> | <t:{created}:R>"
        )

    await interaction.response.send_message(
        f"**Warnings for {member}:**\n" + "\n".join(lines),
        ephemeral=True
    )

# ======================================
# CLEAR COMMAND
# ======================================

@bot.tree.command(name="clear", description="Delete messages")
@app_commands.checks.has_permissions(manage_messages=True)
async def clear(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, 1, 100]
):
    await interaction.response.defer(ephemeral=True)

    try:
        deleted = await interaction.channel.purge(limit=amount)

        await interaction.followup.send(
            f"🧹 Deleted {len(deleted)} messages."
        )

        await send_log(
            interaction.guild,
            f"🧹 {interaction.user} deleted {len(deleted)} messages."
        )

    except discord.Forbidden:
        await interaction.followup.send(
            "I don't have permission to delete messages."
        )

# ======================================
# SET MODERATION LOG CHANNEL
# ======================================

@bot.tree.command(
    name="setmodlog",
    description="Set the moderation log channel"
)
@app_commands.checks.has_permissions(manage_guild=True)
async def setmodlog(
    interaction: discord.Interaction,
    channel: discord.TextChannel
):
    with connect() as con:
        con.execute("""
        INSERT INTO settings (guild_id, modlog_channel)
        VALUES (?, ?)
        ON CONFLICT(guild_id)
        DO UPDATE SET modlog_channel=excluded.modlog_channel
        """, (interaction.guild.id, channel.id))

    await interaction.response.send_message(
        f"✅ Moderation logs will be sent to {channel.mention}."
    )

# ======================================
# AUTOMOD STATUS
# ======================================

@bot.tree.command(
    name="automod",
    description="View the AutoMod protection settings"
)
@app_commands.checks.has_permissions(manage_guild=True)
async def automod(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🛡️ RSS LEAGUE BOT | AUTOMOD",
        description="Automatic moderation protection is enabled.",
        color=discord.Color.blue()
    )

    embed.add_field(
        name="Spam detection",
        value=f"{SPAM_LIMIT} messages in {SPAM_WINDOW} seconds",
        inline=False
    )

    embed.add_field(
        name="Repeated messages",
        value=f"{DUPLICATE_LIMIT} repeats in {DUPLICATE_WINDOW} seconds",
        inline=False
    )

    embed.add_field(
        name="Mention protection",
        value=f"Maximum {MENTION_LIMIT} mentions per message",
        inline=False
    )

    embed.add_field(
        name="Invite protection",
        value="Discord invite links detected",
        inline=False
    )

    embed.add_field(
        name="Punishment",
        value="Delete message + automatic warning",
        inline=False
    )

    embed.add_field(
        name="Blocked words",
        value=str(len(BLOCKED_WORDS)) + " configured",
        inline=False
    )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )

# ======================================
# BOT STARTUP
# ======================================

@bot.event
async def on_ready():
    print(f"RSS League Bot online as {bot.user}")

    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} commands.")
    except Exception as error:
        print("Command sync error:", repr(error))

    await bot.change_presence(
        activity=discord.Game(name="RSS League | Moderation")
    )

bot.run(TOKEN)
