from __future__ import annotations

import asyncio
from dataclasses import dataclass
import datetime
import email.utils
import hashlib
import html
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
from typing import TYPE_CHECKING, Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import xml.etree.ElementTree as ET
try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None  # type: ignore[assignment]

import aiohttp
import discord
from discord.ext import commands, tasks

if TYPE_CHECKING:
    from bot import DiskotBot

logger = logging.getLogger("diskot.news")

USER_AGENT = "diskot-bot/2.0 (+https://github.com/diskot-bot; news-rss-monitor)"
HTTP_TIMEOUT_SECONDS = 15
MAX_FEED_BYTES = 5 * 1024 * 1024
MAX_CONCURRENT_FEEDS = 3

MATCH_WINDOW_SECONDS = 48 * 3600
SEEN_MAX_ITEMS = 5000
SEEN_MAX_AGE_SECONDS = 14 * 86400
PENDING_MAX_ITEMS = 500
POSTED_MAX_ITEMS = 500
POSTED_MAX_AGE_SECONDS = 14 * 86400
MAX_POSTS_PER_POLL = 2
MIN_IMPACT_SCORE = 5
SINGLE_SOURCE_MIN_SCORE = 8

MAX_EMBED_TITLE = 256
MAX_EMBED_DESC = 400
MAX_FIELD_VALUE = 1024
MAX_ACTIVITY_LEN = 128

NEWS_ACTIVITY_PREFIX = "📰 "
CLOCK_ACTIVITY_PREFIX = "🕒 "

_TZ_OFFSETS: Dict[str, int] = {
    "Asia/Jakarta": 7,
    "Asia/Makassar": 8,
    "Asia/Jayapura": 9,
}
_TZ_LABELS: Dict[str, str] = {
    "Asia/Jakarta": "WIB",
    "Asia/Makassar": "WITA",
    "Asia/Jayapura": "WIT",
}


def format_clock_activity(tz_name: str = "Asia/Jakarta", now_ts: Optional[float] = None) -> str:
    name = (tz_name or "").strip() or "Asia/Jakarta"
    tz: datetime.tzinfo
    try:
        if ZoneInfo is None:
            raise LookupError("zoneinfo unavailable")
        tz = ZoneInfo(name)
    except Exception:
        tz = datetime.timezone(datetime.timedelta(hours=_TZ_OFFSETS.get(name, 0)))
    base_dt = (
        datetime.datetime.now(tz=datetime.timezone.utc)
        if now_ts is None
        else datetime.datetime.fromtimestamp(now_ts, tz=datetime.timezone.utc)
    )
    local_dt = base_dt.astimezone(tz)
    label = _TZ_LABELS.get(name) or local_dt.tzname() or "UTC"
    return f"{CLOCK_ACTIVITY_PREFIX}{local_dt:%H:%M} {label}"


@dataclass(frozen=True)
class FeedSource:
    publisher: str
    url: str
    category: str


# Campuran berita utama nasional lintas 5 penerbit (seluruh 11 URL diuji live HTTP 200 XML valid).
FEEDS: Tuple[FeedSource, ...] = (
    FeedSource("ANTARA", "https://www.antaranews.com/rss/top-news.xml", "top-news"),
    FeedSource("ANTARA", "https://www.antaranews.com/rss/terkini.xml", "terkini"),
    FeedSource("CNN Indonesia", "https://www.cnnindonesia.com/nasional/rss", "nasional"),
    FeedSource("CNN Indonesia", "https://www.cnnindonesia.com/internasional/rss", "internasional"),
    FeedSource("CNN Indonesia", "https://www.cnnindonesia.com/teknologi/rss", "teknologi"),
    FeedSource("CNN Indonesia", "https://www.cnnindonesia.com/ekonomi/rss", "ekonomi"),
    FeedSource("Detik", "https://news.detik.com/berita/rss", "berita"),
    FeedSource("Detik", "https://inet.detik.com/rss", "inet"),
    FeedSource("CNBC Indonesia", "https://www.cnbcindonesia.com/news/rss", "news"),
    FeedSource("CNBC Indonesia", "https://www.cnbcindonesia.com/tech/rss", "tech"),
    FeedSource("Kontan", "https://nasional.kontan.co.id/rss", "nasional"),
)

_TRACKING_PARAMS: FrozenSet[str] = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "utm_id",
        "fbclid",
        "gclid",
        "dclid",
        "mc_cid",
        "mc_eid",
        "ocid",
        "icid",
        "cmpid",
        "ref",
        "source",
        "from",
        "single",
        "page",
    }
)

_DANGEROUS_XML_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>", re.IGNORECASE | re.DOTALL)
_BLOCK_BREAK_RE = re.compile(r"(?:<br\s*/?>|</p>|</div>|</li>)", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_DESC_IMG_RE = re.compile(r"<img\b[^>]*\bsrc=[\"']([^\"']+)[\"']", re.IGNORECASE)
_IMAGE_EXT_RE = re.compile(r"\.(?:jpe?g|png|webp|gif)(?:$|\?)", re.IGNORECASE)
_DETIK_CDN_HOSTS: FrozenSet[str] = frozenset({"akcdn.detik.net.id", "awsimages.detik.net.id"})
_WHITESPACE_RE = re.compile(r"\s+")

_PUBLISHER_SUFFIX_RE = re.compile(
    r"\s*(?:[-–—|]\s*(?:ANTARA\s*News|ANTARA|CNN\s*Indonesia|CNBC\s*Indonesia|KONTAN\.CO\.ID|Kontan\.co\.id|Kontan|Kompas\.com|detik(?:News|Inet|Finance|Hot|Sport|com)|Detikcom|Bisnis\.com))\s*$",
    re.IGNORECASE,
)
_VIDEO_PREFIX_RE = re.compile(r"^\s*(?:\[?\s*VIDEO\s*\]?\s*[:\-–—]?)\s*", re.IGNORECASE)
_DATELINE_RE = re.compile(
    r"^\s*(?:KONTAN\.CO\.ID\s*[-–—]\s*[A-Z.\s]+(?:[-–—.]\s*)?|[A-Z][A-Za-z.\s]{1,24},\s*(?:CNBC\s*Indonesia|CNN\s*Indonesia|ANTARA)\s*[-–—]\s*|[A-Z][A-Za-z.\s]{1,24}\s*(?:[-–—]\s*detik\w*|\(ANTARA\))\s*[-–—:]?\s*|Foto:\s*[^\n]{1,60}\s*[-–—]\s*)",
    re.IGNORECASE,
)
_BOILERPLATE_TAIL_RE = re.compile(
    r"\s*(?:Baca\s+juga|Simak\s+juga|Lihat\s+juga|Selengkapnya)\s*:.*$",
    re.IGNORECASE,
)

# Pengecualian berita ringan/rutin/kriminal lokal/gosip/clickbait & jargon pasar modal sempit.
_EXCLUDE_PATTERNS: Tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\bsinopsis\b",
        r"\bfilm\b",
        r"\bbioskop\b",
        r"\bkonser\b",
        r"\btiket\s+(?:konser|tambahan)\b",
        r"\bbts\b",
        r"\bk-?pop\b",
        r"\bdrakor\b",
        r"\bdrama\s+korea\b",
        r"\bseleb(?:riti)?\b",
        r"\bartis\b",
        r"\bgosip\b",
        r"\bucapan\s+(?:tahun\s+baru|natal|lebaran|idul|selamat)\b",
        r"\bkata\s+motivasi\b",
        r"\bselamat\s+hari\s+(?:raya|natal|tahun\s+baru)\b",
        r"\bpesan\s+natal\b",
        r"\bsejarah\s+tradisi\b",
        r"\bmengapa\s+perayaan\b",
        r"\bzodiak\b",
        r"\bhoroskop\b",
        r"\bramalan\b",
        r"\bresep\b",
        r"\bkuliner\b",
        r"\bwisata(?:wan)?\b",
        r"\bliburan\b",
        r"\bstaycation\b",
        r"\bhotel[- ]pesawat\b",
        r"\bcfd\b",
        r"\bberolahraga\b",
        r"\bliga\s+\w+\b",
        r"\bbulutangkis\b",
        r"\bmotogp\b",
        r"\bformula\s*1\b",
        r"\bharta\s+(?:kekayaan|pengusaha)\b",
        r"\borang\s+terkaya\b",
        r"\bkisah\s+mendiang\b",
        r"\bsulap\s+rp\b",
        r"\brahim\s+ibu\b",
        r"\barkeolog\b",
        r"\byesus\b",
        r"\bciri-ciri\s+orang\b",
        r"\bperjuangan\s+berburu\b",
        r"\bekonomi\s+sepekan\b",
        r"\bhukum\s+sepekan\b",
        r"\bkok\s+bisa\?",
        r"\bini\s+(?:daftarnya|spesifikasinya)\b",
        r"\bhadir\s+dengan\s+baterai\b",
        r"\bpamer\s+sensor\s+kamera\b",
        r"\b\d+\s+(?:mobil\s+listrik\s+terlaris|instansi\s+dengan\s+pendaftar|kesalahan|komponen|faktor|cara|tips|ucapan|kata\s+motivasi|alasan)\b",
        r"\braja\s+jalanan\b",
        r"\bbukan\s+jaecoo\b",
        r"\bpenjualan\s+toyota\b",
        r"\bdi\s+sesi\s+(?:i|ii|1|2)\b",
        r"\bborong\s+\d+\s+saham\b",
        r"\b(?:cara|kiat|tips|panduan)\s+(?:daftar|cek|melaporkan|pindah|mengatasi|menjaga|hemat|berkendara|menghadapi|merawat|memilih)\b",
        r"\bcek\s+sertifikat\s+tanah\b",
        r"\broadtrip\b",
        r"\bsaldo\s+minimum\b",
        r"\bkapan\s+bank\s+buka\b",
        r"\bjadwal\s+(?:buka|libur\s+bursa|lengkap\s+rapat|mrt|krl)\b",
        r"\bdiskon\s+(?:hingga|\d+%|gila|jimny|xl-?7)\b",
        r"\bobral\s+diskon\b",
        r"\bfull\s+day\s+sale\b",
        r"\bpromo\b",
        r"\bflash\s+sale\b",
        r"\bpinjol\s+otomatis\s+hangus\b",
        r"\bcek\s+dulu\s+faktanya\b",
        r"\bgrabfood\b",
        r"\bpesan\s+kopi\b",
        r"\bbig\s+bang\s+festival\b",
        r"\bpowerbank\b",
        r"\bgerai\b",
        r"\bdiler\b",
        r"\bdaftar\s+(?:lengkap\s+)?um[kp]\b",
        r"\b(?:prakiraan|prediksi)\s+cuaca\b",
        r"\bhujan\s+(?:ringan|sedang|lebat|deras)\b",
        r"\banomali\s+iklim\s+geser\b",
        r"\barus\s+(?:balik|mudik)\b",
        r"\bone\s+way\b",
        r"\bcontraflow\b",
        r"\bganjil\s+genap\b",
        r"\bmacet\b",
        r"\bkemacetan\b",
        r"\bkendaraan\s+(?:masuk\s+tol|tinggalkan)\b",
        r"\bvia\s+tol\s+mbz\b",
        r"\bserambi\s+mypertamina\b",
        r"\bperiksa\s+keandalan\s+fasilitas\b",
        r"\b(?:polres|pencurian|perampokan|kdrt|penganiayaan|pelecehan|narkoba|penipuan\s+tiket|calo|remisi\s+natal|pembunuhan\s+di\s+rumah|sebelum\s+tewas\s+di\s+rumah)\b",
        r"\b(?:private\s+placement|rights\s+issue|buyback|dividen|yield\s+sbn|lelang\s+sun|sukuk|obligasi|prospek\s+pasar|laporan\s+keuangan|margin\s+sawit|risiko\s+korporasi|rekomendasi\s+saham|intip\s+rekomendasi|saham\s+pilihan|cermati\s+saham|cermati\s+emiten|top\s+gainers|top\s+losers|window\s+dressing|cek\s+proyeksinya|proyeksi\s+bitcoin|harga\s+emas|per\s+terendah|miras)\b",
        r"\b(?:ihsg|rupiah)\s+(?:dibuka|ditutup|sesi\s+[12]|bergerak\s+(?:terbatas|stagnan)|melemah\s+0[.,]\d+|menguat\s+0[.,]\d+)\b",
        r"\bstagnan\s+di\s+rp\b",
        r"\bbagi\s+kado\b",
        r"\bsurvei\s+lsi:.*pemkot\b",
        r"\bserangan\s+siber\s+saat\s+nataru\b",
        r"\bpangkas\s+limit\s+transaksi\s+selama\s+nataru\b",
        r"\bbatasi\s+transaksi\s+di\s+libur\s+nataru\b",
        r"\b(?:impor\s+migas|defisit\s+us\$|sentimen\s+suku\s+bunga|free\s+float|private\s+equity|perbankan\s+syariah|penjualan\s+motor)\b",
    )
)

