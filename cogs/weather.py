from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple

import aiohttp
import discord
from discord.ext import commands, tasks

if TYPE_CHECKING:
    from bot import DiskotBot

logger = logging.getLogger("diskot.weather")

WMO_DESCRIPTIONS: Dict[int, Tuple[str, str]] = {
    0: ("Cerah", "☀️"),
    1: ("Cerah Berawan", "🌤️"),
    2: ("Berawan Sebagian", "⛅"),
    3: ("Mendung", "☁️"),
    45: ("Berkabut", "🌫️"),
    48: ("Kabut Tebal", "🌫️"),
    51: ("Gerimis Ringan", "🌦️"),
    53: ("Gerimis", "🌦️"),
    55: ("Gerimis Lebat", "🌧️"),
    56: ("Gerimis Dingin", "🌧️"),
    57: ("Gerimis Lebat", "🌧️"),
    61: ("Hujan Ringan", "🌧️"),
    63: ("Hujan Sedang", "🌧️"),
    65: ("Hujan Lebat", "⛈️"),
    71: ("Salju Ringan", "🌨️"),
    80: ("Hujan Lokal", "🌦️"),
    81: ("Hujan Lokal Sedang", "🌧️"),
    82: ("Hujan Deras", "⛈️"),
    95: ("Badai Petir", "⛈️"),
    96: ("Badai Petir", "⛈️"),
    99: ("Badai Petir Lebat", "⛈️"),
}


def describe_wmo(code: Optional[int]) -> Tuple[str, str]:
    if code is None:
        return ("Tidak diketahui", "🌡️")
    return WMO_DESCRIPTIONS.get(int(code), (f"Kode {code}", "🌡️"))


@dataclass(frozen=True)
class HourlyPoint:
    time_label: str
    temp_c: float
    rain_prob: int
    precip_mm: float
    cloud_cover: int
    wmo_code: int


@dataclass(frozen=True)
class BmkgPoint:
    local_datetime: str
    temp_c: float
    humidity: int
    cloud_cover: Optional[int]
    desc: str
    wind_kmh: float
    wind_dir: str


@dataclass(frozen=True)
class WeatherSnapshot:
    fetched_at: float
    temp_c: float
    humidity: int
    cloud_cover: int
    precip_mm: float
    wmo_code: int
    next_rain_prob: int
    hourly: List[HourlyPoint]
    bmkg_location: Optional[str]
    bmkg_forecast: List[BmkgPoint]
    radar_frames: int
    radar_updated_ts: Optional[int]

    def format_nickname(self) -> str:
        temp_i = round(self.temp_c)
        _, emoji = describe_wmo(self.wmo_code)
        if self.precip_mm >= 0.2:
            nick = f"{temp_i}° {emoji}{self.precip_mm:.1f}mm ☔{self.next_rain_prob}%"
        else:
            nick = f"{temp_i}° 🌧️{self.next_rain_prob}% ☁️{self.cloud_cover}%"
        if len(nick) <= 32:
            return nick
        # Fallback lebih ringkas jika melewati 32 karakter (tanpa pemisah •)
        short = f"{temp_i}° {emoji}{self.next_rain_prob}% ☁️{self.cloud_cover}%"
        if len(short) <= 32:
            return short
        return f"{temp_i}° {self.next_rain_prob}% {self.cloud_cover}%"[:32]


