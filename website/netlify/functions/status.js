export default async (request) => {
  const statusUrl = process.env.RSS_BOT_STATUS_URL;

  if (!statusUrl) {
    return new Response(
      JSON.stringify({
        status: "unknown",
        message: "Bot status monitoring is not configured yet."
      }),
      {
        status: 200,
        headers: { "Content-Type": "application/json" }
      }
    );
  }

  try {
    const response = await fetch(statusUrl);

    if (!response.ok) {
      throw new Error("Status service unavailable");
    }

    const data = await response.json();

    return new Response(JSON.stringify(data), {
      status: 200,
      headers: { "Content-Type": "application/json" }
    });
  } catch {
    return new Response(
      JSON.stringify({
        status: "unknown",
        message: "Could not retrieve bot status."
      }),
      {
        status: 200,
        headers: { "Content-Type": "application/json" }
      }
    );
  }
};
