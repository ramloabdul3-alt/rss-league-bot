
import discord
from discord.ext import commands
from discord import app_commands
import sqlite3
import re
import time
from collections import defaultdict, deque
from datetime import timedelta

# ==========================================
# RSS LEAGUE BOT — FREE SECURITY EDITION
# Made by Data
# ==========================================

TOKEN = "YOUR_DISCORD_BOT_TOKEN"

intents = discord.Intents.all()
bot = commands.Bot(command_prefix="!", intents=intents)

db = sqlite3.connect("rss_league.db")
db.execute("""
CREATE TABLE IF NOT EXISTS settings (
    guild_id INTEGER PRIMARY KEY,
    log_channel INTEGER,
    verified_role INTEGER,
    automod INTEGER DEFAULT 1,
    welcome_channel INTEGER
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    user_id INTEGER,
    reason TEXT,
    moderator_id INTEGER,
    created_at TEXT
)
""")
db.commit()

spam_tracker = defaultdict(deque)
raid_tracker = defaultdict(deque)
recent_deletions = defaultdict(deque)

# ==========================================
# DATABASE HELPERS
# ==========================================

def get_settings(guild_id):
    row = db.execute(
        "SELECT log_channel, verified_role, automod, welcome_channel "
        "FROM settings WHERE guild_id=?",
        (guild_id,)
    ).fetchone()

    if not row:
        db.execute(
            "INSERT INTO settings (guild_id) VALUES (?)",
            (guild_id,)
        )
        db.commit()
        return (None, None, 1, None)

    return row


def update_setting(guild_id, column, value):
    allowed = {
        "log_channel",
        "verified_role",
        "automod",
        "welcome_channel"
    }
    if column not in allowed:
        return

    get_settings(guild_id)
    db.execute(
        f"UPDATE settings SET {column}=? WHERE guild_id=?",
        (value, guild_id)
    )
    db.commit()


def warning_count(guild_id, user_id):
    return db.execute(
        "SELECT COUNT(*) FROM warnings WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone()[0]


async def send_log(guild, embed):
    settings = get_settings(guild.id)
    channel_id = settings[0]

    if channel_id:
        channel = guild.get_channel(channel_id)
        if channel:
            try:
                await channel.send(embed=embed)
            except discord.HTTPException:
                pass


def make_embed(title, description, color=discord.Color.dark_blue()):
    embed = discord.Embed(
        title=title,
        description=description,
        color=color,
        timestamp=discord.utils.utcnow()
    )
    embed.set_footer(text="RSS League Security • Made by Data")
    return embed


# ==========================================
# MODERATION ACTIONS
# ==========================================

async def automod_punishment(member, reason):
    guild = member.guild

    if member.bot or member.id == guild.owner_id:
        return

    if member.top_role >= guild.me.top_role:
        return

    db.execute(
        "INSERT INTO warnings "
        "(guild_id, user_id, reason, moderator_id, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            guild.id,
            member.id,
            reason,
            bot.user.id,
            discord.utils.utcnow().isoformat()
        )
    )
    db.commit()

    strikes = warning_count(guild.id, member.id)

    try:
        if strikes == 1:
            action = "Warning 1/2"
            color = discord.Color.orange()

        elif strikes == 2:
            await member.timeout(
                timedelta(hours=24),
                reason="RSS League AutoMod: second offence"
            )
            action = "24-hour timeout"
            color = discord.Color.red()

        else:
            await member.ban(
                reason="RSS League AutoMod: third offence"
            )
            action = "Permanent ban"
            color = discord.Color.dark_red()

    except discord.Forbidden:
        action = "Could not punish — check bot permissions and role position"
        color = discord.Color.dark_grey()

    embed = make_embed(
        "AUTOMOD ACTION",
        f"**Member:** {member.mention}\n"
        f"**Violation:** {reason}\n"
        f"**Action:** {action}\n"
        f"**Strike:** {strikes}",
        color
    )

    await send_log(guild, embed)

    try:
        await member.send(embed=embed)
    except discord.HTTPException:
        pass


# ==========================================
# AUTOMOD FILTERS
# ==========================================

BAD_WORDS = {
    "fuck", "fucking", "shit", "bitch",
    "asshole", "motherfucker"
}

LINK_PATTERN = re.compile(
    r"(https?://|www\.|discord\.gg/|discord\.com/invite/)",
    re.IGNORECASE
)


