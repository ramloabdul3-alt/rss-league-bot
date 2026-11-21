
import discord
from discord.ext import commands
from discord import app_commands
import os
import re
import sqlite3
import asyncio
from collections import defaultdict, deque
from datetime import timedelta
from io import BytesIO

TOKEN = os.getenv("BOT_TOKEN")
BLOCKED_WORDS = [
    word.strip().lower()
    for word in os.getenv("BLOCKED_WORDS", "").split(",")
    if word.strip()
]

SPAM_LIMIT = 5
SPAM_SECONDS = 6
MENTION_LIMIT = 5

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True
intents.messages = True

bot = commands.Bot(command_prefix="!", intents=intents)

db = sqlite3.connect("rss_moderation.db")
db.execute("""
CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    user_id INTEGER,
    moderator_id INTEGER,
    reason TEXT
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS settings (
    guild_id INTEGER PRIMARY KEY,
    modlog_id INTEGER
)
""")
db.commit()

recent_messages = defaultdict(deque)
duplicate_messages = defaultdict(deque)
open_tickets = set()


def get_modlog(guild_id):
    row = db.execute(
        "SELECT modlog_id FROM settings WHERE guild_id=?",
        (guild_id,)
    ).fetchone()
    return row[0] if row else None


async def log_action(guild, message):
    channel_id = get_modlog(guild.id)
    if channel_id:
        channel = guild.get_channel(channel_id)
        if channel:
            try:
                await channel.send(message)
            except discord.HTTPException:
                pass


async def add_warning(guild, member, reason, moderator_id):
    db.execute(
        "INSERT INTO warnings (guild_id,user_id,moderator_id,reason) VALUES (?,?,?,?)",
        (guild.id, member.id, moderator_id, reason)
    )
    db.commit()

    await log_action(
        guild,
        f"⚠️ **Warning:** {member.mention}\nReason: {reason}"
    )

    try:
        await member.send(
            f"You received a warning in **{guild.name}**.\nReason: {reason}"
        )
    except discord.HTTPException:
        pass


def can_moderate(interaction, member):
    if member.id == interaction.guild.owner_id:
        return False
    if member.top_role >= interaction.user.top_role:
        return False
    bot_member = interaction.guild.get_member(bot.user.id)
    if not bot_member or member.top_role >= bot_member.top_role:
        return False
    return True


# ---------------- AUTOMOD ----------------

@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return

    if message.author.guild_permissions.manage_messages:
        await bot.process_commands(message)
        return

    now = asyncio.get_running_loop().time()
    key = (message.guild.id, message.author.id)

    recent_messages[key].append(now)
    while recent_messages[key] and now - recent_messages[key][0] > SPAM_SECONDS:
        recent_messages[key].popleft()

    reason = None

    if len(recent_messages[key]) >= SPAM_LIMIT:
        reason = "Message spam"

    text_content = message.content.lower().strip()
    if text_content:
        duplicate_messages[key].append((now, text_content))
        while duplicate_messages[key] and now - duplicate_messages[key][0][0] > 30:
            duplicate_messages[key].popleft()

        if sum(1 for _, text in duplicate_messages[key] if text == text_content) >= 3:
            reason = "Repeated messages"

    if len(message.mentions) >= MENTION_LIMIT:
        reason = "Excessive mentions"

    if re.search(r"(discord\.gg/|discord\.com/invite/|discordapp\.com/invite/)", text_content):
        reason = "Discord invite links are not allowed"

    if any(word in text_content.split() for word in BLOCKED_WORDS):
        reason = "Blocked language"

    if reason:
        try:
            await message.delete()
        except discord.Forbidden:
            return

        await add_warning(
            message.guild,
            message.author,
            f"AutoMod: {reason}",
            bot.user.id
        )

        try:
            await message.channel.send(
                f"{message.author.mention}, your message was removed. "
                f"Reason: **{reason}**. You have received a warning.",
                delete_after=8
            )
        except discord.HTTPException:
            pass

    await bot.process_commands(message)


