# 🤖 YouTube Downloader, Auto-Editor & Multi-Channel Uploader Bot

Bot Telegram berbasis Python untuk berjalan 24/7 di **Termux (Android / Redfinger)** menggunakan **Local Bot API Server** (`localhost:8081`) dengan dukungan unggah dan unduh file hingga **2 GB**.

## ✨ Fitur Utama
- **Multi-Channel YouTube (OAuth Browser HP):** Hubungkan beberapa channel atau *Brand Account* langsung lewat `/addchannel` (kompatibel dengan Safari iPhone & Chrome Android) tanpa perlu memindahkan file token secara manual.
- **Auto-Edit Video 16:9 (`FFmpeg`) + Preview 1 Frame:** Gabungkan *Intro*, *Video Utama + Overlay PNG transparan*, dan *Outro* otomatis ke format 720p 30fps (audio intro/outro maks. 70% + *fade*), lalu kirim pratinjau 1 frame dari tengah video utama untuk konfirmasi sebelum diunggah.
- **Upload Video Mentahan hingga 2 GB:** Kirim langsung file video mentahan ke chat bot (atau ambil dari link YouTube) untuk di-auto-edit dan diunggah ke YouTube.
- **Parser `SEO.txt` & Preset Gaming:** Otomatis membaca format `JUDUL / DESKRIPSI / TAG` dari file `.txt` maupun teks tempel, dilengkapi preset kategori *Gaming* (*Higgs Games Island*).
- **Kelola Aset per Channel (`/aset`):** Atur `intro.mp4`, `outro.mp4`, dan `overlay.png` secara terpisah untuk masing-masing channel langsung dari Telegram.
- **Kelola & Buat Podcast (`/podcast`):** Lihat daftar Podcast/Playlist channel atau buat Podcast baru lengkap dengan *auto-crop* cover rasio **1:1** (`1000x1000`).
- **Pantau Jadwal Tayang (`/jadwal`):** Tampilkan daftar video terjadwal YouTube (zona waktu **WIB**) beserta antrean render/upload lokal & komentar tertahan (bisa edit/hapus antrean).
- **Pemisahan Akses (Admin vs Teman):** Teman hanya mendapat menu *Downloader* (Video 1080p+, MP3, Thumbnail HD 16:9 `1280x720`, ekspor metadata `.txt`) lewat persetujuan 1 klik (`bot_config.json`).
- **Kompatibilitas Video iPhone:** Pengunduh memprioritaskan MP4/H.264/AAC. Video yang sudah sesuai dikirim tanpa re-encode; FFmpeg hanya mengonversi sumber yang tidak kompatibel (misalnya AV1/VP9) ke H.264 (`yuv420p`) dan AAC agar lebih kompatibel saat disimpan ke galeri iOS.
- **Pemeliharaan Jarak Jauh:** Update kode dari GitHub (`/update_bot`), update `yt-dlp` (`/update_ytdlp`), cek penyimpanan (`/status`), dan restart (`/restart`) langsung dari Telegram.

---

## 🛠️ 1. Instalasi Awal di Termux

Jalankan perintah berikut saat menyiapkan perangkat baru:

```bash
pkg update && pkg upgrade -y
pkg install -y python ffmpeg nodejs tmux git nano
```

Clone repository dan instal dependensi Python:

```bash
cd ~
git clone [https://github.com/zeen-project/bot-yt.git](https://github.com/zeen-project/bot-yt.git)
cd ~/bot-yt
pip install -r requirements.txt
```

*(Pastikan `telegram-bot-api` sudah terpasang di Termux untuk menjalankan Local Bot API Server pada port `8081`.)*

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

