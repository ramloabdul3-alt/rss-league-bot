
const express = require("express");
const session = require("express-session");
const cors = require("cors");
const crypto = require("crypto");

const app = express();
const PORT = process.env.PORT || 3000;
const API = "https://discord.com/api/v10";
const WEBSITE_URL = "https://rss-league-bot-1.onrender.com";

const CLIENT_ID = process.env.DISCORD_CLIENT_ID;
const CLIENT_SECRET = process.env.DISCORD_CLIENT_SECRET;
const REDIRECT_URI = process.env.DISCORD_REDIRECT_URI;
const SESSION_SECRET = process.env.SESSION_SECRET;
const BOT_TOKEN = process.env.DISCORD_BOT_TOKEN;

if (!CLIENT_ID || !CLIENT_SECRET || !REDIRECT_URI || !SESSION_SECRET || !BOT_TOKEN) {
  console.error("Missing required environment variables.");
  process.exit(1);
}

app.set("trust proxy", 1);
app.use(cors({ origin: WEBSITE_URL, credentials: true }));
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

app.get("/", (req, res) => {
  res.send("RSS League Bot authentication server is running.");
});

app.get("/status", (req, res) => {
  res.json({ online: true, service: "RSS League Auth" });
});

app.get("/auth/discord", (req, res) => {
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
    if (error) return res.status(500).send("Could not start login.");
    res.redirect("https://discord.com/oauth2/authorize?" + params.toString());
  });
});

app.get("/auth/discord/callback", async (req, res) => {
  try {
    const { code, state } = req.query;

    if (!code || !state || !req.session.oauthState ||
        state !== req.session.oauthState) {
      return res.status(400).send("Invalid login request. Please try again.");
    }

    delete req.session.oauthState;

    const tokenResponse = await fetch(API + "/oauth2/token", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        client_id: CLIENT_ID,
        client_secret: CLIENT_SECRET,
        grant_type: "authorization_code",
        code,
        redirect_uri: REDIRECT_URI
      })
    });

    const tokens = await tokenResponse.json();

    if (!tokenResponse.ok || !tokens.access_token) {
      console.error("Discord token exchange failed:", tokens);
      return res.status(401).send("Discord authentication failed.");
    }

    const userResponse = await fetch(API + "/users/@me", {
      headers: { Authorization: `Bearer ${tokens.access_token}` }
    });

    const user = await userResponse.json();

    if (!userResponse.ok) {
      return res.status(401).send("Could not retrieve Discord profile.");
    }

    req.session.user = {
      id: user.id,
      username: user.username,
      global_name: user.global_name,
      avatar: user.avatar
    };

    req.session.accessToken = tokens.access_token;

    req.session.save(error => {
      if (error) {
        console.error("Session save failed:", error);
        return res.status(500).send("Could not save login session.");
      }
      res.redirect(WEBSITE_URL);
    });

  } catch (error) {
    console.error("Discord OAuth error:", error);
    res.status(500).send("Login error. Please try again.");
  }
});

app.get("/api/me", (req, res) => {
  res.set("Cache-Control", "no-store");

  if (!req.session.user) {
    return res.status(401).json({ loggedIn: false });
  }

  res.json({
    loggedIn: true,
    user: req.session.user
  });
});

app.get("/api/servers", async (req, res) => {
  res.set("Cache-Control", "no-store");

  if (!req.session.user || !req.session.accessToken) {
    return res.status(401).json({ error: "Please log in again." });
  }

  try {
    const response = await fetch(API + "/users/@me/guilds", {
      headers: {
        Authorization: `Bearer ${req.session.accessToken}`
      }
    });

    const guilds = await response.json();

    if (!response.ok || !Array.isArray(guilds)) {
      return res.status(502).json({ error: "Could not retrieve your servers." });
    }

    const manageable = guilds.filter(guild => {
      const permissions = BigInt(guild.permissions || "0");
      const ADMINISTRATOR = 0x8n;
      const MANAGE_GUILD = 0x20n;

      return guild.owner ||
        (permissions & ADMINISTRATOR) === ADMINISTRATOR ||
        (permissions & MANAGE_GUILD) === MANAGE_GUILD;
    });

    const servers = [];

    for (let i = 0; i < manageable.length; i += 5) {
      const batch = manageable.slice(i, i + 5);

      const results = await Promise.all(batch.map(async guild => {
        try {
          const botCheck = await fetch(`${API}/guilds/${guild.id}`, {
            headers: { Authorization: `Bot ${BOT_TOKEN}` }
          });

          return {
            id: guild.id,
            name: guild.name,
            icon: guild.icon,
            owner: guild.owner,
            botInstalled: botCheck.ok
          };
        } catch {
          return {
            id: guild.id,
            name: guild.name,
            icon: guild.icon,
            owner: guild.owner,
            botInstalled: false
          };
        }
      }));

      servers.push(...results);
    }

    res.json({ servers });

  } catch (error) {
    console.error("Server list error:", error);
    res.status(500).json({ error: "Could not load servers." });
  }
});

app.post("/auth/logout", (req, res) => {
  req.session.destroy(error => {
    if (error) return res.status(500).json({ success: false });

    res.clearCookie("rssleague.sid", {
      httpOnly: true,
      secure: true,
      sameSite: "none",
      path: "/"
    });

    res.json({ success: true });
  });
});

app.listen(PORT, () => {
  console.log(`RSS League Auth running on port ${PORT}`);
});
