const express = require("express");
const session = require("express-session");
const cors = require("cors");
const crypto = require("crypto");
const fs = require("fs");
const path = require("path");

const app = express();
const PORT = process.env.PORT || 3000;

const CLIENT_ID = process.env.DISCORD_CLIENT_ID;
const CLIENT_SECRET = process.env.DISCORD_CLIENT_SECRET;
const REDIRECT_URI = process.env.DISCORD_REDIRECT_URI;
const SESSION_SECRET = process.env.SESSION_SECRET;

const WEBSITE_URL = "https://rss-league-bot-1.onrender.com";
const BOT_API_URL = process.env.BOT_API_URL;
const DASHBOARD_API_SECRET = process.env.DASHBOARD_API_SECRET;

const BOT_OWNER_ID =
  process.env.BOT_OWNER_ID || "1510670623754686514";

const DISCORD_API = "https://discord.com/api/v10";

const SUPPORT_STAFF_IDS = new Set([
  BOT_OWNER_ID,
  ...(process.env.SUPPORT_STAFF_IDS || "")
    .split(",")
    .map(id => id.trim())
    .filter(Boolean)
]);

// Store support tickets in a JSON file.
// On Render, set SUPPORT_DATA_FILE to a path on a persistent disk.
const SUPPORT_DATA_FILE =
  process.env.SUPPORT_DATA_FILE ||
  path.join(__dirname, "data", "support-tickets.json");

const TICKET_CATEGORIES = [
  "bug",
  "problem",
  "staff",
  "suggestion"
];

const TICKET_STATUSES = [
  "open",
  "closed"
];

app.set("trust proxy", 1);

if (!SESSION_SECRET || SESSION_SECRET.length < 32) {
  console.error(
    "WARNING: SESSION_SECRET is missing or too short. Use a long random secret."
  );
}

if (!CLIENT_ID || !CLIENT_SECRET || !REDIRECT_URI) {
  console.error(
    "WARNING: Discord OAuth environment variables are incomplete."
  );
}

app.use(cors({
  origin: WEBSITE_URL,
  credentials: true,
  methods: ["GET", "POST", "PATCH", "OPTIONS"],
  allowedHeaders: ["Content-Type"]
}));

app.use(express.json({ limit: "100kb" }));

