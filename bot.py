# RSS LEAGUE BOT
# Python 3.10+ | discord.py 2.4+
# Install: pip install -U discord.py

import os
import re
import io
import time
import sqlite3
import logging
from datetime import timedelta, datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = os.getenv("RSS_DB_PATH", "rss_league.sqlite3")
GREEN = discord.Color.green()
LOGO_URL = os.getenv("RSS_LOGO_URL", "")

OWNER_ROLE_NAMES = {"owner", "owners", "head management"}
LINK_RE = re.compile(r"(https?://|www\.|discord\.gg/)", re.I)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("rss-league")


def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS settings (
            guild_id INTEGER NOT NULL,
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            PRIMARY KEY(guild_id, key)
        );

        CREATE TABLE IF NOT EXISTS warnings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            moderator_id INTEGER NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS protected_members (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            punishment TEXT NOT NULL DEFAULT 'timeout',
            PRIMARY KEY(guild_id, user_id)
        );

        CREATE TABLE IF NOT EXISTS allowed_links (
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            PRIMARY KEY(guild_id, channel_id)
        );

        CREATE TABLE IF NOT EXISTS swear_exempt_roles (
            guild_id INTEGER NOT NULL,
            role_id INTEGER NOT NULL,
            PRIMARY KEY(guild_id, role_id)
        );

        CREATE TABLE IF NOT EXISTS blocked_words (
            guild_id INTEGER NOT NULL,
            word TEXT NOT NULL,
            PRIMARY KEY(guild_id, word)
        );

        CREATE TABLE IF NOT EXISTS thread_allowed_channels (
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            PRIMARY KEY(guild_id, channel_id)
        );

        CREATE TABLE IF NOT EXISTS ticket_panels (
            guild_id INTEGER PRIMARY KEY,
            channel_id INTEGER NOT NULL,
            category_id INTEGER,
            support_role_id INTEGER
        );

        CREATE TABLE IF NOT EXISTS tickets (
            channel_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            opener_id INTEGER NOT NULL,
            claimed_by INTEGER
        );
        """)
        con.commit()


def get_setting(guild_id, key, default=None):
    with db() as con:
        row = con.execute(
            "SELECT value FROM settings WHERE guild_id=? AND key=?",
            (guild_id, key)
        ).fetchone()
    return row["value"] if row else default


def set_setting(guild_id, key, value):
    with db() as con:
        con.execute(
            "INSERT INTO settings(guild_id,key,value) VALUES(?,?,?) "
            "ON CONFLICT(guild_id,key) DO UPDATE SET value=excluded.value",
            (guild_id, key, str(value))
        )
        con.commit()


def authorized(interaction):
    if not interaction.guild:
        return False

    if not isinstance(interaction.user, discord.Member):
        return False

    if interaction.guild.owner_id == interaction.user.id:
        return True

    return any(
        role.name.casefold() in OWNER_ROLE_NAMES
        for role in interaction.user.roles
    )


def management_only():
    async def predicate(interaction):
        if not authorized(interaction):
            raise app_commands.CheckFailure(
                "Only the server owner or Owner, Owners, or Head Management can use this command."
            )
        return True

    return app_commands.check(predicate)


def staff_or_mod(member):
    return (
        member.guild_permissions.manage_threads
        or member.guild_permissions.manage_messages
    )


def make_embed(title, description="", color=GREEN):
    embed = discord.Embed(
        title=title,
        description=description,
        color=color,
        timestamp=datetime.now(timezone.utc)
    )

    if LOGO_URL:
        embed.set_thumbnail(url=LOGO_URL)

    embed.set_footer(text="RSS League Security")
    return embed


async def send_log(guild, title, description, color=GREEN):
    channel_id = get_setting(guild.id, "modlog_channel")
    channel = guild.get_channel(int(channel_id)) if channel_id else None

    if channel and isinstance(channel, discord.TextChannel):
        try:
            await channel.send(
                embed=make_embed(title, description, color)
            )
        except discord.HTTPException:
            pass


async def safe_timeout(member, minutes, reason):
    until = discord.utils.utcnow() + timedelta(minutes=minutes)
    await member.timeout(until, reason=reason)


class RSSBot(commands.Bot):

    async def setup_hook(self):
        init_db()
        await self.tree.sync()

        self.add_view(TicketPanelView())
        self.add_view(TicketControlView())


intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True
intents.moderation = True

bot = RSSBot(
    command_prefix="!",
    intents=intents
)


@bot.event
async def on_ready():
    log.info("Logged in as %s (%s)", bot.user, bot.user.id)
    log.info("Connected to %s guilds", len(bot.guilds))


@bot.event
async def on_guild_join(guild):
    owner = guild.owner

    if owner:
        message = (
            f"Thanks for adding RSS League Bot to {guild.name}!\n\n"
            "🏆 UEFA CONFERENCE LEAGUE | RSS 4v4\n\n"
            "🌍 OFFICIAL RECRUITMENT & CLUB REGISTRATION\n\n"
            "Are you looking for a competitive league to represent your club? "
            "Or are you a player searching for a club to join?\n\n"
            "The UEFA Conference League is officially welcoming new clubs, "
            "club owners, presidents, management teams and individual players "
            "to become part of our growing RSS 4v4 football community.\n\n"
            "⚽ FOR CLUBS\n"
            "- Register your existing club to compete in the league.\n"
            "- Bring your organisation into a competitive European football environment.\n"
            "- Give your players an opportunity to represent your club.\n"
            "- Connect with other clubs and organisations.\n\n"
            "👤 FOR INDIVIDUAL PLAYERS\n"
            "- Looking for a club? Join our community and explore opportunities to find a team.\n"
            "- Connect with club representatives and management.\n"
            "- Become part of a competitive football environment.\n\n"
            "🏆 WHAT WE OFFER\n"
            "- Competitive RSS 4v4 football.\n"
            "- Organised league administration.\n"
            "- European-style competition.\n"
            "- A growing network of football clubs.\n"
            "- Opportunities for clubs and players to establish themselves.\n\n"
            "📩 JOIN US TODAY\n"
            "Whether you want to register your club or find a club to represent, "
            "the UEFA Conference League welcomes you.\n\n"
            "🔗 OFFICIAL DISCORD SERVER:\n"
            "https://discord.gg/68ZC9u7btY\n\n"
            "🏆 UEFA CONFERENCE LEAGUE\n"
            "Your club. Your players. Your European ambition."
        )

        try:
            await owner.send(message)
        except discord.Forbidden:
            log.info("Could not DM guild owner.")


@bot.event
async def on_member_join(member):
    await send_log(
        member.guild,
        "Member joined",
        f"{member.mention} (`{member.id}`) joined."
    )

    now = time.time()
    recent = getattr(bot, "_recent_joins", {})
    recent.setdefault(member.guild.id, [])

    recent[member.guild.id] = [
        t for t in recent[member.guild.id]
        if now - t < 20
    ]

    recent[member.guild.id].append(now)
    bot._recent_joins = recent

    if len(recent[member.guild.id]) >= 8:
        await send_log(
            member.guild,
            "Possible join raid",
            f"{len(recent[member.guild.id])} members joined within 20 seconds.",
            discord.Color.orange()
        )


@bot.event
async def on_member_remove(member):
    await send_log(
        member.guild,
        "Member left",
        f"{member} (`{member.id}`) left the server."
    )


@bot.event
async def on_thread_create(thread):
    guild = thread.guild

    if not guild:
        return

    parent = guild.get_channel(thread.parent_id)

    if not isinstance(parent, discord.TextChannel):
        return

    with db() as con:
        allowed = con.execute(
            "SELECT 1 FROM thread_allowed_channels "
            "WHERE guild_id=? AND channel_id=?",
            (guild.id, parent.id)
        ).fetchone() is not None

    creator = guild.get_member(thread.owner_id) if thread.owner_id else None

    if allowed:
        return

    if creator and creator.guild_permissions.manage_threads:
        return

    try:
        await thread.delete(
            reason="Unauthorised thread creation"
        )
    except (discord.Forbidden, discord.HTTPException):
        pass

    punishment = get_setting(
        guild.id,
        "thread_punishment",
        "timeout"
    )

    if creator:
        try:
            if punishment == "mute":
                role_id = get_setting(guild.id, "mute_role")
                role = guild.get_role(int(role_id)) if role_id else None

                if role:
                    await creator.add_roles(
                        role,
                        reason="Unauthorised thread creation"
                    )
                else:
                    await safe_timeout(
                        creator, 1440,
                        "Unauthorised thread creation"
                    )
            else:
                await safe_timeout(
                    creator, 1440,
                    "Unauthorised thread creation"
                )

        except (discord.Forbidden, discord.HTTPException):
            pass

    await send_log(
        guild,
        "Unauthorised thread deleted",
        f"Thread: {thread.name}\n"
        f"Channel: {parent.mention}\n"
        f"Creator: {creator.mention if creator else 'Unknown'}\n"
        f"Action: {punishment}",
        discord.Color.orange()
        )ponse.send_message(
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
