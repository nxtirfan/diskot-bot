from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Dict, Literal, Optional, Set

import discord
from discord.ext import commands, tasks

if TYPE_CHECKING:
    from bot import DiskotBot

logger = logging.getLogger("diskot.status")

MAX_NICK_LENGTH = 32


def format_uptime(seconds: float) -> str:
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def clamp_nick(text: str) -> str:
    clean = " ".join(text.split())
    if len(clean) <= MAX_NICK_LENGTH:
        return clean
    return clean[: MAX_NICK_LENGTH - 1].rstrip() + "…"


def build_status_nick(
    mode: str,
    *,
    connected: bool,
    human_count: int,
    uptime_seconds: float,
    custom_text: str = "",
    weather_nick: Optional[str] = None,
) -> str:
    uptime = format_uptime(uptime_seconds)
    if mode == "weather":
        if weather_nick:
            return clamp_nick(weather_nick)
        return clamp_nick("Memuat cuaca...")
    if mode == "custom" and custom_text.strip():
        return clamp_nick(custom_text)
    if mode == "uptime":
        return clamp_nick(f"Up {uptime}")
    # Fallback: "voice" (hanya status, tanpa nama bot)
    if not connected:
        return clamp_nick("Reconnecting...")
    if human_count > 0:
        return clamp_nick(f"{human_count} di Voice • {uptime}")
    return clamp_nick(f"Standby • Up {uptime}")


