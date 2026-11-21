
import os
import re
import time
import sqlite3
import datetime
import discord
from discord.ext import commands, tasks
from discord import app_commands

# ==========================================
# RSS LEAGUE BOT - MADE BY DATA
# ==========================================

TOKEN = os.getenv("BOT_TOKEN")
DB_PATH = os.getenv("DATABASE_PATH", "rss_league_bot.db")
MPESA_PHONE = os.getenv("MPESA_PHONE_NUMBER", "")
MONTHLY_PRICE = int(os.getenv("PREMIUM_MONTHLY_PRICE", "200"))
THREE_MONTH_PRICE = int(os.getenv("PREMIUM_THREE_MONTH_PRICE", "500"))
PREMIUM_ADMIN_ID = int(os.getenv("PREMIUM_ADMIN_ID", "0") or "0")

if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing from hosting environment variables.")

FOOTER = "Made by Data"
BANNED_WORDS = {
    "fuck", "fucking", "shit", "bitch", "bastard", "asshole"
}
LINK_PATTERN = re.compile(
    r"(https?://|www\.|discord\.gg/|discord\.com/invite/)",
    re.I
)

intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.moderation = True

bot = commands.Bot(command_prefix="!", intents=intents)
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
recent_messages = {}


# ==========================================
# DATABASE
# ==========================================

def init_db():
    db.executescript("""
    CREATE TABLE IF NOT EXISTS settings (
        guild_id INTEGER PRIMARY KEY,
        automod INTEGER DEFAULT 1,
        log_channel INTEGER,
        verified_role INTEGER
    );

    CREATE TABLE IF NOT EXISTS strikes (
        guild_id INTEGER,
        user_id INTEGER,
        count INTEGER DEFAULT 0,
        PRIMARY KEY(guild_id,user_id)
    );

    CREATE TABLE IF NOT EXISTS cases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER,
        user_id INTEGER,
        moderator_id INTEGER,
        action TEXT,
        reason TEXT,
        created_at INTEGER
    );

    CREATE TABLE IF NOT EXISTS subscriptions (
        guild_id INTEGER PRIMARY KEY,
        buyer_id INTEGER,
        plan TEXT,
        expires_at INTEGER
    );

    CREATE TABLE IF NOT EXISTS payment_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER,
        user_id INTEGER,
        plan TEXT,
        amount INTEGER,
        reference TEXT UNIQUE,
        status TEXT DEFAULT 'pending',
        created_at INTEGER
    );
    """)
    db.commit()


def settings(guild_id):
    db.execute(
        "INSERT OR IGNORE INTO settings(guild_id) VALUES(?)",
        (guild_id,)
    )
    db.commit()
    return db.execute(
        "SELECT * FROM settings WHERE guild_id=?",
        (guild_id,)
    ).fetchone()


def make_embed(title, description, color=discord.Color.blurple()):
    e = discord.Embed(title=title, description=description, color=color)
    e.set_footer(text=FOOTER)
    return e


def add_case(guild_id, user_id, moderator_id, action, reason):
    db.execute("""
        INSERT INTO cases(guild_id,user_id,moderator_id,action,reason,created_at)
        VALUES(?,?,?,?,?,?)
    """, (
        guild_id, user_id, moderator_id, action, reason, int(time.time())
    ))
    db.commit()


