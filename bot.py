
import os
import hmac
import logging
from aiohttp import web

log = logging.getLogger("dashboard_api")


def create_app(bot):
    app = web.Application()

    async def authenticate(request):
        expected = os.getenv("DASHBOARD_API_SECRET", "")
        supplied = request.headers.get("Authorization", "")

        if not expected:
            raise web.HTTPServiceUnavailable(
                text="Dashboard API secret is not configured"
            )

        if not hmac.compare_digest(
            supplied, f"Bearer {expected}"
        ):
            raise web.HTTPUnauthorized(text="Invalid API key")

    async def health(request):
        await authenticate(request)

        return web.json_response({
            "success": True,
            "bot": bot.user.name if bot.user else None,
            "bot_id": str(bot.user.id) if bot.user else None,
            "online": bot.is_ready()
        })

    async def guilds(request):
        await authenticate(request)

        if not bot.is_ready():
            raise web.HTTPServiceUnavailable(
                text="Bot is starting"
            )

        return web.json_response({
            "success": True,
            "guilds": [
                {
                    "id": str(guild.id),
                    "name": guild.name,
                    "member_count": guild.member_count,
                    "owner_id": str(guild.owner_id)
                }
                for guild in bot.guilds
            ]
        })

    async def guild_details(request):
        await authenticate(request)

        guild_id = request.match_info["guild_id"]

        try:
            guild_id = int(guild_id)
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid server ID")

        guild = bot.get_guild(guild_id)

        if guild is None:
            raise web.HTTPNotFound(
                text="The bot is not in this server"
            )

        return web.json_response({
            "success": True,
            "guild": {
                "id": str(guild.id),
                "name": guild.name,
                "member_count": guild.member_count,
                "owner_id": str(guild.owner_id)
            }
        })

    app.router.add_get("/api/health", health)
    app.router.add_get("/api/guilds", guilds)
    app.router.add_get(
        "/api/guilds/{guild_id}", guild_details
    )

    return app


async def setup(bot):
    secret = os.getenv("DASHBOARD_API_SECRET")

    if not secret:
        log.error("DASHBOARD_API_SECRET is missing")
        return

    port = int(os.getenv("PORT", "8080"))

    runner = web.AppRunner(create_app(bot))
    await runner.setup()

    site = web.TCPSite(
        runner,
        "0.0.0.0",
        port
    )

    await site.start()

    bot.dashboard_api_runner = runner

    log.info("Dashboard API started on port %s", port)
)

    try:
        await member.send(
            embed=make_embed(
                "You received a warning",
                f"Server: {interaction.guild.name}\nReason: {reason}",
                ORANGE
            )
        )
    except discord.HTTPException:
        pass


@bot.tree.command(name="warnings", description="View a member's warnings")
@app_commands.default_permissions(manage_messages=True)
async def warnings(interaction: discord.Interaction,
                   member: discord.Member):

    if not moderator_check(interaction):
        return await respond(interaction, "You need Manage Messages permission.")

    rows = db.execute(
        """SELECT * FROM warnings
        WHERE guild_id = ? AND user_id = ?
        ORDER BY id DESC LIMIT 10""",
        (interaction.guild.id, member.id)
    ).fetchall()

    if not rows:
        return await respond(
            interaction,
            f"{member.mention} has no recorded warnings."
        )

    lines = []

    for row in rows:
        lines.append(
            f"**#{row['id']}** — {row['reason']}\n"
            f"<t:{row['created_at']}:R>"
        )

    embed = make_embed(
        f"Warnings for {member}",
        "\n\n".join(lines),
        ORANGE
    )

    await respond(interaction, embed=embed)


@bot.tree.command(name="clearwarnings", description="Clear a member's warnings")
@app_commands.default_permissions(administrator=True)
async def clearwarnings(interaction: discord.Interaction,
                        member: discord.Member):

    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    db.execute(
        "DELETE FROM warnings WHERE guild_id = ? AND user_id = ?",
        (interaction.guild.id, member.id)
    )
    db.commit()

    await respond(
        interaction,
        f"Cleared all warnings for {member.mention}."
    )

    await send_log(
        interaction.guild,
        "Warnings cleared",
        f"{member.mention}'s warnings were cleared by {interaction.user.mention}.",
        GREEN
    )


