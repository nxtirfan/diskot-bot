from __future__ import annotations

import logging
import math
import re
import struct
import time
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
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

RAINVIEWER_ZOOM = 7
RAINVIEWER_TILE_SIZE = 256
RAINVIEWER_COVERAGE_TTL_SECONDS = 6 * 3600
BMKG_NOWCAST_RSS_URL = "https://www.bmkg.go.id/alerts/nowcast/id/rss.xml"
MAX_XML_BYTES = 2 * 1024 * 1024
MAX_PNG_BYTES = 2 * 1024 * 1024
_STORM_WMO_CODES = {65, 82, 95, 96, 99}
_LIGHT_RAIN_WMO_CODES = {51, 53, 80}


def describe_wmo(code: Optional[int]) -> Tuple[str, str]:
    if code is None:
        return ("Tidak diketahui", "🌡️")
    return WMO_DESCRIPTIONS.get(int(code), (f"Kode {code}", "🌡️"))


def extract_city_label(raw_label: str) -> str:
    """Ambil nama kota ringkas untuk nickname publik (tanpa kelurahan/kecamatan)."""
    clean = " ".join((raw_label or "").split())
    if not clean:
        return "Semarang"
    paren = re.search(r"\(([^()]+)\)\s*$", clean)
    if paren:
        city = paren.group(1).strip()
    elif "," in clean:
        city = clean.split(",")[-1].strip()
    else:
        city = clean
    city = re.sub(r"^(?:Kota|Kabupaten|Kab\.)\s+", "", city, flags=re.IGNORECASE).strip()
    return city or "Semarang"