@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        await bot.process_commands(message)
        return

    settings = get_settings(message.guild.id)

    if not settings[2]:
        await bot.process_commands(message)
        return

    member = message.author
    content = message.content.lower()

    if member.guild_permissions.manage_messages:
        await bot.process_commands(message)
        return

    violation = None

    # Swearing filter
    words = set(re.findall(r"[a-zA-Z']+", content))
    if words.intersection(BAD_WORDS):
        violation = "Inappropriate language"

    # Link filter
    if not violation and LINK_PATTERN.search(content):
        violation = "Unauthorised link"

    # Mention spam
    if not violation and (
        len(message.mentions) >= 5 or
        message.mention_everyone
    ):
        violation = "Mention spam"

    # Repeated-message and rapid-message detection
    now = time.time()
    tracker = spam_tracker[(message.guild.id, member.id)]
    tracker.append((now, content))

    while tracker and now - tracker[0][0] > 8:
        tracker.popleft()

    if not violation and len(tracker) >= 6:
        violation = "Rapid message spam"

    if not violation and len(tracker) >= 3:
        recent = [item[1] for item in list(tracker)[-3:]]
        if len(set(recent)) == 1:
            violation = "Repeated messages"

    if violation:
        try:
            await message.delete()
        except discord.HTTPException:
            pass

        await automod_punishment(member, violation)
    else:
        await bot.process_commands(message)


# ==========================================
# WELCOME SYSTEM
# ==========================================

@bot.event
async def on_member_join(member):
    settings = get_settings(member.guild.id)

    channel_id = settings[3]
    if channel_id:
        channel = member.guild.get_channel(channel_id)

        if channel:
            embed = make_embed(
                "WELCOME TO THE SERVER",
                f"Welcome {member.mention}!\n"
                "Please read the rules and enjoy your stay.",
                discord.Color.blue()
            )
            await channel.send(embed=embed)

    # Alert server owner when the bot joins a server
    if member.id == bot.user.id:
        try:
            owner = await bot.fetch_user(member.guild.owner_id)
            await owner.send(
                embed=make_embed(
                    "RSS LEAGUE SECURITY CONNECTED",
                    f"Thanks for adding RSS League Security to **{member.guild.name}**!\n"
                    "Use `/setup` to configure your security settings."
                )
            )
        except discord.HTTPException:
            pass


# ==========================================
# ANTI-NUKE ALERTS
# ==========================================

async def anti_nuke_check(guild, event_name):
    now = time.time()
    tracker = recent_deletions[guild.id]
    tracker.append(now)

    while tracker and now - tracker[0] > 10:
        tracker.popleft()

    if len(tracker) >= 3:
        embed = make_embed(
            "SECURITY ALERT — POSSIBLE NUKE",
            f"**Server:** {guild.name}\n"
            f"**Activity:** {event_name}\n"
            f"**Events:** {len(tracker)} in 10 seconds\n\n"
            "Investigate the server audit log immediately.",
            discord.Color.red()
        )
        await send_log(guild, embed)
        tracker.clear()


@bot.event
async def on_guild_channel_delete(channel):
    await anti_nuke_check(channel.guild, "Multiple channel deletions")


@bot.event
async def on_guild_role_delete(role):
    await anti_nuke_check(role.guild, "Multiple role deletions")


@bot.event
async def on_member_ban(guild, user):
    await anti_nuke_check(guild, "Multiple member bans")


# ==========================================
# SETUP COMMAND
# ==========================================

@bot.tree.command(name="setup", description="Configure RSS League Security")
@app_commands.checks.has_permissions(administrator=True)
async def setup(
    interaction: discord.Interaction,
    log_channel: discord.TextChannel,
    welcome_channel: discord.TextChannel,
    verified_role: discord.Role
):
    update_setting(interaction.guild.id, "log_channel", log_channel.id)
    update_setting(interaction.guild.id, "welcome_channel", welcome_channel.id)
    update_setting(interaction.guild.id, "verified_role", verified_role.id)

    embed = make_embed(
        "SECURITY CONFIGURATION COMPLETE",
        f"**Moderation logs:** {log_channel.mention}\n"
        f"**Welcome channel:** {welcome_channel.mention}\n"
        f"**Verified role:** {verified_role.mention}\n"
        "**AutoMod:** Enabled",
        discord.Color.green()
    )

    await interaction.response.send_message(embed=embed, ephemeral=True)


# ==========================================
# AUTOMOD TOGGLE
# ==========================================

