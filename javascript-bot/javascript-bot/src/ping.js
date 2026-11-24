import { SlashCommandBuilder } from "discord.js";

export default {
  data: new SlashCommandBuilder()
    .setName("ping")
    .setDescription("Check if RSS League Bot is responding"),

  async execute(interaction) {
    await interaction.reply("🏓 Pong! RSS League Bot is responding.");
  }
};
