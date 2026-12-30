const express = require("express");
const session = require("express-session");
const { createClient } = require("redis");
const { RedisStore } = require("connect-redis");
const cors = require("cors");
const crypto = require("crypto");
const { Pool } = require("pg");
const fs = require("fs");
const path = require("path");

const app = express();
const PORT = process.env.PORT || 3000;

// Shared PostgreSQL storage for website accounts and dashboard activity.
// Never store Discord OAuth access or refresh tokens in this database.
const databasePool = process.env.DATABASE_URL
  ? new Pool({
      connectionString: process.env.DATABASE_URL,
      ssl: process.env.DATABASE_SSL === "false"
        ? false
        : { rejectUnauthorized: false },
      max: 5,
      connectionTimeoutMillis: 10000,
      idleTimeoutMillis: 30000
    })
  : null;

async function initializeDatabase() {
  if (!databasePool) {
    throw new Error("DATABASE_URL is required for account storage.");
  }

  await databasePool.query(`
    CREATE TABLE IF NOT EXISTS website_users (
      discord_user_id VARCHAR(20) PRIMARY KEY,
      username TEXT NOT NULL,
      display_name TEXT,
      avatar_hash TEXT,
      first_login_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      last_login_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      login_count BIGINT NOT NULL DEFAULT 1
    )
  `);

  await databasePool.query(
    "ALTER TABLE website_users ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW()"
  );

  await databasePool.query(`
    CREATE TABLE IF NOT EXISTS website_login_events (
      id BIGSERIAL PRIMARY KEY,
      discord_user_id VARCHAR(20) NOT NULL REFERENCES website_users(discord_user_id) ON DELETE CASCADE,
      logged_in_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
  `);

  // Remove IP data collected by older versions of the login system.
  await databasePool.query("ALTER TABLE website_login_events DROP COLUMN IF EXISTS ip_hash");
  await databasePool.query("ALTER TABLE website_login_events DROP COLUMN IF EXISTS raw_ip");
  await databasePool.query("ALTER TABLE website_login_events DROP COLUMN IF EXISTS raw_ip_expires_at");

  await databasePool.query(`
    CREATE TABLE IF NOT EXISTS website_user_guilds (
      discord_user_id VARCHAR(20) NOT NULL REFERENCES website_users(discord_user_id) ON DELETE CASCADE,
      guild_id VARCHAR(20) NOT NULL,
      guild_name TEXT NOT NULL,
      is_owner BOOLEAN NOT NULL DEFAULT FALSE,
      permissions TEXT NOT NULL DEFAULT '0',
      last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      PRIMARY KEY (discord_user_id, guild_id)
    )
  `);

  await databasePool.query(`
    CREATE TABLE IF NOT EXISTS website_activity_logs (
      id BIGSERIAL PRIMARY KEY,
      discord_user_id VARCHAR(20) REFERENCES website_users(discord_user_id) ON DELETE SET NULL,
      event_type VARCHAR(80) NOT NULL,
      details JSONB NOT NULL DEFAULT '{}'::jsonb,
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
  `);

  await databasePool.query(
    "CREATE INDEX IF NOT EXISTS idx_website_login_events_user_date ON website_login_events(discord_user_id, logged_in_at DESC)"
  );
  await databasePool.query(
    "CREATE INDEX IF NOT EXISTS idx_website_activity_logs_user_date ON website_activity_logs(discord_user_id, created_at DESC)"
  );

  console.log("Private PostgreSQL account storage is ready.");
}

async function recordWebsiteLogin(user) {
  if (!databasePool) throw new Error("PostgreSQL is not configured.");

  const userId = String(user.id);
   const username = cleanText(user.username, 100) || "Unknown";
  const displayName = cleanText(user.global_name || user.username, 100);
  const avatarHash = cleanText(user.avatar, 128) || null;

  await databasePool.query(
    `INSERT INTO website_users
      (discord_user_id, username, display_name, avatar_hash, first_login_at, last_login_at, login_count)
     VALUES ($1, $2, $3, $4, NOW(), NOW(), 1)
     ON CONFLICT (discord_user_id) DO UPDATE SET
       username = EXCLUDED.username,
       display_name = EXCLUDED.display_name,
       avatar_hash = EXCLUDED.avatar_hash,
       last_login_at = NOW(),
       last_seen_at = NOW(),
       login_count = website_users.login_count + 1`,
    [userId, username, displayName, avatarHash]
  );

  await databasePool.query(
    "INSERT INTO website_login_events (discord_user_id) VALUES ($1)",
    [userId]
  );

  await databasePool.query(
    "INSERT INTO website_activity_logs (discord_user_id, event_type) VALUES ($1, 'discord_login')",
    [userId]
  );
}

async function recordUserGuilds(userId, guilds) {
  if (!databasePool) return;

  const client = await databasePool.connect();
  try {
    await client.query("BEGIN");
    for (const guild of guilds) {
      await client.query(
        `INSERT INTO website_user_guilds
          (discord_user_id, guild_id, guild_name, is_owner, permissions, last_seen_at)
         VALUES ($1, $2, $3, $4, $5, NOW())
         ON CONFLICT (discord_user_id, guild_id) DO UPDATE SET
           guild_name = EXCLUDED.guild_name,
           is_owner = EXCLUDED.is_owner,
           permissions = EXCLUDED.permissions,
           last_seen_at = NOW()`,
        [
          String(userId),
          String(guild.id),
          cleanText(guild.name, 100),
          Boolean(guild.owner),
          String(guild.permissions || "0")
        ]
      );
    }
    await client.query("COMMIT");
  } catch (error) {
    await client.query("ROLLBACK");
    throw error;
  } finally {
    client.release();
  }
}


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