class StatusCog(commands.Cog, name="Status"):
    """Mengubah nickname bot (tanpa nama bot) & presence secara otomatis sebagai status."""

    def __init__(self, bot: DiskotBot) -> None:
        self.bot = bot
        self.started_at: float = time.monotonic()
        self.enabled: bool = bot.config.auto_nickname
        self.mode: str = bot.config.auto_nickname_mode
        self.custom_text: str = bot.config.auto_nickname_text
        self._last_update_at: Dict[int, float] = {}
        self._warned_no_perm: Set[int] = set()
        self._last_presence: Optional[str] = None

    async def cog_load(self) -> None:
        self.status_loop.change_interval(seconds=self.bot.config.auto_nickname_interval_seconds)
        self.status_loop.start()
        self.presence_loop.start()

    async def cog_unload(self) -> None:
        self.presence_loop.cancel()
        self.status_loop.cancel()

    def _target_channel_id(self) -> Optional[int]:
        voice_cog = self.bot.get_cog("Voice")
        if voice_cog is not None:
            return getattr(voice_cog, "target_channel_id", None)
        return self.bot.config.voice_channel_id

    def _voice_snapshot(self, guild: discord.Guild) -> tuple[bool, int, Optional[str]]:
        vc = guild.voice_client
        connected = bool(vc is not None and vc.is_connected() and vc.channel is not None)
        if not connected or vc is None or vc.channel is None:
            return False, 0, None
        humans = sum(1 for m in vc.channel.members if not m.bot)
        return True, humans, vc.channel.name

    def _should_update_guild(self, guild: discord.Guild) -> bool:
        if self.bot.config.auto_nickname_all_guilds:
            return True
        target_id = self._target_channel_id()
        if target_id is None:
            return True
        return guild.get_channel(target_id) is not None

    def _weather_nick(self) -> Optional[str]:
        weather_cog = self.bot.get_cog("Weather")
        snap = getattr(weather_cog, "snapshot", None) if weather_cog is not None else None
        if snap is None:
            return None
        return snap.format_nickname()

    def _target_voice_humans(self) -> int:
        target_id = self._target_channel_id()
        for guild in self.bot.guilds:
            if target_id is not None and guild.get_channel(target_id) is None:
                continue
            connected, humans, _ = self._voice_snapshot(guild)
            if connected:
                return humans
            if target_id is not None:
                ch = guild.get_channel(target_id)
                if isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
                    return sum(1 for m in ch.members if not m.bot)
        return 0

    async def _sync_presence(self) -> None:
        uptime_s = time.monotonic() - self.started_at
        target_id = self._target_channel_id()

        # Prioritaskan headline berita / jam lokal (Playing) dari NewsCog bila tersedia
        news_cog = self.bot.get_cog("News")
        news_text: Optional[str] = None
        if news_cog is not None and hasattr(news_cog, "get_activity_text"):
            news_text = news_cog.get_activity_text()
        if news_text is not None:
            news_text = news_text.strip()

        if news_text:
            is_clock = news_text.startswith("🕒 ")
            if is_clock:
                humans = self._target_voice_humans()
                if humans > 0:
                    news_text = f"{news_text} | {humans} di voice"
            presence_key = f"playing:{news_text}"
            if presence_key != self._last_presence and self.bot.ws is not None:
                prev_key = self._last_presence
                try:
                    activity = discord.Game(name=news_text)
                    await self.bot.change_presence(activity=activity, status=discord.Status.online)
                    self._last_presence = presence_key
                    prev_is_clock = bool(prev_key and prev_key.startswith("playing:🕒 "))
                    if prev_key is None or not is_clock or not prev_is_clock:
                        logger.info("Presence diperbarui menjadi Playing: %s", news_text)
                    else:
                        logger.debug("Presence diperbarui menjadi Playing: %s", news_text)
                except discord.HTTPException:
                    logger.debug("Gagal update presence berita", exc_info=True)
        elif news_text is None:
            presence_text = f"/cuaca | Up {format_uptime(uptime_s)}"
            for guild in self.bot.guilds:
                if target_id is not None and guild.get_channel(target_id) is not None:
                    connected, humans, ch_name = self._voice_snapshot(guild)
                    if connected:
                        if humans > 0:
                            presence_text = f"{humans} orang di voice • Up {format_uptime(uptime_s)}"
                        else:
                            presence_text = f"Up {format_uptime(uptime_s)} • /cuaca"
                    elif uptime_s >= 20:
                        presence_text = "Reconnecting voice..."
                    break

            presence_key = f"listening:{presence_text}"
            if presence_key != self._last_presence and self.bot.ws is not None:
                prev_key = self._last_presence
                try:
                    activity = discord.Activity(type=discord.ActivityType.listening, name=presence_text)
                    await self.bot.change_presence(activity=activity, status=discord.Status.online)
                    self._last_presence = presence_key
                    if prev_key is None or not prev_key.startswith("listening:"):
                        logger.info("Presence diperbarui menjadi Listening: %s", presence_text)
                    else:
                        logger.debug("Presence diperbarui menjadi Listening: %s", presence_text)
                except discord.HTTPException:
                    logger.debug("Gagal update presence", exc_info=True)

    async def _apply_status(self, *, force: bool = False) -> None:
        # 1. Presence: prioritaskan headline berita / jam lokal (Playing) dari NewsCog bila tersedia
        await self._sync_presence()

        # 2. Update nickname (hanya status tanpa nama bot, dengan cooldown aman)
        if not self.enabled:
            return

        uptime_s = time.monotonic() - self.started_at
        now = time.monotonic()
        cooldown = self.bot.config.auto_nickname_cooldown_seconds
        for guild in self.bot.guilds:
            if not self._should_update_guild(guild):
                continue

            me = guild.me
            if me is None:
                continue

            if not me.guild_permissions.change_nickname:
                if guild.id not in self._warned_no_perm:
                    self._warned_no_perm.add(guild.id)
                    logger.warning(
                        "Tidak punya izin 'Change Nickname' di server '%s' (%s). Auto-nickname dilewati.",
                        guild.name,
                        guild.id,
                    )
                continue

            connected, humans, _ = self._voice_snapshot(guild)
            if self.mode == "weather":
                weather_nick = self._weather_nick()
                if not weather_nick and not force:
                    continue
            else:
                weather_nick = None
                if not connected and self.mode == "voice" and uptime_s < 20 and not force:
                    continue
            desired_nick = build_status_nick(
                self.mode,
                connected=connected,
                human_count=humans,
                uptime_seconds=uptime_s,
                custom_text=self.custom_text,
                weather_nick=weather_nick,
            )

            if me.nick == desired_nick:
                continue

            last = self._last_update_at.get(guild.id, 0.0)
            if not force and (now - last) < cooldown:
                continue

            try:
                await me.edit(nick=desired_nick, reason="Auto-nickname status update")
                self._last_update_at[guild.id] = now
                self._warned_no_perm.discard(guild.id)
                logger.info("Nickname di '%s' diperbarui menjadi: '%s'", guild.name, desired_nick)
            except discord.Forbidden:
                if guild.id not in self._warned_no_perm:
                    self._warned_no_perm.add(guild.id)
                    logger.warning("403 Forbidden saat mengubah nickname di '%s' (%s).", guild.name, guild.id)
            except discord.HTTPException as exc:
                self._last_update_at[guild.id] = now
                logger.warning("Gagal mengubah nickname di '%s': %s", guild.name, exc)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # Tunggu sebentar di startup agar VoiceCog selesai connect dulu (hindari flash "Reconnecting...").
        await self._apply_status(force=False)

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if not self._should_update_guild(member.guild):
            return
        if before.channel == after.channel:
            return
        if not self.enabled:
            await self._sync_presence()
            return
        is_self = self.bot.user is not None and member.id == self.bot.user.id
        # Mode weather: nickname tidak bergantung pada event voice, cukup update presence.
        if self.mode == "weather":
            await self._apply_status(force=False)
            return
        await self._apply_status(force=is_self and (time.monotonic() - self._last_update_at.get(member.guild.id, 0.0) >= 15))

    @tasks.loop(seconds=30)
    async def presence_loop(self) -> None:
        await self._sync_presence()

    @presence_loop.before_loop
    async def before_presence_loop(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(seconds=300)
    async def status_loop(self) -> None:
        await self._apply_status(force=False)

    @status_loop.before_loop
    async def before_status_loop(self) -> None:
        await self.bot.wait_until_ready()

    @commands.hybrid_command(name="nickstatus", description="Atur auto-nickname status bot (tanpa nama bot)")
    @commands.guild_only()
    @commands.has_permissions(manage_nicknames=True)
    async def nickstatus(
        self,
        ctx: commands.Context[DiskotBot],
        mode: Literal["weather", "voice", "uptime", "custom", "off", "status"] = "status",
        text: Optional[str] = None,
    ) -> None:
        guild = ctx.guild
        assert guild is not None

        if mode == "status":
            current = guild.me.nick if guild.me else None
            state = "Aktif" if self.enabled else "Nonaktif"
            await ctx.reply(
                f"Auto-nickname: **{state}** | Mode: `{self.mode}` | Nickname saat ini: `{current or '(default)'}` | Interval: `{self.bot.config.auto_nickname_interval_seconds}s`",
                mention_author=False,
            )
            return

        if mode == "off":
            self.enabled = False
            await ctx.reply("Auto-nickname **dinonaktifkan**.", mention_author=False)
            return

        if mode == "custom":
            if not text or not text.strip():
                await ctx.reply("Masukkan parameter `text` untuk mode `custom` (maks 32 karakter).", mention_author=False)
                return
            self.custom_text = text.strip()

        self.enabled = True
        self.mode = mode
        await self._apply_status(force=True)
        nick = guild.me.nick if guild.me else None
        await ctx.reply(
            f"Auto-nickname diubah ke mode **`{self.mode}`**. Nickname sekarang: `{nick or '(belum berubah / cek izin Change Nickname)'}`",
            mention_author=False,
        )


async def setup(bot: DiskotBot) -> None:
    await bot.add_cog(StatusCog(bot))