# Kata darurat/ekstrem yang dapat menimpa pengecualian rutin (pasar/makro).
_SEVERE_OVERRIDE_RE = re.compile(
    r"\b(?:anjlok|terjun\s+bebas|trading\s+halt|suspensi|krisis|resesi|devaluasi|gagal\s+bayar|default|bank\s+run|kolaps|standalone\s+market|turun\s+kasta|rekor\s+(?:tertinggi|terendah|baru)|menembus\s+rekor|crash|darurat\s+ekonomi|mundur\s+serentak)\b",
    re.IGNORECASE,
)

# Skor topik "Berita Utama Nasional" — seimbang antara kebijakan publik, politik/hukum besar,
# bencana besar nasional, isu global ramai, teknologi populer, olahraga besar, dan guncangan ekonomi rakyat.
_TIER1_TOPICS: Tuple[Tuple[str, int, re.Pattern[str]], ...] = (
    ("major_disaster", 6, re.compile(r"\b(?:tsunami|megathrust|erupsi|gunung\s+meletus|banjir\s+bandang|banjir\s+besar|tanggap\s+darurat|tutup\s+bandara|evakuasi\s+warga|wabah|pandemi|klb|virus\s+baru|gempa\s+(?:bumi\s+)?(?:m\s?[5-9]|magnitudo\s?[5-9]|besar|dahsyat|rusak|merusak|korban|tsunami))\b", re.IGNORECASE)),
    ("public_policy", 5, re.compile(r"\b(?:subsidi\s+bbm|bbm\s+subsidi|harga\s+bbm|tarif\s+listrik|tarif\s+tol|tarif\s+(?:krl|mrt|lrt)|ppn|pajak\s+baru|bansos|bsu|ump\s+20\d\d|gaji\s+pns|thr|bpjs|iuran\s+jkn|libur\s+nasional|cuti\s+bersama|kurikulum|snbt|utbk|kuota\s+haji|makan\s+bergizi|harga\s+beras|sembako|beras\s+sphp|kelangkaan)\b", re.IGNORECASE)),
    ("national_politics_law", 5, re.compile(r"\b(?:putusan\s+mk|mahkamah\s+konstitusi|reshuffle|sidang\s+kabinet|rapat\s+kabinet|undang-undang|ruu|perpres|pemilu|pilkada|kpu|kpk|ott\b|kejagung|tersangka\s+korupsi|korupsi|goreng\s+saham|vonis|impeachment|makzul|demonstrasi\s+besar|kerusuhan|teroris|ledakan\s+besar|buronan)\b", re.IGNORECASE)),
    ("global_major", 5, re.compile(r"\b(?:siaga\s+1|evakuasi\s+wni|kbri|serangan\s+(?:as|amerika|israel|iran|rusia|ukraina|china|tiongkok|kuba)|perang\s+(?:dunia|dagang|terbuka|iran|israel|rusia|ukraina)|gencatan\s+senjata|invasi|rudal|nuklir|embargo|selat\s+hormuz|laut\s+china\s+selatan|trump|putin|xi\s+jinping|netanyahu|nato|krisis\s+energi|krisis\s+pangan|resesi\s+global)\b", re.IGNORECASE)),
    ("tech_outage_big", 5, re.compile(r"\b(?:(?:whatsapp|instagram|youtube|tiktok|google|facebook|twitter|openai|chatgpt|apple|iphone|android|microsoft|cloudflare|psn|qris|bca|bri|bni|mandiri|komdigi|bpjs)\s+(?:down|tumbang|error|gangguan|bocor|diblokir|blokir|retas|diretas)|kebocoran\s+data|bocor\s+data|serangan\s+siber|ransomware|diblokir\s+komdigi|komdigi\s+blokir|gpu|nvidia|semikonduktor|ekspor\s+chip|pusat\s+data|data\s+center|kecerdasan\s+buatan|artificial\s+intelligence|starlink|satelit)\b|(?<!blue\s)\bchip\b", re.IGNORECASE)),
    ("economy_public_shock", 5, re.compile(r"\b(?:resesi|krisis\s+ekonomi|phk\s+massal|gagal\s+bayar|bank\s+run|trading\s+halt|suspensi|msci|danantara|ikn|hilirisasi|inflasi\s+(?:melonjak|rekor|tinggi)|ihsg\s+(?:anjlok|terjun|rekor|crash)|rupiah\s+(?:jebol|tembus|rekor|anjlok|terpuruk))\b", re.IGNORECASE)),
    ("major_sports", 5, re.compile(r"\b(?:timnas\s+(?:indonesia|garuda).*(?:lolos|juara|final|menang|kalah|tersingkir|dipecat|pelatih\s+baru|piala\s+dunia|piala\s+asia|piala\s+aff)|piala\s+dunia\s+20\d\d|olimpiade)\b", re.IGNORECASE)),
)

# Perbaiki case-sensitivity agar akronim pendek tidak cocok dengan kata biasa huruf kecil.
_BI_CASE_SENSITIVE_RE = re.compile(r"\bBI\b")
_CENTRAL_BANK_CI_RE = re.compile(r"\b(?:bank\s+indonesia|bi[- ]?rate|the\s+fed|fomc|suku\s+bunga\s+acuan)\b", re.IGNORECASE)

