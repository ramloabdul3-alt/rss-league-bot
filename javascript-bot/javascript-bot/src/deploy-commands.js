import "dotenv/config";
import { REST, Routes } from "discord.js";
import ping from "./commands/ping.js";

const {
  DISCORD_TOKEN,
  DISCORD_CLIENT_ID,
  DISCORD_GUILD_ID
} = process.env;

if (!DISCORD_TOKEN || !DISCORD_CLIENT_ID || !DISCORD_GUILD_ID) {
  throw new Error("Missing Discord environment variables.");
}

const rest = new REST({ version: "10" }).setToken(DISCORD_TOKEN);

await rest.put(
  Routes.applicationGuildCommands(
    DISCORD_CLIENT_ID,
    DISCORD_GUILD_ID
  ),
  {
    body: [ping.data.toJSON()]
  }
);

console.log("RSS League Bot commands registered successfully!");
