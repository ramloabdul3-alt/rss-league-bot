
import os
import re
import time
import asyncio
import discord
from discord.ext import commands
from discord import app_commands

TOKEN = os.getenv("BOT_TOKEN")

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.messages = True
intents.message_content = True
intents.moderation = True

bot = commands.Bot(command_prefix="!", intents=intents)

# Starter blocked-word list. Add more words here if needed.
BAD_WORDS = {
    "fuck", "fucking", "shit", "bitch", "bastard",
    "asshole", "motherfucker", "cunt"
}

LINK_PATTERN = re.compile(
    r"(https?://|www\.|discord\.gg/|discord\.com/invite/|"
    r"\b[a-z0-9-]+\.(com|net|org|gg|io|tv|co|uk|me|xyz|"
    r"youtube|tiktok|instagram|facebook)\b)",
    re.IGNORECASE
)

message_history = {}
nuke_history = {}
guild_settings = {}
warnings = {}

# ---------------- BASIC HELPERS ----------------

def is_staff(member):
    return (
        member.guild_permissions.administrator
        or member.guild_permissions.manage_messages
    )

async def send_log(guild, message):
    channel_id = guild_settings.get(guild.id, {}).get("log_channel")
    if not channel_id:
        return
    channel = guild.get_channel(channel_id)
    if channel:
        try:
            await channel.send(message)
        except discord.HTTPException:
            pass

# ---------------- WELCOME DM ----------------

@bot.event
async def on_guild_join(guild):
    owner = guild.owner
    if owner:
        try:
            await owner.send(
                f"Hello! Thank you for adding **RSS League Bot** "
                f"to **{guild.name}**! ❤️\n\n"
                "I'm ready to help protect your server.\n"
                "Start setup by using `/setup` in your server."
            )
        except discord.Forbidden:
            pass

# ---------------- AUTOMOD ----------------

@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return

    if isinstance(message.author, discord.Member) and is_staff(message.author):
        await bot.process_commands(message)
        return

    content = message.content.lower()
    reason = None

    if LINK_PATTERN.search(content):
        reason = "Links are not allowed in this server."

    elif any(
        re.search(r"\b" + re.escape(word) + r"\b", content)
        for word in BAD_WORDS
    ):
        reason = "Swearing is not allowed in this server."

    else:
        now = time.time()
        key = (message.guild.id, message.author.id)
        history = message_history.setdefault(key, [])
        history.append(now)
        message_history[key] = [
            stamp for stamp in history if now - stamp < 6
        ]

        if len(message_history[key]) >= 5:
            reason = "Please do not spam messages."

    if reason:
        try:
            await message.delete()
        except discord.Forbidden:
            pass

        key = (message.guild.id, message.author.id)
        warnings.setdefault(key, []).append(reason)

        try:
            await message.channel.send(
                f"{message.author.mention}, {reason}",
                delete_after=6
            )
        except discord.HTTPException:
            pass

        await send_log(
            message.guild,
            f"⚠️ AutoMod: {message.author.mention} — {reason}"
        )

    await bot.process_commands(message)

# ---------------- ANTI-NUKE ----------------
# Detects rapid channel/role deletions and mass bans/kicks.
# Requires the View Audit Log permission.

async def check_nuke(guild, action):
    try:
        async for entry in guild.audit_logs(limit=5, action=action):
            if time.time() - entry.created_at.timestamp() > 8:
                continue

            actor = entry.user
            if not isinstance(actor, discord.Member):
                continue

            if actor.id == guild.owner_id or actor.bot:
                return

            key = (guild.id, actor.id)
            now = time.time()
            history = nuke_history.setdefault(key, [])
            history.append(now)
            nuke_history[key] = [
                stamp for stamp in history if now - stamp < 10
            ]

            if len(nuke_history[key]) >= 3:
                nuke_history[key].clear()

                try:
                    await actor.timeout(
                        discord.utils.utcnow() + discord.timedelta(hours=1),
                        reason="RSS League Bot anti-nuke protection"
                    )
                except Exception:
                    pass

                await send_log(
                    guild,
                    f"🚨 **ANTI-NUKE ALERT**\n"
                    f"Member: {actor.mention}\n"
                    f"Action: {action.name}\n"
                    f"Three destructive actions detected in 10 seconds."
                )
            return
    except (discord.Forbidden, discord.HTTPException):
        pass