_TIER2_TOPICS: Tuple[Tuple[str, int, re.Pattern[str]], ...] = (
    ("central_bank", 3, _CENTRAL_BANK_CI_RE),
    ("national_policy", 3, re.compile(r"\b(?:deregulasi|reformasi|kebijakan\s+nasional|kebijakan\s+publik|strategis\s+nasional|psn|program\s+pemerintah|swasembada|impor\s+pangan|impor\s+beras)\b", re.IGNORECASE)),
    ("strategic_proj", 3, re.compile(r"\b(?:smelter|nikel|bauksit|tembaga|mineral\s+kritis|rare\s+earth|tanggul\s+laut|kereta\s+cepat|whoosh|transmisi\s+listrik|b40|b50|biodiesel|mobil\s+listrik|pltn|plts|plta|net\s+zero)\b", re.IGNORECASE)),
    ("tech_digital", 2, re.compile(r"\b(?:keamanan\s+siber|siaga\s+siber|kedaulatan\s+data|ekonomi\s+digital|5g|broadband|kabel\s+laut|openai|chatgpt|gemini|claude|spacex)\b", re.IGNORECASE)),
    ("geopolitics", 2, re.compile(r"\b(?:geopolitik|amerika\s+serikat|china|tiongkok|uni\s+eropa|brics|asean|pbb|imf|bank\s+dunia|tarif\s+impor|tarif\s+dagang|kuba|venezuela|iran|israel|rusia|ukraina|gaza|taiwan|korea\s+utara)\b", re.IGNORECASE)),
    ("labor_social_macro", 3, re.compile(r"\b(?:phk|dana\s+pensiun|subsidi\s+energi|harga\s+minyak|apbn|pajak|cukai|ekspor|impor|investasi\s+asing|fdi|bumn|ojk|bei)\b", re.IGNORECASE)),
)

_NATIONAL_SHORT_CS_RE = re.compile(r"\b(?:UU|PP|MK|DPR|MPR|KPK|KPU|OJK|BEI)\b")
_AI_CS_RE = re.compile(r"\bAI\b")
_ENERGY_SHORT_CS_RE = re.compile(r"\b(?:EV|EBT|LNG|LPG|BBM|THR|UMP|PPN|PNS|ASN)\b")
_POLICY_LEADER_RE = re.compile(r"\b(?:prabowo|presiden|wapres|menkeu|menko|airlangga|gibran|kapolri|jaksa\s+agung|bahlil|zulhas)\b", re.IGNORECASE)
_RATE_ACTION_RE = re.compile(r"\b(?:tahan|pertahankan|ditahan|pangkas|memangkas|dipangkas|turunkan|menurunkan|naikkan|menaikkan|kerek|mengerek|putuskan|memutuskan|tetapkan|menetapkan)\b", re.IGNORECASE)
_DANANTARA_RE = re.compile(r"\bdanantara\b", re.IGNORECASE)
_HILIRISASI_RE = re.compile(r"\bhilirisasi\b", re.IGNORECASE)
_FX_BREAKOUT_RE = re.compile(r"\b(?:tembus|jebol|rekor|terpuruk|melemah\s+tajam|menguat\s+tajam|sentuh\s+rp)\b", re.IGNORECASE)

_SEVERITY_BONUS_RE = re.compile(
    r"\b(?:anjlok|terjun|rekor|krisis|resesi|geger|darurat|siaga\s+1|tewas|korban|terancam|disetop|dihentikan|dicabut|dibatasi|pangkas|dipangkas|mundur\s+serentak|kolaps|gagal\s+bayar|phk|melejit|melesat|tertekan|bocor|diblokir|retas|buronan|resmi\s+berlaku|naik\s+harga|turun\s+harga)\b",
    re.IGNORECASE,
)
_HUGE_SCALE_RE = re.compile(
    r"(?:rp\.?\s?\d[\d.,]*\s*(?:t|triliun)\b|us\$\s?\d[\d.,]*\s*(?:miliar|b|billion|juta)\b|usd\s?\d[\d.,]*\s*(?:miliar|b|billion)\b|\b\d[\d.,]*\s*(?:gw|mw)\b)",
    re.IGNORECASE,
)
_MEDIUM_SCALE_RE = re.compile(r"rp\.?\s?\d[\d.,]*\s*miliar\b", re.IGNORECASE)
_FLUFF_PENALTY_RE = re.compile(r"\b(?:kilas\s+balik|cerita\s+sedih|nataru|libur\s+natal|malam\s+tahun\s+baru)\b", re.IGNORECASE)

# Stopword Bahasa Indonesia & kata umum yang tidak boleh menjadi dasar pencocokan lintas media.
_STOPWORDS: FrozenSet[str] = frozenset(
    {
        "yang", "dan", "di", "ke", "dari", "untuk", "pada", "dengan", "ini", "itu", "atau",
        "akan", "bisa", "dapat", "jadi", "ada", "tidak", "tak", "juga", "sudah", "telah",
        "lagi", "masih", "belum", "agar", "hingga", "sampai", "dalam", "saat", "ketika",
        "usai", "setelah", "sebelum", "soal", "tentang", "atas", "oleh", "karena", "sebab",
        "bila", "jika", "kalau", "meski", "namun", "tapi", "tetapi", "hanya", "cuma", "pun",
        "lebih", "paling", "sangat", "kian", "makin", "bakal", "mulai", "terus", "sempat",
        "lalu", "sejak", "selama", "sekitar", "antara", "terhadap", "bagaimana", "mengapa",
        "kenapa", "siapa", "kapan", "dimana", "apa", "cek", "simak", "intip", "begini",
        "ternyata", "yuk", "fakta", "faktanya", "lengkap", "rincian", "terbaru", "versi",
        "sejumlah", "beberapa", "semua", "seluruh", "para", "orang", "warga", "pihak", "kali",
        "hari", "pekan", "minggu", "bulan", "tahun", "semester", "kuartal", "januari", "februari",
        "maret", "april", "mei", "juni", "juli", "agustus", "september", "oktober", "november",
        "desember", "senin", "selasa", "rabu", "kamis", "jumat", "sabtu", "jelang", "awal",
        "akhir", "tengah", "depan", "2024", "2025", "2026", "2027", "2028", "2029", "2030",
        "persen", "ribu", "juta", "miliar", "triliun", "rp", "usd", "us", "per", "nilai",
        "level", "angka", "data", "isu", "buka", "suara", "ungkap", "sebut", "kata", "bilang",
        "beri", "buat", "demi", "melalui", "lewat", "terkait", "bikin", "cara",
        "jawaban", "respons", "alasan", "alasannya", "dampak", "efek", "nasib", "kondisi",
        "langkah", "strategi", "jurus", "upaya", "rencana", "catatan", "peluang", "tantangan",
        "prospek", "potensi", "sektor", "bidang", "jenis", "bagian", "lain", "lainnya",
        "resmi", "langsung", "cepat", "besar", "kecil", "tinggi", "rendah", "baru", "lama",
        "naik", "turun", "tumbuh", "ri", "indonesia", "nasional", "negara", "pemerintah",
        "jakarta", "cnbc", "kontan", "kompas", "detik", "bisnis", "video", "foto",
    }
)

# Kata luas yang boleh tetap dihitung pada overlap total tetapi TIDAK dianggap distinctive sendirian.
_BROAD_TOKENS: FrozenSet[str] = frozenset(
    {
        "ekonomi", "bisnis", "pasar", "saham", "bursa", "bank", "uang", "keuangan", "modal",
        "investasi", "investor", "industri", "energi", "listrik", "proyek", "program",
        "kebijakan", "aturan", "regulasi", "global", "dunia", "prabowo", "presiden", "wapres",
        "menteri", "menkeu", "gubernur", "bos", "kepala", "pemda", "emiten",
        "perusahaan", "korporasi", "kinerja", "harga", "target", "siap", "dorong", "genjot",
        "jaga", "pacu", "lanjut", "capai", "catat", "gelar", "masuk", "keluar", "bangun",
        "kerja", "tengah", "masyarakat", "publik", "rakyat", "daerah", "kota", "wilayah",
    }
)

# Kanonisasi frasa multi-kata sebelum tokenisasi agar variasi penulisan lintas media cocok.
_PHRASE_CANON: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bbank\s+indonesia\b", re.IGNORECASE), " bi "),
    (re.compile(r"\bbi[- ]?rate\b", re.IGNORECASE), " birate "),
    (re.compile(r"\bsuku\s+bunga(?:\s+acuan)?\b", re.IGNORECASE), " birate "),
    (re.compile(r"\bthe\s+fed\b", re.IGNORECASE), " fed "),
    (re.compile(r"\bmahkamah\s+konstitusi\b", re.IGNORECASE), " mk "),
    (re.compile(r"\bproyek\s+strategis\s+nasional\b", re.IGNORECASE), " psn "),
    (re.compile(r"\benergi\s+baru(?:\s+dan)?\s+terbarukan\b", re.IGNORECASE), " ebt "),
    (re.compile(r"\benergi\s+bersih\b", re.IGNORECASE), " energibersih "),
    (re.compile(r"\bkendaraan\s+listrik\b|\bmobil\s+listrik\b", re.IGNORECASE), " ev "),
    (re.compile(r"\bdata\s+center\b|\bpusat\s+data\b", re.IGNORECASE), " datacenter "),
    (re.compile(r"\bkecerdasan\s+buatan\b|\bartificial\s+intelligence\b", re.IGNORECASE), " ai "),
    (re.compile(r"\b(?:serangan|keamanan|siaga)\s+siber\b", re.IGNORECASE), " siber "),
    (re.compile(r"\bbbm\s+(?:ber)?subsidi\b|\bsubsidi\s+bbm\b", re.IGNORECASE), " bbmsubsidi "),
    (re.compile(r"\bibu\s+kota\s+nusantara\b", re.IGNORECASE), " ikn "),
    (re.compile(r"\bbadan\s+usaha\s+milik\s+negara\b", re.IGNORECASE), " bumn "),
    (re.compile(r"\bbursa\s+efek\s+indonesia\b|\bbursa\s+ri\b|\bbursa\s+saham\s+ri\b", re.IGNORECASE), " bei "),
    (re.compile(r"\botoritas\s+jasa\s+keuangan\b", re.IGNORECASE), " ojk "),
    (re.compile(r"\bsurat\s+berharga\s+negara\b", re.IGNORECASE), " sbn "),
    (re.compile(r"\bstandalone\s+market\b", re.IGNORECASE), " standalone "),
    (re.compile(r"\btrading\s+halt\b", re.IGNORECASE), " tradinghalt "),
    (re.compile(r"\bamerika\s+serikat\b", re.IGNORECASE), " amerika "),
    (re.compile(r"\buni\s+eropa\b", re.IGNORECASE), " eropa "),
    (re.compile(r"\btanggul\s+laut\b", re.IGNORECASE), " tanggullaut "),
    (re.compile(r"\bpanas\s+bumi\b", re.IGNORECASE), " geothermal "),
    (re.compile(r"\bbatu\s+bara\b", re.IGNORECASE), " batubara "),
    (re.compile(r"\bpanel\s+surya\b", re.IGNORECASE), " plts "),
    (re.compile(r"\bputus(?:an)?\s+mk\b", re.IGNORECASE), " putusan mk "),
    (re.compile(r"\bdewan\s+gubernur\s+bi\b", re.IGNORECASE), " rdg bi "),
)