def get_strikes(guild_id, user_id):
    row = db.execute(
        "SELECT count FROM strikes WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone()
    return row["count"] if row else 0


def set_strikes(guild_id, user_id, count):
    db.execute("""
        INSERT INTO strikes(guild_id,user_id,count)
        VALUES(?,?,?)
        ON CONFLICT(guild_id,user_id)
        DO UPDATE SET count=excluded.count
    """, (guild_id, user_id, count))
    db.commit()


async def send_log(guild, e):
    channel_id = settings(guild.id)["log_channel"]
    channel = guild.get_channel(channel_id) if channel_id else None
    if channel:
        try:
            await channel.send(embed=e)
        except discord.HTTPException:
            pass


async def get_premium_admin():
    if PREMIUM_ADMIN_ID:
        try:
            return await bot.fetch_user(PREMIUM_ADMIN_ID)
        except discord.HTTPException:
            return None
    try:
        return (await bot.application_info()).owner
    except discord.HTTPException:
        return None


# ==========================================
# PREMIUM SYSTEM
# ==========================================

def is_premium(guild_id):
    row = db.execute(
        "SELECT expires_at FROM subscriptions WHERE guild_id=?",
        (guild_id,)
    ).fetchone()
    return bool(row and row["expires_at"] > int(time.time()))


async def premium_role(guild):
    role = discord.utils.get(guild.roles, name="Premium")
    if role is None:
        role = await guild.create_role(
            name="Premium",
            colour=discord.Colour.gold(),
            reason="RSS League Premium"
        )
    return role


async def give_premium(guild, buyer_id, plan):
    buyer = guild.get_member(buyer_id)
    if buyer is None:
        buyer = await guild.fetch_member(buyer_id)

    role = await premium_role(guild)
    await buyer.add_roles(role, reason="Premium subscription approved")

    old = db.execute(
        "SELECT expires_at FROM subscriptions WHERE guild_id=?",
        (guild.id,)
    ).fetchone()

    now = int(time.time())
    start = max(now, old["expires_at"]) if old else now
    days = 30 if plan == "Monthly" else 90
    expiry = start + days * 86400

    db.execute("""
        INSERT INTO subscriptions(guild_id,buyer_id,plan,expires_at)
        VALUES(?,?,?,?)
        ON CONFLICT(guild_id) DO UPDATE SET
        buyer_id=excluded.buyer_id,
        plan=excluded.plan,
        expires_at=excluded.expires_at
    """, (guild.id, buyer_id, plan, expiry))
    db.commit()
    return expiry


class PaymentModal(discord.ui.Modal, title="Submit M-Pesa Payment"):
    reference = discord.ui.TextInput(
        label="M-Pesa transaction code",
        placeholder="Enter your M-Pesa confirmation code",
        min_length=6,
        max_length=30
    )

    def __init__(self, guild_id, plan, amount):
        super().__init__()
        self.guild_id = guild_id
        self.plan = plan
        self.amount = amount

    async def on_submit(self, interaction):
        code = self.reference.value.strip().upper()

        if not re.fullmatch(r"[A-Z0-9]{6,30}", code):
            await interaction.response.send_message(
                "Please check your transaction code and try again.",
                ephemeral=True
            )
            return

        try:
            cursor = db.execute("""
                INSERT INTO payment_requests
                (guild_id,user_id,plan,amount,reference,created_at)
                VALUES(?,?,?,?,?,?)
            """, (
                self.guild_id, interaction.user.id,
                self.plan, self.amount, code, int(time.time())
            ))
            request_id = cursor.lastrowid
            db.commit()
        except sqlite3.IntegrityError:
            await interaction.response.send_message(
                "That transaction code has already been submitted.",
                ephemeral=True
            )
            return

        await interaction.response.send_message(
            embed=make_embed(
                "Payment submitted",
                f"Request **#{request_id}** has been sent for manual review.\n"
                "Premium activates only after payment approval.",
                discord.Color.orange()
            ),
            ephemeral=True
        )

        admin = await get_premium_admin()
        if admin:
            try:
                await admin.send(embed=make_embed(
                    f"Premium payment request #{request_id}",
                    f"**Server:** {interaction.guild.name}\n"
                    f"**Server ID:** `{self.guild_id}`\n"
                    f"**Buyer:** {interaction.user} (`{interaction.user.id}`)\n"
                    f"**Plan:** {self.plan}\n"
                    f"**Amount:** KSh {self.amount}\n"
                    f"**M-Pesa code:** `{code}`\n\n"
                    f"Approve: `/premium-approve request_id:{request_id}`\n"
                    f"Reject: `/premium-reject request_id:{request_id}`",
                    discord.Color.gold()
                ))
            except discord.HTTPException:
                pass


class SubmitPaymentView(discord.ui.View):
    def __init__(self, guild_id, plan, amount):
        super().__init__(timeout=300)
        self.guild_id = guild_id
        self.plan = plan
        self.amount = amount

    @discord.ui.button(label="Submit transaction code", style=discord.ButtonStyle.success)
    async def submit(self, interaction, button):
        if not interaction.guild or interaction.guild.id != self.guild_id:
            await interaction.response.send_message(
                "Please use this in the original server.",
                ephemeral=True
            )
            return
        await interaction.response.send_modal(
            PaymentModal(self.guild_id, self.plan, self.amount)
        )


class PremiumView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)

    async def choose(self, interaction, plan, amount):
        if not interaction.guild:
            await interaction.response.send_message(
                "Use this inside a server.",
                ephemeral=True
            )
            return

        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                "You need Manage Server permission to purchase Premium.",
                ephemeral=True
            )
            return

        if not MPESA_PHONE:
            await interaction.response.send_message(
                "Premium payments are not configured. Contact the bot owner.",
                ephemeral=True
            )
            return

        await interaction.response.send_message(
            embed=make_embed(
                f"{plan} Premium",
                f"**Price:** KSh {amount}\n"
                f"**Duration:** {'30' if plan == 'Monthly' else '90'} days\n\n"
                f"Send your payment to:\n**{MPESA_PHONE}**\n\n"
                "After paying, submit your M-Pesa transaction code below.\n"
                "Never share your M-Pesa PIN.",
                discord.Color.gold()
            ),
            view=SubmitPaymentView(interaction.guild.id, plan, amount),
            ephemeral=True
        )

    @discord.ui.button(label="Monthly - KSh 200", style=discord.ButtonStyle.primary)
    async def monthly(self, interaction, button):
        await self.choose(interaction, "Monthly", MONTHLY_PRICE)

    @discord.ui.button(label="3 Months - KSh 500", style=discord.ButtonStyle.success)
    async def three_months(self, interaction, button):
        await self.choose(interaction, "Three Months", THREE_MONTH_PRICE)


