

import os
import sqlite3
import discord
from discord import app_commands
from discord.ext import commands

# RSS LEAGUE BOT
# Version 1.0

db = sqlite3.connect("rss_league.db")
db.row_factory = sqlite3.Row

db.executescript("""
CREATE TABLE IF NOT EXISTS clubs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE
);

CREATE TABLE IF NOT EXISTS matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    home TEXT NOT NULL,
    away TEXT NOT NULL,
    hg INTEGER NOT NULL,
    ag INTEGER NOT NULL,
    kickoff TEXT DEFAULT '',
    played INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS players (
    player TEXT NOT NULL COLLATE NOCASE,
    club TEXT NOT NULL COLLATE NOCASE,
    goals INTEGER DEFAULT 0,
    assists INTEGER DEFAULT 0,
    PRIMARY KEY(player, club)
);
""")
db.commit()

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)


def get_club(name):
    return db.execute(
        "SELECT * FROM clubs WHERE name = ?",
        (name,)
    ).fetchone()


def admin_only():
    return app_commands.checks.has_permissions(administrator=True)


@bot.event
async def on_ready():
    await bot.tree.sync()
    print(f"RSS League Bot online as {bot.user}")
    await bot.change_presence(
        activity=discord.Game(name="RSS League | Football")
    )


# REGISTER CLUB
@bot.tree.command(name="registerclub", description="Register a new league club")
@admin_only()
async def registerclub(interaction: discord.Interaction, name: str):
    try:
        db.execute("INSERT INTO clubs (name) VALUES (?)", (name,))
        db.commit()
        await interaction.response.send_message(
            f"✅ **{name}** has joined the RSS League!"
        )
    except sqlite3.IntegrityError:
        await interaction.response.send_message(
            "❌ That club is already registered.",
            ephemeral=True
        )


# REMOVE CLUB
@bot.tree.command(name="removeclub", description="Remove a club from the league")
@admin_only()
async def removeclub(interaction: discord.Interaction, name: str):
    club = get_club(name)
    if not club:
        await interaction.response.send_message(
            "❌ Club not found.", ephemeral=True
        )
        return

    db.execute("DELETE FROM clubs WHERE name = ?", (name,))
    db.execute(
        "DELETE FROM matches WHERE home = ? OR away = ?",
        (name, name)
    )
    db.execute("DELETE FROM players WHERE club = ?", (name,))
    db.commit()

    await interaction.response.send_message(
        f"🗑️ **{name}** has been removed from the league."
    )


# CLUB LIST
@bot.tree.command(name="clubs", description="View all registered clubs")
async def clubs(interaction: discord.Interaction):
    rows = db.execute("SELECT name FROM clubs ORDER BY name").fetchall()

    if not rows:
        await interaction.response.send_message("No clubs registered yet.")
        return

    embed = discord.Embed(
        title="🏆 RSS LEAGUE | REGISTERED CLUBS",
        color=discord.Color.blue()
    )
    embed.description = "\n".join(
        f"⚽ {i}. {row['name']}"
        for i, row in enumerate(rows, 1)
    )
    await interaction.response.send_message(embed=embed)


