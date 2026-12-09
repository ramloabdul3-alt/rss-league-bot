const express = require("express");
const session = require("express-session");
const cors = require("cors");
const crypto = require("crypto");

const app = express();

const PORT = process.env.PORT || 3000;

const CLIENT_ID = process.env.DISCORD_CLIENT_ID;
const CLIENT_SECRET = process.env.DISCORD_CLIENT_SECRET;
const REDIRECT_URI = process.env.DISCORD_REDIRECT_URI;
const SESSION_SECRET = process.env.SESSION_SECRET;
const BOT_TOKEN = process.env.DISCORD_BOT_TOKEN;

const WEBSITE_URL = "https://rss-league-bot-1.onrender.com";

const BOT_API_URL = process.env.BOT_API_URL;
const DASHBOARD_API_SECRET = process.env.DASHBOARD_API_SECRET;

// Uses the Render environment variable if set; otherwise uses your Discord ID.
const BOT_OWNER_ID =
  process.env.BOT_OWNER_ID || "1510670623754686514";

const DISCORD_API = "https://discord.com/api/v10";

app.set("trust proxy", 1);

app.use(cors({
  origin: WEBSITE_URL,
  credentials: true
}));

app.use(express.json());

app.use(session({
  name: "rssleague.sid",
  secret: SESSION_SECRET,
  resave: false,
  saveUninitialized: false,
  cookie: {
    httpOnly: true,
    secure: true,
    sameSite: "none",
    maxAge: 7 * 24 * 60 * 60 * 1000
  }
}));

// ==========================================
// HELPERS
// ==========================================

function requireLogin(req, res, next) {
  if (!req.session || !req.session.user || !req.session.accessToken) {
    return res.status(401).json({
      error: "Please log in with Discord."
    });
  }

  next();
}

function requireBotOwner(req, res, next) {
  if (!BOT_OWNER_ID) {
    return res.status(503).json({
      error: "Bot owner is not configured."
    });
  }

  if (String(req.session.user.id) !== String(BOT_OWNER_ID)) {
    return res.status(403).json({
      error: "Only the bot owner can change its global profile."
    });
  }

  next();
}

async function discordRequest(url, options = {}) {
  return fetch(DISCORD_API + url, options);
}

async function getUserGuilds(req) {
  const response = await discordRequest("/users/@me/guilds", {
    headers: {
      Authorization: `Bearer ${req.session.accessToken}`
    }
  });

  if (!response.ok) {
    throw new Error("Discord session expired. Please log in again.");
  }

  return response.json();
}

function canManageGuild(guild) {
  if (guild.owner) return true;

  const permissions = BigInt(guild.permissions || "0");

  const ADMINISTRATOR = 1n << 3n;
  const MANAGE_GUILD = 1n << 5n;

  return (
    (permissions & ADMINISTRATOR) !== 0n ||
    (permissions & MANAGE_GUILD) !== 0n
  );
}

async function checkGuildAccess(req, guildId) {
  const guilds = await getUserGuilds(req);

  const guild = guilds.find(item => item.id === guildId);

  if (!guild || !canManageGuild(guild)) {
    return false;
  }

  return true;
}

async function botApi(path, options = {}) {
  if (!BOT_API_URL || !DASHBOARD_API_SECRET) {
    throw new Error("Bot API environment variables are missing.");
  }

  const response = await fetch(
    BOT_API_URL.replace(/\/+$/, "") + path,
    {
      ...options,
      headers: {
        Authorization: `Bearer ${DASHBOARD_API_SECRET}`,
        "Content-Type": "application/json",
        ...(options.headers || {})
      }
    }
  );

  const data = await response.json().catch(() => ({}));

  if (!response.ok) {
    const error = new Error(data.error || "Bot API request failed.");
    error.status = response.status;
    throw error;
  }

  return data;
}

function sendError(res, error) {
  console.error(error);

  const status = error.status || 500;

  res.status(status).json({
    error: status === 500
      ? "The dashboard could not complete that request."
      : error.message
  });
}

// ==========================================
// DISCORD LOGIN
// ==========================================

app.get("/auth/discord", (req, res) => {
  const state = crypto.randomBytes(24).toString("hex");

  req.session.oauthState = state;

  const params = new URLSearchParams({
    client_id: CLIENT_ID,
    redirect_uri: REDIRECT_URI,
    response_type: "code",
    scope: "identify guilds",
    state
  });

  req.session.save(error => {
    if (error) {
      console.error(error);
      return res.status(500).send("Could not start Discord login.");
    }

    res.redirect(
      `https://discord.com/oauth2/authorize?${params.toString()}`
    );
  });
});

app.get("/auth/discord/callback", async (req, res) => {
  try {
    const { code, state, error } = req.query;

    if (error) {
      return res.redirect(WEBSITE_URL);
    }

    if (
      !code ||
      !state ||
      !req.session.oauthState ||
      state !== req.session.oauthState
    ) {
      return res.status(400).send("Invalid Discord login state.");
    }

    delete req.session.oauthState;

    const tokenResponse = await fetch(
      `${DISCORD_API}/oauth2/token`,
      {
        method: "POST",
        headers: {
          "Content-Type": "application/x-www-form-urlencoded"
        },
        body: new URLSearchParams({
          client_id: CLIENT_ID,
          client_secret: CLIENT_SECRET,
          grant_type: "authorization_code",
          code,
          redirect_uri: REDIRECT_URI
        })
      }
    );

    const tokenData = await tokenResponse.json();

    if (!tokenResponse.ok || !tokenData.access_token) {
      console.error("Discord token exchange failed:", tokenData);
      return res.status(400).send("Discord login failed.");
    }

    const userResponse = await fetch(
      `${DISCORD_API}/users/@me`,
      {
        headers: {
          Authorization: `Bearer ${tokenData.access_token}`
        }
      }
    );

    const user = await userResponse.json();

    if (!userResponse.ok) {
      return res.status(400).send("Could not retrieve Discord user.");
    }

    req.session.user = user;
    req.session.accessToken = tokenData.access_token;

    req.session.save(error => {
      if (error) {
        console.error(error);
        return res.status(500).send("Could not save login session.");
      }

      res.redirect(WEBSITE_URL);
    });

  } catch (error) {
    console.error("OAuth callback error:", error);
    res.status(500).send("Discord login encountered an error.");
  }
});

