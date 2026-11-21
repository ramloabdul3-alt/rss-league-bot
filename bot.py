
import os
import time
import random
import sqlite3
import asyncio
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands
from discord import app_commands
from groq import Groq

# =============== CONFIGURATION ===============

TOKEN = os.getenv("BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")

if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing in Render.")

if not GROQ_API_KEY:
    raise RuntimeError("GROQ_API_KEY is missing in Render.")

AI_MODEL = "llama-3.3-70b-versatile"
ai = Groq(api_key=GROQ_API_KEY)

intents = discord.Intents.default()
intents.members = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)

# =============== DATABASE ===============

db = sqlite3.connect("rss_league.db", check_same_thread=False)

db.execute("""
CREATE TABLE IF NOT EXISTS users (
    guild_id INTEGER,
    user_id INTEGER,
    xp INTEGER DEFAULT 0,
    coins INTEGER DEFAULT 0,
    last_daily TEXT DEFAULT '',
    PRIMARY KEY (guild_id, user_id)
)
""")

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
    modlog_channel INTEGER
)
""")

db.commit()

def get_user(guild_id, user_id):
    db.execute(
        "INSERT OR IGNORE INTO users (guild_id,user_id) VALUES (?,?)",
        (guild_id, user_id)
    )
    db.commit()

    return db.execute(
        "SELECT xp,coins,last_daily FROM users WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone()

def add_xp(guild_id, user_id, amount):
    get_user(guild_id, user_id)

    db.execute(
        "UPDATE users SET xp=xp+? WHERE guild_id=? AND user_id=?",
        (amount, guild_id, user_id)
    )
    db.commit()

async def modlog(guild, message):
    row = db.execute(
        "SELECT modlog_channel FROM settings WHERE guild_id=?",
        (guild.id,)
    ).fetchone()

    if row and row[0]:
        channel = guild.get_channel(row[0])

        if channel:
            try:
                await channel.send(message)
            except discord.HTTPException:
                pass

# =============== AI SYSTEM ===============

SYSTEM_PROMPT = """
You are RSS League Bot AI.

Your personality is mixed:
- Intelligent
- Friendly
- Funny
- Confident
- Helpful

You are the official AI assistant of the RSS community.

You can talk about football, gaming, Discord,
community topics and general questions.

