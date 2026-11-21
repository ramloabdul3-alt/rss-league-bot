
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

# ================= CONFIG =================

TOKEN = os.getenv("BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
AI_MODEL = "openai/gpt-oss-20b"

if not TOKEN:
    raise RuntimeError("Missing BOT_TOKEN in Render.")

if not GROQ_API_KEY:
    raise RuntimeError("Missing GROQ_API_KEY in Render.")

ai = Groq(api_key=GROQ_API_KEY)

intents = discord.Intents.default()
intents.members = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)

# ================= DATABASE =================

db = sqlite3.connect("rss_league.db")

db.execute("""
CREATE TABLE IF NOT EXISTS users (
guild_id INTEGER,
user_id INTEGER,
xp INTEGER DEFAULT 0,
coins INTEGER DEFAULT 0,
last_daily TEXT DEFAULT '',
PRIMARY KEY(guild_id,user_id))
""")

db.execute("""
CREATE TABLE IF NOT EXISTS warnings (
id INTEGER PRIMARY KEY AUTOINCREMENT,
guild_id INTEGER,
user_id INTEGER,
moderator_id INTEGER,
reason TEXT)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS settings (
guild_id INTEGER PRIMARY KEY,
modlog_channel INTEGER)
""")

db.commit()

def get_user(guild, user):
    db.execute(
        "INSERT OR IGNORE INTO users (guild_id,user_id) VALUES (?,?)",
        (guild,user)
    )
    db.commit()
    return db.execute(
        "SELECT xp,coins,last_daily FROM users WHERE guild_id=? AND user_id=?",
        (guild,user)
    ).fetchone()

def add_xp(guild, user, amount):
    get_user(guild,user)
    db.execute(
        "UPDATE users SET xp=xp+? WHERE guild_id=? AND user_id=?",
        (amount,guild,user)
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
            await channel.send(message)

# ================= AI =================

SYSTEM = """
You are RSS League Bot AI.
Your personality is intelligent, friendly and funny.
You are the assistant for a football and gaming community.
Answer naturally, clearly and helpfully.
You can discuss football, gaming, Discord and general topics.
Never claim you performed moderation actions.
"""

def ai_reply(prompt, instruction=None):
    messages = [{"role":"system","content":SYSTEM}]

    if instruction:
        messages.append({"role":"system","content":instruction})

    messages.append({"role":"user","content":prompt})

    result = ai.chat.completions.create(
        model=AI_MODEL,
        messages=messages,
        temperature=0.8,
        max_completion_tokens=700
    )
    return result.choices[0].message.content or "I couldn't answer that."

# ================= STARTUP =================

@bot.event
async def on_ready():
    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} commands.")
    except Exception as error:
        print("Sync error:", error)

    print(f"RSS League Bot online: {bot.user}")

# ================= XP AND SPAM =================

cooldowns = {}
messages = defaultdict(deque)

@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return

    key = (message.guild.id,message.author.id)
    now = time.time()

    if now-cooldowns.get(key,0) >= 60:
        old_xp = get_user(*key)[0]
        amount = random.randint(5,15)
        add_xp(*key,amount)
        new_xp = old_xp+amount
        cooldowns[key] = now

        if old_xp//100 < new_xp//100:
            await message.channel.send(
                f"🎉 {message.author.mention} reached level {new_xp//100}!"
            )

    recent = messages[key]
    recent.append(now)

    while recent and now-recent[0] > 8:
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
        except discord.HTTPException:
            pass

    await bot.process_commands(message)

# ================= MODERATION =================

@bot.tree.command(name="ban",description="Ban a member")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction: discord.Interaction, member: discord.Member, reason: str="No reason provided"):
    await interaction.response.defer(ephemeral=True)
    await member.ban(reason=reason)
    await interaction.followup.send(f"🔨 Banned {member}. Reason: {reason}")
    await modlog(interaction.guild,f"🔨 {member} banned by {interaction.user}. Reason: {reason}")