_TOKEN_SYNONYMS: Dict[str, str] = {
    "perekonomian": "ekonomi",
    "ekonominya": "ekonomi",
    "tiongkok": "china",
    "dolar": "dolar",
    "dollar": "dolar",
    "idr": "rupiah",
    "memangkas": "pangkas",
    "dipangkas": "pangkas",
    "pemangkasan": "pangkas",
    "mengumpulkan": "kumpul",
    "dikumpulkan": "kumpul",
    "kumpulkan": "kumpul",
    "membahas": "bahas",
    "dibahas": "bahas",
    "berdiskusi": "diskusi",
    "menyetop": "henti",
    "disetop": "henti",
    "dihentikan": "henti",
    "menghentikan": "henti",
    "stop": "henti",
    "menahan": "tahan",
    "ditahan": "tahan",
    "pertahankan": "tahan",
    "mempertahankan": "tahan",
    "dipertahankan": "tahan",
    "meresmikan": "resmi",
    "diresmikan": "resmi",
    "resmikan": "resmi",
    "meluncurkan": "luncur",
    "diluncurkan": "luncur",
    "luncurkan": "luncur",
    "beroperasi": "operasi",
    "mengoperasikan": "operasi",
    "menetapkan": "tetap",
    "ditetapkan": "tetap",
    "tetapkan": "tetap",
    "mengumumkan": "umum",
    "diumumkan": "umum",
    "umumkan": "umum",
    "menargetkan": "target",
    "ditargetkan": "target",
    "targetkan": "target",
    "menyiapkan": "siap",
    "disiapkan": "siap",
    "siapkan": "siap",
    "menekan": "tekan",
    "tertekan": "tekan",
    "tekanan": "tekan",
    "mengancam": "ancam",
    "terancam": "ancam",
    "ancaman": "ancam",
    "turunkan": "turun",
    "diturunkan": "turun",
    "penurunan": "turun",
    "melonjak": "lonjak",
    "lonjakan": "lonjak",
    "berlanjut": "lanjut",
    "dilanjutkan": "lanjut",
    "melanjutkan": "lanjut",
    "berlaku": "laku",
    "diberlakukan": "laku",
    "dibatasi": "batas",
    "membatasi": "batas",
    "pembatasan": "batas",
    "batasi": "batas",
    "dicabut": "cabut",
    "mencabut": "cabut",
    "melejit": "lonjak",
    "melesat": "lonjak",
    "anjlok": "anjlok",
    "terjun": "anjlok",
    "terhempas": "anjlok",
    "borong": "beli",
    "memborong": "beli",
    "pembelian": "beli",
    "proyeknya": "proyek",
    "investasinya": "investasi",
    "berinvestasi": "investasi",
    "subsidinya": "subsidi",
    "kebijakannya": "kebijakan",
    "emitennya": "emiten",
    "programnya": "program",
    "progam": "program",
    "hilirisasinya": "hilirisasi",
    "pajaknya": "pajak",
    "tarifnya": "tarif",
}

# Akronim pendek bermakna yang diizinkan walaupun hanya 2 karakter.
_SHORT_KEEP_TOKENS: FrozenSet[str] = frozenset(
    {
        "bi", "mk", "uu", "pp", "ai", "ev", "as", "eu", "un", "fx", "mw", "gw",
    }
)


@dataclass(frozen=True)
class NewsItem:
    key: str
    publisher: str
    feed_url: str
    title: str
    url: str
    snippet: str
    published_ts: float
    has_pub_date: bool
    score: int
    matched_topics: Tuple[str, ...]
    tokens: FrozenSet[str]
    distinctive_tokens: FrozenSet[str]
    is_video: bool
    image_url: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "publisher": self.publisher,
            "feed_url": self.feed_url,
            "title": self.title,
            "url": self.url,
            "snippet": self.snippet,
            "published_ts": self.published_ts,
            "has_pub_date": self.has_pub_date,
            "score": self.score,
            "matched_topics": list(self.matched_topics),
            "tokens": sorted(self.tokens),
            "is_video": self.is_video,
            "image_url": self.image_url,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> Optional[NewsItem]:
        try:
            key = str(data["key"])
            publisher = str(data["publisher"])
            feed_url = str(data.get("feed_url", ""))
            title = str(data["title"])
            url = str(data["url"])
            snippet = str(data.get("snippet", ""))
            published_ts = float(data["published_ts"])
            has_pub_date = bool(data.get("has_pub_date", True))
            score = int(data.get("score", 0))
            matched_topics = tuple(str(t) for t in data.get("matched_topics", ()))
            raw_tokens = data.get("tokens")
            if isinstance(raw_tokens, list):
                tokens = frozenset(str(t) for t in raw_tokens if t)
            else:
                tokens = extract_tokens(title)
            distinctive = frozenset(t for t in tokens if t not in _BROAD_TOKENS)
            is_video = bool(data.get("is_video", False))
            if not key or not publisher or not title or not _is_valid_http_url(url):
                return None
            raw_img = data.get("image_url")
            image_url = _normalize_image_url(str(raw_img)) if raw_img else None
            return cls(
                key=key,
                publisher=publisher,
                feed_url=feed_url,
                title=title,
                url=url,
                snippet=snippet,
                published_ts=published_ts,
                has_pub_date=has_pub_date,
                score=score,
                matched_topics=matched_topics,
                tokens=tokens,
                distinctive_tokens=distinctive,
                is_video=is_video,
                image_url=image_url,
            )
        except Exception:
            return None


@dataclass(frozen=True)
class EventCluster:
    event_key: str
    primary: NewsItem
    sources: Tuple[NewsItem, ...]
    score: int
    published_ts: float
    tokens: FrozenSet[str]


def _is_valid_http_url(url: str) -> bool:
    if not url:
        return False
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    return parts.scheme.lower() in {"http", "https"} and bool(parts.netloc)


def clean_url(url: str) -> str:
    raw = (url or "").strip()
    if not _is_valid_http_url(raw):
        return ""
    parts = urlsplit(raw)
    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS and not k.lower().startswith("gaa_")
    ]
    cleaned_query = urlencode(query_pairs)
    return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path, cleaned_query, ""))


def normalize_url_key(url: str) -> str:
    raw = clean_url(url)
    if not raw:
        return ""
    parts = urlsplit(raw)
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = parts.path.rstrip("/") or "/"
    query_pairs = sorted(parse_qsl(parts.query, keep_blank_values=False))
    return urlunsplit(("https", host, path, urlencode(query_pairs), ""))