@bot.tree.command(name="automod", description="Enable or disable AutoMod")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.choices(
    mode=[
        app_commands.Choice(name="Enable", value="on"),
        app_commands.Choice(name="Disable", value="off")
    ]
)
async def automod(interaction: discord.Interaction, mode: str):
    enabled = 1 if mode == "on" else 0
    update_setting(interaction.guild.id, "automod", enabled)

    await interaction.response.send_message(
        embed=make_embed(
            "AUTOMOD SETTINGS",
            f"AutoMod is now **{mode.upper()}**.",
            discord.Color.green()
        ),
        ephemeral=True
    )


# ==========================================
# MODERATION COMMANDS
# ==========================================

@bot.tree.command(name="warn", description="Issue a warning")
@app_commands.checks.has_permissions(moderate_members=True)
async def warn(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str
):
    db.execute(
        "INSERT INTO warnings "
        "(guild_id, user_id, reason, moderator_id, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            interaction.guild.id,
            member.id,
            reason,
            interaction.user.id,
            discord.utils.utcnow().isoformat()
        )
    )
    db.commit()

    count = warning_count(interaction.guild.id, member.id)

    embed = make_embed(
        "MODERATION WARNING",
        f"**Member:** {member.mention}\n"
        f"**Moderator:** {interaction.user.mention}\n"
        f"**Reason:** {reason}\n"
        f"**Total warnings:** {count}",
        discord.Color.orange()
    )

    await send_log(interaction.guild, embed)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="warnings", description="View a member's warning history")
@app_commands.checks.has_permissions(moderate_members=True)
async def warnings(interaction: discord.Interaction, member: discord.Member):
    rows = db.execute(
        "SELECT reason, created_at FROM warnings "
        "WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 10",
        (interaction.guild.id, member.id)
    ).fetchall()

    if not rows:
        description = "This member has no recorded warnings."
    else:
        description = "\n".join(
            f"• {reason} — {created_at[:10]}"
            for reason, created_at in rows
        )

    await interaction.response.send_message(
        embed=make_embed(
            f"WARNING HISTORY — {member}",
            description
        ),
        ephemeral=True
    )


@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 40320],
    reason: str
):
    await member.timeout(timedelta(minutes=minutes), reason=reason)

    embed = make_embed(
        "MEMBER TIMEOUT",
        f"**Member:** {member.mention}\n"
        f"**Duration:** {minutes} minutes\n"
        f"**Reason:** {reason}",
        discord.Color.red()
    )

    await send_log(interaction.guild, embed)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="kick", description="Kick a member")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str
):
    await member.kick(reason=reason)

    embed = make_embed(
        "MEMBER KICKED",
        f"**Member:** {member}\n"
        f"**Moderator:** {interaction.user.mention}\n"
        f"**Reason:** {reason}",
        discord.Color.orange()
    )

    await send_log(interaction.guild, embed)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="ban", description="Ban a member")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str
):
    await member.ban(reason=reason)

    embed = make_embed(
        "MEMBER BANNED",
        f"**Member:** {member}\n"
        f"**Moderator:** {interaction.user.mention}\n"
        f"**Reason:** {reason}",
        discord.Color.dark_red()
    )

    await send_log(interaction.guild, embed)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="purge", description="Delete recent messages")
@app_commands.checks.has_permissions(manage_messages=True)
async def purge(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, 1, 100]
):
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)

    await interaction.followup.send(
        f"Deleted **{len(deleted)}** messages.",
        ephemeral=True
    )


# ==========================================
# SERVER INFORMATION
# ==========================================

@bot.tree.command(name="serverinfo", description="View server information")
async def serverinfo(interaction: discord.Interaction):
    guild = interaction.guild

    embed = make_embed(
        "SERVER INFORMATION",
        f"**Name:** {guild.name}\n"
        f"**Owner:** <@{guild.owner_id}>\n"
        f"**Members:** {guild.member_count}\n"
        f"**Channels:** {len(guild.channels)}\n"
        f"**Roles:** {len(guild.roles)}\n"
        f"**Created:** {guild.created_at:%d %B %Y}"
    )

    if guild.icon:
        embed.set_thumbnail(url=guild.icon.url)

    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="userinfo", description="View member information")
async def userinfo(
    interaction: discord.Interaction,
    member: discord.Member
):
    embed = make_embed(
        "MEMBER PROFILE",
        f"**User:** {member.mention}\n"
        f"**ID:** `{member.id}`\n"
        f"**Joined:** {member.joined_at:%d %B %Y}\n"
        f"**Account created:** {member.created_at:%d %B %Y}\n"
        f"**Warnings:** {warning_count(interaction.guild.id, member.id)}"
    )

    embed.set_thumbnail(url=member.display_avatar.url)
    await interaction.response.send_message(embed=embed)


