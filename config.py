from __future__ import annotations

import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_optional_int(value: str | None) -> int | None:
    if value is None or not value.strip():
        return None
    try:
        return int(value.strip())
    except ValueError as exc:
        raise ValueError(f"Nilai integer tidak valid di .env: {value!r}") from exc


def _parse_int(value: str | None, default: int, minimum: int = 1) -> int:
    if value is None or not value.strip():
        return default
    try:
        parsed = int(value.strip())
    except ValueError as exc:
        raise ValueError(f"Nilai integer tidak valid di .env: {value!r}") from exc
    return max(minimum, parsed)


@dataclass(frozen=True)
class Config:
    token: str
    prefix: str
    guild_id: int | None
    voice_channel_id: int | None
    voice_reconnect_seconds: int
    voice_self_deaf: bool
    voice_self_mute: bool
    voice_lock_channel: bool
    enable_message_content: bool
    log_level: str
    auto_nickname: bool
    auto_nickname_mode: str
    auto_nickname_text: str
    auto_nickname_interval_seconds: int
    auto_nickname_cooldown_seconds: int
    auto_nickname_all_guilds: bool


def load_config() -> Config:
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "DISCORD_TOKEN belum diatur. Salin .env.example menjadi .env lalu isi token bot dari Discord Developer Portal."
        )

    return Config(
        token=token,
        prefix=os.getenv("BOT_PREFIX", "?").strip() or "?",
        guild_id=_parse_optional_int(os.getenv("GUILD_ID")),
        voice_channel_id=_parse_optional_int(os.getenv("VOICE_CHANNEL_ID")),
        voice_reconnect_seconds=_parse_int(os.getenv("VOICE_RECONNECT_SECONDS"), default=15, minimum=5),
        voice_self_deaf=_parse_bool(os.getenv("VOICE_SELF_DEAF"), default=True),
        voice_self_mute=_parse_bool(os.getenv("VOICE_SELF_MUTE"), default=True),
        voice_lock_channel=_parse_bool(os.getenv("VOICE_LOCK_CHANNEL"), default=True),
        enable_message_content=_parse_bool(os.getenv("ENABLE_MESSAGE_CONTENT"), default=False),
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        auto_nickname=_parse_bool(os.getenv("AUTO_NICKNAME"), default=True),
        auto_nickname_mode=os.getenv("AUTO_NICKNAME_MODE", "voice").strip().lower() or "voice",
        auto_nickname_text=os.getenv("AUTO_NICKNAME_TEXT", "").strip(),
        auto_nickname_interval_seconds=_parse_int(os.getenv("AUTO_NICKNAME_INTERVAL_SECONDS"), default=300, minimum=120),
        auto_nickname_cooldown_seconds=_parse_int(os.getenv("AUTO_NICKNAME_COOLDOWN_SECONDS"), default=120, minimum=60),
        auto_nickname_all_guilds=_parse_bool(os.getenv("AUTO_NICKNAME_ALL_GUILDS"), default=False),
    )