@bot.tree.command(name="premium", description="View RSS League Bot Premium plans")
async def premium(interaction: discord.Interaction):
    await interaction.response.send_message(
        embed=make_embed(
            "RSS League Bot Premium",
            f"**Monthly:** KSh {MONTHLY_PRICE} — 30 days\n"
            f"**Three months:** KSh {THREE_MONTH_PRICE} — 90 days\n\n"
            "Choose a plan below. Essential moderation stays free.",
            discord.Color.gold()
        ),
        view=PremiumView(),
        ephemeral=True
    )


def owner_only():
    async def predicate(interaction):
        admin = await get_premium_admin()
        if admin and interaction.user.id == admin.id:
            return True
        raise app_commands.CheckFailure("Only the bot owner can do this.")
    return app_commands.check(predicate)


@bot.tree.command(name="premium-approve", description="Approve a Premium payment")
@app_commands.describe(request_id="Payment request number")
@owner_only()
async def premium_approve(interaction: discord.Interaction, request_id: int):
    row = db.execute(
        "SELECT * FROM payment_requests WHERE id=?",
        (request_id,)
    ).fetchone()

    if not row or row["status"] != "pending":
        await interaction.response.send_message(
            "Payment request not found or already processed.",
            ephemeral=True
        )
        return

    guild = bot.get_guild(row["guild_id"])
    if not guild:
        await interaction.response.send_message(
            "The customer's server is not available to the bot.",
            ephemeral=True
        )
        return

    try:
        expiry = await give_premium(guild, row["user_id"], row["plan"])
    except (discord.HTTPException, discord.Forbidden):
        await interaction.response.send_message(
            "I couldn't create the role or assign it. Check my Manage Roles permission and role position.",
            ephemeral=True
        )
        return

    db.execute(
        "UPDATE payment_requests SET status='approved' WHERE id=?",
        (request_id,)
    )
    db.commit()

    await interaction.response.send_message(
        embed=make_embed(
            "Payment approved",
            f"Premium activated for **{guild.name}**.\n"
            f"Expires: <t:{expiry}:F>",
            discord.Color.green()
        ),
        ephemeral=True
    )

    try:
        user = await bot.fetch_user(row["user_id"])
        await user.send(embed=make_embed(
            "Your Premium is active!",
            f"Your payment for **{guild.name}** was approved.\n"
            f"Your Premium role has been assigned.\n"
            f"Expires: <t:{expiry}:F>",
            discord.Color.green()
        ))
    except discord.HTTPException:
        pass