class WeatherCog(commands.Cog, name="Weather"):
    """Mengambil data cuaca akurat dari Open-Meteo, BMKG, dan metadata radar RainViewer."""

    def __init__(self, bot: DiskotBot) -> None:
        self.bot = bot
        self._session: Optional[aiohttp.ClientSession] = None
        self.snapshot: Optional[WeatherSnapshot] = None

    async def cog_load(self) -> None:
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=12),
            headers={"User-Agent": "diskot-bot/2.0 (weather-module)"},
        )
        interval = max(300, self.bot.config.weather_refresh_seconds)
        self.refresh_loop.change_interval(seconds=interval)
        self.refresh_loop.start()

    async def cog_unload(self) -> None:
        self.refresh_loop.cancel()
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def _fetch_open_meteo(self) -> dict:
        assert self._session is not None
        params = {
            "latitude": str(self.bot.config.weather_lat),
            "longitude": str(self.bot.config.weather_lon),
            "current": "temperature_2m,relative_humidity_2m,precipitation,rain,weather_code,cloud_cover",
            "hourly": "temperature_2m,precipitation_probability,precipitation,weather_code,cloud_cover",
            "forecast_hours": "7",
            "timezone": self.bot.config.weather_timezone,
        }
        async with self._session.get("https://api.open-meteo.com/v1/forecast", params=params) as resp:
            resp.raise_for_status()
            return await resp.json()

    async def _fetch_bmkg(self) -> Tuple[Optional[str], List[BmkgPoint]]:
        adm4 = self.bot.config.weather_bmkg_adm4
        if not adm4 or self._session is None:
            return None, []
        try:
            async with self._session.get(
                "https://api.bmkg.go.id/publik/prakiraan-cuaca",
                params={"adm4": adm4},
            ) as resp:
                resp.raise_for_status()
                payload = await resp.json()
            loc = payload.get("lokasi") or {}
            parts = [loc.get("desa"), loc.get("kecamatan"), loc.get("kotkab")]
            loc_label = ", ".join(p for p in parts if p) or None
            points: List[BmkgPoint] = []
            for data_block in (payload.get("data") or [])[:1]:
                for day_list in (data_block.get("cuaca") or [])[:1]:
                    for row in day_list[:4]:
                        dt_raw = str(row.get("local_datetime", ""))
                        hm = dt_raw[11:16] if len(dt_raw) >= 16 else dt_raw
                        points.append(
                            BmkgPoint(
                                local_datetime=hm,
                                temp_c=float(row.get("t", 0.0)),
                                humidity=int(row.get("hu", 0)),
                                cloud_cover=int(row["tcc"]) if row.get("tcc") is not None else None,
                                desc=str(row.get("weather_desc", "-")),
                                wind_kmh=float(row.get("ws", 0.0)),
                                wind_dir=str(row.get("wd", "-")),
                            )
                        )
            return loc_label, points
        except Exception as exc:
            logger.warning("BMKG fetch gagal (lanjut pakai Open-Meteo): %s", exc)
            return None, []

    async def _fetch_rainviewer(self) -> Tuple[int, Optional[int]]:
        if self._session is None:
            return 0, None
        try:
            async with self._session.get("https://api.rainviewer.com/public/weather-maps.json") as resp:
                resp.raise_for_status()
                payload = await resp.json()
            past = (payload.get("radar") or {}).get("past") or []
            latest_ts = int(past[-1]["time"]) if past else None
            return len(past), latest_ts
        except Exception as exc:
            logger.debug("RainViewer fetch gagal: %s", exc)
            return 0, None

    async def refresh(self) -> Optional[WeatherSnapshot]:
        if self._session is None or self._session.closed:
            return self.snapshot
        try:
            om = await self._fetch_open_meteo()
            cur = om.get("current") or {}
            hr = om.get("hourly") or {}

            times = hr.get("time") or []
            temps = hr.get("temperature_2m") or []
            probs = hr.get("precipitation_probability") or []
            precips = hr.get("precipitation") or []
            clouds = hr.get("cloud_cover") or []
            codes = hr.get("weather_code") or []

            hourly: List[HourlyPoint] = []
            for idx in range(min(len(times), 7)):
                t_raw = str(times[idx])
                hm = t_raw[11:16] if len(t_raw) >= 16 else t_raw
                hourly.append(
                    HourlyPoint(
                        time_label=hm,
                        temp_c=float(temps[idx]) if idx < len(temps) and temps[idx] is not None else 0.0,
                        rain_prob=int(probs[idx]) if idx < len(probs) and probs[idx] is not None else 0,
                        precip_mm=float(precips[idx]) if idx < len(precips) and precips[idx] is not None else 0.0,
                        cloud_cover=int(clouds[idx]) if idx < len(clouds) and clouds[idx] is not None else 0,
                        wmo_code=int(codes[idx]) if idx < len(codes) and codes[idx] is not None else 0,
                    )
                )

            # Ambil peluang hujan terdekat (jam berikutnya bila tersedia)
            next_prob = hourly[1].rain_prob if len(hourly) > 1 else (hourly[0].rain_prob if hourly else 0)

            bmkg_loc, bmkg_points = await self._fetch_bmkg()
            radar_frames, radar_ts = await self._fetch_rainviewer()

            self.snapshot = WeatherSnapshot(
                fetched_at=time.monotonic(),
                temp_c=float(cur.get("temperature_2m", 0.0)),
                humidity=int(cur.get("relative_humidity_2m", 0)),
                cloud_cover=int(cur.get("cloud_cover", 0)),
                precip_mm=float(cur.get("precipitation", 0.0)),
                wmo_code=int(cur.get("weather_code", 0)),
                next_rain_prob=next_prob,
                hourly=hourly,
                bmkg_location=bmkg_loc,
                bmkg_forecast=bmkg_points,
                radar_frames=radar_frames,
                radar_updated_ts=radar_ts,
            )
            logger.info(
                "Cuaca diperbarui: %.1f°C | hujan=%d%% | awan=%d%% | precip=%.2fmm | bmkg=%s",
                self.snapshot.temp_c,
                self.snapshot.next_rain_prob,
                self.snapshot.cloud_cover,
                self.snapshot.precip_mm,
                "ok" if bmkg_points else "none",
            )
            # Picu status cog agar nickname langsung sinkron jika mode weather
            status_cog = self.bot.get_cog("Status")
            if status_cog is not None and hasattr(status_cog, "_apply_status"):
                await status_cog._apply_status(force=False)
            return self.snapshot
        except Exception as exc:
            logger.warning("Gagal mengambil data cuaca Open-Meteo: %s", exc)
            return self.snapshot

    @tasks.loop(seconds=600)
    async def refresh_loop(self) -> None:
        await self.refresh()

    @refresh_loop.before_loop
    async def before_refresh_loop(self) -> None:
        await self.bot.wait_until_ready()

    def _radar_links(self) -> Tuple[str, str]:
        lat = self.bot.config.weather_lat
        lon = self.bot.config.weather_lon
        rainviewer = (
            f"https://www.rainviewer.com/map.html?loc={lat:.4f},{lon:.4f},11"
            "&oFa=0&oC=0&oU=0&oCS=1&oF=0&oAP=1&c=3&o=83&lm=1&layer=radar&sm=1&sn=1"
        )
        windy = f"https://www.windy.com/{lat:.3f}/{lon:.3f}/rain?{lat:.3f},{lon:.3f},11"
        return rainviewer, windy

    @commands.hybrid_command(name="cuaca", description="Lihat cuaca live, peluang hujan, BMKG, dan link radar")
    async def cuaca(self, ctx: commands.Context[DiskotBot]) -> None:
        await ctx.defer()
        snap = self.snapshot
        if snap is None or (time.monotonic() - snap.fetched_at) > 300:
            snap = await self.refresh()

        if snap is None:
            await ctx.send("Gagal mengambil data cuaca saat ini. Coba lagi sebentar.")
            return

        cond_text, cond_emoji = describe_wmo(snap.wmo_code)
        label = snap.bmkg_location or self.bot.config.weather_label
        embed = discord.Embed(
            title=f"{cond_emoji} Cuaca — {label}",
            description=f"**{cond_text}** (Open-Meteo + BMKG)",
            color=0x3498DB if snap.next_rain_prob >= 50 else 0xF1C40F,
        )
        embed.add_field(
            name="Saat Ini",
            value=(
                f"Suhu: **{snap.temp_c:.1f}°C**\n"
                f"Kelembapan: **{snap.humidity}%**\n"
                f"Tutupan awan: **{snap.cloud_cover}%**\n"
                f"Presipitasi: **{snap.precip_mm:.2f} mm**"
            ),
            inline=True,
        )
        embed.add_field(
            name="Peluang Hujan Terdekat",
            value=f"**{snap.next_rain_prob}%**",
            inline=True,
        )

        if snap.hourly:
            lines = []
            for p in snap.hourly[:6]:
                _, em = describe_wmo(p.wmo_code)
                lines.append(
                    f"`{p.time_label}` {em} **{p.temp_c:.0f}°C** • Hujan **{p.rain_prob}%** ({p.precip_mm:.1f}mm) • Awan {p.cloud_cover}%"
                )
            embed.add_field(name="Prediksi Per Jam (Open-Meteo)", value="\n".join(lines), inline=False)

        if snap.bmkg_forecast:
            blines = []
            for bp in snap.bmkg_forecast[:4]:
                blines.append(
                    f"`{bp.local_datetime}` **{bp.temp_c:.0f}°C** • {bp.desc} • RH {bp.humidity}% • Angin {bp.wind_kmh:.0f} km/j {bp.wind_dir}"
                )
            embed.add_field(name="Prakiraan Resmi BMKG", value="\n".join(blines), inline=False)

        rv_url, windy_url = self._radar_links()
        radar_note = f"({snap.radar_frames} frame terbaru tersedia)" if snap.radar_frames > 0 else ""
        embed.add_field(
            name="Radar Awan Hujan",
            value=f"[Buka RainViewer Radar]({rv_url}) • [Buka Windy Rain]({windy_url}) {radar_note}",
            inline=False,
        )
        embed.set_footer(text=f"Nickname cuaca otomatis: {snap.format_nickname()}")
        await ctx.send(embed=embed)


async def setup(bot: DiskotBot) -> None:
    await bot.add_cog(WeatherCog(bot))