// ==========================================
// CURRENT USER
// ==========================================

app.get("/api/me", (req, res) => {
  if (!req.session || !req.session.user) {
    return res.status(401).json({
      error: "Not logged in."
    });
  }

  res.json({
    user: req.session.user,
    isBotOwner: String(req.session.user.id) === String(BOT_OWNER_ID)
  });
});

// ==========================================
// USER'S MANAGEABLE SERVERS
// ==========================================

app.get("/api/servers", requireLogin, async (req, res) => {
  try {
    const guilds = await getUserGuilds(req);

    const manageableGuilds = guilds.filter(canManageGuild);

    let botGuildIds = new Set();

    try {
      const botGuilds = await botApi("/api/guilds");

      const list = Array.isArray(botGuilds)
        ? botGuilds
        : botGuilds.guilds || [];

      botGuildIds = new Set(
        list.map(guild => String(guild.id))
      );
    } catch (error) {
      console.error("Could not retrieve bot servers:", error.message);

      return res.status(503).json({
        error: "Could not contact the bot. Please try again later."
      });
    }

    const servers = manageableGuilds.map(guild => ({
      id: guild.id,
      name: guild.name,
      icon: guild.icon,
      owner: guild.owner,
      botInstalled: botGuildIds.has(String(guild.id))
    }));

    res.json({ servers });

  } catch (error) {
    sendError(res, error);
  }
});

// ==========================================
// DASHBOARD: READ SERVER SETTINGS
// ==========================================

app.get(
  "/api/dashboard/guilds/:guildId",
  requireLogin,
  async (req, res) => {
    try {
      const guildId = req.params.guildId;

      const allowed = await checkGuildAccess(req, guildId);

      if (!allowed) {
        return res.status(403).json({
          error: "You cannot manage this server."
        });
      }

      const data = await botApi(
        `/api/guilds/${encodeURIComponent(guildId)}`
      );

      res.json(data);

    } catch (error) {
      sendError(res, error);
    }
  }
);

// ==========================================
// DASHBOARD: UPDATE SERVER SETTINGS
// ==========================================

app.patch(
  "/api/dashboard/guilds/:guildId/settings",
  requireLogin,
  async (req, res) => {
    try {
      const guildId = req.params.guildId;

      const allowed = await checkGuildAccess(req, guildId);

      if (!allowed) {
        return res.status(403).json({
          error: "You cannot manage this server."
        });
      }

      const { prefix, automod, block_links } = req.body;

      if (
        typeof prefix !== "string" ||
        prefix.length < 1 ||
        prefix.length > 5 ||
        typeof automod !== "boolean" ||
        typeof block_links !== "boolean"
      ) {
        return res.status(400).json({
          error: "Invalid settings."
        });
      }

      const data = await botApi(
        `/api/guilds/${encodeURIComponent(guildId)}/settings`,
        {
          method: "PATCH",
          body: JSON.stringify({
            prefix,
            automod,
            block_links
          })
        }
      );

      res.json(data);

    } catch (error) {
      sendError(res, error);
    }
  }
);

// ==========================================
// DASHBOARD: UPDATE BOT PROFILE
// ==========================================

app.patch(
  "/api/dashboard/profile",
  requireLogin,
  requireBotOwner,
  async (req, res) => {
    try {
      const { status, activity_type, activity } = req.body || {};

      const allowedStatuses = [
        "online",
        "idle",
        "dnd",
        "invisible"
      ];

      const allowedActivities = [
        "none",
        "playing",
        "watching",
        "listening",
        "competing"
      ];

      if (
        !allowedStatuses.includes(status) ||
        !allowedActivities.includes(activity_type) ||
        typeof activity !== "string" ||
        activity.length > 128
      ) {
        return res.status(400).json({
          error: "Invalid bot profile settings."
        });
      }

      const data = await botApi("/api/profile", {
        method: "PATCH",
        body: JSON.stringify({
          status,
          activity_type,
          activity
        })
      });

      res.json(data);

    } catch (error) {
      sendError(res, error);
    }
  }
);

// ==========================================
// LOGOUT
// ==========================================

app.post("/auth/logout", (req, res) => {
  req.session.destroy(error => {
    if (error) {
      return res.status(500).json({
        error: "Could not log out."
      });
    }

    res.clearCookie("rssleague.sid", {
      httpOnly: true,
      secure: true,
      sameSite: "none"
    });

    res.json({ success: true });
  });
});

// ==========================================
// HEALTH CHECK
// ==========================================

app.get("/", (req, res) => {
  res.send("RSS League Auth API is running.");
});

app.listen(PORT, () => {
  console.log(`RSS League Auth API running on port ${PORT}`);
});