@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.default_permissions(moderate_members=True)
@app_commands.describe(minutes="Timeout duration in minutes", reason="Reason")
async def timeout(interaction: discord.Interaction,
                  member: discord.Member,
                  minutes: app_commands.Range[int, 1, 40320],
                  reason: str):

    if not interaction.user.guild_permissions.moderate_members:
        return await respond(interaction, "You need Moderate Members permission.")

    if member.top_role >= interaction.user.top_role:
        return await respond(interaction, "That member has an equal or higher role.")

    try:
        await member.timeout(
            timedelta(minutes=minutes),
            reason=reason
        )
    except discord.Forbidden:
        return await respond(interaction, "I cannot timeout that member. Check my role.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the timeout.")

    await respond(
        interaction,
        f"Timed out {member.mention} for {minutes} minutes."
    )

    await send_log(
        interaction.guild,
        "Member timed out",
        f"{member.mention}\nModerator: {interaction.user.mention}\n"
        f"Duration: {minutes} minutes\nReason: {reason}",
        ORANGE
    )


@bot.tree.command(name="untimeout", description="Remove a member's timeout")
@app_commands.default_permissions(moderate_members=True)
async def untimeout(interaction: discord.Interaction,
                    member: discord.Member,
                    reason: str = "Timeout removed by moderator"):

    if not interaction.user.guild_permissions.moderate_members:
        return await respond(interaction, "You need Moderate Members permission.")

    try:
        await member.timeout(None, reason=reason)
    except discord.Forbidden:
        return await respond(interaction, "I cannot remove this timeout.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the request.")

    await respond(interaction, f"Removed timeout from {member.mention}.")

    await send_log(
        interaction.guild,
        "Timeout removed",
        f"{member.mention}\nModerator: {interaction.user.mention}\nReason: {reason}",
        GREEN
    )


@bot.tree.command(name="kick", description="Kick a member")
@app_commands.default_permissions(kick_members=True)
async def kick(interaction: discord.Interaction,
               member: discord.Member,
               reason: str):

    if not interaction.user.guild_permissions.kick_members:
        return await respond(interaction, "You need Kick Members permission.")

    if member.top_role >= interaction.user.top_role:
        return await respond(interaction, "That member has an equal or higher role.")

    try:
        await member.kick(reason=reason)
    except discord.Forbidden:
        return await respond(interaction, "I cannot kick that member.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the kick.")

    await respond(interaction, f"Kicked **{member}**.")

    await send_log(
        interaction.guild,
        "Member kicked",
        f"**{member}**\nModerator: {interaction.user.mention}\nReason: {reason}",
        RED
    )


@bot.tree.command(name="ban", description="Ban a member")
@app_commands.default_permissions(ban_members=True)
async def ban(interaction: discord.Interaction,
              member: discord.Member,
              reason: str):

    if not interaction.user.guild_permissions.ban_members:
        return await respond(interaction, "You need Ban Members permission.")

    if member.top_role >= interaction.user.top_role:
        return await respond(interaction, "That member has an equal or higher role.")

    try:
        await member.ban(reason=reason)
    except discord.Forbidden:
        return await respond(interaction, "I cannot ban that member.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the ban.")

    await respond(interaction, f"Banned **{member}**.")

    await send_log(
        interaction.guild,
        "Member banned",
        f"**{member}**\nModerator: {interaction.user.mention}\nReason: {reason}",
        RED
    )


@bot.tree.command(name="unban", description="Unban a user by ID")
@app_commands.default_permissions(ban_members=True)
async def unban(interaction: discord.Interaction,
                user_id: str,
                reason: str = "Unbanned by moderator"):

    if not interaction.user.guild_permissions.ban_members:
        return await respond(interaction, "You need Ban Members permission.")

    try:
        target = await bot.fetch_user(int(user_id))
        await interaction.guild.unban(target, reason=reason)
    except ValueError:
        return await respond(interaction, "Enter a valid numeric user ID.")
    except discord.NotFound:
        return await respond(interaction, "That user is not banned.")
    except discord.Forbidden:
        return await respond(interaction, "I cannot unban that user.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the unban.")

    await respond(interaction, f"Unbanned **{target}**.")

    await send_log(
        interaction.guild,
        "Member unbanned",
        f"**{target}**\nModerator: {interaction.user.mention}\nReason: {reason}",
        GREEN
    )


# ==========================================
# CHANNEL MODERATION
# ==========================================

@bot.tree.command(name="purge", description="Delete recent messages")
@app_commands.default_permissions(manage_messages=True)
async def purge(interaction: discord.Interaction,
                amount: app_commands.Range[int, 1, 100]):

    if not interaction.user.guild_permissions.manage_messages:
        return await respond(interaction, "Manage Messages permission required.")

    await interaction.response.defer(ephemeral=True)

    try:
        deleted = await interaction.channel.purge(limit=amount)
    except discord.Forbidden:
        return await respond(interaction, "I cannot delete messages in this channel.")
    except discord.HTTPException:
        return await respond(interaction, "Discord rejected the purge.")

    await respond(
        interaction,
        f"Deleted {len(deleted)} messages."
    )

    await send_log(
        interaction.guild,
        "Messages purged",
        f"{interaction.user.mention} deleted {len(deleted)} messages "
        f"in {interaction.channel.mention}.",
        ORANGE
    )