app.set("trust proxy", 3); // Render: Cloudflare + edge proxy hops.

// ==========================================
// CONFIGURATION CHECKS
// ==========================================

if (!CLIENT_ID || !CLIENT_SECRET || !REDIRECT_URI) {
  console.error("Discord OAuth environment variables are incomplete.");
}

if (!SESSION_SECRET || SESSION_SECRET.length < 32) {
  console.error("WARNING: SESSION_SECRET should be at least 32 characters.");
}

if (!BOT_API_URL || !DASHBOARD_API_SECRET) {
  console.error("WARNING: BOT_API_URL or DASHBOARD_API_SECRET is missing.");
}

// ==========================================
// MIDDLEWARE
// ==========================================

app.use(cors({
  origin: WEBSITE_URL,
  credentials: true,
  methods: ["GET", "POST", "PUT", "PATCH", "OPTIONS"],
  allowedHeaders: ["Content-Type"]
}));

app.use(express.json({ limit: "512kb" }));

const redisClient = process.env.REDIS_URL
  ? createClient({ url: process.env.REDIS_URL })
  : null;

if (redisClient) {
  redisClient.on("error", error => {
    console.error("Redis session store error:", error.message);
  });
} else {
  console.warn(
    "REDIS_URL is not configured. Sessions use temporary in-memory storage; " +
    "users may need to log in again after restarts."
  );
}

const sessionOptions = {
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
};

if (redisClient) {
  sessionOptions.store = new RedisStore({
    client: redisClient,
    prefix: "rssleague:sess:"
  });
}

app.use(session(sessionOptions));

app.use((req, res, next) => {
  res.setHeader("X-Content-Type-Options", "nosniff");
  res.setHeader("Referrer-Policy", "strict-origin-when-cross-origin");
  res.setHeader("X-Frame-Options", "DENY");
  res.setHeader(
    "Permissions-Policy",
    "camera=(), microphone=(), geolocation=()"
  );
  next();
});

// ==========================================
// RATE LIMITING
// ==========================================

const rateLimits = new Map();

// Expire old rate-limit records so this in-memory map stays bounded.
const rateLimitCleanup = setInterval(() => {
  const now = Date.now();
  for (const [key, record] of rateLimits) {
    if (now > record.resetAt) rateLimits.delete(key);
  }
  while (rateLimits.size > 10000) {
    const oldestKey = rateLimits.keys().next().value;
    if (oldestKey === undefined) break;
    rateLimits.delete(oldestKey);
  }
}, 5 * 60 * 1000);
rateLimitCleanup.unref?.();

function rateLimit({
  windowMs = 60000,
  max = 30
} = {}) {
  return (req, res, next) => {
    const key =
      `${req.ip}:${req.session?.user?.id || "guest"}:${req.method}:${req.path}`;

    const now = Date.now();
    let record = rateLimits.get(key);

    if (!record || now > record.resetAt) {
      record = {
        count: 0,
        resetAt: now + windowMs
      };
    }

    record.count++;
    rateLimits.set(key, record);

    if (record.count > max) {
      const retryAfter = Math.max(1, Math.ceil((record.resetAt - now) / 1000));
      res.setHeader("Retry-After", String(retryAfter));
      return res.status(429).json({
        error: "Too many requests. Please wait a moment.",
        retry_after: retryAfter
      });
    }

    next();
  };
}

app.use("/auth/discord", rateLimit({
  windowMs: 60000,
  max: 10
}));

app.use("/api/support", rateLimit({
  windowMs: 60000,
  max: 25
}));

app.use("/api/dashboard", rateLimit({
  windowMs: 60000,
  max: 60
}));

// ==========================================
// REQUEST SECURITY
// ==========================================

function verifyWebsiteOrigin(req, res, next) {
  const origin = req.get("origin");

  if (origin && origin !== WEBSITE_URL) {
    return res.status(403).json({
      error: "This request is not allowed."
    });
  }

  next();
}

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
    String(req.session.user.id) !== String(BOT_OWNER_ID)
  ) {
    return res.status(403).json({
      error: "Only the bot owner can change its global profile."
    });
  }

  next();
}

// ==========================================
// SUPPORT PERMISSIONS
// ==========================================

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

// ==========================================
// SUPPORT TICKET STORAGE
// ==========================================

let ticketStore = {
  tickets: []
};

let ticketWriteQueue = Promise.resolve();

