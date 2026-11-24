
import crypto from "node:crypto";

export default async () => {
  const clientId = process.env.DISCORD_CLIENT_ID;
  const redirectUri = process.env.DISCORD_REDIRECT_URI;

  if (!clientId || !redirectUri) {
    return new Response("Discord login is not configured.", {
      status: 500
    });
  }

  const state = crypto.randomBytes(32).toString("hex");

  const params = new URLSearchParams({
    client_id: clientId,
    redirect_uri: redirectUri,
    response_type: "code",
    scope: "identify email",
    state
  });

  return new Response(null, {
    status: 302,
    headers: {
      Location: `https://discord.com/oauth2/authorize?${params}`,
      "Set-Cookie": `discord_oauth_state=${state}; HttpOnly; Secure; SameSite=Lax; Path=/.netlify/functions/discord-callback; Max-Age=600`
    }
  });
};