@bot.tree.command(name="premium-reject", description="Reject a Premium payment")
@app_commands.describe(request_id="Payment request number")
@owner_only()
async def premium_reject(interaction: discord.Interaction, request_id: int):
    row = db.execute(
        "SELECT * FROM payment_requests WHERE id=?",
        (request_id,)
    ).fetchone()

    if not row or row["status"] != "pending":
        await interaction.response.send_message(
            "Payment request not found or already processed.",
            ephemeral=True
        )
        return

    db.execute(
        "UPDATE payment_requests SET status='rejected' WHERE id=?",
        (request_id,)
    )
    db.commit()

    await interaction.response.send_message(
        f"Payment request #{request_id} rejected.",
        ephemeral=True
    )

    try:
        user = await bot.fetch_user(row["user_id"])
        await user.send(
            f"Your Premium payment request for **{row['plan']}** "
            "was not approved. Please contact the bot owner."
        )
    except discord.HTTPException:
        pass


@bot.tree.command(name="premium-status", description="Check this server's Premium status")
async def premium_status(interaction: discord.Interaction):
    if not interaction.guild:
        await interaction.response.send_message(
            "Use this inside a server.", ephemeral=True
        )
        return

    row = db.execute(
        "SELECT * FROM subscriptions WHERE guild_id=?",
        (interaction.guild.id,)
    ).fetchone()

    if not row or row["expires_at"] <= int(time.time()):
        await interaction.response.send_message(
            embed=make_embed(
                "Premium inactive",
                "This server does not currently have an active Premium subscription."
            ),
            ephemeral=True
        )
        return

    await interaction.response.send_message(
        embed=make_embed(
            "Premium active",
            f"**Plan:** {row['plan']}\n"
            f"**Buyer ID:** `{row['buyer_id']}`\n"
            f"**Expires:** <t:{row['expires_at']}:F>",
            discord.Color.gold()
        ),
        ephemeral=True
    )


@tasks.loop(minutes=10)
async def check_expired_premium():
    now = int(time.time())
    rows = db.execute(
        "SELECT * FROM subscriptions WHERE expires_at<=?",
        (now,)
    ).fetchall()

    for row in rows:
        guild = bot.get_guild(row["guild_id"])
        if guild:
            role = discord.utils.get(guild.roles, name="Premium")
            member = guild.get_member(row["buyer_id"])
            if role and member:
                try:
                    await member.remove_roles(
                        role, reason="Premium subscription expired"
                    )
                except discord.HTTPException:
                    pass

            await send_log(
                guild,
                make_embed(
                    "Premium expired",
                    "The server's Premium subscription has expired.",
                    discord.Color.orange()
                )
            )

        db.execute(
            "DELETE FROM subscriptions WHERE guild_id=?",
            (row["guild_id"],)
        )
        db.commit()


# ==========================================
# AUTOMOD
# ==========================================