@bot.tree.command(name="kick",description="Kick a member")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(interaction: discord.Interaction, member: discord.Member, reason: str="No reason provided"):
    await member.kick(reason=reason)
    await interaction.response.send_message(f"👢 Kicked {member}. Reason: {reason}",ephemeral=True)
    await modlog(interaction.guild,f"👢 {member} kicked by {interaction.user}. Reason: {reason}")

@bot.tree.command(name="timeout",description="Timeout a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout(interaction: discord.Interaction, member: discord.Member, minutes: app_commands.Range[int,1,10080], reason: str="No reason provided"):
    await member.timeout(timedelta(minutes=minutes),reason=reason)
    await interaction.response.send_message(f"⏳ {member.mention} timed out for {minutes} minutes.",ephemeral=True)
    await modlog(interaction.guild,f"⏳ {member} timed out by {interaction.user}. Reason: {reason}")

@bot.tree.command(name="warn",description="Warn a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def warn(interaction: discord.Interaction, member: discord.Member, reason: str):
    db.execute(
        "INSERT INTO warnings (guild_id,user_id,moderator_id,reason) VALUES (?,?,?,?)",
        (interaction.guild.id,member.id,interaction.user.id,reason)
    )
    db.commit()
    await interaction.response.send_message(f"⚠️ {member.mention} warned. Reason: {reason}",ephemeral=True)
    await modlog(interaction.guild,f"⚠️ {member} warned by {interaction.user}: {reason}")

@bot.tree.command(name="warnings",description="View a member's warnings")
@app_commands.checks.has_permissions(moderate_members=True)
async def warnings(interaction: discord.Interaction, member: discord.Member):
    rows = db.execute(
        "SELECT reason FROM warnings WHERE guild_id=? AND user_id=?",
        (interaction.guild.id,member.id)
    ).fetchall()

    if not rows:
        return await interaction.response.send_message("No warnings found.",ephemeral=True)

    result = "\n".join(f"{i}. {row[0]}" for i,row in enumerate(rows,1))
    await interaction.response.send_message(f"⚠️ Warnings for {member}:\n{result[:1800]}",ephemeral=True)

@bot.tree.command(name="clear",description="Delete messages")
@app_commands.checks.has_permissions(manage_messages=True)
async def clear(interaction: discord.Interaction, amount: app_commands.Range[int,1,100]):
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)
    await interaction.followup.send(f"🧹 Deleted {len(deleted)} messages.",ephemeral=True)
    await modlog(interaction.guild,f"🧹 {interaction.user} deleted {len(deleted)} messages.")

@bot.tree.command(name="setmodlog",description="Set moderation log channel")
@app_commands.checks.has_permissions(manage_guild=True)
async def setmodlog(interaction: discord.Interaction, channel: discord.TextChannel):
    db.execute(
        "INSERT OR REPLACE INTO settings VALUES (?,?)",
        (interaction.guild.id,channel.id)
    )
    db.commit()
    await interaction.response.send_message(f"✅ Mod logs set to {channel.mention}.",ephemeral=True)

# ================= AI COMMANDS =================

@bot.tree.command(name="ask",description="Chat with RSS League AI")
async def ask(interaction: discord.Interaction, question: str):
    await interaction.response.defer(thinking=True)
    try:
        answer = await asyncio.to_thread(ai_reply,question)
        await interaction.followup.send(answer[:1900])
    except Exception as error:
        print("AI error:",error)
        await interaction.followup.send("⚠️ AI unavailable. Check your Groq API key and usage limits.")

@bot.tree.command(name="translate",description="Translate text")
async def translate(interaction: discord.Interaction, language: str, text: str):
    await interaction.response.defer(thinking=True)
    try:
        answer = await asyncio.to_thread(
            ai_reply,text,f"Translate into {language}. Return only the translation."
        )
        await interaction.followup.send(answer[:1900])
    except Exception as error:
        print("Translation error:",error)
        await interaction.followup.send("Translation unavailable.")

@bot.tree.command(name="summarize",description="Summarize text")
async def summarize(interaction: discord.Interaction, text: str):
    await interaction.response.defer(thinking=True)
    try:
        answer = await asyncio.to_thread(
            ai_reply,text,"Summarize this clearly and briefly."
        )
        await interaction.followup.send(answer[:1900])
    except Exception as error:
        print("Summary error:",error)
        await interaction.followup.send("Summary unavailable.")

@bot.tree.command(name="joke",description="Get a joke from RSS League AI")
async def joke(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    try:
        answer = await asyncio.to_thread(
            ai_reply,"Tell me one funny, clean joke."
        )
        await interaction.followup.send(answer[:1900])
    except Exception as error:
        print("Joke error:",error)
        await interaction.followup.send("I couldn't think of a joke.")

# ================= FUN COMMANDS =================

@bot.tree.command(name="coinflip",description="Flip a coin")
async def coinflip(interaction: discord.Interaction):
    await interaction.response.send_message(
        f"🪙 {random.choice(['Heads','Tails'])}!"
    )

@bot.tree.command(name="8ball",description="Ask the magic 8-ball")
async def eightball(interaction: discord.Interaction, question: str):
    answers = [
        "Absolutely! ✅","No doubt! 🔥","Maybe... 👀",
        "Ask again later. ⏳","Not looking good. 😬",
        "Definitely not. ❌"
    ]
    await interaction.response.send_message(
        f"🎱 **{question}**\n{random.choice(answers)}"
    )

@bot.tree.command(name="daily",description="Collect daily coins")
async def daily(interaction: discord.Interaction):
    xp,coins,last = get_user(interaction.guild.id,interaction.user.id)
    today = datetime.now(timezone.utc).date().isoformat()

    if last == today:
        return await interaction.response.send_message(
            "⏳ You already claimed today's reward.",ephemeral=True
        )

    reward = random.randint(50,150)
    db.execute(
        "UPDATE users SET coins=coins+?,last_daily=? WHERE guild_id=? AND user_id=?",
        (reward,today,interaction.guild.id,interaction.user.id)
    )
    db.commit()
    await interaction.response.send_message(f"🎁 You received **{reward} coins**!")

@bot.tree.command(name="rank",description="View XP and level")
async def rank(interaction: discord.Interaction, member: discord.Member=None):
    member = member or interaction.user
    xp,coins,last = get_user(interaction.guild.id,member.id)
    level = xp//100
    progress = xp%100
    bar = "🟦"*(progress//10)+"⬜"*(10-progress//10)

    await interaction.response.send_message(
        f"🏅 **{member.display_name}'s Profile**\n"
        f"Level: **{level}**\nXP: **{xp}**\n"
        f"{bar} {progress}/100\nCoins: **{coins}**"
    )

@bot.tree.command(name="leaderboard",description="View XP leaderboard")
async def leaderboard(interaction: discord.Interaction):
    rows = db.execute(
        "SELECT user_id,xp FROM users WHERE guild_id=? ORDER BY xp DESC LIMIT 10",
        (interaction.guild.id,)
    ).fetchall()

    if not rows:
        return await interaction.response.send_message("No leaderboard entries yet!")

    lines = []
    for position,(user_id,xp) in enumerate(rows,1):
        member = interaction.guild.get_member(user_id)
        name = member.display_name if member else f"User {user_id}"
        lines.append(f"**{position}.** {name} — Level {xp//100} ({xp} XP)")

    await interaction.response.send_message(
        "🏆 **RSS Community Leaderboard**\n"+"\n".join(lines)
    )

# ================= ERROR HANDLING =================

@bot.tree.error
async def command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    original = getattr(error,"original",error)

    if isinstance(original,app_commands.MissingPermissions):
        message = "❌ You don't have permission to use this command."
    elif isinstance(original,discord.Forbidden):
        message = "❌ I don't have permission. Check my role permissions."
    else:
        print("Command error:",original)
        message = "⚠️ Something went wrong."

    try:
        if interaction.response.is_done():
            await interaction.followup.send(message,ephemeral=True)
        else:
            await interaction.response.send_message(message,ephemeral=True)
    except discord.HTTPException:
        pass

# ================= RUN =================

bot.run(TOKEN)