def truncate_words(text: str, max_len: int, suffix: str = "…") -> str:
    clean = _WHITESPACE_RE.sub(" ", (text or "").strip())
    if len(clean) <= max_len:
        return clean
    limit = max(1, max_len - len(suffix))
    cut = clean[:limit].rstrip()
    if " " in cut:
        word_cut = cut.rsplit(" ", 1)[0].rstrip(" ,;:-–—")
        if len(word_cut) >= max(12, limit // 2):
            cut = word_cut
    return cut.rstrip(" ,;:-–—") + suffix


def strip_html_to_text(raw: str) -> str:
    if not raw:
        return ""
    # Beberapa feed RSS melakukan double-escape entitas HTML.
    text = html.unescape(raw)
    text = _SCRIPT_STYLE_RE.sub(" ", text)
    text = _BLOCK_BREAK_RE.sub(" ", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    text = _DATELINE_RE.sub("", text).strip()
    text = _BOILERPLATE_TAIL_RE.sub("", text).strip()
    return _WHITESPACE_RE.sub(" ", text).strip()


def clean_headline_for_display(raw: str) -> Tuple[str, bool]:
    text = html.unescape(raw or "")
    text = _HTML_TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    is_video = bool(_VIDEO_PREFIX_RE.match(text))
    text = _PUBLISHER_SUFFIX_RE.sub("", text).strip()
    return text, is_video


def compact_headline_for_activity(headline: str) -> str:
    clean, _ = clean_headline_for_display(headline)
    clean = _VIDEO_PREFIX_RE.sub("", clean).strip()
    clean = clean.replace("•", " ")
    clean = _WHITESPACE_RE.sub(" ", clean).strip()
    # '📰' memakai 2 code unit UTF-16 + spasi = 3 unit; aman untuk batas karakter maupun UTF-16.
    prefix_units = len(NEWS_ACTIVITY_PREFIX.encode("utf-16-le")) // 2
    max_body = max(1, MAX_ACTIVITY_LEN - prefix_units)
    return truncate_words(clean, max_body)


def parse_pub_date(raw: Optional[str], fallback_ts: float) -> Tuple[float, bool]:
    if not raw or not raw.strip():
        return fallback_ts, False
    try:
        dt = email.utils.parsedate_to_datetime(raw.strip())
    except (TypeError, ValueError, IndexError):
        return fallback_ts, False
    if dt is None:
        return fallback_ts, False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc).timestamp(), True


def extract_tokens(title: str) -> FrozenSet[str]:
    clean, _ = clean_headline_for_display(title)
    clean = _VIDEO_PREFIX_RE.sub("", clean)
    # Pertahankan akronim huruf besar 'AS' (Amerika Serikat) sebelum lowercase.
    clean = re.sub(r"\bAS\b", " amerika ", clean)
    for pattern, repl in _PHRASE_CANON:
        clean = pattern.sub(repl, clean)
    clean = clean.lower()
    raw_words = re.findall(r"[a-z0-9]+", clean)
    tokens: Set[str] = set()
    for word in raw_words:
        if word.isdigit():
            continue
        word = _TOKEN_SYNONYMS.get(word, word)
        if word in _STOPWORDS:
            continue
        if len(word) <= 2 and word not in _SHORT_KEEP_TOKENS:
            continue
        if len(word) == 3 and word.startswith("rp"):
            continue
        tokens.add(word)
    return frozenset(tokens)


def is_excluded_headline(title: str) -> bool:
    clean, _ = clean_headline_for_display(title)
    if not clean:
        return True
    has_severe = bool(_SEVERE_OVERRIDE_RE.search(clean))
    for pattern in _EXCLUDE_PATTERNS:
        if pattern.search(clean):
            # Override ekstrem hanya untuk berita pasar/makro (bukan bencana/kecelakaan/hiburan).
            if has_severe and pattern.pattern in {
                r"\b(?:rekomendasi\s+saham|intip\s+rekomendasi|saham\s+pilihan|cermati\s+saham|cermati\s+emiten)\b",
                r"\b(?:ihsg|rupiah)\s+(?:dibuka|ditutup|sesi\s+[12]|bergerak\s+(?:terbatas|stagnan))\b",
                r"\bstagnan\s+di\s+rp\b",
                r"\bwindow\s+dressing\b",
            }:
                continue
            return True
    return False


def score_article(title: str, snippet: str) -> Tuple[int, Tuple[str, ...]]:
    clean_title, is_video = clean_headline_for_display(title)
    title_no_vid = _VIDEO_PREFIX_RE.sub("", clean_title).strip()
    if is_excluded_headline(title_no_vid):
        return 0, ()

    score = 0
    topics: List[str] = []

    for label, weight, pattern in _TIER1_TOPICS:
        if label == "central_bank":
            matched = bool(_CENTRAL_BANK_CI_RE.search(title_no_vid) or _BI_CASE_SENSITIVE_RE.search(title_no_vid))
        else:
            matched = bool(pattern.search(title_no_vid))
        if matched:
            score += weight
            topics.append(label)

    for label, weight, pattern in _TIER2_TOPICS:
        if label == "national_policy":
            matched = bool(pattern.search(title_no_vid) or _NATIONAL_SHORT_CS_RE.search(title_no_vid))
        elif label == "tech_digital":
            matched = bool(pattern.search(title_no_vid) or _AI_CS_RE.search(title_no_vid))
        elif label == "energy_trans":
            matched = bool(pattern.search(title_no_vid) or _ENERGY_SHORT_CS_RE.search(title_no_vid))
        else:
            matched = bool(pattern.search(title_no_vid))
        if matched:
            score += weight
            topics.append(label)

    # Konteks kecil dari snippet RSS (maks +2).
    snippet_hits = 0
    if snippet:
        for label, _weight, pattern in _TIER1_TOPICS + _TIER2_TOPICS[:3]:
            if label in topics:
                continue
            if label == "central_bank":
                hit = bool(_CENTRAL_BANK_CI_RE.search(snippet) or _BI_CASE_SENSITIVE_RE.search(snippet))
            elif label == "national_policy":
                hit = bool(pattern.search(snippet) or _NATIONAL_SHORT_CS_RE.search(snippet))
            elif label == "public_policy":
                hit = bool(pattern.search(snippet) or _ENERGY_SHORT_CS_RE.search(snippet))
            else:
                hit = bool(pattern.search(snippet))
            if hit:
                snippet_hits += 1
                topics.append(f"desc:{label}")
                if snippet_hits >= 2:
                    break
        score += snippet_hits

    # Bonus keparahan / skala besar / pengambil kebijakan hanya jika ada topik inti yang relevan.
    if topics:
        severity_matches = _SEVERITY_BONUS_RE.findall(title_no_vid)
        if severity_matches:
            score += min(4, 2 * len({m.lower() for m in severity_matches}))
        if _HUGE_SCALE_RE.search(title_no_vid):
            score += 2
        elif _MEDIUM_SCALE_RE.search(title_no_vid):
            score += 1
        if _POLICY_LEADER_RE.search(title_no_vid):
            score += 2
        if "central_bank" in topics and _RATE_ACTION_RE.search(title_no_vid):
            score += 2
        if "economy_public_shock" in topics and _DANANTARA_RE.search(title_no_vid):
            score += 1
        if "economy_public_shock" in topics and _HILIRISASI_RE.search(title_no_vid):
            score += 2
        if "economy_public_shock" in topics and _FX_BREAKOUT_RE.search(title_no_vid):
            score += 1

    if _FLUFF_PENALTY_RE.search(title_no_vid):
        score -= 2
    if is_video:
        score -= 1

    return max(0, score), tuple(topics)


def tokens_match(
    tokens_a: FrozenSet[str],
    distinct_a: FrozenSet[str],
    tokens_b: FrozenSet[str],
    distinct_b: FrozenSet[str],
) -> bool:
    if not tokens_a or not tokens_b:
        return False
    shared = tokens_a & tokens_b
    shared_distinct = distinct_a & distinct_b
    n_shared = len(shared)
    n_dist = len(shared_distinct)
    if n_shared < 3 or n_dist < 2:
        return False
    min_len = max(1, min(len(tokens_a), len(tokens_b)))
    union_len = max(1, len(tokens_a | tokens_b))
    overlap = n_shared / min_len
    jaccard = n_shared / union_len

    if n_dist >= 3 and (overlap >= 0.35 or jaccard >= 0.22):
        return True
    if n_dist >= 2 and n_shared >= 4 and (overlap >= 0.45 or jaccard >= 0.28):
        return True
    if n_dist >= 2 and n_shared >= 3 and overlap >= 0.50:
        return True
    return False


def items_match(a: NewsItem, b: NewsItem, window_seconds: float = MATCH_WINDOW_SECONDS) -> bool:
    if abs(a.published_ts - b.published_ts) > window_seconds:
        return False
    return tokens_match(a.tokens, a.distinctive_tokens, b.tokens, b.distinctive_tokens)


def make_event_key(anchor: NewsItem) -> str:
    day_bucket = int(anchor.published_ts // 86400)
    seed = f"{day_bucket}|{' '.join(sorted(anchor.tokens))}"
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]


def _escape_md_label(text: str) -> str:
    return text.replace("[", "(").replace("]", ")")


def _escape_md_url(url: str) -> str:
    return url.replace("(", "%28").replace(")", "%29").replace(" ", "%20")


def _normalize_image_url(raw_url: str) -> Optional[str]:
    url = html.unescape((raw_url or "").strip())
    if not _is_valid_http_url(url):
        return None
    parts = urlsplit(url)
    host = parts.netloc.lower()
    if host in _DETIK_CDN_HOSTS and parts.query:
        q = parse_qsl(parts.query, keep_blank_values=False)
        upgraded: List[Tuple[str, str]] = []
        changed = False
        for k, v in q:
            if k.lower() == "w" and v.isdigit() and int(v) < 720:
                upgraded.append((k, "900"))
                changed = True
            else:
                upgraded.append((k, v))
        if changed:
            return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path, urlencode(upgraded), ""))
    return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path, parts.query, ""))


def _extract_image_url(item: ET.Element, raw_desc: str) -> Optional[str]:
    candidates: List[str] = []
    # Prioritaskan media:content & enclosure yang eksplisit bertipe gambar.
    for child in item:
        local = child.tag.rsplit("}", 1)[-1].lower()
        if local in ("content", "enclosure", "thumbnail"):
            url = (child.attrib.get("url") or "").strip()
            media_type = (child.attrib.get("type") or "").lower()
            medium = (child.attrib.get("medium") or "").lower()
            if url and (medium == "image" or media_type.startswith("image/") or local == "thumbnail" or _IMAGE_EXT_RE.search(url)):
                candidates.append(url)
    if raw_desc:
        unescaped = html.unescape(raw_desc)
        m = _DESC_IMG_RE.search(unescaped)
        if m:
            candidates.append(m.group(1).strip())
    for raw_url in candidates:
        norm = _normalize_image_url(raw_url)
        if norm:
            return norm
    return None


