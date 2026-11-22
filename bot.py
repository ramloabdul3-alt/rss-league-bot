
import os
import re
import time
import sqlite3
import logging
from datetime import timedelta, datetime, timezone

import discord
from discord.ext import commands

TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = os.getenv("RSS_DB_PATH", "rss_league.sqlite3")
LOGO_URL = os.getenv("RSS_LOGO_URL", "")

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


def make_embed(title, description="", color=discord.Color.green()):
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


async def send_log(guild, title, description,
                   color=discord.Color.green()):
    channel_id = get_setting(guild.id, "modlog_channel")
    if not channel_id:
        return

    channel = guild.get_channel(int(channel_id))
    if not isinstance(channel, discord.TextChannel):
        return

    try:
        await channel.send(
            embed=make_embed(title, description, color)
        )
    except discord.HTTPException:
        log.exception("Could not send moderation log.")


async def safe_timeout(member, minutes, reason):
    await member.timeout(
        timedelta(minutes=minutes),
        reason=reason
    )


class RSSBot(commands.Bot):
    async def setup_hook(self):
        init_db()

        # Load the separate management command extension.
        await self.load_extension("staff_tools")

        # Register slash commands with Discord.
        await self.tree.sync()

        log.info("RSS League Bot setup completed.")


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
    log.info("Connected to %s servers.", len(bot.guilds))


@bot.event
async def on_guild_join(guild):
    owner = guild.owner
    if not owner:
        return

    recruitment_message = """🏆 UEFA CONFERENCE LEAGUE | RSS 4v4

🌍 OFFICIAL RECRUITMENT & CLUB REGISTRATION

Are you looking for a competitive league to represent your club? Or are you a player searching for a club to join?

The UEFA Conference League is officially welcoming new clubs, club owners, presidents, management teams and individual players to become part of our growing RSS 4v4 football community.

⚽ FOR CLUBS
- Register your existing club to compete in the league.
- Bring your organisation into a competitive European football environment.
- Give your players an opportunity to represent your club.
- Connect with other clubs and organisations.

👤 FOR INDIVIDUAL PLAYERS
- Looking for a club? Join our community and explore opportunities to find a team.
- Connect with club representatives and management.
- Become part of a competitive football environment.

🏆 WHAT WE OFFER
- Competitive RSS 4v4 football.
- Organised league administration.
- European-style competition.
- A growing network of football clubs.
- Opportunities for clubs and players to establish themselves.

📩 JOIN US TODAY

Whether you want to register your club or find a club to represent, the UEFA Conference League welcomes you.

🔗 OFFICIAL DISCORD SERVER:
https://discord.gg/68ZC9u7btY

🏆 UEFA CONFERENCE LEAGUE
Your club. Your players. Your European ambition."""

    try:
        await owner.send(
            f"Thanks for adding RSS League Bot to {guild.name}!\n\n"
            + recruitment_message
        )
    except (discord.Forbidden, discord.HTTPException):
        log.info("Could not DM the server owner.")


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
        stamp for stamp in recent[member.guild.id]
        if now - stamp < 20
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

    # Channels must be explicitly allowed to create threads.
    with db() as con:
        allowed = con.execute(
            "SELECT 1 FROM thread_allowed_channels "
            "WHERE guild_id=? AND channel_id=?",
            (guild.id, parent.id)
        ).fetchone() is not None

    creator = (
        guild.get_member(thread.owner_id)
        if thread.owner_id else None
    )

    if allowed:
        return

    if creator and creator.guild_permissions.manage_threads:
        return

    try:
        await thread.delete(
            reason="Thread creation is not allowed in this channel."
        )
    except (discord.Forbidden, discord.HTTPException):
        log.exception("Could not delete unauthorised thread.")

    punishment = get_setting(
        guild.id, "thread_punishment", "timeout"
    )

    if creator:
        try:
            if punishment == "mute":
                role_id = get_setting(guild.id, "mute_role")
                mute_role = (
                    guild.get_role(int(role_id))
                    if role_id else None
                )

                if mute_role:
                    await creator.add_roles(
                        mute_role,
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
            log.exception("Could not punish thread creator.")

    await send_log(
        guild,
        "Unauthorised thread deleted",
        f"Thread: {thread.name}\n"
        f"Channel: {parent.mention}\n"
        f"Creator: {creator.mention if creator else 'Unknown'}\n"
        f"Action: {punishment}",
        discord.Color.orange()
    )


if not TOKEN:
    raise RuntimeError(
        "DISCORD_TOKEN is missing. Set it in your hosting environment."
    )

bot.run(TOKEN)
embed(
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
