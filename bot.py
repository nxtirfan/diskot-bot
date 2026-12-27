from __future__ import annotations

import logging
import signal
import sys

import discord
from discord.ext import commands

from config import Config, load_config

INITIAL_EXTENSIONS = (
    "cogs.general",
    "cogs.moderation",
    "cogs.voice",
    "cogs.weather",
    "cogs.news",
    "cogs.status",
)


def setup_logging(level_name: str) -> None:
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    # Kurangi noise dari library HTTP/gateway bila tidak sedang DEBUG
    if level > logging.DEBUG:
        logging.getLogger("discord.http").setLevel(logging.WARNING)


class DiskotBot(commands.Bot):
    def __init__(self, config: Config) -> None:
        intents = discord.Intents.default()
        intents.message_content = config.enable_message_content
        # intents.voice_states sudah termasuk di Intents.default()

        super().__init__(
            command_prefix=commands.when_mentioned_or(config.prefix),
            intents=intents,
            help_command=None,
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
        )
        self.config = config
        self.logger = logging.getLogger("diskot")

    async def setup_hook(self) -> None:
        for extension in INITIAL_EXTENSIONS:
            await self.load_extension(extension)
            self.logger.info("Loaded extension: %s", extension)

        if self.config.guild_id is not None:
            guild = discord.Object(id=self.config.guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            self.logger.info("Synced %d slash commands to guild %s", len(synced), self.config.guild_id)
        else:
            synced = await self.tree.sync()
            self.logger.info("Synced %d global slash commands", len(synced))

    async def on_ready(self) -> None:
        assert self.user is not None
        if not self.config.news_enabled:
            activity = discord.Activity(
                type=discord.ActivityType.listening,
                name=f"/help | {len(self.guilds)} server",
            )
            await self.change_presence(activity=activity, status=discord.Status.online)
        self.logger.info("Bot online sebagai %s (ID: %s) | %d server", self.user, self.user.id, len(self.guilds))

    async def on_command_error(self, ctx: commands.Context[DiskotBot], error: commands.CommandError) -> None:
        if isinstance(error, commands.CommandNotFound):
            return
        if isinstance(error, commands.MissingPermissions):
            await ctx.reply("Kamu tidak memiliki izin untuk menjalankan perintah ini.", mention_author=False)
            return
        if isinstance(error, commands.BotMissingPermissions):
            await ctx.reply("Bot tidak memiliki izin yang dibutuhkan untuk perintah ini.", mention_author=False)
            return
        if isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.reply(f"Argumen tidak valid: `{error}`", mention_author=False)
            return
        self.logger.exception("Error pada command %s", ctx.command, exc_info=error)
        await ctx.reply("Terjadi kesalahan saat menjalankan perintah.", mention_author=False)

    async def close(self) -> None:
        self.logger.info("Menutup koneksi voice dan bot...")
        for vc in list(self.voice_clients):
            try:
                await vc.disconnect(force=True)
            except Exception:
                self.logger.debug("Gagal disconnect voice client saat shutdown", exc_info=True)
        await super().close()


def main() -> None:
    config = load_config()
    setup_logging(config.log_level)

    bot = DiskotBot(config)

    # Catatan: di Windows add_signal_handler tidak didukung untuk SIGTERM.
    def _handle_sigterm(signum: int, _frame: object) -> None:
        logging.getLogger("diskot").info("Menerima sinyal %s, menghentikan bot...", signum)
        raise KeyboardInterrupt

    if sys.platform != "win32":
        signal.signal(signal.SIGTERM, _handle_sigterm)

    bot.run(config.token, log_handler=None)


if __name__ == "__main__":
    main()