def _xml_child_text(item: ET.Element, tag_names: Sequence[str]) -> str:
    for child in item:
        local = child.tag.rsplit("}", 1)[-1].lower()
        if local in tag_names:
            return (child.text or "").strip()
    return ""


def parse_rss_xml(
    xml_bytes: bytes,
    source: FeedSource,
    *,
    now_ts: Optional[float] = None,
) -> List[NewsItem]:
    if not xml_bytes:
        return []
    head_probe = xml_bytes[:4096].decode("utf-8", errors="ignore")
    if _DANGEROUS_XML_RE.search(head_probe):
        logger.warning("Menolak XML tidak aman (DOCTYPE/ENTITY) dari %s", source.url)
        return []
    root = ET.fromstring(xml_bytes)
    ts_now = time.time() if now_ts is None else now_ts
    items: List[NewsItem] = []

    for elem in root.iter():
        if elem.tag.rsplit("}", 1)[-1].lower() != "item":
            continue
        raw_title = _xml_child_text(elem, ("title",))
        raw_link = _xml_child_text(elem, ("link",))
        raw_guid = _xml_child_text(elem, ("guid",))
        raw_desc = _xml_child_text(elem, ("description",))
        if not raw_desc:
            raw_desc = _xml_child_text(elem, ("encoded",))
        raw_pub = _xml_child_text(elem, ("pubdate", "date"))

        title, is_video = clean_headline_for_display(raw_title)
        if not title:
            continue
        url = clean_url(raw_link)
        if not url and _is_valid_http_url(raw_guid):
            url = clean_url(raw_guid)
        if not url:
            continue

        norm_key = normalize_url_key(url)
        if not norm_key:
            norm_key = normalize_url_key(raw_guid)
        if not norm_key:
            norm_key = hashlib.sha1(f"{source.publisher}|{title.lower()}".encode("utf-8")).hexdigest()

        snippet = truncate_words(strip_html_to_text(raw_desc), MAX_EMBED_DESC)
        image_url = _extract_image_url(elem, raw_desc)
        published_ts, has_pub_date = parse_pub_date(raw_pub, ts_now)
        score, topics = score_article(title, snippet)
        tokens = extract_tokens(title)
        distinctive = frozenset(t for t in tokens if t not in _BROAD_TOKENS)

        items.append(
            NewsItem(
                key=norm_key,
                publisher=source.publisher,
                feed_url=source.url,
                title=title,
                url=url,
                snippet=snippet,
                published_ts=published_ts,
                has_pub_date=has_pub_date,
                score=score,
                matched_topics=topics,
                tokens=tokens,
                distinctive_tokens=distinctive,
                is_video=is_video,
                image_url=image_url,
            )
        )

    return items


def build_news_embed(
    *,
    title: str,
    url: str,
    snippet: str,
    sources: Sequence[Tuple[str, str]],
    published_ts: float,
    score: int,
    image_url: Optional[str] = None,
) -> discord.Embed:
    safe_title = truncate_words(title, MAX_EMBED_TITLE)
    safe_desc = truncate_words(snippet, MAX_EMBED_DESC) if snippet else ""
    if not safe_desc:
        safe_desc = "Klik judul atau tautan sumber di bawah untuk membaca selengkapnya."

    if score >= 12:
        color = discord.Color(0xD9534F)
    elif score >= 9:
        color = discord.Color(0xE67E22)
    else:
        color = discord.Color(0x2E86DE)

    embed = discord.Embed(
        title=safe_title,
        url=url if _is_valid_http_url(url) else None,
        description=safe_desc,
        color=color,
    )

    if image_url and _is_valid_http_url(image_url):
        embed.set_image(url=image_url)

    ordered_pubs: List[str] = []
    lines: List[str] = []
    seen_pub: Set[str] = set()
    for pub, src_url in sources:
        if pub in seen_pub or not _is_valid_http_url(src_url):
            continue
        seen_pub.add(pub)
        ordered_pubs.append(pub)
        lines.append(f"[{_escape_md_label(pub)}]({_escape_md_url(src_url)})")

    sources_value = "\n".join(lines)
    if len(sources_value) > MAX_FIELD_VALUE:
        trimmed: List[str] = []
        used = 0
        for line in lines:
            add_len = len(line) + (1 if trimmed else 0)
            if used + add_len > MAX_FIELD_VALUE:
                break
            trimmed.append(line)
            used += add_len
        sources_value = "\n".join(trimmed)

    pub_names = ", ".join(ordered_pubs)
    if len(seen_pub) >= 2:
        field_name = "Sumber Konfirmasi"
        footer_text = f"Dikonfirmasi {len(seen_pub)} sumber: {pub_names}"
    else:
        field_name = "Sumber"
        footer_text = f"Sumber: {pub_names}" if pub_names else "Sumber tidak diketahui"
    embed.add_field(name=field_name, value=sources_value or "-", inline=False)
    unix_ts = int(published_ts)
    embed.add_field(name="Waktu Terbit", value=f"<t:{unix_ts}:f> (<t:{unix_ts}:R>)", inline=False)
    embed.set_footer(text=truncate_words(footer_text, 2048))
    return embed


def _select_best_per_publisher(items: Sequence[NewsItem]) -> List[NewsItem]:
    best: Dict[str, NewsItem] = {}
    for item in items:
        cur = best.get(item.publisher)
        if cur is None:
            best[item.publisher] = item
            continue
        cur_rank = (not cur.is_video, cur.score, len(cur.snippet), cur.published_ts)
        new_rank = (not item.is_video, item.score, len(item.snippet), item.published_ts)
        if new_rank > cur_rank:
            best[item.publisher] = item
    return sorted(best.values(), key=lambda i: (i.publisher,))


def cluster_candidates(
    candidates: Sequence[NewsItem],
    *,
    min_sources: int = 1,
    window_seconds: float = MATCH_WINDOW_SECONDS,
) -> List[EventCluster]:
    ordered = sorted(
        (c for c in candidates if c.score >= MIN_IMPACT_SCORE and c.tokens),
        key=lambda i: (-i.score, not i.is_video, -i.published_ts),
    )
    used_keys: Set[str] = set()
    clusters: List[EventCluster] = []
    required = max(1, int(min_sources))

    for anchor in ordered:
        if anchor.key in used_keys:
            continue
        # Greedy anchor mencegah chain-drift (A~B, B~C padahal A tidak cocok C).
        group = [anchor]
        for other in ordered:
            if other.key == anchor.key or other.key in used_keys:
                continue
            if items_match(anchor, other, window_seconds=window_seconds):
                group.append(other)

        by_pub = _select_best_per_publisher(group)
        if len(by_pub) < required:
            continue
        max_member_score = max(i.score for i in by_pub)
        # Mode 1 sumber cepat: berita tunggal wajib lolos ambang lebih ketat agar tidak spam.
        if len(by_pub) == 1 and max_member_score < SINGLE_SOURCE_MIN_SCORE:
            continue

        for member in group:
            used_keys.add(member.key)

        primary = max(
            by_pub,
            key=lambda i: (not i.is_video, i.score, len(i.snippet), i.published_ts),
        )
        newest_ts = max(i.published_ts for i in by_pub)
        confirm_bonus = max(0, len(by_pub) - 1)
        top_score = max_member_score + confirm_bonus
        clusters.append(
            EventCluster(
                event_key=make_event_key(anchor),
                primary=primary,
                sources=tuple(by_pub),
                score=top_score,
                published_ts=newest_ts,
                tokens=anchor.tokens,
            )
        )

    clusters.sort(key=lambda c: (-c.score, -c.published_ts))
    return clusters