app.use(session({
  name: "rssleague.sid",
  secret: SESSION_SECRET || crypto.randomBytes(48).toString("hex"),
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
// BASIC SECURITY
// ==========================================

// Only allow browser mutations from the official website.
function verifyWebsiteOrigin(req, res, next) {
  const origin = req.get("origin");

  if (origin && origin !== WEBSITE_URL) {
    return res.status(403).json({
      error: "This request is not allowed."
    });
  }

  next();
}

app.use((req, res, next) => {
  res.setHeader("X-Content-Type-Options", "nosniff");
  res.setHeader("Referrer-Policy", "strict-origin-when-cross-origin");
  res.setHeader("X-Frame-Options", "DENY");
  res.setHeader("Permissions-Policy", "camera=(), microphone=(), geolocation=()");
  next();
});

// Simple in-memory rate limiter.
// This resets when the server restarts.
const rateLimits = new Map();

function rateLimit({ windowMs = 60_000, max = 30 } = {}) {
  return (req, res, next) => {
    const key = `${req.ip}:${req.session?.user?.id || "guest"}:${req.path}`;
    const now = Date.now();

    let record = rateLimits.get(key);

    if (!record || now > record.resetAt) {
      record = {
        count: 0,
        resetAt: now + windowMs
      };
    }

    record.count += 1;
    rateLimits.set(key, record);

    if (record.count > max) {
      return res.status(429).json({
        error: "Too many requests. Please wait a moment and try again."
      });
    }

    next();
  };
}

app.use("/auth/discord", rateLimit({
  windowMs: 60_000,
  max: 10
}));

app.use("/api/support", rateLimit({
  windowMs: 60_000,
  max: 25
}));

// ==========================================
// SUPPORT TICKET STORAGE
// ==========================================

let ticketStore = {
  tickets: []
};

let ticketWriteQueue = Promise.resolve();

async function loadTickets() {
  try {
    const directory = path.dirname(SUPPORT_DATA_FILE);

    await fs.promises.mkdir(directory, {
      recursive: true
    });

    const contents = await fs.promises.readFile(
      SUPPORT_DATA_FILE,
      "utf8"
    );

    const parsed = JSON.parse(contents);

    ticketStore = {
      tickets: Array.isArray(parsed.tickets)
        ? parsed.tickets
        : []
    };

    console.log(
      `Loaded ${ticketStore.tickets.length} support tickets.`
    );
  } catch (error) {
    if (error.code !== "ENOENT") {
      console.error("Could not load support tickets:", error);
    }

    ticketStore = {
      tickets: []
    };

    await saveTickets();
  }
}

function saveTickets() {
  const snapshot = JSON.stringify(ticketStore, null, 2);

  ticketWriteQueue = ticketWriteQueue
    .catch(error => {
      console.error("Previous ticket save failed:", error);
    })
    .then(async () => {
      const directory = path.dirname(SUPPORT_DATA_FILE);

      await fs.promises.mkdir(directory, {
        recursive: true
      });

      const temporaryFile =
        `${SUPPORT_DATA_FILE}.${process.pid}.tmp`;

      await fs.promises.writeFile(
        temporaryFile,
        snapshot,
        "utf8"
      );

      await fs.promises.rename(
        temporaryFile,
        SUPPORT_DATA_FILE
      );
    });

  return ticketWriteQueue;
}

// ==========================================
// GENERAL HELPERS
// ==========================================

function requireLogin(req, res, next) {
  if (
    !req.session ||
    !req.session.user ||
    !req.session.accessToken
  ) {
    return res.status(401).json({
      error: "Please log in with Discord."
    });
  }

  next();
}

function requireBotOwner(req, res, next) {
  if (
    !BOT_OWNER_ID ||
    String(req.session.user.id) !== String(BOT_OWNER_ID)
  ) {
    return res.status(403).json({
      error: "Only the bot owner can change its global profile."
    });
  }

  next();
}

function isSupportStaff(userId) {
  return SUPPORT_STAFF_IDS.has(String(userId));
}

function requireSupportStaff(req, res, next) {
  if (!isSupportStaff(req.session.user.id)) {
    return res.status(403).json({
      error: "You do not have permission to access the support inbox."
    });
  }

  next();
}

function cleanText(value, maxLength) {
  if (typeof value !== "string") {
    return "";
  }

  return value.trim().slice(0, maxLength);
}

function publicUser(user, staff = false) {
  return {
    id: String(user.id),
    username: cleanText(user.username, 100),
    avatar: user.avatar || null,
    staff: Boolean(staff)
  };
}

function ticketBelongsToUser(ticket, userId) {
  return String(ticket.user?.id) === String(userId);
}

function canViewTicket(ticket, userId) {
  return (
    ticketBelongsToUser(ticket, userId) ||
    isSupportStaff(userId)
  );
}

function findTicket(ticketId) {
  return ticketStore.tickets.find(
    ticket => String(ticket.id) === String(ticketId)
  );
}

function sendError(res, error) {
  console.error(error);

  const status = Number(error.status) || 500;

  res.status(status).json({
    error: status === 500
      ? "The dashboard could not complete that request."
      : error.message
  });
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

  if (response.status === 401) {
    const error = new Error(
      "Your Discord session expired. Please log in again."
    );
    error.status = 401;
    throw error;
  }

  if (!response.ok) {
    const error = new Error(
      "Could not retrieve your Discord servers."
    );
    error.status = 502;
    throw error;
  }

  return response.json();
}

function canManageGuild(guild) {
  if (guild.owner) return true;

  try {
    const permissions = BigInt(guild.permissions || "0");

    const ADMINISTRATOR = 1n << 3n;
    const MANAGE_GUILD = 1n << 5n;

    return (
      (permissions & ADMINISTRATOR) !== 0n ||
      (permissions & MANAGE_GUILD) !== 0n
    );
  } catch {
    return false;
  }
}

async function checkGuildAccess(req, guildId) {
  if (!/^\d{17,20}$/.test(String(guildId))) {
    return false;
  }

  const guilds = await getUserGuilds(req);
  const guild = guilds.find(item => item.id === guildId);

  return Boolean(guild && canManageGuild(guild));
}

async function botApi(apiPath, options = {}) {
  if (!BOT_API_URL || !DASHBOARD_API_SECRET) {
    const error = new Error(
      "Bot API environment variables are missing."
    );
    error.status = 503;
    throw error;
  }

  const response = await fetch(
    BOT_API_URL.replace(/\/+$/, "") + apiPath,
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
    const error = new Error(
      data.error || "Bot API request failed."
    );

    error.status = response.status;
    throw error;
  }

  return data;
}

// ==========================================
// DISCORD LOGIN
// ==========================================

app.get("/auth/discord", (req, res) => {
  if (!CLIENT_ID || !REDIRECT_URI) {
    return res.status(503).send(
      "Discord login is not configured."
    );
  }

  const state = crypto.randomBytes(32).toString("hex");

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
      return res.status(500).send(
        "Could not start Discord login."
      );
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
      typeof code !== "string" ||
      typeof state !== "string" ||
      !req.session.oauthState ||
      !crypto.timingSafeEqual(
        Buffer.from(state),
        Buffer.from(req.session.oauthState)
      )
    ) {
      return res.status(400).send(
        "Invalid Discord login state."
      );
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
      console.error(
        "Discord token exchange failed:",
        tokenData.error || "Unknown error"
      );

      return res.status(400).send(
        "Discord login failed."
      );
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

    if (!userResponse.ok || !user.id) {
      return res.status(400).send(
        "Could not retrieve your Discord user."
      );
    }

    // Regenerate the session to prevent session fixation.
    req.session.regenerate(sessionError => {
      if (sessionError) {
        console.error(sessionError);

        return res.status(500).send(
          "Could not create your login session."
        );
      }

      req.session.user = user;
      req.session.accessToken = tokenData.access_token;

      req.session.save(saveError => {
        if (saveError) {
          console.error(saveError);

          return res.status(500).send(
            "Could not save your login session."
          );
        }

        res.redirect(WEBSITE_URL);
      });
    });

  } catch (error) {
    console.error("OAuth callback error:", error);

    res.status(500).send(
      "Discord login encountered an error."
    );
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
    isBotOwner:
      String(req.session.user.id) === String(BOT_OWNER_ID),
    isSupportStaff:
      isSupportStaff(req.session.user.id)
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
      console.error(
        "Could not retrieve bot servers:",
        error.message
      );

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
  verifyWebsiteOrigin,
  async (req, res) => {
    try {
      const guildId = req.params.guildId;
      const allowed = await checkGuildAccess(req, guildId);

      if (!allowed) {
        return res.status(403).json({
          error: "You cannot manage this server."
        });
      }

      const body = req.body || {};
      const settings = {};

      // Prefix
      if (body.prefix !== undefined) {
        if (
          typeof body.prefix !== "string" ||
          body.prefix.length < 1 ||
          body.prefix.length > 5
        ) {
          return res.status(400).json({
            error: "Prefix must be between 1 and 5 characters."
          });
        }

        settings.prefix = body.prefix;
      }

      // Main moderation settings
      for (const key of ["automod", "block_links"]) {
        if (body[key] !== undefined) {
          if (typeof body[key] !== "boolean") {
            return res.status(400).json({
              error: `Invalid ${key} setting.`
            });
          }

          settings[key] = body[key];
        }
      }

      // Allowed link channels
      if (body.allowed_link_channels !== undefined) {
        if (
          !Array.isArray(body.allowed_link_channels) ||
          body.allowed_link_channels.length > 100 ||
          !body.allowed_link_channels.every(
            id => typeof id === "string" && /^\d{17,20}$/.test(id)
          )
        ) {
          return res.status(400).json({
            error: "Invalid allowed link channels."
          });
        }

        settings.allowed_link_channels =
          body.allowed_link_channels;
      }

      // Moderation log channel
      if (body.modlog_channel !== undefined) {
        if (
          body.modlog_channel !== null &&
          (
            typeof body.modlog_channel !== "string" ||
            !/^\d{17,20}$/.test(body.modlog_channel)
          )
        ) {
          return res.status(400).json({
            error: "Invalid moderation log channel."
          });
        }

        settings.modlog_channel = body.modlog_channel;
      }

      // Spam limit
      if (body.spam_limit !== undefined) {
        if (
          !Number.isInteger(body.spam_limit) ||
          body.spam_limit < 2 ||
          body.spam_limit > 30
        ) {
          return res.status(400).json({
            error: "Spam limit must be between 2 and 30."
          });
        }

        settings.spam_limit = body.spam_limit;
      }

      // Mention limit
      if (body.mention_limit !== undefined) {
        if (
          !Number.isInteger(body.mention_limit) ||
          body.mention_limit < 2 ||
          body.mention_limit > 30
        ) {
          return res.status(400).json({
            error: "Mention limit must be between 2 and 30."
          });
        }

        settings.mention_limit = body.mention_limit;
      }

      if (Object.keys(settings).length === 0) {
        return res.status(400).json({
          error: "No valid settings were provided."
        });
      }

      const data = await botApi(
        `/api/guilds/${encodeURIComponent(guildId)}/settings`,
        {
          method: "PATCH",
          body: JSON.stringify(settings)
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
  verifyWebsiteOrigin,
  requireBotOwner,
  async (req, res) => {
    try {
      const {
        status,
        activity_type,
        activity
      } = req.body || {};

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
// SUPPORT CENTRE: CREATE TICKET
// ==========================================

app.post(
  "/api/support/tickets",
  requireLogin,
  verifyWebsiteOrigin,
  async (req, res) => {
    try {
      const category = cleanText(req.body?.category, 30);
      const subject = cleanText(req.body?.subject, 120);
      const message = cleanText(req.body?.message, 5000);

      if (!TICKET_CATEGORIES.includes(category)) {
        return res.status(400).json({
          error: "Choose a valid support category."
        });
      }

      if (subject.length < 3) {
        return res.status(400).json({
          error: "Your subject must contain at least 3 characters."
        });
      }

      if (message.length < 10) {
        return res.status(400).json({
          error: "Your message must contain at least 10 characters."
        });
      }

      const now = new Date().toISOString();

      const ticket = {
        id: crypto.randomUUID(),
        category,
        subject,
        message,
        status: "open",
        createdAt: now,
        updatedAt: now,
        user: publicUser(
          req.session.user,
          isSupportStaff(req.session.user.id)
        ),
        replies: []
      };

      ticketStore.tickets.unshift(ticket);
      await saveTickets();

      res.status(201).json({
        success: true,
        ticket
      });

    } catch (error) {
      sendError(res, error);
    }
  }
);

// ==========================================
// SUPPORT CENTRE: LIST TICKETS
// ==========================================

app.get(
  "/api/support/tickets",
  requireLogin,
  async (req, res) => {
    try {
      const staff = isSupportStaff(req.session.user.id);

      const tickets = ticketStore.tickets
        .filter(ticket =>
          staff || ticketBelongsToUser(
            ticket,
            req.session.user.id
          )
        )
        .sort((a, b) =>
          new Date(b.updatedAt) - new Date(a.updatedAt)
        );

      res.json({
        tickets,
        isStaff: staff
      });

    } catch (error) {
      sendError(res, error);
    }
  }
);

// ==========================================
// SUPPORT CENTRE: READ ONE TICKET
// ==========================================

app.get(
  "/api/support/tickets/:ticketId",
  requireLogin,
  async (req, res) => {
    try {
      const ticket = findTicket(req.params.ticketId);

      if (!ticket) {
        return res.status(404).json({
          error: "Ticket not found."
        });
      }

      if (!canViewTicket(ticket, req.session.user.id)) {
        return res.status(403).json({
          error: "You cannot access this ticket."
        });
      }

      res.json({ ticket });

    } catch (error) {
      sendError(res, error);
    }
  }
);

// ==========================================
// SUPPORT CENTRE: REPLY TO TICKET
// ==========================================

app.post(
  "/api/support/tickets/:ticketId/replies",
  requireLogin,
  verifyWebsiteOrigin,
  async (req, res) => {
    try {
      const ticket = findTicket(req.params.ticketId);

      if (!ticket) {
        return res.status(404).json({
          error: "Ticket not found."
        });
      }

      if (!canViewTicket(ticket, req.session.user.id)) {
        return res.status(403).json({
          error: "You cannot reply to this ticket."
        });
      }

      if (ticket.status === "closed") {
        return res.status(400).json({
          error: "This ticket is closed."
        });
      }

      const message = cleanText(req.body?.message, 5000);

      if (message.length < 2) {
        return res.status(400).json({
          error: "Your reply is too short."
        });
      }

      const staff = isSupportStaff(req.session.user.id);

      const reply = {
        id: crypto.randomUUID(),
        message,
        createdAt: new Date().toISOString(),
        user: publicUser(req.session.user, staff),
        staff
      };

      ticket.replies.push(reply);
      ticket.updatedAt = reply.createdAt;

      await saveTickets();

      res.status(201).json({
        success: true,
        reply,
        ticket
      });

    } catch (error) {
      sendError(res, error);
    }
  }
);

// ==========================================
// SUPPORT CENTRE: CLOSE OR REOPEN TICKET
// STAFF ONLY
// ==========================================

app.patch(
  "/api/support/tickets/:ticketId",
  requireLogin,
  verifyWebsiteOrigin,
  requireSupportStaff,
  async (req, res) => {
    try {
      const ticket = findTicket(req.params.ticketId);

      if (!ticket) {
        return res.status(404).json({
          error: "Ticket not found."
        });
      }

      const status = cleanText(req.body?.status, 20);

      if (!TICKET_STATUSES.includes(status)) {
        return res.status(400).json({
          error: "Status must be open or closed."
        });
      }

      ticket.status = status;
      ticket.updatedAt = new Date().toISOString();

      await saveTickets();

      res.json({
        success: true,
        ticket
      });

    } catch (error) {
      sendError(res, error);
    }
  }
);

// ==========================================
// LOGOUT
// ==========================================

app.post(
  "/auth/logout",
  verifyWebsiteOrigin,
  (req, res) => {
    req.session.destroy(error => {
      if (error) {
        console.error("Logout error:", error);

        return res.status(500).json({
          error: "Could not log out."
        });
      }

      res.clearCookie("rssleague.sid", {
        httpOnly: true,
        secure: true,
        sameSite: "none"
      });

      res.json({
        success: true
      });
    });
  }
);

// ==========================================
// HEALTH CHECK
// ==========================================

app.get("/", (req, res) => {
  res.send("RSS League Auth API is running.");
});

app.get("/api/health", (req, res) => {
  res.json({
    status: "online",
    service: "RSS League Auth API",
    support: "enabled"
  });
});

// ==========================================
// ERROR HANDLING
// ==========================================

app.use((req, res) => {
  res.status(404).json({
    error: "Endpoint not found."
  });
});

app.use((error, req, res, next) => {
  console.error("Unhandled server error:", error);

  res.status(500).json({
    error: "The server encountered an unexpected error."
  });
});

// ==========================================
// START SERVER
// ==========================================

async function startServer() {
  await loadTickets();

  app.listen(PORT, () => {
    console.log(
      `RSS League Auth API running on port ${PORT}`
    );

    console.log(
      `Support staff configured: ${SUPPORT_STAFF_IDS.size}`
    );
  });
}

startServer().catch(error => {
  console.error("Could not start RSS League Auth API:", error);
  process.exit(1);
});
