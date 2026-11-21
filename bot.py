
import os
import time
import random
import asyncio
import sqlite3
from collections import defaultdict, deque

import discord
from discord import app_commands
from discord.ext import commands
from openai import OpenAI

# =========================
# CONFIGURATION
# =========================

BOT_TOKEN = os.getenv("BOT_TOKEN")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")

AI_MODEL = "openrouter/free"
AI_URL = "https://openrouter.ai/api/v1"

if not BOT_TOKEN:
    raise RuntimeError("Missing BOT_TOKEN environment variable")

ai = None

if OPENROUTER_API_KEY:
    ai = OpenAI(
        api_key=OPENROUTER_API_KEY,
        base_url=AI_URL,
        timeout=40.0
    )

SYSTEM_PROMPT = """
You are RSS League Bot, a friendly Discord community AI.
Your personality is mixed: funny, intelligent, helpful,
confident and friendly.

You can discuss football, gaming, Discord, technology,
general knowledge and everyday topics.

Be natural, clear and respectful.
Do not pretend to have information you do not have.
"""

# =========================
# DATABASE
# =========================

def db():
    return sqlite3.connect("rss_bot.db")

def setup_database():
    with db() as con:
        con.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            guild_id INTEGER,
            xp INTEGER DEFAULT 0,
            coins INTEGER DEFAULT 0,
            last_daily INTEGER DEFAULT 0
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS warnings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER,
            user_id INTEGER,
            moderator_id INTEGER,
            reason TEXT,
            created INTEGER
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            guild_id INTEGER PRIMARY KEY,
            modlog_channel INTEGER
        )
        """)

setup_database()

def get_user(guild_id, user_id):
    with db() as con:
        con.execute(
            "INSERT OR IGNORE INTO users (user_id, guild_id) VALUES (?, ?)",
            (user_id, guild_id)
        )
        return con.execute(
            "SELECT xp, coins, last_daily FROM users WHERE user_id=? AND guild_id=?",
            (user_id, guild_id)
        ).fetchone()

def update_user(guild_id, user_id, xp=0, coins=0, daily=None):
    get_user(guild_id, user_id)

    with db() as con:
        if daily is None:
            con.execute("""
            UPDATE users SET xp=xp+?, coins=coins+?
            WHERE user_id=? AND guild_id=?
            """, (xp, coins, user_id, guild_id))
        else:
            con.execute("""
            UPDATE users SET xp=xp+?, coins=coins+?, last_daily=?
            WHERE user_id=? AND guild_id=?
            """, (xp, coins, daily, user_id, guild_id))

# =========================
# DISCORD BOT
# =========================

intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.messages = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)

# =========================
# MODERATION LOGS
# =========================

async def send_modlog(guild, message):
    if guild is None:
        return

    with db() as con:
        result = con.execute(
            "SELECT modlog_channel FROM settings WHERE guild_id=?",
            (guild.id,)
        ).fetchone()

    if not result or not result[0]:
        return

    channel = guild.get_channel(result[0])

    if channel:
        try:
            await channel.send(message)
        except discord.HTTPException:
            pass

async def is_moderator(interaction):
    if not interaction.user.guild_permissions.manage_messages:
        await interaction.response.send_message(
            "You need Manage Messages permission to use this command.",
            ephemeral=True
        )
        return False

    return True

# =========================
# AI SYSTEM
# =========================

def ai_reply(prompt, instruction=None):
    if ai is None:
        raise RuntimeError("OPENROUTER_API_KEY is missing")

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT}
    ]

    if instruction:
        messages.append({
            "role": "system",
            "content": instruction
        })

    messages.append({
        "role": "user",
        "content": prompt
    })

    response = ai.chat.completions.create(
        model=AI_MODEL,
        messages=messages,
        temperature=0.7,
        max_tokens=700
    )

    answer = response.choices[0].message.content

    if not answer:
        raise RuntimeError("The AI returned an empty response")

    return answer.strip()

async def run_ai(interaction, prompt, instruction=None):
    await interaction.response.defer()

    try:
        answer = await asyncio.wait_for(
            asyncio.to_thread(ai_reply, prompt, instruction),
            timeout=50
        )

        if len(answer) > 1900:
            answer = answer[:1900] + "..."

        await interaction.followup.send(answer)

    except asyncio.TimeoutError:
        await interaction.followup.send(
            "The AI took too long to respond. Please try again."
        )

    except Exception as error:
        print("OPENROUTER AI ERROR:", repr(error))

        await interaction.followup.send(
            "The AI couldn't respond. Please try again later. "
            "The error has been saved in the Render logs."
        )

# =========================
# AI COMMANDS
# =========================

@bot.tree.command(name="ask", description="Chat with RSS League AI")
@app_commands.describe(question="What do you want to ask?")
async def ask(interaction: discord.Interaction, question: str):
    await run_ai(interaction, question)

@bot.tree.command(name="joke", description="Get a funny joke")
async def joke(interaction: discord.Interaction):
    await run_ai(
        interaction,
        "Tell me one original, funny and short joke."
    )

@bot.tree.command(name="translate", description="Translate text")
@app_commands.describe(
    language="Language to translate into",
    text="Text to translate"
)
async def translate(
    interaction: discord.Interaction,
    language: str,
    text: str
):
    await run_ai(
        interaction,
        text,
        f"Translate the user's text into {language}. "
        "Return the translation only."
    )

@bot.tree.command(name="summarize", description="Summarize text")
@app_commands.describe(text="Text to summarize")
async def summarize(interaction: discord.Interaction, text: str):
    await run_ai(
        interaction,
        text,
        "Summarize the text clearly using short bullet points."
    )

# =========================
# MODERATION COMMANDS
# =========================

@bot.tree.command(name="ban", description="Ban a member")
async def ban(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if not await is_moderator(interaction):
        return

    try:
        await member.ban(reason=reason)
        await interaction.response.send_message(
            f"🔨 {member} has been banned. Reason: {reason}"
        )
        await send_modlog(
            interaction.guild,
            f"🔨 {member} was banned by {interaction.user}. Reason: {reason}"
        )
    except discord.HTTPException:
        await interaction.response.send_message(
            "I couldn't ban that member. Check my permissions.",
            ephemeral=True
        )

@bot.tree.command(name="kick", description="Kick a member")
async def kick(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if not await is_moderator(interaction):
        return

    try:
        await member.kick(reason=reason)
        await interaction.response.send_message(
            f"👢 {member} has been kicked. Reason: {reason}"
        )
        await send_modlog(
            interaction.guild,
            f"👢 {member} was kicked by {interaction.user}. Reason: {reason}"
        )
    except discord.HTTPException:
        await interaction.response.send_message(
            "I couldn't kick that member.",
            ephemeral=True
        )

@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.describe(minutes="Duration in minutes")
async def timeout(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 40320],
    reason: str = "No reason provided"
):
    if not await is_moderator(interaction):
        return

    try:
        await member.timeout(
            discord.utils.utcnow() + discord.timedelta(minutes=minutes),
            reason=reason
        )
        await interaction.response.send_message(
            f"⏳ {member.mention} timed out for {minutes} minutes."
        )
        await send_modlog(
            interaction.guild,
            f"⏳ {member} timed out by {interaction.user} for {minutes} minutes. Reason: {reason}"
        )
    except discord.HTTPException:
        await interaction.response.send_message(
            "I couldn't timeout that member.",
            ephemeral=True
        )

@bot.tree.command(name="warn", description="Warn a member")
async def warn(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str
):
    if not await is_moderator(interaction):
        return

    with db() as con:
        con.execute("""
        INSERT INTO warnings
        (guild_id, user_id, moderator_id, reason, created)
        VALUES (?, ?, ?, ?, ?)
        """, (
            interaction.guild.id,
            member.id,
            interaction.user.id,
            reason,
            int(time.time())
        ))

    await interaction.response.send_message(
        f"⚠️ {member.mention} has received a warning. Reason: {reason}"
    )

    await send_modlog(
        interaction.guild,
        f"⚠️ {member} warned by {interaction.user}. Reason: {reason}"
    )

@bot.tree.command(name="warnings", description="View member warnings")
async def warnings(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not await is_moderator(interaction):
        return

    with db() as con:
        rows = con.execute("""
        SELECT reason, created FROM warnings
        WHERE guild_id=? AND user_id=?
        ORDER BY id DESC LIMIT 10
        """, (interaction.guild.id, member.id)).fetchall()

    if not rows:
        await interaction.response.send_message(
            f"{member.mention} has no warnings.",
            ephemeral=True
        )
        return

    result = "\n".join(
        f"• {reason} — <t:{created}:R>"
        for reason, created in rows
    )

    await interaction.response.send_message(
        f"**Warnings for {member}:**\n{result}",
        ephemeral=True
    )

@bot.tree.command(name="clear", description="Delete messages")
@app_commands.describe(amount="Number of messages to delete")
async def clear(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, 1, 100]
):
    if not await is_moderator(interaction):
        return

    await interaction.response.defer(ephemeral=True)

    try:
        deleted = await interaction.channel.purge(limit=amount)

        await interaction.followup.send(
            f"🧹 Deleted {len(deleted)} messages."
        )

        await send_modlog(
            interaction.guild,
            f"🧹 {interaction.user} deleted {len(deleted)} messages."
        )
    except discord.HTTPException:
        await interaction.followup.send(
            "I couldn't delete the messages."
        )

@bot.tree.command(name="setmodlog", description="Set the moderation log channel")
async def setmodlog(
    interaction: discord.Interaction,
    channel: discord.TextChannel
):
    if not await is_moderator(interaction):
        return

    with db() as con:
        con.execute("""
        INSERT INTO settings (guild_id, modlog_channel)
        VALUES (?, ?)
        ON CONFLICT(guild_id)
        DO UPDATE SET modlog_channel=excluded.modlog_channel
        """, (interaction.guild.id, channel.id))

    await interaction.response.send_message(
        f"✅ Moderation logs will be sent to {channel.mention}."
    )

# =========================
# FUN COMMANDS
# =========================

@bot.tree.command(name="coinflip", description="Flip a coin")
async def coinflip(interaction: discord.Interaction):
    result = random.choice(["Heads", "Tails"])
    await interaction.response.send_message(
        f"🪙 The coin landed on **{result}**!"
    )

@bot.tree.command(name="8ball", description="Ask the magic 8-ball")
async def eightball(
    interaction: discord.Interaction,
    question: str
):
    answers = [
        "Yes!",
        "Definitely!",
        "No!",
        "Probably not.",
        "Ask again later.",
        "The future is unclear.",
        "Absolutely!",
        "I don't think so."
    ]

    await interaction.response.send_message(
        f"🎱 {random.choice(answers)}"
    )

@bot.tree.command(name="daily", description="Collect daily coins")
async def daily(interaction: discord.Interaction):
    user = get_user(interaction.guild.id, interaction.user.id)
    now = int(time.time())
    last_daily = user[2]

    if now - last_daily < 86400:
        remaining = 86400 - (now - last_daily)
        hours = remaining // 3600
        minutes = (remaining % 3600) // 60

        await interaction.response.send_message(
            f"⏰ Come back in {hours}h {minutes}m.",
            ephemeral=True
        )
        return

    reward = random.randint(50, 150)

    update_user(
        interaction.guild.id,
        interaction.user.id,
        coins=reward,
        daily=now
    )

    await interaction.response.send_message(
        f"💰 You collected **{reward} coins**!"
    )

# =========================
# XP AND LEVELS
# =========================

xp_cooldowns = {}
spam_tracker = defaultdict(deque)

def calculate_level(xp):
    return int((xp / 100) ** 0.5)

@bot.tree.command(name="rank", description="Check your level and XP")
async def rank(
    interaction: discord.Interaction,
    member: discord.Member = None
):
    member = member or interaction.user
    data = get_user(interaction.guild.id, member.id)

    xp = data[0]
    level = calculate_level(xp)
    next_level_xp = ((level + 1) ** 2) * 100

    await interaction.response.send_message(
        f"🏆 **{member.display_name}'s Rank**\n"
        f"Level: **{level}**\n"
        f"XP: **{xp} / {next_level_xp}**\n"
        f"Coins: **{data[1]}**"
    )

@bot.tree.command(name="leaderboard", description="View the XP leaderboard")
async def leaderboard(interaction: discord.Interaction):
    with db() as con:
        rows = con.execute("""
        SELECT user_id, xp FROM users
        WHERE guild_id=?
        ORDER BY xp DESC LIMIT 10
        """, (interaction.guild.id,)).fetchall()

    if not rows:
        await interaction.response.send_message(
            "The leaderboard is empty."
        )
        return

    lines = []

    for position, (user_id, xp) in enumerate(rows, start=1):
        member = interaction.guild.get_member(user_id)
        name = member.display_name if member else f"User {user_id}"
        lines.append(
            f"**{position}.** {name} — Level {calculate_level(xp)} ({xp} XP)"
        )

    await interaction.response.send_message(
        "🏆 **RSS LEAGUE LEADERBOARD**\n\n" + "\n".join(lines)
    )

# =========================
# ANTI-SPAM AND XP SYSTEM
# =========================

@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return

    now = time.time()
    user_key = (message.guild.id, message.author.id)

    recent = spam_tracker[user_key]
    recent.append(now)

    while recent and now - recent[0] > 7:
        recent.popleft()

    if len(recent) >= 6:
        try:
            await message.delete()
            await message.channel.send(
                f"⚠️ {message.author.mention}, slow down! Anti-spam activated.",
                delete_after=5
            )
            await send_modlog(
                message.guild,
                f"🚨 Anti-spam triggered for {message.author}."
            )
        except discord.HTTPException:
            pass

        recent.clear()
        return

    if now - xp_cooldowns.get(user_key, 0) >= 60:
        xp_gain = random.randint(5, 15)

        update_user(
            message.guild.id,
            message.author.id,
            xp=xp_gain
        )

        xp_cooldowns[user_key] = now

# =========================
# STARTUP
# =========================

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")

    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as error:
        print("COMMAND SYNC ERROR:", repr(error))

    await bot.change_presence(
        activity=discord.Game(name="RSS League | Football")
    )

bot.run(BOT_TOKEN)