### Struktur File & Folder Lokal
File berikut dikecualikan lewat `.gitignore` dan tersimpan lokal di `~/bot-yt`:
- `client_secret.json` — Kredensial OAuth Google Cloud Console (*OAuth Consent Screen* disarankan berstatus **Published / In Production** agar token login tidak kedaluwarsa tiap 7 hari).
- `tokens/<channel_id>.json` & `channels.json` — Token OAuth dan metadata multi-channel (otomatis dibuat lewat `/addchannel`).
- `assets/<channel_id>/` — Menyimpan `intro.mp4`, `outro.mp4`, dan `overlay.png` per channel (diatur lewat `/aset`).
- Cookies YouTube diambil langsung dari profil Firefox yang sudah login di VPS; bot tidak lagi memakai `cookies.txt`.
- `bot_config.json` — Konfigurasi daftar teman, template deskripsi, kategori, dan channel default.

---

## 🚀 3. Setup Auto-Run Saat Restart (Termux:Boot)

1. Pasang aplikasi **Termux:Boot** dari sumber yang sama dengan aplikasi Termux utama (sama-sama F-Droid atau sama-sama GitHub Releases).
2. Buka aplikasi **Termux:Boot** minimal **1 kali** untuk mendaftarkan izin *boot* Android.
3. Jalankan skrip setup otomatis di Termux:

```bash
cd ~/bot-yt
bash setup_boot.sh
```

4. Uji coba langsung tanpa restart perangkat:

```bash
bash ~/.termux/boot/start-bot.sh && tmux ls
```

Jika muncul sesi `server` dan `ytbot` (serta `monitor` bila aktif), maka seluruh layanan sudah berjalan dan akan menyala otomatis setiap kali Redfinger di-restart.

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
- `/channel` — Lihat daftar channel terhubung, atur channel default, refresh nama, atau hapus channel.
- `/addchannel` — Tambah channel YouTube / Brand Account baru via login OAuth browser HP.
- `/aset` — Kelola `intro.mp4`, `outro.mp4`, dan `overlay.png` per channel.
- `/podcast` — Lihat daftar Podcast/Playlist atau buat Podcast baru (auto-crop cover 1:1).
- `/jadwal` — Pantau jadwal tayang YouTube (**WIB**), antrean render/upload lokal, dan kelola komentar tertahan.
- `/status` — Cek sisa penyimpanan Redfinger, estimasi kuota API harian, antrean aktif, jumlah channel, dan status API.
- `/setdeskripsi` | `/setkomen` — Atur template deskripsi & auto-komen (Global atau Per Channel).
- `/backup` — Unduh arsip `.zip` konfigurasi, token, dan aset bot ke Telegram.
- `/restore` — Kirim `restore.zip`, tinjau daftar file, lalu ketik `/restore confirm` untuk memulihkan; file lain tidak dihapus dan `.env` diabaikan.
- `/listuser` | `/tambahuser <ID>` | `/hapususer <ID>` — Kelola daftar teman akses Downloader.
- `/update_bot` — Tarik kode terbaru dari GitHub & restart bot otomatis.
- `/update_ytdlp` — Perbarui `yt-dlp` dan `yt-dlp-ejs` langsung dari Telegram.
- `/restart` — Mulai ulang proses `bot_yt.py`.
- `/reset` | `/bersihkan` — Bersihkan folder sementara (`dl_*`, `raw_*`, `pod_*`) dan sesi aktif (`/reset all` untuk reset template & kategori).
- `/batal` — Batalkan proses input yang sedang berjalan.

---

## 🩺 6. Troubleshooting Cepat

- **`Connection refused` pada `localhost:8081`:** Local Bot API Server belum menyala. Jalankan ulang `bash ~/.termux/boot/start-bot.sh`.
- **`Error code: 409 Conflict`:** Ada proses `bot_yt.py` ganda yang memakai token sama. Jalankan `pkill -9 -f bot_yt.py` lalu nyalakan ulang lewat `bash ~/.termux/boot/start-bot.sh`.
- **`Sign in to confirm your age` / `confirm you're not a bot`:** yt-dlp reads cookies from the Firefox profile. Keep the account signed in, and ensure Firefox is closed while yt-dlp reads its cookie database.
- **Kuota Upload Harian (`quotaExceeded`):** 1 proyek Google Cloud Console memiliki kuota 10.000 unit/hari (±5 upload lengkap per hari) dan otomatis reset pukul 00:00 PT (~14:00 WIB).