async function loadTickets() {
  try {
    await fs.promises.mkdir(
      path.dirname(SUPPORT_DATA_FILE),
      { recursive: true }
    );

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
      console.error("Ticket storage loading error:", error);
      throw error;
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
      await fs.promises.mkdir(
        path.dirname(SUPPORT_DATA_FILE),
        { recursive: true }
      );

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

function cleanText(value, maxLength) {
  if (typeof value !== "string") {
    return "";
  }

  return value.trim().slice(0, maxLength);
}

function validDiscordId(value) {
  return typeof value === "string" &&
    /^\d{17,20}$/.test(value);
}

function publicUser(user, staff = false) {
  return {
    id: String(user.id),
    username: cleanText(
      user.global_name || user.username,
      100
    ),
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

  if (status === 429 && error.retryAfter) {
    res.setHeader(
      "Retry-After",
      String(Math.ceil(Number(error.retryAfter)))
    );
  }

  res.status(status).json({
    error: status === 500
      ? "The dashboard could not complete that request."
      : error.message
  });
}

// ==========================================
// DISCORD API WITH CACHE AND REQUEST SHARING
// ==========================================

async function discordRequest(url, options = {}) {
  try {
    return await fetch(DISCORD_API + url, {
      ...options,
      signal: options.signal || AbortSignal.timeout(8000)
    });
  } catch (cause) {
    const error = new Error("Could not reach Discord to load your server list. Please refresh and try again.");
    error.status = 504;
    throw error;
  }
}

const guildCache = new Map();
const guildRequests = new Map();

const GUILD_CACHE_DURATION = 60 * 1000;

async function fetchGuildsFromDiscord(req) {
  const response = await discordRequest(
    "/users/@me/guilds",
    {
      headers: {
        Authorization:
          `Bearer ${req.session.accessToken}`
      }
    }
  );

  const data = await response.json().catch(() => null);

  if (response.status === 401) {
    const error = new Error(
      "Your Discord session expired. Please log in again."
    );
    error.status = 401;
    throw error;
  }

  if (response.status === 429) {
    const error = new Error(
      "Discord is temporarily rate-limiting requests. Please try again shortly."
    );
    error.status = 429;
    error.retryAfter = data?.retry_after || null;
    throw error;
  }

  if (!response.ok) {
    console.error("Discord guild request failed:", {
      status: response.status,
      message: data?.message || "Unknown Discord API error"
    });

    const error = new Error(
      `Discord server retrieval failed (HTTP ${response.status}).`
    );
    error.status = 502;
    throw error;
  }

  if (!Array.isArray(data)) {
    const error = new Error(
      "Discord returned an unexpected server list."
    );
    error.status = 502;
    throw error;
  }

  return data;
}

async function getUserGuilds(req) {
  const userId = String(req.session.user.id);
  const now = Date.now();

  const cached = guildCache.get(userId);

  if (
    cached &&
    now - cached.timestamp < GUILD_CACHE_DURATION
  ) {
    return cached.guilds;
  }

  const existingRequest = guildRequests.get(userId);

  if (existingRequest) {
    return existingRequest;
  }

  const request = fetchGuildsFromDiscord(req);

  guildRequests.set(userId, request);

  try {
    const guilds = await request;

    guildCache.set(userId, {
      guilds,
      timestamp: Date.now()
    });

    return guilds;

  } finally {
    if (guildRequests.get(userId) === request) {
      guildRequests.delete(userId);
    }
  }
}

// ==========================================
// GUILD PERMISSIONS
// ==========================================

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
  if (!validDiscordId(String(guildId))) {
    return false;
  }

  const guilds = await getUserGuilds(req);

  const guild = guilds.find(
    item => String(item.id) === String(guildId)
  );

  return Boolean(guild && canManageGuild(guild));
}

// ==========================================
// BOT API CONNECTION
// ==========================================

async function botApi(apiPath, options = {}) {
  if (!BOT_API_URL || !DASHBOARD_API_SECRET) {
    const error = new Error(
      "Bot API environment variables are missing."
    );
    error.status = 503;
    throw error;
  }

  let response;

  try {
    response = await fetch(
      BOT_API_URL.replace(/\/+$/, "") + apiPath,
      {
        ...options,
        signal: options.signal || AbortSignal.timeout(8000),
        headers: {
          Authorization: `Bearer ${DASHBOARD_API_SECRET}`,
          "Content-Type": "application/json",
          ...(options.headers || {})
        }
      }
    );
  } catch (cause) {
    const error = new Error("The bot did not respond in time.");
    error.status = 504;
    throw error;
  }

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

function getBotGuildList(data) {
  if (Array.isArray(data)) return data;
  if (Array.isArray(data.guilds)) return data.guilds;
  return [];
}

// ==========================================
// BOT SERVER LIST AND MEMBER COUNTS
// Source: the bot's own /api/guilds data.
// Cached for 30 seconds, shared between simultaneous requests,
// and reused for up to 30 minutes if the bot is unreachable.
// Unknown counts are null, never 0.
// ==========================================

const BOT_GUILDS_TTL = 30 * 1000;
const BOT_GUILDS_STALE_MAX = 30 * 60 * 1000;

let botGuildsCache = null;
let botGuildsRequest = null;

function cleanCount(value) {
  const number =
    typeof value === "string" && value.trim() !== ""
      ? Number(value)
      : value;

  // A Discord server always has at least 1 member,
  // so 0 or invalid values mean "unknown".
  return Number.isInteger(number) && number > 0 ? number : null;
}

async function loadBotGuilds() {
  const data = await botApi("/api/guilds");
  const previous = botGuildsCache?.map;
  const now = Date.now();
  const map = new Map();

  for (const guild of getBotGuildList(data)) {
    const id = String(guild.id);
    const count = cleanCount(guild.member_count ?? guild.memberCount);
    const before = previous?.get(id);

    if (count !== null) {
      map.set(id, { count, countAt: now, carried: false });
    } else if (before?.count) {
      map.set(id, {
        count: before.count,
        countAt: before.countAt,
        carried: true
      });
    } else {
      map.set(id, { count: null, countAt: null, carried: false });
    }
  }

  botGuildsCache = { map, fetchedAt: now };
  return botGuildsCache;
}

async function getBotGuilds() {
  const now = Date.now();

  if (botGuildsCache && now - botGuildsCache.fetchedAt < BOT_GUILDS_TTL) {
    return { ...botGuildsCache, stale: false };
  }

  if (!botGuildsRequest) {
    botGuildsRequest = loadBotGuilds().finally(() => {
      botGuildsRequest = null;
    });
  }

  try {
    const fresh = await botGuildsRequest;
    return { ...fresh, stale: false };

  } catch (error) {
    if (
      botGuildsCache &&
      now - botGuildsCache.fetchedAt < BOT_GUILDS_STALE_MAX
    ) {
      console.error(
        "Bot API unavailable, using last known data:",
        error.message
      );
      return { ...botGuildsCache, stale: true };
    }

    throw error;
  }
}

// ==========================================
// DISCORD LOGIN
// ==========================================

// Build the bot invite from the same Discord application ID used by dashboard OAuth.
app.get("/auth/bot/invite", (req, res) => {
  if (!CLIENT_ID || !/^\d{15,25}$/.test(String(CLIENT_ID))) {
    return res.status(503).send("Discord bot invitation is not configured.");
  }

  const params = new URLSearchParams({
    client_id: CLIENT_ID,
    permissions: "8",
    scope: "bot applications.commands"
  });

  return res.redirect(302, `https://discord.com/oauth2/authorize?${params.toString()}`);
});

// Turnstile-protected Discord login. The public site key is on the website;
// the private secret is read only from the auth service environment.
app.get("/auth/discord", (req, res) => {
  res.status(405).send("Please start login from the RSS League website.");
});

app.post("/auth/discord", verifyWebsiteOrigin, async (req, res) => {
  try {
     if (!CLIENT_ID || !REDIRECT_URI) {
      return res.status(503).json({ error: "Discord login is not configured." });
    }

    const secret = process.env.TURNSTILE_SECRET_KEY;
    const token = cleanText(req.body?.token, 4096);

    if (!secret) {
      console.error("TURNSTILE_SECRET_KEY is missing from the auth service environment.");
      return res.status(503).json({ error: "Login verification is not configured yet." });
    }

    if (!token) {
      return res.status(400).json({ error: "Complete the human verification first." });
    }

    const verificationBody = new URLSearchParams({
      secret,
      response: token
    });

     const verificationResponse = await fetch(
      "https://challenges.cloudflare.com/turnstile/v0/siteverify",
      {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: verificationBody,
        signal: AbortSignal.timeout(7000)
      }
    );

    const verification = await verificationResponse.json().catch(() => null);

    if (!verificationResponse.ok || verification?.success !== true) {
      console.warn("Turnstile rejected a login attempt:", verification?.["error-codes"] || "verification unavailable");
      return res.status(403).json({
        error: "Human verification failed. Please try again."
      });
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
        return res.status(500).json({ error: "Could not start Discord login." });
      }

      res.json({
        authorize_url: `https://discord.com/oauth2/authorize?${params.toString()}`
      });
    });
  } catch (error) {
    console.error("Turnstile login verification error:", error.message);
    res.status(502).json({ error: "Login verification is temporarily unavailable. Please try again." });
  }
});

app.get("/auth/discord/callback", async (req, res) => {
  try {
    const { code, state, error } = req.query;

    if (error) {
      return res.redirect(WEBSITE_URL);
    }

    const savedState = req.session.oauthState;

    if (
      typeof code !== "string" ||
      typeof state !== "string" ||
      typeof savedState !== "string"
    ) {
      return res.status(400).send(
        "Invalid Discord login state."
      );
    }

    const supplied = Buffer.from(state);
    const expected = Buffer.from(savedState);

    if (
      supplied.length !== expected.length ||
      !crypto.timingSafeEqual(supplied, expected)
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
      console.error("Discord token exchange failed.");
      return res.status(400).send(
        "Discord login failed."
      );
    }

    const userResponse = await fetch(
      `${DISCORD_API}/users/@me`,
      {
        headers: {
          Authorization:
            `Bearer ${tokenData.access_token}`
        }
      }
    );

    const user = await userResponse.json();

    if (!userResponse.ok || !user.id) {
      return res.status(400).send(
        "Could not retrieve your Discord user."
      );
    }

    // Save account metadata and login history. IP addresses are never stored.
    await recordWebsiteLogin(user);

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

        res.redirect(`${WEBSITE_URL}/dashboard.html`);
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
  if (!req.session?.user) {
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

// Summarize member counts across every server the bot is currently in.
// This is intentionally separate from the logged-in user's manageable server list.
function summarizeBotMemberCounts(bot) {
  let total = 0;
  let known = 0;
  let unavailable = 0;
  let stale = Boolean(bot.stale);

  for (const info of bot.map.values()) {
    if (!info || info.count === null) {
      unavailable++;
      continue;
    }

    total += info.count;
    known++;
    if (info.carried) stale = true;
  }

  return {
    member_count: known > 0 ? total : null,
    member_count_partial: unavailable > 0,
    member_count_stale: stale,
    member_count_known_servers: known,
    member_count_unavailable_servers: unavailable,
    member_count_server_total: bot.map.size,
    updated_at: new Date(bot.fetchedAt).toISOString()
  };
}

// ==========================================
// MANAGEABLE SERVERS
// ==========================================

app.get("/api/servers", requireLogin, async (req, res) => {
  try {
    const guilds = await getUserGuilds(req);
    const manageableGuilds = guilds.filter(canManageGuild);
    await recordUserGuilds(req.session.user.id, manageableGuilds);
    const bot = await getBotGuilds();

    // Members can open the Custom Commands workspace on servers where
    // the bot is installed. Other server settings remain manager-only.
    const visibleGuilds = guilds.filter(guild =>
      canManageGuild(guild) || bot.map.has(String(guild.id))
    );
    const servers = visibleGuilds.map(guild => {
      const info = bot.map.get(String(guild.id));
      const manager = canManageGuild(guild);

      let accessLevel = manager ? "Server manager" : "Member";
      if (guild.owner) {
        accessLevel = "Server owner";
      } else if (manager) {
        try {
          const permissions = BigInt(guild.permissions || "0");
          const ADMINISTRATOR = 1n << 3n;
          const MANAGE_GUILD = 1n << 5n;
          if ((permissions & ADMINISTRATOR) !== 0n) {
            accessLevel = "Administrator";
          } else if ((permissions & MANAGE_GUILD) !== 0n) {
            accessLevel = "Server manager";
          }
        } catch {}
      }

      return {
        id: guild.id,
        name: guild.name,
        icon: guild.icon,
        owner: guild.owner,
        accessLevel,
        canManage: manager,
        botInstalled: Boolean(info),
        memberCount: info ? info.count : null,
        memberCountUpdatedAt: info?.countAt
          ? new Date(info.countAt).toISOString()
          : null,
        memberCountStale: Boolean(
          info && (bot.stale || info.carried)
        )
      };
    });

    const networkCounts = summarizeBotMemberCounts(bot);
    res.json({
      servers,
      networkMemberCount: networkCounts.member_count,
      networkMemberCountPartial: networkCounts.member_count_partial,
      networkMemberCountStale: networkCounts.member_count_stale,
      networkMemberCountKnownServers: networkCounts.member_count_known_servers,
      networkMemberCountUnavailableServers: networkCounts.member_count_unavailable_servers,
      networkMemberCountServerTotal: networkCounts.member_count_server_total,
      networkMemberCountUpdatedAt: networkCounts.updated_at
    });

  } catch (error) {
    sendError(res, error);
  }
});

// ==========================================
// DASHBOARD STATISTICS
// ==========================================

app.get(
  "/api/dashboard/stats",
  requireLogin,
  async (req, res) => {
    try {
      const userGuilds = await getUserGuilds(req);
      const manageable = userGuilds.filter(canManageGuild);
      const bot = await getBotGuilds();
      const network = summarizeBotMemberCounts(bot);

      res.json({
        server_count: manageable.length,
        protected_count: manageable.filter(guild => bot.map.has(String(guild.id))).length,
        member_count: network.member_count,
        member_count_partial: network.member_count_partial,
        member_count_stale: network.member_count_stale,
        member_count_known_servers: network.member_count_known_servers,
        member_count_unavailable_servers: network.member_count_unavailable_servers,
        member_count_server_total: network.member_count_server_total,
        member_count_scope: "all_bot_servers",
        updated_at: network.updated_at
      });
    } catch (error) {
      sendError(res, error);
    }
  }
);

// ==========================================
// SERVER RESOURCES: CHANNELS AND ROLES
// ==========================================

app.get(
  "/api/dashboard/guilds/:guildId/resources",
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

      const resources = await botApi(
        `/api/guilds/${encodeURIComponent(guildId)}/resources`
      );

      res.json(resources);

    } catch (error) {
      sendError(res, error);
    }
  }
);

// ==========================================
// SERVER ACTIVITY LOGS
// ==========================================

app.get(
  "/api/dashboard/guilds/:guildId/activity",
  requireLogin,
  async (req, res) => {
    try {
      const guildId = String(req.params.guildId || "");

      // Re-check Discord permissions on every request. Never trust a
      // guild ID supplied by the browser on its own.
      const allowed = await checkGuildAccess(req, guildId);
      if (!allowed) {
        return res.status(403).json({
          error: "You cannot view activity for this server."
        });
      }

      if (!databasePool) {
        return res.status(503).json({
          error: "Activity storage is not configured."
        });
      }

      const rawLimit = Number.parseInt(req.query.limit, 10);
      const rawOffset = Number.parseInt(req.query.offset, 10);
      const limit = Number.isInteger(rawLimit)
        ? Math.min(100, Math.max(1, rawLimit))
        : 50;
      const offset = Number.isInteger(rawOffset)
        ? Math.min(10000, Math.max(0, rawOffset))
        : 0;

      const eventType = cleanText(req.query.type, 100);
      if (eventType && !/^[a-z0-9_]+$/i.test(eventType)) {
        return res.status(400).json({
          error: "Invalid activity event filter."
        });
      }

      const result = await databasePool.query(
        `SELECT id, actor_id, target_id, event_type, details, created_at
         FROM bot_audit_events
         WHERE guild_id = $1
           AND ($2::text IS NULL OR event_type = $2)
         ORDER BY created_at DESC, id DESC
         LIMIT $3 OFFSET $4`,
        [guildId, eventType || null, limit + 1, offset]
      );

      const hasMore = result.rows.length > limit;
      const rows = result.rows.slice(0, limit);

      res.json({
        events: rows.map(row => ({
          id: String(row.id),
          actor_id: row.actor_id ? String(row.actor_id) : null,
          target_id: row.target_id ? String(row.target_id) : null,
          event_type: cleanText(row.event_type, 100),
          details: cleanText(row.details, 500),
          created_at: new Date(row.created_at).toISOString()
        })),
        limit,
        offset,
        has_more: hasMore,
        next_offset: hasMore ? offset + rows.length : null
      });
    } catch (error) {
      if (error && error.code === "42P01") {
        return res.status(503).json({
          error: "Activity logs are not ready yet. Make sure the bot has connected to the shared database."
        });
      }
      sendError(res, error);
    }
  }
);




// SERVER CUSTOM COMMANDS
async function getGuildMembership(req, guildId) {
  if (!validDiscordId(String(guildId))) return null;
  const guilds = await getUserGuilds(req);
  return guilds.find(item => String(item.id) === String(guildId)) || null;
}

app.get("/api/dashboard/guilds/:guildId/premium-profile", requireLogin, async (req, res) => {
  try { const guildId = String(req.params.guildId || ""); if (!await checkGuildAccess(req, guildId)) return res.status(403).json({ error: "Only server owners and managers can manage this profile." }); res.json(await botApi(`/api/guilds/${encodeURIComponent(guildId)}/premium-profile`)); } catch (error) { sendError(res, error); }
});
app.patch("/api/dashboard/guilds/:guildId/premium-profile", rateLimit({ windowMs: 60000, max: 8 }), requireLogin, verifyWebsiteOrigin, async (req, res) => {
  try { const guildId = String(req.params.guildId || ""); if (!await checkGuildAccess(req, guildId)) return res.status(403).json({ error: "Only server owners and managers can manage this profile." }); res.json(await botApi(`/api/guilds/${encodeURIComponent(guildId)}/premium-profile`, { method: "PATCH", body: JSON.stringify(req.body || {}) })); } catch (error) { sendError(res, error); }
});

app.get("/api/dashboard/guilds/:guildId/custom-commands", requireLogin, async (req, res) => {
  try {
    const guildId = String(req.params.guildId || "");
    if (!await checkGuildAccess(req, guildId)) {
      return res.status(403).json({ error: "Only the server owner or a server manager can manage custom commands." });
    }
    const data = await botApi(`/api/guilds/${encodeURIComponent(guildId)}/custom-commands`);
    res.json({ ...data, viewer_id: String(req.session.user.id), can_manage: true });
  } catch (error) { sendError(res, error); }
});

app.post("/api/dashboard/guilds/:guildId/custom-commands", rateLimit({ windowMs: 60000, max: 8 }), requireLogin, verifyWebsiteOrigin, async (req, res) => {
  try {
    const guildId = String(req.params.guildId || "");
    if (!await checkGuildAccess(req, guildId)) {
      return res.status(403).json({ error: "Only the server owner or a server manager can create custom commands." });
    }
    const data = await botApi(`/api/guilds/${encodeURIComponent(guildId)}/custom-commands`, {
      method: "POST",
      body: JSON.stringify({ name: req.body?.name, response: req.body?.response, creator_id: String(req.session.user.id) })
    });
    res.status(201).json(data);
  } catch (error) { sendError(res, error); }
});

app.delete("/api/dashboard/guilds/:guildId/custom-commands/:name", rateLimit({ windowMs: 60000, max: 12 }), requireLogin, verifyWebsiteOrigin, async (req, res) => {
  try {
    const guildId = String(req.params.guildId || "");
    if (!await checkGuildAccess(req, guildId)) {
      return res.status(403).json({ error: "Only the server owner or a server manager can delete custom commands." });
    }
    const name = cleanText(req.params.name, 32).toLowerCase();
    res.json(await botApi(`/api/guilds/${encodeURIComponent(guildId)}/custom-commands/${encodeURIComponent(name)}`, { method: "DELETE" }));
  } catch (error) { sendError(res, error); }
});

app.post("/api/dashboard/guilds/:guildId/custom-commands/:name/delete", rateLimit({ windowMs: 60000, max: 12 }), requireLogin, verifyWebsiteOrigin, async (req, res) => {
  try {
    const guildId = String(req.params.guildId || "");
    if (!await checkGuildAccess(req, guildId)) {
      return res.status(403).json({ error: "Only the server owner or a server manager can delete custom commands." });
    }
    const name = cleanText(req.params.name, 32).toLowerCase();
    res.json(await botApi(`/api/guilds/${encodeURIComponent(guildId)}/custom-commands/${encodeURIComponent(name)}/delete`, { method: "POST" }));
  } catch (error) { sendError(res, error); }
});

// ==========================================
// SERVER MESSAGE BUILDER
// ==========================================

app.get(
  "/api/dashboard/guilds/:guildId/messages/templates",
  requireLogin,
  async (req, res) => {
    try {
      const guildId = String(req.params.guildId || "");
      if (!await checkGuildAccess(req, guildId)) {
        return res.status(403).json({ error: "You cannot manage this server." });
      }
      const data = await botApi(
        `/api/guilds/${encodeURIComponent(guildId)}/messages/templates`
      );
      res.json(data);
    } catch (error) {
      sendError(res, error);
    }
  }
);

app.put(
  "/api/dashboard/guilds/:guildId/messages/templates",
  requireLogin,
  verifyWebsiteOrigin,
  async (req, res) => {
    try {
      const guildId = String(req.params.guildId || "");
      if (!await checkGuildAccess(req, guildId)) {
        return res.status(403).json({ error: "You cannot manage this server." });
      }
      const data = await botApi(
        `/api/guilds/${encodeURIComponent(guildId)}/messages/templates`,
        {
          method: "PUT",
          body: JSON.stringify(req.body || {})
        }
      );
      res.json(data);
    } catch (error) {
      sendError(res, error);
    }
  }
);

app.post(
  "/api/dashboard/guilds/:guildId/messages/send",
  rateLimit({ windowMs: 60000, max: 10 }),
  requireLogin,
  verifyWebsiteOrigin,
  async (req, res) => {
    try {
      const guildId = String(req.params.guildId || "");
      if (!await checkGuildAccess(req, guildId)) {
        return res.status(403).json({ error: "You cannot manage this server." });
      }
      const data = await botApi(
        `/api/guilds/${encodeURIComponent(guildId)}/messages/send`,
        {
          method: "POST",
          body: JSON.stringify(req.body || {})
        }
      );
      res.json(data);
    } catch (error) {
      sendError(res, error);
    }
  }
);


app.get("/api/dashboard/guilds/:guildId/backup", requireLogin, async (req, res) => {
  try {
    const guildId = req.params.guildId;
    if (!(await checkGuildAccess(req, guildId))) return res.status(403).json({ error: "You cannot manage this server." });
    res.json(await botApi(`/api/guilds/${encodeURIComponent(guildId)}/backup`));
  } catch (error) { sendError(res, error); }
});
app.post("/api/dashboard/guilds/:guildId/backup/restore", requireLogin, verifyWebsiteOrigin, async (req, res) => {
  try {
    const guildId = req.params.guildId;
    if (!(await checkGuildAccess(req, guildId))) return res.status(403).json({ error: "You cannot manage this server." });
    if (!req.body || req.body.confirm !== true) return res.status(400).json({ error: "Please confirm the restore first." });
    res.json(await botApi(`/api/guilds/${encodeURIComponent(guildId)}/backup/restore`, { method: "POST", body: JSON.stringify({ confirm: true }) }));
  } catch (error) { sendError(res, error); }
});

// ==========================================
// Owner-only cross-server member lookup.
app.get("/api/owner/member-network/:userId", requireLogin, rateLimit({ windowMs: 60000, max: 10 }), async (req, res) => {
  if (String(req.session.user.id) !== String(BOT_OWNER_ID)) return res.status(403).json({ error: "Only the bot owner can use Member Network Lookup." });
  const userId = String(req.params.userId || "").trim();
  if (!/^\d{17,20}$/.test(userId)) return res.status(400).json({ error: "Enter a valid Discord user ID." });
  try {
    const data = await botApi(`/api/owner/member-network/${encodeURIComponent(userId)}`);
    res.set("Cache-Control", "no-store");
    res.json(data);
  } catch (error) { sendError(res, error); }
});

// READ SERVER SETTINGS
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
// UPDATE SERVER SETTINGS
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

      if (body.report_mode !== undefined) {
        if (!["slash", "prefix"].includes(body.report_mode)) {
          return res.status(400).json({ error: "Report mode must be slash or prefix." });
        }
        settings.report_mode = body.report_mode;
      }

      if (body.prefix !== undefined) {
        if (
          typeof body.prefix !== "string" ||
          body.prefix.trim().length < 1 ||
          body.prefix.length > 5
        ) {
          return res.status(400).json({
            error: "Prefix must be between 1 and 5 characters."
          });
        }

        settings.prefix = body.prefix.trim();
      }

      const booleanKeys = [
        "automod",
        "block_links",
        "anti_spam",
        "anti_repeat",
        "anti_duplicate",
        "anti_nuke",
        "anti_raid",
        "anti_webhook",
        "anti_reaction_spam",
        "anti_thread_spam",
        "anti_excessive_pinning",
        "slowmode_enabled"
      ];

      for (const key of booleanKeys) {
        if (body[key] !== undefined) {
          if (typeof body[key] !== "boolean") {
            return res.status(400).json({
              error: `Invalid ${key} setting.`
            });
          }

          settings[key] = body[key];
        }
      }

      const numericRules = {
        spam_limit: { min: 2, max: 30 },
        mention_limit: { min: 1, max: 50 },
        raid_join_limit: { min: 2, max: 100 },
        reaction_limit: { min: 2, max: 100 },
        thread_limit: { min: 2, max: 100 },
        pin_limit: { min: 2, max: 100 },
        raid_window: { min: 5, max: 600 },
        reaction_window: { min: 5, max: 600 },
        thread_window: { min: 5, max: 600 },
        pin_window: { min: 5, max: 600 }
      };

      for (const [key, rule] of Object.entries(numericRules)) {
        if (body[key] !== undefined) {
          if (
            !Number.isInteger(body[key]) ||
            body[key] < rule.min ||
            body[key] > rule.max
          ) {
            return res.status(400).json({
              error: `${key} must be between ${rule.min} and ${rule.max}.`
            });
          }

          settings[key] = body[key];
        }
      }

      const singleChannelKeys = [
        "modlog_channel",
        "report_channel_id",
        "ticket_category_id",
        "ticket_log_channel"
      ];

      for (const key of singleChannelKeys) {
        if (body[key] !== undefined) {
          if (
            body[key] !== null &&
            !validDiscordId(body[key])
          ) {
            return res.status(400).json({
              error: `Invalid ${key}.`
            });
          }

          settings[key] = body[key];
        }
      }

      // Blocked words are server-scoped text phrases, not Discord IDs.
      if (body.blocked_words !== undefined) {
        if (
          !Array.isArray(body.blocked_words) ||
          body.blocked_words.length > 100 ||
          !body.blocked_words.every(
            (word) =>
              typeof word === "string" &&
              word.trim().length >= 1 &&
              word.trim().length <= 80
          )
        ) {
          return res.status(400).json({
            error: "Blocked words must contain up to 100 phrases, each 1–80 characters."
          });
        }

        const seenBlockedWords = new Set();
        settings.blocked_words = body.blocked_words
          .map((word) => word.trim().replace(/\\s+/g, " "))
          .filter((word) => {
            const normalized = word.normalize("NFKC").toLocaleLowerCase();
            if (seenBlockedWords.has(normalized)) return false;
            seenBlockedWords.add(normalized);
            return true;
          });
      }

      if (body.blocked_word_rules !== undefined) {
        if (!Array.isArray(body.blocked_word_rules) || body.blocked_word_rules.length > 100 ||
          !body.blocked_word_rules.every((rule) =>
            rule && typeof rule === "object" && !Array.isArray(rule) &&
            typeof rule.phrase === "string" && rule.phrase.trim().length >= 1 && rule.phrase.trim().length <= 80 &&
            typeof rule.message === "string" && rule.message.trim().length >= 1 && rule.message.trim().length <= 500 &&
            (rule.enabled === undefined || typeof rule.enabled === "boolean")
          )) {
          return res.status(400).json({error:"Each AutoMod rule needs a phrase (1–80 characters) and warning message (1–500 characters)."});
        }
        const seenRules = new Set();
        settings.blocked_word_rules = body.blocked_word_rules.map((rule) => ({
          phrase: rule.phrase.trim().replace(/\s+/g, " "),
          message: rule.message.trim(),
          enabled: rule.enabled !== false
        })).filter((rule) => {
          const normalized = rule.phrase.normalize("NFKC").toLocaleLowerCase();
          if (seenRules.has(normalized)) return false;
          seenRules.add(normalized); return true;
        });
        settings.blocked_words = settings.blocked_word_rules.map((rule) => rule.phrase);
      }

      const arrayKeys = [
        "allowed_link_channels",
        "staff_role_ids",
        "ticket_staff_roles",
        "automod_exempt_role_ids",
        "automod_exempt_channel_ids"
      ];

      for (const key of arrayKeys) {
        if (body[key] !== undefined) {
          if (
            !Array.isArray(body[key]) ||
            body[key].length > 100 ||
            !body[key].every(validDiscordId)
          ) {
            return res.status(400).json({
              error: `Invalid ${key}.`
            });
          }

          settings[key] = [...new Set(body[key])];
        }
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
// UPDATE GLOBAL BOT PROFILE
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
// SUPPORT: CREATE TICKET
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
// SUPPORT: LIST TICKETS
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
// SUPPORT: READ TICKET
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
// SUPPORT: REPLY TO TICKET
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
// SUPPORT: CLOSE OR REOPEN TICKET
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
    if (!req.session) {
      return res.json({ success: true });
    }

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

      res.json({ success: true });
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
    support: "enabled",
    uptime_seconds: Math.floor(process.uptime()),
    sessions: redisClient ? "redis" : "memory",
    bot_api_configured: Boolean(BOT_API_URL && DASHBOARD_API_SECRET),
    checked_at: new Date().toISOString()
  });
});

app.get("/api/health/dependencies", async (req, res) => {
  const expected = DASHBOARD_API_SECRET
    ? `Bearer ${DASHBOARD_API_SECRET}`
    : "";
  if (!expected || req.get("Authorization") !== expected) {
    return res.status(401).json({ error: "Unauthorized" });
  }

  try {
    const health = await botApi("/api/health");
    const connected = Boolean(health && health.status === "ok" && health.bot_ready);
    return res.status(connected ? 200 : 503).json({
      bot_api_connected: connected,
      checked_at: new Date().toISOString()
    });
  } catch {
    return res.status(503).json({
      bot_api_connected: false,
      checked_at: new Date().toISOString()
    });
  }
});


// ==========================================
// 404
// ==========================================

app.use((req, res) => {
  res.status(404).json({
    error: "Endpoint not found."
  });
});

// ==========================================
// ERROR HANDLER
// ==========================================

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
  if (redisClient && !redisClient.isOpen) {
    await redisClient.connect();
    console.log("Redis-backed sessions are enabled.");
  }

  await initializeDatabase();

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