# LEAGUE TABLE
@bot.tree.command(name="table", description="Display the official league table")
async def table(interaction: discord.Interaction):
    clubs_list = db.execute(
        "SELECT name FROM clubs"
    ).fetchall()

    if not clubs_list:
        await interaction.response.send_message("No clubs registered yet.")
        return

    standings = []

    for club in clubs_list:
        name = club["name"]
        played = won = drawn = lost = gf = ga = points = 0

        matches = db.execute("""
            SELECT * FROM matches
            WHERE played = 1 AND (home = ? OR away = ?)
        """, (name, name)).fetchall()

        for match in matches:
            played += 1

            if match["home"].lower() == name.lower():
                scored, conceded = match["hg"], match["ag"]
            else:
                scored, conceded = match["ag"], match["hg"]

            gf += scored
            ga += conceded

            if scored > conceded:
                won += 1
                points += 3
            elif scored == conceded:
                drawn += 1
                points += 1
            else:
                lost += 1

        standings.append({
            "name": name,
            "P": played,
            "W": won,
            "D": drawn,
            "L": lost,
            "GF": gf,
            "GA": ga,
            "GD": gf - ga,
            "PTS": points
        })

    standings.sort(
        key=lambda x: (
            -x["PTS"], -x["GD"], -x["GF"], x["name"].lower()
        )
    )

    lines = [
        f"`{i:02}` **{c['name']}** | "
        f"{c['P']}P {c['W']}W {c['D']}D {c['L']}L | "
        f"{c['GF']}:{c['GA']} | GD {c['GD']:+} | "
        f"**{c['PTS']} pts**"
        for i, c in enumerate(standings, 1)
    ]

    embed = discord.Embed(
        title="🏆 RSS LEAGUE | OFFICIAL STANDINGS",
        description="\n".join(lines),
        color=discord.Color.gold()
    )
    embed.set_footer(text="3 points for a win • 1 point for a draw")
    await interaction.response.send_message(embed=embed)


# RECORD MATCH RESULT
@bot.tree.command(name="result", description="Publish an official match result")
@admin_only()
async def result(
    interaction: discord.Interaction,
    home: str,
    away: str,
    home_goals: app_commands.Range[int, 0, 99],
    away_goals: app_commands.Range[int, 0, 99]
):
    if not get_club(home) or not get_club(away):
        await interaction.response.send_message(
            "❌ Both clubs must be registered first.",
            ephemeral=True
        )
        return

    if home.lower() == away.lower():
        await interaction.response.send_message(
            "❌ A club cannot play against itself.",
            ephemeral=True
        )
        return

    db.execute("""
        INSERT INTO matches (home, away, hg, ag, played)
        VALUES (?, ?, ?, ?, 1)
    """, (home, away, home_goals, away_goals))
    db.commit()

    embed = discord.Embed(
        title="⚽ OFFICIAL MATCH RESULT",
        description=(
            f"**{home}**  {home_goals} - {away_goals}  **{away}**"
        ),
        color=discord.Color.green()
    )
    embed.set_footer(text="RSS League | Official Results")
    await interaction.response.send_message(embed=embed)


# ADD FIXTURE
@bot.tree.command(name="fixture", description="Schedule a league fixture")
@admin_only()
async def fixture(
    interaction: discord.Interaction,
    home: str,
    away: str,
    kickoff: str
):
    if not get_club(home) or not get_club(away):
        await interaction.response.send_message(
            "❌ Both clubs must be registered first.",
            ephemeral=True
        )
        return

    if home.lower() == away.lower():
        await interaction.response.send_message(
            "❌ A club cannot play against itself.",
            ephemeral=True
        )
        return

    db.execute("""
        INSERT INTO matches (home, away, hg, ag, kickoff, played)
        VALUES (?, ?, 0, 0, ?, 0)
    """, (home, away, kickoff))
    db.commit()

    await interaction.response.send_message(
        f"📅 **NEW FIXTURE**\n{home} vs {away}\nKickoff: {kickoff}"
    )


# VIEW FIXTURES
@bot.tree.command(name="fixtures", description="View upcoming fixtures")
async def fixtures(interaction: discord.Interaction):
    rows = db.execute("""
        SELECT * FROM matches
        WHERE played = 0
        ORDER BY id
    """).fetchall()

    if not rows:
        await interaction.response.send_message(
            "No upcoming fixtures scheduled."
        )
        return

    embed = discord.Embed(
        title="📅 RSS LEAGUE | UPCOMING FIXTURES",
        color=discord.Color.blue()
    )

    for match in rows[:25]:
        embed.add_field(
            name=f"{match['home']} vs {match['away']}",
            value=f"Kickoff: {match['kickoff'] or 'TBC'}",
            inline=False
        )

    await interaction.response.send_message(embed=embed)