@bot.event
async def on_guild_channel_delete(channel):
    await check_nuke(
        channel.guild,
        discord.AuditLogAction.channel_delete
    )

@bot.event
async def on_guild_role_delete(role):
    await check_nuke(
        role.guild,
        discord.AuditLogAction.role_delete
    )

@bot.event
async def on_member_ban(guild, user):
    await check_nuke(guild, discord.AuditLogAction.ban)

@bot.event
async def on_member_remove(member):
    await check_nuke(member.guild, discord.AuditLogAction.kick)

# ---------------- SETUP WIZARD ----------------

class SetupWizard(discord.ui.View):
    def __init__(self, owner_id):
        super().__init__(timeout=180)
        self.owner_id = owner_id
        self.step = 0
        self.steps = [
            ("Welcome", "This setup will prepare your moderation and security channels."),
            ("Moderation logs", "A private #mod-logs channel will be created for moderation reports."),
            ("Verification", "A #verify channel and a Verified role will be created."),
            ("Security", "Anti-swearing, anti-link, spam detection and anti-nuke monitoring will be enabled."),
            ("Complete", "Your basic RSS League Bot setup is ready.")
        ]

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Only the person who started setup can use this wizard.",
                ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="Next", style=discord.ButtonStyle.primary)
    async def next_step(self, interaction, button):
        self.step += 1

        if self.step >= len(self.steps) - 1:
            guild = interaction.guild
            settings = guild_settings.setdefault(guild.id, {})

            log_channel = discord.utils.get(guild.text_channels, name="mod-logs")
            if not log_channel:
                log_channel = await guild.create_text_channel("mod-logs")

            verify_channel = discord.utils.get(guild.text_channels, name="verify")
            if not verify_channel:
                verify_channel = await guild.create_text_channel("verify")

            verified_role = discord.utils.get(guild.roles, name="Verified")
            if not verified_role:
                verified_role = await guild.create_role(name="Verified")

            settings["log_channel"] = log_channel.id
            settings["verified_role"] = verified_role.id
            settings["verify_channel"] = verify_channel.id

            await verify_channel.send(
                "**Server verification**\n"
                "Click the button below to receive the Verified role.",
                view=VerifyView()
            )

            self.clear_items()
            await interaction.response.edit_message(
                content=(
                    "✅ **Setup complete!**\n\n"
                    f"Moderation logs: {log_channel.mention}\n"
                    f"Verification: {verify_channel.mention}\n"
                    f"Verified role: {verified_role.mention}\n\n"
                    "Remember to configure your other channels so only "
                    "verified members can access them."
                ),
                view=self
            )
            return

        title, description = self.steps[self.step]
        await interaction.response.edit_message(
            content=f"**Setup — {title}**\n{description}",
            view=self
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self.stop()
        await interaction.response.edit_message(
            content="Setup cancelled.",
            view=None
        )

@bot.tree.command(name="setup", description="Start the one-by-one server setup")
@app_commands.checks.has_permissions(administrator=True)
async def setup(interaction):
    title, description = SetupWizard(interaction.user.id).steps[0]
    await interaction.response.send_message(
        f"**RSS League Bot — {title}**\n{description}",
        view=SetupWizard(interaction.user.id),
        ephemeral=True
    )

# ---------------- VERIFICATION ----------------

class VerifyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Verify",
        style=discord.ButtonStyle.success,
        custom_id="rss_verify_button"
    )
    async def verify(self, interaction, button):
        settings = guild_settings.get(interaction.guild.id, {})
        role_id = settings.get("verified_role")
        role = interaction.guild.get_role(role_id) if role_id else None

        if not role:
            await interaction.response.send_message(
                "Verification is not configured. Ask an administrator to run /setup.",
                ephemeral=True
            )
            return

        try:
            await interaction.user.add_roles(role, reason="Member verification")
            await interaction.response.send_message(
                "✅ You are now verified!",
                ephemeral=True
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                "I cannot give you the Verified role. Please tell an administrator.",
                ephemeral=True
            )

# ---------------- MODERATION COMMANDS ----------------