# ==========================================
# VERIFICATION SYSTEM
# ==========================================

class VerifyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Verify Account",
        style=discord.ButtonStyle.success,
        custom_id="rss_verify"
    )
    async def verify(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        settings = get_settings(interaction.guild.id)
        role_id = settings[1]

        if not role_id:
            await interaction.response.send_message(
                "Verification has not been configured.",
                ephemeral=True
            )
            return

        role = interaction.guild.get_role(role_id)

        if not role:
            await interaction.response.send_message(
                "The verified role no longer exists.",
                ephemeral=True
            )
            return

        try:
            await interaction.user.add_roles(role, reason="Server verification")
            await interaction.response.send_message(
                "Verification successful. Welcome!",
                ephemeral=True
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                "I cannot assign that role. Check my role position.",
                ephemeral=True
            )


@bot.tree.command(name="verifypanel", description="Post the verification panel")
@app_commands.checks.has_permissions(administrator=True)
async def verifypanel(interaction: discord.Interaction):
    embed = make_embed(
        "SERVER VERIFICATION",
        "Click the button below to receive the verified role and access the server.",
        discord.Color.blue()
    )

    await interaction.response.send_message(
        embed=embed,
        view=VerifyView()
    )


# ==========================================
# SUPPORT TICKETS
# ==========================================

class TicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Create Support Ticket",
        style=discord.ButtonStyle.primary,
        emoji="🎫",
        custom_id="rss_ticket"
    )
    async def create_ticket(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        guild = interaction.guild
        existing = discord.utils.get(
            guild.text_channels,
            name=f"ticket-{interaction.user.id}"
        )

        if existing:
            await interaction.response.send_message(
                f"You already have a ticket: {existing.mention}",
                ephemeral=True
            )
            return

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
                manage_channels=True
            )
        }

        channel = await guild.create_text_channel(
            f"ticket-{interaction.user.id}",
            overwrites=overwrites,
            reason="Support ticket created"
        )

        embed = make_embed(
            "SUPPORT TICKET OPENED",
            f"Hello {interaction.user.mention}!\n"
            "Please explain your issue. A staff member will assist you."
        )

        await channel.send(embed=embed)
        await interaction.response.send_message(
            f"Your ticket is ready: {channel.mention}",
            ephemeral=True
        )


class CloseTicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Close Ticket",
        style=discord.ButtonStyle.danger,
        custom_id="rss_close_ticket"
    )
    async def close(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        if not interaction.channel.name.startswith("ticket-"):
            await interaction.response.send_message(
                "This is not a ticket channel.",
                ephemeral=True
            )
            return

        if not (
            interaction.user.guild_permissions.manage_channels
            or interaction.channel.name == f"ticket-{interaction.user.id}"
        ):
            await interaction.response.send_message(
                "You cannot close this ticket.",
                ephemeral=True
            )
            return

        await interaction.response.send_message("Ticket closing...")
        await interaction.channel.delete(
            reason=f"Ticket closed by {interaction.user}"
        )


@bot.tree.command(name="ticketpanel", description="Post the support ticket panel")
@app_commands.checks.has_permissions(administrator=True)
async def ticketpanel(interaction: discord.Interaction):
    embed = make_embed(
        "RSS LEAGUE SUPPORT",
        "Need help? Open a private support ticket using the button below.",
        discord.Color.blue()
    )

    await interaction.response.send_message(
        embed=embed,
        view=TicketView()
    )


# ==========================================
# BOT STARTUP
# ==========================================

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")
    print("RSS League Security is online.")
    print("Made by Data")


@bot.event
async def setup_hook():
    bot.add_view(VerifyView())
    bot.add_view(TicketView())
    bot.add_view(CloseTicketView())
    await bot.tree.sync()


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError
):
    if isinstance(error, app_commands.MissingPermissions):
        message = "You do not have permission to use this command."
    elif isinstance(error, app_commands.CommandOnCooldown):
        message = "Please wait before trying again."
    else:
        print(f"Command error: {error}")
        message = "Something went wrong. Check the bot console."

    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


if not TOKEN or TOKEN == "YOUR_DISCORD_BOT_TOKEN":
    raise RuntimeError("Add your Discord bot token to the TOKEN setting.")

bot.run(TOKEN)
