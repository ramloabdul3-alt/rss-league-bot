
export default async (request) => {
  const url = new URL(request.url);
  const code = url.searchParams.get("code");
  const state = url.searchParams.get("state");
  const cookie = request.headers.get("cookie") || "";

  const savedState = cookie.match(/discord_oauth_state=([^;]+)/)?.[1];

  if (!code || !state || !savedState || state !== savedState) {
    return new Response("Invalid Discord login session. Please try again.", {
      status: 400
    });
  }

  const clientId = process.env.DISCORD_CLIENT_ID;
  const clientSecret = process.env.DISCORD_CLIENT_SECRET;
  const redirectUri = process.env.DISCORD_REDIRECT_URI;

  if (!clientId || !clientSecret || !redirectUri) {
    return new Response("Discord login configuration is incomplete.", {
      status: 500
    });
  }

  try {
    const tokenResponse = await fetch("https://discord.com/api/oauth2/token", {
      method: "POST",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded"
      },
      body: new URLSearchParams({
        client_id: clientId,
        client_secret: clientSecret,
        grant_type: "authorization_code",
        code,
        redirect_uri: redirectUri
      })
    });

    if (!tokenResponse.ok) {
      throw new Error("Discord token exchange failed");
    }

    const tokens = await tokenResponse.json();

    const userResponse = await fetch("https://discord.com/api/users/@me", {
      headers: {
        Authorization: `Bearer ${tokens.access_token}`
      }
    });

    if (!userResponse.ok) {
      throw new Error("Could not retrieve Discord account");
    }

    const user = await userResponse.json();

    return new Response(
      `<!doctype html>
      <html>
        <head><meta name="viewport" content="width=device-width, initial-scale=1"></head>
        <body style="font-family:Arial,sans-serif;text-align:center;padding:50px">
          <h2>Welcome, ${String(user.username).replace(/[&<>"']/g, "")}!</h2>
          <p>Your Discord account was successfully verified.</p>
          <a href="/">Return to RSS League Bot</a>
        </body>
      </html>`,
      {
        status: 200,
        headers: {
          "Content-Type": "text/html; charset=utf-8",
          "Set-Cookie": "discord_oauth_state=; HttpOnly; Secure; SameSite=Lax; Path=/.netlify/functions/discord-callback; Max-Age=0"
        }
      }
    );
  } catch {
    return new Response("Discord login failed. Please try again.", {
      status: 502
    });
  }
};

