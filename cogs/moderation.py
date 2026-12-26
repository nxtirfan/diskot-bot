from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord.ext import commands

if TYPE_CHECKING:
    from bot import DiskotBot


class ModerationCog(commands.Cog, name="Moderation"):
    def __init__(self, bot: DiskotBot) -> None:
        self.bot = bot

    @commands.hybrid_command(name="ban", description="Ban member dari server")
    @commands.guild_only()
    @commands.has_permissions(ban_members=True)
    @commands.bot_has_permissions(ban_members=True)
    async def ban(
        self,
        ctx: commands.Context[DiskotBot],
        member: discord.Member,
        *,
        reason: str = "Tidak ada alasan diberikan",
    ) -> None:
        guild = ctx.guild
        assert guild is not None

        if member == ctx.author:
            await ctx.reply("Kamu tidak bisa mem-ban dirimu sendiri.", mention_author=False)
            return

        if member == guild.me:
            await ctx.reply("Aku tidak bisa mem-ban diriku sendiri.", mention_author=False)
            return

        if isinstance(ctx.author, discord.Member) and ctx.author.id != guild.owner_id:
            if member.top_role >= ctx.author.top_role:
                await ctx.reply("Role target sama atau lebih tinggi dari role kamu.", mention_author=False)
                return

        if member.top_role >= guild.me.top_role:
            await ctx.reply("Role target sama atau lebih tinggi dari role bot.", mention_author=False)
            return

        await member.ban(reason=f"Oleh {ctx.author} ({ctx.author.id}): {reason}")
        await ctx.reply(f"**{member}** telah di-ban. Alasan: {reason}", mention_author=False)


async def setup(bot: DiskotBot) -> None:
    await bot.add_cog(ModerationCog(bot))