@bot.tree.command(name="lock", description="Lock the current channel")
@app_commands.default_permissions(manage_channels=True)
async def lock(interaction: discord.Interaction):

    if not interaction.user.guild_permissions.manage_channels:
        return await respond(interaction, "Manage Channels permission required.")

    overwrite = interaction.channel.overwrites_for(interaction.guild.default_role)
    overwrite.send_messages = False

    try:
        await interaction.channel.set_permissions(
            interaction.guild.default_role,
            overwrite=overwrite,
            reason=f"Locked by {interaction.user}"
        )
    except discord.Forbidden:
        return await respond(interaction, "I cannot change this channel's permissions.")

    await respond(interaction, "This channel has been locked.")

    await send_log(
        interaction.guild,
        "Channel locked",
        f"{interaction.channel.mention} locked by {interaction.user.mention}.",
        ORANGE
    )


@bot.tree.command(name="unlock", description="Unlock the current channel")
@app_commands.default_permissions(manage_channels=True)
async def unlock(interaction: discord.Interaction):

    if not interaction.user.guild_permissions.manage_channels:
        return await respond(interaction, "Manage Channels permission required.")

    overwrite = interaction.channel.overwrites_for(interaction.guild.default_role)
    overwrite.send_messages = None

    try:
        await interaction.channel.set_permissions(
            interaction.guild.default_role,
            overwrite=overwrite,
            reason=f"Unlocked by {interaction.user}"
        )
    except discord.Forbidden:
        return await respond(interaction, "I cannot change this channel's permissions.")

    await respond(interaction, "This channel has been unlocked.")

    await send_log(
        interaction.guild,
        "Channel unlocked",
        f"{interaction.channel.mention} unlocked by {interaction.user.mention}.",
        GREEN
    )


@bot.tree.command(name="slowmode", description="Set channel slowmode")
@app_commands.default_permissions(manage_channels=True)
async def slowmode(interaction: discord.Interaction,
                   seconds: app_commands.Range[int, 0, 21600]):

    if not interaction.user.guild_permissions.manage_channels:
        return await respond(interaction, "Manage Channels permission required.")

    try:
        await interaction.channel.edit(
            slowmode_delay=seconds,
            reason=f"Slowmode changed by {interaction.user}"
        )
    except discord.Forbidden:
        return await respond(interaction, "I cannot edit this channel.")

    await respond(interaction, f"Slowmode set to {seconds} seconds.")

    await send_log(
        interaction.guild,
        "Slowmode updated",
        f"{interaction.channel.mention}: {seconds} seconds.",
        BLUE
    )


# ==========================================
# AUTOMOD CONFIGURATION
# ==========================================

@bot.tree.command(name="automod", description="Enable or disable AutoMod")
@app_commands.default_permissions(administrator=True)
@app_commands.choices(
    state=[
        app_commands.Choice(name="Enable", value="on"),
        app_commands.Choice(name="Disable", value="off")
    ]
)
async def automod(interaction: discord.Interaction,
                  state: app_commands.Choice[str]):

    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    enabled = 1 if state.value == "on" else 0

    update_setting(
        interaction.guild.id,
        "automod_enabled",
        enabled
    )

    await respond(
        interaction,
        f"AutoMod is now **{'enabled' if enabled else 'disabled'}**."
    )

    await send_log(
        interaction.guild,
        "AutoMod settings changed",
        f"AutoMod {'enabled' if enabled else 'disabled'} by {interaction.user.mention}.",
        GREEN if enabled else ORANGE
    )


@bot.tree.command(name="setmodlog", description="Set the moderation log channel")
@app_commands.default_permissions(administrator=True)
async def setmodlog(interaction: discord.Interaction,
                    channel: discord.TextChannel):

    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    update_setting(
        interaction.guild.id,
        "modlog_channel",
        channel.id
    )

    await respond(
        interaction,
        f"Moderation logs will now go to {channel.mention}."
    )

    await send_log(
        interaction.guild,
        "Moderation log configured",
        f"Log channel set to {channel.mention}.",
        GREEN
    )