# RECORD PLAYER SEASON TOTALS
@bot.tree.command(name="recordplayer", description="Update a player's season statistics")
@admin_only()
async def recordplayer(
    interaction: discord.Interaction,
    player: str,
    club: str,
    goals: app_commands.Range[int, 0, 999],
    assists: app_commands.Range[int, 0, 999]
):
    if not get_club(club):
        await interaction.response.send_message(
            "❌ Club not found.", ephemeral=True
        )
        return

    db.execute("""
        INSERT INTO players (player, club, goals, assists)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(player, club) DO UPDATE SET
        goals = excluded.goals,
        assists = excluded.assists
    """, (player, club, goals, assists))
    db.commit()

    await interaction.response.send_message(
        f"✅ **{player}** ({club}) statistics updated.\n"
        f"Goals: {goals} | Assists: {assists}"
    )


# TOP SCORERS
@bot.tree.command(name="topscorers", description="View the Golden Boot standings")
async def topscorers(interaction: discord.Interaction):
    rows = db.execute("""
        SELECT player, club, SUM(goals) AS total
        FROM players
        GROUP BY player, club
        ORDER BY total DESC, player
        LIMIT 15
    """).fetchall()

    if not rows:
        await interaction.response.send_message(
            "No player statistics recorded yet."
        )
        return

    embed = discord.Embed(
        title="🥇 RSS LEAGUE | GOLDEN BOOT",
        color=discord.Color.gold()
    )
    embed.description = "\n".join(
        f"**{i}. {r['player']}** — {r['club']} — "
        f"**{r['total']} goals**"
        for i, r in enumerate(rows, 1)
    )
    await interaction.response.send_message(embed=embed)


# TOP ASSISTS
@bot.tree.command(name="assists", description="View the assist leaderboard")
async def assists(interaction: discord.Interaction):
    rows = db.execute("""
        SELECT player, club, SUM(assists) AS total
        FROM players
        GROUP BY player, club
        ORDER BY total DESC, player
        LIMIT 15
    """).fetchall()

    if not rows:
        await interaction.response.send_message(
            "No player statistics recorded yet."
        )
        return

    embed = discord.Embed(
        title="🎯 RSS LEAGUE | ASSIST LEADERS",
        color=discord.Color.blue()
    )
    embed.description = "\n".join(
        f"**{i}. {r['player']}** — {r['club']} — "
        f"**{r['total']} assists**"
        for i, r in enumerate(rows, 1)
    )
    await interaction.response.send_message(embed=embed)


# HELP
@bot.tree.command(name="help", description="View RSS League Bot commands")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🤖 RSS LEAGUE BOT | COMMAND CENTRE",
        description="Official league management commands",
        color=discord.Color.gold()
    )
    embed.add_field(
        name="⚽ PUBLIC COMMANDS",
        value=(
            "`/table` — League standings\n"
            "`/clubs` — Registered clubs\n"
            "`/fixtures` — Upcoming fixtures\n"
            "`/topscorers` — Golden Boot\n"
            "`/assists` — Assist leaderboard"
        ),
        inline=False
    )
    embed.add_field(
        name="🛡️ ADMIN COMMANDS",
        value=(
            "`/registerclub` — Register club\n"
            "`/removeclub` — Remove club\n"
            "`/result` — Publish result\n"
            "`/fixture` — Schedule match\n"
            "`/recordplayer` — Update player stats"
        ),
        inline=False
    )
    await interaction.response.send_message(embed=embed)


# ERROR HANDLING
@bot.tree.error
async def on_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError
):
    if isinstance(error, app_commands.errors.MissingPermissions):
        message = "❌ Only server administrators can use this command."
    else:
        print(f"Command error: {error}")
        message = "Something went wrong. Please try again."

    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(
            message, ephemeral=True
        )


# START BOT
TOKEN = os.getenv("BOT_TOKEN")

if not TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing!")

bot.run(TOKEN)
