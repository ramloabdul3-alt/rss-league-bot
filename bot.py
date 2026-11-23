
import os
import re
import time
import sqlite3
import logging
import asyncio
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands

# =====================================================
# CONFIGURATION
# =====================================================

TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = os.getenv("RSS_DB_PATH", "rss_league.sqlite3")
LOGO_URL = os.getenv("RSS_LOGO_URL", "")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)
log = logging.getLogger("rss-league")


# =====================================================
# DATABASE
# =====================================================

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


def set_setting(guild_id, key, value):
    with db() as con:
        con.execute("""
            INSERT INTO settings(guild_id, key, value)
            VALUES(?, ?, ?)
            ON CONFLICT(guild_id, key)
            DO UPDATE SET value=excluded.value
        """, (guild_id, key, str(value)))
        con.commit()


# =====================================================
# EMBEDS AND LOGGING
# =====================================================

def make_embed(title, description="", color=None):
    embed = discord.Embed(
        title=title,
        description=description,
        color=color or discord.Color.green(),
        timestamp=datetime.now(timezone.utc)
    )

    if LOGO_URL:
        embed.set_thumbnail(url=LOGO_URL)

    embed.set_footer(text="RSS League Security")
    return embed


async def send_log(guild, title, description, color=None):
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


def member_details(member):
    return (
        f"**Member:** {member.mention}\n"
        f"**User ID:** `{member.id}`"
    )


# =====================================================
# VERIFICATION SYSTEM
# =====================================================

class VerifyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Verify",
        style=discord.ButtonStyle.success,
        custom_id="rss_verify_button"
    )
    async def verify_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        if not interaction.guild:
            return

        role_id = get_setting(
            interaction.guild.id,
            "verified_role"
        )

        if not role_id:
            return await interaction.response.send_message(
                "Verification has not been configured yet.",
                ephemeral=True
            )

        role = interaction.guild.get_role(int(role_id))

        if not role:
            return await interaction.response.send_message(
                "The verified role no longer exists.",
                ephemeral=True
            )

        member = interaction.user

        if not isinstance(member, discord.Member):
            return

        if role in member.roles:
            return await interaction.response.send_message(
                "You are already verified.",
                ephemeral=True
            )

        try:
            await member.add_roles(
                role,
                reason="Completed server verification"
            )

            await interaction.response.send_message(
                "You have been successfully verified!",
                ephemeral=True
            )

        except discord.Forbidden:
            await interaction.response.send_message(
                "I cannot give you the verification role. "
                "Please contact an administrator.",
                ephemeral=True
            )


# =====================================================
# TICKET SYSTEM
# =====================================================

class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Create Ticket",
        emoji="🎫",
        style=discord.ButtonStyle.primary,
        custom_id="rss_create_ticket"
    )
    async def create_ticket(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        guild = interaction.guild
        member = interaction.user

        if not guild or not isinstance(member, discord.Member):
            return

        with db() as con:
            existing = con.execute(
                "SELECT channel_id FROM tickets "
                "WHERE guild_id=? AND opener_id=?",
                (guild.id, member.id)
            ).fetchone()

        if existing:
            existing_channel = guild.get_channel(
                int(existing["channel_id"])
            )

            if existing_channel:
                return await interaction.response.send_message(
                    f"You already have a ticket: "
                    f"{existing_channel.mention}",
                    ephemeral=True
                )

        category_id = get_setting(guild.id, "ticket_category")
        support_id = get_setting(guild.id, "ticket_support_role")

        category = (
            guild.get_channel(int(category_id))
            if category_id else None
        )

        support_role = (
            guild.get_role(int(support_id))
            if support_id else None
        )

        if category_id and not isinstance(
            category, discord.CategoryChannel
        ):
            category = None

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(
                view_channel=False
            ),
            member: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True
            )
        }

        if guild.me:
            overwrites[guild.me] = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                manage_channels=True,
                read_message_history=True
            )

        if support_role:
            overwrites[support_role] = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True
            )

        safe_name = re.sub(
            r"[^a-z0-9-]",
            "-",
            member.name.lower()
        )[:20]

        try:
            channel = await guild.create_text_channel(
                name=f"ticket-{safe_name}",
                category=category,
                overwrites=overwrites,
                reason=f"Support ticket opened by {member}"
            )

            with db() as con:
                con.execute(
                    "INSERT INTO tickets "
                    "(channel_id, guild_id, opener_id, claimed_by) "
                    "VALUES(?, ?, ?, NULL)",
                    (channel.id, guild.id, member.id)
                )
                con.commit()

            embed = make_embed(
                "Support Ticket",
                f"Welcome {member.mention}!\n\n"
                "Please explain your issue. A staff member "
                "will assist you.\n\n"
                "Use the buttons below to manage this ticket."
            )

            await channel.send(
                content=(
                    support_role.mention
                    if support_role else member.mention
                ),
                embed=embed,
                view=TicketControlView()
            )

            await interaction.response.send_message(
                f"Your ticket has been created: {channel.mention}",
                ephemeral=True
            )

        except discord.Forbidden:
            await interaction.response.send_message(
                "I do not have permission to create ticket channels.",
                ephemeral=True
            )

        except discord.HTTPException:
            log.exception("Ticket creation failed.")
            await interaction.response.send_message(
                "Something went wrong creating your ticket.",
                ephemeral=True
            )


class TicketControlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Claim",
        emoji="🙋",
        style=discord.ButtonStyle.success,
        custom_id="rss_claim_ticket"
    )
    async def claim_ticket(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        if not interaction.guild:
            return

        if not isinstance(interaction.user, discord.Member):
            return

        if not (
            interaction.user.guild_permissions.manage_channels
            or interaction.user.guild_permissions.administrator
        ):
            return await interaction.response.send_message(
                "Only staff can claim tickets.",
                ephemeral=True
            )

        with db() as con:
            row = con.execute(
                "SELECT claimed_by FROM tickets WHERE channel_id=?",
                (interaction.channel_id,)
            ).fetchone()

            if not row:
                return await interaction.response.send_message(
                    "This is not a registered ticket.",
                    ephemeral=True
                )

            if row["claimed_by"]:
                return await interaction.response.send_message(
                    "This ticket has already been claimed.",
                    ephemeral=True
                )

            con.execute(
                "UPDATE tickets SET claimed_by=? WHERE channel_id=?",
                (interaction.user.id, interaction.channel_id)
            )
            con.commit()

        await interaction.response.send_message(
            f"This ticket has been claimed by {interaction.user.mention}."
        )

    @discord.ui.button(
        label="Close",
        emoji="🔒",
        style=discord.ButtonStyle.danger,
        custom_id="rss_close_ticket"
    )
    async def close_ticket(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        if not interaction.guild:
            return

        if not isinstance(interaction.user, discord.Member):
            return

        with db() as con:
            row = con.execute(
                "SELECT opener_id FROM tickets WHERE channel_id=?",
                (interaction.channel_id,)
            ).fetchone()

        if not row:
            return await interaction.response.send_message(
                "This ticket is not registered.",
                ephemeral=True
            )

        is_opener = interaction.user.id == row["opener_id"]
        is_staff = (
            interaction.user.guild_permissions.manage_channels
            or interaction.user.guild_permissions.administrator
        )

        if not is_opener and not is_staff:
            return await interaction.response.send_message(
                "Only the ticket opener or staff can close this ticket.",
                ephemeral=True
            )

        await interaction.response.send_message(
            "This ticket will close in 5 seconds."
        )

        await asyncio.sleep(5)

        with db() as con:
            con.execute(
                "DELETE FROM tickets WHERE channel_id=?",
                (interaction.channel_id,)
            )
            con.commit()

        try:
            await interaction.channel.delete(
                reason="Ticket closed"
            )
        except discord.HTTPException:
            log.exception("Could not delete ticket channel.")


# =====================================================
# BOT SETUP
# =====================================================

class RSSBot(commands.Bot):
    async def setup_hook(self):
        init_db()

        self.add_view(VerifyView())
        self.add_view(TicketPanelView())
        self.add_view(TicketControlView())

        try:
            await self.load_extension("staff_tools")
            log.info("Staff tools extension loaded.")
        except Exception:
            log.exception(
                "Could not load staff_tools extension. "
                "The main bot will continue starting."
            )

        try:
            await self.tree.sync()
            log.info("Slash commands synced.")
        except discord.HTTPException:
            log.exception("Could not sync slash commands.")


intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True

bot = RSSBot(
    command_prefix="!",
    intents=intents
)


# =====================================================
# STARTUP AND SERVER EVENTS
# =====================================================

@bot.event
async def on_ready():
    log.info("Logged in as %s (%s)", bot.user, bot.user.id)
    log.info("Connected to %s servers.", len(bot.guilds))


@bot.event
async def on_guild_join(guild):
    owner = guild.owner

    if not owner:
        return

    message = (
        f"Thanks for adding RSS League Bot to **{guild.name}**!\n\n"
        "🏆 **UEFA CONFERENCE LEAGUE | RSS 4v4**\n\n"
        "🌍 Official recruitment and club registration.\n\n"
        "**For clubs:**\n"
        "- Register your club.\n"
        "- Bring your organisation into the competition.\n"
        "- Give your players an opportunity to represent your club.\n\n"
        "**For individual players:**\n"
        "- Find a club to join.\n"
        "- Connect with club representatives.\n\n"
        "**Join us today:**\n"
        "https://discord.gg/68ZC9u7btY\n\n"
        "🏆 UEFA CONFERENCE LEAGUE"
    )

    try:
        await owner.send(message)
    except discord.HTTPException:
        log.info("Could not DM the server owner.")


@bot.event
async def on_member_join(member):
    await send_log(
        member.guild,
        "Member Joined",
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
            "Possible Join Raid",
            f"{len(recent[member.guild.id])} members joined "
            "within 20 seconds.",
            discord.Color.orange()
        )


@bot.event
async def on_member_remove(member):
    await send_log(
        member.guild,
        "Member Left",
        f"{member} (`{member.id}`) left the server."
    )


# =====================================================
# AUTOMOD
# =====================================================

@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return

    if isinstance(message.author, discord.Member):
        automod_enabled = get_setting(
            message.guild.id,
            "automod",
            "on"
        )

        if automod_enabled == "on":
            now = time.time()
            spam = getattr(bot, "_message_times", {})
            key = (message.guild.id, message.author.id)

            spam.setdefault(key, [])
            spam[key] = [
                stamp for stamp in spam[key]
                if now - stamp < 7
            ]
            spam[key].append(now)
            bot._message_times = spam

            too_many_messages = len(spam[key]) >= 6
            too_many_mentions = (
                len(message.mentions) >= 6
                or len(message.role_mentions) >= 6
            )

            if too_many_messages or too_many_mentions:
                try:
                    await message.delete()

                    await message.author.timeout(
                        timedelta(minutes=1),
                        reason="RSS League AutoMod: spam or mass mentions"
                    )

                    await send_log(
                        message.guild,
                        "AutoMod Action",
                        f"**Member:** {message.author.mention}\n"
                        "**Action:** Message deleted and 1-minute timeout.\n"
                        "**Reason:** Spam or mass mentions.",
                        discord.Color.orange()
                    )

                except discord.Forbidden:
                    log.warning("AutoMod lacks permission.")

                except discord.HTTPException:
                    log.exception("AutoMod action failed.")

                return

    await bot.process_commands(message)


# =====================================================
# THREAD PROTECTION
# =====================================================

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
    except discord.HTTPException:
        log.exception("Could not delete unauthorised thread.")

    punishment = get_setting(
        guild.id,
        "thread_punishment",
        "timeout"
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
                    await creator.timeout(
                        timedelta(hours=24),
                        reason="Unauthorised thread creation"
                    )
            else:
                await creator.timeout(
                    timedelta(hours=24),
                    reason="Unauthorised thread creation"
                )

        except discord.HTTPException:
            log.exception("Could not punish thread creator.")

    await send_log(
        guild,
        "Unauthorised Thread Deleted",
        f"**Thread:** {thread.name}\n"
        f"**Channel:** {parent.mention}\n"
        f"**Creator:** {creator.mention if creator else 'Unknown'}\n"
        f"**Action:** {punishment}",
        discord.Color.orange()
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
    with db() as con:
        con.execute(
            "INSERT INTO warnings "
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
        con.commit()

    embed = make_embed(
        "Member Warned",
        member_details(member)
        + f"\n**Moderator:** {interaction.user.mention}"
        + f"\n**Reason:** {reason}",
        discord.Color.yellow()
    )

    await interaction.response.send_message(embed=embed)

    await send_log(
        interaction.guild,
        "Member Warned",
        embed.description,
        discord.Color.yellow()
    )


@bot.tree.command(name="warnings", description="View a member's warnings.")
@app_commands.checks.has_permissions(moderate_members=True)
async def warnings(
    interaction: discord.Interaction,
    member: discord.Member
):
    with db() as con:
        rows = con.execute(
            "SELECT reason, created_at, moderator_id "
            "FROM warnings WHERE guild_id=? AND user_id=? "
            "ORDER BY id DESC LIMIT 10",
            (interaction.guild.id, member.id)
        ).fetchall()

    if not rows:
        return await interaction.response.send_message(
            "No warnings found for this member.",
            ephemeral=True
        )

    description = "\n\n".join(
        f"**{index}.** {row['reason']}\n"
        f"Moderator: <@{row['moderator_id']}>\n"
        f"Date: {row['created_at']}"
        for index, row in enumerate(rows, 1)
    )

    await interaction.response.send_message(
        embed=make_embed(
            f"Warnings • {member}",
            description,
            discord.Color.orange()
        ),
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
            + f"\n**Duration:** {minutes} minutes"
            + f"\n**Reason:** {reason}",
            discord.Color.orange()
        )

        await interaction.response.send_message(embed=embed)

        await send_log(
            interaction.guild,
            "Member Timed Out",
            embed.description,
            discord.Color.orange()
        )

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

        description = (
            member_details(member)
            + f"\n**Moderator:** {interaction.user.mention}"
            + f"\n**Reason:** {reason}"
        )

        await interaction.response.send_message(
            embed=make_embed(
                "Member Kicked",
                description,
                discord.Color.orange()
            )
        )

        await send_log(
            interaction.guild,
            "Member Kicked",
            description,
            discord.Color.orange()
        )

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

        description = (
            member_details(member)
            + f"\n**Moderator:** {interaction.user.mention}"
            + f"\n**Reason:** {reason}"
        )

        await interaction.response.send_message(
            embed=make_embed(
                "Member Banned",
                description,
                discord.Color.red()
            )
        )

        await send_log(
            interaction.guild,
            "Member Banned",
            description,
            discord.Color.red()
        )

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
# AUTOMOD CONFIGURATION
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
        status.value
    )

    await interaction.response.send_message(
        embed=make_embed(
            "AutoMod Updated",
            f"AutoMod is now **{status.value.upper()}**."
        )
    )


# =====================================================
# MODERATION LOG CONFIGURATION
# =====================================================

@bot.tree.command(name="setmodlog", description="Set the moderation log channel.")
@app_commands.checks.has_permissions(administrator=True)
async def setmodlog(
    interaction: discord.Interaction,
    channel: discord.TextChannel
):
    set_setting(
        interaction.guild.id,
        "modlog_channel",
        channel.id
    )

    await interaction.response.send_message(
        f"Moderation logs will now be sent to {channel.mention}.",
        ephemeral=True
    )


# =====================================================
# THREAD CONFIGURATION
# =====================================================

@bot.tree.command(name="thread_allow", description="Allow threads in a channel.")
@app_commands.checks.has_permissions(administrator=True)
async def thread_allow(
    interaction: discord.Interaction,
    channel: discord.TextChannel
):
    with db() as con:
        con.execute(
            "INSERT OR IGNORE INTO thread_allowed_channels "
            "(guild_id, channel_id) VALUES (?, ?)",
            (interaction.guild.id, channel.id)
        )
        con.commit()

    await interaction.response.send_message(
        f"Threads are now allowed in {channel.mention}.",
        ephemeral=True
    )


@bot.tree.command(name="thread_block", description="Block threads in a channel.")
@app_commands.checks.has_permissions(administrator=True)
async def thread_block(
    interaction: discord.Interaction,
    channel: discord.TextChannel
):
    with db() as con:
        con.execute(
            "DELETE FROM thread_allowed_channels "
            "WHERE guild_id=? AND channel_id=?",
            (interaction.guild.id, channel.id)
        )
        con.commit()

    await interaction.response.send_message(
        f"Threads are now blocked in {channel.mention}.",
        ephemeral=True
    )


@bot.tree.command(name="thread_punishment", description="Set the thread punishment.")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.choices(action=[
    app_commands.Choice(name="Timeout", value="timeout"),
    app_commands.Choice(name="Mute Role", value="mute")
])
async def thread_punishment(
    interaction: discord.Interaction,
    action: app_commands.Choice[str]
):
    set_setting(
        interaction.guild.id,
        "thread_punishment",
        action.value
    )

    await interaction.response.send_message(
        f"Thread punishment set to **{action.name}**.",
        ephemeral=True
    )


@bot.tree.command(name="setmuterole", description="Set the mute role.")
@app_commands.checks.has_permissions(administrator=True)
async def setmuterole(
    interaction: discord.Interaction,
    role: discord.Role
):
    set_setting(
        interaction.guild.id,
        "mute_role",
        role.id
    )

    await interaction.response.send_message(
        f"Mute role set to {role.mention}.",
        ephemeral=True
    )


# =====================================================
# VERIFICATION CONFIGURATION
# =====================================================

@bot.tree.command(name="verifypanel", description="Post a verification panel.")
@app_commands.checks.has_permissions(administrator=True)
async def verifypanel(
    interaction: discord.Interaction,
    role: discord.Role
):
    set_setting(
        interaction.guild.id,
        "verified_role",
        role.id
    )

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
# TICKET CONFIGURATION
# =====================================================

@bot.tree.command(name="ticketsetup", description="Configure the ticket system.")
@app_commands.checks.has_permissions(administrator=True)
async def ticketsetup(
    interaction: discord.Interaction,
    category: discord.CategoryChannel,
    support_role: discord.Role
):
    set_setting(
        interaction.guild.id,
        "ticket_category",
        category.id
    )

    set_setting(
        interaction.guild.id,
        "ticket_support_role",
        support_role.id
    )

    await interaction.response.send_message(
        "Ticket system configured successfully.",
        ephemeral=True
    )


@bot.tree.command(name="ticketpanel", description="Post the support ticket panel.")
@app_commands.checks.has_permissions(administrator=True)
async def ticketpanel(interaction: discord.Interaction):
    if not get_setting(interaction.guild.id, "ticket_support_role"):
        return await interaction.response.send_message(
            "Run `/ticketsetup` first to configure the ticket system.",
            ephemeral=True
        )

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
# SLASH COMMAND ERROR HANDLER
# =====================================================

@bot.tree.error
async def command_error(interaction, error):
    if isinstance(error, app_commands.MissingPermissions):
        message = "You do not have permission to use this command."

    elif isinstance(error, app_commands.CommandOnCooldown):
        message = "Please wait before using this command again."

    else:
        log.exception(
            "Slash command error",
            exc_info=error
        )
        message = "Something went wrong. Check the bot console."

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


# =====================================================
# START BOT
# =====================================================

if not TOKEN:
    raise RuntimeError(
        "DISCORD_TOKEN is missing. Set it in your hosting environment."
    )

bot.run(TOKEN)
t()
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