@bot.tree.command(name="warn", description="Warn a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def warn(interaction, member: discord.Member, reason: str):
    key = (interaction.guild.id, member.id)
    warnings.setdefault(key, []).append(reason)
    await interaction.response.send_message(
        f"⚠️ {member.mention} has been warned. Reason: {reason}"
    )
    await send_log(
        interaction.guild,
        f"⚠️ {member.mention} was warned by {interaction.user.mention}: {reason}"
    )

@bot.tree.command(name="warnings", description="View a member's warnings")
@app_commands.checks.has_permissions(moderate_members=True)
async def view_warnings(interaction, member: discord.Member):
    items = warnings.get((interaction.guild.id, member.id), [])
    result = "\n".join(f"• {item}" for item in items) or "No warnings."
    await interaction.response.send_message(
        f"Warnings for {member.mention}:\n{result}",
        ephemeral=True
    )

@bot.tree.command(name="ban", description="Ban a member")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction, member: discord.Member, reason: str = "No reason provided"):
    await member.ban(reason=reason)
    await interaction.response.send_message(f"🔨 Banned {member}.")
    await send_log(interaction.guild, f"🔨 {member} banned by {interaction.user}: {reason}")

@bot.tree.command(name="kick", description="Kick a member")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(interaction, member: discord.Member, reason: str = "No reason provided"):
    await member.kick(reason=reason)
    await interaction.response.send_message(f"👢 Kicked {member}.")
    await send_log(interaction.guild, f"👢 {member} kicked by {interaction.user}: {reason}")

@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout(interaction, member: discord.Member, minutes: app_commands.Range[int, 1, 40320], reason: str = "No reason provided"):
    await member.timeout(
        discord.utils.utcnow() + discord.timedelta(minutes=minutes),
        reason=reason
    )
    await interaction.response.send_message(
        f"⏳ {member.mention} timed out for {minutes} minutes."
    )

@bot.tree.command(name="clear", description="Delete recent messages")
@app_commands.checks.has_permissions(manage_messages=True)
async def clear(interaction, amount: app_commands.Range[int, 1, 100]):
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)
    await interaction.followup.send(f"Deleted {len(deleted)} messages.")

@bot.tree.command(name="setmodlog", description="Set the moderation log channel")
@app_commands.checks.has_permissions(administrator=True)
async def setmodlog(interaction, channel: discord.TextChannel):
    guild_settings.setdefault(interaction.guild.id, {})["log_channel"] = channel.id
    await interaction.response.send_message(
        f"✅ Moderation logs will be sent to {channel.mention}."
    )

# ---------------- TICKET SYSTEM ----------------

class TicketCloseView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Close Ticket",
        style=discord.ButtonStyle.danger,
        custom_id="rss_close_ticket"
    )
    async def close_ticket(self, interaction, button):
        if not interaction.user.guild_permissions.manage_channels:
            if interaction.channel.topic != f"ticket-owner:{interaction.user.id}":
                await interaction.response.send_message(
                    "Only the ticket owner or staff can close this ticket.",
                    ephemeral=True
                )
                return

        await interaction.response.send_message("Closing ticket...")
        await interaction.channel.delete(reason="Ticket closed")

class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Create Ticket",
        style=discord.ButtonStyle.success,
        custom_id="rss_create_ticket"
    )
    async def create_ticket(self, interaction, button):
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
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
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
            topic=f"ticket-owner:{interaction.user.id}"
        )
        await channel.send(
            f"{interaction.user.mention}, tell our support team how we can help.",
            view=TicketCloseView()
        )
        await interaction.response.send_message(
            f"Your ticket is ready: {channel.mention}",
            ephemeral=True
        )

@bot.tree.command(name="ticketpanel", description="Post the support ticket panel")
@app_commands.checks.has_permissions(administrator=True)
async def ticketpanel(interaction):
    await interaction.channel.send(
        "**RSS League Bot Support**\nClick below to create a private support ticket.",
        view=TicketPanelView()
    )
    await interaction.response.send_message("Ticket panel posted.", ephemeral=True)

# ---------------- STARTUP ----------------

@bot.event
async def on_ready():
    bot.add_view(VerifyView())
    bot.add_view(TicketPanelView())
    bot.add_view(TicketCloseView())

    try:
        await bot.tree.sync()
    except Exception as error:
        print("Slash command sync error:", error)

    print(f"RSS League Bot online as {bot.user}")

if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing from hosting environment variables.")

bot.run(TOKEN)