async def automod_violation(message, reason):
    member = message.author
    guild = message.guild

    try:
        await message.delete()
    except discord.HTTPException:
        pass

    strikes = get_strikes(guild.id, member.id) + 1
    set_strikes(guild.id, member.id, strikes)

    if strikes == 1:
        action = "Warning 1/2"
        description = (
            f"{member.mention}, your message was removed.\n"
            f"**Reason:** {reason}\n"
            "**Warning:** 1/2\n"
            "Your next offence results in a 24-hour timeout."
        )
        color = discord.Color.orange()

    elif strikes == 2:
        action = "24-hour timeout"
        description = (
            f"{member.mention}, you received warning 2/2.\n"
            f"**Reason:** {reason}\n"
            "**Punishment:** 24-hour timeout.\n"
            "Your next AutoMod offence after the timeout will result in a ban."
        )
        color = discord.Color.red()
        try:
            await member.timeout(
                datetime.timedelta(hours=24),
                reason=f"AutoMod: {reason}"
            )
        except discord.HTTPException:
            description += "\nI could not apply the timeout. Check my permissions."

    else:
        action = "Ban"
        description = (
            f"{member.mention} has been banned.\n"
            f"**Reason:** {reason}\n"
            "**Punishment:** Ban"
        )
        color = discord.Color.dark_red()

    await message.channel.send(
        embed=make_embed("RSS League AutoMod", description, color),
        delete_after=15
    )

    add_case(guild.id, member.id, bot.user.id, action, reason)

    await send_log(
        guild,
        make_embed(
            "AutoMod punishment",
            f"**Member:** {member} (`{member.id}`)\n"
            f"**Reason:** {reason}\n"
            f"**Punishment:** {action}\n"
            f"**Strikes:** {strikes}",
            color
        )
    )

    if strikes >= 3:
        try:
            await member.ban(reason=f"AutoMod: {reason}")
        except discord.HTTPException:
            await send_log(
                guild,
                make_embed(
                    "Ban failed",
                    f"Could not ban {member}. Check bot permissions and role position.",
                    discord.Color.red()
                )
            )


@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return

    config = settings(message.guild.id)
    member = message.author

    if config["automod"]:
        if not member.guild_permissions.manage_messages and not member.guild_permissions.administrator:
            content = message.content.lower()
            reason = None

            if LINK_PATTERN.search(content):
                reason = "Links are not allowed."

            elif any(
                re.search(r"\b" + re.escape(word) + r"\b", content)
                for word in BANNED_WORDS
            ):
                reason = "Swearing or abusive language."

            elif len(message.mentions) >= 6:
                reason = "Mention spam."

            key = (message.guild.id, member.id)
            now = time.time()
            history = recent_messages.setdefault(key, [])
            history[:] = [x for x in history if now - x[0] < 10]

            if not reason:
                if any(x[1] == content for x in history):
                    reason = "Repeated message spam."
                elif len(history) >= 6:
                    reason = "Message spam."

            history.append((now, content))

            if reason:
                await automod_violation(message, reason)
                return

    await bot.process_commands(message)


# ==========================================
# SETUP / AUTOMOD COMMANDS
# ==========================================

@bot.tree.command(name="setup", description="Create the moderation log channel")
@app_commands.checks.has_permissions(administrator=True)
async def setup(interaction: discord.Interaction):
    guild = interaction.guild
    channel = discord.utils.get(guild.text_channels, name="mod-logs")

    if channel is None:
        channel = await guild.create_text_channel("mod-logs")

    db.execute(
        "UPDATE settings SET log_channel=? WHERE guild_id=?",
        (channel.id, guild.id)
    )
    db.commit()

    await interaction.response.send_message(
        embed=make_embed(
            "Setup complete",
            f"Moderation logs will be sent to {channel.mention}."
        ),
        ephemeral=True
    )