class NewsCog(commands.Cog, name="News"):
    """Pemantau berita penting masa depan Indonesia lintas penerbit RSS terverifikasi."""

    def __init__(self, bot: DiskotBot) -> None:
        self.bot = bot
        self._session: Optional[aiohttp.ClientSession] = None
        self._poll_lock = asyncio.Lock()
        self._warned_no_channel = False
        self._warned_send_error = False

        # State persisten
        self.baseline_done: bool = False
        self.baselined_feeds: Set[str] = set()
        self.seen_items: Dict[str, float] = {}
        self.pending_items: Dict[str, NewsItem] = {}
        self.posted_events: List[Dict[str, Any]] = []
        self.feed_headers: Dict[str, Dict[str, str]] = {}
        self.last_headline: Optional[str] = None
        self.last_headline_ts: float = 0.0
        self._state_loaded = False

    def _state_path(self) -> Path:
        raw = getattr(self.bot.config, "news_state_path", "data/news_state.json")
        return Path(raw or "data/news_state.json")

    def _load_state(self) -> None:
        self._state_loaded = True
        path = self._state_path()
        if not path.exists():
            logger.info("State berita belum ada (%s); polling pertama akan membuat baseline.", path)
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Gagal membaca state berita %s (%s); membuat baseline ulang.", path, exc)
            return
        if not isinstance(raw, dict):
            return

        self.baseline_done = bool(raw.get("baseline_done", False))
        feeds_raw = raw.get("baselined_feeds", [])
        if isinstance(feeds_raw, list):
            self.baselined_feeds = {str(u) for u in feeds_raw if u}

        seen_raw = raw.get("seen_items", {})
        if isinstance(seen_raw, dict):
            self.seen_items = {}
            for k, v in seen_raw.items():
                try:
                    self.seen_items[str(k)] = float(v)
                except (TypeError, ValueError):
                    continue

        pending_raw = raw.get("pending_items", [])
        self.pending_items = {}
        active_feed_urls = {f.url for f in FEEDS}
        if isinstance(pending_raw, list):
            for entry in pending_raw:
                if isinstance(entry, dict):
                    item = NewsItem.from_dict(entry)
                    if item is None:
                        continue
                    # Buang pending dari feed yang sudah dihapus & hitung ulang skor pakai aturan terbaru.
                    if item.feed_url and item.feed_url not in active_feed_urls:
                        continue
                    new_score, new_topics = score_article(item.title, item.snippet)
                    if new_score < MIN_IMPACT_SCORE:
                        continue
                    self.pending_items[item.key] = NewsItem(
                        key=item.key,
                        publisher=item.publisher,
                        feed_url=item.feed_url,
                        title=item.title,
                        url=item.url,
                        snippet=item.snippet,
                        published_ts=item.published_ts,
                        has_pub_date=item.has_pub_date,
                        score=new_score,
                        matched_topics=new_topics,
                        tokens=item.tokens,
                        distinctive_tokens=item.distinctive_tokens,
                        is_video=item.is_video,
                        image_url=item.image_url,
                    )

        posted_raw = raw.get("posted_events", [])
        self.posted_events = []
        if isinstance(posted_raw, list):
            for ev in posted_raw:
                if isinstance(ev, dict) and ev.get("event_key"):
                    self.posted_events.append(ev)

        headers_raw = raw.get("feed_headers", {})
        self.feed_headers = {}
        if isinstance(headers_raw, dict):
            for f_url, hdrs in headers_raw.items():
                if isinstance(hdrs, dict):
                    clean_hdrs: Dict[str, str] = {}
                    if hdrs.get("etag"):
                        clean_hdrs["etag"] = str(hdrs["etag"])
                    if hdrs.get("last_modified"):
                        clean_hdrs["last_modified"] = str(hdrs["last_modified"])
                    if clean_hdrs:
                        self.feed_headers[str(f_url)] = clean_hdrs

        last_hl = raw.get("last_headline")
        self.last_headline = str(last_hl).strip() if last_hl else None
        try:
            self.last_headline_ts = float(raw.get("last_headline_ts", 0.0) or 0.0)
        except (TypeError, ValueError):
            self.last_headline_ts = 0.0

        self._prune_state(time.time())

    def _prune_state(self, now_ts: float) -> None:
        cutoff_seen = now_ts - SEEN_MAX_AGE_SECONDS
        fresh_seen = [(k, ts) for k, ts in self.seen_items.items() if ts >= cutoff_seen]
        if len(fresh_seen) > SEEN_MAX_ITEMS:
            fresh_seen.sort(key=lambda kv: kv[1], reverse=True)
            fresh_seen = fresh_seen[:SEEN_MAX_ITEMS]
        self.seen_items = dict(fresh_seen)

        cutoff_pending = now_ts - MATCH_WINDOW_SECONDS
        fresh_pending = [
            item for item in self.pending_items.values() if item.published_ts >= cutoff_pending
        ]
        if len(fresh_pending) > PENDING_MAX_ITEMS:
            fresh_pending.sort(key=lambda i: (-i.score, -i.published_ts))
            fresh_pending = fresh_pending[:PENDING_MAX_ITEMS]
        self.pending_items = {item.key: item for item in fresh_pending}

        cutoff_posted = now_ts - POSTED_MAX_AGE_SECONDS
        fresh_posted = [
            ev
            for ev in self.posted_events
            if float(ev.get("posted_ts", ev.get("published_ts", 0.0)) or 0.0) >= cutoff_posted
        ]
        if len(fresh_posted) > POSTED_MAX_ITEMS:
            fresh_posted.sort(key=lambda e: float(e.get("posted_ts", 0.0) or 0.0), reverse=True)
            fresh_posted = fresh_posted[:POSTED_MAX_ITEMS]
        self.posted_events = fresh_posted

    def _save_state(self) -> None:
        now_ts = time.time()
        self._prune_state(now_ts)
        path = self._state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload: Dict[str, Any] = {
            "baseline_done": self.baseline_done,
            "baselined_feeds": sorted(self.baselined_feeds),
            "seen_items": self.seen_items,
            "pending_items": [item.to_dict() for item in self.pending_items.values()],
            "posted_events": self.posted_events,
            "feed_headers": self.feed_headers,
            "last_headline": self.last_headline,
            "last_headline_ts": self.last_headline_ts,
        }
        tmp_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(path.parent),
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                json.dump(payload, tmp, ensure_ascii=False, indent=2)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    async def cog_load(self) -> None:
        self._load_state()
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS),
            headers={"User-Agent": USER_AGENT},
        )
        interval = max(120, int(self.bot.config.news_poll_seconds))
        self.news_loop.change_interval(seconds=interval)
        if self.bot.config.news_enabled:
            self.news_loop.start()

    async def cog_unload(self) -> None:
        self.news_loop.cancel()
        if self._session is not None and not self._session.closed:
            await self._session.close()

    def get_activity_text(self) -> Optional[str]:
        if not self.bot.config.news_enabled:
            return None
        if not self._state_loaded:
            self._load_state()
        if self.last_headline:
            expiry_hours = max(0, int(self.bot.config.news_headline_expiry_hours))
            age_s = max(0.0, time.time() - self.last_headline_ts)
            if expiry_hours == 0 or age_s < expiry_hours * 3600:
                compact = compact_headline_for_activity(self.last_headline)
                if compact:
                    return NEWS_ACTIVITY_PREFIX + compact
        tz_name = getattr(self.bot.config, "weather_timezone", "Asia/Jakarta")
        return format_clock_activity(tz_name)

    async def _notify_status_cog(self) -> None:
        status_cog = self.bot.get_cog("Status")
        if status_cog is not None and hasattr(status_cog, "_apply_status"):
            try:
                await status_cog._apply_status(force=False)
            except Exception:
                logger.debug("Gagal memanggil StatusCog._apply_status()", exc_info=True)

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS),
                headers={"User-Agent": USER_AGENT},
            )
        return self._session

    async def _fetch_feed(self, source: FeedSource, sem: asyncio.Semaphore, now_ts: float) -> Tuple[FeedSource, Optional[List[NewsItem]], bool]:
        """Mengembalikan (source, items_or_none, succeeded)."""
        headers: Dict[str, str] = {}
        cached = self.feed_headers.get(source.url, {})
        if cached.get("etag"):
            headers["If-None-Match"] = cached["etag"]
        if cached.get("last_modified"):
            headers["If-Modified-Since"] = cached["last_modified"]

        async with sem:
            try:
                session = await self._ensure_session()
                async with session.get(source.url, headers=headers, allow_redirects=True) as resp:
                    if resp.status == 304:
                        logger.debug("Feed 304 Not Modified: %s", source.url)
                        return source, [], True
                    if resp.status != 200:
                        logger.warning("Feed %s mengembalikan HTTP %s", source.url, resp.status)
                        return source, None, False
                    buf = bytearray()
                    async for chunk in resp.content.iter_chunked(65536):
                        buf.extend(chunk)
                        if len(buf) > MAX_FEED_BYTES:
                            logger.warning("Feed %s melebihi batas %d byte", source.url, MAX_FEED_BYTES)
                            return source, None, False
                    data = bytes(buf)

                    new_hdrs: Dict[str, str] = {}
                    etag = resp.headers.get("ETag")
                    last_mod = resp.headers.get("Last-Modified")
                    if etag:
                        new_hdrs["etag"] = etag
                    if last_mod:
                        new_hdrs["last_modified"] = last_mod
                    if new_hdrs:
                        self.feed_headers[source.url] = new_hdrs

                items = parse_rss_xml(data, source, now_ts=now_ts)
                return source, items, True
            except (aiohttp.ClientError, asyncio.TimeoutError, ET.ParseError) as exc:
                logger.warning("Gagal mengambil/parse feed %s: %s", source.url, exc)
                return source, None, False
            except Exception:
                logger.exception("Kesalahan tak terduga saat mengambil feed %s", source.url)
                return source, None, False

    async def _resolve_channel(self) -> Optional[discord.abc.Messageable]:
        channel_id = self.bot.config.news_channel_id
        if not channel_id:
            if not self._warned_no_channel:
                self._warned_no_channel = True
                logger.warning("NEWS_CHANNEL_ID belum diatur; berita terkonfirmasi tidak dikirim ke channel.")
            return None
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.HTTPException as exc:
                logger.warning("Gagal mengambil channel berita %s: %s", channel_id, exc)
                return None
        if not isinstance(channel, discord.abc.Messageable):
            logger.warning("Channel berita %s tidak mendukung pengiriman pesan.", channel_id)
            return None
        return channel

    def _find_matching_posted_event(self, item: NewsItem) -> Optional[Dict[str, Any]]:
        for ev in self.posted_events:
            ev_pub_ts = float(ev.get("published_ts", 0.0) or 0.0)
            if abs(item.published_ts - ev_pub_ts) > MATCH_WINDOW_SECONDS:
                continue
            raw_tokens = ev.get("tokens", [])
            if not isinstance(raw_tokens, list):
                continue
            ev_tokens = frozenset(str(t) for t in raw_tokens if t)
            ev_dist = frozenset(t for t in ev_tokens if t not in _BROAD_TOKENS)
            if tokens_match(item.tokens, item.distinctive_tokens, ev_tokens, ev_dist):
                return ev
        return None

    async def _try_update_posted_embed(
        self,
        channel: Optional[discord.abc.Messageable],
        ev: Dict[str, Any],
        new_item: NewsItem,
    ) -> bool:
        """Mengembalikan True jika selesai/permanen, False jika gagal sementara dan perlu retry."""
        existing_publishers = list(ev.get("publishers", []))
        if new_item.publisher in existing_publishers:
            return True
        existing_urls = ev.get("urls")
        urls_map = dict(existing_urls) if isinstance(existing_urls, dict) else {}
        next_publishers = sorted(set(existing_publishers + [new_item.publisher]))
        urls_map[new_item.publisher] = new_item.url

        message_id = ev.get("message_id")
        if not self.bot.config.news_channel_id or not message_id:
            ev["publishers"] = next_publishers
            ev["urls"] = urls_map
            return True
        if channel is None:
            return False
        try:
            msg = await channel.fetch_message(int(message_id))
            primary_pub = str(ev.get("primary_publisher") or next_publishers[0])
            primary_url = str(urls_map.get(primary_pub) or next(iter(urls_map.values()), new_item.url))
            sources = [(p, str(urls_map[p])) for p in next_publishers if p in urls_map]
            img_url = ev.get("image_url") or new_item.image_url
            updated_embed = build_news_embed(
                title=str(ev.get("title", new_item.title)),
                url=primary_url,
                snippet=str(ev.get("snippet", "")),
                sources=sources,
                published_ts=float(ev.get("published_ts", new_item.published_ts)),
                score=int(ev.get("score", new_item.score)),
                image_url=str(img_url) if img_url else None,
            )
            await msg.edit(embed=updated_embed, allowed_mentions=discord.AllowedMentions.none())
            ev["publishers"] = next_publishers
            ev["urls"] = urls_map
            if img_url:
                ev["image_url"] = str(img_url)
            logger.info("Embed berita diperbarui dengan sumber tambahan %s: %s", new_item.publisher, ev.get("title"))
            return True
        except (discord.NotFound, discord.Forbidden) as exc:
            ev["publishers"] = next_publishers
            ev["urls"] = urls_map
            logger.debug("Gagal permanen memperbarui embed pesan berita %s: %s", message_id, exc)
            return True
        except discord.HTTPException as exc:
            logger.debug("Gagal sementara memperbarui embed pesan berita %s (akan dicoba ulang): %s", message_id, exc)
            return False

    async def _process_items(
        self,
        fetched_results: Sequence[Tuple[FeedSource, Optional[List[NewsItem]], bool]],
        *,
        now_ts: float,
    ) -> int:
        succeeded_results = [(src, items) for src, items, ok in fetched_results if ok and items is not None]
        if not succeeded_results:
            return 0

        # Aktivasi pertama: simpan seluruh item saat ini sebagai baseline, NOL posting.
        if not self.baseline_done:
            baselined_count = 0
            for src, items in succeeded_results:
                for item in items:
                    if item.key not in self.seen_items:
                        self.seen_items[item.key] = now_ts
                        baselined_count += 1
                self.baselined_feeds.add(src.url)
            self.baseline_done = True
            self._save_state()
            logger.info(
                "Baseline berita selesai: %d item dari %d feed dicatat (0 pesan dikirim).",
                baselined_count,
                len(succeeded_results),
            )
            return 0

        # Proses feed baru yang sebelumnya sempat gagal saat baseline (anti-banjir arsip).
        new_items: List[NewsItem] = []
        state_dirty = False
        for src, items in succeeded_results:
            if src.url not in self.baselined_feeds:
                for item in items:
                    self.seen_items[item.key] = now_ts
                self.baselined_feeds.add(src.url)
                state_dirty = True
                logger.info("Feed susulan %s dibaseline (%d item, 0 dikirim).", src.url, len(items))
                continue
            for item in items:
                if item.key in self.seen_items:
                    continue
                self.seen_items[item.key] = now_ts
                state_dirty = True
                if item.score >= MIN_IMPACT_SCORE:
                    new_items.append(item)

        channel: Optional[discord.abc.Messageable] = None
        channel_resolved = False

        # Cek kecocokan terhadap berita yang sudah pernah dikirim (duplikat / sumber ke-3).
        for item in new_items:
            matched_ev = self._find_matching_posted_event(item)
            if matched_ev is not None:
                if item.publisher not in matched_ev.get("publishers", []):
                    if not channel_resolved:
                        channel = await self._resolve_channel()
                        channel_resolved = True
                    handled = await self._try_update_posted_embed(channel, matched_ev, item)
                    if not handled:
                        # Gagal sementara; hapus dari seen_items agar dicoba ulang pada siklus berikutnya.
                        self.seen_items.pop(item.key, None)
                state_dirty = True
                continue
            self.pending_items[item.key] = item

        # Klasterkan kandidat post-baseline yang belum diposting.
        clusters = cluster_candidates(
            list(self.pending_items.values()),
            min_sources=max(1, int(self.bot.config.news_min_sources)),
            window_seconds=MATCH_WINDOW_SECONDS,
        )

        posted_count = 0
        headline_changed = False

        for cluster in clusters[:MAX_POSTS_PER_POLL]:
            if not channel_resolved:
                channel = await self._resolve_channel()
                channel_resolved = True

            sources_list = [(s.publisher, s.url) for s in cluster.sources]
            image_url = cluster.primary.image_url
            if not image_url:
                for s in cluster.sources:
                    if s.image_url:
                        image_url = s.image_url
                        break
            embed = build_news_embed(
                title=cluster.primary.title,
                url=cluster.primary.url,
                snippet=cluster.primary.snippet,
                sources=sources_list,
                published_ts=cluster.published_ts,
                score=cluster.score,
                image_url=image_url,
            )

            message_id: Optional[int] = None
            if self.bot.config.news_channel_id:
                if channel is None:
                    # Channel sementara tak terjangkau; pertahankan kandidat untuk retry siklus berikutnya.
                    continue
                try:
                    sent = await channel.send(
                        embed=embed,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    message_id = sent.id
                    self._warned_send_error = False
                except discord.HTTPException as exc:
                    if not self._warned_send_error:
                        self._warned_send_error = True
                        logger.warning("Gagal mengirim berita ke channel %s: %s", self.bot.config.news_channel_id, exc)
                    continue

            urls_map = {s.publisher: s.url for s in cluster.sources}
            event_record: Dict[str, Any] = {
                "event_key": cluster.event_key,
                "tokens": sorted(cluster.tokens),
                "publishers": [s.publisher for s in cluster.sources],
                "primary_publisher": cluster.primary.publisher,
                "urls": urls_map,
                "title": cluster.primary.title,
                "snippet": cluster.primary.snippet,
                "image_url": image_url,
                "message_id": message_id,
                "published_ts": cluster.published_ts,
                "posted_ts": now_ts,
                "score": cluster.score,
            }
            self.posted_events.append(event_record)

            # Hapus semua anggota pending yang cocok agar tidak terpicu ulang.
            to_drop = [
                key
                for key, cand in self.pending_items.items()
                if abs(cand.published_ts - cluster.published_ts) <= MATCH_WINDOW_SECONDS
                and tokens_match(
                    cand.tokens,
                    cand.distinctive_tokens,
                    cluster.tokens,
                    frozenset(t for t in cluster.tokens if t not in _BROAD_TOKENS),
                )
            ]
            for key in to_drop:
                self.pending_items.pop(key, None)
            for s in cluster.sources:
                self.pending_items.pop(s.key, None)

            self.last_headline = cluster.primary.title
            self.last_headline_ts = now_ts
            headline_changed = True
            posted_count += 1
            state_dirty = True
            logger.info(
                "Berita diposting (skor=%d, sumber=%s): %s",
                cluster.score,
                ", ".join(s.publisher for s in cluster.sources),
                cluster.primary.title,
            )

        if state_dirty:
            self._save_state()

        if headline_changed:
            await self._notify_status_cog()

        return posted_count

    async def poll_once(self) -> int:
        if not self.bot.config.news_enabled:
            return 0
        if not self._state_loaded:
            self._load_state()
        async with self._poll_lock:
            now_ts = time.time()
            sem = asyncio.Semaphore(MAX_CONCURRENT_FEEDS)
            results = await asyncio.gather(*(self._fetch_feed(src, sem, now_ts) for src in FEEDS))
            return await self._process_items(results, now_ts=now_ts)

    @tasks.loop(seconds=300)
    async def news_loop(self) -> None:
        try:
            await self.poll_once()
        except Exception:
            logger.exception("Error pada siklus pemantauan berita")

    @news_loop.before_loop
    async def before_news_loop(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: DiskotBot) -> None:
    await bot.add_cog(NewsCog(bot))
