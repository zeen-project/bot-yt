# 🤖 YouTube Downloader & Auto-Uploader Telegram Bot

Bot Telegram berbasis Python untuk berjalan 24/7 di **Termux (Android / Redfinger)** menggunakan **Local Bot API Server** (mendukung unggah file hingga 2 GB).

## ✨ Fitur Utama
- **Pemisahan Akses (Admin vs Teman):** Teman hanya mendapat menu *Downloader* lewat sistem persetujuan 1 klik (`bot_config.json`), sementara fitur *Auto-Upload* & manajemen bot khusus Admin.
- **Downloader Lengkap:** Video hingga 1080p+, Audio MP3, Thumbnail HD otomatis crop 16:9 (`1280x720`), dan ekspor metadata (`.txt`).
- **Auto-Upload YouTube:** Upload langsung (Publik / Unlisted / Privat) atau terjadwal (`WIB`), edit judul, template deskripsi, pilihan kategori, serta pemasangan thumbnail 16:9 otomatis.
- **Chat Bersih:** Kartu menu otomatis terhapus setelah unduhan Video/MP3 atau upload YouTube selesai.
- **Pemeliharaan Jarak Jauh:** Update kode dari GitHub (`/update_bot`), update `yt-dlp` (`/update_ytdlp`), dan restart (`/restart`) langsung dari Telegram.

---

## 🛠️ 1. Instalasi Awal di Termux

Jalankan perintah berikut saat pertama kali menyiapkan perangkat baru:

```bash
pkg update && pkg upgrade -y
pkg install -y python ffmpeg nodejs tmux git nano
```

Clone repository dan instal pustaka Python:

```bash
cd ~
git clone [https://github.com/zeen-project/bot-yt.git](https://github.com/zeen-project/bot-yt.git)
cd ~/bot-yt
pip install -r requirements.txt
```

*(Pastikan `telegram-bot-api` sudah terpasang di Termux untuk menjalankan Local Bot API Server di port `8081`.)*

---

## 🔐 2. Konfigurasi File Lokal (Jangan Diunggah ke GitHub)

Buat file `.env` di dalam folder `~/bot-yt`:

```bash
nano ~/bot-yt/.env
```

Isi dengan format berikut (dapatkan `TG_API_ID` & `TG_API_HASH` dari [my.telegram.org](https://my.telegram.org)):

```env
BOT_TOKEN=123456789:AAxxxxxxxxxxxxxxxxxxxxxxxxxxxx
ADMIN_ID=123456789
TG_API_ID=12345678
TG_API_HASH=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

File tambahan yang disimpan lokal di `~/bot-yt`:
- `client_secret.json` & `token.json` — Kredensial OAuth YouTube Data API v3.
- `cookies.txt` — (Opsional) Bisa langsung dikirim ke chat bot oleh Admin kapan saja.

---

## 🚀 3. Setup Auto-Run Saat Restart (Termux:Boot)

1. Pasang aplikasi **Termux:Boot** dari sumber yang sama dengan aplikasi Termux utama (sama-sama F-Droid atau sama-sama GitHub Releases).
2. Buka aplikasi **Termux:Boot** minimal **1 kali** untuk mendaftarkan izin *boot* Android.
3. Jalankan skrip setup otomatis di Termux:

```bash
cd ~/bot-yt
bash setup_boot.sh
```

4. Uji coba langsung tanpa perlu restart perangkat:

```bash
bash ~/.termux/boot/start-bot.sh && tmux ls
```

Jika muncul sesi `server` dan `ytbot` (serta `monitor` bila ada `/storage/emulated/0/test.py`), maka bot sudah aktif dan akan otomatis menyala setiap kali Redfinger di-restart.

---

## 💻 4. Contekan Perintah `tmux`

| Kebutuhan | Perintah |
| :--- | :--- |
| Lihat semua sesi aktif | `tmux ls` |
| Masuk ke log bot utama | `tmux attach -t ytbot` |
| Masuk ke log Local Bot API | `tmux attach -t server` |
| Keluar dari `tmux` tanpa mematikan bot | Tekan **`CTRL + B`** lalu **`D`** |
| Jalankan ulang semua layanan | `bash ~/.termux/boot/start-bot.sh` |

---

## 📋 5. Daftar Perintah Bot

### Untuk Semua Pengguna (Teman)
- `/start` atau `/help` — Memulai bot & meminta persetujuan akses Downloader.

### Khusus Admin
- `/status` — Cek sisa penyimpanan Redfinger, antrean aktif, dan status API.
- `/setdeskripsi` — Atur atau hapus template deskripsi YouTube.
- `/listuser` — Lihat daftar teman yang diizinkan.
- `/tambahuser <ID>` | `/hapususer <ID>` — Tambah/cabut akses teman secara manual.
- `/update_bot` — Tarik kode terbaru dari GitHub & restart bot otomatis.
- `/update_ytdlp` — Perbarui `yt-dlp` langsung dari Telegram.
- `/restart` — Mulai ulang proses `bot_yt.py`.
- `/reset` — Bersihkan folder sisa unduhan & sesi aktif (`/reset all` untuk reset template & kategori).
- `/bersihkan` — Hapus folder sementara (`dl_*`).
- `/batal` — Batalkan proses input jadwal atau edit judul.

---

## 🩺 6. Troubleshooting Cepat

- **`Connection refused` pada `localhost:8081`:** Local Bot API Server belum menyala. Jalankan ulang `bash ~/.termux/boot/start-bot.sh`.
- **`Error code: 409 Conflict`:** Ada proses `bot_yt.py` ganda yang memakai token sama. Jalankan `pkill -9 -f bot_yt.py` lalu nyalakan ulang lewat `bash ~/.termux/boot/start-bot.sh`. Jika tetap muncul, berarti token aktif di perangkat lain — lakukan `/revoke` di `@BotFather` lalu perbarui `.env`.