@bot.tree.command(name="automod", description="Control AutoMod")
@app_commands.describe(mode="on, off, or status")
@app_commands.choices(mode=[
    app_commands.Choice(name="on", value="on"),
    app_commands.Choice(name="off", value="off"),
    app_commands.Choice(name="status", value="status")
])
@app_commands.checks.has_permissions(administrator=True)
async def automod(interaction: discord.Interaction, mode: str):
    if mode == "status":
        state = "ON" if settings(interaction.guild.id)["automod"] else "OFF"
        await interaction.response.send_message(f"AutoMod is **{state}**.")
        return

    db.execute(
        "UPDATE settings SET automod=? WHERE guild_id=?",
        (1 if mode == "on" else 0, interaction.guild.id)
    )
    db.commit()
    await interaction.response.send_message(
        f"AutoMod is now **{mode.upper()}**."
    )


@bot.tree.command(name="setmodlog", description="Set the moderation log channel")
@app_commands.checks.has_permissions(administrator=True)
async def setmodlog(interaction: discord.Interaction, channel: discord.TextChannel):
    db.execute(
        "UPDATE settings SET log_channel=? WHERE guild_id=?",
        (channel.id, interaction.guild.id)
    )
    db.commit()
    await interaction.response.send_message(
        f"Moderation logs will now go to {channel.mention}.",
        ephemeral=True
    )


# ==========================================
# STAFF MODERATION COMMANDS
# ==========================================

@bot.tree.command(name="warn", description="Warn a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def warn(interaction: discord.Interaction, member: discord.Member, reason: str):
    add_case(
        interaction.guild.id, member.id, interaction.user.id, "Warning", reason
    )
    await interaction.response.send_message(
        embed=make_embed(
            "Member warned",
            f"**Member:** {member.mention}\n**Reason:** {reason}",
            discord.Color.orange()
        )
    )
    await send_log(
        interaction.guild,
        make_embed(
            "Staff warning",
            f"**Member:** {member.mention}\n"
            f"**Moderator:** {interaction.user.mention}\n"
            f"**Reason:** {reason}"
        )
    )


@bot.tree.command(name="warnings", description="View a member's AutoMod strikes")
@app_commands.checks.has_permissions(moderate_members=True)
async def warnings(interaction: discord.Interaction, member: discord.Member):
    count = get_strikes(interaction.guild.id, member.id)
    rows = db.execute("""
        SELECT action,reason,created_at FROM cases
        WHERE guild_id=? AND user_id=?
        ORDER BY id DESC LIMIT 10
    """, (interaction.guild.id, member.id)).fetchall()

    details = "\n".join(
        f"• **{r['action']}** — {r['reason']} (<t:{r['created_at']}:R>)"
        for r in rows
    ) or "No recent cases."

    await interaction.response.send_message(
        embed=make_embed(
            f"Warnings for {member}",
            f"**AutoMod strikes:** {count}\n\n{details}"
        ),
        ephemeral=True
    )


@bot.tree.command(name="clearwarnings", description="Clear a member's AutoMod strikes")
@app_commands.checks.has_permissions(moderate_members=True)
async def clearwarnings(interaction: discord.Interaction, member: discord.Member):
    set_strikes(interaction.guild.id, member.id, 0)
    add_case(
        interaction.guild.id, member.id, interaction.user.id,
        "Warnings cleared", "Cleared by staff"
    )
    await interaction.response.send_message(
        f"Warnings cleared for {member.mention}."
    )


@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 40320],
    reason: str
):
    await member.timeout(
        datetime.timedelta(minutes=minutes),
        reason=reason
    )
    add_case(
        interaction.guild.id, member.id, interaction.user.id, "Timeout", reason
    )
    await interaction.response.send_message(
        f"{member.mention} timed out for {minutes} minutes."
    )
    await send_log(
        interaction.guild,
        make_embed(
            "Member timed out",
            f"**Member:** {member.mention}\n"
            f"**Duration:** {minutes} minutes\n**Reason:** {reason}"
        )
    )


@bot.tree.command(name="untimeout", description="Remove a member's timeout")
@app_commands.checks.has_permissions(moderate_members=True)
async def untimeout(interaction: discord.Interaction, member: discord.Member):
    await member.timeout(None)
    await interaction.response.send_message(
        f"Timeout removed for {member.mention}."
    )