@bot.tree.command(name="automodsettings", description="View AutoMod settings")
@app_commands.default_permissions(manage_guild=True)
async def automodsettings(interaction: discord.Interaction):

    if not interaction.user.guild_permissions.manage_guild:
        return await respond(interaction, "Manage Server permission required.")

    settings = get_settings(interaction.guild.id)

    embed = make_embed(
        "RSS League AutoMod",
        (
            f"**Enabled:** {'Yes' if settings['automod_enabled'] else 'No'}\n"
            f"**Spam limit:** {settings['spam_limit']} messages / 7 seconds\n"
            f"**Mention limit:** {settings['mention_limit']}\n"
            f"**Invite filter:** {'On' if settings['invite_filter'] else 'Off'}\n"
            f"**Timeout:** {settings['punishment_minutes']} minutes\n"
            f"**Log channel:** "
            f"<#{settings['modlog_channel']}>"
            if settings["modlog_channel"] else
            f"**Enabled:** {'Yes' if settings['automod_enabled'] else 'No'}\n"
            f"**Spam limit:** {settings['spam_limit']} messages / 7 seconds\n"
            f"**Mention limit:** {settings['mention_limit']}\n"
            f"**Invite filter:** {'On' if settings['invite_filter'] else 'Off'}\n"
            f"**Timeout:** {settings['punishment_minutes']} minutes\n"
            f"**Log channel:** Not configured"
        ),
        BLUE
    )

    await respond(interaction, embed=embed)


@bot.tree.command(name="setspamlimit", description="Set AutoMod spam threshold")
@app_commands.default_permissions(administrator=True)
async def setspamlimit(interaction: discord.Interaction,
                       messages: app_commands.Range[int, 3, 15]):

    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    update_setting(interaction.guild.id, "spam_limit", messages)

    await respond(
        interaction,
        f"AutoMod spam threshold set to {messages} messages in 7 seconds."
    )


@bot.tree.command(name="setmentionlimit", description="Set mass mention threshold")
@app_commands.default_permissions(administrator=True)
async def setmentionlimit(interaction: discord.Interaction,
                          mentions: app_commands.Range[int, 2, 15]):

    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    update_setting(interaction.guild.id, "mention_limit", mentions)

    await respond(
        interaction,
        f"AutoMod mention threshold set to {mentions}."
    )


@bot.tree.command(name="setpunishment", description="Set AutoMod timeout duration")
@app_commands.default_permissions(administrator=True)
async def setpunishment(interaction: discord.Interaction,
                        minutes: app_commands.Range[int, 1, 1440]):

    if not interaction.user.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    update_setting(interaction.guild.id, "punishment_minutes", minutes)

    await respond(
        interaction,
        f"AutoMod timeout duration set to {minutes} minutes."
    )


# ==========================================
# SERVER INFORMATION
# ==========================================

@bot.tree.command(name="botstatus", description="View RSS League Bot status")
async def botstatus(interaction: discord.Interaction):

    embed = make_embed(
        "RSS League Bot — Online",
        (
            "<a:online:0> **System:** Operational\n"
            f"**Servers:** {len(bot.guilds)}\n"
            f"**Latency:** {round(bot.latency * 1000)} ms\n"
            f"**Python:** {os.sys.version.split()[0]}\n"
            "**Security:** AutoMod enabled where configured"
        ),
        GREEN
    )

    await respond(interaction, embed=embed)


@bot.tree.command(name="help", description="View bot commands")
async def help_command(interaction: discord.Interaction):

    embed = make_embed(
        "RSS League Bot Commands",
        (
            "**Moderation**\n"
            "`/warn` `/warnings` `/clearwarnings`\n"
            "`/timeout` `/untimeout` `/kick`\n"
            "`/ban` `/unban` `/purge`\n\n"
            "**Channel management**\n"
            "`/lock` `/unlock` `/slowmode`\n\n"
            "**AutoMod**\n"
            "`/automod` `/automodsettings`\n"
            "`/setmodlog` `/setspamlimit`\n"
            "`/setmentionlimit` `/setpunishment`\n\n"
            "**Information**\n"
            "`/botstatus` `/help`"
        ),
        BLUE
    )

    await respond(interaction, embed=embed)


# ==========================================
# STARTUP
# ==========================================

@bot.event
async def on_ready():
    print("=" * 45)
    print("RSS LEAGUE BOT IS ONLINE")
    print(f"Logged in as: {bot.user}")
    print(f"Bot ID: {bot.user.id}")
    print(f"Servers: {len(bot.guilds)}")
    print(f"Latency: {round(bot.latency * 1000)} ms")
    print("=" * 45)

    if not rotate_presence.is_running():
        rotate_presence.start()


@bot.event
async def setup_hook():
    # Keep staff_tools.py separate.
    if os.path.isfile("staff_tools.py"):
        try:
            await bot.load_extension("staff_tools")
            print("Loaded staff_tools.py")
        except Exception as error:
            print(f"Could not load staff_tools.py: {error}")

    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as error:
        print(f"Slash command sync failed: {error}")


@bot.event
async def on_error(event, *args, **kwargs):
    import traceback
    print(f"Error in event: {event}")
    traceback.print_exc()


# ONLY ONE BOT STARTUP CALL
bot.run(TOKEN)
