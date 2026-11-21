
import os
import re
import time
import sqlite3
import datetime
from collections import defaultdict, deque

import discord
from discord.ext import commands
from discord import app_commands

# ================= CONFIGURATION =================

TOKEN = os.getenv("BOT_TOKEN")
DB_PATH = os.getenv("DATABASE_PATH", "rss_league_bot.db")

BAD_WORDS = {
    "fuck", "fucking", "fucked", "shit", "bullshit",
    "bitch", "bastard", "asshole", "motherfucker", "cunt"
}

WORD_PATTERN = re.compile(
    r"(?<!\w)(" + "|".join(
        re.escape(w) for w in sorted(BAD_WORDS, key=len, reverse=True)
    ) + r")(?!\w)",
    re.IGNORECASE
)

LINK_PATTERN = re.compile(
    r"(https?://|www\.|discord\.gg/|discord(?:app)?\.com/invite/|"
    r"\b[a-z0-9-]+\.(?:com|net|org|gg|io|tv|co|uk|me|xyz|app|dev)\b)",
    re.IGNORECASE
)

SPAM_COUNT = 5
SPAM_WINDOW = 6
MENTION_LIMIT = 5
DUPLICATE_COUNT = 3
DUPLICATE_WINDOW = 30

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.messages = True
intents.message_content = True
intents.moderation = True

bot = commands.Bot(command_prefix="!", intents=intents)

message_times = defaultdict(deque)
duplicate_messages = defaultdict(deque)
nuke_actions = defaultdict(deque)