@bot.tree.command(name="kick", description="Kick a member")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(interaction: discord.Interaction, member: discord.Member, reason: str):
    await member.kick(reason=reason)
    add_case(interaction.guild.id, member.id, interaction.user.id, "Kick", reason)
    await interaction.response.send_message(f"{member} was kicked.")
    await send_log(
        interaction.guild,
        make_embed("Member kicked", f"**Member:** {member}\n**Reason:** {reason}")
    )


@bot.tree.command(name="ban", description="Ban a member")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction: discord.Interaction, member: discord.Member, reason: str):
    await member.ban(reason=reason)
    add_case(interaction.guild.id, member.id, interaction.user.id, "Ban", reason)
    await interaction.response.send_message(f"{member} was banned.")
    await send_log(
        interaction.guild,
        make_embed("Member banned", f"**Member:** {member}\n**Reason:** {reason}")
    )


@bot.tree.command(name="unban", description="Unban a user by ID")
@app_commands.checks.has_permissions(ban_members=True)
async def unban(interaction: discord.Interaction, user_id: str):
    try:
        user = await bot.fetch_user(int(user_id))
        await interaction.guild.unban(user)
        await interaction.response.send_message(f"Unbanned {user}.")
    except (ValueError, discord.HTTPException):
        await interaction.response.send_message(
            "Could not unban that user. Check the ID and ban list.",
            ephemeral=True
        )


@bot.tree.command(name="purge", description="Delete recent messages")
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


@bot.tree.command(name="slowmode", description="Set channel slowmode")
@app_commands.checks.has_permissions(manage_channels=True)
async def slowmode(
    interaction: discord.Interaction,
    seconds: app_commands.Range[int, 0, 21600]
):
    await interaction.channel.edit(slowmode_delay=seconds)
    await interaction.response.send_message(
        f"Slowmode set to {seconds} seconds."
    )


@bot.tree.command(name="lock", description="Lock this channel")
@app_commands.checks.has_permissions(manage_channels=True)
async def lock(interaction: discord.Interaction):
    await interaction.channel.set_permissions(
        interaction.guild.default_role,
        send_messages=False
    )
    await interaction.response.send_message("🔒 Channel locked.")


@bot.tree.command(name="unlock", description="Unlock this channel")
@app_commands.checks.has_permissions(manage_channels=True)
async def unlock(interaction: discord.Interaction):
    await interaction.channel.set_permissions(
        interaction.guild.default_role,
        send_messages=None
    )
    await interaction.response.send_message("🔓 Channel unlocked.")


@bot.tree.command(name="serverinfo", description="Show server information")
async def serverinfo(interaction: discord.Interaction):
    g = interaction.guild
    await interaction.response.send_message(
        embed=make_embed(
            f"{g.name} information",
            f"**Members:** {g.member_count}\n"
            f"**Channels:** {len(g.channels)}\n"
            f"**Roles:** {len(g.roles)}\n"
            f"**Created:** <t:{int(g.created_at.timestamp())}:D>"
        )
    )


@bot.tree.command(name="userinfo", description="Show member information")
async def userinfo(
    interaction: discord.Interaction,
    member: discord.Member = None
):
    member = member or interaction.user
    await interaction.response.send_message(
        embed=make_embed(
            f"{member}",
            f"**ID:** `{member.id}`\n"
            f"**Joined:** <t:{int(member.joined_at.timestamp())}:R>\n"
            f"**Account created:** <t:{int(member.created_at.timestamp())}:R>"
        )
    )


# ==========================================
# TICKETS
# ==========================================