def latlon_to_tile_xy(lat: float, lon: float, zoom: int = RAINVIEWER_ZOOM, size: int = RAINVIEWER_TILE_SIZE) -> Tuple[int, int, int, int]:
    """Konversi koordinat ke indeks tile XYZ Web Mercator + piksel di dalam tile."""
    clamped_lat = max(-85.0511, min(85.0511, lat))
    n = 2.0 ** zoom
    x_float = (lon + 180.0) / 360.0 * n
    lat_rad = math.radians(clamped_lat)
    y_float = (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * n
    tx = int(x_float) % int(n)
    ty = max(0, min(int(n) - 1, int(y_float)))
    px = max(0, min(size - 1, int((x_float - math.floor(x_float)) * size)))
    py = max(0, min(size - 1, int((y_float - math.floor(y_float)) * size)))
    return tx, ty, px, py


def decode_png_rgba(raw: bytes) -> Tuple[int, int, bytes]:
    """Decode PNG 8-bit non-interlaced RGBA/RGB/Grayscale+A/Grayscale ke RGBA bytes (stdlib only)."""
    if len(raw) < 8 or raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Format PNG tidak valid")
    pos = 8
    width = 0
    height = 0
    bit_depth = 0
    color_type = -1
    interlace = -1
    idat = bytearray()
    palette: List[Tuple[int, int, int]] = []
    trns: bytes = b""
    while pos + 8 <= len(raw):
        length = struct.unpack(">I", raw[pos : pos + 4])[0]
        ctype = raw[pos + 4 : pos + 8]
        data_start = pos + 8
        data_end = data_start + length
        if data_end + 4 > len(raw):
            raise ValueError("Chunk PNG terpotong")
        data = raw[data_start:data_end]
        pos = data_end + 4
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _, _, interlace = struct.unpack(">IIBBBBB", data)
        elif ctype == b"PLTE":
            palette = [(data[i], data[i + 1], data[i + 2]) for i in range(0, len(data) - 2, 3)]
        elif ctype == b"tRNS":
            trns = data
        elif ctype == b"IDAT":
            idat.extend(data)
        elif ctype == b"IEND":
            break

    if width <= 0 or height <= 0 or width > 1024 or height > 1024:
        raise ValueError("Dimensi PNG tidak didukung")
    if bit_depth != 8 or interlace != 0:
        raise ValueError(f"PNG tidak didukung (bit_depth={bit_depth}, interlace={interlace})")
    bpp_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    if color_type not in bpp_map:
        raise ValueError(f"Color type PNG tidak didukung: {color_type}")
    bpp = bpp_map[color_type]
    stride = width * bpp
    scanlines = zlib.decompress(bytes(idat))
    expected = height * (1 + stride)
    if len(scanlines) < expected:
        raise ValueError("Data scanline PNG kurang")

    raw_pixels = bytearray(height * stride)
    prev_row = bytearray(stride)
    idx = 0
    for y in range(height):
        ftype = scanlines[idx]
        idx += 1
        row = bytearray(scanlines[idx : idx + stride])
        idx += stride
        if ftype == 1:
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                row[i] = (row[i] + prev_row[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev_row[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev_row[i]
                c = prev_row[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[i] = (row[i] + pr) & 0xFF
        elif ftype != 0:
            raise ValueError(f"Filter PNG tidak dikenal: {ftype}")
        raw_pixels[y * stride : (y + 1) * stride] = row
        prev_row = row

    if color_type == 6:
        return width, height, bytes(raw_pixels)

    rgba = bytearray(width * height * 4)
    out_i = 0
    if color_type == 3:
        for pi in raw_pixels:
            r, g, b = palette[pi] if pi < len(palette) else (0, 0, 0)
            a = trns[pi] if pi < len(trns) else 255
            rgba[out_i : out_i + 4] = bytes((r, g, b, a))
            out_i += 4
    elif color_type == 2:
        for i in range(0, len(raw_pixels), 3):
            rgba[out_i : out_i + 4] = bytes((raw_pixels[i], raw_pixels[i + 1], raw_pixels[i + 2], 255))
            out_i += 4
    elif color_type == 4:
        for i in range(0, len(raw_pixels), 2):
            v, a = raw_pixels[i], raw_pixels[i + 1]
            rgba[out_i : out_i + 4] = bytes((v, v, v, a))
            out_i += 4
    else:  # color_type == 0
        for v in raw_pixels:
            rgba[out_i : out_i + 4] = bytes((v, v, v, 255))
            out_i += 4
    return width, height, bytes(rgba)


def classify_universal_blue_pixel(r: int, g: int, b: int, a: int) -> int:
    """Klasifikasi piksel skema RainViewer Universal Blue (color=2): 0=kosong, 1=ringan, 2=sedang, 3=lebat."""
    if a < 32:
        return 0
    if (r >= 180 and g <= 220 and b <= 120) or (r >= 180 and b >= 180):
        return 3
    if (r >= 70 and g >= 170 and b >= 200) or a < 160:
        return 1
    return 2


def sample_radar_echo(rgba: bytes, width: int, height: int, px: int, py: int, radius: int) -> int:
    """Ambil intensitas echo tertinggi (0..3) di kotak (px±radius, py±radius)."""
    best = 0
    for dy in range(-radius, radius + 1):
        y = py + dy
        if y < 0 or y >= height:
            continue
        row_offset = y * width * 4
        for dx in range(-radius, radius + 1):
            x = px + dx
            if x < 0 or x >= width:
                continue
            i = row_offset + x * 4
            level = classify_universal_blue_pixel(rgba[i], rgba[i + 1], rgba[i + 2], rgba[i + 3])
            if level > best:
                best = level
                if best == 3:
                    return 3
    return best


def point_in_polygon(lat: float, lon: float, polygon: List[Tuple[float, float]]) -> bool:
    """Ray casting point-in-polygon sederhana pada koordinat (lat, lon)."""
    if len(polygon) < 3:
        return False
    inside = False
    j = len(polygon) - 1
    for i in range(len(polygon)):
        yi, xi = polygon[i]
        yj, xj = polygon[j]
        if (yi > lat) != (yj > lat):
            x_intersect = (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi
            if lon < x_intersect:
                inside = not inside
        j = i
    return inside


def parse_cap_polygon(poly_text: str) -> List[Tuple[float, float]]:
    pts: List[Tuple[float, float]] = []
    for pair in (poly_text or "").strip().split():
        parts = pair.split(",")
        if len(parts) != 2:
            continue
        try:
            pts.append((float(parts[0]), float(parts[1])))
        except ValueError:
            continue
    return pts


def _parse_iso_dt(value: Optional[str]) -> Optional[datetime]:
    if not value or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _strip_xml_ns(tag: str) -> str:
    return tag.split("}", 1)[1] if "}" in tag else tag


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
class BmkgNowcastAlert:
    headline: str
    event: str
    expires_ts: Optional[int]
    url: str
    has_thunder: bool


def bmkg_dry_emoji(desc: str, cloud_cover: int) -> Optional[str]:
    """Petakan deskripsi prakiraan BMKG ke emoji langit kering (tanpa ikon hujan palsu)."""
    text = (desc or "").strip().lower()
    if not text or text == "-":
        return None
    if "cerah berawan" in text:
        return "🌤️"
    if "cerah" in text:
        return "☀️"
    if "kabut" in text or "asap" in text:
        return "🌫️"
    if "berawan tebal" in text or "mendung" in text or "hujan" in text or "petir" in text or "badai" in text:
        return "☁️" if cloud_cover >= 70 else "⛅"
    if "berawan" in text:
        return "⛅"
    return None


def bmkg_rain_emoji(desc: str) -> Optional[str]:
    """Deteksi apakah deskripsi prakiraan BMKG menandakan hujan, dan kembalikan emoji yang sesuai."""
    text = (desc or "").strip().lower()
    if not text or text == "-":
        return None
    if ("petir" in text or "badai" in text or ("hujan" in text and "lebat" in text)):
        return "⛈️"
    if ("gerimis" in text) or ("hujan" in text and "ringan" in text):
        return "🌦️"
    if "hujan" in text:
        return "🌧️"
    return None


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
    city_label: str = "Semarang"
    radar_coverage_available: Optional[bool] = None
    radar_overhead: Optional[bool] = None
    radar_nearby: Optional[bool] = None
    radar_intensity: int = 0  # 0=none, 1=light, 2=moderate, 3=heavy
    bmkg_nowcast: Optional[BmkgNowcastAlert] = None

    def _bmkg_rain_signal(self) -> Optional[str]:
        if not self.bmkg_forecast:
            return None
        return bmkg_rain_emoji(self.bmkg_forecast[0].desc)

    def is_raining_now(self) -> bool:
        if self.radar_overhead is True:
            return True
        if self.bmkg_nowcast is not None:
            return True
        # Open-Meteo current.precipitation adalah akumulasi 15 menit (0.1mm/15m ≈ 0.4mm/jam).
        if self.precip_mm >= 0.1:
            return True
        return self._bmkg_rain_signal() is not None

    def rain_emoji(self) -> str:
        bmkg_rain = self._bmkg_rain_signal()
        if (
            (self.bmkg_nowcast is not None and self.bmkg_nowcast.has_thunder)
            or self.radar_intensity >= 3
            or self.wmo_code in _STORM_WMO_CODES
            or bmkg_rain == "⛈️"
        ):
            return "⛈️"
        if self.radar_intensity == 1 and self.bmkg_nowcast is None:
            return "🌦️"
        if (
            (self.wmo_code in _LIGHT_RAIN_WMO_CODES or bmkg_rain == "🌦️")
            and self.bmkg_nowcast is None
            and self.radar_intensity < 2
        ):
            return "🌦️"
        return "🌧️"

    def format_nickname(self) -> str:
        city = extract_city_label(self.city_label)
        temp_i = round(self.temp_c)
        if self.is_raining_now():
            emoji = self.rain_emoji()
            nick = f"{city} {temp_i}° {emoji}Hujan"
            if len(nick) <= 32:
                return nick
            short_city = city[: max(1, 32 - len(f" {temp_i}° {emoji}Hujan"))].rstrip()
            return f"{short_city} {temp_i}° {emoji}Hujan"[:32]
        bmkg_emoji: Optional[str] = None
        if self.bmkg_forecast:
            bmkg_emoji = bmkg_dry_emoji(self.bmkg_forecast[0].desc, self.cloud_cover)
        if bmkg_emoji is not None:
            dry_emoji = bmkg_emoji
        else:
            _, dry_emoji = describe_wmo(self.wmo_code)
            if self.wmo_code >= 51:
                dry_emoji = "☁️" if self.cloud_cover >= 70 else "⛅"
        nick = f"{city} {temp_i}° {dry_emoji}{self.next_rain_prob}%"
        if len(nick) <= 32:
            return nick
        short_city = city[: max(1, 32 - len(f" {temp_i}° {dry_emoji}{self.next_rain_prob}%"))].rstrip()
        return f"{short_city} {temp_i}° {dry_emoji}{self.next_rain_prob}%"[:32]


class WeatherCog(commands.Cog, name="Weather"):
    """Mengambil data cuaca dari Open-Meteo, BMKG prakiraan & nowcast CAP, dan radar RainViewer."""

    def __init__(self, bot: DiskotBot) -> None:
        self.bot = bot
        self._session: Optional[aiohttp.ClientSession] = None
        self.snapshot: Optional[WeatherSnapshot] = None
        self._coverage_checked_at: float = 0.0
        self._coverage_available: Optional[bool] = None
        self._bmkg_province: Optional[str] = None
        self._bmkg_kecamatan: Optional[str] = None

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

    async def _read_bounded(self, resp: aiohttp.ClientResponse, max_bytes: int) -> bytes:
        buf = bytearray()
        async for chunk in resp.content.iter_chunked(65536):
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise ValueError("Respons melebihi batas ukuran")
        return bytes(buf)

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
            if loc.get("provinsi"):
                self._bmkg_province = str(loc["provinsi"]).strip()
            if loc.get("kecamatan"):
                self._bmkg_kecamatan = str(loc["kecamatan"]).strip()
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

    async def _check_rainviewer_coverage(self, host: str, tx: int, ty: int, px: int, py: int) -> Optional[bool]:
        now = time.monotonic()
        if self._coverage_available is not None and (now - self._coverage_checked_at) < RAINVIEWER_COVERAGE_TTL_SECONDS:
            return self._coverage_available
        if self._session is None:
            return self._coverage_available
        url = f"{host}/v2/coverage/0/{RAINVIEWER_TILE_SIZE}/{RAINVIEWER_ZOOM}/{tx}/{ty}/0/0_0.png"
        try:
            async with self._session.get(url) as resp:
                resp.raise_for_status()
                raw = await self._read_bounded(resp, MAX_PNG_BYTES)
            w, h, rgba = decode_png_rgba(raw)
            alpha = rgba[(py * w + px) * 4 + 3]
            self._coverage_available = alpha < 32
            self._coverage_checked_at = now
            return self._coverage_available
        except Exception as exc:
            logger.debug("RainViewer coverage check gagal: %s", exc)
            return self._coverage_available

    async def _fetch_rainviewer(self) -> Tuple[int, Optional[int], Optional[bool], Optional[bool], Optional[bool], int]:
        if self._session is None:
            return 0, None, None, None, None, 0
        try:
            async with self._session.get("https://api.rainviewer.com/public/weather-maps.json") as resp:
                resp.raise_for_status()
                payload = await resp.json()
            host = str(payload.get("host") or "https://tilecache.rainviewer.com").rstrip("/")
            past = (payload.get("radar") or {}).get("past") or []
            if not past:
                return 0, None, None, None, None, 0
            latest = past[-1]
            latest_ts = int(latest["time"])
            latest_path = str(latest.get("path") or "")
            tx, ty, px, py = latlon_to_tile_xy(self.bot.config.weather_lat, self.bot.config.weather_lon)
            coverage = await self._check_rainviewer_coverage(host, tx, ty, px, py)
            if not coverage or not latest_path:
                return len(past), latest_ts, coverage, None, None, 0

            tile_url = f"{host}{latest_path}/{RAINVIEWER_TILE_SIZE}/{RAINVIEWER_ZOOM}/{tx}/{ty}/2/0_0.png"
            async with self._session.get(tile_url) as tile_resp:
                tile_resp.raise_for_status()
                tile_raw = await self._read_bounded(tile_resp, MAX_PNG_BYTES)
            w, h, rgba = decode_png_rgba(tile_raw)
            overhead_level = sample_radar_echo(rgba, w, h, px, py, radius=1)
            nearby_level = sample_radar_echo(rgba, w, h, px, py, radius=4)
            return (
                len(past),
                latest_ts,
                True,
                overhead_level > 0,
                nearby_level > 0,
                overhead_level,
            )
        except Exception as exc:
            logger.debug("RainViewer fetch gagal: %s", exc)
            return 0, None, self._coverage_available, None, None, 0

    async def _fetch_bmkg_nowcast(self) -> Optional[BmkgNowcastAlert]:
        if self._session is None:
            return None
        province = (self._bmkg_province or "").strip().lower()
        kecamatan = (self._bmkg_kecamatan or "").strip().lower()
        lat = self.bot.config.weather_lat
        lon = self.bot.config.weather_lon
        if not province and not kecamatan:
            return None
        try:
            async with self._session.get(BMKG_NOWCAST_RSS_URL) as resp:
                resp.raise_for_status()
                rss_raw = await self._read_bounded(resp, MAX_XML_BYTES)
            if b"<!DOCTYPE" in rss_raw[:2048].upper() or b"<!ENTITY" in rss_raw[:2048].upper():
                raise ValueError("RSS nowcast mengandung DTD berbahaya")
            root = ET.fromstring(rss_raw)
            now_utc = datetime.now(timezone.utc)
            candidates: List[Tuple[str, str, str]] = []
            for item in root.findall("./channel/item"):
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                desc = (item.findtext("description") or "").strip()
                hay = f"{title} {desc}".lower()
                if province and province in hay:
                    candidates.append((title, link, desc))
                elif not province and kecamatan and kecamatan in hay:
                    candidates.append((title, link, desc))

            for title, link, desc in candidates[:3]:
                if not link.startswith("https://www.bmkg.go.id/alerts/nowcast/") or not link.endswith(".xml"):
                    continue
                async with self._session.get(link) as cap_resp:
                    cap_resp.raise_for_status()
                    cap_raw = await self._read_bounded(cap_resp, MAX_XML_BYTES)
                if b"<!DOCTYPE" in cap_raw[:2048].upper() or b"<!ENTITY" in cap_raw[:2048].upper():
                    continue
                cap_root = ET.fromstring(cap_raw)
                msg_type = ""
                status = ""
                info_el = None
                for child in cap_root:
                    cname = _strip_xml_ns(child.tag)
                    if cname == "msgType" and child.text:
                        msg_type = child.text.strip().lower()
                    elif cname == "status" and child.text:
                        status = child.text.strip().lower()
                    elif cname == "info" and info_el is None:
                        info_el = child
                if status and status != "actual":
                    continue
                if msg_type == "cancel" or info_el is None:
                    continue

                event = ""
                headline = title
                info_desc = desc
                effective_dt: Optional[datetime] = None
                expires_dt: Optional[datetime] = None
                polygons: List[List[Tuple[float, float]]] = []
                for field in info_el:
                    fname = _strip_xml_ns(field.tag)
                    if fname == "event" and field.text:
                        event = field.text.strip()
                    elif fname == "headline" and field.text:
                        headline = field.text.strip()
                    elif fname == "description" and field.text:
                        info_desc = field.text.strip()
                    elif fname == "effective" and field.text:
                        effective_dt = _parse_iso_dt(field.text)
                    elif fname == "expires" and field.text:
                        expires_dt = _parse_iso_dt(field.text)
                    elif fname == "area":
                        for area_child in field:
                            if _strip_xml_ns(area_child.tag) == "polygon" and area_child.text:
                                poly = parse_cap_polygon(area_child.text)
                                if poly:
                                    polygons.append(poly)

                if expires_dt is not None and now_utc > expires_dt:
                    continue
                if effective_dt is not None and now_utc < effective_dt:
                    continue

                matched = False
                if polygons:
                    matched = any(point_in_polygon(lat, lon, poly) for poly in polygons)
                if not matched and kecamatan and re.search(rf"\b{re.escape(kecamatan)}\b", info_desc.lower()):
                    matched = True
                if not matched:
                    continue

                ev_text = f"{event} {headline}".lower()
                if "hujan" not in ev_text and "petir" not in ev_text and "badai" not in ev_text:
                    continue
                has_thunder = ("petir" in ev_text) or ("badai" in ev_text) or ("lebat" in ev_text)
                return BmkgNowcastAlert(
                    headline=headline,
                    event=event or headline,
                    expires_ts=int(expires_dt.timestamp()) if expires_dt is not None else None,
                    url=link,
                    has_thunder=has_thunder,
                )
            return None
        except Exception as exc:
            logger.debug("BMKG nowcast fetch gagal: %s", exc)
            return None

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

            # Ambil peluang hujan slot jam berjalan (hourly[0]); contoh slot 13:00 = rentang 13:00-14:00
            next_prob = hourly[0].rain_prob if hourly else 0

            bmkg_loc, bmkg_points = await self._fetch_bmkg()
            bmkg_nowcast = await self._fetch_bmkg_nowcast()
            radar_frames, radar_ts, rv_cov, rv_overhead, rv_nearby, rv_intensity = await self._fetch_rainviewer()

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
                city_label=self.bot.config.weather_label,
                radar_coverage_available=rv_cov,
                radar_overhead=rv_overhead,
                radar_nearby=rv_nearby,
                radar_intensity=rv_intensity,
                bmkg_nowcast=bmkg_nowcast,
            )
            radar_log = (
                "no_coverage"
                if rv_cov is False
                else ("unknown" if rv_overhead is None else ("overhead" if rv_overhead else ("nearby" if rv_nearby else "clear")))
            )
            logger.info(
                "Cuaca diperbarui: %.1f°C | hujan=%d%% | precip=%.2fmm | bmkg=%s | nowcast=%s | radar=%s",
                self.snapshot.temp_c,
                self.snapshot.next_rain_prob,
                self.snapshot.precip_mm,
                "ok" if bmkg_points else "none",
                "active" if bmkg_nowcast is not None else "none",
                radar_log,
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
            description=f"**{cond_text}** (Model Open-Meteo + BMKG; `%` bukan radar real-time)",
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
            name="Peluang Hujan (Jam Ini, Open-Meteo)",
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
        if snap.radar_coverage_available is False:
            rv_status = "Coverage RainViewer tidak tersedia di area ini saat ini"
        elif snap.radar_overhead is True:
            lvl = {1: "ringan", 2: "sedang", 3: "lebat"}.get(snap.radar_intensity, "aktif")
            rv_status = f"Echo awan hujan terdeteksi di lokasi ({lvl})"
        elif snap.radar_nearby is True:
            rv_status = "Echo awan hujan terdeteksi di dekat lokasi (~5 km)"
        elif snap.radar_overhead is False:
            rv_status = "Tidak ada echo awan hujan di lokasi"
        else:
            rv_status = "Status piksel radar belum tersedia"
        if snap.radar_frames > 0:
            rv_status += f" ({snap.radar_frames} frame tersedia)"

        if snap.bmkg_nowcast is not None:
            exp_text = f" s/d <t:{snap.bmkg_nowcast.expires_ts}:t>" if snap.bmkg_nowcast.expires_ts else ""
            nc_status = f"⚠️ **Aktif:** [{snap.bmkg_nowcast.event}]({snap.bmkg_nowcast.url}){exp_text}"
        else:
            nc_status = "Tidak ada peringatan dini hujan aktif untuk lokasi ini"

        embed.add_field(
            name="Nowcasting BMKG",
            value=nc_status,
            inline=False,
        )
        embed.add_field(
            name="Radar Awan Hujan",
            value=(
                f"{rv_status}\n"
                f"[Buka RainViewer Radar]({rv_url}) | [Buka Windy Rain]({windy_url})\n"
                "Data radar oleh [RainViewer](https://www.rainviewer.com/)"
            ),
            inline=False,
        )
        embed.set_footer(text=f"Nickname cuaca otomatis: {snap.format_nickname()}")
        await ctx.send(embed=embed)


async def setup(bot: DiskotBot) -> None:
    await bot.add_cog(WeatherCog(bot))
