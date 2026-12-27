from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Optional, Union

import discord
from discord.ext import commands, tasks

if TYPE_CHECKING:
    from bot import DiskotBot

logger = logging.getLogger("diskot.voice")


class VoiceCog(commands.Cog, name="Voice"):
    """Menjaga bot tetap berada di voice channel 24/7 dengan auto-reconnect."""

    def __init__(self, bot: DiskotBot) -> None:
        self.bot = bot
        self.target_channel_id: int | None = bot.config.voice_channel_id
        self.manual_disconnect: bool = False
        self._connect_lock = asyncio.Lock()
        self._consecutive_failures: int = 0
        self._next_retry_at: float = 0.0

    async def cog_load(self) -> None:
        self.watchdog.change_interval(seconds=self.bot.config.voice_reconnect_seconds)
        self.watchdog.start()

    async def cog_unload(self) -> None:
        self.watchdog.cancel()

    def _backoff_seconds(self) -> int:
        # Exponential backoff dari 5s sampai maksimal 120s agar tidak membanjiri API Discord
        return min(120, 5 * (2 ** min(self._consecutive_failures, 5)))

    async def _resolve_voice_channel(self, channel_id: int) -> discord.VoiceChannel | discord.StageChannel | None:
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                logger.warning("Tidak bisa mengambil voice channel %s: %s", channel_id, exc)
                return None

        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            logger.error("Channel %s bukan voice/stage channel (%s).", channel_id, type(channel).__name__)
            return None

        return channel

    async def _ensure_connected(self, channel_id: int, *, force: bool = False) -> tuple[bool, str]:
        if self._connect_lock.locked():
            return False, "Koneksi voice sedang diproses."

        now = time.monotonic()
        if not force and now < self._next_retry_at:
            return False, "Menunggu jeda reconnect."

        async with self._connect_lock:
            channel = await self._resolve_voice_channel(channel_id)
            if channel is None:
                self._consecutive_failures += 1
                self._next_retry_at = time.monotonic() + self._backoff_seconds()
                return False, f"Voice channel `{channel_id}` tidak ditemukan atau tidak dapat diakses."

            guild = channel.guild
            vc = guild.voice_client

            try:
                if vc is not None and vc.is_connected():
                    if vc.channel and vc.channel.id == channel.id:
                        self._consecutive_failures = 0
                        return True, f"Sudah terhubung di **{channel.name}**."
                    if force or self.bot.config.voice_lock_channel:
                        await vc.move_to(channel)
                        logger.info("Berpindah ke voice channel '%s' (%s)", channel.name, channel.id)
                        self._consecutive_failures = 0
                        return True, f"Berpindah ke **{channel.name}**."
                    return True, f"Saat ini berada di **{vc.channel.name if vc.channel else 'unknown'}**."

                # Bersihkan sisa voice client yang terputus/stale sebelum konek ulang
                if vc is not None:
                    try:
                        await vc.disconnect(force=True)
                    except Exception:
                        pass

                await channel.connect(
                    timeout=30.0,
                    reconnect=True,
                    self_deaf=self.bot.config.voice_self_deaf,
                    self_mute=self.bot.config.voice_self_mute,
                )
                logger.info(
                    "Terhubung ke voice channel '%s' (%s) [deaf=%s, mute=%s]",
                    channel.name,
                    channel.id,
                    self.bot.config.voice_self_deaf,
                    self.bot.config.voice_self_mute,
                )
                self._consecutive_failures = 0
                self._next_retry_at = 0.0
                return True, f"Terhubung ke **{channel.name}**."
            except (discord.Forbidden, discord.ClientException, discord.HTTPException, asyncio.TimeoutError, OSError) as exc:
                self._consecutive_failures += 1
                wait_s = self._backoff_seconds()
                self._next_retry_at = time.monotonic() + wait_s
                logger.warning(
                    "Gagal koneksi ke voice channel %s (%s). Coba lagi dalam %ss.",
                    channel_id,
                    exc,
                    wait_s,
                )
                return False, f"Gagal terhubung ke **{channel.name}**: `{exc}`"

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self.target_channel_id is not None and not self.manual_disconnect:
            await self._ensure_connected(self.target_channel_id)

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if self.bot.user is None or member.id != self.bot.user.id:
            return
        if self.manual_disconnect or self.target_channel_id is None:
            return

        if before.channel is not None and after.channel is None:
            logger.warning("Bot terputus dari voice channel '%s'. Menjadwalkan reconnect...", before.channel.name)
            # Beri jeda singkat supaya tidak langsung tabrakan dengan kick/restart server Discord
            self._next_retry_at = time.monotonic() + 3
        elif after.channel is not None and after.channel.id != self.target_channel_id:
            if self.bot.config.voice_lock_channel:
                logger.info(
                    "Bot dipindahkan ke '%s' (%s), akan kembali ke target %s.",
                    after.channel.name,
                    after.channel.id,
                    self.target_channel_id,
                )
                self._next_retry_at = time.monotonic() + 2

    @tasks.loop(seconds=15)
    async def watchdog(self) -> None:
        if self.manual_disconnect or self.target_channel_id is None:
            return
        await self._ensure_connected(self.target_channel_id)

    @watchdog.before_loop
    async def before_watchdog(self) -> None:
        await self.bot.wait_until_ready()

    @commands.hybrid_command(name="join", description="Masukkan bot ke voice channel (24/7)")
    @commands.guild_only()
    @commands.has_permissions(manage_channels=True)
    async def join(
        self,
        ctx: commands.Context[DiskotBot],
        channel: Optional[Union[discord.VoiceChannel, discord.StageChannel]] = None,
    ) -> None:
        target = channel
        if target is None and isinstance(ctx.author, discord.Member) and ctx.author.voice:
            target = ctx.author.voice.channel

        if target is None:
            await ctx.reply(
                "Masuk ke voice channel dulu atau sebutkan channel target (`/join channel:<nama>`).",
                mention_author=False,
            )
            return

        self.target_channel_id = target.id
        self.manual_disconnect = False
        self._consecutive_failures = 0
        self._next_retry_at = 0.0

        await ctx.defer()
        ok, message = await self._ensure_connected(target.id, force=True)
        status_icon = "OK" if ok else "GAGAL"
        await ctx.send(f"[{status_icon}] {message}")

    @commands.hybrid_command(name="leave", description="Keluarkan bot dari voice channel dan jeda auto-reconnect")
    @commands.guild_only()
    @commands.has_permissions(manage_channels=True)
    async def leave(self, ctx: commands.Context[DiskotBot]) -> None:
        guild = ctx.guild
        assert guild is not None

        self.manual_disconnect = True
        vc = guild.voice_client
        if vc is None:
            await ctx.reply("Bot sedang tidak berada di voice channel. Auto-reconnect dijeda.", mention_author=False)
            return

        await vc.disconnect(force=True)
        logger.info("Bot keluar dari voice channel atas perintah %s", ctx.author)
        await ctx.reply("Bot keluar dari voice channel dan auto-reconnect dijeda (gunakan `/join` untuk aktifkan lagi).", mention_author=False)

    @commands.hybrid_command(name="voice", description="Lihat status koneksi voice 24/7")
    @commands.guild_only()
    async def voice_status(self, ctx: commands.Context[DiskotBot]) -> None:
        guild = ctx.guild
        assert guild is not None

        vc = guild.voice_client
        connected_text = (
            f"Terhubung di **{vc.channel.name}** (`{vc.channel.id}`)"
            if vc and vc.is_connected() and vc.channel
            else "Tidak terhubung"
        )
        target_text = f"`{self.target_channel_id}`" if self.target_channel_id else "Belum diatur"
        mode_text = "Dijeda (`/leave`)" if self.manual_disconnect else "Aktif (auto-reconnect)"

        embed = discord.Embed(title="Status Voice 24/7", color=0x5865F2)
        embed.add_field(name="Koneksi Saat Ini", value=connected_text, inline=False)
        embed.add_field(name="Target Channel ID", value=target_text, inline=True)
        embed.add_field(name="Mode Auto-Reconnect", value=mode_text, inline=True)
        embed.add_field(
            name="Self Deaf / Mute",
            value=f"`{self.bot.config.voice_self_deaf}` / `{self.bot.config.voice_self_mute}`",
            inline=True,
        )
        await ctx.send(embed=embed)


async def setup(bot: DiskotBot) -> None:
    await bot.add_cog(VoiceCog(bot))