class TicketCloseView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Close ticket",
        style=discord.ButtonStyle.danger,
        custom_id="rss_ticket_close"
    )
    async def close_ticket(self, interaction, button):
        row = db.execute(
            "SELECT * FROM tickets WHERE channel_id=?",
            (interaction.channel.id,)
        ).fetchone()

        if not row:
            await interaction.response.send_message(
                "This is not a registered ticket.",
                ephemeral=True
            )
            return

        if (
            interaction.user.id != row["user_id"]
            and not interaction.user.guild_permissions.manage_channels
        ):
            await interaction.response.send_message(
                "Only the ticket creator or staff can close this ticket.",
                ephemeral=True
            )
            return

        db.execute(
            "DELETE FROM tickets WHERE channel_id=?",
            (interaction.channel.id,)
        )
        db.commit()

        await interaction.response.send_message("Ticket closing.")
        await interaction.channel.delete(reason="Ticket closed")


class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Create ticket",
        style=discord.ButtonStyle.primary,
        custom_id="rss_ticket_create"
    )
    async def create_ticket(self, interaction, button):
        existing = db.execute(
            "SELECT channel_id FROM tickets WHERE guild_id=? AND user_id=?",
            (interaction.guild.id, interaction.user.id)
        ).fetchone()

        if existing and interaction.guild.get_channel(existing["channel_id"]):
            await interaction.response.send_message(
                "You already have an open ticket.",
                ephemeral=True
            )
            return

        channel = await interaction.guild.create_text_channel(
            f"ticket-{interaction.user.name[:15]}",
            overwrites={
                interaction.guild.default_role: discord.PermissionOverwrite(
                    view_channel=False
                ),
                interaction.user: discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True
                ),
                interaction.guild.me: discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    manage_channels=True
                )
            }
        )

        db.execute(
            "INSERT INTO tickets VALUES(?,?,?,?)",
            (channel.id, interaction.guild.id, interaction.user.id, int(time.time()))
        )
        db.commit()

        await channel.send(
            f"{interaction.user.mention}, staff will help you here.",
            view=TicketCloseView()
        )
        await interaction.response.send_message(
            f"Your ticket is ready: {channel.mention}",
            ephemeral=True
        )


@bot.tree.command(name="ticketpanel", description="Post the ticket panel")
@app_commands.checks.has_permissions(manage_guild=True)
async def ticketpanel(interaction: discord.Interaction):
    await interaction.channel.send(
        embed=make_embed(
            "Support tickets",
            "Press the button below to open a private support ticket."
        ),
        view=TicketPanelView()
    )
    await interaction.response.send_message(
        "Ticket panel posted.",
        ephemeral=True
    )


# ==========================================
# WELCOME MESSAGE
# ==========================================

@bot.event
async def on_guild_join(guild):
    owner = guild.owner
    if owner:
        try:
            await owner.send(embed=make_embed(
                "Thanks for inviting RSS League Bot!",
                f"Thanks for adding me to **{guild.name}**!\n\n"
                "Run `/setup` to create your moderation log channel.\n"
                "Run `/automod` to manage AutoMod."
            ))
        except discord.HTTPException:
            pass


# ==========================================
# ERRORS
# ==========================================

@bot.tree.error
async def on_app_command_error(interaction, error):
    message = "Something went wrong. Check the bot's permissions and try again."

    if isinstance(error, app_commands.MissingPermissions):
        message = "You don't have permission to use this command."
    elif isinstance(error, app_commands.CheckFailure):
        message = "You are not allowed to use this command."

    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        pass


# ==========================================
# STARTUP
# ==========================================

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}.")

    if not getattr(bot, "synced_commands", False):
        try:
            await bot.tree.sync()
            bot.synced_commands = True
            print("Slash commands synced.")
        except discord.HTTPException as error:
            print(f"Command sync failed: {error}")

    if not check_expired_premium.is_running():
        check_expired_premium.start()

    print("RSS League Bot is ready!")


async def setup_hook():
    bot.add_view(TicketPanelView())
    bot.add_view(TicketCloseView())


bot.setup_hook = setup_hook

init_db()
bot.run(TOKEN)
