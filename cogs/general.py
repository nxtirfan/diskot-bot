from __future__ import annotations

import random
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

if TYPE_CHECKING:
    from bot import DiskotBot

EMBED_COLORS = (
    0xFFE4E1,
    0x00FF7F,
    0xD8BFD8,
    0xDC143C,
    0xFF4500,
    0xDEB887,
    0xADFF2F,
    0x4682B4,
    0x006400,
    0xA0522D,
    0xF08080,
    0xC71585,
    0xFFB6C1,
    0x00CED1,
)


def random_color() -> int:
    return random.choice(EMBED_COLORS)


class GeneralCog(commands.Cog, name="General"):
    def __init__(self, bot: DiskotBot) -> None:
        self.bot = bot

    @commands.hybrid_command(name="help", description="Menampilkan daftar perintah bot")
    async def help_command(self, ctx: commands.Context[DiskotBot]) -> None:
        prefix = self.bot.config.prefix
        embed = discord.Embed(
            title="Menu Bantuan",
            description="Daftar perintah yang tersedia (Slash command `/` selalu aktif).",
            color=random_color(),
        )
        embed.add_field(
            name="Voice (24/7)",
            value="`/join` — Masuk ke voice channel (kamu atau ID tertentu)\n"
                  "`/leave` — Keluar dari voice channel dan jeda auto-rejoin\n"
                  "`/voice` — Cek status koneksi voice bot\n"
                  "`/nickstatus` — Atur auto-nickname status bot",
            inline=False,
        )
        embed.add_field(
            name="Info",
            value="`/ping` — Cek latensi bot\n"
                  "`/server` — Lihat informasi server ini\n"
                  "`/cuaca` — Cuaca live, peluang hujan, BMKG & link radar",
            inline=False,
        )
        embed.add_field(
            name="Moderasi",
            value="`/ban` — Ban member dari server (butuh izin Ban Members)",
            inline=False,
        )
        prefix_note = f"`{prefix}` (aktif)" if self.bot.config.enable_message_content else f"`{prefix}` (nonaktif, gunakan `/`)"
        embed.add_field(name="Prefix", value=prefix_note, inline=False)
        embed.set_footer(
            text=f"Diminta oleh {ctx.author.display_name}",
            icon_url=ctx.author.display_avatar.url,
        )
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="ping", description="Cek latensi bot ke Discord")
    async def ping(self, ctx: commands.Context[DiskotBot]) -> None:
        latency_ms = round(self.bot.latency * 1000)
        await ctx.send(f"Pong! `{latency_ms}ms`")

    @commands.hybrid_command(name="server", description="Menampilkan informasi server Discord ini")
    @commands.guild_only()
    async def server_info(self, ctx: commands.Context[DiskotBot]) -> None:
        guild = ctx.guild
        assert guild is not None

        embed = discord.Embed(
            title=f"Info Server — {guild.name}",
            color=random_color(),
        )
        if guild.icon is not None:
            embed.set_thumbnail(url=guild.icon.url)

        owner_text = f"<@{guild.owner_id}>" if guild.owner_id else "Tidak diketahui"
        embed.add_field(name="Server ID", value=f"`{guild.id}`", inline=True)
        embed.add_field(name="Owner", value=owner_text, inline=True)
        embed.add_field(
            name="Dibuat",
            value=discord.utils.format_dt(guild.created_at, style="D"),
            inline=True,
        )
        embed.add_field(
            name="Member",
            value=f"{guild.member_count or '—'} member",
            inline=True,
        )
        embed.add_field(
            name="Channel",
            value=f"{len(guild.text_channels)} Text | {len(guild.voice_channels)} Voice",
            inline=True,
        )
        embed.add_field(
            name="Role",
            value=f"{len(guild.roles)} role",
            inline=True,
        )
        embed.set_footer(
            text=f"Diminta oleh {ctx.author.display_name}",
            icon_url=ctx.author.display_avatar.url,
        )
        await ctx.send(embed=embed)


async def setup(bot: DiskotBot) -> None:
    await bot.add_cog(GeneralCog(bot))