Keep answers natural and useful.
Do not pretend to perform moderation actions.
"""

def ai_reply(prompt, instruction=None):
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
        max_tokens=800
    )

    answer = response.choices[0].message.content

    if not answer:
        return "I couldn't generate an answer. Please try again!"

    return answer.strip()

async def run_ai(interaction, prompt, instruction=None):
    await interaction.response.defer(thinking=True)

    try:
        answer = await asyncio.to_thread(
            ai_reply, prompt, instruction
        )

        if not answer:
            answer = "Sorry! I couldn't generate an answer."

        # Discord messages have a 2,000-character limit.
        for start in range(0, len(answer), 1900):
            await interaction.followup.send(
                answer[start:start + 1900]
            )

    except Exception as error:
        print("GROQ AI ERROR:", repr(error))

        try:
            await interaction.followup.send(
                "⚠️ RSS AI couldn't respond. Please try again later."
            )
        except discord.HTTPException:
            pass

# =============== STARTUP ===============

@bot.event
async def on_ready():
    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as error:
        print("COMMAND SYNC ERROR:", repr(error))

    print(f"RSS League Bot online as {bot.user}")

# =============== XP AND SPAM ===============

xp_cooldowns = {}
message_history = defaultdict(deque)

@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return

    key = (message.guild.id, message.author.id)
    now = time.time()

    if now - xp_cooldowns.get(key, 0) >= 60:
        old_xp = get_user(*key)[0]
        earned = random.randint(5, 15)

        add_xp(*key, earned)
        new_xp = old_xp + earned

        xp_cooldowns[key] = now

        if old_xp // 100 < new_xp // 100:
            await message.channel.send(
                f"🎉 {message.author.mention} "
                f"reached level **{new_xp // 100}**!"
            )

    recent = message_history[key]
    recent.append(now)

    while recent and now - recent[0] > 8:
        recent.popleft()

    if len(recent) >= 6:
        recent.clear()

        try:
            await message.author.timeout(
                timedelta(minutes=1),
                reason="Automatic spam protection"
            )

            await modlog(
                message.guild,
                f"🛡️ {message.author} timed out for spam."
            )

        except (discord.Forbidden, discord.HTTPException):
            pass

    await bot.process_commands(message)

# =============== MODERATION ===============

@bot.tree.command(name="ban", description="Ban a member")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction: discord.Interaction,
              member: discord.Member,
              reason: str = "No reason provided"):

    await interaction.response.defer(ephemeral=True)
    await member.ban(reason=reason)

    await interaction.followup.send(
        f"🔨 Banned {member}. Reason: {reason}"
    )

    await modlog(
        interaction.guild,
        f"🔨 {member} banned by {interaction.user}. Reason: {reason}"
    )

@bot.tree.command(name="kick", description="Kick a member")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(interaction: discord.Interaction,
               member: discord.Member,
               reason: str = "No reason provided"):

    await member.kick(reason=reason)

    await interaction.response.send_message(
        f"👢 Kicked {member}. Reason: {reason}",
        ephemeral=True
    )

    await modlog(
        interaction.guild,
        f"👢 {member} kicked by {interaction.user}. Reason: {reason}"
    )

@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout(interaction: discord.Interaction,
                  member: discord.Member,
                  minutes: app_commands.Range[int, 1, 10080],
                  reason: str = "No reason provided"):

    await member.timeout(
        timedelta(minutes=minutes),
        reason=reason
    )

    await interaction.response.send_message(
        f"⏳ {member.mention} timed out for {minutes} minutes.",
        ephemeral=True
    )

    await modlog(
        interaction.guild,
        f"⏳ {member} timed out by {interaction.user}. Reason: {reason}"
    )

@bot.tree.command(name="warn", description="Warn a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def warn(interaction: discord.Interaction,
               member: discord.Member,
               reason: str):

    db.execute(
        "INSERT INTO warnings (guild_id,user_id,moderator_id,reason) VALUES (?,?,?,?)",
        (interaction.guild.id, member.id, interaction.user.id, reason)
    )
    db.commit()

    await interaction.response.send_message(
        f"⚠️ {member.mention} has been warned. Reason: {reason}",
        ephemeral=True
    )

    await modlog(
        interaction.guild,
        f"⚠️ {member} warned by {interaction.user}. Reason: {reason}"
    )

@bot.tree.command(name="warnings", description="View member warnings")
@app_commands.checks.has_permissions(moderate_members=True)
async def warnings(interaction: discord.Interaction,
                   member: discord.Member):

    rows = db.execute(
        "SELECT moderator_id,reason FROM warnings WHERE guild_id=? AND user_id=?",
        (interaction.guild.id, member.id)
    ).fetchall()

    if not rows:
        return await interaction.response.send_message(
            "✅ No warnings found.",
            ephemeral=True
        )

    result = "\n".join(
        f"**{i}.** {reason} (Moderator ID: {mod_id})"
        for i, (mod_id, reason) in enumerate(rows, 1)
    )

    await interaction.response.send_message(
        result[:1900],
        ephemeral=True
    )

@bot.tree.command(name="clear", description="Delete messages")
@app_commands.checks.has_permissions(manage_messages=True)
async def clear(interaction: discord.Interaction,
                amount: app_commands.Range[int, 1, 100]):

    await interaction.response.defer(ephemeral=True)

    deleted = await interaction.channel.purge(limit=amount)

    await interaction.followup.send(
        f"🧹 Deleted {len(deleted)} messages.",
        ephemeral=True
    )

    await modlog(
        interaction.guild,
        f"🧹 {interaction.user} deleted {len(deleted)} messages."
    )

@bot.tree.command(name="setmodlog", description="Set moderation log channel")
@app_commands.checks.has_permissions(manage_guild=True)
async def setmodlog(interaction: discord.Interaction,
                    channel: discord.TextChannel):

    db.execute(
        "INSERT OR REPLACE INTO settings VALUES (?,?)",
        (interaction.guild.id, channel.id)
    )
    db.commit()

    await interaction.response.send_message(
        f"✅ Moderation logs set to {channel.mention}.",
        ephemeral=True
    )

# =============== AI COMMANDS ===============

@bot.tree.command(name="ask", description="Chat with RSS League AI")
async def ask(interaction: discord.Interaction, question: str):
    await run_ai(interaction, question)

@bot.tree.command(name="joke", description="Get a joke from RSS AI")
async def joke(interaction: discord.Interaction):
    await run_ai(
        interaction,
        "Tell me one funny, clean joke for a football Discord community."
    )

@bot.tree.command(name="translate", description="Translate text")
async def translate(interaction: discord.Interaction,
                    language: str,
                    text: str):

    await run_ai(
        interaction,
        text,
        f"Translate this text into {language}. Return only the translation."
    )

@bot.tree.command(name="summarize", description="Summarize text")
async def summarize(interaction: discord.Interaction, text: str):
    await run_ai(
        interaction,
        text,
        "Summarize this text clearly and briefly."
    )

# =============== FUN COMMANDS ===============

@bot.tree.command(name="coinflip", description="Flip a coin")
async def coinflip(interaction: discord.Interaction):
    result = random.choice(["Heads 🪙", "Tails 🪙"])

    await interaction.response.send_message(
        f"{interaction.user.mention} flipped: **{result}**"
    )

@bot.tree.command(name="8ball", description="Ask the magic 8-ball")
async def eightball(interaction: discord.Interaction, question: str):
    answers = [
        "Absolutely! ✅",
        "No doubt about it! 🔥",
        "Maybe... 👀",
        "Ask again later. ⏳",
        "Not looking good. 😬",
        "Definitely not. ❌",
        "The future says yes! 🌟"
    ]

    await interaction.response.send_message(
        f"🎱 **{question}**\n{random.choice(answers)}"
    )

@bot.tree.command(name="daily", description="Collect daily coins")
async def daily(interaction: discord.Interaction):
    xp, coins, last_daily = get_user(
        interaction.guild.id,
        interaction.user.id
    )

    today = datetime.now(timezone.utc).date().isoformat()

    if last_daily == today:
        return await interaction.response.send_message(
            "⏳ You already claimed your daily reward!",
            ephemeral=True
        )

    reward = random.randint(50, 150)

    db.execute(
        "UPDATE users SET coins=coins+?,last_daily=? WHERE guild_id=? AND user_id=?",
        (reward, today, interaction.guild.id, interaction.user.id)
    )
    db.commit()

    await interaction.response.send_message(
        f"🎁 You received **{reward} coins**!"
    )

@bot.tree.command(name="rank", description="View XP and level")
async def rank(interaction: discord.Interaction,
               member: discord.Member = None):

    member = member or interaction.user

    xp, coins, last = get_user(
        interaction.guild.id,
        member.id
    )

    level = xp // 100
    progress = xp % 100

    bar = "🟦" * (progress // 10) + "⬜" * (10 - progress // 10)

    await interaction.response.send_message(
        f"🏅 **{member.display_name}'s Profile**\n"
        f"Level: **{level}**\n"
        f"XP: **{xp}**\n"
        f"{bar} {progress}/100\n"
        f"Coins: **{coins}**"
    )

@bot.tree.command(name="leaderboard", description="View XP leaderboard")
async def leaderboard(interaction: discord.Interaction):

    rows = db.execute(
        "SELECT user_id,xp FROM users WHERE guild_id=? ORDER BY xp DESC LIMIT 10",
        (interaction.guild.id,)
    ).fetchall()

    if not rows:
        return await interaction.response.send_message(
            "No leaderboard entries yet!"
        )

    lines = []

    for position, (user_id, xp) in enumerate(rows, 1):
        member = interaction.guild.get_member(user_id)
        name = member.display_name if member else f"User {user_id}"

        lines.append(
            f"**{position}.** {name} — Level {xp // 100} ({xp} XP)"
        )

    await interaction.response.send_message(
        "🏆 **RSS Community Leaderboard**\n" + "\n".join(lines)
    )

# =============== ERROR HANDLING ===============

@bot.tree.error
async def command_error(interaction, error):
    original = getattr(error, "original", error)

    if isinstance(original, app_commands.MissingPermissions):
        message = "❌ You don't have permission to use this command."

    elif isinstance(original, discord.Forbidden):
        message = "❌ I don't have permission. Check my role permissions."

    else:
        print("DISCORD COMMAND ERROR:", repr(original))
        message = "⚠️ Something went wrong. Check the bot logs."

    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        pass

# =============== RUN BOT ===============

bot.run(TOKEN)
