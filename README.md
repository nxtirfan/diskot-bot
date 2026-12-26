# diskot-bot

Pembaruan modern dari [`nxtirfan/Bott-Diskot`](https://github.com/nxtirfan/Bott-Diskot) dengan **`discord.py` 2.7+** (dukungan penuh voice DAVE E2EE & Python 3.11–3.14), *slash commands* (`/`) via `hybrid_command`, dan fitur **standby voice channel 24/7** dengan *auto-reconnect*.

## Apa yang Diperbarui dari `Bott-Diskot`?

| Lama (`Bott-Diskot`, ~2022) | Baru (`diskot-bot`) |
| --- | --- |
| Python 3.8 + `discord.py 1.7.3` | Python 3.11+ (teruji di 3.14) + `discord.py[voice] 2.7+` (termasuk `PyNaCl`, `davey` DAVE E2EE, `audioop-lts`) |
| Dependency tidak terpakai (`replit`, `Flask`, `disnake`, `numpy`, `xintool`, duplicate `discord`) | Ramping, hanya `discord.py[voice]` & `python-dotenv` |
| `dismusic` ke Lavalink publik yang sudah mati (`lavalinkinc.ml`) | Dihapus; diganti fokus **Voice 24/7 auto-reconnect** |
| `jishaku` aktif di produksi (risiko keamanan) | Dihapus |
| Bug `bot.loop.create_task(on_ready())`, `guild.region`, `author.avatar_url`, `__init__ .py` | Diperbaiki dengan `setup_hook()`, `display_avatar.url`, `owner_id`, struktur package bersih |
| Cog `ban.py` rusak / ter-comment | Diperbaiki dengan pengecekan izin & hierarki role |
| Server `Flask` keep-alive (khusus Replit) | Diganti `systemd` unit di `deploy/` untuk AWS EC2 |

---

## Perintah

Semua perintah memakai **slash command (`/`)**. Jika `ENABLE_MESSAGE_CONTENT=true` di `.env` (dan *Message Content Intent* diaktifkan di Discord Developer Portal), prefix `?` juga ikut aktif.

- `/join [channel]` — Masuk ke voice channel (default: channel tempat kamu berada) dan aktifkan 24/7 *(butuh izin `Manage Channels`)*
- `/leave` — Keluar dari voice channel dan jeda auto-reconnect *(butuh izin `Manage Channels`)*
- `/voice` — Cek status koneksi voice 24/7
- `/ping` — Cek latensi bot ke Discord
- `/server` — Tampilkan informasi server
- `/help` — Daftar perintah
- `/ban <member> [reason]` — Ban member *(butuh izin `Ban Members`)*

---

## 1. Setup Bot di Discord Developer Portal

1. Buka [Discord Developer Portal](https://discord.com/developers/applications) → **New Application**.
2. Masuk ke menu **Bot** → **Reset Token** → salin token untuk `DISCORD_TOKEN` di `.env`.
   - *(Opsional)* Jika ingin memakai prefix teks `?`, aktifkan **Message Content Intent** lalu set `ENABLE_MESSAGE_CONTENT=true`. Untuk slash command `/` saja, intent ini **tidak perlu** diaktifkan.
3. Masuk ke **OAuth2 → URL Generator**:
   - **Scopes:** `bot`, `applications.commands`
   - **Bot Permissions:** `View Channels`, `Send Messages`, `Embed Links`, `Connect` (tambahkan `Ban Members` hanya jika ingin memakai `/ban`).
4. Buka URL yang dihasilkan dan undang bot ke server kamu.
5. Untuk auto-join saat start: aktifkan **Developer Mode** di Discord (*Settings → Advanced*), klik kanan voice channel → **Copy Channel ID**, lalu masukkan ke `VOICE_CHANNEL_ID` di `.env`.

---

## 2. Jalankan Lokal (Windows)

```powershell
cd D:\Dev\diskot-bot
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
# Edit .env dan isi DISCORD_TOKEN (serta VOICE_CHANNEL_ID / GUILD_ID bila perlu)
python bot.py
```

---

## 3. Deploy 24/7 di AWS EC2 (Linux)

Cukup pakai instance kecil **Ubuntu Server** atau **Amazon Linux 2023** tanpa GUI (mis. `t4g.nano` atau `t4g.micro`). Bot hanya melakukan koneksi *outbound*, jadi **tidak perlu membuka port inbound** apa pun di Security Group (untuk akses manajemen disarankan memakai **AWS Systems Manager Session Manager**).

```bash
# Di instance EC2 setelah folder project di-upload / di-clone:
chmod +x deploy/setup-ec2.sh
./deploy/setup-ec2.sh

# Isi DISCORD_TOKEN & VOICE_CHANNEL_ID
sudo nano /opt/diskot-bot/.env

# Jalankan & pantau log
sudo systemctl start diskot-bot
sudo journalctl -u diskot-bot -f
```

Perintah manajemen lainnya:
```bash
sudo systemctl status diskot-bot
sudo systemctl restart diskot-bot
sudo systemctl stop diskot-bot
```