# ---------------- MODERATION COMMANDS ----------------

@bot.tree.command(name="warn", description="Warn a member")
@app_commands.describe(member="Member to warn", reason="Reason")
async def warn(interaction: discord.Interaction, member: discord.Member, reason: str):
    if not interaction.user.guild_permissions.manage_messages:
        return await interaction.response.send_message("You cannot use this command.", ephemeral=True)
    await add_warning(interaction.guild, member, reason, interaction.user.id)
    await interaction.response.send_message(f"⚠️ Warned {member.mention}.", ephemeral=True)


@bot.tree.command(name="warnings", description="View a member's warnings")
async def warnings(interaction: discord.Interaction, member: discord.Member):
    if not interaction.user.guild_permissions.manage_messages:
        return await interaction.response.send_message("No permission.", ephemeral=True)
    rows = db.execute(
        "SELECT reason FROM warnings WHERE guild_id=? AND user_id=?",
        (interaction.guild.id, member.id)
    ).fetchall()
    if not rows:
        return await interaction.response.send_message("No warnings found.", ephemeral=True)
    await interaction.response.send_message(
        "\n".join(f"• {row[0]}" for row in rows),
        ephemeral=True
    )


@bot.tree.command(name="ban", description="Ban a member")
async def ban(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not interaction.user.guild_permissions.ban_members or not can_moderate(interaction, member):
        return await interaction.response.send_message("You cannot ban this member.", ephemeral=True)
    await member.ban(reason=reason)
    await log_action(interaction.guild, f"🔨 {member} was banned. Reason: {reason}")
    await interaction.response.send_message(f"Banned {member}.", ephemeral=True)


@bot.tree.command(name="kick", description="Kick a member")
async def kick(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not interaction.user.guild_permissions.kick_members or not can_moderate(interaction, member):
        return await interaction.response.send_message("You cannot kick this member.", ephemeral=True)
    await member.kick(reason=reason)
    await log_action(interaction.guild, f"👢 {member} was kicked. Reason: {reason}")
    await interaction.response.send_message(f"Kicked {member}.", ephemeral=True)


@bot.tree.command(name="timeout", description="Timeout a member")
async def timeout(interaction: discord.Interaction, member: discord.Member, minutes: app_commands.Range[int, 1, 40320], reason: str = "No reason provided"):
    if not interaction.user.guild_permissions.moderate_members or not can_moderate(interaction, member):
        return await interaction.response.send_message("You cannot timeout this member.", ephemeral=True)
    await member.timeout(timedelta(minutes=minutes), reason=reason)
    await log_action(interaction.guild, f"⏳ {member} timed out for {minutes} minutes. Reason: {reason}")
    await interaction.response.send_message(f"Timed out {member}.", ephemeral=True)


@bot.tree.command(name="clear", description="Delete messages")
async def clear(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    if not interaction.user.guild_permissions.manage_messages:
        return await interaction.response.send_message("No permission.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)
    await interaction.followup.send(f"Deleted {len(deleted)} messages.", ephemeral=True)


@bot.tree.command(name="setmodlog", description="Set the moderation log channel")
async def setmodlog(interaction: discord.Interaction, channel: discord.TextChannel):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("Administrator permission required.", ephemeral=True)
    db.execute(
        "INSERT OR REPLACE INTO settings (guild_id,modlog_id) VALUES (?,?)",
        (interaction.guild.id, channel.id)
    )
    db.commit()
    await interaction.response.send_message(f"Mod logs set to {channel.mention}.", ephemeral=True)


@bot.tree.command(name="automod", description="View AutoMod status")
async def automod(interaction: discord.Interaction):
    await interaction.response.send_message(
        "🛡️ **RSS AutoMod is active**\n"
        "• Spam detection\n• Repeated messages\n• Excessive mentions\n"
        "• Discord invite links\n• Configured blocked words\n"
        "• Action: Delete + Warn",
        ephemeral=True
    )


# ---------------- TICKET SYSTEM ----------------

class TicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Create Ticket",
        emoji="🎫",
        style=discord.ButtonStyle.green,
        custom_id="rss_create_ticket"
    )
    async def create_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        if not guild:
            return await interaction.response.send_message("Use this in a server.", ephemeral=True)

        existing = discord.utils.get(
            guild.text_channels,
            topic=f"RSS ticket owner: {interaction.user.id}"
        )
        if existing:
            return await interaction.response.send_message(
                f"You already have a ticket: {existing.mention}",
                ephemeral=True
            )

        category = discord.utils.get(guild.categories, name="🎫 SUPPORT TICKETS")
        if category is None:
            category = await guild.create_category("🎫 SUPPORT TICKETS")

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                attach_files=True
            ),
            guild.me: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                manage_channels=True
            )
        }

        staff_role = discord.utils.get(guild.roles, name="Support Team")
        if staff_role:
            overwrites[staff_role] = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True
            )

        channel = await guild.create_text_channel(
            name=f"ticket-{interaction.user.name.lower()[:15]}",
            category=category,
            overwrites=overwrites,
            topic=f"RSS ticket owner: {interaction.user.id}"
        )

        await channel.send(
            f"Welcome {interaction.user.mention}!\n"
            "Please explain your issue. A staff member will assist you.",
            view=CloseTicketView()
        )

        await interaction.response.send_message(
            f"Your ticket has been created: {channel.mention}",
            ephemeral=True
        )


class CloseTicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Close Ticket",
        emoji="🔒",
        style=discord.ButtonStyle.red,
        custom_id="rss_close_ticket"
    )
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = interaction.channel
        topic = channel.topic or ""
        owner_text = topic.replace("RSS ticket owner: ", "")
        is_owner = str(interaction.user.id) == owner_text
        is_staff = (
            interaction.user.guild_permissions.manage_channels
            or interaction.user.guild_permissions.manage_guild
        )

        if not is_owner and not is_staff:
            return await interaction.response.send_message(
                "Only the ticket owner or staff can close this ticket.",
                ephemeral=True
            )

        await interaction.response.defer()
        transcript = []
        async for message in channel.history(limit=None, oldest_first=True):
            content = message.content or ""
            transcript.append(
                f"[{message.created_at:%Y-%m-%d %H:%M UTC}] "
                f"{message.author}: {content}"
            )

        file = discord.File(
            BytesIO("\n".join(transcript).encode("utf-8")),
            filename=f"{channel.name}-transcript.txt"
        )

        await log_action(
            interaction.guild,
            f"🔒 Ticket **{channel.name}** closed by {interaction.user.mention}"
        )

        log_id = get_modlog(interaction.guild.id)
        log_channel = interaction.guild.get_channel(log_id) if log_id else None
        if log_channel:
            try:
                await log_channel.send(
                    f"📄 Transcript for **{channel.name}**",
                    file=file
                )
            except discord.HTTPException:
                pass

        await channel.send("🔒 Ticket closed. This channel will be deleted in 5 seconds.")
        await asyncio.sleep(5)
        await channel.delete(reason=f"Ticket closed by {interaction.user}")


@bot.tree.command(name="ticketpanel", description="Post the support ticket panel")
async def ticketpanel(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("Administrator permission required.", ephemeral=True)

    embed = discord.Embed(
        title="🎫 RSS LEAGUE SUPPORT",
        description=(
            "Need help? Open a support ticket using the button below.\n\n"
            "Our staff team will assist you as soon as possible.\n"
            "Please do not open unnecessary tickets."
        ),
        color=discord.Color.blue()
    )
    embed.set_footer(text="RSS League | Support Centre")

    await interaction.channel.send(embed=embed, view=TicketView())
    await interaction.response.send_message("Ticket panel posted!", ephemeral=True)


# ---------------- STARTUP ----------------

@bot.event
async def on_ready():
    bot.add_view(TicketView())
    bot.add_view(CloseTicketView())
    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as error:
        print(f"Command sync error: {error}")

    print(f"RSS League Bot online as {bot.user}")


if not TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing.")

bot.run(TOKEN)