# ================= DATABASE =================

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                guild_id INTEGER PRIMARY KEY,
                automod_enabled INTEGER DEFAULT 1,
                log_channel_id INTEGER,
                verified_role_id INTEGER
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS strikes (
                guild_id INTEGER,
                user_id INTEGER,
                count INTEGER DEFAULT 0,
                PRIMARY KEY (guild_id, user_id)
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS cases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER,
                user_id INTEGER,
                moderator_id INTEGER,
                action TEXT,
                reason TEXT,
                created_at TEXT
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS tickets (
                channel_id INTEGER PRIMARY KEY,
                guild_id INTEGER,
                owner_id INTEGER
            )
        """)


def setting(guild_id, field):
    allowed = {
        "automod_enabled", "log_channel_id", "verified_role_id"
    }
    if field not in allowed:
        return None

    with db() as con:
        con.execute(
            "INSERT OR IGNORE INTO settings (guild_id) VALUES (?)",
            (guild_id,)
        )
        row = con.execute(
            f"SELECT {field} FROM settings WHERE guild_id=?",
            (guild_id,)
        ).fetchone()
        return row[field]


def set_setting(guild_id, field, value):
    allowed = {
        "automod_enabled", "log_channel_id", "verified_role_id"
    }
    if field not in allowed:
        return

    with db() as con:
        con.execute(
            "INSERT OR IGNORE INTO settings (guild_id) VALUES (?)",
            (guild_id,)
        )
        con.execute(
            f"UPDATE settings SET {field}=? WHERE guild_id=?",
            (value, guild_id)
        )


def add_case(guild_id, user_id, moderator_id, action, reason):
    with db() as con:
        cur = con.execute("""
            INSERT INTO cases
            (guild_id,user_id,moderator_id,action,reason,created_at)
            VALUES (?,?,?,?,?,?)
        """, (
            guild_id,
            user_id,
            moderator_id,
            action,
            reason,
            datetime.datetime.now(datetime.timezone.utc).isoformat()
        ))
        return cur.lastrowid


def add_strike(guild_id, user_id):
    with db() as con:
        con.execute("""
            INSERT INTO strikes (guild_id,user_id,count)
            VALUES (?,?,1)
            ON CONFLICT(guild_id,user_id)
            DO UPDATE SET count=count+1
        """, (guild_id, user_id))

        row = con.execute("""
            SELECT count FROM strikes
            WHERE guild_id=? AND user_id=?
        """, (guild_id, user_id)).fetchone()

        return row["count"]


async def modlog(guild, message):
    channel_id = setting(guild.id, "log_channel_id")
    channel = guild.get_channel(channel_id) if channel_id else None

    if channel:
        try:
            await channel.send(message)
        except discord.HTTPException:
            pass


# ================= AUTOMOD PUNISHMENTS =================

async def punish(message, reason):
    guild = message.guild
    member = message.author

    strike = add_strike(guild.id, member.id)

    try:
        await message.delete()
    except discord.HTTPException:
        pass

    action = "Warning"

    try:
        if strike == 1:
            action = "Warning"
            await message.channel.send(
                f"⚠️ {member.mention}, warning 1/2!\n"
                f"Reason: {reason}",
                delete_after=8
            )

        elif strike == 2:
            action = "25-minute timeout"
            await member.timeout(
                datetime.timedelta(minutes=25),
                reason=f"RSS League AutoMod: {reason}"
            )
            await message.channel.send(
                f"⏳ {member.mention} received a 25-minute timeout!",
                delete_after=8
            )

        elif strike == 3:
            action = "Kick"
            await member.kick(
                reason=f"RSS League AutoMod: {reason}"
            )
            await message.channel.send(
                f"👢 {member} was kicked after repeated offences.",
                delete_after=8
            )

        else:
            action = "Ban"
            await guild.ban(
                member,
                reason="RSS League AutoMod: repeated offences after returning"
            )
            await message.channel.send(
                f"🔨 {member} was banned after returning and breaking the rules again.",
                delete_after=8
            )

    except discord.Forbidden:
        action += " FAILED: check bot permissions and role position"

    except discord.HTTPException as error:
        action += f" FAILED: {error}"

    add_case(
        guild.id,
        member.id,
        bot.user.id,
        "AutoMod",
        f"Strike {strike}: {reason}. Result: {action}"
    )

    await modlog(
        guild,
        f"🛡️ **RSS League AutoMod**\n"
        f"Member: {member.mention}\n"
        f"Reason: {reason}\n"
        f"Strike: {strike}\n"
        f"Punishment: {action}"
    )


async def check_automod(message):
    guild = message.guild
    member = message.author

    if not setting(guild.id, "automod_enabled"):
        return

    if not isinstance(member, discord.Member):
        return

    if member.bot:
        return

    if (
        member.guild_permissions.administrator
        or member.guild_permissions.manage_messages
    ):
        return

    content = message.content or ""
    reason = None

    if LINK_PATTERN.search(content):
        reason = "Links and external platform URLs are not allowed."

    elif WORD_PATTERN.search(content):
        reason = "Swearing is not allowed."

    elif len(message.mentions) >= MENTION_LIMIT:
        reason = "Mention spam is not allowed."

    else:
        now = time.monotonic()
        key = (guild.id, member.id)

        times = message_times[key]
        times.append(now)

        while times and now - times[0] > SPAM_WINDOW:
            times.popleft()

        if len(times) >= SPAM_COUNT:
            times.clear()
            reason = "Message spam is not allowed."

        else:
            text = re.sub(r"\s+", " ", content.lower()).strip()

            if text:
                duplicates = duplicate_messages[key]
                duplicates.append((now, text))

                while duplicates and now - duplicates[0][0] > DUPLICATE_WINDOW:
                    duplicates.popleft()

                count = sum(
                    1 for _, old_text in duplicates if old_text == text
                )

                if count >= DUPLICATE_COUNT:
                    duplicates.clear()
                    reason = "Repeated messages are not allowed."

    if reason:
        await punish(message, reason)


@bot.event
async def on_message(message):
    if message.guild and not message.author.bot:
        await check_automod(message)

    await bot.process_commands(message)


# ================= VERIFICATION =================

class VerifyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Verify",
        style=discord.ButtonStyle.success,
        custom_id="rssleague_verify"
    )
    async def verify(self, interaction, button):
        role_id = setting(
            interaction.guild.id, "verified_role_id"
        )

        role = interaction.guild.get_role(role_id) if role_id else None

        if not role:
            await interaction.response.send_message(
                "Verification is not configured. Ask an administrator to run /setup.",
                ephemeral=True
            )
            return

        try:
            await interaction.user.add_roles(
                role,
                reason="Member verification"
            )
            await interaction.response.send_message(
                "✅ You are now verified!",
                ephemeral=True
            )

        except discord.Forbidden:
            await interaction.response.send_message(
                "I cannot assign the Verified role. Check my role position.",
                ephemeral=True
            )


# ================= TICKETS =================

class TicketCloseView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Close Ticket",
        style=discord.ButtonStyle.danger,
        custom_id="rssleague_close_ticket"
    )
    async def close(self, interaction, button):
        with db() as con:
            row = con.execute(
                "SELECT owner_id FROM tickets WHERE channel_id=?",
                (interaction.channel.id,)
            ).fetchone()

        is_owner = row and row["owner_id"] == interaction.user.id
        is_staff = interaction.user.guild_permissions.manage_channels

        if not (is_owner or is_staff):
            await interaction.response.send_message(
                "Only the ticket owner or staff can close this ticket.",
                ephemeral=True
            )
            return

        await interaction.response.send_message("Closing ticket...")

        with db() as con:
            con.execute(
                "DELETE FROM tickets WHERE channel_id=?",
                (interaction.channel.id,)
            )

        await interaction.channel.delete()


class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Create Ticket",
        style=discord.ButtonStyle.success,
        custom_id="rssleague_create_ticket"
    )
    async def create(self, interaction, button):
        guild = interaction.guild

        with db() as con:
            row = con.execute(
                "SELECT channel_id FROM tickets WHERE guild_id=? AND owner_id=?",
                (guild.id, interaction.user.id)
            ).fetchone()

        if row and guild.get_channel(row["channel_id"]):
            await interaction.response.send_message(
                f"You already have a ticket: <#{row['channel_id']}>",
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
            )
        }

        if guild.me:
            overwrites[guild.me] = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                manage_channels=True
            )

        support = discord.utils.get(guild.roles, name="Support Team")

        if support:
            overwrites[support] = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True
            )

        channel = await guild.create_text_channel(
            f"ticket-{interaction.user.id}",
            overwrites=overwrites,
            topic=f"Ticket owner: {interaction.user.id}"
        )

        with db() as con:
            con.execute(
                "INSERT OR REPLACE INTO tickets VALUES (?,?,?)",
                (channel.id, guild.id, interaction.user.id)
            )

        await channel.send(
            f"{interaction.user.mention}, how can our Support Team help?",
            view=TicketCloseView()
        )

        await interaction.response.send_message(
            f"Your ticket is ready: {channel.mention}",
            ephemeral=True
        )


# ================= ONE-BY-ONE SETUP =================

class SetupWizard(discord.ui.View):
    def __init__(self, owner_id):
        super().__init__(timeout=300)
        self.owner_id = owner_id
        self.step = 0

        self.pages = [
            ("Welcome", "Welcome to RSS League Bot setup."),
            ("Moderation", "I will create a private #mod-logs channel."),
            ("Verification", "I will create a #verify channel and Verified role."),
            ("AutoMod", "AutoMod will be activated."),
        ]

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Only the administrator who started setup can use this.",
                ephemeral=True
            )
            return False

        return True

    @discord.ui.button(
        label="Next",
        style=discord.ButtonStyle.primary
    )
    async def next(self, interaction, button):
        self.step += 1

        if self.step < len(self.pages):
            title, description = self.pages[self.step]

            await interaction.response.edit_message(
                content=f"**Setup — {title}**\n{description}",
                view=self
            )
            return

        guild = interaction.guild
        me = guild.me

        if (
            not me
            or not me.guild_permissions.manage_channels
            or not me.guild_permissions.manage_roles
        ):
            await interaction.response.edit_message(
                content="Setup failed. Give the bot Manage Channels and Manage Roles, then try again.",
                view=None
            )
            return

        try:
            log_channel = discord.utils.get(
                guild.text_channels, name="mod-logs"
            )

            if not log_channel:
                overwrites = {
                    guild.default_role: discord.PermissionOverwrite(
                        view_channel=False
                    ),
                    me: discord.PermissionOverwrite(
                        view_channel=True,
                        send_messages=True,
                        read_message_history=True
                    )
                }

                for role in guild.roles:
                    if (
                        role.permissions.administrator
                        or role.permissions.manage_guild
                    ):
                        overwrites[role] = discord.PermissionOverwrite(
                            view_channel=True,
                            send_messages=True,
                            read_message_history=True
                        )

                log_channel = await guild.create_text_channel(
                    "mod-logs",
                    overwrites=overwrites
                )

            verify_channel = discord.utils.get(
                guild.text_channels, name="verify"
            )

            if not verify_channel:
                verify_channel = await guild.create_text_channel("verify")

            verified_role = discord.utils.get(
                guild.roles, name="Verified"
            )

            if not verified_role:
                verified_role = await guild.create_role(name="Verified")

            set_setting(guild.id, "log_channel_id", log_channel.id)
            set_setting(guild.id, "verified_role_id", verified_role.id)
            set_setting(guild.id, "automod_enabled", 1)

            await verify_channel.send(
                "**Welcome! Verify to access the server.**",
                view=VerifyView()
            )

            await interaction.response.edit_message(
                content=(
                    "✅ **Setup complete!**\n\n"
                    f"Mod logs: {log_channel.mention}\n"
                    f"Verification: {verify_channel.mention}\n"
                    f"Verified role: {verified_role.mention}\n"
                    "AutoMod: ON\n\n"
                    "Configure your other channels so unverified members "
                    "cannot access them. Put the bot role above Verified."
                ),
                view=None
            )

            await modlog(guild, "✅ RSS League Bot setup completed.")

        except discord.Forbidden:
            await interaction.response.edit_message(
                content="Setup failed. Check my Manage Channels and Manage Roles permissions.",
                view=None
            )

    @discord.ui.button(
        label="Cancel",
        style=discord.ButtonStyle.secondary
    )
    async def cancel(self, interaction, button):
        await interaction.response.edit_message(
            content="Setup cancelled.",
            view=None
        )


# ================= ANTI-NUKE MONITORING =================

async def inspect_audit(guild, action, label):
    try:
        async for entry in guild.audit_logs(
            limit=6,
            action=action
        ):
            age = (
                discord.utils.utcnow() - entry.created_at
            ).total_seconds()

            if age > 12:
                continue

            actor = entry.user

            if (
                not isinstance(actor, discord.Member)
                or actor.bot
                or actor.id == guild.owner_id
            ):
                return

            key = (guild.id, actor.id)
            now = time.monotonic()
            events = nuke_actions[key]
            events.append(now)

            while events and now - events[0] > 10:
                events.popleft()

            if len(events) >= 3:
                events.clear()

                await modlog(
                    guild,
                    f"🚨 **ANTI-NUKE ALERT**\n"
                    f"Member: {actor.mention}\n"
                    f"Action: {label}\n"
                    "Three destructive actions detected within 10 seconds. "
                    "Staff should investigate immediately."
                )

            return

    except (discord.Forbidden, discord.HTTPException):
        pass


@bot.event
async def on_guild_channel_delete(channel):
    await inspect_audit(
        channel.guild,
        discord.AuditLogAction.channel_delete,
        "Channel deletion"
    )


@bot.event
async def on_guild_role_delete(role):
    await inspect_audit(
        role.guild,
        discord.AuditLogAction.role_delete,
        "Role deletion"
    )


@bot.event
async def on_member_ban(guild, user):
    await inspect_audit(
        guild,
        discord.AuditLogAction.ban,
        "Member ban"
    )


@bot.event
async def on_member_remove(member):
    await inspect_audit(
        member.guild,
        discord.AuditLogAction.kick,
        "Member kick"
    )


# ================= WELCOME DM =================

@bot.event
async def on_guild_join(guild):
    try:
        owner = guild.owner or await guild.fetch_member(guild.owner_id)

        await owner.send(
            f"Hello! ❤️ Thank you for adding **RSS League Bot** "
            f"to **{guild.name}**!\n\n"
            "To configure your server, use `/setup`.\n"
            "To control automatic moderation, use `/automod`."
        )

    except (discord.Forbidden, discord.HTTPException):
        print(f"Could not DM owner of {guild.name}.")


# ================= STARTUP =================

@bot.event
async def on_ready():
    init_db()

    bot.add_view(VerifyView())
    bot.add_view(TicketPanelView())
    bot.add_view(TicketCloseView())

    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as error:
        print("Command sync error:", error)

    print(f"RSS League Bot online as {bot.user}")


# ================= STAFF COMMANDS =================

@bot.tree.command(name="setup", description="Start the server setup wizard")
@app_commands.checks.has_permissions(administrator=True)
async def setup(interaction):
    view = SetupWizard(interaction.user.id)

    await interaction.response.send_message(
        "**RSS League Bot — Setup**\nWelcome! Press Next to begin.",
        view=view,
        ephemeral=True
    )


@bot.tree.command(name="automod", description="Control automatic moderation")
@app_commands.describe(mode="Turn AutoMod on, off or check status")
@app_commands.choices(mode=[
    app_commands.Choice(name="on", value="on"),
    app_commands.Choice(name="off", value="off"),
    app_commands.Choice(name="status", value="status")
])
@app_commands.checks.has_permissions(administrator=True)
async def automod(interaction, mode: app_commands.Choice[str]):
    if mode.value == "status":
        state = "ON" if setting(
            interaction.guild.id, "automod_enabled"
        ) else "OFF"

        await interaction.response.send_message(
            f"AutoMod is currently **{state}**.",
            ephemeral=True
        )
        return

    set_setting(
        interaction.guild.id,
        "automod_enabled",
        1 if mode.value == "on" else 0
    )

    await interaction.response.send_message(
        f"✅ AutoMod is now **{mode.value.upper()}**."
    )

    await modlog(
        interaction.guild,
        f"AutoMod switched {mode.value.upper()} by {interaction.user.mention}."
    )


@bot.tree.command(name="warn", description="Warn a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def warn(interaction, member: discord.Member, reason: str):
    case = add_case(
        interaction.guild.id,
        member.id,
        interaction.user.id,
        "Warning",
        reason
    )

    await interaction.response.send_message(
        f"⚠️ {member.mention} has been warned. Case #{case}."
    )

    await modlog(
        interaction.guild,
        f"Warning: {member.mention}\nModerator: {interaction.user.mention}\nReason: {reason}"
    )


@bot.tree.command(name="warnings", description="View a member's moderation history")
@app_commands.checks.has_permissions(moderate_members=True)
async def warnings(interaction, member: discord.Member):
    with db() as con:
        rows = con.execute("""
            SELECT id, action, reason, created_at
            FROM cases
            WHERE guild_id=? AND user_id=?
            ORDER BY id DESC LIMIT 10
        """, (interaction.guild.id, member.id)).fetchall()

    if not rows:
        await interaction.response.send_message(
            "No moderation history found.",
            ephemeral=True
        )
        return

    lines = [
        f"**#{r['id']} — {r['action']}**: {r['reason']}"
        for r in rows
    ]

    await interaction.response.send_message(
        "\n".join(lines),
        ephemeral=True
    )


@bot.tree.command(name="clearwarnings", description="Reset AutoMod strikes")
@app_commands.checks.has_permissions(administrator=True)
async def clearwarnings(interaction, member: discord.Member):
    with db() as con:
        con.execute(
            "DELETE FROM strikes WHERE guild_id=? AND user_id=?",
            (interaction.guild.id, member.id)
        )

    await interaction.response.send_message(
        f"✅ AutoMod strikes reset for {member.mention}.",
        ephemeral=True
    )


@bot.tree.command(name="timeout", description="Manually timeout a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout(
    interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 40320],
    reason: str = "No reason provided"
):
    await member.timeout(
        datetime.timedelta(minutes=minutes),
        reason=reason
    )

    add_case(
        interaction.guild.id,
        member.id,
        interaction.user.id,
        "Timeout",
        reason
    )

    await interaction.response.send_message(
        f"⏳ {member.mention} timed out for {minutes} minutes."
    )


@bot.tree.command(name="untimeout", description="Remove a member's timeout")
@app_commands.checks.has_permissions(moderate_members=True)
async def untimeout(interaction, member: discord.Member):
    await member.timeout(None, reason="Timeout removed by staff")

    await interaction.response.send_message(
        f"✅ Timeout removed for {member.mention}."
    )


@bot.tree.command(name="kick", description="Kick a member")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(interaction, member: discord.Member, reason: str = "No reason provided"):
    await member.kick(reason=reason)

    add_case(
        interaction.guild.id,
        member.id,
        interaction.user.id,
        "Kick",
        reason
    )

    await interaction.response.send_message(
        f"👢 Kicked {member}."
    )


@bot.tree.command(name="ban", description="Ban a member")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction, member: discord.Member, reason: str = "No reason provided"):
    await member.ban(reason=reason)

    add_case(
        interaction.guild.id,
        member.id,
        interaction.user.id,
        "Ban",
        reason
    )

    await interaction.response.send_message(
        f"🔨 Banned {member}."
    )


@bot.tree.command(name="unban", description="Unban a user by Discord ID")
@app_commands.checks.has_permissions(ban_members=True)
async def unban(interaction, user_id: str, reason: str = "No reason provided"):
    if not user_id.isdigit():
        await interaction.response.send_message(
            "Enter a valid numeric Discord ID.",
            ephemeral=True
        )
        return

    user = await bot.fetch_user(int(user_id))
    await interaction.guild.unban(user, reason=reason)

    await interaction.response.send_message(
        f"✅ Unbanned {user}."
    )


@bot.tree.command(name="purge", description="Delete recent messages")
@app_commands.checks.has_permissions(manage_messages=True)
async def purge(interaction, amount: app_commands.Range[int, 1, 100]):
    await interaction.response.defer(ephemeral=True)

    deleted = await interaction.channel.purge(limit=amount)

    await interaction.followup.send(
        f"🧹 Deleted {len(deleted)} messages.",
        ephemeral=True
    )


@bot.tree.command(name="slowmode", description="Set channel slowmode")
@app_commands.checks.has_permissions(manage_channels=True)
async def slowmode(interaction, seconds: app_commands.Range[int, 0, 21600]):
    await interaction.channel.edit(slowmode_delay=seconds)

    await interaction.response.send_message(
        f"✅ Slowmode set to {seconds} seconds."
    )


@bot.tree.command(name="lock", description="Lock the current channel")
@app_commands.checks.has_permissions(manage_channels=True)
async def lock(interaction):
    overwrite = interaction.channel.overwrites_for(
        interaction.guild.default_role
    )

    overwrite.send_messages = False

    await interaction.channel.set_permissions(
        interaction.guild.default_role,
        overwrite=overwrite
    )

    await interaction.response.send_message("🔒 Channel locked.")


@bot.tree.command(name="unlock", description="Unlock the current channel")
@app_commands.checks.has_permissions(manage_channels=True)
async def unlock(interaction):
    overwrite = interaction.channel.overwrites_for(
        interaction.guild.default_role
    )

    overwrite.send_messages = None

    await interaction.channel.set_permissions(
        interaction.guild.default_role,
        overwrite=overwrite
    )

    await interaction.response.send_message("🔓 Channel unlocked.")


@bot.tree.command(name="setmodlog", description="Set the moderation log channel")
@app_commands.checks.has_permissions(administrator=True)
async def setmodlog(interaction, channel: discord.TextChannel):
    set_setting(
        interaction.guild.id,
        "log_channel_id",
        channel.id
    )

    await interaction.response.send_message(
        f"✅ Moderation logs set to {channel.mention}.",
        ephemeral=True
    )


@bot.tree.command(name="ticketpanel", description="Create the support ticket panel")
@app_commands.checks.has_permissions(administrator=True)
async def ticketpanel(interaction):
    embed = discord.Embed(
        title="RSS League Bot Support",
        description="Press Create Ticket to open a private support channel.",
        color=discord.Color.blurple()
    )

    await interaction.channel.send(
        embed=embed,
        view=TicketPanelView()
    )

    await interaction.response.send_message(
        "✅ Ticket panel posted.",
        ephemeral=True
    )


@bot.tree.command(name="serverinfo", description="Show server information")
async def serverinfo(interaction):
    guild = interaction.guild

    embed = discord.Embed(
        title=guild.name,
        color=discord.Color.blurple()
    )

    embed.add_field(name="Members", value=str(guild.member_count))
    embed.add_field(name="Channels", value=str(len(guild.channels)))
    embed.add_field(name="Roles", value=str(len(guild.roles)))

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )


@bot.tree.command(name="userinfo", description="Show member information")
async def userinfo(interaction, member: discord.Member):
    embed = discord.Embed(
        title=f"User information: {member}",
        color=discord.Color.blurple()
    )

    embed.add_field(name="User ID", value=str(member.id))
    embed.add_field(
        name="Joined server",
        value=discord.utils.format_dt(member.joined_at, style="D")
        if member.joined_at else "Unknown"
    )
    embed.add_field(
        name="Account created",
        value=discord.utils.format_dt(member.created_at, style="D")
    )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )


# ================= ERROR HANDLING =================

@bot.tree.error
async def command_error(interaction, error):
    if isinstance(error, app_commands.MissingPermissions):
        message = "❌ You do not have permission to use this command."
    else:
        print("Command error:", repr(error))
        message = "❌ Command failed. Check bot permissions and hosting logs."

    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        pass


# ================= START BOT =================

if not TOKEN:
    raise RuntimeError(
        "BOT_TOKEN is missing from your hosting environment variables."
    )

init_db()
bot.run(TOKEN)
